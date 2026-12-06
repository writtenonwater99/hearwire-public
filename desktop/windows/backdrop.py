"""Native glass for the Windows tray panel. UI-thread only; Tk is never imported here.

DWM draws the glass from live content beneath the window. At the default the
panel itself carries the original acrylic accent (SetWindowCompositionAttribute,
ACCENT_ENABLE_ACRYLICBLURBEHIND). Above the default a click-through tint window
fades in underneath, until the glass is solid. Below the default, a separate
click-through window carries the acrylic and fades it against the live desktop.
At 100 the panel's accent is disabled and the solid tint is visible directly.
Tk and its contents always stay at full opacity.

On Windows 11 build 26300, dark acrylic over a black/white edge yielded about
RGB (20, 20, 20) / (69, 69, 69) at tint alpha 0 and (18, 20, 23) /
(67, 69, 72) at the default tint. Untinted blur-behind spread the edge over
many pixels and yielded (9, 9, 9) / (220, 220, 220). Transparent gradient at
alpha 12 yielded (1, 1, 1) / (244, 244, 244) with a sharp edge. Mica and Mica Alt
hid the test edge. The transient system backdrop yielded (135, 135, 135) /
(227, 227, 227). Applying layered alpha 20 to the default acrylic yielded
(1, 2, 2) / (240, 240, 241), with a sharp edge and a faint blurred contribution.
Layered alpha 128 yielded (9, 10, 12) / (161, 162, 163). Fading the acrylic
itself gives a continuous mix of the desktop and the original frosted look.

Tk paints with GDI, which writes no alpha, so the acrylic would otherwise sit
behind a fully opaque client area. The panel therefore uses a colour key:
every pixel Tk paints in the palette's exact `bg` becomes transparent and shows
the acrylic, while text, glyphs, cards and buttons stay fully opaque. The whole
window is never alpha-blended.

Windows does not hit-test colour-keyed pixels; a click there would reach the
app behind the panel. An input catcher is kept directly beneath the panel at the
same bounds: a nearly invisible (alpha 1/255) tool window that forwards mouse
input to the Tk child under the pointer. It owns no taskbar button and is
never activated, so taskbar mode, pinning and focus stay with the panel.

High Contrast keeps the panel flat and opaque. Disabled transparency effects,
remote sessions and any native failure keep it flat, with no acrylic, but the
opacity setting still fades the whole panel through Tk's `-alpha` (see
`solid_alpha`), so the slider stays live. The two never stack: while the acrylic
is live the panel's `-alpha` is held at 1.
"""
import ctypes as c
import functools
import math
from ctypes import wintypes as w
import os
import sys
from typing import NamedTuple

from .outer_glow import OuterGlow

# Palette `bg` while the backdrop is live. These exact colours appear in no
# bundled asset and differ from every ink, so only empty surface turns to glass.
KEYS = {"light": "#F3F5F8", "dark": "#11141A"}
# The acrylic tint over the blur, as (colour, alpha). It matches the key, so
# antialiased text edges blend toward the colour the glass actually shows.
TINTS = {"light": ("#F3F5F8", 0x9C), "dark": ("#11141A", 0xB4)}
# DWM clamps acrylic luminosity: measured over solid black the light glass is about
# #DADADB, and over white the dark glass about #424448, whatever the tint alpha.
# Secondary inks keep at least 4.5:1 against those worst cases and against
# saturated red, green and blue backdrops.
INKS = {"light": dict(fg="#060910", dim="#343D4B", muted="#28303C"),
        "dark": dict(fg="#FFFFFF", muted="#F0F2F5", dim="#E5E9EE")}

# The panel's outline (Mac Build 37 parity): a soft, translucent-looking edge rather than
# a hard rim. GDI and the DWM border have no alpha, so "translucent" is the hard line
# mixed toward the flat panel ground it sits on; glass panels draw no rim at all.
HARD_OUTER_LINES = {"light": "#D8DDE6", "dark": "#2B3240"}
OUTLINE_GROUNDS = {"light": "#FFFFFF", "dark": "#0F1217"}  # theme.LIGHT / theme.DARK `bg`.
OUTLINE_OPACITY = .45  # How much of the hard line survives over the ground.


def soft_line(line, ground, opacity=OUTLINE_OPACITY):
    """`line` drawn at `opacity` over `ground`, as one opaque colour."""
    mixed = (round(g + (c - g) * opacity) for c, g in zip(bytes.fromhex(line[1:]), bytes.fromhex(ground[1:])))
    return "#" + bytes(mixed).hex().upper()


