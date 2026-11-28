"""Moods: ambient light shows, each arranged like a piece of music.

A mood has a *theme* (a palette, a motion, a brightness pulse, maybe a sparkle) and a
*score*: a loop of movements, four to eight minutes long, that vary the theme the way
an arrangement varies a melody.
- Voicing. The lights play their own lines, in unison (the whole room one colour), in
  canon (the same line a few seconds apart, so colour travels across the room), as call
  and response (one light leans forward, the others answer) or as a chase (a slow
  running wave).
- Dynamics. Each movement has an energy, or a crescendo from one energy to another,
  that scales brightness; sparkles thin out or swell with it.
- Rubato. Inside each phrase, time slows down on whatever shade the light has reached
  and the light blooms a little, then moves on, the way a player leans on a note. It
  only ever slows things down; nothing gets faster than the theme.
- Accents. Swells (a slow unison crescendo towards an accent colour, landing with the
  rubato) and comets (a soft highlight handed from light to light).
- Movements crossfade over 8-18 s, and every lap of the loop is seeded differently, so
  it never plays the same way twice.
Styles (ambient, fire, neon, prism, chill, festive) arrange most moods automatically;
the flagships (Aurora, Thunderstorm and the Christmas pair) have hand-written scores.

The rule throughout is that nothing is jarring: no cuts, no dips to black, no muddy
in-betweens. Colours whose hues sit far apart shade round the colour wheel instead of
through grey (pink to cyan goes through violet and blue), and transitions between them
slow down through the shade in the middle so you get to see it.

Everything is a pure function of time, ``frame(t, i, n) -> (rgb, brightness, sharp)``
for light ``i`` of ``n``. That keeps it deterministic, so the UI previews come from the
exact code the bulbs run, and cheap (a frame is a few microseconds).

Why it looks better than stock bulb effects:
- colours blend in OKLab/OKLCh, so fades stay vivid and even instead of dipping
  through muddy grey or jumping in brightness;
- motion comes from smooth (Catmull-Rom) noise, so it wanders like real light does
  instead of looping mechanically;
- the runner sends every update with a transition as long as the gap to the next
  one, so the bulb glides continuously instead of stepping;
- each light gets its own phase or noise seed, so bulbs play off each other.
"""

from __future__ import annotations

import math
import random
from bisect import bisect_right
from dataclasses import dataclass, field, replace

TAU = math.tau
LAP_SHIFT = 97.3  # seconds of theme time skipped per lap, so no two laps play the same


def clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return lo if v < lo else hi if v > hi else v


def ease(f: float) -> float:
    """Cosine ease-in-out: lingers on each end, glides through the middle."""
    return 0.5 - 0.5 * math.cos(math.pi * clamp(f))


def _linger(f: float, a: float) -> float:
    """Re-time a 0..1 transition so it slows down through its middle (a = 0..1)."""
    return f + a * math.sin(TAU * f) / TAU


# ---------------------------------------------------------------- colour: OKLab


def hex_rgb(h: str) -> tuple[int, int, int]:
    h = h.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _to_lin(c: float) -> float:
    c /= 255.0
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _to_srgb(c: float) -> float:
    c = clamp(c)
    return 255.0 * (12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055)


def _cbrt(x: float) -> float:
    return math.copysign(abs(x) ** (1 / 3), x)


def to_oklab(rgb) -> tuple[float, float, float]:
    r, g, b = (_to_lin(c) for c in rgb)
    l_ = _cbrt(0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b)
    m_ = _cbrt(0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b)
    s_ = _cbrt(0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b)
    return (
        0.2104542553 * l_ + 0.7936177850 * m_ - 0.0040720468 * s_,
        1.9779984951 * l_ - 2.4285922050 * m_ + 0.4505937099 * s_,
        0.0259040371 * l_ + 0.7827717662 * m_ - 0.8086757660 * s_,
    )


def from_oklab(lab) -> tuple[float, float, float]:
    L, a, b = lab
    l = (L + 0.3963377774 * a + 0.2158037573 * b) ** 3
    m = (L - 0.1055613458 * a - 0.0638541728 * b) ** 3
    s = (L - 0.0894841775 * a - 1.2914855480 * b) ** 3
    return (
        _to_srgb(4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s),
        _to_srgb(-1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s),
        _to_srgb(-0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s),
    )


def oklch(L: float, C: float, hue_deg: float) -> tuple[float, float, float]:
    h = math.radians(hue_deg)
    return (L, C * math.cos(h), C * math.sin(h))


def _lerp3(a, b, f: float):
    return (a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f, a[2] + (b[2] - a[2]) * f)


def _hue_w(a, b) -> float:
    """0..1: how much a blend between two OKLab colours should turn round the colour
    wheel instead of going straight: 0 under 70 degrees apart (a straight blend stays
    vivid), 1 from 110 (it would pass through grey or mud). Nearly grey colours count as
    close. Near-opposites fade back to 0 between 135 and 180 degrees: there's no shorter
    way round, and picking a side would flip from one to the other as colours drift."""
    ca, cb = math.hypot(a[1], a[2]), math.hypot(b[1], b[2])
    if ca < 0.05 or cb < 0.05:
        return 0.0
    deg = math.degrees(abs((math.atan2(b[2], b[1]) - math.atan2(a[2], a[1]) + math.pi) % TAU - math.pi))
    return clamp((deg - 70.0) / 40.0) * clamp((180.0 - deg) / 45.0) * clamp((min(ca, cb) - 0.05) / 0.05)


def _blend(a, b, f: float, w: float | None = None):
    """Blend two OKLab colours. Close hues blend straight; far-apart hues turn round the
    colour wheel (OKLCh) and keep their colour, so pink to cyan passes through violet
    and blue instead of lavender-grey. In between it's a smooth mix of the two."""
    if w is None:
        w = _hue_w(a, b)
    s = _lerp3(a, b, f)
    if w <= 0.0:
        return s
    ca, cb = math.hypot(a[1], a[2]), math.hypot(b[1], b[2])
    ha = math.atan2(a[2], a[1])
    d = (math.atan2(b[2], b[1]) - ha + math.pi) % TAU - math.pi
    h, c = ha + d * f, ca + (cb - ca) * f
    return _lerp3(s, (s[0], c * math.cos(h), c * math.sin(h)), w)


def _via(a, c, b, f: float):
    """An OKLab path from a to b that passes through c halfway (a quadratic Bezier), so a
    transition shades through a chosen colour: red to green through warm gold."""
    g = 1.0 - f
    return tuple(g * g * a[j] + 2 * f * g * (2 * c[j] - 0.5 * (a[j] + b[j])) + f * f * b[j] for j in range(3))


def _seg(a, b, f: float):
    """Palette neighbours a -> b at eased progress f: (OKLab colour, brightness factor).
    Far-apart hues turn round the wheel and linger on the shade between them, glowing a
    little, so the in-between colour gets its moment."""
    w = _hue_w(a, b)
    if w <= 0.0:
        return _lerp3(a, b, f), 1.0
    f = _linger(f, 0.75 * w)
    return _blend(a, b, f, w), 1.0 + 0.12 * w * math.sin(math.pi * f) ** 2


def _mix_rgb(a, b, f: float):
    return from_oklab(_blend(to_oklab(a), to_oklab(b), clamp(f)))


