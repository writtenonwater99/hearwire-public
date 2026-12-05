"""Pinned click-through and the one-click pin, on fixture windows only.

Native state is read from the fixture's own HWNDs, and input is sent straight to
the fixture's pin hotspot with SendMessage, so no real pointer moves and nothing
reaches another application.
"""
import ctypes as c
import os
from ctypes import wintypes as w
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from desktop.windows.app import App
from desktop.windows.playback_meter import PlaybackFrame
from test_windows_compact_view import settle, visible_buttons
from test_windows_tray import make_tray

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows input routing")

LAYERED, TRANSPARENT, NOACTIVATE, TOPMOST = 0x00080000, 0x00000020, 0x08000000, 0x00000008


def _user():
    user = c.WinDLL("user32")
    for name, result, *args in (
            ("GetWindowLongW", w.LONG, w.HWND, c.c_int), ("GetWindowRect", w.BOOL, w.HWND, c.POINTER(w.RECT)),
            ("GetWindow", w.HWND, w.HWND, w.UINT), ("IsWindow", w.BOOL, w.HWND),
            ("IsWindowVisible", w.BOOL, w.HWND), ("GetForegroundWindow", w.HWND),
            ("SendMessageW", c.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM),
            ("GetAncestor", w.HWND, w.HWND, w.UINT)):
        fn = user[name]
        fn.argtypes, fn.restype = args, result
    return user


def rect(user, hwnd):
    box = w.RECT()
    assert user.GetWindowRect(hwnd, c.byref(box))
    return box.left, box.top, box.right, box.bottom


def contrast_palette():
    from desktop.windows.theme import LIGHT

    ink, ground, mark = "#FFFFFF", "#000000", "#FFFF00"
    palette = {key: (ink if key.endswith(("_line", "ink", "fg")) or key in ("fg", "muted", "border") else ground)
               for key in LIGHT}
    palette.update(bg=ground, card=ground, accent=mark, focus=mark, pressed=mark, talk_fill=mark,
                   on_accent=ground, talk_ink=ground, dim="#C0C0C0", disabled_ink="#C0C0C0")
    return palette


@pytest.fixture
def pinned_app(tk_root, monkeypatch, tmp_path, request):
    """The compact_app fixture with a chosen surface: flat, glass or high contrast, and the real Tk loop."""
    from desktop.windows.backdrop import glass_palette, transparency_enabled
    from desktop.windows.theme import DARK, LIGHT, Theme

    surface, dpi = request.param
    if surface == "glass" and not transparency_enabled():
        pytest.skip("Windows transparency effects are off here")
    reads = {"flat": lambda: ("light", LIGHT),
             "glass": lambda: ("dark", glass_palette("dark", DARK, lambda: True)),
             "contrast": lambda: ("contrast", contrast_palette())}
    _, root, shell = make_tray(monkeypatch)
    root.tk_root.return_value = tk_root
    root.hotkeys = {}
    theme = root.theme = Theme(tk_root, read=reads[surface])
    theme.set_dpi(dpi)
    # The pin layer's poll, hover mirror and click all run on the fixture's real Tk loop.
    # Like MessageLoop.after_idle, the queue never enters Tcl: the hotspot's window procedure can run
    # inside Tk's own message dispatch, where a nested Tcl call is fatal.
    queue = root.idle_queue = []
    root.after_idle = lambda callback, *args: queue.append((callback, args))
    root.after, root.after_cancel = tk_root.after, tk_root.after_cancel
    app = App(root, tmp_path / "tray.json", {"tray_pinned": True}, Mock(push_enabled=True), "pc", "", smoke=True)
    tray = app.tray
    tray.ensure_panel()
    tray.popup, tray.presenting = tk_root, True
    tray.panel_limits = lambda: (theme.px(450), theme.px(700))
    shell.resize.side_effect = lambda window, w_, h, *a, **kw: window.geometry(f"{w_}x{h}")
    app.wake_available = lambda: False
    app.reachable = True
    app.remember_pin = Mock()
    errors = []
    monkeypatch.setattr(tk_root, "report_callback_exception", lambda kind, error, trace: errors.append(error))
    app.state = {"speaker": "pc", "devices": [{"id": "pc", "name": "Windows laptop", "online": True}]}
    tray.last_spoken_frame = PlaybackFrame((0.,) * 4, "Pinned fixture", "codex", "Bella")
    was_override = tk_root.overrideredirect()
    try:
        tray.paint_top()
        tray.fit_panel()
        tk_root.overrideredirect(True)
        tk_root.geometry("+140+140")
        tk_root.attributes("-topmost", True)
        tk_root.deiconify()
        tk_root.update()
        tray.presenting = False
        theme.frame(tk_root)
        tk_root.update()
        yield app
    finally:
        tray.pin_layer.close()
        tray.popup = None
        app.talk.capture = None
        app.quit()
        tray.pages.container.destroy()
        theme.close()
        tk_root.attributes("-topmost", False)
        tk_root.overrideredirect(bool(was_override))
        assert not errors


