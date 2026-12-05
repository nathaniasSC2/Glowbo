"""LG UltraGear monitor lighting: the ring of 48 LEDs on the back ("Sphere Lighting"), over
the monitor's USB cable. No LG software is needed, and nothing to pair.

The monitor shows up as a vendor HID interface (043E:9A8A, usage page FF01) that takes
64-byte reports:

    'S' 'C' <command> 02 <length> <data...> <xor of all bytes before> 'E' 'D'

and answers each one with 'R' <command> 02 06 <six bytes> <xor>.

    CF  01 nn        lighting on; nn = 1-12 also sets the ring's own brightness level
    CF  02 00        lighting off
    CA  03 mm        mode: 1-4 the saved colours, 5 peaceful, 6 dynamic, 8 live
    C1  00 + 48xRGB  one live frame, split over three reports
    CE               read back: byte 1 is power (1 on, 2 off), byte 5 the brightness level

Glowbo drives the ring in live mode. set() puts one colour on all 48 LEDs, and
set_pixels() colours each LED (screen sync's "edges" zone uses it):

- LED 0 for set_pixels is the top of the ring, running clockwise as seen from the front.
  TOP_LED and CLOCKWISE say where that is on the wire (a config's `top_led` and
  `clockwise` override them).
- The ring has no fades of its own, so transitions are played here, frame by frame.
- The LEDs are plain 8-bit PWM. Colours are converted from display sRGB to linear light,
  or mid tones come out pale and oranges turn yellow.
- The 48 LEDs round up or down one at a time (a fixed scatter), so the glow on the wall
  has 48 times finer steps than one LED. Dim, slow fades stay smooth.
- A colour part of 0 can hang the lighting controller on some firmware: nothing below 1
  is ever sent. "Off" is the power command, not black.
- The ring's own brightness level also scales live frames, so it's raised to 12 while
  Glowbo's colours are showing and put back when the light turns off or Glowbo quits.
- The mode can't be read back. If someone changes it on the monitor, the next colour
  after a quiet spell switches it to live again.
- Before any colour is picked, or while one of the monitor's own modes runs as an
  effect, on/off and brightness use the monitor's power and level commands.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time

from .. import protocol as P
from . import winhid
from .base import DeviceError, NetLight

log = logging.getLogger("glowbo.lgmonitor")

VENDOR = 0x043E
PRODUCTS = {0x9A8A: 0xFF01, 0x9A57: None}  # product id -> usage page of its lighting interface (None: any)
LEDS = 48
LEVELS = 12  # the ring's own brightness steps
FPS = 50
DEFAULT_GLIDE = 4  # transition when a command names none, in 100 ms units (Hue's default)
KEEPALIVE = 5.0  # repeat the standing frame this often, so a monitor that slept comes back lit
REASSERT_AFTER = 20.0  # after this long without a colour command, switch to live mode again first

CMD_FRAME, CMD_MODE, CMD_STATE, CMD_POWER = 0xC1, 0xCA, 0xCE, 0xCF
MODE_LIVE = 8
EFFECTS = {"Peaceful": 5, "Dynamic": 6}  # the monitor's own animated modes
TOP_LED = 0  # the wire LED at the top of the ring...
CLOCKWISE = True  # ...and whether the wire runs clockwise from there, seen from the front

Colour = tuple[float, float, float]
Ring = list[Colour]  # 48 colours in wire order
BLACK: Colour = (0.0, 0.0, 0.0)

# Each LED (and each colour part of it) rounds up at a different fraction, spread around the ring.
_DITHER = [tuple((((i * 29) % LEDS + 0.5) / LEDS + part / 3) % 1 for part in range(3)) for i in range(LEDS)]


def packet(cmd: int, data: bytes = b"") -> bytes:
    body = bytes((0x53, 0x43, cmd, 0x02, len(data))) + data
    crc = 0
    for b in body:
        crc ^= b
    return body + bytes((crc, 0x45, 0x44))


def linear(c: float) -> float:
    """Display sRGB (0-255) -> the LED duty that looks like it (0-255, linear light)."""
    c = max(0.0, min(1.0, c / 255.0))
    return (((c + 0.055) / 1.055) ** 2.4 if c > 0.04045 else c / 12.92) * 255.0


def frame(ring: Ring) -> list[bytes]:
    """48 colours (linear, 0-255, wire order) as the three reports that carry them."""
    data = bytearray(1)
    for rgb, thresholds in zip(ring, _DITHER):
        for c, t in zip(rgb, thresholds):
            whole = int(c)
            data.append(min(255, max(1, whole + (c - whole > t))))
    p = packet(CMD_FRAME, bytes(data))
    return [p[i:i + 64] for i in range(0, len(p), 64)]


def parse_reply(report: bytes) -> tuple[int, bytes] | None:
    """(command, data) from one of the monitor's answers, or None if it isn't one."""
    if len(report) < 5 or report[0] != 0x52 or len(report) < 5 + report[3]:
        return None
    end = 4 + report[3]
    crc = 0
    for b in report[:end]:
        crc ^= b
    return (report[1], bytes(report[4:end])) if crc == report[end] else None


def _is_lighting(d: dict) -> bool:
    return d["vendor_id"] == VENDOR and d["product_id"] in PRODUCTS and \
        PRODUCTS[d["product_id"]] in (None, d["usage_page"])


def _interfaces() -> list[dict]:
    return [d for d in winhid.enumerate(vendor_id=VENDOR) if _is_lighting(d)]


def _ident(path: str) -> str:
    """A stable id from the HID path: its instance part, which follows the monitor between ports."""
    parts = path.split("#")
    return "lg-monitor:" + (re.sub(r"[^0-9a-z]+", "", parts[2].lower()) if len(parts) > 2 else "usb")


def _write_all(dev, packets: list[bytes], when: float = 0.0) -> None:  # noqa: ANN001
    """Send the packets, at `when` if that's still ahead. The wait is here, on the worker
    thread, because time.sleep is exact to a millisecond and the Windows event loop's
    timers only tick every 15 ms: too coarse to pace 50 frames a second."""
    delay = when - time.monotonic()
    if delay > 0:
        time.sleep(delay)
    for p in packets:
        dev.write(p)


def _read_state(dev) -> tuple[bool, int] | None:  # noqa: ANN001
    """(lighting on, brightness level), or None from a monitor that doesn't answer the question."""
    dev.flush()  # answers to frames nobody read
    dev.write(packet(CMD_STATE))
    try:
        for _ in range(8):
            reply = parse_reply(dev.read(0.3))
            if reply and reply[0] == CMD_STATE and len(reply[1]) >= 6:
                return reply[1][1] != 2, reply[1][5]
    except winhid.HidTimeout:
        pass
    return None


