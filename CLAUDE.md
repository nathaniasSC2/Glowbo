# Glowbo: notes for AI assistants (and humans)

Glowbo controls Philips Hue **Bluetooth** bulbs from a Windows PC with no bridge. There
are two parts:
- the Python engine (`glowbo/`), which does BLE, sync, moods, schedules and the HTTP/WS
  API on 127.0.0.1:8137 (plus the PC's private addresses when Settings → Other devices is
  on; see `access.py`);
- the Rust tray (`tray/`), which shows a tray icon, a WebView2 window, and starts and
  supervises the engine. 127.0.0.1:8138 is its single-instance lock.

Dev setup, testing without bulbs, adding moods and releases are all in
[CONTRIBUTING.md](CONTRIBUTING.md). Never run flashing or fast-changing tests on real
bulbs without asking the person in the room first.

## Lights and cues

- Every light implements `devices/base.py`. Hue Bluetooth is `HueLight` in `light.py`;
  network kinds are `NetLight` subclasses registered in `devices/__init__.py:NET_KINDS`.
- Commands are canonical: `bri` is 1–254, `ct` is mireds, `transition` is in 100 ms
  units, colour comes as `xy` plus `rgb`. Each backend converts to its own units.
- Each backend declares `max_rate`; the latest-wins queue drops frames above it.
- `tools/test_backends.py` runs every backend against `tools/fake_lights.py`. Keep it
  green and extend it with each new backend.
- A light with LEDs of its own sets `pixels` and takes `set_pixels()`: one colour per LED,
  LED 0 at the top, clockwise seen from the front. Screen sync's `edges` zone feeds it
  (`edge_weights` and `edge_colors` in `sync/screen.py`): each LED gets the stretch of the
  screen's edge in its direction, and the middle of the screen counts for nothing.
  `tools/test_screen_edges.py` paints fake screens to check it. Moods, music and cues
  still give such a light one colour.
- Moods (`moods.py`) are a theme plus a score of movements (`Mv`), arranged by style or
  hand-written. Two rules, both enforced by `tools/check_moods.py` (run it after touching
  a mood or the arrangement code):
  - never jarring: no score's pace may beat its theme's;
  - the vibe rule: a mood shows only its own colours (palette, `via`, sparkle, accents,
    `colours=`) and shades of them. Every colour change goes through `Mood._shade`,
    `_toward` or `crossfade`, which fade through a dim glow (`_cross`) between colour
    families instead of sweeping through hues the mood doesn't own.
  - Anything that brightens (swells, sparkles, beats) scales by `fading()`, so it never
    lifts a colour change into view. Movement crossfades decide once per crossfade
    whether to hand over between families (`handover`), so they never flicker.
- Any mood can react to music (`opts.music`): `sync/mood.py` shares music sync's
  `AudioListener`, conducts the score by section loudness and layers beats over the
  mood. `tools/check_music_moods.py` tests it with a synthetic song.
- The engine saves what's playing (`resume` in config.json) and picks it back up after a
  restart within 10 minutes, so an update restart doesn't kill a mood or screen sync.
- Cues (`cues.py`) set `mgr.overlay` while playing. Screen, music and mood syncs hold
  their frames during a cue, then `mgr.resync()` forces their next frame out. With no
  sync running, a cue restores each light's captured state. Queued duplicates merge.

## Gotchas (all hit for real)

- **One BLE link per bulb, mostly.** While the phone's Hue app holds a bulb, the PC may
  not reach it, so idle bulbs are released (`settings.idle_release_min`) and any command
  reconnects.
- **Connect by address, not by scan** (`BLEDevice(addr, name, None)`). A bulb Windows
  already holds a link to stops advertising.
- **Use `use_cached_services=True`.** A fresh GATT discovery on Windows sometimes hangs
  for 20 s, or comes back "access denied" on every service. The cache connects in about
  2 s; fall back to discovery only if the cache is empty.
