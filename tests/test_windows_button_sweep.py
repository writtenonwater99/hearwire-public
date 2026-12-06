"""One press, one action: the tray's native menu, Health, pairing, talk key, microphone and voice pickers.

Each test drives the real App and Tray on real Tk widgets. The notification icon's window procedure,
the Win32 popup menu and the panel's own dropdown run for real. The hub is a fake object or the
loopback fixture hub, Shell_NotifyIcon is recorded (never sent to Explorer), hotkeys are recorded
(never registered), device lists are fixed, and nothing opens a microphone or plays audio.

Run these on a private desktop (see the module's `run_on_private_desktop` users) so menus and
panels never appear on the owner's screen.
"""
import ctypes as c
from ctypes import wintypes as w
import os
from queue import Empty, SimpleQueue
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from test_windows_voice_remote import voice_hub  # noqa: F401  (loopback hub fixture)

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows tray widgets")

_CALLBACK = 0x8001
_CONTEXT_MENU, _SELECT = 0x007B, 0x0400  # NOTIFYICON_VERSION_4 events
TOKEN = "A" * 43


# Win32 helpers ---------------------------------------------------------------------------------

def _user():
    from desktop.windows.tray import _bind

    user = c.WinDLL("user32", use_last_error=True)
    kernel = c.WinDLL("kernel32")
    enum_proc = c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    timer_proc = c.WINFUNCTYPE(None, w.HWND, w.UINT, c.c_size_t, w.DWORD)
    return SimpleNamespace(
        enum_proc=enum_proc, timer_proc=timer_proc,
        thread=_bind(kernel, "GetCurrentThreadId", w.DWORD),
        windows=_bind(user, "EnumThreadWindows", w.BOOL, w.DWORD, enum_proc, w.LPARAM),
        kind=_bind(user, "GetClassNameW", c.c_int, w.HWND, w.LPWSTR, c.c_int),
        visible=_bind(user, "IsWindowVisible", w.BOOL, w.HWND),
        set_timer=_bind(user, "SetTimer", c.c_size_t, w.HWND, c.c_size_t, w.UINT, timer_proc),
        kill_timer=_bind(user, "KillTimer", w.BOOL, w.HWND, c.c_size_t),
        end_menu=_bind(user, "EndMenu", w.BOOL),
        send=_bind(user, "SendMessageW", c.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM),
        post=_bind(user, "PostMessageW", w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM),
        count=_bind(user, "GetMenuItemCount", c.c_int, w.HMENU),
        text=_bind(user, "GetMenuStringW", c.c_int, w.HMENU, w.UINT, w.LPWSTR, c.c_int, w.UINT),
        state=_bind(user, "GetMenuState", w.UINT, w.HMENU, w.UINT, w.UINT),
        default=_bind(user, "GetMenuDefaultItem", w.UINT, w.HMENU, w.UINT, w.UINT),
        input_desktop=_bind(user, "OpenInputDesktop", w.HANDLE, w.DWORD, w.BOOL, w.DWORD),
        thread_desktop=_bind(user, "GetThreadDesktop", w.HANDLE, w.DWORD),
        object_name=_bind(user, "GetUserObjectInformationW", w.BOOL, w.HANDLE, c.c_int, c.c_void_p,
                          w.DWORD, c.POINTER(w.DWORD)),
        close_desktop=_bind(user, "CloseDesktop", w.BOOL, w.HANDLE),
    )


def desktop_name(user, handle):
    buffer = c.create_unicode_buffer(256)
    needed = w.DWORD()
    user.object_name(handle, 2, buffer, c.sizeof(buffer), c.byref(needed))  # UOI_NAME
    return buffer.value


@pytest.fixture(scope="module")
def private_desktop():
    """Refuse to run where a menu or panel would reach the owner's input desktop."""
    user = _user()
    mine = desktop_name(user, user.thread_desktop(user.thread()))
    if not mine.startswith("Hearwire-"):
        pytest.skip("Run on a private Hearwire-* desktop (thread desktop is %r)" % mine)
    return mine


