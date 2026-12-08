"""Tier 0 wave 3 latency work in the speaker: warm stream and cheaper Mac opens (T0-6), the
in-memory interrupt flag (T0-7), the PCM cache for fixed speech (T0-10) and the acknowledgement
earcon (T2-9). No audio hardware, no model."""
import os
import queue
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "core"))

import pcm_cache  # noqa: E402
from test_speaker_fakes import FakeEngine, FakeSD, FakeStream, load_speaker, make_speaker, spoken_pieces  # noqa: E402


@pytest.fixture
def mod(tmp_path, monkeypatch):
    module = load_speaker(tmp_path, monkeypatch)
    monkeypatch.setattr(module, "PCM_CACHE_DIR", str(tmp_path / "pcm-cache"))
    return module


class Stop(Exception):
    pass


# ------------------------------------------------------------------ pcm_cache.py

def test_cache_round_trip_survives_a_restart_and_is_read_only(tmp_path):
    key = pcm_cache.cache_key("piece", ["pocket", "bella"], "Claude needs permission.", 1.15, 24000)
    audio = np.linspace(-0.5, 0.5, 2400, dtype=np.float32)
    first = pcm_cache.PcmCache(tmp_path)
    assert first.get(key) is None
    assert first.put(key, audio)
    audio[:] = 0                                       # the caller's buffer is not aliased
    got = first.get(key)
    assert got[0] == pytest.approx(-0.5) and not got.flags.writeable
    again = pcm_cache.PcmCache(tmp_path)               # a new process: from disk
    got = again.get(key)
    assert got is not None and got.dtype == np.float32 and got[-1] == pytest.approx(0.5)
    assert not got.flags.writeable
    assert not [p for p in os.listdir(tmp_path) if p.endswith(".tmp")]


def test_cache_key_normalizes_whitespace_but_not_voice_speed_or_wording():
    k = pcm_cache.cache_key
    base = k("piece", ["kokoro", "af_bella"], "Claude needs  permission.", 1.15, 24000)
    assert base == k("piece", ["kokoro", "af_bella"], " Claude needs permission. ", 1.15, 24000)
    assert base != k("piece", ["kokoro", "af_sky"], "Claude needs permission.", 1.15, 24000)
    assert base != k("piece", ["kokoro", "af_bella"], "Claude needs permission.", 1.0, 24000)
    assert base != k("piece", ["kokoro", "af_bella"], "Claude needs permission!", 1.15, 24000)
    assert base != k("name", ["kokoro", "af_bella"], "Claude needs permission.", 1.15, 24000)


def test_cache_evicts_least_recently_used_files_over_the_size_cap(tmp_path):
    one = np.zeros(1000, dtype=np.float32) + 0.1      # ~4 KB on disk each
    store = pcm_cache.PcmCache(tmp_path, max_bytes=10_000, memory_bytes=0)
    store.put("a", one)
    time.sleep(0.01)
    store.put("b", one)
    time.sleep(0.01)
    assert store.get("a") is not None                  # a is now the most recent
    time.sleep(0.01)
    store.put("c", one)
    names = sorted(os.listdir(tmp_path))
    assert names == ["a.npy", "c.npy"]
    assert sum(os.path.getsize(tmp_path / n) for n in names) <= 10_000


def test_cache_drops_a_corrupt_entry(tmp_path):
    (tmp_path / "bad.npy").write_bytes(b"not numpy")
    (tmp_path / ".pcm-x.tmp").write_bytes(b"half")
    store = pcm_cache.PcmCache(tmp_path)
    assert store.get("bad") is None
    assert not (tmp_path / "bad.npy").exists() and not (tmp_path / ".pcm-x.tmp").exists()
    assert not store.put("empty", np.zeros(0, dtype=np.float32))
    assert not store.put("nan", np.array([np.nan], dtype=np.float32))


def test_cache_is_thread_safe(tmp_path):
    store = pcm_cache.PcmCache(tmp_path, max_bytes=200_000, memory_bytes=50_000)
    errors = []

    def worker(n):
        try:
            for i in range(40):
                key = f"k{(n * 7 + i) % 25}"
                if store.get(key) is None:
                    store.put(key, np.full(500, 0.01 * (i % 9 + 1), dtype=np.float32))
        except Exception as exc:             # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert sum(os.path.getsize(tmp_path / n) for n in os.listdir(tmp_path)) <= 200_000


