"""Backdrop opacity: the glass-only lever, its native underlay, and the Settings > Appearance slider."""
import ctypes as c
from ctypes import wintypes as w
import json
import os

import pytest

if os.name != "nt":
    pytest.skip("Native backdrop tests require Windows", allow_module_level=True)

from desktop.windows import backdrop


def test_opacity_values_and_layers_keep_the_original_glass_at_the_default():
    for raw, expected in ((None, 50), ("70", 50), (True, 50), (float("nan"), 50), (-4, 0), (140, 100),
                          (float("inf"), 50), (float("-inf"), 50), (37.6, 38), (0, 0), (100, 100)):
        assert backdrop.opacity_value(raw) == expected, raw
    for mode, (_color, tint) in backdrop.TINTS.items():
        # Existing installs, with no saved value, get exactly the original tint and no extra window.
        assert backdrop.opacity_layers(mode, None) == (tint, 0, 0)
        assert backdrop.opacity_layers(mode, 0) == (tint, backdrop.CLEAR_ALPHA[mode], 0)
        assert backdrop.opacity_layers(mode, 100) == (255, 0, 255)


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_glass_inks_stay_readable_on_the_original_frost(mode):
    """Original acrylic measured on Windows 11 build 26300 over solid and saturated fixtures."""
    from desktop.windows.theme import DARK, LIGHT

    def luminance(rgb):
        def linear(value):
            value /= 255
            return value / 12.92 if value <= .03928 else ((value + .055) / 1.055) ** 2.4
        red, green, blue = map(linear, bytes.fromhex(rgb[1:]) if isinstance(rgb, str) else rgb)
        return .2126 * red + .7152 * green + .0722 * blue

    clearest = {"light": [(218, 218, 218), (243, 243, 243), (252, 214, 214), (205, 252, 205), (217, 217, 252)],
                "dark": [(18, 18, 18), (68, 68, 68), (104, 2, 2), (2, 78, 2), (2, 2, 193)]}[mode]
    palette = backdrop.glass_palette(mode, LIGHT if mode == "light" else DARK, lambda: True)
    for ink in ("fg", "muted", "dim"):
        for glass in clearest:
            a, b = luminance(palette[ink]), luminance(glass)
            assert (max(a, b) + .05) / (min(a, b) + .05) >= 4.5, (ink, glass)


def _user():
    user = c.WinDLL("user32")
    for name, result, arguments in (
            ("GetWindow", w.HWND, (w.HWND, w.UINT)), ("GetWindowRect", w.BOOL, (w.HWND, c.POINTER(w.RECT))),
            ("IsWindow", w.BOOL, (w.HWND,)), ("IsWindowVisible", w.BOOL, (w.HWND,)),
            ("GetWindowLongW", w.LONG, (w.HWND, c.c_int)),
            ("SendMessageW", c.c_ssize_t, (w.HWND, w.UINT, w.WPARAM, w.LPARAM)),
            ("GetLayeredWindowAttributes", w.BOOL, (w.HWND, c.POINTER(w.COLORREF), c.POINTER(w.BYTE),
                                                    c.POINTER(w.DWORD)))):
        fn = getattr(user, name)
        fn.argtypes, fn.restype = arguments, result
    return user


def _rect(user, hwnd):
    rect = w.RECT()
    assert user.GetWindowRect(hwnd, c.byref(rect))
    return rect.left, rect.top, rect.right, rect.bottom


def _alpha(user, hwnd):
    key, alpha, flags = w.COLORREF(), w.BYTE(), w.DWORD()
    assert user.GetLayeredWindowAttributes(hwnd, c.byref(key), c.byref(alpha), c.byref(flags))
    return alpha.value