def drive_native_menu(shell, event, choose):
    """Click the notification icon through its real window procedure and answer the Win32 menu.

    `choose(items)` receives [(label, flags)] read from the live HMENU and returns an index to
    select with the keyboard, or None to dismiss the menu with Escape."""
    user = _user()
    thread = user.thread()
    seen, errors = [], []
    found = []

    @user.enum_proc
    def find(handle, _):
        name = c.create_unicode_buffer(32)
        if user.visible(handle) and user.kind(handle, name, len(name)) and name.value == "#32768":
            found.append(handle)
            return False
        return True

    deadline = time.monotonic() + 3

    @user.timer_proc
    def answer(_hwnd, _message, serial, _time):
        found.clear()
        user.windows(thread, find, 0)
        if not found:
            if time.monotonic() > deadline:
                user.kill_timer(None, serial)
                errors.append("The native menu did not map")
            return
        user.kill_timer(None, serial)
        try:
            menu_hwnd = found[0]
            menu = user.send(menu_hwnd, 0x01E1, 0, 0)  # MN_GETHMENU
            items = []
            for index in range(user.count(menu)):
                buffer = c.create_unicode_buffer(128)
                user.text(menu, index, buffer, len(buffer), 0x400)  # MF_BYPOSITION
                items.append((buffer.value or None, user.state(menu, index, 0x400)))
            seen.append(dict(items=items, default=user.default(menu, 1, 0)))
            index = choose(items)
            if index is None:
                user.post(menu_hwnd, 0x0100, 0x1B, 0)  # WM_KEYDOWN Escape
            else:
                user.send(menu_hwnd, 0x01E5, index, 0)  # MN_SELECTITEM
                user.post(menu_hwnd, 0x0100, 0x0D, 0)  # WM_KEYDOWN Return
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(exc)
            user.end_menu()

    timer = user.set_timer(None, 0, 60, answer)
    assert timer
    try:
        # The same message Explorer sends; dispatch queues the menu after Tk's current event.
        user.send(shell.hwnd, _CALLBACK, 0, event)
        pump(0.3)
    finally:
        user.kill_timer(None, timer)
    assert not errors, errors
    return seen


# Tk helpers ------------------------------------------------------------------------------------

_TK = None
_SOON = SimpleQueue()  # MessageLoop.call_soon: any thread hands work to the Tk thread.


def pump(seconds=0.05):
    end = time.monotonic() + seconds
    while True:
        while True:
            try:
                work = _SOON.get_nowait()
            except Empty:
                break
            work()
        _TK.update()
        if time.monotonic() >= end:
            return
        time.sleep(0.01)


def wait_for(predicate, seconds=2.0):
    end = time.monotonic() + seconds
    while not predicate():
        if time.monotonic() > end:
            raise AssertionError("Timed out waiting for the tray")
        pump(0.02)


def descendants(window):
    from tools.perf.windows_tray_evidence import descendants as walk

    return list(walk(window))


def control(window, cls, *, text=None, name=None):
    for widget in descendants(window):
        if widget.winfo_class() != cls:
            continue
        if text is not None and widget.cget("text") != text:
            continue
        if name is not None and getattr(widget, "accessible_name", None) != name:
            continue
        return widget
    return None


def scroll_into_view(app, widget):
    """Turn the mouse wheel over the page until the control is inside its scrolled viewport."""
    for _ in range(40):
        top, bottom = app.tray.picker_viewport(widget)
        y = widget.winfo_rooty() - app.tray.popup.winfo_rooty()
        if top <= y and y + widget.winfo_height() <= bottom:
            return
        widget.event_generate("<MouseWheel>", delta=-120 if y > top else 120)
        pump()
    raise AssertionError("The control never scrolled into view")


