"""Cues: short, camera-bright light moments fired by other apps.

Subs, donations, raids, a StarCraft nuke, a win: anything that can call a URL (Streamer.bot,
Stream Deck, OBS, a game integration) can trigger one:

    GET  /api/cue/sub?color=9146ff
    POST /api/cue  {"cue": "nuke", "lights": "all", "intensity": 1}

A cue plays over whatever is running (a mood, screen or music sync pauses for it), then
hands the room back; if nothing was running, every light is restored exactly.
Bursts (a sub bomb) are merged instead of strobing for minutes.

Like moods, each cue is a pure function of time: frame(t, i, n, params) -> (rgb, level 0..1,
sharp). "sharp" frames snap (a flash); the rest glide.
"""

from __future__ import annotations

import asyncio
import colorsys
import logging
import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .moods import clamp, ease, noise

if TYPE_CHECKING:
    from .manager import Manager

log = logging.getLogger("glowbo.cues")

TWITCH = (145, 70, 255)
GOLD = (255, 186, 40)
WHITE = (255, 255, 255)
RED = (255, 24, 16)
GREEN = (40, 255, 90)
CYAN = (0, 215, 255)
WARM_WHITE = (255, 214, 170)


def bump(x: float) -> float:
    return math.sin(math.pi * x) ** 2 if 0.0 <= x <= 1.0 else 0.0


def spike(t: float, at: float, width: float) -> float:
    return math.exp(-(((t - at) / width) ** 2))


def hue(h: float) -> tuple[float, float, float]:
    r, g, b = colorsys.hsv_to_rgb(h % 1.0, 1.0, 1.0)
    return (r * 255, g * 255, b * 255)


def mix(a, b, f: float):
    return tuple(a[k] + (b[k] - a[k]) * clamp(f) for k in range(3))


def pulses(t: float, count: int, period: float, duty: float = 0.7) -> tuple[float, bool]:
    """Envelope of `count` pulses, and whether we're at the sharp start of one."""
    k = math.floor(t / period)
    if k < 0 or k >= count:
        return 0.0, False
    x = (t - k * period) / (period * duty)
    return (bump(x) if x <= 1 else 0.0), x < 0.12


Frame = tuple[tuple[float, float, float], float, bool]


@dataclass
class Cue:
    id: str
    name: str
    desc: str
    seconds: float
    fn: Callable[[float, int, int, dict], Frame]
    colour: tuple | None = None  # default colour, overridable with ?color=
    tags: tuple[str, ...] = ()
    length: Callable[[dict], float] | None = field(default=None, repr=False)

    def duration(self, p: dict) -> float:
        return self.length(p) if self.length else self.seconds

    def frame(self, t: float, i: int, n: int, p: dict) -> Frame:
        return self.fn(t, i, n, {**p, "color": p.get("color") or self.colour})


# ------------------------------------------------------------------ the cues


def _flash(t, i, n, p):
    lv = max(spike(t, 0.12, 0.07), spike(t, 0.5, 0.07))
    return p["color"], 0.04 + 0.96 * lv, t < 0.7


def _ping(t, i, n, p):
    return p["color"], 0.2 + 0.8 * bump(t / 0.9), False


def _follow(t, i, n, p):
    return p["color"], 0.12 + 0.88 * bump(t / 2.5 - i * 0.06), False


def _sub(t, i, n, p):
    times = int(p.get("times") or 3)
    env, sharp = pulses(t, times, 0.85)
    tail = times * 0.85
    if t < tail:
        return mix(p["color"], WHITE, 0.25 * env), 0.08 + 0.92 * env, sharp
    sparkle = 0.65 + 0.35 * noise(t * 7 + i * 3.1, 41 + i)
    fade = 1 - ease((t - tail) / 1.4)
    return p["color"], sparkle * fade, False


