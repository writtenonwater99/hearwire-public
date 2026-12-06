"""Win32 dispatch and timers for the tray. Load Tk when the first window opens."""
import atexit
import ctypes as c
from ctypes import wintypes as w
from functools import partial
from itertools import count
from queue import Empty, SimpleQueue

from .tray import _bind

WAKE = 0x8002
WM_QUIT = 0x0012
WM_INPUT = 0x00FF
WM_TIMER = 0x0113
WM_HOTKEY = 0x0312
WM_POWERBROADCAST = 0x0218
WM_DEVICECHANGE = 0x0219
WM_WTSSESSION_CHANGE = 0x02B1
WM_NCLBUTTONDOWN = 0x00A1
MODAL_MESSAGES = {0x0211, 0x0231, 0x0121}  # enter menu, move/resize, or modal idle
REVIEW_INPUT = {0x0007, 0x0100, 0x0104, 0x0201, 0x0203, 0x0204, 0x0206, 0x0207,
                0x0209, 0x020A, 0x020B, 0x020D, 0x020E, 0x0246}  # focus, keyboard, mouse, pointer
OBSERVED_MESSAGES = MODAL_MESSAGES | REVIEW_INPUT | {WM_QUIT, WM_NCLBUTTONDOWN}
HOTKEYS = {
    "Ctrl+Alt+Space": (3, 0x20),
    "Ctrl+Shift+Space": (6, 0x20),
    "Ctrl+Alt+F9": (3, 0x78),
    "Right Alt": (0, 0xA5),
    "Right Ctrl": (0, 0xA3),
}
SINGLE_MODIFIER_CODES = {0xA5, 0xA3}  # VK_RMENU, VK_RCONTROL
MODIFIER_HOLD_MS = 180


class _RAWINPUTDEVICE(c.Structure):
    _fields_ = [("usUsagePage", w.USHORT), ("usUsage", w.USHORT), ("dwFlags", w.DWORD), ("hwndTarget", w.HWND)]


class _RAWINPUTHEADER(c.Structure):
    _fields_ = [("dwType", w.DWORD), ("dwSize", w.DWORD), ("hDevice", w.HANDLE), ("wParam", w.WPARAM)]


class _RAWKEYBOARD(c.Structure):
    _fields_ = [("MakeCode", w.USHORT), ("Flags", w.USHORT), ("Reserved", w.USHORT),
                ("VKey", w.USHORT), ("Message", w.UINT), ("ExtraInformation", w.ULONG)]


class _RAWINPUTKEYBOARD(c.Structure):
    _fields_ = [("header", _RAWINPUTHEADER), ("keyboard", _RAWKEYBOARD)]


