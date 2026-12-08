"""Local speech recognition for hub uploads: small.en for English, the multilingual pack otherwise."""
import gc
import math
import os
import subprocess
import sys
import threading
import wave
from functools import lru_cache
from math import gcd
from pathlib import Path
from time import monotonic

import privacy


RATE = 16000
MAX_SECONDS = 120
MAX_PCM_BYTES = MAX_SECONDS * RATE * 4
# One greedy pass. faster-whisper's default ladder (0.0 to 1.0, best_of=5) re-decodes a hard clip
# up to six times: 29 s instead of 5 s on one measured phone clip. Not conditioning on previous
# text stops a misheard window from steering the next, but faster-whisper then also drops the
# session-name prompt after the first 30 s window; stt_condition_on_previous=true keeps it.
TEMPERATURE = 0.0
IDLE_UNLOAD_S = 300
PARTIAL_SECONDS = 5


def _temperature(value):
    """A temperature, or a short ladder of them, from settings. Anything else means 0.0."""
    ladder = isinstance(value, (list, tuple))
    values = value if ladder else [value]
    if not 1 <= len(values) <= 6 or not all(
            type(v) in (int, float) and math.isfinite(v) and 0 <= v <= 1 for v in values):
        return TEMPERATURE
    return tuple(float(v) for v in values) if ladder else float(value)


def _idle_timeout(value):
    return value if type(value) in (int, float) and 0 <= value <= threading.TIMEOUT_MAX else IDLE_UNLOAD_S


@lru_cache(maxsize=1)
def _register_windows_cuda_path():
    """Expose an installed NVIDIA cuBLAS 12 folder to CTranslate2's Win32 LoadLibrary lookup."""
    if os.name != "nt":
        return
    candidates = [Path(sys.prefix) / "Lib" / "site-packages" / "nvidia" / "cublas" / "bin"]
    cuda_root = os.environ.get("CUDA_PATH")
    if cuda_root:
        candidates.append(Path(cuda_root) / "bin")
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        candidates.append(Path(local_app) / "Programs" / "Ollama" / "lib" / "ollama" / "cuda_v12")
    current = os.environ.get("PATH", "")
    entries = {entry.rstrip("\\/").casefold() for entry in current.split(os.pathsep) if entry}
    for folder in candidates:
        try:
            if (folder / "cublas64_12.dll").is_file():
                resolved = str(folder.resolve())
                if resolved.rstrip("\\/").casefold() not in entries:
                    os.environ["PATH"] = resolved + (os.pathsep + current if current else "")
                    current = os.environ["PATH"]
                    entries.add(resolved.rstrip("\\/").casefold())
                if hasattr(os, "add_dll_directory"):
                    os.add_dll_directory(resolved)
                break
        except OSError:
            continue


def options(settings):
    """SpeechToText keyword options from Hearwire settings."""
    return dict(temperature=settings.get("stt_temperature", TEMPERATURE),
                condition_on_previous=settings.get("stt_condition_on_previous", False),
                device=settings.get("stt_device", "auto"),
                idle_unload_s=0 if settings.get("low_resource") is True else
                settings.get("stt_idle_unload_s", IDLE_UNLOAD_S),
                ffmpeg=settings.get("stt_ffmpeg"))


class ModelUnavailable(RuntimeError):
    """The configured Whisper files are missing or unusable."""