def pump(tray, rounds=3):
    queue = tray.root.idle_queue
    for _ in range(rounds):
        tray.popup.update()
        while queue:
            callback, args = queue.pop(0)
            callback(*args)
        tray.popup.update()


def hover(tray, inside):
    """Stand in for the cursor poll: the fixture never moves the real pointer."""
    tray.pin_layer.pointer_inside = lambda _hwnd: inside
    tray.pin_layer.inside = None  # Announce it again to a rebuilt bar.
    tray.pin_layer.refresh()
    pump(tray)


def click_hotspot(user, layer):
    hotspot = layer.hotspot
    assert hotspot and user.IsWindowVisible(hotspot)
    # The first click is delivered, not eaten for activation: MA_NOACTIVATE, never MA_NOACTIVATEANDEAT.
    assert user.SendMessageW(hotspot, 0x0021, layer.owner, (0x0201 << 16) | 1) == 3
    user.SendMessageW(hotspot, 0x0200, 0, (3 << 16) | 3)
    user.SendMessageW(hotspot, 0x0201, 1, (3 << 16) | 3)
    user.SendMessageW(hotspot, 0x0202, 0, (3 << 16) | 3)


SURFACES = [("flat", 96), ("glass", 144), ("contrast", 120)]


@pytest.mark.parametrize("pinned_app", SURFACES, indirect=True)
@pytest.mark.parametrize("compact", [False, True], ids=["expanded", "compact"])
def test_pinned_home_passes_clicks_through_and_the_pin_toggles_in_one_click(pinned_app, compact):
    app, tray = pinned_app, pinned_app.tray
    user = _user()
    tray.set_compact(compact)
    settle(tray)
    layer = tray.pin_layer
    hover(tray, False)
    hwnd = layer.panel_hwnd()
    assert tray.pinned and layer.through == hwnd
    assert user.GetWindowLongW(hwnd, -20) & (LAYERED | TRANSPARENT) == LAYERED | TRANSPARENT
    backdrop = tray.root.theme.backdrop
    assert backdrop.passthrough
    if backdrop.catcher is not None:
        assert not user.IsWindowVisible(backdrop.catcher)  # Nothing catches the glass while pinned.
    # Resting and hovered, a pinned panel shows Unpin panel on the far right plus Mute and Skip,
    # each with its own hotspot, while passing clicks through everywhere else.
    bar = tray.pages.home.window_tools
    assert bar.winfo_ismapped()
    assert layer.face_hotspot is None
    for is_inside in (False, True):
        hover(tray, is_inside)
        buttons = visible_buttons(tray.pages.home)
        assert {"Unpin panel", "Mute", "Skip"} <= buttons.keys()
        assert {"Close", "Compact view", "Expand view", "Settings", "Health", "Threads", "Needs attention"}.isdisjoint(buttons)
        for spot, control in zip(layer.actions, tray.pages.home.pinned_actions):
            assert spot.hwnd and spot.covering is control
            assert rect(user, spot.hwnd) == rect(user, control.winfo_id())
            assert user.GetWindowLongW(spot.hwnd, -20) & NOACTIVATE
        pin = bar.pin
        assert pin.winfo_viewable() and rect(user, layer.hotspot) == rect(user, pin.winfo_id())
        assert user.GetWindow(layer.hotspot, 4) == hwnd  # GW_OWNER: it stays above the panel and dies with it.
        hot = user.GetWindowLongW(layer.hotspot, -20)
        assert hot & NOACTIVATE and hot & LAYERED and not hot & TRANSPARENT
        assert bool(hot & TOPMOST) == bool(user.GetWindowLongW(hwnd, -20) & TOPMOST)
    grip = getattr(tray.pages.home, "compact_grip", None)
    if grip is not None:
        assert str(grip.cget("cursor")) == ""  # A pinned strip does not move.

    foreground = user.GetForegroundWindow()
    click_hotspot(user, layer)
    pump(tray)
    assert not tray.pinned  # One click unpins.
    app.remember_pin.assert_called_once()
    assert app.remember_pin.call_args.args[0] is False
    assert user.GetForegroundWindow() == foreground  # The pin never takes focus.
    settle(tray)
    hover(tray, True)
    assert layer.through is None and not user.GetWindowLongW(hwnd, -20) & TRANSPARENT
    assert not backdrop.passthrough
    if backdrop.catcher is not None:
        assert user.IsWindowVisible(backdrop.catcher)
    buttons = visible_buttons(tray.pages.home)
    assert {"Pin panel", "Close"} <= buttons.keys()
    assert ("Expand view" if compact else "Compact view") in buttons
    if grip is not None:
        assert str(tray.pages.home.compact_grip.cget("cursor")) == "fleur"

    # The unpinned pin also takes one click, through its own hotspot, without activating the panel.
    assert rect(user, layer.hotspot) == rect(user, tray.pages.home.window_tools.pin.winfo_id())
    click_hotspot(user, layer)
    pump(tray)
    settle(tray)
    hover(tray, True)
    assert tray.pinned and layer.through == hwnd
    assert user.GetForegroundWindow() == foreground


