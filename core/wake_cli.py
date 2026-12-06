"""Local wake controls and the shared post-detection talk-back path."""
from concurrent.futures import ThreadPoolExecutor
from importlib.util import find_spec
import json
import os
from pathlib import Path
import queue
import shutil
import sys
import threading
import time
import uuid

import wake
import wake_model


def options():
    from hook.routing import load, local

    settings, _, _, _, error = load(path=local)
    if error and not settings:
        raise ValueError(error)
    return wake.Options.from_settings(settings)


def on(root, announce):
    options()
    warning = voice_warning()
    if warning:
        announce(warning)
    if find_spec("faster_whisper") is None:
        raise ValueError("Install the Hearwire dictation extra before enabling wake.")
    try:
        wake_model.load_sherpa()
    except (ImportError, OSError) as exc:
        raise ValueError("Install Hearwire's pinned verification extra before enabling wake.") from exc
    request = wake.request_grant(root)
    wake_model.install(wake.directory(root), announce)
    if not wake.save_grant(root, True, expected=request):
        raise ValueError("Wake enable was superseded by a newer local action.")


def status(root):
    try:
        configured = options()
    except ValueError as exc:
        result = wake.status(root, profile_root())
        result["detail"] += ". " + str(exc)
        return result
    from hook import routing

    configured_remote, paired = tray_configuration()
    note = layout(routing, paired is not None)
    if configured_remote and paired is None and not routing.host:
        note = "Wake routing unavailable. Pair this desktop with its configured hub or configure an SSH relay."
    return dict(wake.status(root, profile_root(), configured), route=note)


def tray_configuration():
    if sys.platform != "win32":
        return False, None
    from desktop.windows.backend import load_settings, load_token, make_backend

    override = os.environ.get("HEARWIRE_DISCOVERY_HOME")
    appdata = Path(override) / "AppData" / "Local" if override else os.environ.get("LOCALAPPDATA")
    if not appdata:
        return False, None
    config = Path(appdata) / "Hearwire" / "tray.json"
    try:
        settings = load_settings(config)
        if not (settings.get("url") or settings.get("hub_url")) or settings.get("mode") == "local":
            return False, None
        backend = make_backend(dict(settings, mode="remote"), load_token(config), "", config.parent)
        return True, backend if backend.voice_enabled else None
    except (OSError, ValueError, RuntimeError):
        return True, None


def layout(routing, paired=False):
    if paired:
        return "Paired desktop hub API"
    if routing.error:
        return "Wake routing unavailable. " + routing.error
    if routing.host:
        if not shutil.which("ssh"):
            return "Wake routing unavailable. Configure a paired desktop token or install the configured SSH client."
        return "Restricted SSH relay" if routing.settings.get("hub_locked_down") is True else "Legacy SSH relay"
    if routing.settings.get("hub_serve"):
        return "Local hub"
    return "Standalone local agents"


def profile_root():
    return Path(os.environ.get("HEARWIRE_DISCOVERY_HOME") or Path.home()) / ".hearwire"


def voice_warning():
    from speaker_verification import SpeakerVerification, VerificationUnavailable

    try:
        if SpeakerVerification(profile_root()).status()["enrolled"]:
            return ""
    except VerificationUnavailable:
        return "The local voiceprint could not be read. Wake commands require verification before delivery."
    return "No owner voiceprint is enrolled on this desktop. Wake commands will wait for your confirmation."


def speaking_elsewhere(state, device):
    """Selection is the conservative playback gate on hubs without speaking events."""
    speaking = state.get("speaking")
    if state.get("muted") is True or speaking is True:
        return True
    if isinstance(speaking, dict) and speaking.get("active") is True:
        until = speaking.get("until")
        return type(until) not in (int, float) or until > time.time()
    return "speaking" not in state and state.get("speaker") not in (None, "", "unassigned", device)


def local_state(root):
    from wake_remote import playback_status

    return playback_status(root, {"op": "state"})


