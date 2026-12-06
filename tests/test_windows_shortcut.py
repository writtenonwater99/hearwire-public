"""The background voice shortcut preserves focus and requires positive visibility evidence."""
import ctypes as c
from ctypes import wintypes as w
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from desktop.windows.app import AUTO_SEND_PAUSED, SHORTCUT_CANCEL_HINT
from desktop.windows.review_visibility import ReviewVisibility, _SessionInfo
from desktop.windows.tray import Tray, WS_EX_NOACTIVATE, WS_EX_TOPMOST
from test_windows_talk import FakeDesk, hybrid_app


def write_pointer(pointer, kind, value):
    c.cast(pointer, c.POINTER(kind))[0] = value


def track_hotkeys(root):
    root.hotkeys = {}

    def key(id, _modifiers=0, _code=0, callback=None):
        if callback is None:
            root.hotkeys.pop(id, None)
        else:
            root.hotkeys[id] = callback
        return True

    root.key = Mock(side_effect=key)


def evidence():
    checker = ReviewVisibility.__new__(ReviewVisibility)
    session = _SessionInfo(level=1)
    session.data.session.id = 5
    session.data.session.flags = 1
    checker.process_session = lambda _pid, current: write_pointer(current, w.DWORD, 5) or True
    checker.console = Mock(return_value=5)

    def query(_server, _session, _kind, data, size):
        write_pointer(data, c.c_void_p, c.addressof(session))
        write_pointer(size, w.DWORD, c.sizeof(session))
        return True

    checker.query_session = query
    checker.free_session = Mock()
    checker.notification_state = lambda out: write_pointer(out, c.c_int, 5) or 0
    checker.initialized = True
    checker.desktop = c.c_void_p(1)
    checker.close = Mock()
    checker.desktop_query = lambda _interface, _hwnd, current: write_pointer(current, w.BOOL, 1) or 0
    checker.visible, checker.minimized, checker.cloaked = Mock(return_value=True), Mock(return_value=False), Mock(return_value=False)
    checker.is_window = Mock(return_value=True)
    checker.shell = Mock()
    checker.shell.active_window.return_value = 20
    checker.shell.get_style.return_value = WS_EX_TOPMOST | WS_EX_NOACTIVATE
    checker.shell.rect.side_effect = lambda _hwnd, out: write_pointer(out, w.RECT, w.RECT(10, 10, 400, 300)) or True
    checker.shell.work_area.return_value = w.RECT(0, 0, 1200, 800)
    checker.unobstructed = Mock(return_value=True)
    checker.ui_thread = 15
    checker.gui_info = Mock(return_value=True)
    checker.queue_status = Mock(return_value=0)
    checker.key_state = Mock(return_value=0)
    return checker, session


