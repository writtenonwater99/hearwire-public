"""Ephemeral, session-local telemetry from the Windows speaker's own PCM writes.

Only four band levels, bounded display labels and a thread fingerprint cross the process boundary.
The reader does not open an audio device or import the speaker's DSP stack.
"""
import contextlib
import hashlib
import json
import math
import mmap
import os
import struct
import time
from dataclasses import dataclass

from ..caption_playback import CaptionPlayback


@dataclass(frozen=True)
class PlaybackFrame:
    bands: tuple[float, float, float, float]
    title: str
    agent: str
    voice: str
    thread: bytes = b""
    opening: bool = False
    origin: str = ""


_BLOCK = 960  # 40 ms at the speaker's fixed 24 kHz output
_SIZE = 2048
_REV = struct.Struct("<I")
_HEADER = struct.Struct("<4s16sdd4fH")
_PAYLOAD = _REV.size + _HEADER.size
_THREAD_TAG = b"HWT1"
_THREAD_OFFSET = _SIZE - len(_THREAD_TAG) - 16
_META_TAG = b"HWM1"
_META_MAX = 120
_META_OFFSET = _THREAD_OFFSET - len(_META_TAG) - 2 - _META_MAX
_TTL = .28
_SILENCE = (0., 0., 0., 0.)


def thread_fingerprint(origin, thread):
    if not all(isinstance(value, str) and value for value in (origin, thread)):
        return b""
    return hashlib.blake2s(json.dumps((origin, thread)).encode("ascii"), digest_size=16).digest()


def _mapping(root):
    if os.name != "nt" or root is None:
        return None
    canonical = os.path.normcase(os.path.realpath(root))
    key = hashlib.sha256(os.fsencode(canonical)).hexdigest()[:32]
    try:
        # The Local namespace is scoped to the Windows logon session. No backing file.
        return mmap.mmap(-1, _SIZE, tagname="Local\\HearwirePlayback1-" + key)
    except (OSError, ValueError):
        return None


def _label(value, limit):
    if not isinstance(value, str):
        return ""
    return " ".join("".join(c if c.isprintable() else " " for c in value[:limit * 3]).split())[:limit]


def _owner_name(token):
    return "Local\\HearwirePlaybackWriter-" + token.hex()


def _open_owner(token):
    # The speaker holds this unique, RAM-only object for its own lifetime.
    # Windows also closes it if the speaker is killed without clearing its frame.
    return mmap.mmap(-1, 1, tagname=_owner_name(token))


def _owner_alive(token):
    import _winapi
    try:
        handle = _winapi.OpenFileMapping(_winapi.FILE_MAP_READ, False, _owner_name(token))
    except OSError:
        return False
    _winapi.CloseHandle(handle)
    return True


