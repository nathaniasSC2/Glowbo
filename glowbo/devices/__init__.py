"""Light backends. Hue Bluetooth lives in glowbo/light.py; everything on the network is a
NetLight subclass here that can find itself (mDNS or broadcast), pair, probe and send.
The LG monitor's lighting is one too, reached over USB instead of the network.

Adding a backend: subclass NetLight (see wled.py for the smallest example), add it to
NET_KINDS below, and give tools/fake_lights.py a simulator for it.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from . import mdns
from .base import BaseLight, DeviceError, NetLight, describe
from .elgato import ElgatoLight
from .govee import GoveeLight
from .hass import HassLight
from .huebridge import HueBridgeLight
from .lgmonitor import LgMonitorLight
from .lifx import LifxLight
from .nanoleaf import NanoleafLight
from .openrgb import OpenRgbLight
from .wled import WledLight

if TYPE_CHECKING:
    from ..manager import Manager

__all__ = ["NET_KINDS", "LABELS", "MANUAL_KINDS", "BaseLight", "NetLight", "DeviceError", "describe", "create",
           "discover"]

log = logging.getLogger("glowbo.devices")

NET_KINDS: dict[str, type[NetLight]] = {
    c.kind: c
    for c in (WledLight, NanoleafLight, LifxLight, GoveeLight, ElgatoLight, HueBridgeLight, HassLight, OpenRgbLight,
              LgMonitorLight)
}
LABELS = {"hue-ble": "Hue Bluetooth", **{k: c.label for k, c in NET_KINDS.items()}}
MANUAL_KINDS = [k for k, c in NET_KINDS.items() if c.by_address]  # the kinds "Add by address" offers


def create(mgr: Manager, cfg: dict) -> NetLight:
    return NET_KINDS[cfg["kind"]](mgr, cfg)


async def discover(mgr: Manager, timeout: float = 4.0) -> list[dict]:
    """Every network light we can find: one mDNS browse plus each backend's own discovery."""
    by_type = {c.mdns_type: c for c in NET_KINDS.values() if c.mdns_type}

    async def via_mdns() -> list[dict]:
        out: list[dict] = []
        for rec in await mdns.browse(list(by_type), timeout):
            try:
                out += await by_type[rec["type"]].from_mdns(mgr, rec["host"], rec["port"], rec["props"])
            except Exception as e:  # noqa: BLE001
                log.info("skipping %s at %s: %s", rec["type"], rec["host"], describe(e))
        return out

    async def safe(cls: type[NetLight]) -> list[dict]:
        try:
            return await cls.discover(mgr, timeout)
        except Exception as e:  # noqa: BLE001
            log.info("%s discovery failed: %s", cls.label, describe(e))
            return []

    results = await asyncio.gather(via_mdns(), *(safe(c) for c in NET_KINDS.values()))
    seen: dict[str, dict] = {}
    for cand in (c for r in results for c in r):
        seen.setdefault(cand["id"], cand)
    for cand in seen.values():
        cand["label"] = LABELS.get(cand["kind"], cand["kind"])
        cand["known"] = cand["id"] in mgr.lights or any(
            isinstance(l, NetLight) and l.kind == cand["kind"] and l.cfg.get("host") == cand.get("host")
            and cand.get("pair") in ("button", "token") for l in mgr.lights.values())
    return list(seen.values())
