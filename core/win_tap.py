"""win_tap.py -- Built-in driverless Windows background muffle via WASAPI Process Loopback.

Replaces the external VB-Cable requirement on Windows 10 (build 19041+) and Windows 11 using
pure-Python ctypes against Microsoft's Mmdevapi.dll (`ActivateAudioInterfaceAsync` with
`VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK`), keeping Smart App Control 100% happy with zero
unsigned native binaries.

How it works while Bella speaks:
1. `speaker.py`'s `Ducker.hold()` records normal per-app volumes into `duck_ledger.json` FIRST
   and immediately steps active sessions down to Plain Duck (`normal * background_gain`).
2. When `muffle > 0`, `WinTapMuffler` spawns a zero-CPU crash-recovery watchdog (if not already
   watching `speaker.py`), opens per-root-PID WASAPI Process Loopback capture streams at 48 kHz
   float32, verifies capturability, and steps capturable sessions down to `normal * NEAR_MUTE`
   (`0.005`, -46 dB).
3. After a 120 ms pipeline settle drain (empirically ~89 ms on Windows 11 WASAPI) plus a
   per-packet peak guard, each tree is boosted by `1 / NEAR_MUTE` (preserving each session's
   exact `normal` relative level, at >75 dB SNR), summed, passed through `bgfx.BackgroundFilter`
   (dual RBJ low-pass biquads + Schroeder `Diffuser` + `background_gain`), and played on Bella's
   physical output with smooth raised-cosine fade-in and fade-out.
4. Before `Ducker.release()` restores session volumes to `normal`, `WinTapMuffler` fades out and
   closes all capture and output streams, dropping idle CPU to 0.0%.
"""
from __future__ import annotations

if __name__ == "__main__":  # run by path from core/: hook/ and desktop/ live at the checkout root
    import sys as _sys
    from os.path import abspath as _abspath, dirname as _dirname
    if _dirname(_dirname(_abspath(__file__))) not in _sys.path:
        _sys.path.insert(1, _dirname(_dirname(_abspath(__file__))))
import ctypes as c
from ctypes import wintypes as w
import math
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import audio_route
import sound_mix

NEAR_MUTE = 0.005               # -46 dB: inaudible leak, >75 dB float32 SNR when boosted x200
BOOST = 1.0 / NEAR_MUTE
SETTLE_S = 0.120                # measured 88.7 ms on Win11 WASAPI; 120 ms margin avoids pre-duck packets
PEAK_GUARD_MULT = 2.75          # max raw amplitude multiplier over expected near-mute peak
PEAK_GUARD_FLOOR = 0.0015
FADE_IN_S = 0.110
FADE_OUT_S = 0.090
POLL_SESSIONS_S = 0.060
PROBE_TIMEOUT_S = 0.200         # first loopback packets measured at 47-78 ms on Win11 Realtek; 35 ms was too short
PROBE_STEP_S = 0.015            # poll step so fast stacks proceed as soon as audio arrives
SR = 48000
BLOCK = 480                     # 10 ms at 48 kHz

VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK = "VAD\\Process_Loopback"
AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK = 1
PROCESS_LOOPBACK_MODE_INCLUDE_TREE = 0

AUDCLNT_SHAREMODE_SHARED = 0
AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
AUDCLNT_STREAMFLAGS_EVENTCALLBACK = 0x00040000
AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM = 0x80000000
AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY = 0x08000000
AUDCLNT_BUFFERFLAGS_SILENT = 0x2

VT_BLOB = 65
WAVE_FORMAT_IEEE_FLOAT = 3
S_OK = 0
SYNCHRONIZE = 0x00100000

# COM objects/thunks from an activation that timed out. Windows may still call `completed()`
# later, so its handler, vtable and callbacks must outlive the stream until that call has
# returned; `_prune_orphans()` frees an entry a grace period after its completion arrives.
_ORPHANS: list = []
_ORPHANS_LOCK = threading.Lock()
ORPHAN_GRACE_S = 1.0            # completed() has long since returned through its thunk by then


def _release_com(ptr) -> None:
    if ptr:
        try:
            method(ptr, 2, w.ULONG)(ptr)
        except Exception:
            pass


def _prune_orphans(now: float | None = None) -> int:
    """Drop timed-out activations whose late `completed()` has arrived and returned.

    Releases the async operation (and any client the constructor never took) before the
    handler, vtable and callback thunks it may still reference are let go. Pending ones stay."""
    now = time.monotonic() if now is None else now
    with _ORPHANS_LOCK:
        keep, gone = [], []
        for entry in _ORPHANS:
            done_at = entry["box"].get("completed_at")
            (gone if done_at is not None and now - done_at >= ORPHAN_GRACE_S else keep).append(entry)
        _ORPHANS[:] = keep
    for entry in gone:
        client = entry["box"].get("client")
        _release_com(getattr(client, "value", None))   # raced in just after the timeout: never used
        entry["box"]["client"] = None
        _release_com(entry["op"])
    return len(gone)


def supported(config: dict | None = None) -> bool:
    """Return True when built-in driverless Windows muffle is supported and enabled."""
    if sys.platform != "win32":
        return False
    if config is not None:
        if config.get("bgfx"):
            return False
        if config.get("win_tap") is False:
            return False
    try:
        ver = sys.getwindowsversion()
        if ver.build < 19041:
            return False
        mmdevapi = c.WinDLL("Mmdevapi.dll")
        return getattr(mmdevapi, "ActivateAudioInterfaceAsync", None) is not None
    except Exception:
        return False


