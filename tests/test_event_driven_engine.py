"""Tier 0 wave 4: event-driven phone/hub/t3watch, STT hot-start, and the Phase 0 latency harness."""
from contextlib import ExitStack
import datetime
import importlib
import json
import math
from pathlib import Path
import sqlite3
import sys
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tools/perf")]

import hub  # noqa: E402
import hub_store  # noqa: E402
import phone  # noqa: E402
import speakability  # noqa: E402
import stt  # noqa: E402
import t3watch  # noqa: E402
import voice_timing  # noqa: E402
from hook.file_wake import open_watch  # noqa: E402

compare = importlib.import_module("compare")
latency_bench = importlib.import_module("latency_bench")


def _watch_supported(tmp_path):
    with ExitStack() as lifetime:
        return open_watch((tmp_path,), lifetime) is not None


# -- T0-5: phone renderer ---------------------------------------------------------------------

def test_fast_render_flag_defaults_off_and_follows_engine_config(monkeypatch):
    monkeypatch.setattr(phone.routing, "settings", {})
    assert phone.fast_render(SimpleNamespace(c={})) is False
    assert phone.fast_render(SimpleNamespace(c={"phone_fast_render": True})) is True
    assert phone.fast_render(SimpleNamespace(c={"phone_fast_render": "yes"})) is False
    monkeypatch.setattr(phone.routing, "settings", {"phone_fast_render": True})
    assert phone.fast_render(SimpleNamespace(c={})) is True
    assert phone.fast_render(SimpleNamespace(c={"phone_fast_render": False})) is False


def test_level_reads_a_sine_close_to_its_rms():
    t = np.arange(phone.speaker.SR * 2, dtype=np.float32) / phone.speaker.SR
    tone = (0.1 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)
    level, peak = phone._level(tone)
    assert abs(level - 20 * math.log10(0.1 / math.sqrt(2))) < 0.2
    assert abs(peak - 20) < 1e-6 or abs(peak - 20 * math.log10(0.1)) < 0.1
    assert phone._level(np.zeros(100, dtype=np.float32))[0] == -math.inf


def test_fast_filter_is_one_pass_static_gain_per_voice_then_limiter():
    engine = SimpleNamespace()
    t = np.arange(phone.speaker.SR, dtype=np.float32) / phone.speaker.SR
    quiet = (0.05 * np.sin(2 * np.pi * 220 * t)).astype("<f4").tobytes()
    loud = (0.5 * np.sin(2 * np.pi * 220 * t)).astype("<f4").tobytes()
    first = phone.fast_filter(engine, "emma", quiet)
    assert first.startswith("volume=") and first.endswith(phone.LIMITER) and "loudnorm" not in first
    gain = engine._phone_voice_gain["emma"]
    assert 0 < gain <= 20
    phone.fast_filter(engine, "emma", loud)            # one loud clip only nudges the static gain
    nudged = engine._phone_voice_gain["emma"]
    assert gain > nudged > gain - 10
    phone.fast_filter(engine, "bella", loud)           # voices keep separate gains
    assert engine._phone_voice_gain["bella"] < nudged
    silent = phone.fast_filter(SimpleNamespace(), "x", np.zeros(2400, "<f4").tobytes())
    assert silent.startswith("volume=0.00dB")


def test_render_uses_one_ffmpeg_pass_when_fast(monkeypatch, tmp_path):
    calls = []

    class Engine:
        c = {"phone_fast_render": True}
        last_session = None
        tone_sos = None
        pause = np.zeros(10, dtype=np.float32)
        stream = None

        def _job_voice(self, job):
            return "emma"

        def _synth_piece(self, text, **kwargs):
            yield np.full(4800, 0.1, dtype=np.float32)

        def _write(self, samples):
            self.stream.write(np.asarray(samples, dtype=np.float32))

    monkeypatch.setattr(phone.speaker, "wants_announce", lambda job, session: False)
    monkeypatch.setattr(phone.speaker, "Tone", lambda sos, gain: (lambda s: s))
    monkeypatch.setattr(phone, "job_language", lambda job, c: "en")

    def run(command, **options):
        calls.append(command)
        Path(command[-1]).write_bytes(b"m4a")

    monkeypatch.setattr(phone, "renderer_run", run)
    used = phone.render(Engine(), {"text": "Hello there."}, tmp_path / "out.m4a", None)
    assert len(calls) == 1 and used.startswith("volume=")
    assert (tmp_path / "out.m4a").read_bytes() == b"m4a"