- **"Access denied" or "light service missing"** with only 1800/1801/180a visible means
  the bulb won't accept the encrypted link. Either the Hue app is mid firmware update
  (wait for it), or the bulb dropped this PC's pairing. In that case unpair on Windows
  and pair again while the bulb is discoverable.
- **Always `disconnect()` a client, even after the bulb dropped on its own.** bleak's
  clean-up after an unexpected drop closes the session but leaves the GATT services
  open with our notification handlers registered, and they stay alive for the life of
  the process: every later connection saw the bulb "locked" until the engine restarted.
  `light._dispose()` does it; `tools/test_hue_reconnect.py` reproduces the old failure.
- **Pairing:** `client.pair()` only works while the bulb is discoverable (Hue app →
  Settings → Voice assistants → Alexa → Make discoverable).
- **Effect off plus a colour in one TLV packet:** the bulb applies effect-off last and
  snaps back to the effect's colour. Send `effect=0` alone first (`light._send`).
- **soundcard and COM:** its first import calls `CoInitializeEx` and raises if COM is
  already initialised on that thread. Import it fresh on the listener thread, and only
  call `CoInitializeEx` by hand on later runs.
- **DXGI vtable indices** in `capture.py` come from the SDK headers:
  - ID3D11DeviceContext: Map 14, Unmap 15, CopySubresourceRegion 46, GenerateMips 54;
  - IDXGIOutput1::DuplicateOutput 22;
  - IDXGIOutputDuplication: AcquireNextFrame 8, ReleaseFrame 14.
- **aiohttp waits up to 60 s for open handlers on shutdown**, and every open UI is a
  websocket. `close_sockets` plus `shutdown_timeout=3` keep Quit instant.
- **WebView2 multiplies pages by the Windows Accessibility text size**, on top of
  monitor scaling. The tray zooms the page to the window width instead (`fit_zoom`,
  `DESIGN_WIDTH`).
- **Startup loads the config before the web server opens.** An engine started at login
  once served an empty Glowbo for hours without ever loading the config, and under
  pythonw its errors went nowhere. Now a failed start exits (the tray restarts
  it), an unreadable config is retried, set aside or refused (never run blank over it),
  `config.backup.json` keeps the last good copy, and pythonw's stderr goes to
  `engine-errors.log`. `tools/test_config_safety.py` covers it.
- **Who may use the engine is `access.py`, applied by `server.guard`.** This PC and
  `tailscale serve` (loopback with a *.ts.net Host) are trusted. Other devices need the
  access code (cookie, `?key=` or `X-Glowbo-Key`), and only from private addresses.
  Browser requests started by another website are refused (Origin, Sec-Fetch-Site), and a
  loopback request with an unknown Host (DNS rebinding) counts as another device. Never
  put `access_code` or `device_token` in the snapshot: other devices receive it.
  `tools/test_access.py` covers it.
- **Never put a URL with a token in an error.** `describe()` keeps only the host, since
  errors reach the UI and the log (Nanoleaf puts its token in the URL path).
- **The LG monitor ring is raw LEDs over USB** (`devices/lgmonitor.py` on `devices/winhid.py`):
  - A colour part of 0 in a live frame can hang the lighting controller. Nothing below 1
    is sent, and "off" is the power command.
  - It has no fades. The backend plays them at 50 fps and waits for each frame's time on
    the worker thread (`time.sleep` is exact; the Windows event loop only ticks every 15 ms).
  - The LEDs are linear 8-bit PWM. Colours go through sRGB → linear, and the 48 LEDs
    round up one at a time so dim fades don't step.
  - Its mode can't be read back, only power and the brightness level. The level also
    scales live frames, so it goes to 12 while Glowbo drives the ring and back afterwards.
  - USB reads and writes are overlapped with timeouts. A blocking write to a sleeping
    monitor would hang a worker thread, and Quit with it.
- **Schedules only fire while the engine runs.** Bulb-side timers (an unexplored GATT
  service) would make them work with the PC off.
