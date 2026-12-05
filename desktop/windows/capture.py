"""In-memory Windows talkback capture. The controller owns mic consent and lifetime."""
import ctypes
import io
import math
import threading
import wave
from collections import deque

SAMPLE_RATE = 16_000
FRAME_SAMPLES = 512
FRAME_BYTES = FRAME_SAMPLES * 2
MAX_FRAMES = 45 * SAMPLE_RATE // FRAME_SAMPLES
READY_HZ = 880
READY_TONE_MS = 80
READY_TAIL_MS = 120
# Tap-to-talk: a press or key-release click, or the microphone's opening pop, is a
# frame or two of broadband noise the VAD can score as speech. Until this long after
# the frames buffered when hands-free listening began, a speech onset must last
# twice as long, which a transient never does but a short real word still does.
TAP_TRANSIENT_MS = 320


class Hotkey:
    """Check release for the registered chord or single modifier while a capture is active."""

    def __init__(self, modifiers=3, code=0x20):
        self._state = ctypes.windll.user32.GetAsyncKeyState
        self.keys = [key for flag, key in ((1, 0x12), (2, 0x11), (4, 0x10))
                     if modifiers & flag] + ([code] if code else [])

    def held(self) -> bool:
        return bool(self.keys) and all(self._state(key) & 0x8000 for key in self.keys)


class Microphone:
    """Open the default input. A lost block invalidates the capture on next drain."""

    def __init__(self, *, device=None, rate=SAMPLE_RATE, blocksize=FRAME_SAMPLES,
                 channels=1, max_frames=None, extra_settings=None):
        import sounddevice

        self._lock = threading.Lock()
        self._pending = []
        self._closed = False
        self._lost = False
        self._discard = False
        self._blocksize = blocksize
        self._frame_bytes = 2 * blocksize * channels
        self._max_frames = MAX_FRAMES if max_frames is None else max_frames
        self._stream = sounddevice.RawInputStream(
            samplerate=rate, channels=channels, dtype="int16", device=device,
            blocksize=blocksize, callback=self._receive, extra_settings=extra_settings,
        )
        try:
            self._stream.start()
        except BaseException:
            self._stream.close()
            raise

    def _receive(self, data, count, timing, status):
        with self._lock:
            if self._closed or self._lost or self._discard:
                return
            valid_frame = count == self._blocksize and len(data) == self._frame_bytes
            if status or not valid_frame or len(self._pending) >= self._max_frames:
                self._lost = True
                self._pending.clear()
                return
            self._pending.append(bytes(data))

    def drain(self) -> list[bytes]:
        """Take available complete frames immediately, in capture order."""
        with self._lock:
            if self._lost and not self._closed:
                raise OSError("Microphone capture lost audio")
            frames, self._pending = self._pending, []
        return frames

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._pending.clear()
        try:
            self._stream.abort()
        finally:
            self._stream.close()

    def discard(self, active):
        with self._lock:
            self._pending.clear()
            self._discard = active


def pcm_wav(frames) -> bytes:
    """Encode one bounded clip as PCM WAV in memory. Reject partial or oversized clips."""
    out = io.BytesIO()
    with wave.open(out, "wb") as writer:
        writer.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
        for index, frame in enumerate(frames):
            if index >= MAX_FRAMES or len(frame) != FRAME_BYTES:
                raise ValueError("Invalid PCM capture length")
            writer.writeframesraw(frame)
    return out.getvalue()


class ReplyVAD:
    """One reply window using listener's bundled Silero VAD, without starting STT."""

    def __init__(self, *, silence_s=None):
        import numpy
        from listener import DEFAULTS, Vad

        self._np = numpy
        self._threshold = DEFAULTS["vad_threshold"]
        self._vad = Vad(self._threshold)
        self._onset = DEFAULTS["vad_start_frames"]
        silence = DEFAULTS["vad_silence_ms"] / 1000 if silence_s is None else silence_s
        self._end = math.ceil(silence * SAMPLE_RATE / FRAME_SAMPLES)
        self._pre = deque(maxlen=4 * self._onset)
        self._run = 0
        self._cue_frames = 0
        self._fed = 0
        self._strict_until = 0
        self.started = False
        self.finished = False
        self.frames = []

    def suppress_cue(self, buffered_frames):
        self._cue_frames = buffered_frames + math.ceil(
            (READY_TONE_MS + READY_TAIL_MS) * SAMPLE_RATE / (1000 * FRAME_SAMPLES))
        self._pre = deque(maxlen=max(self._pre.maxlen, self._cue_frames + self._onset))

    def guard_transients(self, buffered_frames, tail_ms=TAP_TRANSIENT_MS):
        """Require a doubled onset through `buffered_frames` more frames plus `tail_ms`.

        Tap-to-talk calls this once, when hands-free listening begins: the frames
        already captured hold the press click and, for a pointer tap, the release
        click. Nothing is discarded; a real utterance in that span still latches,
        it only has to last about 0.2 s instead of 0.1 s.
        """
        tail = math.ceil(tail_ms * SAMPLE_RATE / (1000 * FRAME_SAMPLES))
        self._strict_until = max(self._strict_until, self._fed + max(0, buffered_frames) + tail)

    def onset_frames(self):
        """Consecutive speech frames needed to start an utterance at the next frame."""
        return self._onset * 2 if self._fed < self._strict_until else self._onset

    def feed(self, frame) -> None:
        if self.finished:
            return
        if len(frame) != FRAME_BYTES:
            raise ValueError("Expected 512 PCM samples")
        needed = self.onset_frames()
        self._fed += 1
        if self._cue_frames:
            self._cue_frames -= 1
            self._pre.append(frame)
            return
        samples = self._np.frombuffer(frame, dtype="<i2").astype(self._np.float32) / 32768
        speech = self._vad.prob(samples) >= self._threshold
        if not self.started:
            self._pre.append(frame)
            self._run = self._run + 1 if speech else 0
            if self._run >= needed:
                self.started = True
                self.frames.extend(self._pre)
                self._pre.clear()
                self._run = 0
            return
        self.frames.append(frame)
        self._run = 0 if speech else self._run + 1
        self.finished = self._run >= self._end or len(self.frames) >= MAX_FRAMES


def pcm_level(frame):
    """Peak magnitude in a canonical PCM frame, normalized to 0?1."""
    samples = memoryview(frame).cast("h")
    return max(map(abs, samples), default=0) / 32768


def cue(opening: bool | None):
    """Play the open, close, or shorter delivery confirmation tone on Windows' default output."""
    import winsound

    if opening is None:
        winsound.Beep(660, 55)
    else:
        winsound.Beep(READY_HZ if opening else 440, READY_TONE_MS)
