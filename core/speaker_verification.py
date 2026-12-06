"""Local WeSpeaker speaker verification. Explicit enrollment may fetch the pinned model.

Weights: WeSpeaker VoxCeleb ResNet34-LM, CC BY 4.0, converted to ONNX by csukuangfj.
https://huggingface.co/Wespeaker/wespeaker-voxceleb-resnet34-LM
https://creativecommons.org/licenses/by/4.0/
"""
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from hub_store import make_directory, temporary_directory
import verified_download
import windows_acl

MODEL = "wespeaker_en_voxceleb_resnet34_LM.onnx"
REVISION = "0743f301363dec56491a490f6d6cbc9d67f9a3bf"
MODEL_URL = f"https://huggingface.co/csukuangfj/speaker-embedding-models/resolve/{REVISION}/{MODEL}"
SHA256 = "e9848563da86f263117134dfd7ad63c92355b37de492b55e325400c9d9c39012"
MODEL_BYTES = 26530550
MAX_BYTES = 4 * 1024 * 1024
RATE = 16000
MAX_SECONDS = 60


class VerificationUnavailable(RuntimeError):
    """Storage, decoder or inference backend is unavailable. Fail closed."""


class InvalidEnrollment(ValueError):
    """Provide multiple audible WAV recordings of each speaker."""


def _wav(raw):
    import soundfile as sf
    from scipy.signal import resample

    if not isinstance(raw, bytes) or len(raw) > MAX_BYTES or raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
        raise InvalidEnrollment("Expected a WAV recording of at most 4 MiB")
    try:
        with sf.SoundFile(io.BytesIO(raw)) as audio:
            if not (1 <= audio.channels <= 2 and 8000 <= audio.samplerate <= 96000
                    and 0 < audio.frames <= MAX_SECONDS * audio.samplerate):
                raise InvalidEnrollment("Unsupported WAV channels, sample rate or duration")
            samples = audio.read(dtype="float32", always_2d=True).mean(axis=1)
            if audio.samplerate != RATE:
                samples = resample(samples, max(1, round(len(samples) * RATE / audio.samplerate)))
    except sf.LibsndfileError as exc:
        raise InvalidEnrollment("Invalid WAV recording") from exc
    return samples


