"""The tray panel's native acrylic backdrop: colour key, input catcher, flat fallbacks and teardown."""
import ctypes as c
from ctypes import wintypes as w
import glob
import os

import pytest

if os.name != "nt":
    pytest.skip("Native backdrop tests require Windows", allow_module_level=True)

from desktop.windows import backdrop


def test_glass_palette_only_replaces_the_surface_when_transparency_is_available():
    from desktop.windows.theme import DARK, LIGHT

    assert backdrop.glass_palette("light", LIGHT, lambda: False) is LIGHT
    assert backdrop.glass_palette("contrast", LIGHT, lambda: True) is LIGHT
    glass = backdrop.glass_palette("dark", DARK, lambda: True)
    assert glass == dict(DARK, bg=backdrop.KEYS["dark"], **backdrop.INKS["dark"])
    assert backdrop.is_glass("dark", glass) and not backdrop.is_glass("dark", DARK)
    assert not backdrop.is_glass("contrast", dict(LIGHT, bg=backdrop.KEYS["light"]))


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_colour_keys_never_match_an_ink_or_a_bundled_asset(mode):
    from PIL import Image
    from desktop.windows.theme import DARK, LIGHT

    key = backdrop.KEYS[mode]
    palette = LIGHT if mode == "light" else DARK
    # Every other palette entry stays opaque: text, glyphs, cards, rings and the glow.
    assert key.lower() not in {value.lower() for name, value in palette.items() if name != "bg"}
    assert backdrop.TINTS[mode][0] == key  # Antialiased edges blend toward what the glass shows.
    rgb = tuple(bytes.fromhex(key[1:]))
    root = os.path.join(os.path.dirname(backdrop.__file__))
    for path in glob.glob(os.path.join(root, "**", "*.png"), recursive=True):
        with Image.open(path) as image:
            colors = image.convert("RGBA").getcolors(1 << 24)
        assert rgb not in {color[:3] for _, color in colors if color[3]}, path


def test_transparency_setting_off_keeps_the_panel_flat(monkeypatch):
    if os.name != "nt":
        pytest.skip("Windows transparency setting")
    import winreg

    monkeypatch.setattr(winreg, "QueryValueEx", lambda key, name: (0, 4))
    assert backdrop.transparency_enabled() is False
    monkeypatch.setattr(winreg, "QueryValueEx", lambda key, name: (1, 4))
    assert backdrop.transparency_enabled() is (c.windll.user32.GetSystemMetrics(0x1000) == 0)


def test_system_palette_and_appearance_preference_keep_the_glass_key(monkeypatch, tk_root):
    from desktop.windows import theme as styles

    real = backdrop.glass_palette
    monkeypatch.setattr(styles, "glass_palette", lambda mode, palette, available=None: real(mode, palette, lambda: True))
    monkeypatch.setattr(styles.winreg, "QueryValueEx", lambda key, name: (1, 4))
    mode, palette = styles.system_palette()
    if mode == "contrast":
        pytest.skip("High Contrast is on")
    assert palette["bg"] == backdrop.KEYS["light"]
    theme = styles.Theme(tk_root, read=lambda: (mode, palette), preference="dark")
    try:
        assert theme.mode == "dark" and theme.colors["bg"] == backdrop.KEYS["dark"]
        assert theme.colors["dim"] == backdrop.INKS["dark"]["dim"]
        # Inks drawn on dark plates must not be the colour key, or they would turn to glass.
        assert theme.style.lookup("Recording.TButton", "foreground") == theme.colors["recording_ink"]
    finally:
        theme.close()


def test_flat_palette_never_touches_native_state(monkeypatch):
    calls = []
    monkeypatch.setattr(backdrop, "_API", lambda: calls.append("api"))
    surface = backdrop.Backdrop()
    assert surface.apply(object(), "light", {"bg": "#FFFFFF"}) is False
    assert surface.apply(object(), "contrast", {"bg": backdrop.KEYS["light"]}) is False
    assert calls == [] and not surface.active


def test_native_failure_falls_back_flat(monkeypatch, tk_root):
    if os.name != "nt":
        pytest.skip("Windows composition")

    class Refused(backdrop._API):
        def accent(self, hwnd, state, color=0):
            return state == 0

    monkeypatch.setattr(backdrop, "_API", Refused)
    surface = backdrop.Backdrop()
    tk_root.deiconify()
    tk_root.update()
    try:
        assert surface.apply(tk_root, "light", {"bg": backdrop.KEYS["light"]}) is False
        assert not surface.active
        assert str(tk_root.attributes("-transparentcolor")) == ""
    finally:
        surface.close()
        tk_root.withdraw()


def _user():
    user = c.WinDLL("user32")
    for name, result, arguments in (
            ("GetAncestor", w.HWND, (w.HWND, w.UINT)), ("GetWindow", w.HWND, (w.HWND, w.UINT)),
            ("GetWindowRect", w.BOOL, (w.HWND, c.POINTER(w.RECT))), ("IsWindow", w.BOOL, (w.HWND,)),
            ("IsWindowVisible", w.BOOL, (w.HWND,)), ("GetWindowLongW", w.LONG, (w.HWND, c.c_int)),
            ("SendMessageW", c.c_ssize_t, (w.HWND, w.UINT, w.WPARAM, w.LPARAM))):
        fn = getattr(user, name)
        fn.argtypes, fn.restype = arguments, result
    return user


