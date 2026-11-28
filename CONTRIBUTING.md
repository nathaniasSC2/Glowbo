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

Then run the offline check, which needs no bulbs:

```powershell
.venv\Scripts\python tools\check_moods.py
```

It simulates every mood on 1–4 bulbs and fails on bad values, sparkles that overlap,
and moods that flash without being tagged `flashes` or `glitchy`. Shuffle and Surprise
me skip moods tagged `flashes` or `guide`.

## Layout and gotchas

See the module docstrings and [CLAUDE.md](CLAUDE.md), which collects the hard-won
Bluetooth, WinRT and WebView2 gotchas (handy for humans and AI assistants alike).

## Releases

Push a `v*` tag. The workflow in `.github/workflows/release.yml` runs
`packaging/build_release.ps1` on Windows: it runs the mood check, builds the engine
with PyInstaller and the tray with cargo, and attaches `Glowbo-<version>-windows-x64.zip`
to a GitHub release.
