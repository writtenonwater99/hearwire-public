"""Windows tray diagnostics and reconnect tests with no desktop dependency."""
import json
from copy import deepcopy
import sys
from unittest.mock import Mock

import pytest

from desktop.windows import diagnostics
from desktop.windows.app import App, CAPTURE_ERROR, main
from desktop.windows.backend import BackendError
from desktop.windows.loop import MessageLoop, WM_NCLBUTTONDOWN


def test_diagnostics_rotate_and_omit_exception_details(tmp_path, monkeypatch):
    monkeypatch.setattr(diagnostics, "LIMIT", 350)
    errors = diagnostics.TrayErrors(tmp_path / "profile" / "tray.log")
    try:
        raise ValueError("bearer-private-token https://hub.example/?auth=123 private draft")
    except ValueError as error:
        for _ in range(20):
            errors.record("ui-dispatch", error)
            errors.recovered("ui-dispatch")
    files = list(errors.path.parent.iterdir())
    assert {p.name for p in files} == {"tray.log", "tray.log.1"}
    for path in files:
        assert path.stat().st_size <= diagnostics.LIMIT
        text = path.read_text()
        assert "ValueError" in text and "test_windows_diagnostics.py" in text
        assert all(value not in text for value in ("bearer-private-token", "auth=123", "private draft", "hub.example"))
    assert diagnostics.TrayErrors(errors.path).last_error == errors.last_error


def test_fatal_trace_rotates_once_and_caps_previous_output(tmp_path, monkeypatch):
    enable = Mock()
    monkeypatch.setattr(diagnostics.faulthandler, "enable", enable)
    monkeypatch.setattr(diagnostics.faulthandler, "disable", Mock())
    monkeypatch.setattr(diagnostics.faulthandler, "is_enabled", lambda: False)
    path = tmp_path / "tray.fatal.log"
    path.write_bytes(b"x" * diagnostics.FATAL_LIMIT + b"\nFatal Python error: PyEval_RestoreThread\n")
    trace = diagnostics.FatalTrace(path)
    trace.open()
    try:
        assert trace.previous
        enable.assert_called_once_with(file=trace.stream, all_threads=False)
    finally:
        trace.close()
    archive = path.with_suffix(".log.1")
    assert archive.stat().st_size == diagnostics.FATAL_LIMIT
    assert not path.stat().st_size

    restarted = diagnostics.FatalTrace(path)
    restarted.open()
    try:
        assert not restarted.previous
        assert archive.stat().st_size == diagnostics.FATAL_LIMIT
    finally:
        restarted.close()


def test_countdown_diagnostics_use_fixed_labels_without_setting_health_error(tmp_path):
    errors = diagnostics.TrayErrors(tmp_path / "tray.log")
    errors.countdown_blocked("occlusion")
    errors.countdown_blocked("private window title")
    lines = errors.path.read_text().splitlines()
    assert [line.split(" ", 1)[1] for line in lines] == ["countdown-blocked occlusion", "countdown-blocked unknown"]
    assert errors.last_error is None
    assert diagnostics.TrayErrors(errors.path).last_error is None


@pytest.mark.parametrize("stderr, fatal", [
    (b"Exception ignored in: <function Image.__del__>\n", False),
    (b"Windows fatal exception: access violation\n", True),
])
def test_fatal_notice_requires_a_fatal_header(tmp_path, monkeypatch, stderr, fatal):
    monkeypatch.setattr(diagnostics.faulthandler, "enable", Mock())
    monkeypatch.setattr(diagnostics.faulthandler, "disable", Mock())
    monkeypatch.setattr(diagnostics.faulthandler, "is_enabled", lambda: False)
    path = tmp_path / "tray.fatal.log"
    path.write_bytes(stderr)
    written_at = path.stat().st_mtime
    trace = diagnostics.FatalTrace(path)
    trace.open()
    try:
        assert trace.previous is fatal
        assert trace.previous_at == (written_at if fatal else None)
    finally:
        trace.close()


