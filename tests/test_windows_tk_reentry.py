"""Native window procedures that Tcl dispatches must never call back into tkinter.

The tray once crashed with "PyEval_RestoreThread: ... the current Python
thread state is NULL" with the main thread in loop.py's `dooneevent`. Tcl's notifier dispatches
Win32 messages from inside `dooneevent`, after _tkinter has saved the Python thread state. A
ctypes window procedure that calls tkinter clears that saved state on return, so the next Python
binding in the same `dooneevent` aborts the process. The glass catcher's wheel forwarding did
exactly that. These checks run in a child process because the failure is an abort, not an error.
"""
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from desktop.windows import backdrop

ROOT = Path(__file__).resolve().parents[1]

CHILD = textwrap.dedent(r"""
    import sys
    for name in ("numpy", "PIL"):
        sys.modules[name] = None  # This fixture needs no image or array extension.
    sys.path.insert(0, sys.argv[1])
    rounds = int(sys.argv[2])

    import faulthandler
    faulthandler.enable()
    import ctypes as c
    from ctypes import wintypes as w
    import tkinter as tk
    import _tkinter

    from desktop.windows import backdrop

    user = c.WinDLL("user32")
    post = user.PostMessageW
    post.argtypes, post.restype = (w.HWND, w.UINT, w.WPARAM, w.LPARAM), w.BOOL
    rect_of = user.GetWindowRect
    rect_of.argtypes, rect_of.restype = (w.HWND, c.POINTER(w.RECT)), w.BOOL
    get_style = user.GetWindowLongW
    get_style.argtypes, get_style.restype = (w.HWND, c.c_int), w.LONG
    set_style = user.SetWindowLongW
    set_style.argtypes, set_style.restype = (w.HWND, c.c_int, w.LONG), w.LONG

    deferred = []

    def pump():
        # MessageLoop.pump's order: drain dooneevent, then run deferred work outside Tcl.
        for _ in range(200):
            busy = root.tk.dooneevent(_tkinter.DONT_WAIT)
            while deferred:
                fn, args = deferred.pop(0)
                fn(*args)
                busy = True
            if not busy:
                return

    root = tk.Tk()
    root.withdraw()
    key = backdrop.KEYS["light"]
    seen = {"wheel": 0, "press": 0, "release": 0, "idle": 0}
    for round in range(rounds):
        # A temporary panel per round, as Settings opens and closes.
        window = tk.Toplevel(root)
        window.overrideredirect(True)
        window.geometry("240x160+20000+20000")
        window.configure(background=key)
        body = tk.Frame(window, background=key)
        body.place(x=0, y=0, relwidth=1, relheight=1)
        body.bind("<MouseWheel>", lambda event: seen.__setitem__("wheel", seen["wheel"] + 1))
        body.bind("<ButtonPress-1>", lambda event: seen.__setitem__("press", seen["press"] + 1))
        body.bind("<ButtonRelease-1>", lambda event: seen.__setitem__("release", seen["release"] + 1))
        window.update()
        surface = backdrop.Backdrop(defer=lambda fn, *args: deferred.append((fn, args)))
        assert surface.apply(window, "light", {"bg": key})
        window.update()
        # Passive like a pinned panel, so a forwarded press never takes the foreground from the owner.
        set_style(surface.hwnd, -20, get_style(surface.hwnd, -20) | 0x08000000)  # WS_EX_NOACTIVATE
        rect = w.RECT()
        assert rect_of(surface.hwnd, c.byref(rect))
        screen = ((rect.top + 20) << 16) | (rect.left + 30)
        # Posted, so Tcl's notifier dispatches each one from inside dooneevent, as in the tray.
        root.after_idle(lambda: seen.__setitem__("idle", seen["idle"] + 1))
        assert post(surface.catcher, 0x020A, 120 << 16, screen)  # WM_MOUSEWHEEL, screen coordinates
        assert post(surface.catcher, 0x0201, 1, (20 << 16) | 30)  # WM_LBUTTONDOWN, client coordinates
        assert post(surface.catcher, 0x0202, 0, (20 << 16) | 30)  # WM_LBUTTONUP
        root.after_idle(lambda: seen.__setitem__("idle", seen["idle"] + 1))
        assert post(surface.catcher, 0x020A, (-120 & 0xFFFF) << 16, screen)
        pump()
        if round % 2:
            # Collapse with forwarded wheel input still queued: it must be dropped, not delivered.
            assert post(surface.catcher, 0x020A, 120 << 16, screen)
            root.tk.dooneevent(_tkinter.DONT_WAIT)
            surface.close()
            window.destroy()
            pump()
        else:
            window.destroy()
            pump()
            surface.close()
    print("OK", seen["wheel"], seen["press"], seen["release"], seen["idle"], flush=True)
    root.destroy()
""")


