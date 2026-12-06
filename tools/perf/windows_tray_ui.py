"""Profile the visible Windows tray with fixed state and an isolated profile."""
import argparse
from collections import Counter, defaultdict
import cProfile
import ctypes as c
from ctypes import wintypes as w
from functools import wraps
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Timer
import time

ROOT = Path(__file__).resolve().parents[2]
IDLE_COUNTERS = ("configure", "canvas_paint", "canvas_edit", "layout",
                 "getobject", "getobject_answered", "notify", "redraw")


class Counters:
    def __init__(self):
        self.started = None
        self.values = defaultdict(Counter)
        self.canvases = set()

    def add(self, name):
        if self.started is not None:
            self.values[int(time.monotonic() - self.started)][name] += 1

    def wrap(self, owner, attribute, name):
        original = getattr(owner, attribute, None)
        if original is None:
            return

        @wraps(original)
        def counted(*args, **kwargs):
            self.add(name)
            return original(*args, **kwargs)

        setattr(owner, attribute, counted)

    def install(self):
        from tkinter import Canvas, Misc
        from desktop.windows import accessibility, panel, tray

        bind = Misc.bind

        def counted_bind(widget, sequence=None, func=None, add=None):
            if sequence == "<Configure>" and callable(func):
                handle = func

                @wraps(handle)
                def func(event):
                    self.add("configure")
                    return handle(event)

            return bind(widget, sequence, func, add)

        Misc.bind = counted_bind
        for method in ("configure", "itemconfigure", "_create"):
            self.wrap(Canvas, method, "canvas_edit")
        self.wrap(panel, "render", "layout")
        self.wrap(tray.Tray, "fit_panel", "layout")

        def instrument(owner, method, name):
            initialize = owner.__init__

            @wraps(initialize)
            def init(instance, *args, **kwargs):
                initialize(instance, *args, **kwargs)
                self.wrap(instance, method, name)

            owner.__init__ = init

        instrument(accessibility.Accessibility, "notify", "notify")
        instrument(tray._Shell, "redraw", "redraw")

    def watch_native(self, window):
        from tkinter import Canvas
        from desktop.windows.tray import _bind

        pending = [window]
        while pending:
            widget = pending.pop()
            pending.extend(widget.winfo_children())
            if isinstance(widget, Canvas):
                self.canvases.add(widget.winfo_id())

        class Message(c.Structure):
            _fields_ = [("result", w.LPARAM), ("lp", w.LPARAM), ("wp", w.WPARAM),
                        ("number", w.UINT), ("hwnd", w.HWND)]

        user = c.windll.user32
        hook_proc = c.WINFUNCTYPE(w.LPARAM, c.c_int, w.WPARAM, w.LPARAM)
        install = _bind(user, "SetWindowsHookExW", w.HANDLE, c.c_int, hook_proc, w.HMODULE, w.DWORD)
        remove = _bind(user, "UnhookWindowsHookEx", w.BOOL, w.HANDLE)
        next_hook = _bind(user, "CallNextHookEx", w.LPARAM, w.HANDLE, c.c_int, w.WPARAM, w.LPARAM)

        @hook_proc
        def observe(code, wp, lp):
            if code >= 0 and lp:
                event = c.cast(lp, c.POINTER(Message)).contents
                if event.number == 0x003D:
                    self.add("getobject")
                    if event.result:
                        self.add("getobject_answered")
                elif event.number == 0x000F and event.hwnd in self.canvases:
                    self.add("canvas_paint")
            return next_hook(None, code, wp, lp)

        hook = install(12, observe, None, c.windll.kernel32.GetCurrentThreadId())  # WH_CALLWNDPROCRET
        if not hook:
            raise c.WinError()

        def stop():
            # The closure keeps the callback alive until after it is unhooked.
            remove(hook)
            return observe

        return stop


