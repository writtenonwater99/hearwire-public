"""Windows notification icon and modeless Tk flyout. All calls run on Tk's thread."""

import atexit
import ctypes as c
from ctypes import wintypes as w
import time

from .backend import valid_panel_size
from .icon import APP_ICON, INK_DARK, INK_LIGHT, dib, tray_rgba
from .outer_glow import LIGHT_BLEED_DIP
from .pin_layer import PinLayer, hint_until


_CALLBACK = 0x8001
_LEFT_UP, _RIGHT_UP = 0x0202, 0x0205
_COLORS = frozenset(("green", "amber", "red"))
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOPMOST = 0x00000008
_WS_EX_TRANSPARENT = 0x00000020
_WM_MOUSEACTIVATE = 0x0021
_WM_NCDESTROY = 0x0082
_MOUSE_PRESSES = frozenset((0x0201, 0x0203, 0x0204, 0x0206, 0x0207, 0x0209, 0x020B, 0x020D,
                           0x00A1, 0x00A3, 0x00A4, 0x00A6, 0x00A7, 0x00A9, 0x00AB, 0x00AD))
_HOME_HEIGHT_DIP = 560  # Unified workspace height matching Mac Build 20–34 (zero jump across pages).
_COMPACT_HEIGHT_DIP = 104  # Single-row Talk strip with compact Mute/Skip/Threads/Attention icons.
_WORKSPACE_HEIGHT_DIP = 560  # Unified height shared by Home, Settings, Health, Threads, Attention, and Review.
_DEFAULT_WIDTH_DIP = 408
_MIN_PANEL_DIP = (340, 420)
_MAX_PANEL_DIP = (820, 1100)
_MANUAL_SCROLL_PAGES = frozenset((
    "threads", "thread", "attention_threads", "snoozed_threads",
    "new_thread", "thread_questions", "approvals",
))
_WORKSPACE_PAGES = _MANUAL_SCROLL_PAGES | frozenset((
    "settings", "health", "pairing", "pair_phone", "echo",
))
_SPEAKER_RESIZE_S = .16


class _NotifyIcon(c.Structure):
    # Version 2 layout through dwInfoFlags (NOTIFYICONDATAW_V2_SIZE).
    _fields_ = [
        ("cbSize", w.DWORD), ("hWnd", w.HWND), ("uID", w.UINT),
        ("uFlags", w.UINT), ("uCallbackMessage", w.UINT), ("hIcon", w.HICON),
        ("szTip", w.WCHAR * 128), ("dwState", w.DWORD), ("dwStateMask", w.DWORD),
        ("szInfo", w.WCHAR * 256), ("uVersion", w.UINT),
        ("szInfoTitle", w.WCHAR * 64), ("dwInfoFlags", w.DWORD),
    ]


class _Monitor(c.Structure):
    _fields_ = [("size", w.DWORD), ("monitor", w.RECT), ("work", w.RECT),
                ("flags", w.DWORD)]


class _FlashInfo(c.Structure):
    _fields_ = [("size", w.UINT), ("hwnd", w.HWND), ("flags", w.DWORD),
                ("count", w.UINT), ("timeout", w.DWORD)]


class _IconIdentifier(c.Structure):
    _fields_ = [("size", w.DWORD), ("window", w.HWND), ("id", w.UINT),
                ("guid", c.c_byte * 16)]


def _bind(dll, name, result, *args):
    func = dll[name]  # Attribute lookup would reuse and modify the DLL's cached object.
    func.argtypes = args
    func.restype = result
    return func


def taskbar_colors():
    import winreg

    class HighContrast(c.Structure):
        _fields_ = [("size", w.UINT), ("flags", w.DWORD), ("scheme", w.LPWSTR)]

    user = c.windll.user32
    contrast = HighContrast(c.sizeof(HighContrast))
    if user.SystemParametersInfoW(0x42, contrast.size, c.byref(contrast), 0) and contrast.flags & 1:
        def system(index):
            bgr = user.GetSysColor(index)
            return f"#{bgr & 255:02x}{bgr >> 8 & 255:02x}{bgr >> 16 & 255:02x}"

        ink, ground, highlight = map(system, (8, 5, 13))
        return ink, highlight, highlight, ground, highlight
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                           r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
            light = winreg.QueryValueEx(key, "SystemUsesLightTheme")[0]
    except OSError:
        light = True
    return INK_LIGHT if light else INK_DARK


