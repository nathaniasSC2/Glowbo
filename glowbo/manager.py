"""Owns every light, the sync modes and the scheduler; persists config; fans state out to the UI."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import secrets
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

import aiohttp
from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice

from . import protocol as P
from . import winstartup
from .access import new_code
from .devices import LABELS, MANUAL_KINDS, NET_KINDS, NetLight
from .devices import create as create_device
from .devices import discover as discover_network
from .light import HueLight, describe
from .cues import CueRunner
from .schedule import Scheduler
from .sync.mood import MoodSync
from .sync.music import MusicSync
from .sync.screen import ScreenSync

log = logging.getLogger("glowbo")
RESUME_WINDOW_S = 600  # pick a sync back up if the engine was down for less than this
BACKUP_NAME = "config.backup.json"  # the last config that had lights in it

DEFAULT_SETTINGS = {"idle_release_min": 15}
PRIVATE_SETTINGS = {"access_code", "device_token", "api_key"}  # never in a snapshot: other devices get those


def config_dir() -> Path:
    d = Path(os.environ.get("APPDATA") or Path.home()) / "Glowbo"
    d.mkdir(parents=True, exist_ok=True)
    return d


class Manager:
    def __init__(self, path: Path | None = None):
        self.path = path or config_dir() / "config.json"
        self.lights: dict = {}  # address -> HueLight | NetLight
        self._unknown: list[dict] = []  # config entries for kinds this build does not know
        self.http: aiohttp.ClientSession | None = None
        self.settings: dict = dict(DEFAULT_SETTINGS)
        # Windows BLE gets flaky with overlapping scans/connects; serialise them.
        self.radio_lock = asyncio.Lock()
        self.screen = ScreenSync(self)
        self.music = MusicSync(self)
        self.mood = MoodSync(self)
        self.scheduler = Scheduler(self)
        self.cues = CueRunner(self)
        self.access = None  # access.Access, set by the server: where Glowbo listens and who may use it
        self.overlay = False  # a cue is playing: sync modes hold their frames
        self.stop_event = asyncio.Event()
        self._saved_before_sync: dict[str, dict] = {}
        self._listeners: set[Callable[[str], Awaitable[None]]] = set()
        self._dirty = asyncio.Event()
        self._tasks: list[asyncio.Task] = []
        self._loaded = False
        self._resume: dict = {}
        self._resume_saved = 0.0
        self._closing = False

    # ------------------------------------------------------------ lifecycle

    def _read_config(self) -> dict:
        """The saved config. No file means a first run (or, with a last good copy around,
        a lost file: use the copy). A file that exists but won't read or parse is retried
        for a few seconds, since at login an antivirus scan or a sync tool can hold it for
        a moment. If it stays broken it's set aside as config.bad-<time>.json and the last
        good copy is used. If it can't even be set aside, startup fails (the tray restarts
        the engine) rather than run blank and save over the real config."""
        backup = self.path.with_name(BACKUP_NAME)
        err: Exception | None = None
        for attempt in range(6):
            try:
                return json.loads(self.path.read_text("utf-8"))
            except FileNotFoundError:
                if backup.exists():
                    log.warning("%s is missing: using the last good copy, %s", self.path.name, backup.name)
                    return json.loads(backup.read_text("utf-8"))
                return {}
            except Exception as e:  # noqa: BLE001
                err = e
                log.warning("can't read %s yet (%s), retrying", self.path.name, describe(e))
                time.sleep(0.5 * (attempt + 1))
        bad = self.path.with_name(f"config.bad-{time.strftime('%Y%m%d-%H%M%S')}.json")
        try:
            self.path.replace(bad)
        except OSError as e:
            raise RuntimeError(f"config at {self.path} can't be read ({describe(err)}) or set aside "
                               f"({describe(e)}); not starting blank over it") from err
        log.error("config at %s was unreadable (%s): set aside as %s", self.path, describe(err), bad.name)
        if backup.exists():
            log.warning("using the last good copy, %s", backup.name)
            return json.loads(backup.read_text("utf-8"))
        return {}

    def _backup_config(self) -> None:
        """Keep the last config that had lights in it, for _read_config to fall back on."""
        if not self.lights:
            return
        with contextlib.suppress(OSError):
            text = self.path.read_text("utf-8")
            backup = self.path.with_name(BACKUP_NAME)
            if not backup.exists() or backup.read_text("utf-8") != text:
                tmp = backup.with_suffix(".tmp")
                tmp.write_text(text, "utf-8")
                tmp.replace(backup)

    def load(self) -> None:
        data = self._read_config()
        self.settings = {**DEFAULT_SETTINGS, **data.get("settings", {})}
        for e in data.get("lights", []):
            kind = e.get("kind", "hue-ble")
            if kind == "hue-ble":
                addr = e["address"].upper()
                self.lights[addr] = HueLight(addr, e.get("name") or addr, self, model=e.get("model"))
                self.lights[addr].firmware = e.get("firmware")
            elif kind in NET_KINDS:
                light = create_device(self, e)
                self.lights[light.address] = light
            else:
                log.warning("unknown light kind %r in config, keeping it as-is", kind)
                self._unknown.append(e)
        self.screen.load(data.get("screen", {}))
        self.music.load(data.get("music", {}))
        self.mood.load(data.get("mood", {}))
        self.scheduler.load(data.get("schedule", {}))
        self._resume = data.get("resume") or {}
        self._loaded = True

    def save(self) -> None:
        if not self._loaded:
            return
        data = {
            "lights": [l.config() if isinstance(l, NetLight) else
                       {"kind": "hue-ble", "address": l.address, "name": l.name, "model": l.model,
                        "firmware": l.firmware}
                       for l in self.lights.values()] + self._unknown,
            "settings": self.settings,
            "screen": self.screen.dump(),
            "music": self.music.dump(),
            "mood": self.mood.dump(),
            "schedule": self.scheduler.dump(),
            "resume": self._resume_record(),
        }
        self._resume_saved = time.monotonic()
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), "utf-8")
        tmp.replace(self.path)

    async def start(self) -> None:
        self.load()
        self.save()  # writes defaults (e.g. the midnight/6 AM rules) on first run
        self._backup_config()
        log.info("config loaded: %d light(s)", len(self.lights))
        self.http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6))
        self._tasks = [
            asyncio.create_task(self._broadcaster(), name="broadcast"),
            asyncio.create_task(self._idle_watch(), name="idle-watch"),
        ]
        self.scheduler.start()
        for light in self.lights.values():
            light.start()
        r = self._resume
        if r.get("mode") in ("screen", "music", "mood") and 0 <= time.time() - float(r.get("at", 0)) < RESUME_WINDOW_S:
            self._tasks.append(asyncio.create_task(self._resume_sync(r), name="resume"))

    def _resume_record(self) -> dict:
        """What's playing, for picking it back up if the engine restarts (an update, a crash
        the tray recovers from) within RESUME_WINDOW_S."""
        mode = self.active_sync
        if not mode:
            return {}
        return {"mode": mode, "at": time.time(), "mood": self.mood.opts["mood"], "mood_t": self.mood._t,
                "before": self._saved_before_sync}

    async def _resume_sync(self, r: dict) -> None:
        try:
            log.info("resuming %s after a restart", r["mode"])
            await self.start_sync(r["mode"])
            if r["mode"] == "mood" and r.get("mood") == self.mood.opts["mood"] and "mood_t" in r:
                self.mood._t = float(r["mood_t"])  # carry on where the piece was
            before = {a: s for a, s in (r.get("before") or {}).items() if a in self.lights}
            if before:  # Stop still brings back the room as it was before the sync began
                self._saved_before_sync = before
        except Exception:  # noqa: BLE001
            log.exception("couldn't resume %s", r.get("mode"))

    async def shutdown(self, save: bool = True) -> None:
        if save:
            self.save()  # remember what was playing
        self._closing = True
        await self.stop_sync(restore=False)
        await self.scheduler.close()
        await asyncio.gather(*(l.close() for l in self.lights.values()), return_exceptions=True)
        for t in self._tasks:
            t.cancel()
        if self.http:
            await self.http.close()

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
            "cues": self.cues.snapshot(),
            "settings": {**{k: v for k, v in self.settings.items() if k not in PRIVATE_SETTINGS},
                         "startup": winstartup.enabled()},
            "kinds": LABELS,
            "manual_kinds": MANUAL_KINDS,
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
            if self.active_sync and time.monotonic() - self._resume_saved > 60:
                self.save()  # keep the resume point fresh, in case the engine dies without warning
            idle = float(self.settings.get("idle_release_min", 0)) * 60
            if idle <= 0 or self.active_sync:
                continue
            now = time.monotonic()
            for light in self.lights.values():
                if light.caps().get("release") and light.connected and now - light.last_active > idle:
                    light.release()

    # ------------------------------------------------------------ control

    def targets(self, ids) -> list[HueLight]:
        if ids in (None, "all"):
            return list(self.lights.values())
        if isinstance(ids, str):
            ids = [ids]
        out = []
        for a in ids:  # BLE addresses are stored uppercase, network ids as-is
            light = self.lights.get(a) or self.lights.get(str(a).upper())
            if light:
                out.append(light)
        return out

    def release_all(self) -> None:
        for light in self.lights.values():
            if light.caps().get("release"):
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
        self.save()

    def resync(self) -> None:
        """After a cue: make every sync mode re-send its next frame even if nothing changed."""
        for mode in (self.screen, self.music, self.mood):
            mode._sent.clear()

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
        if not self._closing:
            self.save()  # nothing to resume any more

    def update_settings(self, d: dict) -> None:
        if "idle_release_min" in d:
            self.settings["idle_release_min"] = max(0, min(240, int(d["idle_release_min"])))
        if "startup" in d:
            winstartup.enable() if d["startup"] else winstartup.disable()
        if "network" in d:
            self.settings["network"] = bool(d["network"])
        if d.get("new_code") or (self.settings.get("network") and not self.settings.get("access_code")):
            # a new code signs every other device out: their cookie holds the old token
            self.settings["access_code"] = new_code()
            self.settings["device_token"] = secrets.token_urlsafe(32)
        self.save()
        self.changed()

    async def scan(self, timeout: float = 6.0) -> list[dict]:
        """Hue Bluetooth bulbs and network lights, found in parallel."""
        ble, net = await asyncio.gather(self._scan_ble(timeout), discover_network(self, min(timeout, 4.0)),
                                        return_exceptions=True)
        if isinstance(ble, BaseException):
            log.warning("Bluetooth scan failed: %s", describe(ble))
            ble = []
        if isinstance(net, BaseException):
            log.warning("network discovery failed: %s", describe(net))
            net = []
        return ble + net

    async def _scan_ble(self, timeout: float) -> list[dict]:
        async with self.radio_lock:
            found = await BleakScanner.discover(timeout=timeout, return_adv=True)
        out = []
        for dev, adv in found.values():
            if P.HUE_ADV_SERVICE in [u.lower() for u in adv.service_uuids or []]:
                addr = dev.address.upper()
                out.append({"kind": "hue-ble", "label": "Hue Bluetooth", "id": addr, "address": addr,
                            "name": adv.local_name or dev.name or "Hue light", "rssi": adv.rssi,
                            "known": addr in self.lights, "pair": "ble"})
        out.sort(key=lambda d: -d["rssi"])
        return out

    async def pair(self, address: str) -> dict:
        address = address.upper()
        existing = self.lights.get(address)
        if existing:
            existing.release()
            await asyncio.sleep(1)
            # Re-pair: Windows keeps its half of a pairing the bulb has forgotten, and then
            # pair() is a no-op. Drop the stale Windows bond first (needs the bulb discoverable).
            with contextlib.suppress(Exception):
                await BleakClient(BLEDevice(address, existing.name, None)).unpair()
                log.info("removed the old Windows pairing for %s", existing.name)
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

    async def add(self, kind: str, cand: dict, **extra) -> list[dict]:
        """Pair/add network lights from a candidate (scan result or manual add)."""
        configs = await NET_KINDS[kind].setup(self, cand, **extra)
        added = []
        for cfg in configs:
            old = self.lights.get(cfg["id"])
            if old:  # re-pair: new token/key, same light
                await old.close()
            light = create_device(self, cfg)
            self.lights[light.address] = light
            light.start()
            added.append(light)
        self.save()
        self.changed()
        log.info("added %s", ", ".join(f"{l.name} ({l.kind})" for l in added))
        return [l.snapshot() for l in added]

    async def add_host(self, kind: str, host: str, **extra) -> tuple[list[dict], list[dict]]:
        """Manual add by address. Returns (added lights, candidates that still need pairing)."""
        cands = await NET_KINDS[kind].from_host(self, host, **extra)
        added = []
        for c in cands:
            c["label"] = LABELS.get(kind, kind)
            c["known"] = c["id"] in self.lights
            if c.get("pair") == "none" or (c.get("pair") == "token" and extra.get("token")):
                added += await self.add(kind, c, **extra)
        done = {l["address"] for l in added}
        return added, [c for c in cands if c.get("pair") != "none" and c["id"] not in done and not added]

    async def forget(self, address: str) -> None:
        light = self.lights.pop(address, None) or self.lights.pop(address.upper(), None)
        if light:
            await light.close()
            self.screen.zones.pop(light.address, None)
            self.music.bands.pop(light.address, None)
            self.save()
            self.changed()
