"""LIFX bulbs and strips over the LAN protocol (UDP 56700): https://lan.developer.lifx.com/

Discovery is a broadcast GetService; state is Get -> LightState. Colour is HSBK with a
transition in milliseconds, so moods glide natively. No pairing.
"""

from __future__ import annotations

import asyncio
import colorsys
import contextlib
import socket
import struct

from .. import protocol as P
from .base import NetLight, bri_from, split_host

PORT = 56700
SOURCE = 0x474C4F57  # "GLOW"
GET_SERVICE, STATE_SERVICE = 2, 3
GET, SET_COLOR, LIGHT_STATE, SET_LIGHT_POWER = 101, 102, 107, 117


def packet(msg_type: int, payload: bytes = b"", target: bytes = b"\0" * 8, tagged: bool = False, seq: int = 0) -> bytes:
    flags = 1024 | (1 << 12) | ((1 if tagged else 0) << 13)  # protocol 1024, addressable, tagged
    header = struct.pack("<HHI", 36 + len(payload), flags, SOURCE)
    address = target[:8].ljust(8, b"\0") + b"\0" * 6 + struct.pack("<BB", 0, seq & 0xFF)
    proto = struct.pack("<QHH", 0, msg_type, 0)
    return header + address + proto + payload


def parse(data: bytes) -> tuple[int, bytes, bytes] | None:
    if len(data) < 36:
        return None
    size = struct.unpack("<H", data[:2])[0]
    return struct.unpack("<H", data[32:34])[0], data[8:16], data[36:size]


def parse_state(payload: bytes) -> dict:
    h, s, b, k, _r, power = struct.unpack("<HHHHhH", payload[:12])
    label = payload[12:44].split(b"\0")[0].decode("utf-8", "ignore")
    return {"hue": h, "sat": s, "bri": b, "kelvin": k, "power": power, "label": label}