def test_repeating_capture_error_logs_first_failure_and_total_on_recovery(tmp_path):
    loop = MessageLoop.__new__(MessageLoop)
    loop.errors = diagnostics.TrayErrors(tmp_path / "tray.log")

    def capture():
        raise RuntimeError("credential in failure message")

    for _ in range(300):
        loop.invoke(capture, "capture-tick")
        loop.invoke(lambda: True, "ui-dispatch")
    assert len(loop.errors.path.read_text().splitlines()) == 1
    loop.invoke(lambda: None, "capture-tick")
    assert "capture-tick RuntimeError repeated 299 times" in loop.errors.path.read_text()
    loop.invoke(capture, "capture-tick")
    loop.invoke(capture, "capture-tick")
    loop.errors.note("closed")
    lines = loop.errors.path.read_text().splitlines()
    assert len(lines) == 5
    assert lines[-2].endswith("capture-tick RuntimeError repeated 1 times")
    assert lines[-1].endswith("loop-return closed")
    assert "credential" not in "\n".join(lines)


def test_one_callback_failure_leaves_dispatch_available(tmp_path):
    root = MessageLoop.__new__(MessageLoop)
    root.errors = diagnostics.TrayErrors(tmp_path / "tray.log")
    root.invoke(Mock(side_effect=RuntimeError("bad Tcl callback")))
    assert root.invoke(lambda: 17) == 17
    assert "ui-dispatch RuntimeError" in root.errors.path.read_text()


def test_generic_dispatch_streak_survives_unrelated_success(tmp_path):
    from functools import partial

    root = MessageLoop.__new__(MessageLoop)
    root.errors = diagnostics.TrayErrors(tmp_path / "tray.log")

    def callback(fails):
        if fails:
            raise ValueError("secret")

    root.invoke(partial(callback, True))
    root.invoke(lambda: None)
    root.invoke(partial(callback, True))
    assert len(root.errors.path.read_text().splitlines()) == 1
    root.invoke(partial(callback, False))
    assert "ui-dispatch ValueError repeated 1 times" in root.errors.path.read_text()