def _rect(user, hwnd):
    rect = w.RECT()
    assert user.GetWindowRect(hwnd, c.byref(rect))
    return rect.left, rect.top, rect.right, rect.bottom


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_catcher_follows_the_panel_and_forwards_pointer_input(tk_root, mode):
    if os.name != "nt" or not backdrop.transparency_enabled():
        pytest.skip("Windows transparency effects are off here")
    import tkinter as tk

    user = _user()
    key = backdrop.KEYS[mode]
    window = tk.Toplevel(tk_root)
    window.overrideredirect(True)
    window.geometry("240x160+20000+20000")
    window.configure(background=key)
    body = tk.Frame(window, background=key)
    body.place(x=0, y=0, relwidth=1, relheight=1)
    events = []
    for sequence in ("<Enter>", "<Motion>", "<MouseWheel>"):
        body.bind(sequence, lambda event, s=sequence: events.append((s, event.x_root, event.y_root)))
    window.update()
    deferred = []
    surface = backdrop.Backdrop(defer=lambda fn, *args: deferred.append((fn, args)))
    try:
        assert surface.apply(window, mode, {"bg": key})
        panel, catcher = surface.hwnd, surface.catcher
        assert str(window.attributes("-transparentcolor")) == key
        window.update()
        # Directly beneath the panel, in the same band, at the same bounds, never activating.
        assert user.GetWindow(panel, 2) == catcher
        assert _rect(user, catcher) == _rect(user, panel)
        assert user.GetWindowLongW(catcher, -20) & 0x08000080 == 0x08000080  # NOACTIVATE | TOOLWINDOW
        assert user.SendMessageW(catcher, 0x0084, 0, 0) == 1  # HTCLIENT: glass pixels still belong to us
        window.attributes("-topmost", True)
        window.update()
        assert user.GetWindowLongW(catcher, -20) & 8 and user.GetWindow(panel, 2) == catcher
        window.geometry("+20040+20030")
        window.update()
        assert _rect(user, catcher) == _rect(user, panel)

        left, top = _rect(user, panel)[:2]
        user.SendMessageW(catcher, 0x0200, 0, (20 << 16) | 30)  # WM_MOUSEMOVE at client (30, 20)
        user.SendMessageW(catcher, 0x020A, 120 << 16, ((top + 20) << 16) | (left + 30))
        # The catcher procedure only queues the wheel; the tray loop runs it after dooneevent.
        assert ("<MouseWheel>", left + 30, top + 20) not in events and len(deferred) == 1
        fn, args = deferred.pop()
        fn(*args)
        window.update()
        assert ("<Enter>", left + 30, top + 20) in events
        assert ("<MouseWheel>", left + 30, top + 20) in events

        window.withdraw()
        window.update()
        assert not user.IsWindowVisible(catcher)
        window.deiconify()
        window.update()
        assert user.IsWindowVisible(catcher)

        surface.detach()
        assert not user.IsWindow(catcher) and not backdrop._live
        assert str(window.attributes("-transparentcolor")) == ""
        assert surface.apply(window, mode, {"bg": key})
        catcher = surface.catcher
        window.destroy()
        assert not user.IsWindow(catcher) and not surface.active and not backdrop._live
    finally:
        surface.close()
        if window.winfo_exists():
            window.destroy()


def test_colour_key_keeps_passive_native_styles(tk_root):
    if os.name != "nt" or not backdrop.transparency_enabled():
        pytest.skip("Windows transparency effects are off here")
    import tkinter as tk

    user = _user()
    user.SetWindowLongW.argtypes, user.SetWindowLongW.restype = (w.HWND, c.c_int, w.LONG), w.LONG
    key = backdrop.KEYS["light"]
    window = tk.Toplevel(tk_root)
    window.geometry("120x80+20000+20000")
    window.update()
    hwnd = user.GetAncestor(window.winfo_id(), 2)
    # Passive mode sets WS_EX_NOACTIVATE natively; Tk's own exstyle cache never knows about it.
    user.SetWindowLongW(hwnd, -20, user.GetWindowLongW(hwnd, -20) | 0x08000000)
    surface = backdrop.Backdrop()
    try:
        assert surface.apply(window, "light", {"bg": key})
        assert user.GetWindowLongW(hwnd, -20) & 0x08000000
        surface.detach()
        assert user.GetWindowLongW(hwnd, -20) & 0x08000000
        assert str(window.attributes("-transparentcolor")) == ""
    finally:
        surface.close()
        window.destroy()


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_glass_inks_keep_contrast_on_measured_worst_case_acrylic(mode):
    """Acrylic colours measured on Windows 11 build 26300 over solid and saturated fixtures."""
    from desktop.windows.theme import DARK, LIGHT

    def luminance(color):
        def linear(value):
            value /= 255
            return value / 12.92 if value <= .03928 else ((value + .055) / 1.055) ** 2.4
        red, green, blue = map(linear, bytes.fromhex(color[1:]) if isinstance(color, str) else color)
        return .2126 * red + .7152 * green + .0722 * blue

    worst = {"light": [(218, 218, 219), (218, 219, 244), (244, 218, 219), (213, 246, 215)],
             "dark": [(66, 68, 72), (34, 62, 41), (64, 19, 22), (12, 14, 104)]}[mode]
    palette = backdrop.glass_palette(mode, LIGHT if mode == "light" else DARK, lambda: True)
    for ink in ("fg", "muted", "dim"):
        for glass in worst:
            a, b = luminance(palette[ink]), luminance(glass)
            assert (max(a, b) + .05) / (min(a, b) + .05) >= 4.5, (ink, glass)
    # Muted copy stays stronger than dim copy.
    if mode == "light":
        assert luminance(palette["muted"]) < luminance(palette["dim"])
    else:
        assert luminance(palette["muted"]) > luminance(palette["dim"])
