"""The config is never lost, whatever state it's in at startup. No bulbs needed.

Runs the real Manager.load() against temporary configs: a good one (loads, and becomes
the last good copy), a corrupt one (set aside, last good copy used), a missing one with
a backup (restored), one that's locked for a moment (retried), one that stays locked
and can't be set aside (startup refuses rather than run blank over it), and a first
run (empty, then saved).

    python tools/test_config_safety.py
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from glowbo import manager as M  # noqa: E402

M.time.sleep = lambda _s: None  # the retries back off; no need to wait in a test

CONFIG = {
    "lights": [{"kind": "hue-ble", "address": "F6:8A:74:3A:2C:16", "name": "Bedroom"},
               {"kind": "hue-ble", "address": "DA:4D:A3:65:B7:6F", "name": "Rumpus Room"}],
    "settings": {"idle_release_min": 15},
    "mood": {"opts": {"mood": "lava-lamp"}},
}


def fresh() -> Path:
    return Path(tempfile.mkdtemp()) / "config.json"


async def main() -> int:
    bad: list[str] = []

    def check(cond: bool, what: str) -> None:
        print(("PASS  " if cond else "FAIL  ") + what)
        if not cond:
            bad.append(what)

    # 1. a good config loads, and becomes the last good copy
    p = fresh()
    p.write_text(json.dumps(CONFIG), "utf-8")
    m = M.Manager(p)
    m.load()
    m.save()
    m._backup_config()
    backup = p.with_name(M.BACKUP_NAME)
    check(len(m.lights) == 2 and m.mood.opts["mood"] == "lava-lamp", "good config loads both lights and the mood")
    check(backup.exists() and len(json.loads(backup.read_text("utf-8"))["lights"]) == 2, "good config is backed up")

    # 2. corrupt config: set aside, last good copy used, nothing lost
    p.write_text('{"lights": [ {"kind": "hue-b', "utf-8")
    m = M.Manager(p)
    m.load()
    aside = list(p.parent.glob("config.bad-*.json"))
    check(len(m.lights) == 2, "corrupt config: lights come back from the last good copy")
    check(len(aside) == 1 and aside[0].read_text("utf-8").startswith('{"lights": [ {"kind"'),
          "corrupt config: the broken file is kept as config.bad-*.json")

    # 3. missing config with a backup: restored
    p2 = fresh()
    p2.with_name(M.BACKUP_NAME).write_text(json.dumps(CONFIG), "utf-8")
    m = M.Manager(p2)
    m.load()
    check(len(m.lights) == 2, "missing config: restored from the last good copy")

    # 4. locked for a moment (an antivirus scan at login): retried, loads fine
    p3 = fresh()
    p3.write_text(json.dumps(CONFIG), "utf-8")
    real_read = Path.read_text
    fails = {"n": 2}

    def flaky(self, *a, **k):
        if self == p3 and fails["n"] > 0:
            fails["n"] -= 1
            raise PermissionError(13, "The process cannot access the file because it is being used")
        return real_read(self, *a, **k)

    Path.read_text = flaky
    try:
        m = M.Manager(p3)
        m.load()
    finally:
        Path.read_text = real_read
    check(len(m.lights) == 2, "briefly locked config: retried and loaded")

    # 5. stays locked and can't be set aside: refuse to start, config untouched
    p4 = fresh()
    p4.write_text(json.dumps(CONFIG), "utf-8")
    real_replace = Path.replace

    def locked_read(self, *a, **k):
        if self == p4:
            raise PermissionError(13, "locked")
        return real_read(self, *a, **k)

    def locked_replace(self, target):
        if self == p4:
            raise PermissionError(13, "locked")
        return real_replace(self, target)

    Path.read_text, Path.replace = locked_read, locked_replace
    refused = False
    try:
        M.Manager(p4).load()
    except RuntimeError as e:
        refused = "not starting blank" in str(e)
    finally:
        Path.read_text, Path.replace = real_read, real_replace
    check(refused, "locked config: startup refuses instead of running blank")
    check(len(json.loads(p4.read_text("utf-8"))["lights"]) == 2, "locked config: the real config is untouched")

    # 6. first run: nothing there, starts empty and saves defaults
    p5 = fresh()
    m = M.Manager(p5)
    m.load()
    m.save()
    check(not m.lights and p5.exists(), "first run: empty, then a fresh config is saved")

    print("PASS" if not bad else f"FAILED ({len(bad)})")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