if sys.platform == "win32":
    from desktop.windows.accessibility import Guid, method

    IID_IUNKNOWN = Guid.parse("00000000-0000-0000-c000-000000000046")
    IID_IAGILE = Guid.parse("94ea2b94-e9cc-49e0-c0ff-ee64ca8f5b90")
    IID_HANDLER = Guid.parse("41d949ab-9862-444a-80f6-c261334da5eb")
    IID_AUDIO_CLIENT = Guid.parse("1cb9ad4c-dbfa-4c32-b178-c2f568a703b2")
    IID_CAPTURE_CLIENT = Guid.parse("c8adbd64-e71e-48a0-a4de-185c395cd317")
    E_NOINTERFACE = c.c_long(0x80004002).value
    E_POINTER = c.c_long(0x80004003).value

    class ProcessLoopbackParams(c.Structure):
        _fields_ = [
            ("TargetProcessId", w.DWORD),
            ("ProcessLoopbackMode", c.c_int),
        ]

    class AudioClientActivationParams(c.Structure):
        _fields_ = [
            ("ActivationType", c.c_int),
            ("ProcessLoopbackParams", ProcessLoopbackParams),
        ]

    class Blob(c.Structure):
        _fields_ = [
            ("cbSize", w.ULONG),
            ("pBlobData", c.c_void_p),
        ]

    class PropVariantBlob(c.Structure):
        _fields_ = [
            ("vt", w.USHORT),
            ("wReserved1", w.WORD),
            ("wReserved2", w.WORD),
            ("wReserved3", w.WORD),
            ("blob", Blob),
        ]

    class WaveFormatEx(c.Structure):
        _fields_ = [
            ("wFormatTag", w.WORD),
            ("nChannels", w.WORD),
            ("nSamplesPerSec", w.DWORD),
            ("nAvgBytesPerSec", w.DWORD),
            ("nBlockAlign", w.WORD),
            ("wBitsPerSample", w.WORD),
            ("cbSize", w.WORD),
        ]

    QI_FUNC = c.WINFUNCTYPE(c.c_long, c.c_void_p, c.POINTER(Guid), c.POINTER(c.c_void_p))
    REF_FUNC = c.WINFUNCTYPE(w.ULONG, c.c_void_p)
    DONE_FUNC = c.WINFUNCTYPE(c.c_long, c.c_void_p, c.c_void_p)

    class HandlerVtbl(c.Structure):
        _fields_ = [
            ("QueryInterface", QI_FUNC),
            ("AddRef", REF_FUNC),
            ("Release", REF_FUNC),
            ("ActivateCompleted", DONE_FUNC),
        ]

    class HandlerObj(c.Structure):
        _fields_ = [("lpVtbl", c.POINTER(HandlerVtbl))]


def _guid_eq(a, b) -> bool:
    return bytes(a) == bytes(b)


