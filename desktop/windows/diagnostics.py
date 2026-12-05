"""Small, private-by-content diagnostics for the console-free Windows tray."""
from datetime import datetime, timezone
import faulthandler
import os
from pathlib import Path
import sys
import threading
import traceback

LIMIT = 32 * 1024
FATAL_LIMIT = 128 * 1024
COUNTDOWN_BLOCKERS = frozenset({
    "review", "session", "escape-unavailable", "eligibility", "interaction", "native-evidence",
    "deadline", "window", "work-area", "occlusion", "foreground", "notifications",
    "virtual-desktop", "native-tracking", "hotkey-queued", "escape-held",
})


class TrayErrors:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.last_error = None
        self.streaks = {}
        try:
            with self.path.open("rb") as stream:
                stream.seek(max(0, self.path.stat().st_size - LIMIT))
                lines = stream.readlines()
            for line in reversed(lines):
                if b" loop-return " not in line and b" countdown-blocked " not in line:
                    stamp = line.split(b" ", 1)[0].decode("ascii")
                    self.last_error = datetime.fromisoformat(stamp).isoformat(timespec="seconds")
                    break
        except (OSError, ValueError, UnicodeError):
            pass

    def record(self, source, error, tb=None, *, streak=None):
        # Exception messages and source lines can contain credentials, URLs
        # or message text. Log only fixed context, type and code locations.
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        frames = []
        current = tb if tb is not None else error.__traceback__
        for frame, number in traceback.walk_tb(current):
            file = Path(frame.f_code.co_filename).name
            name = frame.f_code.co_name
            if file.removesuffix(".py").isidentifier() and name.isidentifier():
                frames.append(f"{file}:{number}:{name}")
        kind = type(error).__name__
        kind = kind if kind.isidentifier() else "Exception"
        signature = kind, tuple(frames[-8:])
        key = source, streak
        with self.lock:
            previous = self.streaks.get(key)
            self.last_error = stamp
            if previous and previous[0] == signature:
                self.streaks[key] = (signature, previous[1] + 1)
                return
            self._finish(key, stamp)
            self.streaks[key] = (signature, 0)
            self._write(f"{stamp} {source} {kind} " + " ".join(signature[1]))

    def recovered(self, source, *, streak=None):
        key = source, streak
        if key in self.streaks:
            stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
            with self.lock:
                self._finish(key, stamp)

    def _finish(self, key, stamp):
        previous = self.streaks.pop(key, None)
        if previous and previous[1]:
            (kind, _), repeats = previous
            source, _ = key
            self._write(f"{stamp} {source} {kind} repeated {repeats} times")

    def note(self, reason):
        reason = reason if reason in ("WM_QUIT", "closed", "exception") else "returned"
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.lock:
            for key in tuple(self.streaks):
                self._finish(key, stamp)
            self._write(f"{stamp} loop-return {reason}")

    def countdown_blocked(self, reason):
        reason = reason if reason in COUNTDOWN_BLOCKERS else "unknown"
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.lock:
            self._write(f"{stamp} countdown-blocked {reason}")

    def _write(self, text):
        payload = text.encode("ascii", "replace")[:LIMIT - 1].rstrip(b"\n") + b"\n"
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.exists() and self.path.stat().st_size + len(payload) > LIMIT:
                self.path.replace(self.path.with_suffix(".log.1"))
            with self.path.open("ab") as stream:
                stream.write(payload)
        except OSError:
            # A full disk or an owned profile lock cannot take down the UI.
            pass

    def thread_error(self, args):
        self.record("background-thread", args.exc_value, args.exc_traceback)


class FatalTrace:
    """Leave one previous abort trace and an empty file during a healthy run."""

    def __init__(self, path):
        self.path = Path(path)
        self.previous = False
        self.previous_at = None
        self.stream = None
        self.was_enabled = False
        self.native_stderr = None

    def _open_gui_stderr(self):
        import ctypes as c

        crt = c.WinDLL("ucrtbase")
        iob = getattr(crt, "__acrt_iob_func")
        iob.argtypes, iob.restype = (c.c_uint,), c.c_void_p
        reopen = crt._wfreopen_s
        reopen.argtypes = (c.POINTER(c.c_void_p), c.c_wchar_p, c.c_wchar_p, c.c_void_p)
        reopen.restype = c.c_int
        fileno = crt._fileno
        fileno.argtypes, fileno.restype = (c.c_void_p,), c.c_int
        file = c.c_void_p()
        if reopen(c.byref(file), str(self.path), "wb", iob(2)):
            raise OSError("Cannot open the native fatal trace")
        self.native_stderr = (reopen, file)
        return os.fdopen(os.dup(fileno(file)), "wb", buffering=0)

    def _close_gui_stderr(self):
        if self.native_stderr:
            import ctypes as c

            reopen, file = self.native_stderr
            reopen(c.byref(c.c_void_p()), "NUL", "wb", file)
            self.native_stderr = None

    def open(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.exists() and self.path.stat().st_size:
                with self.path.open("rb") as source:
                    modified = os.fstat(source.fileno()).st_mtime
                    source.seek(max(0, self.path.stat().st_size - FATAL_LIMIT))
                    previous = source.read(FATAL_LIMIT)
                self.path.with_suffix(".log.1").write_bytes(previous)
                self.previous = any(line.startswith((b"Fatal Python error:", b"Windows fatal exception:"))
                                    for line in previous.splitlines())
                if self.previous:
                    self.previous_at = modified
            # CPython writes Py_FatalError directly to the C stderr stream, then
            # disables faulthandler before aborting. Pythonw starts with no C stderr.
            if sys.platform == "win32" and sys.stderr is None:
                try:
                    self.stream = self._open_gui_stderr()
                except (AttributeError, OSError):
                    self._close_gui_stderr()
            if self.stream is None:
                self.stream = self.path.open("wb", buffering=0)
            self.was_enabled = faulthandler.is_enabled()
            # CPython limits a single thread's fatal dump to 100 frames with bounded text.
            faulthandler.enable(file=self.stream, all_threads=False)
        except (OSError, RuntimeError, ValueError):
            self._close_gui_stderr()
            if self.stream is not None:
                self.stream.close()
                self.stream = None

    def trim(self):
        """Cap ordinary native stderr output at the next application work batch."""
        if self.native_stderr and self.stream:
            try:
                if self.stream.tell() > FATAL_LIMIT:
                    self.stream.seek(0)
                    self.stream.truncate()
            except OSError:
                pass

    def close(self):
        if self.stream is None:
            return
        try:
            faulthandler.disable()
            if self.was_enabled:
                faulthandler.enable()
        except (OSError, RuntimeError, ValueError):
            pass
        finally:
            if self.native_stderr:
                self._close_gui_stderr()
                try:
                    self.stream.truncate(0)
                except OSError:
                    pass
            self.stream.close()
            self.stream = None
