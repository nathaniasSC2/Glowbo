"""Who can use Glowbo, and where it listens.

- This PC is trusted, and so is `tailscale serve` (it hands Glowbo requests from your own
  tailnet on this PC, under a *.ts.net name).
- Settings → Other devices makes Glowbo also listen on this PC's private addresses (home
  network and Tailscale). Those devices enter the access code once, and their browser
  keeps a sign-in cookie. Scripts send the code as ?key= or an X-Glowbo-Key header.
  Glowbo never accepts the internet, even through a port forward.
- Other websites can't use Glowbo through your browser: cross-site requests are refused
  (Origin and Sec-Fetch-Site), and so is DNS rebinding (an unknown Host name needs the
  code).
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import ipaddress
import logging
import secrets
import socket
import time
import weakref
from urllib.parse import urlsplit

from aiohttp import web

log = logging.getLogger("glowbo.access")

COOKIE = "glowbo_device"
CODE_CHARS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I/L: easy to read off a screen
LOCAL_NAMES = {"127.0.0.1", "localhost", "::1"}
PRIVATE = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10")]
TAILSCALE = ipaddress.ip_network("100.64.0.0/10")
REFRESH_S = 30  # how often to pick up new addresses (Wi-Fi changes, Tailscale coming up)
MAX_FAILS = 8  # wrong codes per address per minute


def new_code() -> str:
    c = "".join(secrets.choice(CODE_CHARS) for _ in range(8))
    return f"{c[:4]}-{c[4:]}"


def _norm(code: str) -> str:
    return "".join(ch for ch in str(code).upper() if ch.isalnum())


def _same(a: str, b: str) -> bool:
    return bool(a) and bool(b) and hmac.compare_digest(a.encode(), b.encode())


def _host_name(host: str) -> str:
    """'name:port' or '[v6]:port' -> name, lowercased."""
    host = host.strip().lower()
    if host.startswith("["):
        return host[1:].split("]", 1)[0]
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


def _ip(addr: str | None):
    try:
        return ipaddress.ip_address((addr or "").split("%", 1)[0])
    except ValueError:
        return None


def _private(ip) -> bool:
    return ip is not None and ip.version == 4 and any(ip in n for n in PRIVATE)


def lan_addresses() -> list[str]:
    """This PC's private IPv4 addresses: home network first, then Tailscale."""
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
    except OSError:
        return []
    ips = {ipaddress.ip_address(i[4][0]) for i in infos}
    return [str(ip) for ip in sorted((ip for ip in ips if _private(ip)), key=lambda ip: (ip in TAILSCALE, ip))]