def test_ack_earcon_is_short_soft_click_free_and_built_once():
    wave = pcm_cache.ack_earcon(24000, 0.06)
    assert wave.dtype == np.float32 and not wave.flags.writeable
    assert len(wave) == int(24000 * 0.045)
    assert float(np.max(np.abs(wave))) == pytest.approx(0.06, rel=1e-3)
    assert wave[0] == pytest.approx(0.0, abs=1e-4) and wave[-1] == pytest.approx(0.0, abs=1e-6)
    assert pcm_cache.ack_earcon(24000, 0.06) is wave


# ------------------------------------------------------------------ T0-6: Mac open + warm stream

def test_mac_reinitialises_portaudio_only_when_the_default_device_changes(mod, monkeypatch):
    monkeypatch.setattr(mod, "MACOS", True)
    sp = make_speaker(mod)
    device = [41]
    sp._mac_default_out_id = lambda: device[0]
    sp._open()
    sp._close()
    sp._open()
    sp._close()
    assert sp.sd.reinits == 1 and sp.sd.opens == 2          # first open only
    device[0] = 77                                         # headphones became the default
    sp._open()
    sp._close()
    assert sp.sd.reinits == 2


def test_mac_open_error_rereads_the_device_list_next_time(mod, monkeypatch):
    monkeypatch.setattr(mod, "MACOS", True)
    sp = make_speaker(mod)
    sp._mac_default_out_id = lambda: 41
    sp._open()
    sp._close()
    sp.sd.open_fails = 1
    with pytest.raises(RuntimeError):
        sp._open()
    sp._open()
    assert sp.sd.reinits == 2


def test_mac_without_a_device_id_keeps_the_old_refresh_on_every_open(mod, monkeypatch):
    monkeypatch.setattr(mod, "MACOS", True)
    sp = make_speaker(mod)
    sp._mac_default_out_id = lambda: None
    for _ in range(3):
        sp._open()
        sp._close()
    assert sp.sd.reinits == 3


def test_warm_stream_is_reused_by_the_next_line_and_closed_when_idle(mod):
    sp = make_speaker(mod, config={"speaker_warm_stream": True, "switch_cue": False, "switch_name": False})
    sp.speak({"text": "one"})
    sp._park_stream(ttl=60)
    assert sp.stream is not None
    sp.speak({"text": "two"})
    assert sp.sd.opens == 1                                 # no second open
    assert spoken_pieces(sp) == [("one", 0), ("one", 1), ("two", 0), ("two", 1)]
    sp._park_stream(ttl=0)
    assert sp._warm_expired(time.time())
    sp._close()
    assert sp.stream is None and "_warm_until" not in sp.__dict__


def test_warm_stream_reopens_when_the_default_output_moved(mod):
    sp = make_speaker(mod, config={"speaker_warm_stream": True, "switch_cue": False, "switch_name": False})
    sp._out_id = "speakers"
    sp._default_out_id = lambda: "speakers"
    sp.speak({"text": "one"})
    sp._park_stream(ttl=60)
    sp._default_out_id = lambda: "headphones"
    sp.speak({"text": "two"})
    assert sp.sd.opens == 2


def test_warm_resume_does_not_count_the_idle_underflow(mod):
    sp = make_speaker(mod, config={"speaker_warm_stream": True, "switch_cue": False, "switch_name": False})
    sp.speak({"text": "one"})
    sp._park_stream(ttl=60)
    original = FakeStream.write
    FakeStream.write = lambda self, a: (original(self, a), True)[1]   # every write underflows
    try:
        sp._open()
        assert sp._write(np.zeros(8, dtype=np.float32)) is False      # the idle gap, not this line
        assert sp._write(np.zeros(8, dtype=np.float32)) is True
    finally:
        FakeStream.write = original


def _run_until(sp, mod, monkeypatch, done):
    monkeypatch.setattr(mod.atexit, "register", lambda *_: None)
    monkeypatch.setattr(mod.signal, "signal", lambda *_: None)
    events = []

    def wait(delay):
        events.append(delay)
        if done(events):
            raise Stop()
        time.sleep(min(delay, 0.01))

    with pytest.raises(Stop):
        sp._run(wait)


def test_run_unducks_on_time_but_keeps_the_stream_until_the_ttl(mod, monkeypatch):
    sp = make_speaker(mod, config={"speaker_warm_stream": True, "speaker_warm_ttl_s": 0.15,
                                   "duck_release_ms": 0, "max_job_age_s": 0,
                                   "switch_cue": False, "switch_name": False})
    mod.enqueue("one")
    seen = {}

    def done(_):
        if sp.duck.releases and "released" not in seen:
            seen["released"] = time.time()
            seen["open_at_release"] = sp.stream is not None
        if "released" in seen and sp.stream is None:
            seen["closed"] = time.time()
            return True
        return time.time() - mod.T_START > 600

    _run_until(sp, mod, monkeypatch, done)
    assert seen["open_at_release"]                          # unduck did not close the stream
    assert seen["closed"] - seen["released"] >= 0.1         # it idled warm, then closed
    assert not Path(mod.SPEAKING).exists()