class LgMonitorLight(NetLight):
    kind = "lg-monitor"
    label = "LG UltraGear"
    by_address = False
    max_rate = float(FPS)
    pixels = LEDS

    def __init__(self, mgr, cfg: dict):
        super().__init__(mgr, cfg)
        self._dev = None
        self._lit: bool | None = None  # the lighting's power, as last seen or set
        self._live = False  # we switched it to live mode and nobody has changed that since, as far as we know
        self._was_live = False  # ...before the link dropped or the lighting was turned off at the monitor
        self._level: int | None = None  # the ring's brightness level now
        self._user_level: int | None = None  # ...and the one to give back
        self._shown: Ring | None = None  # the colours on the ring (display sRGB at brightness)
        self._sent: bytes | None = None
        self._fade: tuple[Ring, Ring, float, float, bool] | None = None  # from, to, start, seconds, then off
        self._top = int(cfg.get("top_led", TOP_LED)) % LEDS
        self._step_dir = 1 if cfg.get("clockwise", CLOCKWISE) else -1
        self._next_frame = 0.0
        self._last_frame = 0.0
        self._last_colour_cmd = 0.0

    def caps(self) -> dict:
        return {**super().caps(), "effects": list(EFFECTS)}

    # ------------------------------------------------------------ the USB link

    def _open(self):
        taken = {str(l.cfg.get("path", "")).lower() for l in self._mgr.lights.values()
                 if isinstance(l, LgMonitorLight) and l is not self}
        want = str(self.cfg.get("path", "")).lower()
        try:
            found = _interfaces()
            d = next((d for d in found if d["path"].lower() == want), None) or \
                next((d for d in found if d["path"].lower() not in taken), None)  # moved to another USB port
            if d is None:
                raise DeviceError("the monitor's USB cable isn't connected (or the monitor is switched off)")
            return winhid.open_device(d["path"], d["output_len"] or 65, d["input_len"] or 65), d
        except winhid.HidError as e:
            raise DeviceError(str(e)) from e

    def _drop(self) -> None:
        dev, self._dev = self._dev, None
        self._was_live = self._was_live or self._live
        self._live, self._shown, self._sent, self._fade = False, None, None, None
        if dev is not None:
            with contextlib.suppress(Exception):
                dev.close()

    async def _io(self, fn, *args):  # noqa: ANN001
        if self._dev is None:
            raise DeviceError("the monitor's USB link is closed")
        try:
            return await asyncio.to_thread(fn, self._dev, *args)
        except winhid.HidError as e:
            self._drop()
            raise DeviceError(f"lost the monitor's USB link ({e})") from e

    async def probe(self) -> None:
        if self._dev is None:
            self._dev, info = await asyncio.to_thread(self._open)
            self._lit = None
            self.firmware = f"{info['version'] >> 8:x}.{info['version'] & 0xFF:02x}"
            self.model = self.model or "Sphere Lighting"
        state = await self._io(_read_state)
        # no answer (older firmware, or a monitor that's asleep) tells us nothing: assume no change
        power, level = state if state else (self._lit is not False, None)
        if level:
            self._level = level
            if self._user_level is None:
                self._user_level = level
        if self.bri is None:
            self.bri = 254
        if self._lit is None:  # first look since the link came up
            self._lit = power
            if self.on is None:
                self.on = power
        elif power != self._lit and "on" not in self._pending:
            # someone used the monitor's own control, or it slept and woke
            self._lit = self.on = power
            if power:
                self._live, self._shown, self._sent = False, None, None
            else:
                self._was_live, self._fade = self._was_live or self._live, None
        if self._was_live and self.on and not self._live and self._has_colour():
            self._was_live = False
            self._pending.setdefault("transition", DEFAULT_GLIDE)  # our colour was showing: show it again
            self._wake.set()

    async def shutdown(self) -> None:
        dev, self._dev = self._dev, None
        if dev is None:
            return
        back = self._user_level if self._lit and self._live and self._level != self._user_level else None

        def bye() -> None:
            try:
                if back:
                    dev.write(packet(CMD_POWER, bytes((1, back))), 0.2)
            finally:
                dev.close()

        with contextlib.suppress(Exception):
            await asyncio.to_thread(bye)

    # ------------------------------------------------------------ colour and fades

    def _has_colour(self) -> bool:
        return self.rgb is not None or bool(self.ct)

    def _colour(self) -> Ring:
        """Glowbo's colour at its brightness on every LED, as display sRGB (0-255)."""
        rgb = P.kelvin_to_rgb(P.mireds_to_kelvin(self.ct)) if self.ct else (self.rgb or (255.0, 255.0, 255.0))
        s = P.clamp_bri(self.bri or 254) / 254
        return [tuple(max(0.0, min(255.0, c * s)) for c in rgb)] * LEDS  # type: ignore[list-item]

    def _adjust(self, f: dict) -> None:
        super()._adjust(f)
        if any(k in f for k in ("xy", "ct", "effect")) or f.get("on") is False:
            self._pending.pop("pixels", None)  # one colour again

    def set_pixels(self, colours: list, transition: int = 1) -> None:
        if len(colours) != LEDS:
            raise ValueError(f"the ring has {LEDS} LEDs, got {len(colours)} colours")
        view = [tuple(max(0.0, min(255.0, float(c))) for c in rgb[:3]) for rgb in colours]
        ring: Ring = [BLACK] * LEDS
        for k, rgb in enumerate(view):  # top-first, clockwise -> wire order
            ring[(self._top + self._step_dir * k) % LEDS] = rgb  # type: ignore[assignment]
        mean = [sum(rgb[i] for rgb in view) / LEDS for i in range(3)]
        peak = max(mean)
        if peak > 0.5:  # the card and the tray show the ring's average
            self.rgb = tuple(c / peak * 255 for c in mean)  # type: ignore[assignment]
            self.xy, self.ct = P.rgb_to_xy(*self.rgb), None
        self.bri, self.on, self.effect = P.clamp_bri(peak / 255 * 254), True, self.NO_EFFECT
        for k in ("xy", "rgb", "ct", "bri", "effect", "on"):
            self._pending.pop(k, None)
        if not self._pending:
            self._pending_since = time.monotonic()
        self._pending.update(pixels=ring, transition=transition)
        self.last_active = time.monotonic()
        self._wake.set()

    def _holding(self) -> bool:
        return bool(self._live and self._lit and self._shown is not None)

    async def _show(self, ring: Ring, when: float = 0.0, force: bool = False) -> None:
        packets = frame([(linear(r), linear(g), linear(b)) for r, g, b in ring])
        blob = b"".join(packets)
        if force or blob != self._sent:
            await self._io(_write_all, packets, when)
            self._write_times.append(time.monotonic())
            self._sent, self._last_frame = blob, time.monotonic()
        else:  # no LED changes on this frame: nothing to send, just keep time
            await asyncio.sleep(max(0.0, when - time.monotonic()))
        self._shown = ring

    async def _go_live(self, first: Ring) -> None:
        """Switch the ring to live mode at full level, showing `first`."""
        packets = frame([(linear(r), linear(g), linear(b)) for r, g, b in first])
        steps = list(packets)  # the ring takes frames in any mode: have the colour there before the switch
        if self._level != LEVELS:
            steps.append(packet(CMD_POWER, bytes((1, LEVELS))))
        steps.append(packet(CMD_MODE, bytes((3, MODE_LIVE))))  # this turns the lighting on too
        steps += packets
        await self._io(_write_all, steps)
        self._lit = self._live = True
        self._was_live = False
        self._level, self._shown, self._sent = LEVELS, first, b"".join(packets)
        self._last_frame = time.monotonic()

    async def _power(self, on: bool) -> None:
        self._fade = None
        self._was_live = False
        steps = []
        if on:
            steps.append(packet(CMD_POWER, b"\x01\x00"))
        else:
            if self._live and self._user_level and self._level != self._user_level:
                steps.append(packet(CMD_POWER, bytes((1, self._user_level))))  # give the ring its own level back
                self._level = self._user_level
            steps.append(packet(CMD_POWER, b"\x02\x00"))
        await self._io(_write_all, steps)
        self._lit = on
        if not on:
            self._shown = self._sent = None

    def _fade_to(self, to: Ring, seconds: float, then_off: bool = False) -> None:
        now = time.monotonic()
        self._fade = (self._shown or to, to, now, seconds, then_off)
        self._next_frame = now

    async def _step(self) -> None:
        """Play the next frame of the fade, at its time."""
        src, to, start, seconds, then_off = self._fade  # type: ignore[misc]
        when = max(self._next_frame, time.monotonic())
        k = 1.0 if seconds <= 0 else min(1.0, (when - start) / seconds)
        ring = to if k >= 1.0 else [(a[0] + (b[0] - a[0]) * k, a[1] + (b[1] - a[1]) * k, a[2] + (b[2] - a[2]) * k)
                                    for a, b in zip(src, to)]
        await self._show(ring, when)
        self._next_frame = when + 1.0 / FPS
        if k >= 1.0:
            self._fade = None
            if then_off:
                await self._power(False)

    async def send(self, cmd: dict) -> None:
        """Takes the newest state from the light itself (set() keeps it current); `cmd` adds
        what changed and the transition."""
        now = time.monotonic()
        glide = max(0.0, float(cmd.get("transition", DEFAULT_GLIDE))) / 10
        pixels = cmd.get("pixels")
        effect = EFFECTS.get(self.effect) if isinstance(self.effect, str) else None
        # the monitor's own lighting, not our frames
        own = pixels is None and (effect is not None or not self._has_colour())
        if self.on is False:
            if own or glide <= 0 or not self._holding():
                await self._power(False)
            else:
                self._fade_to([BLACK] * LEDS, glide, then_off=True)
            return
        if own:
            self._fade = None
            steps = []
            if effect is not None and ("effect" in cmd or self._live or not self._lit):
                steps.append(packet(CMD_MODE, bytes((3, effect))))  # this turns the lighting on too
                self._live, self._shown, self._sent = False, None, None
            if "bri" in cmd or steps:
                level = max(1, round(P.clamp_bri(self.bri or 254) / 254 * LEVELS))
                steps.append(packet(CMD_POWER, bytes((1, level))))
                self._level = self._user_level = level
            elif not self._lit:
                steps.append(packet(CMD_POWER, b"\x01\x00"))
            if steps:
                await self._io(_write_all, steps)
            self._lit = True
            return
        target = pixels if pixels is not None else self._colour()
        if self._holding():
            if now - self._last_colour_cmd > REASSERT_AFTER:
                await self._go_live(self._shown)  # type: ignore[arg-type]
            self._fade_to(target, glide)
        else:  # taking over: from off, fade up; from the monitor's own colours, go straight there
            first = [BLACK] * LEDS if self._lit is False and glide > 0 else target
            await self._go_live(first)
            self._fade_to(target, glide)
        self._last_colour_cmd = now

    async def _serve(self) -> None:
        """One task owns the USB link: it takes commands, plays fades and checks on the monitor."""
        next_probe = time.monotonic() + self.probe_every
        while True:
            if not self._fade:  # idle: sleep until a command, the next check or the next keepalive
                due = min(next_probe, self._last_frame + KEEPALIVE) if self._holding() else next_probe
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), max(0.001, due - time.monotonic()))
            self._wake.clear()
            if self._pending:
                cmd, self._pending = self._pending, {}
                await self.send(cmd)
            now = time.monotonic()
            if now >= next_probe:  # also in the middle of a fade: a mood never leaves a quiet moment
                await self.probe()
                self._mgr.changed()
                next_probe = time.monotonic() + self.probe_every
            if self._fade:
                await self._step()  # waits for the frame's time, so commands are picked up between frames
            elif self._holding() and now - self._last_frame >= KEEPALIVE:
                await self._show(self._shown, force=True)  # type: ignore[arg-type]

    # ------------------------------------------------------------ finding it

    @classmethod
    async def discover(cls, mgr, timeout: float) -> list[dict]:
        try:
            found = await asyncio.to_thread(_interfaces)
        except winhid.HidError:  # not Windows
            return []
        return [{"kind": cls.kind, "id": _ident(d["path"]), "name": d["product"] or "LG UltraGear Monitor",
                 "host": "USB", "path": d["path"], "model": "Sphere Lighting", "pair": "none"} for d in found]

    @classmethod
    async def from_host(cls, mgr, host: str, **extra) -> list[dict]:
        raise DeviceError("The monitor is found over USB: plug in its USB cable and use Add light")
