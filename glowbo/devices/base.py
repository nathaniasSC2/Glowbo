"""What every light in Glowbo is: shared state, a latest-wins command queue, capture/restore.

Every feature (screen/music/mood sync, scenes, schedules, the UI) only talks to this
interface, so a new kind of light is just a backend that knows how to probe the device
and send one merged command to it.

Commands are canonical:
  on        bool
  bri       1-254
  xy        CIE (x, y)         colour; backends that want RGB get `rgb` too
  rgb       (r, g, b) 0-255    full-value colour (brightness is separate)
  ct        mireds 153-500     white temperature
  effect    backend-specific (Hue BT: int id, others: effect name); "none" stops it
  transition  100 ms units
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections import deque
from typing import TYPE_CHECKING, Any

import aiohttp

from .. import protocol as P

if TYPE_CHECKING:
    from ..manager import Manager

log = logging.getLogger("glowbo.devices")


_URL = re.compile(r"(https?://[^/\s'\"]+)[^\s'\"]*")


def describe(e: BaseException) -> str:
    if isinstance(e, aiohttp.ClientResponseError):
        return f"the device answered {e.status} {e.message}".strip()
    s = _URL.sub(r"\1/...", str(e).strip())  # keep the host, drop paths (tokens live there)
    if "Insufficient" in s:
        return "not paired with this PC (Add light while the bulb is discoverable)"
    if isinstance(e, (asyncio.TimeoutError, TimeoutError)):
        return "timed out (out of range, switched off, or busy)"
    if isinstance(e, (ConnectionRefusedError, ConnectionResetError, OSError)) and not s:
        return "can't reach it on the network"
    return s or type(e).__name__


class DeviceError(Exception):
    """A device answered, but not the way we need (wrong token, pairing refused...)."""


class BaseLight:
    kind = "base"
    label = "Light"  # shown on the card
    pixels = 0  # LEDs it can colour one by one (see set_pixels); 0 = one colour for the whole light
    NO_EFFECT: Any = "none"

    def __init__(self, mgr: Manager, address: str, name: str | None, model: str | None = None):
        self._mgr = mgr
        self.address = address
        self.name = name or address
        self.model = model
        self.firmware: str | None = None
        self.status = "idle"  # idle | connecting | connected | offline | released
        self.error: str | None = None
        self.on: bool | None = None
        self.bri: int | None = None
        self.ct: int | None = None
        self.xy: tuple[float, float] | None = None
        self.rgb: tuple[float, float, float] | None = None
        self.effect: Any = self.NO_EFFECT
        self.effect_speed: int | None = None
        self.last_active = time.monotonic()
        self.last_write_ms: float | None = None
        self._pending: dict = {}
        self._pending_since = 0.0
        self._wake = asyncio.Event()
        self._connected = asyncio.Event()
        self._write_times: deque[float] = deque(maxlen=200)

    # ------------------------------------------------------------ capabilities

    def caps(self) -> dict:
        return {"color": True, "ct": True, "ct_k": [2000, 6500], "effects": [], "label": self.label,
                "release": False, "rename": False, "pixels": self.pixels}

    def effect_name(self) -> str:
        return str(self.effect) if self.effect not in (None, self.NO_EFFECT) else "none"

    # ------------------------------------------------------------ lifecycle (backends)

    def start(self) -> None:
        raise NotImplementedError

    async def close(self) -> None:
        raise NotImplementedError

    def release(self) -> None:
        """Let go of the device (only matters for single-connection radios)."""

    def connect(self) -> None:
        self.last_active = time.monotonic()

    def reconnect(self) -> None:
        self.connect()

    async def rename(self, name: str) -> None:
        raise DeviceError(f"{self.label} lights can't be renamed from Glowbo")

    @property
    def connected(self) -> bool:
        return self.status == "connected"

    async def ensure_connected(self, timeout: float = 30.0) -> bool:
        self.connect()
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._connected.wait(), timeout)
        return self.connected

    def _set_status(self, status: str) -> None:
        if status != self.status:
            self.status = status
            (self._connected.set if status == "connected" else self._connected.clear)()
            self._mgr.changed()

    # ------------------------------------------------------------ commands

    def _adjust(self, f: dict) -> None:
        """Backend hook to rewrite a command before it's queued."""
        if ("xy" in f or "ct" in f) and "effect" not in f and self.effect not in (None, self.NO_EFFECT):
            f["effect"] = self.NO_EFFECT  # picking a colour stops a running effect

    def set(self, **fields) -> None:
        """Queue a state change; newer commands overwrite fields not yet sent."""
        f = {k: v for k, v in fields.items() if v is not None}
        if not f:
            return
        if "rgb" in f:
            f["rgb"] = tuple(float(c) for c in f["rgb"][:3])
            if "xy" not in f:
                f["xy"] = P.rgb_to_xy(*f["rgb"])
        if "xy" in f:
            f["xy"] = (float(f["xy"][0]), float(f["xy"][1]))
            if "rgb" not in f:
                f["rgb"] = tuple(float(c) for c in P.xy_to_rgb(*f["xy"]))
            self._pending.pop("ct", None)
            self.xy, self.rgb, self.ct = f["xy"], f["rgb"], None
        if "ct" in f:
            f["ct"] = P.clamp_mireds(f["ct"])
            self._pending.pop("xy", None)
            self._pending.pop("rgb", None)
            self.ct, self.xy, self.rgb = f["ct"], None, None
        self._adjust(f)
        if "on" not in f and self.on is False and any(k in f for k in ("bri", "xy", "ct", "effect")):
            f["on"] = True
        if "effect" in f:
            self.effect = f["effect"]
        if "effect_speed" in f:
            self.effect_speed = int(f["effect_speed"])
        if "on" in f:
            self.on = bool(f["on"])
        if "bri" in f:
            f["bri"] = P.clamp_bri(f["bri"])
            self.bri = f["bri"]
        if not self._pending:
            self._pending_since = time.monotonic()
        self._pending.update(f)
        self.last_active = time.monotonic()
        self._on_queued()
        self._wake.set()
        self._mgr.changed()

    def _on_queued(self) -> None:
        """Backend hook: e.g. reconnect a released Bluetooth bulb."""

    def set_pixels(self, colours: list, transition: int = 1) -> None:
        """For lights with `pixels` > 0: one colour per LED, as display RGB (0-255) already at
        its brightness. A ring starts at the top and runs clockwise, seen from the front.
        Any later set() of a colour takes the whole light back to one colour."""
        raise NotImplementedError

    def capture(self) -> dict:
        return {"on": self.on, "bri": self.bri, "xy": list(self.xy) if self.xy else None, "ct": self.ct,
                "effect": self.effect}

    def restore(self, s: dict, transition: int = 6) -> None:
        f: dict = {"transition": transition}
        if s.get("bri"):
            f["bri"] = s["bri"]
        if s.get("xy"):
            f["xy"] = tuple(s["xy"])
        elif s.get("ct"):
            f["ct"] = s["ct"]
        if s.get("effect") not in (None, self.NO_EFFECT, 0, "none"):
            f["effect"] = s["effect"]
        if s.get("on") is not None:
            f["on"] = s["on"]
        self.set(**f)

    def _record_write(self, started: float) -> None:
        self.last_write_ms = (time.perf_counter() - started) * 1000
        self._write_times.append(time.monotonic())

    def write_rate(self, window: float = 2.0) -> float:
        now = time.monotonic()
        return sum(1 for t in self._write_times if now - t < window) / window

    def snapshot(self) -> dict:
        if self.xy:
            mode, rgb = "xy", P.xy_to_rgb(*self.xy)
        elif self.ct:
            mode, rgb = "ct", P.kelvin_to_rgb(P.mireds_to_kelvin(self.ct))
        else:
            mode, rgb = None, (255, 200, 140)
        return {
            "address": self.address,
            "kind": self.kind,
            "name": self.name,
            "model": self.model,
            "firmware": self.firmware,
            "status": self.status,
            "error": self.error,
            "on": self.on,
            "bri": self.bri,
            "ct": self.ct,
            "kelvin": P.mireds_to_kelvin(self.ct) if self.ct else None,
            "xy": list(self.xy) if self.xy else None,
            "mode": mode,
            "rgb": list(rgb),
            "effect": self.effect_name(),
            "effect_speed": self.effect_speed,
            "caps": self.caps(),
            "write_rate": round(self.write_rate(), 1),
            "write_ms": round(self.last_write_ms, 1) if self.last_write_ms is not None else None,
        }


