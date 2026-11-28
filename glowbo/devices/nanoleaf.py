"""Nanoleaf panels (Light Panels, Canvas, Shapes, Elements, Lines) over the OpenAPI.

Pairing: hold the controller's power button 5-7 s until the lights flash, then POST
/api/v1/new within ~30 s for a token. Colours stream through External Control v2 (UDP
port 60222, a per-panel colour plus a transition), so moods and sync glide instead of
stepping. Power, white temperature and the panel's own scenes go through REST.
"""

from __future__ import annotations

import asyncio
import colorsys
import struct

from .. import protocol as P
from .base import DeviceError, NetLight, bri_from, bri_to, split_host

EXT_PORT = 60222
NO_LEDS = {1, 12, 16, 19, 20}  # rhythm module, controllers, connectors: no LEDs


class NanoleafLight(NetLight):
    kind = "nanoleaf"
    label = "Nanoleaf"
    mdns_type = "_nanoleafapi._tcp.local."
    default_port = 16021
    max_rate = 20.0

    def __init__(self, mgr, cfg: dict):
        super().__init__(mgr, cfg)
        self.token = cfg.get("token", "")
        self._effects: list[str] = []
        self._panels: list[int] = []
        self._ct_k = [1200, 6500]
        self._ext = False
        self._udp: asyncio.DatagramTransport | None = None

    def caps(self) -> dict:
        return {**super().caps(), "effects": self._effects, "ct_k": self._ct_k}

    def _url(self, path: str = "") -> str:
        return f"http://{self.host}:{self.port}/api/v1/{self.token}{path}"

    async def probe(self) -> None:
        async with self._mgr.http.get(self._url("/")) as r:
            if r.status == 401:
                raise DeviceError("the Nanoleaf rejected Glowbo's token: pair it again")
            r.raise_for_status()
            d = await r.json(content_type=None)
        st = d.get("state", {})
        self.model, self.firmware = d.get("model") or self.model, d.get("firmwareVersion")
        self._effects = d.get("effects", {}).get("effectsList", self._effects)
        layout = d.get("panelLayout", {}).get("layout", {}).get("positionData", [])
        self._panels = [p["panelId"] for p in layout if p.get("shapeType") not in NO_LEDS] or self._panels
        ct = st.get("ct", {})
        self._ct_k = [ct.get("min", 1200), ct.get("max", 6500)]
        self.on = bool(st.get("on", {}).get("value"))
        self.bri = bri_from(st.get("brightness", {}).get("value", 50), 100)
        mode = st.get("colorMode")
        if mode == "ct":
            self.ct, self.xy = P.kelvin_to_mireds(ct.get("value", 4000)), None
            self.effect = "none"
        elif mode == "hs":
            h, s = st.get("hue", {}).get("value", 0), st.get("sat", {}).get("value", 0)
            rgb = tuple(c * 255 for c in colorsys.hsv_to_rgb(h / 360, s / 100, 1))
            self.rgb, self.xy, self.ct, self.effect = rgb, P.rgb_to_xy(*rgb), None, "none"
        elif not self._ext:
            self.effect = d.get("effects", {}).get("select", "none")

    async def _put(self, path: str, body: dict) -> None:
        async with self._mgr.http.put(self._url(path), json=body) as r:
            r.raise_for_status()

    async def _ext_frame(self, rgb, bri: float, transition: int) -> None:
        if not self._ext:
            await self._put("/effects", {"write": {"command": "display", "animType": "extControl",
                                                   "extControlVersion": "v2"}})
            self._ext = True
        if self._udp is None or self._udp.is_closing():
            loop = asyncio.get_running_loop()
            self._udp, _ = await loop.create_datagram_endpoint(asyncio.DatagramProtocol,
                                                               remote_addr=(self.host, EXT_PORT))
        s = P.clamp_bri(bri) / 254  # external control frames are raw colour: brightness goes in here
        r, g, b = (int(max(0, min(255, round(c * s)))) for c in rgb)
        frame = struct.pack(">H", len(self._panels)) + b"".join(
            struct.pack(">HBBBBH", pid, r, g, b, 0, max(0, min(0xFFFF, transition))) for pid in self._panels)
        self._udp.sendto(frame)

    async def send(self, cmd: dict) -> None:
        trans = int(cmd.get("transition", 0))
        if "on" in cmd:  # only present when it changes (the queue adds on=True for an off light)
            await self._put("/state", {"on": {"value": bool(cmd["on"])}})
            if not cmd["on"]:
                self._ext = False
                return
        effect = cmd.get("effect")
        if isinstance(effect, str) and effect != "none" and effect in self._effects:
            await self._put("/effects", {"select": effect})
            self._ext = False
            if "bri" in cmd:
                await self._put("/state", {"brightness": {"value": bri_to(100, cmd["bri"]), "duration": trans // 10}})
            return
        if "ct" in cmd:
            k = max(self._ct_k[0], min(self._ct_k[1], P.mireds_to_kelvin(cmd["ct"])))
            body = {"ct": {"value": k}}
            if "bri" in cmd:
                body["brightness"] = {"value": bri_to(100, cmd["bri"]), "duration": trans // 10}
            await self._put("/state", body)
            self._ext = False
            return
        if "rgb" in cmd or (self._ext and "bri" in cmd):
            if self._panels:
                await self._ext_frame(cmd.get("rgb") or self.rgb or (255, 255, 255), cmd.get("bri", self.bri or 254), trans)
                return
            h, s, _ = colorsys.rgb_to_hsv(*(c / 255 for c in (cmd.get("rgb") or self.rgb or (255, 255, 255))))
            await self._put("/state", {"hue": {"value": round(h * 360)}, "sat": {"value": round(s * 100)}})
        if "bri" in cmd:
            await self._put("/state", {"brightness": {"value": bri_to(100, cmd["bri"]), "duration": trans // 10}})

    async def shutdown(self) -> None:
        if self._udp:
            self._udp.close()

    @classmethod
    async def from_mdns(cls, mgr, host: str, port: int, props: dict) -> list[dict]:
        return [cls._candidate(host, port, props.get("id") or host, props.get("md") or "Nanoleaf")]

    @classmethod
    async def from_host(cls, mgr, host: str, **extra) -> list[dict]:
        h, p = split_host(host, cls.default_port)
        return [cls._candidate(h, p, h, "Nanoleaf")]

    @classmethod
    def _candidate(cls, host: str, port: int, ident: str, model: str) -> dict:
        return {"kind": cls.kind, "id": f"nanoleaf:{ident}", "name": model, "host": host, "port": port, "model": model,
                "pair": "button",
                "hint": "Hold the power button on the Nanoleaf controller for 5-7 seconds until the lights flash, "
                        "then click Pair within 30 seconds."}

    @classmethod
    async def setup(cls, mgr, cand: dict, **extra) -> list[dict]:
        base = f"http://{cand['host']}:{cand['port']}/api/v1"
        async with mgr.http.post(f"{base}/new") as r:
            if r.status in (401, 403):
                raise DeviceError("The Nanoleaf isn't in pairing mode: hold its power button 5-7 s until the "
                                  "lights flash, then click Pair again.")
            r.raise_for_status()
            token = (await r.json(content_type=None))["auth_token"]
        async with mgr.http.get(f"{base}/{token}/") as r:
            r.raise_for_status()
            info = await r.json(content_type=None)
        return [{"kind": cls.kind, "id": cand["id"], "name": info.get("name") or cand["name"], "host": cand["host"],
                 "port": cand["port"], "model": info.get("model") or cand.get("model"), "token": token}]
