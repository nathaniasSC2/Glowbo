"""Local web UI + API.

WebSocket /ws      the UI: pushes {"type": "state", ...} snapshots, takes commands.
POST /api/command  the same commands as JSON, for scripts / Stream Deck / Kiki.
GET  /api/state    current snapshot.

Commands ("ids" is "all" or a list of bulb addresses):
  set        {"ids", "on", "bri" 1-254, "rgb" [r,g,b], "xy" [x,y], "kelvin" 2000-6500,
              "effect" name, "effect_speed" 0-254, "transition_ms"}
  sync       {"mode": "screen" | "music" | "mood" | "off", "restore": bool}
  mood       {"id": mood id | "surprise": true, "opts": {speed, brightness, shuffle_min, sleep_min}}
             (an id or surprise also starts playing; GET /api/moods lists them, with previews)
  screen     {"opts": {monitor, fps, intensity, saturation, smoothing, min_bri}, "zones": {addr: zone}}
  music      {"opts": {style, palette, sensitivity, min_bri, max_bri, speed}, "bands": {addr: band}}
  rule_save  {"rule": {...}}   rule_delete {"id"}   rule_run {"id"}
  settings   {"idle_release_min", "startup"}
  release | connect | scan | pair {"address"} | forget {"address"} | rename {"address", "name"}
  reconnect {"ids"} | quit
"""

from __future__ import annotations

import asyncio
import json
import logging
import weakref
from pathlib import Path

from aiohttp import WSMsgType, web

from . import moods
from . import protocol as P
from .light import describe
from .manager import Manager

log = logging.getLogger("glowbo.server")
WEB = Path(__file__).parent / "web"
_background: set[asyncio.Task] = set()
SLOW = {"scan", "pair", "rename", "sync", "forget", "rule_run", "settings", "quit"}


def translate(d: dict) -> dict:
    f: dict = {}
    if "on" in d:
        f["on"] = bool(d["on"])
    if "bri" in d:
        f["bri"] = P.clamp_bri(float(d["bri"]))
    if "rgb" in d:
        r, g, b = (float(c) for c in d["rgb"][:3])
        f["xy"] = P.rgb_to_xy(r, g, b)
    if "xy" in d:
        f["xy"] = (float(d["xy"][0]), float(d["xy"][1]))
    if "kelvin" in d:
        f["ct"] = P.kelvin_to_mireds(float(d["kelvin"]))
    if "ct" in d:
        f["ct"] = P.clamp_mireds(float(d["ct"]))
    if "effect" in d:
        name = str(d["effect"]).lower()
        if name not in P.EFFECTS:
            raise ValueError(f"unknown effect {name!r}; try one of {', '.join(P.EFFECTS)}")
        f["effect"] = P.EFFECTS[name]
    if "effect_speed" in d:
        f["effect_speed"] = int(d["effect_speed"])
    f["transition"] = max(0, round(float(d.get("transition_ms", 200)) / 100))
    return f


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)


async def dispatch(mgr: Manager, d: dict) -> dict | None:
    t = d.get("type")
    if t == "set":
        f = translate(d)
        targets = mgr.targets(d.get("ids", "all"))
        if mgr.active_sync and d.get("ids", "all") == "all":
            await mgr.stop_sync(restore=False)  # a manual "all lights" change wins over sync
        for light in targets:
            light.set(**f)
        return None
    if t == "sync":
        mode = d.get("mode", "off")
        if mode == "off":
            await mgr.stop_sync(restore=d.get("restore", True))
        else:
            await mgr.start_sync(mode)
        return None
    if t == "screen":
        mgr.screen.configure(d.get("opts"), d.get("zones"))
        return None
    if t == "music":
        mgr.music.configure(d.get("opts"), d.get("bands"))
        return None
    if t == "mood":
        if d.get("opts"):
            mgr.mood.configure(d["opts"])
        if d.get("id"):
            mgr.mood.set_mood(str(d["id"]))
        elif d.get("surprise"):
            mgr.mood.surprise()
        if (d.get("id") or d.get("surprise")) and not mgr.mood.running:
            await mgr.start_sync("mood")
        return None
    if t == "rule_save":
        return {"type": "rule_saved", "rule": mgr.scheduler.upsert(d["rule"])}
    if t == "rule_delete":
        mgr.scheduler.delete(str(d["id"]))
        return None
    if t == "rule_run":
        rule = next((r for r in mgr.scheduler.rules if r["id"] == d.get("id")), None)
        if rule is None:
            raise ValueError("no such rule")
        await mgr.scheduler.fire(rule)
        return {"type": "notice", "message": f"Ran: {rule['name']}"}
    if t == "settings":
        await asyncio.to_thread(mgr.update_settings, d)
        return None
    if t == "release":
        ids = d.get("ids", "all")
        if ids == "all":
            await mgr.stop_sync(restore=True)
            await asyncio.sleep(0.3)  # let the restore write go out first
            mgr.release_all()
        else:
            for light in mgr.targets(ids):
                light.release()
            mgr.changed()
        return None
    if t == "connect":
        mgr.connect_all()
        return None
    if t == "scan":
        return {"type": "scan_result", "devices": await mgr.scan()}
    if t == "pair":
        try:
            light = await mgr.pair(str(d["address"]))
            return {"type": "pair_result", "ok": True, "address": light["address"], "light": light}
        except Exception as e:  # noqa: BLE001
            return {"type": "pair_result", "ok": False, "address": d.get("address"), "message": describe(e)}
    if t == "forget":
        await mgr.forget(str(d["address"]))
        return None
    if t == "rename":
        for light in mgr.targets([str(d["address"])]):
            await light.rename(str(d["name"]))
        return None
    if t == "reconnect":
        for light in mgr.targets(d.get("ids", "all")):
            light.reconnect()
        return None
    if t == "quit":
        mgr.stop_event.set()
        return {"type": "notice", "message": "Glowbo is shutting down"}
    raise ValueError(f"unknown command type {t!r}")


