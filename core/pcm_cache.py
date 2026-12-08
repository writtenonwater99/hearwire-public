"""pcm_cache.py -- synthesized speech kept for lines that repeat.

Fixed notices ("Claude needs permission."), permission lines, confirmation
templates and spoken thread names come back again and again. Synthesizing one
costs 100 ms to over a second, and while it runs it holds the engine lock, so
a cached copy makes such a line start at once and leaves the engine free.

Two layers, both thread-safe:
  * memory: an LRU bounded by bytes (default 8 MB);
  * disk: one .npy file per entry (float32, no pickles) under a private
    directory, bounded by bytes (default 32 MB) with least-recently-used
    eviction. Writes go to a temp file in the same directory and are renamed
    into place, so a reader never sees half a file and a crash leaves at most
    a stray temp file (removed on the next scan).

Keys hash (kind, voice identity, normalized text, speed, sample rate): a new
voice export, gain trim, engine or speed is a different key, never stale audio.

Also here: the acknowledgement earcon (T2-9), a short synthesized tone with no
audio asset, built once per process.
"""
import collections
import functools
import hashlib
import json
import os
import tempfile
import threading

import numpy as np

FORMAT = 1                       # bump when the stored audio or key layout changes
DEFAULT_DISK_BYTES = 32 * 2**20
DEFAULT_MEMORY_BYTES = 8 * 2**20
SUFFIX = ".npy"


def normalize_text(text):
    """Whitespace-insensitive, otherwise exact: case and punctuation change how a line sounds."""
    return " ".join(str(text).split())