def split_host(host: str, default_port: int) -> tuple[str, int]:
    host = host.strip().removeprefix("http://").removeprefix("https://").rstrip("/")
    if host.count(":") == 1:
        h, p = host.split(":")
        return h, int(p)
    return host, default_port


class NetLight(BaseLight):
    """A light reached over the LAN (HTTP/UDP). There's no link to hold, so "connected"
    means "answered the last probe". One writer sends the newest merged command, never
    faster than `max_rate`, and re-probes every `probe_every` seconds."""

    max_rate = 15.0
    probe_every = 30.0
    mdns_type: str | None = None  # zeroconf service type for discovery, e.g. "_wled._tcp.local."
    default_port = 80
    by_address = True  # False for lights only found by discovery (USB): left out of "Add by address"

    def __init__(self, mgr: Manager, cfg: dict):
        super().__init__(mgr, cfg["id"], cfg.get("name"), cfg.get("model"))
        self.cfg = dict(cfg)
        self.host, self.port = cfg.get("host", ""), int(cfg.get("port") or self.default_port)
        self._task: asyncio.Task | None = None
        self._kick = asyncio.Event()

    # ---- backend API
    async def probe(self) -> None:
        """Read state (and name/model/caps) from the device; raise if unreachable."""
        raise NotImplementedError

    async def send(self, cmd: dict) -> None:
        raise NotImplementedError

    async def shutdown(self) -> None:
        """Release any sockets/sessions."""

    @classmethod
    async def from_mdns(cls, mgr: Manager, host: str, port: int, props: dict) -> list[dict]:
        return []

    @classmethod
    async def discover(cls, mgr: Manager, timeout: float) -> list[dict]:
        """Discovery that isn't mDNS (UDP broadcast etc.)."""
        return []

    @classmethod
    async def from_host(cls, mgr: Manager, host: str, **extra) -> list[dict]:
        """Manual add: check a host and return candidates."""
        raise NotImplementedError

    @classmethod
    async def setup(cls, mgr: Manager, cand: dict, **extra) -> list[dict]:
        """Turn a candidate into stored configs (pairing happens here). Default: as-is."""
        return [{k: v for k, v in cand.items() if k not in ("known", "pair", "hint")}]

    # ---- plumbing
    def config(self) -> dict:
        return {**self.cfg, "name": self.name, "model": self.model}

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name=f"{self.kind}-{self.address}")

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None
        with contextlib.suppress(Exception):
            await self.shutdown()

    def connect(self) -> None:
        super().connect()
        if not self.connected:
            self._kick.set()

    def reconnect(self) -> None:
        super().connect()
        self._kick.set()

    async def _run(self) -> None:
        backoff = 2.0
        while True:
            if self.status != "connected":
                self._set_status("connecting")
            try:
                await self.probe()
                self.error = None
                self._set_status("connected")
                backoff = 2.0
                await self._serve()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                self.error = describe(e)
                log.warning("%s (%s): %s", self.name, self.kind, self.error)
                self._set_status("offline")
            self._kick.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._kick.wait(), backoff)
            backoff = min(backoff * 2, 60.0)

    async def _serve(self) -> None:
        next_probe = time.monotonic() + self.probe_every
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), max(0.05, next_probe - time.monotonic()))
            except asyncio.TimeoutError:
                await self.probe()
                self._mgr.changed()
                next_probe = time.monotonic() + self.probe_every
                continue
            self._wake.clear()
            if not self._pending:
                continue
            cmd, self._pending = self._pending, {}
            t0 = time.perf_counter()
            await self.send(cmd)
            self._record_write(t0)
            gap = 1.0 / self.max_rate - (time.perf_counter() - t0)
            if gap > 0:
                await asyncio.sleep(gap)

    def caps(self) -> dict:
        return {**super().caps(), "host": self.host, "rename": True}

    async def rename(self, name: str) -> None:
        """Network lights get a Glowbo-side name (most can't store one on the device)."""
        name = name.strip()[:40]
        if not name:
            raise ValueError("name can't be empty")
        self.name = name
        self.cfg["renamed"] = True
        self._mgr.save()
        self._mgr.changed()


def bri_to(scale_max: float, bri: float, minimum: float = 0) -> int:
    """Glowbo brightness (1-254) -> a device's 0..scale_max."""
    return int(max(minimum, round(P.clamp_bri(bri) / 254 * scale_max)))


def bri_from(value: float, scale_max: float) -> int:
    return P.clamp_bri(value / scale_max * 254) if value else 1


def colour_rgb(cmd: dict, bri: float | None = None) -> tuple[int, int, int] | None:
    """The RGB to show for a command: its colour, or the white temperature as RGB,
    optionally scaled by brightness (for devices with no brightness of their own)."""
    if "rgb" in cmd:
        rgb = cmd["rgb"]
    elif "ct" in cmd:
        rgb = P.kelvin_to_rgb(P.mireds_to_kelvin(cmd["ct"]))
    else:
        return None
    s = (P.clamp_bri(bri) / 254) if bri is not None else 1.0
    return tuple(int(round(max(0.0, min(255.0, c * s)))) for c in rgb)  # type: ignore[return-value]
