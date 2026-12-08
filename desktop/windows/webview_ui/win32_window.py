"""Native Win32 window chrome for the WebView2 panel, in plain ctypes.

- Frameless, always on top (``HWND_TOPMOST``), Windows 11 rounded corners
  (``DWMWA_WINDOW_CORNER_PREFERENCE``) and a DWM acrylic or mica backdrop
  (``DWMWA_SYSTEMBACKDROP_TYPE``) following the light or dark theme.
- Pinned click-through: while pinned, a light watcher compares the cursor with the
  interactive hotspots the page reports (Mute, Skip, Pin, Portrait). Outside them the
  window carries ``WS_EX_TRANSPARENT`` so clicks fall through to whatever is beneath;
  over a hotspot it drops the flag so the control can be pressed. The watcher only runs
  while pinned and only touches the style when the answer changes.
- A notification-area icon (``Shell_NotifyIconW``): left click shows or hides the panel,
  right click offers Show/Hide, Pin/Unpin and Quit.

Every entry point is a graceful no-op away from Windows, so the bridge and its tests
import and run on Linux. The geometry helpers are pure and tested there.
"""
import math
import sys
import threading
from pathlib import Path

IS_WINDOWS = sys.platform == "win32"

GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_APPWINDOW = 0x00040000
LWA_ALPHA = 0x2
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2
SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER, SWP_NOACTIVATE, SWP_FRAMECHANGED = 0x1, 0x2, 0x4, 0x10, 0x20

DWMWA_USE_IMMERSIVE_DARK_MODE = 20
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWA_BORDER_COLOR = 34
DWMWA_SYSTEMBACKDROP_TYPE = 38
DWMWCP_ROUND = 2
DWMWA_COLOR_NONE = 0xFFFFFFFE
BACKDROPS = {"none": 1, "mica": 2, "acrylic": 3, "tabbed": 4}

WM_NULL = 0x0000
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_SYSCOMMAND = 0x0112
WM_LBUTTONUP = 0x0202
WM_RBUTTONUP = 0x0205
WM_CONTEXTMENU = 0x007B
WM_TRAY = 0x8001  # WM_APP + 1
SC_DRAGMOVE = 0xF012  # SC_MOVE | HTCAPTION

NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP = 0x1, 0x2, 0x4
MF_STRING, MF_SEPARATOR = 0x0, 0x800
TPM_RIGHTBUTTON, TPM_NONOTIFY, TPM_RETURNCMD = 0x2, 0x80, 0x100
IMAGE_ICON, LR_LOADFROMFILE = 1, 0x10
SM_CXSMICON, SM_CYSMICON = 49, 50
IDI_APPLICATION = 32512

MENU_TOGGLE, MENU_PIN, MENU_QUIT = 1, 2, 3
MAX_HOTSPOTS = 32
WATCH_HZ = 30
ICON = Path(__file__).resolve().parents[1] / "Hearwire.ico"


# ---------------------------------------------------------------------------------------- geometry

def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def sanitize_rects(rects):
    """At most MAX_HOTSPOTS ``{x, y, w, h}`` rects with finite numbers and positive sizes.

    Anything else from the page is dropped, never raised: a malformed report must not
    turn the whole pinned window opaque to clicks or crash the watcher."""
    if not isinstance(rects, (list, tuple)):
        return []
    kept = []
    for rect in rects[:MAX_HOTSPOTS]:
        if not isinstance(rect, dict):
            continue
        x, y, w, h = (rect.get(key) for key in ("x", "y", "w", "h"))
        if not all(_finite(v) for v in (x, y, w, h)) or w <= 0 or h <= 0:
            continue
        if max(abs(x), abs(y), w, h) > 100_000:
            continue
        kept.append({"x": float(x), "y": float(y), "w": float(w), "h": float(h)})
    return kept


