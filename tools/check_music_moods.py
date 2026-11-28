"""Offline check for moods that react to music: no sound card, no bulbs.

Plays a synthetic song into the mood runner (MoodSync) on two simulated lights, in
simulated time: 40 s of quiet verse, 60 s of loud chorus at 120 BPM with hi-hats, a
40 s quiet bridge, then 20 s of silence. Checks, for a few moods at each strength:
  - frames are valid and nothing snaps (beats glide over 100 ms, never cut);
  - beats are visible: the lights are brighter just after a beat than just before;
  - the music conducts: the chorus lands on a bigger movement than the verse or bridge;
  - silence hands the room back to the mood within a few seconds.

    python tools/check_music_moods.py
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from glowbo.moods import MOODS  # noqa: E402
from glowbo.sync import mood as M  # noqa: E402

TICK = 1.0 / M.MUSIC_RATE
BLOCK = 1024 / 48000  # one analysis block


class FakeLight:
    def __init__(self, addr: str):
        self.address = addr
        self.sent: list[dict] = []

    def set(self, **kw) -> None:
        self.sent.append(kw)


class FakeMusic:
    opts = {"sensitivity": 1.0}

    def __init__(self, lights):
        self.lights = lights

    def band_map(self):
        return {l.address: b for l, b in zip(self.lights, ("bass", "treble"))}


class FakeMgr:
    def __init__(self):
        self.lights = {a: FakeLight(a) for a in ("L0", "L1")}
        self.music = FakeMusic(list(self.lights.values()))
        self.overlay = None

    def changed(self):
        pass

    def save(self):
        pass


def song(t: float):
    """Synthetic analysis features at time t: (levels, beat?, rms)."""
    beat_now = (t % 0.5) < BLOCK  # 120 BPM
    if t < 40:  # quiet verse
        lv = 0.25 + 0.2 * math.exp(-(t % 0.5) / 0.15)
        return {"bass": lv, "mid": 0.3, "treble": 0.2}, beat_now and t % 1.0 < BLOCK, 0.03
    if t < 100:  # loud chorus, hats on the off-beat
        lv = 0.5 + 0.5 * math.exp(-(t % 0.5) / 0.12)
        hat = 0.95 if (t % 0.5) - 0.25 < BLOCK and (t % 0.5) >= 0.25 else 0.35
        return {"bass": lv, "mid": 0.7, "treble": hat}, beat_now, 0.2
    if t < 140:  # quiet bridge
        return {"bass": 0.2, "mid": 0.35, "treble": 0.15}, False, 0.025
    return {"bass": 0.0, "mid": 0.0, "treble": 0.0}, False, 0.0


def run(mood_id: str, strength: str) -> list[str]:
    mgr = FakeMgr()
    ms = M.MoodSync(mgr)
    ms.opts.update(mood=mood_id, music=strength)
    ms.running = True
    ms._listener = object()  # stands in for the audio thread
    ms._t = MOODS[mood_id].start_time()
    ms._fade_until = -1
    problems = []
    t = 0.0
    next_tick = 0.0
    movements = {"verse": [], "chorus": [], "bridge": []}
    before, after = [], []
    last_beat_seen = -1.0
    amt_end = None
    while t < 160:
        lv, beat, rms = song(t)
        ms._on_audio({"levels": lv, "beat": beat, "rms": rms}, now=t)
        if t >= next_tick:
            ms._advance(t, TICK, MOODS[mood_id])
            ms._tick(t)
            next_tick += TICK
            snap_k = ms._sec
            if snap_k is not None:
                e = MOODS[mood_id].section_energy(snap_k)
                part = "verse" if 25 < t < 40 else "chorus" if 70 < t < 100 else "bridge" if 125 < t < 140 else None
                if part:
                    movements[part].append(e)
            if 45 < t < 100:
                since = t - ms._beat_at
                bri = mgr.lights["L0"].sent[-1]["bri"] if mgr.lights["L0"].sent else 0
                if 0.04 < since < 0.12:
                    after.append(bri)
                elif 0.38 < since < 0.48:
                    before.append(bri)
            if t > 158:
                amt_end = ms._amt
        t += BLOCK
    for light in mgr.lights.values():
        for kw in light.sent:
            if kw.get("transition", 1) == 0:
                problems.append(f"{mood_id}/{strength}: a frame snapped (transition 0)")
                break
            if not 1 <= kw["bri"] <= 254 or any(math.isnan(c) for c in kw["rgb"]):
                problems.append(f"{mood_id}/{strength}: bad frame {kw}")
                break
    lift = (sum(after) / len(after) - sum(before) / len(before)) if after and before else 0.0
    avg = {k: (sum(v) / len(v) if v else float("nan")) for k, v in movements.items()}
    names = {k: sorted({MOODS[mood_id]._sections[j].name for j in range(len(MOODS[mood_id]._sections))
                        if v and abs(MOODS[mood_id].section_energy(j) - v[-1]) < 1e-9}) for k, v in movements.items()}
    print(f"{mood_id:15} {strength:6}  beat lift {lift:+6.1f} bri   movement energy verse {avg['verse']:.2f} "
          f"chorus {avg['chorus']:.2f} bridge {avg['bridge']:.2f}   steer after silence {amt_end:.2f}   "
          f"chorus in {names['chorus']}")
    min_lift = {"subtle": 4, "groove": 10, "party": 15}[strength]
    if lift < min_lift:
        problems.append(f"{mood_id}/{strength}: beats barely show ({lift:+.1f} bri, want {min_lift}+)")
    if MOODS[mood_id].loop and not (avg["chorus"] > avg["verse"] and avg["chorus"] > avg["bridge"]):
        problems.append(f"{mood_id}/{strength}: the chorus didn't land on a bigger movement")
    if amt_end is None or amt_end > 0.1:
        problems.append(f"{mood_id}/{strength}: the music didn't hand the room back after silence")
    return problems


def main() -> int:
    problems = []
    for mood_id in ("aurora", "holiday-lights", "synthwave", "campfire", "christmas-tree", "lofi-cafe", "cozy-reading"):
        for strength in ("subtle", "groove", "party"):
            problems += run(mood_id, strength)
    for p in problems:
        print("PROBLEM:", p)
    print("OK" if not problems else f"{len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
