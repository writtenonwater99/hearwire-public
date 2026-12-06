"""win_tap worker vs. Ducker.release(): a stopped worker must never leave the background near-muted."""
import os
import sys
import threading
import types

import pytest

import sound_mix
import win_tap


class _Vol:
    def __init__(self, level):
        self.level = level
        self.writes = []

    def GetMasterVolume(self):
        return self.level

    def SetMasterVolume(self, level, _ctx):
        self.level = float(level)
        self.writes.append(self.level)


class _FakeDucker:
    factor = 0.35

    def __init__(self, session, normal=0.8):
        self.session = session
        self.normal = normal
        self.held = {}
        self.hold()

    def hold(self):
        self.held = {"music.exe": {"normal": self.normal, "sessions": {"ep|music": self.normal}}}
        self.session.SimpleAudioVolume.SetMasterVolume(self.normal * self.factor, None)

    def release(self):
        """What Ducker.release() does once stop_before_restore() returns."""
        self.session.SimpleAudioVolume.SetMasterVolume(self.normal, None)
        self.held = {}

    def _sessions(self):
        return [self.session]

    def _pid(self, _s):
        return 4242

    def _app(self, _s):
        return "music.exe"

    def _session_key(self, _s):
        return "ep|music"

    def persist_held(self):
        return True


class _FakeLoopback:
    instances = []

    def __init__(self, pid, fail_start=False):
        self.pid = pid
        self.fail_start = fail_start
        self.had_signal = True
        self.closed = False
        _FakeLoopback.instances.append(self)

    def start(self):
        if self.fail_start:
            raise OSError("IAudioClient.Start failed")

    def drain(self):
        return []

    def close(self):
        self.closed = True


class _FakeOut:
    on_write = None
    instances = []

    def __init__(self, **_kw):
        self.closed = False
        self.writes = 0
        _FakeOut.instances.append(self)

    def start(self):
        pass

    def write(self, _block):
        self.writes += 1
        hook = _FakeOut.on_write
        if hook is not None:
            _FakeOut.on_write = None
            hook()
        threading.Event().wait(0.002)

    def stop(self):
        pass

    def close(self):
        self.closed = True


@pytest.fixture
def rig(tmp_path, monkeypatch):
    _FakeLoopback.instances = []
    _FakeOut.instances = []
    _FakeOut.on_write = None
    monkeypatch.setitem(sys.modules, "comtypes",
                        types.SimpleNamespace(CoInitialize=lambda: None, CoUninitialize=lambda: None))
    monkeypatch.setitem(sys.modules, "sounddevice", types.SimpleNamespace(
        OutputStream=_FakeOut, query_hostapis=lambda: [{"name": "MME"}],
        query_devices=lambda _i: {"hostapi": 0}, WasapiSettings=lambda **_k: None))
    monkeypatch.setattr(win_tap, "supported", lambda _cfg=None: True)
    monkeypatch.setattr(win_tap, "ProcessLoopbackStream", _FakeLoopback)
    monkeypatch.setattr(win_tap, "root_pids_for_sessions", lambda pids: {p: {p} for p in pids})
    monkeypatch.setattr(win_tap, "_session_meter_peak", lambda _s: 0.0)
    monkeypatch.setattr(win_tap, "probe_loopback_signal", lambda *_a, **_k: None)
    from desktop.windows import core_audio
    monkeypatch.setattr(core_audio, "default_render", lambda details=False: None)
    vol = _Vol(0.8)
    session = types.SimpleNamespace(State=1, SimpleAudioVolume=vol)
    ducker = _FakeDucker(session)
    muffler = win_tap.WinTapMuffler(tmp_path)
    mix = sound_mix.Mix(voice_volume=100, background_level=35, muffle=80)
    return types.SimpleNamespace(muffler=muffler, ducker=ducker, vol=vol, mix=mix, monkeypatch=monkeypatch)


def _start(rig):
    assert rig.muffler.start(rig.ducker, rig.mix, {}, out_device=0) is True
    return rig.muffler._thread


