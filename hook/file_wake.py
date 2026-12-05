"""Wait for local file changes without a polling thread."""
from contextlib import ExitStack
import ctypes
import os
import select
import sys


def _windows(paths, lifetime):
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    first = kernel.FindFirstChangeNotificationW
    first.argtypes = (wintypes.LPCWSTR, wintypes.BOOL, wintypes.DWORD)
    first.restype = wintypes.HANDLE
    next_change = kernel.FindNextChangeNotification
    close = kernel.FindCloseChangeNotification
    next_change.argtypes = close.argtypes = (wintypes.HANDLE,)
    wait = kernel.WaitForMultipleObjects
    wait.argtypes = (wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE), wintypes.BOOL, wintypes.DWORD)
    wait.restype = wintypes.DWORD
    handles = []
    for path in paths:
        handle = first(os.fsdecode(path), False, 0x1 | 0x8 | 0x10)  # names, size, last write
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        handles.append(handle)
        lifetime.callback(close, handle)
    array = (wintypes.HANDLE * len(handles))(*handles)

    def wait_for_change(seconds):
        result = wait(len(array), array, False, max(1, int(seconds * 1000)))
        if result < len(array):
            if not next_change(array[result]):
                raise ctypes.WinError(ctypes.get_last_error())
        elif result != 258:  # WAIT_TIMEOUT
            raise ctypes.WinError(ctypes.get_last_error())

    return wait_for_change


def _linux(paths, lifetime):
    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
    if fd < 0:
        raise OSError(ctypes.get_errno(), "inotify_init1")
    lifetime.callback(os.close, fd)
    for path in paths:
        if libc.inotify_add_watch(fd, os.fsencode(path), 0x2 | 0x8 | 0x80 | 0x100 | 0x200) < 0:
            raise OSError(ctypes.get_errno(), "inotify_add_watch")

    def wait_for_change(seconds):
        if select.select([fd], [], [], seconds)[0]:
            try:
                os.read(fd, 65536)
            except BlockingIOError:
                pass

    return wait_for_change


def _kqueue(paths, lifetime):
    queue = select.kqueue()
    lifetime.callback(queue.close)
    for path in paths:
        fd = os.open(path, os.O_RDONLY)
        lifetime.callback(os.close, fd)
        event = select.kevent(fd, filter=select.KQ_FILTER_VNODE,
                              flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                              fflags=select.KQ_NOTE_WRITE | select.KQ_NOTE_RENAME | select.KQ_NOTE_DELETE)
        queue.control([event], 0)
    return lambda seconds: queue.control(None, len(paths), seconds)


def open_watch(paths, lifetime, *, files=False):
    """Return a wait callable, or None for an unsupported filesystem/platform."""
    with ExitStack() as setup:
        try:
            if sys.platform == "win32":
                if files:
                    paths = tuple(dict.fromkeys(os.path.dirname(path) for path in paths))
                wait = _windows(paths, setup)
            elif sys.platform.startswith("linux"):
                wait = _linux(paths, setup)
            elif hasattr(select, "kqueue"):
                wait = _kqueue(paths, setup)
            else:
                return None
        except (AttributeError, OSError):
            return None
        lifetime.enter_context(setup.pop_all())
        return wait