@pytest.mark.parametrize("pinned_app", [("flat", 96)], indirect=True)
def test_pages_sheets_capture_and_notices_take_input_back_from_a_pinned_panel(pinned_app):
    from tkinter import ttk

    app, tray = pinned_app, pinned_app.tray
    layer = tray.pin_layer
    settle(tray)
    hover(tray, False)
    assert layer.passing
    for key in ("settings", "echo"):
        page = tray.new_page(key, key.title(), Mock())
        ttk.Button(page, text="Fixture").pack()
        assert not layer.passing  # Taken back at once, not at the next poll.
        tray.pages.drop(page)
        settle(tray)
        hover(tray, False)
        assert layer.passing
    app.talk.capture = object()
    hover(tray, False)
    assert not layer.passing  # Voice capture keeps Stop and Send clickable.
    app.talk.capture = None
    hover(tray, False)
    assert layer.passing
    tray.passive = True
    hover(tray, False)
    assert not layer.passing
    tray.passive = False
    app.notice("Fixture notice", show=True)
    pump(tray)
    hover(tray, False)
    assert not layer.passing


@pytest.mark.parametrize("pinned_app", [("flat", 96)], indirect=True)
def test_a_pinned_panel_shows_its_pin_when_it_appears_and_hiding_keeps_the_pin(pinned_app):
    app, tray = pinned_app, pinned_app.tray
    user = _user()
    layer = tray.pin_layer
    settle(tray)
    layer.suspend()
    base = user.GetWindowLongW(layer.panel_hwnd(), -20)
    hover(tray, False)
    assert layer.passing
    bar = tray.pages.home.window_tools
    assert bar.winfo_ismapped() and bar.pin.cget("text") == "Unpin panel"
    layer.place_hotspot()
    assert layer.hotspot and user.IsWindowVisible(layer.hotspot)

    hwnd = layer.panel_hwnd()
    tray._dismiss()
    # Hiding is not unpinning: the preference stays, every native change goes.
    assert tray.pinned and tray.popup is None and layer.hotspot is None and not layer.passing
    # The panel's own styles come back exactly; a flat panel is unlayered again.
    assert user.GetWindowLongW(hwnd, -20) & (LAYERED | TRANSPARENT) == base & (LAYERED | TRANSPARENT)
    app.remember_pin.assert_not_called()