def _windows_desktop():
    if os.name != "nt":
        pytest.skip("Windows tray widgets require an interactive Windows desktop")
    import ctypes as c
    from ctypes import wintypes as w

    user = c.WinDLL("user32", use_last_error=True)
    user.OpenInputDesktop.argtypes = (w.DWORD, w.BOOL, w.DWORD)
    user.OpenInputDesktop.restype = w.HANDLE
    user.CloseDesktop.argtypes = (w.HANDLE,)
    desktop = user.OpenInputDesktop(0, False, 1)
    if not desktop:
        pytest.skip("Windows tray fixtures need an accessible input desktop")
    user.CloseDesktop(desktop)
    if not backdrop.transparency_enabled():
        pytest.skip("Windows transparency effects are off here")


def test_glass_input_dispatched_inside_dooneevent_never_aborts_python(tmp_path):
    _windows_desktop()
    script = tmp_path / "child.py"
    script.write_text(CHILD, encoding="utf-8")
    rounds = 12
    result = subprocess.run([sys.executable, "-I", str(script), str(ROOT), str(rounds)],
                            capture_output=True, text=True, timeout=120, cwd=tmp_path)
    assert "PyEval_RestoreThread" not in result.stderr, result.stderr
    assert result.returncode == 0, result.stderr
    wheel, _press, _release, idle = map(int, result.stdout.split()[1:])
    # Two wheel notches per round reach the Python binding; the post-collapse notch never does.
    # Forwarded presses cross into Tk's window procedure inside dooneevent and must not abort;
    # Tk derives button transitions from the real key state, so posted presses add no events.
    assert (wheel, idle) == (2 * rounds, 2 * rounds)


class _NoTk:
    """A window whose Tk interpreter must not be touched from a window procedure."""

    class tk:
        @staticmethod
        def call(*args):
            raise AssertionError(f"tkinter entered from a window procedure: {args}")

    def __str__(self):
        return ".panel"


class _Api:
    def to_client(self, _target, point):
        point._obj.x -= 100
        point._obj.y -= 50


def test_wheel_from_the_catcher_procedure_only_queues_tk_work():
    from ctypes import wintypes as w

    queued = []
    surface = backdrop.Backdrop(defer=lambda fn, *args: queued.append((fn, args)))
    surface.window, surface.api = _NoTk(), _Api()
    surface.wheel(0x1234, w.POINT(130, 70), 0x020A, (0xFF88 << 16) | 0x0004)  # -120, Shift held
    assert queued == [(surface.generate_wheel, (surface.window, 0x1234, 30, 20, 130, 70, -120, 1))]


def test_wheel_without_a_deferral_is_dropped_rather_than_entering_tk():
    from ctypes import wintypes as w

    surface = backdrop.Backdrop()
    surface.window, surface.api = _NoTk(), _Api()
    surface.wheel(0x1234, w.POINT(130, 70), 0x020A, 120 << 16)  # Must not raise.


def test_deferred_wheel_for_a_closed_panel_is_dropped():
    surface = backdrop.Backdrop(defer=lambda *_: None)
    stale = _NoTk()
    surface.window = None
    surface.generate_wheel(stale, 0x1234, 0, 0, 0, 0, 120, 0)  # Must not touch the closed panel's Tk.