class _Shell:
    def __init__(self, clicked, restarted, message_handler, report_error):
        user = c.WinDLL("user32", use_last_error=True)
        common = c.WinDLL("comctl32", use_last_error=True)
        shell = c.WinDLL("shell32", use_last_error=True)
        ptr, uint = c.c_void_p, w.UINT
        proc = c.WINFUNCTYPE(c.c_ssize_t, w.HWND, uint, c.c_size_t, c.c_ssize_t,
                              c.c_size_t, c.c_size_t)
        create = _bind(user, "CreateWindowExW", w.HWND, w.DWORD, w.LPCWSTR,
                       w.LPCWSTR, w.DWORD, c.c_int, c.c_int, c.c_int, c.c_int,
                       w.HWND, w.HMENU, w.HINSTANCE, ptr)
        self.subclass = _bind(common, "SetWindowSubclass", w.BOOL, w.HWND, proc,
                              c.c_size_t, c.c_size_t)
        self.remove_subclass = _bind(common, "RemoveWindowSubclass", w.BOOL, w.HWND, proc, c.c_size_t)
        default = _bind(common, "DefSubclassProc", c.c_ssize_t, w.HWND, uint,
                        c.c_size_t, c.c_ssize_t)
        register = _bind(user, "RegisterWindowMessageW", uint, w.LPCWSTR)
        self.notify = _bind(shell, "Shell_NotifyIconW", w.BOOL, w.DWORD,
                            c.POINTER(_NotifyIcon))
        self.icon_rect = _bind(shell, "Shell_NotifyIconGetRect", c.c_long,
                               c.POINTER(_IconIdentifier), c.POINTER(w.RECT))
        self.destroy = _bind(user, "DestroyWindow", w.BOOL, w.HWND)
        self.make_icon = _bind(user, "CreateIconFromResourceEx", w.HICON, c.c_char_p, w.DWORD,
                               w.BOOL, w.DWORD, c.c_int, c.c_int, w.UINT)
        self.free_icon = _bind(user, "DestroyIcon", w.BOOL, w.HICON)
        self.metrics = _bind(user, "GetSystemMetrics", c.c_int, c.c_int)
        self.dpi_metrics = (_bind(user, "GetSystemMetricsForDpi", c.c_int, c.c_int, w.UINT)
                            if hasattr(user, "GetSystemMetricsForDpi") else None)
        self.window_dpi = (_bind(user, "GetDpiForWindow", w.UINT, w.HWND)
                           if hasattr(user, "GetDpiForWindow") else None)
        self.find_window = _bind(user, "FindWindowW", w.HWND, w.LPCWSTR, w.LPCWSTR)
        self.double_click_time = _bind(user, "GetDoubleClickTime", w.UINT)
        self.appearance = None
        self.passive_click = None
        self.passive_hwnd = None
        self.foreground = _bind(user, "SetForegroundWindow", w.BOOL, w.HWND)
        self.active_window = _bind(user, "GetForegroundWindow", w.HWND)
        self.flash_window = _bind(user, "FlashWindowEx", w.BOOL, c.POINTER(_FlashInfo))
        self.pointer = _bind(user, "GetCursorPos", w.BOOL, c.POINTER(w.POINT))
        self.create_menu = _bind(user, "CreatePopupMenu", w.HMENU)
        self.add_item = _bind(user, "AppendMenuW", w.BOOL, w.HMENU, uint, c.c_size_t, w.LPCWSTR)
        self.default_item = _bind(user, "SetMenuDefaultItem", w.BOOL, w.HMENU, w.UINT, w.UINT)
        self.track_menu = _bind(user, "TrackPopupMenu", uint, w.HMENU, uint, c.c_int, c.c_int,
                                c.c_int, w.HWND, c.POINTER(w.RECT))
        self.destroy_menu = _bind(user, "DestroyMenu", w.BOOL, w.HMENU)
        self.post = _bind(user, "PostMessageW", w.BOOL, w.HWND, uint, w.WPARAM, w.LPARAM)
        self.monitor_at = _bind(user, "MonitorFromPoint", ptr, w.POINT, w.DWORD)
        self.monitor_info = _bind(user, "GetMonitorInfoW", w.BOOL, ptr,
                                  c.POINTER(_Monitor))
        self.ancestor = _bind(user, "GetAncestor", w.HWND, w.HWND, uint)
        self.rect = _bind(user, "GetWindowRect", w.BOOL, w.HWND, c.POINTER(w.RECT))
        self.place = _bind(user, "SetWindowPos", w.BOOL, w.HWND, w.HWND,
                           c.c_int, c.c_int, c.c_int, c.c_int, uint)
        self.get_style = _bind(user, "GetWindowLongW", c.c_long, w.HWND, c.c_int)
        self.set_style = _bind(user, "SetWindowLongW", c.c_long, w.HWND, c.c_int, c.c_long)
        self.icons = {}
        self.version4 = False
        taskbar = register("TaskbarCreated")

        @proc
        def dispatch(hwnd, message, wp, lp, subclass_id, data):
            if subclass_id == 2:
                if message == _WM_NCDESTROY and hwnd == self.passive_hwnd:
                    self.detach_passive()
                elif message == _WM_MOUSEACTIVATE and hwnd == self.passive_hwnd:
                    if ((lp >> 16) & 0xffff) in _MOUSE_PRESSES:
                        try:
                            self.passive_click(hwnd)
                        except Exception as exc:
                            report_error(exc)
                        # Consume the down event. Activate later, outside Tk's native dispatch.
                        return 4  # MA_NOACTIVATEANDEAT
                    return 3  # MA_NOACTIVATE, including Windows' hover-to-focus setting
                return default(hwnd, message, wp, lp)
            try:
                code = lp & 0xffff
                if message == _CALLBACK and code in ((0x400, 0x401, 0x007B) if self.version4
                                                      else (_LEFT_UP, _RIGHT_UP)):
                    clicked(code in (_RIGHT_UP, 0x007B))
                    return 0
                if taskbar and message == taskbar:
                    restarted()
                    return 0
                if message in (0x0015, 0x001A, 0x007E, 0x031A) and self.appearance is not None:
                    self.appearance()
                if message_handler(message, wp, lp):
                    return 1
            except Exception as exc:
                report_error(exc)
            return default(hwnd, message, wp, lp)

        self.dispatch = dispatch
        # A hidden top-level window receives Explorer's broadcast after restart.
        self.hwnd = create(0, "STATIC", "Hearwire", 0x80000000, 0, 0, 0, 0,
                           None, None, None, None)
        if not self.hwnd:
            raise c.WinError(c.get_last_error())
        self.data = _NotifyIcon(cbSize=_NotifyIcon.dwInfoFlags.offset + 4,
                                hWnd=self.hwnd, uID=1, uFlags=7,
                                uCallbackMessage=_CALLBACK)
        if not self.subclass(self.hwnd, dispatch, 1, 0):
            self.destroy(self.hwnd)
            raise OSError("Cannot receive Hearwire tray notifications")
        atexit.register(self._close_at_exit)

    def show(self, health, recording, added):
        size = self.small_icon_size()
        colors = taskbar_colors()
        key = ("recording" if recording else health, size, colors)
        if key not in self.icons:
            resource = dib(size, tray_rgba(size, health, recording, colors))
            icon = self.make_icon(resource, len(resource), True, 0x00030000, size, size, 0)
            if not icon:
                raise c.WinError(c.get_last_error())
            self.icons[key] = icon
        self.data.hIcon = self.icons[key]
        label = {"green": "Connected", "amber": "Starting", "red": "Disconnected"}[health]
        self.data.szTip = "Hearwire - " + ("Microphone open" if recording else label)
        # NIF_SHOWTIP keeps the accessible tooltip with NOTIFYICON_VERSION_4.
        self.data.uFlags = 7 | (0x80 if self.version4 else 0)
        ok = bool(self.notify(1 if added else 0, c.byref(self.data)))
        if ok and not added:
            self.data.uVersion = 4
            self.version4 = bool(self.notify(4, c.byref(self.data)))
            if self.version4:
                self.data.uFlags |= 0x80
                self.notify(1, c.byref(self.data))
        return ok

    def small_icon_size(self):
        if self.dpi_metrics is not None and self.window_dpi is not None:
            taskbar = self.find_window("Shell_TrayWnd", None)
            if taskbar and (dpi := self.window_dpi(taskbar)):
                size = self.dpi_metrics(49, dpi)  # SM_CXSMICON
                if size > 0:
                    return size
        return max(1, self.metrics(49))

    def anchor_area(self, x, y):
        icon = w.RECT()
        identity = _IconIdentifier(c.sizeof(_IconIdentifier), self.hwnd, 1)
        if self.icon_rect(c.byref(identity), c.byref(icon)) == 0:
            x, y = (icon.left + icon.right) // 2, (icon.top + icon.bottom) // 2
            return x, y, self.work_area(x, y)
        area = self.work_area(x, y)
        return (area.right, area.bottom, area) if area else (x, y, None)

    def work_area(self, x, y):
        monitor = self.monitor_at(w.POINT(x, y), 2)
        info = _Monitor(size=c.sizeof(_Monitor))
        return info.work if self.monitor_info(monitor, c.byref(info)) else None

    def position(self, window, x, y, gap, area):
        hwnd = self.ancestor(window.winfo_id(), 2)  # GA_ROOT, including Tk's frame
        rect = w.RECT()
        if area and self.rect(hwnd, c.byref(rect)):
            width, height = rect.right - rect.left, rect.bottom - rect.top
            left, top = popup_position(area, x, y, width, height, gap)
            self.place(hwnd, None, left, top, 0, 0, 0x0015)  # keep size, Z order, focus

    def borderless(self, window):
        handle = self.ancestor(window.winfo_id(), 2)
        style = self.get_style(handle, -16)
        chrome = 0x00CC0000  # caption, frame, system menu
        if style & chrome:
            self.set_style(handle, -16, style & ~chrome)
            self.place(handle, None, 0, 0, 0, 0, 0x0037)  # SWP_FRAMECHANGED

    def passive_window(self, window, enabled):
        if not enabled:
            self.detach_passive()
        hwnd = self.ancestor(window.winfo_id(), 2)
        if not hwnd:
            return False
        style = self.get_style(hwnd, -20)
        requested = (style | WS_EX_NOACTIVATE) & ~_WS_EX_TRANSPARENT if enabled else style & ~WS_EX_NOACTIVATE
        if requested != style:
            self.set_style(hwnd, -20, requested)
        actual = self.get_style(hwnd, -20)
        if bool(actual & WS_EX_NOACTIVATE) != enabled or (enabled and actual & _WS_EX_TRANSPARENT):
            return False
        if enabled and hwnd != self.passive_hwnd:
            self.detach_passive()
            if not self.subclass(hwnd, self.dispatch, 2, 0):
                return False
            self.passive_hwnd = hwnd
        # SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE. Keep Z order when clearing the style.
        return bool(self.place(hwnd, -1 if enabled else None, 0, 0, 0, 0, 0x0013 if enabled else 0x0017))

    def detach_passive(self):
        if self.passive_hwnd is not None:
            hwnd, self.passive_hwnd = self.passive_hwnd, None
            self.remove_subclass(hwnd, self.dispatch, 2)

    def stop_flashing(self, window):
        handle = self.ancestor(window.winfo_id(), 2)
        if handle:
            info = _FlashInfo(c.sizeof(_FlashInfo), handle, 0, 0, 0)  # FLASHW_STOP
            self.flash_window(c.byref(info))

    def resize(self, window, width, height, anchor=None, *, pinned_gap=None, position=None):
        handle = self.ancestor(window.winfo_id(), 2)
        if anchor is not None:
            x, y, gap, area = anchor
            left, top = popup_position(area, x, y, width, height, gap)
            self.place(handle, None, left, top, width, height, 0x0014)
            return
        if pinned_gap is not None:
            if position is None:
                frame = w.RECT()
                if self.rect(handle, c.byref(frame)):
                    position = (frame.left, frame.top)
            if position is not None:
                x, y = position
                area = self.work_area(x, y)
                if area:
                    x = max(area.left + pinned_gap, min(x, area.right - width - pinned_gap))
                    y = max(area.top + pinned_gap, min(y, area.bottom - height - pinned_gap))
                    self.place(handle, None, x, y, width, height, 0x0014)
                    return
        self.place(handle, None, 0, 0, width, height, 0x0016)

    def move(self, window, x, y):
        handle = self.ancestor(window.winfo_id(), 2)
        area = self.work_area(x, y)
        if area:
            x = max(area.left, min(x, area.right - window.winfo_width()))
            y = max(area.top, min(y, area.bottom - window.winfo_height()))
        if self.place(handle, None, x, y, 0, 0, 0x0015):
            return x, y
        return None

    def return_focus(self):
        self.notify(3, c.byref(self.data))  # NIM_SETFOCUS

    def menu(self, entries, at=None, *, default=False, activate=True):
        menu = self.create_menu()
        if not menu:
            return
        try:
            for i, (label, action, *checked) in enumerate(entries, 1):
                flags = 0x0800 if label is None else 1 if action is None else 0
                if checked and checked[0]:
                    flags |= 0x0008  # MF_CHECKED
                self.add_item(menu, flags, i, label.replace("&", "&&") if label is not None else None)
            if default:
                self.default_item(menu, 1, False)
            point = w.POINT(*at) if at else w.POINT()
            if at is None:
                self.pointer(c.byref(point))
            if activate:
                self.foreground(self.hwnd)
            selected = self.track_menu(menu, 0x0100 | 0x0080 | 2, point.x, point.y, 0, self.hwnd, None)
            self.post(self.hwnd, 0, 0, 0)
            if 0 < selected <= len(entries):
                return entries[selected - 1][1]
        finally:
            self.destroy_menu(menu)

    def close(self):
        atexit.unregister(self._close_at_exit)
        self._close_at_exit()

    def _close_at_exit(self):
        self.detach_passive()
        if self.hwnd is None:
            return
        hwnd, self.hwnd = self.hwnd, None
        try:
            self.remove_subclass(hwnd, self.dispatch, 1)
            self.notify(2, c.byref(self.data))
        finally:
            try:
                self.destroy(hwnd)
            finally:
                for icon in self.icons.values():
                    self.free_icon(icon)
                self.icons.clear()

    def balloon(self, message):
        data = _NotifyIcon(cbSize=self.data.cbSize, hWnd=self.hwnd, uID=1, uFlags=0x10,
                           szInfo=message[:255], szInfoTitle="Hearwire", dwInfoFlags=1)
        self.notify(1, c.byref(data))


