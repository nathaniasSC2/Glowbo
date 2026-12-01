"""Who can use Glowbo. No bulbs, nothing on the network: everything stays on this PC.

Runs the real web app with an empty config and pretends requests come from other
addresses. Checks that this PC and `tailscale serve` just work, that other websites
can't use Glowbo through a browser (cross-site requests, DNS rebinding), that other
devices need the access code (and only on a private network), that a new code signs
them out, and that Other devices really starts and stops listening (on 127.0.0.2,
standing in for the home network, so no firewall prompt).

    python tools/test_access.py
"""

from __future__ import annotations

import asyncio
import json
import socket
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import aiohttp  # noqa: E402
from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from glowbo import access as A  # noqa: E402
from glowbo.manager import Manager  # noqa: E402
from glowbo.server import make_app  # noqa: E402

PEER = {"ip": "127.0.0.1"}
A.Access.peer = staticmethod(lambda _r: PEER["ip"])  # type: ignore[method-assign]
LOCAL = {"Host": "127.0.0.1:8137"}


async def main() -> int:
    bad: list[str] = []

    def check(cond: bool, what: str) -> None:
        print(("PASS  " if cond else "FAIL  ") + what)
        if not cond:
            bad.append(what)

    mgr = Manager(Path(tempfile.mkdtemp()) / "config.json")
    mgr.load()
    access = A.Access(mgr, 8137)
    mgr.access = access
    client = TestClient(TestServer(make_app(mgr, access)))
    await client.start_server()
    cmd = json.dumps({"type": "connect"})  # harmless: no lights

    async def status(method: str, path: str, peer: str = "127.0.0.1", headers=None, **kw) -> int:
        PEER["ip"] = peer
        async with client.request(method, path, headers={**LOCAL, **(headers or {})}, **kw) as r:
            return r.status

    # this PC
    check(await status("GET", "/api/state") == 200, "this PC: state")
    check(await status("POST", "/api/command", data=cmd) == 200, "this PC: a command (no Origin, like a script)")
    check(await status("POST", "/api/command", data=cmd, headers={"Origin": "http://127.0.0.1:8137"}) == 200,
          "this PC: a command from Glowbo's own page")
    r = await client.get("/", headers=LOCAL)
    check("frame-ancestors 'none'" in r.headers.get("Content-Security-Policy", ""), "the page can't be framed")

    # other websites, through the browser on this PC
    evil = {"Origin": "https://evil.example"}
    check(await status("POST", "/api/command", data=cmd, headers=evil) == 403, "another website: command refused")
    check(await status("GET", "/api/cue/flash", headers={"Sec-Fetch-Site": "cross-site"}) == 403,
          "another website: cue link (an <img>) refused")
    check(await status("POST", "/api/command", data=cmd, headers={"Origin": "null"}) == 403,
          "a sandboxed page: refused")
    PEER["ip"] = "127.0.0.1"
    try:
        ws = await client.ws_connect("/ws", headers={**LOCAL, **evil})
        await ws.close()
        check(False, "another website: websocket refused")
    except aiohttp.WSServerHandshakeError as e:
        check(e.status == 403, "another website: websocket refused")
    check(await status("GET", "/api/state", headers={"Host": "rebind.evil.example:8137"}) == 401,
          "DNS rebinding (unknown Host): needs the code")

    # tailscale serve: loopback, *.ts.net
    ts = {"Host": "pc.tailnet.ts.net", "Origin": "https://pc.tailnet.ts.net"}
    check(await status("POST", "/api/command", data=cmd, headers=ts) == 200, "tailscale serve: works without a code")
    ts2 = {"Host": "127.0.0.1:8137", "X-Forwarded-Host": "pc.tailnet.ts.net", "Origin": "https://pc.tailnet.ts.net"}
    check(await status("POST", "/api/command", data=cmd, headers=ts2) == 200,
          "tailscale serve that rewrites Host: works")

    # other devices, Other devices off
    phone = "192.168.1.20"
    check(await status("GET", "/api/state", peer=phone, headers={"Host": "192.168.1.5:8137"}) == 401,
          "Other devices off: a phone gets nothing")
    check(await status("GET", "/", peer=phone, headers={"Host": "192.168.1.5:8137"}) == 200,
          "Other devices off: the page itself loads (to say so)")

    # turn it on (from this PC)
    PEER["ip"] = "127.0.0.1"
    await client.post("/api/command", data=json.dumps({"type": "settings", "network": True}), headers=LOCAL)
    code = mgr.settings.get("access_code", "")
    check(len(A._norm(code)) == 8, "turning it on makes an 8-character code")
    snap = json.dumps(mgr.snapshot())
    check(code not in snap and mgr.settings["device_token"] not in snap, "the code and token never go in the state")
    PEER["ip"] = "127.0.0.1"
    info = await (await client.get("/api/access", headers=LOCAL)).json()
    check(info.get("code") == code, "this PC sees the code")

    # a phone on the home network
    ph = {"Host": "192.168.1.5:8137", "Origin": "http://192.168.1.5:8137"}
    PEER["ip"] = phone
    info = await (await client.get("/api/access", headers=ph)).json()
    check(info == {"allowed": False, "local": False, "network": True}, "a phone sees no code before signing in")
    check(await status("GET", "/api/state", peer=phone, headers=ph) == 401, "a phone without the code: refused")
    PEER["ip"] = phone
    r = await client.post("/api/login", json={"code": "WRONG-CODE"}, headers=ph)
    check(r.status == 401, "a wrong code: refused")
    PEER["ip"] = phone
    r = await client.post("/api/login", json={"code": code.lower().replace("-", " ")}, headers=ph)
    check(r.status == 200 and A.COOKIE in r.cookies, "the right code (any case, any spacing): signed in")
    check(await status("GET", "/api/state", peer=phone, headers=ph) == 200, "a signed-in phone: state")
    PEER["ip"] = phone
    ws = await client.ws_connect("/ws", headers=ph)
    first = await ws.receive_json(timeout=3)
    check(first.get("type") == "state", "a signed-in phone: websocket")
    await ws.send_json({"type": "settings", "new_code": True})
    reply = await ws.receive_json(timeout=3)
    check(reply.get("type") == "error" and mgr.settings["access_code"] == code,
          "a phone can't change the code or turn Other devices off")

    # scripts on another device: ?key= or X-Glowbo-Key
    client.session.cookie_jar.clear()
    check(await status("POST", "/api/command", peer="192.168.1.30", data=cmd,
                       headers={"Host": "192.168.1.5:8137", "X-Glowbo-Key": code}) == 200, "a script with the code")
    check(await status("POST", f"/api/command?key={code}", peer="192.168.1.30", data=cmd,
                       headers={"Host": "192.168.1.5:8137"}) == 200, "a script with ?key=")
    check(await status("POST", "/api/command", peer="100.92.1.2", data=cmd,
                       headers={"Host": "pc:8137", "X-Glowbo-Key": code}) == 200, "a Tailscale device with the code")
    check(await status("POST", "/api/command", peer="203.0.113.9", data=cmd,
                       headers={"Host": "1.2.3.4:8137", "X-Glowbo-Key": code}) == 401,
          "the internet (a port forward): refused, even with the code")

    # brute force
    PEER["ip"] = "192.168.1.66"
    codes = []
    for _ in range(A.MAX_FAILS + 1):
        r = await client.post("/api/login", json={"code": "AAAA-AAAA"}, headers={"Host": "192.168.1.5:8137"})
        codes.append(r.status)
    check(codes[-1] == 429, "too many wrong codes: wait a minute")

    # a new code from this PC signs the phone out
    PEER["ip"] = "127.0.0.1"
    await client.post("/api/command", data=json.dumps({"type": "settings", "new_code": True}), headers=LOCAL)
    msg = await ws.receive(timeout=3)
    while msg.type == aiohttp.WSMsgType.TEXT:
        msg = await ws.receive(timeout=3)
    check(msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING),
          "a new code closes the phone's connection")
    check(mgr.settings["access_code"] != code, "a new code is new")
    await client.close()

    # Other devices really listens and stops (127.0.0.2 stands in for the home network)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    mgr2 = Manager(Path(tempfile.mkdtemp()) / "config.json")
    mgr2.load()
    acc2 = A.Access(mgr2, port)
    mgr2.access = acc2
    A.lan_addresses = lambda: ["127.0.0.2"]
    runner = web.AppRunner(make_app(mgr2, acc2))
    await runner.setup()
    await acc2.start(runner)

    def reachable(host: str) -> bool:
        try:
            socket.create_connection((host, port), timeout=1).close()
            return True
        except OSError:
            return False

    check(reachable("127.0.0.1") and not reachable("127.0.0.2"), "off: listens on this PC only")
    mgr2.update_settings({"network": True})
    await acc2.apply()
    check(reachable("127.0.0.1") and reachable("127.0.0.2"), "on: also listens on the network address")
    mgr2.update_settings({"network": False})
    await acc2.apply()
    check(reachable("127.0.0.1") and not reachable("127.0.0.2"), "off again: stops listening there")
    await acc2.stop()
    await runner.cleanup()

    print("PASS" if not bad else f"FAILED ({len(bad)})")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