class ProcessLoopbackStream:
    """48 kHz stereo float32 WASAPI Process Loopback capture for one target process tree."""

    def __init__(self, target_pid: int, timeout_s: float = 2.0):
        import numpy as np

        self.np = np
        self.pid = int(target_pid)
        self.client = None
        self.cap = None
        self.op = None
        self.event = None
        self.started = False
        self.had_signal = False
        self._kernel32 = c.WinDLL("kernel32")
        self._ole32 = c.WinDLL("ole32")
        self._mmdevapi = c.WinDLL("Mmdevapi")

        self._kernel32.CreateEventW.argtypes = [c.c_void_p, w.BOOL, w.BOOL, w.LPCWSTR]
        self._kernel32.CreateEventW.restype = w.HANDLE
        self._kernel32.CloseHandle.argtypes = [w.HANDLE]
        self._kernel32.CloseHandle.restype = w.BOOL

        _prune_orphans()
        done = threading.Event()
        box = {"hr": -1, "client": c.c_void_p(), "abandoned": False, "completed_at": None}

        def qi(this, riid, ppv):
            if not ppv:
                return E_POINTER
            g = riid.contents
            if _guid_eq(g, IID_IUNKNOWN) or _guid_eq(g, IID_IAGILE) or _guid_eq(g, IID_HANDLER):
                ppv[0] = this
                return S_OK
            ppv[0] = None
            return E_NOINTERFACE

        def addref(_this):
            return 1

        def release(_this):
            return 1

        def completed(_this, op):
            try:
                hr_act = c.c_long(-1)
                unk = c.c_void_p()
                get_res = method(op, 3, c.c_long, c.POINTER(c.c_long), c.POINTER(c.c_void_p))
                get_res(op, c.byref(hr_act), c.byref(unk))
                if box["abandoned"]:
                    # The constructor already timed out and raised: nobody owns this client.
                    if unk.value:
                        method(unk.value, 2, w.ULONG)(unk.value)
                else:
                    box["hr"] = hr_act.value
                    box["client"] = unk
            finally:
                box["completed_at"] = time.monotonic()
                done.set()
            return S_OK

        # Keep COM callback tables pinned on self until close()
        self._qi_cb = QI_FUNC(qi)
        self._add_cb = REF_FUNC(addref)
        self._rel_cb = REF_FUNC(release)
        self._done_cb = DONE_FUNC(completed)
        self._vtbl = HandlerVtbl(self._qi_cb, self._add_cb, self._rel_cb, self._done_cb)
        self._handler = HandlerObj(c.pointer(self._vtbl))
        self._params = AudioClientActivationParams(
            ActivationType=AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK,
            ProcessLoopbackParams=ProcessLoopbackParams(
                TargetProcessId=self.pid,
                ProcessLoopbackMode=PROCESS_LOOPBACK_MODE_INCLUDE_TREE,
            ),
        )
        self._prop = PropVariantBlob()
        self._prop.vt = VT_BLOB
        self._prop.blob.cbSize = c.sizeof(self._params)
        self._prop.blob.pBlobData = c.cast(c.pointer(self._params), c.c_void_p)

        activate = self._mmdevapi.ActivateAudioInterfaceAsync
        activate.argtypes = [
            w.LPCWSTR,
            c.POINTER(Guid),
            c.POINTER(PropVariantBlob),
            c.c_void_p,
            c.POINTER(c.c_void_p),
        ]
        activate.restype = c.c_long

        op_out = c.c_void_p()
        hr = activate(
            VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK,
            c.byref(IID_AUDIO_CLIENT),
            c.byref(self._prop),
            c.byref(self._handler),
            c.byref(op_out),
        )
        self.op = op_out.value
        completed_in_time = hr >= 0 and done.wait(timeout=timeout_s)
        if hr >= 0 and not completed_in_time:
            # A late completed() may still arrive on an MTA thread: let it release the client
            # itself, and keep the operation, handler and thunks alive so it never touches freed memory.
            box["abandoned"] = True
            with _ORPHANS_LOCK:
                _ORPHANS.append(dict(op=self.op, box=box, done=done, pinned=(
                    self._handler, self._vtbl, self._qi_cb, self._add_cb, self._rel_cb,
                    self._done_cb, self._params, self._prop)))
            self.op = None  # owned by _ORPHANS now; close() must not Release it
        if not completed_in_time or box["hr"] < 0 or not box["client"].value:
            self.close()
            raise OSError(
                f"ActivateAudioInterfaceAsync(pid={self.pid}) failed "
                f"(hr=0x{hr & 0xFFFFFFFF:08X}, inner=0x{box['hr'] & 0xFFFFFFFF:08X})"
            )

        self.client = box["client"].value
        wfx = WaveFormatEx(WAVE_FORMAT_IEEE_FLOAT, 2, SR, SR * 8, 8, 32, 0)
        flags = (
            AUDCLNT_STREAMFLAGS_LOOPBACK
            | AUDCLNT_STREAMFLAGS_EVENTCALLBACK
            | AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM
            | AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY
        )
        init_fn = method(
            self.client,
            3,
            c.c_long,
            c.c_int,
            w.DWORD,
            c.c_longlong,
            c.c_longlong,
            c.POINTER(WaveFormatEx),
            c.c_void_p,
        )
        hr_init = init_fn(self.client, AUDCLNT_SHAREMODE_SHARED, flags, 200_000, 0, c.byref(wfx), None)
        if hr_init < 0:
            self.close()
            raise OSError(f"IAudioClient.Initialize(pid={self.pid}) failed (0x{hr_init & 0xFFFFFFFF:08X})")

        ev = self._kernel32.CreateEventW(None, False, False, None)
        if not ev:
            self.close()
            raise OSError("CreateEventW failed")
        self.event = ev
        if method(self.client, 13, c.c_long, w.HANDLE)(self.client, self.event) < 0:
            self.close()
            raise OSError("IAudioClient.SetEventHandle failed")

        cap_out = c.c_void_p()
        if method(self.client, 14, c.c_long, c.POINTER(Guid), c.POINTER(c.c_void_p))(
            self.client, c.byref(IID_CAPTURE_CLIENT), c.byref(cap_out)
        ) < 0 or not cap_out.value:
            self.close()
            raise OSError("IAudioClient.GetService(IAudioCaptureClient) failed")
        self.cap = cap_out.value
        self._next_pkt = method(self.cap, 5, c.c_long, c.POINTER(w.UINT))
        self._get_buf = method(
            self.cap,
            3,
            c.c_long,
            c.POINTER(c.c_void_p),
            c.POINTER(w.UINT),
            c.POINTER(w.DWORD),
            c.POINTER(c.c_ulonglong),
            c.POINTER(c.c_ulonglong),
        )
        self._rel_buf = method(self.cap, 4, c.c_long, w.UINT)

    def start(self) -> None:
        if self.client and not self.started:
            hr = method(self.client, 10, c.c_long)(self.client)
            if hr < 0:
                raise OSError(f"IAudioClient.Start(pid={self.pid}) failed (0x{hr & 0xFFFFFFFF:08X})")
            self.started = True

    def drain(self) -> list:
        """Drain all pending packets as (frames, 2) float32 numpy arrays."""
        if not self.cap or not self.started:
            return []
        np = self.np
        chunks = []
        pkt = w.UINT(0)
        if self._next_pkt(self.cap, c.byref(pkt)) < 0:
            return chunks
        while pkt.value > 0:
            ptr = c.c_void_p()
            frames = w.UINT(0)
            bflags = w.DWORD(0)
            pos = c.c_ulonglong(0)
            qpc = c.c_ulonglong(0)
            if self._get_buf(self.cap, c.byref(ptr), c.byref(frames), c.byref(bflags), c.byref(pos), c.byref(qpc)) < 0:
                break
            n = int(frames.value)
            if n > 0:
                if (bflags.value & AUDCLNT_BUFFERFLAGS_SILENT) or not ptr.value:
                    arr = np.zeros((n, 2), dtype=np.float32)
                else:
                    raw = c.cast(ptr.value, c.POINTER(c.c_float * (n * 2))).contents
                    arr = np.frombuffer(raw, dtype=np.float32).reshape(n, 2).copy()
                    if float(np.max(np.abs(arr))) > 1e-5:
                        self.had_signal = True
                chunks.append(arr)
            self._rel_buf(self.cap, n)
            pkt.value = 0
            if self._next_pkt(self.cap, c.byref(pkt)) < 0:
                break
        return chunks

    def close(self) -> None:
        if self.client and self.started:
            try:
                method(self.client, 11, c.c_long)(self.client)
            except Exception:
                pass
            self.started = False
        for attr in ("cap", "client", "op"):
            ptr = getattr(self, attr, None)
            setattr(self, attr, None)
            if ptr:
                try:
                    method(ptr, 2, w.ULONG)(ptr)
                except Exception:
                    pass
        if self.event:
            try:
                self._kernel32.CloseHandle(self.event)
            except Exception:
                pass
            self.event = None