def test_short_reply_stop_while_probing_never_near_mutes_after_release(rig):
    """Reply ends (or Skip) while the worker is still probing: release() restores, worker must not mute."""
    seen = {}

    def slow_probe(*_a, **_k):
        caller = threading.Thread(target=rig.muffler.stop_before_restore, kwargs={"timeout_s": 0.02})
        caller.start()
        caller.join()
        rig.ducker.release()                     # volumes back to normal
        seen["thread_kept"] = rig.muffler._thread is not None
        seen["restart"] = rig.muffler.start(rig.ducker, rig.mix, {}, out_device=0)

    rig.monkeypatch.setattr(win_tap, "probe_loopback_signal", slow_probe)
    worker = _start(rig)
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert rig.vol.level == pytest.approx(0.8)
    assert all(level > 0.8 * win_tap.NEAR_MUTE + 0.01 for level in rig.vol.writes)
    assert seen == {"thread_kept": True, "restart": False}   # old worker alive: no second worker
    assert rig.muffler._done_ev.is_set()
    assert all(s.closed for s in _FakeLoopback.instances)
    rig.muffler.stop_before_restore()
    assert rig.muffler._thread is None


def test_late_stop_after_near_mute_restores_normal_in_worker_finally(rig):
    """stop_before_restore() timed out while the worker was blocked; release() missed the session."""
    state = {}

    def blocked_write():
        assert rig.vol.level == pytest.approx(0.8 * win_tap.NEAR_MUTE)
        caller = threading.Thread(target=rig.muffler.stop_before_restore, kwargs={"timeout_s": 0.01})
        caller.start()
        caller.join()
        state["kept"] = rig.muffler._thread is not None
        rig.ducker.held = {}                     # release() ran but never saw this session

    _FakeOut.on_write = blocked_write
    worker = _start(rig)
    worker.join(timeout=5)
    assert not worker.is_alive() and state["kept"] is True
    assert rig.vol.level == pytest.approx(0.8)
    assert _FakeOut.instances[0].closed


def test_late_restore_leaves_a_session_a_newer_reply_ducked_again(rig):
    def blocked_write():
        threading.Thread(target=rig.muffler.stop_before_restore, kwargs={"timeout_s": 0.01}).run()
        rig.ducker.release()
        rig.ducker.hold()                        # next reply already ducked the background
        rig.vol.SetMasterVolume(0.8 * win_tap.NEAR_MUTE, None)   # whatever it set: not ours to touch

    _FakeOut.on_write = blocked_write
    worker = _start(rig)
    worker.join(timeout=5)
    assert rig.vol.level == pytest.approx(0.8 * win_tap.NEAR_MUTE)


def test_released_worker_never_falls_back_to_plain_duck_over_restored_volume(rig):
    """An error while stopping for release must not re-duck sessions release() just restored."""
    def failing_write():
        threading.Thread(target=rig.muffler.stop_before_restore, kwargs={"timeout_s": 0.01}).run()
        rig.ducker.release()
        raise OSError("device lost")

    _FakeOut.on_write = failing_write
    worker = _start(rig)
    worker.join(timeout=5)
    assert rig.vol.level == pytest.approx(0.8)


def test_abandon_mid_reply_still_restores_plain_duck_from_worker(rig):
    def abandon_now():
        threading.Thread(target=rig.muffler.abandon, args=(rig.ducker,), kwargs={"timeout_s": 0.01}).run()

    _FakeOut.on_write = abandon_now
    worker = _start(rig)
    worker.join(timeout=5)
    assert rig.vol.level == pytest.approx(0.8 * rig.ducker.factor)


def test_capture_stream_is_closed_when_iaudioclient_start_fails(rig):
    rig.monkeypatch.setattr(win_tap, "ProcessLoopbackStream", lambda pid: _FakeLoopback(pid, fail_start=True))
    worker = _start(rig)
    worker.join(timeout=5)
    assert len(_FakeLoopback.instances) == 1 and _FakeLoopback.instances[0].closed
    assert rig.vol.level == pytest.approx(0.8 * rig.ducker.factor)   # plain duck, never near-muted


def test_streams_opened_before_a_probe_error_are_closed(rig):
    def probe_boom(*_a, **_k):
        raise RuntimeError("probe failed")

    rig.monkeypatch.setattr(win_tap, "probe_loopback_signal", probe_boom)
    worker = _start(rig)
    worker.join(timeout=5)
    assert _FakeLoopback.instances and all(s.closed for s in _FakeLoopback.instances)


