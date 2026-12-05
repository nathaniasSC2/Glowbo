"""Drive every network backend against tools/fake_lights.py and check what each fake received.

    python tools/test_backends.py

Each backend goes through the same script: manual add (and pairing), connect, a colour,
a white temperature, an effect if it has any, off, on, then a 50-frame burst like screen
sync. It checks the exact payloads the fake got and that the latest-wins queue respects
the backend's rate cap. Exit code 1 if anything fails.

The LG monitor is a USB light: its fake replaces the USB layer, and it gets a few extra
steps for what only it does (playing its own fades, dimming smoothly, fading out to off).
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import aiohttp  # noqa: E402
import fake_lights as F  # noqa: E402

from glowbo.devices import NET_KINDS  # noqa: E402


class FakeMgr:
    def __init__(self, http: aiohttp.ClientSession):
        self.lights: dict = {}
        self.http = http

    def changed(self) -> None:
        pass

    def save(self) -> None:
        pass


CASES = [
    ("wled", f"127.0.0.1:{F.WLED_PORT}", {}),
    ("nanoleaf", f"127.0.0.1:{F.NANOLEAF_PORT}", {}),
    ("elgato", f"127.0.0.1:{F.ELGATO_PORT}", {}),
    ("hue-bridge", f"http://127.0.0.1:{F.BRIDGE_PORT}", {}),
    ("hass", f"127.0.0.1:{F.HASS_PORT}", {"token": F.HASS_TOKEN}),
    ("lifx", "127.0.0.1", {}),
    ("govee", "127.0.0.1", {}),
    ("lg-monitor", None, {}),  # USB: found, not addressed
]
LOG = {"wled": "wled", "nanoleaf": "nanoleaf", "elgato": "elgato", "hue-bridge": "bridge", "hass": "hass",
       "lifx": "lifx", "govee": "govee", "lg-monitor": "lgmonitor"}


def led_duty(c: float) -> float:
    """What a plain PWM LED needs to look like display value c (sRGB, 0-255)."""
    c /= 255
    return (((c + 0.055) / 1.055) ** 2.4 if c > 0.04045 else c / 12.92) * 255


def near(got, want, tol: float = 1.0) -> bool:  # noqa: ANN001
    return all(abs(g - w) <= tol for g, w in zip(got, want))


def check(kind: str, log: list, fakes: F.Fakes) -> list[str]:
    """Spot-check that the payloads mean what we asked for. Returns problems."""
    bad = []
    text = repr(log) + (repr(fakes.log["nanoleaf_udp"]) if kind == "nanoleaf" else "")

    def want(cond: bool, what: str) -> None:
        if not cond:
            bad.append(what)

    if kind == "wled":
        want(any(b.get("seg", {}).get("col") == [[255, 0, 128]] and b.get("tt") == 3 and b.get("bri") == 201
                 for b in log), "colour + brightness + transition")
        want(any(b.get("seg", {}).get("fx") == 1 for b in log), "effect 'Blink' -> fx 1")
        want(any(b.get("on") is False for b in log), "power off")
    elif kind == "nanoleaf":
        frames = fakes.log["nanoleaf_udp"]
        want(any(f and f[0][:4] == (101, 201, 0, 101) and f[0][5] == 3 for f in frames),
             "ext-control frame: panel 101, colour scaled by brightness, transition 3")
        want(all(len(f) == 2 for f in frames), "two LED panels (controller skipped)")
        want(any(w == "state" and b.get("ct", {}).get("value") == 3333 for w, b in log), "white temperature 3333 K")
        want(any(w == "effects" and b.get("select") == "Northern Lights" for w, b in log), "effect select")
    elif kind == "elgato":
        want(any(b["lights"][0].get("temperature") == 300 for b in log), "temperature 300 mireds")
        want(not any("hue" in b["lights"][0] for b in log), "no colour sent to a white-only Key Light")
        want(any(b["lights"][0].get("on") == 0 for b in log), "power off")
    elif kind == "hue-bridge":
        want(any(b.get("dynamics", {}).get("duration") == 300 and "xy" in b.get("color", {}) for b in log),
             "xy colour with 300 ms transition")
        want(any(b.get("color_temperature", {}).get("mirek") == 300 for b in log), "mirek 300")
        want(any(b.get("effects", {}).get("effect") == "candle" for b in log), "effect candle")
    elif kind == "hass":
        want(any(s == "turn_on" and "xy_color" in d and d.get("brightness") == 201 and d.get("transition") == 0.3
                 for s, d in log), "turn_on xy + brightness + transition")
        want(any(s == "turn_on" and d.get("color_temp_kelvin") == 3333 for s, d in log), "colour temperature")
        want(any(s == "turn_off" for s, d in log), "turn_off")
    elif kind == "lifx":
        want(any(e[0] == "SetColor" and e[2] > 60000 and e[5] == 300 for e in log), "saturated SetColor, 300 ms")
        want(any(e[0] == "SetColor" and e[2] == 0 and e[4] == 3333 for e in log), "white SetColor at 3333 K")
        want(any(e[0] == "SetPower" and e[1] == 0 for e in log), "power off")
    elif kind == "govee":
        want(any(m["cmd"] == "colorwc" and m["data"]["color"] == {"r": 255, "g": 0, "b": 128} for m in log),
             "colorwc 255/0/128")
        want(any(m["cmd"] == "colorwc" and m["data"]["colorTemInKelvin"] == 3333 for m in log), "white 3333 K")
        want(any(m["cmd"] == "turn" and m["data"]["value"] == 0 for m in log), "turn off")
    elif kind == "lg-monitor":
        frames = [e for e in log if e[0] == "frame"]
        steps = [e[:2] for e in log if e[0] != "frame"]
        pink = (max(1.0, led_duty(255 * 200 / 254)), 1.0, led_duty(128 * 200 / 254))
        want(not fakes.lg.bad, "clean packets: " + "; ".join(fakes.lg.bad[:3]))
        want(steps[:2] == [("level", 12), ("mode", 8)], "takes over: ring level to 12, then live mode")
        want(any(f[1] and near(f[2], pink) for f in frames), "colour x brightness, as linear LED duty")
        i = next((n for n, f in enumerate(frames) if f[1] and near(f[2], pink)), 0)
        glide = [f[2] for f in frames[i:i + 8]]
        want(len(glide) == 8 and all(a[0] > b[0] and a[1] <= b[1] for a, b in zip(glide[1:], glide[2:])),
             "plays the fade to warm white itself, step by step")
        want(("mode", 5) in steps and ("level", 5) in steps, "effect 'Peaceful' -> mode 5 at ring level 5")
        want(("power", False) in steps, "power off")
        want(any(f[1] and set(f[3]) == {(1, 255, 1)} for f in frames), "back on in live mode: pure green")
    return bad


async def run(kind: str, host: str, extra: dict, mgr: FakeMgr, fakes: F.Fakes) -> tuple[bool, str]:
    cls = NET_KINDS[kind]
    cands = await (cls.discover(mgr, 1.0) if host is None else cls.from_host(mgr, host, **extra))
    cfg = (await cls.setup(mgr, cands[0], **extra))[0]
    light = cls(mgr, cfg)
    light.start()
    try:
        if not await light.ensure_connected(5):
            return False, f"never connected: {light.error}"
        light.set(rgb=(255, 0, 128), bri=200, transition=3)
        await asyncio.sleep(0.35)
        light.set(ct=300, bri=100, transition=5)
        await asyncio.sleep(0.35)
        effects = light.caps()["effects"]
        if effects:
            light.set(effect=effects[0])
            await asyncio.sleep(0.35)
        light.set(on=False, transition=2)
        await asyncio.sleep(0.35)
        light.set(on=True, rgb=(0, 255, 0), bri=254, transition=0)
        await asyncio.sleep(0.35)
        def sends() -> int:  # Govee sends colour and brightness as separate messages: count colours
            log = fakes.log[LOG[kind]]
            n = sum(1 for m in log if m.get("cmd") == "colorwc") if kind == "govee" else len(log)
            return n + len(fakes.log["nanoleaf_udp"])

        before = sends()
        for i in range(50):  # a burst like screen sync: 50 frames in 0.5 s
            light.set(rgb=(i * 5, 0, 255 - i * 5), bri=128, transition=1)
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.6)
        sent = sends() - before
        cap = int(cls.max_rate * 1.2) + 2  # ~1.1 s of traffic at the cap
        problems = check(kind, fakes.log[LOG[kind]], fakes)
        if sent > cap:
            problems.append(f"burst sent {sent} > cap {cap}")
        if sent == 0:
            problems.append("burst sent nothing")
        if kind == "lg-monitor":
            problems += await lg_extra(light, fakes.lg)
        caps = light.caps()
        note = (f"{light.name!r} {'colour' if caps['color'] else 'white'} "
                f"{caps['ct_k'][0]}-{caps['ct_k'][1]}K, {len(effects)} effects, burst 50 -> {sent} sends")
        return not problems, note + ("" if not problems else "  PROBLEMS: " + "; ".join(problems))
    finally:
        await light.close()


async def lg_extra(light, fake: F.FakeLgMonitor) -> list[str]:  # noqa: ANN001
    """What only the monitor ring does: smooth dim levels, a fade out that ends in power off,
    a fade back in. (Its level going back when Glowbo quits is checked after close.)"""
    bad = []
    light.set(rgb=(255, 255, 255), bri=20, transition=0)
    await asyncio.sleep(0.2)
    dim = led_duty(255 * 20 / 254)  # about 1.8: between two LED steps
    parts = [c for led in fake.leds for c in led]
    if set(parts) != {1, 2} or abs(sum(parts) / len(parts) - dim) > 0.05:
        bad.append(f"dim white should mix LED steps 1 and 2 to average {dim:.2f}, got {sorted(set(parts))}")
    light.set(on=False, transition=3)
    await asyncio.sleep(0.6)
    tail = [e[:2] if e[0] != "frame" else ("frame", set(e[3])) for e in fake.log[-3:]]
    if tail != [("frame", {(1, 1, 1)}), ("level", 5), ("power", False)]:
        bad.append(f"fade out should end: darkest frame, ring level back to 5, power off; got {tail}")
    light.set(on=True, transition=2)
    await asyncio.sleep(0.5)
    ups = [e[2][0] for e in fake.log if e[0] == "frame"][-6:]
    if not (fake.power and fake.mode == 8 and fake.level == 12 and ups == sorted(ups) and ups[0] < ups[-1]):
        bad.append(f"back on should fade up in live mode at level 12, got {ups}")
    # one colour per LED: red at the top, green a quarter-turn on, blue opposite, the rest dark
    marks = {0: (255, 0, 0), 12: (0, 255, 0), 24: (0, 0, 255)}
    light.set_pixels([marks.get(k, (0, 0, 0)) for k in range(48)], transition=0)
    await asyncio.sleep(0.2)
    lit = {k: led for k, led in enumerate(fake.leds) if led != (1, 1, 1)}
    if lit != {0: (255, 1, 1), 12: (1, 255, 1), 24: (1, 1, 255)}:
        bad.append(f"set_pixels should light LEDs 0, 12 and 24 only, got {lit}")
    light.set_pixels([(0, 0, 250)] * 24 + [(0, 0, 0)] * 24, transition=3)  # each LED fades on its own
    await asyncio.sleep(0.15)
    mid = fake.leds
    if not (1 < mid[0][0] < 255 and 1 < mid[5][2] < 250 and mid[30] == (1, 1, 1)):
        bad.append(f"a per-LED fade should be part-way after half its time, got LED 0 {mid[0]}, LED 5 {mid[5]}")
    await asyncio.sleep(0.3)
    light.set(rgb=(255, 255, 255), bri=254, transition=0)
    await asyncio.sleep(0.2)
    if set(fake.leds) != {(255, 255, 255)}:
        bad.append(f"a plain colour after set_pixels should cover the whole ring, got {sorted(set(fake.leds))[:3]}")
    # where LED 0 sits on the wire is the config's to say
    turned = type(light)(light._mgr, {**light.cfg, "top_led": 10, "clockwise": False})
    turned.set_pixels([marks.get(k, (0, 0, 0)) for k in range(48)])
    wire = {k: rgb for k, rgb in enumerate(turned._pending["pixels"]) if max(rgb)}
    if wire != {10: (255.0, 0.0, 0.0), 46: (0.0, 255.0, 0.0), 34: (0.0, 0.0, 255.0)}:
        bad.append(f"top_led 10, anticlockwise should put the marks on wire LEDs 10, 46, 34, got {wire}")
    return bad


async def main() -> int:
    fakes = F.Fakes()
    await fakes.start()
    import glowbo.devices.lgmonitor as lgmonitor

    lgmonitor.winhid = fakes.lg  # the fake monitor is the USB layer
    failures = 0
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as http:
        mgr = FakeMgr(http)
        for kind, host, extra in CASES:
            try:
                ok, note = await run(kind, host, extra, mgr, fakes)
            except Exception as e:  # noqa: BLE001
                ok, note = False, f"{type(e).__name__}: {e}"
            if kind == "lg-monitor" and ok and (fakes.lg.level != 5 or fakes.lg.bad):
                ok = False  # quitting gives the ring its own brightness level back
                note += f"  PROBLEMS: after quitting, ring level {fakes.lg.level} (want 5) {fakes.lg.bad}"
            failures += not ok
            print(f"{'PASS' if ok else 'FAIL'}  {kind:11} {note}")
    # OpenRGB: no fake (binary SDK protocol); check it fails cleanly when OpenRGB isn't running.
    from glowbo.devices.openrgb import OpenRgbLight
    try:
        await OpenRgbLight.from_host(None, "127.0.0.1:6799")
        print("FAIL  openrgb     expected 'not reachable'")
        failures += 1
    except Exception as e:  # noqa: BLE001
        print(f"PASS  openrgb     no server -> clean error: {e}")
    print("OK" if not failures else f"{failures} backend(s) failed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
