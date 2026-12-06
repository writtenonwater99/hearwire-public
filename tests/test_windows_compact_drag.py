"""Compact strip movement and local placement across Windows work areas."""
import ctypes as c
from ctypes import wintypes as w
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from desktop.windows.app import App
from desktop.windows.backend import load_settings
from desktop.windows.playback_meter import PlaybackFrame
from desktop.windows.tray import Tray, _Shell, _bind
from test_windows_compact_view import compact_app, hover_strip, settle
from test_windows_tray import make_tray


def native_moves(tray):
    """Route SetWindowPos to this fixture HWND only, with a fixed test work area."""
    user = c.WinDLL("user32")
    native = _Shell.__new__(_Shell)
    native.ancestor = _bind(user, "GetAncestor", w.HWND, w.HWND, w.UINT)
    native.place = _bind(user, "SetWindowPos", w.BOOL, w.HWND, w.HWND,
                         c.c_int, c.c_int, c.c_int, c.c_int, w.UINT)
    native.work_area = lambda *_: w.RECT(0, 0, 1200, 800)
    tray.shell.move.side_effect = native.move


def drag(widget, window, steps):
    x, y = window.winfo_rootx(), window.winfo_rooty()
    widget.event_generate("<ButtonPress-1>", rootx=x+5, rooty=y+5, x=2, y=2)
    for step in steps:
        widget.event_generate("<B1-Motion>", rootx=x+5+step, rooty=y+5+step)
    widget.event_generate("<ButtonRelease-1>", rootx=x+5+steps[-1], rooty=y+5+steps[-1], x=2, y=2)
    window.update_idletasks()
    return x, y


@pytest.mark.parametrize("compact_app", [("light", 96), ("dark", 144)], indirect=True)
@pytest.mark.parametrize("pinned", [False, True])
def test_only_the_grip_moves_the_fixture_window(compact_app, pinned):
    from tools.perf.windows_tray_evidence import descendants

    app, tray = compact_app, compact_app.tray
    app.remember_compact_position = Mock()
    app.tap_to_talk = Mock()
    tray.pinned = pinned
    tray.set_compact(True)
    settle(tray)
    native_moves(tray)
    window = tray.popup
    was_override = window.overrideredirect()
    window.overrideredirect(True)
    window.geometry("+100+100")
    window.update()
    try:
        frame = PlaybackFrame((.5,) * 4, "Drag test", "codex", "Bella")
        tray.playback_lights.on_change(frame)
        window.update_idletasks()
        home = tray.pages.home
        grip = home.compact_grip
        assert grip.accessible_name == "Move Hearwire" and grip.accessible_role == 0x04
        if pinned:
            # A pinned strip passes clicks through and stays put: no grip shows, even on hover.
            hidden = str(grip.cget("image"))
            hover_strip(tray, True)
            grip.event_generate("<Enter>")
            assert str(grip.cget("cursor")) == "" and str(grip.cget("image")) == hidden
            drag(grip, window, (6, 15, 25))
            tray.shell.move.assert_not_called()
            # One click on the pin unpins it where it is; the grip then works as usual.
            tray.toggle_pin(pointer=True)
            assert not tray.pinned
            settle(tray)
            tray.playback_lights.on_change(frame)
            window.update_idletasks()
            grip = home.compact_grip
            remembered = app.remember_compact_position.call_count
        assert str(grip.cget("cursor")) == "fleur" and grip.winfo_viewable()
        # The grip shows only while the window is hovered.
        hover_strip(tray, False)
        rest = str(grip.cget("image"))
        hover_strip(tray, True)
        revealed = str(grip.cget("image"))
        assert revealed != rest
        hover_strip(tray, False)
        assert str(grip.cget("image")) == rest
        grip.event_generate("<Enter>")
        assert str(grip.cget("image")) not in ("", rest)

        # Title, waveform and empty frames are no longer handles.
        title = next(wid for wid in descendants(home) if getattr(wid, "accessible_name", None) == "Drag test")
        for surface in (title, title.master, tray.playback_lights.mark, tray.playback_lights.strips[0],
                        tray.talk_button.master, home):
            assert str(surface.cget("cursor")) != "fleur"
            drag(surface, window, (6, 15, 25))
        tray.shell.move.assert_not_called()

        for index in range(3):
            x, y = window.winfo_rootx(), window.winfo_rooty()
            grip.event_generate("<ButtonPress-1>", rootx=x+5, rooty=y+5, x=2, y=2)
            pressed = str(grip.cget("image"))
            assert pressed != rest
            # Sub-threshold jitter is a click, not a move.
            grip.event_generate("<B1-Motion>", rootx=x+6, rooty=y+6)
            assert tray.shell.move.call_count == 2 * index
            for step in (10, 20):
                grip.event_generate("<B1-Motion>", rootx=x+5+step, rooty=y+5+step)
            assert app.remember_compact_position.call_count == (remembered if pinned else 0)
            grip.event_generate("<ButtonRelease-1>", rootx=x+25, rooty=y+25, x=2, y=2)
            window.update_idletasks()
            assert (window.winfo_rootx(), window.winfo_rooty()) == (x+20, y+20)
            assert tray.compact_position == (x+20, y+20)
            assert app.remember_compact_position.call_count == (remembered if pinned else 0)
            assert tray.compact_drag is None and str(grip.cget("image")) not in (pressed, rest)
        grip.event_generate("<Leave>")
        assert str(grip.cget("image")) == rest
        assert not tray.talk_button.bind("<B1-Motion>")
        assert tray.manually_positioned and not tray.pinned
        app.tap_to_talk.assert_not_called()
        # The face, pin and close controls still work after moving the window.
        assert tray.talk_button.cget("text") == "Tap to talk"
        app.remember_pin = Mock()
        moved = (window.winfo_rootx(), window.winfo_rooty())
        tray.toggle_pin(pointer=True)
        # Pinning keeps the strip exactly where it was dragged and remembers that place.
        assert tray.pinned and tray.compact_position == moved
        app.remember_pin.assert_called_once_with(True, moved)
        assert settle(tray) == (window.winfo_width(), window.winfo_height())
        assert (window.winfo_rootx(), window.winfo_rooty()) == moved
    finally:
        window.overrideredirect(bool(was_override))


