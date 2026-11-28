"""Drive every network backend against tools/fake_lights.py and check what each fake received.

    python tools/test_backends.py

Each backend goes through the same script: manual add (and pairing), connect, a colour,
a white temperature, an effect if it has any, off, on, then a 50-frame burst like screen
sync. It checks the exact payloads the fake got and that the latest-wins queue respects
the backend's rate cap. Exit code 1 if anything fails.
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
]
LOG = {"wled": "wled", "nanoleaf": "nanoleaf", "elgato": "elgato", "hue-bridge": "bridge", "hass": "hass",
       "lifx": "lifx", "govee": "govee"}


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
    del text
    return bad


async def run(kind: str, host: str, extra: dict, mgr: FakeMgr, fakes: F.Fakes) -> tuple[bool, str]:
    cls = NET_KINDS[kind]
    cands = await cls.from_host(mgr, host, **extra)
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
        caps = light.caps()
        note = (f"{light.name!r} {'colour' if caps['color'] else 'white'} "
                f"{caps['ct_k'][0]}-{caps['ct_k'][1]}K, {len(effects)} effects, burst 50 -> {sent} sends")
        return not problems, note + ("" if not problems else "  PROBLEMS: " + "; ".join(problems))
    finally:
        await light.close()


async def main() -> int:
    fakes = F.Fakes()
    await fakes.start()
    failures = 0
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as http:
        mgr = FakeMgr(http)
        for kind, host, extra in CASES:
            try:
                ok, note = await run(kind, host, extra, mgr, fakes)
            except Exception as e:  # noqa: BLE001
                ok, note = False, f"{type(e).__name__}: {e}"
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
