"""Govee lights over the LAN API (UDP). The device needs "LAN Control" switched on in the
Govee Home app (device > settings).

  scan:     multicast 239.255.255.250:4001, replies arrive on our port 4002
  commands: JSON to <device>:4003 (turn, brightness, colorwc); devStatus replies on 4002

Only one socket per PC can own port 4002, so a single hub shares it between all Govee
lights. No transitions on Govee's side, so the rate is capped to keep it happy.
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket

from .. import protocol as P
from .base import DeviceError, NetLight, bri_from, bri_to, colour_rgb, split_host

log = logging.getLogger("glowbo.govee")
SCAN_ADDR = ("239.255.255.250", 4001)
LISTEN_PORT = 4002
CMD_PORT = 4003


class _Hub(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.transport: asyncio.DatagramTransport | None = None
        self.scans: list[dict] = []
        self.status: dict[str, list[asyncio.Future]] = {}

    def datagram_received(self, data: bytes, addr) -> None:  # noqa: ANN001
        try:
            msg = json.loads(data.decode("utf-8", "ignore")).get("msg", {})
        except ValueError:
            return
        if msg.get("cmd") == "scan":
            self.scans.append(msg.get("data", {}))
        elif msg.get("cmd") == "devStatus":
            for fut in self.status.pop(addr[0], []):
                if not fut.done():
                    fut.set_result(msg.get("data", {}))

    def send(self, ip: str, cmd: str, data: dict, port: int = CMD_PORT) -> None:
        assert self.transport is not None
        self.transport.sendto(json.dumps({"msg": {"cmd": cmd, "data": data}}).encode(), (ip, port))

    async def dev_status(self, ip: str, port: int = CMD_PORT, timeout: float = 2.0) -> dict:
        fut = asyncio.get_running_loop().create_future()
        self.status.setdefault(ip, []).append(fut)
        self.send(ip, "devStatus", {}, port)
        return await asyncio.wait_for(fut, timeout)


_hub: _Hub | None = None


async def hub() -> _Hub:
    global _hub
    if _hub is None or _hub.transport is None or _hub.transport.is_closing():
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        try:
            sock.bind(("", LISTEN_PORT))
        except OSError as e:
            sock.close()
            raise DeviceError(f"UDP port {LISTEN_PORT} is taken (is the Govee desktop app running?): {e}") from e
        loop = asyncio.get_running_loop()
        proto = _Hub()
        proto.transport, _ = await loop.create_datagram_endpoint(lambda: proto, sock=sock)
        _hub = proto
    return _hub


class GoveeLight(NetLight):
    kind = "govee"
    label = "Govee"
    default_port = CMD_PORT
    max_rate = 8.0

    def caps(self) -> dict:
        return {**super().caps(), "ct_k": [2000, 9000]}

    async def probe(self) -> None:
        d = await (await hub()).dev_status(self.host, self.port)
        self.on = bool(d.get("onOff"))
        self.bri = bri_from(d.get("brightness", 50), 100)
        k = d.get("colorTemInKelvin") or 0
        if k:
            self.ct, self.xy = P.kelvin_to_mireds(k), None
        elif d.get("color"):
            c = d["color"]
            rgb = (c.get("r", 0), c.get("g", 0), c.get("b", 0))
            if max(rgb) > 0:
                self.rgb, self.xy, self.ct = rgb, P.rgb_to_xy(*rgb), None

    async def send(self, cmd: dict) -> None:
        h = await hub()
        if "on" in cmd:
            h.send(self.host, "turn", {"value": 1 if cmd["on"] else 0}, self.port)
            if not cmd["on"]:
                return
        if "ct" in cmd:
            k = max(2000, min(9000, P.mireds_to_kelvin(cmd["ct"])))
            h.send(self.host, "colorwc", {"color": {"r": 0, "g": 0, "b": 0}, "colorTemInKelvin": k}, self.port)
        elif "rgb" in cmd:
            r, g, b = colour_rgb(cmd)  # type: ignore[misc]
            h.send(self.host, "colorwc", {"color": {"r": r, "g": g, "b": b}, "colorTemInKelvin": 0}, self.port)
        if "bri" in cmd:
            h.send(self.host, "brightness", {"value": bri_to(100, cmd["bri"], 1)}, self.port)

    @classmethod
    async def discover(cls, mgr, timeout: float) -> list[dict]:
        try:
            h = await hub()
        except DeviceError as e:
            log.info("Govee discovery off: %s", e)
            return []
        h.scans.clear()
        h.send(SCAN_ADDR[0], "scan", {"account_topic": "reserve"}, SCAN_ADDR[1])
        await asyncio.sleep(min(timeout, 2.5))
        out = {}
        for d in h.scans:
            if d.get("ip"):
                out[d.get("device") or d["ip"]] = {
                    "kind": cls.kind, "id": f"govee:{d.get('device') or d['ip']}", "name": d.get("sku") or "Govee",
                    "host": d["ip"], "port": CMD_PORT, "model": d.get("sku"), "pair": "none"}
        return list(out.values())

    @classmethod
    async def from_host(cls, mgr, host: str, **extra) -> list[dict]:
        h, p = split_host(host, CMD_PORT)
        try:
            await (await hub()).dev_status(h, p)
        except asyncio.TimeoutError as e:
            raise DeviceError(f"No answer from {h}. Is LAN Control on for it in the Govee Home app?") from e
        return [{"kind": cls.kind, "id": f"govee:{h}", "name": "Govee", "host": h, "port": p, "model": "Govee",
                 "pair": "none"}]
