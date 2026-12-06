"""The shared sound mix, as speaker.py reads it (hearwire-tap reads the same files: tools/mac-tap/sound.swift).

Settings writes the mix next to config.local.json, in the same shape as the Windows app:

    sound-mix.json        {"voice_volume": 80, "background_level": 30, "muffle": 60}    integers
    sound-mix.draft.json  Mac only: the unsaved mix while Settings is open, plus "expires" (unix s)

Every key is optional; a missing key (or file) keeps the old behaviour exactly. speaker.py uses only
voice_volume, 10...100: Bella's gain is (v/100)^2 on top of output_gain_db, so 100 is the machine's
calibrated level. background_level and muffle are the tap's. Both readers apply the same rules: JSON
numbers only (true/false are not), rounded to integers and clamped, an optional "version" must be 1,
regular files only (never a symlink), and a draft whose lease runs past now + 30 s is ignored.

speaker.py follows the saved file through sound_mix.py on every platform; on the Mac it asks this reader
only for a live draft's voice_volume (Speaker._mac_draft_gain), so the slider is heard while it moves.
"""

import math
import os
import stat
import time

SAVED = "sound-mix.json"
DRAFT = "sound-mix.draft.json"
DRAFT_MAX_LEASE_S = 30.0
RANGES = {"voice_volume": (10, 100), "background_level": (0, 100), "muffle": (0, 100)}
LIMIT = 65536


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


class SoundSettings:
    """Reads the two files, re-parsing a file only when it changed (cheap enough to call per audio chunk)."""

    def __init__(self, directory):
        self.directory = directory
        self._cache = {}

    def _read(self, name):
        import json

        path = os.path.join(self.directory, name)
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        except OSError:
            self._cache.pop(name, None)
            return None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or not 0 < st.st_size <= LIMIT:
                return None
            key = (st.st_ino, st.st_size, st.st_mtime_ns)
            hit = self._cache.get(name)
            if hit and hit[0] == key:
                return hit[1]
            with os.fdopen(os.dup(fd), "rb") as f:
                data = f.read(LIMIT + 1)
            try:
                obj = json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                obj = None
            if not isinstance(obj, dict) or ("version" in obj and (obj["version"] != 1 or isinstance(obj["version"], bool))):
                obj = None
            self._cache[name] = (key, obj)
            return obj
        finally:
            os.close(fd)

    def overrides(self, now=None):
        """The mix keys that are set (integers), and "source": config|saved|draft."""
        now = time.time() if now is None else now
        out = {"source": "config"}
        for name, draft in ((SAVED, False), (DRAFT, True)):
            obj = self._read(name)
            if obj is None:
                continue
            if draft:
                expires = _number(obj.get("expires"))
                if expires is None or not now < expires <= now + DRAFT_MAX_LEASE_S:
                    continue
            values = {}
            for key, (low, high) in RANGES.items():
                v = _number(obj.get(key))
                if v is not None and abs(v) < 1e9:
                    values[key] = min(high, max(low, int(math.floor(v + 0.5))))   # half up, as Swift's rounded()
            if values:
                out.update(values)
                out["source"] = "draft" if draft else "saved"
        return out

    def voice_gain_db(self, config, now=None):
        """Bella's level: output_gain_db, plus 20 log10((voice_volume/100)^2) when the mix sets it."""
        base = float(config.get("output_gain_db", 0.0))
        try:
            volume = self.overrides(now).get("voice_volume")
        except OSError:
            volume = None
        return base if volume is None or volume == 100 else base + 40 * math.log10(volume / 100)
