"""One press, one action: tray controls on the frosted glass, on fixture windows only.

Over the glass the panel's pixels are colour-keyed, so Windows hands a click on
them to the backdrop's input catcher, which forwards it to the Tk child beneath.
These tests send the same window messages straight to the fixture's own catcher
with SendMessage. The fixture panel sits far off screen, where nobody sees it, but
Windows still hit-tests it by its rectangle and colour key, as on screen: a glyph's
ink belongs to Tk, a glass pixel to the catcher. The left-button state is set only
for this thread's input queue, the real pointer never moves, the panel is never
activated and Talk's microphone factory fails the test if anything calls it.
"""
import ctypes as c
import os
import time
from ctypes import wintypes as w
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from desktop.windows.app import App
from desktop.windows.playback_meter import PlaybackFrame
from test_windows_tray import make_tray
from desktop.windows.voice_settings import voice_entries
from test_windows_voice_remote import voice_hub  # noqa: F401  (fixture)

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows input routing")

WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_LBUTTONUP = 0x0200, 0x0201, 0x0202
OFFSCREEN = 20000
CONTROLS = ("TButton", "TCheckbutton", "TRadiobutton")


def _user():
    user = c.WinDLL("user32")
    for name, result, *args in (
            ("SendMessageW", c.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM),
            ("GetCapture", w.HWND), ("ReleaseCapture", w.BOOL),
            ("ScreenToClient", w.BOOL, w.HWND, c.POINTER(w.POINT)),
            ("GetKeyboardState", w.BOOL, c.c_char_p), ("SetKeyboardState", w.BOOL, c.c_char_p),
            ("GetForegroundWindow", w.HWND), ("GetWindowThreadProcessId", w.DWORD, w.HWND, c.POINTER(w.DWORD))):
        fn = user[name]
        fn.argtypes, fn.restype = args, result
    return user


USER = _user() if os.name == "nt" else None


def foreground_is_ours():
    """True when this test process owns the foreground window; the owner may switch apps meanwhile."""
    owner = w.DWORD()
    USER.GetWindowThreadProcessId(USER.GetForegroundWindow(), c.byref(owner))
    return owner.value == os.getpid()


def descendants(widget):
    pending = list(widget.winfo_children())
    while pending:
        child = pending.pop()
        pending.extend(child.winfo_children())
        yield child


def pump(app, ms=0):
    """Run the fixture's Tk loop and its idle queue, for at least `ms` milliseconds."""
    root, queue = app.tray.popup, app.root.idle_queue
    end = time.monotonic() + ms / 1000
    while True:
        root.update()
        while queue:
            callback, args = queue.pop(0)
            callback(*args)
        root.update()
        if time.monotonic() >= end and not queue:
            return
        time.sleep(.005)


def _send(hwnd, message, wparam, x, y):
    point = w.POINT(x, y)
    USER.ScreenToClient(hwnd, c.byref(point))
    USER.SendMessageW(hwnd, message, wparam, ((point.y & 0xFFFF) << 16) | (point.x & 0xFFFF))


def _left_button(down):
    keys = c.create_string_buffer(256)
    USER.GetKeyboardState(keys)
    keys[1] = b"\x80" if down else b"\x00"  # VK_LBUTTON in this thread's key state only.
    USER.SetKeyboardState(keys)