def _group(tmp_path, monkeypatch, fast):
    key = "a" * 32
    for folder in ("render", "audio"):
        (tmp_path / folder).mkdir(exist_ok=True)
    (tmp_path / "speaker").write_text("phone")
    path = tmp_path / "render" / f"{time.time_ns()}-{key}.json"
    path.write_text(json.dumps(dict(id=key, event={}, device="phone")))
    text = ("First we checked the build, then we ran the slow tests, and after that we looked "
            "at the release notes for anything odd. All of it passed.")
    monkeypatch.setattr(phone, "jobs_for", lambda event, key, at, render_dir: iter(
        [([dict(text=text, kind="say", line_id=key)], True)]))
    rendered = []
    monkeypatch.setattr(phone, "render", lambda engine, job, dest, f: rendered.append(job["text"]) or "f")
    monkeypatch.setattr(phone, "job_language", lambda job, c: "en")
    engine = SimpleNamespace(c={"phone_fast_render": fast}, _pieces=lambda text, kind, lang: [text],
                             spk=speakability)
    phone.render_group(engine, tmp_path, path)
    return rendered


def test_fast_render_shortens_the_first_part_to_one_clause(tmp_path, monkeypatch):
    (tmp_path / "slow").mkdir()
    (tmp_path / "fast").mkdir()
    slow = _group(tmp_path / "slow", monkeypatch, False)
    fast = _group(tmp_path / "fast", monkeypatch, True)
    assert len(slow[0]) <= 85 and len(fast[0]) <= phone.FAST_FIRST_PART
    assert len(fast[0]) < len(slow[0])
    assert " ".join(fast).split() == " ".join(slow).split()   # nothing dropped, only split earlier


def test_phone_main_waits_on_render_events_not_a_fixed_poll(tmp_path, monkeypatch):
    if not _watch_supported(tmp_path):
        pytest.skip("no file change notification here")
    root = tmp_path / ".hearwire"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(phone.routing, "directory", ".hearwire")
    monkeypatch.setattr(phone.speaker, "Speaker", lambda **kwargs: SimpleNamespace())
    seen, done = [], threading.Event()

    def render_group(engine, root_, path):
        seen.append(time.monotonic())
        done.set()

    monkeypatch.setattr(phone, "render_group", render_group)
    waits = []
    real_open = open_watch

    def watched(paths, lifetime, **kwargs):
        wait = real_open(paths, lifetime, **kwargs)

        def recorded(seconds):
            waits.append(seconds)
            if done.is_set():
                raise SystemExit
            return wait(seconds)
        return recorded

    import file_wake
    monkeypatch.setattr(file_wake, "open_watch", watched)
    worker = threading.Thread(target=lambda: pytest.raises(SystemExit, phone.main), daemon=True)
    worker.start()
    deadline = time.monotonic() + 5
    while not (root / "render").is_dir() or not waits:
        assert time.monotonic() < deadline
        time.sleep(.01)
    time.sleep(.05)
    written = time.monotonic()
    hub_store.write(root / "render" / f"{time.time_ns()}-{'b' * 32}.json", json.dumps({}))
    assert done.wait(1.5)
    assert seen[0] - written < 0.5              # woken by the event, not the 2 s fallback
    assert all(seconds == phone.WATCH_FALLBACK_S for seconds in waits)


# -- T0-5: hub render receipts ----------------------------------------------------------------

