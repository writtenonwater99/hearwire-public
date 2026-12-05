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
