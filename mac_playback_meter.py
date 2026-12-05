"""Local playback telemetry for the Mac panel, and its captions.

mac-playback-v1 (HWM1, 128 B) carries levels and voice ID only for backward compatibility with older Mac builds.
mac-playback-v2 (HWM2, 512 B) adds thread metadata (title, agent, origin, thread) and flags (is_opening).
Captions go through the account-private mac_caption_channel without writing a caption file or log.
"""
import collections
import contextlib
import math
import mmap
import os
import struct
import tempfile
import threading
import time

import numpy as np

from desktop.caption_playback import CaptionPlayback

BLOCK = 960  # 40 ms at Hearwire's 24 kHz output rate, as on Windows
SIZE = 128
NAME = "mac-playback-v1"
REV = struct.Struct("<I")
FRAME = struct.Struct("<4sIdd4f48s")  # magic, active, lease, accepted, bands, voice ID

SIZE_V2 = 512
NAME_V2 = "mac-playback-v2"
FLAG_OPENING = 1 << 0
# magic(4), active(4), lease(8), accepted(8), bands(16), flags(4),
# voice(48), title(128), agent(48), origin(64), thread(160) -> 492 B at offset 4..496, trailing rev at 508
FRAME_V2 = struct.Struct("<4sIdd4fI48s128s48s64s160s")


def _encode_field(value, limit):
    if not isinstance(value, str) or not value:
        return b""
    cleaned = " ".join(value.split())
    return cleaned.encode("utf-8", "ignore")[:limit]


def _open_mmap(root, name, size, prefix):
    path = os.path.join(root, name)
    fd, tmp = tempfile.mkstemp(dir=root, prefix=prefix)
    try:
        os.ftruncate(fd, size)
        if os.name == "nt":
            os.close(fd)
            fd = -1
            os.replace(tmp, path)
            fd = os.open(path, os.O_RDWR)
            memory = mmap.mmap(fd, size)
        else:
            memory = mmap.mmap(fd, size)
            os.replace(tmp, path)
    finally:
        if fd >= 0:
            os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(tmp)
    return path, memory


