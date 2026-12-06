"""Desktop wake consent, microphone lifecycle, and bounded in-memory capture."""
from collections import deque
from dataclasses import dataclass
import hmac
import json
from math import gcd
import os
from pathlib import Path
import re
import stat
import sys
import time
import uuid

from desktop.windows.capture import Microphone, ReplyVAD
from hook_storage import atomic_writer
from hub_store import make_directory, temporary_directory
from settings_lock import settings_lock
from wake_model import FRAME, KEYWORDS, RATE, Spotter

THRESHOLD = 0.25
PRE_WAKE_FRAMES = 64      # 2.048 seconds, only available to the local verifier
MIC_QUEUE_FRAMES = 8
CAPTURE_LIMIT_S = 30
ECHO_TAIL_S = 0.3
MAC_PERMISSION = ("Microphone access has not been granted. Open System Settings > Privacy & Security > "
                  "Microphone, enable Terminal or the app running Hearwire, then restart wake listening. "
                  "If macOS shows a microphone prompt, choose Allow to enable wake listening.")


def directory(root):
    return Path(root) / "models" / "wake"


def private_consent_read(path):
    import windows_acl

    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("Unexpected wake consent file")
    with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if os.name == "nt":
            private = windows_acl.check_open_file(path, stream, owner_only=True)
        else:
            private = (stat.S_ISREG(opened.st_mode) and opened.st_uid == os.getuid()
                       and stat.S_IMODE(opened.st_mode) == 0o600)
        if not private:
            raise ValueError("Wake consent needs an owner-only file")
        return stream.read(1024)