class MessageLoop:
    def __init__(self):
        user = c.WinDLL("user32", use_last_error=True)
        dpi_awareness = getattr(user, "SetProcessDpiAwarenessContext", None)
        if dpi_awareness is None or not dpi_awareness(c.c_void_p(-4)):  # per-monitor V2
            user.SetProcessDPIAware()
        self.post = _bind(user, "PostMessageW", w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        self.set_timer = _bind(user, "SetTimer", c.c_size_t, w.HWND, c.c_size_t, w.UINT, c.c_void_p)
        self.kill_timer = _bind(user, "KillTimer", w.BOOL, w.HWND, c.c_size_t)
        self.register_key = _bind(user, "RegisterHotKey", w.BOOL, w.HWND, c.c_int, w.UINT, w.UINT)
        self.unregister_key = _bind(user, "UnregisterHotKey", w.BOOL, w.HWND, c.c_int)
        self.register_raw_input = _bind(user, "RegisterRawInputDevices", w.BOOL,
                                        c.POINTER(_RAWINPUTDEVICE), w.UINT, w.UINT)
        self.get_raw_input = _bind(user, "GetRawInputData", w.UINT,
                                   w.HANDLE, w.UINT, c.c_void_p, c.POINTER(w.UINT), w.UINT)
        self.key_state = _bind(user, "GetAsyncKeyState", c.c_short, c.c_int)
        self.peek = _bind(user, "PeekMessageW", w.BOOL, c.POINTER(w.MSG), w.HWND, w.UINT, w.UINT, w.UINT)
        self.wait = _bind(user, "MsgWaitForMultipleObjectsEx", w.DWORD, w.DWORD,
                          c.c_void_p, w.DWORD, w.DWORD, w.DWORD)
        self.translate = _bind(user, "TranslateMessage", w.BOOL, c.POINTER(w.MSG))
        self.dispatch = _bind(user, "DispatchMessageW", w.LPARAM, c.POINTER(w.MSG))
        self.hwnd = None
        self.tk = None
        self.tk_visible = None
        self.theme = None
        self.theme_preference = "system"
        self.skin = None  # Frosted dark / Frosted light / Clear glass; None follows Windows.
        self.greyscale_face = False
        self.amp_hair_speaking = False
        self.show_portrait = True
        self.ui_scale = 1.0
        self.hair_tint = "Lilac"
        self.glow_colour = "Lime"
        self.accent_colors = True
        self.low_resource = False
        self.backdrop_opacity = None  # The theme's default until App reads the setting.
        self.theme_changed = None
        self.closed = False
        self.disposed = False
        self.work = SimpleQueue()
        self.timers = {}
        self.serial = count(1)
        self.hotkeys = {}
        self._raw_modifier = None  # (id, code, callback)
        self._mod_down = False
        self._mod_cancelled = False
        self._mod_fired = False
        self._mod_timer = None
        self.power = None
        self.errors = None
        self.on_error = None
        self.session_lock = None
        self.quit_seen = False
        self.native_hooks = None
        self.before_modal = None
        self.review_input_window = None
        self.activation_guard = None
        self.fatal_trace = None
        self.activation = None
        self.on_activate = None
        self.check_signal = _bind(c.WinDLL("kernel32"), "WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
        atexit.register(self._close_at_exit)

    def report_error(self, source, error, tb=None, *, streak=None):
        try:
            on_error = getattr(self, "on_error", None)
            if on_error is not None:
                on_error()
        except Exception as cleanup:
            self.errors.record("capture-cleanup", cleanup)
        if streak is not None:
            self.errors.record(source, error, tb, streak=streak)
        elif tb is None:
            self.errors.record(source, error)
        else:
            self.errors.record(source, error, tb)

    def invoke(self, callback, source=None):
        streak = None
        if source is None:
            source = "ui-dispatch"
            work = callback.func if isinstance(callback, partial) else callback
            streak = getattr(work, "__code__", type(work))
        try:
            result = callback()
        except Exception as exc:
            if self.errors is None:
                raise
            self.report_error(source, exc, streak=streak)
        else:
            if self.errors is not None:
                if streak is None:
                    self.errors.recovered(source)
                else:
                    self.errors.recovered(source, streak=streak)
            return result

    def watch_session(self):
        wts = c.windll.wtsapi32
        self.unwatch_session = _bind(wts, "WTSUnRegisterSessionNotification", w.BOOL, w.HWND)
        register = _bind(wts, "WTSRegisterSessionNotification", w.BOOL, w.HWND, w.DWORD)
        return bool(register(self.hwnd, 0))

    def watch_modal(self, before_modal, *, interaction_window=None):
        """Pause a countdown before Windows enters a native tracking loop."""
        if not self.install_native_hooks():
            return None
        self.before_modal = before_modal
        self.review_input_window = interaction_window

        def close():
            if self.before_modal is before_modal:
                self.before_modal = None
                self.review_input_window = None
            if self.tk is None and self.native_hooks is not None:
                self.native_hooks()
                self.native_hooks = None

        return close

    def block_activation(self):
        """Keep Tk's first wrapper (including its implicit focus requests) passive."""
        user, kernel = c.WinDLL("user32"), c.WinDLL("kernel32")
        proc = c.WINFUNCTYPE(w.LPARAM, c.c_int, w.WPARAM, w.LPARAM)
        install = _bind(user, "SetWindowsHookExW", w.HANDLE, c.c_int, proc, w.HMODULE, w.DWORD)
        remove = _bind(user, "UnhookWindowsHookEx", w.BOOL, w.HANDLE)
        next_hook = _bind(user, "CallNextHookEx", w.LPARAM, w.HANDLE, c.c_int, w.WPARAM, w.LPARAM)
        thread = _bind(kernel, "GetCurrentThreadId", w.DWORD)

        @proc
        def guard(code, wp, lp):
            if code in (5, 9):  # HCBT_ACTIVATE, HCBT_SETFOCUS, on this tray thread only
                return 1
            return next_hook(None, code, wp, lp)

        handle = install(5, guard, None, thread())  # WH_CBT
        if not handle:
            return False
        self.activation_guard = (remove, handle, guard)
        return True

    def unblock_activation(self):
        if self.activation_guard is not None:
            remove, handle, _guard = self.activation_guard
            if not remove(handle):
                raise OSError("Could not detach the tray activation guard")
            self.activation_guard = None

    def native_message(self, hwnd, message):
        """Called by native hooks: change flags and queue work only. Never enter Tk."""
        if message == WM_QUIT:
            self.quit_seen = True
        callback = self.before_modal
        if callback is not None and (message in MODAL_MESSAGES or message == WM_NCLBUTTONDOWN or (
                message in REVIEW_INPUT and self.review_input_window is not None and hwnd
                and self.window_root(hwnd, 2) == self.review_input_window)):
            try:
                callback()
            except Exception as error:
                self.after_idle(self.report_error, "modal-window", error)

    def install_native_hooks(self):
        if self.native_hooks is not None:
            return True
        class Message(c.Structure):
            _fields_ = [("lp", w.LPARAM), ("wp", w.WPARAM), ("number", w.UINT), ("hwnd", w.HWND)]

        user = c.WinDLL("user32", use_last_error=True)
        kernel = c.WinDLL("kernel32")
        proc = c.WINFUNCTYPE(w.LPARAM, c.c_int, w.WPARAM, w.LPARAM)
        install = _bind(user, "SetWindowsHookExW", w.HANDLE, c.c_int, proc, w.HMODULE, w.DWORD)
        remove = _bind(user, "UnhookWindowsHookEx", w.BOOL, w.HANDLE)
        next_hook = _bind(user, "CallNextHookEx", w.LPARAM, w.HANDLE, c.c_int, w.WPARAM, w.LPARAM)
        thread_id = _bind(kernel, "GetCurrentThreadId", w.DWORD)
        self.window_root = _bind(user, "GetAncestor", w.HWND, w.HWND, w.UINT)

        @proc
        def sent(code, wp, lp):
            if code >= 0 and lp:
                event = c.cast(lp, c.POINTER(Message)).contents
                if event.number in OBSERVED_MESSAGES:
                    self.native_message(event.hwnd, event.number)
            return next_hook(None, code, wp, lp)

        @proc
        def queued(code, wp, lp):
            if code == 0 and wp == 1 and lp:
                event = c.cast(lp, c.POINTER(w.MSG)).contents
                if event.message in OBSERVED_MESSAGES:
                    self.native_message(event.hWnd, event.message)
            return next_hook(None, code, wp, lp)

        thread = thread_id()
        sent_hook = install(4, sent, None, thread)  # WH_CALLWNDPROC
        if not sent_hook:
            return False
        queued_hook = install(3, queued, None, thread)  # WH_GETMESSAGE
        if not queued_hook:
            remove(sent_hook)
            return False

        def close():
            remove(queued_hook)
            remove(sent_hook)
            # Retain both callbacks until the hooks are removed.
            return sent, queued

        self.native_hooks = close
        return True

    def call_soon(self, callback):
        if not self.closed:
            self.work.put(callback)
            self.post(self.hwnd, WAKE, 0, 0)

    def after_idle(self, callback, *args):
        self.call_soon(partial(callback, *args))

    def after(self, delay, callback):
        serial = next(self.serial)
        if not self.set_timer(self.hwnd, serial, delay, None):
            raise c.WinError(c.get_last_error())
        self.timers[serial] = callback
        return serial

    def after_cancel(self, serial):
        self.kill_timer(self.hwnd, serial)
        self.timers.pop(serial, None)

    def _clear_mod_timer(self):
        if self._mod_timer is not None:
            self.after_cancel(self._mod_timer)
            self._mod_timer = None

    def _set_raw_keyboard(self, enabled):
        if not self.hwnd:
            return False
        dev = _RAWINPUTDEVICE(
            usUsagePage=0x01,
            usUsage=0x06,
            dwFlags=0x00000100 if enabled else 0x00000001,  # RIDEV_INPUTSINK / RIDEV_REMOVE
            hwndTarget=self.hwnd if enabled else None,
        )
        return bool(self.register_raw_input(c.byref(dev), 1, c.sizeof(_RAWINPUTDEVICE)))

    def _fire_held_modifier(self):
        self._mod_timer = None
        entry = self._raw_modifier
        if entry is None or not self._mod_down or self._mod_cancelled or self._mod_fired:
            return
        _id, code, callback = entry
        if not (self.key_state(code) & 0x8000):
            self._mod_down = False
            return
        self._mod_fired = True
        self.work.put(callback)
        self.pause_shortcut()

    @staticmethod
    def _raw_vkey(kb):
        vkey, flags = kb.VKey, kb.Flags
        if vkey == 0x12:  # VK_MENU
            return 0xA5 if (flags & 0x02) else 0xA4
        if vkey == 0x11:  # VK_CONTROL
            return 0xA3 if (flags & 0x02) else 0xA2
        return vkey

    def _other_modifiers_held(self, target_code):
        others = (0xA2, 0xA3, 0xA4, 0xA5, 0x10, 0x5B, 0x5C)
        return any(vk != target_code and (self.key_state(vk) & 0x8000) for vk in others)

    def _handle_raw_input(self, lp):
        entry = self._raw_modifier
        if entry is None or not lp:
            return False
        size = w.UINT(c.sizeof(_RAWINPUTKEYBOARD))
        raw = _RAWINPUTKEYBOARD()
        copied = self.get_raw_input(w.HANDLE(lp), 0x10000003, c.byref(raw), c.byref(size),
                                    c.sizeof(_RAWINPUTHEADER))
        if copied == 0xFFFFFFFF or raw.header.dwType != 1:  # RIM_TYPEKEYBOARD == 1
            return False
        kb = raw.keyboard
        vk = self._raw_vkey(kb)
        if vk == 0xFF:
            return False
        up = bool(kb.Flags & 0x01)
        _id, target_code, callback = entry
        if vk == target_code:
            if not up:
                if not self._mod_down:
                    self._mod_down = True
                    self._mod_fired = False
                    self._mod_cancelled = self._other_modifiers_held(target_code)
                    self._clear_mod_timer()
                    if not self._mod_cancelled:
                        self._mod_timer = self.after(MODIFIER_HOLD_MS, self._fire_held_modifier)
            else:
                was_down = self._mod_down
                cancelled = self._mod_cancelled
                fired = self._mod_fired
                self._mod_down = False
                self._mod_cancelled = False
                self._mod_fired = False
                self._clear_mod_timer()
                if was_down and not cancelled and not fired:
                    def tap_dispatch():
                        try:
                            callback(tapped=True)
                        except TypeError:
                            callback()
                    self.work.put(tap_dispatch)
                    self.pause_shortcut()
            return True
        if not up and self._mod_down and not self._mod_fired:
            # Another key was pressed alongside the modifier (chord / AltGr) -> cancel Talk trigger.
            self._mod_cancelled = True
            self._clear_mod_timer()
        return False

    def key(self, id, modifiers=0, code=0, callback=None):
        if self._raw_modifier is not None and self._raw_modifier[0] == id:
            self._clear_mod_timer()
            self._raw_modifier = None
            self._mod_down = self._mod_cancelled = self._mod_fired = False
            self._set_raw_keyboard(False)
            self.hotkeys.pop(id, None)
        elif id in self.hotkeys:
            self.unregister_key(self.hwnd, id)
            self.hotkeys.pop(id)
        if callback is None:
            return True
        if modifiers == 0 and code in SINGLE_MODIFIER_CODES:
            if not self._set_raw_keyboard(True):
                return False
            self._raw_modifier = (id, code, callback)
            self.hotkeys[id] = callback
            return True
        if not self.register_key(self.hwnd, id, modifiers | 0x4000, code):  # MOD_NOREPEAT
            return False
        self.hotkeys[id] = callback
        return True

    def pause_shortcut(self):
        if self.review_input_window is not None and self.before_modal is not None:
            self.before_modal()

    def message(self, message, wp, _lp):
        if self.closed:
            return False
        if message == WAKE:
            return True
        if message == WM_INPUT:
            return self._handle_raw_input(_lp)
        if message in (0x0015, 0x001A, 0x031A) and self.theme is not None:
            self.work.put(self.refresh_theme)
            return False
        if message == WM_TIMER:
            work = self.timers.get(wp)
            if work:
                self.after_cancel(wp)
                self.work.put(work)
                return True
        if message == WM_HOTKEY:
            work = self.hotkeys.get(wp)
            if work:
                self.work.put(work)
                if wp in (1, 2):
                    self.pause_shortcut()
                return True
        if message == WM_POWERBROADCAST and self.power and wp in (4, 7, 18):
            self.work.put(lambda: self.power(wp == 4))
            if wp == 4:
                self.pause_shortcut()
            return True
        if message == WM_DEVICECHANGE and getattr(self, "devices_changed", None) and wp in (7, 0x8004):
            self.work.put(self.devices_changed)
            self.pause_shortcut()
            return True
        if message == WM_WTSSESSION_CHANGE and self.session_lock and wp in (7, 8):
            self.work.put(lambda: self.session_lock(wp == 7))
            if wp == 7:
                self.pause_shortcut()
            return True
        return False

    def tk_root(self):
        if self.tk is None:
            import tkinter as tk

            if not self.install_native_hooks():
                raise OSError("Cannot follow Windows modal events for Hearwire")
            self.tk = tk.Tk()
            if self.errors is not None:
                self.tk.report_callback_exception = lambda _type, exc, tb: self.report_error("tk-callback", exc, tb)
            self.tk.withdraw()
            from .theme import Theme

            self.theme = Theme(self.tk, defer=self.after_idle, preference=self.theme_preference,
                               opacity=self.backdrop_opacity, accent_colors=self.accent_colors, low_resource=self.low_resource,
                               greyscale_face=self.greyscale_face, hair_tint=self.hair_tint, glow_colour=self.glow_colour,
                               ui_scale=self.ui_scale, amp_hair_speaking=self.amp_hair_speaking, skin=self.skin)
            # The glass catcher's window procedure runs inside dooneevent; it hands Tk work here.
            self.theme.backdrop.defer = self.after_idle
        return self.tk

    def set_backdrop_opacity(self, value):
        """Show the backdrop opacity now, on the live panel and on every later one."""
        self.backdrop_opacity = value
        if self.theme is not None:
            self.theme.set_backdrop_opacity(value)

    def winfo_pointerxy(self):
        return self.tk_root().winfo_pointerxy()

    def refresh_theme(self):
        self.theme.preference = self.theme_preference
        self.theme.skin = getattr(self, "skin", None)
        self.theme.greyscale_face = self.greyscale_face
        self.theme.amp_hair_speaking = self.amp_hair_speaking
        self.theme.hair_tint, self.theme.glow_colour = self.hair_tint, self.glow_colour
        self.theme.accent_colors = self.accent_colors
        self.theme.low_resource_preference = self.low_resource
        if self.theme.refresh() and self.theme_changed is not None:
            self.theme_changed(restyle=self.theme.styles_changed)

    def run(self):
        reason = "exception"
        try:
            reason = self.pump()
        finally:
            if self.errors is not None:
                self.errors.note(reason)

    def pump(self):
        message = w.MSG()
        while not self.closed:
            if self.activation and self.check_signal(self.activation, 0) == 0:
                self.work.put(self.on_activate)
            if self.tk is None:
                for _ in range(64):
                    if not self.peek(c.byref(message), None, 0, 0, 1):  # PM_REMOVE
                        break
                    if message.message == WM_QUIT:
                        return "WM_QUIT"
                    self.translate(c.byref(message))
                    self.dispatch(c.byref(message))
                    if self.closed:
                        return "closed"
                    if not self.work.empty():
                        break
            else:
                import _tkinter

                for _ in range(64):
                    serviced = self.invoke(lambda: self.tk.dooneevent(_tkinter.DONT_WAIT), "tk-poll")
                    if self.quit_seen:
                        return "WM_QUIT"
                    if self.closed:
                        return "closed"
                    if not serviced or not self.work.empty():
                        break
            # A native tracking loop returns inside the dispatch that started it.
            # Run work after dooneevent returns, regardless of posted enter/exit messages.
            did_work = False
            for _ in range(64):
                try:
                    work = self.work.get_nowait()
                except Empty:
                    break
                did_work = True
                self.invoke(work)
                if self.closed:
                    return "closed"
            if did_work and self.fatal_trace is not None:
                self.fatal_trace.trim()
            if self.work.empty():
                # Tcl timers need service while windows are open. A hidden
                # clipboard owner has no periodic work.
                visible = self.tk_visible() if self.tk_visible is not None else self.tk and self.tk.children
                timeout = 40 if visible else 0xffffffff
                # The auto-reset activation event also wakes a hidden, Tk-free tray.
                # Wait with a peek so its signal is consumed exactly once.
                handles = (w.HANDLE * 1)(self.activation) if self.activation else None
                result = self.wait(bool(handles), handles, timeout, 0x04ff, 4)
                if handles and result == 0:
                    self.work.put(self.on_activate)
                if result == 0xffffffff:  # QS_ALLINPUT | MWMO_INPUTAVAILABLE
                    raise c.WinError(c.get_last_error())
        return "closed"

    def close(self):
        atexit.unregister(self._close_at_exit)
        self._close_at_exit()

    def _close_at_exit(self):
        if self.disposed:
            return
        self.disposed = True
        self.closed = True
        try:
            # Tk destroys its native windows during teardown. Remove the hooks
            # while their Python callbacks are still alive, before that dispatch.
            if self.native_hooks is not None:
                self.native_hooks()
                self.native_hooks = None
            self.unblock_activation()
            for serial in tuple(self.timers):
                self.after_cancel(serial)
            for id in tuple(self.hotkeys):
                self.key(id)
        finally:
            if self.tk is not None:
                try:
                    if self.theme is not None:
                        self.theme.clear_annotations(self.tk)
                        self.theme.close()
                finally:
                    self.tk.destroy()
