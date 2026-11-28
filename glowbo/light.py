"""Philips Hue Bluetooth bulbs: one BLE connection per bulb, kept alive and supervised.

The shared state and the latest-wins command queue live in devices/base.py. This module
is the Bluetooth part: connecting (by address, from the cached GATT table), reading
state, notifications, and turning a merged command into the bulb's TLV packet.

Hue bulbs mostly take one BLE connection at a time, so while Glowbo holds a bulb the
phone app may not reach it. Idle bulbs get released, and any command reconnects them.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import TYPE_CHECKING

from bleak import BleakClient
from bleak.backends.device import BLEDevice

from . import protocol as P
from .devices.base import BaseLight, DeviceError, describe

if TYPE_CHECKING:
    from .manager import Manager

__all__ = ["HueLight", "describe", "LightUnavailable"]

log = logging.getLogger("glowbo.light")

PENDING_TTL = 120.0  # seconds a queued command survives while the bulb is unreachable
LOCKED_FIRST_S = 20.0  # first retry after "locked"; doubles up to 5 min


async def _dispose(client: BleakClient) -> None:
    """Release everything a client opened, even after the bulb dropped on its own.

    When Windows reports the link closed, bleak closes the session and device but leaves
    every GATT service it opened open, with our notification handlers still registered;
    only disconnect() removes them. A registered WinRT handler keeps its characteristic
    (and service) alive for the life of the process. After a drop this process kept
    seeing the bulb "locked" (1800/1801/180a only) while a freshly started engine
    connected in seconds. So: always disconnect, connected or not.
    """
    with contextlib.suppress(Exception):
        await asyncio.wait_for(client.disconnect(), 10)


class LightUnavailable(DeviceError):
    pass


class LightLocked(DeviceError):
    """Connected, but the light controls are hidden: a firmware update is running, or the
    bulb no longer accepts this PC's pairing (it happens after Hue firmware updates)."""