class PlaybackWatch:
    """Refresh a hub client's read-only playback state outside the audio loop."""
    def __init__(self, backend, executor):
        self.remote = getattr(backend, "remote_wake", False)
        self.backend, self.executor = backend, executor
        self.future = None
        self.next_poll = self.expires = 0
        self.started = self.observed_playback = -1
        self.state = {}
        self.reason = ""

    def note_playback(self):
        self.observed_playback = time.monotonic()
        self.expires = 0
        self.next_poll = 0

    def quiet(self, device):
        from wake_remote import PLAYBACK_POLL_S

        if not self.remote:
            return True
        now = time.monotonic()
        if self.future and self.future.done():
            self.expires = 0
            try:
                state = self.future.result()
                from desktop.windows.presentation import plain

                self.reason = plain(state.get("reason"), 200)
                fresh_for = state.get("fresh_for")
                if (self.started > self.observed_playback and type(state.get("speaking")) is bool
                        and type(state.get("muted")) is bool and type(fresh_for) in (int, float)
                        and fresh_for > 0):
                    self.state, self.expires = state, self.started + min(5, fresh_for)
            except Exception:
                self.reason = "Waiting for hub playback monitoring"
            self.future = None
        if not self.future and now >= self.next_poll:
            self.started = now
            self.future = self.executor.submit(self.backend.playback_status)
            self.next_poll = now + PLAYBACK_POLL_S
        return now < self.expires and not speaking_elsewhere(self.state, device)


class Standalone:
    def __init__(self, root, device):
        self.root, self.device = root, device

    def _live(self):
        import hub_store
        import talkback

        return sorted((s for s in hub_store.compact_sessions(self.root).values()
                       if s["origin"] == self.device and time.time() - s["at"] <= talkback.LIVE_S),
                      key=lambda s: -s["at"])

    def tell(self, target, message, language=None, *, confirmed=False):
        import hub_store
        import router_language
        import talkback

        if router_language.has_controls(message) or confirmed is not True:
            raise ValueError("Confirm this voice message before sending.")
        session = next((s for s in self._live() if s["thread"] == target["thread"]
                        and s["origin"] == target["origin"] and talkback.route_kind(s)), None)
        if session is None:
            raise ValueError("Local wake recipient is no longer live.")
        record = talkback.record_for(session, message, via="voice")
        record.update(mic=self.device, language=language)
        result = talkback.handle(record, self.device) or {"status": "failed"}
        hub_store.talk(self.root, "log", json.dumps(dict(record, result=result)))
        return result


def backend_for(routing, *, paired=None, home=None):
    from desktop.windows.backend import LocalBackend, RemoteBackend
    from wake_remote import Client

    if isinstance(paired, RemoteBackend) and paired.voice_enabled:
        return Client(routing, paired)
    if routing.error:
        raise ValueError(layout(routing))
    if routing.host:
        if not shutil.which("ssh"):
            raise ValueError(layout(routing))
        return Client(routing)
    root = (home or profile_root().parent) / routing.directory
    if routing.settings.get("hub_serve") or isinstance(paired, LocalBackend):
        from hook.routing import hub_speaker

        device = routing.device if hub_speaker(routing.settings) else routing.settings.get("machine") or routing.device
        return LocalBackend(root, device, None, None)
    return Standalone(root, routing.device)


def playback_state(backend):
    from desktop.windows.backend import LocalBackend

    if isinstance(backend, LocalBackend):
        return local_state(backend.root)
    return {}

def retain_command(root, frames, settings, key):
    """Honor the existing opt-in audio retention policy for command audio only."""
    from desktop.windows.capture import pcm_wav
    from hook_storage import atomic_writer
    from hub_store import make_directory
    from listener import _prune_audio_dir

    folder = root / "inbox" / "audio"
    make_directory(folder, parents=True)
    with atomic_writer(folder / f"{time.time_ns()}-wake-{key}.wav", "wb") as out:
        out.write(pcm_wav(frames))
    _prune_audio_dir(folder, settings["keep_audio_max_mb"], settings["keep_audio_max_age_days"])


