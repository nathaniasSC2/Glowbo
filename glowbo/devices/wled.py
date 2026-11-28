"""WLED (ESP8266/ESP32 LED strips) over its JSON API: https://kno.wled.ge/interfaces/json-api/

Colour and brightness go to the main segment with WLED's own transition ("tt", 100 ms
units, the same as Glowbo's), so moods glide on the strip itself. The strip's effect
list (100+ effects) shows up in the Effects tab. No pairing.
"""

from __future__ import annotations

from .. import protocol as P
from .base import NetLight, bri_from, bri_to, colour_rgb, split_host


class WledLight(NetLight):
    kind = "wled"
    label = "WLED"
    mdns_type = "_wled._tcp.local."
    default_port = 80
    max_rate = 15.0

    def __init__(self, mgr, cfg: dict):
        super().__init__(mgr, cfg)
        self._effects: list[str] = []

    def caps(self) -> dict:
        return {**super().caps(), "effects": self._effects[1:]}  # 0 is "Solid"

    def _url(self, path: str) -> str:
        return f"http://{self.host}:{self.port}{path}"

    async def probe(self) -> None:
        async with self._mgr.http.get(self._url("/json")) as r:
            r.raise_for_status()
            d = await r.json(content_type=None)
        info, st = d.get("info", {}), d.get("state", {})
        self._effects = d.get("effects") or self._effects
        self.model = f"WLED {info.get('arch', '')}".strip()
        self.firmware = info.get("ver")
        self.on = bool(st.get("on"))
        self.bri = bri_from(st.get("bri", 128), 255)
        segs = st.get("seg") or [{}]
        seg = segs[min(st.get("mainseg", 0), len(segs) - 1)] if isinstance(segs, list) else segs
        fx = seg.get("fx", 0)
        self.effect = self._effects[fx] if 0 < fx < len(self._effects) else "none"
        col = (seg.get("col") or [[255, 160, 80]])[0][:3]
        if self.effect == "none" and max(col) > 0:
            self.rgb, self.xy, self.ct = tuple(col), P.rgb_to_xy(*col), None

    async def send(self, cmd: dict) -> None:
        body: dict = {}
        if "on" in cmd:
            body["on"] = bool(cmd["on"])
        if "bri" in cmd:
            body["bri"] = bri_to(255, cmd["bri"], 1)
        if "transition" in cmd:
            body["tt"] = int(cmd["transition"])
        seg: dict = {}
        rgb = colour_rgb(cmd)
        if rgb:
            seg["col"] = [list(rgb)]
        effect = cmd.get("effect")
        if effect in (0, "none") or (rgb and effect is None):
            seg["fx"] = 0  # a plain colour means Solid
        elif effect in self._effects:
            seg["fx"] = self._effects.index(effect)
        if "effect_speed" in cmd:
            seg["sx"] = max(0, min(255, int(cmd["effect_speed"])))
        if seg:
            body["seg"] = seg  # a single object applies to the main segment
        async with self._mgr.http.post(self._url("/json/state"), json=body) as r:
            r.raise_for_status()

    @classmethod
    async def from_mdns(cls, mgr, host: str, port: int, props: dict) -> list[dict]:
        return await cls.from_host(mgr, f"{host}:{port}")

    @classmethod
    async def from_host(cls, mgr, host: str, **extra) -> list[dict]:
        h, p = split_host(host, cls.default_port)
        async with mgr.http.get(f"http://{h}:{p}/json/info") as r:
            r.raise_for_status()
            info = await r.json(content_type=None)
        if "leds" not in info:
            raise ValueError(f"{host} doesn't look like a WLED device")
        return [{"kind": cls.kind, "id": f"wled:{info.get('mac') or h}", "name": info.get("name") or "WLED",
                 "host": h, "port": p, "model": "WLED", "pair": "none"}]
