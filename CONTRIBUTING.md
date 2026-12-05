# Contributing to Glowbo

Thanks for helping! New moods, bug reports from bulb models we haven't seen, and fixes
are all welcome.

## Dev setup

```powershell
.\Glowbo.cmd --debug                     # sets up .venv, starts the engine, opens the UI
.venv\Scripts\python -m glowbo --debug   # the same, by hand
tray\build.cmd                           # the Rust tray app -> Glowbo.exe (needs Rust)
```

Static files in `glowbo/web/` are served from disk, so a browser refresh picks up UI
changes. Python changes need an engine restart.

### Test without touching anyone's lights

These are real lights in real rooms. For most work you don't need bulbs at all: run a
second engine with an empty config on another port.

```powershell
$env:APPDATA = "$PWD\build\testdata"; .venv\Scripts\python -m glowbo --no-browser --port 8139
```

When you do test on bulbs, keep it gentle. Don't strobe or flash anything at people who
didn't ask for it.

## Adding a mood

Moods live in `glowbo/moods.py`. Each one is a `Mood(...)` in `MOOD_LIST`, and a pure
function of time, so the UI's previews are sampled from exactly the code the bulbs run.
Pick:

- a palette of hex colours;
- a **motion**:
  - `flow`: loops through the palette;
  - `wander`: drifts on smooth noise;
  - `swap`: two colours trading places between the bulbs;
  - `steps`: holds each colour, then glides to the next;
  - `hop`: like `steps`, in random order;
  - `split`: each bulb keeps its own colour;
  - `hue`: an even rainbow;
- a **pulse**: `steady`, `breathe`, `drift`, `flicker` or `pattern` (a breathing guide);
- optionally a `Sparkle`: random events such as stars, fireflies or lightning.

That's the theme. The score comes free: each category has a style (ambient, fire, neon,
prism, chill) that arranges the theme into movements (canon, unison, bloom, call and
response…), with rubato and accents. Set `style=` to borrow another category's, or
`style="none"` for a mood that should hold still (reading light, sleep). For a flagship,
write the score yourself as a tuple of `Mv(...)` movements: each can change the voicing,
energy (or a crescendo), tempo, palette focus, sparkle density and accents, or play a
custom `fn(t, i, n)`. Aurora and the Christmas pair are worked examples.

Keep it calm, and keep to the mood's own colours (the vibe rule in `moods.py`).
Shades of one colour blend into each other. Between far-off colours, a light fades
softly down and comes back up in the new colour, so it never passes through a hue the
mood doesn't own (red and green never through yellow). If a mood should flow through
in-between colours, give them to it: in the palette, `via=` or `colours=`. Christmas
Lights is the worked example of a light moving between shades of its own colour.

Every mood can also react to music (`sync/mood.py`): the runner picks movements by the
song's loudness (`Mv` energies matter here) and layers band pulses, beat swells and
hi-hat glints over the frame. `tools/check_music_moods.py` plays a synthetic song into
it, with no sound card and no bulbs.

Then run the offline check, which needs no bulbs:

```powershell
.venv\Scripts\python tools\check_moods.py
```

It plays every score on 1–4 bulbs and fails on bad values, sparkles that overlap,
moods that flash without being tagged `flashes` or `glitchy`, moods that show colours
they don't own, and scores more jarring than their own theme (it measures the pace of
change of what you'd actually see). Shuffle and Surprise
me skip moods tagged `flashes` or `guide`.

## Adding a kind of light

Got a light Glowbo doesn't speak yet? A backend is usually 100–200 lines. Subclass
`NetLight` in `glowbo/devices/` (`wled.py` is the smallest example) and implement:

- `probe()`: read the state from the device; raise if it's unreachable.
- `send(cmd)`: one merged command. `on`, `bri` (1–254), `xy`/`rgb`, `ct` (mireds),
  `effect`, `transition` (100 ms units). Send only what's present.
- `from_host()`: for manual add. Optionally `from_mdns()` (set `mdns_type`) or
  `discover()`, plus `setup()` if pairing needs a token or a button press.
- `caps()`: colour or not, white range, effect names.
- `max_rate`: how many updates per second the device can take. The base queue does the
  rest, dropping stale frames instead of lagging.
- `pixels` and `set_pixels()`: only for a light whose LEDs can each take a colour (a ring
  or a strip). Screen sync's "edges" zone then gives every LED its own stretch of the
  screen's edge. `lgmonitor.py` is the example.

Register it in `NET_KINDS` in `glowbo/devices/__init__.py`, give it a fake in
`tools/fake_lights.py`, and add a case to `tools/test_backends.py`:

