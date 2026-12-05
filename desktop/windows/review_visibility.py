"""Native evidence for unattended countdowns on the passive voice review."""
import ctypes as c
from ctypes import wintypes as w
import os

from .accessibility import Guid, method
from .tray import WS_EX_NOACTIVATE, WS_EX_TOPMOST, _bind


class _SessionState(c.Structure):
    _fields_ = [("id", w.DWORD), ("state", c.c_int), ("flags", w.LONG)]


class _SessionData(c.Union):
    # The SDK's level-1 member also contains LARGE_INTEGER fields. Match the
    # full union's alignment even though we only need its first three members.
    _fields_ = [("session", _SessionState), ("_alignment", c.c_int64)]


class _SessionInfo(c.Structure):
    _fields_ = [("level", w.DWORD), ("data", _SessionData)]


class _GUIThreadInfo(c.Structure):
    _fields_ = [("size", w.DWORD), ("flags", w.DWORD), ("active", w.HWND), ("focus", w.HWND),
                ("capture", w.HWND), ("menu", w.HWND), ("move_size", w.HWND), ("caret", w.HWND),
                ("caret_rect", w.RECT)]


_DESKTOP_CLASS = Guid.parse("aa509086-5ca9-4c25-8f95-589d3c07b48a")
_DESKTOP_INTERFACE = Guid.parse("a5cd92ff-29be-454c-8d04-d82879fb3f1b")
_CLICK_THROUGH = 0x00080000 | 0x00000020  # WS_EX_LAYERED | WS_EX_TRANSPARENT


