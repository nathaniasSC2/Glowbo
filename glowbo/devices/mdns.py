"""One shared mDNS browse for every backend that announces itself (WLED, Nanoleaf, Elgato, Hue Bridge...)."""

from __future__ import annotations

import asyncio
import logging

log = logging.getLogger("glowbo.mdns")


async def browse(types: list[str], timeout: float = 4.0) -> list[dict]:
    """[{type, name, host, port, props}] for every service of the given types seen within timeout."""
    if not types:
        return []
    try:
        from zeroconf import ServiceStateChange
        from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo, AsyncZeroconf
    except ImportError:
        log.warning("zeroconf not installed: network discovery off (manual add still works)")
        return []
    seen: list[tuple[str, str]] = []

    def on_change(zeroconf, service_type, name, state_change):  # noqa: ANN001
        if state_change is ServiceStateChange.Added:
            seen.append((service_type, name))

    azc = AsyncZeroconf()
    browser = AsyncServiceBrowser(azc.zeroconf, types, handlers=[on_change])
    try:
        await asyncio.sleep(timeout)
        out = []
        for stype, name in dict.fromkeys(seen):
            info = AsyncServiceInfo(stype, name)
            if not await info.async_request(azc.zeroconf, 1500):
                continue
            addrs = [a for a in info.parsed_addresses() if ":" not in a] or info.parsed_addresses()
            if not addrs:
                continue
            props = {k.decode(errors="ignore"): (v.decode(errors="ignore") if isinstance(v, bytes) else v)
                     for k, v in (info.properties or {}).items()}
            out.append({"type": stype, "name": name.split("." + stype)[0], "host": addrs[0],
                        "port": info.port, "props": props})
        return out
    finally:
        await browser.async_cancel()
        await azc.async_close()