class Processor:
    """Post-wake audio stays local. Only a talk-back draft can reach delivery."""
    def __init__(self, root, backend, options, *, verifier=None, decoder=None):
        from speaker_verification import SpeakerVerification

        self.root, self.backend, self.options = root, backend, options
        self.verifier = verifier if verifier is not None else SpeakerVerification(profile_root())
        self.decoder = decoder

    def identity(self):
        try:
            info = self.verifier.profile.lstat()
            return info.st_ino, info.st_mtime_ns, info.st_size
        except FileNotFoundError:
            return None

    def process(self, token, clip, allowed):
        import numpy as np
        import hub_store
        import router_language
        import talkback
        from desktop.windows.backend import LocalBackend
        from wake_remote import auto_send_enabled, can_auto_send, hold_active, hub_speaking, set_hold
        from listener import cfg, HALLUCINATIONS
        from speaker_verification import VerificationUnavailable
        from stt import SpeechToText, ModelUnavailable, options

        if not allowed():
            return {}
        settings = cfg()
        remote = getattr(self.backend, "remote_wake", False)
        main = isinstance(self.backend, LocalBackend)
        if main and hub_speaking(self.backend.root):
            return {}
        command = np.frombuffer(b"".join(clip.frames), "<i2").astype(np.float32) / 32768
        try:
            required, enrolled = wake.owner_required(self.options, self.verifier)
            profile = self.verifier.profile_digest() if remote else None
            verification = "off"
            if required:
                if not enrolled:
                    raise VerificationUnavailable("Enroll a local voiceprint or change wake_requires_owner_voice.")
                phrase = np.frombuffer(clip.phrase, "<i2").astype(np.float32) / 32768
                claim = {"profile_sha256": profile} if remote else {}
                verdicts = (self.verifier.verify_pcm(phrase, **claim), self.verifier.verify_pcm(command, **claim))
                verification = ("reject" if any(v not in ("pass", "borderline") for v in verdicts)
                                else "borderline" if "borderline" in verdicts else "pass")
        except VerificationUnavailable as exc:
            raise ValueError("Local speaker verification is unavailable. Check the voiceprint and pinned model.") from exc
        if main and verification in ("reject", "borderline") and allowed():
            set_hold(self.backend.root, self.backend.device)
        if verification == "reject" and remote:
            return self.backend.suggest("", "en", False, verification, profile) if allowed() else {}
        if verification == "reject":
            result = dict(talkback.suggest("", []), verdict="rejected_speaker", verification="reject")
        else:
            if not allowed():
                return {}
            sessions = [] if remote else self.backend._live()
            names = sorted({n for s in sessions for n in (s.get("nick"), s.get("title")) if n})[:30]
            if self.decoder is None:
                self.decoder = SpeechToText(model=settings.get("stt_model", "small.en"),
                                            language=settings.get("language", "en"),
                                            detect=settings.get("stt_language_detection", False),
                                            **options(settings))
            try:
                text, language, uncertain = self.decoder.transcribe_for_review(command, names)
            except ModelUnavailable as exc:
                raise ValueError("Install the local speech-to-text model before using wake.") from exc
            if not allowed():
                return {}
            if main and hub_speaking(self.backend.root):
                return {}
            controls = router_language.has_controls(text)
            text = router_language.strip_controls(text)
            words = " ".join(talkback.words(text))
            if words == "stop listening":
                if not controls:
                    wake.save_grant(self.root, False, expected=token)
                return {}
            if (words in {"cancel", "never mind", "ignore", "nothing"}
                    or text.strip(" .,!?").lower() in HALLUCINATIONS):
                text = ""
            # Use the existing suggestion and its risk classifier. Local voice
            # controls, permission cards and replay have no wake dispatch path.
            if remote:
                self.backend.check_profile(profile)
                if not allowed():
                    return {}
                result = self.backend.suggest(text, language, uncertain or controls, verification, profile)
                if result["transcript"] and settings["keep_audio"] is True and allowed():
                    try:
                        retain_command(self.root, clip.frames, settings, uuid.uuid4().hex)
                    except OSError:
                        pass
                return result
            result = talkback.suggest(text, sessions)
            result.update(verification=verification, language=language, owner_enrolled=enrolled,
                          auto_send_voice=main and auto_send_enabled(),
                          risky=(result["risky"] or uncertain or controls or verification == "borderline"
                                 or (main and hold_active(self.backend.root, self.backend.device))
                                 or talkback.risky(result["message"], language)))
            result["wake_auto_send"] = can_auto_send(result, auto_send_voice=result["auto_send_voice"])
            for field in ("candidates", "sessions"):
                for item in result[field]:
                    item["via"] = "voice"
        if allowed():
            key = uuid.uuid4().hex
            hub_store.make_directory(self.backend.root, parents=True)
            hub_store.talk(self.backend.root, "log", json.dumps(dict(
                id=key, mic=self.backend.device, transcript=result["transcript"][:4000],
                verdict=result["verdict"], candidates=[c["label"] for c in result["candidates"]][:5],
                verification=result["verification"])))
            if result["transcript"] and settings["keep_audio"] is True and allowed():
                try:
                    retain_command(self.root, clip.frames, settings, key)
                except OSError:
                    pass
            return result
        return {}