class PlaybackMeter(CaptionPlayback):
    def __init__(self, root, *, captions=False):
        self.pending = collections.deque(maxlen=4)
        self.wake = threading.Event()
        self.closed = False
        self.generation = 0
        self.voice = ""
        self.title = ""
        self.agent = ""
        self.origin = ""
        self.thread = ""
        self.flags = 0
        self.revision = 0
        self.path, self.memory = _open_mmap(root, NAME, SIZE, ".mac-playback-")
        self.path_v2 = None
        self.memory_v2 = None
        with contextlib.suppress(OSError):
            self.path_v2, self.memory_v2 = _open_mmap(root, NAME_V2, SIZE_V2, ".mac-playback-v2-")
        self.window = np.hanning(BLOCK).astype(np.float32)
        self.edges = np.searchsorted(np.fft.rfftfreq(BLOCK, 1 / 24000), (80, 280, 1000, 3000, 8500))
        publisher = None
        if captions:
            from mac_caption_channel import CaptionPublisher

            with contextlib.suppress(OSError, RuntimeError, ValueError):
                publisher = CaptionPublisher(root)
        self._init_captions(publisher)
        self.worker = threading.Thread(target=self._run, name="display-meter", daemon=True)
        self.worker.start()

    def _meta(self):
        return (self.voice, self.title, self.agent, self.origin, self.thread, self.flags)

    def write(self, stream, pcm):
        if self.closed or not len(pcm):
            return stream.write(pcm)
        underflow = False
        for offset in range(0, len(pcm), BLOCK):
            part = pcm[offset:offset + BLOCK]
            underflow |= bool(stream.write(part))
            # Only accepted, final mixed output reaches the meter. Nothing waits for the reader.
            try:
                self.pending.append((self.generation, time.monotonic(), part.copy(), self._meta()))
                self.wake.set()
                if self._caption_run is not None and np.any(part):
                    self._caption_write(stream)
            except Exception:
                pass  # A display failure must never replay accepted PCM.
        return underflow

    def describe(self, job, voice):
        self.voice = voice if isinstance(voice, str) else ""
        if isinstance(job, dict):
            self.title = str(job.get("title") or job.get("nick") or "")
            self.agent = str(job.get("source") or job.get("agent") or "")
            self.origin = str(job.get("_origin") or job.get("reply_origin") or "")
            self.thread = str(job.get("_thread") or job.get("session") or "")
            self.flags = FLAG_OPENING if ("_progress_key" in job and job.get("_progress_kind") == "opening") else 0
        else:
            self.title = self.agent = self.origin = self.thread = ""
            self.flags = 0

    @contextlib.contextmanager
    def inline(self):
        """A notification spoken between sentences labels its own audio, then the line's metadata returns."""
        previous = self._meta()
        try:
            with self._caption_inline():
                yield
        except BaseException:
            self.clear()
            raise
        else:
            self.voice, self.title, self.agent, self.origin, self.thread, self.flags = previous

    def finish(self, stream):
        """The line is fully written. Openings hold captions briefly (350 ms) for smooth handover."""
        self.caption_finish()

    def clear(self):
        self.caption_clear()
        self.generation += 1
        self.voice = self.title = self.agent = self.origin = self.thread = ""
        self.flags = 0
        self.wake.set()

    def _bands(self, part):
        # Same Hann window, channel max, four bands and dB calibration as the Windows meter.
        if len(part) < 3:
            return (0.,) * 4
        window = self.window if len(part) == BLOCK else np.hanning(len(part)).astype(np.float32)
        fft = np.fft.rfft(part.reshape(len(part), -1) * window[:, None], n=BLOCK, axis=0)
        power = fft.real ** 2 + fft.imag ** 2
        scale = 2 / (BLOCK * float(np.dot(window, window)))
        levels = []
        for lo, hi, ceiling in zip(self.edges, self.edges[1:], (-17, -21, -26, -33)):
            energy = float(power[lo:hi].sum(axis=0).max()) * scale
            db = 10 * math.log10(max(1e-12, energy))
            levels.append(max(0., min(1., (db - ceiling + 39) / 39)))
        return levels

    def _publish(self, active, accepted, levels, meta):
        voice, title, agent, origin, thread, flags = meta
        rev = (self.revision + 2) & 0xffffffff
        self.revision = rev
        now = time.monotonic()
        REV.pack_into(self.memory, 0, rev | 1)
        FRAME.pack_into(self.memory, 4, b"HWM1", active, now, accepted, *levels,
                        voice.encode("ascii", "ignore")[:48])
        REV.pack_into(self.memory, SIZE - 4, rev)
        REV.pack_into(self.memory, 0, rev)
        if self.memory_v2 is not None:
            REV.pack_into(self.memory_v2, 0, rev | 1)
            FRAME_V2.pack_into(
                self.memory_v2, 4, b"HWM2", active, now, accepted, *levels, flags,
                _encode_field(voice, 48),
                _encode_field(title, 128),
                _encode_field(agent, 48),
                _encode_field(origin, 64),
                _encode_field(thread, 160),
            )
            REV.pack_into(self.memory_v2, SIZE_V2 - 4, rev)
            REV.pack_into(self.memory_v2, 0, rev)

    def _run(self):
        generation = -1
        active = False
        empty = ("", "", "", "", "", 0)
        meta = empty
        try:
            while not self.closed:
                if generation != self.generation:
                    generation = self.generation
                    active, accepted, levels, meta = False, 0., (0.,) * 4, empty
                    self._publish(active, accepted, levels, meta)
                while self.pending:
                    seq, at, part, label = self.pending.popleft()
                    if seq != self.generation:
                        continue
                    if seq != generation:
                        generation, active = seq, False
                    levels = self._bands(part)
                    active |= bool(np.any(part))
                    accepted, meta = at, label
                    if generation == self.generation:
                        self._publish(active, accepted, levels, meta)
                # Renew identity while an open stream waits between producer chunks.
                # Its last accepted sample has a separate 280 ms freshness window.
                if active and generation == self.generation:
                    self._publish(active, accepted, levels, meta)
                self.wake.wait(.12 if active else None)
                self.wake.clear()
        finally:
            self._publish(False, 0., (0.,) * 4, empty)
            self.memory.close()
            if self.memory_v2 is not None:
                self.memory_v2.close()

    def close(self):
        self._close_captions()
        self.closed = True
        self.wake.set()
        self.worker.join(timeout=1)
