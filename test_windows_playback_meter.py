import mmap
import multiprocessing
import os
import threading
from itertools import groupby
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from desktop.windows import playback_meter as meter
from test_speaker_fakes import load_speaker, make_speaker


@pytest.fixture
def endpoints(monkeypatch):
    memory = mmap.mmap(-1, meter._SIZE)
    monkeypatch.setattr(meter, "_mapping", lambda root: memory)
    if os.name != "nt":
        # Simulate the OS-owned lease on hosts without Windows named mappings.
        monkeypatch.setattr(meter, "_open_owner", lambda token: mmap.mmap(-1, 1))
        monkeypatch.setattr(meter, "_owner_alive", lambda token: True)
    writer, reader = meter.PlaybackWriter("."), meter.PlaybackReader(".")
    yield writer, reader
    writer.close()
    reader.close()


def tone(frequency, count=960):
    return (.18 * np.sin(2 * np.pi * frequency * np.arange(count) / 24000)).astype(np.float32)


@pytest.mark.parametrize(("frequency", "band"), [(175, 0), (650, 1), (2100, 2), (6250, 3)])
def test_four_real_pcm_bands_and_display_fields(frequency, band, endpoints):
    writer, reader = endpoints
    writer.describe({"title": "Voice\nrelay", "source": "codex", "text": "private body"}, "heart")
    played = []
    class Output:
        def write(self, part):
            played.append(part.copy())
            return False
    stereo = np.column_stack((tone(frequency, 1920), -tone(frequency, 1920)))
    assert not writer.write(Output(), stereo)
    frame = reader.read()
    assert (frame.title, frame.agent, frame.voice) == ("Voice relay", "codex", "heart")
    assert max(frame.bands) == frame.bands[band] > .6
    assert sum(v > .1 for v in frame.bands) == 1
    assert b"private body" not in reader._memory[:]
    np.testing.assert_array_equal(np.concatenate(played), stereo)


def test_utterance_survives_silence_and_torn_reads_but_an_explicit_end_clears(endpoints, monkeypatch):
    writer, reader = endpoints
    stream = SimpleNamespace(write=lambda a: False)
    clock = [42.]
    monkeypatch.setattr(meter.time, "monotonic", lambda: clock[0])
    writer.describe({"title": "Voice relay", "source": "codex"}, "heart")
    writer.write(stream, np.zeros(960, dtype=np.float32))
    assert reader.read() is None
    writer.write(stream, tone(2100))
    frame = reader.read()
    assert frame.title == "Voice relay" and max(frame.bands) > .6
    meter._REV.pack_into(reader._memory, 0, 3)
    assert reader.read() == frame
    clock[0] += .3
    assert reader.read() is None  # A permanently torn snapshot fails closed.
    writer.write(stream, tone(2100))
    clock[0] += 30
    assert reader.read() == meter.PlaybackFrame((0.,) * 4, "Voice relay", "codex", "heart")
    writer.write(stream, tone(2100))
    assert max(reader.read().bands) > .6
    writer.clear()
    assert reader.read() is None
    assert not any(reader._memory[meter._REV.size:])


def test_job_end_accounts_for_the_tail_still_in_the_output_buffer(endpoints, monkeypatch):
    writer, reader = endpoints
    clock = [42.]
    monkeypatch.setattr(meter.time, "monotonic", lambda: clock[0])
    stream = SimpleNamespace(write=lambda a: False, latency=.2)
    writer.describe({"title": "Last word"}, "heart")
    writer.write(stream, tone(2100))
    clock[0] += .05
    writer.write(stream, np.zeros(960, dtype=np.float32))
    writer.finish(stream)
    assert reader.read().title == "Last word"
    clock[0] += .151
    assert reader.read() is None


def test_lost_device_or_closed_meter_cannot_interrupt_job_completion(endpoints):
    writer, reader = endpoints
    class RemovedDevice:
        @property
        def latency(self):
            raise OSError("removed")
    writer.describe({"title": "Last word"}, "heart")
    writer.write(SimpleNamespace(write=lambda a: False), tone(2100))
    writer.finish(RemovedDevice())
    assert reader.read() is None
    writer._memory.close()
    writer.finish(RemovedDevice())
    assert writer._memory is None and writer._lease is None


def test_normal_route_keeps_the_actual_synth_voice_attached_to_pcm(tmp_path, monkeypatch, endpoints):
    writer, reader = endpoints
    module = load_speaker(tmp_path, monkeypatch)
    sp = make_speaker(module, config={"switch_cue": False, "switch_name": False})
    sp._playback_meter = writer
    def synth(piece):
        for voice, freq in (("heart", 175), ("bella", 6250)):
            sp._render_voice = voice
            yield tone(freq)
    sp._synth_stream = synth
    frames = []
    real_publish = writer._publish
    def capture(levels):
        real_publish(levels)
        frames.append(reader.read())
    monkeypatch.setattr(writer, "_publish", capture)
    assert sp.speak({"text": "Fixture", "title": "Demo", "source": "codex", "kind": "speak"})
    voiced = [f for f in frames if max(f.bands) > .1]
    assert [(f.title, f.agent, f.voice) for f in voiced] == [("Demo", "codex", "heart"),
                                                             ("Demo", "codex", "bella")]
    assert reader.read() is None


