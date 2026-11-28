"""Philips Hue Bridge (v2 / "square") over CLIP v2.

Pairing: press the round link button on the bridge, then POST /api within ~30 s for an
application key. Every light on the bridge becomes its own Glowbo light, and the
bridge's own effects (candle, fire, prism...) show up per light.

The bridge uses a self-signed certificate, so TLS verification is off (LAN only). The
bridge also rate-limits (~10 light commands/s overall), so the per-light rate is
modest; the fast path for many bridge lights at once would be the Entertainment API
(DTLS), a good next contribution.
"""

from __future__ import annotations

from .. import protocol as P
from .base import DeviceError, NetLight, bri_from, split_host


class HueBridgeLight(NetLight):
    kind = "hue-bridge"
    label = "Hue Bridge"
    mdns_type = "_hue._tcp.local."
    default_port = 443
    max_rate = 6.0

    def __init__(self, mgr, cfg: dict):
        super().__init__(mgr, cfg)
        self.key = cfg.get("key", "")
        self.light_id = cfg.get("light_id", "")
        self.scheme = cfg.get("scheme", "https")  # "http" only for tools/fake_lights.py
        self._caps = {"color": True, "ct": True, "ct_k": [2000, 6500], "effects": []}

    def caps(self) -> dict:
        return {**super().caps(), **self._caps}

    def _url(self, path: str) -> str:
        return f"{self.scheme}://{self.host}:{self.port}/clip/v2/resource{path}"

    def _headers(self) -> dict:
        return {"hue-application-key": self.key}

    async def probe(self) -> None:
        async with self._mgr.http.get(self._url(f"/light/{self.light_id}"), headers=self._headers(), ssl=False) as r:
            if r.status in (401, 403):
                raise DeviceError("the bridge rejected Glowbo's key: pair it again")
            r.raise_for_status()
            light = (await r.json(content_type=None))["data"][0]
        self.on = bool(light.get("on", {}).get("on"))
        self.bri = bri_from(light.get("dimming", {}).get("brightness", 50), 100)
        ct = light.get("color_temperature") or {}
        schema = ct.get("mirek_schema") or {}
        effects = [e for e in (light.get("effects") or {}).get("effect_values", []) if e != "no_effect"]
        self._caps = {"color": "color" in light, "ct": bool(ct),
                      "ct_k": [P.mireds_to_kelvin(schema.get("mirek_maximum", 500)),
                               P.mireds_to_kelvin(schema.get("mirek_minimum", 153))],
                      "effects": effects}
        status = (light.get("effects") or {}).get("status", "no_effect")
        self.effect = status if status != "no_effect" else "none"
        if ct.get("mirek_valid") and ct.get("mirek"):
            self.ct, self.xy = int(ct["mirek"]), None
        elif light.get("color", {}).get("xy"):
            xy = light["color"]["xy"]
            self.xy, self.ct = (xy["x"], xy["y"]), None

    async def send(self, cmd: dict) -> None:
        body: dict = {}
        if "on" in cmd:
            body["on"] = {"on": bool(cmd["on"])}
        if "bri" in cmd:
            body["dimming"] = {"brightness": max(1.0, round(P.clamp_bri(cmd["bri"]) / 254 * 100, 1))}
        if "xy" in cmd and self._caps["color"]:
            body["color"] = {"xy": {"x": round(cmd["xy"][0], 4), "y": round(cmd["xy"][1], 4)}}
        if "ct" in cmd and self._caps["ct"]:
            body["color_temperature"] = {"mirek": P.clamp_mireds(cmd["ct"])}
        if "transition" in cmd:
            body["dynamics"] = {"duration": int(cmd["transition"]) * 100}
        effect = cmd.get("effect")
        if effect is not None:
            body["effects"] = {"effect": "no_effect" if effect in (0, "none") else effect}
        if not body:
            return
        async with self._mgr.http.put(self._url(f"/light/{self.light_id}"), json=body, headers=self._headers(),
                                      ssl=False) as r:
            r.raise_for_status()

    @classmethod
    async def from_mdns(cls, mgr, host: str, port: int, props: dict) -> list[dict]:
        return [cls._candidate(host, cls.default_port, props.get("bridgeid") or host, props.get("modelid"))]

    @classmethod
    async def from_host(cls, mgr, host: str, **extra) -> list[dict]:
        scheme = "http" if host.strip().startswith("http://") else "https"
        h, p = split_host(host, cls.default_port)
        async with mgr.http.get(f"{scheme}://{h}:{p}/api/0/config", ssl=False) as r:
            r.raise_for_status()
            cfg = await r.json(content_type=None)
        if "bridgeid" not in cfg:
            raise ValueError(f"{host} doesn't look like a Hue Bridge")
        return [{**cls._candidate(h, p, cfg["bridgeid"], cfg.get("modelid")), "scheme": scheme}]

    @classmethod
    def _candidate(cls, host: str, port: int, bridge_id: str, model: str | None) -> dict:
        return {"kind": cls.kind, "id": f"huebridge:{bridge_id.lower()}", "name": "Hue Bridge", "host": host,
                "port": port, "model": model or "Hue Bridge", "bridge_id": bridge_id.lower(), "pair": "button",
                "hint": "Press the round link button on top of the Hue Bridge, then click Pair within 30 seconds."}

    @classmethod
    async def setup(cls, mgr, cand: dict, **extra) -> list[dict]:
        scheme = cand.get("scheme", "https")
        base = f"{scheme}://{cand['host']}:{cand['port']}"
        async with mgr.http.post(f"{base}/api", json={"devicetype": "glowbo#pc", "generateclientkey": True},
                                 ssl=False) as r:
            r.raise_for_status()
            reply = (await r.json(content_type=None))[0]
        if "error" in reply:
            raise DeviceError("The bridge says the link button wasn't pressed. Press it, then click Pair again "
                              "within 30 seconds.")
        key = reply["success"]["username"]
        async with mgr.http.get(f"{base}/clip/v2/resource/light", headers={"hue-application-key": key}, ssl=False) as r:
            r.raise_for_status()
            lights = (await r.json(content_type=None))["data"]
        if not lights:
            raise DeviceError("Paired, but the bridge has no lights yet.")
        return [{"kind": cls.kind, "id": f"{cand['id']}:{lt['id'][:8]}", "name": lt.get("metadata", {}).get("name"),
                 "host": cand["host"], "port": cand["port"], "key": key, "light_id": lt["id"],
                 "model": "Hue (via bridge)", "scheme": scheme} for lt in lights]
