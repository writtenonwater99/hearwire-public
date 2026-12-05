"""Name Tk's existing HWNDs through Windows Active Accessibility."""
import ctypes as c
from ctypes import wintypes as w
from uuid import UUID

from .tray import _bind

CLIENT = 0xFFFFFFFC
ROLES = {"TButton": 0x2B, "TCheckbutton": 0x2C, "TRadiobutton": 0x2D, "TCombobox": 0x2E,
         "TEntry": 0x2A, "Text": 0x2A, "TLabel": 0x29, "Label": 0x29, "TFrame": 0x14, "Listbox": 0x21, "Slider": 0x33}
CONTROLS = frozenset(("TButton", "TCheckbutton", "TRadiobutton", "TCombobox", "TEntry", "Text", "Listbox", "Slider"))


class Guid(c.Structure):
    _fields_ = [("bytes", c.c_byte * 16)]

    @classmethod
    def parse(cls, value):
        return cls.from_buffer_copy(UUID(value).bytes_le)


class Variant(c.Structure):
    _fields_ = [("kind", w.WORD), ("reserved", w.WORD * 3), ("value", c.c_ssize_t), ("extra", c.c_void_p)]


NAME = Guid.parse("608d3df8-8128-4aa7-a428-f55e49267291")
ROLE = Guid.parse("cb905ff2-7bd1-4c05-b3c8-e6c241364d70")
STATE = Guid.parse("a8d4d5b0-0a21-42d0-a5c0-514e984f457b")
VALUE = Guid.parse("123fe443-211a-4615-9527-c45a7e93717a")
PROPERTIES = (Guid * 4)(NAME, ROLE, STATE, VALUE)
CLSID = Guid.parse("b5f8350b-0548-48b1-a6ee-88bd00b4a5e7")
IID = Guid.parse("6e26e776-04f0-495d-80e4-3330352e3169")


def method(instance, slot, result, *args):
    table = c.cast(instance, c.POINTER(c.POINTER(c.c_void_p))).contents
    return c.WINFUNCTYPE(result, c.c_void_p, *args)(table[slot])


class Accessibility:
    def __init__(self, *, defer=None):
        self.defer = defer
        ole = c.windll.ole32
        initialize = _bind(ole, "CoInitializeEx", c.c_long, c.c_void_p, w.DWORD)
        self.initialized = initialize(None, 2) >= 0  # apartment-threaded
        self.uninitialize = _bind(ole, "CoUninitialize", None)
        create = _bind(ole, "CoCreateInstance", c.c_long, c.POINTER(Guid), c.c_void_p,
                       w.DWORD, c.POINTER(Guid), c.POINTER(c.c_void_p))
        self.instance = c.c_void_p()
        if create(c.byref(CLSID), None, 1, c.byref(IID), c.byref(self.instance)) < 0:
            return
        prefix = (w.HWND, w.DWORD, w.DWORD, Guid)
        self.number = method(self.instance, 6, c.c_long, *prefix, Variant)
        self.string = method(self.instance, 7, c.c_long, *prefix, w.LPCWSTR)
        self.clear = method(self.instance, 9, c.c_long, w.HWND, w.DWORD, w.DWORD,
                            c.POINTER(Guid), c.c_int)
        self.notify = _bind(c.windll.user32, "NotifyWinEvent", None, w.DWORD, w.HWND, w.LONG, w.LONG)

    def close(self):
        if self.instance:
            method(self.instance, 2, w.ULONG)(self.instance)
            self.instance = None
        if self.initialized:
            self.uninitialize()
            self.initialized = False

    def annotate(self, widget, *, focused=None):
        if self.defer:
            self.defer(self._annotate, widget, focused)
        else:
            self._annotate(widget, focused)

    def _annotate(self, widget, focused):
        if not self.instance or not widget.winfo_exists():
            return
        # A drawn control, such as a Canvas slider, names the control it stands for.
        kind = getattr(widget, "accessible_kind", None) or widget.winfo_class()
        if kind not in ROLES:
            return
        name = getattr(widget, "accessible_name", None)
        if name is None and "text" in widget.keys():
            name = widget.cget("text")
        if not name:
            return
        hwnd = widget.winfo_id()
        state = 0
        if kind in CONTROLS:
            state |= 0x100000  # focusable
            if hasattr(widget, "instate"):
                if widget.instate(["disabled"]):
                    state |= 1  # unavailable
                if widget.instate(["selected"]) and kind in ("TCheckbutton", "TRadiobutton"):
                    state |= 0x10  # checked
            if kind == "Text":
                state |= 0x40  # readonly
            if kind == "TEntry" and widget.cget("show"):
                state |= 0x20000000  # protected
            if focused is None:
                focused = widget.focus_displayof() is widget
            if focused:
                state |= 4
        expanded = getattr(widget, "accessible_expanded", None)
        if expanded is not None:
            state |= 0x200 if expanded else 0x400  # Expanded or collapsed.
        old = getattr(widget, "_accessible_properties", None)
        if not getattr(widget, "_accessible_bound", False):
            widget._accessible_bound = True
            widget.bind("<Destroy>", lambda event: self.clear_widget(event.widget), add="+")
            if kind in CONTROLS:
                widget.bind("<FocusIn>", lambda event: self.annotate(event.widget, focused=True), add="+")
                widget.bind("<FocusOut>", lambda event: self.annotate(event.widget, focused=False), add="+")
        if old is None or old[0] != hwnd:
            self.number(self.instance, hwnd, CLIENT, 0, ROLE,
                        Variant(3, value=getattr(widget, "accessible_role", ROLES[kind])))
        if old is None or old[:2] != (hwnd, name):
            self.string(self.instance, hwnd, CLIENT, 0, NAME, name)
            if old:
                self.notify(0x800C, hwnd, -4, 0)  # name changed
        if old is None or (old[0], old[2]) != (hwnd, state):
            self.number(self.instance, hwnd, CLIENT, 0, STATE, Variant(3, value=state))
            if old:
                self.notify(0x800A, hwnd, -4, 0)  # state changed
        value = getattr(widget, "accessible_value", None)
        if value is not None and (old is None or len(old) < 4 or (old[0], old[3]) != (hwnd, value)):
            self.string(self.instance, hwnd, CLIENT, 0, VALUE, value)
            if old:
                self.notify(0x800E, hwnd, -4, 0)  # value changed
        widget._accessible_properties = hwnd, name, state, value

    def announce(self, widget):
        if self.instance and widget.winfo_exists() and widget.winfo_viewable():
            widget.accessible_role = 0x08  # alert
            self._annotate(widget, None)
            self.notify(0x0002, widget.winfo_id(), -4, 0)  # EVENT_SYSTEM_ALERT

    def tree(self, window):
        pending = list(window.winfo_children())
        while pending:
            widget = pending.pop()
            pending.extend(widget.winfo_children())
            self._annotate(widget, None)

    def clear_widget(self, widget):
        recorded = getattr(widget, "_accessible_properties", None)
        if recorded is not None and self.instance:
            self.clear(self.instance, recorded[0], CLIENT, 0, PROPERTIES, len(PROPERTIES))
            del widget._accessible_properties

    def clear_tree(self, window):
        pending = [window]
        while pending:
            widget = pending.pop()
            pending.extend(widget.winfo_children())
            self.clear_widget(widget)
