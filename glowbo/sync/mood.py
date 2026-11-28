"""Mood runner: plays a mood from moods.py on the bulbs.

Each tick computes every light's frame and sends it with a transition about as long as
the gap to the next tick, so the bulb glides between updates. A mood plays its score
from the top (a fresh lap each time), and the snapshot names the current movement. Slow moods tick 2-4 times
a second per bulb, which is almost nothing for the radio. Extras: speed and brightness,
shuffle (a new mood every N minutes, crossfaded over 3 s) and a sleep timer (eases the
room down to dark, then switches the lights off).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import time
from typing import TYPE_CHECKING

from .. import protocol as P
from ..moods import MOODS, clamp, ease

if TYPE_CHECKING:
    from ..manager import Manager

log = logging.getLogger("glowbo.mood")

DEFAULT_OPTS = {"mood": "aurora", "speed": 1.0, "brightness": 1.0, "shuffle_min": 0, "sleep_min": 0}
LIMITS = {"speed": (0.25, 3.0), "brightness": (0.15, 1.0), "shuffle_min": (0, 240), "sleep_min": (0, 240)}
CROSSFADE_S = 3.0
NO_SHUFFLE = {"flashes", "guide"}  # never landed on by shuffle / surprise


class MoodSync:
    name = "mood"

    def __init__(self, mgr: Manager):
        self.mgr = mgr
        self.opts = dict(DEFAULT_OPTS)
        self.running = False
        self.error: str | None = None
        self._task: asyncio.Task | None = None
        self._t = 0.0
        self._sent: dict[str, tuple] = {}
        self._fade_until = 0.0
        self._sleep_started: float | None = None
        self._next_shuffle: float | None = None

    # ------------------------------------------------------------ config

    def load(self, data: dict) -> None:
        self.configure(data.get("opts"), save=False)

    def dump(self) -> dict:
        return {"opts": self.opts}

    def configure(self, opts: dict | None, save: bool = True) -> None:
        for k, v in (opts or {}).items():
            if k == "mood":
                if v in MOODS:
                    self.set_mood(v)
            elif k in LIMITS:
                lo, hi = LIMITS[k]
                cast = type(DEFAULT_OPTS[k])
                self.opts[k] = cast(min(hi, max(lo, cast(v))))
                if k == "sleep_min":
                    self._sleep_started = time.monotonic() if self.opts[k] and self.running else None
                if k == "shuffle_min":
                    self._arm_shuffle()
        if save and opts:
            self.mgr.save()
        self.mgr.changed()

    def set_mood(self, mood_id: str) -> None:
        if mood_id not in MOODS:
            raise ValueError(f"unknown mood {mood_id!r}")
        if mood_id != self.opts["mood"]:
            self._fade_until = time.monotonic() + CROSSFADE_S
            self._sent.clear()
            self._t = MOODS[mood_id].start_time()  # from the top of its score
        self.opts["mood"] = mood_id
        self._arm_shuffle()
        self.mgr.changed()

    def surprise(self) -> str:
        pool = [m for m in MOODS.values() if not set(m.tags) & NO_SHUFFLE and m.id != self.opts["mood"]]
        choice = random.choice(pool).id
        self.set_mood(choice)
        return choice

    def _arm_shuffle(self) -> None:
        minutes = self.opts["shuffle_min"]
        self._next_shuffle = time.monotonic() + minutes * 60 if minutes else None

    def snapshot(self) -> dict:
        now = time.monotonic()
        mood = MOODS[self.opts["mood"]]
        sleep_left = None
        if self.running and self.opts["sleep_min"] and self._sleep_started:
            sleep_left = max(0, round(self.opts["sleep_min"] * 60 - (now - self._sleep_started)))
        return {
            "running": self.running,
            "opts": self.opts,
            "current": {"id": mood.id, "name": mood.name, "cat": mood.cat, "tags": list(mood.tags)},
            "movement": mood.movement_at(self._t) if self.running else None,
            "sleep_left_s": sleep_left,
            "shuffle_in_s": round(self._next_shuffle - now) if self.running and self._next_shuffle else None,
            "error": self.error,
        }

    # ------------------------------------------------------------ run

    def start(self) -> None:
        if self.running:
            return
        self.running = True
        self.error = None
        self._sent.clear()
        self._t = MOODS[self.opts["mood"]].start_time()  # the top of its score, on a fresh lap
        self._fade_until = time.monotonic() + CROSSFADE_S
        self._sleep_started = time.monotonic() if self.opts["sleep_min"] else None
        self._arm_shuffle()
        self._task = asyncio.create_task(self._run(), name="mood")
        log.info("mood %s started", self.opts["mood"])
        self.mgr.changed()

    async def stop(self) -> None:
        if not self.running and not self._task:
            return
        self.running = False
        task, self._task = self._task, None
        if task and task is not asyncio.current_task():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        log.info("mood stopped")
        self.mgr.changed()

    async def _run(self) -> None:
        last = time.monotonic()
        try:
            while self.running:
                now = time.monotonic()
                self._t += (now - last) * self.opts["speed"]
                last = now
                mood = MOODS[self.opts["mood"]]
                if self.mgr.overlay:  # a cue has the room; keep time moving, send nothing
                    await asyncio.sleep(0.1)
                    continue

                dim = 1.0
                if self.opts["sleep_min"] and self._sleep_started:
                    total = self.opts["sleep_min"] * 60
                    left = total - (now - self._sleep_started)
                    if left <= 0:
                        await self._sleep_done()
                        return
                    dim = 1.0 - ease(1.0 - left / total)  # dusk: slow at first, then down to dark

                if self._next_shuffle and now >= self._next_shuffle:
                    log.info("shuffle -> %s", self.surprise())
                    mood = MOODS[self.opts["mood"]]

                fading = now < self._fade_until
                glide = max(1, round(10 / mood.rate))  # transition units are 100 ms
                lights = list(self.mgr.lights.values())
                for i, light in enumerate(lights):
                    rgb, level, sharp = mood.frame(self._t, i, len(lights))
                    xy = P.rgb_to_xy(*rgb)
                    bri = 1 + 253 * clamp(level * self.opts["brightness"] * dim)
                    prev = self._sent.get(light.address)
                    if (prev and not sharp and not fading and abs(prev[0][0] - xy[0]) < 0.002
                            and abs(prev[0][1] - xy[1]) < 0.002 and abs(prev[1] - bri) < 1.0):
                        continue  # no visible change: leave the radio alone
                    self._sent[light.address] = (xy, bri)
                    trans = round(CROSSFADE_S * 10) if fading else (0 if sharp else glide)
                    light.set(xy=xy, rgb=rgb, bri=bri, transition=trans)
                self.mgr.changed()
                await asyncio.sleep(1.0 / mood.rate)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.exception("mood runner died")
            self.error = f"{type(e).__name__}: {e}"
            self.running = False
            self.mgr.changed()

    async def _sleep_done(self) -> None:
        log.info("sleep timer finished: lights off")
        for light in self.mgr.lights.values():
            light.set(on=False, transition=50)
        self.opts["sleep_min"] = 0
        self.running = False
        self._task = None
        self.mgr.end_sync_session()  # don't bring the old light state back later
        self.mgr.save()
        self.mgr.changed()