def test_grip_sits_top_left_and_press_dismisses_its_tooltip(compact_app):
    from test_windows_compact_view import bounds

    tray = compact_app.tray
    tray.set_compact(True)
    settle(tray)
    home = tray.pages.home
    grip, face = home.compact_grip, tray.talk_button
    gx, gy, gr, gb = bounds(grip)
    hx, hy = home.winfo_rootx(), home.winfo_rooty()
    px = tray.root.theme.px
    assert gx - hx <= px(6) and gy - hy <= px(8)
    assert gr <= bounds(face.master)[0] and gb < bounds(face)[3]
    # The fixture's tray root is a stand-in; run the tooltip timer on the real Tk loop.
    tray.root.after, tray.root.after_cancel = tray.popup.after, tray.popup.after_cancel
    grip.event_generate("<Enter>")
    tray.popup.tk.call("after", 760)
    tray.popup.update()
    tips = [w for w in tray.popup.winfo_children()
            if w.winfo_class() == "TFrame" and str(w.cget("style")) == "TipSurface.TFrame"]
    assert tips and tips[0].winfo_children()[0].cget("text") == "Drag to move"
    tip = tips[0]
    grip.event_generate("<ButtonPress-1>", rootx=gx+2, rooty=gy+2, x=2, y=2)
    assert not tip.winfo_exists()
    grip.event_generate("<ButtonRelease-1>", rootx=gx+2, rooty=gy+2, x=2, y=2)


def test_expanded_view_keeps_its_header_drag_and_has_no_grip(compact_app):
    tray = compact_app.tray
    settle(tray)
    assert tray.pinned and not tray.compact and getattr(tray.pages.home, "compact_grip", None) is None
    assert not tray.pages.home.header.bind("<B1-Motion>")
    tray.toggle_pin()
    settle(tray)
    assert not tray.pinned and getattr(tray.pages.home, "compact_grip", None) is None
    assert tray.pages.home.header.bind("<B1-Motion>")


def test_pinned_placement_reopens_on_available_monitor_and_returns_after_review(tmp_path, monkeypatch):
    _, root, shell = make_tray(monkeypatch)
    app = App(root, tmp_path / "tray.json", {"tray_compact": True}, None, "pc", "", smoke=True)
    try:
        app.smoke = False
        app.remember_pin(True, (-900, 680))
        assert load_settings(app.config)["tray_compact_position"] == [-900, 680]
        reopened = Tray(root, SimpleNamespace(settings=load_settings(app.config)))
        home = SimpleNamespace(compact_view=True)
        reopened.pages = SimpleNamespace(home=home, current=home, notice=None, sheet=None)
        reopened.popup = window = Mock()
        window.winfo_ismapped.return_value = True
        window.winfo_width.return_value, window.winfo_height.return_value = 408, 104
        root.theme.px.side_effect = int
        native = _Shell.__new__(_Shell)
        native.ancestor = Mock(return_value=1)
        native.place = Mock()
        native.work_area = shell.work_area = Mock(return_value=w.RECT(0, 0, 1024, 740))
        shell.resize.side_effect = native.resize
        reopened.fit_visible_panel(window)
        native.place.assert_called_with(1, None, 0, 636, 408, 104, 0x0014)
        # Review uses its own normal size and clamps the top to leave room for the bottom.
        reopened.pages.current = object()
        def rect(_hwnd, out):
            c.cast(out, c.POINTER(w.RECT))[0] = w.RECT(0, 636, 408, 740)
            return True
        native.rect = rect
        reopened.resize_panel(window, 408, 468)
        native.place.assert_called_with(1, None, 8, 264, 408, 468, 0x0014)
        reopened.pages.current = home
        reopened.resize_panel(window, 408, 104)
        native.place.assert_called_with(1, None, 0, 636, 408, 104, 0x0014)
        app.remember_pin(False)
        assert load_settings(app.config).get("tray_compact_position") is None
        reopened.popup = None
        reopened.close()
    finally:
        app.quit()
