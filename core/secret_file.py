"""Private, expiring file delivery on the requesting machine."""
if __name__ == "__main__":  # run by path from core/: hook/ and desktop/ live at the checkout root
    import sys as _sys
    from os.path import abspath as _abspath, dirname as _dirname
    if _dirname(_dirname(_abspath(__file__))) not in _sys.path:
        _sys.path.insert(1, _dirname(_dirname(_abspath(__file__))))
from contextlib import contextmanager
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid

from secret_protocol import MAX_VALUE

DIRECTORY = re.compile(r"hearwire-secret-(?:(\d{13})-)?[0-9a-f]{32}")


def deliver(value, lifetime):
    helper = str(Path(__file__).resolve())
    creationflags = (subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
                     if os.name == "nt" else 0)
    process = subprocess.Popen([sys.executable, "-E", "-s", "-B", helper, str(lifetime)],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               creationflags=creationflags, start_new_session=os.name == "posix")
    threading.Thread(target=process.wait, daemon=True).start()
    with process.stdin, process.stdout:
        process.stdin.write(value)
        process.stdin.close()
        reply = process.stdout.readline(32768)
    if not reply.endswith(b"\n"):
        raise OSError("private file delivery failed")
    path = Path(os.fsdecode(reply[:-1]))
    if not path.is_absolute():
        raise OSError("private file delivery failed")
    return str(path)


def _directory(parent, lifetime):
    expiry = int((time.time() + lifetime) * 1000)
    directory = parent / f"hearwire-secret-{expiry}-{uuid.uuid4().hex}"
    if os.name == "nt":
        from windows_acl import create_private_directory

        create_private_directory(directory, owner_only=True)
    else:
        directory.mkdir(mode=0o700)
    return directory


def _open(path):
    if os.name == "nt":
        from windows_acl import create_private_file

        return create_private_file(path, owner_only=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    return os.fdopen(fd, "wb")


def _remove(path, retries=30):
    for attempt in range(retries + 1):
        try:
            path.unlink(missing_ok=True)
            path.parent.rmdir()
            return
        except PermissionError:
            if os.name != "nt" or attempt == retries:
                return
            time.sleep(1)
        except OSError:
            return


def discard(path):
    _remove(Path(path), retries=0)


def _sweep(parent):
    now = time.time()
    for directory in parent.iterdir():
        match = DIRECTORY.fullmatch(directory.name)
        if not match:
            continue
        try:
            attrs = directory.lstat()
            if not stat.S_ISDIR(attrs.st_mode) or directory.is_symlink() or directory.is_junction():
                continue
            deadline = int(match[1]) / 1000 if match[1] else attrs.st_mtime + 120
            if deadline > now:
                continue
            if os.name == "nt":
                from windows_acl import descriptor, private

                if not private(directory, descriptor(directory), directory=True, owner_only=True):
                    continue
            elif attrs.st_uid != os.getuid() or attrs.st_mode & 0o077:
                continue
            path = directory / "value"
            if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
                continue
            discard(path)
        except (OSError, ValueError):
            continue


@contextmanager
def _cleanup_signals(path):
    caught = False

    def stop(signum, frame):
        nonlocal caught
        if not caught:
            caught = True
            raise SystemExit(0)

    names = ("SIGTERM", "SIGINT", "SIGHUP", "SIGBREAK")
    handlers = {getattr(signal, name): signal.signal(getattr(signal, name), stop)
                for name in names if hasattr(signal, name)}
    try:
        with _windows_console_cleanup(path):
            yield
    finally:
        for number, old in handlers.items():
            signal.signal(number, old)


@contextmanager
def _windows_console_cleanup(path):
    if os.name != "nt":
        yield
        return
    import ctypes
    from ctypes import wintypes

    handler_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)
    register = ctypes.WinDLL("kernel32", use_last_error=True).SetConsoleCtrlHandler
    register.argtypes = [handler_type, wintypes.BOOL]
    register.restype = wintypes.BOOL

    @handler_type
    def on_event(event):
        if event in (0, 1, 2, 5, 6):
            discard(path)
        return False

    installed = register(on_event, True)
    try:
        yield
    finally:
        if installed:
            register(on_event, False)


def _receive(lifetime):
    if not 5 <= lifetime <= 120:
        return 1
    if os.name == "posix":
        import resource

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    parent = Path(tempfile.gettempdir()).resolve(strict=True)
    _sweep(parent)
    value = sys.stdin.buffer.read(MAX_VALUE + 1)
    if not 0 < len(value) <= MAX_VALUE:
        return 1
    path = _directory(parent, lifetime) / "value"
    with _cleanup_signals(path):
        try:
            with _open(path) as stream:
                stream.write(value)
            del value
            deadline = time.monotonic() + lifetime
            sys.stdout.buffer.write(os.fsencode(path) + b"\n")
            sys.stdout.buffer.flush()
            time.sleep(max(0, deadline - time.monotonic()))
        finally:
            _remove(path)
    return 0


if __name__ == "__main__":
    try:
        status = _receive(int(sys.argv[1]))
    except (IndexError, OSError, ValueError):
        status = 1
    raise SystemExit(status)