def scale_rects(rects, scale):
    """CSS pixel rects to physical client pixels at the window's DPI scale (1.0 = 96 DPI)."""
    if not _finite(scale) or scale <= 0:
        scale = 1.0
    return [(r["x"] * scale, r["y"] * scale, (r["x"] + r["w"]) * scale, (r["y"] + r["h"]) * scale)
            for r in rects]


def point_in_rects(x, y, rects):
    """Whether client point (x, y) lies inside any (left, top, right, bottom) rect."""
    return any(left <= x < right and top <= y < bottom for left, top, right, bottom in rects)


def pass_through(pinned, point, rects):
    """Whether the window should ignore the mouse at ``point`` (client px, or None when unknown).

    Unpinned windows always take clicks. Pinned windows take clicks only over a hotspot."""
    if not pinned:
        return False
    if point is None:
        return True
    return not point_in_rects(point[0], point[1], rects)


# ---------------------------------------------------------------------------------------- ctypes

_api = None


def _load():
    """Bind the user32/dwmapi/shell32 calls once, with full 64-bit-safe signatures."""
    global _api
    if _api is not None or not IS_WINDOWS:
        return _api
    import ctypes
    from ctypes import wintypes as w

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    dwm = ctypes.WinDLL("dwmapi")
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    LRESULT = ctypes.c_ssize_t
    LONG_PTR = ctypes.c_ssize_t

    def bind(dll, name, restype, *argtypes):
        fn = getattr(dll, name)
        fn.restype, fn.argtypes = restype, argtypes
        return fn

    class POINT(ctypes.Structure):
        _fields_ = [("x", w.LONG), ("y", w.LONG)]

    class MARGINS(ctypes.Structure):
        _fields_ = [("left", ctypes.c_int), ("right", ctypes.c_int), ("top", ctypes.c_int), ("bottom", ctypes.c_int)]

    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, w.HWND, w.UINT, w.WPARAM, w.LPARAM)

    class WNDCLASSEXW(ctypes.Structure):
        _fields_ = [("cbSize", w.UINT), ("style", w.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                    ("cbWndExtra", ctypes.c_int), ("hInstance", w.HINSTANCE), ("hIcon", w.HICON),
                    ("hCursor", w.HANDLE), ("hbrBackground", w.HBRUSH), ("lpszMenuName", w.LPCWSTR),
                    ("lpszClassName", w.LPCWSTR), ("hIconSm", w.HICON)]

    class GUID(ctypes.Structure):
        _fields_ = [("data1", w.DWORD), ("data2", w.WORD), ("data3", w.WORD), ("data4", ctypes.c_ubyte * 8)]

    class NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [("cbSize", w.DWORD), ("hWnd", w.HWND), ("uID", w.UINT), ("uFlags", w.UINT),
                    ("uCallbackMessage", w.UINT), ("hIcon", w.HICON), ("szTip", w.WCHAR * 128),
                    ("dwState", w.DWORD), ("dwStateMask", w.DWORD), ("szInfo", w.WCHAR * 256),
                    ("uVersion", w.UINT), ("szInfoTitle", w.WCHAR * 64), ("dwInfoFlags", w.DWORD),
                    ("guidItem", GUID), ("hBalloonIcon", w.HICON)]

    class MSG(ctypes.Structure):
        _fields_ = [("hwnd", w.HWND), ("message", w.UINT), ("wParam", w.WPARAM), ("lParam", w.LPARAM),
                    ("time", w.DWORD), ("pt", POINT), ("lPrivate", w.DWORD)]

    get_long = getattr(user32, "GetWindowLongPtrW", None) or user32.GetWindowLongW
    set_long = getattr(user32, "SetWindowLongPtrW", None) or user32.SetWindowLongW
    get_long.restype, get_long.argtypes = LONG_PTR, (w.HWND, ctypes.c_int)
    set_long.restype, set_long.argtypes = LONG_PTR, (w.HWND, ctypes.c_int, LONG_PTR)

    class Api:
        pass

    api = Api()
    api.ctypes, api.w = ctypes, w
    api.POINT, api.MARGINS, api.WNDPROC, api.WNDCLASSEXW = POINT, MARGINS, WNDPROC, WNDCLASSEXW
    api.NOTIFYICONDATAW, api.MSG = NOTIFYICONDATAW, MSG
    api.GetWindowLong, api.SetWindowLong = get_long, set_long
    api.SetWindowPos = bind(user32, "SetWindowPos", w.BOOL, w.HWND, w.HWND, ctypes.c_int, ctypes.c_int,
                            ctypes.c_int, ctypes.c_int, w.UINT)
    api.SetLayeredWindowAttributes = bind(user32, "SetLayeredWindowAttributes", w.BOOL, w.HWND, w.COLORREF,
                                          w.BYTE, w.DWORD)
    api.GetCursorPos = bind(user32, "GetCursorPos", w.BOOL, ctypes.POINTER(POINT))
    api.ScreenToClient = bind(user32, "ScreenToClient", w.BOOL, w.HWND, ctypes.POINTER(POINT))
    api.GetClientRect = bind(user32, "GetClientRect", w.BOOL, w.HWND, ctypes.POINTER(w.RECT))
    api.IsWindow = bind(user32, "IsWindow", w.BOOL, w.HWND)
    api.IsWindowVisible = bind(user32, "IsWindowVisible", w.BOOL, w.HWND)
    api.FindWindowW = bind(user32, "FindWindowW", w.HWND, w.LPCWSTR, w.LPCWSTR)
    api.ReleaseCapture = bind(user32, "ReleaseCapture", w.BOOL)
    api.PostMessageW = bind(user32, "PostMessageW", w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
    api.SetForegroundWindow = bind(user32, "SetForegroundWindow", w.BOOL, w.HWND)
    api.DefWindowProcW = bind(user32, "DefWindowProcW", LRESULT, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
    api.RegisterClassExW = bind(user32, "RegisterClassExW", w.ATOM, ctypes.POINTER(WNDCLASSEXW))
    api.UnregisterClassW = bind(user32, "UnregisterClassW", w.BOOL, w.LPCWSTR, w.HINSTANCE)
    api.CreateWindowExW = bind(user32, "CreateWindowExW", w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD,
                               ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, w.HWND, w.HMENU,
                               w.HINSTANCE, w.LPVOID)
    api.DestroyWindow = bind(user32, "DestroyWindow", w.BOOL, w.HWND)
    api.RegisterWindowMessageW = bind(user32, "RegisterWindowMessageW", w.UINT, w.LPCWSTR)
    api.GetMessageW = bind(user32, "GetMessageW", w.BOOL, ctypes.POINTER(MSG), w.HWND, w.UINT, w.UINT)
    api.TranslateMessage = bind(user32, "TranslateMessage", w.BOOL, ctypes.POINTER(MSG))
    api.DispatchMessageW = bind(user32, "DispatchMessageW", LRESULT, ctypes.POINTER(MSG))
    api.PostQuitMessage = bind(user32, "PostQuitMessage", None, ctypes.c_int)
    api.CreatePopupMenu = bind(user32, "CreatePopupMenu", w.HMENU)
    api.AppendMenuW = bind(user32, "AppendMenuW", w.BOOL, w.HMENU, w.UINT, ctypes.c_size_t, w.LPCWSTR)
    api.TrackPopupMenu = bind(user32, "TrackPopupMenu", w.BOOL, w.HMENU, w.UINT, ctypes.c_int, ctypes.c_int,
                              ctypes.c_int, w.HWND, w.LPVOID)
    api.DestroyMenu = bind(user32, "DestroyMenu", w.BOOL, w.HMENU)
    api.LoadImageW = bind(user32, "LoadImageW", w.HANDLE, w.HINSTANCE, w.LPCWSTR, w.UINT, ctypes.c_int,
                          ctypes.c_int, w.UINT)
    api.LoadIconW = bind(user32, "LoadIconW", w.HICON, w.HINSTANCE, w.LPVOID)
    api.DestroyIcon = bind(user32, "DestroyIcon", w.BOOL, w.HICON)
    api.GetSystemMetrics = bind(user32, "GetSystemMetrics", ctypes.c_int, ctypes.c_int)
    api.GetDpiForWindow = getattr(user32, "GetDpiForWindow", None)
    if api.GetDpiForWindow is not None:
        api.GetDpiForWindow.restype, api.GetDpiForWindow.argtypes = w.UINT, (w.HWND,)
    api.GetModuleHandleW = bind(kernel32, "GetModuleHandleW", w.HMODULE, w.LPCWSTR)
    api.DwmSetWindowAttribute = bind(dwm, "DwmSetWindowAttribute", ctypes.c_long, w.HWND, w.DWORD,
                                     w.LPCVOID, w.DWORD)
    api.DwmExtendFrameIntoClientArea = bind(dwm, "DwmExtendFrameIntoClientArea", ctypes.c_long, w.HWND,
                                            ctypes.POINTER(MARGINS))
    api.Shell_NotifyIconW = bind(shell32, "Shell_NotifyIconW", w.BOOL, w.DWORD, ctypes.POINTER(NOTIFYICONDATAW))
    _api = api
    return api


# ---------------------------------------------------------------------------------------- window

class Win32WindowController:
    """Native chrome for one top-level WebView2 window. Every method is safe to call on any OS."""

    def __init__(self, *, enabled=None, watch_hz=WATCH_HZ):
        self.enabled = IS_WINDOWS if enabled is None else bool(enabled)
        self.hwnd = None
        self.pinned = False
        self.transparent = False
        self.dark = True
        self.backdrop = "acrylic"
        self._css_rects = []
        self._rects = []
        self._lock = threading.Lock()
        self._watch_stop = threading.Event()
        self._watcher = None
        self._watch_interval = 1 / max(1, watch_hz)
        self.tray = None

    # Attachment -------------------------------------------------------------------------------

    @staticmethod
    def handle_of(window, title=None):
        """The HWND of a pywebview window: its WinForms ``Handle``, else a lookup by title."""
        native = getattr(window, "native", None)
        handle = getattr(native, "Handle", None)
        for convert in ("ToInt64", "ToInt32"):
            if handle is not None and hasattr(handle, convert):
                try:
                    return int(getattr(handle, convert)())
                except Exception:  # noqa: BLE001 - fall back to the title lookup
                    break
        if isinstance(handle, int) and handle:
            return handle
        api = _load()
        if api is not None and title:
            found = api.FindWindowW(None, title)
            return int(found) if found else None
        return None

    def attach(self, hwnd, *, dark=True, backdrop="acrylic", topmost=True):
        """Adopt the window: corners, backdrop, topmost. Returns whether native chrome applied."""
        self.hwnd = int(hwnd) if hwnd else None
        self.dark, self.backdrop = bool(dark), backdrop if backdrop in BACKDROPS else "acrylic"
        if not self._ready():
            return False
        self.apply_glass(dark=self.dark, backdrop=self.backdrop)
        self.set_topmost(topmost)
        return True

    def _ready(self):
        if not self.enabled or not self.hwnd:
            return False
        api = _load()
        return api is not None and bool(api.IsWindow(self.hwnd))

    # Chrome -----------------------------------------------------------------------------------

    def _dwm_int(self, attribute, value):
        api = _load()
        data = api.w.DWORD(value)
        return api.DwmSetWindowAttribute(self.hwnd, attribute, api.ctypes.byref(data), api.ctypes.sizeof(data)) == 0

    def apply_glass(self, *, dark=None, backdrop=None):
        """Rounded corners and a themed DWM backdrop. Older Windows ignores what it lacks."""
        if dark is not None:
            self.dark = bool(dark)
        if backdrop is not None and backdrop in BACKDROPS:
            self.backdrop = backdrop
        if not self._ready():
            return False
        api = _load()
        self._dwm_int(DWMWA_USE_IMMERSIVE_DARK_MODE, 1 if self.dark else 0)
        self._dwm_int(DWMWA_WINDOW_CORNER_PREFERENCE, DWMWCP_ROUND)
        self._dwm_int(DWMWA_BORDER_COLOR, DWMWA_COLOR_NONE)
        applied = self._dwm_int(DWMWA_SYSTEMBACKDROP_TYPE, BACKDROPS[self.backdrop])
        if self.backdrop != "none":
            # The backdrop shows through only where the client area is extended into the frame.
            margins = api.MARGINS(-1, -1, -1, -1)
            api.DwmExtendFrameIntoClientArea(self.hwnd, api.ctypes.byref(margins))
        return applied

    def set_topmost(self, on=True):
        if not self._ready():
            return False
        api = _load()
        after = HWND_TOPMOST if on else HWND_NOTOPMOST
        return bool(api.SetWindowPos(self.hwnd, after, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE))

    def hide_from_taskbar(self):
        """A tool window: no taskbar button, the tray icon is the way back."""
        if not self._ready():
            return False
        api = _load()
        style = api.GetWindowLong(self.hwnd, GWL_EXSTYLE)
        api.SetWindowLong(self.hwnd, GWL_EXSTYLE, (style | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW)
        api.SetWindowPos(self.hwnd, None, 0, 0, 0, 0,
                         SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED)
        return True

    def start_drag(self):
        """Begin a native move of the frameless window, as if its caption were pressed."""
        if not self._ready():
            return False
        api = _load()
        api.ReleaseCapture()
        return bool(api.PostMessageW(self.hwnd, WM_SYSCOMMAND, SC_DRAGMOVE, 0))

    def dpi_scale(self):
        api = _load()
        if not self._ready() or api.GetDpiForWindow is None:
            return 1.0
        dpi = api.GetDpiForWindow(self.hwnd)
        return dpi / 96 if dpi else 1.0

    # Pinned click-through ---------------------------------------------------------------------

    def set_hotspots(self, rects):
        """Hotspots in CSS px relative to the page; scaled to physical px at the current DPI."""
        kept = sanitize_rects(rects)
        with self._lock:
            self._css_rects = kept
            self._rects = scale_rects(kept, self.dpi_scale())
        return kept

    @property
    def hotspots(self):
        with self._lock:
            return list(self._css_rects)

    def set_pinned(self, pinned):
        """Start (or stop) click-through. Unpinning always restores a clickable window."""
        self.pinned = bool(pinned)
        if self.pinned:
            if self._ready() and (self._watcher is None or not self._watcher.is_alive()):
                self._watch_stop.clear()
                self._watcher = threading.Thread(target=self._watch, name="hearwire-pin-watch", daemon=True)
                self._watcher.start()
        else:
            self._stop_watch()
            self._set_transparent(False)
        return self.pinned

    def _stop_watch(self):
        self._watch_stop.set()
        watcher, self._watcher = self._watcher, None
        if watcher is not None and watcher is not threading.current_thread():
            watcher.join(timeout=1)

    def _cursor_client(self):
        api = _load()
        point = api.POINT()
        if not api.GetCursorPos(api.ctypes.byref(point)) or not api.ScreenToClient(self.hwnd, api.ctypes.byref(point)):
            return None
        rect = api.w.RECT()
        if not api.GetClientRect(self.hwnd, api.ctypes.byref(rect)):
            return None
        if not (0 <= point.x < rect.right and 0 <= point.y < rect.bottom):
            return None  # Outside the window: nothing to decide until the cursor comes back.
        return point.x, point.y

    def _watch(self):
        last_scale = None
        while not self._watch_stop.wait(self._watch_interval):
            if not self.pinned or not self._ready():
                break
            try:
                scale = self.dpi_scale()
                with self._lock:
                    if scale != last_scale:
                        self._rects = scale_rects(self._css_rects, scale)
                        last_scale = scale
                    rects = list(self._rects)
                point = self._cursor_client()
                if point is None and self.transparent:
                    continue  # Keep passing clicks through while the cursor is away.
                self._set_transparent(pass_through(True, point, rects))
            except Exception:  # noqa: BLE001 - a watcher failure must leave the window clickable
                self._set_transparent(False)
                break

    def _set_transparent(self, on):
        on = bool(on)
        if on == self.transparent:
            return False
        if not self._ready():
            self.transparent = False
            return False
        api = _load()
        style = api.GetWindowLong(self.hwnd, GWL_EXSTYLE)
        if on:
            if not style & WS_EX_LAYERED:
                # A layered window draws nothing until it has attributes: keep it fully opaque.
                api.SetWindowLong(self.hwnd, GWL_EXSTYLE, style | WS_EX_LAYERED)
                api.SetLayeredWindowAttributes(self.hwnd, 0, 255, LWA_ALPHA)
                style |= WS_EX_LAYERED
            api.SetWindowLong(self.hwnd, GWL_EXSTYLE, style | WS_EX_TRANSPARENT)
        else:
            api.SetWindowLong(self.hwnd, GWL_EXSTYLE, style & ~WS_EX_TRANSPARENT)
        self.transparent = on
        return True

    # Tray icon ---------------------------------------------------------------------------------

    def start_tray(self, *, tooltip="Hearwire", on_toggle=None, on_pin=None, on_quit=None,
                   is_visible=None, is_pinned=None, icon=ICON):
        if not self.enabled or _load() is None or self.tray is not None:
            return None
        self.tray = TrayIcon(tooltip=tooltip, on_toggle=on_toggle, on_pin=on_pin, on_quit=on_quit,
                             is_visible=is_visible or self.visible, is_pinned=is_pinned or (lambda: self.pinned),
                             icon=icon)
        self.tray.start()
        return self.tray

    def visible(self):
        if not self._ready():
            return False
        return bool(_load().IsWindowVisible(self.hwnd))

    def close(self):
        self._stop_watch()
        self._set_transparent(False)
        tray, self.tray = self.tray, None
        if tray is not None:
            tray.close()


class TrayIcon:
    """One notification-area icon on its own message-loop thread."""

    CLASS = "HearwireWebViewTray"

    def __init__(self, *, tooltip, on_toggle, on_pin, on_quit, is_visible, is_pinned, icon=ICON):
        self.tooltip = str(tooltip)[:127]
        self.on_toggle, self.on_pin, self.on_quit = on_toggle, on_pin, on_quit
        self.is_visible, self.is_pinned = is_visible, is_pinned
        self.icon_path = Path(icon) if icon else None
        self.hwnd = None
        self.hicon = None
        self.owns_icon = False
        self._proc = None
        self._ready = threading.Event()
        self._thread = None
        self._taskbar_created = 0

    def start(self):
        self._thread = threading.Thread(target=self._run, name="hearwire-tray-icon", daemon=True)
        self._thread.start()
        self._ready.wait(5)

    def _data(self, flags=0):
        api = _load()
        data = api.NOTIFYICONDATAW()
        data.cbSize = api.ctypes.sizeof(api.NOTIFYICONDATAW)
        data.hWnd = self.hwnd
        data.uID = 1
        data.uFlags = flags
        data.uCallbackMessage = WM_TRAY
        data.hIcon = self.hicon
        data.szTip = self.tooltip
        return data

    def _add(self):
        api = _load()
        api.Shell_NotifyIconW(NIM_ADD, api.ctypes.byref(self._data(NIF_MESSAGE | NIF_ICON | NIF_TIP)))

    def _load_icon(self):
        api = _load()
        if self.icon_path is not None and self.icon_path.is_file():
            size = api.GetSystemMetrics(SM_CXSMICON) or 16, api.GetSystemMetrics(SM_CYSMICON) or 16
            handle = api.LoadImageW(None, str(self.icon_path), IMAGE_ICON, size[0], size[1], LR_LOADFROMFILE)
            if handle:
                self.owns_icon = True
                return handle
        return api.LoadIconW(None, api.ctypes.c_void_p(IDI_APPLICATION))

    def _menu(self):
        api = _load()
        menu = api.CreatePopupMenu()
        try:
            api.AppendMenuW(menu, MF_STRING, MENU_TOGGLE, "Hide Hearwire" if self._call(self.is_visible) else
                            "Show Hearwire")
            api.AppendMenuW(menu, MF_STRING, MENU_PIN, "Unpin" if self._call(self.is_pinned) else "Pin")
            api.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            api.AppendMenuW(menu, MF_STRING, MENU_QUIT, "Quit Hearwire")
            point = api.POINT()
            api.GetCursorPos(api.ctypes.byref(point))
            api.SetForegroundWindow(self.hwnd)  # Without this the menu never dismisses.
            chosen = api.TrackPopupMenu(menu, TPM_RIGHTBUTTON | TPM_NONOTIFY | TPM_RETURNCMD,
                                        point.x, point.y, 0, self.hwnd, None)
            api.PostMessageW(self.hwnd, WM_NULL, 0, 0)
        finally:
            api.DestroyMenu(menu)
        return {MENU_TOGGLE: self.on_toggle, MENU_PIN: self.on_pin, MENU_QUIT: self.on_quit}.get(chosen)

    @staticmethod
    def _call(fn):
        if fn is None:
            return None
        try:
            return fn()
        except Exception:  # noqa: BLE001 - a callback failure never ends the tray loop
            return None

    def _wndproc(self, hwnd, msg, wparam, lparam):
        api = _load()
        if msg == WM_TRAY:
            event = lparam & 0xFFFF
            if event == WM_LBUTTONUP:
                self._call(self.on_toggle)
                return 0
            if event in (WM_RBUTTONUP, WM_CONTEXTMENU):
                self._call(self._menu())
                return 0
        elif msg == self._taskbar_created and msg:
            self._add()  # Explorer restarted: put the icon back.
            return 0
        elif msg == WM_DESTROY:
            api.Shell_NotifyIconW(NIM_DELETE, api.ctypes.byref(self._data()))
            api.PostQuitMessage(0)
            return 0
        return api.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _run(self):
        api = _load()
        instance = api.GetModuleHandleW(None)
        self._proc = api.WNDPROC(self._wndproc)  # Kept on self so ctypes never frees the thunk.
        klass = api.WNDCLASSEXW()
        klass.cbSize = api.ctypes.sizeof(api.WNDCLASSEXW)
        klass.lpfnWndProc = self._proc
        klass.hInstance = instance
        klass.lpszClassName = self.CLASS
        try:
            api.RegisterClassExW(api.ctypes.byref(klass))
            self._taskbar_created = api.RegisterWindowMessageW("TaskbarCreated")
            self.hwnd = api.CreateWindowExW(0, self.CLASS, "Hearwire tray", 0, 0, 0, 0, 0, None, None,
                                            instance, None)
            if not self.hwnd:
                return
            self.hicon = self._load_icon()
            self._add()
        finally:
            self._ready.set()
        msg = api.MSG()
        while api.GetMessageW(api.ctypes.byref(msg), None, 0, 0) > 0:
            api.TranslateMessage(api.ctypes.byref(msg))
            api.DispatchMessageW(api.ctypes.byref(msg))
        if self.owns_icon and self.hicon:
            api.DestroyIcon(self.hicon)
        api.UnregisterClassW(self.CLASS, instance)

    def close(self):
        api = _load()
        if api is not None and self.hwnd:
            api.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=2)