@pytest.mark.parametrize("failure", [
    "locked", "other console", "no session data", "session inactive", "no notification status",
    "busy", "fullscreen", "presentation", "quiet time", "another desktop", "no desktop COM", "desktop error",
    "unmapped", "minimized", "cloaked", "no cloak evidence", "not topmost", "not passive", "outside work area",
    "covered", "menu", "tracking unknown", "focus arrived", "escape queued", "escape held",
])
@pytest.mark.parametrize("already_armed", [False, True])
def test_failed_native_evidence_keeps_review_manual(monkeypatch, failure, already_armed):
    checker, session = evidence()
    assert checker.blocker(10) is None
    repairs = {
        "locked": lambda: setattr(session.data.session, "flags", 0),
        "other console": lambda: setattr(checker.console, "return_value", 8),
        "no session data": lambda: setattr(checker, "query_session", Mock(return_value=False)),
        "session inactive": lambda: setattr(session.data.session, "state", 4),
        "no notification status": lambda: setattr(checker, "notification_state", Mock(return_value=-1)),
        "another desktop": lambda: setattr(checker, "desktop_query", Mock(return_value=0)),
        "desktop error": lambda: setattr(checker, "desktop_query", Mock(return_value=-1)),
        "unmapped": lambda: setattr(checker.visible, "return_value", False),
        "minimized": lambda: setattr(checker.minimized, "return_value", True),
        "cloaked": lambda: setattr(checker.cloaked, "return_value", True),
        "no cloak evidence": lambda: setattr(checker.cloaked, "return_value", None),
        "not topmost": lambda: setattr(checker.shell.get_style, "return_value", WS_EX_NOACTIVATE),
        "not passive": lambda: setattr(checker.shell.get_style, "return_value", WS_EX_TOPMOST),
        "outside work area": lambda: setattr(checker.shell.work_area, "return_value", w.RECT(15, 0, 1200, 800)),
        "covered": lambda: setattr(checker.unobstructed, "return_value", False),
        "tracking unknown": lambda: setattr(checker.gui_info, "return_value", False),
        "focus arrived": lambda: setattr(checker.shell.active_window, "return_value", 10),
        "escape queued": lambda: setattr(checker.queue_status, "return_value", 0x00800000),
        "escape held": lambda: setattr(checker.key_state, "return_value", 0x8000),
    }
    notification = {"busy": 2, "fullscreen": 3, "presentation": 4, "quiet time": 6}
    if failure in notification:
        checker.notification_state = lambda out: write_pointer(out, c.c_int, notification[failure]) or 0
    elif failure == "no desktop COM":
        checker.desktop_query = None
        checker.create = Mock(return_value=-1)
    elif failure == "menu":
        def tracking(_thread, info):
            info._obj.flags = 4
            return True
        checker.gui_info.side_effect = tracking
    else:
        repairs[failure]()
    desk = FakeDesk()
    app = hybrid_app(desk, monkeypatch)
    app.session_locked = False
    app.shortcut_voice = True
    track_hotkeys(app.root)
    if already_armed:
        app.root.hotkeys[2] = app.escape_voice
    app.windows["echo"] = review = Mock()
    app.tray.shortcut_review_blocker.side_effect = lambda _page: checker.blocker(10)
    desk.talk.draft = (desk.result, None, 30, 2 if already_armed else None)
    app.shortcut_arm = None if already_armed else desk.talk.draft
    desk.time = 2 if already_armed else 0
    app.check_shortcut_countdown()
    assert desk.talk.draft[3] is None and app.shortcut_arm is None
    assert not app.root.hotkeys
    blocker = checker.blocker(10)
    assert blocker is not None
    app.root.errors.countdown_blocked.assert_called_once_with(blocker)
    assert all(call.args == (2,) for call in app.root.key.call_args_list)
    app.root.after_idle.call_args.args[0]()
    review.countdown_label.configure.assert_called_once_with(text=AUTO_SEND_PAUSED, image="")
    review.cancel_hint.pack.assert_called_once()
    app.tray.shortcut_review_blocker.side_effect = None
    app.tray.shortcut_review_blocker.return_value = None
    app.check_shortcut_countdown()
    desk.tick(4)
    assert desk.talk.draft and not any(row[0] == "tell" for row in desk.log)
    app.root.errors.countdown_blocked.assert_called_once_with(blocker)


@pytest.mark.parametrize("blocker", ["sheet", "menu", "grab", "page hidden", "window hidden", "different page"])
def test_tray_blockers_stop_before_entering_com(blocker):
    tray = Tray.__new__(Tray)
    tray.review_visibility = Mock()
    tray.passive = True
    tray.menu_open = tray.presenting = tray.restyling = False
    tray.popup = Mock()
    tray.popup.state.return_value = "normal"
    tray.popup.grab_current.return_value = object() if blocker == "grab" else None
    tray.popup.winfo_viewable.return_value = blocker != "window hidden"
    page = Mock()
    page.winfo_viewable.return_value = blocker != "page hidden"
    tray.pages = SimpleNamespace(sheet=object() if blocker == "sheet" else None,
                                 current=object() if blocker == "different page" else page)
    tray.menu_open = blocker == "menu"
    assert tray.shortcut_review_blocker(page) in ("review", "interaction")
    tray.review_visibility.blocker.assert_not_called()