class PlaybackReader:
    """Levels expire between PCM writes. Labels live until the utterance ends."""
    def __init__(self, speaker_root):
        self._memory = _mapping(speaker_root)
        self._last = None
        self._last_read = 0.

    def read(self, *, speaking_only=False):
        memory = self._memory
        if memory is None:
            return None
        for _ in range(3):
            rev = _REV.unpack_from(memory)[0]
            if rev & 1:
                continue
            magic, owner, timestamp, end, *fields = _HEADER.unpack_from(memory, _REV.size)
            levels, size = fields[:4], fields[4]
            labels = memory[_PAYLOAD:_PAYLOAD + size]
            # Older readers only consume the length-delimited display labels.
            meta_raw = memory[_META_OFFSET:_THREAD_OFFSET] if _PAYLOAD + size <= _META_OFFSET else b""
            thread = memory[_THREAD_OFFSET:] if _PAYLOAD + size <= _THREAD_OFFSET else b""
            if _REV.unpack_from(memory)[0] != rev:
                continue
            now = time.monotonic()
            self._last = None
            if (magic != b"HWP2" or not 0 <= timestamp <= now or not math.isfinite(end)
                    or (end and end <= now) or size > _SIZE - _PAYLOAD
                    or not all(0 <= v <= 1 for v in levels)):
                return None
            try:
                values = json.loads(labels)
            except (ValueError, RecursionError):
                return None
            if (not isinstance(values, list) or len(values) != 3 or
                    not all(isinstance(v, str) for v in values)):
                return None
            opening = False
            origin = ""
            if meta_raw.startswith(_META_TAG):
                meta_len = struct.unpack_from("<H", meta_raw, len(_META_TAG))[0]
                if 0 < meta_len <= _META_MAX:
                    with contextlib.suppress(ValueError, TypeError, RecursionError):
                        meta = json.loads(meta_raw[len(_META_TAG) + 2:len(_META_TAG) + 2 + meta_len])
                        if isinstance(meta, dict):
                            opening = meta.get("opening") is True
                            origin = _label(meta.get("origin"), 48)
            frame = PlaybackFrame(tuple(levels), _label(values[0], 120),
                                  _label(values[1], 48), _label(values[2], 48),
                                  thread[len(_THREAD_TAG):] if thread.startswith(_THREAD_TAG) else b"",
                                  opening, origin)
            self._last = (owner, timestamp, end, frame)
            self._last_read = now
            break
        # A writer can be preempted mid-update. Reuse the last verified snapshot
        # for a single short interval; a stable clear takes effect on the next read.
        now = time.monotonic()
        if self._last is None or now - self._last_read >= _TTL:
            return None
        owner, timestamp, end, frame = self._last
        if (end and now >= end) or not _owner_alive(owner):
            self._last = None
            return None
        if now - timestamp >= _TTL:
            return None if speaking_only else PlaybackFrame(
                _SILENCE, frame.title, frame.agent, frame.voice, frame.thread, frame.opening, frame.origin)
        return frame

    def close(self):
        if self._memory is not None:
            self._memory.close()
            self._memory = None