def test_run_without_the_flag_closes_with_the_unduck(mod, monkeypatch):
    sp = make_speaker(mod, config={"duck_release_ms": 0, "max_job_age_s": 0,
                                   "switch_cue": False, "switch_name": False})
    mod.enqueue("one")
    seen = {}

    def done(_):
        if sp.duck.releases:
            seen["stream"] = sp.stream
            return True
        return False

    _run_until(sp, mod, monkeypatch, done)
    assert seen["stream"] is None


# ------------------------------------------------------------------ T0-7: in-memory interrupt flag

def test_interrupt_watch_sets_the_flag_on_a_control_file_change(mod, tmp_path):
    if not sys.platform.startswith("linux") and sys.platform != "darwin" and os.name != "nt":
        pytest.skip("no file watcher on this platform")
    watch = mod.InterruptWatch((mod.BARGE, mod.FLUSH, mod.SKIP, mod.HOLD))
    if not watch.alive():
        pytest.skip("file watcher unavailable here")
    try:
        assert watch.dirty()                 # the start counts as a change (nothing read yet)
        while watch.dirty():
            time.sleep(0.005)
        assert not watch.dirty()
        t0 = time.monotonic()
        Path(mod.BARGE).touch()
        while not watch.event.is_set() and time.monotonic() - t0 < 1.0:
            time.sleep(0.001)
        assert watch.event.is_set()
        assert time.monotonic() - t0 < 0.1
        assert watch.dirty() and not watch.event.is_set()
    finally:
        watch.close()


def test_interrupt_watch_without_a_watcher_always_reads_the_files(mod):
    watch = mod.InterruptWatch((mod.BARGE,), opener=lambda paths, stack: None)
    assert not watch.alive()
    assert watch.dirty() and watch.dirty()


def test_interrupt_watch_safety_net_rereads_without_events(mod, monkeypatch):
    monkeypatch.setattr(mod, "INTERRUPT_SAFETY_S", 0.03)
    gate = threading.Event()
    watch = mod.InterruptWatch((mod.BARGE,), opener=lambda paths, stack: lambda s: gate.wait(s), timeout=0.2)
    try:
        watch.event.clear()
        watch._last = time.monotonic()
        assert not watch.dirty()
        time.sleep(0.04)
        assert watch.dirty()
    finally:
        watch.close()
        gate.set()


class _Watch:
    """A live watcher stand-in: `dirty` when the test says the files changed."""
    def __init__(self):
        self.flag = threading.Event()

    def alive(self):
        return True

    def dirty(self):
        if self.flag.is_set():
            self.flag.clear()
            return True
        return False

    def close(self):
        pass


def test_watched_playback_reads_no_control_files_per_block_until_a_change(mod, monkeypatch):
    """The old loop stat()s barge/flush/hold (and skip) for every block; with the watcher it
    checks an Event and reads the files only after a change."""
    def run(watch):
        sp = make_speaker(mod, FakeEngine(chunks=40, size=480),
                          config={"switch_cue": False, "switch_name": False})
        if watch is not None:
            sp._interrupts = watch
        real = os.path.exists
        counted = []

        def exists(path):
            if path in (mod.BARGE, mod.FLUSH, mod.HOLD, mod.SKIP, mod.STOPFLAG):
                counted.append(path)
            return real(path)

        monkeypatch.setattr(mod.os.path, "exists", exists)
        try:
            sp.speak({"text": "a long line"})
        finally:
            monkeypatch.setattr(mod.os.path, "exists", real)
        return sp, counted

    sp_old, old = run(None)
    sp_new, new = run(_Watch())
    assert spoken_pieces(sp_old) == spoken_pieces(sp_new)
    assert len(old) >= 80
    assert len(new) <= 12


