"""Pinned-panel input for the Windows tray panel. UI-thread only; Tk is never imported here.

A pinned Home panel stays on top and passes the user's mouse input through to
whatever lies beneath it: its top-level carries WS_EX_LAYERED | WS_EX_TRANSPARENT,
so Windows' hit testing skips the panel and every Tk child inside it. The glass
input catcher is hidden for as long as that lasts.

The pin is the one exception. While the window tools are showing, a separate
hotspot window sits exactly over the Tk pin: an owned, nearly invisible (alpha
1/255), never-activated tool window. It takes the click itself, so one click
pins or unpins without consuming the click for activation and without taking
focus from the app the user is working in. The hotspot covers the pin in both
states, because the same click on an inactive unpinned panel would otherwise
activate it.

A second hotspot of the same kind covers Bella's visible face while the pinned
panel passes input through, so the portrait stays a Talk target: button-down
starts the same gesture a Tk press does and button-up ends it (a quick click
leaves the microphone listening, a hold stops on release). Once capture starts
the panel takes input back, and the face hotspot steps aside after the button
comes up, so the next tap reaches the Tk face and finishes through the usual
review.

Mute and Skip keep hotspots of the same kind while the pinned panel passes input
through (Mac Build 37 parity), so they stay one click away without unpinning; a
click on one invokes its Tk control exactly once. Nothing else in the pinned panel
takes input: the portrait, captions, status and edges still pass clicks through.

Click-through windows receive no pointer messages, so hover over the panel is
read by polling the cursor position on the UI thread while the panel is on
screen. No global mouse hook is installed. The poll also re-applies the native
styles that Tk rewrites from its own cached copy (for example `-toolwindow`).

Settings, review, voice capture, notices, sheets, menus and the passive
review panel always keep normal input; only the plain pinned Home passes
clicks through. Keyboard access is unchanged: the tray icon opens and focuses
the panel, Tab reaches the pin, and Escape hides the panel.
"""
import ctypes as c
import functools
import os
import time
from ctypes import wintypes as w

POLL_MS = 90
HINT_SECONDS = 4.0  # A pinned panel shows its pin this long after it appears.

_GA_ROOT = 2
_GWL_EXSTYLE = -20
_WS_POPUP = 0x80000000
_WS_EX_TOPMOST = 0x00000008
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_LAYERED = 0x00080000
_WS_EX_NOACTIVATE = 0x08000000
_EX_HOTSPOT = _WS_EX_LAYERED | _WS_EX_TOOLWINDOW | _WS_EX_NOACTIVATE
_LWA_ALPHA = 2
_SWP_NOSIZE, _SWP_NOMOVE, _SWP_NOZORDER, _SWP_NOACTIVATE = 0x1, 0x2, 0x4, 0x10
_SWP_SHOWWINDOW, _SWP_HIDEWINDOW, _SWP_NOOWNERZORDER = 0x40, 0x80, 0x200
_GW_HWNDPREV = 3
_DWMWA_CLOAKED = 14

_WM_NCDESTROY = 0x0082
_WM_NCHITTEST = 0x0084
_WM_SETCURSOR = 0x0020
_WM_MOUSEACTIVATE = 0x0021
_WM_ERASEBKGND = 0x0014
_WM_CAPTURECHANGED = 0x0215
_WM_MOUSEMOVE = 0x0200
_WM_LBUTTONDOWN, _WM_LBUTTONUP = 0x0201, 0x0202
_WM_MOUSELEAVE = 0x02A3
_TME_LEAVE = 0x2
_CLASS = "HearwirePinHotspot"
_IDC_ARROW, _IDC_HAND = 32512, 32649
FACE_SOURCE = "portrait"  # The Talk gesture source for a press on the face hotspot.
ACTION_KINDS = ("mute", "skip")  # Output controls that stay clickable on a pinned panel, in grid order.
_TITLES = {"pin": "Pin panel", "face": "Tap to talk", "mute": "Mute", "skip": "Skip"}


class _TrackMouse(c.Structure):
    _fields_ = [("size", w.DWORD), ("flags", w.DWORD), ("window", w.HWND), ("hover", w.DWORD)]


# Allow the shared tray controller to import on other platforms without loading native APIs.
_WNDPROC = getattr(c, "WINFUNCTYPE", c.CFUNCTYPE)(c.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)