def test_hub_follow_wakes_on_a_render_receipt(tmp_path):
    if not _watch_supported(tmp_path):
        pytest.skip("no file change notification here")
    (tmp_path / "render").mkdir()
    log = tmp_path / "events.jsonl"
    log.write_bytes(b"")
    stop = threading.Event()
    records = hub.follow(log, stop)
    try:
        assert next(records) is None
        assert next(records) is None             # first idle tick
        landed = []

        def receipt():
            time.sleep(.1)
            landed.append(time.monotonic())
            hub_store.write(tmp_path / "render" / "1-x.p0", "{}")

        threading.Thread(target=receipt, daemon=True).start()
        while not landed:
            assert next(records) is None
        woke = None
        for _ in range(3):
            next(records)
            woke = time.monotonic()
            if woke - landed[0] < 0.3:
                break
        assert woke - landed[0] < 0.2            # the 0.35 s idle wait ended early
    finally:
        stop.set()
        records.close()


def test_hub_follow_without_render_folder_still_follows(tmp_path):
    log = tmp_path / "events.jsonl"
    log.write_bytes(b"")
    stop = threading.Event()
    records = hub.follow(log, stop)
    try:
        assert next(records) is None
        with log.open("ab") as f:
            f.write(b'{"a":1}\n')
        for _ in range(5):
            raw = next(records)
            if raw:
                assert raw == b'{"a":1}\n'
                break
        else:
            pytest.fail("record not yielded")
    finally:
        stop.set()
        records.close()


# -- T0-8: STT hot-start ----------------------------------------------------------------------

def _recognizer(monkeypatch, delay=0.2, idle=300):
    rec = stt.SpeechToText(idle_unload_s=idle)
    loads = []
    gate = threading.Event()

    def load(language="en"):
        loads.append(language)
        gate.wait(delay)
        rec._models.setdefault("en", object())
        return rec._models["en"]

    monkeypatch.setattr(rec, "_load_locked", load)
    return rec, loads


def test_prewarm_async_returns_at_once_and_loads_once(monkeypatch):
    rec, loads = _recognizer(monkeypatch)
    started = time.monotonic()
    assert rec.prewarm_async() is True
    assert time.monotonic() - started < 0.1
    assert rec.prewarm_async() is False          # already warming
    rec._prewarm_thread.join(2)
    assert loads == ["en"] and rec._whisper is not None
    assert rec.prewarm_async() is False          # warm: only the idle timer is refreshed
    assert loads == ["en"] and rec._timer is not None
    rec.unload()


def test_prewarm_async_respects_low_resource_and_closing(monkeypatch):
    rec, loads = _recognizer(monkeypatch, idle=0)
    assert rec.prewarm_async() is False and loads == []
    rec, loads = _recognizer(monkeypatch)
    rec._closing.set()
    assert rec.prewarm_async() is False and loads == []


def test_prewarm_async_survives_a_missing_model(monkeypatch, capsys):
    rec = stt.SpeechToText()

    def missing(language="en"):
        raise stt.ModelUnavailable("no pack at /private/path")

    monkeypatch.setattr(rec, "_load_locked", missing)
    assert rec.prewarm_async() is True
    rec._prewarm_thread.join(2)
    err = capsys.readouterr().err
    assert "ModelUnavailable" in err and "/private/path" not in err


def test_hub_prewarms_when_a_mic_opens(tmp_path):
    hub_store.initialize(tmp_path)
    calls, replies = [], []
    fake = SimpleNamespace(hub=SimpleNamespace(root=tmp_path, prewarm_stt_async=lambda: calls.append(1)),
                           reply=replies.append)
    hub.Handler.listening(fake, {"on": True})
    hub.Handler.listening(fake, {"on": False})
    assert calls == [1]
    assert replies == [{"ok": True, "holding": True}, {"ok": True, "holding": False}]