def test_watched_barge_stops_playback_within_one_slice(mod):
    """Real-time fake device: each write takes as long as the audio it carries. The barge lands
    mid-line; the line stops within ~one 20 ms slice of the flag being seen."""
    watch = _Watch()
    sp = make_speaker(mod, FakeEngine(chunks=1, size=mod.SR * 2),     # 2 s in one chunk
                      config={"switch_cue": False, "switch_name": False})
    sp._interrupts = watch
    stopped = {}

    def on_write(stream, a):
        time.sleep(len(a) / mod.SR)

    sp.sd.on_write = on_write
    original_abort = FakeStream.abort

    def abort(self):
        stopped.setdefault("at", time.monotonic())
        original_abort(self)

    FakeStream.abort = abort

    def barge():
        time.sleep(0.2)
        stopped["flag"] = time.monotonic()
        Path(mod.BARGE).touch()
        watch.flag.set()

    t = threading.Thread(target=barge)
    try:
        t.start()
        sp.speak({"text": "long"})
    finally:
        FakeStream.abort = original_abort
        t.join()
    assert max(len(a) for a in sp.sd.writes) <= mod.INTERRUPT_SLICE
    assert stopped["at"] - stopped["flag"] < 0.06            # one 20 ms slice plus scheduling slack
    assert sum(len(a) for a in sp.sd.writes) < mod.SR        # far from the full 2 s


def test_watched_idle_consumer_sees_a_barge_without_the_100ms_poll(mod):
    """Synthesis stalls between chunks (an empty queue): the consumer wakes every 20 ms."""
    watch = _Watch()
    sp = make_speaker(mod, FakeEngine(chunks=2, delay=0.6), config={"switch_cue": False, "switch_name": False})
    sp._interrupts = watch
    seen = {}
    original_abort = FakeStream.abort

    def abort(self):
        seen.setdefault("at", time.monotonic())
        original_abort(self)

    def barge():
        time.sleep(0.75)                   # after the first chunk, while the second synthesizes
        seen["flag"] = time.monotonic()
        Path(mod.BARGE).touch()
        watch.flag.set()

    FakeStream.abort = abort
    t = threading.Thread(target=barge)
    try:
        t.start()
        t_speak = time.monotonic()
        sp.speak({"text": "slow"})
        elapsed = time.monotonic() - t_speak
    finally:
        FakeStream.abort = original_abort
        t.join()
    assert seen["at"] - seen["flag"] < 0.06
    assert elapsed < 1.0                    # the cut did not wait for the stalled producer


def test_reap_does_not_hold_up_the_next_job(mod):
    release = threading.Event()
    producer = threading.Thread(target=release.wait, args=(2.0,), daemon=True)
    producer.start()
    q = queue.Queue()
    q.put("leftover")
    t0 = time.monotonic()
    mod.Speaker._reap(producer, q)
    assert time.monotonic() - t0 < 0.5
    release.set()
    deadline = time.monotonic() + 2.0
    while not q.empty() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert q.empty()                        # drained once the producer left


def test_cut_fades_out_on_a_short_buffer_and_aborts_on_a_long_one(mod):
    class Stream(FakeStream):
        def __init__(self, sd, latency):
            super().__init__(sd)
            self.latency = latency
            self.calls = []

        def stop(self):
            self.calls.append("stop")

        def abort(self):
            self.calls.append("abort")

    for latency, faded in ((0.01, True), (0.2, False)):
        sp = make_speaker(mod)
        sp._interrupts = _Watch()
        sp.stream = Stream(sp.sd, latency)
        sp._write(np.full(32, 0.4, dtype=np.float32))
        stream = sp.stream
        sp._cut()
        assert stream.calls == (["stop"] if faded else ["abort", "stop"])   # drain vs the old abort
        assert sp.stream is None
        if faded:
            fade = sp.sd.writes[-1]
            assert fade[0] == pytest.approx(0.4) and fade[-1] == pytest.approx(0.0)
            assert len(fade) == int(mod.SR * mod.FADE_S)


def test_cut_without_a_watcher_is_the_old_abort(mod):
    class Stream(FakeStream):
        latency = 0.01
        calls = []

        def abort(self):
            self.calls.append("abort")

    sp = make_speaker(mod)
    sp.stream = Stream(sp.sd)
    sp._write(np.full(32, 0.4, dtype=np.float32))
    sp._cut()
    assert Stream.calls[0] == "abort"


# ------------------------------------------------------------------ T0-10: PCM cache wiring

def _kokoro_speaker(mod, **config):
    engine = FakeEngine(chunks=2, size=64)
    sp = make_speaker(mod, engine, config=dict({"pcm_cache_enabled": True, "switch_cue": False,
                                                "switch_name": False}, **config))
    sp.engine = "kokoro"

    def stream(piece):
        sp._render_voice = sp.c["voice"]
        yield from engine.stream(piece)

    sp._synth_stream = stream
    return sp


