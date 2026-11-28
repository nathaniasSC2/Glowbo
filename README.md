# Glowbo

**Make your Philips Hue Bluetooth bulbs come alive. No bridge required.**

Glowbo is a Windows app that talks to Hue *Bluetooth* bulbs directly from your PC.
It does what the official app can't do without a Hue Bridge: your room follows your
games and movies, reacts to your music, or drifts through 50 hand-made ambient moods
(Aurora, Neon Sunset, Campfire, Fireflies, Synthwave…). It lives in your tray, and your
phone can use it too.

![Glowbo](docs/screenshot.png)

## Features

- **Screen sync.** The room follows your monitor, with each bulb taking a zone of the
  screen. Capture runs on the GPU (DXGI Desktop Duplication plus a GPU mip downscale):
  about 1 ms per frame at 4K, so it doesn't cost game FPS.
- **Music sync.** Reacts to whatever your PC is playing, with no microphone (WASAPI
  loopback). Beat detection plus bass, mid and treble, three styles and six palettes.
- **50 moods.** Slow, smooth ambient scenes in eight families: Sky, Water, Fire, Nature,
  Neon, Chill, Color and Seasonal. Colors blend in OKLab, motion comes from smooth noise,
  and every update glides into the next. Includes Surprise me, a shuffle that crossfades
  to a new mood every few minutes, a sleep timer that eases you down to dark, and
  breathing guides (4·7·8 and box breathing).
- **Full control.** Color wheel, whites from 2000 to 6500 K, brightness, the bulbs'
  built-in effects, scenes, and renaming (saved on the bulb).
- **Schedules.** For example "everything off at midnight if I forgot" and "back on at
  6 AM, fading in, exactly as it was".
- **Tray app.** The icon glows the color of your lights. Right-click for quick actions,
  click for the full app in its own window.
- **Phone.** Publish it to your tailnet with Tailscale and add it to your home screen.
- **HTTP API.** For Stream Deck buttons, scripts and home automation.
- Any number of bulbs, each on its own Bluetooth connection.

## Install

1. Download `Glowbo-<version>-windows-x64.zip` from
   [Releases](../../releases), unzip it anywhere, and run **Glowbo.exe**.
   (Windows SmartScreen may warn the first time, because the build isn't code-signed
   yet. Choose *More info → Run anyway*.)
2. **Pair your bulbs** (once per bulb):
   - On your phone, open the Hue app and go to **Settings → Voice assistants → Amazon
     Alexa (or Google Home) → Make discoverable**.
   - Close the Hue app.
   - In Glowbo, choose **Add light → Scan → Pair**.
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

## HTTP API

`POST /api/command` takes JSON; `GET /api/state` returns everything.

```powershell
curl.exe -X POST http://127.0.0.1:8137/api/command -H "Content-Type: application/json" -d '{\"type\":\"mood\",\"id\":\"aurora\"}'
```

| command | fields |
|---|---|
| `set` | `ids` (`"all"` or bulb addresses), `on`, `bri` 1-254, `rgb` `[r,g,b]`, `xy`, `kelvin`, `effect`, `effect_speed`, `transition_ms` |
| `sync` | `mode`: `screen` / `music` / `mood` / `off`, `restore` |
| `mood` | `id` or `surprise: true`, `opts` (`speed`, `brightness`, `shuffle_min`, `sleep_min`). `GET /api/moods` lists them |
| `screen` | `opts` (`monitor`, `fps`, `intensity`, `saturation`, `smoothing`, `min_bri`), `zones` |
| `music` | `opts` (`style`, `palette`, `sensitivity`, `min_bri`, `max_bri`, `speed`), `bands` |
| `rule_save` / `rule_delete` / `rule_run` | schedules |
| `release`, `connect`, `reconnect`, `scan`, `pair`, `forget`, `rename`, `settings`, `quit` | see `glowbo/server.py` |

## How it works

```
glowbo/
  protocol.py     GATT UUIDs, the TLV state packet, colour maths (sRGB <-> CIE xy, gamut C)
  light.py        one bulb: connection, notifications, a latest-wins write queue
  manager.py      all bulbs, config, sync coordination, idle release, pairing
  capture.py      DXGI Desktop Duplication + GPU mip downscale (plain ctypes COM), GDI fallback
  moods.py        the 50 moods: pure functions of time
  sync/           screen, music and mood runners
  schedule.py     time rules
  server.py       aiohttp: web UI, websocket, HTTP API
  web/            the UI (no build step)
tray/             Rust tray app (tao + wry + tray-icon): icon, menu, WebView2 window, engine supervisor
```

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
