"""Exercise native Tk modal dispatch in an isolated interpreter."""
from pathlib import Path
import sys

import pytest


_EXIT_WITHOUT_CLOSE = """
import atexit
import ctypes as c
from ctypes import wintypes as w
import sys
import tkinter as tk
from desktop.windows.loop import MessageLoop
from desktop.windows.tray import _Shell, _bind

user = c.WinDLL("user32")
is_window = _bind(user, "IsWindow", w.BOOL, w.HWND)
events = []

@atexit.register
def check_cleanup():
    assert loop.native_hooks is None
    assert set(events) == {"shell subclass removed", "passive subclass removed", "hooks removed"}
    assert not is_window(shell_hwnd) and not is_window(tk_hwnd)
    print("NATIVE_CLOSED", flush=True)

loop = MessageLoop()
shell = _Shell(lambda *_: None, lambda: None, loop.message, lambda error: None)
shell_hwnd = loop.hwnd = shell.hwnd
root = loop.tk_root()
top = tk.Toplevel(root)
root.update_idletasks()
tk_hwnd = int(top.wm_frame(), 16)
assert loop.native_hooks and is_window(shell_hwnd) and is_window(tk_hwnd)
assert shell.passive_window(top, True) and shell.passive_hwnd == tk_hwnd
remove_subclass = shell.remove_subclass
remove_hooks = loop.native_hooks

def detached(hwnd, callback, subclass_id):
    assert callback is shell.dispatch
    assert (hwnd, subclass_id) in ((shell_hwnd, 1), (tk_hwnd, 2))
    removed = remove_subclass(hwnd, callback, subclass_id)
    assert removed
    events.append("shell subclass removed" if subclass_id == 1 else "passive subclass removed")
    return removed

def unhooked():
    assert is_window(tk_hwnd)
    remove_hooks()
    events.append("hooks removed")

shell.remove_subclass = detached
loop.native_hooks = unhooked
sys.exit(0)
"""


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Tk notifier")
def test_native_callbacks_close_on_exit_without_explicit_close():
    from subprocess import PIPE
    from tools.perf.windows_tray import isolated_child

    with isolated_child([sys.executable, "-X", "faulthandler", "-c", _EXIT_WITHOUT_CLOSE],
                        stdout=PIPE, stderr=PIPE, text=True) as child:
        output, errors = child.communicate(timeout=8)
    assert child.returncode == 0, f"{child.returncode:#x}\n{output}\n{errors}"
    assert output.strip() == "NATIVE_CLOSED" and not errors, (output, errors)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Tk notifier")
def test_original_ctypes_dispatch_has_the_crash_fingerprint(tmp_path):
    from subprocess import PIPE
    from tools.perf.windows_tray import isolated_child

    # Calibrated against the original crash reproduction. Deliberately bypass the
    # application loop in this disposable child, with its own Tk windows.
    repro = """
import ctypes as c
from ctypes import wintypes as w
import tkinter as tk
from desktop.windows.tray import _bind
c.WinDLL("kernel32").SetErrorMode(2)
user = c.WinDLL("user32")
post = _bind(user, "PostMessageW", w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
peek = _bind(user, "PeekMessageW", w.BOOL, c.POINTER(w.MSG), w.HWND, w.UINT, w.UINT, w.UINT)
dispatch = _bind(user, "DispatchMessageW", w.LPARAM, c.POINTER(w.MSG))
move = _bind(user, "SetWindowPos", w.BOOL, w.HWND, w.HWND, c.c_int, c.c_int, c.c_int, c.c_int, w.UINT)
root = tk.Tk()
window = tk.Toplevel(root)
window.bind("<Configure>", lambda _event: None)
root.update()
handle = int(window.wm_frame(), 16)
assert post(handle, 0x0231, 0, 0)
message = w.MSG()
while peek(c.byref(message), None, 0, 0, 1):
    dispatch(c.byref(message))
move(handle, None, 60, 60, 420, 320, 0x0014)
"""
    with isolated_child([sys.executable, "-X", "faulthandler", "-c", repro], stdout=PIPE, stderr=PIPE,
                        text=True) as child:
        _, errors = child.communicate(timeout=10)
    assert child.returncode != 0
    assert "Fatal Python error: PyEval_RestoreThread" in errors and "thread state" in errors and "NULL" in errors


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Tk notifier")
@pytest.mark.parametrize("group", ["settings,health,echo,mic", "pairing,confirm,notice,pinned"],
                         ids=["voice-and-settings", "pairing-and-panel"])