def offer(talk, processor, root, hit):
    from desktop.windows.backend import LocalBackend
    from wake_remote import hub_speaking

    token, clip = hit
    try:
        profile = processor.identity()
    except OSError:
        talk.notice("Local voiceprint cannot be read. Wake command discarded.")
        return

    def allowed():
        try:
            return wake.grant(root) == token and processor.identity() == profile
        except OSError:
            return False

    def send(target, draft, *, confirmed=False, receipt_key=None, cancellation=None):
        backend = processor.backend
        kwargs = {}
        if isinstance(backend, LocalBackend):
            if hub_speaking(backend.root):
                raise ValueError("Hearwire playback is active. Try again when it is quiet.")
            kwargs["wake_draft"] = draft
        if receipt_key:
            kwargs["receipt_key"] = receipt_key
        if cancellation is not None:
            kwargs["cancellation"] = cancellation
        return backend.tell(target, draft["message"], draft.get("language"), confirmed=confirmed, **kwargs)

    talk.offer_wake(lambda active: processor.process(token, clip, active), allowed, send=send,
                    receipts=getattr(processor.backend, "api", None))


def run(root, routing):
    from desktop.windows.talk import Talk

    if not wake.grant(root):
        raise ValueError("Enable wake first with hearwire wake on.")
    if not sys.stdin.isatty():
        raise ValueError("Run wake in a terminal so voice drafts can be reviewed there.")
    config = options()
    configured_remote, paired = tray_configuration()
    if configured_remote and not paired and not routing.host:
        raise ValueError("Wake routing unavailable. Pair this desktop with its configured hub or configure SSH.")
    backend = backend_for(routing, paired=paired)
    device = getattr(backend, "device", routing.device)
    processor = Processor(root, backend, config)
    keys = queue.Queue(maxsize=1)

    def terminal_input():
        for line in sys.stdin:
            keys.put(line.strip())

    threading.Thread(target=terminal_input, daemon=True).start()

    def echo(result, automatic):
        if not result:
            return
        print(result["message"], flush=True)
        for index, target in enumerate(result["candidates"], 1):
            print(f"  {index}. {target['label']}", flush=True)
        print("Sending in two seconds. Type cancel to discard." if automatic else
              "Type a recipient number to send, or cancel to discard.", flush=True)

    def notice(text):
        print(text, flush=True)

    def delivery_changed(phase):
        notice({
            "sending": "Sending…",
            "unknown": "Delivery unconfirmed. Check the agent before typing resend and the recipient number.",
            "refused": "Delivery refused. Type a recipient number to retry, or cancel.",
            "recipient-unavailable": "Recipient unavailable. Type another recipient number, or cancel.",
        }[phase])

    talk = Talk(backend, device=device, speaker_status=lambda: (True, False),
                notice=notice, echo=echo, recording=lambda _: None, delivery_changed=delivery_changed)
    with ThreadPoolExecutor(max_workers=2) as loader:
        monitor = wake.Monitor(root, config, loader, notice)
        playback = PlaybackWatch(backend, loader)

        def allowed():
            try:
                state = playback_state(backend)
                quiet = playback.quiet(device)
                monitor.report_pause(playback.reason if playback.remote else state.get("reason", ""))
                return (not wake.blocked(root, profile_root())
                        and not speaking_elsewhere(state, device)
                        and quiet
                        and not any((talk.pending, talk.draft, talk.delivering)))
            except OSError:
                return False

        notice("Wake enabled. The microphone opens when Bella is quiet. Ctrl+C closes it.")
        try:
            was_open = False
            while wake.grant(root):
                try:
                    key = keys.get_nowait()
                except queue.Empty:
                    key = ""
                if key == "cancel":
                    monitor.close()
                    talk.cancel()
                elif talk.draft and key.isdecimal() and len(key) <= 2:
                    talk.send(int(key) - 1, confirmed=True)
                elif talk.draft and talk.delivery_phase == "unknown" and key.startswith("resend "):
                    index = key.removeprefix("resend ")
                    if index.isdecimal() and len(index) <= 2:
                        recipient = int(index) - 1
                        same = talk.can_retry_delivery(recipient)
                        talk.send(recipient, confirmed=True, resend=not same, retry_same=same)
                talk.tick(False)
                hit = monitor.tick(allowed)
                if hit:
                    offer(talk, processor, root, hit)
                mic_open = monitor.mic is not None
                if mic_open != was_open:
                    notice("Microphone open for wake name." if mic_open else "Wake microphone closed.")
                    was_open = mic_open
                time.sleep(0.025)
        except KeyboardInterrupt:
            pass
        finally:
            monitor.close()
            talk.close()
            notice("Wake microphone closed.")


