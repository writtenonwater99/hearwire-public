import os
import queue
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

import listener
from test_speaker_fakes import load_speaker


def exercise_listener(tmp_path, monkeypatch, script, *, fail_refresh=False, max_frames=100,
                      shared=True, capture_timing=False, silence_frames=3):
    for flag in ("INBOX", "PIDFILE", "STOPFLAG", "BARGE"):
        monkeypatch.setattr(listener, flag, str(tmp_path / flag.lower()))
    monkeypatch.setattr(listener, "log", lambda _: None)
    monkeypatch.setattr(listener.atexit, "register", lambda *_: None)
    monkeypatch.setattr(listener.signal, "signal", lambda *_: None)
    monkeypatch.setattr(listener.os, "_exit", lambda _: None)
    clock, busy = 0, True
    marker = Path(listener.BARGE + "-turn")
    batches = iter(script)
    monkeypatch.setattr(listener, "HERE", str(tmp_path))
    fake_clock = lambda: clock
    monkeypatch.setattr(listener, "time", SimpleNamespace(
        time=fake_clock, monotonic=fake_clock, perf_counter=fake_clock))
    monkeypatch.setattr(listener, "_speaker_busy", lambda: busy)
    monkeypatch.setattr(listener, "_muted", lambda: False)
    heard = []

    def frame(timeout):
        nonlocal clock, busy
        item = next(batches, None)
        if item is None:
            Path(listener.STOPFLAG).touch()
            raise queue.Empty
        step, level, busy, marker_before = item
        if marker_before is not None:
            assert marker.is_file() is marker_before
        clock += step
        if level is None:
            raise queue.Empty
        return np.full(listener.FRAME, level, dtype=np.float32)

    monkeypatch.setattr(listener, "queue", SimpleNamespace(
        Empty=queue.Empty, Queue=lambda: SimpleNamespace(get=frame)))
    mic = listener.Listener.__new__(listener.Listener)
    mic.c = dict(listener.DEFAULTS, vad_start_frames=2, barge_frames=2)
    mic.sd = SimpleNamespace(InputStream=lambda **kw: nullcontext())
    mic.vad = SimpleNamespace(prob=lambda samples: float(samples[0]), reset=lambda: None)
    mic.np = np
    mic.min_frames, mic.silence_frames, mic.max_frames = 2, silence_frames, max_frames
    mic.jobs = SimpleNamespace(put=heard.append)
    mic._worker = lambda: None
    if fail_refresh:
        refresh = mic._refresh_barge_turn

        def refresh_once():
            if marker.exists():
                raise OSError("marker could not be refreshed")
            refresh()

        mic._refresh_barge_turn = Mock(side_effect=refresh_once)
    if not shared:
        marker.write_text("owned by another listener")
    mic.run(shared_barge=shared, capture_timing=capture_timing)
    assert marker.is_file() is (not shared)
    if capture_timing:
        return heard, mic
    assert all(timing is None for _, timing in heard)
    return [audio for audio, _ in heard], mic


START = [(.03, .9, True, False), (.03, .9, True, False)]
QUIET = [(.03, 0, False, True)] * 3
QUEUED_PLAYBACK = [(.03, .55, True, False)] * 8


def test_short_barge_restores_echo_gate_before_the_next_reply(tmp_path, monkeypatch):
    heard, _ = exercise_listener(tmp_path, monkeypatch, START + QUIET + QUEUED_PLAYBACK)
    assert len(heard) == 1 and set(heard[0]) == {np.float32(.9), np.float32(0)}


def test_microphone_stall_expires_barge_and_queued_playback_is_gated(tmp_path, monkeypatch):
    timeouts = [(.5, None, False, True)] * 5 + [(.6, None, False, True)]
    heard, _ = exercise_listener(tmp_path, monkeypatch, START + timeouts + QUEUED_PLAYBACK)
    assert not heard


def test_failed_marker_refresh_does_not_extend_barge(tmp_path, monkeypatch):
    user = [(1.01, .9, False, True)] * 3
    heard, mic = exercise_listener(tmp_path, monkeypatch, START + user + QUEUED_PLAYBACK,
                                   fail_refresh=True)
    assert not heard and mic._refresh_barge_turn.call_count == 3


def test_successful_refresh_keeps_playback_deferred_past_the_initial_expiry(tmp_path, monkeypatch):
    user = [(1.01, .9, False, True)] * 4
    heard, _ = exercise_listener(tmp_path, monkeypatch, START + user + QUIET + QUEUED_PLAYBACK)
    assert len(heard) == 1 and set(heard[0]) == {np.float32(.9), np.float32(0)}


