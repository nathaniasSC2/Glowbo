"""Music sync: the room reacts to whatever the PC is playing.

Audio comes from WASAPI loopback of the default output device (no microphone), in
~21 ms blocks. Each block gets an FFT, auto-gained bass/mid/treble levels, and a
bass-flux beat detector. The event loop turns that into colours per light.
"""

from __future__ import annotations

import asyncio
import ctypes
import logging
import sys
import threading
import time
import warnings
from collections import deque
from typing import TYPE_CHECKING

import numpy as np

from .. import protocol as P

if TYPE_CHECKING:
    from ..manager import Manager

log = logging.getLogger("glowbo.music")

SR = 48000
HOP = 1024  # samples per analysis step (~21 ms)
WIN = 2048  # FFT window (~43 ms, 23 Hz bins: enough to separate kick from bass line)
BANDS = {"bass": (30, 150), "mid": (150, 2000), "treble": (2000, 10000)}
AUTO_BANDS = {1: ["bass"], 2: ["bass", "treble"], 3: ["bass", "mid", "treble"]}

PALETTES = {
    "neon": [(255, 0, 200), (0, 220, 255), (140, 0, 255), (0, 90, 255)],
    "fire": [(255, 30, 0), (255, 110, 0), (255, 0, 50), (255, 170, 30)],
    "ocean": [(0, 80, 255), (0, 220, 200), (0, 150, 255), (90, 0, 255)],
    "rainbow": [(255, 0, 0), (255, 150, 0), (40, 255, 40), (0, 170, 255), (170, 0, 255)],
    "vapor": [(255, 80, 200), (120, 80, 255), (0, 230, 230), (255, 120, 120)],
    "glowbo": [(150, 50, 255), (0, 200, 255)],
}
STYLES = ("beat", "pulse", "spectrum")

DEFAULT_OPTS = {
    "style": "beat",
    "palette": "neon",
    "sensitivity": 1.0,  # beat sensitivity; higher = more beats
    "min_bri": 6,
    "max_bri": 254,
    "speed": 1.0,  # colour drift speed for pulse
}
LIMITS = {"sensitivity": (0.3, 3.0), "min_bri": (1, 200), "max_bri": (20, 254), "speed": (0.1, 4.0)}


class Analyzer:
    def __init__(self) -> None:
        self.buf = np.zeros(WIN, np.float32)
        self.window = np.hanning(WIN).astype(np.float32)
        freqs = np.fft.rfftfreq(WIN, 1 / SR)
        self.masks = {k: (freqs >= lo) & (freqs < hi) for k, (lo, hi) in BANDS.items()}
        self.peak = dict.fromkeys(BANDS, 1e-3)
        self.history: deque[float] = deque(maxlen=43)  # ~1 s of bass energy
        self.last_beat = 0.0

    def feed(self, mono: np.ndarray, sensitivity: float) -> dict:
        n = len(mono)
        if n >= WIN:
            self.buf[:] = mono[-WIN:]
        else:
            self.buf = np.roll(self.buf, -n)
            self.buf[-n:] = mono
        spec = np.abs(np.fft.rfft(self.buf * self.window))
        rms = float(np.sqrt(np.mean(mono * mono))) if n else 0.0
        levels, energy = {}, {}
        for k, m in self.masks.items():
            e = float(np.sqrt(np.mean(spec[m] ** 2)))
            energy[k] = e
            self.peak[k] = max(e, self.peak[k] * 0.997, 1e-4)  # auto-gain, ~7 s memory
            levels[k] = min(1.0, (e / self.peak[k]) ** 1.5) if rms > 1e-4 else 0.0
        bass = energy["bass"]
        avg = float(np.mean(self.history)) if self.history else bass
        self.history.append(bass)
        now = time.monotonic()
        threshold = 1.0 + 0.45 / max(sensitivity, 0.1)
        beat = rms > 1e-3 and levels["bass"] > 0.35 and bass > avg * threshold and now - self.last_beat > 0.2
        if beat:
            self.last_beat = now
        return {"levels": levels, "beat": beat, "rms": rms}


