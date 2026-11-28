"""Hue Bluetooth: recover from an unexpected drop in-process. No bulbs, no radio.

Swaps bleak's BleakClient for a fake that behaves the way the Windows stack did on
2026-11-27: after the bulb drops on its own, bleak closes the session but the GATT
services (with our notification handlers) stay open until disconnect() is called, and
while a previous client in this process still holds them, a new connection only sees
the generic services (1800/1801/180a), so the bulb looks "locked". A fresh process
connected instantly. Drives the real HueLight supervisor through two drops and checks
that it's connected again within seconds each time, with every client disposed.

    python tools/test_hue_reconnect.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from glowbo import light as L  # noqa: E402
from glowbo import protocol as P  # noqa: E402

HELD: set[int] = set()  # fake clients whose services are still open in this "process"


class FakeServices:
    def __init__(self, full: bool):
        self.full = full

    def get_characteristic(self, uuid):
        return object() if self.full or uuid not in (P.POWER,) else None


class FakeClient:
    made: list[FakeClient] = []

    def __init__(self, device, disconnected_callback=None, timeout=20.0, winrt=None):
        self.cb = disconnected_callback
        self.services = None
        self.connected = False
        self.disconnects = 0
        FakeClient.made.append(self)

    @property
    def is_connected(self) -> bool:
        return self.connected

    async def connect(self):
        await asyncio.sleep(0.01)
        self.services = FakeServices(full=not HELD)  # leaked services from an old client lock it
        self.connected = True
        HELD.add(id(self))

    async def disconnect(self):
        self.disconnects += 1
        if self.services is None:
            return
        if self.connected and self.cb:
            self.cb(self)
        self.services = None
        self.connected = False
        HELD.discard(id(self))

    async def read_gatt_char(self, uuid):
        return b"1.163.5"

    def drop(self):
        """The bulb goes away on its own: like bleak, close the session, keep the services."""
        self.connected = False
        if self.cb:
            self.cb(self)


class FakeMgr:
    def __init__(self):
        self.radio_lock = asyncio.Lock()

    def changed(self):
        pass

    def save(self):
        pass


async def main() -> int:
    L.BleakClient = FakeClient  # type: ignore[misc]
    L.LOCKED_FIRST_S = 0.5
    light = L.HueLight("AA:BB:CC:DD:EE:FF", "Bedroom", FakeMgr())

    async def noop(_c):
        return None

    light._read_state = noop  # type: ignore[method-assign]
    light._subscribe = noop  # type: ignore[method-assign]
    light.firmware = "1.163.5"
    light.start()
    bad = []

    async def wait_status(want: str, within: float) -> float:
        t0 = asyncio.get_running_loop().time()
        while light.status != want:
            if asyncio.get_running_loop().time() - t0 > within:
                return -1.0
            await asyncio.sleep(0.02)
        return asyncio.get_running_loop().time() - t0

    if await wait_status("connected", 3) < 0:
        bad.append(f"never connected at first (status {light.status})")
    for n in (1, 2):
        made = len(FakeClient.made)
        FakeClient.made[-1].drop()
        t0 = asyncio.get_running_loop().time()
        while light.status == "connected" and asyncio.get_running_loop().time() - t0 < 2:
            await asyncio.sleep(0.01)  # let the supervisor notice the drop
        took = await wait_status("connected", 5)
        if took >= 0 and len(FakeClient.made) == made:
            bad.append(f"drop {n}: no new connection was made")
        if took < 0:
            bad.append(f"drop {n}: stuck as {light.status!r} ({light.error})")
            break
        print(f"drop {n}: connected again after {took:.2f}s")
        await asyncio.sleep(0.2)
    await light.close()
    leaked = [c for c in FakeClient.made if c.services is not None and c is not FakeClient.made[-1]]
    print(f"{len(FakeClient.made)} clients made, {len(leaked)} left holding services")
    if leaked:
        bad.append(f"{len(leaked)} old clients never disposed")
    for b in bad:
        print("FAIL:", b)
    print("PASS" if not bad else "FAILED")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