def glass_click(app, widget, *, at=None, release_at=None, between=None):
    """Press and release over `widget` through the glass catcher; `at` is (x, y) inside it."""
    catcher = app.root.theme.backdrop.catcher
    assert catcher, "the glass catcher is not live"
    dx, dy = at or (widget.winfo_width() // 2, widget.winfo_height() // 2)
    x, y = widget.winfo_rootx() + dx, widget.winfo_rooty() + dy
    rx, ry = release_at or (x, y)
    saved = c.create_string_buffer(256)
    USER.GetKeyboardState(saved)
    try:
        _send(catcher, WM_MOUSEMOVE, 0, x, y)
        pump(app)
        _left_button(True)
        _send(catcher, WM_LBUTTONDOWN, 1, x, y)
        pump(app)
        if between is not None:
            between()
            pump(app)
        _left_button(False)
        # Windows delivers the release to whichever window holds the capture after the press.
        _send(USER.GetCapture() or catcher, WM_LBUTTONUP, 0, rx, ry)
        pump(app, 60)
    finally:
        USER.SetKeyboardState(saved)
        if USER.GetCapture():
            USER.ReleaseCapture()


def visible_controls(parent):
    return [widget for widget in descendants(parent)
            if widget.winfo_class() in CONTROLS and widget.winfo_viewable() and not widget.instate(["disabled"])]


def name(widget):
    label = getattr(widget, "accessible_name", None)
    if not label and "text" in widget.keys():
        label = str(widget.cget("text"))
    return label or str(widget)


def find(parent, label, cls=None):
    return next(widget for widget in descendants(parent) if name(widget) == label
                and (cls is None or widget.winfo_class() == cls) and widget.winfo_exists())


def press_key(widget, sequence):
    """Run the widget's own binding for `sequence` once, as Tk would for that key."""
    import re

    script = widget.bind(sequence)
    assert script, f"{sequence} is not bound"
    widget.tk.eval(re.sub(r"%[#A-Za-z]", lambda match: str(widget) if match.group() == "%W" else "0", script))


def show(dialog, widget):
    """Scroll the Settings page so `widget` is in view, as the wheel would."""
    view = dialog.scroller
    view.update_idletasks()
    top = widget.winfo_rooty() - dialog.body.winfo_rooty()
    view.yview_moveto(max(0, top - 4) / max(1, dialog.body.winfo_height()))
    view.update()


@pytest.fixture
def glass_app(tk_root, monkeypatch, tmp_path, voice_hub):
    """The tray on the owner's appearance (Light, backdrop opacity 0) with the real Tk loop and a fixture hub."""
    import tkinter as tk

    from desktop.windows.backdrop import glass_palette, transparency_enabled
    from desktop.windows.theme import LIGHT, Theme

    if not transparency_enabled():
        pytest.skip("Windows transparency effects are off here")
    foreground = USER.GetForegroundWindow()
    _, root, shell = make_tray(monkeypatch)
    # A panel of its own, destroyed afterwards, so the session root keeps no glass or geometry.
    panel = tk.Toplevel(tk_root)
    panel.withdraw()
    root.tk_root.return_value = panel
    root.hotkeys = {}
    theme = root.theme = Theme(tk_root, read=lambda: ("light", glass_palette("light", LIGHT, lambda: True)), opacity=0)
    queue = root.idle_queue = []
    root.after_idle = lambda callback, *args: queue.append((callback, args))
    root.call_soon = root.after_idle
    root.after, root.after_cancel = tk_root.after, tk_root.after_cancel
    voice_hub.state.update(desktop_voice_settings=True, language="en", installed_languages=["en"])
    app = App(root, tmp_path / "tray.json", {}, voice_hub.backend, "pc", "", smoke=True)

    def submit(_pool, work, loaded, failed):
        try:
            value = work()
        except Exception as exc:
            failed(exc)
        else:
            loaded(value)

    app.submit = submit
    app.preview_voice = Mock(name="preview_voice")  # No audio: the test counts the request.
    microphones = []
    app.talk.mic = lambda: microphones.append(1) or pytest.fail("the fixture must never open a microphone")
    tray = app.tray
    tray.ensure_panel()
    tray.popup, tray.presenting = panel, True
    tray.panel_limits = lambda: (theme.px(450), theme.px(700))
    shell.resize.side_effect = lambda window, w_, h, *a, **kw: window.geometry(f"{w_}x{h}")
    app.wake_available = lambda: False
    app.reachable = True
    errors = []
    monkeypatch.setattr(tk_root, "report_callback_exception", lambda kind, error, trace: errors.append(error))
    app.state = dict(voice_hub.state)
    tray.last_spoken_frame = PlaybackFrame((0.,) * 4, "Glass fixture", "codex", "Bella")
    activations = []
    try:
        tray.paint_top()
        tray.fit_panel()
        panel.overrideredirect(True)
        panel.geometry(f"+{OFFSCREEN}+{OFFSCREEN}")
        panel.deiconify()
        panel.update()
        tray.presenting = False
        theme.frame(panel)
        panel.update()
        assert theme.backdrop.catcher, "the light glass backdrop did not attach"
        # The catcher would raise the panel on a press; the fixture never takes the foreground.
        monkeypatch.setattr(theme.backdrop.api, "set_foreground", lambda hwnd: activations.append(hwnd) or True)
        pump(app)
        app.activations = activations
        yield app
        assert USER.GetForegroundWindow() == foreground or not foreground_is_ours(), (
            "a fixture window took the foreground")
        assert not microphones
    finally:
        tray.pin_layer.close()
        tray.popup = None
        app.quit()
        tray.pages.container.destroy()
        theme.close()
        if panel.winfo_exists():
            panel.destroy()
        assert not errors


@pytest.mark.parametrize("compact", [False, True], ids=["full", "compact"])
@pytest.mark.parametrize("point", ["centre", "edge"])
def test_every_home_control_acts_once_on_the_first_glass_click(glass_app, point, compact):
    app = glass_app
    home = app.tray.pages.home
    if compact:
        app.tray.set_compact(True)
        app.tray.paint_top()
        pump(app, 20)
    # Hover over Home first so the window tools are showing, as for a real pointer.
    USER.SendMessageW(app.root.theme.backdrop.catcher, WM_MOUSEMOVE, 0, (20 << 16) | 20)
    pump(app)
    controls = [widget for widget in visible_controls(home)
                # The pin takes its click through the pin layer's own hotspot (test_windows_pin_layer), and
                # Talk is a press-and-hold gesture with its own handlers and consent flow (test_windows_talk).
                if widget is not app.tray.talk_button
                and (widget.winfo_class() != "TCheckbutton" or "pin" not in name(widget).lower())]
    keys = [(widget.winfo_class(), name(widget)) for widget in controls]
    assert len(keys) >= 3, keys
    results = {}
    for cls, label in keys:
        # Home may rebuild after a click; find each control afresh, as the pointer would.
        USER.SendMessageW(app.root.theme.backdrop.catcher, WM_MOUSEMOVE, 0, (20 << 16) | 20)
        pump(app)
        widget = find(home, label, cls)
        calls = []
        widget.configure(command=lambda calls=calls: calls.append(1))
        glass_click(app, widget, at=None if point == "centre" else (2, widget.winfo_height() // 2))
        results[label] = len(calls)
    assert results == {label: 1 for label in results}


def test_settings_opens_and_its_controls_act_once_on_the_first_glass_click(glass_app, voice_hub):
    app = glass_app
    tray = app.tray
    USER.SendMessageW(app.root.theme.backdrop.catcher, WM_MOUSEMOVE, 0, (20 << 16) | 20)
    pump(app)
    glass_click(app, find(tray.pages.home, "Settings", "TButton"))
    pump(app, 20)
    page = app.windows.get("settings")
    assert page is not None and tray.pages.current is page, "Settings did not open on the first click"
    voice, dialog = page.voice, page.dialog
    assert voice.ready

    # Group disclosure: one click expands, one click collapses, nothing more.
    toggle = find(voice.frame, "Expand Default voice")
    show(dialog, toggle)
    glass_click(app, toggle)
    assert "Default voice" not in voice.folded
    toggle = find(voice.frame, "Collapse Default voice")
    show(dialog, toggle)
    glass_click(app, toggle)
    assert "Default voice" in voice.folded
    toggle = find(voice.frame, "Expand Default voice")
    show(dialog, toggle)
    glass_click(app, toggle)
    assert "Default voice" not in voice.folded

    # A voice row's label stages that voice once.
    row = find(voice.frame, "Use Heart", "TRadiobutton")
    show(dialog, row)
    glass_click(app, row)
    assert voice.changes == {("voice", None): "heart"}

    # Play asks for one preview.
    play = find(voice.frame, "Preview Bella", "TButton")
    show(dialog, play)
    glass_click(app, play)
    assert app.preview_voice.call_count == 1

    # A checkbox in the page body toggles once.
    notify = find(dialog.body, "Notify when a message is delivered", "TCheckbutton")
    show(dialog, notify)
    before = notify.instate(["selected"])
    glass_click(app, notify)
    assert notify.instate(["selected"]) is not before

    # Design starts collapsed. The Hue slider previews without restyling the page.
    header = next(widget for widget in descendants(page) if hasattr(widget, "accessible_expanded"))
    show(dialog, header)
    glass_click(app, header)
    assert header.accessible_expanded
    hue = find(page, "Hue", "Canvas")
    show(dialog, hue)
    with patch.object(app.root, "refresh_theme") as refresh:
        before = hue.accessible_value
        glass_click(app, hue)
        assert hue.accessible_value != before
        refresh.assert_not_called()
    gray = find(page, "Greyscale face", "TCheckbutton")
    show(dialog, gray)
    glass_click(app, gray)
    assert gray.instate(["selected"])

    # Appearance opens its list on the first press.
    appearance = find(dialog.body, "Appearance", "TCombobox")
    show(dialog, appearance)
    field_top = appearance.winfo_rooty() - dialog.body.winfo_rooty()
    dialog.scroller.yview_moveto((field_top + 5) / dialog.body.winfo_height())
    pump(app)
    assert appearance.winfo_rooty() < dialog.scroller.winfo_rooty()
    glass_click(app, appearance, at=(4, appearance.winfo_height() - 3))
    assert tray.choice_overlay is not None and tray.choice_overlay[1] is appearance
    tray.close_dropdown()

    # A release that leaves the control cancels it, as on a native button.
    row = find(voice.frame, "Use Clara", "TRadiobutton")
    show(dialog, row)
    glass_click(app, row, release_at=(row.winfo_rootx() - 40, row.winfo_rooty() - 40))
    assert voice.changes == {("voice", None): "heart"}

    # Save writes the staged voice to the fixture hub once and closes Settings.
    save = voice.save_button
    glass_click(app, save)
    voice_writes = [body for _method, path, body in voice_hub.writes if path == "/v1/voices"]
    assert len(voice_writes) == 1 and voice_writes[0]["voice"] == "heart"
    assert "settings" not in app.windows


def test_cancel_and_disabled_controls_on_glass(glass_app):
    app = glass_app
    tray = app.tray
    app.open_settings()
    pump(app, 20)
    page = app.windows["settings"]
    voice, dialog = page.voice, page.dialog
    save = voice.save_button
    app.root.theme.control_state(save, "disabled")
    calls = []
    save.configure(command=lambda: calls.append(1))
    glass_click(app, save)
    assert calls == [], "a disabled control acted"
    cancel = find(dialog.commands, "Cancel", "TButton")
    glass_click(app, cancel)
    assert "settings" not in app.windows and tray.pages.current is tray.pages.home


@pytest.mark.parametrize("action", ["Send", "Cancel"])
def test_voice_review_glass_click_sends_once_or_discards(glass_app, action):
    from test_windows_talk import FakeDesk

    app = glass_app
    desk = FakeDesk()
    app.talk.close()
    app.talk = desk.talk
    app.talk.echo = app.echo
    desk.result["auto_send_voice"] = False
    app.talk.draft = (desk.result, None, 30, None)
    app.echo(desk.result)
    pump(app)
    control = app.windows["echo"].delivery_actions[action]
    glass_click(app, control, at=(3, control.winfo_height() // 2))
    sends = [entry for entry in desk.log if entry[0] == "tell"]
    if action == "Send":
        assert len(sends) == 1 and sends[0][1] == desk.target and sends[0][2] == desk.result["message"]
    else:
        assert sends == [] and app.talk.draft is None


def test_scrolling_voice_review_cannot_choose_or_redirect_the_recipient(glass_app):
    from test_windows_talk import FakeDesk

    app = glass_app
    desk = FakeDesk()
    other = dict(desk.target, thread="other", name="Notes", label="Notes")
    desk.result.update(candidates=[desk.target, other], auto_send_voice=False)
    app.talk.close()
    app.talk = desk.talk
    app.talk.echo = app.echo
    app.talk.draft = (desk.result, None, 30, None)
    app.echo(desk.result)
    pump(app)
    page = app.windows["echo"]
    field = page.delivery_recipient
    send = page.delivery_actions["Send"]
    for delta in (-120, 120):
        field.event_generate("<MouseWheel>", delta=delta)
        pump(app)
        assert field.current() == -1 and send.instate(["disabled"])

    field.current(1)
    field.event_generate("<<ComboboxSelected>>")
    pump(app)
    for delta in (120, -120):
        field.event_generate("<MouseWheel>", delta=delta)
        pump(app)
        assert field.current() == 1
    assert not any(row[0] == "tell" for row in desk.log)
    glass_click(app, send)
    assert [row[1] for row in desk.log if row[0] == "tell"] == [other]


def test_voice_row_blank_area_and_keyboard_choose_once(glass_app):
    app = glass_app
    app.open_settings()
    pump(app, 20)
    page = app.windows["settings"]
    voice, dialog = page.voice, page.dialog
    voice.folded.discard("Default voice")
    voice.paint()
    pump(app)
    calls = []
    original = voice.select_default
    voice.select_default = lambda *args: (calls.append(args[0].id), original(*args))
    voice.paint()
    pump(app)
    label = find(voice.frame, "Use Clara", "TRadiobutton")
    row = label.master.master
    show(dialog, row)
    row.event_generate("<ButtonRelease-1>", x=2, y=row.winfo_height() - 2)
    pump(app)
    assert calls == []
    glass_click(app, row, at=(2, row.winfo_height() - 2),
                release_at=(row.winfo_rootx() - 4, row.winfo_rooty() - 4))
    assert calls == []
    # The row's padding below the label, at the far left: no Tk control covers it.
    glass_click(app, row, at=(2, row.winfo_height() - 2))
    assert calls == ["clara"] and voice.changes == {("voice", None): "clara"}

    # Space on the focused radio is Tk's own activation; Return is the tray's. Each acts once.
    # Tk routes key events by OS focus, which this fixture never takes, so run exactly what each key binds.
    for cls in ("TRadiobutton", "TButton"):
        assert voice.frame.bind_class(cls, "<Key-space>").strip() == "ttk::button::activate %W"
        assert not voice.frame.bind_class(cls, "<Return>") and not voice.frame.bind_class(cls, "<Key-Return>")
    heart = find(voice.frame, "Use Heart", "TRadiobutton")
    assert not heart.bind("<Key-space>")
    heart.tk.call("ttk::button::activate", heart)
    pump(app)
    bella = find(voice.frame, "Use Bella", "TRadiobutton")
    press_key(bella, "<Return>")
    pump(app)
    assert calls == ["clara", "heart", "bella"]
    toggle = find(voice.frame, "Collapse Default voice")
    press_key(toggle, "<Return>")
    pump(app)
    assert "Default voice" in voice.folded


@pytest.mark.parametrize("target", ["Use Heart", "voice row padding", "Preview Bella", "Collapse Default voice"])
def test_a_hub_refresh_during_the_press_keeps_the_pressed_control(glass_app, voice_hub, target):
    app = glass_app
    app.open_settings()
    pump(app, 20)
    page = app.windows["settings"]
    voice, dialog = page.voice, page.dialog
    voice.folded.discard("Default voice")
    voice.paint()
    pump(app)
    control = find(voice.frame, "Use Heart" if target == "voice row padding" else target)
    at = None
    if target == "voice row padding":
        control = control.master.master
        at = (2, control.winfo_height() - 2)
    show(dialog, control)

    def refresh():
        # The hub renames a voice while the button is held: the catalogue repaints the page.
        next(row for row in voice_hub.catalogue["voices"] if row["id"] == "clara")["name"] = "Clara Two"
        app.publish_voice_catalogue(voice_hub.backend.voice_catalog())

    glass_click(app, control, at=at, between=refresh)
    assert voice_entries(voice.pref)["clara"].name == "Clara Two"
    if "Default voice" not in voice.folded:
        # The repaint the press held back has run since the release.
        assert any("Clara Two" in str(widget.cget("text")) for widget in descendants(voice.frame)
                   if widget.winfo_class() in ("TRadiobutton", "TLabel")), "the refresh never painted"
    if target in ("Use Heart", "voice row padding"):
        assert voice.changes == {("voice", None): "heart"}
    elif target == "Preview Bella":
        assert app.preview_voice.call_count == 1
    else:
        assert "Default voice" in voice.folded


def test_a_click_on_a_partly_scrolled_row_does_not_scroll_it_away_before_release(glass_app):
    app = glass_app
    app.open_settings()
    pump(app, 20)
    page = app.windows["settings"]
    voice, dialog = page.voice, page.dialog
    voice.folded.discard("Default voice")
    voice.paint()
    pump(app)
    row = find(voice.frame, "Use Clara", "TRadiobutton")
    view = dialog.scroller
    # Leave only the row's lower half in view, at the top of the viewport.
    top = row.winfo_rooty() - dialog.body.winfo_rooty() + row.winfo_height() // 2
    view.yview_moveto(top / max(1, dialog.body.winfo_height()))
    view.update()
    before = view.yview()
    row.focus_displayof = lambda: row  # The fixture never takes real keyboard focus.

    def focus_arrives():
        dialog.reveal(SimpleNamespace(widget=row))

    visible_y = view.winfo_rooty() + 2
    scrolled_during_press = []

    def press_then_focus():
        focus_arrives()
        scrolled_during_press.append(view.yview() != before)

    glass_click(app, row, at=(row.winfo_width() // 2, visible_y - row.winfo_rooty()), between=press_then_focus)
    assert scrolled_during_press == [False], "the row moved out from under the pointer mid-press"
    assert voice.changes == {("voice", None): "clara"}