def cache_key(kind, voice, text, speed, sample_rate):
    """A stable hex key. `voice` is any JSON-serialisable identity (name, export hash, gain...)."""
    payload = json.dumps([FORMAT, str(kind), voice, normalize_text(text),
                          round(float(speed), 4), int(sample_rate)],
                         ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _frozen(audio):
    a = np.ascontiguousarray(audio, dtype=np.float32)
    if a is audio:
        a = a.copy()             # never freeze (or alias) the caller's own buffer
    a.flags.writeable = False
    return a


class PcmCache:
    def __init__(self, directory=None, *, max_bytes=DEFAULT_DISK_BYTES,
                 memory_bytes=DEFAULT_MEMORY_BYTES, log=None):
        self.directory = os.fspath(directory) if directory else None
        self.max_bytes = max(0, int(max_bytes))
        self.memory_bytes = max(0, int(memory_bytes))
        self.log = log or (lambda _msg: None)
        self._lock = threading.Lock()
        self._memory = collections.OrderedDict()     # key -> frozen array
        self._memory_used = 0
        self._disk = None                            # key -> [bytes, last_used]; scanned lazily
        self._disk_used = 0
        self.hits = self.misses = 0

    # -- public
    def get(self, key):
        """A read-only float32 array, or None."""
        with self._lock:
            a = self._memory.get(key)
            if a is not None:
                self._memory.move_to_end(key)
                self.hits += 1
                return a
        a = self._load(key)
        with self._lock:
            if a is None:
                self.misses += 1
                return None
            self.hits += 1
            self._remember(key, a)
        return a

    def put(self, key, audio):
        """Keep `audio` under `key`. False when it is empty, malformed or too large to keep."""
        try:
            a = _frozen(audio)
        except (TypeError, ValueError):
            return False
        if not a.size or a.ndim not in (1, 2) or not np.all(np.isfinite(a)):
            return False
        with self._lock:
            self._remember(key, a)
        self._store(key, a)
        return True

    def clear_memory(self):
        with self._lock:
            self._memory.clear()
            self._memory_used = 0

    # -- memory layer (call with the lock held)
    def _remember(self, key, a):
        if a.nbytes > self.memory_bytes:
            return
        old = self._memory.pop(key, None)
        if old is not None:
            self._memory_used -= old.nbytes
        self._memory[key] = a
        self._memory_used += a.nbytes
        while self._memory_used > self.memory_bytes and self._memory:
            _, gone = self._memory.popitem(last=False)
            self._memory_used -= gone.nbytes

    # -- disk layer
    def _path(self, key):
        return os.path.join(self.directory, key + SUFFIX)

    def _scan(self):
        """Index the directory once (call with the lock held). Stray temp files are removed."""
        if self._disk is not None:
            return
        self._disk, self._disk_used = {}, 0
        try:
            os.makedirs(self.directory, mode=0o700, exist_ok=True)
            entries = list(os.scandir(self.directory))
        except OSError as exc:
            self.log(f"pcm cache: directory unavailable {type(exc).__name__}")
            return
        for entry in entries:
            try:
                if entry.name.endswith(".tmp"):
                    os.unlink(entry.path)
                    continue
                if not entry.name.endswith(SUFFIX) or not entry.is_file(follow_symlinks=False):
                    continue
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            key = entry.name[:-len(SUFFIX)]
            self._disk[key] = [info.st_size, info.st_mtime]
            self._disk_used += info.st_size

    def _load(self, key):
        if not self.directory or not self.max_bytes:
            return None
        with self._lock:
            self._scan()
            if key not in self._disk:
                return None
        path = self._path(key)
        try:
            a = np.load(path, allow_pickle=False)
            if a.dtype != np.float32 or a.ndim not in (1, 2) or not a.size:
                raise ValueError("unexpected audio layout")
        except FileNotFoundError:
            with self._lock:
                self._forget(key)
            return None
        except (OSError, ValueError, EOFError) as exc:
            self.log(f"pcm cache: dropped unreadable entry {type(exc).__name__}")
            with self._lock:
                self._forget(key)
            try:
                os.unlink(path)
            except OSError:
                pass
            return None
        now = _now()
        with self._lock:
            if key in self._disk:
                self._disk[key][1] = now
        try:
            os.utime(path, (now, now))       # recency survives a restart
        except OSError:
            pass
        a.flags.writeable = False
        return a

    def _forget(self, key):
        gone = self._disk.pop(key, None) if self._disk is not None else None
        if gone is not None:
            self._disk_used -= gone[0]

    def _store(self, key, a):
        if not self.directory or not self.max_bytes:
            return
        with self._lock:
            self._scan()
            if self._disk is None or key in self._disk:
                return
        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(prefix=".pcm-", suffix=".tmp", dir=self.directory)
            with os.fdopen(fd, "wb") as f:
                np.save(f, a, allow_pickle=False)
            size = os.path.getsize(tmp)
            if size > self.max_bytes:
                os.unlink(tmp)
                return
            os.replace(tmp, self._path(key))
            tmp = None
        except OSError as exc:
            self.log(f"pcm cache: write failed {type(exc).__name__}")
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            return
        with self._lock:
            self._forget(key)
            self._disk[key] = [size, _now()]
            self._disk_used += size
            victims = []
            if self._disk_used > self.max_bytes:
                for old in sorted(self._disk, key=lambda k: self._disk[k][1]):
                    if self._disk_used <= self.max_bytes:
                        break
                    if old == key:
                        continue
                    victims.append(old)
                    self._forget(old)
        for old in victims:
            try:
                os.unlink(self._path(old))
            except OSError:
                pass


def _now():
    import time
    return time.time()


# ------------------------------------------------------------------ acknowledgement earcon (T2-9)

@functools.lru_cache(maxsize=8)
def ack_earcon(sample_rate=24000, gain=0.06, ms=45):
    """A soft, short "heard you" tone: a 660 Hz sine with a quiet octave, a 4 ms raised-cosine
    attack and an exponential decay to silence. Pure numpy, built once, read-only."""
    n = max(8, int(sample_rate * ms / 1000))
    t = np.arange(n, dtype=np.float64) / sample_rate
    tone = np.sin(2 * np.pi * 660.0 * t) + 0.25 * np.sin(2 * np.pi * 1320.0 * t)
    attack = min(n, max(2, int(sample_rate * 0.004)))
    env = np.exp(-t / (ms / 1000 / 4.5))
    env[:attack] *= 0.5 - 0.5 * np.cos(np.linspace(0, np.pi, attack))
    env[-attack:] *= np.linspace(1.0, 0.0, attack)          # exactly zero at the end: no click
    wave = tone * env
    wave *= float(gain) / max(1e-9, float(np.max(np.abs(wave))))
    out = wave.astype(np.float32)
    out.flags.writeable = False
    return out