class _WindowClass(c.Structure):
    _fields_ = [("size", w.UINT), ("style", w.UINT), ("proc", _WNDPROC), ("class_extra", c.c_int),
                ("window_extra", c.c_int), ("instance", w.HINSTANCE), ("icon", w.HICON),
                ("cursor", w.HANDLE), ("background", w.HBRUSH), ("menu", w.LPCWSTR),
                ("name", w.LPCWSTR), ("small_icon", w.HICON)]


class _API:
    def __init__(self):
        user = c.WinDLL("user32", use_last_error=True)
        kernel = c.WinDLL("kernel32", use_last_error=True)
        dwm = c.WinDLL("dwmapi")

        def bind(dll, name, result, *arguments):
            fn = dll[name]
            fn.argtypes, fn.restype = arguments, result
            return fn

        self.ancestor = bind(user, "GetAncestor", w.HWND, w.HWND, w.UINT)
        self.module = bind(kernel, "GetModuleHandleW", w.HMODULE, w.LPCWSTR)
        self.register = bind(user, "RegisterClassExW", w.ATOM, c.POINTER(_WindowClass))
        self.create = bind(user, "CreateWindowExW", w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD,
                           c.c_int, c.c_int, c.c_int, c.c_int, w.HWND, w.HMENU, w.HINSTANCE, c.c_void_p)
        self.destroy = bind(user, "DestroyWindow", w.BOOL, w.HWND)
        self.is_window = bind(user, "IsWindow", w.BOOL, w.HWND)
        self.visible = bind(user, "IsWindowVisible", w.BOOL, w.HWND)
        self.iconic = bind(user, "IsIconic", w.BOOL, w.HWND)
        self.layered = bind(user, "SetLayeredWindowAttributes", w.BOOL, w.HWND, w.COLORREF, w.BYTE, w.DWORD)
        self.setpos = bind(user, "SetWindowPos", w.BOOL, w.HWND, w.HWND, c.c_int, c.c_int, c.c_int,
                           c.c_int, w.UINT)
        self.rect = bind(user, "GetWindowRect", w.BOOL, w.HWND, c.POINTER(w.RECT))
        self.style = bind(user, "GetWindowLongW", w.LONG, w.HWND, c.c_int)
        self.set_style = bind(user, "SetWindowLongW", w.LONG, w.HWND, c.c_int, w.LONG)
        self.neighbor = bind(user, "GetWindow", w.HWND, w.HWND, w.UINT)
        self.cursor_pos = bind(user, "GetCursorPos", w.BOOL, c.POINTER(w.POINT))
        self.capture = bind(user, "SetCapture", w.HWND, w.HWND)
        self.release = bind(user, "ReleaseCapture", w.BOOL)
        self.captured = bind(user, "GetCapture", w.HWND)
        self.message_time = bind(user, "GetMessageTime", w.DWORD)
        self.track = bind(user, "TrackMouseEvent", w.BOOL, c.POINTER(_TrackMouse))
        self.set_text = bind(user, "SetWindowTextW", w.BOOL, w.HWND, w.LPCWSTR)
        self.load_cursor = bind(user, "LoadCursorW", w.HANDLE, w.HINSTANCE, c.c_void_p)
        self.set_cursor = bind(user, "SetCursor", w.HANDLE, w.HANDLE)
        self.attribute = bind(dwm, "DwmGetWindowAttribute", c.c_long, w.HWND, w.DWORD, c.c_void_p, w.DWORD)

    def cloaked(self, hwnd):
        value = w.DWORD()
        return self.attribute(hwnd, _DWMWA_CLOAKED, c.byref(value), c.sizeof(value)) == 0 and bool(value.value)


@functools.cache
def _default_proc():
    proc = c.WinDLL("user32").DefWindowProcW
    proc.argtypes, proc.restype = (w.HWND, w.UINT, w.WPARAM, w.LPARAM), c.c_ssize_t
    return proc


_registered = None  # (atom, WNDPROC), kept for the process.
_live = {}  # hotspot HWND -> PinLayer


def _hotspot_proc(hwnd, message, wparam, lparam):
    layer = _live.get(hwnd)
    try:
        if message == _WM_NCDESTROY:
            _live.pop(hwnd, None)
            if layer is not None:
                layer.forget(hwnd)
        elif layer is not None:
            result = layer._input(hwnd, message, wparam, lparam)
            if result is not None:
                return result
    except Exception:  # A Win32 callback must never unwind into DispatchMessage.
        pass
    return _default_proc()(hwnd, message, wparam, lparam)