```powershell
.venv\Scripts\python tools\test_backends.py   # every backend against its fake, payloads checked
```

Then moods, sync, cues, scenes and schedules all work on it for free.

**Don't have the hardware?** Write the fake from the vendor's API docs and test against
that. **Have the hardware but not the time?** Open an issue with your model, or send one
over and it'll get a backend.

## Adding a cue

Cues live in `glowbo/cues.py`. Each is a function `(t, i, n, params) -> (rgb, level, sharp)`
plus a duration. Keep them short (1–8 s), bright, and honest about flashing: tag strobe-y
ones `flashes`.

## How it works

```
glowbo/
  devices/        the light layer: base.py (shared state + latest-wins queue) and one module
                  per network backend (wled, nanoleaf, lifx, govee, elgato, huebridge, hass, openrgb),
                  plus lgmonitor (LG monitor lighting over USB) on winhid (Windows HID with ctypes)
  light.py        Hue Bluetooth: connection, notifications, the TLV packet
  protocol.py     Hue GATT UUIDs, the TLV state packet, colour maths (sRGB <-> CIE xy, gamut C)
  manager.py      all lights, config, discovery and pairing, sync coordination
  capture.py      DXGI Desktop Duplication + GPU mip downscale (plain ctypes COM), GDI fallback
  moods.py        the moods and their scores: pure functions of time
  cues.py         stream cues and their runner
  sync/           screen, music and mood runners
  schedule.py     time rules
  access.py       who may use Glowbo, and where it listens (this PC, Other devices)
  server.py       aiohttp: web UI, websocket, HTTP API
  web/            the UI (no build step)
tray/             Rust tray app (tao + wry + tray-icon): icon, menu, WebView2 window, engine supervisor
tools/            simulators and tests (none of them touch real lights)
```

Every feature talks to one interface (`devices/base.py`), so moods, sync, cues and
schedules work the same on every kind of light. Each light declares what it can do
(colour, white range, effects), and the UI only shows what applies.

Hue Bluetooth bulbs expose a light service (`932c32bd-0000-47a2-835a-a8d455b859dd`) that
needs a bonded, encrypted link:

| characteristic | meaning |
|---|---|
| `…0002` | power, 1 byte |
| `…0003` | brightness, 1 byte (1-254) |
| `…0004` | colour temperature, u16 LE mireds (153-500); `FFFF` in colour mode |
| `…0005` | xy, 2× u16 LE scaled to `FFFF`; all `FF` in white mode |
| `…0007` | TLV state: `01` on, `02` brightness, `03` colour temp, `04` xy, `05` transition (100 ms units), `06` effect, `08` effect speed. Readable, writable, notifies. |

Every bulb has one writer task, and each new command replaces anything not yet sent, so
the radio never builds a backlog. A write takes about 15 ms, which gives 15–40 updates
per second per bulb.

**OpenRGB** (PC RGB) has a backend too, but it needs `openrgb-python`, which is GPLv3, so
it isn't bundled with releases. Install it into the venv to use it from source.

**LG UltraGear monitor lighting** is a USB light: 48 LEDs behind a vendor HID interface.
The packet format is at the top of `glowbo/devices/lgmonitor.py`. The ring has no fades or
dimming curve of its own, so the backend plays every transition itself at 50 frames a
second. Its fake in `tools/fake_lights.py` replaces the USB layer.

The module docstrings and [CLAUDE.md](CLAUDE.md) collect the hard-won Bluetooth, WinRT
and WebView2 gotchas (handy for humans and AI assistants alike).

## Tests

None of these need lights, and CI runs them all:

```powershell
.venv\Scripts\python tools\check_moods.py          # every mood's score, pace vs its theme
.venv\Scripts\python tools\check_music_moods.py    # moods reacting to a synthetic song
.venv\Scripts\python tools\test_backends.py        # every backend against its simulator
.venv\Scripts\python tools\test_hue_reconnect.py   # Hue Bluetooth recovers from drops
.venv\Scripts\python tools\test_config_safety.py   # the config is never lost at startup
.venv\Scripts\python tools\test_access.py          # who can use Glowbo
```

## Releases

Push a `v*` tag. The workflow in `.github/workflows/release.yml` runs
`packaging/build_release.ps1` on Windows. It:

- installs exact, hash-checked versions from `packaging/requirements-release.txt`;
- runs the mood checks;
- builds the engine with PyInstaller, and the tray with `cargo --locked`;
- writes THIRD-PARTY-NOTICES.txt;
- attaches `Glowbo-<version>-windows-x64.zip` and its `.sha256` to a GitHub release.

After changing `requirements.txt`, regenerate the lock file with the command at its top.