class ReviewVisibility:
    """Called from the outer work queue only. Unknown evidence means manual Send."""

    def __init__(self, shell):
        self.shell = shell
        user = c.WinDLL("user32", use_last_error=True)
        kernel = c.WinDLL("kernel32")
        wts = c.WinDLL("wtsapi32")
        self.console = _bind(kernel, "WTSGetActiveConsoleSessionId", w.DWORD)
        self.process_session = _bind(kernel, "ProcessIdToSessionId", w.BOOL, w.DWORD, c.POINTER(w.DWORD))
        self.query_session = _bind(wts, "WTSQuerySessionInformationW", w.BOOL, w.HANDLE, w.DWORD, c.c_int,
                                   c.POINTER(c.c_void_p), c.POINTER(w.DWORD))
        self.free_session = _bind(wts, "WTSFreeMemory", None, c.c_void_p)
        self.notification_state = _bind(c.WinDLL("shell32"), "SHQueryUserNotificationState", c.c_long,
                                        c.POINTER(c.c_int))
        self.visible = _bind(user, "IsWindowVisible", w.BOOL, w.HWND)
        self.is_window = _bind(user, "IsWindow", w.BOOL, w.HWND)
        self.minimized = _bind(user, "IsIconic", w.BOOL, w.HWND)
        self.cloak = _bind(c.WinDLL("dwmapi"), "DwmGetWindowAttribute", c.c_long,
                           w.HWND, w.DWORD, c.c_void_p, w.DWORD)
        self.above = _bind(user, "GetWindow", w.HWND, w.HWND, w.UINT)
        self.layered_attributes = _bind(user, "GetLayeredWindowAttributes", w.BOOL, w.HWND,
                                        c.POINTER(w.DWORD), c.POINTER(w.BYTE), c.POINTER(w.DWORD))
        self.window_class = _bind(user, "GetClassNameW", c.c_int, w.HWND, w.LPWSTR, c.c_int)
        self.window_process = _bind(user, "GetWindowThreadProcessId", w.DWORD, w.HWND, c.POINTER(w.DWORD))
        self.shell_window = _bind(user, "GetShellWindow", w.HWND)
        self.gui_info = _bind(user, "GetGUIThreadInfo", w.BOOL, w.DWORD, c.POINTER(_GUIThreadInfo))
        self.ui_thread = _bind(kernel, "GetCurrentThreadId", w.DWORD)()
        self.queue_status = _bind(user, "GetQueueStatus", w.DWORD, w.UINT)
        self.key_state = _bind(user, "GetAsyncKeyState", c.c_short, c.c_int)
        ole = c.WinDLL("ole32")
        self.initialize = _bind(ole, "CoInitializeEx", c.c_long, c.c_void_p, w.DWORD)
        self.uninitialize = _bind(ole, "CoUninitialize", None)
        self.create = _bind(ole, "CoCreateInstance", c.c_long, c.POINTER(Guid), c.c_void_p, w.DWORD,
                            c.POINTER(Guid), c.POINTER(c.c_void_p))
        self.desktop = c.c_void_p()
        self.desktop_query = None
        self.initialized = False

    def session_unlocked(self):
        session = w.DWORD()
        if not self.process_session(os.getpid(), c.byref(session)) or session.value != self.console():
            return False
        data, size = c.c_void_p(), w.DWORD()
        if not self.query_session(None, session, 25, c.byref(data), c.byref(size)):  # WTSSessionInfoEx
            return False
        try:
            if not data or size.value < c.sizeof(_SessionInfo):
                return False
            info = c.cast(data, c.POINTER(_SessionInfo)).contents
            return (info.level == 1 and info.data.session.id == session.value
                    and info.data.session.state == 0 and info.data.session.flags == 1)  # Active, unlocked
        finally:
            self.free_session(data)

    def on_current_desktop(self, hwnd):
        if self.desktop_query is None:
            if not self.initialized:
                self.initialized = self.initialize(None, 2) >= 0
                if not self.initialized:
                    return False
            if self.create(c.byref(_DESKTOP_CLASS), None, 5, c.byref(_DESKTOP_INTERFACE), c.byref(self.desktop)) != 0:
                return False
            if not self.desktop:
                return False
            self.desktop_query = method(self.desktop, 3, c.c_long, w.HWND, c.POINTER(w.BOOL))
        current = w.BOOL()
        if self.desktop_query(self.desktop, hwnd, c.byref(current)) != 0:
            self.close()
            return False
        return bool(current.value)

    def notifications_allowed(self):
        state = c.c_int()
        return self.notification_state(c.byref(state)) == 0 and state.value == 5  # QUNS_ACCEPTS_NOTIFICATIONS

    def native_tracking_clear(self):
        for thread in (0, self.ui_thread):  # foreground and tray input queues
            info = _GUIThreadInfo(size=c.sizeof(_GUIThreadInfo))
            if not self.gui_info(thread, c.byref(info)) or info.flags & 0x1e or info.capture:
                return False
        return True

    def cloaked(self, hwnd):
        value = w.DWORD()
        if self.cloak(hwnd, 14, c.byref(value), c.sizeof(value)) != 0:  # DWMWA_CLOAKED
            return None
        return bool(value.value)

    def shell_helper(self, hwnd, rect):
        # The Windows cursor is composed separately from the HWND list. Explorer
        # also keeps tiny composition/activation helpers above ordinary HWNDs.
        # A class name alone cannot identify a system surface.
        if rect.right - rect.left != 1 or rect.bottom - rect.top != 1:
            return False
        styles = WS_EX_NOACTIVATE | WS_EX_TOPMOST | 0x00200000  # WS_EX_NOREDIRECTIONBITMAP
        if self.shell.get_style(hwnd, -20) & styles != styles:
            return False
        name = c.create_unicode_buffer(48)
        if not self.window_class(hwnd, name, len(name)) or name.value not in (
                "ThumbnailDeviceHelperWnd", "ForegroundStaging"):
            return False
        owner, explorer = w.DWORD(), w.DWORD()
        shell = self.shell_window()
        return bool(shell and self.window_process(hwnd, c.byref(owner))
                    and self.window_process(shell, c.byref(explorer)) and owner.value
                    and owner.value == explorer.value)

    def faint_overlay(self, hwnd):
        if self.shell.get_style(hwnd, -20) & _CLICK_THROUGH != _CLICK_THROUGH:
            return False
        alpha, flags = w.BYTE(), w.DWORD()
        attributes = getattr(self, "layered_attributes", None)
        return bool(attributes and attributes(hwnd, None, c.byref(alpha), c.byref(flags))
                    and flags.value & 2 and alpha.value <= 25)  # LWA_ALPHA

    def unobstructed(self, hwnd, bounds):
        seen = {hwnd}
        # Walk only windows above this one. Bound the walk in case the window
        # list changes while reading it, and reject missing geometry evidence.
        for _ in range(512):
            if not self.is_window(hwnd):
                return False
            c.set_last_error(0)
            hwnd = self.above(hwnd, 3)  # GW_HWNDPREV
            if not hwnd:
                return c.get_last_error() == 0
            if hwnd in seen or not self.is_window(hwnd):
                return False
            seen.add(hwnd)
            if self.visible(hwnd) and not self.minimized(hwnd):
                rect = w.RECT()
                if not self.shell.rect(hwnd, c.byref(rect)):
                    return False
                if rect.right < rect.left or rect.bottom < rect.top:
                    return False
                if rect.right == rect.left or rect.bottom == rect.top:
                    continue
                if (rect.left < bounds.right and rect.right > bounds.left and
                        rect.top < bounds.bottom and rect.bottom > bounds.top
                        and self.cloaked(hwnd) is not True
                        and not self.faint_overlay(hwnd)
                        and not self.shell_helper(hwnd, rect)):
                    return False
        return False

    def window_blocker(self, hwnd, *, require_passive=True):
        styles = WS_EX_TOPMOST | WS_EX_NOACTIVATE
        if (not self.visible(hwnd) or self.minimized(hwnd) or self.cloaked(hwnd) is not False
                or require_passive and self.shell.get_style(hwnd, -20) & styles != styles):
            return "window"
        bounds = w.RECT()
        if not self.shell.rect(hwnd, c.byref(bounds)):
            return "window"
        work = self.shell.work_area(bounds.left, bounds.top)
        if not (work and work.left <= bounds.left < bounds.right <= work.right
                and work.top <= bounds.top < bounds.bottom <= work.bottom):
            return "work-area"
        if not self.unobstructed(hwnd, bounds):
            return "occlusion"
        return None

    def blocker(self, hwnd, *, require_passive=True):
        foreground = self.shell.active_window()
        if not hwnd or not foreground or require_passive and hwnd == foreground:
            return "foreground"
        if not self.session_unlocked():
            return "session"
        if not self.notifications_allowed():
            return "notifications"
        if not self.on_current_desktop(hwnd):
            return "virtual-desktop"
        blocker = self.window_blocker(hwnd, require_passive=require_passive)
        if blocker is not None:
            return blocker
        if not self.native_tracking_clear():
            return "native-tracking"
        if self.shell.active_window() != foreground:
            return "foreground"
        if self.queue_status(0x0080) & 0x00800000:  # pending WM_HOTKEY
            return "hotkey-queued"
        if self.key_state(0x1B) & 0x8000:
            return "escape-held"
        return None

    def close(self):
        if self.desktop:
            method(self.desktop, 2, w.ULONG)(self.desktop)
            self.desktop = c.c_void_p()
            self.desktop_query = None
        if self.initialized:
            self.uninitialize()
            self.initialized = False