def test_underlay_appears_away_from_the_default_and_never_takes_input(tk_root, monkeypatch):
    if not backdrop.transparency_enabled():
        pytest.skip("Windows transparency effects are off here")
    import tkinter as tk

    accents = []
    real = backdrop._API.accent

    def record(api, hwnd, state, color=0):
        accents.append((hwnd, state, color >> 24))
        return real(api, hwnd, state, color)

    monkeypatch.setattr(backdrop._API, "accent", record)
    user = _user()
    key = backdrop.KEYS["dark"]
    window = tk.Toplevel(tk_root)
    window.overrideredirect(True)
    window.geometry("240x160+20000+20000")
    window.configure(background=key)
    window.update()
    surface = backdrop.Backdrop()
    try:
        assert surface.apply(window, "dark", {"bg": key})
        panel, tint = surface.hwnd, backdrop.TINTS["dark"][1]
        assert accents[-1] == (panel, 4, tint) and surface.underlay is None
        assert not surface.set_opacity(50)  # Already shown.
        assert surface.set_opacity(0)
        clear = surface.underlay
        assert accents[-2:] == [(panel, 0, 0), (clear, 4, tint)]
        assert _alpha(user, clear) == backdrop.CLEAR_ALPHA["dark"]
        assert user.SendMessageW(clear, 0x0084, 0, 0) == -1  # HTTRANSPARENT
        assert user.GetWindow(panel, 2) == surface.catcher
        assert user.GetWindow(surface.catcher, 2) == clear

        assert surface.set_opacity(80)
        alpha, _glass, under = backdrop.opacity_layers("dark", 80)
        assert (panel, 4, alpha) in accents[-2:]
        underlay = surface.underlay
        assert user.IsWindow(underlay) and _alpha(user, underlay) == under
        assert _rect(user, underlay) == _rect(user, panel) and user.IsWindowVisible(underlay)
        # Beneath the panel, click-through and never activated.
        assert user.GetWindowLongW(underlay, -20) & 0x080800A0 == 0x080800A0
        assert user.SendMessageW(underlay, 0x0084, 0, 0) == -1  # HTTRANSPARENT
        below, seen = user.GetWindow(panel, 2), []
        while below and len(seen) < 4:
            seen.append(below)
            below = user.GetWindow(below, 2)
        assert underlay in seen and surface.catcher in seen

        window.attributes("-topmost", True)
        window.geometry("+20040+20030")
        window.update()
        assert user.GetWindowLongW(underlay, -20) & 8 and _rect(user, underlay) == _rect(user, panel)
        # A pinned panel hides the input catcher; the glass keeps its opacity.
        surface.set_passthrough(True)
        assert user.IsWindowVisible(underlay) and not user.IsWindowVisible(surface.catcher)
        surface.set_passthrough(False)
        window.withdraw()
        window.update()
        assert not user.IsWindowVisible(underlay)
        window.deiconify()
        window.update()
        assert user.IsWindowVisible(underlay)

        assert surface.set_opacity(100) and _alpha(user, underlay) == 255 and surface.underlay == underlay
        assert surface.set_opacity(50) and surface.underlay is None and not user.IsWindow(underlay)
        assert surface.set_opacity(90)
        underlay = surface.underlay
        surface.detach()
        assert not user.IsWindow(underlay) and surface.underlay is None
        # The choice is kept for the next attach.
        assert surface.apply(window, "dark", {"bg": key}) and surface.underlay is not None
        underlay = surface.underlay
        window.destroy()
        assert not user.IsWindow(underlay)
    finally:
        surface.close()
        if window.winfo_exists():
            window.destroy()


def test_opacity_waits_for_glass_and_flat_panels_ignore_it(monkeypatch):
    monkeypatch.setattr(backdrop, "_API", lambda: pytest.fail("no native calls while flat"))
    surface = backdrop.Backdrop(opacity=20)
    assert surface.opacity == 20
    assert not surface.set_opacity(75) and surface.opacity == 75
    assert surface.apply(object(), "contrast", {"bg": "#000000"}) is False


