"""Tray setup, capability and scope regressions without desktop side effects."""
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from urllib.parse import urlencode

import pytest

from desktop.windows import app, backend
from desktop.windows.build_release import build
from desktop.windows.capture import FRAME_BYTES, pcm_wav
from desktop.windows.presentation import pairing_details, plain


CODE = "q" * 43


def test_tray_numeric_thread_defaults_preserve_user_overrides(monkeypatch):
    for name in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENBLAS_NUM_THREADS", "3")
    app.configure_numeric_threads()
    import os

    assert os.environ["OPENBLAS_NUM_THREADS"] == "3"
    assert os.environ["OMP_NUM_THREADS"] == "1"
    assert os.environ["MKL_NUM_THREADS"] == "1"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows tray startup")
def test_wake_off_tray_boot_does_not_import_numpy(tmp_path):
    from tools.perf.windows_tray import isolated_child

    script = """
import os
from pathlib import Path
import sys
from unittest.mock import Mock, patch

profile = Path(sys.argv[1])
os.environ["HEARWIRE_DISCOVERY_HOME"] = str(profile.parent)

class RejectNumPy:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "numpy" or fullname.startswith("numpy."):
            raise AssertionError("Wake-off tray tried to import NumPy")

sys.meta_path.insert(0, RejectNumPy())
from desktop.windows import app

with patch.object(app, "ROOT", profile.parent), patch.object(app, "one_instance", return_value=lambda: None), \\
     patch.object(app, "MessageLoop"), patch.object(app, "Tray"), \\
     patch.object(app, "load_settings", return_value={"mode": "remote", "url": "http://127.0.0.1:3790"}), \\
     patch.object(app, "load_token", return_value="isolated"), patch.object(app.threading, "Thread"):
    assert app.main(["--config", str(profile)]) == 0
assert "numpy" not in sys.modules
print(os.getpid())
"""
    with isolated_child([sys.executable, "-c", script, str(tmp_path / "tray.json")],
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as run:
        out, err = run.communicate(timeout=15)
        assert run.returncode == 0, err
        assert int(out) == run.pid


@pytest.mark.skipif(sys.platform != "win32", reason="Windows fixture child cleanup")
def test_perf_child_is_reaped_after_a_fixture_error():
    from tools.perf.windows_tray import isolated_child

    with pytest.raises(RuntimeError, match="fixture failed"):
        with isolated_child([sys.executable, "-c", "import time; time.sleep(60)"]) as child:
            assert child.poll() is None
            raise RuntimeError("fixture failed")
    assert child.poll() is not None


@pytest.mark.parametrize("url", ("https://hub.example:8443", "http://127.0.0.1:3790", "http://[::1]:3790"))
def test_pair_link_and_code_use_same_reviewed_origin(url):
    link = "hearwire://pair?" + urlencode({"url": url, "token": CODE})
    assert pairing_details(link, "http://unrelated.invalid") == (url, CODE)
    assert pairing_details(CODE, url) == (url, CODE)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows named activation event")
def test_second_instance_signals_only_its_profile(tmp_path):
    import ctypes as c
    from ctypes import wintypes as w

    first = app.one_instance(tmp_path / "one.json")
    other = app.one_instance(tmp_path / "two.json")
    try:
        wait = c.WinDLL("kernel32").WaitForSingleObject
        wait.argtypes, wait.restype = (w.HANDLE, w.DWORD), w.DWORD
        assert app.one_instance(tmp_path / "one.json") is None
        assert wait(other.activation, 0) == 258
        assert wait(first.activation, 0) == 0
        assert wait(first.activation, 0) == 258
    finally:
        first()
        other()


def test_start_surface_is_quiet_at_sign_in_and_tips_once_on_hand_launch(tmp_path, monkeypatch):
    client = app.App.__new__(app.App)
    client.backend = Mock()
    client.windows, client.settings = {}, {}
    client.tray, client.notice = Mock(), Mock()
    client.recovery_notice = None
    client.config = tmp_path / "tray.json"
    client.start_surface(quiet=True)
    client.tray._open.assert_not_called()
    client.start_surface()
    client.tray._open.assert_called_once_with()
    assert "arrow by the clock" in client.notice.call_args.args[0]
    assert app.load_settings(client.config)["tray_tip_seen"] is True
    client.start_surface()
    client.notice.assert_called_once()
    client.recovery_notice = "Recovered"
    client.show_recovery_notice()
    client.show_recovery_notice()
    assert client.notice.call_count == 2


def test_startup_approval_uses_windows_disabled_value(monkeypatch, tmp_path):
    registry = MagicMock(REG_SZ=1, REG_BINARY=3)
    monkeypatch.setitem(sys.modules, "winreg", registry)
    monkeypatch.setattr(app, "owns_startup_command", lambda *_: True)
    registry.QueryValueEx.side_effect = [("fake run value", 1), (b"\x03" + b"\0" * 11, 3)]
    assert app.startup_status(tmp_path / "tray.json", registry_path="test-run",
                              approved_path="test-approved") == (False, False)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows command-line parsing")
def test_startup_status_accepts_only_this_profiles_launcher(monkeypatch, tmp_path):
    registry = MagicMock(REG_SZ=1, REG_BINARY=3)
    monkeypatch.setitem(sys.modules, "winreg", registry)
    profile = tmp_path / "example tray.json"
    own = app.startup_command(profile)
    for arguments in (own, own[:-1], (own[0].upper(), *own[1:])):
        registry.QueryValueEx.side_effect = [
            (subprocess.list2cmdline(arguments), registry.REG_SZ), FileNotFoundError(),
        ]
        assert app.startup_status(profile) == (True, False)
    for arguments in (("someone-else.exe",), app.startup_command(tmp_path / "other.json"),
                      (*own, "--extra"), (*own[:-1], "--SIGN-IN")):
        registry.QueryValueEx.side_effect = [(subprocess.list2cmdline(arguments), registry.REG_SZ)]
        assert app.startup_status(profile) == (False, True)


def test_restart_registration_is_quiet_and_keeps_profile(monkeypatch, tmp_path):
    kernel = Mock()
    kernel.RegisterApplicationRestart.return_value = 0
    monkeypatch.setattr(app.ctypes, "WinDLL", lambda _name: kernel, raising=False)
    profile = tmp_path / "isolated tray.json"
    assert app.register_restart(profile)
    kernel.RegisterApplicationRestart.assert_called_once_with(
        subprocess.list2cmdline([str(app.ROOT / "desktop" / "windows" / "launch.py"),
                                 "--config", str(profile), "--restarted"]), 0xE)


def test_restart_after_recent_fatal_exit_is_suppressed(monkeypatch):
    monkeypatch.setattr(app.time, "time", lambda: 1000)
    assert not app.restart_allowed(True, 401)
    assert app.restart_allowed(True, 400)
    assert app.restart_allowed(True, None)
    assert app.restart_allowed(False, 999)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows tray startup")
@pytest.mark.parametrize("age", [None, 61, 601])
def test_restart_bound_survives_missing_fatal_marker_and_keeps_trace_for_teardown(
        monkeypatch, tmp_path, age):
    profile = tmp_path / "isolated.json"
    if age is not None:
        import os

        assert app.mark_start(profile) is None
        os.utime(profile.with_suffix(".restart"), times=(1000 - age, 1000 - age))
    monkeypatch.setattr(app.time, "time", lambda: 1000)
    monkeypatch.setenv("HEARWIRE_DISCOVERY_HOME", str(tmp_path))
    released = []

    def release():
        assert trace.stream is None
        released.append(True)

    monkeypatch.setattr(app, "one_instance", lambda _profile: release)
    monkeypatch.setattr(app, "load_settings", lambda _profile: {})
    monkeypatch.setattr(app, "load_token", lambda _profile: None)
    register = Mock(return_value=True)
    monkeypatch.setattr(app, "register_restart", register)
    callbacks = []
    monkeypatch.setattr(app, "atexit", SimpleNamespace(register=callbacks.append))
    trace = app.FatalTrace(profile.with_suffix(".fatal.log"))
    monkeypatch.setattr(app, "FatalTrace", lambda _path: trace)
    root, instance = Mock(), Mock()

    def make_loop():
        def teardown():
            assert not trace.stream.closed

        callbacks.append(teardown)
        return root

    monkeypatch.setattr(app, "MessageLoop", make_loop)
    monkeypatch.setattr(app, "App", lambda *args, **kwargs: instance)
    try:
        flags = ["--restarted"] if age is not None else []
        assert app.main(["--config", str(profile), *flags]) == 0
        instance.quit.assert_called_once_with(deliberate=False)
        assert register.call_count == (0 if age == 61 else 1)
        assert not trace.previous
        assert not trace.stream.closed
        assert not released
        assert profile.with_suffix(".restart").stat().st_mtime > 1000
        for close in reversed(callbacks):
            close()
        assert trace.stream is None
        assert released == [True]
    finally:
        trace.close()


@pytest.mark.parametrize("deliberate", [False, True])
def test_only_deliberate_quit_unregisters_restart_before_teardown(monkeypatch, tmp_path, deliberate):
    from test_windows_tray import make_tray

    _, root, _ = make_tray(monkeypatch)
    client = app.App(root, tmp_path / "tray.json", {}, None, "fixture", "", smoke=True)
    client.restart_registered = True
    order = []
    unregister = Mock(side_effect=lambda: order.append("unregister") or True)
    monkeypatch.setattr(app, "unregister_restart", unregister)
    root.close.side_effect = lambda: order.append("close")
    client.quit(deliberate=deliberate)
    client.quit()
    assert order == (["unregister", "close"] if deliberate else ["close"])


def test_pin_preferences_are_saved_and_reloaded(tmp_path):
    client = app.App.__new__(app.App)
    client.config = tmp_path / "tray.json"
    client.smoke, client.settings = False, {"notifications": True}
    client.remember_pin(True)
    assert app.load_settings(client.config) == {"tray_pinned": True, "notifications": True}
    client.remember_pin(False)
    assert not app.load_settings(client.config)["tray_pinned"]


def test_wake_is_scheduled_only_on_visible_home_and_closed_on_departure():
    client = app.App.__new__(app.App)
    client.closed, client.suspended, client.wake_enabled = False, False, True
    client.tick_timer, client.talk_press = None, None
    client.talk = Mock(capture=None, pending=None, draft=None, delivering=None)
    client.wake, client.root, client.icon = Mock(mic=object()), Mock(), Mock()
    client.tray = Mock()

    client.tray.wake_surface_visible.return_value = False
    client.schedule_tick()
    client.root.after.assert_not_called()
    client.suspend_wake()
    client.wake.close.assert_called_once_with()
    client.wake.mic = None
    client.tray.wake_surface_visible.return_value = True
    client.schedule_tick()
    assert client.root.after.call_args.args[0] == 200


@pytest.mark.parametrize("pinned", [False, True])
def test_compact_capture_returns_to_previous_visibility(pinned):
    client = app.App.__new__(app.App)
    client.return_to_hidden = True
    client.tray = Mock(popup=object(), pinned=pinned)
    client.restore_hidden()
    assert not client.return_to_hidden
    assert client.tray._dismiss.called is not pinned


@pytest.mark.parametrize("paste, address", [
    (CODE, "http://hub.example"), (CODE, "https://hub.example:0"),
    (CODE, "https://hub.example?"), (CODE, "https://user@hub.example"),
    (CODE, "https://hub.example/path"), (CODE, "https://hub.example\u202e"),
    ("hearwire://pair?" + urlencode([("url", "https://safe.example"), ("token", CODE), ("token", CODE)]), ""),
])
def test_pairing_refuses_bad_input_without_echoing_the_code(paste, address):
    with pytest.raises(backend.BackendError) as err:
        pairing_details(paste, address)
    assert CODE not in str(err.value)


def test_remote_pair_check_requires_a_desktop_token_and_device():
    remote = backend.RemoteBackend("http://127.0.0.1:3790", CODE)
    remote.state = Mock()
    for state in ({}, {"you": "pc", "device_form": "phone"}, {"you": "pc /", "device_form": "laptop"}):
        remote.state.return_value = state
        with pytest.raises(backend.BackendError, match="desktop or laptop"):
            remote.check_pairing()
    remote.state.return_value = {"you": "pc-1", "device_form": "laptop"}
    assert remote.check_pairing()["you"] == "pc-1"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows current-user DPAPI")
def test_dpapi_token_cannot_move_to_an_unreviewed_origin(tmp_path):
    config = tmp_path / "tray.json"
    backend.save_settings(config, {"url": "https://hub.example"})
    backend.save_token(config, CODE, url="https://hub.example")
    assert backend.load_token(config) == CODE
    backend.save_settings(config, {"url": "https://other.example"})
    with pytest.raises(backend.BackendError, match="address changed") as err:
        backend.load_token(config)
    assert CODE not in str(err.value)


def test_startup_set_and_clear_use_test_registry_path(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(app, "ROOT", Path("."))
    executable = Path("pythonw.exe")
    executable.touch()
    monkeypatch.setattr(app, "console_python", lambda: Path("python.exe"))
    launcher = Path("desktop/windows/launch.py")
    launcher.parent.mkdir(parents=True)
    launcher.touch()
    registry = MagicMock(HKEY_CURRENT_USER=123, REG_SZ=1)
    handle = registry.CreateKey.return_value.__enter__.return_value
    monkeypatch.setitem(sys.modules, "winreg", registry)
    path = "Software\\HearwireTest"
    config = Path("test profile.json")
    app.set_startup(config, True, registry_path=path)
    registry.CreateKey.assert_called_once_with(registry.HKEY_CURRENT_USER, path)
    registry.SetValueEx.assert_called_once_with(
        handle, "Hearwire Tray", 0, registry.REG_SZ,
        subprocess.list2cmdline([str(executable), str(launcher), "--config", str(config), "--sign-in"]))
    app.set_startup(config, False, registry_path=path)
    registry.DeleteValue.assert_called_once_with(handle, "Hearwire Tray")


def test_controls_and_bidirectional_marks_are_plain_text():
    assert plain("A\x00B\x1b\u202eC\u2066D\nE") == "A B  C D E"
    assert plain("one\r\ntwo", multiline=True) == "one \ntwo"


def test_remote_idle_has_no_timers_or_tk_and_drops_unbound_events(monkeypatch, tmp_path):
    monkeypatch.setattr(app, "ROOT", tmp_path)
    monkeypatch.setattr(app, "Tray", Mock())
    monkeypatch.setattr(app.threading, "Thread", Mock())
    remote = backend.RemoteBackend("http://127.0.0.1:3790", CODE)
    root = Mock(hotkeys={})
    tray = app.App(root, tmp_path / "tray.json", {}, remote, "pc", "")
    tray.tray.popup = None
    try:
        root.after.assert_not_called()
        root.tk_root.assert_not_called()
        tray.event("state", {"you": "pc", "device_form": "phone", "speaker": "other"})
        tray.event("spoken", {"origin": "pc", "device": "pc", "thread": "unbound"})
        assert tray.reachable is False and tray.spoken_receipt is None
        tray.event("state", {"you": "pc", "device_form": "laptop", "speaker": "pc"})
        tray.event("line", {"text": "reply"})
        tray.event("desktop.counts", {"pending_approvals": 2, "pending_secret_requests": 1})
        assert tray.reachable is True and tray.spoken_receipt is None
        assert tray.panel_data()["pending"] == ("2 pending approvals · Open on iPhone",
                                                "1 pending secret request · Open on iPhone")
        tray.event("disconnect", None)
        assert tray.reachable is False and tray.counts == {}
        root.after.assert_not_called()
    finally:
        tray.quit()


def test_pairing_form_defers_connection_until_both_public_confirmations(monkeypatch, tmp_path):
    import sys
    from types import SimpleNamespace
    from hook import routing

    paste, address = Mock(), Mock()
    paste.get.return_value = CODE
    address.get.return_value = "https://public.example"
    monkeypatch.setitem(sys.modules, "tkinter", SimpleNamespace(
        ttk=SimpleNamespace(Entry=Mock(side_effect=[paste, address]))))
    monkeypatch.setattr(routing, "settings", {})
    create_backend = Mock()
    monkeypatch.setattr(app, "make_backend", create_backend)

    form = Mock()
    form.px.side_effect = lambda value: value
    action = Mock()
    form.actions.return_value = {"Review hub address…": action}
    client = app.App.__new__(app.App)
    client.windows = {}
    client.backend, client.settings, client.smoke = None, {}, True
    client.device, client.local_root = "fixture", tmp_path
    client.dialog, client.ask, client.submit, client.control = Mock(return_value=form), Mock(), Mock(), Mock()
    client.open_pairing()
    review = dict(form.actions.call_args.args)["Review hub address…"]

    review()
    assert client.ask.call_args.args[1] == "Review hub address"
    assert CODE not in client.ask.call_args.args[2]
    create_backend.assert_not_called()
    client.ask.call_args.kwargs["yes"]()
    assert client.ask.call_args.args[1] == "Confirm public or unverified host"
    assert CODE not in client.ask.call_args.args[2]
    create_backend.assert_not_called()
    client.ask.call_args.kwargs["no"]()
    client.submit.assert_not_called()
    paste.delete.assert_not_called()

    review()
    client.ask.call_args.kwargs["yes"]()
    client.ask.call_args.kwargs["yes"]()
    create_backend.assert_called_once()
    client.submit.assert_called_once()
    paste.delete.assert_called_once_with(0, "end")


def test_a_second_confirmation_cannot_replace_an_unanswered_one():
    client = app.App.__new__(app.App)
    first, second, yes, no = Mock(), Mock(), Mock(), Mock()
    client.windows = {"confirm": first}
    client.dialog = Mock()
    assert client.ask(second, "Forget this pairing", "Fixture prompt", yes=yes, no=no) is first
    no.assert_called_once_with()
    yes.assert_not_called()
    client.dialog.assert_not_called()
    assert client.windows["confirm"] is first
    first.default_no.focus_force.assert_called_once_with()


def test_sheet_guards_approval_and_accepts_immediate_decline(monkeypatch):
    from types import SimpleNamespace

    client = app.App.__new__(app.App)
    client.windows = {}
    client.pause_auto_send = Mock()
    client.dismiss = Mock(side_effect=lambda key: client.windows.pop(key))
    client.dialog = Mock()
    client.tray = Mock()
    client.tray.shell.double_click_time.return_value = 500
    sheet = client.dialog.return_value
    sheet.actions.return_value = {"No": Mock(), "Yes": Mock()}
    def show(*_args, **_kwargs):
        client.windows["confirm"] = sheet.window
        return sheet

    client.dialog.side_effect = show
    yes, no = Mock(), Mock()
    clock = [100.0]
    monkeypatch.setattr(app.time, "monotonic", lambda: clock[0])
    client.ask(Mock(), "Example", "Continue?", yes=yes, no=no)
    decisions = dict(sheet.actions.call_args.args)
    decisions["Yes"]()  # The sheet has not been mapped yet.
    sheet.window.bind.call_args.args[1](SimpleNamespace(widget=sheet.window))
    clock[0] = 100.4
    decisions["Yes"]()
    yes.assert_not_called()
    no.assert_not_called()
    clock[0] = 100.5
    decisions["Yes"]()
    decisions["Yes"]()
    yes.assert_called_once_with()
    client.ask(Mock(), "Example", "Continue?", yes=yes, no=no)
    dict(sheet.actions.call_args.args)["No"]()
    no.assert_called_once_with()


def test_reply_window_event_is_ignored_during_confirmation():
    client = app.App.__new__(app.App)
    client.suspended = False
    client.stream_state = {"you": "pc"}
    client.wake_playback = None
    client.windows = {"confirm": object()}
    client.talk, client.schedule_tick = Mock(), Mock()
    client.event("window", {"device": "pc"})
    client.talk.event.assert_not_called()
    client.windows.clear()
    client.event("window", {"device": "pc"})
    client.talk.event.assert_called_once_with("window", {"device": "pc"})


def test_panel_shows_only_the_chord_windows_registered(monkeypatch):
    monkeypatch.setattr(app, "Hotkey", Mock())
    client = app.App.__new__(app.App)
    client.root = Mock()
    client.talk_press = None
    client.notice = Mock()
    client.backend = Mock(push_enabled=True)
    client.settings = {"push_to_talk": True, "talk_key": ["invalid old value"]}
    client.configure_hotkey()
    client.root.key.assert_called_with(1, *app.HOTKEYS["Ctrl+Alt+Space"], client.hotkey_pressed)
    assert client.registered_key == "Ctrl+Alt+Space"
    client.root.key.return_value = False
    client.configure_hotkey()
    assert client.registered_key is None and client.hotkey is None


def test_tokenless_local_recording_produces_a_draft(monkeypatch, tmp_path):
    pytest.importorskip("numpy")
    import listener
    import stt
    import speaker_verification
    import wake_cli

    local = backend.LocalBackend(tmp_path, "pc", None, None)
    monkeypatch.setattr(backend.LocalBackend, "push_enabled", True)
    monkeypatch.setattr(local, "_live", lambda: [dict(origin="pc", thread="t:test", title="work", at=1e20, t3=True)])
    monkeypatch.setattr(wake_cli, "profile_root", lambda: tmp_path)
    monkeypatch.setattr(speaker_verification.SpeakerVerification, "verify_pcm", lambda _self, _audio: "borderline")
    monkeypatch.setattr(listener, "cfg", dict)
    decoder = Mock()
    decoder.transcribe_for_review.return_value = "Check tests", "en", False
    monkeypatch.setattr(stt, "SpeechToText", Mock(return_value=decoder))
    result = local.utterance(pcm_wav([bytes(FRAME_BYTES)]))
    assert result["message"] == "Check tests"
    assert result["auto_send_voice"] is False and result["tripwire_risky"] is True
    assert result["candidates"][0]["via"] == "voice"
    assert not (tmp_path / "talkback.jsonl").exists()


def test_launcher_build_is_reproducible(tmp_path):
    package = build(tmp_path / "one")
    repeat = build(tmp_path / "two")
    assert package.read_bytes() == repeat.read_bytes()
    assert (package.parent / "SHA256SUMS.txt").read_bytes() == (repeat.parent / "SHA256SUMS.txt").read_bytes()

@pytest.mark.parametrize(("origin", "category", "tailnet"), [
    ("http://127.0.0.5", "Loopback", None),
    ("http://[::1]", "Loopback", None),
    ("https://localhost", "Loopback", None),
    ("https://10.0.10.9", "Private or tailnet address", None),
    ("https://172.31.3.9", "Private or tailnet address", None),
    ("https://192.168.3.9", "Private or tailnet address", None),
    ("https://100.127.255.255", "Private or tailnet address", None),
    ("https://[fd7a:115c:a1e0::1]", "Private or tailnet address", None),
    ("https://box.my-tailnet.ts.net.", "Tailnet DNS name", "my-tailnet.ts.net"),
    ("https://100.128.0.0", "Public or unverified host", None),
    ("https://[fd7a:115c:a1e1::1]", "Public or unverified host", None),
    ("https://hub.ts.net.bad.example", "Public or unverified host", None),
    ("https://ts.net", "Public or unverified host", None),
    ("https://bad_label.ts.net", "Public or unverified host", None),
    ("https://hub.tailnet.ts.net..", "Public or unverified host", None),
    ("https://100.64.2.1.", "Public or unverified host", None),
    ("https://hearwire.local", "Public or unverified host", None),
])
def test_pairing_classification_uses_only_the_literal_host(monkeypatch, origin, category, tailnet):
    import socket
    from desktop.windows.presentation import classify_host

    monkeypatch.setattr(socket, "getaddrinfo", Mock(side_effect=AssertionError("unexpected DNS lookup")))
    assert classify_host(origin) == (category, tailnet)


def tailnet_dns(monkeypatch, answers=None):
    """Answer *.ts.net lookups from a table keyed by the first label; tailnet addresses by default."""
    import socket

    def getaddrinfo(host, port, *args, **kwargs):
        found = (answers or {}).get(host.split(".")[0], ["100.101.1.2"])
        family = lambda ip: socket.AF_INET6 if ":" in ip else socket.AF_INET
        return [(family(ip), socket.SOCK_STREAM, 6, "", (ip, port)) for ip in found]

    monkeypatch.setattr(backend.socket, "getaddrinfo", getaddrinfo)


def test_pairing_requires_two_confirmations_for_a_public_host():
    from desktop.windows.presentation import confirm_pairing

    ask = Mock(side_effect=[True, False])
    assert not confirm_pairing(ask, "https://public.example")
    assert ask.call_count == 2
    assert "Public or unverified host" in ask.call_args_list[0].args[1]
    assert "push-to-talk audio" in ask.call_args_list[1].args[1]
    ask = Mock(return_value=False)
    assert not confirm_pairing(ask, "https://public.example")
    assert ask.call_count == 1


def test_pairing_review_names_the_old_hub_and_warns_on_tailnet_change(monkeypatch):
    from desktop.windows.presentation import confirm_pairing

    tailnet_dns(monkeypatch)

    ask = Mock(return_value=True)
    old = "https://old.laptop-one.ts.net"
    assert confirm_pairing(ask, "https://new.laptop-two.ts.net", old)
    assert ask.call_count == 2
    review = ask.call_args_list[0].args[1]
    assert old in review
    assert "changes from laptop-one.ts.net to laptop-two.ts.net" in review


@pytest.mark.parametrize("known_source", ("previous", "configured_hub"))
def test_known_tailnet_gets_one_prompt(known_source, monkeypatch):
    from desktop.windows.presentation import confirm_pairing

    tailnet_dns(monkeypatch)

    ask = Mock(return_value=True)
    known = {known_source: "https://old.My-Tailnet.ts.net.:8443"}
    assert confirm_pairing(ask, "https://new.my-tailnet.ts.net", **known)
    assert ask.call_count == 1


TAILNET_ANSWERS = {"public": ["203.0.113.5"], "mixed": ["100.101.1.2", "203.0.113.5"],
                   "tailnet": ["100.101.1.2", "fd7a:115c:a1e0::7"], "none": []}


@pytest.mark.parametrize(("name", "category", "prompts"), [
    ("public", "Public or unverified host", 2), ("mixed", "Public or unverified host", 2),
    ("none", "Public or unverified host", 2), ("tailnet", "Tailnet DNS name", 1)])
def test_tailnet_name_is_trusted_only_when_dns_answers_are_all_tailnet(monkeypatch, name, category, prompts):
    from desktop.windows.presentation import confirm_pairing

    tailnet_dns(monkeypatch, TAILNET_ANSWERS)
    ask = Mock(return_value=True)
    assert confirm_pairing(ask, f"https://{name}.my-tailnet.ts.net", configured_hub="https://hub.my-tailnet.ts.net")
    assert ask.call_count == prompts
    review = ask.call_args_list[0].args[1]
    assert f"Address type: {category}." in review
    assert ("did not resolve only to tailnet addresses" in review) == (name != "tailnet")


@pytest.mark.parametrize(("name", "tailnet"), [("public", False), ("mixed", False), ("tailnet", True)])
def test_a_tailnet_name_is_connected_like_any_https_host_trying_every_answer(monkeypatch, name, tailnet):
    # The pairing prompts and every later request follow one rule: all-tailnet answers make a
    # private tailnet hub; anything else is an ordinary public HTTPS host, which pairing accepted
    # only after the second confirmation. Neither is refused after it was confirmed.
    tailnet_dns(monkeypatch, TAILNET_ANSWERS)
    assert backend.resolves_to_tailnet(f"{name}.my-tailnet.ts.net", 8443) is tailnet
    connected = []

    def create_connection(address, *args):
        connected.append(address)
        raise ConnectionRefusedError("fixture")

    monkeypatch.setattr(backend.socket, "create_connection", create_connection)
    remote = backend.RemoteBackend(f"https://{name}.my-tailnet.ts.net:8443", "t" * 43)
    with pytest.raises(backend.BackendError, match="Hub connection failed"):
        remote.state()
    assert connected == [(ip, 8443) for ip in TAILNET_ANSWERS[name]]


def test_an_unroutable_ipv6_tailnet_answer_falls_back_to_ipv4(monkeypatch):
    tailnet_dns(monkeypatch, {"hub": ["fd7a:115c:a1e0::7", "100.101.1.2"]})
    tried, sock = [], object()

    def create_connection(address, *args):
        tried.append(address[0])
        if ":" in address[0]:
            raise OSError(101, "Network is unreachable")
        return sock

    monkeypatch.setattr(backend.socket, "create_connection", create_connection)
    connect = backend._tailnet_connection("hub.my-tailnet.ts.net")
    assert connect(("hub.my-tailnet.ts.net", 443), 4) is sock
    assert tried == ["fd7a:115c:a1e0::7", "100.101.1.2"]


@pytest.mark.parametrize("failure", ["error", "empty"])
def test_a_failed_tailnet_lookup_is_public_for_pairing_and_explained_on_connect(monkeypatch, failure):
    from desktop.windows.presentation import confirm_pairing

    def getaddrinfo(*_args, **_kwargs):
        if failure == "error":
            raise backend.socket.gaierror(-2, "Name or service not known")
        return []

    monkeypatch.setattr(backend.socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(backend.socket, "create_connection", Mock(side_effect=AssertionError("no lookup, no connect")))
    assert backend.resolves_to_tailnet("hub.my-tailnet.ts.net", 443) is False
    ask = Mock(return_value=True)
    assert confirm_pairing(ask, "https://hub.my-tailnet.ts.net", configured_hub="https://old.my-tailnet.ts.net")
    assert ask.call_count == 2 and "Address type: Public or unverified host." in ask.call_args_list[0].args[1]
    with pytest.raises(backend.BackendError, match="could not be looked up from this PC"):
        backend.RemoteBackend("https://hub.my-tailnet.ts.net", "t" * 43).state()


def test_a_slow_resolver_is_given_up_on_after_the_bounded_wait(monkeypatch):
    import threading
    import time

    release = threading.Event()
    monkeypatch.setattr(backend.socket, "getaddrinfo", lambda *_a, **_k: release.wait(30) and [])
    monkeypatch.setattr(backend, "LOOKUP_TIMEOUT", .2)
    try:
        started = time.monotonic()
        assert backend.resolves_to_tailnet("hub.my-tailnet.ts.net", 443) is False
        with pytest.raises(backend.BackendError, match="could not be looked up"):
            backend._tailnet_connection("hub.my-tailnet.ts.net")(("hub.my-tailnet.ts.net", 443), 4)
        assert time.monotonic() - started < 5
    finally:
        release.set()


@pytest.mark.parametrize(("answers", "category"), [(["100.101.1.2"], "Tailnet DNS name"),
                                                   (["203.0.113.5"], "Public or unverified host")])
def test_pairing_looks_up_a_tailnet_name_on_a_worker_and_shows_it_is_checking(monkeypatch, tmp_path, answers,
                                                                             category):
    from hook import routing

    lookups = []

    def getaddrinfo(host, port, *args, **kwargs):
        import threading
        lookups.append(threading.current_thread() is threading.main_thread())
        return [(backend.socket.AF_INET, backend.socket.SOCK_STREAM, 6, "", (ip, port)) for ip in answers]

    monkeypatch.setattr(backend.socket, "getaddrinfo", getaddrinfo)
    paste, address = Mock(), Mock()
    paste.get.return_value = CODE
    address.get.return_value = "https://hub.my-tailnet.ts.net"
    monkeypatch.setitem(sys.modules, "tkinter", SimpleNamespace(
        ttk=SimpleNamespace(Entry=Mock(side_effect=[paste, address]))))
    monkeypatch.setattr(routing, "settings", {})
    monkeypatch.setattr(app, "make_backend", Mock())
    form = Mock()
    form.px.side_effect = lambda value: value
    form.actions.return_value = {"Review hub address…": Mock()}
    client = app.App.__new__(app.App)
    client.windows = {}
    client.backend, client.settings, client.smoke = None, {}, True
    client.device, client.local_root = "fixture", tmp_path
    client.dialog, client.ask, client.submit = Mock(return_value=form), Mock(), Mock()
    client.control, client.readers = Mock(), Mock()
    client.open_pairing()
    client.windows["pairing"] = form.window
    review = dict(form.actions.call_args.args)["Review hub address…"]

    review()
    # Nothing is resolved or asked on the Tk thread: the window says it is checking and waits.
    assert lookups == [] and not client.ask.called
    status = form.text.return_value
    status.configure.assert_called_with(text="Checking address…")
    pool, lookup, answered, failed = client.submit.call_args.args
    assert pool is client.readers and client.submit.call_args.kwargs == {"same_connection": False}
    result = []
    worker = __import__("threading").Thread(target=lambda: result.append(lookup()))
    worker.start()
    worker.join(10)
    assert lookups == [False]
    answered(result[0])
    assert client.ask.call_args.args[1] == "Review hub address"
    assert f"Address type: {category}." in client.ask.call_args.args[2]
    status.configure.assert_called_with(text="")

    # A lookup that fails on the worker is reviewed as a public host.
    review()
    client.submit.call_args.args[3](OSError("fixture"))
    assert "Address type: Public or unverified host." in client.ask.call_args.args[2]


def test_failed_replacement_keeps_the_previous_pairing(tmp_path, monkeypatch):
    config = tmp_path / "tray.json"
    monkeypatch.setattr(backend, "_dpapi", lambda data, _encrypt: data)
    old = {"url": "https://old.example"}
    backend.save_pairing(config, old, CODE)
    monkeypatch.setattr(backend, "save_settings", Mock(side_effect=OSError("blocked")))
    with pytest.raises(OSError, match="blocked"):
        backend.save_pairing(config, {"url": "https://new.example"}, "r" * 43)
    assert backend.load_settings(config) == old
    assert backend.load_token(config) == CODE