class PlaybackWriter(CaptionPlayback):
    def __init__(self, speaker_root, *, captions=False):
        import numpy as np
        self._np = np
        self._memory = _mapping(speaker_root)
        self._owner = os.urandom(16)
        self._lease = None
        if self._memory is not None:
            try:
                self._lease = _open_owner(self._owner)
            except OSError:
                self._memory.close()
                self._memory = None
        self._rev = 0
        publisher = None
        if captions:
            from .caption_channel import CaptionWriter

            with contextlib.suppress(OSError, ValueError):
                publisher = CaptionWriter(speaker_root)
        self._init_captions(publisher)
        self._active = None
        self._last_sound = 0.
        self._description = b'["","",""]', b"", b""
        self._thread_source = None
        self._thread = b""
        self._window = np.hanning(_BLOCK).astype(np.float32)
        self._normal = 2 / (_BLOCK * float(np.dot(self._window, self._window)))
        self._edges = np.searchsorted(np.fft.rfftfreq(_BLOCK, 1 / 24000),
                                      (80, 280, 1000, 3000, 8500))
        self.clear()

    def describe(self, job, voice):
        labels = [_label(job.get("title"), 120) or _label(job.get("nick"), 120),
                  _label(job.get("source"), 48) or _label(job.get("agent"), 48),
                  _label(voice, 48)]
        source = job.get("_origin"), job.get("_thread")
        if not all(source):
            source = job.get("reply_origin"), job.get("session")
        if source != self._thread_source:
            self._thread_source = source
            self._thread = thread_fingerprint(*source)
        opening = job.get("_progress_kind") == "opening"
        origin = _label(source[0], 48) if isinstance(source[0], str) else ""
        meta_bytes = b""
        if opening or origin:
            encoded = json.dumps({"opening": opening, "origin": origin}, separators=(",", ":")).encode("utf-8", "replace")
            if len(encoded) <= _META_MAX:
                meta_bytes = _META_TAG + struct.pack("<H", len(encoded)) + encoded
        self._description = json.dumps(labels, ensure_ascii=False).encode("utf-8", "replace"), self._thread, meta_bytes

    @contextlib.contextmanager
    def inline(self):
        """A notification temporarily owns the display after its first output."""
        previous = self._active
        try:
            with self._caption_inline():
                yield
        except BaseException:
            self.clear()
            raise
        else:
            if previous is None:
                self._clear_levels()
            elif self._active is not None:
                self._description = previous
                try:
                    self._publish(_SILENCE)
                except Exception:
                    self.close()

    def _bands(self, pcm):
        np = self._np
        # Preserve real short producer blocks. Use a matching analysis window before
        # zero padding; a long-window leading taper would mask these samples.
        window = self._window if len(pcm) == _BLOCK else np.hanning(len(pcm)).astype(np.float32)
        if len(pcm) < 3:
            return (0., 0., 0., 0.)
        calibrated = self._normal if len(pcm) == _BLOCK else 2 / (_BLOCK * float(np.dot(window, window)))
        channels = pcm.reshape(len(pcm), -1)
        fft = np.fft.rfft(channels * window[:, None], n=_BLOCK, axis=0)
        power = fft.real ** 2 + fft.imag ** 2
        levels = []
        for low, high, ceiling in zip(self._edges, self._edges[1:], (-17, -21, -26, -33)):
            energy = float(np.sum(power[low:high], axis=0).max()) * calibrated
            db = 10 * math.log10(max(energy, 1e-12))
            levels.append(max(0., min(1., (db - ceiling + 39) / 39)))
        return levels

    def _publish(self, levels, *, end=0.):
        memory = self._memory
        if memory is None:
            return
        self._rev = (self._rev + 2) & 0xffffffff
        _REV.pack_into(memory, 0, self._rev | 1)
        labels, thread, meta_bytes = self._description
        _HEADER.pack_into(memory, _REV.size, b"HWP2", self._owner, time.monotonic(), end,
                          *levels, len(labels))
        memory[_PAYLOAD:_PAYLOAD + len(labels)] = labels
        if _PAYLOAD + len(labels) <= _META_OFFSET:
            padded_meta = meta_bytes.ljust(_THREAD_OFFSET - _META_OFFSET, b"\x00")
            memory[_META_OFFSET:_THREAD_OFFSET] = padded_meta
        memory[_THREAD_OFFSET:] = _THREAD_TAG + thread if thread else bytes(_SIZE - _THREAD_OFFSET)
        _REV.pack_into(memory, 0, self._rev)
        self._active = self._description

    def write(self, stream, pcm):
        """Meter only accepted output. A metering failure must never retry a write."""
        if (self._memory is None and self._captions is None) or not len(pcm):
            return stream.write(pcm)
        underflow = False
        for offset in range(0, len(pcm), _BLOCK):
            part = pcm[offset:offset + _BLOCK]
            underflow |= bool(stream.write(part))
            try:
                audible = self._np.any(part)
                if audible:
                    self._last_sound = time.monotonic()
                if audible or self._description == self._active:
                    self._publish(self._bands(part))
                if audible and self._caption_run is not None:
                    self._caption_write(stream)
            except Exception:
                self.close()
        return underflow

    def finish(self, stream):
        self.caption_finish()
        # A blocking write returns when PortAudio accepts the PCM. The device
        # can still have the final sound buffered, especially with no sentence
        # pause. Let that tail drain without closing the shared output stream.
        try:
            end = self._last_sound + getattr(stream, "latency", 0.)
            if self._active is not None and math.isfinite(end) and end > time.monotonic():
                self._description = self._active
                self._publish(_SILENCE, end=end)
                self._active = None
                return
        except Exception:
            pass  # A disconnected device or closed map cannot hold the speaker open.
        self.clear()

    def clear(self):
        self.caption_clear()
        self._clear_levels()

    def _clear_levels(self):
        self._active = None
        if self._memory is not None:
            try:
                self._rev = (self._rev + 2) & 0xffffffff
                _REV.pack_into(self._memory, 0, self._rev | 1)
                self._memory[_REV.size:] = bytes(_SIZE - _REV.size)
                _REV.pack_into(self._memory, 0, self._rev)
            except (BufferError, OSError, ValueError, TypeError):
                self._release()

    def _release(self):
        for mapping in (self._memory, self._lease):
            if mapping is not None:
                with contextlib.suppress(BufferError, OSError, ValueError):
                    mapping.close()
        self._memory = self._lease = None

    def close(self):
        self.clear()
        self._release()
        self._close_captions()