def root_pids_for_sessions(pids: set[int]) -> dict[int, set[int]]:
    """Group session PIDs into ancestor roots so `INCLUDE_TREE` never captures a child twice."""
    if len(pids) <= 1:
        return {p: {p} for p in pids}
    parent_map: dict[int, int] = {}
    try:
        import psutil

        for proc in psutil.process_iter(["pid", "ppid"]):
            info = proc.info
            if info.get("pid") and info.get("ppid"):
                parent_map[int(info["pid"])] = int(info["ppid"])
    except Exception:
        return {p: {p} for p in pids}

    roots: dict[int, set[int]] = {}
    for pid in sorted(pids):
        ancestor = pid
        cur = parent_map.get(pid)
        visited = {pid}
        while cur and cur not in visited:
            visited.add(cur)
            if cur in pids:
                ancestor = cur
            cur = parent_map.get(cur)
        roots.setdefault(ancestor, set()).add(pid)
    return roots


def _session_meter_peak(session) -> float:
    """Read pre-fader / session peak meter if available, else 0.0."""
    try:
        from pycaw.pycaw import IAudioMeterInformation

        meter = session._ctl.QueryInterface(IAudioMeterInformation)
        return float(meter.GetPeakValue())
    except Exception:
        return 0.0


def probe_loopback_signal(
    streams,
    meter_active: dict,
    *,
    timeout_s: float = PROBE_TIMEOUT_S,
    step_s: float = PROBE_STEP_S,
    sleep=time.sleep,
    clock=time.monotonic,
) -> None:
    """Drain loopback streams until every meter-active one has delivered signal or `timeout_s` passes.

    Streams whose session meter is idle are drained once but never waited on. Drained probe audio is
    pre-duck Plain Duck audio and is discarded; `had_signal` on each stream records the verdict.
    """
    streams = list(streams)
    deadline = clock() + max(0.0, timeout_s)
    while True:
        for _pid, pls in streams:
            pls.drain()
        waiting = [pls for pid, pls in streams if meter_active.get(pid) and not pls.had_signal]
        remaining = deadline - clock()
        if not waiting or remaining <= 0:
            return
        sleep(min(step_s, remaining))


class _TreeState:
    """Per-root-PID ring buffer, 20 ms jitter pre-buffer, 1-sample drift control, and blast guard."""

    PREBUF = BLOCK * 2
    MAX_LATENCY = BLOCK * 5

    def __init__(self, root_pid: int, stream: ProcessLoopbackStream, sessions: list, np):
        self.root_pid = root_pid
        self.stream = stream
        # list of (session, key, app_name, normal_float)
        self.sessions = sessions
        self.np = np
        self.ring = np.zeros((SR, 2), dtype=np.float32)
        self.w = 0
        self.r = 0
        self.primed = False
        self.settle_until = 0.0

    @property
    def max_normal(self) -> float:
        return max((norm for _, _, _, norm in self.sessions), default=1.0)

    def reset_buffer(self, settle_until: float) -> None:
        self.r = self.w
        self.primed = False
        self.settle_until = settle_until

    def push(self, arr, now: float) -> None:
        if now < self.settle_until:
            return
        peak = float(self.np.max(self.np.abs(arr))) if len(arr) else 0.0
        limit = self.max_normal * NEAR_MUTE * PEAK_GUARD_MULT + PEAK_GUARD_FLOOR
        if peak > limit:
            # Blast guard: flush ring and wait out settle window before boosting again
            self.reset_buffer(now + SETTLE_S)
            return
        n = len(self.ring)
        frames = len(arr)
        if frames >= n:
            arr = arr[-n:]
            frames = n
        if (self.w - self.r) + frames > n:
            self.r = self.w + frames - n
        idx = (self.w + self.np.arange(frames)) % n
        self.ring[idx] = arr
        self.w += frames
        if not self.primed and (self.w - self.r) >= self.PREBUF:
            self.primed = True

    def pop_boosted(self, frames: int):
        avail = self.w - self.r
        if not self.primed:
            return None
        if avail < frames:
            self.primed = False
            return None
        take = frames
        if avail > self.MAX_LATENCY:
            take = frames + 1
        elif avail < self.PREBUF - BLOCK // 2 and avail >= frames + 1:
            take = max(1, frames - 1)
        idx = (self.np.arange(take) + self.r) % len(self.ring)
        out = self.ring[idx].astype(self.np.float64) * BOOST
        self.r += take
        if take != frames:
            pos = self.np.linspace(0, take - 1, frames)
            src = self.np.arange(take)
            out = self.np.stack([self.np.interp(pos, src, out[:, k]) for k in (0, 1)], axis=1)
        return out


