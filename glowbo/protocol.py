"""Hue Bluetooth GATT protocol: UUIDs, packet building/parsing, and colour maths.

Reverse-engineered layout (confirmed against a 929002376501 bulb, fw 1.122.8):
the light service 932c32bd-... needs an encrypted (bonded) link for every read/write.
"""

from __future__ import annotations

import colorsys
import math
import struct
from enum import IntEnum

# Advertised by every Hue BLE bulb, visible without connecting.
HUE_ADV_SERVICE = "0000fe0f-0000-1000-8000-00805f9b34fb"

LIGHT_SERVICE = "932c32bd-0000-47a2-835a-a8d455b859dd"
CAPABILITY = "932c32bd-0001-47a2-835a-a8d455b859dd"
POWER = "932c32bd-0002-47a2-835a-a8d455b859dd"  # 1 byte, 0/1
BRIGHTNESS = "932c32bd-0003-47a2-835a-a8d455b859dd"  # 1 byte, 1-254
TEMPERATURE = "932c32bd-0004-47a2-835a-a8d455b859dd"  # u16 LE mireds, 0xFFFF in colour mode
XY = "932c32bd-0005-47a2-835a-a8d455b859dd"  # 2x u16 LE scaled 0xFFFF, all 0xFF in white mode
STATE = "932c32bd-0007-47a2-835a-a8d455b859dd"  # TLV: any mix of the above + transition/effect

NAME = "97fe6561-0003-4f62-86e9-b71ee2da3d22"  # utf-8 light name, writable
MANUFACTURER = "00002a29-0000-1000-8000-00805f9b34fb"
MODEL = "00002a24-0000-1000-8000-00805f9b34fb"
FIRMWARE = "00002a28-0000-1000-8000-00805f9b34fb"

MIN_MIREDS, MAX_MIREDS = 153, 500  # 6500 K .. 2000 K


class Tag(IntEnum):
    ON = 1
    BRIGHTNESS = 2
    TEMPERATURE = 3
    XY = 4
    TRANSITION = 5  # u16, units of 100 ms
    EFFECT = 6
    EFFECT_SPEED = 8


EFFECTS = {
    "none": 0,
    "candle": 1,
    "fireplace": 2,
    "prism": 3,
    "sunrise": 9,
    "sparkle": 10,
    "opal": 11,
    "glisten": 12,
    "sunset": 13,
    "underwater": 14,
    "cosmos": 15,
    "sunbeam": 16,
    "enchant": 17,
}
EFFECT_NAMES = {v: k for k, v in EFFECTS.items()}


def clamp(v: float, lo: float, hi: float) -> float:
    return lo if v < lo else hi if v > hi else v


def clamp_bri(v: float) -> int:
    return int(clamp(round(v), 1, 254))


def clamp_mireds(v: float) -> int:
    return int(clamp(round(v), MIN_MIREDS, MAX_MIREDS))


def pack_xy(xy: tuple[float, float]) -> bytes:
    x, y = xy
    return struct.pack("<HH", round(clamp(x, 0, 1) * 0xFFFF), round(clamp(y, 0, 1) * 0xFFFF))


def unpack_xy(b: bytes) -> tuple[float, float] | None:
    if len(b) < 4:
        return None
    x, y = struct.unpack("<HH", bytes(b[:4]))
    if x == 0xFFFF and y == 0xFFFF:
        return None
    return (x / 0xFFFF, y / 0xFFFF)


def unpack_mireds(b: bytes) -> int | None:
    if len(b) < 2:
        return None
    v = int.from_bytes(bytes(b[:2]), "little")
    return None if v == 0xFFFF else v


def build_state(
    *,
    on: bool | None = None,
    bri: float | None = None,
    ct: float | None = None,
    xy: tuple[float, float] | None = None,
    transition: int | None = None,
    effect: int | None = None,
    effect_speed: int | None = None,
) -> bytes:
    """Build a TLV packet for the STATE characteristic. Tags must go in ascending order."""
    out = bytearray()

    def add(tag: Tag, payload: bytes) -> None:
        out.extend((int(tag), len(payload)))
        out.extend(payload)

    if on is not None:
        add(Tag.ON, bytes([1 if on else 0]))
    if bri is not None:
        add(Tag.BRIGHTNESS, bytes([clamp_bri(bri)]))
    if ct is not None:
        add(Tag.TEMPERATURE, struct.pack("<H", clamp_mireds(ct)))
    if xy is not None:
        add(Tag.XY, pack_xy(xy))
    if transition is not None:
        add(Tag.TRANSITION, struct.pack("<H", int(clamp(transition, 0, 0xFFFE))))
    if effect is not None:
        add(Tag.EFFECT, bytes([int(effect)]))
    if effect_speed is not None:
        add(Tag.EFFECT_SPEED, bytes([int(clamp(effect_speed, 0, 254))]))
    return bytes(out)