def test_length_cap_does_not_release_playback_while_user_is_still_speaking(tmp_path, monkeypatch):
    continuing = [(.03, .9, False, True)] * 6
    heard, _ = exercise_listener(tmp_path, monkeypatch, START + continuing + QUIET + QUEUED_PLAYBACK,
                                 max_frames=4)
    assert len(heard) == 2 and all(np.all(clip == np.float32(.9)) for clip in heard)


def test_one_shot_listener_leaves_shared_barge_marker_alone(tmp_path, monkeypatch):
    playback = [(.03, .95, True, True)] * 10
    heard, _ = exercise_listener(tmp_path, monkeypatch, playback, shared=False)
    assert not heard and not (tmp_path / "barge").exists()
    assert (tmp_path / "barge-turn").read_text() == "owned by another listener"


@pytest.mark.parametrize("command,opt_in,options", [
    ("run", "1", {"capture_timing": True}),
    ("run", None, {"capture_timing": False}),
    ("once", "1", {"shared_barge": False}),
])
def test_capture_timing_opt_in_is_read_only_by_continuous_command(monkeypatch, command, opt_in, options):
    if opt_in is None:
        monkeypatch.delenv("HEARWIRE_CAPTURE_TIMING", raising=False)
    else:
        monkeypatch.setenv("HEARWIRE_CAPTURE_TIMING", opt_in)
    mic = Mock()
    monkeypatch.setattr(listener, "Listener", lambda: mic)
    monkeypatch.setattr(listener, "start_heartbeat", lambda: None)
    monkeypatch.setattr(listener, "_single_instance", lambda: True)
    monkeypatch.setattr(listener, "_MUTEX", None)
    monkeypatch.setattr(listener.os, "umask", lambda _: None, raising=False)
    listener.main(["listener.py", command])
    mic.run.assert_called_once_with(**options)


@pytest.mark.parametrize("mid_sentence_pause", [False, True])
def test_capture_timing_uses_last_voiced_frame_before_commit(tmp_path, monkeypatch, mid_sentence_pause):
    frame_s = listener.FRAME / listener.SR
    quiet_frames = int(listener.DEFAULTS["vad_silence_ms"] / 1000 / frame_s)
    voiced = (frame_s, .9, False, None)
    quiet = (frame_s, 0, False, None)
    frames = [voiced] * 2
    if mid_sentence_pause:
        frames += [quiet] * (quiet_frames - 1) + [voiced]
    frames += [quiet] * quiet_frames
    jobs, mic = exercise_listener(tmp_path, monkeypatch, frames, capture_timing=True,
                                  silence_frames=quiet_frames)
    assert len(jobs) == 1
    assert len(jobs[0][0]) == len(frames) * listener.FRAME

    pending = iter([*jobs, None])
    mic.jobs = SimpleNamespace(get=lambda: next(pending))
    mic.language, mic.prompt, mic.heard_as, mic.stop_set = "en", "", {}, set()
    mic._emit = Mock()
    committed = listener.time.monotonic()
    clock = committed

    def transcribe(*args, **kwargs):
        nonlocal clock
        clock += .2
        return [SimpleNamespace(text="A private fixture transcript")], None

    monkeypatch.setattr(listener.time, "monotonic", lambda: clock)
    monkeypatch.setattr(listener.speech_input, "clip_language", lambda *_: "en")
    mic.stt = SimpleNamespace(transcribe=transcribe)
    listener.Listener._worker(mic)
    mic._emit.assert_called_once()
    path = tmp_path / listener.voice_timing.FILE
    [row] = listener.voice_timing.read(path)
    assert row["kind"] == "capture"
    assert listener.voice_timing.intervals(row) == [
        ("capture: last voiced frame to commit", .672, False),
        ("capture: commit to transcript ready", .2, False),
        ("capture: last voiced frame to transcript", .872, False),
    ]
    assert "private fixture transcript" not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize(("age", "active"), [(-5, False), (-1, True), (2.99, True), (3, False)])
def test_speaker_barge_marker_has_bounded_age(tmp_path, monkeypatch, age, active):
    mod = load_speaker(tmp_path, monkeypatch)
    path = Path(mod.BARGE + "-turn")
    path.touch()
    os.utime(path, (100, 100))
    monkeypatch.setattr(mod, "time", SimpleNamespace(time=lambda: 100 + age))
    assert mod._barge_turn_active() is active