def _dono(t, i, n, p):
    if t < 0.9:  # white-gold double pop
        lv = max(spike(t, 0.1, 0.06), spike(t, 0.45, 0.07))
        return mix(WHITE, p["color"], t / 0.9), 0.1 + 0.9 * lv, True
    shimmer = 0.6 + 0.4 * noise(t * 9 + i * 2.3, 77 + i)
    fade = 1 - ease((t - 3.8) / 1.2) if t > 3.8 else 1.0
    return mix(p["color"], WHITE, 0.25 * (shimmer - 0.6) / 0.4), shimmer * fade, False


def _bits(t, i, n, p):
    pop = max(spike(t, 0.1, 0.08), spike(t, 1.4, 0.08), spike(t, 2.7, 0.08))
    return hue(t * 0.75 + i / max(n, 1)), 0.55 + 0.45 * pop, pop > 0.6


def _raid(t, i, n, p):
    step = math.floor(t * 5)
    on = (step % max(n, 2)) == (i % max(n, 2))
    fade = 1 - ease((t - 5.0) / 1.0) if t > 5 else 1.0
    return hue(step * 0.13 + i * 0.5), (1.0 if on else 0.12) * fade, True


def _hype(t, i, n, p):
    if t >= 7.4:  # the train arrives
        lv = spike(t, 7.5, 0.1) + 0.35 * (1 - ease((t - 7.5) / 0.5))
        return WHITE, clamp(lv), t < 7.7
    period = 1.0 - 0.7 * (t / 7.4)  # pulses speed up
    phase = (t / period) % 1.0
    col = mix(mix(RED, (255, 120, 0), t / 4), (255, 230, 40), (t - 4) / 3.4)
    return col, 0.15 + 0.85 * bump(phase / 0.7) if phase < 0.7 else 0.15, phase < 0.08


def _win(t, i, n, p):
    if t < 0.6:
        return mix(WHITE, p["color"], t / 0.6), 1.0, t < 0.2
    gold_in = ease((t - 0.6) / 1.2)
    fade = 1 - ease((t - 3.8) / 1.2) if t > 3.8 else 1.0
    return mix(p["color"], GOLD, gold_in), (0.7 + 0.3 * noise(t * 3 + i, 9)) * fade, False


def _loss(t, i, n, p):
    if t < 0.5:
        return p["color"], 1.0 - 0.3 * (t / 0.5), t < 0.15
    return mix(p["color"], (120, 0, 30), (t - 0.5) / 3), 0.7 * (1 - ease((t - 0.5) / 3.5)) + 0.05, False


def _nuke(t, i, n, p):
    if t < 6.0:  # "Nuclear launch detected": red pulses, faster and faster
        period = 1.2 - 0.85 * (t / 6.0)
        phase = (t / period) % 1.0
        lv = bump(phase / 0.6) if phase < 0.6 else 0.0
        return p["color"], 0.06 + 0.94 * lv, phase < 0.06
    lv = spike(t, 6.15, 0.08) + 0.6 * (1 - ease((t - 6.2) / 1.0))
    return mix(WHITE, (255, 140, 60), (t - 6.15) / 1.0), clamp(lv), t < 6.4


def _gg(t, i, n, p):
    wave = hue(t * 0.35 + i / max(n, 1))
    glitter = 0.75 + 0.25 * noise(t * 8 + i * 4.7, 13 + i)
    fade = 1 - ease((t - 4.0) / 1.0) if t > 4.0 else 1.0
    return mix(wave, GOLD, 0.2), glitter * fade, False


def _countdown(t, i, n, p):
    if t < 3.0:
        k = math.floor(t)
        return WHITE, (0.25 + 0.25 * k) * bump((t - k) / 0.6) if (t - k) < 0.6 else 0.04, (t - k) < 0.06
    return p["color"], clamp(1.0 - 0.5 * ease((t - 3.4) / 0.6)), t < 3.15


def _alarm(t, i, n, p):
    env, sharp = pulses(t, 4, 0.75, 0.6)
    return p["color"], 0.05 + 0.95 * env, sharp