def test_fixed_notice_is_synthesized_once_and_replayed_from_the_cache(mod):
    sp = _kokoro_speaker(mod)
    sp.speak({"kind": "notify", "text": "Claude needs permission."})
    first = [a.copy() for a in sp.sd.writes]
    assert sp.fake.calls == ["Claude needs permission."]
    again = _kokoro_speaker(mod)                       # a restart: the disk layer answers
    again.speak({"kind": "notify", "text": "Claude needs permission."})
    assert again.fake.calls == []
    heard = np.concatenate([a for a in again.sd.writes if len(a) != len(again.pause)])
    said = np.concatenate([a for a in first if len(a) != len(sp.pause)])
    assert np.array_equal(heard, said)


def test_ordinary_replies_and_long_lines_are_not_cached(mod):
    sp = _kokoro_speaker(mod)
    sp.speak({"kind": "speak", "text": "A reply about the build."})
    sp.speak({"kind": "speak", "text": "A reply about the build."})
    long_notice = "x" * 200
    sp.speak({"kind": "notify", "text": long_notice})
    sp.speak({"kind": "notify", "text": long_notice})
    assert sp.fake.calls.count("A reply about the build.") == 2
    assert sp.fake.calls.count(long_notice) == 2
    assert not os.listdir(mod.PCM_CACHE_DIR) if os.path.isdir(mod.PCM_CACHE_DIR) else True


def test_cache_is_off_by_default_and_for_unknown_engines(mod):
    sp = make_speaker(mod, config={"switch_cue": False, "switch_name": False})
    sp.speak({"kind": "notify", "text": "Claude needs permission."})
    sp.speak({"kind": "notify", "text": "Claude needs permission."})
    assert sp.fake.calls.count("Claude needs permission.") == 2
    sp = make_speaker(mod, config={"pcm_cache_enabled": True, "switch_cue": False, "switch_name": False})
    sp.speak({"kind": "notify", "text": "Claude needs permission."})
    sp.speak({"kind": "notify", "text": "Claude needs permission."})
    assert sp.fake.calls.count("Claude needs permission.") == 2      # engine "fake": no identity
    assert not os.path.isdir(mod.PCM_CACHE_DIR) or not os.listdir(mod.PCM_CACHE_DIR)


def test_a_fallback_voice_is_not_cached_as_the_requested_one(mod):
    sp = _kokoro_speaker(mod)

    def fallback(piece):
        sp._render_voice = "something else"
        yield np.full(64, 0.2, dtype=np.float32)

    sp._synth_stream = fallback
    sp.speak({"kind": "notify", "text": "Claude needs permission."})
    assert not os.path.isdir(mod.PCM_CACHE_DIR) or not os.listdir(mod.PCM_CACHE_DIR)


def test_thread_names_persist_across_restarts(mod):
    def named(sp):
        calls = []

        def stream(piece):
            calls.append(piece)
            sp._render_voice = sp.c["voice"]
            t = np.arange(4800) / mod.SR
            yield (0.3 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)

        sp._synth_stream = stream
        return calls

    sp = _kokoro_speaker(mod, switch_name=True)
    sp._names = None
    calls = named(sp)
    label, audio = sp._switch_audio({"session": "s1", "title": "Build fixes", "nick": "Build fixes"})
    assert audio is not None and len(calls) == 1
    again = _kokoro_speaker(mod, switch_name=True)
    again._names = None
    calls_again = named(again)
    label2, audio2 = again._switch_audio({"session": "s1", "title": "Build fixes", "nick": "Build fixes"})
    assert label2 == label and calls_again == []
    assert np.array_equal(audio2, audio)


# ------------------------------------------------------------------ T2-9: acknowledgement earcon

def test_earcon_plays_first_on_a_final_reply_when_enabled(mod):
    sp = make_speaker(mod, config={"ack_earcon": True, "switch_cue": False, "switch_name": False})
    sp.speak({"text": "done", "index": "final", "session": "s1"})
    wave = pcm_cache.ack_earcon(mod.SR, 0.06)
    assert np.array_equal(sp.sd.writes[0], wave)
    assert spoken_pieces(sp) == [("done", 0), ("done", 1)]


@pytest.mark.parametrize("job,config", [
    ({"text": "done", "index": "final"}, {}),                                   # flag off (default)
    ({"kind": "notify", "text": "done"}, {"ack_earcon": True}),                 # not a final reply
    ({"text": "done", "index": "final", "resumed": True}, {"ack_earcon": True}),
])
def test_earcon_stays_quiet_otherwise(mod, job, config):
    sp = make_speaker(mod, config=dict({"switch_cue": False, "switch_name": False}, **config))
    sp.speak(job)
    wave = pcm_cache.ack_earcon(mod.SR, 0.06)
    assert not any(len(a) == len(wave) and np.array_equal(a, wave) for a in sp.sd.writes)