def _voiced(samples):
    """Approximate active duration from non-silent 20 ms frames."""
    import numpy as np

    if not np.isfinite(samples).all() or len(samples) < 320 or np.max(np.abs(samples)) > 2:
        return 0
    frames = samples[:len(samples) // 320 * 320].reshape(-1, 320)
    rms = np.sqrt(frames.var(axis=1))
    return np.count_nonzero(rms >= max(0.003, rms.max() * 0.035)) * 0.02


def _unit(vector):
    import numpy as np

    v = np.asarray(vector, dtype=np.float64)
    norm = np.linalg.norm(v)
    if v.shape != (256,) or not np.isfinite(norm) or norm < 1e-8:
        raise ValueError("Invalid speaker embedding")
    return v / norm


def _tier(owner, bella, seconds):
    if bella > 0.50 or owner - bella < 0.15:
        return "reject"
    if seconds < 1:
        return "borderline" if owner >= 0.20 else "reject"
    high, low = (0.45, 0.32) if seconds >= 2 else (0.38, 0.26)
    if owner >= high:
        return "pass"
    return "borderline" if owner >= low else "reject"


def _download(path):
    try:
        verified_download.download(MODEL_URL, path, sha256=SHA256, size=MODEL_BYTES,
                                   max_bytes=MODEL_BYTES, timeout=30)
    except ValueError as exc:
        raise VerificationUnavailable("Speaker model download failed integrity check") from exc


class SpeakerVerification:
    def __init__(self, root=None):
        root = Path(root) if root is not None else Path.home() / ".hearwire"
        self.directory = root / "verification"
        self.model = root / "models" / MODEL
        self.profile = self.directory / "voiceprint.json"
        self._extractor = None
        self._lock = threading.Lock()

    def _prepare(self):
        if os.name == "nt" and sys.version_info < (3, 12, 4):
            raise VerificationUnavailable("Private Windows storage requires Python 3.12.4 or later")
        if os.name == "nt":
            make_directory(self.directory.parent, parents=True)
            try:
                windows_acl.create_private_directory(self.directory)
            except FileExistsError:
                pass
        else:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.directory.is_symlink() or self.directory.is_junction():
            raise VerificationUnavailable("Expected a private speaker verification directory")
        if os.name == "nt":
            if not windows_acl.check_path(self.directory, inherited_ok=True):
                raise VerificationUnavailable("Speaker verification directory must be owner-only")
        else:
            stat = self.directory.stat()
            if stat.st_uid != os.getuid() or stat.st_mode & 0o077:
                raise VerificationUnavailable("Speaker verification directory must be owner-only")

    def _load_locked(self, *, download=False):
        if self._extractor is not None:
            return
        import sherpa_onnx as sherpa

        self._prepare()
        path = self.model
        if download and not path.exists():
            make_directory(path.parent, parents=True)
            _download(path)
        with path.open("rb") as model:
            if hashlib.file_digest(model, "sha256").hexdigest() != SHA256:
                raise VerificationUnavailable("Cached speaker model failed integrity check")
        config = sherpa.SpeakerEmbeddingExtractorConfig(model=str(path), num_threads=1, provider="cpu")
        self._extractor = sherpa.SpeakerEmbeddingExtractor(config)

    def prewarm(self):
        if self._read() is not None:
            with self._lock:
                self._load_locked()

    def _embed(self, samples, download=False):
        try:
            with self._lock:
                self._load_locked(download=download)
                stream = self._extractor.create_stream()
                stream.accept_waveform(RATE, samples)
                stream.input_finished()
                if not self._extractor.is_ready(stream):
                    raise InvalidEnrollment("Too little audio for a speaker embedding")
                return _unit(self._extractor.compute(stream))
        except (VerificationUnavailable, InvalidEnrollment):
            raise
        except Exception as exc:
            raise VerificationUnavailable("Speaker verification backend or pinned model unavailable") from exc

    def _profile_data(self):
        try:
            with self.profile.open("rb") as src:
                if self.profile.is_symlink() or self.directory.is_symlink() or self.directory.is_junction():
                    raise VerificationUnavailable("Expected a private speaker verification profile")
                if os.name == "nt":
                    if not windows_acl.check_open_file(self.profile, src):
                        raise VerificationUnavailable("Speaker verification profile must be owner-only")
                else:
                    stat = os.fstat(src.fileno())
                    if stat.st_uid != os.getuid() or stat.st_mode & 0o077:
                        raise VerificationUnavailable("Speaker verification profile must be owner-only")
                data = src.read(32769)
            record = json.loads(data)
            if len(data) > 32768 or record["model"] != SHA256:
                raise ValueError("Invalid speaker profile")
            return data, record
        except FileNotFoundError:
            if self.profile.is_symlink():
                raise VerificationUnavailable("Broken speaker profile")
            return None
        except (ImportError, OSError, TypeError, ValueError, KeyError, RecursionError) as exc:
            raise VerificationUnavailable("Unreadable speaker profile") from exc

    def profile_digest(self):
        """Identify an owner-installed copy without returning any biometric data."""
        profile = self._profile_data()
        return hashlib.sha256(profile[0]).hexdigest() if profile else None

    def _read(self, profile_sha256=None):
        profile = self._profile_data()
        if profile is None:
            return None
        data, record = profile
        if profile_sha256 is not None and hashlib.sha256(data).hexdigest() != profile_sha256:
            return None
        try:
            return _unit(record["owner"]), _unit(record["bella"])
        except (ImportError, TypeError, ValueError, KeyError) as exc:
            raise VerificationUnavailable("Unreadable speaker profile") from exc

    def status(self):
        return {"enrolled": self._read() is not None}

    def delete(self):
        try:
            self.profile.unlink(missing_ok=True)
        except OSError as exc:
            raise VerificationUnavailable("Could not remove speaker profile") from exc
        return self.status()

    def enroll(self, owner_clips, bella_clips):
        try:
            import numpy as np
        except ImportError as exc:
            raise VerificationUnavailable("Install hearwire[verification] for enrollment") from exc
        groups = []
        for clips in (owner_clips, bella_clips):
            if not isinstance(clips, (list, tuple)) or not 2 <= len(clips) <= 12:
                raise InvalidEnrollment("Provide 2 to 12 WAV clips per speaker")
            try:
                samples = [_wav(raw) for raw in clips]
            except ImportError as exc:
                raise VerificationUnavailable("Install hearwire[verification] for audio decoding") from exc
            if any(_voiced(s) < 1 for s in samples):
                raise InvalidEnrollment("Each clip needs at least one second of audible speech")
            groups.append(samples)
        try:
            vectors = [_unit(np.mean([self._embed(s, download=True) for s in group], axis=0)) for group in groups]
        except ValueError as exc:
            raise InvalidEnrollment("Could not form speaker profile from these clips") from exc
        if vectors[0] @ vectors[1] > 0.50:
            raise InvalidEnrollment("Owner and Bella enrollment recordings sound too similar")
        record = dict(model=SHA256, owner=vectors[0].tolist(), bella=vectors[1].tolist())
        try:
            self._prepare()
            with temporary_directory(self.directory) as stage:
                path = Path(stage) / "profile"
                if os.name == "nt":
                    with windows_acl.create_private_file(path) as out:
                        out.write(json.dumps(record, allow_nan=False).encode("utf8"))
                else:
                    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as out:
                        json.dump(record, out, allow_nan=False)
                os.replace(path, self.profile)
        except OSError as exc:
            raise VerificationUnavailable("Could not save speaker profile") from exc
        return self.status()

    def verify(self, path):
        pair = self._read()
        if pair is None:
            return "off"
        from stt import _decode

        try:
            if Path(path).stat().st_size > MAX_BYTES:
                return "reject"
            samples = _decode(path)
        except ValueError:
            return "reject"
        except (ImportError, OSError, subprocess.TimeoutExpired) as exc:
            raise VerificationUnavailable("Could not decode speaker verification audio") from exc
        return self._score(samples, pair)

    def verify_pcm(self, samples, *, profile_sha256=None):
        """Score the writable PCM buffer and silence skipped frames before transcription."""
        pair = self._read(profile_sha256)
        return "off" if pair is None else self._score(samples, pair, mute_quiet=True)

    def _score(self, samples, pair, *, mute_quiet=False):
        import numpy as np

        if (samples.ndim != 1 or samples.dtype != np.float32 or len(samples) > MAX_SECONDS * RATE
                or not np.isfinite(samples).all() or np.any(np.abs(samples) > 2)):
            return "reject"

        # Keep active 20 ms frames, including speech separated by long pauses. Use a
        # fixed floor so a loud earlier phrase cannot mask a quieter later window.
        frames = np.pad(samples, (0, -len(samples) % 320)).reshape(-1, 320)
        voiced = frames.std(axis=1) >= 0.003
        active = frames[voiced].reshape(-1)
        if len(active) < RATE // 5:
            return "reject"
        window = 2 * RATE
        last = max(0, len(active) - window)
        starts = list(range(0, last, window // 2)) + [last]
        verdict = "pass"
        for start in starts:
            segment = active[start:start + window]
            try:
                embedding = self._embed(segment)
            except InvalidEnrollment:
                return "reject"
            tier = _tier(embedding @ pair[0], embedding @ pair[1], len(segment) / RATE)
            if tier == "reject":
                return tier
            if tier == "borderline":
                verdict = tier
        if mute_quiet:
            frames[~voiced] = 0
            samples[:] = frames.ravel()[:len(samples)]
        return verdict