@pytest.mark.skipif(sys.platform != "win32", reason="Windows native UI thread hook")
def test_modal_hook_reports_the_enter_message_before_returning():
    import ctypes as c
    from ctypes import wintypes as w
    from desktop.windows.tray import _Shell, _bind

    loop = MessageLoop()
    shell = _Shell(lambda *_: None, lambda: None, loop.message, lambda error: pytest.fail(str(error)))
    enter = Mock()
    close = loop.watch_modal(enter)
    assert close is not None
    try:
        send = _bind(c.WinDLL("user32"), "SendMessageW", w.LPARAM, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        send(shell.hwnd, 0x0211, 0, 0)
        enter.assert_called_once()
    finally:
        close()
        shell.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows native UI message queue")
def test_modal_hook_pauses_on_queued_caption_close_before_dispatch():
    import ctypes as c
    from ctypes import wintypes as w
    from desktop.windows.tray import _Shell

    loop = MessageLoop()
    shell = _Shell(lambda *_: None, lambda: None, loop.message, lambda error: pytest.fail(str(error)))
    pause = Mock()
    close = loop.watch_modal(pause)
    try:
        assert close is not None
        assert loop.post(shell.hwnd, WM_NCLBUTTONDOWN, 20, 0)  # HTCLOSE
        message = w.MSG()
        assert loop.peek(c.byref(message), shell.hwnd, WM_NCLBUTTONDOWN, WM_NCLBUTTONDOWN, 1)
        assert message.message == WM_NCLBUTTONDOWN and message.wParam == 20
        pause.assert_called_once()
    finally:
        if close is not None:
            close()
        shell.close()


@pytest.mark.parametrize("failure", [
    None, BackendError("HTTP 401"), BackendError("HTTP 502"),
    json.JSONDecodeError("invalid response", "", 0), AttributeError("unexpected route"),
])
def test_event_stream_reopens_after_failure(tmp_path, failure):
    app = App.__new__(App)
    app.root = Mock(errors=diagnostics.TrayErrors(tmp_path / "tray.log"))
    app.messages = Mock()
    stop = Mock()
    stop.is_set.return_value = False
    backend = Mock()
    calls = []

    def stream(_stop):
        calls.append(True)
        if len(calls) == 1:
            if failure:
                raise failure
            return
        yield "state", {"you": "fixture", "devices": []}
        stop.is_set.return_value = True

    backend.events.side_effect = stream
    app.follow(backend, stop, 1)
    assert len(calls) == 2
    assert app.messages.put.call_args_list[0].args[0][:2] == (1, "disconnect")
    assert app.messages.put.call_args_list[1].args[0][:2] == (1, "state")
    if isinstance(failure, AttributeError):
        assert "event-stream AttributeError" in app.root.errors.path.read_text()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows tray startup")
def test_console_free_startup_error_is_recorded_in_profile(tmp_path, monkeypatch):
    monkeypatch.setattr("desktop.windows.app.one_instance", Mock(side_effect=RuntimeError("secret value")))
    notice = Mock()
    monkeypatch.setattr("desktop.windows.app.show_fatal_notice", notice)
    assert main(["--config", str(tmp_path / "tray.json")]) == 1
    notice.assert_called_once_with()
    text = (tmp_path / "tray.log").read_text()
    assert "top-level RuntimeError" in text and "secret value" not in text

def test_guard_cancels_before_recording_failure():
    sequence = []
    loop = MessageLoop.__new__(MessageLoop)
    loop.errors = Mock()
    loop.errors.record.side_effect = lambda *_args, **_kwargs: sequence.append("record")
    loop.on_error = lambda: sequence.append("cancel")
    loop.invoke(Mock(side_effect=ValueError("bad window")))
    assert sequence == ["cancel", "record"]


def test_guard_discards_pending_review_and_closes_wake_microphone():
    app = App.__new__(App)
    app.root = MessageLoop.__new__(MessageLoop)
    app.root.errors = Mock()
    app.root.key = Mock()
    app.root.on_error = app.cancel_capture_on_error
    app.talk = Mock(capture=None, pending=None, draft=object())
    app.talk.cancel.side_effect = lambda: setattr(app.talk, "draft", None)
    app.wake = Mock(mic=object())
    app.dismiss = Mock()
    app.tray = Mock()
    app.status = ""
    app.notice = Mock(side_effect=lambda message, **_kwargs: setattr(app, "status", message))
    app.mic_active = False
    app.root.invoke(Mock(side_effect=TypeError("unexpected draft UI state")))
    assert app.talk.draft is None
    app.wake.close.assert_called_once_with()
    app.root.key.assert_called_once_with(2)
    app.tray.refresh_top.assert_called_once_with()
    app.notice.assert_called_once_with(CAPTURE_ERROR, show=True)
    app.root.invoke(Mock(side_effect=ValueError("repeat")))
    app.notice.assert_called_once_with(CAPTURE_ERROR, show=True)


def test_tick_cleanup_failure_keeps_original_error(tmp_path):
    app = App.__new__(App)
    app.closed = app.suspended = False
    app.talk_press = None
    app.button_held = True
    app.talk = Mock()
    app.talk.tick.side_effect = ValueError("private primary failure")
    app.cancel_capture_on_error = Mock(side_effect=RuntimeError("private cleanup failure"))
    app.schedule_tick = Mock()
    app.root = MessageLoop.__new__(MessageLoop)
    app.root.errors = diagnostics.TrayErrors(tmp_path / "tray.log")
    app.root.invoke(app.tick)
    saved = app.root.errors.path.read_text()
    assert "capture-cleanup RuntimeError" in saved
    assert "ui-dispatch ValueError" in saved
    assert "private primary failure" not in saved and "private cleanup failure" not in saved
    app.schedule_tick.assert_called_once_with()


def test_loop_return_reasons_do_not_replace_health_timestamp(tmp_path):
    errors = diagnostics.TrayErrors(tmp_path / "tray.log")
    errors.record("ui-dispatch", ValueError("hidden"))
    loop = MessageLoop.__new__(MessageLoop)
    loop.errors = errors
    loop.pump = lambda: "WM_QUIT"
    loop.run()
    assert errors.path.read_text().splitlines()[-1].endswith("loop-return WM_QUIT")
    assert diagnostics.TrayErrors(errors.path).last_error == errors.last_error


def test_shell_close_failure_still_closes_root_and_workers():
    app = App.__new__(App)
    app.closed, app.backend, app.wake = False, None, None
    app.stop, app.talk, app.tray, app.root, app.control, app.readers = (Mock() for _ in range(6))
    app.tray.close.side_effect = RuntimeError("panel already gone")
    with pytest.raises(RuntimeError):
        app.quit()
    app.root.close.assert_called_once()
    app.control.shutdown.assert_called_once()
    app.readers.shutdown.assert_called_once()


def test_icon_cleanup_failure_still_removes_shell_icon_and_retry_recovers():
    from desktop.windows.tray import Tray

    tray = Tray.__new__(Tray)
    tray.root, tray.shell = Mock(), Mock()
    tray.closed, tray.added, tray.retry = False, False, 1
    tray.review_visibility = None
    tray.state = ("amber", False)
    tray.update_icon = Mock(side_effect=RuntimeError("shell temporarily unavailable"))
    with pytest.raises(RuntimeError):
        tray._retry()
    tray.root.after.assert_called_once_with(2000, tray._retry)
    tray._dismiss = Mock(side_effect=RuntimeError("popup already gone"))
    with pytest.raises(RuntimeError):
        tray.close()
    tray.shell.close.assert_called_once()


def test_local_refresh_failure_keeps_existing_timer_period():
    from desktop.windows.backend import LocalBackend

    app = App.__new__(App)
    app.closed = False
    app.pairing_rejected = False
    app.backend = Mock(spec=LocalBackend, voice_enabled=False)
    app.readers = app.root = Mock()
    app.submit = Mock(side_effect=RuntimeError("one dispatch failed"))
    with pytest.raises(RuntimeError):
        app.refresh_local()
    app.root.after.assert_called_once_with(5000, app.refresh_local)


BASE_STATE = dict(
    you="fixture", device_form="laptop", speaker="fixture", muted=False, language="en",
    stt_language_detection=False, phone_wake_tickets=True, pending_approvals=1, pending_secret_requests=1,
    devices=[dict(id="fixture", name="Fixture PC", form="laptop", platform="windows", transport="ssh",
                  online=True, last_seen="2026-11-22T17:00:00+00:00")],
    speaking=dict(active=True, until=1234, reason="fixture", device="fixture"),
    reply_window=dict(enabled=False, window_s=6),
    language_requirements={"en": dict(heavy=False, gpu_recommended=False, download_mb=0)},
    recent=[dict(id="reply", at="2026-11-22T17:00:00+00:00", text="Fixture reply", device="fixture",
                 origin="fixture", thread="fixture-thread", name="Fixture thread", audio="")],
)
MISSING = object()
BAD_VALUES = (MISSING, None, False, 999, float("nan"), "", "unknown-field-value", [],
              [None], [[]], {}, {"unexpected": []})


def mutations(value, path=()):
    if not path:
        yield from BAD_VALUES[1:]
    base = value
    for key in path:
        base = base[key]
    for field in (*base, "unknown-extra-field"):
        for variant in BAD_VALUES:
            changed = deepcopy(value)
            nested = changed
            for key in path:
                nested = nested[key]
            if variant is MISSING:
                nested.pop(field, None)
            else:
                nested[field] = variant
            yield changed


def test_fuzz_hub_state_and_events_keep_panel_sane(tmp_path, monkeypatch):
    from desktop.windows import app as module

    monkeypatch.setattr(module, "ROOT", tmp_path)
    monkeypatch.setattr(module, "Tray", Mock())
    fake = Mock(voice_enabled=True, push_enabled=True)
    tray = App(Mock(hotkeys={}), tmp_path / "tray.json", {}, fake, "fixture", "", smoke=True)
    tray.tray.popup = None
    tray.wake_playback = Mock()
    state = BASE_STATE

    def check_panel():
        model = tray.panel_data()
        assert isinstance(model["connection"], str) and isinstance(model["speaker_id"], str)
        assert all(isinstance(row.name, str) and isinstance(row.presence, str) for row in model["devices"])
        assert all(isinstance(label, str) for label in model["pending"])
        if not model["connected"]:
            assert not model["pending"] and not model["talk"]

    paths = ((), ("speaking",), ("devices", 0), ("reply_window",),
             ("language_requirements",), ("language_requirements", "en"), ("recent", 0))
    for path in paths:
        for altered in mutations(state, path):
            tray.snapshot(altered)
            check_panel()
            tray.event("state", deepcopy(state))
            tray.event("state", altered)
            check_panel()
    for event in ("line", "spoken", "window", "needs", "finished", "thread.changed",
                  "desktop.counts", "approval", "secret_requests.changed", "disconnect", "unrecognized", None):
        payload = dict(state["recent"][0], pendings=1, pending_approvals=1, pending_secret_requests=1,
                       phase="finished", expires_at="2026-11-22T17:00:00+00:00", target={})
        for value in mutations(payload):
            tray.event("state", state)
            tray.event(event, value)
            check_panel()
    tray.quit()
