"""Mood runner: plays a mood from moods.py on the bulbs, and can let music conduct it.

Each tick computes every light's frame and sends it with a transition about as long as
the gap to the next tick, so the bulb glides between updates. A mood plays its score
from the top (a fresh lap each time), and the snapshot names the current movement.
Slow moods tick 2-4 times a second per bulb, which is almost nothing for the radio.
Extras: speed and brightness, shuffle (a new mood every N minutes, crossfaded over
3 s) and a sleep timer (eases the room down to dark, then switches the lights off).

React to music (opts.music = subtle | groove | party) turns any mood into a themed
music session. The mood listens to whatever the PC plays (the same WASAPI loopback as
music sync, no microphone) and the music conducts it:
- how loud the last few seconds have been picks the movement: quiet passages drift
  into the calm movements, choruses bloom into the big ones, and a change of movement
  waits for a beat to land on;
- each light breathes with its band (bass, mid or treble, the same map as music sync);
- beats swell the room towards the mood's accent colour; hi-hats leave a glint;
- the music's drive hurries the mood's motion a little, or lets it linger.
The mood's own colours, shading and choreography stay in charge, so it still looks
like the mood, never like a strobe. After a few seconds of silence the music hands
the room back and the mood plays on by itself.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import random
import time
from typing import TYPE_CHECKING

from .. import protocol as P
from ..moods import MOODS, clamp, ease, fading, from_oklab, to_oklab
from .music import AudioListener

if TYPE_CHECKING:
    from ..manager import Manager

log = logging.getLogger("glowbo.mood")

DEFAULT_OPTS = {"mood": "aurora", "speed": 1.0, "brightness": 1.0, "shuffle_min": 0, "sleep_min": 0,
                "music": "off"}
LIMITS = {"speed": (0.25, 3.0), "brightness": (0.15, 1.0), "shuffle_min": (0, 240), "sleep_min": (0, 240)}
CROSSFADE_S = 3.0
NO_SHUFFLE = {"flashes", "guide"}  # never landed on by shuffle / surprise

# How hard the music leans on the mood. floor: a light's level with its band silent
# (relative); hit: how far a beat lifts the room; mix: how far a beat tints it towards
# the accent colour; decay: a beat's fade (s); tempo: how much the drive hurries or
# slows the motion; glint: hi-hat glints.
MUSIC = {
    "subtle": dict(floor=0.78, hit=0.3, mix=0.15, decay=0.5, tempo=0.3, glint=0.0),
    "groove": dict(floor=0.5, hit=0.55, mix=0.3, decay=0.38, tempo=0.55, glint=0.45),
    "party": dict(floor=0.25, hit=0.85, mix=0.45, decay=0.3, tempo=0.8, glint=0.8),
}
MUSIC_RATE = 16.0  # ticks per second while the music steers (a beat also wakes the loop)
MIN_DWELL = 20.0  # mood seconds in a movement before the music may change it
SILENCE_S = 3.0  # this long without sound and the mood plays on by itself
NO_MUSIC = {"guide"}  # breathing guides keep their own pace


class MoodSync:
    name = "mood"

    def __init__(self, mgr: Manager):
        self.mgr = mgr
        self.opts = dict(DEFAULT_OPTS)
        self.running = False
        self.error: str | None = None
        self.device: str | None = None
        self._task: asyncio.Task | None = None
        self._t = 0.0
        self._sent: dict[str, tuple] = {}
        self._fade_until = 0.0
        self._sleep_started: float | None = None
        self._next_shuffle: float | None = None
        self._listener: AudioListener | None = None
        self._wake = asyncio.Event()
        self._reset_music()

    def _reset_music(self) -> None:
        self._band_env = {"bass": 0.0, "mid": 0.0, "treble": 0.0}
        self._audio_t = 0.0
        self._heard = -1e9
        self._amt = 0.0  # 0..1: how much the music is steering right now
        self._drive = 0.45  # loudness over ~1.5 s
        self._energy = 0.0  # loudness over ~5 s ...
        self._energy_slow = 0.0  # ... against the last ~45 s
        self._beat_at = -1e9
        self._beats = 0
        self._glint_at = -1e9
        self._fade = 1.0  # how far the current frame is dimmed by a colour change (moods.fading)
        self._glint_light = 0
        self._treble_avg = 0.0
        self._sec: int | None = None  # the movement the music picked (None: follow the score)
        self._sec_since = 0.0
        self._lap = 0
        self._prev: tuple | None = None  # (movement, since, lap) being faded out
        self._fade_t0 = 0.0
        self._fade_dur = 1.0
        self._pending: int | None = None
        self._pending_at = 0.0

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
            elif k == "music":
                if v in ("off", *MUSIC) and v != self.opts["music"]:
                    self.opts["music"] = v
                    self._fade_until = time.monotonic() + CROSSFADE_S
                    self._sec = None
                    self._listen()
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
            self._sec = self._prev = self._pending = None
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
        movement = None
        if self.running and mood.loop:
            if self._sec is not None and self._sec < len(mood._sections):
                s = mood._sections[self._sec]
                movement = {"index": self._sec + 1, "count": len(mood._sections), "name": s.name,
                            "left_s": max(0, round(s.dur - (self._t - self._sec_since))),
                            "conducted": self._amt > 0.5}
            else:
                movement = mood.movement_at(self._t)
        return {
            "running": self.running,
            "opts": self.opts,
            "current": {"id": mood.id, "name": mood.name, "cat": mood.cat, "tags": list(mood.tags)},
            "movement": movement,
            "music": {"listening": self._listener is not None, "hearing": now - self._heard < SILENCE_S,
                      "steer": round(self._amt, 2), "device": self.device,
                      "available": not set(mood.tags) & NO_MUSIC},
            "sleep_left_s": sleep_left,
            "shuffle_in_s": round(self._next_shuffle - now) if self.running and self._next_shuffle else None,
            "error": self.error,
        }

    # ------------------------------------------------------------ music in

    def sensitivity(self) -> float:
        return self.mgr.music.opts["sensitivity"]  # one beat sensitivity, set in the Music panel

    def _listen(self) -> None:
        """Start or stop the audio listener to match the options."""
        want = self.running and self.opts["music"] != "off"
        if want and self._listener is None:
            self._reset_music()
            self._listener = AudioListener(self, asyncio.get_running_loop())
            self._listener.start()
        elif not want and self._listener is not None:
            listener, self._listener = self._listener, None
            listener.stop_evt.set()  # the thread winds down on its own
            self._sec = self._prev = self._pending = None

    def _on_error(self, msg: str) -> None:
        log.warning("mood: music listener stopped: %s", msg)
        self.error = f"Can't hear the music: {msg}"
        self._listener = None
        self.mgr.changed()

    def _on_audio(self, feat: dict, now: float | None = None) -> None:
        """One analysis block (~21 ms) from the listener: update the envelopes."""
        now = time.monotonic() if now is None else now
        dt = clamp(now - self._audio_t, 0.001, 0.2) if self._audio_t else 0.021
        self._audio_t = now
        lv = feat["levels"]
        if feat["rms"] > 1e-3:
            if now - self._heard > SILENCE_S:  # sound after silence: a new song, measure afresh
                self._energy = self._energy_slow = feat["rms"]
            self._heard = now
        for b, v in lv.items():
            e = self._band_env.get(b, 0.0)
            self._band_env[b] = v if v > e else e + (v - e) * (1 - math.exp(-dt / 0.25))
        loud = 0.5 * lv["bass"] + 0.3 * lv["mid"] + 0.2 * lv["treble"]
        self._drive += (loud - self._drive) * (1 - math.exp(-dt / 1.5))
        self._energy += (feat["rms"] - self._energy) * (1 - math.exp(-dt / 5.0))
        self._energy_slow += (feat["rms"] - self._energy_slow) * (1 - math.exp(-dt / 45.0))
        if feat["beat"]:
            self._beat_at = now
            self._beats += 1
            self._wake.set()
        tr = lv["treble"]
        if tr > 0.55 and tr > self._treble_avg * 1.7 and now - self._glint_at > 0.3:
            self._glint_at = now
            self._glint_light = random.randrange(1 << 16)
        self._treble_avg += (tr - self._treble_avg) * (1 - math.exp(-dt / 0.8))

    def _section_energy(self) -> float:
        """0..1: how big this part of the song is: the last few seconds against the last
        minute or so, on a log scale (twice as loud is a chorus, half as loud a bridge).
        0.5 means about as loud as the song has been."""
        if self._energy_slow < 1e-5:
            return 0.5
        return clamp(0.5 + math.log2(max(self._energy, 1e-5) / self._energy_slow) / 2.5)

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
        self._listen()
        self._task = asyncio.create_task(self._run(), name="mood")
        log.info("mood %s started (music: %s)", self.opts["mood"], self.opts["music"])
        self.mgr.changed()

    async def stop(self) -> None:
        if not self.running and not self._task:
            return
        self.running = False
        listener = self._listener
        self._listen()
        task, self._task = self._task, None
        if task and task is not asyncio.current_task():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if listener:
            await asyncio.to_thread(listener.join, 2.0)
        log.info("mood stopped")
        self.mgr.changed()

    def _music(self, mood) -> dict | None:
        if self._listener is None or set(mood.tags) & NO_MUSIC:
            return None
        return MUSIC.get(self.opts["music"])

    def _advance(self, now: float, dt: float, mood) -> None:
        """Move the mood's clock on, hurried or slowed by the music's drive."""
        music = self._music(mood)
        target = 1.0 if music and now - self._heard < SILENCE_S else 0.0
        tau = 0.8 if target > self._amt else 2.0  # in quickly, out gently
        self._amt += (target - self._amt) * (1 - math.exp(-dt / tau))
        tempo = 1.0
        if music:
            tempo = clamp(1.0 + self._amt * music["tempo"] * (self._drive - 0.45) * 1.6, 0.7, 1.45)
        self._t += dt * self.opts["speed"] * tempo

    def _conduct(self, mood, now: float) -> None:
        """With the music on: choose the movement. While the music is steering, the
        section's loudness picks the movement closest in energy (after a minimum stay,
        landing the change on a beat). In silence, the score plays on in order."""
        n = len(mood._sections)
        if self._sec is None or self._sec >= n:
            self._sec, local = mood.locate(self._t)
            self._sec_since = self._t - local
            self._prev = self._pending = None
            return
        local = self._t - self._sec_since
        dur = mood._sections[self._sec].dur
        if self._amt > 0.5 and n > 1:
            want = 0.2 + 0.7 * self._section_energy()
            if self._pending is None and local >= MIN_DWELL:
                if abs(mood.section_energy(self._sec) - want) > 0.15 or local > dur * 1.5:
                    order = sorted((j for j in range(n) if j != self._sec),
                                   key=lambda j: (round(abs(mood.section_energy(j) - want), 2), (j - self._sec) % n))
                    self._pending, self._pending_at = order[0], now
            if self._pending is not None and (now - self._beat_at < 0.15 or now - self._pending_at > 4.0):
                self._switch(self._pending, 4.0)
        else:
            self._pending = None
            if local >= dur:
                self._switch((self._sec + 1) % n, mood._sections[self._sec].trans)

    def _switch(self, k: int, fade: float) -> None:
        self._prev = (self._sec, self._sec_since, self._lap)
        self._sec, self._sec_since = k, self._t
        self._lap += 1
        self._fade_t0, self._fade_dur = self._t, max(fade, 1.0)
        self._pending = None

    def _frame(self, mood, i: int, n: int):
        if self._sec is None:
            out = mood.frame(self._t, i, n)
            self._fade = fading()
            return out
        rgb, level, sharp = mood.section_frame(self._sec, self._t, self._t - self._sec_since, self._lap, i, n)
        self._fade = fading()
        if self._prev is not None:
            f = (self._t - self._fade_t0) / self._fade_dur
            if f >= 1.0:
                self._prev = None
            else:
                k, since, lap = self._prev
                r2, l2, s2 = mood.section_frame(k, self._t, self._t - since, lap, i, n)
                self._fade = min(self._fade, fading())
                cur, cur_since, cur_lap = self._sec, self._sec_since, self._lap
                x = mood.handover(("music", k, since, lap, cur, cur_since, i, n),
                                  lambda tt: mood.section_frame(k, tt, tt - since, lap, i, n),
                                  lambda tt: mood.section_frame(cur, tt, tt - cur_since, cur_lap, i, n),
                                  self._fade_t0, self._fade_dur)
                rgb, level = mood.crossfade(r2, l2, rgb, level, ease(f), x)
                self._fade = min(self._fade, fading())
                sharp = sharp or s2
        return rgb, level, sharp

    def _tick(self, now: float, dim: float = 1.0) -> float:
        """Compute and send one frame per light; returns the time until the next tick."""
        mood = MOODS[self.opts["mood"]]
        music = self._music(mood)
        if music and mood.loop:
            self._conduct(mood, now)
        elif self._sec is not None:
            self._sec = self._prev = None
        amt = self._amt if music else 0.0
        steering = amt > 0.05
        rate = MUSIC_RATE if music else mood.rate
        fading = now < self._fade_until
        glide = max(1, round(10 / rate))  # transition units are 100 ms
        bands = self.mgr.music.band_map() if steering else {}
        accent = to_oklab(mood.accent_rgb()) if steering else None
        glint_lab = to_oklab(mood.glint_rgb()) if steering and music["glint"] else None
        lights = list(self.mgr.lights.values())
        n = len(lights)
        for i, light in enumerate(lights):
            rgb, level, sharp = self._frame(mood, i, n)
            if steering:
                rgb, level = self._dance(mood, music, amt, now, rgb, level, bands.get(light.address, "bass"),
                                         i, n, accent, glint_lab)
            xy = P.rgb_to_xy(*rgb)
            bri = 1 + 253 * clamp(level * self.opts["brightness"] * dim)
            prev = self._sent.get(light.address)
            if (prev and not sharp and not fading and abs(prev[0][0] - xy[0]) < 0.002
                    and abs(prev[0][1] - xy[1]) < 0.002 and abs(prev[1] - bri) < 1.0):
                continue  # no visible change: leave the radio alone
            self._sent[light.address] = (xy, bri)
            trans = round(CROSSFADE_S * 10) if fading else (0 if sharp else glide)
            light.set(xy=xy, rgb=rgb, bri=bri, transition=trans)
        return 1.0 / rate

    def _dance(self, mood, music: dict, amt: float, now: float, rgb, level: float, band: str, i: int, n: int,
               accent, glint_lab):
        """The music's layer over one light's frame: its band's pulse, the section's size,
        beat swells and hi-hat glints. All of it scales with `amt`. Beats and glints only
        lean towards the accent along the mood's own shades (the vibe rule); a light that
        is a far-off colour just brightens."""
        floor = music["floor"]
        # where a beat lands, relative to the mood; a light dimmed far below the mood's usual
        # level is mid-fade between two colours, and a beat doesn't lift that into view
        peak = level + (min(1.0, max(level * 2.2, level + 0.25)) - level) * self._fade
        level *= 1.0 - amt * music["hit"] * 0.45  # headroom, so beats show even on bright moods
        pulse = (floor + (1 - floor) * self._band_env.get(band, 0.0)) / (floor + (1 - floor) * 0.55)
        level *= 1.0 + amt * (pulse - 1.0)
        level *= 1.0 + amt * 0.3 * (self._section_energy() - 0.5)
        lab = None
        since = now - self._beat_at
        if since < 2.0:
            h = math.exp(-since / music["decay"]) * music["hit"] * amt
            if h > 0.01:
                lab = mood._toward(to_oklab(rgb), accent, music["mix"] * h / music["hit"])
                level += (max(peak, level) - level) * h
        if glint_lab is not None and i == self._glint_light % n:
            g = now - self._glint_at
            if g < 1.0:
                e = math.exp(-g / 0.25) * music["glint"] * amt
                if e > 0.01:
                    lab = mood._toward(lab if lab is not None else to_oklab(rgb), glint_lab, 0.5 * e)
                    level += (1.0 - level) * 0.6 * e
        return (from_oklab(lab) if lab is not None else rgb), clamp(level, 0.01, 1.0)

    async def _run(self) -> None:
        last = time.monotonic()
        try:
            while self.running:
                now = time.monotonic()
                dt, last = now - last, now
                mood = MOODS[self.opts["mood"]]
                self._advance(now, dt, mood)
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

                interval = self._tick(now, dim)
                self.mgr.changed()
                self._wake.clear()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), timeout=interval)  # a beat wakes it early
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.exception("mood runner died")
            self.error = f"{type(e).__name__}: {e}"
            self.running = False
            self._listen()
            self.mgr.changed()

    async def _sleep_done(self) -> None:
        log.info("sleep timer finished: lights off")
        for light in self.mgr.lights.values():
            light.set(on=False, transition=50)
        self.opts["sleep_min"] = 0
        self.running = False
        self._listen()
        self._task = None
        self.mgr.end_sync_session()  # don't bring the old light state back later
        self.mgr.save()
        self.mgr.changed()
