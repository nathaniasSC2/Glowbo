# Glowbo

**Make your lights come alive.** Philips Hue Bluetooth bulbs with no bridge needed, plus
WLED, Nanoleaf, LIFX, Govee, Elgato, Hue Bridge, Home Assistant and OpenRGB.

Glowbo is a Windows app for the lights in your room:
- Your room follows your games and movies.
- It reacts to your music.
- It plays 55 ambient light shows, each arranged like a piece of music (Aurora,
  Christmas Lights, Campfire, Thunderstorm, Synthwave…).
- It fires camera-bright cues when someone subs or a nuke drops.

Every feature works across every kind of light you own, all at once. It lives in your
tray, and your phone can use it too.

![Glowbo](docs/screenshot.png)

## Features

- **Screen sync.** The room follows your monitor, with each bulb taking a zone of the
  screen. Capture runs on the GPU (DXGI Desktop Duplication plus a GPU mip downscale):
  about 1 ms per frame at 4K, so it doesn't cost game FPS.
- **Music sync.** Reacts to whatever your PC is playing, with no microphone (WASAPI
  loopback). Beat detection plus bass, mid and treble, three styles and six palettes.
- **55 moods, each a light show in movements.** Eight families: Sky, Water, Fire,
  Nature, Neon, Chill, Color and Seasonal. Every mood is a 4–7 minute score that varies
  its theme the way an arrangement varies a melody:
  - the lights play in unison, in canon (colour travelling across the room), as call and
    response, or as a slow chase;
  - each movement has its own energy, sometimes a crescendo;
  - rubato slows the light down on the shade between two colours and lets it bloom;
  - swells and comets accent the phrase.
  Nothing is jarring: colours far apart on the wheel shade round it (pink to cyan
  through violet) instead of through grey, and an offline check holds every score to
  its theme's pace.
- **React to music, in any mood.** Subtle, Groove or Party turns a mood into a themed
  music session. The song conducts the score: its quiet passages drift into the calm
  movements and choruses bloom into the big ones, landing the change on a beat. Each
  light breathes with its band, beats swell the room towards the mood's accent
  colour, and hi-hats leave a glint. It stays the mood's colours and choreography, and
  after a few seconds of silence the mood plays on by itself. Includes Surprise me, a crossfading shuffle, a sleep timer, and
  breathing guides (4·7·8 and box breathing).
- **Stream cues.** Camera-bright light moments that any app can trigger with a URL:
  - the cues: sub, follow, donation, bits, raid, hype train, victory, defeat, a
    StarCraft-style *nuclear launch*, GG, countdown, spotlight, and more;
  - they play over whatever's running, then hand the room back;
  - a sub bomb merges instead of strobing for minutes.
  
  Works with Streamer.bot, Stream Deck, OBS, or your own game integration.
