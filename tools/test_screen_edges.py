"""Check screen sync's "edges" zone without a screen or a light.

    python tools/test_screen_edges.py

A light with LEDs of its own (the LG monitor's ring) gets one colour per LED, each from
the part of the screen's edge in its direction: LED 0 from the top, then clockwise.
This paints fake screens and checks which LEDs pick up what. Exit code 1 if anything fails.
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from glowbo import protocol as P  # noqa: E402
from glowbo.sync import screen as S  # noqa: E402

H, W, N = 135, 240, 48  # a capture frame, and the ring's LEDs
RED, GREEN, BLUE, WHITE = (255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 255)


class Light:
    def __init__(self, address: str, pixels: int = 0):
        self.address, self.pixels = address, pixels
        self.sets: list[dict] = []
        self.frames: list[list] = []

    def set(self, **f) -> None:
        self.sets.append(f)

    def set_pixels(self, colours: list, transition: int = 1) -> None:
        self.frames.append(colours)


class Mgr:
    overlay = None

    def __init__(self, *lights: Light):
        self.lights = {l.address: l for l in lights}

    def changed(self) -> None:
        pass

    def save(self) -> None:
        pass


def four_sides() -> np.ndarray:
    """Red along the top, green on the right, blue along the bottom, white on the left."""
    img = np.zeros((H, W, 3), np.uint8)
    v, u = np.mgrid[0:H, 0:W]
    x, y = (u + 0.5) / W - 0.5, (v + 0.5) / H - 0.5
    side = np.where(np.abs(x) > np.abs(y), np.where(x > 0, 1, 3), np.where(y < 0, 0, 2))
    for i, colour in enumerate((RED, GREEN, BLUE, WHITE)):
        img[side == i] = colour
    return img


def main() -> int:
    bad: list[str] = []

    def want(cond: bool, what: str) -> None:
        print(f"{'PASS' if cond else 'FAIL'}  {what}")
        if not cond:
            bad.append(what)

    weights = S.edge_weights(H // 4, W // 4, N)
    want(np.allclose(weights.sum(axis=1), 1.0, atol=1e-4), "every LED's pixel weights add up to 1")
    centre = weights.reshape(N, H // 4, W // 4)[:, 12:21, 20:40].sum()
    want(float(centre) < 1e-6, "the middle of the screen counts for no LED")

    rgb, bright = S.edge_colors(four_sides(), N)
    top, right, bottom, left = rgb[0], rgb[N // 4], rgb[N // 2], rgb[3 * N // 4]
    want(top[0] > 250 and top[1] < 5 and top[2] < 5, f"LED 0 (top) sees the red top edge: {top.round()}")
    want(right[1] > 250 and right[0] < 5, f"LED 12 (right) sees the green right edge: {right.round()}")
    want(bottom[2] > 250 and bottom[0] < 5, f"LED 24 (bottom) sees the blue bottom edge: {bottom.round()}")
    want(min(left) > 250, f"LED 36 (left) sees the white left edge: {left.round()}")
    want(float(bright.min()) > 0.05, "every LED has some light when the whole edge is lit")

    img = np.zeros((H, W, 3), np.uint8)
    img[H // 2 - 20:H // 2 + 20, W // 2 - 35:W // 2 + 35] = (255, 0, 255)
    rgb, bright = S.edge_colors(img, N)
    want(float(bright.max()) < 1e-3, "something bright in the middle of the screen leaves the ring dark")

    img = np.zeros((H, W, 3), np.uint8)
    img[:30, W - 50:] = (0, 255, 255)  # an explosion in the top-right corner
    rgb, bright = S.edge_colors(img, N)
    hot = int(bright.argmax())
    want(6 <= hot <= 10, f"a flash in the top-right corner lands on the LEDs up and to the right (LED {hot})")
    want(float(bright[N // 2:].max()) < 1e-3, "and the left half of the ring stays dark")

    some = np.array([[200, 40, 10], [10, 90, 250], [128, 128, 128], [0, 0, 0], [30, 30, 31]], np.float32)
    ours = S.vivid_pixels(some, 1.3)
    theirs = np.array([P.boost_saturation(c, 1.3) if max(c) > 1 else (255, 255, 255) for c in some])
    want(np.allclose(ours, theirs, atol=0.5), "per-LED saturation boost matches the one-colour maths")

    # the whole path: what the capture thread hands over, and what each light is told
    ring, bulb, side = Light("ring", N), Light("bulb"), Light("side", N)
    sync = S.ScreenSync(Mgr(ring, bulb, side))  # type: ignore[arg-type]
    sync.configure(zones={"bulb": S.EDGES, "side": "left"}, save=False)
    zones = sync.zone_map()
    want(zones == {"ring": S.EDGES, "bulb": S.EDGES, "side": "left"}, f"a ring defaults to the edges zone: {zones}")
    want(sync.ring_sizes() == {N}, "the capture thread samples one ring of 48")
    frame = four_sides()
    colors = {z: S.zone_color(S.zone_pixels(frame, z)) for z in ("full", "left")}
    colors[S.EDGES, N] = S.edge_colors(frame, N)
    sync.running = True
    sync._on_frame(colors, 1.0)
    want(len(ring.frames) == 1 and len(ring.frames[0]) == N and not ring.sets, "the ring gets one colour per LED")
    if ring.frames:
        f = ring.frames[0]
        # levels follow how bright each colour looks, as for one-colour lights: green full, blue dim
        want(f[0][0] > 100 and max(f[0][1:]) < 5 and f[N // 4][1] > 250 and f[N // 2][2] > 40 and f[N // 2][0] < 5,
             f"top red, right green, bottom blue reach the ring's LEDs: {[round(c) for c in f[0]]} "
             f"{[round(c) for c in f[N // 4]]} {[round(c) for c in f[N // 2]]}")
    want(len(bulb.sets) == 1 and not bulb.frames, "a light with one colour on 'edges' follows the whole screen")
    want(len(side.sets) == 1 and not side.frames, "a ring given a plain zone gets one colour")
    sync._on_frame(colors, 1.0)
    want(len(ring.frames) == 1, "an unchanged screen sends nothing new")

    print("OK" if not bad else f"{len(bad)} check(s) failed")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
