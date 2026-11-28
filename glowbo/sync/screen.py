"""Screen sync: the room follows what's on a monitor.

A capture thread pulls tiny GPU-downscaled frames (see capture.py), picks a vivid
colour + brightness per zone, and hands them to the event loop, which smooths them
and pushes them through HueLight.set(). The light's latest-wins writer drops any
frame the radio can't keep up with, so nothing ever lags behind.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import deque
from typing import TYPE_CHECKING

import numpy as np

from .. import protocol as P
from ..capture import list_monitors, open_capture

if TYPE_CHECKING:
    from ..manager import Manager

log = logging.getLogger("glowbo.screen")

# name -> (x0, y0, x1, y1) as fractions of the screen
ZONES = {
    "full": (0, 0, 1, 1),
    "left": (0, 0, 0.5, 1),
    "right": (0.5, 0, 1, 1),
    "top": (0, 0, 1, 0.5),
    "bottom": (0, 0.5, 1, 1),
    "center": (0.25, 0.25, 0.75, 0.75),
    "top-left": (0, 0, 0.5, 0.5),
    "top-right": (0.5, 0, 1, 0.5),
    "bottom-left": (0, 0.5, 0.5, 1),
    "bottom-right": (0.5, 0.5, 1, 1),
    "left-third": (0, 0, 1 / 3, 1),
    "mid-third": (1 / 3, 0, 2 / 3, 1),
    "right-third": (2 / 3, 0, 1, 1),
}
AUTO_LAYOUT = {
    1: ["full"],
    2: ["left", "right"],
    3: ["left-third", "mid-third", "right-third"],
    4: ["top-left", "top-right", "bottom-left", "bottom-right"],
}
LUMA = np.array([0.2126, 0.7152, 0.0722], np.float32)

DEFAULT_OPTS = {
    "monitor": "",  # DXGI device name; "" = main display
    "fps": 15,
    "intensity": 1.0,  # brightness boost
    "saturation": 1.3,
    "smoothing": 0.35,  # 0 = raw, 0.9 = very floaty
    "min_bri": 1,
}
LIMITS = {
    "fps": (2, 30),
    "intensity": (0.1, 3.0),
    "saturation": (0.5, 2.5),
    "smoothing": (0.0, 0.95),
    "min_bri": (1, 120),
}


def zone_pixels(img: np.ndarray, zone: str) -> np.ndarray:
    h, w = img.shape[:2]
    x0, y0, x1, y1 = ZONES.get(zone, ZONES["full"])
    return img[int(y0 * h) : max(int(y1 * h), int(y0 * h) + 1), int(x0 * w) : max(int(x1 * w), int(x0 * w) + 1)]


def zone_color(block: np.ndarray) -> tuple[tuple[float, float, float], float]:
    """Return (rgb, brightness 0..1) for an HxWx3 RGB block.

    Colourful pixels dominate the average (weight = sat^2 * value) so a dark frame
    with a red explosion reads red, not brown. Greys only win when nothing on
    screen has colour.
    """
    px = block.reshape(-1, 3).astype(np.float32)
    mx = px.max(axis=1)
    mn = px.min(axis=1)
    sat = (mx - mn) / np.maximum(mx, 1.0)
    val = mx / 255.0
    w = sat * sat * val + 0.01 * val
    tw = float(w.sum())
    rgb = (px * w[:, None]).sum(axis=0) / tw if tw > 1e-6 else np.zeros(3, np.float32)
    lum = (px @ LUMA) / 255.0
    bright = 0.6 * float(lum.mean()) + 0.4 * float(np.percentile(lum, 90))
    return (float(rgb[0]), float(rgb[1]), float(rgb[2])), bright


class _Capture(threading.Thread):
    def __init__(self, sync: ScreenSync, loop: asyncio.AbstractEventLoop):
        super().__init__(daemon=True, name="screen-capture")
        self.sync = sync
        self.loop = loop
        self.stop_evt = threading.Event()

    def run(self) -> None:
        cap, cap_id, fails = None, None, 0
        while not self.stop_evt.is_set():
            try:
                mon = self.sync.current_monitor()
                if cap is None or cap_id != mon["id"]:
                    if cap:
                        cap.close()
                    cap, cap_id = open_capture(mon), mon["id"]
                    self.sync.method = cap.method
                interval = 1.0 / float(self.sync.opts["fps"])
                t0 = time.perf_counter()
                # Blocks until the desktop changes (or one interval passes): a static
                # screen costs nothing.
                frame = cap.grab(timeout_ms=int(interval * 1000))
                if frame is not None:
                    wanted = set(self.sync.zone_map().values()) or {"full"}
                    colors = {z: zone_color(zone_pixels(frame, z)) for z in wanted}
                    ms = (time.perf_counter() - t0) * 1000
                    self.loop.call_soon_threadsafe(self.sync._on_frame, colors, ms)
                fails = 0
                left = interval - (time.perf_counter() - t0)
                if left > 0:
                    self.stop_evt.wait(left)
            except Exception as e:  # noqa: BLE001
                fails += 1
                log.warning("capture error (%d): %s", fails, e)
                if cap:
                    try:
                        cap.close()
                    except Exception:  # noqa: BLE001
                        pass
                cap = None
                if fails >= 8:
                    self.loop.call_soon_threadsafe(self.sync._on_error, f"{type(e).__name__}: {e}")
                    return
                self.stop_evt.wait(min(5.0, 0.5 * fails))
        if cap:
            cap.close()


class ScreenSync:
    name = "screen"

    def __init__(self, mgr: Manager):
        self.mgr = mgr
        self.opts = dict(DEFAULT_OPTS)
        self.zones: dict[str, str] = {}
        self.running = False
        self.error: str | None = None
        self.method: str | None = None
        self.capture_ms: float | None = None
        self.monitors: list[dict] = []
        self._thread: _Capture | None = None
        self._smooth: dict[str, list[float]] = {}
        self._sent: dict[str, list[float]] = {}
        self._frames: deque[float] = deque(maxlen=120)

    # ------------------------------------------------------------ config

    def load(self, data: dict) -> None:
        self.configure(data.get("opts"), data.get("zones"), save=False)

    def dump(self) -> dict:
        return {"opts": self.opts, "zones": self.zones}

    def configure(self, opts: dict | None = None, zones: dict | None = None, save: bool = True) -> None:
        for k, v in (opts or {}).items():
            if k == "monitor":
                self.opts["monitor"] = str(v)
            elif k in LIMITS:
                lo, hi = LIMITS[k]
                cast = type(DEFAULT_OPTS[k])
                self.opts[k] = cast(min(hi, max(lo, cast(v))))
        for addr, z in (zones or {}).items():
            if z in ZONES:
                self.zones[addr] = z
        if save and (opts or zones):
            self.mgr.save()
        self.mgr.changed()

    def zone_map(self) -> dict[str, str]:
        addrs = list(self.mgr.lights)
        layout = AUTO_LAYOUT.get(len(addrs), AUTO_LAYOUT[4])
        return {a: self.zones.get(a, layout[i % len(layout)]) for i, a in enumerate(addrs)}

    def refresh_monitors(self) -> None:
        try:
            self.monitors = list_monitors()
        except Exception as e:  # noqa: BLE001
            log.warning("can't list monitors: %s", e)
        if not self.monitors:
            import mss

            with mss.mss() as sct:
                self.monitors = [
                    {"id": f"mss{i}", "name": f"Display {i}", "left": m["left"], "top": m["top"],
                     "width": m["width"], "height": m["height"], "primary": m["left"] == 0 and m["top"] == 0}
                    for i, m in enumerate(sct.monitors) if i > 0
                ]

    def current_monitor(self) -> dict:
        if not self.monitors:
            self.refresh_monitors()
        for m in self.monitors:
            if m["id"] == self.opts["monitor"]:
                return m
        return self.monitors[0]

    def snapshot(self) -> dict:
        if not self.monitors:
            self.refresh_monitors()
        now = time.monotonic()
        return {
            "running": self.running,
            "opts": {**self.opts, "monitor": self.current_monitor()["id"] if self.monitors else ""},
            "zones": self.zone_map(),
            "zone_names": list(ZONES),
            "monitors": [{k: m[k] for k in ("id", "name", "width", "height")} for m in self.monitors],
            "fps": sum(1 for t in self._frames if now - t < 2.0) / 2.0,
            "capture_ms": self.capture_ms,
            "method": self.method,
            "error": self.error,
        }

    # ------------------------------------------------------------ run

    def start(self) -> None:
        if self.running:
            return
        self.refresh_monitors()
        self._smooth.clear()
        self._sent.clear()
        self.error = None
        self.running = True
        self._thread = _Capture(self, asyncio.get_running_loop())
        self._thread.start()
        log.info("screen sync started on %s %s", self.current_monitor()["name"], self.opts)
        self.mgr.changed()

    async def stop(self) -> None:
        if not self.running:
            return
        self.running = False
        t, self._thread = self._thread, None
        if t:
            t.stop_evt.set()
            await asyncio.to_thread(t.join, 2.0)
        log.info("screen sync stopped")
        self.mgr.changed()

    def _on_error(self, msg: str) -> None:
        self.error = msg
        self.running = False
        self._thread = None
        self.mgr.changed()

    def _on_frame(self, colors: dict, capture_ms: float) -> None:
        if not self.running or self.mgr.overlay:  # a cue has the room
            return
        self.capture_ms = capture_ms
        self._frames.append(time.monotonic())
        o = self.opts
        alpha = 1.0 - o["smoothing"]
        for addr, zone in self.zone_map().items():
            light = self.mgr.lights.get(addr)
            if light is None or zone not in colors:
                continue
            rgb, bright = colors[zone]
            xy = P.rgb_to_xy(*P.boost_saturation(rgb, o["saturation"])) if max(rgb) > 1.0 else P.D65
            level = min(1.0, (bright * 1.8 * o["intensity"]) ** 0.75)
            bri = o["min_bri"] + (254 - o["min_bri"]) * level
            s = self._smooth.get(addr)
            if s is None:
                s = [xy[0], xy[1], bri]
            else:
                s = [s[0] + (xy[0] - s[0]) * alpha, s[1] + (xy[1] - s[1]) * alpha, s[2] + (bri - s[2]) * alpha]
            self._smooth[addr] = s
            last = self._sent.get(addr)
            if last and abs(last[0] - s[0]) < 0.0015 and abs(last[1] - s[1]) < 0.0015 and abs(last[2] - s[2]) < 1.0:
                continue  # nothing visibly changed: don't spend radio time
            self._sent[addr] = list(s)
            light.set(xy=(s[0], s[1]), bri=s[2], transition=1)
        self.mgr.changed()
