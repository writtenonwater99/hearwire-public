"""sound_mix.py -- the listener's sound mix while Bella speaks.

Three whole-number percentages, kept in one small JSON file next to the speaker:

    voice_volume      Bella's level (voice only; the switch cue goes with her). 10..100, 100 = as before
    background_level  how loud everything else stays while she speaks, as a share of its normal level
    muffle            how much high frequency the background loses while she speaks (needs bgfx)

This module is the whole contract. speaker.py, bgfx.py and the tray's preview all read it through
the same mapping functions, so a different transport (a hub route, the Mac app) only has to carry
the three numbers and call `save`. It imports nothing but the standard library.

No file means "never customised": `load` returns the legacy mix (`legacy=True`) and every reader
keeps its old behaviour exactly (duck_factor, bgfx_gain_db, bgfx_cutoff_hz).
Once saved, the background level is applied once: by bgfx when its filter is live (the ducker stays
out of the way), by the ducker otherwise. The old setup lowered it twice when both ran.
"""
from dataclasses import dataclass, replace
import json
import math
import os
import sys
import time

FILE = "sound-mix.json"
VOICE_MIN = 10                  # Mute is its own control; a slider must not silence her by accident
OPEN_HZ = 20000.0               # muffle 0: the filter is fully open
CLOSED_HZ = 250.0               # muffle 100
STEP = 5


@dataclass(frozen=True)
class Mix:
    voice_volume: int = 100
    background_level: int = 35
    muffle: int = 80
    legacy: bool = False

    def as_dict(self):
        return {"voice_volume": self.voice_volume, "background_level": self.background_level,
                "muffle": self.muffle}


def percent(value, default, low=0, high=100):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return default
    return int(max(low, min(high, round(value))))


def cutoff_for(muffle):
    """Muffle 0..100 to the closed low-pass corner, on a log scale (equal steps sound equal)."""
    m = percent(muffle, 0) / 100
    return math.exp(math.log(OPEN_HZ) + m * (math.log(CLOSED_HZ) - math.log(OPEN_HZ)))


def muffle_for(cutoff_hz):
    try:
        hz = min(OPEN_HZ, max(CLOSED_HZ, float(cutoff_hz)))
    except (TypeError, ValueError):
        return Mix.muffle
    return percent(100 * math.log(hz / OPEN_HZ) / math.log(CLOSED_HZ / OPEN_HZ), Mix.muffle)


def voice_gain(mix):
    """Square-law taper: half the slider is about -12 dB, which is what a volume knob feels like."""
    return (percent(mix.voice_volume, 100, VOICE_MIN) / 100) ** 2


def background_gain(mix):
    return percent(mix.background_level, Mix.background_level) / 100


def legacy(config, filter_live=None):
    """The mix a machine had before this file existed, as one number per control.
    `filter_live=False` (bgfx configured but not running): only the per-app duck applied, so that
    is the level the listener hears today. None assumes the configured filter is running."""
    try:
        level = float(config.get("duck_factor", 0.35))
        if config.get("bgfx") and filter_live is not False:
            level *= 10 ** (float(config.get("bgfx_gain_db", -2.0)) / 20)   # both used to apply
        muffle = muffle_for(config.get("bgfx_cutoff_hz", 600.0))
    except (TypeError, ValueError):
        level, muffle = 0.35, Mix.muffle
    return Mix(100, percent(100 * level, Mix.background_level), muffle, legacy=True)


def read_config(root):
    config = {}
    for name in ("config.json", os.environ.get("HEARWIRE_CONFIG") or "config.local.json"):
        try:
            with open(os.path.join(root, name), encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                config.update(data)
        except (OSError, ValueError):
            pass
    return config


def win_tap_available(config=None):
    """Built-in driverless Windows muffle (WASAPI Process Loopback, Windows 10 2004+ / build 19041+)."""
    if sys.platform != "win32":
        return False
    if config is not None:
        if config.get("bgfx"):
            return False
        if config.get("win_tap") is False:
            return False
    try:
        return sys.getwindowsversion().build >= 19041
    except AttributeError:
        return False


def filter_available(root, config=None):
    """Muffle works with built-in Windows Process Loopback (win_tap) or legacy bgfx."""
    cfg = read_config(root) if config is None else config
    return bool(cfg.get("bgfx")) or win_tap_available(cfg)


def parse(data, fallback):
    if not isinstance(data, dict):
        return fallback
    return Mix(percent(data.get("voice_volume"), fallback.voice_volume, VOICE_MIN),
               percent(data.get("background_level"), fallback.background_level),
               percent(data.get("muffle"), fallback.muffle))


def load(root, config=None, filter_live=None):
    config = read_config(root) if config is None else config
    base = legacy(config, filter_live)
    try:
        with open(os.path.join(root, FILE), encoding="utf-8") as f:
            return parse(json.load(f), replace(base, legacy=False))
    except FileNotFoundError:
        return base
    except (OSError, ValueError):
        return replace(base, legacy=False)    # damaged: the saved intent was "customised"


def save(root, mix):
    """Atomic: a reader sees the old mix or the new one, never half a file."""
    path = os.path.join(root, FILE)
    tmp = f"{path}.{os.getpid()}.tmp"
    clean = parse(mix.as_dict(), Mix())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(clean.as_dict(), f)
    os.replace(tmp, path)
    return clean


class Watcher:
    """The current mix for a long-running process: re-read only when the file changes, and the
    file is looked at no more than every `every` seconds, so a hot audio loop can call it."""

    def __init__(self, root, config, every=0.25, clock=time.monotonic):
        self.root, self.config, self.every, self.clock = root, config, every, clock
        self.path = os.path.join(root, FILE)
        self.next = 0.0
        self.stamp = None
        self.mix = legacy(config)

    def current(self):
        now = self.clock()
        if now < self.next:
            return self.mix
        self.next = now + self.every
        try:
            st = os.stat(self.path)
            stamp = (st.st_ino, st.st_mtime_ns, st.st_size)   # a replace is a new file: new id
        except OSError:
            stamp = None
        if stamp != self.stamp:
            self.stamp = stamp
            self.mix = load(self.root, self.config)
        return self.mix


def duck_factor(mix, config, filter_live):
    """What the per-app ducker should lower other apps to: None = leave them alone."""
    if mix.legacy:
        return float(config.get("duck_factor", 0.35))
    if filter_live:
        return None                      # bgfx applies background_level on the cable path
    return background_gain(mix)


def filter_targets(mix, config):
    """(closed cutoff Hz, closed gain) for bgfx while Bella speaks."""
    if mix.legacy:
        return float(config.get("bgfx_cutoff_hz", 600.0)), 10 ** (float(config.get("bgfx_gain_db", -2.0)) / 20)
    return cutoff_for(mix.muffle), background_gain(mix)


def lowpass(fc, q, sr):
    """RBJ low-pass biquad (b0, b1, b2, a1, a2), normalised. Shared by bgfx and the preview."""
    fc = min(fc, 0.45 * sr)
    w = 2 * math.pi * fc / sr
    c, al = math.cos(w), math.sin(w) / (2 * q)
    a0 = 1 + al
    return ((1 - c) / 2 / a0, (1 - c) / a0, (1 - c) / 2 / a0, -2 * c / a0, (1 - al) / a0)