OUTER_LINES = {mode: soft_line(HARD_OUTER_LINES[mode], OUTLINE_GROUNDS[mode]) for mode in HARD_OUTER_LINES}
# Peak alpha of the clear-glass drop shadow below the default opacity; kept faint so the
# panel's edge reads as a soft fade, not a dark outline.
SHADOW_PEAK = 34

CLEAR_ALPHA = {"dark": 91, "light": 140}
# Light appearance needs extra frost to lift black behind its dark ink.
OPACITY_DEFAULT = 50
OPACITY_STEP = 5
OPACITY_KEY = "backdrop_opacity"


# Without acrylic the whole panel (text included) is alpha-blended, so the clearest
# setting stops at half opacity to keep the ink readable over a busy desktop.
SOLID_ALPHA_FLOOR = .5


def solid_alpha(opacity):
    """Tk `-alpha` for the flat panel: 0 -> SOLID_ALPHA_FLOOR, the default -> .75, 100 -> 1."""
    share = opacity_value(opacity) / 100
    return round(SOLID_ALPHA_FLOOR + (1 - SOLID_ALPHA_FLOOR) * share, 3)


def opacity_value(value):
    """A stored setting as a whole number from 0 to 100; anything else means the default."""
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or (isinstance(value, float) and not math.isfinite(value))):
        return OPACITY_DEFAULT
    return max(0, min(100, int(round(value))))


class OpacityLayers(NamedTuple):
    tint: int
    glass: int
    shade: int

    @property
    def panel_acrylic(self):
        return not self.glass and self.shade < 255


def opacity_layers(mode, opacity):
    """Acrylic tint, clear glass layer opacity, and solid tint layer opacity."""
    tint, opacity = TINTS[mode][1], opacity_value(opacity)
    if opacity < OPACITY_DEFAULT:
        floor = CLEAR_ALPHA[mode]
        glass = round(floor + (255 - floor) * opacity / OPACITY_DEFAULT)
        return OpacityLayers(tint, glass, 0)
    share = (opacity - OPACITY_DEFAULT) / (100 - OPACITY_DEFAULT)
    return OpacityLayers(round(tint + (255 - tint) * share), 0, round(255 * share))



_ACRYLIC = 4  # ACCENT_ENABLE_ACRYLICBLURBEHIND
_WCA_ACCENT_POLICY = 19
_GA_ROOT = 2
_SUBCLASS_ID = 0x48574C53  # "HWLS"
_CATCHER_CLASS = "HearwireBackdropInput"
_EX_CATCHER = 0x00080000 | 0x00000080 | 0x08000000  # Layered, tool window, no activate.
_WS_POPUP = 0x80000000
_WS_EX_TOPMOST = 0x00000008
_WS_EX_NOACTIVATE = 0x08000000
_WS_EX_LAYERED = 0x00080000
_SWP = dict(nosize=0x1, nomove=0x2, nozorder=0x4, noactivate=0x10, show=0x40, hide=0x80, noownerzorder=0x200)
_WM_WINDOWPOSCHANGED = 0x0047
_WM_SHOWWINDOW = 0x0018
_WM_NCDESTROY = 0x0082
_WM_NCHITTEST = 0x0084
_WM_MOUSEACTIVATE = 0x0021
_WM_SETCURSOR = 0x0020
_WM_ERASEBKGND = 0x0014
_WM_CAPTURECHANGED = 0x0215
_WM_MOUSEFIRST, _WM_MOUSELAST = 0x0200, 0x020E
_WHEELS = (0x020A, 0x020E)
_DOWNS = (0x0201, 0x0203, 0x0204, 0x0206, 0x0207, 0x0209, 0x020B, 0x020D)
_UPS = (0x0202, 0x0205, 0x0208, 0x020C)
_BUTTONS = 0x0001 | 0x0002 | 0x0010 | 0x0020 | 0x0040  # MK_LBUTTON, RBUTTON, MBUTTON, XBUTTON1/2


def transparency_enabled():
    """Windows' "Transparency effects" setting, on a local, composited Windows 11 session."""
    if os.name != "nt" or getattr(sys, "getwindowsversion", lambda: None)().build < 22000:
        return False
    try:
        if c.windll.user32.GetSystemMetrics(0x1000):  # SM_REMOTESESSION: DWM drops blur.
            return False
        enabled = w.BOOL()
        if c.windll.dwmapi.DwmIsCompositionEnabled(c.byref(enabled)) != 0 or not enabled.value:
            return False
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
            return bool(winreg.QueryValueEx(key, "EnableTransparency")[0])
    except FileNotFoundError:
        return True  # Windows' default when the value was never written.
    except (OSError, AttributeError):
        return False