def run(source, seconds, profile=None, reopen=False, window="panel"):
    sys.path[:0] = [str(source), str(Path(source, "core"))]
    from desktop.windows.app import App
    from desktop.windows.loop import MessageLoop
    from desktop.windows.smoke import FakeBackend, TARGET

    counters = Counters()
    if not profile:
        counters.install()
    result = {}
    with TemporaryDirectory(prefix="hearwire-tray-ui-") as folder:
        root = MessageLoop()
        backend = FakeBackend()
        backend.voice_enabled = window == "settings"
        backend.voice_catalog = lambda: {"default": "bella", "by_agent": {"codex": "bella"}, "voices": [
            {"id": "bella", "status": "installed", "name": "Bella", "preview": "/v1/voices/bella/preview.m4a"}]}
        backend.machine_catalog = lambda _device: {"summary": {"mode": "off"}}
        app = App(root, Path(folder) / "tray.json", {"push_to_talk": True}, backend, "smoke", "", smoke=True)
        app.reachable = True
        app.state = dict(speaker="smoke", devices=[{"id": "smoke", "name": "Studio headset", "online": True,
                                                  "form": "desktop"}])
        app.spoken_target = dict(TARGET, name="Volume fix", agent="Codex")
        error = []
        idle = cProfile.Profile() if profile else None
        timers = []
        stop_native = None

        def guard(callback):
            try:
                callback()
            except Exception as exc:
                error.append(exc)
                app.quit()

        def later(delay, callback):
            timer = Timer(delay, root.call_soon, args=(lambda: guard(callback),))
            timer.daemon = True
            timer.start()
            timers.append(timer)
            return timer

        def open_window():
            started = time.perf_counter()
            if window == "panel":
                app.tray._clicked()
            else:
                app.open_settings()
            root.call_soon(lambda: guard(lambda: observe_map(started)))

        def observe_map(started):
            page = app.tray.popup if window == "panel" else app.windows["settings"]
            if page is None:
                raise RuntimeError(f"The {window} did not open")
            if page.winfo_viewable():
                opened(started)
                return

            def mapped(event):
                if event.widget is page:
                    deadline.cancel()
                    page.unbind("<Map>", binding)
                    root.call_soon(lambda: guard(lambda: opened(started)))

            binding = page.bind("<Map>", mapped, add="+")

            def map_deadline():
                raise RuntimeError(f"The {window} did not map within two seconds")

            deadline = later(2, map_deadline)

        def opened(started):
            popup = app.tray.popup if window == "panel" else app.windows.get("settings")
            if not app.tray.added or popup is None or not popup.winfo_viewable():
                raise RuntimeError(f"The tray icon or {window} did not map")
            if window == "panel":
                popup.unbind("<FocusOut>")  # Keep the isolated fixture visible.
            measured = round((time.perf_counter() - started) * 1000, 2)
            if f"first_{window}_ms" not in result:
                result[f"first_{window}_ms"] = measured
                if reopen:
                    later(1, close_window)
                    return
            else:
                result[f"reopen_{window}_ms"] = measured
            later(1, lambda: sample(popup))

        def close_window():
            if window == "panel":
                app.tray._dismiss()
                if hasattr(app.tray.shell, "double_click_time"):
                    later(app.tray.shell.double_click_time() / 1000 + .05, open_window)
                    return
            else:
                app.dismiss("settings")
            later(.1, open_window)

        def sample(popup):
            nonlocal stop_native
            stop_native = counters.watch_native(popup) if not profile else None
            cpu = time.thread_time()
            counters.started = time.monotonic()
            if idle:
                idle.enable()

            def finish():
                nonlocal stop_native
                if idle:
                    idle.disable()
                    idle.dump_stats(str(profile))
                elapsed = time.monotonic() - counters.started
                result["seconds"] = round(elapsed, 3)
                result["ui_cpu_percent_one_core"] = round((time.thread_time() - cpu) * 100 / elapsed, 3)
                by_second = [counters.values[index] for index in range(int(elapsed) + 1)]
                totals = sum(by_second, Counter())
                result["events"] = {name: totals[name] for name in IDLE_COUNTERS}
                result["events_by_second"] = by_second
                counters.started = None
                if stop_native:
                    stop_native()
                    stop_native = None
                app.quit()

            later(seconds, finish)

        try:
            root.call_soon(lambda: guard(open_window))
            root.run()
        finally:
            for timer in timers:
                timer.cancel()
            for timer in timers:
                timer.join()
            try:
                if stop_native:
                    stop_native()
            finally:
                if not app.closed:
                    app.quit()
        if error:
            raise error[0]
        if "seconds" not in result:
            raise RuntimeError("The tray closed before completing the idle sample")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT)
    parser.add_argument("--seconds", type=float, default=10)
    parser.add_argument("--profile", type=Path, help="Write the idle cProfile result instead of counting Win32 events")
    parser.add_argument("--reopen", action="store_true", help="Sample a second opening after Tk has loaded")
    parser.add_argument("--check", action="store_true", help="Fail on repeated idle work or seconds of startup painting")
    parser.add_argument("--window", choices=("panel", "settings"), default="panel")
    args = parser.parse_args()
    if args.seconds <= 0 or (args.check and args.profile):
        parser.error("Use a positive interval and choose either --check or --profile")
    result = run(args.source.resolve(), args.seconds, args.profile, args.reopen, args.window)
    print(json.dumps(result, indent=2))
    # Allow incidental desktop focus changes. Rendering an unchanged panel
    # or continuously resizing it will fail even on a fast hosted machine.
    if args.check and (result[f"first_{args.window}_ms"] >= 2000 or result["ui_cpu_percent_one_core"] >= 3
                       or any(result["events"][name] > 2 for name in IDLE_COUNTERS if not name.startswith("getobject"))):
        parser.exit(1, f"Unexpected work while opening or idling the {args.window} window.\n")


if __name__ == "__main__":
    main()