def arguments(commands):
    wake_parser = commands.add_parser("wake", help="Local desktop wake-name settings and microphone status")
    modes = wake_parser.add_subparsers(dest="wake_mode", required=True)
    modes.add_parser("on", help="Allow wake listening on this computer and install the pinned keyword model")
    modes.add_parser("off", help="Turn off the wake-name microphone on this computer")
    status_parser = modes.add_parser("status", help="Show whether the wake microphone is open")
    status_parser.add_argument("--json", action="store_true")
    modes.add_parser("run", help="Run wake in a terminal with local talk-back")


def cli(args, root, routing):
    if args.wake_mode == "run":
        return run(root, routing)
    if args.wake_mode == "on":
        if (not sys.stdin.isatty() or not sys.stdout.isatty()
                or any(os.environ.get(key) for key in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"))):
            raise ValueError("Enable wake from an interactive local terminal or the Windows tray.")
        on(root, lambda line: print(line, flush=True))
    elif args.wake_mode == "off":
        wake.save_grant(root, False)
    report = status(root)
    if getattr(args, "json", False):
        print(json.dumps(report))
    else:
        from diagnostics import data_text

        print(data_text(report["detail"]) + ". " + data_text(report["voice"]) + ".")
        if report.get("route"):
            print(data_text(report["route"]))
        if report["enabled"] and not report["mic_open"]:
            print("Open the Windows tray or run hearwire wake run in a terminal." if sys.platform == "win32"
                  else "Run hearwire wake run in a terminal.")
