"""Elgato Key Light / Key Light Air / Ring Light (white) and Light Strip (colour), HTTP on 9123.

Elgato's "temperature" value is mireds (143 = 7000 K ... 344 = 2900 K), so white
temperature maps straight across. No pairing; found over mDNS (_elg._tcp).
"""

from __future__ import annotations

import colorsys

from .. import protocol as P
from .base import NetLight, bri_from, bri_to, split_host


class ElgatoLight(NetLight):
    kind = "elgato"
    label = "Elgato"
    mdns_type = "_elg._tcp.local."
    default_port = 9123
    max_rate = 10.0

    def __init__(self, mgr, cfg: dict):
        super().__init__(mgr, cfg)
        self._colour = bool(cfg.get("colour"))

    def caps(self) -> dict:
        return {**super().caps(), "color": self._colour, "ct_k": [2900, 7000]}

    def _url(self, path: str) -> str:
        return f"http://{self.host}:{self.port}{path}"

    async def probe(self) -> None:
        async with self._mgr.http.get(self._url("/elgato/lights")) as r:
            r.raise_for_status()
            light = (await r.json(content_type=None))["lights"][0]
        self.on = bool(light.get("on"))
        self.bri = bri_from(light.get("brightness", 50), 100)
        if "hue" in light:
            self._colour = self.cfg["colour"] = True
        if self._colour and light.get("saturation", 0) > 5 and "temperature" not in light:
            rgb = tuple(c * 255 for c in colorsys.hsv_to_rgb(light["hue"] / 360, light["saturation"] / 100, 1))
            self.rgb, self.xy, self.ct = rgb, P.rgb_to_xy(*rgb), None
        elif "temperature" in light:
            self.ct, self.xy = int(light["temperature"]), None

    async def send(self, cmd: dict) -> None:
        light: dict = {}
        if "on" in cmd:
            light["on"] = 1 if cmd["on"] else 0
        if "bri" in cmd:
            light["brightness"] = bri_to(100, cmd["bri"], 3)
        if "ct" in cmd:
            light["temperature"] = max(143, min(344, int(cmd["ct"])))
        elif "rgb" in cmd and self._colour:
            h, s, _ = colorsys.rgb_to_hsv(*(c / 255 for c in cmd["rgb"]))
            light["hue"], light["saturation"] = round(h * 360, 1), round(s * 100, 1)
        if not light:
            return
        async with self._mgr.http.put(self._url("/elgato/lights"), json={"numberOfLights": 1, "lights": [light]}) as r:
            r.raise_for_status()

    @classmethod
    async def from_mdns(cls, mgr, host: str, port: int, props: dict) -> list[dict]:
        return await cls.from_host(mgr, f"{host}:{port}")

    @classmethod
    async def from_host(cls, mgr, host: str, **extra) -> list[dict]:
        h, p = split_host(host, cls.default_port)
        async with mgr.http.get(f"http://{h}:{p}/elgato/accessory-info") as r:
            r.raise_for_status()
            info = await r.json(content_type=None)
        product = info.get("productName") or "Elgato light"
        return [{"kind": cls.kind, "id": f"elgato:{info.get('serialNumber') or h}",
                 "name": info.get("displayName") or product, "host": h, "port": p, "model": product,
                 "colour": "strip" in product.lower(), "pair": "none"}]