def test_visible_shortcut_review_counts_down_and_sends_once(monkeypatch):
    desk = FakeDesk()
    app = hybrid_app(desk, monkeypatch)
    app.session_locked = False
    track_hotkeys(app.root)
    app.windows["echo"] = Mock()
    checker, _session = evidence()
    app.tray.shortcut_review_blocker.side_effect = lambda _page: checker.blocker(10)
    desk.talk.draft = app.shortcut_arm = (desk.result, None, 30, None)
    app.check_shortcut_countdown()
    assert desk.talk.draft[3] == 2
    assert app.root.hotkeys == {2: app.escape_voice}
    for when in (1, 1.99, 2, 3):
        desk.time = when
        app.check_shortcut_countdown()
        desk.talk.tick(False)
    assert app.tray.shortcut_review_blocker.call_count == 4
    assert desk.confirmed is False
    assert len([entry for entry in desk.log if entry[0] == "tell"]) == 1


def test_visible_review_stays_manual_if_windows_refuses_escape_registration(monkeypatch):
    desk = FakeDesk()
    app = hybrid_app(desk, monkeypatch)
    app.shortcut_voice = True
    app.session_locked = False
    app.windows["echo"] = review = Mock()
    app.tray.shortcut_review_blocker.return_value = None
    track_hotkeys(app.root)
    key = app.root.key.side_effect
    app.root.key.side_effect = lambda id, *args: False if args else key(id)
    desk.talk.draft = app.shortcut_arm = (desk.result, None, 30, None)
    app.check_shortcut_countdown()
    app.root.after_idle.call_args.args[0]()
    assert not app.root.hotkeys and app.talk.draft[3] is None and app.shortcut_arm is None
    review.countdown_label.configure.assert_called_once_with(text=AUTO_SEND_PAUSED, image="")


@pytest.mark.parametrize("stage", ["opening", "capture", "transcribing", "countdown"])
def test_shortcut_escape_cancels_at_each_stage(monkeypatch, stage):
    desk = FakeDesk()
    app = hybrid_app(desk, monkeypatch)
    app.tray.passive = app.shortcut_voice = True
    app.shortcut_arm = None
    app.dismiss = Mock()
    if stage in ("capture", "opening"):
        desk.talk.tap()
        if stage == "opening":
            desk.talk.capture.mic = None
    elif stage == "transcribing":
        from concurrent.futures import Future
        desk.talk.pending = (Future(), None, 30)
    else:
        desk.talk.draft = (desk.result, None, 30, 2)
    app.escape_voice()
    app.root.key.assert_called_once_with(2)
    app.tray.shell.return_focus.assert_not_called()
    assert not (desk.talk.capture or desk.talk.pending or desk.talk.draft or app.shortcut_voice)
    assert not any(item[0] == "tell" for item in desk.log)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows native Z order")
@pytest.mark.parametrize(("bounds", "visible"), [
    ((9, 9, 11, 11), False),  # One pixel at the corner of the higher window.
    ((0, 0, 10, 10), True),   # Edges meet without overlapping pixels.
    ((0, 0, 9, 9), True),
])
def test_native_overlap_in_front_compares_both_window_rectangles(bounds, visible):
    checker, _session = evidence()
    del checker.unobstructed
    checker.above = Mock(side_effect=[11, None])
    bounds = w.RECT(*bounds)
    assert checker.unobstructed(10, bounds) is visible
    checker.above = Mock(side_effect=[11, None])
    checker.cloaked.return_value = True
    assert checker.unobstructed(10, bounds)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows native Z order")
@pytest.mark.parametrize(("style", "alpha", "mask", "ignored"), [
    (0x80020, 25, 2, True), (0x80020, 26, 2, False), (0x80020, 255, 2, False),
    (0x80020, 0, 1, False), (0x80020, None, 0, False), (0x80000, 0, 2, False),
    (0x20, 0, 2, False), (0, 0, 2, False),
])
def test_only_proven_faint_click_through_overlays_are_ignored(style, alpha, mask, ignored):
    import ctypes as c

    checker, _session = evidence()
    del checker.unobstructed
    checker.above = Mock(side_effect=[11, None])
    checker.shell.get_style.return_value = style

    def attributes(_window, _color, opacity, flags):
        if alpha is None:
            return False
        c.cast(opacity, c.POINTER(w.BYTE)).contents.value = alpha
        c.cast(flags, c.POINTER(w.DWORD)).contents.value = mask
        return True

    checker.layered_attributes = attributes
    assert checker.unobstructed(10, w.RECT(9, 9, 25, 25)) is ignored


