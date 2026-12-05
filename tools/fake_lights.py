"""Fake lights for testing backends without the hardware.

Each fake speaks just enough of the real protocol for Glowbo's backend, keeps state,
and records everything it receives. That way the "send me one" crowd can still test a
backend before the box arrives.

    python tools/fake_lights.py          # run them all; add them in Glowbo with "Add by address"

  WLED          127.0.0.1:18080         Elgato           127.0.0.1:19123
  Nanoleaf      127.0.0.1:16021 (+UDP 60222, pairing mode always on)
  Hue Bridge    http://127.0.0.1:18443  (link button always "pressed")
  Home Assist.  127.0.0.1:18123         token "fake-token"
  LIFX          127.0.0.1 (UDP 56700)   Govee            127.0.0.1 (UDP 4003, replies to 4002)

The LG monitor fake has no address: it's a USB device, so tools/test_backends.py puts it
in place of the USB layer (glowbo.devices.winhid).
"""

from __future__ import annotations

import asyncio
import json
import struct
from collections import deque

from aiohttp import web

WLED_PORT, NANOLEAF_PORT, ELGATO_PORT, BRIDGE_PORT, HASS_PORT = 18080, 16021, 19123, 18443, 18123
HASS_TOKEN = "fake-token"


class FakeLgMonitor:
    """The lighting controller in an LG UltraGear monitor, at the USB report level.

    It stands in for glowbo.devices.winhid (enumerate, open_device) and for the opened
    device (write, read, flush, close). It checks every packet the way the real firmware
    frames them, answers like it, and remembers what the ring would show."""

    PATH = r"\\?\hid#vid_043e&pid_9a8a&mi_01#9&fa4e&0&0000#{4d1e55b2-f16f-11cf-88cb-001111000030}"

    def __init__(self, log: list) -> None:
        from glowbo.devices import winhid

        self.HidError, self.HidTimeout = winhid.HidError, winhid.HidTimeout
        self.log = log  # ("power", bool) ("level", n) ("mode", n) ("frame", showing, average rgb, leds)
        self.bad: list[str] = []  # anything real firmware would choke on
        self.power, self.level, self.mode = True, 7, 1
        self.leds: list[tuple[int, ...]] = [(0, 0, 0)] * 48
        self._partial = b""
        self._replies: deque[bytes] = deque(maxlen=32)

    # ---- the winhid module
    def enumerate(self, vendor_id=None, product_id=None) -> list[dict]:  # noqa: ANN001
        return [{"path": self.PATH, "vendor_id": 0x043E, "product_id": 0x9A8A, "version": 0x0607,
                 "usage_page": 0xFF01, "usage": 1, "input_len": 65, "output_len": 65, "serial": "FAKE",
                 "product": "Fake LG UltraGear"}]

    def open_device(self, path: str, output_len: int = 65, input_len: int = 65) -> FakeLgMonitor:
        return self

    # ---- the open device
    def flush(self) -> None:
        self._replies.clear()

    def close(self) -> None:
        pass

    def read(self, timeout: float = 0.5) -> bytes:
        if not self._replies:
            raise self.HidTimeout("USB read timed out")
        return self._replies.popleft()

    def write(self, payload: bytes, timeout: float = 0.5) -> None:
        if len(payload) > 64:
            self.bad.append("a report longer than 64 bytes")
        data = self._partial + bytes(payload)
        if data[:2] != b"SC" or len(data) < 8:
            self.bad.append(f"not a packet: {data[:8].hex()}")
            self._partial = b""
            return
        total = 5 + data[4] + 3  # header, data, checksum, 'ED'
        if len(data) < total:  # a frame arrives over three reports
            if len(payload) != 64:
                self.bad.append("a short report in the middle of a packet")
            self._partial = data
            return
        self._partial = b""
        crc = 0
        for b in data[:total - 3]:
            crc ^= b
        if data[3] != 2 or data[total - 3] != crc or data[total - 2:total] != b"ED":
            self.bad.append(f"bad framing or checksum on command {data[2]:02x}")
            return
        self._handle(data[2], data[5:total - 3])

    def _handle(self, cmd: int, body: bytes) -> None:
        answer = bytes(6)
        if cmd == 0xCF and len(body) == 2 and body[0] == 1 and body[1] <= 12:  # on, and the level if not 0
            self.power = True
            if body[1]:
                self.level = body[1]
            self.log.append(("level", body[1]) if body[1] else ("power", True))
        elif cmd == 0xCF and body == b"\x02\x00":
            self.power = False
            self.log.append(("power", False))
        elif cmd == 0xCA and len(body) == 2 and body[0] == 3 and body[1] in (1, 2, 3, 4, 5, 6, 8):
            self.mode, self.power = body[1], True
            self.log.append(("mode", body[1]))
        elif cmd == 0xC1 and len(body) == 145 and body[0] == 0:
            if 0 in body[1:]:
                self.bad.append("a colour part of 0 in a frame (it can hang the real controller)")
            self.leds = [tuple(body[i:i + 3]) for i in range(1, 145, 3)]
            average = tuple(sum(led[c] for led in self.leds) / 48 for c in range(3))
            self.log.append(("frame", self.power and self.mode == 8, average, self.leds))
            answer = bytes(5) + b"\x02"
        elif cmd == 0xCE and not body:
            answer = bytes((0, 1 if self.power else 2, 0, 1, 12, self.level))
        else:
            self.bad.append(f"unknown command {cmd:02x} {body.hex()}")
            return
        reply = bytes((0x52, cmd, 2, 6)) + answer
        crc = 0
        for b in reply:
            crc ^= b
        self._replies.append((reply + bytes((crc,))).ljust(64, b"\0"))


