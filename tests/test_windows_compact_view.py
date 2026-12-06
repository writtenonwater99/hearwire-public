"""Exercise compact Home with real Tk widgets and an isolated controller."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from desktop.windows.app import App
from desktop.windows.playback_meter import PlaybackFrame
from test_windows_tray import make_tray


@pytest.fixture
def compact_app(tk_root, monkeypatch, tmp_path, request):
    from desktop.windows.theme import DARK, LIGHT, Theme

    mode, dpi = getattr(request, "param", ("light", 96))
    _, root, shell = make_tray(monkeypatch)
    root.tk_root.return_value = tk_root
    root.hotkeys = {}
    theme = root.theme = Theme(tk_root, read=lambda: (mode, DARK if mode == "dark" else LIGHT))
    theme.set_dpi(dpi)
    app = App(root, tmp_path / "tray.json", {"tray_pinned": True},
              Mock(push_enabled=True), "pc", "", smoke=True)
    tray = app.tray
    tray.ensure_panel()
    tray.popup, tray.presenting = tk_root, True
    tray.panel_limits = lambda: (theme.px(450), theme.px(700))
    shell.resize.side_effect = lambda window, w, h, *a, **kw: window.geometry(f"{w}x{h}")
    app.wake_available = lambda: False
    app.reachable = True
    errors = []
    monkeypatch.setattr(tk_root, "report_callback_exception", lambda kind, error, trace: errors.append(error))
    app.state = {"speaker": "pc", "devices": [{"id": "pc", "name": "Windows laptop", "online": True}]}
    tray.last_spoken_frame = PlaybackFrame((0.,) * 4, "Set Up Hub Voice Relay", "codex", "Bella")
    try:
        tray.paint_top()
        tray.fit_panel()
        tk_root.deiconify()
        tk_root.update()
        yield app
    finally:
        tray.popup = None
        app.talk.capture = None
        app.quit()
        tray.pages.container.destroy()
        theme.close()
        assert not errors


def visible_buttons(home):
    from tools.perf.windows_tray_evidence import descendants

    return {w.cget("text"): w for w in descendants(home)
            if w.winfo_class() in ("TButton", "TCheckbutton") and w.winfo_ismapped()}


def settle(tray):
    tray.paint_top()
    tray.popup.update_idletasks()
    tray.fit_visible_panel(tray.popup)
    tray.popup.update()
    return tray.popup.winfo_width(), tray.popup.winfo_height()


def hover_strip(tray, inside, target=None):
    home = tray.pages.home
    target = target if target is not None else home
    x = target.winfo_rootx() + 1 if inside else home.winfo_rootx() - 12
    y = target.winfo_rooty() + 1
    target.event_generate("<Enter>" if inside else "<Leave>", rootx=x, rooty=y)
    tray.popup.update()


def bounds(widget):
    x, y = widget.winfo_rootx(), widget.winfo_rooty()
    return x, y, x + widget.winfo_width(), y + widget.winfo_height()


@pytest.mark.parametrize("compact_app", [("light", 96), ("dark", 144)], indirect=True)
@pytest.mark.parametrize("destination", [
    "Talking to Codex",
    "Hablando con Codex",
    "Codex に話しかけています",
    "正在与 Codex 对话",
])
def test_compact_recording_fits_instruction_and_destination(compact_app, destination):
    from tools.perf.windows_tray_evidence import descendants

    app = compact_app
    tray = app.tray
    tray.set_compact(True)
    size = settle(tray)
    app.capture_label = destination
    app.mic_active = True
    tray.rendered = None
    assert settle(tray) == size
    expected = "Tap to stop\n" + destination
    detail = next(widget for widget in descendants(tray.pages.home)
                  if getattr(widget, "accessible_name", None) == expected)
    assert detail.cget("text") == expected
    font = tray.root.theme.meta_font
    assert max(map(font.measure, expected.splitlines())) <= detail.winfo_width()
    assert detail.winfo_reqheight() <= detail.winfo_height()


def test_section_toggle_has_the_quiet_button_horizontal_padding(compact_app):
    theme = compact_app.root.theme
    style = theme.style
    section = theme.root.tk.splitlist(style.lookup("SectionToggle.TButton", "padding"))
    quiet = theme.root.tk.splitlist(style.lookup("Quiet.TButton", "padding"))
    assert int(str(section[0])) == int(str(quiet[0])) == theme.px(5)


@pytest.mark.parametrize("compact_app", [("light", 96), ("dark", 144)], indirect=True)
def test_full_recording_keeps_the_wake_switch_in_view(compact_app):
    from tools.perf.windows_tray_evidence import descendants

    app = compact_app
    tray = app.tray
    app.wake_available = lambda: True
    app.state["devices"] += [
        {"id": "studio", "name": "Studio", "online": True},
        {"id": "phone", "name": "Phone", "online": True},
    ]
    idle_width, idle_height = settle(tray)

    app.capture_label = "Talking to Codex"
    app.mic_active = True
    width, height = settle(tray)
    assert width == idle_width and height >= idle_height
    home = tray.pages.home
    view = home.output_viewport
    assert view.yview() == (0.0, 1.0)
    assert not any(widget.winfo_class() == "TScrollbar" for widget in view.master.winfo_children())
    wake = next(widget for widget in descendants(home)
                if widget.winfo_class() == "TCheckbutton" and "Wake phrase" in widget.cget("text"))
    assert bounds(wake)[3] <= bounds(view)[3]
    detail = next(widget for widget in descendants(home)
                  if getattr(widget, "accessible_name", None) == app.capture_label)
    assert detail.cget("text") == app.capture_label

    app.mic_active = False
    assert settle(tray) == (idle_width, idle_height)


@pytest.mark.parametrize("compact_app", [("light", 96), ("dark", 144)], indirect=True)
def test_compact_home_restore_and_dialog_geometry(compact_app):
    from tkinter import ttk
    from tools.perf.windows_tray_evidence import descendants

    tray = compact_app.tray
    home = tray.pages.home
    full_size = settle(tray)
    hover_strip(tray, False)
    idle_buttons = visible_buttons(home)
    # A resting pinned panel is only the calm companion view (Mac Build 45): no Pin, Mute, Skip
    # or other action until the pointer comes over it, and revealing them never resizes the panel.
    assert {"Unpin panel", "Mute", "Skip", "Close", "Compact view", "Settings", "Health", "Threads",
            "Needs attention"}.isdisjoint(idle_buttons)
    hover_strip(tray, True)
    assert settle(tray) == full_size
    # Hovered, Unpin panel returns on the far right with Mute and Skip; the window tools do not.
    assert {"Unpin panel", "Mute", "Skip"} <= visible_buttons(home).keys()
    assert {"Compact view", "Close", "Settings"}.isdisjoint(visible_buttons(home))
    tray.set_compact(True)
    compact_size = settle(tray)
    assert tray.compact and tray.pinned
    assert compact_size[0] <= full_size[0] and compact_size[1] < full_size[1] // 2
    hover_strip(tray, True)
    buttons = visible_buttons(home)
    assert {"Unpin panel", "Mute", "Skip"} <= buttons.keys()
    assert {"Settings", "Health", "Threads", "Needs attention", "Compact view", "Expand view", "Close"}.isdisjoint(buttons)
    assert any(getattr(w, "accessible_name", "") == "Set Up Hub Voice Relay" for w in descendants(home))
    assert tray.talk_button.winfo_ismapped() and tray.talk_button.cget("image")
    for control in (*buttons.values(), tray.talk_button):
        x, y = control.winfo_rootx() - home.winfo_rootx(), control.winfo_rooty() - home.winfo_rooty()
        assert x >= 0 and y >= 0
        assert x + control.winfo_width() <= home.winfo_width()
        assert y + control.winfo_height() <= home.winfo_height()

    review = tray.new_page("echo", "Review message", Mock())
    ttk.Frame(review, height=tray.root.theme.px(290)).pack()
    tray.popup.update_idletasks()
    assert tray.panel_size()[1] >= tray.root.theme.px(290)
    tray.pages.drop(review)
    assert settle(tray) == compact_size
    tray.set_compact(False)
    assert settle(tray) == full_size
    assert not tray.compact and tray.pinned
    hover_strip(tray, True)
    assert {"Unpin panel", "Mute", "Skip"} <= visible_buttons(home).keys()
    assert {"Settings", "Health"}.isdisjoint(visible_buttons(home))
    # Unpinned, the full action set and footer return without changing the panel's size.
    tray.toggle_pin()
    assert settle(tray) == full_size
    hover_strip(tray, True)
    buttons = visible_buttons(home)
    assert {"Pin panel", "Compact view", "Close", "Mute", "Skip", "Settings", "Health", "Threads", "Needs attention"} <= buttons.keys()
    buttons["Compact view"].invoke()
    assert settle(tray) == compact_size and tray.compact and not tray.pinned
    hover_strip(tray, True)
    compact_unpinned = visible_buttons(home)
    assert {"Expand view", "Pin panel", "Close", "Mute", "Skip", "Threads", "Needs attention"} <= compact_unpinned.keys()
    compact_unpinned["Expand view"].invoke()
    assert settle(tray) == full_size


@pytest.mark.parametrize("gesture", ["mouse", "Return", "space"])
def test_compact_face_routes_one_gesture_to_talk(compact_app, gesture):
    app = compact_app
    tray = app.tray
    tray.set_compact(True)
    settle(tray)
    face = tray.talk_button
    face.focus_force()
    tray.popup.update()
    calls = []

    def fake_tap(**kwargs):
        if app.talk.capture:
            calls.append("stop")
            app.talk.capture = None
            app.mic_active = False
        else:
            calls.append("record")
            app.talk.capture = SimpleNamespace(mode="tap")
            app.mic_active = True

    app.tap_to_talk = fake_tap
    down, up = (("<ButtonPress-1>", "<ButtonRelease-1>") if gesture == "mouse" else
                (f"<KeyPress-{gesture}>", f"<KeyRelease-{gesture}>"))
    face.event_generate(down)
    tray.paint_top()
    assert tray.talk_button is face
    assert face.winfo_ismapped() and app.talk_press is not None
    face.event_generate(up)
    assert calls == ["record"] and app.talk_press is None
    assert app.mic_active
    assert face.cget("text") == "Stop and review"
    app.talk_started -= 1  # Outside the accidental-double-click guard.
    face.event_generate(down)
    face.event_generate(up)
    assert calls == ["record", "stop"] and app.talk_press is None


@pytest.fixture
def motion_allowed(monkeypatch):
    """Keep the live (animated) meter path even where Windows animation effects are off.

    With them off, `Theme.low_resource` sends `EdgeLights.refresh` to its static reader, which shows
    a frame only while the hub reports playback, so an injected live frame would never draw the mark.
    """
    from desktop.windows import playback_motion, theme

    monkeypatch.setattr(playback_motion, "_allows_motion", lambda: True)
    monkeypatch.setattr(theme, "_allows_motion", lambda: True)


@pytest.mark.parametrize("compact_app", [("light", 96), ("dark", 144)], indirect=True)
def test_hover_leaves_live_waveform_and_title_visible(motion_allowed, compact_app):
    from tools.perf.windows_tray_evidence import descendants

    tray = compact_app.tray
    tray.pinned = False
    tray.rendered = None
    tray.set_compact(True)
    size = settle(tray)
    home = tray.pages.home
    frame = PlaybackFrame((.8, .6, .7, .9), "Set Up Hub Voice Relay", "codex", "Bella")
    lights = tray.playback_lights
    lights.read = lambda: frame
    lights.refresh()
    tray.popup.update()
    title = next(w for w in descendants(home) if getattr(w, "accessible_name", "") == frame.title)
    assert lights.mark.winfo_viewable()
    resting = bounds(title), bounds(lights.mark)
    for inside in (False, True, False):
        hover_strip(tray, inside, title)
        assert bool(home.window_tools.winfo_viewable()) == inside
        assert (bounds(title), bounds(lights.mark)) == resting
        assert (home.winfo_width(), home.winfo_height()) == size
        assert {"Mute", "Skip", "Threads", "Needs attention"} <= visible_buttons(home).keys()


def test_compact_pin_is_keyboard_reachable_and_retains_focus(compact_app):
    tray = compact_app.tray
    tray.set_compact(True)
    size = settle(tray)
    hover_strip(tray, False)
    face = tray.talk_button
    face.focus_force()
    tray.popup.update()
    # Tab traverses the real controls with the pointer outside the strip.
    for _ in range(8):
        focused = tray.popup.focus_get()
        if getattr(focused, "focus_key", None) == "panel-pin":
            break
        focused.event_generate("<KeyPress-Tab>")
        tray.popup.update()
    pin = tray.popup.focus_get()
    assert getattr(pin, "focus_key", None) == "panel-pin"
    assert pin.winfo_viewable() and pin.cget("text") == "Unpin panel"
    pin.event_generate("<KeyPress-Return>")
    assert settle(tray) == size
    assert not tray.pinned
    pin = tray.popup.focus_get()
    assert pin.winfo_viewable() and pin.cget("text") == "Pin panel"
    pin.event_generate("<KeyPress-Return>")
    assert settle(tray) == size
    assert tray.pinned


def test_compact_preference_round_trips_without_changing_pin(monkeypatch, tmp_path):
    from desktop.windows.backend import load_settings
    from desktop.windows.tray import Tray

    _, root, _ = make_tray(monkeypatch)
    app = App(root, tmp_path / "tray.json", {"tray_pinned": True}, None, "pc", "", smoke=True)
    try:
        # Exercise the production preference writer; the only target is this temporary file.
        app.smoke = False
        app.set_panel_compact(True)
        reopened = Tray(root, SimpleNamespace(settings=load_settings(app.config)))
        assert reopened.compact and reopened.pinned
        reopened.close()
        app.set_panel_compact(False)
        restored = load_settings(app.config)
        assert restored == {"tray_compact": False, "tray_pinned": True}
    finally:
        app.quit()


def image_size(widget):
    name = widget.cget("image")
    name = name[0] if isinstance(name, tuple) else name
    return int(widget.tk.call("image", "width", name)), int(widget.tk.call("image", "height", name))


def overlaps(first, second):
    x, y, right, bottom = first
    ox, oy, oright, obottom = second
    return x < oright and ox < right and y < obottom and oy < bottom


def face_gaps(face):
    column = bounds(face.master)
    top, bottom = bounds(face)[1], bounds(face)[3]
    return top - column[1], column[3] - bottom


@pytest.mark.parametrize("compact_app", [("light", 96), ("dark", 96), ("light", 120),
                                         ("light", 144), ("dark", 144), ("dark", 192)], indirect=True)
def test_face_is_centred_in_its_column_without_an_entry_hint(compact_app):
    from tools.perf.windows_tray_evidence import descendants

    tray = compact_app.tray
    px = tray.root.theme.px
    tray.set_compact(True)
    size = settle(tray)
    home = tray.pages.home
    face, grip = tray.talk_button, home.compact_grip
    assert not any("text" in w.keys() and w.cget("text") == "Click my face" for w in descendants(home))
    assert image_size(face) == (px(74), px(74))
    column, panel = bounds(face.master), bounds(home)
    top, bottom = face_gaps(face)
    assert abs(top - bottom) <= 1 and top >= px(8)
    assert (home.winfo_width(), home.winfo_height()) == size

    # The whole portrait stays inside its column and the strip, and a rebuild starts centred.
    for box in (column, panel):
        x, y, right, bottom = bounds(face)
        assert box[0] <= x and box[1] <= y and right <= box[2] and bottom <= box[3]
    assert not overlaps(bounds(grip), bounds(face))
    centred = bounds(face)
    tray.rendered = None
    assert settle(tray) == size
    assert bounds(tray.talk_button) == centred


def test_face_stays_centred_when_the_microphone_opens(compact_app):
    tray = compact_app.tray
    tray.set_compact(True)
    settle(tray)
    heading_face = tray.talk_button
    resting = face_gaps(heading_face)
    assert abs(resting[0] - resting[1]) <= 1
    model = tray.controller.panel_data()
    model.update(mic=True)
    tray.paint_talk(model)
    tray.popup.update_idletasks()
    assert face_gaps(heading_face) == resting


def test_expanded_portrait_keeps_its_size(compact_app):
    tray = compact_app.tray
    settle(tray)
    assert not tray.compact
    assert tray.talk_button.winfo_ismapped()
    assert image_size(tray.talk_button) == (tray.root.theme.px(68),) * 2