class _WorkerState:
    """Stop/cancel state owned by ONE worker, so a late old worker never reads a new one's flags.

    `released` is set (under `WinTapMuffler._lock`) once `stop_before_restore()` has handed the
    sessions back to `Ducker.release()`: from then on the worker must never lower a volume."""

    def __init__(self, done: bool = False):
        self.stop = threading.Event()
        self.fade_out = threading.Event()
        self.abandon = threading.Event()
        self.done = threading.Event()
        if done:
            self.done.set()
        self.released = False


class WinTapMuffler:
    """On-demand driverless background muffle owned by `speaker.py` on Windows."""

    def __init__(self, root: str | Path, log_fn=lambda _m: None):
        self.root = Path(root)
        self.log = log_fn
        self._lock = threading.Lock()
        self._state = _WorkerState(done=True)
        self._thread: threading.Thread | None = None
        self._watchdog: subprocess.Popen | None = None
        self._uncapturable_apps: set[str] = set()

    def ensure_watchdog(self) -> None:
        """Keep a zero-CPU child process watching our PID so hard kills restore volumes in <50 ms."""
        if sys.platform != "win32":
            return
        if self._watchdog is not None and self._watchdog.poll() is None:
            return
        try:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            self._watchdog = subprocess.Popen(
                [sys.executable, "-B", str(Path(__file__).resolve()), "--watchdog", str(os.getpid()), str(self.root)],
                cwd=str(self.root),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
            )
        except Exception as exc:
            self.log(f"win_tap: watchdog spawn failed {exc!r}")

    def close_watchdog(self) -> None:
        proc = self._watchdog
        self._watchdog = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass

    # The current worker's events (kept as attributes for callers and tests that read them)
    @property
    def _stop_ev(self) -> threading.Event:
        return self._state.stop

    @property
    def _fade_out_ev(self) -> threading.Event:
        return self._state.fade_out

    @property
    def _abandon_ev(self) -> threading.Event:
        return self._state.abandon

    @property
    def _done_ev(self) -> threading.Event:
        return self._state.done

    @property
    def active(self) -> bool:
        t = self._thread
        return t is not None and t.is_alive()

    def _forget_finished_thread(self) -> None:
        """Drop the worker reference only once it can no longer touch a session volume."""
        t = self._thread
        if t is None or not t.is_alive() or self._state.done.is_set():
            self._thread = None

    def start(self, ducker, mix: sound_mix.Mix, config: dict, out_device: int | None = None) -> bool:
        """Start muffled loopback for sessions already held by `ducker` if `mix.muffle > 0`."""
        if not supported(config):
            return False
        if mix.muffle <= 0 or sound_mix.background_gain(mix) <= 0.0:
            return False
        if not getattr(ducker, "held", None):
            return False
        with self._lock:
            state = self._state
            if self.active and not state.done.is_set():
                if state.stop.is_set() or state.fade_out.is_set():
                    # An old worker is still winding down: a second one would race it on the
                    # same sessions, so this reply stays on plain duck.
                    self.log("win_tap: previous worker still stopping; staying on plain duck")
                    return False
                return True
            state = self._state = _WorkerState()
            self._thread = threading.Thread(
                target=self._run_worker,
                args=(state, ducker, mix, dict(config), out_device),
                name="Hearwire win-tap",
                daemon=True,
            )
            self._thread.start()
            return True

    def stop_before_restore(self, timeout_s: float = 0.35) -> None:
        """Smoothly fade out the muffled copy and close streams BEFORE `Ducker.release()` restores volumes."""
        t = self._thread
        state = self._state
        if t is None or not t.is_alive():
            self._thread = None
            return
        with self._lock:
            state.fade_out.set()
        finished = state.done.wait(timeout=timeout_s)
        with self._lock:
            # From here on the worker must never touch a volume: release() owns the sessions.
            state.stop.set()
            state.released = True
        if not finished and not state.done.wait(timeout=0.25):
            self.log("win_tap: worker still stopping after release; it will not touch volumes")
        self._forget_finished_thread()

    def abandon(self, ducker, timeout_s: float = 1.0) -> None:
        """Stop the worker NOW while the duck stays held (e.g. before PortAudio re-initialises).

        The worker brings its near-muted sessions back up to plain duck (`normal * factor`)
        before closing its streams; if it does not finish in time, do that here instead so
        speech never continues over a silenced background."""
        t = self._thread
        state = self._state
        if t is None or not t.is_alive():
            self._thread = None
            return
        with self._lock:
            state.abandon.set()
            state.stop.set()
        if not state.done.wait(timeout=timeout_s):
            self.log("win_tap: worker did not stop in time; restoring plain duck from the caller")
        self._forget_finished_thread()
        self._restore_plain_from_ducker(ducker)

    def _restore_plain_from_ducker(self, ducker) -> None:
        held = getattr(ducker, "held", None) or {}
        if not held:
            return
        factor = max(0.0, min(1.0, float(ducker.factor)))
        try:
            sessions = ducker._sessions()
        except Exception as exc:
            self.log(f"win_tap: abandon enumeration failed {exc!r}")
            return
        for s in sessions:
            try:
                entry = held.get(ducker._app(s))
                key = ducker._session_key(s)
                if not entry or key not in entry["sessions"]:
                    continue
                normal = float(entry["sessions"][key])
                volume = s.SimpleAudioVolume
                if float(volume.GetMasterVolume()) <= normal * NEAR_MUTE + 0.01 < normal * factor:
                    volume.SetMasterVolume(max(0.0, normal * factor), None)
            except Exception as exc:
                self.log(f"win_tap: abandon restore failed {exc!r}")

    def _collect_target_sessions(self, ducker):
        """Return (endpoint_id, [(session, key, app, pid, normal), ...]) for actively playing (`State == 1`) held sessions."""
        me = os.getpid()
        watchdog_pid = self._watchdog.pid if (self._watchdog and self._watchdog.poll() is None) else -1
        items = []
        endpoint_id = None
        for s in ducker._sessions():
            try:
                if int(s.State) != 1:  # AudioSessionStateActive == 1; skip idle Volume Mixer entries
                    continue
            except Exception:
                pass
            pid = ducker._pid(s)
            if pid in (0, me, watchdog_pid):
                continue
            app = ducker._app(s)
            if not app or app in self._uncapturable_apps:
                continue
            entry = ducker.held.get(app)
            if not entry:
                continue
            key = ducker._session_key(s)
            if key not in entry["sessions"]:
                continue
            normal = float(entry["sessions"][key])
            if normal <= 0.001:
                continue
            ep = key.partition("|")[0]
            if endpoint_id is None:
                endpoint_id = ep
            elif ep != endpoint_id:
                continue
            items.append((s, key, app, pid, normal))
        return endpoint_id, items

    def _stopping(self, state: _WorkerState) -> bool:
        return state.stop.is_set() or state.fade_out.is_set() or state.released

    def _run_worker(self, state: _WorkerState, ducker, initial_mix: sound_mix.Mix, config: dict,
                    out_device: int | None) -> None:
        import comtypes
        import numpy as np
        import sounddevice as sd
        from bgfx import BackgroundFilter, DEFAULTS as BGFX_DEFAULTS
        from desktop.windows import core_audio

        trees: list[_TreeState] = []
        opened: list[tuple[int, ProcessLoopbackStream, list]] = []
        out_stream = None
        restore_plain = False   # exiting while Bella still speaks: bring sessions back to plain duck
        muted_applied = False   # some session was stepped down to near-mute by this worker
        normals_dirty = False
        last_persist = time.monotonic()
        comtypes.CoInitialize()
        try:
            endpoint_id, targets = self._collect_target_sessions(ducker)
            if not targets:
                return
            self.ensure_watchdog()

            pid_groups = root_pids_for_sessions({pid for _, _, _, pid, _ in targets})
            # Open ProcessLoopbackStream per root PID while sessions are still at Plain Duck
            for root_pid, member_pids in pid_groups.items():
                if self._stopping(state):
                    return
                member_rows = [(s, key, app, norm) for s, key, app, pid, norm in targets if pid in member_pids]
                if not member_rows:
                    continue
                pls = None
                try:
                    pls = ProcessLoopbackStream(root_pid)
                    pls.start()
                    opened.append((root_pid, pls, member_rows))
                except Exception as exc:
                    if pls is not None:
                        pls.close()   # constructed but IAudioClient.Start failed: free client/event now
                    self.log(f"win_tap: capture unavailable for pid={root_pid} ({exc!r}); staying on plain duck")

            if not opened:
                return

            # Probe at Plain Duck (polling up to PROBE_TIMEOUT_S) to leave exclusive/DRM silent captures on Plain Duck
            meter_active = {}
            for root_pid, _, member_rows in opened:
                meter_active[root_pid] = any(_session_meter_peak(s) > 0.025 for s, _, _, _ in member_rows)
            probe_loopback_signal([(root_pid, pls) for root_pid, pls, _ in opened], meter_active)
            capturable: list[_TreeState] = []
            for root_pid, pls, member_rows in opened:
                if meter_active[root_pid] and not pls.had_signal:
                    # Active meter with zero loopback signal -> protected/exclusive stream; keep Plain Duck
                    for _, _, app, _ in member_rows:
                        self._uncapturable_apps.add(app)
                    self.log(f"win_tap: pid={root_pid} meter active but loopback silent; keeping plain duck")
                    pls.close()
                    continue
                capturable.append(_TreeState(root_pid, pls, member_rows, np))

            if not capturable:
                return
            trees = capturable

            # Open WASAPI shared output stream on Bella's physical output device
            dev_idx = out_device
            if dev_idx is None:
                dev_idx = audio_route.resolve_output(sd, config, None, self.log, root=self.root)
            wasapi_idx = next((i for i, h in enumerate(sd.query_hostapis()) if "WASAPI" in h["name"]), None)
            extra = {}
            if wasapi_idx is not None and sd.query_devices(dev_idx)["hostapi"] == wasapi_idx:
                extra["extra_settings"] = sd.WasapiSettings(auto_convert=True)
            out_stream = sd.OutputStream(
                device=dev_idx,
                samplerate=SR,
                channels=2,
                dtype="float32",
                blocksize=BLOCK,
                latency="low",
                **extra,
            )
            out_stream.start()

            # Step capturable sessions down to normal * NEAR_MUTE and arm settle window. Checked
            # and applied under the lock: once stop_before_restore() has handed the sessions to
            # release() (a short reply or Skip while we were still probing), never touch them.
            with self._lock:
                if self._stopping(state):
                    self.log("win_tap: stopped before near-mute; leaving session volumes alone")
                    return
                now = time.monotonic()
                for tree in trees:
                    for s, _key, app, normal in tree.sessions:
                        try:
                            muted_applied = True
                            s.SimpleAudioVolume.SetMasterVolume(max(0.0005, normal * NEAR_MUTE), None)
                        except Exception as exc:
                            self.log(f"win_tap: near-mute {app} failed {exc!r}")
                    tree.settle_until = now + SETTLE_S

            fx_cfg = dict(BGFX_DEFAULTS)
            fx_cfg.update(config)
            if "bgfx_diffuse" not in config:
                fx_cfg["bgfx_diffuse"] = 0.45
            watcher = sound_mix.Watcher(str(self.root), fx_cfg, every=0.25)
            cur_mix = initial_mix
            closed_hz, closed_gain = sound_mix.filter_targets(cur_mix, fx_cfg)
            fx = BackgroundFilter(fx_cfg, closed_hz, closed_gain, vol=1.0)
            fx.amt = 1.0  # start fully closed so first audible frame is already muffled

            fade_in_blocks = max(1, round(FADE_IN_S * SR / BLOCK))
            fade_out_blocks = max(1, round(FADE_OUT_S * SR / BLOCK))
            fade_in_step = 0
            fade_out_step = 0
            last_poll = now
            zeros_out = np.zeros((BLOCK, 2), dtype=np.float32)

            self.log(
                f"win_tap: muffling {len(trees)} app tree(s) at cutoff={closed_hz:.0f}Hz "
                f"level={cur_mix.background_level}% muffle={cur_mix.muffle}%"
            )

            while not state.stop.is_set():
                now = time.monotonic()

                # Drain all capture streams
                for tree in trees:
                    for arr in tree.stream.drain():
                        tree.push(arr, now)

                # Poll session slider changes & default endpoint changes
                if now - last_poll >= POLL_SESSIONS_S:
                    if self._stopping(state):
                        # release() is about to restore normal volumes: never adopt a new normal now
                        if state.stop.is_set():
                            break
                        last_poll = now
                    else:
                        last_poll = now
                        ep_now = core_audio.default_render(details=False)
                        if endpoint_id and ep_now and ep_now.id != endpoint_id and not endpoint_id.startswith("default"):
                            self.log("win_tap: default render endpoint changed mid-speech; stopping tap")
                            restore_plain = True
                            break
                        latest_mix = watcher.current()
                        if latest_mix != cur_mix:
                            cur_mix = latest_mix
                            fx.target(*sound_mix.filter_targets(cur_mix, fx_cfg))
                        for tree in trees:
                            updated = []
                            for s, key, app, normal in tree.sessions:
                                try:
                                    cur_v = float(s.SimpleAudioVolume.GetMasterVolume())
                                    target_v = max(0.0005, normal * NEAR_MUTE)
                                    if cur_v > target_v + 0.015:
                                        # User or app raised volume mid-speech: adopt new normal & re-settle
                                        # (under the lock: a stop between check and write must win)
                                        with self._lock:
                                            adopt = not self._stopping(state)
                                            if adopt:
                                                normal = cur_v
                                                if app in ducker.held and key in ducker.held[app]["sessions"]:
                                                    ducker.held[app]["sessions"][key] = normal
                                                    normals_dirty = True
                                                s.SimpleAudioVolume.SetMasterVolume(max(0.0005, normal * NEAR_MUTE), None)
                                        if adopt:
                                            tree.reset_buffer(now + SETTLE_S)
                                except Exception:
                                    pass
                                updated.append((s, key, app, normal))
                            tree.sessions = updated
                        if normals_dirty and now - last_persist >= LEDGER_PERSIST_S:
                            # The crash ledger must learn the new normal too, or a crash restores the old one
                            normals_dirty = not _persist_held(ducker, self.log)
                            last_persist = now

                # Mix 10 ms block across ready trees
                any_ready = any(now >= tree.settle_until for tree in trees)
                if not any_ready:
                    out_stream.write(zeros_out)
                    if state.fade_out.is_set():
                        break
                    continue

                mixed = None
                for tree in trees:
                    if now < tree.settle_until:
                        continue
                    blk = tree.pop_boosted(BLOCK)
                    if blk is not None:
                        mixed = blk if mixed is None else (mixed + blk)

                has_audio_frame = mixed is not None
                if mixed is None:
                    mixed = np.zeros((BLOCK, 2), dtype=np.float64)

                y = fx.process(mixed, True, 1.0)

                # Smooth raised-cosine fade-in / fade-out
                if state.fade_out.is_set():
                    t0 = fade_out_step / fade_out_blocks
                    t1 = min(1.0, (fade_out_step + 1) / fade_out_blocks)
                    ramp = 0.5 * (1.0 + np.cos(math.pi * np.linspace(t0, t1, BLOCK)))
                    y = y * ramp[:, None]
                    fade_out_step += 1
                elif fade_in_step < fade_in_blocks and (has_audio_frame or fade_in_step > 0):
                    t0 = fade_in_step / fade_in_blocks
                    t1 = min(1.0, (fade_in_step + 1) / fade_in_blocks)
                    ramp = 0.5 * (1.0 - np.cos(math.pi * np.linspace(t0, t1, BLOCK)))
                    y = y * ramp[:, None]
                    fade_in_step += 1

                np.clip(y, -0.98, 0.98, out=y)
                out_stream.write(y.astype(np.float32))

                if state.fade_out.is_set() and fade_out_step >= fade_out_blocks:
                    break
        except Exception as exc:
            if state.stop.is_set() and not state.abandon.is_set():
                # release() is restoring normal volumes right now; plain duck would fight it
                self.log(f"win_tap: worker exited on error {exc!r} while stopping")
            else:
                self.log(f"win_tap: worker exited on error {exc!r}; restoring plain duck")
                restore_plain = True
        finally:
            if muted_applied:
                with self._lock:
                    if state.released:
                        # release() already ran (we outlived stop_before_restore): put back any
                        # session still left near-muted, unless a newer duck holds it again.
                        self._restore_normal_after_release(ducker, trees)
                    elif restore_plain or state.abandon.is_set():
                        # Exiting early while Bella is still speaking: bring near-muted sessions up to Plain Duck
                        plain = max(0.0, min(1.0, float(ducker.factor)))
                        for tree in trees:
                            for s, _key, _app, normal in tree.sessions:
                                try:
                                    s.SimpleAudioVolume.SetMasterVolume(max(0.0, normal * plain), None)
                                except Exception:
                                    pass
            if normals_dirty:
                _persist_held(ducker, self.log)
            if out_stream is not None:
                try:
                    out_stream.stop()
                except Exception:
                    pass
                try:
                    out_stream.close()
                except Exception:
                    pass
            for _root_pid, pls, _rows in opened:
                try:
                    pls.close()
                except Exception:
                    pass
            _prune_orphans()
            try:
                comtypes.CoUninitialize()
            except Exception:
                pass
            state.done.set()

    def _restore_normal_after_release(self, ducker, trees) -> None:
        held = getattr(ducker, "held", None) or {}
        for tree in trees:
            for s, key, app, normal in tree.sessions:
                if key in (held.get(app) or {}).get("sessions", {}):
                    continue   # a newer reply ducked this session again: it owns the level now
                try:
                    volume = s.SimpleAudioVolume
                    if float(volume.GetMasterVolume()) <= normal * NEAR_MUTE + 0.01:
                        volume.SetMasterVolume(max(0.0, min(1.0, float(normal))), None)
                        self.log(f"win_tap: restored {app} after a late stop")
                except Exception as exc:
                    self.log(f"win_tap: late restore {app} failed {exc!r}")