def _spotlight(t, i, n, p):
    secs = float(p.get("seconds") or 10)
    lv = min(ease(t / 0.6), 1 - ease((t - (secs - 0.8)) / 0.8)) if t > secs - 0.8 else ease(t / 0.6)
    return p["color"], max(0.05, lv), False


def _custom(t, i, n, p):
    env, sharp = pulses(t, int(p.get("times") or 3), 0.8)
    return p["color"], 0.06 + 0.94 * env, sharp


CUE_LIST: list[Cue] = [
    Cue("sub", "Sub", "Three bright pulses in Twitch purple, then a sparkle.", 4.0, _sub, TWITCH,
        length=lambda p: int(p.get("times") or 3) * 0.85 + 1.4),
    Cue("follow", "Follow", "One soft cyan swell. Noticeable, never jarring.", 2.5, _follow, CYAN),
    Cue("dono", "Donation", "A white-gold double pop, then shimmering gold.", 5.0, _dono, GOLD),
    Cue("bits", "Bits / cheer", "A rainbow sweep across the room with three pops.", 4.0, _bits),
    Cue("raid", "Raid", "Rainbow chase from light to light. Big energy.", 6.0, _raid, tags=("flashes",)),
    Cue("hype", "Hype train", "Pulses speed up red to orange to yellow, then a white burst.", 8.0, _hype,
        tags=("flashes",)),
    Cue("win", "Victory", "A white burst into green, settling into gold.", 5.0, _win, GREEN),
    Cue("loss", "Defeat", "A red hit that slowly bleeds out to dark.", 4.0, _loss, RED),
    Cue("nuke", "Nuclear launch", "Red pulses that speed up and up... then the flash.", 7.4, _nuke, RED,
        tags=("flashes",)),
    Cue("gg", "GG", "A rainbow wave with gold glitter. Good game.", 5.0, _gg),
    Cue("countdown", "Countdown", "3, 2, 1, then go: for stream starts and big moments.", 4.0, _countdown, GREEN),
    Cue("alarm", "Alarm", "Four red pulses. For 'something needs attention'.", 3.0, _alarm, RED, tags=("flashes",)),
    Cue("flash", "Flash", "A quick double flash. Use sparingly.", 1.0, _flash, WHITE, tags=("flashes",)),
    Cue("ping", "Ping", "A tiny blink, e.g. for a chat message.", 0.9, _ping, CYAN),
    Cue("spotlight", "Spotlight", "Bright neutral white for a while (default 10 s), for the camera.", 10.0,
        _spotlight, WARM_WHITE, length=lambda p: float(p.get("seconds") or 10)),
    Cue("custom", "Custom pulses", "Pulses in any colour: ?color=ff00ff&times=4.", 2.8, _custom, TWITCH,
        length=lambda p: int(p.get("times") or 3) * 0.8 + 0.4),
]
CUES = {c.id: c for c in CUE_LIST}
ALIASES = {"subscribe": "sub", "subscription": "sub", "resub": "sub", "giftsub": "sub", "donation": "dono",
           "tip": "dono", "cheer": "bits", "victory": "win", "defeat": "loss", "hypetrain": "hype",
           "nuclear": "nuke", "go": "countdown"}


def parse_colour(v) -> tuple[int, int, int] | None:
    if v is None or v == "":
        return None
    if isinstance(v, (list, tuple)) and len(v) >= 3:
        return tuple(int(clamp(float(c), 0, 255)) for c in v[:3])  # type: ignore[return-value]
    s = str(v).strip().lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    if len(s) != 6:
        raise ValueError(f"colour {v!r}: use hex like ff00ff")
    return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)


def catalog(fps: int = 12) -> list[dict]:
    out = []
    for c in CUE_LIST:
        frames = []
        dur = c.duration({})
        for k in range(int(dur * fps) + 1):
            row = []
            for i in range(2):
                rgb, lv, _ = c.frame(k / fps, i, 2, {})
                peak = max(rgb) or 1
                s = (0.12 + 0.88 * lv) / peak
                row.append("%02x%02x%02x" % tuple(int(clamp(ch * s) * 255) for ch in rgb))
            frames.append(row)
        out.append({"id": c.id, "name": c.name, "desc": c.desc, "seconds": round(dur, 2), "tags": list(c.tags),
                    "fps": fps, "frames": frames})
    return out


