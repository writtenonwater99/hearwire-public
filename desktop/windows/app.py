"""Optional Windows tray client. The installed Hearwire checkout owns the relay and speaker."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import ctypes
import hashlib
import json
import os
from pathlib import Path
from queue import Empty, Full, Queue
import subprocess
import sys
import threading
import time

from .backend import (
    BackendError, LegacyPairing, LocalBackend, PairingRejected, RemoteBackend, PAIRING_REJECTED, ScopeError,
    UnsafeProfile, confirm_legacy_pairing, load_settings, load_token, make_backend,
    save_pairing, save_settings, save_token, valid_output_state, valid_voice_catalogue,
)
from .backdrop import OPACITY_KEY, is_glass, opacity_value
from .capture import Hotkey
from .diagnostics import FatalTrace, TrayErrors
from .loop import HOTKEYS, MessageLoop
from .press import HOLD_AFTER_MS, HOLD_AFTER_S
from .output import outputs, playing_until
from .presentation import (DEFAULT_VOICE_NAME, WAKE_PHRASE, canonical_origin, needs_lookup, objects, pairing_details,
                           pairing_prompts, plain, resolves_to_tailnet, voice_display_name)
from .delivery import clear_old_records
from . import threads
from .talk import Talk
from .tray import Tray, _bind


ROOT = Path(__file__).resolve().parents[2]
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APPROVED_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
STARTUP_NAME = "Hearwire Tray"
TICK_MS = 25
CAPTURE_ERROR = "Voice capture cancelled after a tray error. Details are in tray.log."
# Notices that mean a Talk attempt did not start, shown briefly on the portrait heading.
MIC_FAILURES = ("Microphone unavailable.", "Voice capture ended.", "Windows could not reserve Escape.",
                "Voice capture cancelled")
TALK_REFUSALS = ("Connect Hearwire before talking.", "No agents available for voice messages.",
                 "Pair with a hub to use push-to-talk.")
VOICE_FAILURE_S = 6.0
AUTO_SEND_PAUSED = "Automatic send paused. Review and select Send."
SHORTCUT_CANCEL_HINT = "To discard this draft, click the panel, then select Cancel."
DELIVERY_REFUSALS = {
    "receipts_full": "The hub is busy. This did not send.",
    "receipts_unavailable": "The hub is busy. This did not send.",
    "unavailable": "The hub could not run that speech command.",
    "confirmation_required": "The hub requires an explicit Send. Review the draft first.",
    "forbidden": "This PC is limited to its own machine.",
}


def console_python():
    return Path(sys.executable).with_name("python.exe")


def health_color(reachable, report):
    if reachable is False:
        return "red"
    if not reachable or not report:
        return "amber"
    checks = (c for c in report["checks"] if c["id"].startswith(
        ("speaker.", "hooks.", "hub.", "device.", "audio.", "bgfx.")))
    return "amber" if any(c["status"] in ("fail", "warn") for c in checks) else "green"


def speaker_status(root, relay=False, own_hold=False):
    """Fail closed on a stale speaker, unreadable spool, or other open listener."""
    try:
        alive = time.time() - (root / "heartbeat").stat().st_mtime < 6
        if relay and not relay_alive(root):
            return False, True
        old_listener = root / "listener-heartbeat"
        if old_listener.is_file() and time.time() - old_listener.stat().st_mtime < 10:
            return alive, True
        if not own_hold:
            try:
                hold = json.loads((root / "hold").read_text(encoding="utf8"))
                if hold.get("on") and float(hold.get("until") or 0) > time.time():
                    return alive, True
            except FileNotFoundError:
                pass
            except (ValueError, TypeError, AttributeError):
                return alive, True
        busy = ((root / "speaking").exists() or (root / "off").exists()
                or (Path.home() / ".hearwire" / "tts-off").exists()
                or any((root / "spool").glob("*.json")))
        return alive, busy
    except OSError:
        return False, True


def relay_alive(root):
    from desktop_control import RELAY_STALE_S

    try:
        return time.time() - (root / "relay-heartbeat").stat().st_mtime < RELAY_STALE_S
    except OSError:
        return False


def startup_command(config):
    pythonw = console_python().with_name("pythonw.exe")
    launcher = ROOT / "desktop" / "windows" / "launch.py"
    return (str(pythonw), str(launcher), "--config", str(config), "--sign-in")


def owns_startup_command(command, config):
    if not isinstance(command, str) or not command.strip():
        return False
    parse = _bind(ctypes.WinDLL("shell32"), "CommandLineToArgvW", ctypes.POINTER(ctypes.c_wchar_p),
                  ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int))
    count = ctypes.c_int()
    argv = parse(command, ctypes.byref(count))
    if not argv:
        return False
    try:
        args = argv[:count.value]
    finally:
        free = _bind(ctypes.WinDLL("kernel32"), "LocalFree", ctypes.c_void_p, ctypes.c_void_p)
        free(ctypes.cast(argv, ctypes.c_void_p))
    expected = startup_command(config)
    return (len(args) in (4, 5) and args[2] == expected[2]
            and (len(args) == 4 or args[4] == expected[4])
            and all(args[index].casefold() == expected[index].casefold() for index in (0, 1, 3)))


def startup_status(config, *, registry_path=RUN_KEY, approved_path=APPROVED_KEY):
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, registry_path) as key:
            command, kind = winreg.QueryValueEx(key, STARTUP_NAME)
    except FileNotFoundError:
        return False, False
    if kind != winreg.REG_SZ or not owns_startup_command(command, config):
        return False, True
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, approved_path) as key:
            state, kind = winreg.QueryValueEx(key, STARTUP_NAME)
        if kind == winreg.REG_BINARY and len(state) >= 4:
            return int.from_bytes(state[:4], "little") not in (3, 7), False
    except FileNotFoundError:
        pass
    return True, False


def set_startup(config, enabled, *, registry_path=RUN_KEY, approved_path=None):
    import winreg

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, registry_path) as key:
        if enabled:
            command = startup_command(config)
            value = subprocess.list2cmdline(command)
            if not Path(command[0]).is_file() or not Path(command[1]).is_file() or len(value) > 260:
                raise ValueError("The Run entry needs pythonw.exe and an installed checkout, within 260 characters.")
            winreg.SetValueEx(key, "Hearwire Tray", 0, winreg.REG_SZ, value)
        else:
            try:
                winreg.DeleteValue(key, "Hearwire Tray")
            except FileNotFoundError:
                pass
    approved_path = approved_path or (APPROVED_KEY if registry_path == RUN_KEY else None)
    if enabled and approved_path:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, approved_path, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, STARTUP_NAME)
        except FileNotFoundError:
            pass


def one_instance(path):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    kernel.CreateMutexW.restype = ctypes.c_void_p
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel.CreateEventW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_wchar_p]
    kernel.CreateEventW.restype = ctypes.c_void_p
    kernel.SetEvent.argtypes = [ctypes.c_void_p]
    key = hashlib.sha256(str(path).casefold().encode()).hexdigest()[:24]
    activation = kernel.CreateEventW(None, False, False, "Local\\HearwireTrayActivate-" + key)
    if not activation:
        raise ctypes.WinError(ctypes.get_last_error())
    handle = kernel.CreateMutexW(None, False, "Local\\HearwireTray-" + key)
    error = ctypes.get_last_error()
    if not handle:
        kernel.CloseHandle(activation)
        raise ctypes.WinError(error)
    if error == 183:
        kernel.SetEvent(activation)
        kernel.CloseHandle(activation)
        kernel.CloseHandle(handle)
        return None

    def release():
        kernel.CloseHandle(handle)
        kernel.CloseHandle(activation)

    release.activation = activation
    return release


def register_restart(config):
    command = subprocess.list2cmdline([str(ROOT / "desktop" / "windows" / "launch.py"),
                                      "--config", str(config), "--restarted"])
    if len(command) >= 1024:
        return False
    register = ctypes.WinDLL("kernel32").RegisterApplicationRestart
    register.argtypes, register.restype = (ctypes.c_wchar_p, ctypes.c_uint32), ctypes.c_long
    return register(command, 0xE) >= 0  # RESTART_NO_HANG | RESTART_NO_PATCH | RESTART_NO_REBOOT


def unregister_restart():
    unregister = _bind(ctypes.WinDLL("kernel32"), "UnregisterApplicationRestart", ctypes.c_long)
    return unregister() >= 0


def restart_allowed(restarted, *previous_times):
    return not (restarted and any(stamp is not None and time.time() - stamp < 600
                                  for stamp in previous_times))


def mark_start(config):
    """Record launch time independently of the process's ability to write a fatal trace."""
    stamp = config.with_suffix(".restart")
    stamp.parent.mkdir(parents=True, exist_ok=True)
    try:
        previous = stamp.stat().st_mtime
    except FileNotFoundError:
        previous = None
    stamp.touch()
    return previous


def microphone(device):
    from wake import WakeMicrophone

    return WakeMicrophone(device)


def configure_numeric_threads():
    # Set these before any voice feature loads NumPy, including when the
    # user enables wake later in a session that has already captured audio.
    for variable in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ.setdefault(variable, "1")