def tint_colour(mode, skin=None):
    """The acrylic tint for `mode`, or the chosen skin's glass surface (see skin.SKINS)."""
    from .skin import SKINS

    chosen = SKINS.get(skin) if isinstance(skin, str) else None
    if chosen is not None and chosen.mode == mode:
        return chosen.surface
    return TINTS[mode][0]


def glass_palette(mode, palette, available=transparency_enabled):
    """`palette` with its surface set to the colour key, or unchanged where the panel stays flat."""
    if mode not in KEYS or not available():
        return palette
    return dict(palette, bg=KEYS[mode], **INKS[mode])


def is_glass(mode, palette):
    return mode in KEYS and palette.get("bg") == KEYS[mode]


class _Accent(c.Structure):
    _fields_ = [("state", c.c_int), ("flags", c.c_int), ("color", c.c_uint32), ("animation", c.c_int)]


class _CompositionData(c.Structure):
    _fields_ = [("attribute", c.c_int), ("data", c.c_void_p), ("size", c.c_size_t)]


# The shared CLI and tests import tray settings on hosts without Windows callback types.
# Only Windows executes these callbacks.
_callback_type = getattr(c, "WINFUNCTYPE", c.CFUNCTYPE)
_WNDPROC = _callback_type(c.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
_SUBCLASSPROC = _callback_type(c.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM, c.c_size_t, c.c_size_t)


class _WindowClass(c.Structure):
    _fields_ = [("size", w.UINT), ("style", w.UINT), ("proc", _WNDPROC), ("class_extra", c.c_int),
                ("window_extra", c.c_int), ("instance", w.HINSTANCE), ("icon", w.HICON),
                ("cursor", w.HANDLE), ("background", w.HBRUSH), ("menu", w.LPCWSTR),
                ("name", w.LPCWSTR), ("small_icon", w.HICON)]


class _API:
    def __init__(self):
        user = c.WinDLL("user32", use_last_error=True)
        common = c.WinDLL("comctl32", use_last_error=True)
        gdi = c.WinDLL("gdi32", use_last_error=True)
        kernel = c.WinDLL("kernel32", use_last_error=True)

        def bind(dll, name, result, *arguments):
            fn = dll[name]
            fn.argtypes, fn.restype = arguments, result
            return fn

        self.ancestor = bind(user, "GetAncestor", w.HWND, w.HWND, w.UINT)
        self.composition = bind(user, "SetWindowCompositionAttribute", w.BOOL, w.HWND,
                                c.POINTER(_CompositionData))
        self.module = bind(kernel, "GetModuleHandleW", w.HMODULE, w.LPCWSTR)
        self.register = bind(user, "RegisterClassExW", w.ATOM, c.POINTER(_WindowClass))
        self.create = bind(user, "CreateWindowExW", w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD,
                           c.c_int, c.c_int, c.c_int, c.c_int, w.HWND, w.HMENU, w.HINSTANCE, c.c_void_p)
        self.destroy = bind(user, "DestroyWindow", w.BOOL, w.HWND)
        self.is_window = bind(user, "IsWindow", w.BOOL, w.HWND)
        self.default = bind(user, "DefWindowProcW", c.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        self.layered = bind(user, "SetLayeredWindowAttributes", w.BOOL, w.HWND, w.COLORREF, w.BYTE, w.DWORD)
        self.setpos = bind(user, "SetWindowPos", w.BOOL, w.HWND, w.HWND, c.c_int, c.c_int, c.c_int,
                           c.c_int, w.UINT)
        self.rect = bind(user, "GetWindowRect", w.BOOL, w.HWND, c.POINTER(w.RECT))
        self.visible = bind(user, "IsWindowVisible", w.BOOL, w.HWND)
        self.iconic = bind(user, "IsIconic", w.BOOL, w.HWND)
        self.style = bind(user, "GetWindowLongW", w.LONG, w.HWND, c.c_int)
        self.set_style = bind(user, "SetWindowLongW", w.LONG, w.HWND, c.c_int, w.LONG)
        self.neighbor = bind(user, "GetWindow", w.HWND, w.HWND, w.UINT)
        self.to_client = bind(user, "ScreenToClient", w.BOOL, w.HWND, c.POINTER(w.POINT))
        self.to_screen = bind(user, "ClientToScreen", w.BOOL, w.HWND, c.POINTER(w.POINT))
        self.send = bind(user, "SendMessageW", c.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        self.capture = bind(user, "SetCapture", w.HWND, w.HWND)
        self.release = bind(user, "ReleaseCapture", w.BOOL)
        self.captured = bind(user, "GetCapture", w.HWND)
        self.foreground = bind(user, "GetForegroundWindow", w.HWND)
        self.set_foreground = bind(user, "SetForegroundWindow", w.BOOL, w.HWND)
        self.brush = bind(gdi, "CreateSolidBrush", w.HBRUSH, w.COLORREF)
        self.dwm_attribute = bind(c.WinDLL("dwmapi"), "DwmSetWindowAttribute", c.c_long, w.HWND, w.DWORD,
                                  c.c_void_p, w.DWORD)
        self.subclass = bind(common, "SetWindowSubclass", w.BOOL, w.HWND, _SUBCLASSPROC, c.c_size_t, c.c_size_t)
        self.unsubclass = bind(common, "RemoveWindowSubclass", w.BOOL, w.HWND, _SUBCLASSPROC, c.c_size_t)
        self.default_subclass = bind(common, "DefSubclassProc", c.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)

    def accent(self, hwnd, state, color=0):
        policy = _Accent(state, 2 if state else 0, color, 0)  # 2: tint with the gradient colour.
        data = _CompositionData(_WCA_ACCENT_POLICY, c.cast(c.pointer(policy), c.c_void_p), c.sizeof(policy))
        return bool(self.composition(hwnd, c.byref(data)))


def _abgr(color, alpha):
    red, green, blue = bytes.fromhex(color.lstrip("#"))
    return (alpha << 24) | (blue << 16) | (green << 8) | red


def _point(value):
    """Signed client coordinates from an LPARAM."""
    x, y = value & 0xFFFF, (value >> 16) & 0xFFFF
    return w.POINT(x - 0x10000 if x & 0x8000 else x, y - 0x10000 if y & 0x8000 else y)


def _lparam(point):
    return ((point.y & 0xFFFF) << 16) | (point.x & 0xFFFF)


_registered = None  # (atom, WNDPROC) kept alive for the process; one class serves every panel.
_live = {}  # catcher HWND -> Backdrop


def _catcher_proc(hwnd, message, wparam, lparam):
    backdrop = _live.get(hwnd)
    try:
        if backdrop is not None:
            result = backdrop._input(hwnd, message, wparam, lparam)
            if result is not None:
                return result
    except Exception:  # A Win32 callback must never unwind into DispatchMessage.
        pass
    return _default_proc()(hwnd, message, wparam, lparam)


@functools.cache
def _default_proc():
    user = c.WinDLL("user32")
    proc = user.DefWindowProcW
    proc.argtypes, proc.restype = (w.HWND, w.UINT, w.WPARAM, w.LPARAM), c.c_ssize_t
    return proc


# The opacity underlay: a click-through layered tool window painted in the tint.
_UNDERLAY_CLASS = "HearwireBackdropTint"
_EX_UNDERLAY = 0x00080000 | 0x00000020 | 0x00000080 | 0x08000000  # Layered, transparent, tool, no activate.
_underlay_classes = {}  # mode -> (atom, WNDPROC), kept alive for the process.


def _underlay_proc(hwnd, message, wparam, lparam):
    if message == _WM_NCHITTEST:
        return -1  # HTTRANSPARENT: input always reaches the panel or the catcher.
    if message == _WM_MOUSEACTIVATE:
        return 3  # MA_NOACTIVATE
    return _default_proc()(hwnd, message, wparam, lparam)


class Backdrop:
    """Glass, colour key and input catcher for one Tk top-level. Inert until `attach`."""

    def __init__(self, opacity=OPACITY_DEFAULT, defer=None):
        self.api = None
        # Runs `fn(*args)` after the current Tk dispatch returns (MessageLoop.after_idle).
        # Without it, glass wheel input is dropped rather than entering Tk from a window procedure.
        self.defer = defer
        self.window = self.hwnd = self.catcher = None
        self.opacity = opacity_value(opacity)
        self.focused = True
        self.underlay = self.underlay_mode = None
        self.underlay_glass = False
        self.shadow = OuterGlow(shadow=True)
        self.mode = None
        self.pressed = None
        self.subclassed = False
        self.passthrough = False  # A pinned panel passes input through; the catcher must not catch it.
        self.solid_window = None  # The flat panel faded with Tk `-alpha` while there is no acrylic.
        self.skin = None  # Frosted dark / Frosted light / Clear glass tint (skin.SKINS); None keeps TINTS.
        self._subclass_proc = _SUBCLASSPROC(self._owner_proc)

    @property
    def active(self):
        return self.catcher is not None

    def apply(self, window, mode, palette):
        """Make `window` glass when `palette` is the glass palette; otherwise ensure it is flat."""
        if not is_glass(mode, palette) or os.name != "nt":
            self.detach()
            # High Contrast stays fully opaque; a flat light/dark panel still follows the slider.
            self.fade(window, mode in KEYS)
            return False
        try:
            attached = self.attach(window, mode)
        except (OSError, AttributeError, ValueError):
            self._fallback(window)
            return False
        # Acrylic carries the opacity itself; a native failure falls back to the faded flat panel.
        self.fade(window, not attached)
        return attached

    def _fallback(self, window=None):
        window = self.window if window is None else window
        try:
            self.detach()
        finally:
            if window is not None:
                self.fade(window, True)

    def fade(self, window, solid):
        """Hold `window` at `solid_alpha(opacity)` when `solid`, else at full alpha (never both)."""
        alpha = solid_alpha(self.opacity) if solid else 1.0
        self.solid_window = window if solid else None
        try:
            if not window.winfo_exists():
                self.solid_window = None
                return False
            if abs(float(window.attributes("-alpha")) - alpha) > .001:
                window.attributes("-alpha", alpha)
            return True
        except Exception:  # A stand-in or a window Tk is tearing down.
            self.solid_window = None
            return False

    def attach(self, window, mode):
        global _registered
        if self.api is None:
            self.api = _API()
        api = self.api
        hwnd = api.ancestor(window.winfo_id(), _GA_ROOT)
        if not hwnd:
            raise OSError("The panel has no native window yet")
        if self.hwnd not in (None, hwnd):
            self.detach()
        key = KEYS[mode]
        # Recorded first, so a failure below lets detach() restore exactly this window.
        self.window, self.hwnd, self.mode = window, hwnd, mode
        self.color_key(window, hwnd, key)
        self.tint()
        if _registered is None:
            proc = _WNDPROC(_catcher_proc)
            spec = _WindowClass(c.sizeof(_WindowClass), 0x0008, proc, 0, 0, api.module(None), None, None,
                                api.brush(int.from_bytes(bytes.fromhex(key[1:]), "little")), None,
                                _CATCHER_CLASS, None)  # CS_DBLCLKS
            atom = api.register(c.byref(spec))
            if not atom and c.get_last_error() != 1410:  # ERROR_CLASS_ALREADY_EXISTS
                raise c.WinError(c.get_last_error())
            _registered = (atom, proc)
        if self.catcher is None:
            catcher = api.create(_EX_CATCHER, _CATCHER_CLASS, "Hearwire glass input", _WS_POPUP,
                                 0, 0, 0, 0, None, None, api.module(None), None)
            if not catcher:
                raise c.WinError(c.get_last_error())
            _live[catcher] = self
            self.catcher = catcher
            # Alpha 1/255 keeps the catcher hit-testable yet invisible over the acrylic.
            if not api.layered(catcher, 0, 1, 2):  # LWA_ALPHA
                raise c.WinError(c.get_last_error())
        if not self.subclassed:
            if not api.subclass(hwnd, self._subclass_proc, _SUBCLASS_ID, 0):
                raise c.WinError(c.get_last_error())
            self.subclassed = True
        self.sync()
        return True

    def detach(self):
        """Return the panel to a flat, opaque surface and release every native resource."""
        api, hwnd, window = self.api, self.hwnd, self.window
        self.release_press()
        if self.subclassed and api is not None:
            api.unsubclass(hwnd, self._subclass_proc, _SUBCLASS_ID)
        self.subclassed = False
        self.shadow.close()
        self.shade(0)
        if self.catcher is not None:
            _live.pop(self.catcher, None)
            if api.is_window(self.catcher):
                api.destroy(self.catcher)
            self.catcher = None
        if hwnd and api is not None and api.is_window(hwnd):
            api.accent(hwnd, 0)
            self.update_rim(OUTER_LINES[self.mode])
        if window is not None:
            try:
                if window.winfo_exists():
                    self.color_key(window, hwnd if api is not None and api.is_window(hwnd) else None, "")
            except Exception:  # Tk may already be tearing down.
                pass
        self.window = self.hwnd = self.mode = None

    close = detach

    def color_key(self, window, hwnd, key):
        """Set Tk's colour key without losing native extended styles.

        Tk rewrites GWL_EXSTYLE from its own cached copy, which drops styles set
        natively, such as passive mode's WS_EX_NOACTIVATE. Put those back.
        """
        if str(window.attributes("-transparentcolor")) == key:
            return
        before = self.api.style(hwnd, -20) if hwnd else None
        window.attributes("-transparentcolor", key)
        if before is None:
            return
        after = self.api.style(hwnd, -20)
        wanted = after | (before & ~_WS_EX_LAYERED)
        if wanted != after:
            self.api.set_style(hwnd, -20, wanted)

    def set_passthrough(self, enabled):
        """Hide the catcher while the panel passes mouse input to the apps beneath it."""
        enabled = bool(enabled)
        if enabled != self.passthrough:
            self.passthrough = enabled
            try:
                if enabled:
                    self.release_press()
                self.sync()
            except (OSError, AttributeError, ValueError):
                self._fallback()

    def set_opacity(self, opacity):
        """Show `opacity` (0 clearest, 100 solid) now when the backdrop is live; keep it for later otherwise."""
        opacity = opacity_value(opacity)
        if opacity == self.opacity:
            return False
        self.opacity = opacity
        if self.catcher is None:
            return self.solid_window is not None and self.fade(self.solid_window, True)
        try:
            self.tint()
            self.sync()
        except (OSError, AttributeError, ValueError):
            self._fallback()
            return False
        return True

    def set_skin(self, skin):
        """Retint live glass for a theme change; the flat panel takes the skin through its palette."""
        if skin == self.skin:
            return False
        self.skin = skin
        if self.catcher is None:
            return False
        try:
            self.tint()
            self.sync()
        except (OSError, AttributeError, ValueError):
            self._fallback()
            return False
        return True

    @property
    def effective_opacity(self):
        if self.focused or self.opacity >= 100:
            return self.opacity
        return max(0, round(self.opacity * 0.42))

    def set_focused(self, focused):
        """Darker/richer glass when focused; clearer Dock-like translucency when clicked off or pinned."""
        focused = bool(focused)
        if focused == self.focused:
            return False
        self.focused = focused
        if self.catcher is None:
            return False
        try:
            self.tint()
            self.sync()
        except (OSError, AttributeError, ValueError):
            self._fallback()
            return False
        return True

    def tint(self):
        layers = opacity_layers(self.mode, self.effective_opacity)
        color = _abgr(tint_colour(self.mode, self.skin), layers.tint)
        if not self.api.accent(self.hwnd, _ACRYLIC if layers.panel_acrylic else 0,
                               color if layers.panel_acrylic else 0):
            raise OSError("Windows refused the panel accent")
        self.shade(layers.glass or layers.shade, glass_color=color if layers.glass else None)
        self.update_rim(None)

    def update_rim(self, color):
        border = w.DWORD(_abgr(color, 0) if color else 0xFFFFFFFE)  # DWMWA_COLOR_NONE
        self.api.dwm_attribute(self.hwnd, 34, c.byref(border), c.sizeof(border))

    def shade(self, alpha, *, glass_color=None):
        """Fade the underlay, which carries either the clear acrylic or the solid tint."""
        api, underlay = self.api, self.underlay
        glass = glass_color is not None
        if underlay is not None and (not alpha or self.underlay_mode != self.mode or not api.is_window(underlay)):
            if api.is_window(underlay):
                api.destroy(underlay)
            self.underlay = self.underlay_mode = underlay = None
        if not alpha:
            return
        if underlay is None:
            mode = self.mode
            if mode not in _underlay_classes:
                proc = _WNDPROC(_underlay_proc)
                spec = _WindowClass(c.sizeof(_WindowClass), 0, proc, 0, 0, api.module(None), None, None,
                                    api.brush(int.from_bytes(bytes.fromhex(KEYS[mode][1:]), "little")), None,
                                    f"{_UNDERLAY_CLASS}-{mode}", None)
                atom = api.register(c.byref(spec))
                if not atom and c.get_last_error() != 1410:  # ERROR_CLASS_ALREADY_EXISTS
                    raise c.WinError(c.get_last_error())
                _underlay_classes[mode] = (atom, proc)
            underlay = api.create(_EX_UNDERLAY, f"{_UNDERLAY_CLASS}-{mode}", "Hearwire glass tint", _WS_POPUP,
                                  0, 0, 0, 0, None, None, api.module(None), None)
            if not underlay:
                raise c.WinError(c.get_last_error())
            self.underlay, self.underlay_mode = underlay, mode
            self.underlay_glass = False
            corners = c.c_int(2)  # DWMWCP_ROUND, like the panel; a square tint would show at its corners.
            api.dwm_attribute(underlay, 33, c.byref(corners), c.sizeof(corners))
        # Key out the brush when DWM draws acrylic. The fade applies to that
        # window alone, leaving the foreground and input window independent.
        key = _abgr(KEYS[self.mode], 0) if glass else 0
        if not api.layered(underlay, key, alpha, 3 if glass else 2):  # LWA_ALPHA | LWA_COLORKEY for glass
            raise c.WinError(c.get_last_error())
        if glass != self.underlay_glass:
            if not api.accent(underlay, _ACRYLIC if glass else 0, glass_color or 0):
                raise OSError("Windows refused the glass underlay")
            self.underlay_glass = glass

    def sync_underlay(self):
        """Keep the underlay beneath the panel at its bounds, also while a pinned panel passes input through."""
        api, hwnd, underlay = self.api, self.hwnd, self.underlay
        if underlay is None or not hwnd:
            return
        flags = _SWP["noactivate"] | _SWP["noownerzorder"]
        if not api.visible(hwnd) or api.iconic(hwnd):
            if api.visible(underlay):
                if not api.setpos(underlay, None, 0, 0, 0, 0, flags | _SWP["nosize"] | _SWP["nomove"]
                                  | _SWP["nozorder"] | _SWP["hide"]):
                    raise OSError("Windows could not hide the backdrop underlay")
            return
        rect = w.RECT()
        if not api.rect(hwnd, c.byref(rect)):
            raise OSError("Windows could not locate the backdrop")
        topmost = bool(api.style(hwnd, -20) & _WS_EX_TOPMOST)
        if bool(api.style(underlay, -20) & _WS_EX_TOPMOST) != topmost:
            if not api.setpos(underlay, w.HWND(-1 if topmost else -2), 0, 0, 0, 0,
                              flags | _SWP["nosize"] | _SWP["nomove"]):
                raise OSError("Windows could not change the backdrop underlay's z-order")
        if not api.setpos(underlay, hwnd, rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top,
                          flags | _SWP["show"]):
            raise OSError("Windows could not place the backdrop underlay")

    # Native z-order: the catcher follows the panel, one step beneath it.
    def sync(self):
        self.sync_underlay()
        api, hwnd, catcher = self.api, self.hwnd, self.catcher
        if catcher is None or not hwnd:
            return False
        if self.effective_opacity < OPACITY_DEFAULT:
            strength = round(SHADOW_PEAK * (1 - self.effective_opacity / OPACITY_DEFAULT))
            self.shadow.paint(hwnd, (strength,), self.mode)
        else:
            self.shadow.close()
        flags = _SWP["noactivate"] | _SWP["noownerzorder"]
        if self.passthrough or not api.visible(hwnd) or api.iconic(hwnd):
            if api.visible(catcher):
                if not api.setpos(catcher, None, 0, 0, 0, 0, flags | _SWP["nosize"] | _SWP["nomove"]
                                  | _SWP["nozorder"] | _SWP["hide"]):
                    raise OSError("Windows could not hide the backdrop input window")
            return False
        rect = w.RECT()
        if not api.rect(hwnd, c.byref(rect)):
            raise OSError("Windows could not locate the backdrop input window")
        topmost = bool(api.style(hwnd, -20) & _WS_EX_TOPMOST)
        if bool(api.style(catcher, -20) & _WS_EX_TOPMOST) != topmost:
            # Move between the topmost and normal bands before taking the slot beneath the panel.
            if not api.setpos(catcher, w.HWND(-1 if topmost else -2), 0, 0, 0, 0,
                              flags | _SWP["nosize"] | _SWP["nomove"]):
                raise OSError("Windows could not change the backdrop input window's z-order")
        if not api.setpos(catcher, hwnd, rect.left, rect.top, rect.right - rect.left,
                          rect.bottom - rect.top, flags | _SWP["show"]):
            raise OSError("Windows could not place the backdrop input window")
        return True

    def _owner_proc(self, hwnd, message, wparam, lparam, _subclass_id, _data):
        api = self.api
        if message == _WM_NCDESTROY:
            result = api.default_subclass(hwnd, message, wparam, lparam)
            try:
                api.unsubclass(hwnd, self._subclass_proc, _SUBCLASS_ID)
                self.subclassed = False
                self.window = None  # Tk is destroying it; never touch its attributes again.
                self.detach()
            except Exception:
                pass
            return result
        result = api.default_subclass(hwnd, message, wparam, lparam)
        if message in (_WM_WINDOWPOSCHANGED, _WM_SHOWWINDOW):
            try:
                self.sync()
                if (notify := getattr(self, "on_position", None)) and self.defer:
                    notify()
            except (OSError, AttributeError, ValueError):
                # Tk must be restored outside the native window procedure.
                if self.defer is not None:
                    self.defer(self._detach_if_current, hwnd, self.underlay)
            except Exception:
                pass  # A window procedure cannot propagate an exception to Win32.
        return result

    def _detach_if_current(self, hwnd, underlay):
        if self.hwnd == hwnd and self.underlay == underlay:
            self._fallback()

    # Input forwarding from the catcher to Tk.
    def target(self, screen):
        """The deepest visible Tk child of the panel at `screen`, or the panel itself.

        ChildWindowFromPointEx honours the colour key and finds nothing over the
        glass, so walk the child windows by geometry, topmost sibling first.
        """
        api, window = self.api, self.hwnd
        rect = w.RECT()
        for _ in range(64):
            child = api.neighbor(window, 5)  # GW_CHILD
            found = None
            for _ in range(4096):
                if not child:
                    break
                if (api.visible(child) and api.rect(child, c.byref(rect))
                        and rect.left <= screen.x < rect.right and rect.top <= screen.y < rect.bottom):
                    found = child
                    break
                child = api.neighbor(child, 2)  # GW_HWNDNEXT
            if found is None:
                return window
            window = found
        return window

    def wheel(self, target, screen, message, wparam):
        """Tk routes wheel input by WindowFromPoint, which finds the catcher; queue it for Tk instead.

        This runs inside the catcher's window procedure, which Tcl's notifier
        dispatches from within `dooneevent`. Any tkinter call here clears
        _tkinter's saved thread state for that outer `dooneevent`, and its next
        Python binding then aborts the process in PyEval_RestoreThread. Read the
        native state now; generate the Tk event after `dooneevent` returns.
        """
        window, defer = self.window, self.defer
        if window is None or defer is None:
            return
        local = w.POINT(screen.x, screen.y)
        self.api.to_client(target, c.byref(local))
        delta = c.c_short((wparam >> 16) & 0xFFFF).value
        keys = wparam & 0xFFFF
        state = (1 if keys & 0x0004 or message == 0x020E else 0) | (4 if keys & 0x0008 else 0)  # Shift, Control
        defer(self.generate_wheel, window, int(target), local.x, local.y, screen.x, screen.y, delta, state)

    def generate_wheel(self, window, target, x, y, root_x, root_y, delta, state):
        """Deliver forwarded wheel input to the Tk widget under the pointer. Never from a window procedure."""
        if window is not self.window:
            return  # The panel closed or changed since the wheel arrived.
        try:
            path = window.tk.call("winfo", "pathname", "-displayof", str(window), hex(target))
            window.tk.call("event", "generate", path, "<MouseWheel>", "-delta", delta, "-state", state,
                           "-x", x, "-y", y, "-rootx", root_x, "-rooty", root_y, "-when", "tail")
        except Exception:  # Not a Tk window, e.g. a native child, or the widget is already gone.
            return

    def release_press(self):
        pressed, self.pressed = self.pressed, None
        if pressed is not None and self.api is not None and self.api.captured() == self.catcher:
            self.api.release()

    def _input(self, hwnd, message, wparam, lparam):
        api = self.api
        if message == _WM_NCHITTEST:
            return 1  # HTCLIENT
        if message == _WM_MOUSEACTIVATE:
            return 3  # MA_NOACTIVATE: the panel, not the catcher, takes activation.
        if message == _WM_SETCURSOR:
            return 1  # Tk sets the cursor for the forwarded pointer motion.
        if message == _WM_ERASEBKGND:
            return 1
        if message == _WM_CAPTURECHANGED:
            self.pressed = None
            return 0
        if not (_WM_MOUSEFIRST <= message <= _WM_MOUSELAST) or not self.hwnd:
            return None
        if message in _WHEELS:
            screen = _point(lparam)
        else:
            screen = _point(lparam)
            api.to_screen(hwnd, c.byref(screen))
        if message in _DOWNS:
            if (not api.style(self.hwnd, -20) & _WS_EX_NOACTIVATE
                    and api.foreground() != self.hwnd):
                api.set_foreground(self.hwnd)  # A click on the panel's glass activates the panel.
            self.pressed = self.target(screen)
            api.capture(hwnd)
            target = self.pressed
        elif self.pressed is not None:
            target = self.pressed
        else:
            target = self.target(screen)
        if not api.is_window(target):
            self.release_press()
            return 0
        if message in _WHEELS:
            self.wheel(target, screen, message, wparam)
        else:
            local = w.POINT(screen.x, screen.y)
            api.to_client(target, c.byref(local))
            api.send(target, message, wparam, _lparam(local))
        if message in _UPS and not wparam & _BUTTONS:
            self.release_press()
        return 0
