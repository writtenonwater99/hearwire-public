"""Pseudoterminal transports. Commands are argument vectors, never shell strings."""
if __name__ == "__main__":  # run by path from core/: hook/ and desktop/ live at the checkout root
    import sys as _sys
    from os.path import abspath as _abspath, dirname as _dirname
    if _dirname(_dirname(_abspath(__file__))) not in _sys.path:
        _sys.path.insert(1, _dirname(_dirname(_abspath(__file__))))
import errno
import os
import shutil
import signal
import struct
import threading

from contextlib import ExitStack


class UnixPTY:
    def __init__(self, command, size, session):
        import pty

        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            try:
                self.fd = 0
                self.resize(size)
                os.environ["HEARWIRE_WRAPPED_SESSION"] = session
                os.execvp(command[0], command)
            except BaseException:
                os.write(2, b"Hearwire: could not start child\r\n")
                os._exit(127)
        self.status = None
        self.stopping = threading.Event()

    def read(self):
        import select
        try:
            while not self.stopping.is_set():
                if select.select([self.fd], [], [], .2)[0]:
                    return os.read(self.fd, 8192)
            return b""
        except OSError as exc:
            if exc.errno != errno.EIO:
                raise
            return b""

    def write(self, data):
        while data:
            data = data[os.write(self.fd, data):]

    def paste_safe(self, data):
        import termios
        # A canonical, echoing tty buffers ordinary bytes for local editing. A
        # raw-mode TUI or password reader may act on even a single letter.
        attrs = termios.tcgetattr(self.fd)
        flags = attrs[3]
        reserved = {v[0] for v in attrs[6] if isinstance(v, bytes) and v}
        return (flags & termios.ICANON and flags & termios.ECHO
                and not attrs[0] & termios.ISTRIP and not reserved.intersection(data)
                and len(data) < os.fpathconf(self.fd, "PC_MAX_CANON"))

    def resize(self, size):
        import fcntl
        import termios
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", size[1], size[0], 0, 0))

    def poll(self):
        if self.status is None:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid:
                self.status = os.waitstatus_to_exitcode(status)
        return self.status

    def close(self):
        self.stopping.set()
        os.close(self.fd)
        if self.poll() is None:
            try:
                os.kill(self.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            _, status = os.waitpid(self.pid, 0)
            self.status = os.waitstatus_to_exitcode(status)


class WindowsPTY:
    """Native Windows 10 1809+ ConPTY. No third-party DLLs or shell."""
    def __init__(self, command, size, session):
        import ctypes as c
        import msvcrt
        import subprocess
        import sys
        from ctypes import wintypes as w

        H, P, D = w.HANDLE, c.c_void_p, w.DWORD
        kernel = c.WinDLL("kernel32", use_last_error=True)
        def api(name, result, *args):
            fn = getattr(kernel, name)
            fn.argtypes, fn.restype = args, result
            return fn

        class Startup(c.Structure):
            _fields_ = [("cb", D), ("reserved", P), ("desktop", P), ("title", P),
                        ("geometry_and_flags", D * 8), ("show", w.WORD), ("cbReserved2", w.WORD),
                        ("reserved2", P), ("standard_handles", H * 3), ("attributes", P)]

        class Process(c.Structure):
            _fields_ = [("process", H), ("thread", H), ("pid", D), ("tid", D)]

        make = api("CreatePseudoConsole", c.c_long, D, H, H, D, c.POINTER(H))
        self._resize = api("ResizePseudoConsole", c.c_long, H, D)
        close_console = api("ClosePseudoConsole", None, H)
        init = api("InitializeProcThreadAttributeList", w.BOOL, P, D, D, c.POINTER(c.c_size_t))
        update = api("UpdateProcThreadAttribute", w.BOOL, P, D, c.c_size_t, P, c.c_size_t, P, P)
        delete = api("DeleteProcThreadAttributeList", None, P)
        create = api("CreateProcessW", w.BOOL, w.LPCWSTR, w.LPWSTR, P, P, w.BOOL, D, P,
                     w.LPCWSTR, c.POINTER(Startup), c.POINTER(Process))
        close = api("CloseHandle", w.BOOL, H)
        self._exitcode = api("GetExitCodeProcess", w.BOOL, H, c.POINTER(D))
        self._wait = api("WaitForSingleObject", D, H, D)
        self._terminate = api("TerminateProcess", w.BOOL, H, w.UINT)
        self.console = H()
        info = Process()
        exe = shutil.which(command[0])
        if not exe or not exe.lower().endswith(".exe"):
            raise ValueError("Windows requires a native .exe (for scripts, pass the interpreter and script).")
        self._close_console = close_console
        with ExitStack() as persistent, ExitStack() as temporary:
            r, self.input = os.pipe()
            temporary.callback(os.close, r)
            persistent.callback(os.close, self.input)
            self.output, wfd = os.pipe()
            persistent.callback(os.close, self.output)
            temporary.callback(os.close, wfd)
            result = make(self._coord(size), msvcrt.get_osfhandle(r), msvcrt.get_osfhandle(wfd),
                          0, c.byref(self.console))
            if result < 0:
                raise OSError(f"CreatePseudoConsole failed (HRESULT {result:#x})")
            persistent.callback(self.finish)
            length = c.c_size_t()
            init(None, 1, 0, c.byref(length))
            attrs = c.create_string_buffer(length.value)
            if not init(attrs, 1, 0, c.byref(length)):
                raise c.WinError(c.get_last_error())
            temporary.callback(delete, attrs)
            if not update(attrs, 0, 0x20016, self.console, c.sizeof(H), None, None):
                raise c.WinError(c.get_last_error())
            startup = Startup(cb=c.sizeof(Startup), attributes=c.addressof(attrs))
            helper = [sys.executable, "-I", "-S", os.path.abspath(__file__), session, exe, *command[1:]]
            line = c.create_unicode_buffer(subprocess.list2cmdline(helper))
            if not create(sys.executable, line, None, None, False, 0x80000, None, None,
                          c.byref(startup), c.byref(info)):
                raise c.WinError(c.get_last_error())
            temporary.callback(close, info.thread)
            self.process = info.process
            persistent.callback(close, self.process)
            self._resources = persistent.pop_all()

    def finish(self):
        if self.console:
            self._close_console(self.console)
            self.console = None

    @staticmethod
    def _coord(size):
        return size[0] | size[1] << 16

    def resize(self, size):
        self._resize(self.console, self._coord(size))

    def read(self):
        try:
            return os.read(self.output, 8192)
        except BrokenPipeError:
            return b""

    def write(self, data):
        while data:
            data = data[os.write(self.input, data):]

    def paste_safe(self, data):
        # The host cannot inspect the foreground client's line-input mode.
        return False

    def poll(self):
        import ctypes as c
        if self._wait(self.process, 0) == 258:
            return None
        code = c.c_ulong()
        if not self._exitcode(self.process, c.byref(code)):
            raise c.WinError(c.get_last_error())
        return code.value

    def close(self):
        try:
            if self.poll() is None:
                self._terminate(self.process, 1)
        finally:
            self._resources.close()



if __name__ == "__main__":
    import subprocess
    import sys

    # Windows can copy the launcher's redirected standard handles even with
    # bInheritHandles=FALSE. Bind the actual client to its new console before
    # spawning it, without modifying the parent's process-wide handles.
    with open("CONIN$", "rb", buffering=0) as source, open("CONOUT$", "wb", buffering=0) as sink:
        env = dict(os.environ, HEARWIRE_WRAPPED_SESSION=sys.argv[1])
        proc = subprocess.Popen(sys.argv[2:], stdin=source, stdout=sink, stderr=sink, env=env)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        sys.exit(proc.wait())