class App:
    legacy_review = None   # hub URL of an earlier tray's unbound pairing awaiting review
    profile_refused = False   # tray.json was not read at startup: the update notice must not rewrite it

    def __init__(self, root, config, settings, backend, device, status, *, local_root=ROOT, relay=False, smoke=False):
        self.root, self.config, self.settings = root, config, settings
        appearance = settings.get("appearance")
        self.root.theme_preference = appearance if appearance in ("light", "dark") else "system"
        from .design import portrait_preferences, show_portrait, variations

        self.root.greyscale_face, self.root.accent_colors = portrait_preferences(settings)
        self.root.amp_hair_speaking = settings.get("amp_hair_speaking") is True
        self.root.show_portrait = show_portrait(settings)
        from .skin import saved_skin

        # Frosted dark out of the box; an explicit classic-appearance pick keeps the plain look.
        self.root.skin = saved_skin(settings)
        raw_scale = settings.get("ui_scale", 1.0)
        self.root.ui_scale = float(raw_scale) if type(raw_scale) in (int, float) and not isinstance(raw_scale, bool) else 1.0
        self.root.hair_tint, self.root.glow_colour = variations(settings)
        self.root.low_resource = settings.get("low_resource") is True
        self.preview_backdrop(self.saved_backdrop_opacity())
        self.backend, self.device, self.status = backend, device, status
        self.local_root, self.relay, self.smoke = local_root, relay, smoke
        self.state, self.stream_state = {}, {}
        self.has_connected = False
        self.spoken_receipt = self.spoken_target = None
        self.recipient_rows = None
        self.recipient_request = self.recipient_timer = None
        self.output_revision = 0
        self.output_pending = None
        self.output_reading = False
        self.output_notes = {}
        self.output_checks = {}
        self.output_feedback = ""
        self.skip_busy = False
        self.skip_after = 0
        self.output_names = {}
        cached_voice = voice_display_name(settings.get("voice_display_name")) if backend and backend.voice_enabled else ""
        self.default_voice_name = cached_voice or DEFAULT_VOICE_NAME
        self.voice_names = {}
        self.voice_catalogue_request = None
        self.voice_catalogue_revision = 0
        self.voice_catalogue = None
        self.voice_recovery = None
        self.playback_timer = None
        self.preview = None
        self.preview_id = None
        self.counts = {}
        self.reachable = None
        self.mic_active = self.closed = self.suspended = False
        self.restart_registered = False
        self.icon_pending = False
        self.sleeping = self.session_locked = self.session_watching = False
        self.talk_press = None
        self.talk_press_tick = None
        self.shortcut_voice = False
        self.shortcut_arm = None
        self.mic_started = None
        self.capture_label = ""
        self.capture_destination = ""
        self.compact_talk = None
        self.return_to_hidden = False
        self.talk_started = 0
        self.windows = {}
        self.thread_drafts = threads.ThreadDrafts()
        self.thread_sends = threads.PendingSends()
        self.thread_query = ""
        self.thread_selection = None
        self.thread_recents = None
        self.thread_recents_error = ""
        self.thread_recents_loaded = False
        self.thread_recents_request = None
        self.thread_recents_render = None
        self.thread_history = threads.HistoryBrowser()
        self.thread_history_request = None
        self.thread_history_origins = None
        self.thread_history_origins_error = ""
        self.thread_history_origins_request = None
        self.thread_history_origin = None
        self.thread_history_archived = "active"
        self.thread_history_scoped = False
        self.thread_show_subagents = False
        self.thread_start = None
        self.thread_scroll = {}
        self.thread_replay = None
        self.recovery_notice = None
        self.legacy_review = None
        self.confirm_parent = None
        self.hotkey = None
        self.registered_key = None
        self.shortcut_conflict = False
        self.tick_timer = self.local_timer = None
        self.epoch = 0
        self.pairing_rejected = False
        self.stop = threading.Event()
        self.messages = Queue(128)
        self.control = ThreadPoolExecutor(max_workers=1, thread_name_prefix="Hearwire controls")
        self.readers = ThreadPoolExecutor(max_workers=1, thread_name_prefix="Hearwire status")
        self.talk = Talk(backend, device=device, speaker_status=self.capture_status,
                         notice=self.notice, echo=self.echo, recording=self.recording,
                         delivery_changed=self.delivery_changed, check_recipient=self.recipient_current,
                         upload_notice=self.upload_notice, call_soon=root.call_soon,
                         cooldown=lambda: self.settings.get("voice_cooldown_seconds"),
                         mic=lambda: microphone(self.settings.get("microphone")),
                         consent=settings.get("reply_windows") is True and not smoke)
        self.wake = self.wake_processor = self.wake_playback = None
        self.wake_enabled = (not smoke and (ROOT / "models" / "wake" / "consent.json").is_file())
        self.wake_error = ""
        self.wake_enabling = False
        from .updates import UpdateNotice

        self.updates = UpdateNotice(self)
        self.tray = Tray(root, self)
        self.bind_pairing()
        if not smoke:
            self.root.power = self.power
            self.root.devices_changed = self.capture_devices_changed
            self.root.on_error = self.cancel_capture_on_error
            self.root.session_lock = lambda locked: self.power(locked, lock=True)
            self.session_watching = self.root.watch_session()
            self.start_backend()
            self.configure_hotkey()
            self.schedule_tick()

    def capture_status(self):
        capture = self.talk.capture
        return speaker_status(ROOT, self.relay, own_hold=bool(capture and capture.hold))

    def start_backend(self):
        backend = self.backend
        if isinstance(backend, LocalBackend) and not backend.voice_enabled:
            self.refresh_local()
        if backend and backend.voice_enabled:
            threading.Thread(target=self.follow, args=(backend, self.stop, self.epoch),
                             daemon=True, name="Hearwire events").start()

    def bind_pairing(self):
        backend = self.backend
        if isinstance(backend, RemoteBackend):
            epoch = self.epoch
            backend.on_pairing_rejected = lambda: self.root.call_soon(lambda: self.reject_pairing(epoch))

    def reject_pairing(self, epoch):
        if self.closed or self.pairing_rejected or epoch != self.epoch:
            return
        self.stop.set()
        self.cancel_talk()
        self.clear_thread_state()
        self.stop_preview()
        if isinstance(self.backend, RemoteBackend):
            self.backend.shutdown()
            self.backend.close_voice()
        self.stop_recipient_watch()
        for field in ("local_timer", "playback_timer"):
            timer = getattr(self, field)
            if timer is not None:
                self.root.after_cancel(timer)
                setattr(self, field, None)
        self.event("disconnect", PAIRING_REJECTED)
        self.pairing_rejected = True
        self.suspend_wake()
        self.output_pending = None
        self.output_feedback = ""
        self.output_reading = False
        self.voice_catalogue_request = None
        if self.voice_recovery is not None:
            self.voice_recovery.revoked = True
            self.voice_recovery.language_writing = False
        voice = getattr(self.windows.get("settings"), "voice", None)
        if voice is not None:
            voice.saving = voice.reading = voice.reading_state = False
        self.offline(None)
        self.notice(PAIRING_REJECTED)
        clear_old_records(self.config)

    def follow(self, backend, stop, epoch):
        backoff = 1
        while not stop.is_set():
            since = time.monotonic()
            failure = None
            try:
                for kind, data in backend.events(stop):
                    self.messages.put((epoch, kind, data), timeout=0.1)
                    self.root.call_soon(self.drain_events)
            except PairingRejected:
                return
            except BackendError as exc:
                failure = str(exc)
            except (OSError, ValueError, RecursionError, Full):
                pass
            except Exception as exc:
                if self.root.errors is not None:
                    self.root.errors.record("event-stream", exc)
            if stop.is_set() or getattr(backend, "pairing_rejected", False) is True:
                return
            try:
                self.messages.put((epoch, "disconnect", failure), timeout=0.1)
                self.root.call_soon(self.drain_events)
            except Full:
                # There is already a dispatch pending for this saturated queue.
                self.root.call_soon(lambda: self.mark_disconnected(epoch))
            if time.monotonic() - since >= 15:
                backoff = 1
            stop.wait(backoff)
            backoff = min(backoff * 2, 30)

    def mark_disconnected(self, epoch):
        if epoch == self.epoch:
            self.event("disconnect", None)

    def drain_events(self):
        for _ in range(128):
            if self.closed:
                return
            try:
                epoch, kind, data = self.messages.get_nowait()
            except Empty:
                return
            if epoch == self.epoch:
                self.root.invoke(lambda: self.event(kind, data), "hub-event")

    def submit(self, pool, fn, ok, fail=None, *, same_connection=True, show_scope_notice=True):
        epoch, backend = self.epoch, self.backend

        def revoked():
            return (self.pairing_rejected or getattr(backend, "pairing_rejected", False) is True)

        def run():
            # A queued control for an old pairing must never reach a new hub.
            if self.closed or same_connection and (epoch != self.epoch or revoked()):
                return None
            return fn()

        def done(future):
            if self.closed or same_connection and epoch != self.epoch:
                return
            try:
                value = future.result()
            except Exception as exc:
                if self.root.errors is not None and not isinstance(exc, (BackendError, OSError)):
                    self.root.report_error("background-request", exc)
                if isinstance(exc, PairingRejected) and same_connection:
                    self.reject_pairing(epoch)
                    return
                if same_connection and revoked():
                    return
                if show_scope_notice and fail is not None and isinstance(exc, ScopeError):
                    self.notice(str(exc))
                (fail or self.failure)(exc)
            else:
                if not same_connection or not revoked():
                    ok(value)

        pool.submit(run).add_done_callback(lambda future: self.root.call_soon(lambda: done(future)))

    def refresh_local(self):
        self.local_timer = None
        if (self.closed or self.pairing_rejected or not isinstance(self.backend, LocalBackend)
                or self.backend.voice_enabled):
            return
        try:
            self.submit(self.readers, self.backend.state, self.snapshot, self.offline)
        finally:
            if not self.closed:
                self.local_timer = self.root.after(5000, self.refresh_local)

    def snapshot(self, state, *, clear_skip=True):
        if getattr(self, "pairing_rejected", False):
            return
        if not isinstance(state, dict):
            self.offline(None)
            return
        reconnected = self.reachable is not True
        self.reachable = True
        self.has_connected = True
        old, self.state = self.state, state
        recovery = getattr(self, "voice_recovery", None)
        if recovery is not None:
            if old.get("desktop_voice_settings") is not True and state.get("desktop_voice_settings") is True:
                recovery.denied.difference_update(("voice", "language"))
            if old.get("language") != state.get("language"):
                recovery.language_revision += 1
        if clear_skip:
            self.output_notes.pop("skip", None)
        for action, field in (("speaker", "speaker"), ("mute", "muted")):
            if state.get(field) != old.get(field):
                self.output_notes.pop(action, None)
                self.output_checks.pop(action, None)
        for row in objects(state.get("devices"))[:128]:
            if isinstance(row.get("id"), str) and isinstance(row.get("name"), str):
                self.output_names[row["id"]] = plain(row["name"], 100).strip()
        if len(self.output_names) > 256:
            self.output_names = dict(list(self.output_names.items())[-128:])
        if self.tray.popup is not None:
            self.schedule_playback_refresh()
            if not getattr(self, "smoke", True) and self.tray.wake_surface_visible():
                if self.recipient_timer is None:
                    self.watch_recipients()
                else:
                    self.refresh_recipients()
        voice = getattr(self.windows.get("settings"), "voice", None)
        if voice and (reconnected or any(old.get(field) != state.get(field) for field in (
                "desktop_voice_settings", "installed_languages", "language", "stt_language_detection"))):
            voice.state_changed(old)
        if reconnected:
            health = self.windows.get("health")
            if health is not None and hasattr(health, "connection_restored"):
                health.connection_restored()
            if voice and voice.ready:
                voice.refresh()
            elif not self.smoke:
                self.refresh_voice_identity()
            # A Threads page left open across a disconnect must load on reconnect,
            # not stay stuck on the cached "Hub unavailable" error.
            if "threads" in self.windows:
                self.windows["threads"].refresh_threads()
            self.refresh_open_inbox()
            refresh_approvals = getattr(self.windows.get("approvals"), "refresh_approvals", None)
            if refresh_approvals is not None:
                refresh_approvals()
        if reconnected and self.talk.delivery_phase == "unknown":
            self.delivery_changed("unknown")
        self.icon()

    def offline(self, _exc):
        self.reachable = False
        self.output_pending = None
        self.output_feedback = ""
        self.output_notes.clear()
        self.output_checks.clear()
        if self.voice_recovery is not None:
            self.voice_recovery.language_read = None
        self.status = ""
        self.wake_error = ""
        if "notice" in self.windows:
            self.dismiss("notice")
        update_health = getattr(self.windows.get("health"), "connection_lost", None)
        if update_health is not None:
            update_health()
        self.stop_preview()
        voice = getattr(self.windows.get("settings"), "voice", None)
        if voice:
            voice.disconnected()
        self.icon()

    def icon(self):
        if not self.icon_pending:
            self.icon_pending = True
            self.root.after_idle(self.update_status_icon)

    def update_status_icon(self):
        self.icon_pending = False
        color = {True: "green", False: "red"}.get(self.reachable, "amber")
        self.tray.update_icon(color, self.mic_active or (self.reachable is True and bool(self.wake and self.wake.mic)))
        if self.tray.popup is not None:
            self.tray.refresh_top()

    def event(self, kind, data):
        if getattr(self, "pairing_rejected", False):
            return
        if kind == "disconnect":
            was_capturing = bool(self.talk.capture or self.talk.pending)
            self.stream_state = {}
            self.counts = {}
            self.spoken_receipt = self.spoken_target = None
            self.recipient_rows = self.recipient_request = None
            self.output_revision += 1
            self.talk.event(kind, {})
            dispatched = self.talk.delivery_dispatched() is True
            if not dispatched and (was_capturing or self.talk.draft or self.talk_press):
                self.cancel_talk()
            if not isinstance(self.backend, LocalBackend) or self.backend.voice_enabled:
                self.offline(None)
                self.notice(data or "Hub disconnected. Reconnecting…")
            if dispatched:
                self.delivery_changed(self.talk.delivery_phase)
            self.schedule_tick()
            return
        if self.suspended or not isinstance(data, dict):
            return
        if kind != "state" and not self.stream_state:
            return
        if self.wake_playback and kind in ("state", "line"):
            from wake_cli import speaking_elsewhere

            if (kind == "state" and speaking_elsewhere(data, self.device)) or (kind == "line" and data.get("audio")):
                self.wake_playback.note_playback()
        if kind == "state":
            if (data.get("you") != self.device
                    or data.get("device_form", "laptop") not in ("desktop", "laptop")):
                if self.talk.delivery_dispatched() is True or self.talk.pending:
                    self.cancel_talk()
                self.event("disconnect", "The hub returned a different device. Pair this PC again.")
                return
            if (isinstance(data.get("devices"), list) and (self.talk.capture or self.talk.pending)
                    and any(item.get("id") == self.device for item in objects(self.stream_state.get("devices")))
                    and not any(item.get("id") == self.device for item in objects(data["devices"]))):
                self.cancel_talk()
            self.stream_state = data
            self.counts = data
            self.output_revision += 1
            if self.reachable is not True:
                self.status = ""
            self.snapshot(data)
        elif kind == "line" and self.tray.popup is not None:
            self.refresh_outputs()
        elif kind == "spoken":
            self.note_spoken(data)
            if self.tray.popup is not None:
                self.refresh_outputs()
        elif kind in ("session", "sessions") and (
                data.get("origin", self.device) == self.device
                or self.state.get("desktop_cross_machine") is True):
            self.refresh_recipients(force=True)
        elif kind == "approval":
            self.note_approval_event(data)
        elif kind == "voices":
            self.voice_catalogue_revision += 1
            self.refresh_voice_identity()
        elif kind == "desktop.counts":
            self.counts = data
            self.tray.refresh_top()
        if kind in ("session", "sessions", "needs", "finished", "approval", "desktop.counts"):
            self.refresh_open_inbox()
        if kind != "window" or "confirm" not in self.windows:
            self.talk.event(kind, data)
        self.schedule_tick()

    def refresh_voice_identity(self):
        backend = self.backend
        if not backend or not backend.voice_enabled or self.voice_catalogue_request is not None:
            return
        revision = self.voice_catalogue_revision
        request = self.voice_catalogue_request = object()

        def loaded(catalogue, error=None):
            if self.voice_catalogue_request is not request:
                return
            self.voice_catalogue_request = None
            if self.backend is backend and self.reachable:
                if revision != self.voice_catalogue_revision:
                    self.refresh_voice_identity()
                else:
                    self.publish_voice_catalogue(catalogue, error)

        self.submit(self.readers, backend.voice_catalog, loaded, lambda error: loaded(None, error))

    def publish_voice_catalogue(self, catalogue, error=None):
        if catalogue is not None and not valid_voice_catalogue(catalogue):
            catalogue, error = None, BackendError("Couldn't read the voice catalogue.")
        if catalogue is not None:
            self.voice_catalogue = catalogue
            self.accept_voice_identity(catalogue)
            if self.voice_recovery is not None:
                from .voice_settings import voice_entries

                self.voice_recovery.unavailable.difference_update(
                    voice.id for voice in voice_entries(catalogue).values() if voice.installed)
        voice = getattr(self.windows.get("settings"), "voice", None)
        if voice:
            voice.catalogue_changed(catalogue, error)

    def accept_voice_identity(self, catalogue):
        from .voice_settings import voice_entries

        default = catalogue.get("default")
        names = {key: voice.display_name for key, voice in voice_entries(catalogue).items() if voice.display_name}
        if not isinstance(default, str) or not names.get(default):
            return
        name = names[default]
        changed = name != self.default_voice_name or names != self.voice_names
        self.default_voice_name, self.voice_names = name, names
        if self.backend and self.backend.voice_enabled and self.settings.get("voice_display_name") != name:
            preferences = dict(self.settings, voice_display_name=name)
            try:
                save_settings(self.config, preferences)
            except OSError:
                pass
            else:
                self.settings = preferences
        if changed and self.tray.popup is not None:
            self.tray.refresh_top()

    def configure_hotkey(self):
        self.hotkey = None
        self.registered_key = None
        self.shortcut_conflict = False
        if self.talk_press and self.talk_press[0] == "hotkey":
            self.release_talk("hotkey")
        self.root.key(1)
        label = self.settings.get("talk_key", "Ctrl+Alt+Space")
        if not isinstance(label, str) or label not in HOTKEYS:
            label = "Ctrl+Alt+Space"
        if self.backend and self.backend.push_enabled and self.settings.get("push_to_talk") is True:
            modifiers, code = HOTKEYS[label]
            if self.root.key(1, modifiers, code, self.hotkey_pressed):
                self.hotkey = Hotkey(modifiers, code)
                self.registered_key = label
            else:
                self.shortcut_conflict = True
                self.notice("Windows could not register the talk key. Choose another in Settings.")

    def hotkey_pressed(self, *, tapped=False):
        if not self.hotkey or self.suspended or "confirm" in self.windows:
            return
        held = True if tapped else self.hotkey.held()
        if (self.talk.draft or "echo" in self.windows) and (not held or not self.talk.continuation()):
            self.pause_auto_send()
            return
        if not held or self.talk.pending:
            return
        capture = self.talk.capture
        shortcut = not (capture and capture.mode == "tap") and not self.tray.foreground_in_panel()
        self.press_talk("hotkey", shortcut=shortcut)
        if tapped and self.talk_press and self.talk_press[0] == "hotkey":
            self.release_talk("hotkey", quick=True)

    def talk_available(self, *, show=True):
        if self.suspended or not self.backend or not self.backend.push_enabled or not self.reachable:
            self.notice("Connect Hearwire before talking.", show=show)
            return False
        if getattr(self, "recipient_rows", None) == ():
            self.refresh_recipients()
            self.notice("No agents available for voice messages.", show=show)
            return False
        return True

    def tap_to_talk(self, *, shortcut=False):
        capture = self.talk.capture
        if capture and capture.mode == "tap":
            self.talk.tap()
            if self.shortcut_voice and not (self.talk.pending or self.talk.draft):
                self.root.key(2)
            self.schedule_tick()
            return
        continuation = self.talk.continuation()
        if (self.talk.pending or self.talk.delivering or (self.talk.draft and not continuation)
                or not self.talk_available(show=not shortcut)):
            return
        if "confirm" in self.windows:
            return
        choice = continuation["candidates"][0] if continuation else self.talk_target()
        ui_hint = None if choice else self.ui_thread_hint()
        try:
            if not self.start_manual_capture(show_errors=not shortcut):
                return
            if shortcut and not self.tray.begin_passive():
                self.root.key(2)
                self.notice("Windows could not show a recording without taking focus. Open Hearwire to talk.")
                return
            self.shortcut_voice = shortcut
            self.capture_destination = self.talk_destination(choice)
            self.capture_label = self.capture_destination.removeprefix("To ")
            self.capture_started = time.monotonic()
            tap_kwargs = {"hint": ui_hint} if ui_hint else {}
            self.talk.tap(self.thread_key(choice) if choice else None, **tap_kwargs)
            if continuation and self.talk.capture and 2 not in self.root.hotkeys and not self.start_manual_capture():
                self.cancel_talk()
                return
            if shortcut and not (self.talk.capture or self.talk.pending or self.talk.draft):
                self.root.key(2)
            if self.talk.capture and self.tray.popup is None and "mic" not in self.windows:
                self.show_push()
            self.schedule_tick()
            self.tray.refresh_top()
        except Exception:
            if shortcut:
                self.root.key(2)
            raise

    def voice_failure(self):
        """(short title, full notice, monotonic expiry) while a recent notice says Talk did not start.

        The expiry is fixed per notice, so an unchanged failure never makes Home look changed."""
        status = self.status or ""
        until = getattr(self, "status_at", float("-inf")) + VOICE_FAILURE_S
        if until <= time.monotonic() or self.talk.capture or self.talk.pending or self.mic_active:
            return ()
        if status.startswith(MIC_FAILURES):
            return "Mic didn't start", status, until
        if status.startswith(TALK_REFUSALS):
            return "Talk unavailable", status, until
        return ()

    def portrait_unavailable(self):
        """A click on a disabled face: say why rather than let it vanish. Never opens a dialog."""
        talk = self.talk
        if talk.capture or talk.pending or talk.draft or talk.delivering:
            return
        if self.talk_available(show=False):
            return
        self.tray.refresh_top()

    def invoke_talk(self):
        self.press_talk("invoke")
        self.release_talk("invoke", quick=True)

    @staticmethod
    def gesture_kind(source):
        return source if isinstance(source, str) else "key"

    @staticmethod
    def live_gesture(source):
        if isinstance(source, str):
            return True
        from tkinter import TclError

        try:
            return source.winfo_exists() and source.winfo_viewable() and source.focus_displayof() is source
        except TclError:
            return False

    def press_talk(self, source, *, kind=None, shortcut=False, event_tick=None):
        kind = kind or self.gesture_kind(source)
        capture = self.talk.capture
        if self.talk_press is not None:
            previous, _, _, previous_kind = self.talk_press
            if previous == source and previous_kind == kind and self.live_gesture(previous):
                return
            self.clear_gesture()
        now = time.monotonic()
        self.talk_press_tick = event_tick
        if capture and capture.mode == "tap":
            self.talk_press = (source, now, False, kind)
            if now >= self.talk_started + .3:
                self.tap_to_talk()
        else:
            self.talk_press = (source, now, True, kind)
            self.tap_to_talk(shortcut=shortcut)
            if self.talk.capture is None or self.talk.capture.mode != "tap":
                self.talk_press = None
            else:
                self.talk.capture.hands_free = False
                self.talk_started = now

    def release_talk(self, source, *, quick=False, kind=None, event_tick=None):
        if self.talk_press is None or self.talk_press[3] != (kind or self.gesture_kind(source)):
            return
        _, started, stop_on_release, _ = self.talk_press
        pressed_tick = self.talk_press_tick
        self.clear_gesture()
        # Opening the mic or drawing Home can block dispatch while the user has
        # already released the button. Use the input events' 32-bit millisecond clock.
        held = time.monotonic() >= started + HOLD_AFTER_S
        if pressed_tick and event_tick:
            held = ((event_tick - pressed_tick) & 0xffffffff) >= HOLD_AFTER_MS
        if stop_on_release and self.talk.capture and self.talk.capture.mode == "tap":
            if not quick and held:
                self.tap_to_talk()
            else:
                self.talk.capture.hands_free = True
        if (getattr(self, "compact_talk", None) and self.talk.capture is not None
                and not getattr(self, "shortcut_voice", False) and self.tray.passive is not True):
            self.compact_talk[0].focus_set()
        self.tray.refresh_top()

    def clear_gesture(self):
        press, self.talk_press = self.talk_press, None
        self.talk_press_tick = None
        if press is not None:
            button = press[0]
            if not isinstance(button, str) and button.winfo_exists():
                button.state(["!pressed"])
                repaint = getattr(button, "repaint_press", None)
                if repaint is not None:
                    repaint()

    def start_manual_capture(self, *, show_errors=True):
        if not self.talk_available(show=show_errors):
            return False
        if not self.root.key(2, 0, 0x1b, self.escape_voice):
            self.notice("Windows could not reserve Escape. Close the conflicting app or try again.", show=show_errors)
            return False
        if self.wake:
            self.wake.close()
        return True

    def cancel_talk(self):
        try:
            self.root.key(2)
            if getattr(self, "talk_press", None) is not None:
                self.clear_gesture()
        finally:
            try:
                self.talk.cancel()
            finally:
                self.shortcut_voice = False
                self.shortcut_arm = None
                self.dismiss("mic")
                self.tray.refresh_top()

    def escape_voice(self):
        visible = self.tray.popup is not None
        passive = self.tray.passive is True
        sheet = self.windows.get("confirm")
        if sheet is not None and not (self.mic_active or self.talk.capture or self.talk.pending):
            sheet.on_back()
        else:
            self.cancel_talk()
        if visible and not passive and self.tray.popup is None:
            self.root.after_idle(self.tray.shell.return_focus)

    def cancel_capture_on_error(self):
        talk = self.talk
        wake_open = self.wake and self.wake.mic
        if not (self.mic_active or wake_open or talk.capture or talk.pending or talk.draft):
            if getattr(self, "shortcut_voice", False):
                self.root.key(2)
            return
        try:
            self.cancel_talk()
        finally:
            if wake_open:
                self.wake.close()
        if self.status != CAPTURE_ERROR:
            self.notice(CAPTURE_ERROR, show=True)

    def schedule_tick(self):
        if self.closed or self.suspended:
            return
        talk = self.talk
        active = any((talk.capture, talk.pending, talk.draft, talk.delivering,
                      self.talk_press and self.talk_press[0] == "hotkey"))
        wake = self.wake_enabled and not getattr(self, "pairing_rejected", False) and self.tray.wake_surface_visible()
        if self.tick_timer is None and (active or wake):
            interval = TICK_MS if active else (48 if self.wake and self.wake.mic else 200)
            self.tick_timer = self.root.after(interval, lambda: self.root.invoke(self.tick, "capture-tick"))

    def tick(self):
        self.tick_timer = None
        if self.closed or self.suspended:
            return
        try:
            if getattr(self, "talk_press", None) and self.talk_press[0] == "hotkey" and not (
                    self.hotkey and self.hotkey.held()):
                self.release_talk("hotkey")
            draft = self.talk.draft
            if getattr(self, "shortcut_voice", False):
                self.check_shortcut_countdown()
            elif isinstance(draft, tuple) and len(draft) >= 4 and draft[3] is not None and not self.has_visible_voice_cooldown():
                self.pause_auto_send()
            self.talk.tick(False)
            if self.tray.pages is not None:
                self.tray.pages.show_voice_preview(self.talk.capture)
            draft = self.talk.draft
            review = self.windows.get("echo")
            if isinstance(draft, tuple) and len(draft) >= 4 and draft[3] is not None and review is not None:
                self.paint_voice_countdown(review, draft[3])
            if isinstance(self.talk.draft, tuple) and len(self.talk.draft) >= 4 and self.talk.draft[3] is None and 2 in self.root.hotkeys:
                self.root.key(2)
            if not (self.talk.capture or self.talk.pending or self.talk.draft):
                if self.talk_press and self.talk_press[0] != "hotkey":
                    self.talk_press = None
                self.shortcut_voice = False
                self.root.key(2)
            if self.wake_enabled and not getattr(self, "pairing_rejected", False) and self.tray.wake_surface_visible():
                self.tick_wake()
            self.icon()
            if self.return_to_hidden and not (self.talk.capture or self.talk.pending or self.talk.draft):
                self.restore_hidden()
            if self.tray.passive is True:
                self.tray.finish_passive_voice()
            if self.mic_started is not None:
                seconds = int(time.monotonic() - self.mic_started)
                self.tray.update_elapsed(seconds)
                if self.compact_talk:
                    self.compact_talk[2](seconds)
        except Exception:
            try:
                self.cancel_capture_on_error()
            except Exception as cleanup:
                if self.root.errors is not None:
                    self.root.errors.record("capture-cleanup", cleanup)
            raise
        finally:
            self.schedule_tick()

    def power(self, suspended, *, lock=False):
        if lock:
            self.session_locked = suspended
        else:
            self.sleeping = suspended
        self.suspended = self.sleeping or self.session_locked
        self.stop_preview()
        self.cancel_talk()
        if self.wake:
            self.wake.close()
        if self.backend and self.backend.voice_enabled:
            self.stream_state = {}
            self.offline(None)
            self.backend.interrupt_events()
        if self.suspended and self.tick_timer is not None:
            self.root.after_cancel(self.tick_timer)
            self.tick_timer = None
        self.icon()
        self.schedule_tick()

    def capture_devices_changed(self):
        if self.talk.capture or self.talk.pending:
            self.cancel_talk()
        self.suspend_wake()

    def tick_wake(self):
        import wake
        import wake_cli
        from hook import routing

        if self.wake is None:
            if not wake.grant(ROOT):
                self.wake_enabled = False
                return
            try:
                if not self.backend and not routing.host and self.settings.get("url"):
                    raise ValueError("Pair this PC before enabling wake for a remote hub.")
                options = wake_cli.options()
                if "microphone" in self.settings:
                    from dataclasses import replace

                    options = replace(options, device=self.settings["microphone"])
                backend = wake_cli.backend_for(routing, paired=self.backend, home=self.local_root.parent)
            except ValueError as exc:
                self.notice(str(exc))
                self.wake_enabled = False
                return
            self.wake = wake.Monitor(ROOT, options, self.readers, self.notice)
            self.wake_processor = wake_cli.Processor(ROOT, backend, options)
            self.wake_playback = wake_cli.PlaybackWatch(backend, self.readers)

        def allowed():
            talk = self.talk
            if self.suspended or any((talk.capture, talk.pending, talk.draft, talk.delivering, talk.previous_held)):
                return False
            try:
                backend_device = getattr(self.wake_processor.backend, "device", self.device)
                state = wake_cli.playback_state(self.wake_processor.backend)
                quiet = self.wake_playback.quiet(self.device)
                self.wake.report_pause(self.wake_playback.reason if self.wake_playback.remote else state.get("reason", ""))
                return ((not self.wake_playback.remote or bool(self.stream_state))
                        and not wake.blocked(ROOT, wake_cli.profile_root())
                        and not wake_cli.speaking_elsewhere(self.stream_state, backend_device)
                        and not wake_cli.speaking_elsewhere(state, backend_device)
                        and quiet)
            except OSError:
                return False

        hit = self.wake.tick(allowed)
        if self.wake.token is None:
            self.wake_enabled = False
        if hit:
            wake_cli.offer(self.talk, self.wake_processor, ROOT, hit)

    def suspend_wake(self):
        if self.wake and self.wake.mic:
            self.wake.close()
            self.icon()

    def wake_available(self):
        from importlib.util import find_spec

        return not self.smoke and (self.wake_enabled or all(
            find_spec(name) is not None for name in ("sounddevice", "sherpa_onnx", "faster_whisper")))

    def toggle_wake(self):
        import wake
        import wake_cli
        from wake_model import SIZE, ready

        if self.wake_enabled or wake.grant(ROOT):
            try:
                wake.save_grant(ROOT, False)
                self.wake_enabled = bool(wake.grant(ROOT))
                if self.wake:
                    self.wake.close()
                if self.talk.wake_allowed:
                    self.cancel_talk()
            except OSError:
                self.wake_enabled = bool(wake.grant(ROOT))
            self.wake_error = "Couldn't turn off the wake phrase on this PC." if self.wake_enabled else ""
            self.icon()
            return
        if self.wake_enabling:
            return
        try:
            cached = ready(wake.directory(ROOT))
            prompt = f"Open the microphone for “{WAKE_PHRASE}” while the Home page is visible?"
            warning = wake_cli.voice_warning()
            if warning:
                prompt += "\n\n" + warning
            if not cached:
                prompt += f"\n\nDownload the wake-word model ({SIZE / 1e6:.1f} MB) if you continue."
        except OSError as exc:
            self.failure(exc)
            return
        def done(error=None):
            self.wake_enabling = False
            self.wake_enabled = bool(wake.grant(ROOT))
            self.wake_error = "Couldn't turn on the wake phrase on this PC." if not self.wake_enabled else ""
            self.icon()
            self.schedule_tick()

        def enable():
            self.wake_enabling = True
            self.submit(self.control, lambda: wake_cli.on(ROOT, lambda _: None), lambda _: done(), done,
                        same_connection=False)

        self.ask(self.tray.pages.current, "Enable Hearwire wake", prompt, yes=enable)

    def refresh_outputs(self):
        backend = self.backend
        if (self.smoke or not backend or not self.reachable or self.output_reading or self.output_pending
                or not backend.voice_enabled or not self.tray.wake_surface_visible()):
            return
        revision = self.output_revision
        self.output_reading = True

        def loaded(state):
            self.output_reading = False
            if (revision == self.output_revision and not self.output_pending and self.reachable
                    and valid_output_state(state) and state.get("you") == self.device):
                self.snapshot(state)

        self.submit(self.readers, backend.state, loaded, lambda _: loaded(None))

    def playback(self):
        if self.reachable is not True:
            return 0
        now = time.time()
        if isinstance(self.backend, LocalBackend) and not self.backend.voice_enabled:
            return self.backend.local_playback_until(self.state, now)
        return playing_until(self.state, now)

    def can_skip(self, playing=None):
        if (self.reachable is not True or self.state.get("muted") is True or getattr(self, "skip_busy", False)
                or time.monotonic() < getattr(self, "skip_after", 0)):
            return False
        if self.playback() if playing is None else playing:
            return True
        # SSH speakers can receive Skip even when the hub has no wake playback reports.
        # The player discards a Skip received while idle before starting the next line.
        selected = self.state.get("speaker")
        return bool(self.backend and self.backend.voice_enabled and any(
            row.get("id") == selected and row.get("transport") in ("ssh", "local") and row.get("online") is True
            for row in objects(self.state.get("devices"))
        ))

    def skip(self):
        if not self.backend or "confirm" in self.windows or not self.can_skip():
            return
        self.skip_busy = True
        check = self.output_checks["skip"] = object()
        self.output_notes.pop("skip", None)
        self.tray.refresh_top()

        def finished(reply=None, error=None):
            self.skip_busy = False
            self.skip_after = time.monotonic() + 1
            accepted = isinstance(reply, dict) and len(reply) == 1 and reply.get("ok") is True
            current = self.output_checks.get("skip") is check
            if current:
                self.output_checks.pop("skip")
            if current and self.reachable and not accepted:
                self.output_notes["skip"] = (str(error) if isinstance(error, ScopeError)
                                             else "Couldn't confirm the skip.")
            self.tray.refresh_top()
            self.root.after(1000, ready)

        def ready():
            remaining = self.skip_after - time.monotonic()
            if remaining > 0:
                self.root.after(int(remaining * 1000) + 1, ready)
            else:
                self.tray.refresh_top()

        self.submit(self.control, self.backend.skip, finished, lambda error: finished(error=error))

    def schedule_playback_refresh(self):
        if self.playback_timer is not None:
            self.root.after_cancel(self.playback_timer)
            self.playback_timer = None
        until = self.playback()
        if until:
            def expired():
                self.playback_timer = None
                self.tray.refresh_top()

            self.playback_timer = self.root.after(max(1, min(2_147_483_647, int((until - time.time()) * 1000) + 1)),
                                                 expired)

    def output_action(self, method, value=None):
        if method == "skip":
            self.skip()
            return
        backend = self.backend
        if (not backend or not self.reachable or self.output_pending or "confirm" in self.windows
                or self.talk.capture or self.talk.pending):
            return
        if method == "speaker":
            if hasattr(self.tray, "collapse_speaker_output"):
                self.tray.collapse_speaker_output()
            speaker, devices = outputs(self.state, self.device)
            destination = next((row.name for row in devices if row.id == value and row.presence == "Online"), "")
            if value == speaker or not destination:
                return
        elif method != "mute":
            return
        self.talk.cancel_reply()
        revision = self.output_revision
        self.output_revision += 1  # A read already in progress must not win over this write.
        pending = self.output_pending = (method, value)
        self.output_checks.pop(method, None)
        self.output_feedback = f"Switching to {destination}…" if method == "speaker" else ""
        self.tray.last_output_announcement = None
        self.tray.refresh_top()

        def done(state):
            if self.output_pending is not pending:
                return
            matches = (valid_output_state(state)
                       and (state.get("speaker") == value if method == "speaker" else state.get("muted") is value))
            if not matches:
                failed(None)
                return
            self.output_pending = None
            self.output_feedback = ""
            self.output_notes.pop(method, None)
            if method == "speaker" and hasattr(self.tray, "collapse_speaker_output"):
                self.tray.collapse_speaker_output()
            if revision + 1 == self.output_revision:
                self.snapshot(state, clear_skip=False)
            else:
                self.refresh_outputs()
            self.tray.refresh_top()

        def failed(error):
            if self.output_pending is not pending:
                return
            self.output_pending = None
            self.output_feedback = ""
            if self.reachable is not True:
                return
            if isinstance(error, ScopeError):
                self.output_notes[method] = str(error)
            else:
                self.read_output_feedback(backend, method)
            self.tray.refresh_top()

        self.submit(self.control, lambda: getattr(backend, method)(value), done, failed)

    def read_output_feedback(self, backend, method):
        check = self.output_checks[method] = object()
        field = "speaker" if method == "speaker" else "muted"

        def loaded(state):
            if self.output_checks.get(method) is not check or self.reachable is not True:
                return
            self.output_checks.pop(method)
            if valid_output_state(state) and state.get("you") == self.device:
                if self.state.get(field) != state[field]:
                    self.snapshot(dict(self.state, **{field: state[field]}), clear_skip=False)
                self.output_notes[method] = "Couldn't confirm. Showing what the hub reports."
            else:
                self.output_notes[method] = "Couldn't confirm. Couldn't reach the hub."
            self.tray.refresh_top()

        self.submit(self.readers, backend.state, loaded, lambda _: loaded(None))

    def failure(self, exc):
        # Error text from a token-bearing request may include user-supplied input.
        self.notice(str(exc) if isinstance(exc, BackendError) else "Hearwire action failed.", show=True)

    def panel_data(self):
        from .panel import panel_model
        from .playback_meter import thread_fingerprint

        speaking = self.state.get("speaking")
        audible_voice = (speaking.get("voice") if isinstance(speaking, dict) and speaking.get("origin") == self.device
                         else None)
        playback_voice = self.voice_names.get(audible_voice) if isinstance(audible_voice, str) else None
        playing = bool(self.playback())
        model = panel_model(paired=self.backend is not None and not self.pairing_rejected, reachable=self.reachable,
                            state=self.state, device=self.device, status=self.status,
                            counts=self.needs_you_counts(),
                            talk=bool(self.backend and self.backend.push_enabled and self.recipient_rows != ()),
                            wake=self.wake_available(), mic=self.mic_active,
                            has_connected=self.has_connected, last_name=self.output_names.get(
                                self.state.get("speaker"), "") if isinstance(self.state.get("speaker"), str) else "",
                            playing=playing, default_voice_name=self.default_voice_name,
                            playback_voice_name=playback_voice)
        target = self.talk_target()
        fallback_session = target or (self.recipient_rows[0] if getattr(self, "recipient_rows", None) else None)
        recent_lines = objects(self.state.get("recent"))
        speaker_id = model.get("speaker_id") or ""
        routed = next((r for r in recent_lines if r.get("device") == speaker_id and r.get("text")), None)
        speaking_dict = speaking if isinstance(speaking, dict) else {}
        heading_agent = (speaking_dict.get("agent")
                         or (routed.get("agent") if isinstance(routed, dict) else None)
                         or (fallback_session.get("agent") if isinstance(fallback_session, dict) else "")
                         or "")
        heading_model = (fallback_session.get("model") if isinstance(fallback_session, dict) else "") or ""
        heading_origin = (speaking_dict.get("origin")
                          or (routed.get("origin") if isinstance(routed, dict) else None)
                          or (fallback_session.get("origin") if isinstance(fallback_session, dict) else "")
                          or speaker_id)
        heading_device = (fallback_session.get("machine") if isinstance(fallback_session, dict)
                          and fallback_session.get("origin") == heading_origin else "") or ""
        routed_title = plain(routed.get("text"), 160).strip() if isinstance(routed, dict) else ""
        attention_count = int((self.counts or {}).get("attention_threads") or 0) + len(self.needs_you_approvals())
        capture = self.talk.capture
        tap = capture is not None and getattr(capture, "mode", None) == "tap"
        destination = getattr(capture, "target", None) if tap else self.thread_key(target) if target else None
        if isinstance(self.backend, LocalBackend) and model["connected"]:
            model["connection"] = "Local"
        model.update(status=self.status, pairing_rejected=self.pairing_rejected, can_skip=self.can_skip(playing),
                     show_captions=self.settings.get("show_captions") is not False,
                     wake_enabled=self.wake_enabled, wake_error=self.wake_error,
                     output_pending=self.output_pending, output_notes=dict(self.output_notes),
                     output_feedback=self.output_feedback,
                     wake_mic=bool(self.wake and self.wake.mic) and not self.mic_active,
                     target=self.talk_destination(target),
                     capture_target=self.capture_destination if tap or self.talk.pending_dictation else "",
                     reply_thread=thread_fingerprint(*destination) if destination else b"",
                     face_hint=self.settings.get("talk_face_seen") is not True,
                     no_recipients=self.recipient_rows == (),
                     opening=bool(self.talk.capture and self.talk.capture.mode == "tap" and not self.mic_active),
                     opening_since=getattr(self, "capture_started", None),
                     voice_failure=self.voice_failure(),
                     transcribing=bool(self.talk.pending),
                     capture_label=("Recording limit approaching"
                                    if self.talk.capture and getattr(self.talk.capture, "limit_warned", False)
                                    else self.capture_label),
                     portrait_confirmed_at=self.talk.last_confirmed_at,
                     elapsed=int(time.monotonic() - self.mic_started) if self.mic_started is not None else 0,
                     local=self.backend is None and not self.smoke and self.local_available(),
                     talk_key=self.registered_key, escape_registered=2 in self.root.hotkeys,
                     update_badge=self.updates.badge() if self.backend is not None else None,
                     heading_agent=heading_agent, heading_model=heading_model,
                     heading_origin=heading_origin, heading_device=heading_device,
                     routed_title=routed_title, attention_count=attention_count)
        return model

    @staticmethod
    def thread_key(row):
        return row["origin"], row["thread"]

    @staticmethod
    def thread_identity(row):
        label = plain(row.get("name") or row.get("label"), 120) or "Untitled thread"
        agent = plain(row.get("agent"), 32)
        machine = plain(row.get("machine") or row.get("origin"), 120)
        return " · ".join(value for value in (agent, label, machine) if value)

    def full_recipient(self, row):
        return self.thread_identity(row) + " · " + plain(row["origin"], 120) + "/" + plain(row["thread"], 200)

    @staticmethod
    def recipient_tail(thread):
        identifier = plain(thread, 200)
        return "…" + identifier[-12:] if len(identifier) > 12 else identifier

    def recipient_labels(self, choices, *, fit=None, fit_machine=None):
        labels = [self.thread_identity(row) for row in choices]
        stems = labels[:]
        tails = [""] * len(choices)
        if fit is not None:
            for i, row in enumerate(choices):
                machine = plain(row.get("machine") or row.get("origin"), 120)
                stems[i] = labels[i].removesuffix(" · " + machine)
                tails[i] = " · " + fit_machine(machine) if machine else ""
                labels[i] = fit(stems[i], tails[i])
        for label in set(labels):
            matches = [i for i, value in enumerate(labels) if value == label]
            if len(matches) < 2:
                continue
            ids = [plain(f'{choices[i]["origin"]}/{choices[i]["thread"]}', 321) for i in matches]
            for length in range(1, 11 if fit else 25):
                identities = [ident[-length:] for ident in ids]
                if len(set(identities)) == len(ids):
                    break
            else:
                hashes = [hashlib.sha256(ident.encode()).hexdigest() for ident in ids]
                identities = next(([digest[:size] for digest in hashes] for size in range(6, 65)
                                    if len({digest[:size] for digest in hashes}) == len(ids)),
                                   [str(i + 1) for i in matches])
            for i, tail in zip(matches, identities):
                suffix = tails[i] + " · …" + tail
                labels[i] = fit(stems[i], suffix) if fit else f"{label} · …{tail}"
        return labels

    def note_spoken(self, data):
        backend, device = self.backend, self.device
        origin = data.get("origin")
        cross_machine = self.state.get("desktop_cross_machine") is True
        if not backend or not isinstance(origin, str) or not origin:
            return
        if data.get("device") != device and not cross_machine:
            return
        if origin != device and not cross_machine:
            return
        thread = data.get("thread")
        if not isinstance(thread, str) or not thread:
            return
        self.spoken_receipt, self.spoken_target = data, None
        self.tray.refresh_top()
        self.refresh_recipients(force=True)

    def refresh_open_inbox(self):
        for key in ("attention_threads", "snoozed_threads"):
            refresh = getattr(self.windows.get(key), "refresh_inbox", None)
            if refresh is not None:
                refresh()

    def note_approval_event(self, data):
        if not isinstance(data, dict):
            return
        approvals_view = self.windows.get("approvals")
        if approvals_view is not None and hasattr(approvals_view, "refresh_approvals"):
            approvals_view.refresh_approvals()
        attention = self.windows.get("attention_threads")
        if attention is not None and hasattr(attention, "refresh_approvals"):
            attention.refresh_approvals()
        if self.tray.popup is not None:
            self.refresh_pending_approvals()
            self.tray.refresh_top()

    def note_attention_rows(self, rows):
        """Remember which inbox rows are delegated, so approvals from them leave Needs you too."""
        delegated = threads.delegated_keys(rows)
        if delegated != getattr(self, "attention_delegates", None):
            self.attention_delegates = delegated
            if self.tray.popup is not None:
                self.tray.refresh_top()

    def needs_you_approvals(self):
        """Pending approvals that count toward Needs you: none from a delegated/subagent thread."""
        delegated = (getattr(self, "session_delegates", None) or set()) | (
            getattr(self, "attention_delegates", None) or set())
        return threads.needs_you_approvals(getattr(self, "approval_requests", None) or (), delegated)

    def needs_you_counts(self):
        """The hub's desktop counts, less this PC's approvals from delegated/subagent threads."""
        counts = self.counts or {}
        pending = counts.get("pending_approvals")
        if type(pending) is not int:
            return counts
        own = lambda rows: sum(1 for row in rows if isinstance(row, dict) and row.get("origin") == self.device)
        hidden = own(getattr(self, "approval_requests", None) or ()) - own(self.needs_you_approvals())
        return dict(counts, pending_approvals=max(0, pending - hidden)) if hidden > 0 else counts

    def refresh_pending_approvals(self):
        backend = self.backend
        if not backend or not getattr(backend, "voice_enabled", False) or not self.reachable:
            self.approval_requests = ()
            self.desktop_approve_enabled = False
            return
        if getattr(self, "_approvals_loading", False):
            return
        self._approvals_loading = True

        def loaded(payload):
            self._approvals_loading = False
            self.desktop_approve_enabled = False
            if isinstance(payload, dict) and isinstance(payload.get("requests"), list):
                self.approval_requests = tuple(r for r in payload["requests"] if isinstance(r, dict))
                self.desktop_approve_enabled = payload.get("desktop_approve") is True
            else:
                self.approval_requests = ()
            badge = getattr(self.windows.get("attention_threads"), "refresh_approvals", None)
            if badge is not None:
                badge()
            if self.tray.popup is not None:
                self.tray.refresh_top()

        self.submit(self.readers, backend.approvals, loaded, lambda _: loaded(None), show_scope_notice=False)

    @staticmethod
    def eligible_recipients(sessions):
        return tuple(row for row in objects(sessions) if all(isinstance(row.get(key), str) and row[key]
                     for key in ("origin", "thread")) and row.get("route") in
                     ("t3", "tmux", "pty", "local", "mcp") and row.get("online") is not False)

    def recipient_current(self, backend, target):
        if self.backend is not backend or self.suspended or not self.reachable:
            return False
        return any(self.thread_key(row) == self.thread_key(target)
                   for row in self.eligible_recipients(backend.sessions()))

    def watch_recipients(self):
        if (self.smoke or not self.backend or not self.backend.push_enabled or not self.reachable
                or not self.tray.wake_surface_visible() or self.recipient_timer is not None):
            return
        self.refresh_recipients()
        self.recipient_timer = self.root.after(8000, self.poll_recipients)

    def poll_recipients(self):
        self.recipient_timer = None
        self.watch_recipients()

    def stop_recipient_watch(self):
        if self.recipient_timer is not None:
            self.root.after_cancel(self.recipient_timer)
            self.recipient_timer = None

    def refresh_recipients(self, *, force=False):
        backend, receipt = self.backend, self.spoken_receipt
        if not backend or not backend.push_enabled or not self.reachable or (self.recipient_request and not force):
            return
        request = self.recipient_request = object()
        def loaded(sessions):
            if self.recipient_request is not request:
                return
            self.recipient_request = None
            self.recipient_rows = None if sessions is None else self.eligible_recipients(sessions)
            if sessions is not None:
                self.session_delegates = threads.delegated_keys(objects(sessions))
            target_origin = receipt.get("origin", self.device) if isinstance(receipt, dict) else self.device
            self.spoken_target = next((row for row in self.recipient_rows or () if receipt
                                       and row.get("origin") == target_origin and row.get("thread") == receipt["thread"]),
                                      None)
            self.tray.refresh_top()

        self.submit(self.readers, backend.sessions, loaded, lambda _: loaded(None))

    def ui_thread_hint(self):
        selection = getattr(self, "thread_selection", None)
        if (isinstance(selection, tuple) and len(selection) == 2
                and all(isinstance(part, str) and part for part in selection)
                and ("thread" in self.windows or "threads" in self.windows)):
            return selection
        return None

    def talk_target(self):
        return self.spoken_target

    @staticmethod
    def talk_destination(target):
        if not target:
            return ""  # No recipient row text until a thread is chosen.
        agent = plain(target.get("agent"), 32).strip() or "Agent"
        name = plain(target.get("name") or target.get("label"), 120).strip() or "Untitled thread"
        return f"To {agent} · {name}"

    def load_digest(self, loaded):
        backend, origin = self.backend, self.device
        if not backend or not backend.voice_enabled or not self.reachable:
            loaded(None)
            return
        self.submit(self.readers, lambda: backend.digest(origin).get("count")
                    if backend.supports_digest(origin) else None, loaded, lambda _: loaded(None))

    def quick_menu(self):
        connected = self.backend is not None and self.reachable is True
        muted = self.state.get("muted") is True
        items = [("Open Hearwire", self.show_running)]
        if "confirm" in self.windows:
            return items + [(None, None), ("Quit Hearwire", self.quit)]
        if self.talk.capture or self.talk.pending:
            return items + [("Cancel voice capture", self.cancel_talk), (None, None), ("Quit Hearwire", self.quit)]
        if connected and not getattr(self, "output_pending", None):
            items.append(("Mute", lambda: self.output_action("mute", not muted), muted))
        if connected and self.can_skip():
            items.append(("Skip", self.skip))
        if self.tray.popup is not None:
            # A pinned panel passes clicks through, so the tray is always a way to unpin or hide it.
            items += [(None, None), ("Pin panel", self.tray.toggle_pin, self.tray.pinned)]
            if self.tray.pinned:
                items.append(("Hide Hearwire", self.tray.close_panel))
        items.append((None, None))
        # Threads and Needs attention stay visible whenever this PC is paired, even
        # while the hub is reconnecting, so a brief disconnect never hides the only
        # way to reach them; the pages themselves show the offline status.
        if self.backend is not None:
            items.append(("Threads", self.open_threads))
            items.append(("Needs attention", self.open_attention))
        items.append(("Settings", self.open_settings if self.backend else self.open_pairing))
        items.append(("Health", self.show_health))
        items.append((None, None))
        items.append(("Quit Hearwire", self.quit))
        return items

    def enter_page(self, key):
        if key != "notice":
            self.stop_preview()
            self.stop_recipient_watch()
            if hasattr(self.tray, "collapse_speaker_output"):
                self.tray.collapse_speaker_output()
        browsing_during_dictation = key in ("threads", "thread") and self.talk.pending_dictation
        if (key not in ("mic", "notice") and (self.talk.capture or self.talk.pending and not browsing_during_dictation)
                or key not in ("echo", "confirm", "notice") and self.talk.delivery_phase and self.talk.draft):
            self.cancel_talk()
        if key not in ("mic", "echo", "notice"):
            self.pause_auto_send()
        if key not in ("confirm", "echo", "notice") and (sheet := self.windows.get("confirm")) is not None:
            sheet.on_back()

    def window(self, key, title, *, close=None):
        self.enter_page(key)
        self.dismiss(key)
        self.windows[key] = self.tray.new_page(key, title, close or (lambda: self.dismiss(key)))
        return self.windows[key]

    def dialog(self, key, title, *, close=None, scroll=False, window=None):
        from .theme import Dialog
        from .tray import _MANUAL_SCROLL_PAGES, _WORKSPACE_PAGES

        window = self.window(key, title, close=close) if window is None else window
        theme = self.root.theme
        workspace = key in _WORKSPACE_PAGES
        manual_scroll = key in _MANUAL_SCROLL_PAGES
        if key in ("pairing", "pair_phone", "threads", "thread", "new_thread", "thread_questions",
                   "snoozed_threads", "attention_threads") and not theme.forms_styled:
            theme.style_forms()
        def height():
            return max(theme.px(48), self.tray.panel_limits()[1] - theme.px(166 if key == "confirm" else 100))

        use_scroll = scroll if manual_scroll else key != "notice"
        return Dialog(window, theme, title, scroll_height=height if use_scroll else None,
                      fixed_height=workspace, before_menu=self.pause_auto_send)

    def dismiss(self, key):
        if key == "settings":
            self.stop_preview()
        if key == "mic":
            self.compact_talk = None
        if key == "confirm":
            self.confirm_parent = None
        window = self.windows.pop(key, None)
        if window:
            if key == "pairing" and (pending_backend := getattr(window, "pending_backend", None)) is not None:
                pending_backend.shutdown()
            if key == "echo":
                self.shortcut_arm = None
                self.talk.pause_auto_send()
                self.root.key(2)
            if key == "notice":
                if self.status == getattr(window, "notice_text", None):
                    self.status = ""
                self.tray.rendered = None
            stop_watching = getattr(window, "stop_modal_watch", None)
            if stop_watching is not None:
                stop_watching()
            if window is self.confirm_parent:
                self.dismiss("confirm")
            self.root.theme.clear_annotations(window)
            window.host.drop(window)
            self.tray.refresh_top()
            if key == "settings" and self.tray.popup is not None and not self.root.theme.low_resource:
                self.root.after(300, self.warm_settings)

    def ask(self, parent, title, message, *, yes, no=lambda: None):
        existing = self.windows.get("confirm")
        if existing is not None:
            if parent.winfo_exists():
                no()
            existing.default_no.focus_force()
            return existing
        self.pause_auto_send()
        def answer(approved):
            if self.windows.get("confirm") is not confirmation.window:
                return
            self.dismiss("confirm")
            if parent.winfo_exists():
                (yes if approved else no)()

        parent.update_idletasks()
        confirmation = self.dialog("confirm", title, close=lambda: answer(False))
        accepting_at = float("inf")
        opening_point = parent.winfo_pointerxy()

        def mapped(event):
            nonlocal accepting_at
            if event.widget is confirmation.window and accepting_at == float("inf"):
                accepting_at = time.monotonic() + self.tray.shell.double_click_time() / 1000

        def choose(approved):
            if time.monotonic() >= accepting_at:
                answer(approved)

        confirmation.window.bind("<Map>", mapped, add="+")
        self.confirm_parent = parent
        address, separator, rest = message.partition("\n\n")
        if title == "Review hub address" and separator:
            confirmation.reading_surface(address, lines=5, inset=(14, 12))
            confirmation.reading_surface(rest, lines=10, style="TFrame", inset=(0, 10))
        else:
            confirmation.reading_surface(message, lines=12, style="TFrame", inset=(0, 0))
        controls = confirmation.actions(("No", lambda: answer(False)), ("Yes", lambda: choose(True)),
                                        primary="No", primary_style="Ink.Dialog.TButton")

        def deliberate(event):
            nonlocal accepting_at
            # Ignore a trailing click at the point where the sheet opened.
            # A press on a different target or a focused key is a new decision.
            if event.keysym in ("Return", "space") or max(
                    abs(event.x_root - opening_point[0]), abs(event.y_root - opening_point[1])) > parent.winfo_pixels("4p"):
                accepting_at = 0

        for sequence in ("<ButtonPress-1>", "<KeyPress-Return>", "<KeyPress-space>"):
            controls["Yes"].bind(sequence, deliberate, add="+")
        confirmation.window.default_no = confirmation.window.preferred_focus = controls["No"]
        return confirmation.window

    def notice(self, text, show=False):
        message = self.status = plain(text, 500, multiline=True)
        self.status_at = time.monotonic()
        self.tray.refresh_top()
        if self.compact_talk:
            self.refresh_compact_talk()
        if (self.settings.get("notifications") is True and not self.smoke
                and (self.status == "Message delivered."
                     or self.status.startswith(("Delivery: delivered", "Delivery: sent")))):
            self.tray.notify(self.status)
        if show:
            from tkinter import ttk
            from .panel import button

            notice = self.dialog("notice", "Hearwire")
            self.status = notice.window.notice_text = message
            self.tray.rendered = None
            body = ttk.Frame(notice.body, style="Notice.TFrame", padding=(notice.px(10), notice.px(8)))
            body.pack(fill="x", pady=(notice.px(12), 0))
            body.columnconfigure(1, weight=1)
            glyph = notice.theme.icon("Notice")
            if glyph is not None:
                ttk.Label(body, image=glyph, style="NoticeCopy.TLabel").grid(
                    row=0, column=0, padx=(0, notice.px(8)))
            ttk.Label(body, text=message, style="NoticeCopy.TLabel", wraplength=notice.px(242),
                      justify="left").grid(row=0, column=1, sticky="ew")
            button(body, "Close", lambda: self.dismiss("notice"), "Notice.Dialog.TButton").grid(
                row=0, column=2, padx=(notice.px(8), 0))

    def show_home(self, message=""):
        if self.recovery_notice:
            message = "\n".join(filter(None, (message, self.recovery_notice)))
            self.recovery_notice = None
        for key in tuple(self.windows):
            self.dismiss(key)
        self.tray._open()
        if not self.settings.get("tray_tip_seen"):
            tip = "Hearwire lives under the arrow by the clock. Drag its icon out to keep it visible."
            message = f"{message}\n{tip}" if message else tip
            try:
                preferences = dict(self.settings, tray_tip_seen=True)
                save_settings(self.config, preferences)
                self.settings = preferences
            except OSError:
                pass
        if message:
            self.notice(message, show=True)

    def show_running(self):
        pages = self.tray.pages
        if self.backend is None and (pages is None or pages.current is pages.home):
            self.open_pairing()
        else:
            self.tray._open()

    def show_recovery_notice(self):
        # The panel calls this each time it shows: the moment the at-most-daily update check is due.
        updates = getattr(self, "updates", None)
        if updates is not None:
            updates.maybe_check()
        if self.recovery_notice:
            message, self.recovery_notice = self.recovery_notice, None
            self.notice(message, show=True)

    def remember_pin(self, pinned, compact_position=None):
        changes = {"tray_pinned": pinned}
        if pinned and compact_position is not None:
            changes["tray_compact_position"] = list(compact_position)
        elif not pinned and "tray_compact_position" in self.settings:
            changes["tray_compact_position"] = None
        self.save_panel_preferences(**changes)

    def remember_compact_position(self, position):
        if list(position) != self.settings.get("tray_compact_position"):
            self.save_panel_preferences(tray_compact_position=list(position))

    def set_panel_compact(self, compact):
        # The Pill strip layout; expanding returns to Portrait/Text only, which the portrait flag records.
        self.save_panel_preferences(tray_compact=compact, panel_layout="pill" if compact else None)

    def save_panel_preferences(self, **changes):
        if not self.smoke:
            preferences = dict(self.settings)
            for key, value in changes.items():
                if value is None:
                    preferences.pop(key, None)
                else:
                    preferences[key] = value
            try:
                save_settings(self.config, preferences)
            except OSError as exc:
                self.failure(exc)
                return False
            else:
                self.settings = preferences
        return True

    def start_surface(self, *, quiet=False):
        if not quiet:
            if self.backend is None:
                self.open_pairing()
            else:
                self.show_home()

    def show_push(self):
        from .panel import talk_control

        self.return_to_hidden = self.tray.popup is None
        recording = self.dialog("mic", "Voice capture", close=self.cancel_talk)
        self.compact_talk = talk_control(self.tray, recording.body, self.panel_data())
        if self.talk_press is None:
            recording.window.preferred_focus = self.compact_talk[0]

    def talk_page_visible(self):
        return self.tray.popup is not None and self.tray.pages.current is self.tray.pages.home

    def refresh_compact_talk(self):
        if self.compact_talk:
            if self.mic_active or self.talk.capture or (self.talk.pending and not self.talk.pending_dictation):
                self.compact_talk[1](self.panel_data())
            else:
                self.dismiss("mic")

    def bind_tap(self, widget, *, control=None, on_disabled=None):
        button = control if control is not None else widget

        def visual(*states):
            button.state(list(states))
            repaint = getattr(button, "repaint_press", None)
            if repaint is not None:
                repaint()

        def press(event, kind="pointer"):
            if button.instate(["disabled"]):
                if on_disabled is not None and kind == "pointer":
                    on_disabled()
                return "break"
            if self.tray.passive is not True:
                button.focus_set()
            visual("pressed")
            self.press_talk(button, kind=kind, event_tick=event.time)
            return "break"

        def release(event, kind="pointer"):
            visual("!pressed")
            self.release_talk(button, kind=kind, event_tick=event.time)
            return "break"

        widget.bind("<ButtonPress-1>", press)
        widget.bind("<ButtonRelease-1>", release)
        if control is not None:
            widget.bind("<Enter>", lambda _event: visual("active"), add="+")
            widget.bind("<Leave>", lambda _event: visual("!active"), add="+")
        if control is None:
            for key in ("space", "Return"):
                widget.bind(f"<KeyPress-{key}>", lambda event: press(event, "key"))
                widget.bind(f"<KeyRelease-{key}>", lambda event: release(event, "key"))

    def recording(self, active):
        self.mic_active = active
        self.mic_started = time.monotonic() if active else None
        if (active and self.talk.capture and self.talk.capture.recipient_changed is True
                and self.talk.capture.dictation is None):
            self.capture_destination = self.capture_label = self.talk_destination(None)
            self.spoken_target = None
        if (active and self.talk.capture and self.talk.capture.mode == "tap"
                and self.settings.get("talk_face_seen") is not True):
            self.settings["talk_face_seen"] = True
            self.root.after_idle(self.save_talk_face_hint)
        self.icon()
        if not active:
            if self.compact_talk:
                self.root.after_idle(self.refresh_compact_talk)
            else:
                self.dismiss("mic")
        elif (self.talk.capture and self.talk.capture.mode == "tap" and not self.talk_page_visible()
                and not (self.talk.capture.dictation is not None and self.tray.popup is not None
                         and self.tray.pages.current is self.windows.get("thread"))):
            if self.compact_talk:
                self.refresh_compact_talk()
            else:
                self.show_push()
        elif self.talk.capture and self.talk.capture.mode == "reply":
            from tkinter import ttk

            self.return_to_hidden = self.tray.popup is None
            notice = self.dialog("mic", "Microphone open", close=self.cancel_talk)
            bar = ttk.Frame(notice.body, style="Surface.TFrame", padding=(notice.px(12), notice.px(10)))
            bar.pack(fill="x")
            ttk.Label(bar, image=notice.theme.icon("Stop square"), style="SurfaceCopy.TLabel").grid(
                row=0, column=0, rowspan=2, padx=(0, notice.px(10)))
            ttk.Label(bar, text="Microphone open", style="SurfaceHeading.TLabel").grid(row=0, column=1, sticky="w")
            ttk.Label(bar, text="Open after a reply on this PC.", style="SurfaceMeta.TLabel").grid(
                row=1, column=1, sticky="w")
            notice.actions(("Cancel", self.cancel_talk))
        self.tray.refresh_top()

    def save_talk_face_hint(self):
        try:
            save_settings(self.config, self.settings)
        except OSError:
            pass

    def pause_auto_send(self, *, edited=False):
        pending = getattr(self, "shortcut_arm", None)
        self.shortcut_arm = None
        if self.talk.pause_auto_send(edited=edited) or pending is not None:
            self.root.key(2)
            review = self.windows.get("echo")

            def update():
                if review is self.windows.get("echo") and review is not None:
                    review.countdown_label.configure(text=AUTO_SEND_PAUSED, image="")
                    clock = getattr(review, "countdown_icon", None)
                    if clock is not None:
                        clock.pack_forget()
                    bar = getattr(review, "cooldown_bar", None)
                    if bar is not None:
                        bar.pack_forget()
                    hint = getattr(review, "cancel_hint", None)
                    if hint is not None:
                        hint.pack(fill="x", anchor="w")

            self.root.after_idle(update)

    def has_visible_voice_cooldown(self):
        draft = self.talk.draft
        review = self.windows.get("echo")
        return (bool(draft and draft[3] is not None and review is not None and not self.session_locked)
                and 2 in self.root.hotkeys and self.talk._can_auto_send(draft[0])
                and self.tray.shortcut_review_blocker(review, require_passive=False) is None)

    def check_shortcut_countdown(self):
        """Sample only from the outer work queue, before Talk can send on this tick."""
        review = self.windows.get("echo")
        attempt = self.shortcut_arm
        draft = self.talk.draft
        if not draft or (attempt is None and draft[3] is None):
            return
        if review is None:
            blocker = "review"
        elif self.suspended or self.session_locked:
            blocker = "session"
        elif attempt is None and 2 not in self.root.hotkeys:
            blocker = "escape-unavailable"
        elif not self.talk._can_auto_send(draft[0]):
            blocker = "eligibility"
        else:
            blocker = self.tray.shortcut_review_blocker(review)
        if blocker is not None:
            self.block_shortcut_countdown(blocker)
            return
        if attempt is not None and self.shortcut_arm is attempt and self.talk.draft is draft:
            deadline = self.talk.clock() + self.talk.cooldown_seconds(draft[0])
            if draft is not attempt or deadline >= draft[2]:
                self.block_shortcut_countdown("deadline")
                return
            if not self.root.key(2, 0, 0x1b, self.escape_voice):
                self.block_shortcut_countdown("escape-unavailable")
                return
            if self.shortcut_arm is not attempt or self.talk.draft is not draft:
                self.root.key(2)
                return
            self.shortcut_arm = None
            self.talk.draft = (*draft[:3], deadline)
            review.cancel_hint.pack_forget()
            self.paint_voice_countdown(review, deadline)

    def paint_voice_countdown(self, review, deadline):
        remaining = max(0, deadline - self.talk.clock())
        review.countdown_label.configure(text=f"Sending in {remaining:.1f}s. Press Escape to cancel.")
        bar = getattr(review, "cooldown_bar", None)
        raw_total = getattr(review, "cooldown_total", None)
        total = float(raw_total) if type(raw_total) in (int, float) and raw_total > 0 else 2.5
        if bar is not None and type(bar).__module__.startswith("tkinter") and bar.winfo_exists():
            fraction = max(0.0, min(1.0, remaining / total))
            width = max(1, bar.winfo_width())
            height = max(1, bar.winfo_height())
            bar.coords("fill", 0, 0, round(width * fraction), height)

    def block_shortcut_countdown(self, blocker):
        self.pause_auto_send()
        if self.root.errors is not None:
            self.root.errors.countdown_blocked(blocker)

    def _voice_switchable_recipients(self, result, primary_choices):
        seen = {}
        known = getattr(self, "recipient_rows", None) or ()
        for group in (primary_choices, self.eligible_recipients(result.get("sessions")), known):
            for row in group or ():
                if isinstance(row, dict) and row.get("origin") and row.get("thread") and row.get("route") and row.get("online") is not False:
                    key = (row["origin"], row["thread"])
                    if key not in seen:
                        seen[key] = dict(row, via="voice")
        return list(seen.values())

    def echo(self, result, automatic=False):
        shortcut = getattr(self, "shortcut_voice", False)
        if result is not None and 2 in self.root.hotkeys:
            # Transcription is finished. Reserve Escape again only when the countdown arms.
            self.root.key(2)
        self.shortcut_arm = None
        self.dismiss("echo")
        self.dismiss("mic")
        if not result:
            self.restore_hidden()
            if self.tray.passive is True:
                self.root.after_idle(self.tray.finish_passive_voice)
            return
        auto_requested = automatic
        review = self.dialog("echo", "Review voice message", close=self.cancel_talk)
        choices = list(result["candidates"])
        text = plain(result["message"], 4000, multiline=True)
        flagged = result.get("tripwire_risky") is True or result.get("risky") is True
        changed = result.get("recipient_changed") is True
        choose = Talk.needs_choice(result)
        automatic = (automatic and not choose and "confirm" not in self.windows
                     and (not shortcut or self.tray.passive)
                     and self.root.tk_root().grab_current() is None)
        if flagged:
            review.boxed("Review this message carefully before sending.", style="Risk", glyph="Risk", gap=12)
        if result.get("incomplete") is True:
            review.boxed("Incomplete recording. The 30-second limit was reached.", style="Risk", glyph="Risk", gap=12)
        if result.get("uncertain") is True:
            review.boxed("Check this transcript. Some words may have been misheard.", gap=12)
        if changed:
            review.boxed("Recipient changed. Choose a recipient before sending.", style="Risk", glyph="Risk", gap=12)
        chooser = None

        def attach_recipient_fitting(combo, pool):
            def fit_recipients(event):
                width = (event.width - review.px(56)) * 96 / review.theme.dpi
                if width <= 0 or width == getattr(combo, "recipient_width", None):
                    return
                combo.recipient_width = width
                index = combo.current()
                theme = review.theme
                labels = self.recipient_labels(
                    pool, fit=lambda stem, tail: theme.trim(stem + tail, width, theme.dialog_field_font,
                                                            keep_tail=tail),
                    fit_machine=lambda machine: theme.trim(machine, 62, theme.dialog_field_font))
                combo.configure(values=labels)
                if index >= 0:
                    combo.current(index)

            combo.bind("<Configure>", fit_recipients, add="+")

        if choose:
            review.text("Recipient", style="Section.TLabel", gap=5)
            chooser = review.combobox(state="readonly", width=1, values=tuple(self.recipient_labels(choices)))
            chooser.recipient_names = tuple(self.full_recipient(row) for row in choices)
            chooser.set("Choose a recipient")
            chooser.state(["alternate"])
            chooser.accessible_name = "Recipient"
            chooser.pack(fill="x", pady=(0, review.px(10)))
            attach_recipient_fitting(chooser, choices)
        if result.get("dictated") or not choose:
            switchable = [] if result.get("dictated") else self._voice_switchable_recipients(result, choices)
            target = choices[0]
            destination = (self.full_recipient(target) if result.get("dictated") else
                           self.thread_identity(target) + " · " + self.recipient_tail(target["thread"]))
            real_tk_body = type(getattr(review, "body", None)).__module__.startswith("tkinter")
            if len(switchable) > 1 and real_tk_body:
                from tkinter import ttk
                from .brand_icons import brand_photo, os_photo

                to_header = ttk.Frame(review.body)
                to_header.pack(fill="x", pady=(0, review.px(4)))
                ttk.Label(to_header, text="To", style="Section.TLabel").pack(side="left")
                dest_holder = ttk.Frame(review.body)
                dest_holder.pack(fill="x", pady=(0, review.px(10)))
                dest_line = ttk.Frame(dest_holder)
                dest_line.pack(fill="x", anchor="w")
                if isinstance(getattr(review.theme, "colors", None), dict):
                    b_img = brand_photo(review.theme, target.get("agent") or target.get("provider"),
                                        target.get("model"), size=14)
                    if b_img is not None:
                        b_lbl = ttk.Label(dest_line, image=b_img)
                        b_lbl.image = b_img
                        b_lbl.pack(side="left", padx=(0, review.px(5)))
                    o_img = os_photo(review.theme, name=target.get("machine") or "",
                                     origin=target.get("origin") or "", size=13, ink_role="muted")
                    if o_img is not None:
                        o_lbl = ttk.Label(dest_line, image=o_img)
                        o_lbl.image = o_img
                        o_lbl.pack(side="left", padx=(0, review.px(5)))
                label = ttk.Label(dest_line, text=destination, style="Section.TLabel",
                                  wraplength=review.px(320), justify="left")
                label.accessible_name = self.full_recipient(target)
                label.pack(side="left", fill="x", expand=True, anchor="w")

                def open_recipient_switcher():
                    nonlocal chooser, choices
                    self.pause_auto_send()
                    change_btn.pack_forget()
                    dest_line.pack_forget()
                    choices = list(switchable)
                    chooser = review.combobox(parent=dest_holder, state="readonly", width=1,
                                              values=tuple(self.recipient_labels(choices)))
                    chooser.recipient_names = tuple(self.full_recipient(row) for row in choices)
                    chooser.accessible_name = "Recipient"
                    chooser.pack(fill="x")
                    attach_recipient_fitting(chooser, choices)
                    current_idx = next((i for i, r in enumerate(choices)
                                        if (r["origin"], r["thread"]) == (target["origin"], target["thread"])), 0)
                    chooser.current(current_idx)
                    review.window.delivery_recipient = chooser

                    def switched(_event):
                        idx = chooser.current()
                        if 0 <= idx < len(choices):
                            chosen_card = choices[idx]
                            self.talk.retarget_draft(chosen_card)
                            chooser.accessible_name = "Recipient: " + chooser.recipient_names[idx]
                            if self.root.theme.accessibility is not None:
                                self.root.theme.accessibility.annotate(chooser)

                    chooser.bind("<<ComboboxSelected>>", switched)
                    chooser.focus_set()

                change_btn = ttk.Button(to_header, text="Change…", style="Quiet.TButton",
                                        command=open_recipient_switcher)
                if hasattr(review.theme, "icon"):
                    swap_ico = review.theme.icon("Swap", size=12, ink="accent_ink", gap=4)
                    if swap_ico is not None:
                        change_btn.configure(image=swap_ico, compound="left")
                change_btn.accessible_name = "Change recipient"
                change_btn.pack(side="right")
            else:
                review.text("To", style="Section.TLabel", gap=4)
                if real_tk_body and isinstance(getattr(review.theme, "colors", None), dict):
                    from tkinter import ttk
                    from .brand_icons import brand_photo, os_photo

                    dest_line = ttk.Frame(review.body)
                    dest_line.pack(fill="x", pady=(0, review.px(10)))
                    b_img = brand_photo(review.theme, target.get("agent") or target.get("provider"),
                                        target.get("model"), size=14)
                    if b_img is not None:
                        b_lbl = ttk.Label(dest_line, image=b_img)
                        b_lbl.image = b_img
                        b_lbl.pack(side="left", padx=(0, review.px(5)))
                    o_img = os_photo(review.theme, name=target.get("machine") or "",
                                     origin=target.get("origin") or "", size=13, ink_role="muted")
                    if o_img is not None:
                        o_lbl = ttk.Label(dest_line, image=o_img)
                        o_lbl.image = o_img
                        o_lbl.pack(side="left", padx=(0, review.px(5)))
                    label = ttk.Label(dest_line, text=destination, style="Section.TLabel",
                                      wraplength=review.px(320), justify="left")
                    label.accessible_name = self.full_recipient(target)
                    label.pack(side="left", fill="x", expand=True, anchor="w")
                else:
                    label = review.text(destination, style="Section.TLabel", gap=10)
                    label.accessible_name = self.full_recipient(target)
        review.text("Voice draft", style="Section.TLabel", gap=5)
        original_text = text
        editor = review.reading_surface(text)
        editor.configure(state="normal", undo=True)
        editor.edit_modified(False)
        review.window.voice_editor = editor

        def draft_edited(_event):
            if editor.edit_modified():
                editor.edit_modified(False)
                self.pause_auto_send(edited=True)

        editor.bind("<ButtonPress-1>", lambda _event: self.pause_auto_send(), add="+")
        editor.bind("<KeyPress>", lambda _event: self.pause_auto_send(), add="+")
        editor.bind("<<Modified>>", draft_edited, add="+")
        if automatic:
            if shortcut:
                self.shortcut_arm = self.talk.draft
                hwnd = self.tray.panel_handle()
                review.window.stop_modal_watch = (self.root.watch_modal(self.pause_auto_send, interaction_window=hwnd)
                                                 if hwnd else None)
                if review.window.stop_modal_watch is None:
                    self.shortcut_arm = None
            else:
                hwnd = self.tray.panel_handle()
                review.window.stop_modal_watch = (self.root.watch_modal(self.pause_auto_send, interaction_window=hwnd)
                                                 if hwnd else None)
            automatic = review.window.stop_modal_watch is not None
            if automatic and not shortcut:
                automatic = self.root.key(2, 0, 0x1b, self.escape_voice)
        if automatic:
            from tkinter import ttk

            row = ttk.Frame(review.body)
            row.pack(fill="x", pady=(review.px(12), 0))
            clock_icon = self.root.theme.icon("Clock")
            if clock_icon is not None and automatic:
                review.window.countdown_icon = ttk.Label(row, image=clock_icon)
                review.window.countdown_icon.pack(side="left", padx=(0, review.px(8)))
            seconds = self.talk.cooldown_seconds(result)
            review.window.cooldown_total = seconds
            text = ("Checking review visibility..." if shortcut else f"Sending in {seconds:.1f}s. Press Escape to cancel.")
            review.window.countdown_label = ttk.Label(row, style="NoteMeta.TLabel", text=text)
            review.window.countdown_label.pack(side="left")
            if type(getattr(review, "body", None)).__module__.startswith("tkinter"):
                import tkinter as tk

                theme_colors = self.root.theme.colors
                bar_h = max(3, review.px(4))
                bar = tk.Canvas(review.body, height=bar_h, bd=0, highlightthickness=0,
                                bg=theme_colors.get("surface", theme_colors.get("card", "#2A2B2E")), takefocus=False)
                bar.pack(fill="x", pady=(review.px(6), 0))
                fill_color = theme_colors.get("accent", "#DB2B25")
                bar.create_rectangle(0, 0, review.px(352), bar_h, fill=fill_color, outline="", tags=("fill",))
                bar.bind("<Configure>", lambda event: bar.coords(
                    "fill", 0, 0,
                    round(event.width * max(0.0, min(1.0, (self.talk.draft[3] - self.talk.clock()) / seconds)))
                    if (self.talk.draft and self.talk.draft[3] is not None and seconds > 0) else event.width,
                    event.height), add="+")
                review.window.cooldown_bar = bar
        elif auto_requested and not choose:
            review.window.countdown_label = review.text(AUTO_SEND_PAUSED, style="NoteMeta.TLabel")
        if shortcut:
            review.window.cancel_hint = review.text(SHORTCUT_CANCEL_HINT, style="NoteMeta.TLabel")

        def send():
            index = chooser.current() if chooser is not None else 0
            if self.reachable is not True or not 0 <= index < len(choices):
                return
            if self.talk.delivery_phase != "unknown":
                edited = editor.get("1.0", "end-1c")
                if isinstance(edited, str) and edited != original_text and not self.talk.edit_draft(edited):
                    self.notice("Check the edited message before sending.", show=True)
                    return
                self.talk.send(index if Talk.needs_choice(self.talk.draft[0]) else None)
                return
            if self.talk.wake_allowed is not None:
                return
            draft = self.talk.draft

            def again():
                if self.reachable is True and self.talk.draft is draft and self.talk.delivery_phase == "unknown":
                    self.talk.send(index if Talk.needs_choice(self.talk.draft[0]) else None, resend=True)

            self.ask(review.window, "Send this message again?",
                     "The first attempt may already have arrived. Check the agent before sending again."
                     "\n\nRecipient: " + self.full_recipient(choices[index]), yes=again)

        if auto_requested and not choose:
            def continue_recording():
                if editor.get("1.0", "end-1c") != original_text:
                    self.notice("Send or cancel the edited draft before recording again.", show=True)
                    return
                if result.get("dictated"):
                    target = choices[0]
                    self.dictate_to_thread(target["origin"], target["thread"], session=target)
                else:
                    self.tap_to_talk(shortcut=shortcut)

            add_controls = review.actions(("Add more", continue_recording), inline=True)
            if isinstance(getattr(review.theme, "colors", None), dict) and isinstance(add_controls, dict) and "Add more" in add_controls:
                mic_ico = review.theme.icon("Dictate", size=13, ink="muted", gap=4)
                if mic_ico is not None:
                    add_controls["Add more"].configure(image=mic_ico, compound="left")
        actions = review.actions(("Cancel", self.cancel_talk), ("Send", send), primary="Send")
        if isinstance(getattr(review.theme, "colors", None), dict) and isinstance(actions, dict) and "Send" in actions:
            send_ico = review.theme.icon("Send", size=13, ink="on_accent", gap=5)
            send_dis = review.theme.icon("Send", size=13, ink="disabled_ink", gap=5)
            if send_ico is not None:
                actions["Send"].configure(
                    image=(send_ico, "disabled", send_dis) if send_dis is not None else send_ico,
                    compound="left",
                )
                if hasattr(review, "layout_actions"):
                    review.layout_actions("Cancel", "Send")
        review.window.delivery_status = review.text("", style="NoteMeta.TLabel", gap=8)
        review.window.delivery_status.pack_forget()
        review.window.delivery_actions = actions
        review.window.delivery_recipient = chooser
        review.window.delivery_back = review.header_focus
        review.window.delivery_displayed = ""
        if chooser is not None:
            self.root.theme.control_state(actions["Send"], "disabled")

            def recipient_selected(_event):
                chosen = chooser.current() >= 0
                chooser.state(["!alternate" if chosen else "alternate"])
                chooser.accessible_name = ("Recipient: " + chooser.recipient_names[chooser.current()]
                                           if chosen else "Recipient")
                if self.root.theme.accessibility is not None:
                    self.root.theme.accessibility.annotate(chooser)
                if self.talk.delivery_phase == "unknown":
                    self.delivery_changed("unknown")
                    return
                self.root.theme.control_state(actions["Send"], "normal" if chosen else "disabled")

            chooser.bind("<<ComboboxSelected>>", recipient_selected)
        review.window.preferred_focus = actions["Cancel"]
        return automatic and not shortcut

    def delivery_changed(self, phase):
        if phase not in ("sending", "unknown", "refused", "recipient-unavailable"):
            return
        self.shortcut_arm = None
        self.root.key(2)
        review = self.windows.get("echo")
        buttons = getattr(review, "delivery_actions", None)
        if not isinstance(buttons, dict):
            return
        chooser = review.delivery_recipient
        editor = getattr(review, "voice_editor", None)
        if editor is not None:
            editor.configure(state="disabled" if phase in ("sending", "unknown") else "normal")
        refusal = self.talk.delivery_result.code if phase == "refused" and self.talk.delivery_result else ""
        message, action = {
            "sending": ("", "Sending…"),
            "unknown": ("Couldn't confirm this was sent. Check the agent before sending again.", "Send again…"),
            "refused": (DELIVERY_REFUSALS.get(refusal, "The hub refused this send."), "Send"),
            "recipient-unavailable": ("This recipient is unavailable. Review the recipient before sending.", "Send"),
        }[phase]
        wake_unknown = phase == "unknown" and self.talk.wake_allowed is not None
        if wake_unknown:
            message = "Couldn't confirm this was sent. Check the agent, then say it again if needed."
        for name in ("countdown_label", "countdown_icon", "cooldown_bar", "cancel_hint"):
            label = getattr(review, name, None)
            if label is not None:
                label.pack_forget()
        status = review.delivery_status
        status.configure(text=message)
        if message:
            status.pack(anchor="w", fill="x", pady=(self.root.theme.px(8), 0))
        else:
            status.pack_forget()
        buttons["Cancel"].configure(text="Discard")
        buttons["Send"].configure(text=action, style="Dialog.TButton" if phase == "unknown" else "Primary.Dialog.TButton")
        if chooser is not None:
            self.root.theme.control_state(chooser, "disabled" if phase == "sending" else "readonly")
        enabled = self.reachable is True and phase != "sending" and (chooser is None or chooser.current() >= 0)
        self.root.theme.control_state(buttons["Send"], "normal" if enabled and not wake_unknown else "disabled")
        if wake_unknown:
            buttons["Send"].pack_forget()
        if phase == "unknown" and review.delivery_displayed != phase:
            back = review.delivery_back
            if back is not None:
                review.preferred_focus = back
                if self.tray.passive is not True and self.tray.focus_in_panel():
                    back.focus_set()
                elif self.tray.pages is not None:
                    self.tray.pages.schedule(True)
        review.delivery_displayed = phase

    def restore_hidden(self):
        if self.return_to_hidden:
            self.return_to_hidden = False
            if self.tray.popup is not None and not self.tray.pinned:
                self.tray._dismiss()

    def upload_notice(self, message, *, show=False):
        if show or self.tray.popup is not None:
            self.return_to_hidden = False
            self.notice(message, show=True)
        else:
            self.notice(message)

    def health_details(self):
        if self.pairing_rejected:
            message = PAIRING_REJECTED
        elif not self.backend:
            message = "This PC is unpaired."
        elif isinstance(self.backend, LocalBackend):
            message = "Local Hearwire files are available." if self.reachable else "Local Hearwire files are unavailable."
        else:
            message = "Connected to the hub." if self.reachable else "Hub unavailable. The tray will retry."
        if self.relay:
            message += "\nLocal speaker relay: " + ("connected." if relay_alive(ROOT) else "unavailable.")
        address = self.settings.get("url") or self.settings.get("hub_url")
        if isinstance(address, str) and address:
            try:
                message += "\nHub: " + canonical_origin(address)
            except (BackendError, ValueError):
                pass
        speaker, entries = outputs(self.state, self.device)
        if self.reachable and speaker:
            selected = next(row for row in entries if row.id == speaker)
            message += "\nSpeaker: " + selected.name + " · " + selected.presence
        if self.root.errors and self.root.errors.last_error:
            message += "\nLast recorded tray error: " + self.root.errors.last_error
        if self.status and self.status != getattr(self.windows.get("notice"), "notice_text", None):
            message += "\n" + self.status
        return message

    def show_health(self):
        from tkinter import ttk
        from .panel import button

        health = self.dialog("health", "Hearwire health")
        indicator_row = ttk.Frame(health.body)
        indicator_row.pack(fill="x", pady=(0, health.px(10)))
        indicator = None

        def render_indicator():
            nonlocal indicator
            status, tone = (("Pair again", "Problem") if self.pairing_rejected else
                            ("Connected", "Working") if self.reachable and self.backend else
                            ("Hub unavailable", "Problem") if self.backend else ("Not paired", "Finished"))
            if indicator is not None:
                indicator.destroy()
            indicator = health.theme.status(indicator_row, status, tone)
            indicator.pack(anchor="w")

        render_indicator()
        details = health.reading_surface(self.health_details())
        health.window.preferred_focus = health.actions(("Close", lambda: self.dismiss("health")))["Close"]
        backend, origin = self.backend, self.device
        bar = ttk.Frame(health.body)
        glyph = health.theme.icon("Digest")
        if glyph is not None:
            ttk.Label(bar, image=glyph).pack(side="left", padx=(0, health.px(8)))
        label = ttk.Label(bar, style="Note.TLabel")
        label.pack(side="left")
        feedback = ttk.Label(health.body, style="NoteMeta.TLabel")
        digest_read = None
        connection = object()

        def update_details(text):
            render_indicator()
            details.configure(state="normal", height=max(1, min(8, len(text.splitlines()))))
            details.delete("1.0", "end")
            details.insert("1.0", text)
            details.configure(state="disabled")
            details.accessible_name = text
            self.root.theme.annotate(details)

        def connection_lost():
            nonlocal digest_read, connection
            digest_read = None
            connection = object()
            bar.pack_forget()
            feedback.pack_forget()
            update_details(PAIRING_REJECTED if self.pairing_rejected else "Hub unavailable.")

        def connection_restored():
            update_details(self.health_details())
            load()

        health.window.connection_lost = connection_lost
        health.window.connection_restored = connection_restored

        def read_digest():
            if self.reachable and self.backend is backend:
                started = connection
                feedback.pack_forget()

                def current():
                    return started is connection and self.windows.get("health") is health.window

                def failed(error):
                    if current():
                        if isinstance(error, ScopeError):
                            self.notice(str(error))
                        feedback.configure(text=str(error) if isinstance(error, ScopeError) else "Couldn't confirm.")
                        feedback.pack(anchor="w", after=bar)
                        self.tray.fit_panel()

                self.submit(self.control, lambda: backend.digest(origin, True), lambda _: load() if current() else None,
                            failed, show_scope_notice=False)

        button(bar, "Read aloud", read_digest).pack(side="right")

        def load():
            nonlocal digest_read
            if (self.windows.get("health") is not health.window or self.backend is not backend
                    or not backend or not backend.voice_enabled or not self.reachable):
                return
            check = digest_read = object()

            def loaded(count):
                if digest_read is not check or self.windows.get("health") is not health.window:
                    return
                if type(count) is int and 0 < count <= 50:
                    label.configure(text=f"{count} background {'thread' if count == 1 else 'threads'} finished")
                    bar.pack(fill="x", pady=(health.px(10), 0))
                else:
                    bar.pack_forget()
                self.tray.fit_panel()

            self.load_digest(loaded)

        load()

    def local_available(self):
        return (self.local_root / "speaker").is_file() and not self.relay

    def use_local(self):
        from hook import routing

        if not self.local_available():
            return
        preferences = dict(self.settings, mode="local")
        for key in ("url", "hub_url", "device", "voice_display_name"):
            preferences.pop(key, None)
        try:
            backend = make_backend(preferences, "", routing.device, self.local_root)
            backend.speaker_root = ROOT
            save_token(self.config, "")
            self.legacy_review = None
            save_settings(self.config, preferences)
        except (BackendError, OSError) as exc:
            self.failure(exc)
            return
        self.activate(preferences, backend, routing.device)
        self.dismiss("pairing")
        self.show_home("Connected to local Hearwire.")

    def activate(self, preferences, backend, device):
        self.cancel_talk()
        self.stop_preview()
        self.clear_thread_state()
        self.stop.set()
        if isinstance(self.backend, RemoteBackend) and self.backend is not backend:
            self.backend.shutdown()
            self.backend.close_voice()
        elif self.backend:
            self.backend.interrupt_events()
        if self.local_timer is not None:
            self.root.after_cancel(self.local_timer)
            self.local_timer = None
        self.stop = threading.Event()
        self.epoch += 1
        clear_old_records(self.config)
        if self.wake:
            self.wake.close()
            self.wake = self.wake_processor = self.wake_playback = None
        if backend is None:
            self.wake_enabled = False
        self.backend, self.settings, self.device = backend, preferences, device
        self.pairing_rejected = False
        self.bind_pairing()
        self.default_voice_name = DEFAULT_VOICE_NAME
        self.voice_names.clear()
        self.voice_catalogue_request = None
        self.voice_catalogue_revision = 0
        self.voice_catalogue = None
        self.voice_recovery = None
        self.talk.backend, self.talk.device = backend, device
        self.talk.event("disconnect", {})
        self.talk.consent = preferences.get("reply_windows") is True
        self.state, self.stream_state, self.reachable = {}, {}, None
        self.spoken_receipt = self.spoken_target = None
        self.recipient_rows = self.recipient_request = None
        self.output_pending = None
        self.skip_busy = False
        self.skip_after = 0
        self.output_reading = False
        self.output_notes.clear()
        self.output_checks.clear()
        self.output_names.clear()
        self.output_feedback = ""
        self.output_revision += 1
        self.counts = {}
        self.has_connected = False
        self.status = ""
        self.start_backend()
        self.configure_hotkey()
        self.icon()
        self.schedule_tick()

    def open_pair_phone(self):
        import tkinter as tk
        from tkinter import ttk
        import webbrowser

        existing = self.windows.get("confirm")
        if existing is not None:
            existing.default_no.focus_force()
            return
        if self.backend is None:
            self.notice("Pair this PC with your hub first.", show=True)
            return

        dlg = self.dialog("pair_phone", "Pair iPhone", scroll=True)
        window, body, px = dlg.window, dlg.body, dlg.px
        content = ttk.Frame(body)
        content.pack(fill="both", expand=True)
        state_holder = {"link": ""}

        def clear_content():
            for child in content.winfo_children():
                child.destroy()

        def copy_link(feedback_label):
            link = state_holder.get("link") or ""
            if not link:
                return
            window.clipboard_clear()
            window.clipboard_append(link)
            window.update_idletasks()
            feedback_label.configure(text="Copied pairing link to clipboard.")

        def render_qr(canvas, rows):
            canvas.delete("all")
            if not rows:
                return
            n = len(rows)
            quiet = 3
            side = int(canvas.cget("width"))
            cell = max(2, side // max(1, n + quiet * 2))
            used = cell * n
            offset = max(cell * 2, (side - used) // 2)
            canvas.create_rectangle(0, 0, side, side, fill="#FFFFFF", outline="")
            for r_idx, row in enumerate(rows):
                y0 = offset + r_idx * cell
                y1 = y0 + cell
                for c_idx, ch in enumerate(row):
                    if ch == "1":
                        x0 = offset + c_idx * cell
                        canvas.create_rectangle(x0, y0, x0 + cell, y1, fill="#11141C", outline="")

        def render_state(data, error_text=""):
            if self.windows.get("pair_phone") is not window or not window.winfo_exists():
                return
            clear_content()
            if error_text:
                ttk.Label(content, text=plain(error_text, 280), style="Error.TLabel",
                          wraplength=px(320), justify="left").pack(fill="x", pady=(0, px(10)))
            if isinstance(data, dict) and data.get("ready") and data.get("link"):
                state_holder["link"] = data["link"]
                ttk.Label(
                    content,
                    text="1. Install Hearwire on your iPhone from the App Store and keep Tailscale turned on.\n"
                         "2. Tap “Scan pairing QR code” on your iPhone and point your camera here.",
                    style="Muted.TLabel",
                    wraplength=px(332),
                    justify="left",
                ).pack(fill="x", pady=(0, px(12)))
                qr_wrap = ttk.Frame(content)
                qr_wrap.pack(pady=(px(2), px(12)))
                qr_side = px(212)
                qr_canvas = tk.Canvas(
                    qr_wrap, width=qr_side, height=qr_side, bg="#FFFFFF",
                    highlightthickness=1, highlightbackground="#D8DEE8", bd=0,
                )
                qr_canvas.pack()
                render_qr(qr_canvas, data.get("qr_rows") or [])
                hub_addr = plain(data.get("hub_url") or "", 120)
                if hub_addr:
                    ttk.Label(content, text=hub_addr, style="Muted.TLabel",
                              wraplength=px(332), justify="center").pack(fill="x", pady=(0, px(8)))
                copied = ttk.Label(content, text="", style="Muted.TLabel", wraplength=px(320))
                copied.pack(fill="x", pady=(0, px(8)))
                row_btns = ttk.Frame(content)
                row_btns.pack(fill="x")
                copy_btn = ttk.Button(
                    row_btns, text="Copy pairing link", style="Dialog.TButton",
                    command=lambda: copy_link(copied),
                )
                copy_btn.pack(side="left", padx=(0, px(8)))
                ttk.Button(
                    row_btns, text="Add another iPhone", style="Dialog.TButton",
                    command=lambda: request_code(action="mint", replace=False),
                ).pack(side="left")
                window.preferred_focus = copy_btn
            elif isinstance(data, dict) and data.get("can_enable_https"):
                msg = plain(data.get("message") or "Enable Tailscale HTTPS so your iPhone can connect privately.", 320)
                ttk.Label(content, text=msg, style="TLabel", wraplength=px(332), justify="left").pack(
                    fill="x", pady=(0, px(10))
                )
                proposed = plain(data.get("proposed_url") or "", 120)
                if proposed:
                    ttk.Label(content, text=f"Address: {proposed}", style="Muted.TLabel",
                              wraplength=px(332), justify="left").pack(fill="x", pady=(0, px(12)))
                enable_btn = ttk.Button(
                    content, text="Enable Phone Access", style="Ink.Dialog.TButton",
                    command=lambda: request_code(action="enable_https", replace=True),
                )
                enable_btn.pack(anchor="w")
                window.preferred_focus = enable_btn
            else:
                msg = plain(
                    (data or {}).get("message")
                    or "Install and sign in to free Tailscale on this PC and your iPhone so they can connect privately.",
                    320,
                )
                ttk.Label(content, text=msg, style="TLabel", wraplength=px(332), justify="left").pack(
                    fill="x", pady=(0, px(12))
                )
                row_btns = ttk.Frame(content)
                row_btns.pack(fill="x")
                ts_btn = ttk.Button(
                    row_btns, text="Get Tailscale", style="Ink.Dialog.TButton",
                    command=lambda: webbrowser.open("https://tailscale.com/download"),
                )
                ts_btn.pack(side="left", padx=(0, px(8)))
                ttk.Button(
                    row_btns, text="Try again", style="Dialog.TButton",
                    command=lambda: request_code(action="mint", replace=True),
                ).pack(side="left")
                window.preferred_focus = ts_btn
            self.tray.pages.schedule(True)

        def request_code(*, action="mint", replace=True):
            if self.windows.get("pair_phone") is not window or not window.winfo_exists():
                return
            clear_content()
            ttk.Label(content, text="Preparing iPhone pairing code…", style="Muted.TLabel").pack(
                anchor="w", pady=(px(8), 0)
            )
            self.tray.pages.schedule()
            if self.smoke:
                render_state(
                    {
                        "ready": True,
                        "hub_url": "https://hub.example.ts.net:8443",
                        "link": "hearwire://pair?url=https%3A%2F%2Fhub.example.ts.net%3A8443&token=smoke",
                        "qr_rows": ["01010", "10101", "01010", "10101", "01010"],
                    }
                )
                return
            self.submit(
                self.control,
                lambda: self.backend.pair_phone(action=action, replace=replace),
                lambda data: render_state(data),
                lambda exc: render_state({}, str(exc)),
            )

        dlg.actions(("Done", lambda: self.dismiss("pair_phone")))
        request_code(action="mint", replace=True)

    def open_pairing(self):
        from tkinter import ttk

        existing = self.windows.get("confirm")
        if existing is not None:
            existing.default_no.focus_force()
            return
        saved_address = self.settings.get("url") or self.settings.get("hub_url")
        replacing = self.backend is not None or bool(saved_address)
        previous = None
        if replacing:
            try:
                previous = canonical_origin(saved_address) if saved_address else "Local Hearwire"
            except (BackendError, ValueError):
                previous = "the current hub"

        setup = self.dialog("pairing", "Replace pairing" if replacing else "Set up Hearwire")
        window, body = setup.window, setup.body
        setup.text("Hearwire reads your coding agent’s replies aloud and lets you talk back. "
                   "Connect this PC to your Hearwire hub to choose a speaker and send messages.", gap=12)
        setup.text("Pairing link or code", style="Section.TLabel", gap=5)
        paste = ttk.Entry(body, show="*", width=1, font=setup.theme.dialog_field_font)
        paste.accessible_name = "Pairing link or code"
        paste.pack(fill="x", pady=(0, setup.px(10)))
        window.clear_secret = lambda: paste.delete(0, "end")
        setup.text("Hub address (required when using a code)", style="Section.TLabel", gap=5)
        address = ttk.Entry(body, width=1, font=setup.theme.dialog_field_font)
        address.accessible_name = "Hub address"
        address.pack(fill="x", pady=(0, setup.px(10)))
        setup.boxed('On your hub, run “hearwire hub pair --name "Windows tray" --form laptop '
                    '--device YOUR_RELAY_ID --show-token” in a private terminal.', gap=8)
        legacy_url = self.legacy_review
        legacy_origin = None
        if legacy_url:
            try:
                legacy_origin = canonical_origin(legacy_url)
            except (BackendError, ValueError):
                pass
        if legacy_origin:
            setup.boxed(f"An earlier Hearwire Tray saved this PC’s pairing for {legacy_origin} without recording "
                        "the address it was made for. Review that address to keep the pairing, or pair again.", gap=8)
        status = setup.text("", style="Muted.TLabel")

        def check_address(origin, control, then):
            """Call then(tailnet) on the Tk thread. A *.ts.net name is looked up on a worker first:
            DNS never runs on this thread, and the lookup has its own bounded wait."""
            if not needs_lookup(origin):
                then(False)
                return
            setup.theme.control_state(control, "disabled")
            status.configure(text="Checking address…")

            def answered(tailnet):
                if self.windows.get("pairing") is not window:
                    return
                status.configure(text="")
                then(tailnet is True)

            self.submit(self.readers, lambda: resolves_to_tailnet(origin), answered,
                        lambda _exc: answered(False), same_connection=False)

        def keep_legacy():
            check_address(legacy_origin, keep, review_legacy)

        def review_legacy(tailnet):
            from hook import routing

            prompts = pairing_prompts(legacy_origin, configured_hub=routing.settings.get("hub_url"),
                                      resolve=lambda _origin: tailnet)
            setup.theme.control_state(keep, "disabled")

            def declined():
                setup.theme.control_state(keep, "normal")

            def advance():
                prompt = next(prompts, None)
                if prompt is None:
                    bind_legacy()
                else:
                    self.ask(window, *prompt, yes=advance, no=declined)

            advance()

        def bind_legacy():
            from hook import routing

            # Bind the token to the reviewed address on disk. Nothing is sent before this.
            try:
                token = confirm_legacy_pairing(self.config, legacy_url)
                preferences = load_settings(self.config)
                device = preferences.get("device") or self.device
                backend = make_backend(preferences, token, device, self.local_root)
            except (BackendError, OSError, ValueError) as exc:
                setup.theme.control_state(keep, "normal")
                status.configure(text=str(exc) if isinstance(exc, BackendError) else "Could not keep the pairing.")
                return
            if isinstance(backend, LocalBackend) and not routing.host:
                backend.speaker_root = ROOT
            self.legacy_review = None
            self.activate(preferences, backend, device)
            self.dismiss("pairing")
            self.show_home("Kept the pairing with " + legacy_origin)

        def pair():
            try:
                url, token = pairing_details(paste.get(), address.get())
            except (BackendError, ValueError):
                status.configure(text="Enter a valid pairing link or code and an HTTPS hub address.")
                return
            check_address(url, button, lambda tailnet: review(url, token, tailnet))

        def review(url, token, tailnet):
            from hook import routing

            prompts = pairing_prompts(url, previous, configured_hub=routing.settings.get("hub_url"),
                                      resolve=lambda _origin: tailnet)
            setup.theme.control_state(button, "disabled")

            def declined():
                setup.theme.control_state(button, "normal")
                paste.focus_set()

            def advance():
                prompt = next(prompts, None)
                if prompt is None:
                    test_pairing(url, token)
                else:
                    self.ask(window, *prompt, yes=advance, no=declined)

            advance()

        def test_pairing(url, token):
            paste.delete(0, "end")
            preferences = dict(self.settings, mode="remote", url=url)
            preferences.pop("hub_url", None)
            preferences.pop("voice_display_name", None)
            backend = make_backend(preferences, token, self.device, self.local_root)
            window.pending_backend = backend
            setup.theme.control_state(button, "disabled")
            status.configure(text=f"Testing {url}…")

            def connected(state):
                if self.windows.get("pairing") is not window:
                    return
                device = state["you"]
                try:
                    preferences["device"] = device
                    save_pairing(self.config, preferences, token)
                except (BackendError, OSError, ValueError) as exc:
                    failed(exc)
                    return
                self.legacy_review = None   # the new pairing replaced the earlier envelope
                window.pending_backend = None
                self.activate(preferences, backend, device)
                self.snapshot(state)
                self.dismiss("pairing")
                self.show_home("Paired with " + url)

            def failed(exc):
                if self.windows.get("pairing") is window:
                    window.pending_backend = None
                    setup.theme.control_state(button, "normal")
                    status.configure(text=str(exc) if isinstance(exc, BackendError) else "Could not save or test pairing.")

            self.submit(self.control, backend.check_pairing, connected, failed, same_connection=False)

        cancel = (lambda: self.dismiss("pairing")) if replacing else (lambda: self.tray._dismiss())
        actions = [("Cancel", cancel), ("Review hub address…", pair)]
        if legacy_origin:
            actions.insert(1, ("Keep earlier pairing…", keep_legacy))
        if not self.smoke and not replacing and self.local_available():
            actions.insert(0, ("Use local Hearwire", self.use_local))
        buttons = setup.actions(*actions, primary="Keep earlier pairing…" if legacy_origin else "Review hub address…")
        button, keep = buttons["Review hub address…"], buttons.get("Keep earlier pairing…")
        paste.focus_set()

    def saved_backdrop_opacity(self):
        from .skin import default_opacity, saved_skin

        if OPACITY_KEY not in self.settings:
            # A theme brings its own glass default (Frosted dark 70, light 78, Clear 12).
            return default_opacity(saved_skin(self.settings), opacity_value(None))
        return opacity_value(self.settings.get(OPACITY_KEY))

    def panel_layout(self):
        """Portrait, Text only or Pill strip, from the live strip state and the portrait setting."""
        from .skin import layout_after_resize

        return layout_after_resize(getattr(self.tray, "compact", False) is True,
                                   getattr(self.root, "show_portrait", True) is not False)

    def set_panel_layout(self, layout):
        """Portrait, Text only or Pill strip, picked from the panel's own switcher.

        Saves the same flags Settings → Design saves and rebuilds the panel once."""
        from .skin import LAYOUTS, layout_preferences

        if layout not in LAYOUTS or layout == self.panel_layout():
            return False
        if self.talk_press is not None:
            return False
        flags = layout_preferences(layout)
        current = getattr(self.root, "show_portrait", True) is not False
        show, compact = (current if layout == "pill" else flags["show_portrait"]), flags["tray_compact"]
        portrait_changed = current is not show
        if self.save_panel_preferences(show_portrait=None if show else False, tray_compact=compact,
                                       panel_layout=None if layout == "portrait" else layout) is False:
            return False        # Keep the live layout in step with what was actually saved.
        self.root.show_portrait = show
        if getattr(self.tray, "compact", False) is not compact and hasattr(self.tray, "set_compact"):
            self.tray.set_compact(compact)     # Saves tray_compact and rebuilds.
        elif portrait_changed and self.tray.popup is not None:
            self.tray.rendered = None
            self.tray.refresh_top()
            self.tray.fit_panel()
        return True

    def preview_backdrop(self, value):
        show = getattr(self.root, "set_backdrop_opacity", None)
        if show is not None:
            show(opacity_value(value))

    @staticmethod
    def wasapi_inputs():
        from sounddevice import query_devices, query_hostapis

        apis = query_hostapis()
        return {f"{plain(d['name'], 70)} ({i})": d["name"]
                for i, d in enumerate(query_devices()) if d["max_input_channels"] > 0
                and apis[d["hostapi"]]["name"] == "Windows WASAPI"}

    def warm_settings(self):
        if (not self.closed and self.tray.popup is not None and self.tray.pages.current is self.tray.pages.home
                and "settings" not in self.windows and not self.sound_mix_root()):
            self.open_settings(prepare=True)

    def step_ui_scale(self, delta):
        from .theme import normalize_ui_scale

        current = normalize_ui_scale(getattr(self.root, "ui_scale", 1.0))
        self.apply_ui_scale(normalize_ui_scale(current + delta))

    def reset_ui_scale(self):
        self.apply_ui_scale(1.0)

    def apply_ui_scale(self, scale):
        from .theme import normalize_ui_scale

        target = normalize_ui_scale(scale)
        if target == normalize_ui_scale(getattr(self.root, "ui_scale", 1.0)):
            return
        self.root.ui_scale = target
        if self.root.theme is not None:
            self.root.theme.set_ui_scale(target)
        self.save_panel_preferences(ui_scale=None if target == 1.0 else target)
        if self.tray.popup is not None:
            self.tray.refresh_theme(restyle=True)
            self.tray.fit_panel()

    def open_approvals(self):
        from .approvals_page import open_approvals

        return open_approvals(self)

    def open_attention(self):
        from .attention_pages import open_attention

        return open_attention(self)

    def open_threads(self):
        from . import thread_pages

        return thread_pages.open_threads(self)

    def open_thread(self, origin, thread, *, session=None, back_to=None):
        from . import thread_pages

        return thread_pages.open_thread(self, origin, thread, session=session, back_to=back_to)

    def open_new_thread(self):
        from . import thread_pages

        return thread_pages.open_new_thread(self)

    def load_thread_recents(self, loaded):
        """Fetch the recent sessions once and cache them; `loaded` re-renders on the Tk thread.

        Offline and failure paths deliberately leave ``thread_recents_loaded`` false:
        the tray promises "The tray will retry", so a later open — or a reconnect —
        must actually retry instead of serving the cached error forever."""
        if self.thread_recents_loaded:
            loaded()
            return
        backend = self.backend
        if backend is None:
            self.thread_recents = []
            self.thread_recents_error = "Connect Hearwire before browsing threads."
            loaded()
            return
        if self.reachable is not True:
            self.thread_recents = []
            self.thread_recents_error = "Hub unavailable. The tray will retry."
            loaded()
            return
        request = self.thread_recents_request = object()

        def store(cards):
            if self.thread_recents_request is not request:
                return
            self.thread_recents_request = None
            self.thread_recents = threads.label_rows(threads.session_rows(cards))
            self.thread_recents_error = ""
            self.thread_recents_loaded = True
            loaded()

        def failed(exc):
            if self.thread_recents_request is not request:
                return
            self.thread_recents_request = None
            self.thread_recents = []
            self.thread_recents_error = str(exc) if getattr(exc, "args", None) else type(exc).__name__
            # Deliberately keep ``thread_recents_loaded`` false: a failure is a
            # cached error the next open (or reconnect) must retry, not serve.
            loaded()

        self.submit(self.readers, backend.sessions, store, failed)

    def refresh_thread_recents(self, loaded=None, *, keep_scope=False):
        self.thread_recents = None
        self.thread_recents_error = ""
        self.thread_recents_loaded = False
        self.thread_recents_request = None
        self.thread_history.reset()
        self.thread_history_request = None
        self.thread_history_origins = None
        self.thread_history_origins_error = ""
        self.thread_history_origins_request = None
        if not keep_scope:
            self.thread_history_origin = None
            self.thread_history_archived = "active"
            self.thread_history_scoped = False
        if loaded is not None:
            self.load_thread_recents(loaded)

    def load_thread_history_origins(self, loaded):
        """Fetch the permitted machines once for the history origin picker.

        Independent of start eligibility: a read-only machine (``agents == 0``)
        still serves full history, so every permitted origin is offered here and
        the route's own refusal is surfaced if a machine cannot list."""
        backend = self.backend
        if backend is None:
            self.thread_history_origins = []
            self.thread_history_origins_error = "Connect Hearwire before browsing older threads."
            loaded()
            return
        if self.reachable is not True:
            self.thread_history_origins = []
            self.thread_history_origins_error = "Hub unavailable. The tray will retry."
            loaded()
            return
        request = self.thread_history_origins_request = object()

        def store(machines):
            if self.thread_history_origins_request is not request:
                return
            self.thread_history_origins_request = None
            self.thread_history_origins = threads.history_origins(machines, self.device)
            self.thread_history_origins_error = ""
            origins = {machine["origin"] for machine in self.thread_history_origins}
            if len(self.thread_history_origins) > 1:
                origins.add(threads.ALL_DEVICES_ORIGIN)
            if self.thread_history_origin not in origins:
                if len(self.thread_history_origins) > 1:
                    self.thread_history_origin = threads.ALL_DEVICES_ORIGIN
                else:
                    self.thread_history_origin = (
                        self.thread_history_origins[0]["origin"] if self.thread_history_origins else self.device)
            loaded()

        def failed(exc):
            if self.thread_history_origins_request is not request:
                return
            self.thread_history_origins_request = None
            self.thread_history_origins = []
            self.thread_history_origins_error = str(exc) if getattr(exc, "args", None) else type(exc).__name__
            loaded()

        self.submit(self.readers, backend.machines, store, failed)

    def select_thread_history_origin(self, origin):
        """Switch the selected history origin and drop any in-flight page.

        Accumulated rows per ``(origin, filter)`` are kept; only a still-pending
        read for the superseded selection is discarded via the request-token bump.
        """
        self.thread_history_scoped = True
        if origin == self.thread_history_origin:
            return
        self.thread_history_origin = origin
        self.thread_history_request = None
        self.thread_history.abandon()

    def select_thread_history_filter(self, archived):
        """Switch the archive filter and drop any in-flight page.

        Each filter keeps its own cursor and rows, so a previously browsed filter
        resumes instead of starting over, and a pending read for the previous
        filter is discarded.
        """
        self.thread_history_scoped = True
        if archived == self.thread_history_archived:
            return
        self.thread_history_archived = archived
        self.thread_history_request = None
        self.thread_history.abandon()

    def thread_rows(self):
        """Merge applicable Recents with the selected scope's history pages."""
        origin = self.thread_history_origin or self.device
        archived = self.thread_history_archived
        recent = self.thread_recents
        if origin == threads.ALL_DEVICES_ORIGIN:
            if archived == "archived":
                recent = None
            all_hist = []
            for machine in self.thread_history_origins or []:
                m_origin = machine.get("origin")
                if m_origin:
                    threads.merge_history(all_hist, self.thread_history.rows(m_origin, archived))
            all_hist.sort(key=lambda r: -(threads._timestamp(r.get("at")) or 0.0))
            return threads.combine_rows(recent, all_hist, machines=self.thread_history_origins or [])
        if archived == "archived":
            recent = None
        elif self.thread_history_scoped:
            recent = [row for row in recent or [] if row["origin"] == origin]
        history = self.thread_history.rows(origin, archived)
        return threads.combine_rows(recent, history, machines=self.thread_history_origins or [])

    def thread_history_note(self):
        """The note explaining why full history is unavailable, if it is."""
        if self.thread_history_origins_error:
            return self.thread_history_origins_error
        if self.thread_history_origins is None:
            return ""
        origin = self.thread_history_origin or self.device
        if origin == threads.ALL_DEVICES_ORIGIN:
            machines = [m["origin"] for m in (self.thread_history_origins or []) if m.get("origin")]
            if not machines:
                return ""
            errors = [self.thread_history.error(m, self.thread_history_archived) for m in machines]
            has_any_rows = bool(self.thread_recents) or any(
                self.thread_history.rows(m, self.thread_history_archived) for m in machines
            )
            if all(errors) and not has_any_rows:
                return errors[0]
            return ""
        return self.thread_history.error(origin, self.thread_history_archived)

    def thread_history_older_enabled(self):
        """Whether the Older action has another page to load right now."""
        if self.thread_history_origins is None or self.thread_history_origins_error:
            return False
        origin = self.thread_history_origin or self.device
        if not origin:
            return False
        if origin == threads.ALL_DEVICES_ORIGIN:
            archived = self.thread_history_archived
            machines = [m["origin"] for m in (self.thread_history_origins or []) if m.get("origin")]
            if not machines or any(self.thread_history.loading(m, archived) for m in machines):
                return False
            return any(not self.thread_history.exhausted(m, archived) for m in machines)
        return not (self.thread_history.exhausted(origin, self.thread_history_archived)
                    or self.thread_history.loading(origin, self.thread_history_archived))

    def load_thread_history(self, loaded, *, origin=None, archived=None):
        """Append the next older page of one origin's (or all origins') full history."""
        backend = self.backend
        origin = origin or self.thread_history_origin or self.device
        archived = archived or self.thread_history_archived
        if origin == threads.ALL_DEVICES_ORIGIN:
            machines = [m["origin"] for m in (self.thread_history_origins or []) if m.get("origin")]
            if backend is None or self.reachable is not True:
                for m in machines:
                    self.thread_history.state(m, archived)["error"] = (
                        "Connect Hearwire before browsing older threads.")
                loaded()
                return
            pending_origins = [
                m for m in machines
                if not self.thread_history.exhausted(m, archived) and not self.thread_history.loading(m, archived)
            ]
            if not pending_origins:
                return
            snapshots = [self.thread_history.snapshot(m, archived) for m in pending_origins]
            for snap in snapshots:
                self.thread_history.begin(snap)
            request = self.thread_history_request = object()

            def fetch_all():
                def _one(snap):
                    try:
                        return snap, True, backend.history(
                            snap["origin"], cursor=snap["cursor"], archived=snap["archived"]
                        )
                    except Exception as exc:
                        return snap, False, exc

                if len(snapshots) == 1:
                    return [_one(snapshots[0])]
                with ThreadPoolExecutor(max_workers=min(4, len(snapshots))) as pool:
                    return list(pool.map(_one, snapshots))

            def store_all(results):
                if self.thread_history_request is not request:
                    return
                self.thread_history_request = None
                for snap, ok, val in results:
                    if ok:
                        self.thread_history.accept(snap, val)
                    else:
                        self.thread_history.fail(
                            snap,
                            str(val) if getattr(val, "args", None) else
                            "Full history is unavailable on this machine.",
                        )
                loaded()

            def failed_all(exc):
                if self.thread_history_request is not request:
                    return
                self.thread_history_request = None
                msg = str(exc) if getattr(exc, "args", None) else "Full history is unavailable on this hub."
                for snap in snapshots:
                    self.thread_history.fail(snap, msg)
                loaded()

            self.submit(self.readers, fetch_all, store_all, failed_all)
            return
        if backend is None or self.reachable is not True:
            self.thread_history.state(origin, archived)["error"] = (
                "Connect Hearwire before browsing older threads.")
            loaded()
            return
        if self.thread_history.exhausted(origin, archived):
            return                      # no further page remains
        if self.thread_history.loading(origin, archived):
            return                      # a page is already in flight
        snapshot = self.thread_history.snapshot(origin, archived)
        self.thread_history.begin(snapshot)
        request = self.thread_history_request = object()

        def store(page):
            if self.thread_history_request is not request:
                return                     # a newer selection superseded this page
            self.thread_history_request = None
            self.thread_history.accept(snapshot, page)
            loaded()

        def failed(exc):
            if self.thread_history_request is not request:
                return
            self.thread_history_request = None
            self.thread_history.fail(
                snapshot,
                str(exc) if getattr(exc, "args", None) else
                "Full history is unavailable on this hub. Showing recent threads.")
            loaded()

        self.submit(self.readers,
                    lambda: backend.history(snapshot["origin"], cursor=snapshot["cursor"],
                                            archived=snapshot["archived"]),
                    store, failed)

    def clear_thread_state(self):
        """Drop every thread window and its scoped state after a pairing change."""
        self.approval_requests = ()
        self.desktop_approve_enabled = self._approvals_loading = False
        self.session_delegates = self.attention_delegates = set()
        self.counts = {}
        for key in ("thread_questions", "thread", "new_thread", "snoozed_threads", "attention_threads", "threads",
                    "approvals"):
            self.dismiss(key)
        self.thread_recents = None
        self.thread_recents_error = ""
        self.thread_recents_loaded = False
        self.thread_recents_request = None
        self.thread_recents_render = None
        self.thread_history = threads.HistoryBrowser()
        self.thread_history_request = None
        self.thread_history_origins = None
        self.thread_history_origins_error = ""
        self.thread_history_origins_request = None
        self.thread_history_origin = None
        self.thread_history_archived = "active"
        self.thread_history_scoped = False
        self.thread_show_subagents = False
        self.thread_start = None
        self.thread_scroll.clear()
        self.thread_selection = None
        self.thread_query = ""
        self.thread_sends = threads.PendingSends()
        self.thread_drafts = threads.ThreadDrafts()

    def dictation_card(self, origin, thread, session=None):
        """One frozen recipient card for a thread dictation take.

        The delivery identity is always ``(origin, thread)``, never whatever the
        thread list happens to show. Display fields (name/label, agent, machine)
        come from the optional session card and fall back to the identity, and the
        card is marked voice so the hub attributes the message as a dictated voice
        input rather than typed text.
        """
        card = {"origin": origin, "thread": thread, "via": "voice", "route": "t3", "online": True}
        if not isinstance(session, dict) or (session.get("origin"), session.get("thread")) != (origin, thread):
            session = next((row for row in (self.thread_recents or [])
                            if threads.thread_key(row) == (origin, thread)), None)
        if isinstance(session, dict):
            for field in ("name", "label", "title", "agent", "model", "machine", "route", "online"):
                value = session.get(field)
                if value is not None:
                    card[field] = value
            if "name" not in card and "label" not in card and card.get("title"):
                card["name"] = card["title"]
        return card

    def dictate_to_thread(self, origin, thread, *, session=None, alive=None):
        """Open the mic and check access concurrently for this frozen recipient."""
        talk = self.talk
        if alive is not None and not alive():
            return
        target = origin, thread
        capture = talk.capture
        if capture is not None and capture.dictation is not None and capture.target == target:
            talk.tap()
            self.schedule_tick()
            return
        continuation = talk.draft and talk.continuation(target, dictated=True)
        if talk.capture or talk.pending or talk.delivering or (talk.draft and not continuation):
            return
        if not self.start_manual_capture():
            return
        card = self.dictation_card(origin, thread, session)

        def check(backend, _target):
            return (self.backend is backend and self.reachable is True
                    and threads.thread_can_receive(backend, origin, thread))

        self.shortcut_voice = False
        self.capture_label = self.full_recipient(card)
        self.capture_destination = "To " + self.capture_label
        self.capture_started = time.monotonic()
        if not talk.dictate(origin, thread, card, recipient_check=check):
            self.root.key(2)
            return
        if continuation and 2 not in self.root.hotkeys and not self.start_manual_capture():
            self.cancel_talk()
            return
        if self.tray.popup is None and "mic" not in self.windows:
            self.show_push()
        self.schedule_tick()
        self.tray.refresh_top()

    def open_settings(self, *, prepare=False):
        import tkinter as tk
        from tkinter import ttk
        from .opacity_slider import OpacitySlider, opacity_text
        from .voice_settings import VoiceSettings, voice_cooldown

        if "settings" in self.windows:
            self.tray._open()
            return
        theme = self.root.theme if self.tray.popup is not None else None
        signature = (dict(self.settings), self.backend, theme.colors, theme.dpi) if theme else None
        prepared = getattr(self, "_prepared_settings", None)
        if prepared:
            page, previous = prepared
            if page.winfo_exists() and previous == signature:
                if not prepare:
                    self._prepared_settings = None
                    self.enter_page("settings")
                    self.suspend_wake()
                    self.windows["settings"] = page
                    self.tray.pages.show(page)
                    self.tray.pin_layer.refresh()
                return
            self._prepared_settings = None
            if page.winfo_exists():
                page.destroy()
        staged = self.tray.pages.create("settings", "Settings", lambda: self.dismiss("settings"), staged=True) if prepare else None
        settings = self.dialog("settings", "Settings", scroll=True, window=staged)
        window, body, px = settings.window, settings.body, settings.px
        startup_before, startup_conflict = ((self.settings.get("start_with_windows") is True, False)
                                            if self.smoke else startup_status(self.config))
        startup = tk.BooleanVar(master=window, value=startup_before)
        push = tk.BooleanVar(master=window, value=self.settings.get("push_to_talk") is True)
        reply = tk.BooleanVar(master=window, value=self.settings.get("reply_windows") is True)
        notifications = tk.BooleanVar(master=window, value=self.settings.get("notifications") is True)
        captions = tk.BooleanVar(master=window, value=self.settings.get("show_captions") is not False)
        key = tk.StringVar(master=window, value=self.settings.get("talk_key", "Ctrl+Alt+Space"))

        def section(label):
            settings.theme.rule(body, pady=(px(10), px(16)))
            settings.text(label, style="Section.TLabel", gap=8)

        design_header = ttk.Button(body, style="SectionToggle.TButton")
        design_header.pack(fill="x", pady=(0, px(4)))
        design_header.accessible_expanded = False
        design = ttk.Frame(body, padding=(px(8), 0, px(8), px(6)))
        modes = {"system": "System", "light": "Light", "dark": "Dark"}
        appearance = tk.StringVar(master=window, value=modes.get(self.root.theme_preference, "System"))
        settings.text("Appearance", style="Section.TLabel", gap=4, parent=design)
        theme_picker = settings.combobox(design, values=tuple(modes.values()), textvariable=appearance, state="readonly", width=1)
        theme_picker.accessible_name = "Appearance"
        theme_picker.pack(fill="x", pady=(0, px(8)))
        # Theme + Layout, as hearwire.com "Make it yours": a chosen theme overrides Appearance,
        # and picking Appearance again returns to the classic Windows look.
        from .hero import Segmented
        from .skin import CLASSIC_SKIN, LAYOUT_ORDER, LAYOUTS, SKIN_ORDER, SKINS, saved_skin

        skin_choice = tk.StringVar(master=window, value=saved_skin(self.settings) or "")
        layout_choice = tk.StringVar(master=window, value=self.panel_layout())
        syncing = False

        applied_skin = skin_choice.get()

        def pick_skin(key):
            nonlocal syncing, applied_skin
            reselected, applied_skin = key == applied_skin, key
            syncing = True
            try:
                appearance.set("Light" if SKINS[key].mode == "light" else "Dark")
                if not reselected:      # Picking the current theme again keeps a custom opacity.
                    opacity.set(SKINS[key].opacity)
            finally:
                syncing = False

        def appearance_picked(*_):
            if not syncing and skin_choice.get():
                skin_choice.set("")

        settings.text("Theme", style="Section.TLabel", gap=4, parent=design)
        skin_picker = Segmented(design, self.root.theme.hero_colors, [(key, SKINS[key].label) for key in SKIN_ORDER],
                                skin_choice, font=self.root.theme.text_font(12, strong=True),
                                height=px(34), on_pick=pick_skin, name="Theme")
        skin_picker.canvas.pack(fill="x", pady=(0, px(8)))
        window.skin_picker = skin_picker
        settings.text("Layout", style="Section.TLabel", gap=4, parent=design)

        def pick_layout(key):
            if key in ("portrait", "text"):
                face_shown.set(key == "portrait")

        layout_picker = Segmented(design, self.root.theme.hero_colors, [(key, LAYOUTS[key]) for key in LAYOUT_ORDER],
                                  layout_choice, font=self.root.theme.text_font(12, strong=True),
                                  height=px(34), on_pick=pick_layout, name="Layout")
        layout_picker.canvas.pack(fill="x", pady=(0, px(8)))
        window.layout_picker = layout_picker
        # Backdrop opacity previews live on this panel and is kept only when saved.
        opacity = tk.IntVar(master=window, value=self.saved_backdrop_opacity())
        opacity_heading = ttk.Frame(design)
        opacity_heading.pack(fill="x", pady=(px(6), px(2)))
        ttk.Label(opacity_heading, text="Backdrop opacity").pack(side="left")
        opacity_amount = ttk.Label(opacity_heading, text=opacity_text(opacity.get()), style="Muted.TLabel")
        opacity_amount.pack(side="right")
        opacity_slider = OpacitySlider(design, settings.theme, opacity)
        opacity_slider.canvas.pack(fill="x")
        opacity_ends = ttk.Frame(design)
        opacity_ends.pack(fill="x", pady=(0, px(4)))
        ttk.Label(opacity_ends, text="◀ More see-through", style="Muted.TLabel").pack(side="left")
        ttk.Label(opacity_ends, text="More solid ▶", style="Muted.TLabel").pack(side="right")
        theme = self.root.theme
        if theme.mode == "contrast":
            settings.text("High Contrast is on, so Hearwire uses your contrast theme’s solid colours. "
                          "This setting applies again when High Contrast is off.", style="Muted.TLabel", gap=8, parent=design)
        elif not is_glass(theme.mode, theme.colors):
            settings.text("Windows transparency effects are off, so there is no blur. This setting "
                          "fades the whole panel instead.", style="Muted.TLabel", gap=4, parent=design)
            ttk.Button(design, text="Open Windows transparency settings…", style="Quiet.TButton",
                       command=lambda: os.startfile("ms-settings:easeofaccess-visualeffects")).pack(
                           anchor="w", pady=(0, px(8)))
        else:
            settings.text("Adjust how much of the desktop shows through the panel.",
                          style="Muted.TLabel", gap=8, parent=design)

        from .design import (MAX_BRIGHTNESS, MIN_BRIGHTNESS, portrait_preferences,
                             saved_theme, show_portrait, theme_positions, variations, wheel_colour)
        from .portrait_player import _frame_png

        saved_portrait, saved_accent = portrait_preferences(self.settings)
        portrait = tk.BooleanVar(master=window, value=saved_portrait)
        amp_hair = tk.BooleanVar(master=window, value=self.settings.get("amp_hair_speaking") is True)
        face_shown = tk.BooleanVar(master=window, value=show_portrait(self.settings))
        settings.choice(parent=design, variable=face_shown, text="Show Bella portrait").pack(fill="x", pady=(0, px(8)))

        def portrait_toggled(*_):
            if layout_choice.get() != "pill":
                wanted = "portrait" if face_shown.get() else "text"
                if layout_choice.get() != wanted:
                    layout_choice.set(wanted)

        skin_traces = [(appearance, appearance.trace_add("write", appearance_picked)),
                       (face_shown, face_shown.trace_add("write", portrait_toggled))]
        settings.choice(parent=design, variable=portrait, text="Greyscale face").pack(fill="x", pady=(0, px(8)))

        from .theme import UI_SCALE_MAX, UI_SCALE_MIN, normalize_ui_scale
        scale_options = {f"{pct}%": round(pct / 100, 2) for pct in range(round(UI_SCALE_MIN * 100), round(UI_SCALE_MAX * 100) + 1, 5)}
        current_scale = normalize_ui_scale(getattr(self.root, "ui_scale", 1.0))
        scale_var = tk.StringVar(master=window, value=f"{round(current_scale * 100)}%")

        selected_theme = tk.StringVar(master=window, value=saved_theme(self.settings))
        start_hue, start_brightness = theme_positions(selected_theme.get())
        hue = tk.IntVar(master=window, value=start_hue)
        brightness = tk.IntVar(master=window, value=start_brightness)

        def reset_theme():
            hue.set(default_hue)
            brightness.set(default_brightness)
            selected_theme.set("")

        default_hue, default_brightness = theme_positions("")
        colour_heading = ttk.Frame(design)
        colour_heading.pack(fill="x")
        ttk.Label(colour_heading, text="Theme colour", style="Section.TLabel").pack(side="left")
        reset_colour = ttk.Button(colour_heading, text="Reset", style="Quiet.TButton", command=reset_theme)
        reset_colour.accessible_name = "Reset theme colour"
        reset_colour.pack(side="right")

        settings.text("Hue", gap=0, parent=design)
        spectrum = tuple(wheel_colour(position, 50) for position in range(100))
        hue_slider = OpacitySlider(design, theme, hue, name="Hue", text=lambda value: f"{value * 360 // 100}°",
                                   default=None, step=1, track=lambda: spectrum)
        hue_slider.canvas.pack(fill="x")

        brightness_heading = ttk.Frame(design)
        brightness_heading.pack(fill="x")
        ttk.Label(brightness_heading, text="Brightness").pack(side="left")
        amount = ttk.Label(brightness_heading, style="Muted.TLabel")
        amount.pack(side="right")
        brightness_slider = OpacitySlider(design, theme, brightness, name="Brightness",
                                          text=lambda value: f"{value}%", default=None, low=MIN_BRIGHTNESS,
                                          high=MAX_BRIGHTNESS, step=1, track=lambda: tuple(
                                              wheel_colour(hue.get(), value)
                                              for value in range(MIN_BRIGHTNESS, MAX_BRIGHTNESS + 1, 2)))
        brightness_slider.canvas.pack(fill="x")
        sample = tk.Canvas(design, height=px(108), highlightthickness=0, background=theme.colors["bg"])
        sample.pack(fill="x", pady=(0, px(6)))
        sample_art = sample.create_image(px(55), px(54))
        sample_name = sample.create_text(px(120), px(54), anchor="w", fill=theme.colors["fg"], font=theme.text_font(12))

        settings.choice(parent=design, variable=amp_hair, text="Amp hair colour while speaking").pack(fill="x", pady=(0, px(8)))

        scale_row = ttk.Frame(design)
        scale_row.pack(fill="x", pady=(0, px(4)))
        ttk.Label(scale_row, text="Window scale (Ctrl + / - / 0)").pack(side="left")

        def _step_scale_var(delta_pct):
            cur = scale_options.get(scale_var.get(), 1.0)
            target_pct = max(round(UI_SCALE_MIN * 100), min(round(UI_SCALE_MAX * 100), round(cur * 100) + delta_pct))
            label_pct = f"{target_pct}%"
            if label_pct in scale_options:
                scale_var.set(label_pct)

        zoom_bar = ttk.Frame(scale_row)
        zoom_bar.pack(side="right")
        zoom_out = ttk.Button(zoom_bar, text="−", style="Quiet.TButton", command=lambda: _step_scale_var(-10))
        zoom_out.accessible_name = "Zoom out"
        if (m_ico := settings.theme.icon("Minus", size=11, ink="muted", gap=0)) is not None:
            zoom_out.configure(image=m_ico, compound="image", padding=(px(5), 0))
        zoom_out.pack(side="left")
        zoom_reset = ttk.Button(zoom_bar, text="100%", style="Quiet.TButton", command=lambda: scale_var.set("100%"))
        zoom_reset.configure(padding=(px(6), 0))
        zoom_reset.accessible_name = "Reset window scale to 100%"
        zoom_reset.pack(side="left", padx=px(2))
        zoom_in = ttk.Button(zoom_bar, text="+", style="Quiet.TButton", command=lambda: _step_scale_var(10))
        zoom_in.accessible_name = "Zoom in"
        if (p_ico := settings.theme.icon("Plus", size=11, ink="muted", gap=0)) is not None:
            zoom_in.configure(image=p_ico, compound="image", padding=(px(5), 0))
        zoom_in.pack(side="left")

        if getattr(self.tray, "custom_size", None) is not None:
            reset_sz = ttk.Button(design, text="Reset window size", style="Quiet.TButton",
                                  command=lambda: self.tray.set_custom_size(None))
            if (r_ico := settings.theme.icon("Refresh", size=12, ink="muted", gap=4)) is not None:
                reset_sz.configure(image=r_ico, compound="left")
            reset_sz.pack(anchor="w", pady=(0, px(4)))
        scale_picker = settings.combobox(design, values=tuple(scale_options.keys()), textvariable=scale_var,
                                         state="readonly", width=1)
        scale_picker.accessible_name = "Window scale"
        scale_picker.pack(fill="x", pady=(0, px(8)))

        def preview_variations():
            nonlocal preview_job
            preview_job = None
            colour = selected_theme.get()
            hair, glow = variations({"theme_colour": colour})
            if theme.contrast:
                hair, glow = "Lilac", "Lime"
            image = _frame_png(None, "open", px(96), 8 if amp_hair.get() else 0, hair, glow,
                               portrait.get() and not theme.contrast, amp_hair.get(), amp_hair.get())
            preview = tk.PhotoImage(master=sample, data=image, format="png")
            sample.image = preview
            sample.itemconfigure(sample_art, image=preview)
            sample.itemconfigure(sample_name, text=colour if colour else "Default")
            reset_colour.state(["!disabled" if colour else "disabled"])
            amount.configure(text=brightness_slider.canvas.accessible_value)
            brightness_slider.draw()

        preview_job = None

        def queue_preview(*_):
            nonlocal preview_job
            if preview_job is None:
                preview_job = window.after_idle(preview_variations)

        def choose_colour(*_):
            selected_theme.set(wheel_colour(hue.get(), brightness.get()))

        variation_traces = [(var, var.trace_add("write", callback)) for var, callback in
                            ((portrait, queue_preview), (amp_hair, queue_preview), (selected_theme, queue_preview),
                             (hue, choose_colour), (brightness, choose_colour))]
        accent_colors = tk.BooleanVar(master=window, value=saved_accent)
        accent_switch = settings.choice(parent=design, variable=accent_colors, text="Accent colours")
        low_resource = tk.BooleanVar(master=window, value=self.settings.get("low_resource") is True)
        low_switch = settings.choice(parent=design, variable=low_resource, text="Low resource mode")
        cooldown_values = {"Hub default": None, **{f"{n / 10:.1f} seconds": n / 10 for n in range(15, 31)}}
        saved_cooldown = voice_cooldown(self.settings.get("voice_cooldown_seconds"), None)
        cooldown = tk.StringVar(master=window, value=next(
            (label for label, seconds in cooldown_values.items() if seconds == saved_cooldown), "Hub default"))
        ttk.Label(design, text="Voice send countdown", style="Muted.TLabel").pack(anchor="w")
        ttk.Combobox(design, textvariable=cooldown, values=tuple(cooldown_values),
                     state="readonly").pack(fill="x", pady=(0, px(8)))

        def preview_opacity(*_):
            opacity_amount.configure(text=opacity_text(opacity.get()))
            self.preview_backdrop(opacity.get())

        opacity_trace = opacity.trace_add("write", preview_opacity)
        accent_switch.pack(fill="x", pady=(0, px(8)))
        low_switch.pack(fill="x", pady=(0, px(8)))

        def paint_design(*_):
            choices = []
            if not face_shown.get():
                choices.append("Portrait hidden")
            if portrait.get():
                choices.append("Greyscale face")
            if amp_hair.get():
                choices.append("Amp hair")
            if scale_var.get() != "100%":
                choices.append(f"{scale_var.get()} scale")
            if selected_theme.get():
                choices.append("Custom theme")
            if skin_choice.get() in SKINS:
                choices.append(SKINS[skin_choice.get()].label)
            elif appearance.get() != "System":
                choices.append(appearance.get())
            if layout_choice.get() != "portrait":
                choices.append(LAYOUTS.get(layout_choice.get(), "Portrait"))
            if opacity.get() != 50:
                choices.append(f"{opacity.get()}% opacity")
            if not accent_colors.get():
                choices.append("Accents off")
            if low_resource.get():
                choices.append("Low resource")
            summary = " · ".join(choices[:2])
            text = "Design" + (f" · {summary}" if summary else "")
            design_header.configure(text=("▾ " if design_header.accessible_expanded else "▸ ") + text)
            design_header.accessible_name = text
            if theme.accessibility is not None:
                theme.accessibility.annotate(design_header)

        def toggle_design():
            design_header.accessible_expanded = not design_header.accessible_expanded
            if design_header.accessible_expanded:
                if not hasattr(sample, "image"):
                    preview_variations()
                design.pack(fill="x", after=design_header)
                window.after_idle(theme_picker.focus_set)
            else:
                design.pack_forget()
                design_header.focus_set()
            paint_design()
            self.tray.pages.schedule()

        design_header.configure(command=toggle_design)
        design_header.bind("<Return>", lambda _event: (toggle_design(), "break")[1])
        design_traces = [(var, var.trace_add("write", paint_design))
                         for var in (face_shown, portrait, amp_hair, scale_var, selected_theme, appearance, opacity,
                                     accent_colors, low_resource, skin_choice, layout_choice)]
        paint_design()
        settings.choice(text="Show captions", variable=captions).pack(fill="x")

        voice = window.voice = VoiceSettings(self, settings, wait_for_map=True)
        voice_mapped = False

        def load_voice(event):
            nonlocal voice_mapped
            if event.widget is window and not voice_mapped:
                voice_mapped = True
                if (not self.smoke and self.backend is not None and self.reachable is True
                        and self.state.get("desktop_voice_settings") is not True):
                    def _apply_fresh_state(fresh):
                        if self.windows.get("settings") is window and valid_output_state(fresh):
                            self.snapshot(fresh, clear_skip=False)

                    self.submit(self.readers, self.backend.state, _apply_fresh_state, lambda _e: None,
                                show_scope_notice=False)
                window.after_idle(lambda: self.root.after_idle(voice.mapped))

        window.bind("<Map>", load_voice, add="+")

        section("Sound mix")
        mix_root = self.sound_mix_root()
        if mix_root is not None:
            from .sound_mix_settings import SoundMix

            mix = window.mix = SoundMix(self, settings, mix_root)
        else:
            mix = None
            settings.text("Set the sound mix on the computer that speaks. This tray plays through another one.",
                          style="Muted.TLabel")

        devices = {"System default": None}
        microphone_id = self.settings.get("microphone")
        mic = tk.StringVar(master=window, value="Loading microphones…" if not self.smoke else "System default")
        if self.backend and getattr(self.backend, "push_enabled", False):
            section("Talk key")

            def enable_key():
                self.root.theme.control_state(chord, "readonly" if push.get() else "disabled")
                show_conflict()

            settings.choice(text="Enable global talk key", variable=push, command=enable_key).pack(fill="x")
            settings.text("Shortcut", style="Muted.TLabel", gap=4)
            chord = settings.combobox(values=tuple(HOTKEYS), textvariable=key, width=1)
            chord.accessible_name = "Global talk key"
            chord.pack(fill="x", pady=(px(5), px(6)))
            conflict = ttk.Frame(body)
            ttk.Label(conflict, text="Shortcut in use", style="Error.TLabel").pack(side="left")

            def show_conflict(*_):
                if (self.shortcut_conflict and push.get()
                        and key.get() == self.settings.get("talk_key", "Ctrl+Alt+Space")):
                    conflict.pack(fill="x", pady=(px(5), 0), after=chord)
                else:
                    conflict.pack_forget()

            def retry_shortcut():
                self.configure_hotkey()
                show_conflict()
                self.tray.refresh_top()

            ttk.Button(conflict, text="Retry shortcut", style="Quiet.TButton", command=retry_shortcut).pack(side="right")
            trace = key.trace_add("write", show_conflict)
            chord.bind("<Destroy>", lambda _event: key.trace_remove("write", trace), add="+")
            enable_key()
            settings.text(f"Tap to toggle. Hold for {HOLD_AFTER_S:g} seconds or longer and release to review.", style="Muted.TLabel")
            section("Microphone")
            settings.text("Input device", style="Muted.TLabel", gap=4)
            choices = settings.combobox(textvariable=mic, state="disabled", width=1)
            choices.accessible_name = "Microphone"
            choices.pack(fill="x")
            choices.configure(values=tuple(devices))
            if self.backend.voice_enabled:
                settings.choice(text="Open mic after a reply on this PC", variable=reply).pack(fill="x", pady=(px(6), 0))

            def listed(found):
                if self.windows.get("settings") is window:
                    devices.update(found)
                    current = next((name for name, value in devices.items() if value == microphone_id), None)
                    if current is None:
                        current = "Saved device (unavailable)"
                        devices[current] = microphone_id
                    choices.configure(values=tuple(devices))
                    mic.set(current)
                    self.root.theme.control_state(choices, "readonly")

            def choose_microphone(_event):
                nonlocal microphone_id
                microphone_id = devices.get(mic.get(), microphone_id)
                voice.paint_save()

            choices.bind("<<ComboboxSelected>>", choose_microphone)
            audio_loaded = False

            def load_microphones(event=None):
                nonlocal audio_loaded
                if audio_loaded or (event is not None and event.widget is not window):
                    return
                audio_loaded = True
                window.unbind("<Map>", audio_binding)
                if self.smoke:
                    listed({})
                else:
                    self.submit(self.readers, self.wasapi_inputs, listed, lambda _: listed({}))

            audio_binding = window.bind("<Map>", load_microphones, add="+")
            if staged is None:
                load_microphones()

        section("Start with the computer")
        settings.choice(text="Start with Windows", variable=startup).pack(fill="x")
        if startup_conflict:
            settings.text("The current startup entry is not Hearwire’s. Saving will apply the choice above.",
                          style="Muted.TLabel")
        section("Notifications")
        settings.choice(text="Notify when a message is delivered",
                        variable=notifications).pack(fill="x")

        section("Connection")
        address = self.settings.get("url") or self.settings.get("hub_url")
        settings.boxed(plain(address or "Local Hearwire"), style="URL", inset=(12, 9), glyph="Lock" if address else None)
        if self.backend is not None:
            pair_phone_btn = ttk.Button(body, text="Pair iPhone…", style="Ink.Dialog.TButton",
                                        command=self.open_pair_phone)
            pair_phone_btn.accessible_name = "Pair iPhone"
            pair_phone_btn.pack(fill="x", pady=(0, px(8)))
        connection_actions = ttk.Frame(body)
        connection_actions.pack(fill="x")
        replace = ttk.Button(connection_actions, text="Replace pairing…", style="Dialog.TButton",
                             command=self.open_pairing)
        replace.pack(side="left", padx=(0, px(8)))
        ttk.Button(connection_actions, text="Forget connection…", style="Dialog.TButton",
                   command=lambda: forget()).pack(side="left")

        section("About and updates")
        updates = window.updates = self.updates.build(settings)

        def local_values():
            return dict(push_to_talk=push.get(), reply_windows=reply.get(), talk_key=key.get(),
                        microphone=microphone_id,
                        notifications=notifications.get(), show_captions=captions.get(), start_with_windows=startup.get(),
                        appearance=appearance.get().lower(), update_checks=updates.automatic.get(),
                        greyscale_face=portrait.get(), amp_hair_speaking=amp_hair.get(),
                        show_portrait=face_shown.get(),
                        skin=skin_choice.get(), panel_layout=layout_choice.get(),
                        ui_scale=scale_options.get(scale_var.get(), 1.0),
                        theme_colour=selected_theme.get(),
                        accent_colors=accent_colors.get(), low_resource=low_resource.get(),
                        voice_cooldown_seconds=cooldown_values[cooldown.get()],
                        **{OPACITY_KEY: opacity_value(opacity.get())})

        baseline = local_values()
        voice.local_pending = lambda: (startup_conflict or local_values() != baseline
                                       or (mix is not None and mix.pending()))

        def save(*, keep_open=False):
            nonlocal startup_before, startup_conflict, baseline
            values = local_values()
            preferences = dict(self.settings, **values)
            preferences.pop("portrait", None)
            preferences.pop("hair_tint", None)
            preferences.pop("glow_colour", None)
            if not preferences["theme_colour"]:
                preferences.pop("theme_colour")
            if preferences["update_checks"] is True:
                del preferences["update_checks"]  # Absent means on; only the owner's "off" is written.
            if not preferences["low_resource"]:
                preferences.pop("low_resource")
            if not preferences.get("amp_hair_speaking"):
                preferences.pop("amp_hair_speaking", None)
            if preferences.get("show_portrait") is not False:
                preferences.pop("show_portrait", None)  # Absent means shown; only "off" is written.
            if not preferences.get("skin"):
                # The owner picked the classic Windows appearance: remember that choice, since an
                # absent theme now means the Frosted dark default (skin.saved_skin).
                preferences["skin"] = CLASSIC_SKIN
            if preferences.get("panel_layout") == "portrait":
                preferences.pop("panel_layout", None)  # Absent means Portrait.
            preferences["tray_compact"] = values["panel_layout"] == "pill"
            if preferences.get("ui_scale", 1.0) == 1.0:
                preferences.pop("ui_scale", None)
            if preferences["voice_cooldown_seconds"] is None:
                preferences.pop("voice_cooldown_seconds")
            if preferences["show_captions"]:
                preferences.pop("show_captions")
            changed = startup_conflict or startup.get() != startup_before
            try:
                if mix is not None:
                    try:
                        mix.save()      # first: the speaker follows it live, and a failure keeps Settings open
                    except OSError:
                        raise OSError("Windows could not save the sound mix. Your other settings are unchanged.")
                save_settings(self.config, preferences)
                if changed:
                    try:
                        set_startup(self.config, startup.get())
                    except (OSError, ValueError):
                        save_settings(self.config, self.settings)
                        raise
            except (OSError, ValueError) as exc:
                self.notice(str(exc), show=True)
                return False
            if self.wake and preferences.get("microphone") != self.settings.get("microphone"):
                self.wake.close()
                self.wake = self.wake_processor = self.wake_playback = None
            hotkey_changed = any(preferences.get(key) != self.settings.get(key)
                                 for key in ("push_to_talk", "talk_key"))
            self.settings = preferences
            self.updates.changed()
            startup_before, startup_conflict, baseline = startup.get(), False, values
            self.talk.consent = reply.get()
            if hotkey_changed:
                self.configure_hotkey()
            if not keep_open:
                self.dismiss("settings")
            hair, glow = variations(preferences)
            portrait_changed = getattr(self.root, "show_portrait", True) != values["show_portrait"]
            if portrait_changed:
                # Home and the strip rebuild with the portrait or the compact microphone.
                self.root.show_portrait = values["show_portrait"]
                if self.tray.popup is not None:
                    self.tray.rendered = None
                    self.tray.refresh_top()
                    self.tray.fit_panel()
            compact = values["panel_layout"] == "pill"
            if getattr(self.tray, "compact", False) is not compact and hasattr(self.tray, "set_compact"):
                self.tray.set_compact(compact)
            skin_changed = getattr(self.root, "skin", None) != (values["skin"] or None)
            self.root.skin = values["skin"] or None
            scale_changed = getattr(self.root, "ui_scale", 1.0) != values["ui_scale"]
            if scale_changed:
                self.root.ui_scale = values["ui_scale"]
                if self.root.theme is not None:
                    self.root.theme.set_ui_scale(values["ui_scale"])
            if (scale_changed or skin_changed
                    or self.root.theme_preference != preferences["appearance"]
                    or self.root.greyscale_face != values["greyscale_face"]
                    or getattr(self.root, "amp_hair_speaking", False) != values["amp_hair_speaking"]
                    or self.root.hair_tint != hair
                    or self.root.glow_colour != glow
                    or self.root.accent_colors != values["accent_colors"]
                    or self.root.low_resource != values["low_resource"]):
                self.root.theme_preference = preferences["appearance"]
                self.root.greyscale_face = values["greyscale_face"]
                self.root.amp_hair_speaking = values["amp_hair_speaking"]
                self.root.hair_tint, self.root.glow_colour = hair, glow
                self.root.accent_colors = values["accent_colors"]
                if self.root.low_resource != values["low_resource"] and isinstance(self.backend, RemoteBackend):
                    self.control.submit(self.backend.set_low_resource, values["low_resource"])
                self.root.low_resource = values["low_resource"]
                self.root.refresh_theme()
                if scale_changed and self.tray.popup is not None:
                    self.tray.rendered = None
                    self.tray.refresh_top()
                    self.tray.fit_panel()
            return True

        def close_settings():
            if voice.changes or voice.local_pending():
                self.ask(window, "Discard unsaved settings?", "Close Settings and discard the changes still unsaved?",
                         yes=lambda: self.dismiss("settings"))
                return False
            self.dismiss("settings")

        window.on_back = close_settings

        def forget():
            self.ask(window, "Forget this pairing", "Remove this PC’s saved hub address and token?",
                     yes=forget_confirmed)

        def forget_confirmed():
            preferences = dict(self.settings)
            for identity in ("url", "hub_url", "device", "mode", "voice_display_name"):
                preferences.pop(identity, None)
            try:
                save_token(self.config, "")
            except (OSError, BackendError) as exc:
                self.failure(exc)
                return
            self.legacy_review = None
            self.activate(preferences, None, self.device)
            for key in tuple(self.windows):
                self.dismiss(key)
            self.open_pairing()
            try:
                save_settings(self.config, preferences)
            except OSError:
                self.notice("Pairing forgotten. Windows could not remove the former address from tray preferences.",
                            show=True)

        actions = settings.actions(("Cancel", lambda: self.dismiss("settings")),
                                   ("Save", lambda: voice.save(save)), primary="Save")
        voice.save_button = actions["Save"]
        if (save_ico := settings.theme.icon("Check", size=13, ink="on_accent", gap=5)) is not None:
            save_dis = settings.theme.icon("Check", size=13, ink="disabled_ink", gap=5)
            actions["Save"].configure(
                image=(save_ico, "disabled", save_dis) if save_dis is not None else save_ico,
                compound="left",
            )
            settings.layout_actions("Cancel", "Save")
        local_traces = [(var, var.trace_add("write", lambda *_: voice.paint_save()))
                        for var in (startup, push, reply, notifications, captions, key, appearance, portrait,
                                    face_shown, amp_hair, scale_var, selected_theme, accent_colors, low_resource, opacity,
                                    updates.automatic, cooldown, skin_choice, layout_choice)]

        def remove_local_traces(event):
            if event.widget is not window:
                return
            if preview_job is not None:
                window.after_cancel(preview_job)
            for var, trace in (local_traces + design_traces + variation_traces + skin_traces
                               + [(opacity, opacity_trace)]):
                var.trace_remove("write", trace)
            # Leaving Settings without saving puts back the saved opacity; after Save it is the same value.
            self.preview_backdrop(self.saved_backdrop_opacity())

        window.bind("<Destroy>", remove_local_traces, add="+")
        if staged is not None:
            preview_variations()
            self.root.theme.annotate(window)
            self._prepared_settings = window, signature

    def sound_mix_root(self):
        """The speaker folder this tray can set the mix for: its own local speaker only."""
        root = getattr(self.backend, "speaker_root", None) if isinstance(self.backend, LocalBackend) else None
        if root is None and self.relay:
            root = ROOT
        return Path(root) if root is not None and (Path(root) / "speaker.py").is_file() else None

    def audition(self, preview_id, section, task, failed):
        """Run task(stop) on the one audition worker as preview_id; failed(error) on the Tk thread
        if it raises. A newer audition or a Stop makes the older one's ending silent."""
        from .preview import Preview

        self.stop_preview()
        if self.preview is None:
            self.preview = Preview()
        self.preview_id = preview_id
        section.preview_changed()
        future = self.preview.run(task)

        def done():
            if self.preview.future is not future or not section.alive():
                return
            self.stop_preview()
            error = future.exception()
            if error is not None:
                failed(error)

        future.add_done_callback(lambda _result: self.root.call_soon(done))

    def may_refresh_audio(self):
        """PortAudio may rescan devices only while none of the tray's microphones is open."""
        talk, wake = getattr(self, "talk", None), getattr(self, "wake", None)
        return (getattr(talk, "capture", None) is None and not getattr(self, "mic_active", False)
                and not (wake and getattr(wake, "mic", None)))

    def preview_mix(self, section, play):
        """Run play(stop, may_refresh, on_route) on the audition worker. It plays on Bella's
        physical output (mix_route), so the tray's own mic decides whether PortAudio may refresh."""
        from .sound_mix_settings import PREVIEW_ID

        def on_route(route):
            self.root.call_soon(lambda: section.alive() and section.route_shown(route))

        self.audition(PREVIEW_ID, section, lambda stop: play(stop, self.may_refresh_audio, on_route),
                      section.preview_failed)

    def preview_voice(self, settings, voice):
        """Play (or, on the playing row, Stop) the hub's preview of one voice. It only reads the
        preview: nothing is selected or saved. With a local speaker it plays where Bella speaks
        (mix_route), not the Windows default, which is the virtual cable while the filter is live."""
        active = self.preview_id
        self.stop_preview()
        if active == voice.id:
            return
        backend, root = settings.backend, self.sound_mix_root()

        if root is None:          # no speaker on this PC: nothing reroutes the default here
            from .preview import play_clip

            def task(stop):
                clip = backend.voice_preview(voice.id, voice.preview)
                if not stop.is_set():
                    play_clip(clip, stop)
        else:
            from . import mix_route
            from .clip_decode import decode

            def on_route(route):
                self.root.call_soon(lambda: settings.alive() and self.preview_id == voice.id
                                    and settings.route_shown(voice, route))

            def task(stop):
                clip = backend.voice_preview(voice.id, voice.preview)
                if stop.is_set():
                    return
                samples, rate = decode(clip, stop)
                if samples is None or stop.is_set():
                    return
                try:
                    mix_route.play(samples, rate, root, stop, may_refresh=self.may_refresh_audio,
                                   on_route=on_route)
                except ImportError:     # no PortAudio in this runtime: the Windows default still plays
                    from .preview import play_clip

                    play_clip(clip, stop)

        self.audition(voice.id, settings, task, lambda error: settings.preview_failed(voice, error))

    def replay_reply(self, section):
        """Play (or, while playing, Stop) one reviewed spoken reply on this PC.

        It only reads the clip: nothing is selected, sent, or replayed on the owning
        machine. The full clip plays where Bella speaks (mix_route), or on the Windows
        default when this PC has no speaker — never truncated at the voice-preview cap.
        """
        clip = section.clip
        if clip is None or not section.alive():
            return
        active = self.preview_id
        self.stop_preview()
        if active == clip["id"]:
            return
        backend, root = section.backend, self.sound_mix_root()

        if root is None:          # no speaker on this PC: nothing reroutes the default here
            from .preview import play_clip

            def play(audio, stop):
                play_clip(audio, stop, deadline=None)     # full reply, not a bounded preview
        else:
            from . import mix_route
            from .clip_decode import decode

            def play(audio, stop):
                samples, rate = decode(audio, stop, max_seconds=None)
                if samples is None or stop.is_set():
                    return
                try:
                    mix_route.play(samples, rate, root, stop, may_refresh=self.may_refresh_audio)
                except ImportError:     # no PortAudio in this runtime: the Windows default still plays
                    from .preview import play_clip

                    play_clip(audio, stop, deadline=None)

        from .thread_presenter import ReplayController

        controller = ReplayController(backend, section.origin, section.thread, play=play)

        def task(stop):
            controller.run(clip, stop)

        self.audition(clip["id"], section, task, section.preview_failed)

    def stop_preview(self):
        if getattr(self, "preview", None) is not None:
            self.preview.stop()
        active, self.preview_id = getattr(self, "preview_id", None), None
        if active is not None:
            for part in ("voice", "mix"):
                settings = getattr(self.windows.get("settings"), part, None)
                if settings is not None:
                    settings.preview_changed()
            replay = getattr(self, "thread_replay", None)
            if replay is not None:
                replay.preview_changed()

    def quit(self, *, deliberate=True):
        if self.closed:
            return
        self.closed = True
        try:
            if deliberate and getattr(self, "restart_registered", False):
                self.restart_registered = False
                try:
                    if not unregister_restart():
                        raise RuntimeError()
                except (AttributeError, OSError, RuntimeError) as exc:
                    if self.root.errors is not None:
                        self.root.errors.record("unregister-restart", exc)
            self.root.key(2)
            if self.preview is not None:
                self.preview.close()
            self.stop.set()
            if isinstance(self.backend, RemoteBackend):
                self.backend.shutdown()
            elif self.backend:
                self.backend.interrupt_events()
            pairing_backend = getattr(self.windows.get("pairing"), "pending_backend", None)
            if pairing_backend is not None:
                pairing_backend.shutdown()
            if self.wake:
                self.wake.close()
        finally:
            try:
                self.talk.close()
            finally:
                try:
                    if isinstance(self.backend, RemoteBackend):
                        self.backend.close_voice()
                    try:
                        if getattr(self, "session_watching", False):
                            self.root.unwatch_session(self.root.hwnd)
                    finally:
                        self.tray.close()
                finally:
                    try:
                        self.root.close()
                    finally:
                        self.control.shutdown(wait=False, cancel_futures=True)
                        self.readers.shutdown(wait=False, cancel_futures=True)
                        updates = getattr(self, "updates", None)
                        if updates is not None:
                            updates.close()


def show_fatal_notice():
    ctypes.windll.user32.MessageBoxW(
        None, "Hearwire Tray stopped. Details are in tray.log beside your saved tray profile.",
        "Hearwire Tray", 0x10010)  # MB_SETFOREGROUND | MB_ICONERROR


def main(argv=None):
    parser = argparse.ArgumentParser(description="Hearwire's optional Windows tray app")
    parser.add_argument("--config", type=Path)
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--enable-startup", action="store_true")
    options.add_argument("--disable-startup", action="store_true")
    options.add_argument("--smoke-test", action="store_true", help="Exercise tray windows with no hub or mic.")
    options.add_argument("--sign-in", action="store_true", help=argparse.SUPPRESS)
    options.add_argument("--restarted", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if sys.platform != "win32":
        parser.exit(2, "Hearwire Tray requires Windows.\n")
    if args.smoke_test and not args.config:
        import tempfile

        with tempfile.TemporaryDirectory(prefix="hearwire-smoke-") as folder:
            return main(["--smoke-test", "--config", str(Path(folder) / "tray.json")])
    config = (args.config or Path(os.environ["LOCALAPPDATA"]) / "Hearwire" / "tray.json").resolve()
    if args.enable_startup or args.disable_startup:
        try:
            set_startup(config, args.enable_startup)
            settings = dict(load_settings(config), start_with_windows=args.enable_startup)
            save_settings(config, settings)
        except (OSError, ValueError, BackendError) as exc:
            parser.exit(1, f"Hearwire Tray startup: {exc}\n")
        return 0
    errors = TrayErrors(config.with_suffix(".log"))
    fatal_trace = FatalTrace(config.with_suffix(".fatal.log"))
    previous_thread_hook = threading.excepthook
    threading.excepthook = errors.thread_error
    app = None
    root = None
    failed = False
    close_profile = None
    try:
        if args.smoke_test:
            from .smoke import check

            fatal_trace.open()
            root = MessageLoop()
            root.errors = errors
            return check(root, config)
        release = one_instance(config)
        if release is None:
            return 0

        def close_profile():
            try:
                fatal_trace.close()
            finally:
                release()

        # Release the profile after closing its trace and tray, before Python waits on executor threads.
        clear_old_records(config)
        fatal_trace.open()
        if fatal_trace.previous:
            errors.record("previous-fatal", RuntimeError())
        from hook import routing

        local_root = Path(os.environ.get("HEARWIRE_DISCOVERY_HOME") or Path.home()) / routing.directory
        settings = {}
        backend = None
        device = routing.device
        status = "Set up Hearwire to connect."
        legacy_review = None
        profile_read = False
        try:
            settings = load_settings(config)
            profile_read = True
            device = settings.get("device") or device
            try:
                token = load_token(config)
            except LegacyPairing as legacy:
                # Connect nowhere until the owner reviews the earlier pairing's address.
                legacy_review, token = legacy.url or "", ""
                status = ("Review this PC’s earlier pairing to keep using it." if legacy.url
                          else "An earlier pairing has no saved hub address. Pair this PC again.")
            if legacy_review is not None:
                pass  # No backend: the pairing window offers the review.
            elif settings.get("mode") == "local" and not (local_root / "speaker").is_file():
                raise BackendError("Local Hearwire files are unavailable. Check your installation.")
            elif settings.get("mode") == "local" or token:
                candidate = make_backend(settings, token, device, local_root)
                if isinstance(candidate, LocalBackend):
                    if not routing.host:
                        candidate.speaker_root = ROOT
                    backend = candidate
                elif candidate.voice_enabled:
                    backend = candidate
                if backend:
                    status = ""
        except UnsafeProfile as exc:
            status = str(exc)
        except (OSError, ValueError, BackendError):
            status = "Could not load this connection. Pair the tray again."
        root = MessageLoop()
        root.errors = errors
        root.fatal_trace = fatal_trace
        root.activation = getattr(release, "activation", None)
        configure_numeric_threads()
        app = App(root, config, settings, backend, device, status, local_root=local_root,
                  relay=bool(routing.host) and routing.settings.get("local_speaker") is not False)
        app.legacy_review = legacy_review
        app.profile_refused = not profile_read
        root.on_activate = app.show_running
        try:
            previous_start = mark_start(config)
            if restart_allowed(args.restarted, fatal_trace.previous_at, previous_start):
                app.restart_registered = register_restart(config)
                if not app.restart_registered:
                    raise RuntimeError()
        except (AttributeError, OSError, RuntimeError) as exc:
            errors.record("register-restart", exc)
        if fatal_trace.previous:
            previous_log = fatal_trace.path.with_suffix(".log.1").name
            app.recovery_notice = ("Hearwire Tray closed unexpectedly last time. "
                                   f"Details are in {previous_log} beside your profile.")
        root.after_idle(lambda: app.start_surface(quiet=args.sign_in or args.restarted))
        root.run()
        return 0
    except Exception as exc:
        errors.record("top-level", exc)
        failed = True
        if args.smoke_test:
            print(str(exc), file=sys.stderr)
        return 1
    finally:
        try:
            if app:
                app.quit(deliberate=False)
            elif root:
                root.close()
        except Exception as exc:
            errors.record("shutdown", exc)
        finally:
            try:
                if close_profile is not None:
                    close_profile()
                elif args.smoke_test:
                    fatal_trace.close()
            finally:
                threading.excepthook = previous_thread_hook
        if failed and not args.smoke_test:
            show_fatal_notice()