class _Collector(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.replies: list[tuple[bytes, tuple]] = []
        self.waiters: list[tuple[int, asyncio.Future]] = []

    def datagram_received(self, data: bytes, addr) -> None:  # noqa: ANN001
        self.replies.append((data, addr))
        msg = parse(data)
        if msg:
            for want, fut in list(self.waiters):
                if want == msg[0] and not fut.done():
                    fut.set_result((msg, addr))


class LifxLight(NetLight):
    kind = "lifx"
    label = "LIFX"
    default_port = PORT
    max_rate = 20.0

    def __init__(self, mgr, cfg: dict):
        super().__init__(mgr, cfg)
        self.target = bytes.fromhex(cfg.get("mac", "00" * 8).replace(":", ""))[:8].ljust(8, b"\0")
        self._t: asyncio.DatagramTransport | None = None
        self._p: _Collector | None = None
        self._hsbk = [0, 0, 65535, 3500]
        self._seq = 0

    def caps(self) -> dict:
        return {**super().caps(), "ct_k": [1500, 9000]}

    async def _sock(self) -> tuple[asyncio.DatagramTransport, _Collector]:
        if self._t is None or self._t.is_closing():
            loop = asyncio.get_running_loop()
            self._t, self._p = await loop.create_datagram_endpoint(_Collector, remote_addr=(self.host, self.port))
        return self._t, self._p  # type: ignore[return-value]

    def _send_raw(self, t: asyncio.DatagramTransport, msg_type: int, payload: bytes = b"") -> None:
        self._seq = (self._seq + 1) & 0xFF
        everyone = self.target == b"\0" * 8  # MAC unknown: address "all devices" at this IP
        t.sendto(packet(msg_type, payload, self.target, tagged=everyone, seq=self._seq))

    async def probe(self) -> None:
        t, p = await self._sock()
        fut = asyncio.get_running_loop().create_future()
        p.waiters.append((LIGHT_STATE, fut))
        try:
            self._send_raw(t, GET)
            (msg, _addr) = await asyncio.wait_for(fut, 2.0)
        finally:
            p.waiters = [w for w in p.waiters if w[1] is not fut]
        st = parse_state(msg[2])
        self._hsbk = [st["hue"], st["sat"], st["bri"], st["kelvin"]]
        self.on = st["power"] > 0
        self.bri = bri_from(st["bri"], 65535)
        if st["label"] and st["label"] != self.name and not self.cfg.get("renamed"):
            self.name = st["label"]
            self._mgr.save()
        if st["sat"] < 300:
            self.ct, self.xy = P.kelvin_to_mireds(st["kelvin"]), None
        else:
            rgb = tuple(c * 255 for c in colorsys.hsv_to_rgb(st["hue"] / 65535, st["sat"] / 65535, 1))
            self.rgb, self.xy, self.ct = rgb, P.rgb_to_xy(*rgb), None

    async def send(self, cmd: dict) -> None:
        t, _ = await self._sock()
        ms = int(cmd.get("transition", 0)) * 100
        h, s, b, k = self._hsbk
        if "rgb" in cmd:
            hh, ss, _ = colorsys.rgb_to_hsv(*(c / 255 for c in cmd["rgb"]))
            h, s = int(hh * 65535), int(ss * 65535)
        if "ct" in cmd:
            s, k = 0, max(1500, min(9000, P.mireds_to_kelvin(cmd["ct"])))
        if "bri" in cmd:
            b = int(P.clamp_bri(cmd["bri"]) / 254 * 65535)
        if any(key in cmd for key in ("rgb", "ct", "bri")):
            self._hsbk = [h, s, b, k]
            self._send_raw(t, SET_COLOR, struct.pack("<BHHHHI", 0, h, s, b, k, ms))
        if "on" in cmd:
            self._send_raw(t, SET_LIGHT_POWER, struct.pack("<HI", 65535 if cmd["on"] else 0, ms))

    async def shutdown(self) -> None:
        if self._t:
            self._t.close()

    @classmethod
    async def discover(cls, mgr, timeout: float) -> list[dict]:
        loop = asyncio.get_running_loop()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind(("", 0))
        t, p = await loop.create_datagram_endpoint(_Collector, sock=sock)
        try:
            t.sendto(packet(GET_SERVICE, tagged=True), ("255.255.255.255", PORT))
            await asyncio.sleep(min(timeout, 1.5))
            found: dict[str, bytes] = {}
            for data, addr in p.replies:
                msg = parse(data)
                if msg and msg[0] == STATE_SERVICE:
                    found[addr[0]] = msg[1]
            out = []
            for ip, target in found.items():
                label = await cls._label(loop, ip, target)
                out.append(cls._candidate(ip, target, label))
            return out
        finally:
            t.close()

    @classmethod
    async def _label(cls, loop, ip: str, target: bytes) -> str:
        t, p = await loop.create_datagram_endpoint(_Collector, remote_addr=(ip, PORT))
        try:
            fut = loop.create_future()
            p.waiters.append((LIGHT_STATE, fut))
            t.sendto(packet(GET, target=target))
            with contextlib.suppress(asyncio.TimeoutError):
                (msg, _a) = await asyncio.wait_for(fut, 1.5)
                return parse_state(msg[2])["label"] or "LIFX"
            return "LIFX"
        finally:
            t.close()

    @classmethod
    def _candidate(cls, ip: str, target: bytes, label: str) -> dict:
        mac = target[:6].hex(":")
        return {"kind": cls.kind, "id": f"lifx:{target[:6].hex()}", "name": label, "host": ip, "port": PORT,
                "mac": mac, "model": "LIFX", "pair": "none"}

    @classmethod
    async def from_host(cls, mgr, host: str, **extra) -> list[dict]:
        h, p = split_host(host, PORT)
        loop = asyncio.get_running_loop()
        t, proto = await loop.create_datagram_endpoint(_Collector, remote_addr=(h, p))
        try:
            fut = loop.create_future()
            proto.waiters.append((LIGHT_STATE, fut))
            t.sendto(packet(GET, tagged=True))
            (msg, _a) = await asyncio.wait_for(fut, 2.0)
        finally:
            t.close()
        cand = cls._candidate(h, msg[1], parse_state(msg[2])["label"] or "LIFX")
        cand["port"] = p
        return [cand]