def _wav(path):
    import numpy

    with open(path, "rb") as source:
        signature = source.read(12)
        if signature[:4] not in (b"RIFF", b"RF64", b"RIFX") or signature[8:] != b"WAVE":
            return None
        source.seek(0)
        try:
            with wave.open(source, "rb") as wav:
                if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, 16000):
                    if wav.getnframes() * 4 > MAX_PCM_BYTES:
                        raise ValueError("Audio clip exceeds maximum duration")
                    expected = wav.getnframes() * 2
                    if expected <= Path(path).stat().st_size:
                        pcm = wav.readframes(wav.getnframes())
                        if len(pcm) == expected:
                            return numpy.frombuffer(pcm, "<i2").astype(numpy.float32) / 32768
                    return None
        except (wave.Error, EOFError):
            pass

    import soundfile
    from scipy.signal import resample_poly

    try:
        with soundfile.SoundFile(path) as wav:
            rate = wav.samplerate
            if not (1 <= wav.channels <= 2 and 8000 <= rate <= 192000 and 0 < wav.frames):
                return None
            if wav.frames > rate * MAX_SECONDS:
                raise ValueError("Audio clip exceeds maximum duration")
            # Bound intermediate storage as well as the resampled output.
            if wav.frames * wav.channels * 4 > MAX_PCM_BYTES or rate // gcd(rate, RATE) > 1000:
                return None
            pcm = wav.read(frames=wav.frames, dtype="float32", always_2d=True).mean(axis=1)
    except soundfile.LibsndfileError:
        return None
    if rate == 16000:
        return pcm
    factor = gcd(rate, 16000)
    return resample_poly(pcm, 16000 // factor, rate // factor)


def _ffmpeg_trouble(ffmpeg, why):
    # The hub's HTTP layer logs nothing, so this line is the only trace. Never the clip's path.
    try:
        print(f"STT: cannot run ffmpeg ({ffmpeg}): {why}; phone audio cannot be decoded",
              file=sys.stderr, flush=True)
    except (OSError, ValueError):   # a closed or broken stderr must not change the reply
        pass


@lru_cache(maxsize=4)
def _ffmpeg_path(configured):
    if configured is not None:
        executable = Path(configured)
        if not executable.is_absolute():
            raise ValueError("stt_ffmpeg must be an absolute path")
        return str(executable.resolve(strict=True))
    system = Path("/usr/bin/ffmpeg")
    if sys.platform != "win32" and system.is_file():
        return str(system.resolve())
    binary = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
    search_dirs = list(os.get_exec_path())
    if sys.platform != "win32":
        home = Path.home()
        search_dirs.extend((
            str(home / ".local" / "share" / "hearwire" / "bin"),
            str(home / ".local" / "bin"),
            "/opt/homebrew/bin",
            "/usr/local/bin",
        ))
    # Skip relative PATH entries and Windows' implicit current-directory search.
    cwd = Path.cwd()
    for directory in search_dirs:
        path = Path(directory)
        if path.is_absolute() and path.resolve() != cwd:
            executable = path / binary
            if executable.is_file() and os.access(executable, os.X_OK):
                return str(executable.resolve())
    raise FileNotFoundError("Configure stt_ffmpeg with the absolute path to ffmpeg")


def _decode(path, ffmpeg_path=None):
    import numpy

    pcm = _wav(path)
    if pcm is None:
        try:
            ffmpeg = _ffmpeg_path(ffmpeg_path)
        except OSError as exc:
            _ffmpeg_trouble("ffmpeg", exc.strerror or str(exc))
            raise
        container = {".m4a": "mov", ".mp4": "mov", ".aac": "aac"}.get(Path(path).suffix.lower(), "wav")
        flags = ["-enable_drefs", "0"] if container == "mov" else []
        command = [ffmpeg, "-nostdin", "-v", "error", "-protocol_whitelist", "file",
                   "-f", container, *flags, "-i", str(Path(path).resolve()), "-map", "0:a:0",
                   "-t", str(MAX_SECONDS + 1), "-ac", "1", "-ar", str(RATE), "-f", "f32le", "pipe:1"]
        try:
            started = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL)
        except OSError as exc:
            _ffmpeg_trouble(ffmpeg, exc.strerror or type(exc).__name__)
            raise
        with started as proc:
            # A pipe read can block before producing even one sample. Bound its wall time too.
            expired = threading.Event()

            def expire():
                expired.set()
                proc.kill()

            timer = threading.Timer(60, expire)
            timer.start()
            try:
                data = proc.stdout.read(MAX_PCM_BYTES + 1)
                if len(data) > MAX_PCM_BYTES:
                    raise ValueError("Audio clip exceeds maximum duration")
                code = proc.wait()
                if expired.is_set():
                    raise subprocess.TimeoutExpired(command, 60)
                if code in (126, 127):   # started but could not run, e.g. a missing shared library
                    _ffmpeg_trouble(ffmpeg, f"exit {code}")
                if code or len(data) % 4:
                    raise ValueError("Invalid audio recording")
            finally:
                timer.cancel()
                timer.join()
                if proc.poll() is None:
                    proc.kill()
        pcm = numpy.frombuffer(data, "<f4").copy()  # verification can silence skipped frames in place
    if not pcm.size or pcm.nbytes > MAX_PCM_BYTES or not numpy.isfinite(pcm).all():
        raise ValueError("Invalid audio recording")
    return pcm