def test_hub_prewarm_tolerates_any_recognizer():
    owner = SimpleNamespace(stt=SimpleNamespace())
    assert hub.Hub.prewarm_stt_async(owner) is False

    def boom():
        raise RuntimeError("x")

    owner = SimpleNamespace(stt=SimpleNamespace(prewarm_async=boom))
    assert hub.Hub.prewarm_stt_async(owner) is False
    owner = SimpleNamespace(stt=SimpleNamespace(prewarm_async=lambda: True))
    assert hub.Hub.prewarm_stt_async(owner) is True


# -- T0-9: t3watch on file events -------------------------------------------------------------

def _iso(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def _t3(path):
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT PRIMARY KEY, title TEXT, payload_json TEXT)")
    con.execute("CREATE TABLE orchestration_v2_projection_runs (run_id TEXT PRIMARY KEY, thread_id TEXT, ordinal INTEGER, "
                "provider TEXT, provider_instance_id TEXT, status TEXT, completed_at TEXT)")
    con.execute("CREATE TABLE orchestration_v2_projection_messages (message_id TEXT PRIMARY KEY, thread_id TEXT, run_id TEXT, "
                "role TEXT, streaming INTEGER, created_at TEXT, payload_json TEXT)")
    con.execute("INSERT INTO orchestration_v2_projection_threads VALUES ('t1', 'Build', '{}')")
    con.commit()
    return con


def _complete(con, n, text):
    now = time.time()
    rid = f"run:{n}"
    con.execute("INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,?,?)",
                (rid, "t1", n, "opencode", "opencode", "completed", _iso(now)))
    con.execute("INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?,?)",
                (rid + ":m", "t1", rid, "assistant", 0, _iso(now), json.dumps({"text": text})))
    con.commit()


@pytest.mark.parametrize("file_watch", [True, False])
def test_t3watch_run_speaks_a_new_reply(tmp_path, monkeypatch, file_watch):
    if file_watch and not _watch_supported(tmp_path):
        pytest.skip("no file change notification here")
    monkeypatch.setattr(t3watch.quiet, "prune_digest", lambda **kw: None)
    monkeypatch.setattr(t3watch.quiet, "silent", lambda *a, **kw: False)
    db = tmp_path / "t3" / "state.sqlite"
    db.parent.mkdir()
    con = _t3(db)
    spoken, ready = [], threading.Event()

    def speak(reply):
        spoken.append((time.monotonic(), reply["text"]))
        ready.set()
        return "spoke"

    logs = []
    w = t3watch.Watcher(speak, db=db, state=tmp_path / "w.json", log=logs.append, file_watch=file_watch)
    stop = threading.Event()
    worker = threading.Thread(target=w.run, args=(stop,), daemon=True)
    worker.start()
    try:
        deadline = time.monotonic() + 5
        while not w.state.get("seeded"):
            assert time.monotonic() < deadline
            time.sleep(.02)
        time.sleep(.3)
        committed = time.monotonic()
        _complete(con, 1, "The build is green.")
        assert ready.wait(4)
        assert spoken[0][1] == "The build is green."
        if file_watch:
            assert spoken[0][0] - committed < 0.6   # event wake, not the 1 s slice or the 2 s idle poll
            assert any("file events" in line for line in logs)
    finally:
        stop.set()
        worker.join(5)
    assert not worker.is_alive()


def test_t3watch_start_reads_the_file_watch_flag(tmp_path, monkeypatch):
    db = tmp_path / "state.sqlite"
    _t3(db).close()
    monkeypatch.setattr(t3watch, "t3_db", lambda: db)
    monkeypatch.setattr(t3watch.threading, "Thread", lambda **kw: SimpleNamespace(start=lambda: None))
    monkeypatch.setattr(t3watch, "STATE", tmp_path / "w.json")
    assert t3watch.start({}, lambda r: None).file_watch is True
    assert t3watch.start({"t3watch_file_watch": False}, lambda r: None).file_watch is False