# ------------------------------------------------------------------ the runner


class CueRunner:
    MAX_QUEUE = 6

    def __init__(self, mgr: Manager):
        self.mgr = mgr
        self.queue: deque[dict] = deque()
        self.playing: dict | None = None
        self.history: deque[dict] = deque(maxlen=12)
        self._task: asyncio.Task | None = None

    def play(self, cue: str, lights="all", color=None, times=None, intensity=1.0, seconds=None,
             source: str = "api") -> dict:
        cid = ALIASES.get(str(cue).lower(), str(cue).lower())
        if cid not in CUES:
            raise ValueError(f"unknown cue {cue!r}; try: {', '.join(CUES)}")
        params = {"color": parse_colour(color), "times": max(1, min(20, int(times))) if times else None,
                  "seconds": min(120.0, float(seconds)) if seconds else None}
        item = {"cue": cid, "lights": lights, "params": params, "intensity": clamp(float(intensity or 1), 0.1, 1.0),
                "count": 1, "source": source, "at": time.time()}
        for queued in self.queue:  # a sub bomb: merge into the waiting one instead of queueing 50
            if queued["cue"] == cid and queued["lights"] == lights and queued["params"] == params:
                queued["count"] += 1
                return {"queued": True, "merged": True, "position": list(self.queue).index(queued) + 1}
        if len(self.queue) >= self.MAX_QUEUE:
            return {"queued": False, "reason": "queue full"}
        self.queue.append(item)
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._worker(), name="cues")
        self.mgr.changed()
        return {"queued": True, "position": len(self.queue) + (1 if self.playing else 0)}

    def snapshot(self) -> dict:
        p = self.playing
        return {"playing": {"cue": p["cue"], "name": CUES[p["cue"]].name, "count": p["count"]} if p else None,
                "queued": [q["cue"] for q in self.queue],
                "recent": [{"cue": h["cue"], "at": h["at"], "source": h["source"]} for h in self.history]}

    async def _worker(self) -> None:
        while self.queue:
            item = self.queue.popleft()
            try:
                await self._play(item)
            except Exception:  # noqa: BLE001
                log.exception("cue %s failed", item["cue"])

    async def _play(self, item: dict) -> None:
        cue = CUES[item["cue"]]
        lights = self.mgr.targets(item["lights"])
        if not lights:
            return
        sleepy = [l for l in lights if not l.connected]
        if sleepy:  # wake released Bluetooth bulbs first so the alert isn't missed
            await asyncio.wait({asyncio.ensure_future(l.ensure_connected(3.0)) for l in sleepy}, timeout=3.5)
        saved = {l.address: l.capture() for l in lights}
        self.playing = item
        self.history.appendleft(item)
        self.mgr.overlay = True
        self.mgr.changed()
        log.info("cue %s (x%d, from %s)", cue.id, item["count"], item["source"])
        params, n = item["params"], len(lights)
        repeat = min(item["count"], 3)  # merged bursts play a little longer, never forever
        total = cue.duration(params) * repeat
        start = time.monotonic()
        try:
            while (elapsed := time.monotonic() - start) < total:
                t = elapsed % cue.duration(params)
                for i, light in enumerate(lights):
                    rgb, level, sharp = cue.frame(t, i, n, params)
                    light.set(on=True, rgb=rgb, bri=1 + 253 * clamp(level * item["intensity"]),
                              transition=0 if sharp else 1)
                await asyncio.sleep(1 / 15)
        finally:
            self.mgr.overlay = False
            self.playing = None
            if self.mgr.active_sync:
                self.mgr.resync()  # the running mood/sync takes the room back on its next frame
            else:
                for light in lights:
                    light.restore(saved[light.address], transition=5)
            self.mgr.changed()