class SpeechToText:
    def __init__(self, model="small.en", language="en", detect=False, *, temperature=TEMPERATURE,
                 condition_on_previous=False, device="auto", idle_unload_s=IDLE_UNLOAD_S,
                 ffmpeg=None):
        self.model = model
        self.language = language or "en"
        self.detect = detect is True
        self.temperature = _temperature(temperature)
        self.condition_on_previous = condition_on_previous is True
        self._models = {}          # "en" -> small.en, "multi" -> the language pack's model
        self._lock = threading.Lock()
        self._closing = threading.Event()
        self._calls = threading.local()
        self._device = device if device in ("auto", "cuda", "cpu") else "auto"
        self._cuda_available = None
        self._cuda_probed = False
        self._ffmpeg = ffmpeg if isinstance(ffmpeg, (str, Path)) else None
        self.idle_unload_s = _idle_timeout(idle_unload_s)
        self._timer = None
        self._last_activity = None
        self._prewarm_guard = threading.Lock()
        self._prewarm_thread = None

    @property
    def _whisper(self):            # the English model, as earlier callers and tests know it
        return self._models.get("en")

    def _load_locked(self, language="en"):
        import speech_input

        key = "en" if language == "en" else "multi"
        if key not in self._models:
            try:
                self._models[key] = self._load_model(speech_input.model_path(language, self.model), language)
            except Exception as exc:
                raise ModelUnavailable(f"Cannot load local Whisper model for {language}: {exc}") from exc
        return self._models[key]

    def _load_model(self, folder, language):
        from faster_whisper import WhisperModel

        if self._device != "cpu" and self._cuda_available is None:
            _register_windows_cuda_path()
            try:
                import ctranslate2
                self._cuda_available = ctranslate2.get_cuda_device_count() > 0
            except (ImportError, OSError, RuntimeError):
                self._cuda_available = False
        if self._cuda_available:
            try:
                model = WhisperModel(str(folder), device="cuda", compute_type="float16", local_files_only=True)
                if not self._cuda_probed:
                    # CTranslate2 can defer loading cuBLAS until inference.
                    import numpy
                    segments, _ = model.transcribe(numpy.zeros(RATE // 10, dtype=numpy.float32),
                                                   language=language, beam_size=1, temperature=0.0)
                    list(segments)
                    self._cuda_probed = True
                return model
            except (OSError, RuntimeError, ValueError):
                model = None
                self._cuda_available = False
                gc.collect()
        return WhisperModel(str(folder), device="cpu", compute_type="int8", local_files_only=True)

    def _evict_locked(self):
        if self._timer:
            self._timer.cancel()
            self._timer = None
        if self._models:
            self._models.clear()
            gc.collect()

    def unload(self):
        """Release model weights after any active recognition finishes."""
        with self._lock:
            self._evict_locked()

    def close_in_background(self):
        """Stop accepting recognition and unload after the active call frees the decoder."""
        self._closing.set()
        threading.Thread(target=self.unload, name="Hearwire STT unload", daemon=True).start()

    def set_idle_unload(self, seconds):
        with self._lock:
            self.idle_unload_s = _idle_timeout(seconds)
            self._activity_locked()

    def _activity_locked(self, stamp=None):
        self._last_activity = stamp = monotonic() if stamp is None else stamp
        if self._timer:
            self._timer.cancel()
            self._timer = None
        if self._closing.is_set():
            return
        if self.idle_unload_s == 0:
            self._evict_locked()
        elif self._models:
            def expire():
                with self._lock:
                    if self._timer is timer and self._last_activity == stamp:
                        self._evict_locked()

            timer = self._timer = threading.Timer(self.idle_unload_s, expire)
            timer.daemon = True
            timer.start()

    def prewarm(self):
        """Load the configured model when it can be retained for a later clip."""
        with self._lock:
            if self.idle_unload_s and not self._closing.is_set():
                try:
                    self._load_locked(self.language)
                finally:
                    self._activity_locked()

    def prewarm_async(self):
        """Start prewarm() on a background thread and return at once.

        For "the user is about to speak" signals (mic opened, wake claim), so the ~1 s cold load
        overlaps the speech instead of following it. Idempotent: True when a warm-up thread was
        started; False when one is already running, the model is loaded and the decoder idle
        (only the idle timer is refreshed), the decoder is closing, or idle unload is 0
        (low_resource: nothing can be retained, so warming would only cost memory)."""
        if not self.idle_unload_s or self._closing.is_set():
            return False
        with self._prewarm_guard:
            if self._prewarm_thread is not None and self._prewarm_thread.is_alive():
                return False
            if self._models and self._lock.acquire(blocking=False):
                try:   # already warm: keep it resident for the clip that follows
                    self._activity_locked()
                finally:
                    self._lock.release()
                return False
            thread = self._prewarm_thread = threading.Thread(target=self._prewarm_quietly,
                                                             name="Hearwire STT prewarm", daemon=True)
            thread.start()
            return True

    def _prewarm_quietly(self):
        try:
            self.prewarm()
        except Exception as exc:   # the real recognition reports a missing model; never a clip's data
            try:
                print(f"STT prewarm: {type(exc).__name__}", file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass

    def last_timing(self):
        """Metadata for this thread's latest recognition: lock_wait_s, model_ready_s, recognize_s,
        segments and max_temperature, as far as it got. Never text."""
        return dict(getattr(self._calls, "timing", {}))

    def transcribe(self, path, names=(), language=None):
        """(transcript, language) for one clip."""
        return self.transcribe_pcm(self.decode(path), names, language)

    def decode(self, path):
        return _decode(path, self._ffmpeg) if self._ffmpeg is not None else _decode(path)

    def transcribe_pcm(self, audio, names=(), language=None):
        """Transcribe canonical mono 16 kHz float32 audio."""
        text, lang, _ = self._transcribe_pcm(audio, names, language, review=False)
        return text, lang

    def transcribe_for_review(self, audio, names=(), language=None, *, wait=True, corrections=None):
        """Return transcript, language and uncertainty, or None if busy and wait is false."""
        return self._transcribe_pcm(audio, names, language, review=True, wait=wait, corrections=corrections)

    def transcribe_listener(self, audio, *, prompt, beam_size, corrections):
        text, _, _ = self._transcribe_pcm(audio, (), None, review=False, prompt=prompt,
                                           beam_size=beam_size, corrections=corrections, vad_filter=False)
        return text

    def transcribe_partial_pcm(self, audio, names=(), language=None, *, corrections=None):
        """Greedy recognition of the trailing five seconds. Skip when the decoder is busy."""
        if not self.idle_unload_s:
            return None
        result = self._transcribe_pcm(audio[-PARTIAL_SECONDS * RATE:], names, language,
                                      review=False, wait=False, partial=True, corrections=corrections)
        return result[0] if result else None

    def _transcribe_pcm(self, audio, names, language, *, review, wait=True, partial=False,
                        corrections=None, prompt=None, beam_size=1, vad_filter=True):
        self._calls.timing = timing = {}
        import router_language

        waiting = monotonic()
        if not self._lock.acquire(blocking=wait):
            return None
        try:
            if self._closing.is_set():
                if not wait:
                    return None
                raise ModelUnavailable("The speech decoder has closed.")
            if partial and not self.idle_unload_s:
                return None
            locked = monotonic()
            timing["lock_wait_s"] = locked - waiting
            text, lang, uncertain = self._recognize_locked(audio, names, language, timing, locked, review=review,
                                                            partial=partial, prompt=prompt,
                                                            beam_size=beam_size, vad_filter=vad_filter)
        finally:
            try:
                self._activity_locked(timing.pop("completed_at", None))
            finally:
                self._lock.release()
        table = router_language.read_heard_as() if corrections is None else corrections
        return router_language.heard_as(text, table), lang, uncertain

    def _recognize_locked(self, audio, names, language, timing, started, *, review, partial, prompt,
                          beam_size, vad_filter):
        import speech_input

        requested = language or self.language
        whisper = self._load_locked(requested)
        ready = monotonic()
        timing["model_ready_s"] = ready - started
        lang = speech_input.clip_language(whisper, audio, requested,
                                          language is None and self.detect and not partial)
        segments, _ = whisper.transcribe(audio, language=lang, beam_size=beam_size, best_of=1,
                                         vad_filter=vad_filter and not partial,
                                         temperature=0.0 if partial else self.temperature,
                                         condition_on_previous_text=not partial and self.condition_on_previous,
                                         initial_prompt=prompt or speech_input.session_prompt(lang, names))
        parts = []
        uncertain = False
        hottest = None
        for segment in segments:   # decoding happens while this generator is consumed
            if review and (not (segment.avg_logprob >= -1.0 and segment.no_speech_prob <= 0.6)):
                uncertain = True
            heat = getattr(segment, "temperature", None)
            if (isinstance(heat, (int, float)) and not isinstance(heat, bool) and math.isfinite(heat)
                    and (hottest is None or heat > hottest)):
                hottest = float(heat)
            parts.append(segment.text.strip())
        completed = monotonic()
        timing.update(recognize_s=completed - ready, segments=len(parts), max_temperature=hottest,
                      completed_at=completed)
        return " ".join(parts).strip(), lang, uncertain