@pytest.mark.skipif(sys.platform != "win32", reason="Windows native Z order")
@pytest.mark.parametrize(("name", "owner", "width", "style", "ignored"), [
    ("ThumbnailDeviceHelperWnd", 8, 1, 0x08280088, True),
    ("ForegroundStaging", 8, 1, 0x08200088, True),
    ("ThumbnailDeviceHelperWnd", 9, 1, 0x08280088, False),  # A lookalike from another process.
    ("ThumbnailDeviceHelperWnd", 0, 1, 0x08280088, False),  # Unreadable owner.
    ("ThumbnailDeviceHelperWnd", 8, 2, 0x08280088, False),
    ("ThumbnailDeviceHelperWnd", 8, 1, 0x08080088, False),
    ("Shell_TrayWnd", 8, 1, 0x08280088, False),
    ("tooltips_class32", 8, 1, 0x08280088, False),
])
def test_only_recognized_tiny_explorer_helpers_are_ignored(name, owner, width, style, ignored):
    checker, _session = evidence()
    del checker.unobstructed
    checker.above = Mock(side_effect=[11, None])
    checker.shell.rect.side_effect = lambda _, out: write_pointer(out, w.RECT, w.RECT(10, 10, 10 + width, 11)) or True
    checker.shell.get_style.return_value = style
    checker.shell_window = lambda: 12

    def window_class(_hwnd, buffer, _length):
        buffer.value = name
        return len(name)

    checker.window_class = window_class
    checker.window_process = lambda hwnd, out: write_pointer(out, w.DWORD, owner if hwnd == 11 else 8) or 1
    assert checker.unobstructed(10, w.RECT(9, 9, 25, 25)) is ignored


@pytest.mark.skipif(sys.platform != "win32", reason="Windows native Z order")
@pytest.mark.parametrize("failure", ["destroyed", "cycle", "rectangle", "invalid rectangle", "above"])
def test_unreadable_window_list_fails_closed(failure):
    checker, _session = evidence()
    del checker.unobstructed
    checker.above = Mock(return_value=11)
    if failure == "destroyed":
        checker.is_window.side_effect = lambda hwnd: hwnd != 11
    elif failure == "cycle":
        checker.above.return_value = 10
    elif failure == "rectangle":
        checker.shell.rect.side_effect = None
        checker.shell.rect.return_value = False
    elif failure == "invalid rectangle":
        checker.shell.rect.side_effect = lambda _, out: write_pointer(out, w.RECT, w.RECT(20, 10, 10, 11)) or True
    else:
        checker.above.side_effect = lambda *_: c.set_last_error(1400) or None  # ERROR_INVALID_WINDOW_HANDLE
    assert not checker.unobstructed(10, w.RECT(9, 9, 25, 25))


@pytest.mark.parametrize("flagged", [False, True])
def test_manual_shortcut_review_releases_capture_escape_once_and_shows_cancel(monkeypatch, flagged):
    desk = FakeDesk()
    app = hybrid_app(desk, monkeypatch)
    app.shortcut_voice = app.tray.passive = True
    app.dismiss, app.dialog = Mock(), Mock()
    app.dialog.return_value.actions.return_value = {"Cancel": Mock(), "Send": Mock()}
    track_hotkeys(app.root)
    app.root.hotkeys[2] = app.escape_voice
    app.root.tk_root.return_value.grab_current.return_value = None
    result = dict(desk.result, auto_send_voice=flagged, tripwire_risky=flagged)
    assert app.echo(result, automatic=flagged) is False
    app.root.key.assert_called_once_with(2)
    assert not app.root.hotkeys
    app.dialog.return_value.text.assert_any_call(SHORTCUT_CANCEL_HINT, style="NoteMeta.TLabel")


def test_op23_01_in_window_manual_review_does_not_reserve_system_escape(monkeypatch):
    desk = FakeDesk()
    app = hybrid_app(desk, monkeypatch)
    app.shortcut_voice = app.tray.passive = False
    app.dismiss, app.dialog = Mock(), Mock()
    app.dialog.return_value.actions.return_value = {"Cancel": Mock(), "Send": Mock()}
    track_hotkeys(app.root)
    app.root.hotkeys[2] = app.escape_voice
    assert app.echo(dict(desk.result, auto_send_voice=False)) is False
    assert 2 not in app.root.hotkeys
    assert app.dialog.return_value.actions.call_args.args[0] == ("Cancel", app.cancel_talk)