async def ws_handler(request: web.Request) -> web.WebSocketResponse:
    mgr: Manager = request.app["mgr"]
    ws = web.WebSocketResponse(heartbeat=25)
    await ws.prepare(request)

    async def push(msg: str) -> None:
        if not ws.closed:
            await ws.send_str(msg)

    async def run(d: dict) -> None:
        try:
            res = await dispatch(mgr, d)
        except Exception as e:  # noqa: BLE001
            log.warning("command %s failed: %s", d.get("type"), e)
            res = {"type": "error", "message": describe(e)}
        if res:
            await push(json.dumps(res))

    mgr.add_listener(push)
    request.app["sockets"].add(ws)
    try:
        await push(json.dumps(mgr.snapshot()))
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                d = json.loads(msg.data)
            except ValueError:
                continue
            if d.get("type") in SLOW:
                _spawn(run(d))  # don't stall slider traffic behind a scan or pairing
            else:
                await run(d)
    finally:
        mgr.remove_listener(push)
        request.app["sockets"].discard(ws)
    return ws


async def close_sockets(app: web.Application) -> None:
    """On shutdown, tell every open UI to go away now instead of waiting them out."""
    for ws in list(app["sockets"]):
        await ws.close(code=1001, message=b"Glowbo is shutting down")


async def api_command(request: web.Request) -> web.Response:
    try:
        d = await request.json()
        res = await dispatch(request.app["mgr"], d)
    except Exception as e:  # noqa: BLE001
        return web.json_response({"ok": False, "error": describe(e)}, status=400)
    return web.json_response({"ok": True, **(res or {})})


async def api_state(request: web.Request) -> web.Response:
    return web.json_response(request.app["mgr"].snapshot())


async def api_moods(request: web.Request) -> web.Response:
    mgr: Manager = request.app["mgr"]
    lite = request.query.get("lite") == "1"
    lights = max(2, min(len(mgr.lights), 4))
    data = await asyncio.to_thread(moods.catalog, lights, lite)  # first full call samples ~10k frames
    return web.json_response({"categories": moods.CATEGORIES, "moods": data})


async def index(_request: web.Request) -> web.FileResponse:
    return web.FileResponse(WEB / "index.html", headers={"Cache-Control": "no-store"})


MANIFEST = {
    "name": "Glowbo",
    "short_name": "Glowbo",
    "description": "Hue Bluetooth lights, screen and music sync",
    "start_url": "/",
    "scope": "/",
    "display": "standalone",
    "background_color": "#08080c",
    "theme_color": "#08080c",
    "icons": [
        {"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png"},
        {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
    ],
}


async def manifest(_request: web.Request) -> web.Response:
    return web.json_response(MANIFEST, content_type="application/manifest+json")


@web.middleware
async def no_cache(request: web.Request, handler):
    resp = await handler(request)
    if request.path.startswith("/static/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


def make_app(mgr: Manager) -> web.Application:
    app = web.Application(middlewares=[no_cache])
    app["mgr"] = mgr
    app["sockets"] = weakref.WeakSet()
    app.on_shutdown.append(close_sockets)
    app.router.add_get("/", index)
    app.router.add_get("/manifest.webmanifest", manifest)
    app.router.add_get("/ws", ws_handler)
    app.router.add_get("/api/state", api_state)
    app.router.add_get("/api/moods", api_moods)
    app.router.add_post("/api/command", api_command)
    app.router.add_static("/static/", WEB)
    return app