@pytest.mark.parametrize("pinned_app", [("flat", 96)], indirect=True)
def test_tray_menu_and_keyboard_reach_a_pinned_panel(pinned_app):
    app, tray = pinned_app, pinned_app.tray
    settle(tray)
    items = {item[0]: item for item in app.quick_menu()}
    assert items["Pin panel"][1:] == (tray.toggle_pin, True)
    assert items["Hide Hearwire"][1] == tray.close_panel
    # Keyboard focus reveals the tools, as hover does, and Tab reaches the pin.
    tray.keyboard_focus = True
    tray.popup.focus_force()
    tray.pages.home.window_tools.handle_input(SimpleNamespace(type=__import__("tkinter").EventType.KeyPress))
    pump(tray)
    pin = tray.pages.home.window_tools.pin
    assert pin.winfo_viewable() and pin.cget("takefocus") != 0


def test_only_the_anchored_flyout_light_dismisses(monkeypatch):
    from test_windows_tray import make_tray as fake

    icon, _, _ = fake(monkeypatch)
    icon.popup = window = Mock()
    icon.pages = Mock(sheet=None, current=Mock(key="home"))
    icon.activated = True
    window.focus_displayof.return_value = None
    icon._dismiss = Mock()
    # By default (Mac Build 31 parity), unpinned panels stay open on blur and soften glass focus instead.
    assert icon.light_dismiss_on_blur is False
    for pinned, moved in ((False, False), (True, False), (False, True)):
        icon.pinned, icon.manually_positioned = pinned, moved
        icon._dismiss.reset_mock()
        icon._check_focus(window)
        assert icon._dismiss.called is False
    # When explicit light_dismiss_on_blur is opted in, only the unpinned unmoved flyout dismisses.
    icon.light_dismiss_on_blur = True
    for pinned, moved, dismissed in ((False, False, True), (True, False, False), (False, True, False)):
        icon.pinned, icon.manually_positioned = pinned, moved
        icon._dismiss.reset_mock()
        icon._check_focus(window)
        assert icon._dismiss.called is dismissed


@pytest.mark.parametrize("pinned_app", [("glass", 96)], indirect=True)
def test_teardown_releases_every_native_window(pinned_app):
    from desktop.windows import pin_layer

    tray = pinned_app.tray
    user = _user()
    settle(tray)
    hover(tray, True)
    layer = tray.pin_layer
    hotspot = layer.hotspot
    assert hotspot and pin_layer._live.get(hotspot) is layer
    layer.close()
    assert not user.IsWindow(hotspot) and hotspot not in pin_layer._live
    assert layer.closed and not layer.passing and not tray.root.theme.backdrop.passthrough
    layer.refresh()  # Inert once closed.
    assert layer.hotspot is None


def test_a_failed_poll_pass_keeps_polling():
    from desktop.windows.pin_layer import PinLayer

    scheduled, reported = [], []
    root = SimpleNamespace(after=lambda delay, callback: scheduled.append(callback) or len(scheduled),
                           report_error=lambda kind, exc: reported.append(kind))
    tray = SimpleNamespace(root=root, popup=object())
    layer = PinLayer(tray, api=object())
    layer.refresh = Mock(side_effect=RuntimeError("one bad pass"))
    layer._tick()
    assert reported == ["pin-layer"] and len(scheduled) == 1 and layer.timer == 1


# Bella's face in a pinned panel -------------------------------------------------------------
# A fake Talk.tap stands in for the microphone: nothing opens a device, a hub or a hotkey,
# and input reaches only the fixture's own hotspot through SendMessage.


def fake_voice(app):
    """Replace only Talk.tap: start a tap capture, or finish it into a review draft."""
    taps = []

    def tap(target=None):
        taps.append("finish" if app.talk.capture else "start")
        if app.talk.capture:
            app.talk.capture, app.talk.draft = None, {"text": "fixture draft"}
            app.recording(False)
        else:
            app.talk.capture = SimpleNamespace(mode="tap", recipient_changed=False, hold=None)

    app.talk.tap = tap
    app.talk.cancel = Mock()  # Checked below: nothing in these gestures may cancel the capture.
    return taps