def test_inline_notification_owns_its_output_and_returns_to_the_parent(tmp_path, monkeypatch, endpoints):
    writer, reader = endpoints
    module = load_speaker(tmp_path, monkeypatch)
    sp = make_speaker(module, config={"switch_cue": False, "switch_name": False})
    sp._playback_meter = writer
    module.enqueue("Notification", kind="notify", meta={"title": "Inline"})
    seen = []
    real_publish = writer._publish
    def capture(levels):
        real_publish(levels)
        frame = reader.read()
        seen.append((frame.title, frame.voice))
    monkeypatch.setattr(writer, "_publish", capture)
    def synth(piece):
        sp._render_voice = "heart" if piece == "Notification" else "bella"
        yield tone(2100)
    sp._synth_stream = synth
    assert sp.speak({"text": "First | Second", "title": "Main", "kind": "speak"})
    assert [key for key, _ in groupby(seen)] == [("Main", "bella"), ("Inline", "heart"), ("Main", "bella")]
    assert reader.read() is None


def test_skip_clears_during_a_synthesis_gap_before_the_producer_returns(tmp_path, monkeypatch, endpoints):
    writer, reader = endpoints
    module = load_speaker(tmp_path, monkeypatch)
    sp = make_speaker(module, config={"switch_cue": False, "switch_name": False})
    sp._playback_meter = writer
    started = threading.Event()
    release = threading.Event()
    reaping = threading.Event()
    def synth(piece):
        yield tone(2100)
        release.wait(5)
        yield tone(2100)
    sp._synth_stream = synth
    real_publish = writer._publish
    def publish(levels):
        real_publish(levels)
        started.set()
    monkeypatch.setattr(writer, "_publish", publish)
    real_reap = sp._reap
    def reap(producer, q):
        reaping.set()
        real_reap(producer, q)
    monkeypatch.setattr(sp, "_reap", reap)
    thread = threading.Thread(target=sp.speak, args=({"text": "Fixture", "title": "Interrupted"},))
    thread.start()
    try:
        assert started.wait(3) and reader.read().title == "Interrupted"
        Path(module.SKIP).touch()
        assert reaping.wait(2)
        assert thread.is_alive() and reader.read() is None
    finally:
        release.set()
        thread.join(5)
    assert not thread.is_alive()


def test_output_failure_clears_previous_frame_without_replaying(tmp_path, monkeypatch, endpoints):
    writer, reader = endpoints
    module = load_speaker(tmp_path, monkeypatch)
    sp = make_speaker(module)
    sp._open()
    sp._playback_meter = writer
    writer.describe({"title": "First"}, "")
    sp._write(tone(650))
    assert reader.read().title == "First"
    sp.sd.write_fails_at = sp.sd.n_writes
    with pytest.raises(module.AudioDown):
        sp._write(tone(650))
    assert reader.read() is None and len(sp.sd.writes) == 1


def test_optional_meter_failure_at_end_still_reaps_and_reports_the_reply(tmp_path, monkeypatch, endpoints):
    writer, _ = endpoints
    module = load_speaker(tmp_path, monkeypatch)
    sp = make_speaker(module)
    sp._playback_meter = writer
    def fail(_):
        raise RuntimeError("meter failed")
    monkeypatch.setattr(writer, "finish", fail)
    completed = []
    monkeypatch.setattr(sp, "_complete_reply", completed.append)
    assert sp.speak({"text": "Fixture"})
    assert len(completed) == 1 and writer._memory is None
    assert all(not thread.is_alive() for thread in sp.fake.threads)


def test_meter_failure_does_not_replay_or_drop_audio(endpoints, monkeypatch):
    writer, _ = endpoints
    def fail(_):
        raise RuntimeError("failed spectrum analysis")
    monkeypatch.setattr(writer, "_bands", fail)
    chunks = []
    class Output:
        def write(self, chunk):
            chunks.append(chunk.copy())
            return len(chunks) == 1
    audio = tone(650, 970)
    assert writer.write(Output(), audio)
    np.testing.assert_array_equal(np.concatenate(chunks), audio)


@pytest.mark.skipif(os.name != "nt", reason="Windows logon-session namespace")
def test_named_windows_map_reader_first_isolated_by_checkout(tmp_path):
    reader = meter.PlaybackReader(tmp_path)
    other = meter.PlaybackReader(tmp_path / "other")
    writer = meter.PlaybackWriter(tmp_path)
    try:
        writer.describe({"nick": "My thread", "agent": "claude"}, "bella")
        writer._publish([.1, .3, .5, .7])
        assert reader.read().title == "My thread"
        assert other.read() is None
        writer.close()
        assert reader.read() is None
    finally:
        writer.close()
        reader.close()
        other.close()


def _write_and_wait(root, ready):
    writer = meter.PlaybackWriter(root)
    writer.describe({"title": "Interrupted"}, "heart")
    writer.write(SimpleNamespace(write=lambda a: False), tone(2100))
    ready.set()
    threading.Event().wait(30)


@pytest.mark.skipif(os.name != "nt", reason="Windows releases a named mapping on process death")
def test_killed_speaker_cannot_leave_an_active_title_in_the_trays_mapping(tmp_path):
    reader = meter.PlaybackReader(tmp_path)
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    process = ctx.Process(target=_write_and_wait, args=(tmp_path, ready))
    process.start()
    try:
        assert ready.wait(15) and reader.read().title == "Interrupted"
        process.kill()
        process.join(10)
        assert not process.is_alive() and reader.read() is None
        fresh_reader = meter.PlaybackReader(tmp_path)
        try:
            assert fresh_reader.read() is None
        finally:
            fresh_reader.close()
    finally:
        if process.is_alive():
            process.kill()
            process.join(10)
        process.close()
        reader.close()