def test_opening_error_releases_the_shortcut_before_any_capture(monkeypatch):
    desk = FakeDesk()
    app = hybrid_app(desk, monkeypatch)
    del app.start_manual_capture
    track_hotkeys(app.root)
    app.wake = Mock()
    app.wake.close.side_effect = RuntimeError("fixture opening failure")
    with pytest.raises(RuntimeError, match="fixture opening failure"):
        app.tap_to_talk(shortcut=True)
    assert not app.root.hotkeys
    assert [call.args[:3] for call in app.root.key.call_args_list] == [(2, 0, 0x1b), (2,)]


@pytest.mark.parametrize("action", ["hide", "send", "error", "lock", "quit", "local Escape"])
def test_leaving_shortcut_review_releases_escape(monkeypatch, tmp_path, action):
    from desktop.windows.app import App
    from test_windows_tray import make_tray

    _tray, root, _shell = make_tray(monkeypatch)
    track_hotkeys(root)
    desk = FakeDesk()
    app = App(root, tmp_path / "tray.json", {}, None, "fixture", "Escape test", smoke=True)
    app.talk.io.shutdown()
    app.talk = desk.talk
    app.talk.echo = app.echo
    app.talk.delivery_changed = app.delivery_changed
    app.notice = Mock()
    app.shortcut_voice = True
    app.tray.passive = action != "local Escape"
    app.tray.popup = Mock()
    page = app.windows["echo"] = Mock(key="echo", on_back=app.cancel_talk)
    app.tray.pages = Mock(current=page, sheet=None)
    app.talk.draft = (desk.result, None, 30, None if action == "local Escape" else 2)
    if action != "local Escape":
        root.hotkeys[2] = app.escape_voice

    def deliver(*_args, **_kwargs):
        assert 2 not in root.hotkeys
        return {"status": "delivered", "id": "delivery-1", "target": "Work"}

    desk.tell = Mock(side_effect=deliver)
    exits = {
        "hide": app.tray._dismiss,
        "send": app.talk.send,
        "error": app.cancel_capture_on_error,
        "lock": lambda: app.power(True, lock=True),
        "quit": app.quit,
        "local Escape": lambda: app.tray._escape(object()),
    }
    try:
        exits[action]()
        if action == "send":
            assert app.talk.draft is not None and 2 not in root.hotkeys
            desk.tick(1)  # Delivery acknowledgement, after the transport began without Escape.
        assert 2 not in root.hotkeys and not app.talk.draft
        if action == "send":
            desk.tell.assert_called_once()
        else:
            desk.tell.assert_not_called()
    finally:
        app.quit()


@pytest.mark.parametrize("stage", ["transcribing", "countdown", "manual"])
@pytest.mark.parametrize("shortcut", [False, True])
def test_talk_key_during_a_review_never_sends_or_discards(monkeypatch, stage, shortcut):
    from concurrent.futures import Future

    desk = FakeDesk()
    app = hybrid_app(desk, monkeypatch)
    app.hotkey = Mock()
    app.hotkey.held.return_value = False  # WM_HOTKEY queued, but the user already released the chord.
    app.shortcut_voice = shortcut
    app.shortcut_arm = None
    track_hotkeys(app.root)
    if stage == "transcribing":
        desk.talk.pending = (Future(), None, 30)
    else:
        desk.talk.draft = (desk.result, None, 30, 2 if stage == "countdown" else None)
    if stage in ("transcribing", "countdown"):
        app.root.hotkeys[2] = app.escape_voice
    app.press_talk = Mock()
    app.hotkey_pressed()
    app.press_talk.assert_not_called()
    if stage == "transcribing":
        assert desk.talk.pending and 2 in app.root.hotkeys
    else:
        assert desk.talk.draft and desk.talk.draft[3] is None and 2 not in app.root.hotkeys
    assert not any(item[0] == "tell" for item in desk.log)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows focus and Tk wrapper")
