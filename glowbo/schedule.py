"""Time rules: e.g. lights off at midnight if you forgot, back on at 6 AM.

Both example rules ship switched off; turn them on in the Schedule panel.

Rules only fire while Glowbo is running (turn on "Start with Windows"). An "off"
rule remembers what it switched off; an "on" rule with only_if_auto_off brings back
exactly those lights, as they were, and leaves alone anything you turned off yourself.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from . import protocol as P

if TYPE_CHECKING:
    from .manager import Manager

log = logging.getLogger("glowbo.schedule")

ALL_DAYS = [0, 1, 2, 3, 4, 5, 6]  # Monday = 0
WINDOW = timedelta(minutes=3)  # a rule still fires if we were busy/asleep for a moment

DEFAULT_RULES = [
    {
        "id": "midnight-off",
        "name": "Lights off at midnight",
        "enabled": False,
        "time": "00:00",
        "days": ALL_DAYS,
        "action": "off",
        "fade_min": 1,
        "targets": "all",
    },
    {
        "id": "morning-on",
        "name": "Back on at 6 AM",
        "enabled": False,
        "time": "06:00",
        "days": ALL_DAYS,
        "action": "on",
        "only_if_auto_off": True,
        "fade_min": 10,
        "kelvin": 2700,
        "bri": 200,
        "targets": "all",
    },
]


def _clean(rule: dict) -> dict:
    r = dict(rule)
    r["id"] = str(r.get("id") or uuid.uuid4().hex[:8])
    r["name"] = str(r.get("name") or "Rule")[:60]
    hh, mm = (int(x) for x in str(r.get("time", "00:00")).split(":")[:2])
    if not (0 <= hh < 24 and 0 <= mm < 60):
        raise ValueError("time must be HH:MM")
    r["time"] = f"{hh:02d}:{mm:02d}"
    r["days"] = sorted({int(d) for d in r.get("days", ALL_DAYS) if 0 <= int(d) <= 6})
    if r.get("action") not in ("on", "off"):
        raise ValueError("action must be on or off")
    r["enabled"] = bool(r.get("enabled", True))
    r["fade_min"] = max(0.0, min(100.0, float(r.get("fade_min", 0))))
    r["only_if_auto_off"] = bool(r.get("only_if_auto_off", False))
    r["kelvin"] = int(r.get("kelvin", 2700))
    r["bri"] = P.clamp_bri(float(r.get("bri", 200)))
    return r


class Scheduler:
    def __init__(self, mgr: Manager):
        self.mgr = mgr
        self.rules: list[dict] = [dict(r) for r in DEFAULT_RULES]
        self.auto_off: dict[str, dict] = {}  # address -> state before an "off" rule
        self.last_fired: dict[str, str] = {}
        self._fired: set[str] = set()
        self._task: asyncio.Task | None = None

    def load(self, data: dict) -> None:
        if "rules" in data:
            self.rules = []
            for r in data["rules"]:
                try:
                    self.rules.append(_clean(r))
                except (ValueError, TypeError) as e:
                    log.warning("dropping bad rule %s: %s", r, e)
        self.auto_off = dict(data.get("auto_off", {}))
        self.last_fired = dict(data.get("last_fired", {}))

    def dump(self) -> dict:
        return {"rules": self.rules, "auto_off": self.auto_off, "last_fired": self.last_fired}

    def snapshot(self) -> dict:
        return {"rules": self.rules, "last_fired": self.last_fired, "pending_restore": list(self.auto_off),
                "next": self._next_runs()}

    def _next_runs(self) -> dict[str, str]:
        now = datetime.now()
        out = {}
        for r in self.rules:
            if not r["enabled"] or not r["days"]:
                continue
            hh, mm = (int(x) for x in r["time"].split(":"))
            for add in range(8):
                d = (now + timedelta(days=add)).replace(hour=hh, minute=mm, second=0, microsecond=0)
                if d > now and d.weekday() in r["days"]:
                    out[r["id"]] = d.isoformat(timespec="minutes")
                    break
        return out

    def upsert(self, rule: dict) -> dict:
        r = _clean(rule)
        for i, old in enumerate(self.rules):
            if old["id"] == r["id"]:
                self.rules[i] = r
                break
        else:
            self.rules.append(r)
        self.mgr.save()
        self.mgr.changed()
        return r

    def delete(self, rule_id: str) -> None:
        self.rules = [r for r in self.rules if r["id"] != rule_id]
        self.mgr.save()
        self.mgr.changed()

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="scheduler")

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            self._task = None

    async def _run(self) -> None:
        while True:
            try:
                now = datetime.now()
                for r in list(self.rules):
                    if not r["enabled"] or now.weekday() not in r["days"]:
                        continue
                    hh, mm = (int(x) for x in r["time"].split(":"))
                    due = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
                    key = f"{r['id']}@{due:%Y-%m-%d %H:%M}"
                    if due <= now < due + WINDOW and key not in self._fired and self.last_fired.get(r["id"]) != key:
                        self._fired.add(key)
                        self.last_fired[r["id"]] = key
                        asyncio.create_task(self.fire(r))
            except Exception:  # noqa: BLE001
                log.exception("scheduler tick failed")
            await asyncio.sleep(15)

    async def fire(self, r: dict) -> None:
        log.info("rule %r firing", r["name"])
        lights = self.mgr.targets(r.get("targets", "all"))
        await self.mgr.stop_sync(restore=False)
        trans = int(r["fade_min"] * 600)  # 100 ms units
        # Make sure we know each light's real state before deciding anything.
        await asyncio.gather(*(l.ensure_connected(30) for l in lights))
        if r["action"] == "off":
            for l in lights:
                if l.on:
                    self.auto_off[l.address] = l.capture()
                    l.set(on=False, transition=trans)
                elif l.on is None:
                    # Never reached it this session: send the off anyway (it's queued until
                    # the light connects), but there's no known state to bring back later.
                    log.warning("%s unreachable at %s; off queued", l.name, r["time"])
                    l.set(on=False, transition=trans)
        else:
            for l in lights:
                saved = self.auto_off.pop(l.address, None)
                if r["only_if_auto_off"] and saved is None:
                    continue  # you switched it off yourself: leave it
                if l.on:
                    continue  # already on
                if saved:
                    l.restore({**saved, "on": True}, transition=trans)
                else:
                    l.set(on=True, bri=r["bri"], ct=P.kelvin_to_mireds(r["kelvin"]), transition=trans)
        self.mgr.save()
        self.mgr.changed()