class AudioListener(threading.Thread):
    """Loopback capture plus analysis on its own thread. `sink` (music sync, or a mood
    that reacts to music) provides sensitivity(), a `device` attribute, and the
    _on_audio(features) / _on_error(message) callbacks, which run on the event loop."""

    def __init__(self, sync, loop: asyncio.AbstractEventLoop):
        super().__init__(daemon=True, name="audio-listener")
        self.sync = sync
        self.loop = loop
        self.stop_evt = threading.Event()

    def run(self) -> None:
        warnings.filterwarnings("ignore", module="soundcard")
        try:
            # WASAPI needs COM on this thread. soundcard initialises it itself on first
            # import (and errors if it's already initialised), so only do it by hand when
            # the module is already loaded from an earlier run.
            if "soundcard" in sys.modules:
                ctypes.windll.ole32.CoInitializeEx(None, 0)
            import soundcard as sc

            spk = sc.default_speaker()
            self.sync.device = spk.name
            mic = sc.get_microphone(id=str(spk.name), include_loopback=True)
            analyzer = Analyzer()
            with mic.recorder(samplerate=SR, channels=2, blocksize=HOP // 2) as rec:
                while not self.stop_evt.is_set():
                    data = rec.record(numframes=HOP)
                    mono = (data.mean(axis=1) if data.ndim == 2 else data).astype(np.float32)
                    feat = analyzer.feed(mono, self.sync.sensitivity())
                    self.loop.call_soon_threadsafe(self.sync._on_audio, feat)
        except Exception as e:  # noqa: BLE001
            log.exception("audio listener died")
            self.loop.call_soon_threadsafe(self.sync._on_error, f"{type(e).__name__}: {e}")


def _mix(a, b, f: float):
    return tuple(a[i] + (b[i] - a[i]) * f for i in range(3))


def palette_at(pal: list, phase: float):
    p = (phase % 1.0) * len(pal)
    i = int(p)
    return _mix(pal[i % len(pal)], pal[(i + 1) % len(pal)], p - i)


class MusicSync:
    name = "music"

    def __init__(self, mgr: Manager):
        self.mgr = mgr
        self.opts = dict(DEFAULT_OPTS)
        self.bands: dict[str, str] = {}
        self.running = False
        self.error: str | None = None
        self.device: str | None = None
        self.levels = dict.fromkeys(BANDS, 0.0)
        self.beats = 0
        self._thread: AudioListener | None = None
        self._env: dict[str, float] = {}
        self._sent: dict[str, tuple] = {}
        self._idx = 0
        self._phase = 0.0
        self._last_t = time.monotonic()
        self._xy_cache: dict[tuple, tuple] = {}

    # ------------------------------------------------------------ config

    def load(self, data: dict) -> None:
        self.configure(data.get("opts"), data.get("bands"), save=False)

    def dump(self) -> dict:
        return {"opts": self.opts, "bands": self.bands}

    def configure(self, opts: dict | None = None, bands: dict | None = None, save: bool = True) -> None:
        for k, v in (opts or {}).items():
            if k == "style" and v in STYLES:
                self.opts["style"] = v
            elif k == "palette" and v in PALETTES:
                self.opts["palette"] = v
            elif k in LIMITS:
                lo, hi = LIMITS[k]
                cast = type(DEFAULT_OPTS[k])
                self.opts[k] = cast(min(hi, max(lo, cast(v))))
        for addr, b in (bands or {}).items():
            if b in BANDS:
                self.bands[addr] = b
        if save and (opts or bands):
            self.mgr.save()
        self.mgr.changed()

    def sensitivity(self) -> float:
        return self.opts["sensitivity"]

    def band_map(self) -> dict[str, str]:
        addrs = list(self.mgr.lights)
        auto = AUTO_BANDS.get(len(addrs), AUTO_BANDS[3])
        return {a: self.bands.get(a, auto[i % len(auto)]) for i, a in enumerate(addrs)}

    def snapshot(self) -> dict:
        return {
            "running": self.running,
            "opts": self.opts,
            "bands": self.band_map(),
            "styles": list(STYLES),
            "palettes": {k: [list(c) for c in v] for k, v in PALETTES.items()},
            "levels": {k: round(v, 3) for k, v in self.levels.items()},
            "beats": self.beats,
            "device": self.device,
            "error": self.error,
        }

    # ------------------------------------------------------------ run

    def start(self) -> None:
        if self.running:
            return
        self.error = None
        self._env.clear()
        self._sent.clear()
        self.running = True
        self._last_t = time.monotonic()
        self._thread = AudioListener(self, asyncio.get_running_loop())
        self._thread.start()
        log.info("music sync started %s", self.opts)
        self.mgr.changed()

    async def stop(self) -> None:
        if not self.running:
            return
        self.running = False
        t, self._thread = self._thread, None
        if t:
            t.stop_evt.set()
            await asyncio.to_thread(t.join, 2.0)
        self.levels = dict.fromkeys(BANDS, 0.0)
        log.info("music sync stopped")
        self.mgr.changed()

    def _on_error(self, msg: str) -> None:
        self.error = msg
        self.running = False
        self._thread = None
        self.mgr.changed()

    def _xy(self, rgb) -> tuple[float, float]:
        key = tuple(int(c) for c in rgb)
        xy = self._xy_cache.get(key)
        if xy is None:
            xy = self._xy_cache[key] = P.rgb_to_xy(*key)
        return xy

    def _on_audio(self, feat: dict) -> None:
        if not self.running or self.mgr.overlay:  # a cue has the room
            return
        now = time.monotonic()
        dt, self._last_t = now - self._last_t, now
        levels, beat = feat["levels"], feat["beat"]
        self.levels = levels
        o = self.opts
        pal = PALETTES[o["palette"]]
        lo, hi = o["min_bri"], max(o["max_bri"], o["min_bri"])
        if beat:
            self._idx += 1
            self.beats += 1
        self._phase += dt * 0.06 * o["speed"]
        bands = self.band_map()
        n = max(1, len(bands))
        for i, (addr, band) in enumerate(bands.items()):
            light = self.mgr.lights.get(addr)
            if light is None:
                continue
            lv = levels[band]
            env = self._env.get(addr, 0.0)
            trans = 1
            if o["style"] == "beat":
                env = 1.0 if beat else env * 0.86  # flash, then ~100 ms half-life
                level = max(env, 0.1 + 0.4 * lv)  # keep a glow between beats
                rgb = pal[(self._idx + i) % len(pal)]
                if beat:
                    trans = 0
            elif o["style"] == "pulse":
                env = lv if lv > env else env * 0.9  # fast attack, slower release
                level = env
                rgb = palette_at(pal, self._phase + i / n / 2)
            else:  # spectrum
                env = lv if lv > env else env * 0.88
                level = env
                rgb = pal[i % len(pal)]
            self._env[addr] = env
            bri = lo + (hi - lo) * min(1.0, level)
            xy = self._xy(rgb)
            last = self._sent.get(addr)
            if last and not beat and last[0] == xy and abs(last[1] - bri) < 2:
                continue
            self._sent[addr] = (xy, bri)
            light.set(xy=xy, rgb=rgb, bri=bri, transition=trans)
        self.mgr.changed()
