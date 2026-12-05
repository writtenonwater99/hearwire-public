"""Tests for built-in driverless Windows WASAPI Process Loopback muffle (`win_tap.py`)."""
import os
import sys
import types
import numpy as np
import pytest

import sound_mix
import win_tap


def test_supported_flags_and_build_gate(monkeypatch):
    if sys.platform == "win32":
        assert win_tap.supported({}) is True
        assert win_tap.supported({"bgfx": False}) is True
        assert win_tap.supported({"bgfx": True}) is False
        assert win_tap.supported({"win_tap": False}) is False
        assert sound_mix.filter_available(".", {"bgfx": False}) is True
        assert sound_mix.filter_available(".", {"bgfx": False, "win_tap": False}) is False

    monkeypatch.setattr(sys, "platform", "linux")
    assert win_tap.supported({}) is False
    assert sound_mix.win_tap_available({}) is False


def test_root_pids_deduplicates_parent_child_process_trees(monkeypatch):
    fake_procs = [
        types.SimpleNamespace(info={"pid": 100, "ppid": 4}),
        types.SimpleNamespace(info={"pid": 200, "ppid": 100}),   # browser intermediate
        types.SimpleNamespace(info={"pid": 300, "ppid": 200}),   # browser audio utility child
        types.SimpleNamespace(info={"pid": 500, "ppid": 4}),     # standalone music player
    ]
    import psutil

    monkeypatch.setattr(psutil, "process_iter", lambda _attrs: fake_procs)
    grouped = win_tap.root_pids_for_sessions({100, 300, 500})
    assert grouped == {100: {100, 300}, 500: {500}}


def test_tree_state_prebuffer_boost_linearity_and_blast_guard():
    dummy_sessions = [(None, "ep|s1", "spotify.exe", 0.80)]
    tree = win_tap._TreeState(500, None, dummy_sessions, np)
    tree.settle_until = 10.0

    block = np.full((win_tap.BLOCK, 2), 0.80 * win_tap.NEAR_MUTE * 0.5, dtype=np.float32)

    # Ignored while settling
    tree.push(block, now=9.95)
    assert tree.pop_boosted(win_tap.BLOCK) is None

    # Prebuffer needs 2 blocks (20 ms) before popping
    tree.push(block, now=10.01)
    assert tree.pop_boosted(win_tap.BLOCK) is None
    tree.push(block, now=10.02)
    out = tree.pop_boosted(win_tap.BLOCK)
    assert out is not None
    # Expected boosted signal: (0.80 * NEAR_MUTE * 0.5) * (1 / NEAR_MUTE) == 0.40
    assert np.allclose(out, 0.40, atol=1e-5)

    # Blast guard: un-attenuated spike flushes buffer and re-arms settle window
    spike = np.full((win_tap.BLOCK, 2), 0.25, dtype=np.float32)
    tree.push(spike, now=10.05)
    assert tree.settle_until == pytest.approx(10.05 + win_tap.SETTLE_S)
    assert tree.pop_boosted(win_tap.BLOCK) is None


def test_collect_target_sessions_skips_inactive_mixer_entries(tmp_path):
    muffler = win_tap.WinTapMuffler(tmp_path)
    s_idle = types.SimpleNamespace(State=0, ProcessId=400)
    s_active = types.SimpleNamespace(State=1, ProcessId=500)

    class FakeDucker:
        held = {
            "idle.exe": {"normal": 1.0, "sessions": {"ep|idle": 1.0}},
            "music.exe": {"normal": 0.9, "sessions": {"ep|music": 0.9}},
        }

        def _sessions(self):
            return [s_idle, s_active]

        def _pid(self, s):
            return s.ProcessId

        def _app(self, s):
            return "idle.exe" if s is s_idle else "music.exe"

        def _session_key(self, s):
            return "ep|idle" if s is s_idle else "ep|music"

    ep, items = muffler._collect_target_sessions(FakeDucker())
    assert ep == "ep"
    assert len(items) == 1
    assert items[0][2:] == ("music.exe", 500, 0.9)


def test_ducker_recognizes_near_mute_for_crash_recovery():
    import speaker

    ducker = speaker.Ducker(0.35, repair=False)
    assert ducker._at_ducked_level(0.35, 1.0) is True
    assert ducker._at_ducked_level(0.005, 1.0) is True
    assert ducker._at_ducked_level(0.80 * 0.005, 0.80) is True
    assert ducker._at_ducked_level(0.90, 1.0) is False


@pytest.mark.skipif(sys.platform != "win32", reason="Windows WASAPI Process Loopback only")
def test_live_wasapi_process_loopback_stream_activates_and_drains():
    if not win_tap.supported({}):
        pytest.skip("Process Loopback unsupported on this Windows build")
    import comtypes

    comtypes.CoInitialize()
    stream = win_tap.ProcessLoopbackStream(os.getpid())
    try:
        stream.start()
        chunks = stream.drain()
        assert isinstance(chunks, list)
    finally:
        stream.close()


class _FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, dt):
        assert dt > 0
        self.t += dt


class _FakeLoopback:
    """Loopback stream whose first non-silent packet arrives at `signal_at_s` (None = never)."""

    def __init__(self, clock, signal_at_s):
        self.clock = clock
        self.signal_at_s = signal_at_s
        self.had_signal = False
        self.drains = 0

    def drain(self):
        self.drains += 1
        if self.signal_at_s is not None and self.clock() >= self.signal_at_s:
            self.had_signal = True
        return []


def test_probe_waits_for_slow_realtek_first_packet_at_70ms():
    clock = _FakeClock()
    slow = _FakeLoopback(clock, 0.070)  # Realtek on Win11: first packets at 47-78 ms
    win_tap.probe_loopback_signal([(10, slow)], {10: True}, sleep=clock.sleep, clock=clock)
    assert slow.had_signal is True  # captured -> muffled, not misclassified as DRM/silent
    assert 0.070 <= clock.t < 0.070 + win_tap.PROBE_STEP_S + 1e-9  # proceeds promptly once audio arrives
    assert win_tap.PROBE_TIMEOUT_S >= 0.2


def test_probe_returns_immediately_for_fast_device_and_ignores_idle_meters():
    clock = _FakeClock()
    fast = _FakeLoopback(clock, 0.0)
    idle = _FakeLoopback(clock, None)  # meter idle: never waited on
    win_tap.probe_loopback_signal([(1, fast), (2, idle)], {1: True, 2: False}, sleep=clock.sleep, clock=clock)
    assert fast.had_signal is True
    assert idle.had_signal is False
    assert clock.t == 0.0


def test_probe_gives_up_after_200ms_on_genuinely_silent_capture():
    clock = _FakeClock()
    silent = _FakeLoopback(clock, None)  # exclusive/DRM: meter active, loopback stays silent
    late = _FakeLoopback(clock, 0.250)
    win_tap.probe_loopback_signal(
        [(1, silent), (2, late)], {1: True, 2: True}, sleep=clock.sleep, clock=clock
    )
    assert silent.had_signal is False
    assert late.had_signal is False  # beyond the window -> plain duck fallback
    assert abs(clock.t - win_tap.PROBE_TIMEOUT_S) < 1e-9
    assert silent.drains >= 2