def test_message_loop_carries_the_opacity_to_the_theme_backdrop():
    from types import SimpleNamespace
    from desktop.windows.loop import MessageLoop

    loop = MessageLoop.__new__(MessageLoop)
    loop.theme = None
    MessageLoop.set_backdrop_opacity(loop, 30)
    assert loop.backdrop_opacity == 30
    shown = []
    loop.theme = SimpleNamespace(set_backdrop_opacity=shown.append)
    MessageLoop.set_backdrop_opacity(loop, 65)
    assert shown == [65]


def _settings_app(tk_root, tmp_path, monkeypatch, saved, palette=None):
    from desktop.windows import theme
    from desktop.windows.app import App
    from desktop.windows.smoke import FakeBackend
    from test_windows_tray import make_tray

    _, root, _ = make_tray(monkeypatch)
    root.tk_root.return_value = tk_root
    root.hotkeys = {}
    glass = backdrop.glass_palette("light", theme.LIGHT, lambda: True)
    root.theme = styles = theme.Theme(tk_root, read=lambda: palette or ("light", glass))
    from desktop.windows.backend import save_settings

    config = tmp_path / "tray.json"
    save_settings(config, saved)
    app = App(root, config, dict(saved), FakeBackend(), "smoke", "", smoke=True)
    app.tray.ensure_panel()
    app.tray.popup, app.tray.presenting = tk_root, True
    tk_root.geometry("408x590+20000+20000")
    tk_root.deiconify()
    return app, root, styles, config


def _open_design(page):
    for widget in page.winfo_children():
        pending = [widget]
        while pending:
            control = pending.pop()
            pending.extend(control.winfo_children())
            if getattr(control, "accessible_expanded", None) is False:
                control.invoke()
                page.update()
                return
    raise AssertionError("Design is not collapsed")


def _slider(page):
    pending = [page]
    while pending:
        widget = pending.pop()
        if getattr(widget, "accessible_name", None) == "Backdrop opacity":
            return widget
        pending.extend(widget.winfo_children())
    raise AssertionError("no slider")


def _labels(page):
    pending, found = [page], []
    while pending:
        widget = pending.pop()
        pending.extend(widget.winfo_children())
        if widget.winfo_class() == "TLabel":
            found.append(str(widget.cget("text")))
    return found