def parse_state(data: bytes) -> dict:
    """Parse a TLV packet read from / notified by the STATE characteristic."""
    res: dict = {}
    i = 0
    data = bytes(data)
    while i + 2 <= len(data):
        tag, ln = data[i], data[i + 1]
        val = data[i + 2 : i + 2 + ln]
        i += 2 + ln
        if len(val) != ln:
            break
        if tag == Tag.ON and ln >= 1:
            res["on"] = bool(val[0])
        elif tag == Tag.BRIGHTNESS and ln >= 1:
            res["bri"] = val[0]
        elif tag == Tag.TEMPERATURE and ln == 2:
            res["ct"] = unpack_mireds(val)
        elif tag == Tag.XY and ln == 4:
            res["xy"] = unpack_xy(val)
        elif tag == Tag.EFFECT and ln >= 1:
            res["effect"] = val[0]
        elif tag == Tag.EFFECT_SPEED and ln >= 1:
            res["effect_speed"] = val[0]
    return res


# ---------------------------------------------------------------- colour maths

# Hue colour bulbs (A19 gen3+, BT) use gamut C.
GAMUT_C = ((0.6915, 0.3083), (0.17, 0.7), (0.1532, 0.0475))
D65 = (0.3127, 0.3290)


def _lin(c: float) -> float:
    c /= 255.0
    return ((c + 0.055) / 1.055) ** 2.4 if c > 0.04045 else c / 12.92


def _gam(c: float) -> float:
    c = max(0.0, c)
    return 1.055 * c ** (1 / 2.4) - 0.055 if c > 0.0031308 else 12.92 * c


def _cross(a, b) -> float:
    return a[0] * b[1] - a[1] * b[0]


def _in_gamut(p, g) -> bool:
    r, gr, b = g
    v1 = (gr[0] - r[0], gr[1] - r[1])
    v2 = (b[0] - r[0], b[1] - r[1])
    q = (p[0] - r[0], p[1] - r[1])
    d = _cross(v1, v2)
    s = _cross(q, v2) / d
    t = _cross(v1, q) / d
    return s >= 0 and t >= 0 and s + t <= 1


def _closest_on_segment(p, a, b):
    ap = (p[0] - a[0], p[1] - a[1])
    ab = (b[0] - a[0], b[1] - a[1])
    t = clamp((ap[0] * ab[0] + ap[1] * ab[1]) / (ab[0] ** 2 + ab[1] ** 2), 0, 1)
    return (a[0] + ab[0] * t, a[1] + ab[1] * t)


def clamp_to_gamut(p, g=GAMUT_C):
    if _in_gamut(p, g):
        return p
    cands = [_closest_on_segment(p, g[i], g[(i + 1) % 3]) for i in range(3)]
    return min(cands, key=lambda c: (c[0] - p[0]) ** 2 + (c[1] - p[1]) ** 2)


def rgb_to_xy(r: float, g: float, b: float) -> tuple[float, float]:
    """sRGB 0-255 -> CIE xy chromaticity, clamped to the bulb's gamut."""
    R, G, B = _lin(r), _lin(g), _lin(b)
    X = R * 0.4124 + G * 0.3576 + B * 0.1805
    Y = R * 0.2126 + G * 0.7152 + B * 0.0722
    Z = R * 0.0193 + G * 0.1192 + B * 0.9505
    s = X + Y + Z
    if s <= 1e-9:
        return D65
    return clamp_to_gamut((X / s, Y / s))


def xy_to_rgb(x: float, y: float) -> tuple[int, int, int]:
    """CIE xy -> display sRGB at full value (for UI colour swatches)."""
    if y <= 1e-6:
        return (255, 255, 255)
    X, Y, Z = x / y, 1.0, (1 - x - y) / y
    r = X * 3.2406 - Y * 1.5372 - Z * 0.4986
    g = -X * 0.9689 + Y * 1.8758 + Z * 0.0415
    b = X * 0.0557 - Y * 0.2040 + Z * 1.0570
    r, g, b = (max(0.0, c) for c in (r, g, b))
    m = max(r, g, b, 1e-9)
    r, g, b = (_gam(c / m) for c in (r, g, b))
    m = max(r, g, b, 1e-9)
    return tuple(int(round(clamp(c / m, 0, 1) * 255)) for c in (r, g, b))  # type: ignore[return-value]


def kelvin_to_rgb(k: float) -> tuple[int, int, int]:
    """Approximate blackbody colour for UI swatches (Tanner Helland fit)."""
    t = k / 100.0
    if t <= 66:
        r = 255.0
        g = 99.4708025861 * math.log(t) - 161.1195681661
    else:
        r = 329.698727446 * ((t - 60) ** -0.1332047592)
        g = 288.1221695283 * ((t - 60) ** -0.0755148492)
    if t >= 66:
        b = 255.0
    elif t <= 19:
        b = 0.0
    else:
        b = 138.5177312231 * math.log(t - 10) - 305.0447927307
    return tuple(int(clamp(c, 0, 255)) for c in (r, g, b))  # type: ignore[return-value]


def mireds_to_kelvin(m: float) -> int:
    return int(round(1e6 / m))


def kelvin_to_mireds(k: float) -> int:
    return clamp_mireds(1e6 / max(k, 1))


def boost_saturation(rgb, factor: float) -> tuple[float, float, float]:
    h, s, v = colorsys.rgb_to_hsv(*(c / 255.0 for c in rgb))
    r, g, b = colorsys.hsv_to_rgb(h, clamp(s * factor, 0, 1), 1.0)
    return (r * 255, g * 255, b * 255)