def popup_position(area, x, y, width, height, gap=0):
    # If the icon is beyond an edge, clamp to that edge of the work area.
    left = x if x <= area.left else x - width
    top = y if y <= area.top else y - height
    # Give the light room on the desktop. On a small monitor, keep the controls on screen first.
    gap_x = min(gap, max(0, (area.right - area.left - width) // 2))
    gap_y = min(gap, max(0, (area.bottom - area.top - height) // 2))
    return (max(area.left + gap_x, min(left, area.right - width - gap_x)),
            max(area.top + gap_y, min(top, area.bottom - height - gap_y)))


class Tray:
    def __init__(self, root, controller):
        self.root = root
        self.controller = controller
        self.popup = None
        self.panel = self.pages = None
        self.anchor = None
        self.anchor_work = None
        self.last_visibility = float("-inf")
        self.last_click = float("-inf")
        self.taskbar_mode = False
        self.restyling = False
        self.presenting = False
        self.needs_anchor = True
        self.keyboard_focus = False
        self.press_timers = {}
        self.last_spoken_frame = None
        self.closed = False
        self.added = False
        self.state = None
        self.retry = None
        self.pinned = controller.settings.get("tray_pinned") is True
        self.compact = controller.settings.get("tray_compact") is True
        position = controller.settings.get("tray_compact_position")
        self.compact_position = None
        if self.pinned and isinstance(position, list) and len(position) == 2:
            if all(type(value) is int and -(2**31) <= value < 2**31 for value in position):
                self.compact_position = tuple(position)
        self.compact_drag = None
        self.compact_drag_moved = False
        self.custom_size = self._valid_custom_size(controller.settings.get("tray_window_size"))
        self.resize_drag = None
        self.resize_grip = None
        self.resize_edges = {}
        self.resize_job = None
        self.resize_target = None
        self.manually_positioned = False
        self.rendered = None
        self.paint_pending = False
        self.fit_pending = False
        self.talk_button = None
        self.paint_talk = None
        self.elapsed_label = None
        self.output_expanded = False
        self.output_order = ()
        self.speaker_output_open = False
        self.speaker_resize = None
        self.menu_open = False
        self.choice_overlay = None
        self.passive = False
        self.review_visibility = None
        self.pin_hint_until = 0.0
        self.pin_layer = PinLayer(self)
        self.shell = _Shell(self._clicked, self._queue_restart, root.message, self._shell_error)
        self.shell.appearance = self._queue_appearance
        self.shell.passive_click = self._passive_clicked
        root.hwnd = self.shell.hwnd
        root.theme_changed = self.refresh_theme
        root.tk_visible = lambda: self.popup is not None
        try:
            self.update_icon("amber", False)
        except Exception:
            self.close()
            raise

    def update_icon(self, health: str, recording: bool):
        state = (health if health in _COLORS else "amber", bool(recording))
        if self.closed or (self.added and self.state == state):
            return
        self.state = state
        self.added = self.shell.show(*state, self.added)
        if not self.added and self.retry is None:
            self.retry = self.root.after(2000, self._retry)

    def _retry(self):
        self.retry = None
        try:
            self.update_icon(*self.state)
        finally:
            if not self.closed and not self.added and self.retry is None:
                self.retry = self.root.after(2000, self._retry)

    def _restart(self):
        if not self.closed and self.state:
            self.added = False
            if self.retry is None:
                self._retry()

    def _queue_appearance(self):
        self.root.after_idle(self._update_appearance)

    def _update_appearance(self):
        if not self.closed and self.state is not None and self.added:
            self.added = self.shell.show(*self.state, True)
            if not self.added:
                self._retry()

    def _queue_restart(self):
        self.root.after_idle(self._restart)

    def _shell_error(self, error):
        # Keep Tk error handling outside the ctypes window procedure.
        self.root.after_idle(self.root.report_error, "shell-window", error)

    def _clicked(self, right=False):
        if not self.closed:
            self.keyboard_focus = False
            if self.passive:
                self.controller.pause_auto_send()
            self.root.after_idle(self._right_menu if right else self._toggle)

    def _passive_clicked(self, hwnd):
        if not self.closed and self.passive:
            self.controller.pause_auto_send()
            self.root.after_idle(self._activate_passive_panel, hwnd)

    def _activate_passive_panel(self, hwnd=None):
        if self.closed or not self.passive or (hwnd is not None and self.panel_handle() != hwnd):
            return
        self.controller.pause_auto_send()
        self.end_passive()
        self.update_window_mode()
        self._show_panel(entering=True)
        if getattr(self.pages.current, "delivery_displayed", "") == "unknown":
            self.pages.schedule(True)

    def protected(self):
        talk = self.controller.talk
        return bool(self.pages and (self.pages.sheet is not None
                    or getattr(self.pages.current, "key", None) in ("echo", "pairing", "mic")
                    or talk.capture or talk.pending or talk.draft or self.controller.mic_active))

    def _toggle(self):
        if self.closed:
            return
        now = time.monotonic()
        delay = self.shell.double_click_time() / 1000
        if self.popup is not None and (self.pinned or self.protected()):
            self._open()
        elif now - max(self.last_click, self.last_visibility) >= delay:
            if self.popup is None:
                self.controller.show_running()
            else:
                self._dismiss()
        self.last_click = now

    def _right_menu(self):
        if not self.closed:
            if self.controller.talk.capture or self.controller.mic_active:
                # Native menu tracking cannot service capture ticks or Escape work.
                self._open(activate=not self.passive)
                return
            self.controller.pause_auto_send()
            self.controller.suspend_wake()
            self.close_dropdown()
            x, y, _ = self.shell.anchor_area(*self.root.winfo_pointerxy())
            self.menu_open = True
            try:
                action = self.shell.menu(self.controller.quick_menu(), (x, y), default=True, activate=not self.passive)
            finally:
                self.menu_open = False
            if not self.passive:
                self.shell.return_focus()
            if action:
                self._select(action)

    def begin_passive(self):
        if self.passive:
            return True
        if not self.root.block_activation():
            return False
        self.passive = True
        if self.popup is not None and not self.presenting and not self.shell.passive_window(self.popup, True):
            self.end_passive()
            return False
        return True

    def end_passive(self, *, restore_mode=False):
        if self.passive:
            self.passive = False
            try:
                if self.panel is not None:
                    self.shell.passive_window(self.panel, False)
                if restore_mode:
                    self.update_window_mode(activate=False)
            finally:
                self.root.unblock_activation()

    def finish_passive_voice(self):
        talk = self.controller.talk
        if self.passive and not (talk.capture or talk.pending or talk.draft):
            self.end_passive(restore_mode=True)

    def _open(self, *, activate=True):
        if self.closed:
            return
        if activate and self.passive:
            self.controller.pause_auto_send()
            # The native style changes must run after the current Tcl dispatch.
            self.root.after_idle(self._activate_passive_panel)
            return
        self._show_panel()

    def _show_panel(self, *, entering=False):
        window = self.ensure_panel()
        if self.popup is None:
            self.last_visibility = time.monotonic()
            self.needs_anchor = True
            self.popup = window
            self.presenting = True
            if self.pages.current is self.pages.home:
                self.paint_top()
                self.root.after_idle(self.controller.refresh_outputs)
                self.root.after_idle(self.controller.schedule_playback_refresh)
            self.root.after_idle(self.present, window)
            self.pages.schedule(True)
        elif not self.passive:
            window.lift()
            # A global key hold retains its gesture until key-up, just as an in-window hold does.
            if self.controller.talk_press is None or entering:
                window.focus_force()
        self.controller.show_recovery_notice()
        self.controller.schedule_tick()

    def wake_surface_visible(self):
        return self.popup is not None and self.pages.current is self.pages.home and self.pages.sheet is None

    def resolve_anchor(self):
        x, y = self.root.winfo_pointerxy()
        x, y, self.anchor_work = self.shell.anchor_area(x, y)
        self.anchor = x, y

    def set_mode_while_hidden(self):
        self.taskbar_mode = not self.passive and self.protected()
        self.panel.attributes("-toolwindow", not self.taskbar_mode)
        self.panel.attributes("-topmost", self.pinned or not self.taskbar_mode)

    def present(self, window):
        if self.popup is not window or window.state() not in ("withdrawn", "iconic"):
            return
        try:
            if window.state() == "iconic":
                window.withdraw()
            self.resolve_anchor()
            self.set_mode_while_hidden()
            window.update_idletasks()
            self.shell.borderless(window)
            self.fit_panel()
            if self.passive:
                if not self.shell.passive_window(window, True):
                    self._dismiss()
                    return
                window.state("normal")  # wm deiconify explicitly asks Tk to focus the window.
            else:
                window.deiconify()
        finally:
            self.presenting = False
        if not self.passive and self.controller.talk_press is None:
            window.focus_force()
        self.frame_panel(window)
        self.refresh_panel_dpi(window)
        self._sync_backdrop_focus()
        if self.pinned:
            # A pinned panel passes clicks through; show its pin for a moment so the way out is visible.
            self.pin_hint_until = hint_until()
            self.root.after(round(1000 * (self.pin_hint_until - time.monotonic())) + 20, self.pointer_hover)
        self.root.after_idle(self.pin_layer.refresh)
        self.root.after_idle(self.controller.warm_settings)

    def update_window_mode(self, *, activate=True):
        if self.passive or self.popup is None or self.popup.state() == "withdrawn" or self.taskbar_mode == self.protected():
            return
        if self.controller.talk.capture or self.controller.mic_active:
            return
        window = self.popup
        focus = window.focus_displayof() if activate else None
        self.restyling = True
        try:
            # A Tk withdrawal can dispatch its Unmap bindings synchronously
            # through the native subclass. Release the glass before restyling;
            # frame_panel restores it after the window maps again.
            backdrop = getattr(getattr(self.root, "theme", None), "backdrop", None)
            if backdrop is not None:
                backdrop.detach()
            window.withdraw()
            self.set_mode_while_hidden()
            window.update_idletasks()
            self.shell.borderless(window)
            self.fit_panel()
            window.update_idletasks()
            if self.anchor is not None:
                self.position_panel(window, *self.anchor)
            self.needs_anchor = False
            if activate:
                window.deiconify()
            else:
                window.state("normal")
            window.update_idletasks()
        finally:
            self.restyling = False
        if focus is not None and focus.winfo_exists():
            focus.focus_force()
        self.frame_panel(window)
        self.root.after_idle(self.pin_layer.refresh)

    def ensure_panel(self):
        if self.panel is not None:
            return self.panel
        from .pages import Pages

        self.panel = window = self.root.tk_root()
        window.is_tray_panel = True
        window.panel_style = "Panel.TFrame"
        window.withdraw()
        window.title("Hearwire")
        window.iconbitmap(default=str(APP_ICON))
        window.attributes("-toolwindow", True)
        window.attributes("-topmost", True)
        window.protocol("WM_DELETE_WINDOW", self.close_panel)
        window.bind("<Escape>", self._escape)
        window.bind("<KeyPress>", lambda event: self.output_focus_kind(event, True), add="+")
        window.bind("<ButtonPress>", self.panel_pointer, add="+")
        self.pages = Pages(self, window)
        window.bind("<FocusIn>", lambda _event: self.root.after_idle(self._sync_backdrop_focus), add="+")
        window.bind("<FocusOut>", lambda event: self.root.after_idle(
            self._check_focus, window))
        window.bind("<Configure>", self._panel_configure)
        window.bind("<Map>", self._panel_mapped)
        window.bind("<Unmap>", self._panel_unmapped)
        for sequence in ("<Enter>", "<Leave>", "<FocusIn>", "<FocusOut>", "<ButtonPress>", "<Tab>", "<Shift-Tab>"):
            window.bind(sequence, self.window_tools_event, add="+")
        for seq, delta in (("<Control-plus>", 0.05), ("<Control-equal>", 0.05),
                           ("<Control-minus>", -0.05), ("<Control-underscore>", -0.05)):
            window.bind(seq, lambda _e, d=delta: (self.controller.step_ui_scale(d), "break")[1], add="+")
        window.bind("<Control-0>", lambda _e: (self.controller.reset_ui_scale(), "break")[1], add="+")
        if type(window).__module__.startswith("tkinter"):
            self._attach_resize_grip(window)
        return window

    @staticmethod
    def _valid_custom_size(raw):
        if valid_panel_size(raw):
            w_dip = max(_MIN_PANEL_DIP[0], min(_MAX_PANEL_DIP[0], round(raw[0])))
            h_dip = max(_MIN_PANEL_DIP[1], min(_MAX_PANEL_DIP[1], round(raw[1])))
            return (w_dip, h_dip)
        return None

    def current_width_dip(self):
        if self.custom_size is not None and not getattr(self, "compact", False):
            return self.custom_size[0]
        return _DEFAULT_WIDTH_DIP

    def set_custom_size(self, size_dip):
        valid = self._valid_custom_size(size_dip) if size_dip is not None else None
        if valid == self.custom_size:
            return
        self.custom_size = valid
        if hasattr(self.controller, "save_panel_preferences"):
            self.controller.save_panel_preferences(tray_window_size=list(valid) if valid else None)
        self.rendered = None
        self.refresh_top()
        self.fit_panel()

    def _sync_backdrop_focus(self):
        theme = getattr(self.root, "theme", None)
        backdrop = getattr(theme, "backdrop", None)
        if backdrop is not None and hasattr(backdrop, "set_focused"):
            visual_focused = bool(
                self.popup is not None and not self.pinned and not self.passive and self.focus_in_panel()
            )
            backdrop.set_focused(visual_focused)

    def _sync_resize_grip(self):
        edges = getattr(self, "resize_edges", None) or {}
        grip = getattr(self, "resize_grip", None)
        if not edges and (grip is None or not grip.winfo_exists()):
            return
        compact_now = (self.pages is not None and self.pages.current is self.pages.home
                       and getattr(self.pages.home, "compact_view", False) is True)
        allowed = (self.popup is not None and not self.pinned and not self.passive
                   and not compact_now and (self.pages is None or self.pages.sheet is None))
        if not allowed:
            for w_edge in edges.values():
                if w_edge.winfo_exists():
                    w_edge.place_forget()
            return
        theme = self.root.theme
        bg = theme.colors.get("bg", "#0F1217")
        edge_t = max(4, theme.px(5))
        corner_t = max(10, theme.px(12))
        win_w = max(corner_t * 2 + 4, self.popup.winfo_width())
        win_h = max(corner_t * 2 + 4, self.popup.winfo_height())
        placements = {
            "n": dict(x=corner_t, y=0, width=win_w - 2 * corner_t, height=edge_t),
            "s": dict(x=corner_t, y=win_h - edge_t, width=win_w - 2 * corner_t, height=edge_t),
            "w": dict(x=0, y=corner_t, width=edge_t, height=win_h - 2 * corner_t),
            "e": dict(x=win_w - edge_t, y=corner_t, width=edge_t, height=win_h - 2 * corner_t),
            "nw": dict(x=0, y=0, width=corner_t, height=corner_t),
            "ne": dict(x=win_w - corner_t, y=0, width=corner_t, height=corner_t),
            "sw": dict(x=0, y=win_h - corner_t, width=corner_t, height=corner_t),
            "se": dict(x=win_w - corner_t, y=win_h - corner_t, width=corner_t, height=corner_t),
        }
        for kind, w_edge in edges.items():
            if not w_edge.winfo_exists():
                continue
            w_edge.configure(background=bg)
            w_edge.place(**placements[kind])
            w_edge.tk.call("raise", w_edge._w)
        if grip is not None and grip.winfo_exists():
            grip.delete("dots")
            ink = theme.colors.get("dim", "#8A94A2")
            c1, c2, c3 = theme.px(3), theme.px(7), theme.px(10)
            grip.create_line(c1, c3, c3, c1, fill=ink, width=max(1, theme.px(1)), capstyle="round", tags="dots")
            grip.create_line(c2, c3, c3, c2, fill=ink, width=max(1, theme.px(1)), capstyle="round", tags="dots")

    def _attach_resize_grip(self, window):
        import tkinter as tk

        theme = self.root.theme
        bg = theme.colors.get("bg", "#0F1217")
        cursors = {
            "n": "size_ns", "s": "size_ns",
            "w": "size_we", "e": "size_we",
            "nw": "size_nw_se", "se": "size_nw_se",
            "ne": "size_ne_sw", "sw": "size_ne_sw",
        }
        self.resize_edges = {}

        def _apply_pending_resize():
            self.resize_job = None
            target = self.resize_target
            self.resize_target = None
            if target is None or self.popup is None or self.resize_drag is None:
                return
            new_left, new_top, new_w, new_h = target
            dpi = self.root.theme.dpi
            self.manually_positioned = True
            self.custom_size = (
                max(_MIN_PANEL_DIP[0], min(_MAX_PANEL_DIP[0], round(new_w * 96 / dpi))),
                max(_MIN_PANEL_DIP[1], min(_MAX_PANEL_DIP[1], round(new_h * 96 / dpi))),
            )
            self.shell.resize(self.popup, new_w, new_h, pinned_gap=self.root.theme.px(4),
                              position=(new_left, new_top))

        def start(event, kind):
            if self.pinned or self.passive or self.popup is None:
                return "break"
            self.close_dropdown()
            self.collapse_speaker_output()
            self.controller.pause_auto_send()
            left, top = self.popup.winfo_rootx(), self.popup.winfo_rooty()
            w_cur, h_cur = self.popup.winfo_width(), self.popup.winfo_height()
            work = self.shell.work_area(left, top)
            self.resize_drag = (kind, event.x_root, event.y_root, left, top, left + w_cur, top + h_cur, work)
            return "break"

        def motion(event):
            if self.resize_drag is None or self.popup is None:
                return "break"
            kind, sx, sy, left0, top0, right0, bottom0, work = self.resize_drag
            dx, dy = event.x_root - sx, event.y_root - sy
            px = self.root.theme.px
            max_w_lim, max_h_lim = self.panel_limits()
            min_w = min(px(_MIN_PANEL_DIP[0]), max_w_lim)
            max_w = min(px(_MAX_PANEL_DIP[0]), max_w_lim)
            min_h = min(px(_MIN_PANEL_DIP[1]), max_h_lim)
            max_h = min(px(_MAX_PANEL_DIP[1]), max_h_lim)
            pad = px(4)

            new_left, new_right = left0, right0
            new_top, new_bottom = top0, bottom0

            if "w" in kind:
                prop_left = left0 + dx
                if work is not None:
                    prop_left = max(work.left + pad, prop_left)
                w_clamped = max(min_w, min(max_w, right0 - prop_left))
                new_left = right0 - w_clamped
            elif "e" in kind:
                prop_right = right0 + dx
                if work is not None:
                    prop_right = min(work.right - pad, prop_right)
                w_clamped = max(min_w, min(max_w, prop_right - left0))
                new_right = left0 + w_clamped

            if "n" in kind:
                prop_top = top0 + dy
                if work is not None:
                    prop_top = max(work.top + pad, prop_top)
                h_clamped = max(min_h, min(max_h, bottom0 - prop_top))
                new_top = bottom0 - h_clamped
            elif "s" in kind:
                prop_bottom = bottom0 + dy
                if work is not None:
                    prop_bottom = min(work.bottom - pad, prop_bottom)
                h_clamped = max(min_h, min(max_h, prop_bottom - top0))
                new_bottom = top0 + h_clamped

            self.resize_target = (new_left, new_top, new_right - new_left, new_bottom - new_top)
            if self.resize_job is None:
                self.resize_job = self.root.after(16, _apply_pending_resize)
            return "break"

        def finish(_event):
            if self.resize_drag is None:
                return "break"
            if self.resize_job is not None:
                self.root.after_cancel(self.resize_job)
                _apply_pending_resize()
            self.resize_drag = None
            if self.custom_size is not None and hasattr(self.controller, "save_panel_preferences"):
                self.controller.save_panel_preferences(tray_window_size=list(self.custom_size))
            self._sync_resize_grip()
            return "break"

        for kind, cur in cursors.items():
            w_edge = tk.Canvas(window, width=4, height=4, bd=0, highlightthickness=0,
                               background=bg, cursor=cur, takefocus=False)
            w_edge.bind("<ButtonPress-1>", lambda ev, k=kind: start(ev, k))
            w_edge.bind("<B1-Motion>", motion)
            w_edge.bind("<ButtonRelease-1>", finish)
            self.resize_edges[kind] = w_edge
        self.resize_grip = self.resize_edges["se"]
        self.tooltip(self.resize_grip, "Drag any edge or corner to resize")

    def window_tools_event(self, event):
        home = self.pages.home
        bar = getattr(home, "window_tools", None)
        if self.popup is not None and self.pages.current is home and self.pages.sheet is None:
            if bar is not None and bar.winfo_exists():
                bar.handle_input(event)

    def new_page(self, key, title, close):
        self.close_dropdown()
        self.collapse_speaker_output()
        self.ensure_panel()
        page = self.pages.create(key, title, close)
        if self.popup is None:
            self.last_visibility = time.monotonic()
            self.needs_anchor = True
            self.popup = self.panel
            self.presenting = True
            self.root.after_idle(self.present, self.panel)
            self.controller.show_recovery_notice()
        # A page over a pinned Home takes the pointer at once, not at the next poll.
        self.pin_layer.refresh()
        return page

    def frame_panel(self, window, anchor=None):
        if self.popup is window:
            self.root.theme.frame(window)
            self.fit_panel()
            if anchor is not None:
                self.root.after_idle(self.position_panel, window, *anchor)

    @property
    def follows_anchor(self):
        return not (self.pinned or self.manually_positioned)

    def position_panel(self, window, x, y):
        if self.popup is window and self.follows_anchor:
            self.shell.position(window, x, y, self.root.theme.px(LIGHT_BLEED_DIP), self.anchor_work)

    def resize_panel(self, window, width, height):
        if self.popup is window:
            position = self.pinned_compact_position()
            if position is not None:
                self.shell.resize(window, width, height, pinned_gap=0, position=position)
                return
            anchor = None
            if self.follows_anchor and self.anchor is not None and self.anchor_work is not None:
                anchor = (*self.anchor, self.root.theme.px(LIGHT_BLEED_DIP), self.anchor_work)
            self.shell.resize(window, width, height, anchor,
                              pinned_gap=None if self.follows_anchor else self.root.theme.px(8))

    def move_panel(self, window, x, y):
        if window is not None and self.popup is window:
            self.manually_positioned = True
            self.shell.move(window, x, y)

    def _panel_configure(self, event):
        if event.widget is self.popup:
            lights = getattr(self, "playback_lights", None)
            if lights is not None:
                lights.sync_position()
            portrait = getattr(self.pages.home, "portrait_player", None)
            if portrait is not None:
                portrait.sync()
            self.root.after_idle(self.refresh_panel_dpi, event.widget)
            self.root.after_idle(self.pin_layer.place_hotspot)
            self._sync_resize_grip()

    def _panel_mapped(self, event):
        if event.widget is self.popup:
            page = self.pages.sheet or self.pages.current
            resume = getattr(page, "resume_thread_refresh", None)
            if resume is not None:
                resume()

    def _panel_unmapped(self, event):
        if event.widget is self.panel:
            pause = getattr(self.pages.current, "pause_thread_refresh", None)
            if pause is not None:
                pause()
        if (event.widget is self.popup and not (self.closed or self.restyling or self.presenting)
                and (event.widget.state() == "iconic" or not event.widget.winfo_ismapped())):
            self.popup = None
            self.last_visibility = time.monotonic()
            self.controller.return_to_hidden = False
            self.controller.pause_auto_send()
            self.controller.suspend_wake()
            self.controller.stop_preview()
            self.controller.stop_recipient_watch()
            talk = self.controller.talk
            if talk.capture or talk.pending:
                self.controller.cancel_talk()
            self.root.after_idle(self.stop_hidden_attention, event.widget)
            if self.passive:
                self.root.after_idle(self.end_hidden_passive)

    def end_hidden_passive(self):
        if self.popup is None:
            self.end_passive()

    def stop_hidden_attention(self, window):
        # Windows may still flash the persistent HWND after a foreground request.
        # Clear it after Tk returns, provided the user has not reopened the panel.
        if not self.closed and self.popup is None and window is self.panel and window.winfo_exists():
            self.shell.stop_flashing(window)

    def refresh_panel_dpi(self, window):
        if self.popup is not window:
            return
        if self.root.theme.update_dpi(window):
            self.refresh_theme()
        self.fit_panel()

    def annotate_panel(self, window):
        if self.popup is window:
            self.root.theme.annotate(window)

    def output_focus_kind(self, event, keyboard):
        self.keyboard_focus = keyboard
        # The event's widget may be gone: a key or click whose action rebuilt the page reaches the panel last.
        window = self.panel if self.panel is not None else event.widget
        focused = window.focus_displayof() if hasattr(window, "focus_displayof") else None
        redraw = getattr(focused, "redraw_output_focus", None)
        if redraw is not None:
            redraw()

    def announce_output(self, widget, message):
        widget.accessible_role = 0x08
        def announce():
            if getattr(self, "last_output_announcement", None) != message and widget.winfo_exists():
                access = self.root.theme.accessibility
                if access is not None and widget.winfo_viewable():
                    access.announce(widget)
                    self.last_output_announcement = message

        self.root.after_idle(announce)

    def _check_focus(self, window):
        if self.popup is not window:
            return
        self._sync_backdrop_focus()
        if self.choice_overlay is not None:
            from .pages import inside

            frame, field = self.choice_overlay
            focus = window.focus_displayof()
            if not inside(focus, frame) and (focus is not field or frame.winfo_ismapped()):
                self.close_dropdown()
        if not self.focus_in_panel():
            self.collapse_speaker_output()
            if not self.passive and self.controller.has_visible_voice_cooldown() is not True:
                self.controller.pause_auto_send()

    def focus_in_panel(self):
        focus = self.popup.focus_displayof() if self.popup is not None else None
        return focus is not None and focus.winfo_toplevel() is self.popup

    def foreground_in_panel(self):
        hwnd = self.panel_handle()
        return bool(hwnd and hwnd == self.shell.active_window())

    def panel_handle(self):
        return self.shell.ancestor(self.popup.winfo_id(), 2) if self.popup is not None else None

    def shortcut_review_blocker(self, page, *, require_passive=True):
        window = self.popup
        if self.menu_open or (self.pages is not None and self.pages.sheet is not None):
            return "interaction"
        if ((require_passive and not self.passive) or window is None or self.presenting or self.restyling
                or self.pages.current is not page or not page.winfo_viewable()
                or not window.winfo_viewable() or window.state() != "normal"):
            return "review"
        if window.grab_current() is not None:
            return "interaction"
        try:
            if self.review_visibility is None:
                from .review_visibility import ReviewVisibility

                self.review_visibility = ReviewVisibility(self.shell)
            return self.review_visibility.blocker(self.panel_handle(), require_passive=require_passive)
        except (AttributeError, OSError):
            return "native-evidence"

    def dropdown(self, widget, entries, *, active_label=None):
        def show():
            window = self.popup
            if (window is None or self.passive or self.controller.talk.capture or self.controller.mic_active
                    or self.pages.sheet is not None or not widget.winfo_exists() or not widget.winfo_viewable()
                    or not entries):
                return
            from tkinter import Listbox, ttk

            previous = self.choice_overlay
            self.close_dropdown()
            if previous and previous[1] is widget:
                widget.focus_set()
                return
            self.controller.suspend_wake()
            self.controller.pause_auto_send()
            theme = self.root.theme
            p, px = theme.colors, theme.px
            x = widget.winfo_rootx() - window.winfo_rootx()
            y = widget.winfo_rooty() - window.winfo_rooty()
            ceiling, floor = self.picker_viewport(widget)
            below = y + widget.winfo_height()
            if below <= ceiling or y >= floor:
                return
            # Anchor to the visible part of a field clipped by its scroller.
            y, below = max(y, ceiling), min(below, floor)
            want = px(24) * min(len(entries), 6) + px(6)
            space_below, space_above = floor - below, y - ceiling
            opens_below = space_below >= want or space_below >= space_above
            height = min(want, space_below if opens_below else space_above)
            if height <= px(10):
                return
            top = below if opens_below else y - height
            scrollable = len(entries) > 6 or height < want
            frame = ttk.Frame(window, style="Surface.TFrame", padding=px(3))
            filled_selection = theme.contrast or getattr(theme, "glow_colour", "Lime").startswith("#")
            choice = Listbox(frame, borderwidth=0, highlightthickness=0, exportselection=False, relief="flat",
                             background=p["card"], foreground=p["fg"],
                             selectbackground=p["accent" if filled_selection else "accent_wash"],
                             selectforeground=p["on_accent" if filled_selection else "accent_ink"],
                             activestyle="none", font=theme.dialog_field_font)
            name = getattr(widget, "accessible_name", None) or "Choices"
            choice.accessible_name = name
            full_names = getattr(widget, "recipient_names", None)
            frame.picker, frame.option_labels = choice, tuple(label for label, _ in entries)
            is_combo = hasattr(widget, "current")
            selected = widget.current() if is_combo else -1
            width = widget.winfo_width() if is_combo else max(px(196), widget.winfo_width())
            if not is_combo and window.winfo_width() > width + px(12):
                x = max(px(6), min(x, window.winfo_width() - width - px(6)))
            label_width = (width - px(24 if scrollable else 12)) * 96 / theme.dpi
            for index, (label, _action) in enumerate(entries):
                mark = "✓ " if index == selected else "    "
                tail = label.rpartition(" · …")
                keep_tail = tail[1] + tail[2] if full_names and tail[1] else ""
                choice.insert("end", theme.trim(mark + label, label_width, theme.dialog_field_font,
                                                keep_tail=keep_tail))
            if scrollable:
                scrollbar = ttk.Scrollbar(frame, orient="vertical", command=choice.yview)
                scrollbar.pack(side="right", fill="y")
                choice.configure(yscrollcommand=scrollbar.set)
            choice.pack(side="left", fill="both", expand=True)
            first = frame.option_labels.index(active_label) if active_label in frame.option_labels else max(0, selected)
            choice.activate(first)
            choice.selection_set(first)
            choice.see(first)

            def announce(_event=None):
                cursor = choice.curselection()
                if full_names and cursor:
                    choice.accessible_name = "Recipient: " + full_names[cursor[0]]
                    if theme.accessibility is not None:
                        theme.accessibility.annotate(choice)

            choice.bind("<<ListboxSelect>>", announce)
            announce()

            def choose(event):
                if event.type.name == "ButtonRelease":
                    position = choice.nearest(event.y)
                    bounds = choice.bbox(position)
                    if bounds is None or not bounds[1] <= event.y < bounds[1] + bounds[3]:
                        return "break"
                else:
                    position = choice.index("active")
                self.close_dropdown(restore=True)
                entries[position][1]()
                return "break"

            def close(_event):
                self.close_dropdown(restore=True)
                return "break"

            for trigger in ("<ButtonRelease-1>", "<Return>", "<space>"):
                choice.bind(trigger, choose)
            for trigger in ("<Escape>", "<Tab>", "<Shift-Tab>", "<F4>"):
                choice.bind(trigger, close)
            frame.place(x=x, y=top, width=width, height=height)
            frame.lift()
            self.choice_overlay = frame, widget
            if hasattr(theme, "_glass_ink"):
                theme.glass_ink.cover = frame
                theme.glass_ink.queue()
            self.menu_open = True
            choice.focus_set()
            theme.annotate(frame)

        self.root.after_idle(show)

    def picker_viewport(self, widget):
        from .pages import inside

        window = self.popup
        page = getattr(self.pages, "current", None)
        dialog = getattr(page, "dialog", None)
        scroll_body = (getattr(dialog, "scroll_body", None) or dialog.body) if dialog else None
        if dialog and dialog.scroller is not None and inside(widget, scroll_body):
            view = dialog.scroller
            top = view.winfo_rooty() - window.winfo_rooty()
            return top, top + view.winfo_height()
        return 0, window.winfo_height()

    def close_scrolled_picker(self, dialog):
        from .pages import inside

        if self.choice_overlay is None or self.popup is None:
            return
        frame, widget = self.choice_overlay
        scroll_body = getattr(dialog, "scroll_body", None) or dialog.body
        if inside(widget, scroll_body):
            focused = self.popup.focus_displayof()
            if (focused is widget or inside(focused, frame)) and not self.passive:
                focus = getattr(dialog, "header_focus", None)
                if focus is not None:
                    focus.focus_set()
            self.close_dropdown()

    def close_dropdown(self, *, restore=False, field=None):
        if self.choice_overlay is None or field is not None and self.choice_overlay[1] is not field:
            return
        frame, widget = self.choice_overlay
        self.choice_overlay = None
        self.menu_open = False
        theme = self.root.theme
        if hasattr(theme, "_glass_ink"):
            theme.glass_ink.cover = None
            theme.glass_ink.queue()
        self.root.theme.clear_annotations(frame)
        frame.destroy()
        if restore and self.popup is not None and not self.passive and widget.winfo_viewable():
            widget.focus_set()

    def panel_pointer(self, event):
        from .pages import inside

        self.output_focus_kind(event, False)
        if self.choice_overlay and not (inside(event.widget, self.choice_overlay[0])
                                        or event.widget is self.choice_overlay[1]):
            self.close_dropdown()
        if self.speaker_output_open and self.pages is not None and self.pages.current is self.pages.home:
            home = self.pages.home
            popup = getattr(home, "speaker_popup", None)
            btn = getattr(home, "speaker_button", None)
            if not ((popup is not None and inside(event.widget, popup))
                    or (btn is not None and (event.widget is btn or inside(event.widget, btn)))):
                self.collapse_speaker_output()

    def tooltip(self, widget, name):
        from tkinter import ttk

        tip = None
        timer = None

        def hide(_event=None):
            nonlocal tip, timer
            if timer is not None:
                self.root.after_cancel(timer)
                timer = None
            if tip is not None:
                tip.destroy()
                tip = None

        def show():
            nonlocal tip, timer
            timer = None
            window = self.popup
            if tip is None and window is not None and widget.winfo_viewable():
                px = self.root.theme.px
                tip = ttk.Frame(window, style="TipSurface.TFrame", padding=(px(5), px(1)), takefocus=False)
                label = ttk.Label(tip, text=name, style="Tooltip.TLabel", takefocus=False,
                                  wraplength=max(px(100), window.winfo_width() - px(24)))
                label.pack()
                x = widget.winfo_rootx() - window.winfo_rootx()
                y = widget.winfo_rooty() - window.winfo_rooty()
                gap = px(4)
                width = label.winfo_reqwidth() + 2 * px(5)
                height = label.winfo_reqheight() + 2 * px(1)
                x += widget.winfo_width() - width
                x = max(gap, min(x, window.winfo_width() - width - gap))
                top = y - height - gap
                if top < gap:
                    top = y + widget.winfo_height() + gap
                    if name in ("Pin panel", "Unpin panel"):
                        x = max(gap, x - px(85))
                tip.place(x=x, y=max(gap, min(top, window.winfo_height() - height - gap)))
                tip.lift()

        def enter(_event):
            nonlocal timer
            if timer is None and tip is None:
                timer = self.root.after(700, show)

        for event in ("<Enter>", "<FocusIn>"):
            widget.bind(event, enter, add="+")
        for event in ("<Leave>", "<FocusOut>", "<Unmap>", "<Destroy>"):
            widget.bind(event, hide, add="+")
        return hide

    def close_panel(self):
        self.close_dropdown()
        if self.pages.sheet is not None:
            self.pages.sheet.on_back()
            return
        talk = self.controller.talk
        key = getattr(self.pages.current, "key", None)
        if key == "settings":
            if self.pages.current.on_back() is False or getattr(self.pages.current, "key", None) == "echo":
                return
        review = key == "echo"
        if talk.capture or talk.pending or talk.draft:
            self.controller.cancel_talk()
        if review:
            return
        if key == "pairing" and self.controller.backend:
            self.pages.current.on_back()
        self._dismiss()
        self.root.after_idle(self.shell.return_focus)

    def _escape(self, _event):
        if self.choice_overlay:
            self.close_dropdown(restore=True)
        elif self.speaker_output_open:
            self.collapse_speaker_output()
        elif self.controller.mic_active or self.controller.talk.capture or self.controller.talk.pending:
            self.controller.cancel_talk()
        elif self.pages.sheet is not None:
            self.pages.sheet.on_back()
        elif self.pages.current is not self.pages.home:
            page = self.pages.current
            if page.key == "pairing" and self.controller.backend is None:
                self._dismiss()
            else:
                page.on_back()
        else:
            self._dismiss()
        if _event is not None and self.popup is None:
            self.root.after_idle(self.shell.return_focus)
        return "break"

    def panel_limits(self):
        position = self.pinned_compact_position()
        if position is not None:
            area = self.shell.work_area(*position)
        elif not self.follows_anchor and self.popup.winfo_ismapped():
            area = self.shell.work_area(self.popup.winfo_rootx(), self.popup.winfo_rooty())
        else:
            area = self.anchor_work
        gap = self.root.theme.px(16)
        if area:
            return area.right - area.left - gap, area.bottom - area.top - gap
        return self.popup.winfo_screenwidth() - gap, self.popup.winfo_screenheight() - gap

    def update_elapsed(self, seconds):
        label = self.elapsed_label
        if label is not None and label.winfo_exists():
            text = f"{seconds // 60}:{seconds % 60:02d}"
            if label.cget("text") != text:
                label.configure(text=text)

    def refresh_theme(self, *, restyle=True):
        self.close_dropdown(restore=True)
        if restyle:
            self.rendered = None
            self.refresh_top()
        elif self.popup is not None and self.pages.current is self.pages.home:
            portrait = getattr(self.pages.home, "portrait_player", None)
            if portrait is not None:
                portrait.refresh_preferences()
                self.playback_lights.refresh()
                self.pages.home.refresh_playback_text()
        if self.controller.compact_talk is not None:
            self.controller.refresh_compact_talk()

    def panel_size(self):
        max_width, max_height = self.panel_limits()
        px = self.root.theme.px
        compact_home = (self.pages.current is self.pages.home
                        and getattr(self.pages.home, "compact_view", False) is True)
        custom = self.custom_size if (getattr(self, "custom_size", None) and not compact_home and self.pages.sheet is None) else None
        width_dip = custom[0] if custom else _DEFAULT_WIDTH_DIP
        if self.pages.sheet is not None:
            height = self.pages.sheet.winfo_reqheight() + self.pages.context_height
        elif compact_home:
            height = px(_COMPACT_HEIGHT_DIP)
            if self.pages.notice is not None:
                height += self.pages.notice.winfo_reqheight()
        elif self.pages.current is self.pages.home or getattr(self.pages.current, "key", None) in _WORKSPACE_PAGES:
            height = px(custom[1] if custom else _WORKSPACE_HEIGHT_DIP)
        else:
            height = self.pages.container.winfo_reqheight()
        return min(px(width_dip), max_width), min(max_height, max(px(100), height))

    def fit_panel(self):
        window = self.popup
        if window is None:
            return
        page = self.pages.sheet or self.pages.current
        dialog = getattr(page, "dialog", None)
        if dialog is not None:
            dialog.update_dimensions()
        if window.winfo_ismapped():
            if not self.fit_pending:
                self.fit_pending = True
                self.root.after_idle(self.fit_visible_panel, window)
        else:
            width, height = self.panel_size()
            window.geometry(f"{width}x{height}")

    def fit_visible_panel(self, window):
        self.fit_pending = False
        if self.popup is not window or not window.winfo_ismapped() or self.speaker_resize is not None:
            return
        # Re-read the active page and monitor after Tk settles; an earlier render may have
        # belonged to a different sheet or work area.
        width, height = self.panel_size()
        if ((window.winfo_width(), window.winfo_height()) != (width, height)
                or (self.needs_anchor and self.pinned_compact_position() is not None)):
            self.resize_panel(window, width, height)
        elif self.follows_anchor and self.needs_anchor:
            self.position_panel(window, *(self.anchor or self.root.winfo_pointerxy()))
        self.needs_anchor = False

    def set_compact(self, compact):
        if self.compact == compact or self.controller.talk_press is not None:
            return
        self.collapse_speaker_output()
        self.compact = compact
        self.controller.set_panel_compact(compact)
        self.rendered = None
        self.refresh_top()

    def toggle_pin(self, *, pointer=False):
        """Pin or unpin in one step. A pointer toggle comes from the pin hotspot and never takes focus."""
        self.close_dropdown()
        self.collapse_speaker_output()
        self.pinned = not self.pinned
        self.pin_hint_until = 0.0
        window = self.popup
        if (self.pinned and self.compact and window is not None and window.winfo_ismapped()
                and getattr(self.pages.home, "compact_view", False) is True):
            # Pin exactly where the strip is now, so the pinned strip never jumps.
            self.compact_position = (window.winfo_rootx(), window.winfo_rooty())
        self.controller.remember_pin(self.pinned, self.compact_position if self.compact else None)
        self.manually_positioned = True
        if window is None:
            return
        if not self.passive:
            window.attributes("-topmost", self.pinned or not self.taskbar_mode)
        self._sync_backdrop_focus()
        self._sync_resize_grip()
        window.update_idletasks()
        self.root.after_idle(self.frame_panel, window)
        if getattr(self.pages.current, "key", "") == "mic":
            from .panel import render_header

            page = self.pages.current
            page.header.destroy()
            render_header(self, page, self.controller.panel_data(), before=page.header_rule)
            self.pages.schedule()
        self.rendered = None
        self.refresh_top()
        self.pin_layer.refresh()
        if not (pointer or self.passive or self.pinned) and not (
                self.pages.current is self.pages.home and self.keyboard_focus and self.focus_in_panel()):
            self.popup.focus_force()

    def pin_hint_active(self):
        return self.pinned and time.monotonic() < self.pin_hint_until

    def pointer_hover(self, inside=None):
        """The hover poll saw the pointer enter or leave, or the pin hint ran out: redraw the reveal."""
        pages = self.pages
        if self.popup is None or pages is None or pages.current is not pages.home or pages.sheet is not None:
            return
        bar = getattr(pages.home, "window_tools", None)
        if bar is not None and bar.winfo_exists():
            bar.pointer(inside)

    def drag_header(self, widget):
        offset = ()

        def start(event):
            nonlocal offset
            self.controller.pause_auto_send()
            offset = (event.x_root - self.popup.winfo_rootx(), event.y_root - self.popup.winfo_rooty())

        def move(event):
            if offset:
                self.root.after_idle(self.move_panel, self.popup, event.x_root - offset[0], event.y_root - offset[1])

        widget.bind("<ButtonPress-1>", start)
        widget.bind("<B1-Motion>", move)

    def pinned_compact_position(self):
        if (self.pinned and self.compact_position is not None and self.compact_drag is None
                and self.pages and self.pages.current is self.pages.home and self.pages.sheet is None
                and getattr(self.pages.home, "compact_view", False) is True):
            return self.compact_position
        return None

    def start_compact_drag(self, event):
        window = self.popup
        if window is not None:
            self.controller.pause_auto_send()
            self.compact_drag = (event, window.winfo_rootx(), window.winfo_rooty())
            self.compact_drag_moved = False

    def move_compact_drag(self, event):
        if self.compact_drag is None or self.popup is None:
            return
        press, left, top = self.compact_drag
        dx, dy = event.x_root - press.x_root, event.y_root - press.y_root
        if not self.compact_drag_moved and max(abs(dx), abs(dy)) < self.root.theme.px(4):
            return
        position = self.shell.move(self.popup, left + dx, top + dy)
        if position is not None:
            self.manually_positioned = self.compact_drag_moved = True
            self.compact_position = position

    def finish_compact_drag(self, event):
        if self.compact_drag is None or event.widget is not self.compact_drag[0].widget:
            return
        self.compact_drag = None
        if self.pinned and self.compact_drag_moved:
            self.controller.remember_compact_position(self.compact_position)
        self.refresh_top()
        self.root.after_idle(self.pin_layer.refresh)

    def refresh_top(self):
        if not self.paint_pending and self.popup is not None and self.pages.current is self.pages.home:
            self.paint_pending = True
            self.root.after_idle(self.paint_top)

    def toggle_outputs(self):
        self.output_expanded = not self.output_expanded
        if not self.output_expanded:
            self.output_order = ()
        self.rendered = None
        self.refresh_top()

    def collapse_speaker_output(self):
        if not self.speaker_output_open:
            return
        self.speaker_output_open = False
        self.output_expanded = False
        self.output_order = ()
        self.rendered = None
        self.refresh_top()

    def toggle_speaker_output(self, *_args):
        if self.popup is None or self.pinned:
            return
        self.speaker_output_open = not self.speaker_output_open
        if not self.speaker_output_open:
            self.output_expanded = False
            self.output_order = ()
        self.rendered = None
        self.refresh_top()

    def paint_top(self):
        self.paint_pending = False
        if self.popup is None or self.pages.current is not self.pages.home or self.compact_drag is not None:
            return
        from tkinter import ttk
        from .pages import inside
        from .panel import render

        model = self.controller.panel_data()
        elapsed = model.pop("elapsed")
        self.update_elapsed(elapsed)
        # Keep the pressed widget alive until its release event.
        if self.controller.talk_press is not None and self.paint_talk is not None and (
                model["mic"] or model["opening"]):
            patch = getattr(self, "patch_outputs", None)
            if patch is not None:
                patch(model)
                # Release restores the ordinary Home model even if every field
                # returns to its pre-press value before the next repaint.
                self.rendered = None
            self.paint_talk(dict(model, elapsed=elapsed))
            if model["mic"] and not self.pages.home.compact_view:
                self.fit_panel()
            self.root.after_idle(self.annotate_panel, self.popup)
            return
        if model == self.rendered:
            return
        output_fields = {"output_pending", "output_notes", "output_feedback", "can_skip"}
        talk_fields = {"talk", "target", "reply_thread", "talk_key", "no_recipients"}
        patch_fields = output_fields | talk_fields | {
            "default_voice_name", "playback_voice_name", "playing", "portrait_confirmed_at",
        }
        patch = getattr(self, "patch_outputs", None)
        if patch is not None and self.rendered is not None and all(
                model.get(key) == self.rendered.get(key) for key in model.keys() - patch_fields
        ):
            output_changed = any(model.get(key) != self.rendered.get(key) for key in output_fields)
            talk_changed = any(model.get(key) != self.rendered.get(key) for key in talk_fields)
            self.rendered = model
            patch(model)
            if talk_changed and self.paint_talk is not None:
                self.paint_talk(dict(model, elapsed=elapsed))
            if output_changed:
                self.pages.schedule()
            return
        from .press import after_press

        # A rebuild would destroy the control under a press and lose its release; repaint after it.
        if after_press(self.pages.home, self.refresh_top, self.press_timers):
            return
        self.rendered = model
        focus = self.popup.focus_displayof() if self.pages.sheet is None else None
        focusable_types = (ttk.Button, ttk.Checkbutton, ttk.Radiobutton)
        content = self.pages.home
        if self.pages.notice is not None:
            self.pages.notice.pack_forget()
        preferred = getattr(content, "preferred_focus", None) if self.pages.sheet is None else None
        if self.pages.focus is content and isinstance(preferred, focusable_types) and preferred.winfo_exists():
            focus = preferred
        content.preferred_focus = None
        focus_key = None
        if isinstance(focus, focusable_types) and inside(focus, content):
            focus_key = getattr(focus, "focus_key", None) or focus.cget("text")
        viewport = vars(content).get("output_viewport")
        scroll = viewport.yview()[0] if viewport is not None and viewport.winfo_exists() else 0
        lights = getattr(self, "playback_lights", None)
        if lights is not None:
            lights.close()
            self.playback_lights = None
        for widget in content.winfo_children():
            self.root.theme.clear_annotations(widget)
            widget.destroy()
        self.patch_outputs = None
        self.paint_talk = self.talk_button = self.elapsed_label = None
        focus_output = focus_key[1] if isinstance(focus_key, tuple) and focus_key[0] == "output" else None
        render(self, content, dict(model, elapsed=elapsed, focus_output=focus_output))
        self.pages.place_notice()
        viewport = vars(content).get("output_viewport")
        if not self.presenting:
            self.popup.update_idletasks()
            if viewport is not None and scroll:
                viewport.yview_moveto(scroll)
            self.fit_panel()
        if self.popup.winfo_ismapped():
            self.root.after_idle(self.annotate_panel, self.popup)
        self._sync_resize_grip()
        self.root.after_idle(self.pin_layer.refresh)

        def buttons(parent):
            for widget in parent.winfo_children():
                if isinstance(widget, focusable_types):
                    yield widget
                yield from buttons(widget)

        if focus_key and self.pages.sheet is None and not self.passive:
            matching = next((widget for widget in buttons(content)
                             if (getattr(widget, "focus_key", None) or widget.cget("text")) == focus_key), None)
            if matching is not None:
                content.preferred_focus = None
                matching.focus_set()

    def _dismiss(self):
        self.close_dropdown()
        self.speaker_output_open = False
        if self.popup is not None:
            from .output import shortlist

            self.controller.stop_preview()
            self.controller.stop_recipient_watch()
            self.last_output_announcement = None
            self.last_spoken_frame = None
            if not self.controller.output_pending:
                self.controller.output_feedback = ""
            model = self.rendered or {}
            standard = tuple(row.id for row in shortlist(model.get("devices", ()), model.get("speaker_id", "")))
            if self.output_expanded or self.output_order != standard:
                self.rendered = None
                self.output_order = ()
            self.output_expanded = False
            self.controller.return_to_hidden = False
            self.controller.suspend_wake()
            talk = self.controller.talk
            if talk.capture or talk.pending or talk.draft:
                self.controller.cancel_talk()
            if self.pages.sheet is not None:
                self.pages.sheet.on_back()
            current = self.pages.current
            if getattr(current, "key", None) == "pairing":
                current.clear_secret()
                # Invalidate an in-flight pairing completion when its page closes.
                self.controller.dismiss("pairing")
            window, self.popup = self.popup, None
            self.presenting = False
            # Hiding is not unpinning: the preference stays, the native click-through goes.
            self.pin_layer.suspend()
            self.pin_hint_until = 0.0
            pause = getattr(current, "pause_thread_refresh", None)
            if pause is not None:
                pause()
            window.withdraw()
            if self.passive:
                self.root.after_idle(self.end_hidden_passive)
            self.last_visibility = time.monotonic()
            if not self.closed and window is self.panel:
                self.root.after_idle(self.stop_hidden_attention, window)

    def notify(self, message):
        if self.added and not self.closed:
            self.root.after_idle(self.shell.balloon, message)

    def _select(self, action):
        self.root.after_idle(lambda: None if self.closed else action())

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            lights = getattr(self, "playback_lights", None)
            if lights is not None:
                lights.close()
                self.playback_lights = None
            if self.retry is not None:
                self.root.after_cancel(self.retry)
            self._dismiss()
            self.pin_layer.close()
        finally:
            try:
                if self.review_visibility is not None:
                    self.review_visibility.close()
            finally:
                self.shell.close()