def press(widget, *, outside=False):
    """A pointer press and release through the widget's real Tk bindings (no system pointer)."""
    widget.update_idletasks()
    x, y = max(1, widget.winfo_width() // 2), max(1, widget.winfo_height() // 2)
    widget.event_generate("<Enter>", x=x, y=y)
    widget.event_generate("<ButtonPress-1>", x=x, y=y)
    if outside:
        away = widget.winfo_width() + 30
        widget.event_generate("<Leave>", x=away, y=y, state=0x100)
        widget.event_generate("<ButtonRelease-1>", x=away, y=y, state=0x100)
    else:
        widget.event_generate("<ButtonRelease-1>", x=x, y=y, state=0x100)
    pump()


def count(owner, name):
    """Count calls to a bound method while it keeps working."""
    calls = []
    original = getattr(owner, name)

    def counted(*args, **kwargs):
        calls.append(args)
        return original(*args, **kwargs)

    setattr(owner, name, counted)
    return calls


def record(owner, name):
    calls = []
    setattr(owner, name, lambda *args, **kwargs: calls.append(args))
    return calls


# Fixture hub and app ---------------------------------------------------------------------------

class FakeHub:
    voice_enabled = True
    push_enabled = True

    def __init__(self):
        self.calls = []
        self.current = dict(you="pc", device_form="desktop", speaker="pc", muted=False,
                            devices=[dict(id="pc", name="Desk", form="desktop", online=True)])
        self.digest_error = None

    def state(self):
        self.calls.append(("state",))
        return dict(self.current)

    def mute(self, value):
        self.calls.append(("mute", value))
        self.current["muted"] = value
        return dict(self.current)

    def skip(self):
        self.calls.append(("skip",))
        return {"ok": True}

    def supports_digest(self, _origin):
        return True

    def digest(self, origin, read=False):
        self.calls.append(("digest", origin, read))
        if read and self.digest_error is not None:
            raise self.digest_error
        return {"count": 2}

    def sessions(self):
        return []

    def interrupt_events(self):
        pass

    def listening(self, _enabled):
        pass

    def machine_catalog(self, _device):
        return {}


class Pristine:
    """The session's Tk root becomes the real panel here; give later tests back a plain root."""

    BINDINGS = ("<Escape>", "<KeyPress>", "<ButtonPress>", "<FocusOut>", "<Configure>", "<Unmap>", "<Enter>",
                "<Leave>", "<FocusIn>", "<Tab>", "<Shift-Tab>", "<MouseWheel>")

    def __init__(self, root):
        from desktop.windows.tray import _bind

        user = c.WinDLL("user32", use_last_error=True)
        self.root = root
        self.ancestor = _bind(user, "GetAncestor", w.HWND, w.HWND, w.UINT)
        self.get = _bind(user, "GetWindowLongW", c.c_long, w.HWND, c.c_int)
        self.set = _bind(user, "SetWindowLongW", c.c_long, w.HWND, c.c_int, c.c_long)
        self.place = _bind(user, "SetWindowPos", w.BOOL, w.HWND, w.HWND, c.c_int, c.c_int, c.c_int, c.c_int,
                           w.UINT)
        root.update_idletasks()
        self.hwnd = self.ancestor(root.winfo_id(), 2)
        self.styles = {index: self.get(self.hwnd, index) for index in (-16, -20)}
        self.attributes = {name: root.attributes(name) for name in ("-toolwindow", "-topmost", "-alpha")}
        self.title = root.title()

    def restore(self):
        root = self.root
        root.withdraw()
        for sequence in self.BINDINGS:
            root.bind(sequence, "")
        root.protocol("WM_DELETE_WINDOW", "")
        for name, value in self.attributes.items():
            root.attributes(name, value)
        root.title(self.title)
        root.geometry("")
        for index, style in self.styles.items():
            self.set(self.hwnd, index, style)
        self.place(self.hwnd, None, 0, 0, 0, 0, 0x0037)  # SWP_FRAMECHANGED, no move/size/z/activate
        for name in ("is_tray_panel", "panel_style"):
            root.__dict__.pop(name, None)
        root.update()


def playing(state):
    return dict(state, speaking={"active": True, "until": time.time() + 600})


@pytest.fixture
def make_app(tk_root, tmp_path, monkeypatch, private_desktop):
    global _TK
    from desktop.windows import app as module, tray as tray_module
    from desktop.windows.theme import LIGHT, Theme
    from test_windows_talk import Inline as Synchronous

    class Inline(Synchronous):
        def shutdown(self, wait=False, **_options):
            pass

    _TK = tk_root
    pristine = Pristine(tk_root)
    notified = []

    class Shell(tray_module._Shell):
        def __init__(self, *args):
            super().__init__(*args)
            # Never reach Explorer's notification area: record what would be sent.
            self.notify = lambda code, _data: notified.append(code) or True
            self.icon_rect = lambda *_args: 1

    monkeypatch.setattr(tray_module, "_Shell", Shell)
    monkeypatch.setattr(module, "startup_status", lambda *_args, **_kwargs: (False, False))
    monkeypatch.setattr(module, "set_startup", Mock(side_effect=AssertionError("startup entry must not change")))
    root = Mock()
    styles = Theme(tk_root, read=lambda: ("light", LIGHT))
    root.theme, root.errors, root.hotkeys = styles, None, {}
    root.tk_root.return_value = tk_root
    root.after_idle.side_effect = lambda callback, *args: tk_root.after_idle(callback, *args)
    root.after.side_effect = lambda delay, callback: tk_root.after(delay, callback)
    root.after_cancel.side_effect = lambda serial: tk_root.after_cancel(serial)
    root.call_soon.side_effect = _SOON.put
    root.invoke.side_effect = lambda callback, source=None: callback()
    root.message.return_value = False
    root.winfo_pointerxy.return_value = (400, 300)
    root.report_error.side_effect = lambda source, error, *_args, **_kwargs: errors.append((source, error))
    errors, keys = [], SimpleNamespace(log=[], accept=True)

    def key(id, modifiers=0, code=0, callback=None):
        keys.log.append((id, modifiers, code, callback is not None))
        if callback is None:
            root.hotkeys.pop(id, None)
            return True
        if keys.accept:
            root.hotkeys[id] = callback
        return keys.accept

    root.key.side_effect = key
    made = []

    def build(backend, settings=None, *, device="pc", local_root=None):
        app = module.App(root, tmp_path / "tray.json", dict(settings or {}, tray_tip_seen=True), backend, device, "",
                         local_root=local_root or tmp_path / "no-local", smoke=True)
        app.control = app.readers = Inline()
        app.talk.controls = app.talk.io = Inline()
        app.talk.mic = Mock(side_effect=AssertionError("no microphone may open"))
        made.append(app)
        pump()
        return app

    build.root, build.notified, build.errors, build.keys = root, notified, errors, keys
    try:
        yield build
    finally:
        for app in made:
            app.__dict__.pop("quit", None)  # A test may have recorded Quit; close for real here.
            app.quit()
        styles.close()
        pristine.restore()
        assert not errors, errors


def labels(seen):
    return [label for label, flags in seen[-1]["items"] if not flags & 0x800]


def pick(label):
    def choose(items):
        for index, (text, _flags) in enumerate(items):
            if text == label:
                return index
        raise AssertionError(f"{label!r} is not in the menu {items!r}")

    return choose


# Native tray menu --------------------------------------------------------------------------------

def test_native_menu_unpaired_items_each_run_once(make_app):
    app = make_app(None)
    shell = app.tray.shell
    quit_calls = record(app, "quit")
    opened = count(app, "show_running")
    pairing = count(app, "open_pairing")
    health = count(app, "show_health")

    seen = drive_native_menu(shell, _CONTEXT_MENU, lambda _items: None)
    assert labels(seen) == ["Open Hearwire", "Settings", "Health", "Quit Hearwire"]
    assert seen[-1]["default"] == 0  # "Open Hearwire" is the bold default
    assert [flags & 0x800 for _label, flags in seen[-1]["items"]].count(0x800) == 2
    assert not (opened or pairing or health or quit_calls)  # Escape is no action

    drive_native_menu(shell, _CONTEXT_MENU, pick("Settings"))
    # Without a pairing, Settings opens setup; it never reaches Settings with no backend.
    assert len(pairing) == 1 and app.windows.get("pairing") is not None and "settings" not in app.windows
    app.tray._dismiss()
    pump()

    drive_native_menu(shell, _CONTEXT_MENU, pick("Health"))
    assert len(health) == 1 and "health" in app.windows
    assert health_text(app) == "This PC is unpaired."
    assert control(app.windows["health"], "TLabel", text="Not paired") is not None

    drive_native_menu(shell, _CONTEXT_MENU, pick("Open Hearwire"))
    # Health is the current page, so Open shows the panel rather than starting setup again.
    assert len(opened) == 1 and len(pairing) == 1 and app.tray.popup is not None

    drive_native_menu(shell, _CONTEXT_MENU, pick("Quit Hearwire"))
    assert len(quit_calls) == 1 and len(health) == 1 and len(pairing) == 1 and len(opened) == 1


def health_text(app):
    text = control(app.windows["health"], "Text")
    return text.get("1.0", "end-1c")


def connected_app(make_app, *, play=True, settings=None):
    hub = FakeHub()
    hub.voice_catalog = lambda: {"default": "bella", "by_agent": {}, "voices": [
        dict(id="bella", name="Bella", accent="", source="fixture", license="fixture", status="installed",
             installed=True)]}
    app = make_app(hub, settings)
    app.snapshot(playing(hub.current) if play else dict(hub.current))
    pump()
    hub.calls.clear()
    return app, hub


def test_native_menu_connected_items_each_run_once_and_hide_when_unavailable(make_app):
    app, hub = connected_app(make_app)
    shell = app.tray.shell
    # A left click on the icon (NIN_SELECT) opens the panel; a second one inside the double-click
    # time is the same gesture and does nothing.
    shown = count(app, "show_running")
    user = _user()
    user.send(shell.hwnd, _CALLBACK, 0, _SELECT)
    pump(0.1)
    assert len(shown) == 1 and app.tray.popup is not None
    user.send(shell.hwnd, _CALLBACK, 0, _SELECT)
    pump(0.05)
    assert app.tray.popup is not None and len(shown) == 1
    hub.calls.clear()

    seen = drive_native_menu(shell, _CONTEXT_MENU, lambda _items: None)
    assert labels(seen) == ["Open Hearwire", "Mute", "Skip", "Pin panel", "Settings", "Health", "Quit Hearwire"]
    states = dict((label, flags) for label, flags in seen[-1]["items"] if label)
    assert not states["Mute"] & 0x8 and not states["Pin panel"] & 0x8
    assert not hub.calls  # Escape sent nothing

    drive_native_menu(shell, _CONTEXT_MENU, pick("Mute"))
    assert hub.calls == [("mute", True)] and app.state["muted"] is True
    seen = drive_native_menu(shell, _CONTEXT_MENU, pick("Mute"))
    assert dict((label, flags) for label, flags in seen[-1]["items"] if label)["Mute"] & 0x8  # checked
    assert hub.calls == [("mute", True), ("mute", False)]
    hub.calls.clear()

    app.snapshot(playing(hub.current))  # Unmuted and speaking again: Skip is offered.
    drive_native_menu(shell, _CONTEXT_MENU, pick("Skip"))
    assert hub.calls == [("skip",)]
    # During the one-second cooldown the menu does not offer Skip at all.
    seen = drive_native_menu(shell, _CONTEXT_MENU, lambda _items: None)
    assert "Skip" not in labels(seen) and hub.calls == [("skip",)]

    # Choosing Mute or Skip returns focus to the notification area, so the anchored flyout
    # light-dismisses as Windows flyouts do. Open it again (a fresh left click) before pinning.
    if app.tray.popup is None:
        pump(app.tray.shell.double_click_time() / 1000)
        user.send(shell.hwnd, _CALLBACK, 0, _SELECT)
        pump(0.2)
    assert app.tray.popup is not None
    pins = count(app.tray, "toggle_pin")
    drive_native_menu(shell, _CONTEXT_MENU, pick("Pin panel"))
    assert len(pins) == 1 and app.tray.pinned
    seen = drive_native_menu(shell, _CONTEXT_MENU, lambda _items: None)
    states = dict((label, flags) for label, flags in seen[-1]["items"] if label)
    assert states["Pin panel"] & 0x8 and "Hide Hearwire" in states
    hides = count(app.tray, "close_panel")
    drive_native_menu(shell, _CONTEXT_MENU, pick("Hide Hearwire"))
    assert len(hides) == 1 and app.tray.popup is None and app.tray.pinned  # hiding is not unpinning
    seen = drive_native_menu(shell, _CONTEXT_MENU, lambda _items: None)
    assert "Pin panel" not in labels(seen) and "Hide Hearwire" not in labels(seen)

    settings = count(app, "open_settings")
    drive_native_menu(shell, _CONTEXT_MENU, pick("Settings"))
    assert len(settings) == 1 and "settings" in app.windows and len(pins) == 1

    app.output_pending = ("speaker", "other")  # A write in flight: Mute is withheld, not queued.
    seen = drive_native_menu(shell, _CONTEXT_MENU, lambda _items: None)
    assert "Mute" not in labels(seen)
    app.output_pending = None


def test_native_menu_during_capture_review_and_confirmation(make_app):
    app, hub = connected_app(make_app, play=False)
    shell = app.tray.shell
    # An open microphone never enters the native menu's modal loop; the click shows the panel.
    app.mic_active = True
    try:
        seen = drive_native_menu(shell, _CONTEXT_MENU, lambda _items: None)
    except AssertionError:
        seen = None
    finally:
        app.mic_active = False
    assert not seen and app.tray.popup is not None

    cancels = record(app, "cancel_talk")
    app.talk.pending = object()
    try:
        seen = drive_native_menu(shell, _CONTEXT_MENU, pick("Cancel voice capture"))
    finally:
        app.talk.pending = None
    assert labels(seen) == ["Open Hearwire", "Cancel voice capture", "Quit Hearwire"]
    assert len(cancels) == 1

    app.show_health()
    pump()
    app.ask(app.windows["health"], "Fixture question", "Continue?", yes=Mock(), no=Mock())
    pump()
    seen = drive_native_menu(shell, _CONTEXT_MENU, lambda _items: None)
    assert labels(seen) == ["Open Hearwire", "Quit Hearwire"]
    assert not [call for call in hub.calls if call[0] in ("mute", "skip")]


# Health ------------------------------------------------------------------------------------------

def test_health_read_aloud_close_and_connection_changes(make_app):
    from desktop.windows.backend import BackendError, ScopeError

    app, hub = connected_app(make_app, play=False)
    app.show_health()
    pump(0.1)
    page = app.windows["health"]
    assert control(page, "TLabel", text="Connected") is not None
    assert health_text(app).startswith("Connected to the hub.\nSpeaker: Desk")
    assert control(page, "TLabel", text="2 background threads finished").winfo_ismapped()
    read = control(page, "TButton", text="Read aloud")
    hub.calls.clear()

    press(read, outside=True)  # Released off the button: cancelled.
    assert hub.calls == []
    press(read)
    # One request to read, then one refresh of the count.
    assert hub.calls == [("digest", "pc", True), ("digest", "pc", False)]

    hub.calls.clear()
    hub.digest_error = BackendError("fixture")
    press(read)
    assert hub.calls == [("digest", "pc", True)]
    assert control(page, "TLabel", text="Couldn't confirm.").winfo_ismapped()
    hub.digest_error = ScopeError("This pairing can't read summaries aloud.")
    press(read)
    assert control(page, "TLabel", text="This pairing can't read summaries aloud.").winfo_ismapped()
    hub.digest_error = None

    app.offline(None)
    pump()
    assert health_text(app) == "Hub unavailable."
    assert control(page, "TLabel", text="Hub unavailable") is not None
    assert not read.winfo_ismapped()
    hub.calls.clear()
    app.snapshot(dict(hub.current))
    pump()
    assert health_text(app).startswith("Connected to the hub.")
    assert read.winfo_ismapped() and hub.calls == [("digest", "pc", False)]

    app.reject_pairing(app.epoch)
    pump()
    assert control(page, "TLabel", text="Pair again") is not None

    closes = count(app, "dismiss")
    press(control(page, "TButton", text="Close"))
    assert closes == [("health",)] and "health" not in app.windows


# Pairing, setup, error and retry ---------------------------------------------------------------

class PairingHub(FakeHub):
    def __init__(self, outcomes):
        super().__init__()
        self.outcomes = list(outcomes)

    def check_pairing(self):
        self.calls.append(("check_pairing",))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def events(self, stop):
        stop.wait()
        return iter(())

    def voice_catalog(self):
        raise __import__("desktop.windows.backend", fromlist=["BackendError"]).BackendError("fixture")


def accept_sheet(app, answer):
    """Answer the confirmation sheet after Windows' double-click guard, as a person would."""
    sheet = app.windows["confirm"]
    wait_for(lambda: sheet.winfo_ismapped())
    pump(app.tray.shell.double_click_time() / 1000 + 0.05)
    press(control(sheet, "TButton", text=answer))


def test_pairing_review_refusal_decline_error_retry_and_success(make_app, tmp_path, monkeypatch):
    from desktop.windows import app as module
    from desktop.windows.backend import BackendError

    (tmp_path / "local").mkdir()
    (tmp_path / "local" / "speaker").write_text("fixture")
    hub = PairingHub([BackendError("The hub refused this pairing code."), dict(you="pc", speaker="pc", muted=False,
                                                                               devices=[])])
    made, saved = [], []
    monkeypatch.setattr(module, "make_backend", lambda *args: made.append(args) or hub)
    monkeypatch.setattr(module, "save_pairing", lambda path, preferences, token: saved.append((preferences, token)))
    app = make_app(None, local_root=tmp_path / "local")
    app.smoke = False  # Smoke runs hide "Use local Hearwire"; the installed tray offers it.
    locals_used = record(app, "use_local")
    app.show_running()
    pump(0.1)
    page = app.windows["pairing"]
    assert control(page, "TLabel", text="Set up Hearwire") is not None  # First run, not "Replace pairing"
    review = control(page, "TButton", text="Review hub address…")
    assert control(page, "TButton", text="Use local Hearwire") is not None
    status = next(widget for widget in descendants(page)
                  if widget.winfo_class() == "TLabel" and widget.cget("style") == "Muted.TLabel")
    paste, address = (control(page, "TEntry", name=name) for name in ("Pairing link or code", "Hub address"))

    press(review)  # Empty fields: an inline error, no confirmation and no request.
    assert status.cget("text") == "Enter a valid pairing link or code and an HTTPS hub address."
    assert "confirm" not in app.windows and not made

    def fill():
        paste.delete(0, "end")
        paste.insert(0, TOKEN)
        address.delete(0, "end")
        address.insert(0, "https://192.168.1.20")

    fill()
    press(review)
    assert "confirm" in app.windows and review.instate(["disabled"])
    press(review)  # Disabled while the review is open.
    sheet = app.windows["confirm"]
    wait_for(lambda: sheet.winfo_ismapped())
    press(control(sheet, "TButton", text="Yes"))  # Inside the double-click guard: ignored.
    assert "confirm" in app.windows and not made
    accept_sheet(app, "No")
    assert "confirm" not in app.windows and not made and not review.instate(["disabled"])
    assert paste.get() == TOKEN  # Declining keeps what was typed.

    press(review)
    accept_sheet(app, "Yes")
    pump(0.1)
    assert len(made) == 1 and hub.calls == [("check_pairing",)]
    assert status.cget("text") == "The hub refused this pairing code."
    assert not review.instate(["disabled"]) and paste.get() == "" and not saved

    fill()  # Retry: the code was cleared, so it is pasted again.
    press(review)
    accept_sheet(app, "Yes")
    pump(0.1)
    assert len(made) == 2 and hub.calls == [("check_pairing",), ("check_pairing",)]
    assert len(saved) == 1 and saved[0][1] == TOKEN and saved[0][0]["url"] == "https://192.168.1.20"
    assert "pairing" not in app.windows and app.backend is hub
    notice = app.windows.get("notice")
    assert notice is not None and notice.notice_text.startswith("Paired with https://192.168.1.20")
    closes = count(app, "dismiss")
    press(control(notice, "TButton", text="Close"))
    assert closes == [("notice",)] and "notice" not in app.windows
    assert not locals_used


def test_setup_cancel_and_use_local_each_act_once(make_app, tmp_path):
    (tmp_path / "local").mkdir()
    (tmp_path / "local" / "speaker").write_text("fixture")
    app = make_app(None, local_root=tmp_path / "local")
    app.smoke = False
    used = record(app, "use_local")
    app.show_running()
    pump(0.1)
    page = app.windows["pairing"]
    secret = control(page, "TEntry", name="Pairing link or code")
    secret.insert(0, TOKEN)
    press(control(page, "TButton", text="Use local Hearwire"), outside=True)
    assert not used
    press(control(page, "TButton", text="Use local Hearwire"))
    assert len(used) == 1
    dismissed = count(app, "dismiss")
    wiped = []
    clear = page.clear_secret
    page.clear_secret = lambda: wiped.append(secret.get()) or clear() or wiped.append(secret.get())
    press(control(page, "TButton", text="Cancel"))
    # Cancel during first-run setup hides the panel, wipes the pasted code and ends the page.
    assert app.tray.popup is None and wiped == [TOKEN, ""] and dismissed == [("pairing",)]
    assert "pairing" not in app.windows and not secret.winfo_exists()


def test_settings_replace_and_forget_pairing(make_app, tmp_path, monkeypatch):
    from desktop.windows import app as module

    app, hub = connected_app(make_app, play=False, settings={"url": "https://192.168.1.20", "mode": "remote"})
    tokens = []
    monkeypatch.setattr(module, "save_token", lambda path, token: tokens.append(token))
    pairing = count(app, "open_pairing")  # Before Settings binds its buttons to it.
    app.open_settings()
    pump(0.1)
    page = app.windows["settings"]
    replace = control(page, "TButton", text="Replace pairing…")
    scroll_into_view(app, replace)
    press(replace)
    assert len(pairing) == 1 and "pairing" in app.windows
    setup = app.windows["pairing"]
    assert control(setup, "TButton", text="Use local Hearwire") is None  # Not offered when replacing.
    press(control(setup, "TButton", text="Cancel"))
    assert "pairing" not in app.windows and app.backend is hub and app.tray.popup is not None

    app.open_settings()
    pump(0.1)
    page = app.windows["settings"]
    forget = control(page, "TButton", text="Forget connection…")
    scroll_into_view(app, forget)
    press(forget)
    accept_sheet(app, "No")
    assert app.backend is hub and not tokens and "settings" in app.windows
    press(control(page, "TButton", text="Forget connection…"))
    accept_sheet(app, "Yes")
    pump(0.1)
    assert tokens == [""] and app.backend is None and "pairing" in app.windows and len(pairing) == 2


# Talk key and microphone -----------------------------------------------------------------------

def open_picker(app, page, name):
    """Find a picker by its accessible name (pages repaint), scroll to it and press it."""
    pump(0.05)
    field = control(page, "TCombobox", name=name)
    scroll_into_view(app, field)
    press(field)
    return field


def overlay_choose(app, label):
    """Pick a row in the panel's own dropdown with a pointer release over it."""
    wait_for(lambda: app.tray.choice_overlay is not None)
    frame, _field = app.tray.choice_overlay
    listbox = frame.picker
    index = frame.option_labels.index(label)
    listbox.see(index)
    pump()
    x, y, _width, height = listbox.bbox(index)
    listbox.event_generate("<ButtonRelease-1>", x=x + 4, y=y + height // 2)
    pump()


def test_talk_key_conflict_retry_and_choice(make_app):
    app, _hub = connected_app(make_app, play=False, settings={"push_to_talk": True})
    keys = make_app.keys
    keys.accept = False
    app.configure_hotkey()
    assert app.shortcut_conflict and keys.log[-1] == (1, 3, 0x20, True)
    app.open_settings()
    pump(0.1)
    page = app.windows["settings"]
    enable = control(page, "TCheckbutton", text="Enable global talk key")
    chord = control(page, "TCombobox", name="Global talk key")
    retry = control(page, "TButton", text="Retry shortcut")
    assert retry.winfo_ismapped() and control(page, "TLabel", text="Shortcut in use").winfo_ismapped()

    keys.log.clear()
    press(retry)  # Still taken: one more attempt, the conflict stays.
    assert keys.log == [(1, 0, 0, False), (1, 3, 0x20, True)] and retry.winfo_ismapped()
    keys.accept = True
    keys.log.clear()
    press(retry)
    assert keys.log == [(1, 0, 0, False), (1, 3, 0x20, True)] and not app.shortcut_conflict
    assert not retry.winfo_ismapped() and 1 in make_app.root.hotkeys

    press(enable)  # Off: the chord picker is disabled and refuses to open.
    assert chord.instate(["disabled"])
    press(chord)
    pump()
    assert app.tray.choice_overlay is None
    press(enable)
    assert not chord.instate(["disabled"])
    press(chord)
    overlay_choose(app, "Ctrl+Shift+Space")
    assert chord.get() == "Ctrl+Shift+Space" and app.tray.choice_overlay is None
    keys.log.clear()
    press(control(page, "TButton", text="Save"))
    assert keys.log == [(1, 0, 0, False), (1, 6, 0x20, True)]
    assert app.settings["talk_key"] == "Ctrl+Shift+Space" and "settings" not in app.windows


def test_microphone_picker_waits_for_devices_then_saves_one_choice(make_app):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from desktop.windows.backend import load_settings

    app, _hub = connected_app(make_app, play=False, settings={"microphone": "Headset"})
    gate = Event()
    listing = []

    def inputs():
        listing.append(True)
        gate.wait(5)
        return {"Headset (3)": "Headset", "USB Mic (5)": "USB Mic"}

    app.smoke = False
    app.wasapi_inputs = inputs
    pool = app.readers = ThreadPoolExecutor(max_workers=1)
    try:
        app.open_settings()
        pump(0.1)
        page = app.windows["settings"]
        field = control(page, "TCombobox", name="Microphone")
        assert field.instate(["disabled"]) and field.get() == "Loading microphones…"
        scroll_into_view(app, field)
        press(field)
        pump()
        assert app.tray.choice_overlay is None  # Nothing to choose until the list arrives.
        gate.set()
        wait_for(lambda: not field.instate(["disabled"]))
        assert field.get() == "Headset (3)" and field.cget("values") == ("System default", "Headset (3)", "USB Mic (5)")
        field = open_picker(app, page, "Microphone")
        wait_for(lambda: app.tray.choice_overlay is not None)
        _TK.focus_get().event_generate("<Escape>")
        pump()
        assert app.tray.choice_overlay is None and field.get() == "Headset (3)"
        field = open_picker(app, page, "Microphone")
        overlay_choose(app, "USB Mic (5)")
        assert field.get() == "USB Mic (5)"
        reply = control(page, "TCheckbutton", text="Open mic after a reply on this PC")
        scroll_into_view(app, reply)
        press(reply)
        press(control(page, "TButton", text="Save"))
        saved = load_settings(app.config)
        assert saved["microphone"] == "USB Mic" and saved["reply_windows"] is True and app.talk.consent
        assert len(listing) == 1
    finally:
        gate.set()
        pool.shutdown(wait=True)


# Agents and Speech pickers ---------------------------------------------------------------------

def test_agents_and_speech_dropdowns_stage_once_and_save_once(make_app, voice_hub):
    hub = voice_hub
    hub.state.update(desktop_voice_settings=True, language="en", installed_languages=["en", "es"])
    app = make_app(hub.backend)
    app.snapshot(dict(hub.state))
    app.open_settings()
    pump(0.2)
    page = app.windows["settings"]
    voice = page.voice
    for name in ("Agents", "Speech"):
        pump(0.05)
        toggle = control(page, "TButton", name="Expand " + name)
        scroll_into_view(app, toggle)
        press(toggle)
    pump(0.1)
    assert control(page, "TCombobox", name="Codex").get() == "Heart"
    hub.writes.clear()

    open_picker(app, page, "Codex")
    wait_for(lambda: app.tray.choice_overlay is not None)
    frame, _ = app.tray.choice_overlay
    listbox = frame.picker
    last = listbox.bbox(listbox.size() - 1)
    listbox.event_generate("<ButtonRelease-1>", x=4, y=last[1] + last[3] + 40)  # Below every row.
    pump()
    assert app.tray.choice_overlay is not None and not voice.changes
    _TK.focus_get().event_generate("<Escape>")
    pump()
    assert app.tray.choice_overlay is None and not voice.changes

    open_picker(app, page, "Codex")
    overlay_choose(app, "Clara")
    assert voice.changes == {("voice", "codex"): "clara"}
    pump(0.05)
    assert control(page, "TCombobox", name="Codex · Unsaved").get() == "Clara"

    open_picker(app, page, "Speech language")
    overlay_choose(app, "Spanish")
    open_picker(app, page, "Long replies · This computer")
    overlay_choose(app, "Local · fixture-model")
    assert voice.changes == {("voice", "codex"): "clara", ("language", None): "es",
                             ("summary", None): ("local", "fixture-model")}
    assert not hub.writes

    save = control(page, "TButton", text="Save")
    press(save, outside=True)
    assert not hub.writes
    press(save)
    wait_for(lambda: len(hub.writes) >= 3 and not voice.saving)
    pump(0.1)
    assert sorted(path for _method, path, _body in hub.writes) == [
        "/v1/machines/pc/summary", "/v1/settings/language", "/v1/voices"]
    assert hub.catalogue["by_agent"]["codex"] == "clara" and hub.state["language"] == "es"
    assert hub.summary["mode"] == "local" and hub.summary["model"] == "fixture-model"



def test_wheel_over_a_picker_scrolls_the_page_and_never_changes_the_choice(make_app, voice_hub):
    # Tk's TCombobox class binding steps its value on each wheel notch.
    # Scrolling Settings with the pointer over a picker must move the page, not the choice.
    hub = voice_hub
    hub.state.update(desktop_voice_settings=True, language="en", installed_languages=["en", "es"])
    app = make_app(hub.backend, {"push_to_talk": True, "microphone": "Headset"})
    app.snapshot(dict(hub.state))
    app.smoke = False
    app.wasapi_inputs = lambda: {"Headset (3)": "Headset", "USB Mic (5)": "USB Mic"}
    app.open_settings()
    pump(0.2)
    page = app.windows["settings"]
    for name in ("Agents", "Speech"):
        pump(0.05)
        toggle = control(page, "TButton", name="Expand " + name)
        scroll_into_view(app, toggle)
        press(toggle)
    pump(0.1)
    scroller = page.dialog.scroller
    names = ("Appearance", "Global talk key", "Microphone", "Codex", "Speech language",
             "Long replies · This computer")
    before = {name: control(page, "TCombobox", name=name).get() for name in names}
    assert before["Microphone"] == "Headset (3)" and before["Codex"] == "Heart"
    moved = 0
    for name in names:
        field = control(page, "TCombobox", name=name)
        scroll_into_view(app, field)
        for delta in (-120, 120, -120):
            top = scroller.yview()
            field.event_generate("<MouseWheel>", delta=delta)
            pump()
            moved += scroller.yview() != top
        assert field.get() == before[name], name
    assert moved  # The same notches scrolled the page.
    voice = page.voice
    assert not voice.changes and not voice.local_pending()
    assert {name: control(page, "TCombobox", name=name).get() for name in names} == before
