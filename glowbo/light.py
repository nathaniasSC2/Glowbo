"""One Hue BLE bulb: keeps a connection alive, tracks its state and coalesces writes.

Writes are "latest wins": callers merge fields into a pending command and a single
writer task sends whatever is newest each time the radio is free. That keeps slider
drags and sync frames from piling up a backlog of stale BLE writes.

Hue bulbs take one BLE connection at a time, so while Glowbo holds a bulb the phone
app can't reach it. Lights are released after an idle period (and on demand) and
reconnect automatically the next time anything is sent to them.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import deque
from typing import TYPE_CHECKING

from bleak import BleakClient
from bleak.backends.device import BLEDevice

from . import protocol as P

if TYPE_CHECKING:
    from .manager import Manager

log = logging.getLogger("glowbo.light")

PENDING_TTL = 120.0  # seconds a queued command survives while the light is unreachable


class LightUnavailable(Exception):
    pass


def describe(e: BaseException) -> str:
    s = str(e).strip()
    if "Insufficient" in s:
        return "not paired with this PC (Add light while the bulb is discoverable)"
    if isinstance(e, (asyncio.TimeoutError, TimeoutError)):
        return "timed out (out of range, switched off, or held by the phone app)"
    return s or type(e).__name__


class HueLight:
    def __init__(self, address: str, name: str, mgr: Manager, model: str | None = None):
        self.address = address.upper()
        self.name = name
        self.model = model
        self.firmware: str | None = None
        self.status = "idle"  # idle | connecting | connected | offline | released
        self.error: str | None = None

        self.on: bool | None = None
        self.bri: int | None = None
        self.ct: int | None = None
        self.xy: tuple[float, float] | None = None
        self.effect = 0
        self.effect_speed: int | None = None

        self.last_active = time.monotonic()
        self.last_write_ms: float | None = None

        self._mgr = mgr
        self._client: BleakClient | None = None
        self._task: asyncio.Task | None = None
        self._pending: dict = {}
        self._pending_since = 0.0
        self._wake = asyncio.Event()
        self._drop = asyncio.Event()
        self._kick = asyncio.Event()
        self._hold = asyncio.Event()
        self._connected = asyncio.Event()
        self._hold.set()
        self._tlv_ok = True
        self._use_cache = True
        self._write_times: deque[float] = deque(maxlen=200)

    # ------------------------------------------------------------ public API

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
        """Disconnect so the phone app can have the bulb. Any later command reconnects."""
        if self._hold.is_set():
            log.info("%s released", self.name)
        self._hold.clear()
        self._drop.set()

    def connect(self) -> None:
        self.last_active = time.monotonic()
        if not self._hold.is_set():
            self._hold.set()
        self._kick.set()

    def reconnect(self) -> None:
        self._drop.set()
        self.connect()

    @property
    def connected(self) -> bool:
        return self.status == "connected"

    async def ensure_connected(self, timeout: float = 30.0) -> bool:
        self.connect()
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._connected.wait(), timeout)
        return self.connected

    def set(self, **fields) -> None:
        """Queue a state change. Fields: on, bri, ct, xy, effect, effect_speed, transition."""
        f = {k: v for k, v in fields.items() if v is not None}
        if not f:
            return
        if "xy" in f:
            f["xy"] = (float(f["xy"][0]), float(f["xy"][1]))
            self._pending.pop("ct", None)
            self.xy, self.ct = f["xy"], None
        if "ct" in f:
            self._pending.pop("xy", None)
            self.ct, self.xy = int(f["ct"]), None
        # Picking a colour cancels a running effect, like the Hue app does.
        if ("xy" in f or "ct" in f) and "effect" not in f and self.effect:
            f["effect"] = 0
        # Changing anything visible on a light that's off turns it on.
        if "on" not in f and self.on is False and any(k in f for k in ("bri", "xy", "ct", "effect")):
            f["on"] = True
        if "effect" in f:
            self.effect = int(f["effect"])
        if "effect_speed" in f:
            self.effect_speed = int(f["effect_speed"])
        if "on" in f:
            self.on = bool(f["on"])
        if "bri" in f:
            self.bri = P.clamp_bri(f["bri"])
        if not self._pending:
            self._pending_since = time.monotonic()
        self._pending.update(f)
        self.last_active = time.monotonic()
        if not self._hold.is_set():
            self.connect()
        self._wake.set()
        self._mgr.changed()

    def capture(self) -> dict:
        return {"on": self.on, "bri": self.bri, "xy": list(self.xy) if self.xy else None, "ct": self.ct,
                "effect": self.effect}

    def restore(self, s: dict, transition: int = 6) -> None:
        f: dict = {"transition": transition}
        if s.get("bri"):
            f["bri"] = s["bri"]
        if s.get("xy"):
            f["xy"] = tuple(s["xy"])
        elif s.get("ct"):
            f["ct"] = s["ct"]
        if s.get("effect"):
            f["effect"] = s["effect"]
        if s.get("on") is not None:
            f["on"] = s["on"]
        self.set(**f)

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

    def write_rate(self, window: float = 2.0) -> float:
        now = time.monotonic()
        return sum(1 for t in self._write_times if now - t < window) / window

    def snapshot(self) -> dict:
        if self.xy:
            mode, rgb = "xy", P.xy_to_rgb(*self.xy)
        elif self.ct:
            mode, rgb = "ct", P.kelvin_to_rgb(P.mireds_to_kelvin(self.ct))
        else:
            mode, rgb = None, (255, 200, 140)
        return {
            "address": self.address,
            "name": self.name,
            "model": self.model,
            "firmware": self.firmware,
            "status": self.status,
            "error": self.error,
            "on": self.on,
            "bri": self.bri,
            "ct": self.ct,
            "kelvin": P.mireds_to_kelvin(self.ct) if self.ct else None,
            "xy": list(self.xy) if self.xy else None,
            "mode": mode,
            "rgb": list(rgb),
            "effect": P.EFFECT_NAMES.get(self.effect, str(self.effect)),
            "effect_speed": self.effect_speed,
            "write_rate": round(self.write_rate(), 1),
            "write_ms": round(self.last_write_ms, 1) if self.last_write_ms is not None else None,
        }

    # ------------------------------------------------------------ internals

    def _set_status(self, status: str) -> None:
        if status != self.status:
            self.status = status
            if status == "connected":
                self._connected.set()
            else:
                self._connected.clear()
            self._mgr.changed()

    async def _supervise(self) -> None:
        backoff = 2.0
        while True:
            if not self._hold.is_set():
                self._set_status("released")
                await self._hold.wait()
                continue
            self._set_status("connecting")
            try:
                await self._session()
                backoff = 2.0
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - keep retrying whatever the backend throws
                self.error = describe(e)
                log.warning("%s: %s", self.name, self.error)
            if not self._hold.is_set():
                continue
            self._set_status("offline")
            self._kick.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._kick.wait(), timeout=backoff)
            backoff = min(backoff * 2, 30.0)

    async def _open(self) -> BleakClient:
        loop = asyncio.get_running_loop()
        # Connect straight by address, no scan: a bonded bulb that Windows (or anyone)
        # already holds a link to stops advertising, so a scan would never find it.
        client = BleakClient(
            BLEDevice(self.address, self.name, None),
            disconnected_callback=lambda _c: loop.call_soon_threadsafe(self._drop.set),
            timeout=20.0,
            # Fresh GATT discovery sometimes hangs or comes back "access denied" on
            # Windows; the cached table from pairing works and connects in ~2 s.
            winrt={"use_cached_services": self._use_cache},
        )
        await client.connect()
        if client.services.get_characteristic(P.POWER) is None:
            with contextlib.suppress(Exception):
                await client.disconnect()
            if self._use_cache:
                self._use_cache = False  # empty cache: next attempt does a real discovery
                raise LightUnavailable("no cached GATT table, retrying with discovery")
            raise LightUnavailable("light service missing")
        return client

    async def _session(self) -> None:
        self._drop.clear()
        async with self._mgr.radio_lock:
            client = await self._open()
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
            with contextlib.suppress(Exception):
                if client.is_connected:
                    await asyncio.wait_for(client.disconnect(), 5)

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
        if self.model is None or self.firmware is None:
            self.model = await text(P.MODEL) or self.model
            self.firmware = await text(P.FIRMWARE) or self.firmware
        name = await text(P.NAME)
        if name and name != self.name:
            self.name = name
            self._mgr.save()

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
            self.last_write_ms = (time.perf_counter() - t0) * 1000
            self._write_times.append(time.monotonic())

    async def _send(self, c: BleakClient, cmd: dict) -> None:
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
