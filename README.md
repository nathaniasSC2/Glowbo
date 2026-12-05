# Glowbo

**Make your lights come alive.**

Glowbo is a free Windows app for the lights in your room. Your lights can follow your
games and movies, move with your music, play slow ambient light shows, and flash for
stream alerts.

It works with Philips Hue Bluetooth bulbs, with no Hue Bridge needed. It also works with
WLED, Nanoleaf, LIFX, Govee, Elgato, Hue Bridge and Home Assistant lights, and with the
lighting on the back of LG UltraGear monitors, all at once.

![Glowbo](docs/screenshot.png)

## What it does

- **Screen sync.** Your lights match what's on your screen, with each light following
  its own part of the screen. It costs almost nothing in games.
  - The lighting ring on an LG UltraGear monitor goes further: each of its 48 LEDs
    follows the edge of the screen nearest to it, so the picture spills onto the wall.
- **Music sync.** Your lights move with whatever your PC is playing. No microphone is
  needed.
- **Moods.** These are 55 slow light shows, such as Aurora, Campfire, Thunderstorm and
  Christmas Lights.
  - Each mood unfolds over a few minutes in its own colours, and changes gently, never
    jarring.
  - Any mood can also react to your music.
- **Stream alerts.** Subs, raids, wins and more light up your room on camera. Streamer.bot,
  Stream Deck, OBS or your own scripts trigger them with a simple link.
- **Schedules.** For example, everything turns off at midnight and comes back at 6 AM.
- **Phone and other devices.** You can use Glowbo from your phone or another computer.
- **Tray icon.** It glows the colour of your lights.

## Supported lights

| Lights | Setup in Glowbo | Tested on real lights |
|---|---|---|
| Philips Hue Bluetooth bulbs | Make them discoverable in the Hue app (see below) | ✅ |
| LG UltraGear monitor lighting (the Sphere Lighting ring on the back) | Plug in the monitor's USB cable | ✅ |
| WLED | Nothing | Not yet |
| Nanoleaf | Hold the power button | Not yet |
| LIFX | Nothing | Not yet |
| Govee (models with LAN control) | Turn on LAN Control in the Govee app | Not yet |
| Elgato Key Light, Ring Light, Light Strip | Nothing | Not yet |
| Philips Hue Bridge | Press the link button | Not yet |
| Home Assistant (any light it controls) | Paste a long-lived access token | Not yet |

"Not yet" means Glowbo follows the maker's documented protocol and passes tests against
a simulator, but no one has tried it on that light yet. If you have one, please report
whether it works, good or bad. If your light isn't listed, open an issue.

## Install

1. Download the latest zip from [Releases](../../releases), unzip it anywhere, and run
   **Glowbo.exe**. Windows SmartScreen may warn you the first time, because the app isn't
   code-signed yet. If it does, choose **More info → Run anyway**.
2. Choose **Add light → Scan**. Glowbo finds your lights and shows the setup step for
   each one.
   - **Hue Bluetooth bulbs:** first, in the Hue app on your phone, go to
     **Settings → Voice assistants → Amazon Alexa → Make discoverable**. Then close the
     Hue app and pair the bulbs in Glowbo.
   - **LG UltraGear monitor lighting:** connect the monitor's USB cable to the PC (the
     square upstream port on the monitor). LG's own software isn't needed.
3. Optional: turn on **Settings → Start with Windows**, so your schedules keep running.

You need Windows 10 or 11, and Bluetooth if you use Hue Bluetooth bulbs.

### Run from source

You need Python 3.12 or newer. Building the tray app also needs Rust.

```powershell
git clone https://github.com/nathaniasSC2/Glowbo.git
cd Glowbo
.\Glowbo.cmd       # sets everything up and opens Glowbo
tray\build.cmd     # optional: builds the tray app
```

## Use it from your phone or another computer

1. On the PC, turn on **Settings → Other devices**. Glowbo shows a link and an access
   code.
2. Open the link on any device on your home network or your
   [Tailscale](https://tailscale.com) network.
3. Enter the code. Each device only needs it once.
   - **Windows firewall:** Windows may ask whether to let Glowbo through its firewall. If
     it does, allow it on private networks.
   - **Add to Home Screen:** on your phone, this makes Glowbo work like an app.

**Using Tailscale?** You can also run `tailscale serve --bg 8137` on the PC. Your own
devices can then open Glowbo at `https://<pc-name>.<tailnet>.ts.net` without a code.

## Stream alerts

Any app that can open a link can trigger an alert:

```text
http://127.0.0.1:8137/api/cue/sub
http://127.0.0.1:8137/api/cue/custom?color=ff00ff&times=4
```

| Group | Alerts |
|---|---|
| Stream events | `sub`, `follow`, `dono`, `bits`, `raid`, `hype` |
| Game results | `win`, `loss`, `nuke`, `gg` |
| Utility | `countdown`, `alarm`, `flash`, `ping`, `spotlight`, `custom` |

The **Stream cues** card in Glowbo lists every alert, lets you test each one, and copies
its link.

- **How an alert plays:** it pauses whatever is playing, runs bright enough to show on
  camera, then gives the room back.
- **Many at once:** alerts that arrive together merge into one longer moment. A big gift
  bomb plays as one celebration, not minutes of flashing.
- **From another computer:** add `?key=<access code>` to the link.

For scripts, there is also a JSON API: `POST /api/command` and `GET /api/state`. The
commands are listed at the top of [`glowbo/server.py`](glowbo/server.py).

## Privacy and security

- **Runs on your PC.** Glowbo has no account, no cloud and no tracking.
- **Your PC only, by default.** Glowbo only answers your own PC. Other devices can use it
  only if you turn on **Other devices**, and then only from your home network or tailnet,
  with the access code.
- **Websites can't use it.** Websites you visit can't control Glowbo through your
  browser.

To report a security problem, see [SECURITY.md](SECURITY.md).

## Why "Glowbo"?

It's named after the little glowing creatures in Banjo-Tooie. Glowbo is an unofficial fan
homage and has no connection to Rare or Microsoft.

## Credits and legal

- The Hue Bluetooth details match what [HueBLE](https://github.com/flip-dots/HueBLE)
  documented.
- Glowbo has no connection to Signify or Philips, and they don't endorse it. "Philips
  Hue" is a trademark of Signify Holding.
- Glowbo is MIT licensed; see [LICENSE](LICENSE). Release downloads include
  THIRD-PARTY-NOTICES.txt for the open-source parts they bundle.

Contributions are welcome, especially new moods. See [CONTRIBUTING.md](CONTRIBUTING.md).
