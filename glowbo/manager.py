"""Owns every light, the sync modes and the scheduler; persists config; fans state out to the UI."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from bleak import BleakClient, BleakScanner

from . import protocol as P
from . import winstartup
from .light import HueLight, describe
from .schedule import Scheduler
from .sync.mood import MoodSync
from .sync.music import MusicSync
from .sync.screen import ScreenSync

log = logging.getLogger("glowbo")

DEFAULT_SETTINGS = {"idle_release_min": 15}


def config_dir() -> Path:
    d = Path(os.environ.get("APPDATA") or Path.home()) / "Glowbo"
    d.mkdir(parents=True, exist_ok=True)
    return d


class Manager:
    def __init__(self, path: Path | None = None):
        self.path = path or config_dir() / "config.json"
        self.lights: dict[str, HueLight] = {}
        self.settings: dict = dict(DEFAULT_SETTINGS)
        # Windows BLE gets flaky with overlapping scans/connects; serialise them.
        self.radio_lock = asyncio.Lock()
        self.screen = ScreenSync(self)
        self.music = MusicSync(self)
        self.mood = MoodSync(self)
        self.scheduler = Scheduler(self)
        self.stop_event = asyncio.Event()
        self._saved_before_sync: dict[str, dict] = {}
        self._listeners: set[Callable[[str], Awaitable[None]]] = set()
        self._dirty = asyncio.Event()
        self._tasks: list[asyncio.Task] = []
        self._loaded = False

    # ------------------------------------------------------------ lifecycle

    def load(self) -> None:
        try:
            data = json.loads(self.path.read_text("utf-8"))
        except FileNotFoundError:
            data = {}
        except Exception:
            log.exception("bad config at %s, starting empty", self.path)
            data = {}
        self.settings = {**DEFAULT_SETTINGS, **data.get("settings", {})}
        for e in data.get("lights", []):
            addr = e["address"].upper()
            self.lights[addr] = HueLight(addr, e.get("name") or addr, self, model=e.get("model"))
        self.screen.load(data.get("screen", {}))
        self.music.load(data.get("music", {}))
        self.mood.load(data.get("mood", {}))
        self.scheduler.load(data.get("schedule", {}))
        self._loaded = True

    def save(self) -> None:
        if not self._loaded:
            return
        data = {
            "lights": [{"address": l.address, "name": l.name, "model": l.model} for l in self.lights.values()],
            "settings": self.settings,
            "screen": self.screen.dump(),
            "music": self.music.dump(),
            "mood": self.mood.dump(),
            "schedule": self.scheduler.dump(),
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), "utf-8")
        tmp.replace(self.path)

    async def start(self) -> None:
        self.load()
        self.save()  # writes defaults (e.g. the midnight/6 AM rules) on first run
        self._tasks = [
            asyncio.create_task(self._broadcaster(), name="broadcast"),
            asyncio.create_task(self._idle_watch(), name="idle-watch"),
        ]
        self.scheduler.start()
        for light in self.lights.values():
            light.start()

    async def shutdown(self) -> None:
        await self.stop_sync(restore=False)
        await self.scheduler.close()
        await asyncio.gather(*(l.close() for l in self.lights.values()), return_exceptions=True)
        for t in self._tasks:
            t.cancel()

    # ------------------------------------------------------------ state fan-out

    def changed(self) -> None:
        self._dirty.set()

    def add_listener(self, cb: Callable[[str], Awaitable[None]]) -> None:
        self._listeners.add(cb)

    def remove_listener(self, cb) -> None:
        self._listeners.discard(cb)

    @property
    def active_sync(self) -> str | None:
        for mode in (self.screen, self.music, self.mood):
            if mode.running:
                return mode.name
        return None

    def snapshot(self) -> dict:
        return {
            "type": "state",
            "lights": [l.snapshot() for l in self.lights.values()],
            "active_sync": self.active_sync,
            "screen": self.screen.snapshot(),
            "music": self.music.snapshot(),
            "mood": self.mood.snapshot(),
            "schedule": self.scheduler.snapshot(),
            "settings": {**self.settings, "startup": winstartup.enabled()},
            "effects": [e for e in P.EFFECTS if e != "none"],
        }

    async def _broadcaster(self) -> None:
        while True:
            await self._dirty.wait()
            await asyncio.sleep(0.08)  # coalesce bursts (sync frames, notifications)
            self._dirty.clear()
            if not self._listeners:
                continue
            msg = json.dumps(self.snapshot())
            for cb in list(self._listeners):
                try:
                    await cb(msg)
                except Exception:  # noqa: BLE001
                    self._listeners.discard(cb)

    async def _idle_watch(self) -> None:
        """Hand idle bulbs back (one BLE connection per bulb) so the phone app works too."""
        while True:
            await asyncio.sleep(20)
            idle = float(self.settings.get("idle_release_min", 0)) * 60
            if idle <= 0 or self.active_sync:
                continue
            now = time.monotonic()
            for light in self.lights.values():
                if light.connected and now - light.last_active > idle:
                    light.release()

    # ------------------------------------------------------------ control

    def targets(self, ids) -> list[HueLight]:
        if ids in (None, "all"):
            return list(self.lights.values())
        if isinstance(ids, str):
            ids = [ids]
        return [self.lights[a.upper()] for a in ids if a.upper() in self.lights]

    def release_all(self) -> None:
        for light in self.lights.values():
            light.release()
        self.changed()

    def connect_all(self) -> None:
        for light in self.lights.values():
            light.connect()
        self.changed()

    async def start_sync(self, mode: str) -> None:
        if self.active_sync is None:
            self._saved_before_sync = {a: l.capture() for a, l in self.lights.items()}
        modes = {"screen": self.screen, "music": self.music, "mood": self.mood}
        if mode not in modes:
            raise ValueError(f"unknown sync mode {mode!r}")
        for light in self.lights.values():
            light.connect()
        for name, other in modes.items():
            if name != mode:
                await other.stop()
        modes[mode].start()

    def end_sync_session(self) -> None:
        """Forget the pre-sync light state (e.g. the sleep timer switched everything off)."""
        self._saved_before_sync = {}

    async def stop_sync(self, restore: bool = True) -> None:
        await self.screen.stop()
        await self.music.stop()
        await self.mood.stop()
        if restore:  # even if the mode already died on its own
            for addr, state in self._saved_before_sync.items():
                light = self.lights.get(addr)
                if light:
                    light.restore(state)
        self._saved_before_sync = {}

    def update_settings(self, d: dict) -> None:
        if "idle_release_min" in d:
            self.settings["idle_release_min"] = max(0, min(240, int(d["idle_release_min"])))
        if "startup" in d:
            winstartup.enable() if d["startup"] else winstartup.disable()
        self.save()
        self.changed()

    async def scan(self, timeout: float = 6.0) -> list[dict]:
        async with self.radio_lock:
            found = await BleakScanner.discover(timeout=timeout, return_adv=True)
        out = []
        for dev, adv in found.values():
            if P.HUE_ADV_SERVICE in [u.lower() for u in adv.service_uuids or []]:
                addr = dev.address.upper()
                out.append({"address": addr, "name": adv.local_name or dev.name or "Hue light",
                            "rssi": adv.rssi, "known": addr in self.lights})
        out.sort(key=lambda d: -d["rssi"])
        return out

    async def pair(self, address: str) -> dict:
        address = address.upper()
        existing = self.lights.get(address)
        if existing:
            existing.release()
            await asyncio.sleep(1)
        async with self.radio_lock:
            dev = await BleakScanner.find_device_by_address(address, timeout=10.0)
            if dev is None:
                raise RuntimeError("Light not found. Is it powered, and is the phone app closed?")
            async with BleakClient(dev, timeout=20.0) as c:
                try:
                    await c.pair()
                except Exception as e:
                    raise RuntimeError(
                        f"The bulb refused pairing ({describe(e)}). Tap Make discoverable in the Hue app first."
                    ) from e
                await c.read_gatt_char(P.POWER)  # proves the link is encrypted
                name = model = None
                with contextlib.suppress(Exception):
                    name = bytes(await c.read_gatt_char(P.NAME)).decode("utf-8", "ignore").strip("\x00 ")
                with contextlib.suppress(Exception):
                    model = bytes(await c.read_gatt_char(P.MODEL)).decode("utf-8", "ignore").strip("\x00 ")
        light = self.lights.get(address)
        if light is None:
            light = HueLight(address, name or dev.name or address, self, model=model)
            self.lights[address] = light
        elif name:
            light.name = name
        self.save()
        light.start()
        light.connect()
        self.changed()
        log.info("paired %s (%s)", light.name, address)
        return light.snapshot()

    async def forget(self, address: str) -> None:
        light = self.lights.pop(address.upper(), None)
        if light:
            await light.close()
            self.screen.zones.pop(light.address, None)
            self.music.bands.pop(light.address, None)
            self.save()
            self.changed()