# -- Phase 0: timing ledger and bench ---------------------------------------------------------

def test_reply_path_stages_are_known_and_text_free(tmp_path):
    assert set(voice_timing.REPLY_PATH) <= set(voice_timing.STAGES)
    stages = {name: 1000 + i * 0.01 for i, name in enumerate(voice_timing.REPLY_PATH)}
    stages["a secret reply"] = 5
    assert voice_timing.record(tmp_path, "bench", stages, route="loopback-hub", length="m",
                               outcome="played", text="never stored")
    [row] = voice_timing.read(tmp_path / voice_timing.FILE)
    assert set(row["stages"]) == set(voice_timing.REPLY_PATH)
    assert row["route"] == "loopback-hub" and row["length"] == "m" and "text" not in row
    raw = (tmp_path / voice_timing.FILE).read_text()
    assert "secret" not in raw and "never stored" not in raw
    labels = {label for label, *_ in voice_timing.intervals(voice_timing.merge([row])[0])}
    assert "reply: TTFA (hook start to first word)" in labels


def _bench_file(path, samples, lost=0, route="local", **extra):
    path.write_text(json.dumps(dict(route=route, lost=lost, samples=dict(ttfa_ms=samples), **extra)))
    return str(path)


def test_compare_gate(tmp_path, capsys):
    base = [100.0 + i % 7 for i in range(60)]
    same = _bench_file(tmp_path / "same.json", base)
    assert compare.main([_bench_file(tmp_path / "b.json", base), same, "--resamples", "200"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["pass"] and result["ttfa_ms"]["p95"]["ratio_ci"][0] <= 1 <= result["ttfa_ms"]["p95"]["ratio_ci"][1]
    slower = _bench_file(tmp_path / "slow.json", [v * 1.25 for v in base])
    assert compare.main([str(tmp_path / "b.json"), slower, "--resamples", "200"]) == 1
    assert "ttfa p95" in capsys.readouterr().out
    lost = _bench_file(tmp_path / "lost.json", base, lost=1)
    assert compare.main([str(tmp_path / "b.json"), lost, "--resamples", "200"]) == 1
    assert "lost lines" in capsys.readouterr().out
    wake_b = _bench_file(tmp_path / "wb.json", base, idle_wakeups_per_s=1.0)
    wake_c = _bench_file(tmp_path / "wc.json", base, idle_wakeups_per_s=1.5)
    assert compare.main([wake_b, wake_c, "--resamples", "200"]) == 1
    assert "idle wakeups" in capsys.readouterr().out
    (tmp_path / "bad.json").write_text("{}")
    assert compare.main([str(tmp_path / "b.json"), str(tmp_path / "bad.json")]) == 2


def test_bench_helpers_and_report_are_text_free():
    assert latency_bench.percentile([1, 2, 3, 4], 50) == 2.5
    sink = latency_bench.NullSink()
    chunks = list(latency_bench.stub_synth("x" * 400, first_ms=0))
    for block in chunks:
        sink.write(block)
    assert len(chunks) == 3 and sink.first_voiced is not None and sink.last >= sink.first_voiced
    results = [dict(length=cls, lost=False, hook_rc=0, hook_exit_ms=50.0,
                    stages={"hook_started": 0.0, "forwarded": 80.0 + i, "first_task_write": 120.0 + i})
               for i, (cls, _) in enumerate(latency_bench.CLASSES)]
    results.append(dict(length="xl", lost=True, hook_rc=0))
    args = latency_bench.parse(["--count", "6"])
    out = latency_bench.report(results, args)
    assert out["lost"] == 1 and out["by_length"]["xl"]["lost"] == 1
    assert out["ttfa_ms"]["n"] == 5 and set(out["ttfa_ms"]) >= {"p50", "p95", "p99"}
    assert list(out["stages_ms"]) == ["hook_started", "forwarded", "first_task_write"]
    assert "last_assistant_message" not in json.dumps(out)