def test_tk_windows_survive_native_modal_messages(tmp_path, group):
    from subprocess import PIPE
    from tools.perf.windows_tray import isolated_child

    with isolated_child([sys.executable, "-X", "faulthandler", __file__, str(tmp_path), group],
                        stdout=PIPE, stderr=PIPE, text=True) as child:
        output, errors = child.communicate(timeout=22)
    assert child.returncode == 0, f"{output}\n{errors}"
    assert "modal dispatch survived: 4 windows, 8 loops" in output
    assert not errors, errors


@pytest.mark.skipif(sys.platform != "win32", reason="Windows GUI CRT stderr")
def test_pythonw_has_a_native_trace_sink_and_clears_it_on_normal_exit(tmp_path):
    from tools.perf.windows_tray import isolated_child

    pythonw = Path(sys._base_executable).with_name("pythonw.exe")
    if not pythonw.is_file():
        pytest.skip("pythonw.exe is unavailable")
    path = tmp_path / "tray.fatal.log"
    program = """
import ctypes, os, sys
from desktop.windows.diagnostics import FATAL_LIMIT, FatalTrace
trace = FatalTrace(sys.argv[1])
trace.open()
assert sys.stderr is None and trace.native_stderr
fileno = ctypes.WinDLL("ucrtbase")._fileno
fileno.argtypes, fileno.restype = (ctypes.c_void_p,), ctypes.c_int
fd = fileno(trace.native_stderr[1])
os.write(fd, b"x" * (FATAL_LIMIT + 1))
trace.trim()
assert trace.path.stat().st_size == 0
os.write(fd, b"fixture")
assert trace.path.stat().st_size == len(b"fixture")
trace.close()
assert trace.path.stat().st_size == 0
"""
    error_path = tmp_path / "fixture-error.log"
    wrapper = ("import sys, traceback; from pathlib import Path\n"
               "try: exec(sys.argv[3])\n"
               "except Exception:\n"
               "    Path(sys.argv[2]).write_text(traceback.format_exc())\n"
               "    raise")
    with isolated_child([str(pythonw), "-c", wrapper, str(path), str(error_path), program]) as child:
        status = child.wait(timeout=8)
    assert status == 0, error_path.read_text() if error_path.exists() else status