def test_start_refuses_while_old_worker_is_still_stopping(tmp_path, monkeypatch):
    monkeypatch.setattr(win_tap, "supported", lambda _cfg=None: True)
    muffler = win_tap.WinTapMuffler(tmp_path)
    ducker = types.SimpleNamespace(held={"music.exe": {}})
    mix = sound_mix.Mix()
    muffler._thread = types.SimpleNamespace(is_alive=lambda: True)
    muffler._state = win_tap._WorkerState()
    assert muffler.start(ducker, mix, {}) is True            # same reply, worker running: fine
    muffler._state.fade_out.set()
    assert muffler.start(ducker, mix, {}) is False           # winding down: stay on plain duck
    assert muffler._thread is not None


def test_stop_before_restore_marks_released_and_keeps_live_thread(tmp_path):
    muffler = win_tap.WinTapMuffler(tmp_path)
    muffler._state = state = win_tap._WorkerState()
    muffler._thread = types.SimpleNamespace(is_alive=lambda: True)
    muffler.stop_before_restore(timeout_s=0.0)
    assert state.stop.is_set() and state.fade_out.is_set() and state.released
    assert muffler._thread is not None                       # still alive: never forgotten early
    state.done.set()
    muffler.stop_before_restore(timeout_s=0.0)
    assert muffler._thread is None


def test_prune_orphans_frees_only_completed_entries_after_grace(monkeypatch):
    released = []
    monkeypatch.setattr(win_tap, "method", lambda ptr, _idx, *_t: (lambda p: released.append(p)), raising=False)
    monkeypatch.setattr(win_tap, "_ORPHANS", [])
    pending = dict(op=101, box={"completed_at": None, "client": types.SimpleNamespace(value=None)},
                   done=threading.Event(), pinned=())
    recent = dict(op=102, box={"completed_at": 99.5, "client": types.SimpleNamespace(value=None)},
                  done=threading.Event(), pinned=())
    old = dict(op=103, box={"completed_at": 90.0, "client": types.SimpleNamespace(value=555)},
               done=threading.Event(), pinned=())
    win_tap._ORPHANS.extend([pending, recent, old])
    assert win_tap._prune_orphans(now=100.0) == 1
    assert win_tap._ORPHANS == [pending, recent]
    assert released == [555, 103]                            # stray client, then the operation
    assert win_tap._prune_orphans(now=101.0) == 1 and win_tap._ORPHANS == [pending]


def _watchdog_rig(monkeypatch, tmp_path, handle):
    calls = []
    kernel32 = types.SimpleNamespace(   # _Fn: callables that accept argtypes/restype attributes
        OpenProcess=_Fn(lambda *_a: handle),
        WaitForSingleObject=_Fn(lambda *_a: calls.append("wait") or 0),
        CloseHandle=_Fn(lambda *_a: calls.append("close") or 1),
    )
    monkeypatch.setattr(win_tap.sys, "platform", "win32")
    monkeypatch.setattr(win_tap.c, "WinDLL", lambda _n: kernel32, raising=False)

    class Ducker:
        ok = True

        def __init__(self, *_a, **_k):
            calls.append("ducker")

        def repair(self, force=False):
            calls.append("repair")

    monkeypatch.setitem(sys.modules, "speaker", types.SimpleNamespace(
        Ducker=Ducker, cfg=lambda: {"duck_factor": 0.35}))
    (tmp_path / "duck_ledger.json").write_text("{}")
    monkeypatch.chdir(tmp_path)
    return calls


class _Fn:
    def __init__(self, fn):
        self.fn = fn

    def __call__(self, *a):
        return self.fn(*a)


def test_watchdog_does_not_repair_when_parent_cannot_be_opened(monkeypatch, tmp_path):
    calls = _watchdog_rig(monkeypatch, tmp_path, handle=0)
    assert win_tap._run_watchdog(os.getpid(), str(tmp_path)) == 0
    assert calls == []                                       # speaker may still be holding the duck


def test_watchdog_repairs_ledger_after_parent_exits(monkeypatch, tmp_path):
    calls = _watchdog_rig(monkeypatch, tmp_path, handle=1234)
    assert win_tap._run_watchdog(os.getpid(), str(tmp_path)) == 0
    assert calls == ["wait", "close", "ducker", "repair"]