def _sample(pal: list, p: float, cyclic: bool = True):
    """(OKLab colour, brightness factor) at position p along the palette."""
    n = len(pal)
    if n == 1:
        return pal[0], 1.0
    if cyclic:
        x = (p % 1.0) * n
        k = int(x)
        a, b = pal[k % n], pal[(k + 1) % n]
    else:
        x = clamp(p) * (n - 1)
        k = min(int(x), n - 2)
        a, b = pal[k], pal[k + 1]
    return _seg(a, b, ease(x - k))


# ---------------------------------------------------------------- motion: noise


def _hash(i: int, seed: int) -> float:
    x = (i * 374761393 + seed * 668265263 + 0x9E3779B9) & 0xFFFFFFFF
    x = ((x ^ (x >> 13)) * 1274126177) & 0xFFFFFFFF
    return ((x ^ (x >> 16)) & 0xFFFFFF) / float(0xFFFFFF)


def noise(t: float, seed: int) -> float:
    """Smooth 1-D value noise in ~0..1 (Catmull-Rom through hashed knots: no kinks)."""
    i = math.floor(t)
    f = t - i
    p0, p1, p2, p3 = (_hash(i + k, seed) for k in (-1, 0, 1, 2))
    v = 0.5 * (2 * p1 + (p2 - p0) * f + (2 * p0 - 5 * p1 + 4 * p2 - p3) * f * f
               + (3 * p1 - p0 - 3 * p2 + p3) * f * f * f)
    return clamp(v)


def fbm(t: float, seed: int, octaves: int = 2) -> float:
    total = norm = 0.0
    amp = 1.0
    for o in range(octaves):
        total += noise(t * (2 ** o), seed + 17 * o) * amp
        norm += amp
        amp *= 0.5
    return total / norm


def _spread(v: float) -> float:
    """fbm hugs the middle; stretch it back out to use the whole 0..1 range."""
    return clamp((v - 0.22) / 0.56)


def _breath(t: float, pattern) -> float:
    inhale, hold, exhale, rest = (list(pattern) + [0, 0, 0, 0])[:4]
    x = t % (inhale + hold + exhale + rest)
    if x < inhale:
        return ease(x / inhale)
    x -= inhale
    if x < hold:
        return 1.0
    x -= hold
    if x < exhale:
        return 1.0 - ease(x / exhale)
    return 0.0


# ---------------------------------------------------------------- building blocks


@dataclass(frozen=True)
class Sparkle:
    """Random events layered on a mood: stars, fireflies, lightning, glitches."""

    color: str
    rate: float  # events per second per light (upper bound; ~70 % of slots fire)
    dur: float  # seconds, must be shorter than 1 / rate
    mix: float = 1.0  # how far the colour moves towards `color` at the peak
    bri: float = 1.0  # brightness at the peak
    shape: str = "glow"  # glow (soft swell) | blink (quick on/off) | lightning (strike + flicker)

    def env(self, t: float, seed: int) -> float:
        x, _ = self.phase(t, seed)
        return self._shape(x) if x >= 0.0 else 0.0

    def phase(self, t: float, seed: int) -> tuple[float, int]:
        """(progress 0..1 through the event happening at t, its slot), or (-1, 0)."""
        slot = 1.0 / self.rate
        k = math.floor(t / slot)
        for kk in (k, k - 1):
            if _hash(kk, seed) > 0.7:
                continue
            start = kk * slot + _hash(kk, seed + 7) * max(slot - self.dur, 0.0)
            x = (t - start) / self.dur
            if 0.0 <= x <= 1.0:
                return x, kk
        return -1.0, 0

    def _shape(self, x: float) -> float:
        if self.shape == "lightning":
            return max(math.exp(-(((x - 0.08) / 0.05) ** 2)),
                       0.7 * math.exp(-(((x - 0.42) / 0.07) ** 2)),
                       0.35 * math.exp(-(((x - 0.72) / 0.05) ** 2)))
        if self.shape == "blink":
            return 1.0 if x < 0.6 else 0.0
        return math.sin(math.pi * x) ** 2


@dataclass(frozen=True)
class Mv:
    """One movement of a mood's score: a variation on its theme."""

    name: str
    dur: float  # seconds
    energy: float | tuple[float, float] = 0.5  # 0..1, or (from, to) for a crescendo
    voice: str = ""  # "" own lines | unison | canon | chase | call | mirror | rotate
    tempo: float = 1.0  # multiplies the theme's periods (<1 is faster)
    focus: tuple[int, ...] = ()  # play only these palette colours
    palette: tuple[str, ...] = ()  # or a palette of its own
    motion: str = ""
    pulse: str = ""
    flicker: float = 1.0  # multiplies the theme's flicker
    sparkle: float = 1.0  # multiplies sparkle density; 0 = none; >1 on a mood without one adds a shimmer
    accent: str = ""  # swell | comet
    accent_color: str = ""
    rubato: float = -1.0  # 0..1 how much each phrase lingers on its shade; -1 = the style's (0 for fn)
    phrase: float = 0.0  # seconds per phrase (rubato, accents, call and response); 0 = the style's
    canon: float = 0.0  # seconds between lights in canon and chase; 0 = the style's
    trans: float = 0.0  # crossfade into the next movement; 0 = the style's
    fn: object = field(default=None, repr=False, compare=False)  # custom frame(t, i, n) instead of the theme


# How each style phrases things: phrase length, canon delay, comet hop per light,
# crossfade, the level a light eases back to while another leads, the energy-to-
# brightness gain range, rubato, and the minimum update rate.
STYLES: dict[str, dict] = {
    "ambient": dict(phrase=24.0, canon=4.0, hop=4.0, trans=15.0, low=0.5, gain=(0.5, 1.35), rubato=0.55, rate=5),
    "fire": dict(phrase=12.0, canon=1.2, hop=2.5, trans=10.0, low=0.65, gain=(0.55, 1.3), rubato=0.0, rate=8),
    "neon": dict(phrase=12.0, canon=0.8, hop=2.2, trans=10.0, low=0.45, gain=(0.45, 1.4), rubato=0.3, rate=8),
    "prism": dict(phrase=16.0, canon=2.0, hop=3.5, trans=12.0, low=0.5, gain=(0.5, 1.35), rubato=0.45, rate=6),
    "chill": dict(phrase=30.0, canon=6.0, hop=4.0, trans=18.0, low=0.8, gain=(0.88, 1.1), rubato=0.35, rate=0),
    "festive": dict(phrase=12.0, canon=1.5, hop=2.5, trans=8.0, low=0.55, gain=(0.6, 1.3), rubato=0.0, rate=8),
}
STYLE_OF_CAT = {"Sky": "ambient", "Water": "ambient", "Fire": "fire", "Nature": "ambient", "Neon": "neon",
                "Chill": "chill", "Color": "prism", "Seasonal": "ambient"}


