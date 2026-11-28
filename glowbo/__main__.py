"""python -m glowbo  ->  starts the light server and opens the UI."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import webbrowser

from aiohttp import web

from .manager import Manager, config_dir
from .server import make_app

log = logging.getLogger("glowbo")


async def serve(args: argparse.Namespace) -> None:
    url_host = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
    url = f"http://{url_host}:{args.port}/"
    mgr = Manager()
    # Short shutdown_timeout: open websockets (the window, a phone) otherwise hold Quit for 60 s.
    runner = web.AppRunner(make_app(mgr), access_log=None, shutdown_timeout=3.0)
    await runner.setup()
    try:
        await web.TCPSite(runner, args.host, args.port).start()
    except OSError:
        # Port taken: almost certainly Glowbo already running. Just show it.
        log.info("Glowbo already running at %s", url)
        if not args.no_browser:
            webbrowser.open(url)
        await runner.cleanup()
        return
    await mgr.start()
    log.info("Glowbo running at %s  (config: %s)", url, mgr.path)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        await mgr.stop_event.wait()
        await asyncio.sleep(0.3)  # let the "shutting down" notice reach the UI
    finally:
        log.info("shutting down, releasing lights")
        await mgr.shutdown()
        await runner.cleanup()


def main() -> None:
    ap = argparse.ArgumentParser(prog="glowbo", description="Philips Hue Bluetooth control, no bridge.")
    ap.add_argument("--host", default="127.0.0.1", help="bind address (0.0.0.0 to reach it from the phone)")
    ap.add_argument("--port", type=int, default=8137)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args()

    handlers: list[logging.Handler] = [logging.FileHandler(config_dir() / "glowbo.log", encoding="utf-8")]
    if sys.stderr is not None:  # None under pythonw (Start with Windows)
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