def private_consent_write(path, text):
    import windows_acl

    with temporary_directory(path.parent) as folder:
        stage = Path(folder) / "grant"
        if os.name == "nt":
            stream = windows_acl.create_private_file(stage, owner_only=True)
        else:
            stream = os.fdopen(os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")
        with stream:
            stream.write(text.encode("ascii"))
        os.replace(stage, path)


def grant(root):
    try:
        folder = directory(root)
        data = json.loads(private_consent_read(folder / "consent.json"))
        if data.get("wake_word") is True:
            token = data.get("id")
            if isinstance(token, str) and re.fullmatch("[0-9a-f]{32}", token):
                expected = private_consent_read(folder / "consent.key")
                if hmac.compare_digest(expected, token.encode("ascii")):
                    return token
    except (OSError, ValueError, AttributeError):
        pass
    return None


def save_grant(root, enabled, *, expected=None):
    path = directory(root) / "consent.json"
    if not enabled and not path.parent.is_dir():
        return
    make_directory(path.parent, parents=True)
    request = path.with_name("enabling")
    with settings_lock(path):
        if enabled:
            if expected is not None:
                try:
                    if request.read_text(encoding="ascii") != expected:
                        return False
                except FileNotFoundError:
                    return False
            token = uuid.uuid4().hex
            private_consent_write(path.with_name("consent.key"), token)
            private_consent_write(path, json.dumps(dict(wake_word=True, id=token)))
            request.unlink(missing_ok=True)
        elif expected is None or grant(root) == expected:
            request.unlink(missing_ok=True)
            path.unlink(missing_ok=True)
            path.with_name("consent.key").unlink(missing_ok=True)
        os.utime(path.parent)
    return True


def request_grant(root):
    path = directory(root) / "consent.json"
    make_directory(path.parent, parents=True)
    token = uuid.uuid4().hex
    with settings_lock(path):
        with atomic_writer(path.with_name("enabling")) as out:
            out.write(token)
    return token


@dataclass(frozen=True)
class Options:
    phrases: tuple = ("Hey Bella",)
    threshold: float = THRESHOLD
    requires_owner: bool = False
    timeout: float = 5.0
    device: object = None

    @classmethod
    def from_settings(cls, settings):
        phrases = settings.get("wake_phrases", ["Hey Bella"])
        threshold = settings.get("wake_sensitivity", THRESHOLD)
        timeout = settings.get("wake_timeout_s", 5.0)
        owner = settings.get("wake_requires_owner_voice", False)
        if (not isinstance(phrases, list) or not 1 <= len(phrases) <= len(KEYWORDS)
                or any(not isinstance(p, str) or p not in KEYWORDS for p in phrases)
                or len(set(phrases)) != len(phrases)):
            raise ValueError("wake_phrases must list Hey Bella, Bella, or Hearwire")
        if type(threshold) not in (int, float) or not 0 < threshold < 1:
            raise ValueError("wake_sensitivity must be a probability between 0 and 1 (lower is more sensitive)")
        if type(timeout) not in (int, float) or not 1 <= timeout <= 12:
            raise ValueError("wake_timeout_s must be between 1 and 12 seconds")
        if type(owner) is not bool:
            raise ValueError("wake_requires_owner_voice must be true or false")
        device = settings.get("wake_input_device", settings.get("listener_device"))
        if device is not None and not (type(device) is int and device >= 0
                                       or isinstance(device, str) and device.strip()):
            raise ValueError("wake_input_device must be an input device name or index")
        return cls(tuple(phrases), threshold, owner, timeout, device)


def owner_required(options, verifier):
    # An enrolled voiceprint always applies. Explicit true also prevents
    # processing while an expected enrollment is missing.
    enrolled = verifier.status()["enrolled"]
    return enrolled or options.requires_owner, enrolled


def status(root, user_root, options=None):
    token = grant(root)
    enabled = token is not None
    record = {}
    folder = directory(root)
    try:
        data = json.loads((folder / "status.json").read_text(encoding="utf8"))
        if isinstance(data, dict):
            record = data
    except (OSError, ValueError):
        pass
    mic_open = False
    if record.get("mic_open") is True:
        try:
            with settings_lock(folder / "runner"):
                pass  # The old process exited and its microphone is closed.
        except FileExistsError:
            mic_open = True
        except OSError:
            pass
    detail = "Wake off · microphone closing" if mic_open else "Wake off · microphone closed"
    consent = folder / "consent.json"
    if not enabled and (consent.exists() or consent.is_symlink()):
        detail += ". Wake consent could not be verified. Re-enable from the local terminal or tray."
    if enabled:
        detail = ("Wake on · microphone open for wake name" if mic_open
                  else "Wake on · microphone closed")
        if record.get("grant") == token and isinstance(record.get("error"), str) and record["error"]:
            detail += ". " + record["error"]
        if (not mic_open and record.get("grant") == token
                and isinstance(record.get("pause_reason"), str) and record["pause_reason"]):
            detail += ". " + record["pause_reason"]
    from speaker_verification import SpeakerVerification, VerificationUnavailable

    try:
        required, enrolled = owner_required(options or Options(), SpeakerVerification(user_root))
        voice = ("Owner voice required" if enrolled else "Owner voice required · enrollment missing"
                 if required else "No local voiceprint · anyone in the room can use the wake name. "
                 "Wake commands will wait for your confirmation")
    except VerificationUnavailable:
        voice = "Local voiceprint unreadable · wake commands are blocked"
    return dict(enabled=enabled, mic_open=mic_open, detail=detail, voice=voice)


def blocked(root, user_root):
    """Local flags plus the hub's existing selection state, with no network reads."""
    if any((root / flag).exists() for flag in ("speaking", "off", "listen-off", "muted")):
        return True
    if (user_root / "tts-off").exists() or (user_root / "muted").exists():
        return True
    if any((root / "spool").glob("*.json")):
        return True
    try:
        hold = json.loads((root / "hold").read_text(encoding="utf8"))
        if hold.get("on") is True and float(hold.get("until", 0)) > time.time():
            return True
    except FileNotFoundError:
        pass
    except (ValueError, TypeError, AttributeError):
        return True
    try:
        return time.time() - (root / "listener-heartbeat").stat().st_mtime < 10
    except FileNotFoundError:
        return False


def input_format(rate):
    multiple = rate // gcd(rate, RATE)
    return multiple * max(1, round(rate * FRAME / RATE / multiple))


class FrameAdapter:
    """Convert bounded native-rate blocks to 16 kHz, 512-sample PCM frames."""
    def __init__(self, rate, channels=1):
        import numpy as np

        self.np = np
        self.channels = channels
        factor = gcd(rate, RATE)
        self.up, self.down = RATE // factor, rate // factor
        self.carry = b""
        if self.up != self.down:
            from scipy.signal import firwin, resample_poly

            self.resample = resample_poly
            ratio = max(self.up, self.down)
            self.filter = firwin(20 * ratio + 1, 1 / ratio, window=("kaiser", 5)).astype(np.float32)

    def feed(self, data):
        if self.up != self.down or self.channels != 1:
            samples = self.np.frombuffer(data, "<i2").astype(self.np.float32)
            if self.channels != 1:
                samples = samples.reshape(-1, self.channels).mean(axis=1)
            if self.up != self.down:
                samples = self.resample(samples, self.up, self.down, window=self.filter, padtype="line")
            data = self.np.clip(samples, -32768, 32767).astype("<i2").tobytes()
        data = self.carry + data
        n = len(data) // (2 * FRAME) * (2 * FRAME)
        self.carry = data[n:]
        return [data[i:i + 2 * FRAME] for i in range(0, n, 2 * FRAME)]


def mac_permission():
    if sys.platform != "darwin":
        return 3
    import ctypes as c

    av = c.CDLL("/System/Library/Frameworks/AVFoundation.framework/AVFoundation")
    objc = c.CDLL("/usr/lib/libobjc.A.dylib")
    cls, sel = objc.objc_getClass, objc.sel_registerName
    for function in (cls, sel):
        function.argtypes = [c.c_char_p]
        function.restype = c.c_void_p
    send = objc.objc_msgSend
    send.argtypes = [c.c_void_p, c.c_void_p, c.c_void_p]
    send.restype = c.c_long
    audio = c.c_void_p.in_dll(av, "AVMediaTypeAudio")
    return send(cls(b"AVCaptureDevice"), sel(b"authorizationStatusForMediaType:"), audio)


def select_input(sd, device, platform):
    apis = sd.query_hostapis()
    preferred = {"win32": ("Windows WASAPI",), "darwin": ("Core Audio", "CoreAudio"),
                 "linux": ("PipeWire", "PulseAudio")}.get(platform, ())
    indexes = [i for i, api in enumerate(apis) if api["name"] in preferred]
    if not indexes:
        if platform in ("win32", "darwin"):
            raise ValueError(f"Wake input needs {preferred[0]}, which PortAudio did not report.")
        return device, sd.query_devices(device, kind="input"), None
    if device is None:
        index = next((apis[i]["default_input_device"] for i in indexes
                      if apis[i]["default_input_device"] >= 0), -1)
    elif type(device) is int:
        index = device
    else:
        choices = [(i, d) for i, d in enumerate(sd.query_devices())
                   if d["hostapi"] in indexes and d["max_input_channels"] > 0]
        exact = [i for i, d in choices if device.casefold() == d["name"].casefold()]
        matches = exact or [i for i, d in choices if device.casefold() in d["name"].casefold()]
        if len(matches) != 1:
            raise ValueError(f"Wake input {device!r} needs one matching {preferred[0]} capture device.")
        index = matches[0]
    if index < 0:
        raise ValueError(f"{preferred[0]} reported no system default capture device.")
    info = sd.query_devices(index)
    if info["hostapi"] not in indexes or info["max_input_channels"] <= 0:
        raise ValueError(f"Wake input {info['name'] or index!r} has no capture channels through {preferred[0]}.")
    extra = sd.WasapiSettings(exclusive=False) if platform == "win32" else None
    return index, info, extra


class WakeMicrophone:
    def __init__(self, device):
        import sounddevice as sd

        if mac_permission() in (1, 2):
            raise PermissionError(MAC_PERMISSION)
        try:
            device, info, extra = select_input(sd, device, sys.platform)
        except sd.PortAudioError as exc:
            raise ValueError(f"Cannot select wake input {device!r}: {exc}") from exc
        rate = round(info["default_samplerate"])
        if not 8000 <= rate <= 96000 or rate // gcd(rate, RATE) > 1000:
            raise ValueError(f"Wake input {info['name']!r} uses an unsupported sample rate ({rate} Hz).")
        channels = 1
        try:
            try:
                sd.check_input_settings(device=device, channels=1, samplerate=rate, dtype="int16",
                                        extra_settings=extra)
            except sd.PortAudioError:
                if info["max_input_channels"] < 2:
                    raise
                channels = 2
            self.adapter = FrameAdapter(rate, channels)
            self.mic = Microphone(device=device, rate=rate, blocksize=input_format(rate),
                                  channels=channels, max_frames=MIC_QUEUE_FRAMES, extra_settings=extra)
        except sd.PortAudioError as exc:
            if mac_permission() != 3:
                raise PermissionError(MAC_PERMISSION) from exc
            raise ValueError(f"Cannot open wake input {info['name'] or device!r} at {rate} Hz: {exc}") from exc
        try:
            if mac_permission() != 3:
                raise PermissionError(MAC_PERMISSION)
        except Exception:
            self.close()
            raise

    def drain(self):
        return [frame for block in self.mic.drain() for frame in self.adapter.feed(block)]

    def discard(self, active):
        self.mic.discard(active)
        self.adapter.carry = b""

    def close(self):
        self.adapter.carry = b""
        self.mic.close()


def listening_cue():
    if sys.platform == "win32":
        from desktop.windows.capture import cue

        cue(True)
        return
    import numpy as np
    import sounddevice as sd

    rate = round(sd.query_devices(kind="output")["default_samplerate"])
    n = round(0.08 * rate)
    t = np.arange(n) / rate
    envelope = np.sin(np.pi * np.arange(n) / n) ** 2
    tone = (0.12 * envelope * np.sin(2 * np.pi * 880 * t)).astype("float32")
    with sd.RawOutputStream(samplerate=rate, channels=1, dtype="float32") as output:
        output.write(tone.tobytes())


@dataclass
class Utterance:
    phrase: bytes
    frames: list
    continuous: bool = False


class Capture:
    """The pre-wake ring and command capture have separate data paths."""
    def __init__(self, detector, options, *, vad=ReplyVAD, cue=listening_cue, clock=time.monotonic):
        self.detector, self.options = detector, options
        self.make_vad, self.cue, self.clock = vad, cue, clock
        self.ring = deque(maxlen=PRE_WAKE_FRAMES)
        self.guard = self.clock() + ECHO_TAIL_S
        self.vad = None
        self.preparing = None
        self.phrase = b""
        self.detected = False
        self.started = False
        self.continuous = False
        self.fallback = True
        self.trailing = deque(maxlen=96)
        self.detector.reset()

    def poll(self, mic):
        self.detected = False
        frames = mic.drain()
        now = self.clock()
        if now < self.guard:
            return None
        if self.vad and now >= self.deadline:
            return Utterance(self.phrase, self.vad.frames, self.continuous)
        if self.trailing and self.vad:
            frames = list(self.trailing) + frames
            self.trailing.clear()
        for index, frame in enumerate(frames):
            if self.vad:
                self.vad.feed(frame)
                if self.vad.started and not self.started:
                    self.started = True
                    self.deadline = now + CAPTURE_LIMIT_S
                if self.vad.finished:
                    return Utterance(self.phrase, self.vad.frames, self.continuous)
                continue
            self.ring.append(frame)
            hit = self.detector.feed(frame)
            if hit:
                self.detected = True
                self.phrase = b"".join(self.ring)
                after_keyword = getattr(self.detector, "after_keyword", None)
                if after_keyword:
                    self.trailing.extend(after_keyword(self.ring, hit[0]))
                self.trailing.extend(frames[index + 1:])
                self.ring.clear()
                self.detector.reset()
                # Check consent and speaking again before starting post-wake VAD.
                break
        return None

    def prepare(self, fallback=True):
        vad = self.make_vad()
        if fallback:
            self.cue()
        return vad

    def begin(self, mic):
        self.vad = self.preparing.result()
        self.preparing = None
        now = self.clock()
        self.continuous = not self.fallback
        if self.fallback:
            self.trailing.clear()
            mic.discard(False)
            self.guard = now + 0.12
            self.deadline = self.guard + self.options.timeout
        else:
            self.deadline = now + 0.42


class Monitor:
    """Drive the shared capture from a tray or terminal's existing event loop."""
    def __init__(self, root, options, executor, notice, *, microphone=WakeMicrophone, capture=Capture):
        self.root, self.options = root, options
        self.folder = directory(root)
        self.executor, self.notice = executor, notice
        self.open_mic, self.make_capture = microphone, capture
        self.token = self.loading = self.detector = None
        self.ack = None
        self.mic = self.capture = self.lease = None
        self.error = ""
        self.pause_reason = ""
        self.retry = 0

    def _status(self):
        with atomic_writer(self.folder / "status.json") as out:
            json.dump(dict(grant=self.token, mic_open=self.mic is not None, error=self.error,
                           pause_reason=self.pause_reason), out)

    def report_pause(self, reason):
        from t3_text import clean

        reason = clean(reason, 200) if isinstance(reason, str) else ""
        if reason != self.pause_reason:
            self.pause_reason = reason
            if self.token:
                try:
                    self._status()
                except OSError:
                    pass

    def close(self):
        if not self.lease:
            return
        try:
            if self.mic is not None:
                self.mic.close()
        except Exception:
            self.error = "The audio driver reported an error while closing the wake microphone."
            self.notice(self.error)
        finally:
            if self.capture and self.capture.preparing:
                self.capture.preparing.cancel()
            self.mic = self.capture = None
            try:
                if self.detector is not None:
                    self.detector.reset()
                self._status()
            except OSError:
                pass
            finally:
                self.lease.__exit__(None, None, None)
                self.lease = None

    def _open(self):
        lease = settings_lock(self.folder / "runner")
        lease.__enter__()
        self.lease = lease
        self._status()
        if grant(self.root) != self.token:
            self.close()
            return
        self.mic = self.open_mic(self.options.device)
        self.capture = self.make_capture(self.detector, self.options)
        self._status()

    def tick(self, allowed):
        token = grant(self.root)
        if token != self.token:
            self.close()
            if self.loading:
                self.loading.cancel()
            self.token, self.loading, self.detector = token, None, None
            self.error, self.pause_reason, self.retry = "", "", 0
        if not token or not allowed():
            self.close()
            return None
        if time.monotonic() < self.retry:
            return None
        try:
            if self.ack:
                if not self.ack.done():
                    return None
                self.ack = None
            if self.detector is None:
                if self.loading is None:
                    self.loading = self.executor.submit(Spotter, self.folder, self.options.phrases,
                                                        self.options.threshold)
                if not self.loading.done():
                    return None
                self.detector = self.loading.result()
            if self.mic is None:
                self.error = ""
                self._open()
                if self.mic is None:
                    return None
            if self.capture.preparing:
                if not self.capture.fallback:
                    self.capture.trailing.extend(self.mic.drain())
                if self.capture.preparing.done():
                    self.capture.begin(self.mic)
                return None
            clip = self.capture.poll(self.mic)
            if not allowed() or grant(self.root) != token:
                self.close()
                return None
            if clip is not None:
                if clip.continuous and not clip.frames:
                    self.mic.discard(True)
                    self.capture.fallback = True
                    self.capture.preparing = self.executor.submit(self.capture.prepare)
                else:
                    cue = self.capture.cue
                    self.close()
                    if clip.frames:
                        if clip.continuous:
                            # Output after input has closed so the cue cannot
                            # be mixed into the command on a shared device.
                            self.ack = self.executor.submit(cue)
                        return token, clip
            elif self.capture.detected:
                self.capture.fallback = False
                self.capture.preparing = self.executor.submit(self.capture.prepare, False)
        except FileExistsError:
            self.retry = time.monotonic() + 1
        except Exception as exc:
            if isinstance(exc, (ValueError, PermissionError)):
                self.error = str(exc)
            elif isinstance(exc, ImportError):
                self.error = "Install Hearwire's verification and dictation extras to use wake."
            else:
                self.error = "Wake microphone or detector unavailable. Check the input device and microphone access."
            if self.lease:
                self.close()
            else:
                try:
                    self._status()
                except OSError:
                    pass
            self.notice(self.error)
            self.retry = time.monotonic() + 5
        return None