@dataclass
class Mood:
    id: str
    name: str
    cat: str
    desc: str
    palette: tuple[str, ...] = ()
    motion: str = "flow"  # flow | wander | swap | steps | hop | split | hue
    period: float = 30.0  # seconds for one pass (flow/steps/hue) or the noise timescale (wander)
    spread: float = 0.25  # phase offset between lights, as a fraction of a cycle
    bri: tuple[float, float] = (0.45, 0.8)
    pulse: str = "drift"  # steady | breathe | drift | flicker | pattern
    pulse_period: float = 10.0
    flicker: float = 0.0  # 0..1: share of fast flame-like flicker (pulse="flicker")
    sparkle: Sparkle | None = None
    pattern: tuple[float, ...] = ()  # breathing guide: inhale, hold, exhale, rest (s)
    rate: float = 5.0  # updates per second sent to each bulb
    chroma: float = 0.19  # motion="hue": colourfulness in OKLCH
    tags: tuple[str, ...] = ()
    via: str = ""  # swap: the shade the two colours pass through (and linger on) on the way
    accent: str = ""  # the colour music beats swell towards; "" = the sparkle's or the most vivid
    fn: object = field(default=None, repr=False)  # custom theme: fn(t, i, n) -> (rgb, level, sharp)
    style: str = ""  # arrangement style; "" = by category, "none" = play the theme as it is
    score: tuple | None = None  # hand-written movements; None = arranged by the style
    seed: int = field(default=0, init=False)
    loop: float = field(default=0.0, init=False)  # seconds per lap of the score; 0 = no score
    _lab: list = field(default_factory=list, init=False, repr=False)
    _spark_lab: tuple | None = field(default=None, init=False, repr=False)
    _via_lab: tuple | None = field(default=None, init=False, repr=False)
    _sections: list = field(default_factory=list, init=False, repr=False)
    _starts: list = field(default_factory=list, init=False, repr=False)

    def __post_init__(self) -> None:
        self._lab = [to_oklab(hex_rgb(c)) for c in self.palette]
        self.seed = sum(ord(c) * (k + 1) for k, c in enumerate(self.id)) % 10007
        if self.sparkle:
            self._spark_lab = to_oklab(hex_rgb(self.sparkle.color))
        if self.via:
            self._via_lab = to_oklab(hex_rgb(self.via))
        style = self.style or STYLE_OF_CAT.get(self.cat, "ambient")
        if self.score == () or (self.score is None and (style == "none" or "guide" in self.tags)):
            return
        st = STYLES[style]
        start = 0.0
        for k, mv in enumerate(self.score or TEMPLATES[style](self)):
            src = mv.fn if mv.fn is not None else self._variant(mv, k).frame
            self._sections.append(_Section(self, mv, st, src, start))
            self._starts.append(start)
            start += mv.dur
        self.loop = start
        self.rate = max(self.rate, st["rate"])

    # ------------------------------------------------------------ playing

    def frame(self, t: float, i: int, n: int) -> tuple[tuple[float, float, float], float, bool]:
        """Colour (sRGB 0..255), brightness 0..1, and whether this frame should snap
        (a flash) rather than glide."""
        if self._sections:
            return self._arranged(t, i, n)
        if self.fn is not None:
            return self.fn(t, i, n)  # type: ignore[operator]
        return self._theme(t, i, n)

    def _arranged(self, t: float, i: int, n: int):
        lap = math.floor(t / self.loop)
        u = t - lap * self.loop
        k = bisect_right(self._starts, u) - 1
        sec = self._sections[k]
        local = u - sec.start
        rgb, level, sharp = sec.play(t, local, lap, i, n)
        tail = local - (sec.dur - sec.trans)
        if tail > 0.0:  # crossfade into the next movement
            k2, lap2 = (k + 1, lap) if k + 1 < len(self._sections) else (0, lap + 1)
            rgb2, level2, sharp2 = self._sections[k2].play(t, local - sec.dur, lap2, i, n)
            f = ease(tail / sec.trans)
            rgb = _mix_rgb(rgb, rgb2, f)
            level += (level2 - level) * f
            sharp = sharp or sharp2
        return rgb, clamp(level, 0.01, 1.0), sharp

    def _theme(self, t: float, i: int, n: int):
        seed = self.seed + 131 * i
        phase = i * self.spread
        lab, glow = self._colour(t, i, phase, seed)
        level = self._level(t, phase, seed) * glow
        sharp = False
        if self.sparkle:
            e = self.sparkle.env(t, seed + 977)
            if e > 0.0:
                lab = _lerp3(lab, self._spark_lab, e * self.sparkle.mix)
                level += (max(level, self.sparkle.bri) - level) * e
                sharp = self.sparkle.shape != "glow"
        return from_oklab(lab), clamp(level, 0.01, 1.0), sharp

    def _colour(self, t: float, i: int, phase: float, seed: int):
        """(OKLab colour, brightness factor): the factor glows a little above 1 while a
        transition lingers on the shade between two far-apart colours."""
        pal, m = self._lab, self.motion
        if m == "hue":
            return oklch(0.72, self.chroma, 360.0 * (t / self.period + phase)), 1.0
        if m == "flow":
            return _sample(pal, t / self.period + phase)
        if m == "wander":
            return _sample(pal, _spread(fbm(t / self.period, seed)), cyclic=False)
        if m == "swap":  # the lights trade two colours back and forth
            f = ease(0.5 - 0.5 * math.cos(TAU * t / self.period + math.pi * i))
            if self._via_lab and len(pal) > 1:  # through a chosen shade, lingering on it
                f = _linger(f, 0.7)
                return _via(pal[0], self._via_lab, pal[1], f), 1.0 + 0.1 * math.sin(math.pi * f) ** 2
            return _seg(pal[0], pal[1 % len(pal)], f)
        if m in ("steps", "hop"):  # hold each colour, then move on
            n = len(pal)
            x = (t / self.period + phase) * n
            k = math.floor(x)
            if m == "hop":
                a, b = int(_hash(k, seed) * n) % n, int(_hash(k + 1, seed) * n) % n
            else:
                a, b = k % n, (k + 1) % n
            return _seg(pal[a], pal[b], ease((x - k - 0.5) / 0.5))  # hold half, shade over the other half
        if m == "split":  # each light owns a colour and drifts a little around it
            wobble = 0.12 * (fbm(t / self.period, seed) - 0.5)
            return _sample(pal, ((i % len(pal)) + wobble) / len(pal))
        return pal[i % len(pal)], 1.0

    def _level(self, t: float, phase: float, seed: int) -> float:
        lo, hi = self.bri
        p = self.pulse
        if p == "breathe":
            x = 0.5 - 0.5 * math.cos(TAU * (t / self.pulse_period + phase))
        elif p == "drift":
            x = _spread(fbm(t / self.pulse_period, seed + 5))
        elif p == "flicker":
            slow = _spread(fbm(t / self.pulse_period, seed + 5))
            fast = _spread(fbm(t * 3.0, seed + 9))  # flame-like jitter, ~1-6 Hz
            x = slow * (1 - self.flicker) + fast * self.flicker
        elif p == "pattern":
            x = _breath(t, self.pattern)
        else:
            x = 0.5
        return lo + (hi - lo) * x

    # ------------------------------------------------------------ score

    @property
    def movements(self) -> list[str]:
        return [s.name for s in self._sections]

    def movement_at(self, t: float) -> dict | None:
        if not self._sections:
            return None
        u = t % self.loop
        k = bisect_right(self._starts, u) - 1
        s = self._sections[k]
        return {"index": k + 1, "count": len(self._sections), "name": s.name,
                "left_s": max(0, round(s.start + s.dur - u))}

    def locate(self, t: float) -> tuple[int, float]:
        """(movement index, seconds into it) at time t."""
        u = t % self.loop
        k = bisect_right(self._starts, u) - 1
        return k, u - self._starts[k]

    def section_frame(self, k: int, t: float, local: float, lap: int, i: int, n: int):
        """One movement on its own, `local` seconds in: for a runner that picks the
        movement itself (music conducting the score)."""
        rgb, level, sharp = self._sections[k].play(t, local, lap, i, n)
        return rgb, clamp(level, 0.01, 1.0), sharp

    def section_energy(self, k: int) -> float:
        s = self._sections[k]
        return 0.5 * (s.e0 + s.e1)

    def accent_rgb(self) -> tuple[int, int, int]:
        """The colour a music beat swells towards."""
        return hex_rgb(self.accent or (self.sparkle.color if self.sparkle and self.sparkle.shape == "glow"
                                       else self._pick("vivid")))

    def glint_rgb(self) -> tuple[int, int, int]:
        """The colour of a quick glint on a hi-hat."""
        return hex_rgb(self.sparkle.color if self.sparkle and self.sparkle.shape == "glow" else self._pick("light"))

    def start_time(self) -> float:
        """Where a fresh play starts: the top of the score on a random lap (it opens with
        the first movement, but each lap is seeded differently), or anywhere for a mood
        without a score."""
        return self.loop * random.randint(1, 60) if self.loop else random.uniform(0, 600)

    def preview_speed(self) -> float:
        """Previews run slow moods a bit faster so you can see them move."""
        if self.pulse == "pattern" or self.flicker or self.sparkle or self.fn:
            return 1.0
        return 2.0 if self.period >= 40 else 1.0

    def _variant(self, mv: Mv, k: int) -> Mood:
        """The theme as one movement plays it: a plain Mood with its own seed."""
        pal = mv.palette or (tuple(self.palette[j] for j in mv.focus) if mv.focus else self.palette)
        sp = self.sparkle
        if mv.sparkle <= 0:
            sp = None
        elif sp and mv.sparkle != 1.0:
            sp = replace(sp, rate=min(sp.rate * mv.sparkle, 0.9 / sp.dur))
        elif sp is None and mv.sparkle > 1.0:  # a slow shimmer in the palette's lightest colour
            dur = clamp(self.period * 0.45, 4.0, 9.0)
            sp = Sparkle(self._pick("light"), min(0.05 * mv.sparkle, 0.85 / dur), dur, 0.35, self.bri[1])
        return replace(self, id=f"{self.id}~{k}", palette=pal, motion=mv.motion or self.motion,
                       period=self.period * mv.tempo, pulse=mv.pulse or self.pulse,
                       pulse_period=self.pulse_period * mv.tempo,
                       flicker=min(0.8, self.flicker * mv.flicker), sparkle=sp, fn=None,
                       style="none", score=())

    def _pick(self, kind: str) -> str:
        """The palette's lightest ("light") or most colourful ("vivid") colour."""
        if not self._lab:
            return "#fff1e0"
        if kind == "light":
            j = max(range(len(self._lab)), key=lambda j: self._lab[j][0])
        else:
            j = max(range(len(self._lab)), key=lambda j: math.hypot(self._lab[j][1], self._lab[j][2]))
        return self.palette[j]

    def _darkest(self) -> tuple[int, ...]:
        """Indices of the deeper half of the palette, for quiet movements."""
        if len(self.palette) < 3:
            return ()
        order = sorted(range(len(self._lab)), key=lambda j: self._lab[j][0])
        return tuple(sorted(order[: max(2, len(order) // 2)]))


class _Section:
    """A movement compiled against its mood: plays a frame with the movement's voicing,
    rubato, dynamics and accents applied."""

    def __init__(self, mood: Mood, mv: Mv, st: dict, src, start: float):
        self.name, self.src, self.start, self.dur = mv.name, src, start, mv.dur
        self.e0, self.e1 = mv.energy if isinstance(mv.energy, tuple) else (mv.energy, mv.energy)
        self.glo, self.ghi = st["gain"]
        self.voice = mv.voice
        self.phrase = mv.phrase or st["phrase"]
        self.canon = mv.canon or st["canon"]
        self.hop = st["hop"]
        self.low = st["low"]
        self.trans = min(mv.trans or st["trans"], mv.dur * 0.5)
        self.rubato = mv.rubato if mv.rubato >= 0 else (0.0 if mv.fn is not None else st["rubato"])
        self.accent = mv.accent
        self.acc_lab = None
        if mv.accent:
            colour = mv.accent_color or (mood.sparkle.color if mv.accent == "swell" and mood.sparkle
                                         else mood._pick("light" if mv.accent == "comet" else "vivid"))
            self.acc_lab = to_oklab(hex_rgb(colour))
        self.mix = 0.4 if mv.accent == "comet" else 0.45
        self.lift = 0.6 if mv.accent == "comet" else 1.0
        self.peak = min(1.0, mood.bri[1] * 1.3 + 0.06)

    def play(self, t: float, local: float, lap: int, i: int, n: int):
        tt = t + lap * LAP_SHIFT
        v = self.voice
        order = i if lap % 2 == 0 else n - 1 - i  # canons and chases change direction every lap
        lag = order * self.canon if v in ("canon", "chase") else 0.0
        ts = tt - lag
        glow = 1.0
        if self.rubato:  # slow down mid-phrase to linger on the shade; never faster than real time
            q = (local - lag) / self.phrase
            k = math.floor(q)
            f = q - k
            ts -= self.phrase * self.rubato * (0.5 * (k + f) - math.sin(TAU * f) / (2 * TAU))
            glow = 1.0 + 0.18 * self.rubato * (0.5 - 0.5 * math.cos(TAU * f)) ** 3
        if v in ("unison", "canon", "chase"):
            rgb, level, sharp = self.src(ts, 0, n)
        elif v == "mirror":
            rgb, level, sharp = self.src(ts, min(i, n - 1 - i), n)
        elif v == "rotate":
            rgb, level, sharp = self.src(ts, (i + 1) % n, n)
        else:
            rgb, level, sharp = self.src(ts, i, n)
        e = self.e0 + (self.e1 - self.e0) * ease(local / self.dur)
        level *= glow * clamp(0.55 + 0.9 * e, self.glo, self.ghi)
        if v == "call":
            level *= self._call(local, lap, i, n)
        elif v == "chase":  # a slow running wave of brightness
            level *= 0.7 + 0.3 * (0.5 + 0.5 * math.cos(TAU * (local / self.phrase - order / max(n, 2))))
        if self.accent and local > 0.0:
            env = self._swell(local) if self.accent == "swell" else self._comet(local, lap, i, n)
            env *= ease(local / self.trans)  # accents come in once the crossfade is done
            if env > 0.002:
                rgb = from_oklab(_lerp3(to_oklab(rgb), self.acc_lab, self.mix * env))
                level += (max(level, self.peak) - level) * env * self.lift
        return rgb, level, sharp

    def _call(self, local: float, lap: int, i: int, n: int) -> float:
        ph = local / self.phrase
        k = math.floor(ph)
        w = ease((ph - k - 0.6) / 0.4)  # the last 40 % of a phrase hands the lead over
        if n == 1:
            a, b = (1.0, 0.75) if k % 2 == 0 else (0.75, 1.0)
        else:
            a = 1.0 if (k + lap) % n == i else self.low
            b = 1.0 if (k + 1 + lap) % n == i else self.low
        return a + (b - a) * w

    def _swell(self, local: float) -> float:
        """Rises through the first half of the phrase and lands with the rubato."""
        x = (local % self.phrase) / self.phrase
        if x < 0.15 or x > 0.9:
            return 0.0
        return ease((x - 0.15) / 0.35) if x < 0.5 else 1.0 - ease((x - 0.5) / 0.4)

    def _comet(self, local: float, lap: int, i: int, n: int) -> float:
        width = 1.4  # in lights: wide and soft, a glow passing by rather than a spot
        span = n - 1 + 2 * width
        hop = min(self.hop, 0.8 * self.phrase / span)
        k = math.floor(local / self.phrase)
        x = local - k * self.phrase
        if x >= span * hop:
            return 0.0
        pos = x / hop - width
        if (k + lap) % 2:
            pos = n - 1 - pos  # ping-pong
        return math.cos(min(abs(pos - i) / width, 1.0) * math.pi / 2) ** 2


# ---------------------------------------------------------------- arrangements


def _ambient(m: Mood) -> tuple[Mv, ...]:
    return (
        Mv("Overture", 70, 0.45),
        Mv("Canon", 75, 0.55, voice="rotate" if m.motion == "split" else "canon", accent="comet"),
        Mv("Unison", 60, 0.42, voice="unison", tempo=1.2),
        Mv("Bloom", 80, (0.6, 0.85), sparkle=1.8, accent="swell"),
        Mv("Call & Response", 70, 0.55, voice="call"),
        Mv("Nocturne", 60, 0.25, tempo=1.5, focus=m._darkest(), sparkle=0.6, rubato=0.75),
    )


def _fire(m: Mood) -> tuple[Mv, ...]:
    return (
        Mv("Kindling", 50, 0.35, flicker=0.6, tempo=1.3, sparkle=0.4),
        Mv("Catching", 60, (0.45, 0.65), voice="canon"),
        Mv("Roaring", 70, (0.7, 0.9), flicker=1.2, tempo=0.85, sparkle=2.0, accent="swell"),
        Mv("Crackle", 55, 0.6, voice="call", sparkle=1.5),
        Mv("Embers", 60, 0.25, focus=m._darkest(), tempo=1.5, flicker=0.7, sparkle=0.8),
    )


def _neon(m: Mood) -> tuple[Mv, ...]:
    vivid = (m.palette.index(m._pick("vivid")),) if len(m.palette) >= 3 else ()
    return (
        Mv("Intro", 48, 0.5),
        Mv("Chase", 56, 0.65, voice="chase", accent="comet"),
        Mv("Unison", 48, 0.62, voice="unison", accent="swell"),
        Mv("Breakdown", 40, 0.3, focus=vivid, tempo=1.6, pulse="breathe", rubato=0.6),
        Mv("Build", 48, (0.45, 0.85), voice="canon", sparkle=1.6),
        Mv("Peak", 56, 0.85, voice="call", accent="swell"),
    )


def _prism(m: Mood) -> tuple[Mv, ...]:
    keep = m.motion == "hue" and m.spread >= 0.45  # Opposites stays opposite
    return (
        Mv("Theme", 60, 0.5),
        Mv("Chase", 60, 0.6, voice="" if keep else "chase", accent="comet"),
        Mv("Unison", 50, 0.5, voice="" if keep else "unison", tempo=1.2),
        Mv("Bloom", 60, (0.6, 0.85), sparkle=1.6, accent="swell"),
        Mv("Call & Response", 55, 0.55, voice="call"),
        Mv("Hush", 45, 0.3, tempo=1.6, sparkle=0.5, rubato=0.7),
    )


def _chill(m: Mood) -> tuple[Mv, ...]:
    return (
        Mv("Theme", 90, 0.5),
        Mv("Together", 80, 0.45, voice="unison"),
        Mv("Turn", 90, 0.55, voice="rotate" if m.motion == "split" else "canon"),
        Mv("Settle", 80, 0.4, tempo=1.3),
    )


TEMPLATES = {"ambient": _ambient, "fire": _fire, "neon": _neon, "prism": _prism, "chill": _chill,
             "festive": _prism}


# ---------------------------------------------------------------- seasonal pieces


XMAS_RED, XMAS_GREEN, XMAS_GOLD = (255, 12, 8), (0, 255, 40), (255, 178, 70)
HOLLY_GREEN, PINE = (0, 215, 45), (0, 135, 32)
_XMAS_TWINKLE = Sparkle("#ffb246", 0.1, 3.0)


def _xmas(period: float, hold: float = 0.7):
    """Pure red and pure green trading places every `period` seconds. Each holds most of
    the time, then shades into the other through warm gold, slowing down and glowing on
    the gold (never a muddy blend, never a cut), with the odd gold twinkle like an old
    string of bulbs. In unison the whole room turns together."""
    red, green, gold = to_oklab(XMAS_RED), to_oklab(XMAS_GREEN), to_oklab(XMAS_GOLD)

    def fn(t: float, i: int, n: int):
        x = t / period
        k = math.floor(x)
        u = x - k
        a, b = (red, green) if (i + k) % 2 == 0 else (green, red)
        level = 0.86 + 0.14 * math.sin(TAU * (t / 4.0 + i * 0.37))
        if u < hold:
            lab = a
        else:
            f = _linger(ease((u - hold) / (1.0 - hold)), 0.8)
            lab = _via(a, gold, b, f)
            level *= 1.0 + 0.1 * math.sin(math.pi * f) ** 2
        e = _XMAS_TWINKLE.env(t, 4242 + 131 * i)
        if e > 0.0:
            lab = _lerp3(lab, gold, 0.6 * e)
            level += (1.0 - level) * 0.8 * e
        return from_oklab(lab), clamp(level, 0.01, 1.0), False
    return fn


def _scatter(base, colours, rate: float, dur: float, lo: float = 0.72, depth: float = 0.12,
             breath: float = 5.0, seed: int = 0, peak: float = 0.92):
    """A breathing base colour with other colours blooming at random, each light on its
    own schedule: shade in, rest on the colour, shade back. A colour can be given as
    (rgb, via) to shade through `via` (holly green to berry red through gold)."""
    ev = Sparkle("#ffffff", rate, dur)
    blab = to_oklab(base)
    cols = [(to_oklab(c[0]), to_oklab(c[1])) if len(c) == 2 else (to_oklab(c), None) for c in colours]

    def fn(t: float, i: int, n: int):
        level = lo + depth * math.sin(TAU * (t / breath + i * 0.37))
        x, k = ev.phase(t, seed + 131 * i)
        if x < 0.0:
            return base, level, False
        lab, via = cols[int(_hash(k, seed + 11 + 131 * i) * len(cols)) % len(cols)]
        f = ease(x / 0.4) if x < 0.4 else ease((1.0 - x) / 0.4) if x > 0.6 else 1.0
        out = _via(blab, via, lab, f) if via else _blend(blab, lab, f)
        return from_oklab(out), clamp(level + (peak - level) * f, 0.01, 1.0), False
    return fn


_RED_ORNAMENT = ((255, 20, 20), XMAS_GOLD)
_ORNAMENTS = [_RED_ORNAMENT, (255, 180, 40), (40, 90, 255), (255, 250, 240), ((200, 40, 255), (40, 90, 255))]
_holly = _scatter(HOLLY_GREEN, [(XMAS_RED, XMAS_GOLD)], 0.12, 6.0, seed=515)
_poinsettia = _scatter(XMAS_RED, [XMAS_GOLD, (XMAS_GREEN, XMAS_GOLD), XMAS_GOLD], 0.12, 5.5, lo=0.75,
                       breath=6.0, seed=733)
_tree_lights = _scatter(PINE, _ORNAMENTS, 0.13, 6.0, lo=0.55, depth=0.1, breath=6.0, seed=900)
_tree_tinsel = _scatter(PINE, [(255, 200, 90), (255, 248, 235)], 0.15, 5.5, lo=0.5, depth=0.08, breath=6.0, seed=940, peak=0.85)
_tree_busy = _scatter(PINE, _ORNAMENTS, 0.17, 5.0, lo=0.55, depth=0.1, seed=960)
_tree_star = _scatter(PINE, [(255, 200, 90), _RED_ORNAMENT], 0.1, 7.0, lo=0.42, depth=0.08, breath=8.0, seed=980)
_tree_snow = _scatter(PINE, [(235, 245, 255)], 0.16, 5.0, lo=0.5, seed=990, peak=0.85)


# ---------------------------------------------------------------- the moods


S = Sparkle
MOOD_LIST: list[Mood] = [
    # ------------------------------------------------------------ Sky
    Mood("aurora", "Aurora", "Sky",
         "Green and violet curtains rolling across a polar sky: a quiet arc, a pink corona, pulsing and a substorm.",
         ("#00ff87", "#00e8c0", "#00b3ff", "#6a3dff", "#00ffa0"), "wander", 16, 0.37, (0.22, 0.75), "drift", 8,
         sparkle=S("#ff4fd8", 1 / 50, 7.0, 0.55, 0.8), score=(
             Mv("Quiet Arc", 55, 0.32, voice="unison", focus=(0, 4, 1), tempo=1.5, sparkle=0),
             Mv("Curtains", 75, 0.55, voice="canon", canon=5.0),
             Mv("Corona", 60, (0.65, 0.95), voice="unison", tempo=0.75, sparkle=2.5, accent="swell",
                accent_color="#ff4fd8", rubato=0.7),
             Mv("Pulsating", 60, 0.55, voice="call", pulse="breathe"),
             Mv("Substorm", 50, (0.5, 0.9), tempo=0.6, sparkle=2.0, accent="comet", accent_color="#a070ff"),
             Mv("Fading Light", 60, 0.28, focus=(1, 2), tempo=1.8, sparkle=0.5, rubato=0.75),
         )),
    Mood("solar-storm", "Solar Storm", "Sky", "Aurora turned up: faster ribbons and bright magenta bursts.",
         ("#00ff6a", "#00f0ff", "#7d2bff", "#ff3df2"), "wander", 6, 0.45, (0.3, 0.9), "drift", 3.5,
         sparkle=S("#ff2ee6", 1 / 10, 2.5, 0.8, 0.95), rate=7, tags=("lively",)),
    Mood("neon-sunset", "Neon Sunset", "Sky", "Hot pink, tangerine and violet sliding past each other like a synthwave horizon.",
         ("#ff2d95", "#ff6a00", "#ffa62b", "#c03cff"), "flow", 48, 0.22, (0.45, 0.85), "breathe", 18),
    Mood("golden-hour", "Golden Hour", "Sky", "That last warm hour of sun: amber and peach, barely moving.",
         ("#ffb347", "#ff8c42", "#ffcf70", "#ff9a5a"), "wander", 22, 0.3, (0.5, 0.8), "drift", 14, rate=3),
    Mood("blue-hour", "Blue Hour", "Sky", "Deep indigo to lavender, the minutes after sunset.",
         ("#1b2a8a", "#3d3dc8", "#7f5cff", "#b48cff"), "flow", 60, 0.3, (0.25, 0.55), "breathe", 22, rate=4),
    Mood("nebula", "Nebula", "Sky", "Purple, pink and teal gas clouds folding into each other.",
         ("#8a2be2", "#ff3cac", "#2b86c5", "#00d2ff", "#b721ff"), "wander", 18, 0.5, (0.3, 0.75), "drift", 10),
    Mood("starfield", "Starfield", "Sky", "A dim night-blue sky with soft stars winking in and out.",
         ("#0a1a6b", "#1a2ea0", "#0c2a7a"), "wander", 40, 0.25, (0.07, 0.16), "drift", 20,
         sparkle=S("#dfe8ff", 0.16, 3.0, 0.85, 0.42), rate=8),
    Mood("moonlight", "Moonlight", "Sky", "Cool silver-blue, slow as a cloud crossing the moon.",
         ("#b8c6ff", "#8fa8ff", "#d6dcff"), "wander", 45, 0.25, (0.14, 0.32), "breathe", 28, rate=3),
    # ------------------------------------------------------------ Water
    Mood("deep-ocean", "Deep Ocean", "Water", "Rolling blues with light shimmering down from the surface.",
         ("#0033cc", "#0077ff", "#00a8e8", "#003f88"), "wander", 14, 0.4, (0.28, 0.65), "flicker", 7,
         flicker=0.3, rate=6),
    Mood("lagoon", "Lagoon", "Water", "Bright turquoise shallows on a sunny day.",
         ("#00f5d4", "#00bbf9", "#4cc9f0", "#00ffc8"), "wander", 12, 0.3, (0.5, 0.85), "drift", 6),
    Mood("caustics", "Caustics", "Water", "Pool-floor light ripples dancing over aqua.",
         ("#00d4ff", "#3a86ff", "#00ffd5"), "wander", 6, 0.3, (0.35, 0.85), "flicker", 4, flicker=0.4, rate=9),
    Mood("bioluminescence", "Bioluminescence", "Water", "Dark water, with cyan glows blooming and fading.",
         ("#001b44", "#002a5c"), "wander", 30, 0.25, (0.05, 0.12), "drift", 10,
         sparkle=S("#00fff0", 0.12, 5.0, 1.0, 0.6), rate=6),
    Mood("rainy-window", "Rainy Window", "Water", "Grey-blue dusk, droplets catching the light.",
         ("#5b7db1", "#7c93c3", "#4a6fa5"), "wander", 30, 0.25, (0.22, 0.42), "drift", 7,
         sparkle=S("#d4e2ff", 0.22, 2.6, 0.45, 0.48), rate=6),
    Mood("glacier", "Glacier", "Water", "Icy whites and pale blues, crisp and still.",
         ("#e0fbff", "#a0e9ff", "#7ad7f0", "#cdeffd"), "flow", 70, 0.3, (0.45, 0.75), "breathe", 26, rate=3),
    # ------------------------------------------------------------ Fire
    Mood("campfire", "Campfire", "Fire", "A crackling fire: lively orange flicker, out of step between the lights, with the odd spark.",
         ("#ff4500", "#ff6a00", "#ff8c00", "#ff3300"), "wander", 3, 0.6, (0.35, 0.9), "flicker", 1.8,
         flicker=0.5, sparkle=S("#ffc060", 0.22, 0.5, 0.5, 0.95), rate=10),
    Mood("candlelight", "Candlelight", "Fire", "One quiet flame. Softer and more natural than the built-in candle.",
         ("#ff8a2a", "#ff9b3d", "#ff7a1a"), "wander", 5, 0.3, (0.32, 0.58), "flicker", 2.5, flicker=0.35, rate=10,
         style="chill"),
    Mood("hearth", "Hearth", "Fire", "Deep red coals glowing in a fireplace.",
         ("#ff2a00", "#ff4d00", "#d41e00"), "wander", 6, 0.3, (0.2, 0.6), "flicker", 3, flicker=0.35, rate=8),
    Mood("lava-lamp", "Lava Lamp", "Fire", "Slow blobs of magenta, orange and gold melting into each other.",
         ("#ff006e", "#ff5400", "#ffbd00", "#ff0054"), "wander", 16, 0.5, (0.45, 0.85), "drift", 10, rate=4,
         style="ambient"),
    Mood("embers", "Embers", "Fire", "Almost out: dim red embers with an occasional flare.",
         ("#ff2200", "#ff3d00", "#c41a00"), "wander", 10, 0.3, (0.05, 0.28), "drift", 4,
         sparkle=S("#ff7a00", 0.12, 2.0, 0.6, 0.5), rate=6, style="chill"),
    Mood("dawn", "Dawn", "Fire", "Pink to peach to gold, like the sky warming up.",
         ("#ff7eb3", "#ff9a76", "#ffc56f", "#ffd9a0"), "flow", 60, 0.25, (0.4, 0.8), "breathe", 28, rate=4,
         style="ambient"),
    # ------------------------------------------------------------ Nature
    Mood("forest", "Forest Canopy", "Nature", "Greens with dappled sunlight breaking through the leaves.",
         ("#2d6a4f", "#40916c", "#74c69d", "#52b788"), "wander", 20, 0.3, (0.35, 0.7), "drift", 6,
         sparkle=S("#fff3b0", 0.16, 3.8, 0.55, 0.8)),
    Mood("fireflies", "Fireflies", "Nature", "A dark summer field and yellow-green fireflies blinking.",
         ("#06250f", "#0b3d1e"), "wander", 30, 0.25, (0.03, 0.07), "drift", 10,
         sparkle=S("#d4ff3a", 0.26, 2.2, 1.0, 0.6), rate=8),
    Mood("sakura", "Cherry Blossom", "Nature", "Soft pinks and white petals drifting.",
         ("#ffc8dd", "#ffafcc", "#fff0f6", "#ffb3c6"), "wander", 22, 0.3, (0.5, 0.8), "drift", 14, rate=4),
    Mood("meadow", "Meadow", "Nature", "Spring greens and buttercup yellow in a slow breeze.",
         ("#b5e550", "#e9f542", "#ffd23f", "#8bd346"), "wander", 18, 0.3, (0.5, 0.8), "breathe", 16, rate=4),
    Mood("thunderstorm", "Thunderstorm", "Nature",
         "A storm that rolls in, breaks overhead and passes, thunder moving across the room, then calm after the rain.",
         ("#1d2b53", "#27385f", "#141e3c"), "wander", 20, 0.3, (0.07, 0.18), "drift", 8,
         sparkle=S("#e6ecff", 1 / 9, 0.55, 1.0, 1.0, "lightning"), rate=10, tags=("flashes",), score=(
             Mv("Distant Thunder", 60, 0.4, sparkle=0.35, tempo=1.3),
             Mv("Rolling In", 60, (0.45, 0.6), voice="canon", sparkle=0.6),
             Mv("Overhead", 60, 0.7, tempo=0.6, sparkle=1.8),
             Mv("Passing", 50, 0.5, voice="canon", sparkle=0.5, tempo=1.2),
             Mv("After the Rain", 60, 0.85, palette=("#2c4a7c", "#3d5f94", "#24406e", "#4a6a9e"),
                sparkle=0, tempo=1.5),
         )),
    Mood("autumn", "Autumn Leaves", "Nature", "Rust, amber and gold leaves tumbling.",
         ("#d00000", "#e85d04", "#faa307", "#9d0208", "#dc2f02"), "wander", 15, 0.3, (0.45, 0.8), "drift", 9),
    Mood("mirage", "Desert Mirage", "Nature", "Sun-baked sand and terracotta under a shimmering heat haze.",
         ("#e9c46a", "#f4a261", "#e76f51", "#f6bd60"), "wander", 10, 0.3, (0.5, 0.8), "flicker", 5,
         flicker=0.2, rate=6),
    # ------------------------------------------------------------ Neon
    Mood("synthwave", "Synthwave", "Neon", "Hot pink and electric cyan trading places, shading through electric violet.",
         ("#ff2a6d", "#05d9e8"), "swap", 16, 0.5, (0.55, 0.9), "breathe", 8, via="#8a3dff"),
    Mood("vaporwave", "Vaporwave", "Neon", "Pastel pink, aqua, lilac and mint, endlessly cruising.",
         ("#ff71ce", "#01cdfe", "#b967ff", "#05ffa1", "#fffb96"), "flow", 50, 0.5, (0.5, 0.8), "drift", 12),
    Mood("cyberpunk", "Cyberpunk", "Neon", "Red, cyan and yellow street signs with a rare glitch.",
         ("#ff003c", "#00f0ff", "#fcee0a", "#ff00a0"), "steps", 24, 0.5, (0.55, 0.9), "drift", 6,
         sparkle=S("#00f0ff", 0.06, 0.25, 1.0, 1.0, "blink"), rate=8, tags=("glitchy",)),
    Mood("neon-tokyo", "Neon Tokyo", "Neon", "Rain-slick neon signs: buzzing pinks, purples and teals.",
         ("#ff0080", "#7928ca", "#00dfd8", "#ff4d4d"), "flow", 30, 0.35, (0.6, 0.9), "flicker", 3,
         flicker=0.15, rate=8),
    Mood("arcade", "Retro Arcade", "Neon", "Primary-colour cabinet glow stepping from colour to colour.",
         ("#ff0000", "#ffea00", "#00ff3c", "#00b3ff", "#ff00e6"), "steps", 15, 0.5, (0.65, 0.9), "steady", rate=6),
    Mood("miami-nights", "Miami Nights", "Neon", "Teal and flamingo pink swapping sides through a violet dusk.",
         ("#00e5ff", "#ff2e88"), "swap", 20, 0.5, (0.5, 0.85), "drift", 10, via="#9a5cff"),
    Mood("outrun", "Outrun", "Neon", "Magenta, sunset orange and violet racing towards the horizon.",
         ("#ff00a0", "#ff6b00", "#7a00ff", "#ff2079"), "flow", 20, 0.15, (0.55, 0.9), "breathe", 5, rate=6),
    # ------------------------------------------------------------ Chill
    Mood("breathe-478", "Breathe 4·7·8", "Chill", "Follow the light: breathe in for 4, hold for 7, out for 8.",
         ("#5ee7df", "#8ec5fc"), "wander", 40, 0.0, (0.12, 0.7), "pattern", pattern=(4, 7, 8, 0), rate=8,
         tags=("guide",)),
    Mood("box-breathing", "Box Breathing", "Chill", "In 4, hold 4, out 4, hold 4. Steadies a racing mind.",
         ("#b8b5ff", "#c3aed6"), "wander", 40, 0.0, (0.12, 0.7), "pattern", pattern=(4, 4, 4, 4), rate=8,
         tags=("guide",)),
    Mood("lofi-cafe", "Lo-fi Café", "Chill", "Warm amber café light that barely moves. Beats to relax to.",
         ("#ff9f5a", "#ffb170", "#e8875b", "#ffc08a"), "wander", 40, 0.3, (0.4, 0.6), "drift", 20, rate=3),
    Mood("zen-garden", "Zen Garden", "Chill", "Soft sage and paper white, breathing slowly.",
         ("#d8f3dc", "#b7e4c7", "#f1faee"), "wander", 50, 0.3, (0.4, 0.6), "breathe", 18, rate=3),
    Mood("rainy-cafe", "Rainy Café", "Chill", "One lamp warm inside, one cool like the rain outside.",
         ("#ffa552", "#5b8bd9"), "split", 30, 0.3, (0.35, 0.6), "drift", 12, rate=3),
    Mood("cozy-reading", "Cozy Reading", "Chill", "Steady warm light for a book, with the faintest life in it.",
         ("#ffb46b", "#ffa95c"), "wander", 60, 0.3, (0.62, 0.72), "drift", 25, rate=2, style="none"),
    Mood("deep-focus", "Deep Focus", "Chill", "Clean, cool daylight that drifts just enough to stay alive.",
         ("#e8f1ff", "#dbe8ff", "#f3f7ff"), "wander", 60, 0.3, (0.78, 0.9), "drift", 30, rate=2, style="none"),
    Mood("drift-off", "Drift Off", "Chill", "Very dim, warm and slowly breathing, for falling asleep. Pair it with the sleep timer.",
         ("#ff7b3a", "#ff5e3a", "#c2402a"), "flow", 120, 0.3, (0.04, 0.2), "breathe", 12, rate=4, style="none"),
    # ------------------------------------------------------------ Color
    Mood("rainbow-drift", "Rainbow Drift", "Color", "Every hue in turn, perceptually even, the lights a third apart.",
         motion="hue", period=60, spread=0.33, bri=(0.55, 0.85), pulse="drift", pulse_period=15),
    Mood("opposites", "Opposites", "Color", "The two lights always on opposite sides of the colour wheel.",
         motion="hue", period=45, spread=0.5, bri=(0.55, 0.85), pulse="breathe", pulse_period=14),
    Mood("candy", "Candy Shop", "Color", "Pastel pink, lemon, mint, sky and lilac, one after another.",
         palette=("#ff99c8", "#fcf6bd", "#d0f4de", "#a9def9", "#e4c1f9"), motion="steps", period=8 * 5, spread=0.5,
         bri=(0.55, 0.85), pulse_period=8),
    Mood("kaleidoscope", "Kaleidoscope", "Color", "Bold jewel tones turning in harmony, a third of the wheel apart.",
         ("#ff006e", "#8338ec", "#3a86ff", "#06d6a0", "#ffbe0b", "#fb5607"), "steps", 18, 0.33, (0.55, 0.88),
         "drift", 7, rate=6),
    Mood("disco-lite", "Disco Lite", "Color", "Party colours hopping at random, shading round the wheel instead of strobing.",
         ("#ff0054", "#ff8500", "#ffd500", "#3cff00", "#00d4ff", "#7a00ff", "#ff00d4"), "hop", 18, 0.0, (0.6, 0.9),
         "drift", 3, rate=8, tags=("lively",), style="neon"),
    Mood("jellyfish", "Jellyfish", "Color", "Pink and violet pulses, like something gliding through deep water.",
         ("#ff5ecd", "#b14aed", "#5e60ce"), "wander", 20, 0.3, (0.1, 0.65), "breathe", 7, rate=6),
    # ------------------------------------------------------------ Seasonal
    Mood("spooky", "Spooky", "Seasonal", "Jack-o'-lantern orange and witchy purple, flickering.",
         ("#ff6a00", "#7400b8", "#ff8800", "#5a189a"), "wander", 8, 0.3, (0.2, 0.75), "flicker", 3,
         flicker=0.25, rate=8, style="fire"),
    Mood("holiday-lights", "Christmas Lights", "Seasonal",
         "Pure red and pure green that shade into each other through warm gold: an old string of bulbs, the whole "
         "room turning together, holly, poinsettia, a gold-lit chase and finale.",
         rate=8, style="festive", accent="#ffb246", score=(
             Mv("Old String", 60, 0.55, fn=_xmas(10.0, 0.62)),
             Mv("Whole Room", 55, 0.6, voice="unison", fn=_xmas(11.0, 0.62)),
             Mv("Holly", 50, 0.55, fn=_holly),
             Mv("Poinsettia", 50, 0.55, fn=_poinsettia),
             Mv("Chase", 45, 0.65, voice="canon", canon=2.5, fn=_xmas(8.0, 0.55), accent="comet", accent_color="#ffb246"),
             Mv("Grand Finale", 55, (0.6, 0.85), fn=_xmas(9.0, 0.6), accent="swell", accent_color="#ffb246"),
         )),
    Mood("christmas-tree", "Christmas Tree", "Seasonal",
         "Breathing pine green with red, gold, blue and white ornaments, tinsel, a gold star and snow on the branches.",
         rate=8, style="prism", accent="#ffc850", score=(
             Mv("Lights On", 70, 0.5, fn=_tree_lights),
             Mv("Tinsel", 50, 0.6, fn=_tree_tinsel),
             Mv("Ornaments", 55, 0.6, voice="canon", fn=_tree_busy),
             Mv("Star on Top", 45, (0.5, 0.85), fn=_tree_star, accent="swell", accent_color="#ffc850", phrase=15),
             Mv("Snow on the Branches", 50, 0.45, fn=_tree_snow),
         )),
    Mood("candy-cane", "Candy Cane", "Seasonal", "Peppermint red and white, trading places through soft pink.",
         ("#ff1010", "#fff1ea"), "steps", 6, 0.5, (0.75, 0.95), "drift", 6, style="prism"),
    Mood("silent-night", "Silent Night", "Seasonal", "Deep midnight blue with warm stars glowing in and out.",
         ("#0b1a5c", "#13227a", "#0a1450"), "wander", 40, 0.3, (0.10, 0.22), "drift", 20,
         sparkle=S("#ffd9a0", 0.14, 3.6, 0.85, 0.5), rate=6),
    Mood("snowfall", "Snowfall", "Seasonal", "Soft icy white and pale blue, with flakes catching the light.",
         ("#dff4ff", "#b8e4ff", "#f2fbff"), "wander", 30, 0.3, (0.35, 0.55), "drift", 12,
         sparkle=S("#ffffff", 0.3, 2.4, 0.5, 0.7), rate=8),
    Mood("yule-log", "Yule Log", "Seasonal", "A slow fireplace with golden sparks drifting up.",
         ("#ff3a00", "#ff6a00", "#ff2200"), "wander", 4, 0.4, (0.3, 0.75), "flicker", 2.5,
         flicker=0.45, sparkle=S("#ffb030", 0.25, 0.6, 0.6, 0.9), rate=10, style="fire"),
]
MOODS: dict[str, Mood] = {m.id: m for m in MOOD_LIST}
CATEGORIES = ["Sky", "Water", "Fire", "Nature", "Neon", "Chill", "Color", "Seasonal"]

_preview_cache: dict[int, list] = {}


def _preview_times(m: Mood, seconds: float, fps: int, speed: float) -> list[float]:
    """A highlight reel for scored moods: a few seconds from the middle of each movement
    (of the second lap, like a real play). Plain moods play from the top."""
    total = int(seconds * fps)
    if not m.loop:
        return [k / fps * speed for k in range(total)]
    secs = m._sections[:6]
    per = max(1, total // len(secs))
    out: list[float] = []
    for s in secs:
        t0 = m.loop + s.start + s.dur * 0.5 - per / fps * speed * 0.5
        out += [t0 + k / fps * speed for k in range(per)]
    return out


def catalog(lights: int = 2, lite: bool = False, seconds: float = 30.0, fps: int = 4) -> list[dict]:
    """Every mood, with (unless lite) a sampled preview: frames[k][light] = 'rrggbb',
    already dimmed by brightness the way the bulb would look."""
    lights = max(1, min(lights, 4))
    if not lite and lights in _preview_cache:
        return _preview_cache[lights]
    out = []
    for m in MOOD_LIST:
        d = {"id": m.id, "name": m.name, "cat": m.cat, "desc": m.desc, "tags": list(m.tags),
             "movements": m.movements, "loop_s": round(m.loop)}
        if not lite:
            speed = m.preview_speed()
            frames = []
            for t in _preview_times(m, seconds, fps, speed):
                row = []
                for i in range(lights):
                    rgb, b, _ = m.frame(t, i, lights)
                    peak = max(rgb) or 1.0
                    s = (0.16 + 0.84 * b) / peak  # the bulb shows the hue at full colour, dimmed
                    row.append("%02x%02x%02x" % tuple(int(clamp(c * s) * 255) for c in rgb))
                frames.append(row)
            d.update(fps=fps, frames=frames, preview_speed=speed)
        out.append(d)
    if not lite:
        _preview_cache[lights] = out
    return out