LEDGER_PERSIST_S = 1.0


def _persist_held(ducker, log_fn) -> bool:
    """Write the ducker's in-memory normals (adopted mid-reply) to the crash ledger."""
    persist = getattr(ducker, "persist_held", None)
    if persist is None:
        return True
    try:
        return bool(persist())
    except Exception as exc:
        log_fn(f"win_tap: ledger update failed {exc!r}")
        return False


def _run_watchdog(parent_pid: int, root_dir: str) -> int:
    """Block at 0% CPU until `parent_pid` exits; if `duck_ledger.json` remains, restore volumes immediately."""
    if sys.platform != "win32":
        return 0
    kernel32 = c.WinDLL("kernel32")
    kernel32.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    kernel32.OpenProcess.restype = w.HANDLE
    kernel32.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
    kernel32.WaitForSingleObject.restype = w.DWORD
    kernel32.CloseHandle.argtypes = [w.HANDLE]
    kernel32.CloseHandle.restype = w.BOOL

    handle = kernel32.OpenProcess(SYNCHRONIZE, False, int(parent_pid))
    if not handle:
        # Cannot watch the speaker (access denied, bad PID): it may well still be running and
        # holding the duck, so repairing now would yank volumes up mid-reply. The next
        # speaker start repairs any leftover ledger instead.
        return 0
    try:
        kernel32.WaitForSingleObject(handle, 0xFFFFFFFF)
    finally:
        kernel32.CloseHandle(handle)

    ledger = Path(root_dir) / "duck_ledger.json"
    if ledger.is_file():
        try:
            os.chdir(root_dir)
            import speaker

            # Each ledger entry records the factor it was ducked at; this is only the fallback.
            ducker = speaker.Ducker(speaker.cfg()["duck_factor"], repair=False)
            if ducker.ok:
                ducker.repair(force=False)
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--watchdog":
        raise SystemExit(_run_watchdog(int(sys.argv[2]), sys.argv[3]))