- **Full control.** Color wheel, white temperature (each light's own range), brightness,
  each device's own effects (WLED's 100+, Nanoleaf scenes, Hue's candle and fireplace…),
  scenes, and renaming.
- **Schedules.** For example "everything off at midnight if I forgot" and "back on at
  6 AM, fading in, exactly as it was".
- **Tray app.** The icon glows the color of your lights. Right-click for quick actions,
  click for the full app in its own window.
- **Phone.** Publish it to your tailnet with Tailscale and add it to your home screen.
- **HTTP API.** For Stream Deck buttons, scripts and home automation.
- **Any number of lights, any mix of kinds.** They're found on your network and paired
  with the right steps for each.

## Supported lights

| Lights | How | Pairing | Status |
|---|---|---|---|
| **Philips Hue Bluetooth** bulbs | Bluetooth LE, direct | Hue app → "Make discoverable" | ✅ daily use |
| **WLED** strips (ESP8266/ESP32) | JSON API | none | 🧪 simulator-tested |
| **Nanoleaf** Shapes / Canvas / Elements / Lines / Light Panels | OpenAPI + External Control (UDP) | hold the power button | 🧪 simulator-tested |
| **LIFX** bulbs and strips | LAN protocol (UDP) | none | 🧪 simulator-tested |
| **Govee** (LAN-capable models) | LAN API (UDP) | turn on LAN Control in the Govee app | 🧪 simulator-tested |
| **Elgato** Key Light / Ring Light / Light Strip | HTTP | none | 🧪 simulator-tested |
| **Philips Hue Bridge** lights | CLIP v2 | press the link button | 🧪 simulator-tested |
| **Home Assistant**: any `light.*` (Zigbee, Z-Wave, Matter, Tuya, IKEA…) | REST + token | long-lived access token | 🧪 simulator-tested |
| **OpenRGB**: PC RGB (RAM, GPU, motherboard, keyboards, strips, some monitors) | OpenRGB SDK | start the SDK server | 🧪 built to spec |

🧪 means built to the device's published protocol and tested against
[`tools/fake_lights.py`](tools/fake_lights.py), but not yet on the real thing. If you own
one, a report (working or not) is the most useful thing you can send. Got a light that
isn't here? Open an issue, or send one over and it'll get a backend. 😄

## Install

1. Download `Glowbo-<version>-windows-x64.zip` from
   [Releases](../../releases), unzip it anywhere, and run **Glowbo.exe**.
   (Windows SmartScreen may warn the first time, because the build isn't code-signed
   yet. Choose *More info → Run anyway*.)
2. **Add your lights:** choose **Add light → Scan**. Glowbo finds lights on your network
   and tells you each one's pairing step. You can also add one by its IP address.
   - For Hue Bluetooth bulbs, first open the Hue app on your phone and go to
     **Settings → Voice assistants → Amazon Alexa (or Google Home) → Make discoverable**.
   - Close the Hue app, then pair them in Glowbo.
3. Optional: **Settings → Start with Windows**, so schedules keep running.

Needs Windows 10 or 11 with Bluetooth LE, and Hue *Bluetooth* bulbs (any recent Hue
bulb with the Bluetooth logo).

### From source

Needs Python 3.12+ (and Rust if you want the tray app).

```powershell
git clone https://github.com/nathaniasSC2/Glowbo.git
cd Glowbo
.\Glowbo.cmd          # creates .venv, installs requirements, starts the engine and opens the UI
tray\build.cmd        # optional: builds the tray app (Glowbo.exe); Glowbo.cmd then starts it
```

Config and logs live in `%APPDATA%\Glowbo\`.

## Phone access over Tailscale

Glowbo only listens on 127.0.0.1. To reach it from your phone, publish it to your own
tailnet with HTTPS (this is `tailscale serve`, not Funnel, so only your own devices can
reach it):

```powershell
tailscale serve --bg 8137
```

Then open `https://<pc-name>.<tailnet>.ts.net/` on the phone and choose **Add to Home
Screen**. To undo: `tailscale serve --https=443 off`.

## Stream cues

```text
GET  http://127.0.0.1:8137/api/cue/sub                  # Streamer.bot "Fetch URL", Stream Deck "Website"
GET  http://127.0.0.1:8137/api/cue/custom?color=ff00ff&times=4&intensity=0.8&lights=all
POST http://127.0.0.1:8137/api/cue   {"cue": "nuke"}    # scripts and game integrations
GET  http://127.0.0.1:8137/api/cues                     # the list
```

The cues:
- `sub`, `follow`, `dono`, `bits`, `raid`, `hype`
- `win`, `loss`, `nuke`, `gg`
- `countdown`, `alarm`, `flash`, `ping`, `spotlight` (`?seconds=`), `custom` (`?color=&times=`)

Friendly aliases work too: `subscribe`, `donation`, `cheer`, `victory`.

Each cue pauses whatever sync or mood is playing, runs at full brightness so it reads on
camera, then gives the room back. Cues already queued merge, so a 50-sub gift bomb is one
longer celebration rather than four minutes of strobing.

If the API is reachable by anyone but you, set an **API key** in Settings. Requests then
need `?key=…` or an `X-Glowbo-Key` header.

## HTTP API

`POST /api/command` takes JSON; `GET /api/state` returns everything.

```powershell
curl.exe -X POST http://127.0.0.1:8137/api/command -H "Content-Type: application/json" -d '{\"type\":\"mood\",\"id\":\"aurora\"}'
```

| command | fields |
|---|---|
| `set` | `ids` (`"all"` or bulb addresses), `on`, `bri` 1-254, `rgb` `[r,g,b]`, `xy`, `kelvin`, `effect`, `effect_speed`, `transition_ms` |
| `sync` | `mode`: `screen` / `music` / `mood` / `off`, `restore` |
| `mood` | `id` or `surprise: true`, `opts` (`speed`, `brightness`, `shuffle_min`, `sleep_min`, `music`: `off` / `subtle` / `groove` / `party`). `GET /api/moods` lists them |
| `screen` | `opts` (`monitor`, `fps`, `intensity`, `saturation`, `smoothing`, `min_bri`), `zones` |
| `music` | `opts` (`style`, `palette`, `sensitivity`, `min_bri`, `max_bri`, `speed`), `bands` |
| `rule_save` / `rule_delete` / `rule_run` | schedules |
| `release`, `connect`, `reconnect`, `scan`, `pair`, `forget`, `rename`, `settings`, `quit` | see `glowbo/server.py` |

## How it works

```
glowbo/
  devices/        the light layer: base.py (shared state + latest-wins queue) and one module
                  per network backend (wled, nanoleaf, lifx, govee, elgato, huebridge, hass, openrgb)
  light.py        Hue Bluetooth: connection, notifications, the TLV packet
  protocol.py     Hue GATT UUIDs, the TLV state packet, colour maths (sRGB <-> CIE xy, gamut C)
  manager.py      all lights, config, discovery and pairing, sync coordination
  capture.py      DXGI Desktop Duplication + GPU mip downscale (plain ctypes COM), GDI fallback
  moods.py        the moods and their scores: pure functions of time
  cues.py         stream cues and their runner
  sync/           screen, music and mood runners
  schedule.py     time rules
  server.py       aiohttp: web UI, websocket, HTTP API
  web/            the UI (no build step)
tray/             Rust tray app (tao + wry + tray-icon): icon, menu, WebView2 window, engine supervisor
tools/            fake_lights.py (simulators), test_backends.py, check_moods.py
```

Every feature talks to one interface (`devices/base.py`), so moods, sync, cues and
schedules work the same on every kind of light. Each light declares what it can do
(colour, white range, effects), and the UI only shows what applies.

The bulbs expose a light service (`932c32bd-0000-47a2-835a-a8d455b859dd`) that needs a
bonded, encrypted Bluetooth link. Within it:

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

## Why "Glowbo"?

It's named after the little glowing creatures in Banjo-Tooie. Glowbo is an unofficial
fan homage and is not affiliated with Rare or Microsoft.

## Credits and legal

- The GATT layout matches what [HueBLE](https://github.com/flip-dots/HueBLE) documented
  for Home Assistant.
- Glowbo is not affiliated with, endorsed by, or sponsored by Signify or Philips.
  "Philips Hue" is a trademark of Signify Holding.
- MIT licensed. See [LICENSE](LICENSE).

Contributions are very welcome, especially new moods. See [CONTRIBUTING.md](CONTRIBUTING.md).
