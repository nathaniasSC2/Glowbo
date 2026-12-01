"""OpenRGB: every RGB device OpenRGB knows (motherboards, RAM, GPUs, keyboards, mice,
LED strips, some monitors) becomes a Glowbo light. Each device takes one colour; its
hardware modes (rainbow, breathing...) show up as effects.

Needs OpenRGB running with its SDK server on (OpenRGB > SDK Server > Start, port 6742).
openrgb-python is blocking, so calls run in a thread, one lock per server.
"""

from __future__ import annotations

import asyncio
import logging
import threading

from .base import DeviceError, NetLight, colour_rgb, split_host

log = logging.getLogger("glowbo.openrgb")
DEFAULT_PORT = 6742
SKIP_MODES = {"direct", "static", "off", "custom"}


class _Server:
    def __init__(self, host: str, port: int):
        self.host, self.port = host, port
        self.lock = threading.Lock()
        self.client = None

    def _connect(self):
        try:
            from openrgb import OpenRGBClient
        except ImportError as e:
            raise DeviceError("OpenRGB needs openrgb-python: pip install openrgb-python (GPLv3, so it's "
                              "not bundled), then restart Glowbo") from e
        if self.client is None:
            try:
                self.client = OpenRGBClient(self.host, self.port, "Glowbo")
            except (ConnectionError, OSError, TimeoutError) as e:
                raise DeviceError(f"OpenRGB isn't reachable at {self.host}:{self.port} "
                                  "(is its SDK server started?)") from e
        return self.client

    def devices(self) -> list:
        with self.lock:
            return list(self._connect().devices)

    def call(self, fn):
        with self.lock:
            try:
                return fn(self._connect())
            except (ConnectionError, OSError, BrokenPipeError):
                self.client = None  # reconnect next time
                raise


_servers: dict[tuple[str, int], _Server] = {}


def server(host: str, port: int) -> _Server:
    key = (host, port)
    if key not in _servers:
        _servers[key] = _Server(host, port)
    return _servers[key]


def _key(dev) -> str:  # noqa: ANN001
    return f"{dev.name}|{getattr(dev, 'location', '')}|{getattr(dev, 'serial', '')}"


class OpenRgbLight(NetLight):
    kind = "openrgb"
    label = "OpenRGB"
    default_port = DEFAULT_PORT
    max_rate = 30.0

    def __init__(self, mgr, cfg: dict):
        super().__init__(mgr, cfg)
        self.dev_key = cfg.get("dev_key", "")
        self._modes: list[str] = []
        self._mode = None

    def caps(self) -> dict:
        return {**super().caps(), "effects": self._modes}

    def _find(self, client):  # noqa: ANN001
        for d in client.devices:
            if _key(d) == self.dev_key:
                return d
        raise DeviceError("OpenRGB no longer lists this device")

    async def probe(self) -> None:
        def read(client):  # noqa: ANN001
            d = self._find(client)
            return [m.name for m in d.modes], getattr(d.modes[d.active_mode], "name", None), \
                [(c.red, c.green, c.blue) for c in d.colors[:1]]

        modes, active, colours = await asyncio.to_thread(server(self.host, self.port).call, read)
        self._modes = [m for m in modes if m.lower() not in SKIP_MODES]
        self._mode = active
        self.effect = active if active in self._modes else "none"
        if self.on is None:
            self.on = bool(colours and max(colours[0]) > 0)
            self.bri = self.bri or 254
        if colours and max(colours[0]) > 0 and self.rgb is None:
            from .. import protocol as P

            self.rgb = colours[0]
            self.xy = P.rgb_to_xy(*colours[0])

    async def send(self, cmd: dict) -> None:
        effect = cmd.get("effect")
        on = cmd.get("on", self.on)
        if "rgb" in cmd or "ct" in cmd:
            base = cmd
        else:  # brightness-only change: re-send the current colour or white at the new level
            base = {"ct": self.ct} if self.ct else {"rgb": self.rgb or (255, 255, 255)}
        rgb = colour_rgb(base, bri=cmd.get("bri", self.bri or 254))  # no master brightness: scale the colour
        if on is False:
            rgb = (0, 0, 0)

        def apply(client):  # noqa: ANN001
            from openrgb.utils import RGBColor

            d = self._find(client)
            if isinstance(effect, str) and effect != "none" and on is not False:
                d.set_mode(effect)
                self._mode = effect
                return
            if self._mode is None or self._mode.lower() not in ("direct", "static", "custom"):
                names = [m.name.lower() for m in d.modes]
                for want in ("direct", "static", "custom"):
                    if want in names:
                        d.set_mode(d.modes[names.index(want)].name)
                        self._mode = want
                        break
            d.set_color(RGBColor(*rgb), fast=True)

        await asyncio.to_thread(server(self.host, self.port).call, apply)

    @classmethod
    async def discover(cls, mgr, timeout: float) -> list[dict]:
        try:
            return await cls.from_host(mgr, f"127.0.0.1:{DEFAULT_PORT}")
        except Exception as e:  # noqa: BLE001
            log.debug("no local OpenRGB: %s", e)
            return []

    @classmethod
    async def from_host(cls, mgr, host: str, **extra) -> list[dict]:
        h, p = split_host(host, DEFAULT_PORT)
        devices = await asyncio.to_thread(server(h, p).devices)
        return [{"kind": cls.kind, "id": f"openrgb:{h}:{_key(d)}", "name": d.name, "host": h, "port": p,
                 "dev_key": _key(d), "model": str(getattr(d.type, "name", "RGB device")).title(), "pair": "none"}
                for d in devices]
