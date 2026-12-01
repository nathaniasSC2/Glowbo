"""python -m glowbo  ->  starts the light server and opens the UI."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import socket
import sys
import time
import webbrowser

from aiohttp import web

from .access import Access
from .manager import Manager, config_dir
from .server import make_app

log = logging.getLogger("glowbo")


def _port_in_use(host: str, port: int) -> bool:
    with contextlib.suppress(OSError), socket.create_connection((host, port), timeout=0.5):
        return True
    return False


async def serve(args: argparse.Namespace) -> None:
    url_host = "127.0.0.1" if args.host in (None, "0.0.0.0", "::") else args.host
    url = f"http://{url_host}:{args.port}/"
    if _port_in_use(url_host, args.port):  # almost certainly Glowbo already running: just show it
        log.info("Glowbo already running at %s", url)
        if not args.no_browser:
            webbrowser.open(url)
        return
    mgr = Manager()
    log.info("starting (config: %s)", mgr.path)
    # Load the config and start the lights before anything can see the engine. If this
    # fails, the process exits and the tray restarts it, instead of an empty Glowbo
    # sitting there looking like it forgot everything.
    await mgr.start()
    access = Access(mgr, args.port, args.host)
    mgr.access = access
    # Short shutdown_timeout: open websockets (the window, a phone) otherwise hold Quit for 60 s.
    runner = web.AppRunner(make_app(mgr, access), access_log=None, shutdown_timeout=3.0)
    await runner.setup()
    try:
        await access.start(runner)  # this PC, plus the home network and tailnet if Other devices is on
    except OSError:
        log.info("Glowbo already running at %s (lost the race for the port)", url)
        await mgr.shutdown(save=False)  # the other one owns the config
        await access.stop()
        await runner.cleanup()
        if not args.no_browser:
            webbrowser.open(url)
        return
    log.info("Glowbo running at %s  (config: %s)", url, mgr.path)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        await mgr.stop_event.wait()
        await asyncio.sleep(0.3)  # let the "shutting down" notice reach the UI
    finally:
        log.info("shutting down, releasing lights")
        await mgr.shutdown()
        await access.stop()
        await runner.cleanup()


def main() -> None:
    ap = argparse.ArgumentParser(prog="glowbo", description="Philips Hue Bluetooth control, no bridge.")
    ap.add_argument("--host", default=None,
                    help="listen only here (default: this PC, plus your network when Other devices is on)")
    ap.add_argument("--port", type=int, default=8137)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args()

    console = sys.stderr is not None
    if not console:
        # pythonw (the tray, Start with Windows) has no stderr, so tracebacks and logging's
        # own failures would vanish. Keep them in a file instead.
        errors = config_dir() / "engine-errors.log"
        mode = "w" if errors.exists() and errors.stat().st_size > 1_000_000 else "a"
        sys.stderr = open(errors, mode, encoding="utf-8", buffering=1)  # noqa: SIM115
        print(f"--- engine started {time.strftime('%Y-%m-%d %H:%M:%S')}", file=sys.stderr)
    handlers: list[logging.Handler] = [logging.FileHandler(config_dir() / "glowbo.log", encoding="utf-8")]
    if console:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        handlers=handlers,
    )
    if not args.debug:
        logging.getLogger("bleak").setLevel(logging.WARNING)
    try:
        asyncio.run(serve(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