def test_settings_slider_keyboard_preview_save_and_cancel(tk_root, tmp_path, monkeypatch):
    from desktop.windows.backend import load_settings
    from desktop.windows.opacity_slider import opacity_text
    from tools.perf.windows_tray_evidence import find_control

    saved = {"appearance": "dark", "notifications": True, "talk_key": "Ctrl+Alt+K", "custom": [1, 2]}
    app, root, styles, config = _settings_app(tk_root, tmp_path, monkeypatch, saved)
    try:
        # Startup shows the saved (here default) opacity.
        assert root.set_backdrop_opacity.call_args.args == (50,)
        app.open_settings()
        page = app.windows["settings"]
        tk_root.update()
        _open_design(page)
        slider = _slider(page)
        assert slider.accessible_name == "Backdrop opacity" and slider.accessible_value == "50% (default)"
        assert int(slider.cget("takefocus")) == 1
        labels = _labels(page)
        assert {"Backdrop opacity", "◀ More see-through", "More solid ▶", "50% (default)"} <= set(labels)
        assert any("Adjust how much of the desktop shows through" in label for label in labels)

        # Tab order follows the Design controls.
        picker = find_control(page, "TCombobox", values=("System", "Light", "Dark"))
        accent = find_control(page, "TCheckbutton", text="Accent colours")
        low = find_control(page, "TCheckbutton", text="Low resource mode")
        portrait = find_control(page, "TCheckbutton", text="Greyscale face")
        assert picker.tk_focusNext() is slider and slider.tk_focusNext() is portrait
        assert portrait.tk_focusNext().accessible_name == "Hue"
        assert accent.tk_focusNext() is low
        slider.focus_force()
        tk_root.update()
        for key, expected in (("Right", 55), ("Up", 60), ("Left", 55), ("Down", 50), ("Prior", 75),
                              ("End", 100), ("Next", 75), ("Home", 0), ("Prior", 25)):
            slider.event_generate(f"<KeyPress-{key}>")
            tk_root.update()
            assert root.set_backdrop_opacity.call_args.args == (expected,), key
            assert slider.accessible_value == opacity_text(expected)
            assert opacity_text(expected) in _labels(page)
        assert str(find_control(page, "TButton", text="Save").cget("state")) != "disabled"

        # Cancel puts the saved value back on the live panel and writes nothing.
        find_control(page, "TButton", text="Cancel").invoke()
        tk_root.update()
        assert root.set_backdrop_opacity.call_args.args == (50,)
        assert load_settings(config) == saved

        app.open_settings()
        page = app.windows["settings"]
        tk_root.update()
        _open_design(page)
        slider = _slider(page)
        slider.focus_force()
        slider.event_generate("<KeyPress-End>")
        slider.event_generate("<KeyPress-Left>")
        tk_root.update()
        find_control(page, "TButton", text="Save").invoke()
        tk_root.update()
        stored = load_settings(config)
        assert stored == dict(saved, **{backdrop.OPACITY_KEY: 95}, push_to_talk=False, reply_windows=False,
                              microphone=None, start_with_windows=False, greyscale_face=False, accent_colors=True)
        assert root.set_backdrop_opacity.call_args.args == (95,)  # Home keeps the saved opacity.

        app.open_settings()
        page = app.windows["settings"]
        tk_root.update()
        assert _slider(page).accessible_value == "95%"
    finally:
        app.tray.popup = None
        app.quit()
        styles.close()


def test_settings_slider_pointer_snaps_to_steps(tk_root, tmp_path, monkeypatch):
    app, root, styles, _config = _settings_app(tk_root, tmp_path, monkeypatch, {backdrop.OPACITY_KEY: 30})
    try:
        assert root.set_backdrop_opacity.call_args.args == (30,)
        app.open_settings()
        page = app.windows["settings"]
        tk_root.update()
        _open_design(page)
        slider = _slider(page)
        assert slider.accessible_value == "30%"
        width = slider.winfo_width()
        assert width > styles.px(200)
        slider.event_generate("<ButtonPress-1>", x=width - 1, y=slider.winfo_height() // 2)
        tk_root.update()
        assert root.set_backdrop_opacity.call_args.args == (100,)
        slider.event_generate("<B1-Motion>", x=width // 2 + 2, y=slider.winfo_height() // 2)
        tk_root.update()
        assert root.set_backdrop_opacity.call_args.args == (50,)
    finally:
        app.tray.popup = None
        app.quit()
        styles.close()


@pytest.mark.parametrize("state", ["contrast", "flat"])
def test_settings_explain_when_the_backdrop_is_solid(tk_root, tmp_path, monkeypatch, state):
    from desktop.windows import theme
    from tools.perf.windows_tray_evidence import find_control

    palette = ("contrast", dict(theme.DARK)) if state == "contrast" else ("light", theme.LIGHT)
    opened = []
    monkeypatch.setattr(os, "startfile", opened.append, raising=False)
    app, root, styles, _config = _settings_app(tk_root, tmp_path, monkeypatch, {}, palette)
    try:
        app.open_settings()
        page = app.windows["settings"]
        tk_root.update()
        labels = " ".join(_labels(page))
        _open_design(page)
        _slider(page)  # Still adjustable, so the choice is ready when glass returns.
        if state == "contrast":
            assert "High Contrast is on" in labels
        else:
            assert "transparency effects are off" in labels
            find_control(page, "TButton", text="Open Windows transparency settings…").invoke()
            assert opened == ["ms-settings:easeofaccess-visualeffects"]
    finally:
        app.tray.popup = None
        app.quit()
        styles.close()
