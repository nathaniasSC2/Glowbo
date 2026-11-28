"""Offline check for every mood: no bulbs needed.

Simulates each mood on 1-4 bulbs at its own update rate and fails on:
  - bad values (NaN, colours out of range, brightness outside 0..1);
  - a Sparkle whose duration doesn't fit its slot (events would overlap);
  - a mood that snaps (sends a hard cut) without being tagged "flashes" or "glitchy".
Prints the biggest per-update jumps too, so a mood that turned jittery stands out.

    python tools/check_moods.py [seconds]
"""

from __future__ import annotations

import math
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from glowbo import protocol as P  # noqa: E402
from glowbo.moods import CATEGORIES, MOOD_LIST, MOODS  # noqa: E402

SNAP_OK = {"flashes", "glitchy"}


def main() -> int:
    seconds = float(sys.argv[1]) if len(sys.argv) > 1 else 120.0
    problems: list[str] = []
    if len(MOODS) != len(MOOD_LIST):
        problems.append("duplicate mood ids")
    for m in MOOD_LIST:
        if m.cat not in CATEGORIES:
            problems.append(f"{m.id}: unknown category {m.cat!r}")
        if m.sparkle and m.sparkle.dur >= 1 / m.sparkle.rate:
            problems.append(f"{m.id}: sparkle dur {m.sparkle.dur}s doesn't fit its {1 / m.sparkle.rate:.2f}s slot")

    t0 = time.perf_counter()
    frames = 0
    print(f"{'mood':16} {'rate':>4}  {'brightness':>10}  {'max dBri':>8}  {'max dxy':>7}  snaps")
    for m in MOOD_LIST:
        worst_b = worst_xy = 0.0
        snaps = 0
        lo, hi = 1.0, 0.0
        for n in (1, 2, 3, 4):
            prev: dict[int, tuple] = {}
            for k in range(int(seconds * m.rate)):
                t = k / m.rate
                for i in range(n):
                    rgb, b, sharp = m.frame(t, i, n)
                    frames += 1
                    if any(math.isnan(c) or c < -0.01 or c > 255.01 for c in rgb) or not 0 < b <= 1:
                        problems.append(f"{m.id}: bad frame at t={t:.2f} light {i}/{n}: {rgb} {b}")
                        break
                    xy = P.rgb_to_xy(*rgb)
                    lo, hi = min(lo, b), max(hi, b)
                    snaps += sharp
                    if i in prev and not sharp and not prev[i][2]:
                        worst_b = max(worst_b, abs(b - prev[i][1]))
                        worst_xy = max(worst_xy, math.dist(xy, prev[i][0]))
                    prev[i] = (xy, b, sharp)
        if snaps and not set(m.tags) & SNAP_OK:
            problems.append(f"{m.id}: snaps {snaps} times but isn't tagged flashes/glitchy")
        print(f"{m.id:16} {m.rate:4.0f}  {lo:4.2f}-{hi:4.2f}   {worst_b:8.3f}  {worst_xy:7.3f}  {snaps}")
    dt = time.perf_counter() - t0
    print(f"\n{len(MOOD_LIST)} moods, {frames} frames in {dt:.1f}s ({dt / frames * 1e6:.1f} us/frame)")
    for p in problems:
        print("PROBLEM:", p)
    print("OK" if not problems else f"{len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