def _signed(value):
    value &= 0xFFFF
    return value - 0x10000 if value & 0x8000 else value


class _Spot:
    """One never-activated input window over a visible Tk control: the pin or the face."""

    def __init__(self, kind):
        self.kind = kind
        self.hwnd = self.covering = self.presentation = None
        self.hovering = self.pressed = self.tracking = False


class PinLayer:
    """Click-through for a pinned Home panel, its pin and face hotspots and the hover poll. Inert off Windows."""

    def __init__(self, tray, api=None):
        self.tray = tray
        self.api = api
        self.pin, self.face = _Spot("pin"), _Spot("face")
        self.actions = tuple(_Spot(kind) for kind in ACTION_KINDS)
        self.owner = None
        self.through = None  # The panel HWND currently passing input through.
        self.added_layered = False
        self.inside = None
        self.timer = None
        self.queued = False
        self.closed = False
        self.failed = False

    # The pin hotspot keeps its original names.
    hotspot = property(lambda self: self.pin.hwnd, lambda self, value: setattr(self.pin, "hwnd", value))
    covering = property(lambda self: self.pin.covering, lambda self, value: setattr(self.pin, "covering", value))
    hovering = property(lambda self: self.pin.hovering)
    pressed = property(lambda self: self.pin.pressed)

    @property
    def face_hotspot(self):
        return self.face.hwnd

    @property
    def action_hotspots(self):
        return tuple(spot.hwnd for spot in self.actions)

    def spots(self):
        return (self.pin, self.face, *self.actions)

    def spot(self, hwnd):
        return next((spot for spot in self.spots() if spot.hwnd is not None and spot.hwnd == hwnd), None)

    def forget(self, hwnd):
        spot = self.spot(hwnd)
        if spot is not None:
            spot.hwnd = spot.covering = None
            spot.pressed = spot.hovering = spot.tracking = False

    # Native plumbing --------------------------------------------------
    def native(self):
        if self.failed or self.closed or os.name != "nt":
            return None
        if self.api is None:
            try:
                self.api = _API()
            except (OSError, AttributeError):
                self.failed = True
                return None
        return self.api

    def panel_hwnd(self):
        api, popup = self.native(), self.tray.popup
        if api is None or popup is None:
            return None
        try:
            hwnd = api.ancestor(popup.winfo_id(), _GA_ROOT)
        except Exception:
            return None
        return hwnd or None

    # Policy ------------------------------------------------------------
    def wanted(self):
        """True when the pinned panel should pass mouse input through."""
        tray = self.tray
        pages = tray.pages
        if not tray.pinned or tray.popup is None or pages is None or tray.closed:
            return False
        if tray.presenting or tray.restyling or tray.passive or tray.menu_open:
            return False
        if tray.choice_overlay is not None or tray.compact_drag is not None:
            return False
        if pages.current is not pages.home or pages.sheet is not None or pages.notice is not None:
            return False
        try:
            if tray.popup.state() != "normal" or tray.protected():
                return False
        except Exception:
            return False
        return True

    @property
    def passing(self):
        return self.through is not None

    def hovered(self):
        """The poll's view of the pointer, used while Tk cannot see it."""
        return bool(self.inside) and self.passing

    # Reconciliation ----------------------------------------------------
    def refresh(self, *_):
        """Bring the native state in line with the tray. Safe to call at any time."""
        if self.closed:
            return
        hwnd = self.panel_hwnd()
        want = hwnd is not None and self.wanted()
        self.apply_through(hwnd if want else None)
        if hwnd is not None:
            inside = self.pointer_inside(hwnd)
            if inside != self.inside:
                self.inside = inside
                self.tray.pointer_hover(inside)
        else:
            self.inside = None
        self.place_hotspot()
        self.schedule()

    def schedule(self):
        tray = self.tray
        if self.timer is not None or self.closed or tray.popup is None or self.native() is None:
            return
        if getattr(getattr(tray.root, "theme", None), "low_resource", False) is True and not self.through:
            return
        self.timer = tray.root.after(POLL_MS, self._tick)

    def _tick(self):
        self.timer = None
        try:
            self.refresh()
        except Exception as exc:
            report = getattr(self.tray.root, "report_error", None)
            if report is not None:
                report("pin-layer", exc)
        finally:
            self.schedule()  # One failed pass must never end hover detection for good.

    def apply_through(self, hwnd):
        api = self.native()
        if api is None:
            return
        if self.through is not None and self.through != hwnd:
            self.restore(self.through)
        backdrop = getattr(getattr(self.tray.root, "theme", None), "backdrop", None)
        if backdrop is not None and hasattr(backdrop, "set_passthrough"):
            backdrop.set_passthrough(hwnd is not None)
        if hwnd is None:
            return
        style = api.style(hwnd, _GWL_EXSTYLE)
        wanted = style | _WS_EX_LAYERED | _WS_EX_TRANSPARENT
        if wanted != style:
            if not style & _WS_EX_LAYERED:
                # Tk keeps an opaque window unlayered; an opaque alpha keeps it drawn exactly the same.
                api.set_style(hwnd, _GWL_EXSTYLE, wanted)
                api.layered(hwnd, 0, 255, _LWA_ALPHA)
                self.added_layered = True
            else:
                api.set_style(hwnd, _GWL_EXSTYLE, wanted)
        self.through = hwnd

    def restore(self, hwnd):
        api = self.api
        self.through = None
        if api is None or not hwnd or not api.is_window(hwnd):
            self.added_layered = False
            return
        style = api.style(hwnd, _GWL_EXSTYLE)
        wanted = style & ~_WS_EX_TRANSPARENT
        if self.added_layered and not self.tk_layered():
            wanted &= ~_WS_EX_LAYERED
        self.added_layered = False
        if wanted != style:
            api.set_style(hwnd, _GWL_EXSTYLE, wanted)
            api.setpos(hwnd, None, 0, 0, 0, 0, _SWP_NOSIZE | _SWP_NOMOVE | _SWP_NOZORDER | _SWP_NOACTIVATE | 0x20)

    def tk_layered(self):
        """Whether Tk itself layers the panel (colour key or alpha), so the style must stay."""
        window = self.tray.panel
        try:
            return bool(str(window.attributes("-transparentcolor"))) or float(window.attributes("-alpha")) < 1
        except Exception:
            return True

    def pointer_inside(self, hwnd):
        api = self.api
        point, rect = w.POINT(), w.RECT()
        if not (api.cursor_pos(c.byref(point)) and api.visible(hwnd) and not api.iconic(hwnd)
                and api.rect(hwnd, c.byref(rect))):
            return False
        if not (rect.left <= point.x < rect.right and rect.top <= point.y < rect.bottom):
            return False
        return not self.covered(hwnd, point)

    def covered(self, hwnd, point):
        """Whether another visible window above the panel lies under `point`."""
        api, rect = self.api, w.RECT()
        ours = {spot.hwnd for spot in self.spots()}
        window = api.neighbor(hwnd, _GW_HWNDPREV)
        for _ in range(4096):
            if not window:
                return False
            if (window not in ours and api.visible(window) and not api.iconic(window)
                    and api.rect(window, c.byref(rect))
                    and rect.left <= point.x < rect.right and rect.top <= point.y < rect.bottom):
                style = api.style(window, _GWL_EXSTYLE)
                passes = style & _WS_EX_TRANSPARENT and style & _WS_EX_LAYERED
                if not passes and not api.cloaked(window):
                    return True
            window = api.neighbor(window, _GW_HWNDPREV)
        return False

    # The pin hotspot ---------------------------------------------------
    def pin_widget(self):
        tray = self.tray
        pages = tray.pages
        if tray.popup is None or pages is None or pages.current is not pages.home or pages.sheet is not None:
            return None
        if tray.presenting or tray.restyling or tray.compact_drag is not None or tray.menu_open:
            return None
        bar = getattr(pages.home, "window_tools", None)
        pin = getattr(bar, "pin", None)
        try:
            if pin is None or not pin.winfo_exists():
                return None
            if not pin.winfo_viewable():
                return None
        except Exception:
            return None
        return pin

    def queue_hotspot(self, rounds=4):
        """Place the hotspot once Tk has laid out a change, outside the event that caused it.

        A revealed bar maps its pin over more than one idle pass (place, then pack), so a
        pin that is about to appear is retried for a few passes; the poll covers the rest.
        """
        if not self.queued and not self.closed:
            self.queued = True
            self.tray.root.after_idle(self._queued_hotspot, rounds)

    def _queued_hotspot(self, rounds):
        self.queued = False
        self.place_hotspot()
        bar = getattr(getattr(self.tray.pages, "home", None), "window_tools", None)
        try:
            pending = self.covering is None and bar is not None and bar.winfo_exists() and bar.winfo_manager()
        except Exception:
            pending = False
        if pending and rounds > 1:
            self.queue_hotspot(rounds - 1)

    def face_widget(self):
        """True phase-through Pin-only mode: while pinned, only Pin intercepts clicks; Bella's face phases through."""
        return None

    def action_widgets(self):
        """Mute and Skip while the pinned Home passes input through; None for each one not shown.

        Disabled controls keep their hotspot so the hit region stays stable; a click on
        one does nothing, as on the Tk control itself.
        """
        none = (None,) * len(ACTION_KINDS)
        tray = self.tray
        pages = tray.pages
        if self.through is None or tray.popup is None or pages is None:
            return none
        if pages.current is not pages.home or pages.sheet is not None or pages.notice is not None:
            return none
        if tray.presenting or tray.restyling or tray.compact_drag is not None or tray.menu_open:
            return none
        controls = tuple(getattr(pages.home, "pinned_actions", ()) or ())
        shown = []
        for index in range(len(ACTION_KINDS)):
            widget = controls[index] if index < len(controls) else None
            try:
                if widget is None or not widget.winfo_exists() or not widget.winfo_viewable():
                    widget = None
            except Exception:
                widget = None
            shown.append(widget)
        return tuple(shown)

    def place_hotspot(self):
        api = self.native()
        if api is None:
            return
        self.place(self.pin, self.pin_widget())
        if not self.face.pressed:  # A held face keeps its window until the button comes up.
            self.place(self.face, self.face_widget())
        for spot, widget in zip(self.actions, self.action_widgets()):
            if not spot.pressed:  # A pressed action keeps its window until the button comes up.
                self.place(spot, widget)

    def place(self, spot, widget):
        api = self.api
        owner = self.panel_hwnd() if widget is not None else None
        rect = w.RECT()
        if widget is None or owner is None or not api.rect(widget.winfo_id(), c.byref(rect)) \
                or rect.right <= rect.left or rect.bottom <= rect.top:
            self.hide_hotspot(spot)
            return
        if self.owner is not None and self.owner != owner:
            self.destroy_hotspot()
        if spot.hwnd is None and not self.create_hotspot(owner, spot):
            return
        if spot.covering is not widget:
            self.end_hover(spot)
            spot.covering = widget
        if spot is self.pin:
            title = "Unpin panel" if self.tray.pinned else "Pin panel"
        else:
            title = str(getattr(widget, "accessible_name", "") or _TITLES[spot.kind])
        topmost = bool(api.style(owner, _GWL_EXSTYLE) & _WS_EX_TOPMOST)
        bounds = rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top
        presentation = title, bounds, topmost
        # Repositioning an unchanged hotspot can produce a fresh Tk Enter event
        # underneath it, which queues another hotspot placement.
        if spot.presentation == presentation and api.visible(spot.hwnd):
            return
        api.set_text(spot.hwnd, title)
        flags = _SWP_NOACTIVATE | _SWP_SHOWWINDOW | _SWP_NOOWNERZORDER
        if api.setpos(spot.hwnd, w.HWND(-1 if topmost else 0), *bounds, flags):
            spot.presentation = presentation

    def create_hotspot(self, owner, spot=None):
        global _registered
        api, spot = self.api, spot or self.pin
        try:
            if _registered is None:
                proc = _WNDPROC(_hotspot_proc)
                spec = _WindowClass(c.sizeof(_WindowClass), 0, proc, 0, 0, api.module(None), None,
                                    None, None, None, _CLASS, None)
                atom = api.register(c.byref(spec))
                if not atom and c.get_last_error() != 1410:  # ERROR_CLASS_ALREADY_EXISTS
                    raise c.WinError(c.get_last_error())
                _registered = (atom, proc)
            hotspot = api.create(_EX_HOTSPOT, _CLASS, _TITLES[spot.kind],
                                 _WS_POPUP, 0, 0, 0, 0, owner, None, api.module(None), None)
            if not hotspot:
                raise c.WinError(c.get_last_error())
            _live[hotspot] = self
            spot.hwnd, self.owner = hotspot, owner
            # Alpha 1/255 keeps the hotspot hit-testable while the Tk control beneath shows through.
            if not api.layered(hotspot, 0, 1, _LWA_ALPHA):
                raise c.WinError(c.get_last_error())
            return True
        except OSError as exc:
            self.destroy_hotspot()
            self.failed = True
            report = getattr(self.tray.root, "report_error", None)
            if report is not None:
                report("pin-hotspot", exc)
            return False

    def hide_hotspot(self, spot=None):
        spot = spot or self.pin
        self.end_hover(spot)
        spot.covering = spot.presentation = None
        api, hotspot = self.api, spot.hwnd
        if api is not None and hotspot is not None and api.visible(hotspot):
            api.setpos(hotspot, None, 0, 0, 0, 0, _SWP_NOSIZE | _SWP_NOMOVE | _SWP_NOZORDER
                       | _SWP_NOACTIVATE | _SWP_HIDEWINDOW)

    def destroy_hotspot(self):
        for spot in self.spots():
            self.end_hover(spot)
            hotspot, spot.hwnd, spot.covering, spot.presentation = spot.hwnd, None, None, None
            if hotspot is not None:
                _live.pop(hotspot, None)
                if self.api is not None and self.api.is_window(hotspot):
                    self.api.destroy(hotspot)
        self.owner = None

    def end_hover(self, spot=None):
        spot = spot or self.pin
        widget, hovering, pressed = spot.covering, spot.hovering, spot.pressed
        spot.hovering = spot.pressed = spot.tracking = False
        if self.api is not None and spot.hwnd is not None and self.api.captured() == spot.hwnd:
            self.api.release()
        if widget is not None and (hovering or pressed):
            self.tray.root.after_idle(self.show_hover, widget, False, False)
        if pressed and spot is self.face:
            # The window went away mid-press: end the gesture exactly as a release would.
            self.tray.root.after_idle(self.face_up, widget)

    @staticmethod
    def target(widget):
        """The control whose look follows the pointer: the face itself, or the Talk button it drives."""
        return getattr(widget, "talk_control", None) or widget

    def show_hover(self, widget, hovering, pressed):
        """Mirror a hotspot's pointer state on its Tk control: hover plate, pressed look and tooltip."""
        try:
            if not widget.winfo_exists():
                return
            control = self.target(widget)
            if control.winfo_exists() and hasattr(control, "state"):
                control.state(["pressed" if pressed else "!pressed"])
                repaint = getattr(control, "repaint_press", None)
                if repaint is not None:
                    repaint()
            if hovering:  # The hotspot lies exactly over the control.
                x = widget.winfo_rootx() + widget.winfo_width() // 2
                y = widget.winfo_rooty() + widget.winfo_height() // 2
            else:  # Wherever the pointer went decides whether the window is still hovered.
                point = w.POINT()
                if self.api is not None:
                    self.api.cursor_pos(c.byref(point))
                x, y = point.x, point.y
            widget.event_generate("<Enter>" if hovering else "<Leave>", rootx=x, rooty=y)
        except Exception:
            pass

    def _input(self, hwnd, message, wparam, lparam):
        api = self.api
        spot = self.spot(hwnd)
        if spot is None:
            return None
        if message == _WM_NCHITTEST:
            return 1  # HTCLIENT
        if message == _WM_MOUSEACTIVATE:
            return 3  # MA_NOACTIVATE: the click still arrives, and focus stays where the user left it.
        if message == _WM_SETCURSOR:
            api.set_cursor(api.load_cursor(None, c.c_void_p(_IDC_HAND if spot is self.face else _IDC_ARROW)))
            return 1
        if message == _WM_ERASEBKGND:
            return 1
        widget = spot.covering
        if message == _WM_MOUSEMOVE:
            if not spot.tracking:
                spot.tracking = bool(api.track(c.byref(_TrackMouse(c.sizeof(_TrackMouse), _TME_LEAVE, hwnd, 0))))
            if not spot.hovering:
                spot.hovering = True
                if widget is not None:
                    self.tray.root.after_idle(self.show_hover, widget, True, spot.pressed)
            return 0
        if message == _WM_MOUSELEAVE:
            spot.tracking = False
            if spot.hovering:
                spot.hovering = False
                if widget is not None:
                    self.tray.root.after_idle(self.show_hover, widget, False, spot.pressed)
            self.tray.root.after_idle(self.refresh)
            return 0
        if message == _WM_LBUTTONDOWN:
            if spot.pressed:
                return 0
            spot.pressed = True
            event_tick = api.message_time() if spot is self.face else None
            api.capture(hwnd)
            if widget is not None:
                if spot is self.face:
                    self.tray.root.after_idle(self.face_down, widget, event_tick)
                else:
                    self.tray.root.after_idle(self.show_hover, widget, True, True)
            return 0
        if message == _WM_LBUTTONUP:
            event_tick = api.message_time() if spot is self.face else None
            pressed, spot.pressed = spot.pressed, False
            if api.captured() == hwnd:
                api.release()
            if spot is self.face:
                if pressed:  # Released anywhere: a hold ends wherever the pointer is, as on the Tk face.
                    self.tray.root.after_idle(self.face_up, widget, event_tick)
                    self.tray.root.after_idle(self.refresh)
                return 0
            rect = w.RECT()
            x, y = _signed(lparam), _signed(lparam >> 16)
            inside = api.rect(hwnd, c.byref(rect)) and 0 <= x < rect.right - rect.left and 0 <= y < rect.bottom - rect.top
            if pressed and inside and widget is not None:
                self.tray.root.after_idle(self.clicked, widget, spot)
            elif widget is not None and spot is not self.pin:
                self.tray.root.after_idle(self.show_hover, widget, spot.hovering, False)
            return 0
        if message == _WM_CAPTURECHANGED:
            pressed, spot.pressed = spot.pressed, False
            if pressed and spot is self.face:  # Capture lost mid-press: the gesture still ends.
                self.tray.root.after_idle(self.face_up, widget)
                self.tray.root.after_idle(self.refresh)
            return 0
        if 0x0200 <= message <= 0x020E:
            return 0  # Other buttons and the wheel belong to nothing here.
        return None

    def clicked(self, widget, spot=None):
        # The user clicked the visible hotspot; honour it while that same control still exists.
        spot = spot or self.pin
        try:
            alive = widget.winfo_exists()
        except Exception:
            alive = False
        if self.closed or widget is not spot.covering or not alive:
            return
        if spot is self.pin:
            self.tray.toggle_pin(pointer=True)
        else:
            self.invoke_action(widget)

    def invoke_action(self, widget):
        """One click on a pinned Mute or Skip: invoke it once, never while it is disabled."""
        try:
            if widget.instate(["disabled"]):
                return False
            self.show_hover(widget, True, False)
            widget.invoke()
        except Exception:
            return False
        self.queue_hotspot()  # The panel may rebuild the control; cover its successor.
        return True

    def face_down(self, face, event_tick):
        """Button-down on the face hotspot: start the Talk gesture exactly as a Tk press does."""
        if self.closed:
            return
        controller = self.tray.controller
        try:
            control = self.target(face)
            alive = bool(face.winfo_exists() and control.winfo_exists())
            disabled = not alive or control.instate(["disabled"])
        except Exception:
            alive, disabled = False, True
        if disabled:
            # Nothing to start: say why on the panel instead of letting the click vanish.
            if alive:
                controller.portrait_unavailable()
            return
        self.show_hover(face, True, True)
        controller.press_talk(FACE_SOURCE, event_tick=event_tick)

    def face_up(self, face, event_tick=None):
        if self.closed:
            return
        if face is not None:
            self.show_hover(face, self.face.hovering, False)
        self.tray.controller.release_talk(FACE_SOURCE, event_tick=event_tick)

    # Lifetime ----------------------------------------------------------
    def suspend(self):
        """The panel is hiding: return every native change, keep the pin preference."""
        if self.timer is not None:
            try:
                self.tray.root.after_cancel(self.timer)
            except Exception:
                pass
            self.timer = None
        self.destroy_hotspot()
        if self.through is not None:
            self.restore(self.through)
        backdrop = getattr(getattr(self.tray.root, "theme", None), "backdrop", None)
        if backdrop is not None and hasattr(backdrop, "set_passthrough"):
            backdrop.set_passthrough(False)
        self.inside = None

    def close(self):
        if not self.closed:
            self.suspend()
            self.closed = True


def hint_until(now=None):
    return (time.monotonic() if now is None else now) + HINT_SECONDS
