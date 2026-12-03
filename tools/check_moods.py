"""Offline check for every mood: no bulbs needed.

Simulates each mood's whole score (plus the wrap back to the top) on 1-4 bulbs at its
own update rate and fails on:
  - bad values (NaN, colours out of range, brightness outside 0..1);
  - a Sparkle whose duration doesn't fit its slot (events would overlap), in the theme
    or in any movement;
  - a mood that snaps (sends a hard cut) without being tagged "flashes" or "glitchy";
  - colours a mood doesn't own: more than 2% of the time on a hue over VIBE_TOL from
    every one of its own hues, or ever over 45 degrees (red and green through yellow);
  - an arrangement that's more jarring than its own theme. "Pace" is how fast what you
    see changes (colour times brightness, in OKLab units per second), at the 99th
    percentile and at the single worst moment, ignoring tagged flashes. A score may
    reach 1.6x its theme's pace plus a small allowance, never more; hand-written pieces
    with no theme are held to fixed calm limits.

    python tools/check_moods.py [seconds]   # default: each mood's full score + 20 s
"""

from __future__ import annotations

import math
import sys
import time
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from glowbo.moods import CATEGORIES, GREY_C, MOOD_LIST, MOODS, VIBE_TOL, Mood, _gap, _lch, to_oklab  # noqa: E402

SNAP_OK = {"flashes", "glitchy"}
RATIO, ALLOW_P99, ALLOW_MAX = 1.6, 0.08, 0.15  # score vs theme
FIXED_P99, FIXED_MAX = 0.45, 0.8  # pieces without a theme (OKLab units per second)


def seen(rgb, b: float):
    """What the eye gets: the colour dimmed by brightness, in OKLab."""
    return to_oklab(tuple(c * b for c in rgb))


def sparkles(m: Mood):
    yield m.id, m.sparkle
    for k, s in enumerate(m._sections):
        owner = getattr(s.src, "__self__", None)
        if isinstance(owner, Mood):
            yield f"{m.id} / {s.name}", owner.sparkle


def pace(m: Mood, start: float, seconds: float, ns=(1, 2, 3, 4)):
    """(sorted paces, snaps, lowest and highest brightness, frames) over a stretch."""
    out: list[float] = []
    snaps = frames = 0
    lo, hi = 1.0, 0.0
    bad = None
    for n in ns:
        prev: dict[int, tuple] = {}
        for k in range(int(seconds * m.rate)):
            t = start + k / m.rate
            for i in range(n):
                rgb, b, sharp = m.frame(t, i, n)
                frames += 1
                if any(math.isnan(c) or c < -0.01 or c > 255.01 for c in rgb) or not 0 < b <= 1:
                    bad = bad or f"bad frame at t={t:.2f} light {i}/{n}: {rgb} {b}"
                    continue
                lo, hi = min(lo, b), max(hi, b)
                snaps += sharp
                lab = seen(rgb, b)
                if i in prev and not sharp and not prev[i][1]:
                    out.append(math.dist(lab, prev[i][0]) * m.rate)
                prev[i] = (lab, sharp)
    out.sort()
    return out, snaps, lo, hi, frames, bad


VIBE_SHARE, VIBE_WORST = 0.02, 45.0  # most of the time on its own hues, never far off them


def off_vibe(m: Mood) -> tuple[float, float]:
    """(share of visible, colourful frames off the mood's own hues, worst distance in
    degrees) over a full loop on two bulbs."""
    if m.motion == "hue" or not m._vibe:
        return 0.0, 0.0
    start, total = (m.loop * 3, m.loop) if m.loop else (0.0, 300.0)
    off = seen_n = 0
    worst = 0.0
    for k in range(int(total * 2)):
        for i in range(2):
            rgb, b, _ = m.frame(start + k / 2, i, 2)
            _, c, h = _lch(to_oklab(rgb))
            if b < 0.08 or c < GREY_C:
                continue
            seen_n += 1
            d = min(_gap(h, v) for v in m._vibe)
            worst = max(worst, d)
            off += d > VIBE_TOL
    return off / max(seen_n, 1), worst


def p99(v: list[float]) -> float:
    return v[int(len(v) * 0.99)] if v else 0.0


def main() -> int:
    fixed = float(sys.argv[1]) if len(sys.argv) > 1 else 0.0
    problems: list[str] = []
    if len(MOODS) != len(MOOD_LIST):
        problems.append("duplicate mood ids")
    for m in MOOD_LIST:
        if m.cat not in CATEGORIES:
            problems.append(f"{m.id}: unknown category {m.cat!r}")
        for where, sp in sparkles(m):
            if sp and sp.dur >= 1 / sp.rate:
                problems.append(f"{where}: sparkle dur {sp.dur}s doesn't fit its {1 / sp.rate:.2f}s slot")

    t0 = time.perf_counter()
    frames = 0
    print(f"{'mood':16} {'mvts':>4} {'loop':>5} {'rate':>4}  {'brightness':>10}  {'pace p99':>8} {'max':>6}  snaps  vs")
    for m in MOOD_LIST:
        seconds = fixed or (m.loop + 20 if m.loop else 120)
        start = m.loop - 10 if m.loop else 0.0  # lap 1, from just before its top
        paces, snaps, lo, hi, n_frames, bad = pace(m, start, seconds)
        frames += n_frames
        if bad:
            problems.append(f"{m.id}: {bad}")
        worst = paces[-1] if paces else 0.0
        share, far = off_vibe(m)
        if share > VIBE_SHARE or far > VIBE_WORST:
            problems.append(f"{m.id}: shows colours it doesn't own ({100 * share:.1f}% off its hues, up to {far:.0f} deg)")
        if snaps and not set(m.tags) & SNAP_OK:
            problems.append(f"{m.id}: snaps {snaps} times but isn't tagged flashes/glitchy")
        ref = ""
        if m.loop:
            if m.palette or m.motion == "hue":
                theme = replace(m, score=(), style="none")
                tp, _, _, _, n_frames, _ = pace(theme, 600.0, 300.0, ns=(2,))
                frames += n_frames
                cap_p99 = max(p99(tp) * RATIO, p99(tp) + ALLOW_P99)
                cap_max = max(tp[-1] * RATIO, tp[-1] + ALLOW_MAX)
                ref = f"theme {p99(tp):.3f}/{tp[-1]:.3f}"
            else:
                cap_p99, cap_max = FIXED_P99, FIXED_MAX
                ref = "fixed limits"
            if p99(paces) > cap_p99 or worst > cap_max:
                ref += "  <- too fast"
                problems.append(f"{m.id}: pace {p99(paces):.3f}/{worst:.3f} over {cap_p99:.3f}/{cap_max:.3f}")
        print(f"{m.id:16} {len(m.movements):4d} {m.loop / 60:4.1f}m {m.rate:4.0f}  {lo:4.2f}-{hi:4.2f}   "
              f"{p99(paces):8.3f} {worst:6.3f}  {snaps:5d}  {ref}")
    dt = time.perf_counter() - t0
    print(f"\n{len(MOOD_LIST)} moods, {frames} frames in {dt:.1f}s ({dt / frames * 1e6:.1f} us/frame)")
    for p in problems:
        print("PROBLEM:", p)
    print("OK" if not problems else f"{len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