class Access:
    def __init__(self, mgr, port: int, host: str | None = None):
        self.mgr = mgr
        self.port = port
        self.host = host  # --host: listen exactly there instead
        self.runner: web.AppRunner | None = None
        self.sites: dict[str, web.TCPSite] = {}
        self.remote_sockets: weakref.WeakSet = weakref.WeakSet()
        self._fails: dict[str, list[float]] = {}
        self._task: asyncio.Task | None = None
        self._failed_addrs: set[str] = set()
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------ settings

    @property
    def network(self) -> bool:
        return bool(self.mgr.settings.get("network"))

    @property
    def code(self) -> str:
        return str(self.mgr.settings.get("access_code") or "")

    @property
    def token(self) -> str:
        return str(self.mgr.settings.get("device_token") or "")

    # ------------------------------------------------------------ checks

    @staticmethod
    def peer(request: web.Request) -> str | None:
        return request.remote

    def is_local(self, request: web.Request) -> bool:
        ip = _ip(self.peer(request))
        if ip is None or not ip.is_loopback:
            return False
        name = _host_name(request.headers.get("Host", ""))
        return name in LOCAL_NAMES or name.endswith(".ts.net")

    def cross_site(self, request: web.Request) -> bool:
        """A browser request that another website started."""
        origin = request.headers.get("Origin")
        if origin is not None:
            netloc = urlsplit(origin).netloc.lower()
            hosts = {request.headers.get("Host", "").lower()}
            if (ip := _ip(self.peer(request))) is not None and ip.is_loopback:
                hosts.add(request.headers.get("X-Forwarded-Host", "").lower())  # tailscale serve
            return not netloc or netloc not in hosts
        return request.headers.get("Sec-Fetch-Site", "") in ("cross-site", "same-site")

    def allowed(self, request: web.Request) -> bool:
        if self.is_local(request):
            return True
        ip = _ip(self.peer(request))
        if not self.network or not self.code or ip is None or not (ip.is_loopback or _private(ip)):
            return False
        if _same(request.cookies.get(COOKIE, ""), self.token):
            return True
        key = request.headers.get("X-Glowbo-Key") or request.query.get("key") or ""
        return _same(_norm(key), _norm(self.code))

    # ------------------------------------------------------------ sign-in

    def login(self, request: web.Request, code: str) -> web.Response:
        who = self.peer(request) or "?"
        now = time.monotonic()
        fails = [t for t in self._fails.get(who, []) if now - t < 60]
        self._fails[who] = fails
        if len(fails) >= MAX_FAILS:
            return web.json_response({"ok": False, "error": "Too many tries. Wait a minute."}, status=429)
        ip = _ip(who)
        if not (self.network and self.code and ip is not None and (ip.is_loopback or _private(ip))):
            return web.json_response({"ok": False, "error": "Other devices are turned off on the PC."}, status=403)
        if not _same(_norm(code), _norm(self.code)):
            fails.append(now)
            return web.json_response({"ok": False, "error": "That code didn't work."}, status=401)
        self._fails.pop(who, None)
        resp = web.json_response({"ok": True})
        resp.set_cookie(COOKIE, self.token, max_age=400 * 86400, httponly=True, samesite="Strict", path="/")
        log.info("a device at %s signed in", who)
        return resp

    def info(self, request: web.Request) -> dict:
        local = self.is_local(request)
        d = {"allowed": self.allowed(request), "local": local, "network": self.network}
        if local:
            d["code"] = self.code if self.network else ""
            d["urls"] = self.urls() if self.network else []
        return d

    def urls(self) -> list[dict]:
        out = []
        for addr in self.sites:
            ip = _ip(addr)
            if ip is not None and _private(ip):
                label = "Tailscale" if ip in TAILSCALE else "Home network"
                out.append({"label": label, "url": f"http://{addr}:{self.port}/"})
        if name := socket.gethostname().lower():  # works on Tailscale and many home networks
            out.append({"label": "By name", "url": f"http://{name}:{self.port}/"})
        return out

    # ------------------------------------------------------------ listening

    def _wanted(self) -> list[str]:
        if self.host:
            return [self.host]
        return ["127.0.0.1", *(lan_addresses() if self.network else [])]

    async def start(self, runner: web.AppRunner) -> None:
        """Listen on this PC (raises OSError if the port is taken), plus the network if on."""
        self.runner = runner
        first = self._wanted()[0]
        site = web.TCPSite(runner, first, self.port)
        await site.start()
        self.sites[first] = site
        await self.apply()
        self._task = asyncio.create_task(self._refresh())

    async def apply(self, kick: bool = False) -> None:
        """Match the listening addresses to the setting. kick: sign every other device out."""
        async with self._lock:
            if self.runner is not None:
                await self._bind()
        if kick or not self.network:
            for ws in list(self.remote_sockets):
                await ws.close(code=4001, message=b"signed out")

    async def _bind(self) -> None:
        wanted = self._wanted()
        for addr in [a for a in self.sites if a not in wanted]:
            await self.sites.pop(addr).stop()  # open connections stay; other devices get kicked below
            log.info("stopped listening on %s", addr)
        for addr in wanted:
            if addr in self.sites:
                continue
            site = web.TCPSite(self.runner, addr, self.port)
            try:
                await site.start()
            except OSError as e:
                if addr not in self._failed_addrs:
                    log.warning("can't listen on %s:%d: %s", addr, self.port, e)
                    self._failed_addrs.add(addr)
                continue
            self._failed_addrs.discard(addr)
            self.sites[addr] = site
            log.info("listening on %s:%d for other devices", addr, self.port)

    async def _refresh(self) -> None:
        while True:
            await asyncio.sleep(REFRESH_S)
            if self.network:
                with contextlib.suppress(Exception):
                    await self.apply()

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
        for site in list(self.sites.values()):
            with contextlib.suppress(Exception):
                await site.stop()
        self.sites.clear()