class HueLight(BaseLight):
    kind = "hue-ble"
    label = "Hue Bluetooth"
    NO_EFFECT = 0

    def __init__(self, address: str, name: str, mgr: Manager, model: str | None = None):
        super().__init__(mgr, address.upper(), name, model)
        self._client: BleakClient | None = None
        self._task: asyncio.Task | None = None
        self._drop = asyncio.Event()
        self._kick = asyncio.Event()
        self._hold = asyncio.Event()
        self._hold.set()
        self._tlv_ok = True

    def caps(self) -> dict:
        return {**super().caps(), "effects": [e for e in P.EFFECTS if e != "none"], "release": True, "rename": True}

    def effect_name(self) -> str:
        return P.EFFECT_NAMES.get(self.effect, str(self.effect))

    # ------------------------------------------------------------ lifecycle

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._supervise(), name=f"light-{self.address}")

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None

    def release(self) -> None:
        if self._hold.is_set():
            log.info("%s released", self.name)
        self._hold.clear()
        self._drop.set()

    def connect(self) -> None:
        super().connect()
        if not self._hold.is_set():
            self._hold.set()
        self._kick.set()

    def reconnect(self) -> None:
        self._drop.set()
        self.connect()

    def _on_queued(self) -> None:
        if not self._hold.is_set():
            self.connect()

    def _adjust(self, f: dict) -> None:
        if isinstance(f.get("effect"), str):
            name = f["effect"].lower()
            if name not in P.EFFECTS:
                raise ValueError(f"unknown effect {name!r}")
            f["effect"] = P.EFFECTS[name]
        super()._adjust(f)

    async def rename(self, name: str) -> None:
        name = name.strip()[:32]
        if not name:
            raise ValueError("name can't be empty")
        if not await self.ensure_connected(20):
            raise LightUnavailable("light isn't reachable right now")
        await self._client.write_gatt_char(P.NAME, name.encode("utf-8"), response=True)  # type: ignore[union-attr]
        self.name = name
        self._mgr.save()
        self._mgr.changed()

    async def _supervise(self) -> None:
        backoff = 2.0
        locked_backoff = LOCKED_FIRST_S
        while True:
            if not self._hold.is_set():
                self._set_status("released")
                await self._hold.wait()
                continue
            self._set_status("connecting")
            locked = False
            try:
                await self._session()
                backoff, locked_backoff = 2.0, LOCKED_FIRST_S
            except asyncio.CancelledError:
                raise
            except LightLocked as e:
                locked = True
                self.error = str(e)
                log.warning("%s: %s", self.name, self.error)
            except Exception as e:  # noqa: BLE001 - keep retrying whatever the backend throws
                self.error = describe(e)
                log.warning("%s: %s", self.name, self.error)
            if not self._hold.is_set():
                continue
            self._set_status("locked" if locked else "offline")
            self._kick.clear()
            # A locked bulb may be mid firmware update, so back off (20 s, doubling to 5 min)
            # rather than compete with the Hue app for the radio every few seconds.
            wait = locked_backoff if locked else backoff
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._kick.wait(), timeout=wait)
            if locked:
                locked_backoff = min(locked_backoff * 2, 300.0)
            else:
                backoff = min(backoff * 2, 30.0)

    async def _open(self) -> BleakClient:
        loop = asyncio.get_running_loop()
        firmware = None
        # Cached GATT table first: a fresh discovery on Windows sometimes hangs or comes
        # back "access denied", while the cache from pairing connects in ~2 s. If the cache
        # is stale (after a firmware update), one fresh look, and next attempt cached again.
        for cached in (True, False):
            # Connect straight by address, no scan: a bonded bulb that Windows (or anyone)
            # already holds a link to stops advertising, so a scan would never find it.
            client = BleakClient(
                BLEDevice(self.address, self.name, None),
                disconnected_callback=lambda _c: loop.call_soon_threadsafe(self._drop.set),
                timeout=20.0,
                winrt={"use_cached_services": cached},
            )
            try:
                await client.connect()
            except BaseException:
                await _dispose(client)
                raise
            if client.services.get_characteristic(P.POWER) is not None:
                return client
            with contextlib.suppress(Exception):  # public, readable even when locked
                firmware = bytes(await client.read_gatt_char(P.FIRMWARE)).decode("utf-8", "ignore").strip("\x00 ")
            await _dispose(client)
        if firmware and self.firmware and firmware != self.firmware:
            raise LightLocked(f"its firmware updated ({self.firmware} → {firmware}) and it needs pairing again: "
                              "make it discoverable in the Hue app, then ··· → Re-pair")
        raise LightLocked("light controls are locked: the Hue app may be updating its firmware (Glowbo waits), "
                          "or it needs pairing again (make it discoverable, then ··· → Re-pair)")

    async def _session(self) -> None:
        async with self._mgr.radio_lock:
            client = await self._open()
        self._drop.clear()  # the probing connections in _open may have tripped it
        writer = dropper = None
        try:
            self._client = client
            await self._read_state(client)
            await self._subscribe(client)
            self.error = None
            self.last_active = time.monotonic()
            if self._pending and time.monotonic() - self._pending_since > PENDING_TTL:
                log.info("%s: dropping stale queued command %s", self.name, self._pending)
                self._pending = {}
            self._set_status("connected")
            log.info("%s connected (on=%s bri=%s xy=%s ct=%s fx=%s)", self.name, self.on, self.bri, self.xy,
                     self.ct, self.effect)
            if self._pending:
                self._wake.set()
            writer = asyncio.create_task(self._writer(client))
            dropper = asyncio.create_task(self._drop.wait())
            done, _ = await asyncio.wait({writer, dropper}, return_when=asyncio.FIRST_COMPLETED)
            if writer in done and not writer.cancelled() and writer.exception():
                raise writer.exception()  # type: ignore[misc]
            log.info("%s disconnected", self.name)
        finally:
            for t in (writer, dropper):
                if t and not t.done():
                    t.cancel()
            with contextlib.suppress(Exception):
                await asyncio.gather(*(t for t in (writer, dropper) if t), return_exceptions=True)
            self._client = None
            self._connected.clear()
            await _dispose(client)

    async def _read_state(self, c: BleakClient) -> None:
        async def rd(uuid: str) -> bytes:
            return bytes(await c.read_gatt_char(uuid))

        async def text(uuid: str) -> str | None:
            with contextlib.suppress(Exception):
                return (await rd(uuid)).decode("utf-8", "ignore").strip("\x00 ")
            return None

        # Light state first: these need the encrypted link and fail fast if the bond is gone.
        self.on = bool((await rd(P.POWER))[0])
        self.bri = (await rd(P.BRIGHTNESS))[0]
        self.ct = P.unpack_mireds(await rd(P.TEMPERATURE))
        self.xy = P.unpack_xy(await rd(P.XY))
        with contextlib.suppress(Exception):
            st = P.parse_state(await rd(P.STATE))
            self.effect = st.get("effect", 0)
            self.effect_speed = st.get("effect_speed", self.effect_speed)
        model, firmware = await text(P.MODEL), await text(P.FIRMWARE)
        changed = (model and model != self.model) or (firmware and firmware != self.firmware)
        self.model, self.firmware = model or self.model, firmware or self.firmware
        name = await text(P.NAME)
        if name and name != self.name:
            self.name, changed = name, True
        if changed:
            self._mgr.save()  # remembered, so a later firmware update can be recognised

    async def _subscribe(self, c: BleakClient) -> None:
        handlers = {
            P.POWER: self._n_power,
            P.BRIGHTNESS: self._n_bri,
            P.TEMPERATURE: self._n_ct,
            P.XY: self._n_xy,
            P.STATE: self._n_state,
        }
        for uuid, handler in handlers.items():
            try:
                await c.start_notify(uuid, handler)
            except Exception as e:  # noqa: BLE001
                log.debug("%s: can't subscribe to %s: %s", self.name, uuid, e)

    # Notifications report changes from any source (us, a running effect, the bulb itself).
    def _n_power(self, _s, d: bytearray) -> None:
        if d:
            self.on = bool(d[0])
            self._mgr.changed()

    def _n_bri(self, _s, d: bytearray) -> None:
        if d:
            self.bri = d[0]
            self._mgr.changed()

    def _n_ct(self, _s, d: bytearray) -> None:
        v = P.unpack_mireds(d)
        if v is not None:
            self.ct, self.xy = v, None
            self._mgr.changed()

    def _n_xy(self, _s, d: bytearray) -> None:
        v = P.unpack_xy(d)
        if v is not None:
            self.xy, self.ct = v, None
            self._mgr.changed()

    def _n_state(self, _s, d: bytearray) -> None:
        # The STATE notification carries the whole state; the effect tags are simply
        # absent when no effect is running.
        st = P.parse_state(d)
        if "on" in st:
            self.on = st["on"]
        if "bri" in st:
            self.bri = st["bri"]
        if st.get("xy"):
            self.xy, self.ct = st["xy"], None
        elif st.get("ct"):
            self.ct, self.xy = st["ct"], None
        self.effect = st.get("effect", 0)
        if "effect_speed" in st:
            self.effect_speed = st["effect_speed"]
        self._mgr.changed()

    async def _writer(self, c: BleakClient) -> None:
        while True:
            await self._wake.wait()
            self._wake.clear()
            if not self._pending:
                continue
            cmd, self._pending = self._pending, {}
            t0 = time.perf_counter()
            await self._send(c, cmd)
            self._record_write(t0)

    async def _send(self, c: BleakClient, cmd: dict) -> None:
        cmd = {k: v for k, v in cmd.items() if k != "rgb"}  # the bulb speaks xy
        if cmd.get("effect") == 0 and ("xy" in cmd or "ct" in cmd) and self._tlv_ok:
            # In one packet the bulb applies "effect off" after the colour and snaps back
            # to the effect's colour, so stop the effect first.
            await c.write_gatt_char(P.STATE, P.build_state(effect=0), response=True)
            cmd = {k: v for k, v in cmd.items() if k != "effect"}
        if self._tlv_ok:
            try:
                await c.write_gatt_char(P.STATE, P.build_state(**cmd), response=True)
                return
            except Exception as e:
                if "Protocol" not in f"{type(e).__name__} {e}":
                    raise
                log.warning("%s: combined write rejected (%s); falling back to per-field writes", self.name, e)
                self._tlv_ok = False
        if "on" in cmd:
            await c.write_gatt_char(P.POWER, bytes([1 if cmd["on"] else 0]), response=True)
        if "bri" in cmd:
            await c.write_gatt_char(P.BRIGHTNESS, bytes([P.clamp_bri(cmd["bri"])]), response=True)
        if "ct" in cmd:
            await c.write_gatt_char(P.TEMPERATURE, P.clamp_mireds(cmd["ct"]).to_bytes(2, "little"), response=True)
        if "xy" in cmd:
            await c.write_gatt_char(P.XY, P.pack_xy(cmd["xy"]), response=True)