def exercise(folder, group=None):
    import ctypes as c
    from ctypes import wintypes as w
    import os
    from queue import SimpleQueue
    from threading import Thread
    from time import monotonic
    from types import SimpleNamespace

    from desktop.windows.app import App
    from desktop.windows.loop import MessageLoop
    from desktop.windows.smoke import FakeBackend, TARGET
    from desktop.windows.tray import _bind

    os.environ["HEARWIRE_DISCOVERY_HOME"] = os.environ["LOCALAPPDATA"] = str(folder)
    user = c.WinDLL("user32", use_last_error=True)
    c.WinDLL("kernel32").SetErrorMode(2)  # No crash prompt for this fixture process.
    move = _bind(user, "SetWindowPos", w.BOOL, w.HWND, w.HWND, c.c_int, c.c_int, c.c_int, c.c_int, w.UINT)
    ancestor = _bind(user, "GetAncestor", w.HWND, w.HWND, w.UINT)
    style = _bind(user, "GetWindowLongW", c.c_long, w.HWND, c.c_int)
    loop = MessageLoop()
    app = App(loop, folder / "tray.json", {"push_to_talk": True}, FakeBackend(), "smoke", "", smoke=True)
    app.reachable = True
    app.tray.tooltip = lambda *_: None
    app.tray._check_focus = lambda _window: None
    draft = {"message": "A fixture review.", "candidates": [TARGET], "verdict": "send",
             "auto_send_voice": True, "risky": False}
    exceptions = SimpleQueue()
    workers = []

    def confirm():
        app.open_pairing()
        app.ask(app.windows["pairing"], "Review hub address", "Hub address: https://example.test",
                yes=lambda: None)

    def pinned():
        app.tray._open()
        app.tray.toggle_pin()

    cases = (
        ("settings", app.open_settings), ("health", app.show_health),
        ("echo", lambda: app.echo(draft)), ("mic", app.show_push), ("pairing", app.open_pairing),
        ("confirm", confirm), ("notice", lambda: app.notice("Fixture notice", show=True)), ("pinned", pinned),
    )
    selected = tuple((key, show) for key, show in cases if group is None or key in group)
    cases = iter(selected)
    total = 0
    in_tcl = False

    def instrument_poll():
        poll = loop.tk.dooneevent

        def observed_poll(flags):
            nonlocal in_tcl
            in_tcl = True
            try:
                return poll(flags)
            finally:
                in_tcl = False

        loop.tk.dooneevent = observed_poll

    def next_window():
        item = next(cases, None)
        if item is None:
            # Exercise real WM_QUIT consumption once Tcl owns dispatch.
            user.PostQuitMessage(0)
            return
        key, show = item
        show()
        if total == 0:
            instrument_poll()
        page = app.tray.popup if key == "pinned" else app.windows[key]
        window = page.winfo_toplevel()
        window.update()
        modes = iter(((0x0231, 0x0232), (0x0211, 0x0212)))

        def round_():
            nonlocal total
            mode = next(modes, None)
            if mode is None:
                if key == "pinned":
                    app.tray._dismiss()
                else:
                    app.dismiss(key)
                    if key == "confirm":
                        app.dismiss("pairing")
                loop.after_idle(next_window)
                return
            enter, leave = mode
            assert window.winfo_viewable(), key
            hwnd = ancestor(window.winfo_id(), 2)
            assert hwnd
            assert not style(hwnd, -16) & 0x00CC0000, key  # caption, system menu, resize frame
            if key in {"echo", "mic", "pairing", "confirm"}:
                assert not style(hwnd, -20) & 0x80, key  # WS_EX_TOOLWINDOW
            hits, queued, sending, native_timing = [], [], [], []
            configure = window.bind("<Configure>", lambda e: hits.append("move") if e.widget is window else None,
                                    add="+")
            focus = window.bind("<FocusIn>", lambda _e: hits.append("focus"), add="+")
            def callback_error(_kind, exc, _tb):
                exceptions.put(exc)
                user.PostQuitMessage(1)

            loop.tk.report_callback_exception = callback_error
            left, top, width, height = (window.winfo_x(), window.winfo_y(),
                                       window.winfo_width(), window.winfo_height())
            if key == "echo":
                # An already-due, otherwise eligible draft must still require explicit Send.
                app.talk.draft = (draft, None, monotonic() + 20, monotonic() - .1)
                page.countdown_label = SimpleNamespace(configure=lambda **_kwargs: queued.append(in_tcl))
                app.backend.tell = lambda *_args, **_kwargs: sending.append(True)
            stop_watch = loop.watch_modal(app.pause_auto_send)
            assert stop_watch is not None
            native_message = loop.native_message
            entered = False

            def observed_message(target, message):
                nonlocal entered
                native_message(target, message)
                if target == hwnd and message == enter and not entered:
                    entered = True
                    loop.after_idle(inside_modal)

            loop.native_message = observed_message

            def mutate():
                try:
                    # Windows sends the geometry messages synchronously from this worker.
                    if not move(hwnd, None, left + 13, top + 15, width + 17, height + 19, 0x0014):
                        raise RuntimeError(f"{key} {enter:#x}: {c.WinError(c.get_last_error())}")
                except Exception as error:
                    exceptions.put(error)
                finally:
                    loop.post(hwnd, leave, 0, 0)
                    loop.call_soon(finish)

            def layout():
                # This is the same synchronous placement used by the tray, submitted as
                # application work while Windows owns a modal track.
                app.tray.shell.resize(window, width + 31, height + 31)
                native_timing.append(in_tcl)

            def start_worker():
                worker = Thread(target=mutate, name="fixture HWND resize")
                workers.append(worker)
                worker.start()

            def inside_modal():
                window.event_generate("<FocusIn>", when="tail")
                if key == "echo":
                    assert app.talk.draft[3] is None
                loop.after_idle(layout)
                loop.tk.after(20, start_worker)

            def finish():
                nonlocal total
                workers[-1].join()
                if not exceptions.empty():
                    raise exceptions.get()
                assert native_timing == [False]
                assert "move" in hits and "focus" in hits, (key, enter, hits)
                if key == "echo":
                    app.talk.tick(False)
                    assert not sending and app.talk.draft[3] is None and queued == [False]
                    app.talk.draft = None
                window.unbind("<Configure>", configure)
                window.unbind("<FocusIn>", focus)
                stop_watch()
                loop.native_message = native_message
                total += 1
                loop.after_idle(round_)

            assert loop.post(hwnd, enter, 0, 0)

        loop.after_idle(round_)

    try:
        loop.after_idle(next_window)
        assert loop.pump() == "WM_QUIT"
        if not exceptions.empty():
            raise exceptions.get()
        assert total == len(selected) * 2
    finally:
        app.quit()
        for worker in workers:
            worker.join(timeout=1)
    print(f"modal dispatch survived: {len(selected)} windows, {total} loops")


if __name__ == "__main__":
    from test_windows_shortcut import run_on_private_desktop

    group = sys.argv[2].split(",") if len(sys.argv) > 2 else None
    run_on_private_desktop(Path(sys.argv[1]), lambda profile: exercise(profile, group))