def window_at(user, x, y):
    """Native hit testing at a screen point. A query only: the pointer never moves."""
    fn = user.WindowFromPoint
    fn.argtypes, fn.restype = (w.POINT,), w.HWND
    return fn(w.POINT(x, y))


def centre(widget):
    return widget.winfo_rootx() + widget.winfo_width() // 2, widget.winfo_rooty() + widget.winfo_height() // 2


def send(user, hotspot, message):
    user.SendMessageW(hotspot, message, 1 if message == 0x0201 else 0, (3 << 16) | 3)


def names(tray):
    from perf.windows_tray_evidence import descendants

    return [getattr(widget, "accessible_name", "") for widget in descendants(tray.pages.home)]


@pytest.mark.parametrize("pinned_app", SURFACES, indirect=True)
@pytest.mark.parametrize("compact", [False, True], ids=["expanded", "compact"])
def test_pinned_phase_through_passes_face_clicks_and_active_capture_recovers_input(pinned_app, compact):
    import time

    app, tray = pinned_app, pinned_app.tray
    user = _user()
    taps = fake_voice(app)
    tray.set_compact(compact)
    settle(tray)
    layer = tray.pin_layer
    hover(tray, False)
    hwnd = layer.panel_hwnd()
    home = tray.pages.home
    face = home.talk_face
    assert layer.through == hwnd and face.winfo_viewable()
    # Pin-only mode (Mac Build 30 parity): no face hotspot exists while pinned;
    # ONLY the Pin button has a click-catching hotspot, and face/title/glass pass 100% through.
    assert layer.face_widget() is None and layer.face_hotspot is None
    pin_hot = layer.hotspot
    assert pin_hot and user.IsWindowVisible(pin_hot)
    assert user.GetWindowLongW(hwnd, -20) & (LAYERED | TRANSPARENT) == LAYERED | TRANSPARENT

    title = next(widget for widget in __import__("perf.windows_tray_evidence", fromlist=["x"]).descendants(home)
                 if widget.winfo_class() == "Label" and widget.winfo_ismapped() and widget is not face
                 and widget.winfo_width() > 40)
    for x, y in (centre(face), centre(title),
                 (home.winfo_rootx() + home.winfo_width() // 2, home.winfo_rooty() + home.winfo_height() - 3)):
        hit = window_at(user, x, y)
        assert hit not in (hwnd, pin_hot) and user.GetAncestor(hit, 2) != hwnd

    # Starting capture (e.g. via Global Talk Key) suspends click-through so Stop/Cancel are clickable.
    app.tap_to_talk(shortcut=False)
    layer.refresh()
    pump(tray)
    assert taps == ["start"] and app.talk.capture is not None
    assert not layer.passing
    assert not user.GetWindowLongW(hwnd, -20) & TRANSPARENT

    # Preparing mic appears only if the microphone is slow; Listening only once it is really open.
    app.capture_started = time.monotonic()
    tray.paint_top()
    pump(tray)
    assert "Preparing mic" not in names(tray) and "Listening" not in names(tray)
    app.capture_started -= 1
    tray.paint_top()
    pump(tray)
    assert "Preparing mic" in names(tray)
    app.recording(True)
    pump(tray)
    assert "Listening" in names(tray) and "Preparing mic" not in names(tray)

    # Hover, focus and repaints never finish, send or discard the capture.
    for inside in (True, False, True):
        hover(tray, inside)
    tray.popup.focus_force()
    tray.rendered = None
    tray.paint_top()
    pump(tray)
    assert taps == ["start"] and app.talk.capture is not None and not app.talk.cancel.called

    # Tapping the Tk face during active capture finishes through the usual review.
    app.talk_started -= 1
    face = tray.pages.home.talk_face
    tray.popup.update()
    face.event_generate("<ButtonPress-1>", x=4, y=4)
    face.event_generate("<ButtonRelease-1>", x=4, y=4)
    pump(tray)
    assert taps == ["start", "finish"] and app.talk.capture is None and app.talk.draft
    assert not app.talk.cancel.called
    app.talk.draft = None
    layer.refresh()
    pump(tray)
    assert layer.passing


@pytest.mark.parametrize("pinned_app", [("flat", 120)], indirect=True)
def test_a_pinned_panel_reports_microphone_failure_without_stealing_focus(pinned_app):
    app, tray = pinned_app, pinned_app.tray
    app.recipient_rows = None
    settle(tray)
    hover(tray, False)
    assert tray.pin_layer.passing
    app.notice("Microphone unavailable. Check Windows microphone access.")
    pump(tray)
    assert "Mic didn't start" in names(tray)


@pytest.mark.parametrize("pinned_app", [("glass", 144)], indirect=True)
def test_teardown_releases_the_pin_hotspot(pinned_app):
    from desktop.windows import pin_layer

    tray = pinned_app.tray
    user = _user()
    settle(tray)
    hover(tray, True)
    layer = tray.pin_layer
    pin = layer.hotspot
    assert pin and layer.face_hotspot is None and pin_layer._live.get(pin) is layer
    layer.close()
    assert not user.IsWindow(pin) and pin not in pin_layer._live


def test_listening_breathes_gently_and_holds_still_without_motion():
    from desktop.windows import portrait_player as player

    assert player.listening_glow({}, 1, True) is None
    glows = {player.listening_glow({"mic": True}, t / 10, True) for t in range(40)}
    assert min(glows) == player.LISTEN_GLOW[0] and max(glows) == player.LISTEN_GLOW[1]
    assert {player.listening_glow({"mic": True}, t, False) for t in (0, .5, 3)} == {player.LISTEN_STILL}
    assert player.LISTEN_STILL > 0  # Distinct from idle eyes.


@pytest.mark.parametrize("pinned_app", [("flat", 96), ("glass", 144)], indirect=True)
@pytest.mark.parametrize("compact", [False, True], ids=["expanded", "compact"])
def test_pinned_mute_and_skip_take_one_click_without_unpinning(pinned_app, compact):
    """Mac Build 37 parity: Mute and Skip stay clickable while the rest of a pinned panel passes through."""
    app, tray = pinned_app, pinned_app.tray
    user = _user()
    tray.set_compact(compact)
    settle(tray)
    hover(tray, False)
    layer = tray.pin_layer
    hwnd = layer.panel_hwnd()
    assert layer.through == hwnd
    foreground = user.GetForegroundWindow()
    app.output_action = Mock()
    for spot, control in zip(layer.actions, tray.pages.home.pinned_actions):
        assert spot.hwnd and user.IsWindowVisible(spot.hwnd) and spot.covering is control
        assert window_at(user, *centre(control)) == spot.hwnd  # The control, not the app beneath, takes the click.
        disabled = control.instate(["disabled"])
        before = app.output_action.call_count
        assert user.SendMessageW(spot.hwnd, 0x0021, layer.owner, (0x0201 << 16) | 1) == 3  # MA_NOACTIVATE
        for message in (0x0200, 0x0201, 0x0202):
            send(user, spot.hwnd, message)
        pump(tray)
        assert app.output_action.call_count == before + (0 if disabled else 1)
        assert tray.pinned and user.GetForegroundWindow() == foreground
        settle(tray)
        hover(tray, False)
        assert layer.passing
    # Everything else still passes through: the face and the panel's bottom edge.
    home = tray.pages.home
    ours = {layer.hotspot, *layer.action_hotspots}
    for x, y in (centre(home.talk_face),
                 (home.winfo_rootx() + home.winfo_width() // 2, home.winfo_rooty() + home.winfo_height() - 3)):
        hit = window_at(user, x, y)
        assert hit not in ours | {hwnd} and user.GetAncestor(hit, 2) != hwnd
    # Unpinned, Tk handles Mute and Skip itself; their hotspots step aside.
    tray.toggle_pin()
    settle(tray)
    hover(tray, True)
    assert all(spot.hwnd is None or not user.IsWindowVisible(spot.hwnd) for spot in layer.actions)
