"""Play bounded, local voice auditions on a worker with Windows Media Foundation."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import time


def play_clip(clip, stop, suffix=".m4a", deadline=15.0):
    """Play one clip to completion with MFPlay. ``deadline`` seconds cap a voice
    preview; ``None`` plays a full thread reply without the preview cap."""
    import ctypes as c
    from ctypes import wintypes as w

    from .accessibility import method
    from .tray import _bind

    if stop.is_set():
        return
    with TemporaryDirectory(prefix="hearwire-preview-") as folder:
        file = Path(folder) / f"voice{suffix}"
        file.write_bytes(clip)
        ole = c.WinDLL("ole32")
        initialize = _bind(ole, "CoInitializeEx", c.c_long, c.c_void_p, w.DWORD)
        uninitialize = _bind(ole, "CoUninitialize", None)
        create = _bind(c.WinDLL("mfplay"), "MFPCreateMediaPlayer", c.c_long, w.LPCWSTR, w.BOOL,
                       w.DWORD, c.c_void_p, w.HWND, c.POINTER(c.c_void_p))
        user = c.WinDLL("user32")
        peek = _bind(user, "PeekMessageW", w.BOOL, c.POINTER(w.MSG), w.HWND, w.UINT, w.UINT, w.UINT)
        dispatch = _bind(user, "DispatchMessageW", w.LPARAM, c.POINTER(w.MSG))
        if initialize(None, 0) < 0:  # MTA on the preview worker, away from Tk dispatch.
            raise OSError("Windows audio preview could not initialize.")
        player, item = c.c_void_p(), c.c_void_p()
        try:
            if stop.is_set():
                return
            if create(None, False, 0, None, None, c.byref(player)) < 0 or not player:
                raise OSError("Windows could not open the voice preview.")
            load = method(player, 14, c.c_long, w.LPCWSTR, w.BOOL, c.c_size_t, c.POINTER(c.c_void_p))
            attach = method(player, 16, c.c_long, c.c_void_p)
            if load(player, str(file), True, 0, c.byref(item)) < 0 or not item or attach(player, item) < 0:
                raise OSError("Windows could not decode the voice preview.")
            if stop.is_set():
                return
            if method(player, 3, c.c_long)(player) < 0:
                raise OSError("Windows could not start the voice preview.")
            get_state = method(player, 13, c.c_long, c.POINTER(c.c_int))
            state, message = c.c_int(), w.MSG()
            started = False
            startup_limit = time.monotonic() + 4
            deadline = None if deadline is None else startup_limit + deadline
            while not stop.is_set():
                # MFPlay's private windows are on this worker. Never pump Tk from ctypes.
                for _ in range(32):
                    if not peek(c.byref(message), None, 0, 0, 1):
                        break
                    if message.message == 0x0012:  # WM_QUIT
                        return
                    dispatch(c.byref(message))
                if get_state(player, c.byref(state)) < 0 or state.value == 4:
                    raise OSError("Windows could not play the voice preview.")
                now = time.monotonic()
                if state.value == 2:
                    started = True
                elif started:
                    return
                elif now >= startup_limit:
                    raise OSError("Windows did not start the voice preview.")
                if stop.wait(.075) or (deadline is not None and now >= deadline):
                    return
        finally:
            try:
                if player:
                    try:
                        method(player, 38, c.c_long)(player)  # IMFPMediaPlayer::Shutdown
                    finally:
                        method(player, 2, w.ULONG)(player)
                if item:
                    method(item, 2, w.ULONG)(item)
            finally:
                uninitialize()


class Preview:
    def __init__(self):
        self.executor = None
        self.cancel = None
        self.future = None

    def play(self, download, suffix=".m4a"):
        return self.run(lambda stop: play_clip(download(), stop, suffix))

    def run(self, task):
        """Run task(stop) on the one audition worker, after stopping whatever played before."""
        self.stop()
        if self.executor is None:
            self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="Hearwire audition")
        stop = self.cancel = Event()

        def run():
            if not stop.is_set():
                task(stop)

        self.future = self.executor.submit(run)
        return self.future

    def stop(self):
        if self.cancel is not None:
            self.cancel.set()
            self.future.cancel()
            self.future = self.cancel = None

    def close(self):
        self.stop()
        if self.executor is not None:
            self.executor.shutdown(wait=False, cancel_futures=True)
            self.executor = None
