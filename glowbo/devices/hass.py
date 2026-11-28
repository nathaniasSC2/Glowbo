"""Home Assistant: every `light.*` entity becomes a Glowbo light, which covers Zigbee,
Z-Wave, Matter, Tuya, IKEA, LIFX/Hue via HA and the rest of HA's integrations.

Needs the HA URL and a long-lived access token (HA > your profile > Security > Long-lived
access tokens). Uses the REST API; HA and the lights behind it add latency, so the rate
is capped low. Moods glide fine, and screen sync works but is gentler than direct lights.
"""

from __future__ import annotations

from .. import protocol as P
from .base import DeviceError, NetLight, bri_from, bri_to

COLOUR_MODES = {"hs", "xy", "rgb", "rgbw", "rgbww"}


def _base(url: str) -> str:
    url = url.strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        url = "http://" + url
    if url.count(":") == 1:  # no port given
        url += ":8123"
    return url


class HassLight(NetLight):
    kind = "hass"
    label = "Home Assistant"
    mdns_type = "_home-assistant._tcp.local."
    default_port = 8123
    max_rate = 5.0

    def __init__(self, mgr, cfg: dict):
        super().__init__(mgr, cfg)
        self.url, self.token, self.entity = cfg.get("url", ""), cfg.get("token", ""), cfg.get("entity_id", "")
        self._caps = {"color": True, "ct": True, "ct_k": [2000, 6500], "effects": []}

    def caps(self) -> dict:
        return {**super().caps(), **self._caps, "host": self.url}

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.token}"}

    async def probe(self) -> None:
        async with self._mgr.http.get(f"{self.url}/api/states/{self.entity}", headers=self._headers()) as r:
            if r.status == 401:
                raise DeviceError("Home Assistant rejected the token")
            r.raise_for_status()
            st = await r.json(content_type=None)
        if st.get("state") == "unavailable":
            raise DeviceError("Home Assistant says this light is unavailable")
        a = st.get("attributes", {})
        modes = set(a.get("supported_color_modes") or [])
        self._caps = {"color": bool(modes & COLOUR_MODES), "ct": "color_temp" in modes,
                      "ct_k": [a.get("min_color_temp_kelvin", 2000), a.get("max_color_temp_kelvin", 6500)],
                      "effects": [e for e in (a.get("effect_list") or []) if e.lower() not in ("none", "off")]}
        self.on = st.get("state") == "on"
        if a.get("brightness") is not None:
            self.bri = bri_from(a["brightness"], 255)
        self.effect = a.get("effect") or "none"
        if a.get("color_mode") == "color_temp" and a.get("color_temp_kelvin"):
            self.ct, self.xy = P.kelvin_to_mireds(a["color_temp_kelvin"]), None
        elif a.get("xy_color"):
            self.xy, self.ct = tuple(a["xy_color"]), None
        if a.get("friendly_name") and not self.cfg.get("renamed"):
            self.name = a["friendly_name"]

    async def _call(self, service: str, data: dict) -> None:
        async with self._mgr.http.post(f"{self.url}/api/services/light/{service}", json=data,
                                       headers=self._headers()) as r:
            r.raise_for_status()

    async def send(self, cmd: dict) -> None:
        data: dict = {"entity_id": self.entity}
        if "transition" in cmd:
            data["transition"] = int(cmd["transition"]) / 10
        if cmd.get("on") is False:
            await self._call("turn_off", data)
            return
        if "bri" in cmd:
            data["brightness"] = bri_to(255, cmd["bri"], 1)
        if "xy" in cmd and self._caps["color"]:
            data["xy_color"] = [round(cmd["xy"][0], 4), round(cmd["xy"][1], 4)]
        if "ct" in cmd and self._caps["ct"]:
            data["color_temp_kelvin"] = P.mireds_to_kelvin(cmd["ct"])
        effect = cmd.get("effect")
        if isinstance(effect, str) and effect != "none":
            data["effect"] = effect
        await self._call("turn_on", data)

    @classmethod
    async def from_mdns(cls, mgr, host: str, port: int, props: dict) -> list[dict]:
        url = props.get("internal_url") or props.get("base_url") or f"http://{host}:{port}"
        return [cls._server(url, props.get("location_name") or "Home Assistant")]

    @classmethod
    async def from_host(cls, mgr, host: str, **extra) -> list[dict]:
        return [cls._server(_base(host), "Home Assistant")]

    @classmethod
    def _server(cls, url: str, name: str) -> dict:
        return {"kind": cls.kind, "id": f"hass-server:{url}", "name": name, "host": url, "url": url,
                "model": "Home Assistant", "pair": "token",
                "hint": "Paste a long-lived access token (Home Assistant > your profile > Security). Every light "
                        "in HA gets added; forget the ones you don't want."}

    @classmethod
    async def setup(cls, mgr, cand: dict, token: str = "", **extra) -> list[dict]:
        if not token:
            raise DeviceError("Home Assistant needs a long-lived access token")
        url = _base(cand.get("url") or cand["host"])
        async with mgr.http.get(f"{url}/api/states", headers={"Authorization": f"Bearer {token}"}) as r:
            if r.status == 401:
                raise DeviceError("Home Assistant rejected that token")
            r.raise_for_status()
            states = await r.json(content_type=None)
        lights = [s for s in states if s.get("entity_id", "").startswith("light.")]
        if not lights:
            raise DeviceError("Connected, but Home Assistant has no light entities")
        return [{"kind": cls.kind, "id": f"hass:{s['entity_id']}",
                 "name": s.get("attributes", {}).get("friendly_name") or s["entity_id"], "url": url,
                 "host": url, "token": token, "entity_id": s["entity_id"], "model": "via Home Assistant"}
                for s in lights]