class Fakes:
    def __init__(self) -> None:
        self.log: dict[str, list] = {k: [] for k in ("wled", "nanoleaf", "nanoleaf_udp", "elgato", "bridge", "hass",
                                                     "lifx", "govee", "lgmonitor")}
        self.lg = FakeLgMonitor(self.log["lgmonitor"])
        self.wled = {"on": True, "bri": 128, "seg": [{"fx": 0, "sx": 128, "col": [[255, 120, 40]]}]}
        self.nano = {"on": {"value": True}, "brightness": {"value": 60, "min": 0, "max": 100},
                     "hue": {"value": 20}, "sat": {"value": 90}, "ct": {"value": 4000, "min": 1200, "max": 6500},
                     "colorMode": "hs"}
        self.elgato = {"on": 1, "brightness": 40, "temperature": 213}
        self.bridge_light = {"id": "11111111-aaaa-bbbb-cccc-000000000001", "metadata": {"name": "Fake Bridge Lamp"},
                             "on": {"on": True}, "dimming": {"brightness": 50.0},
                             "color": {"xy": {"x": 0.45, "y": 0.41}},
                             "color_temperature": {"mirek": None, "mirek_valid": False,
                                                   "mirek_schema": {"mirek_minimum": 153, "mirek_maximum": 500}},
                             "effects": {"effect_values": ["no_effect", "candle", "fire"], "status": "no_effect"}}
        self.hass = {"entity_id": "light.fake_lamp", "state": "on",
                     "attributes": {"friendly_name": "Fake HA Lamp", "brightness": 180, "color_mode": "xy",
                                    "xy_color": [0.3, 0.3], "supported_color_modes": ["xy", "color_temp"],
                                    "min_color_temp_kelvin": 2200, "max_color_temp_kelvin": 6500,
                                    "effect_list": ["colorloop", "None"]}}
        self.lifx = {"hue": 0, "sat": 65535, "bri": 32768, "kelvin": 3500, "power": 65535, "label": "Fake LIFX"}

    # ------------------------------------------------------------ HTTP fakes
    def wled_app(self) -> web.Application:
        app = web.Application()
        info = {"name": "Fake WLED", "mac": "aabbccddeeff", "ver": "0.15.0", "arch": "esp32", "leds": {"count": 60}}
        effects = ["Solid", "Blink", "Breathe", "Rainbow", "Fireworks"]

        async def full(_r):
            return web.json_response({"state": self.wled, "info": info, "effects": effects})

        async def state(r):
            body = await r.json()
            self.log["wled"].append(body)
            for k in ("on", "bri"):
                if k in body:
                    self.wled[k] = body[k]
            if "seg" in body:
                self.wled["seg"][0].update(body["seg"])
            return web.json_response({"success": True})

        app.router.add_get("/json", full)
        app.router.add_get("/json/info", lambda r: web.json_response(info))
        app.router.add_post("/json/state", state)
        return app

    def nanoleaf_app(self) -> web.Application:
        app = web.Application()
        token = "fake-nano-token"

        async def new(_r):
            return web.json_response({"auth_token": token})

        async def info(r):
            if r.match_info["tok"] != token:
                return web.Response(status=401)
            return web.json_response({
                "name": "Fake Shapes", "serialNo": "S123", "model": "NL42", "firmwareVersion": "9.9",
                "state": self.nano, "effects": {"select": "*Solid*", "effectsList": ["Northern Lights", "Fireplace"]},
                "panelLayout": {"layout": {"positionData": [{"panelId": 101, "shapeType": 7},
                                                            {"panelId": 102, "shapeType": 7},
                                                            {"panelId": 1, "shapeType": 12}]}}})

        async def put(r):
            body = await r.json()
            self.log["nanoleaf"].append((r.match_info["what"], body))
            if r.match_info["what"] == "state":
                for k, v in body.items():
                    self.nano.setdefault(k, {}).update(v)
            return web.Response(status=204)

        app.router.add_post("/api/v1/new", new)
        app.router.add_get("/api/v1/{tok}/", info)
        app.router.add_put("/api/v1/{tok}/{what}", put)
        return app

    def elgato_app(self) -> web.Application:
        app = web.Application()

        async def lights_put(r):
            body = await r.json()
            self.log["elgato"].append(body)
            self.elgato.update(body["lights"][0])
            return web.json_response({"numberOfLights": 1, "lights": [self.elgato]})

        app.router.add_get("/elgato/accessory-info", lambda r: web.json_response(
            {"productName": "Elgato Key Light", "serialNumber": "EK123", "displayName": "Fake Key Light",
             "firmwareVersion": "1.0.3"}))
        app.router.add_get("/elgato/lights", lambda r: web.json_response({"numberOfLights": 1, "lights": [self.elgato]}))
        app.router.add_put("/elgato/lights", lights_put)
        return app

    def bridge_app(self) -> web.Application:
        app = web.Application()
        key = "fake-bridge-key"

        def ok(r) -> bool:
            return r.headers.get("hue-application-key") == key

        async def light(r):
            if not ok(r):
                return web.Response(status=403)
            return web.json_response({"data": [self.bridge_light]})

        async def light_put(r):
            if not ok(r):
                return web.Response(status=403)
            body = await r.json()
            self.log["bridge"].append(body)
            for k, v in body.items():
                if isinstance(v, dict) and k in self.bridge_light:
                    self.bridge_light[k].update(v)
            return web.json_response({"data": [{"rid": r.match_info["id"]}], "errors": []})

        app.router.add_get("/api/0/config", lambda r: web.json_response({"bridgeid": "FAKEBRIDGE01", "modelid": "BSB002"}))
        app.router.add_post("/api", lambda r: web.json_response([{"success": {"username": key, "clientkey": "x"}}]))
        app.router.add_get("/clip/v2/resource/light", light)
        app.router.add_get("/clip/v2/resource/light/{id}", light)
        app.router.add_put("/clip/v2/resource/light/{id}", light_put)
        return app

    def hass_app(self) -> web.Application:
        app = web.Application()

        def ok(r) -> bool:
            return r.headers.get("Authorization") == f"Bearer {HASS_TOKEN}"

        async def states(r):
            return web.json_response([self.hass, {"entity_id": "switch.not_a_light", "state": "on"}]) if ok(r) \
                else web.Response(status=401)

        async def one(r):
            return web.json_response(self.hass) if ok(r) else web.Response(status=401)

        async def service(r):
            if not ok(r):
                return web.Response(status=401)
            body = await r.json()
            self.log["hass"].append((r.match_info["svc"], body))
            self.hass["state"] = "off" if r.match_info["svc"] == "turn_off" else "on"
            return web.json_response([])

        app.router.add_get("/api/states", states)
        app.router.add_get("/api/states/{eid}", one)
        app.router.add_post("/api/services/light/{svc}", service)
        return app

    # ------------------------------------------------------------ UDP fakes
    def nanoleaf_udp(self) -> asyncio.DatagramProtocol:
        fakes = self

        class P(asyncio.DatagramProtocol):
            def datagram_received(self, data, addr):  # noqa: ANN001
                n = struct.unpack(">H", data[:2])[0]
                panels = [struct.unpack(">HBBBBH", data[2 + 8 * i:10 + 8 * i]) for i in range(n)]
                fakes.log["nanoleaf_udp"].append(panels)
        return P()

    def lifx_udp(self) -> asyncio.DatagramProtocol:
        fakes = self
        mac = bytes.fromhex("d073d5000001") + b"\0\0"

        class P(asyncio.DatagramProtocol):
            def connection_made(self, transport):  # noqa: ANN001
                self.t = transport

            def reply(self, addr, msg_type: int, payload: bytes) -> None:  # noqa: ANN001
                from glowbo.devices.lifx import packet
                self.t.sendto(packet(msg_type, payload, target=mac), addr)

            def datagram_received(self, data, addr):  # noqa: ANN001
                msg_type = struct.unpack("<H", data[32:34])[0]
                payload = data[36:]
                s = fakes.lifx
                if msg_type == 2:
                    self.reply(addr, 3, struct.pack("<BI", 1, 56700))
                elif msg_type == 101:
                    label = s["label"].encode().ljust(32, b"\0")
                    self.reply(addr, 107, struct.pack("<HHHHhH", s["hue"], s["sat"], s["bri"], s["kelvin"], 0,
                                                      s["power"]) + label + b"\0" * 8)
                elif msg_type == 102:
                    _r, h, sat, b, k, dur = struct.unpack("<BHHHHI", payload[:13])
                    s.update(hue=h, sat=sat, bri=b, kelvin=k)
                    fakes.log["lifx"].append(("SetColor", h, sat, b, k, dur))
                elif msg_type == 117:
                    level, dur = struct.unpack("<HI", payload[:6])
                    s["power"] = level
                    fakes.log["lifx"].append(("SetPower", level, dur))
        return P()

    def govee_udp(self) -> asyncio.DatagramProtocol:
        fakes = self
        state = {"onOff": 1, "brightness": 70, "color": {"r": 0, "g": 120, "b": 255}, "colorTemInKelvin": 0}

        class P(asyncio.DatagramProtocol):
            def connection_made(self, transport):  # noqa: ANN001
                self.t = transport

            def datagram_received(self, data, addr):  # noqa: ANN001
                msg = json.loads(data)["msg"]
                if msg["cmd"] == "devStatus":
                    self.t.sendto(json.dumps({"msg": {"cmd": "devStatus", "data": state}}).encode(), (addr[0], 4002))
                else:
                    fakes.log["govee"].append(msg)
        return P()

    async def start(self) -> list:
        runners = []
        for app, port in ((self.wled_app(), WLED_PORT), (self.nanoleaf_app(), NANOLEAF_PORT),
                          (self.elgato_app(), ELGATO_PORT), (self.bridge_app(), BRIDGE_PORT),
                          (self.hass_app(), HASS_PORT)):
            runner = web.AppRunner(app, access_log=None)
            await runner.setup()
            await web.TCPSite(runner, "127.0.0.1", port).start()
            runners.append(runner)
        loop = asyncio.get_running_loop()
        for factory, port in ((self.nanoleaf_udp, 60222), (self.lifx_udp, 56700), (self.govee_udp, 4003)):
            t, _ = await loop.create_datagram_endpoint(factory, local_addr=("127.0.0.1", port))
            runners.append(t)
        return runners


async def main() -> None:
    fakes = Fakes()
    await fakes.start()
    print(__doc__)
    print("Fakes running. Ctrl+C to stop.")
    while True:
        await asyncio.sleep(5)
        busy = {k: len(v) for k, v in fakes.log.items() if v}
        if busy:
            print("received:", busy)


if __name__ == "__main__":
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    asyncio.run(main())