@pytest.mark.parametrize("scenarios", ["0,1,2", "3,4,5"], ids=["countdown", "manual-and-pinned"])
def test_global_shortcut_cold_and_reopened_preserves_foreground_and_keyboard_focus(tmp_path, scenarios):
    from subprocess import PIPE
    from tools.perf.windows_tray import isolated_child

    with isolated_child([sys.executable, "-X", "faulthandler", __file__, str(tmp_path / "tray.json"), scenarios],
                        stdout=PIPE, stderr=PIPE, text=True) as child:
        output, errors = child.communicate(timeout=12)
    assert child.returncode == 0, (output, errors)
    assert "FOCUS_PRESERVED" in output and not errors, (output, errors)


def native_shortcut_fixture(profile, scenarios=range(6)):
    from concurrent.futures import Future
    from pathlib import Path
    import tkinter

    from desktop.windows.app import App
    from desktop.windows.capture import FRAME_BYTES
    from desktop.windows.loop import MessageLoop, WM_HOTKEY
    from desktop.windows.smoke import FakeBackend, TARGET
    from desktop.windows.tray import _bind
    from test_windows_talk import Inline

    loop = MessageLoop()
    backend = FakeBackend()
    deliveries = []
    backend.tell = lambda *_args, **_kwargs: deliveries.append(True) or {"status": "delivered"}
    backend.utterance = lambda _wav: dict(verdict="send", message="Fixture review", candidates=[TARGET],
                                         risky=False, auto_send_voice=True)
    app = App(loop, Path(profile), {}, backend, "smoke", "Shortcut test", smoke=True)
    app.reachable = True
    app.spoken_target = TARGET
    app.talk.controls.shutdown()
    app.talk.io.shutdown()
    opening, transcription = None, None

    class VoiceIO(Inline):
        def submit(self, fn, *args, **kwargs):
            if fn == backend.listening and args == (True,):
                return opening
            if fn == app.talk._upload:
                return transcription
            return super().submit(fn, *args, **kwargs)

    app.talk.io = app.talk.controls = VoiceIO()
    app.talk.check_recipient = None  # The separate routing fixture tests the live lookup.
    app.talk.mic = lambda: SimpleNamespace(drain=lambda: [bytes(FRAME_BYTES)], close=lambda: None)
    app.hotkey = SimpleNamespace(held=lambda: True)
    review_registrations = []

    def fake_key(key, _mods=0, _code=0, callback=None):
        if callback is not None:
            if key == 2 and "echo" in app.windows:
                review_registrations.append(rounds)
            loop.hotkeys[key] = callback
        else:
            loop.hotkeys.pop(key, None)
        return True

    loop.key = fake_key
    loop.hotkeys[1] = app.hotkey_pressed
    user = c.WinDLL("user32")
    create = _bind(user, "CreateWindowExW", w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD,
                   c.c_int, c.c_int, c.c_int, c.c_int, w.HWND, w.HMENU, w.HINSTANCE, c.c_void_p)
    show = _bind(user, "ShowWindow", w.BOOL, w.HWND, c.c_int)
    focus = _bind(user, "SetFocus", w.HWND, w.HWND)
    active = _bind(user, "SetActiveWindow", w.HWND, w.HWND)
    foreground = _bind(user, "GetForegroundWindow", w.HWND)
    get_focus = _bind(user, "GetFocus", w.HWND)
    get_active = _bind(user, "GetActiveWindow", w.HWND)
    destroy = _bind(user, "DestroyWindow", w.BOOL, w.HWND)
    send = _bind(user, "SendMessageW", w.LPARAM, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
    at_point = _bind(user, "WindowFromPoint", w.HWND, w.POINT)
    editor = create(0, "EDIT", "Shortcut focus fixture", 0x00CF0000, 20, 20, 250, 100, None, None, None, None)
    assert editor
    show(editor, 4)
    active(editor)
    focus(editor)
    original_foreground = foreground()
    assert get_active() == editor and get_focus() == editor

    def reject_focus(_widget):
        raise AssertionError("A passive Tk presentation requested focus")

    saved_focus_set, saved_focus_force = tkinter.Misc.focus_set, tkinter.Misc.focus_force
    tkinter.Misc.focus_set = tkinter.Misc.focus_force = reject_focus
    probes = []
    in_tcl = False
    invoke = loop.invoke

    def around_poll(callback, source=None):
        nonlocal in_tcl
        if source != "tk-poll":
            return invoke(callback, source)
        in_tcl = True
        try:
            return invoke(callback, source)
        finally:
            in_tcl = False

    def check(hwnd):
        assert not in_tcl
        probes.append(hwnd)
        return True

    loop.invoke = around_poll
    app.tray.review_visibility = SimpleNamespace(blocker=lambda hwnd, **_: None if check(hwnd) else "window",
                                                 close=lambda: None)
    remaining = iter(scenarios)
    rounds = next(remaining)

    def echo(result, automatic=False):
        response = app.echo(result, automatic)
        if result:
            assert 2 not in loop.hotkeys  # Checking visibility is not an active countdown.
            # These rounds exercise a visible review. Complete Tk's queued page map
            # before the next application tick samples visibility on a busy runner.
            loop.tk.update_idletasks()
            assert app.windows["echo"].winfo_viewable()
        return response

    app.talk.echo = echo

    def assert_passive():
        assert app.tray.passive and app.tray.popup.winfo_viewable()
        assert foreground() == original_foreground
        assert get_active() == editor and get_focus() == editor
        style = app.tray.shell.get_style(app.tray.panel_handle(), -20)
        assert style & WS_EX_NOACTIVATE and style & WS_EX_TOPMOST

    def begin():
        nonlocal opening, transcription
        opening, transcription = Future(), Future()
        assert loop.post(loop.hwnd, WM_HOTKEY, 1, 0)
        loop.after(140, microphone_opening)

    def microphone_opening():
        assert_passive()
        assert app.mic_active and app.talk.capture and 2 in loop.hotkeys
        assert not opening.done()  # the preview can open while the hold is still in flight
        opening.set_result(None)
        loop.after(70, capture)

    def capture():
        assert_passive()
        assert app.mic_active and app.shortcut_voice and 2 in loop.hotkeys
        app.release_talk("hotkey", quick=True)
        app.talk_started -= 1  # Exercise the second tap after the debounce interval.
        assert loop.post(loop.hwnd, WM_HOTKEY, 1, 0)
        loop.after(70, transcribing)

    def transcribing():
        assert_passive()
        assert app.talk.pending and not app.mic_active and 2 in loop.hotkeys
        app.release_talk("hotkey", quick=True)
        transcription.set_result(dict(verdict="send", message="Fixture review", candidates=[TARGET],
                                      risky=False, auto_send_voice=rounds not in (3, 5)))
        loop.after(140, review)

    def review():
        assert_passive()
        assert "echo" in app.windows and app.talk.draft
        if rounds in (3, 5):  # Manual from the outset.
            assert rounds not in review_registrations
            assert app.talk.draft[3] is None and 2 not in loop.hotkeys
            cancel()
            return
        assert app.talk.draft[3] is not None and probes and 2 in loop.hotkeys
        assert not app.windows["echo"].cancel_hint.winfo_ismapped()
        if rounds == 4:
            press_over_send()
            return
        if rounds == 2:  # A genuine Escape while counting still cancels after releasing the hotkey.
            assert loop.post(loop.hwnd, WM_HOTKEY, 2, 0)
            loop.after(70, settled)
            return
        if rounds == 0:
            # A client click pauses the countdown through the native message hook.
            assert loop.post(app.windows["echo"].winfo_id(), 0x0201, 0, 0)
        else:
            assert loop.post(loop.hwnd, WM_HOTKEY, 1, 0)
            loop.after(70, continued)
            return
        loop.after(70, cancel)

    def continued():
        assert_passive()
        assert app.talk.capture and app.talk.capture.prefix and not app.talk.draft
        assert 2 in loop.hotkeys
        assert loop.post(loop.hwnd, WM_HOTKEY, 2, 0)
        loop.after(70, settled)

    def cancel():
        assert_passive()
        assert app.talk.draft and app.talk.draft[3] is None and 2 not in loop.hotkeys
        assert app.windows["echo"].cancel_hint.winfo_viewable()
        # An unregistered Escape must leave the draft alone.
        assert loop.post(loop.hwnd, WM_HOTKEY, 2, 0)
        loop.after(70, click_cancel)

    def click_cancel():
        assert app.talk.draft and 2 not in loop.hotkeys
        review_button("Cancel").invoke()
        loop.after(70, pinned_settled if rounds == 5 else settled)

    def pinned_settled():
        assert app.tray.pinned and app.tray.popup.winfo_viewable()
        assert not (app.tray.passive or loop.activation_guard or app.talk.draft or 2 in loop.hotkeys)
        assert foreground() == original_foreground and get_focus() == editor
        print("FOCUS_PRESERVED")
        app.quit()

    def start_pinned():
        app.tray.pinned = True
        app.tray._open()

        def ready():
            active(editor)
            focus(editor)
            tkinter.Misc.focus_set = tkinter.Misc.focus_force = reject_focus
            begin()

        loop.after(70, ready)

    def children(parent):
        for widget in parent.winfo_children():
            yield widget
            yield from children(widget)

    def review_button(label):
        return next(widget for widget in children(app.windows["echo"])
                    if widget.winfo_class() == "TButton" and widget.cget("text") == label)

    def press_over_send():
        button = review_button("Send")
        hwnd = app.tray.panel_handle()
        point = w.POINT(button.winfo_rootx() + 10, button.winfo_rooty() + 10)
        assert app.tray.shell.place(editor, None, point.x - 20, point.y - 20, 100, 85, 0x0014)
        assert app.tray.shell.ancestor(at_point(point), 2) == hwnd  # The panel wins hit testing above the editor.
        assert send(button.winfo_id(), 0x0021, hwnd, (0x0200 << 16) | 1) == 3  # Hover cannot activate.
        assert app.talk.draft[3] is not None
        assert send(button.winfo_id(), 0x0021, hwnd, (0x0201 << 16) | 1) == 4  # The down event is eaten.
        assert_passive()
        assert app.talk.draft and app.talk.draft[3] is None and 2 not in loop.hotkeys and not deliveries
        tkinter.Misc.focus_set, tkinter.Misc.focus_force = saved_focus_set, saved_focus_force
        loop.after(70, verify_click_entry)

    def verify_click_entry():
        assert not app.tray.passive and app.talk.draft and not deliveries
        button = review_button("Send")
        # Windows still delivers a button-up. It must not invoke Send.
        button.event_generate("<ButtonRelease-1>", x=10, y=10)
        assert app.talk.draft and not deliveries
        review_button("Cancel").invoke()
        loop.after(70, settled)

    def settled():
        nonlocal rounds
        assert not (app.talk.draft or app.tray.popup or app.tray.passive or 2 in loop.hotkeys)
        if rounds < 4:
            assert foreground() == original_foreground and get_focus() == editor
        rounds = next(remaining, None)
        if rounds is None:
            print("FOCUS_PRESERVED")
            app.quit()
        elif rounds == 5:
            loop.after_idle(start_pinned)
        else:
            loop.after_idle(begin)

    try:
        loop.after_idle(begin)
        loop.run()
    finally:
        app.quit()
        destroy(editor)


def run_on_private_desktop(profile, exercise=native_shortcut_fixture):
    import os

    from desktop.windows.tray import _bind

    user = c.WinDLL("user32", use_last_error=True)
    kernel = c.WinDLL("kernel32")
    create = _bind(user, "CreateDesktopW", w.HANDLE, w.LPCWSTR, w.LPCWSTR, c.c_void_p,
                   w.DWORD, w.DWORD, c.c_void_p)
    get = _bind(user, "GetThreadDesktop", w.HANDLE, w.DWORD)
    set_desktop = _bind(user, "SetThreadDesktop", w.BOOL, w.HANDLE)
    close = _bind(user, "CloseDesktop", w.BOOL, w.HANDLE)
    current = _bind(kernel, "GetCurrentThreadId", w.DWORD)
    original = get(current())
    desktop = create(f"Hearwire-fixture-{os.getpid()}", None, None, 0, 0x01FF, None)
    if not desktop:
        raise c.WinError(c.get_last_error())
    try:
        # Keep the fixture out of the interactive desktop without switching the user's view.
        if not set_desktop(desktop):
            raise c.WinError(c.get_last_error())
        exercise(profile)
    finally:
        set_desktop(original)
        close(desktop)


if __name__ == "__main__":
    scenarios = tuple(map(int, sys.argv[2].split(","))) if len(sys.argv) > 2 else range(6)
    run_on_private_desktop(sys.argv[1], lambda profile: native_shortcut_fixture(profile, scenarios))
