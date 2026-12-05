"""Greedy server-side recognition and opt-in upload timing for phone voice replies."""
import itertools
import json
import math
import threading
from email.message import Message
from io import BytesIO, StringIO
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

import hub
import stt
import voice_timing
from hub_http import BodyError
from suite_support import WAIT_TIMEOUT

SECRETS = ("desk-origin", "t:secret-thread", "Secret Planning", "launch the rockets")
CAPTURE = "phone-1234abcd"


class Model:
    """A fake faster-whisper model: records transcribe options, yields segments lazily."""

    def __init__(self, temperatures=(0.0,), text="launch the rockets"):
        self.calls = []
        self.temperatures = temperatures
        self.text = text

    def transcribe(self, audio, **options):
        self.calls.append(options)
        return iter([SimpleNamespace(text=f" {self.text} ", avg_logprob=-.2, no_speech_prob=.1, temperature=heat)
                     for heat in self.temperatures]), None


def recognizer(monkeypatch, model=None, **options):
    service = stt.SpeechToText(**options)
    service._models["en"] = model or Model()
    monkeypatch.setattr("router_language.read_heard_as", dict)
    return service


# Recognition options


def test_every_transcribe_path_decodes_greedily_once(tmp_path, monkeypatch):
    model = Model()
    service = recognizer(monkeypatch, model)
    audio = np.zeros(1600, dtype=np.float32)
    monkeypatch.setattr(stt, "_decode", lambda path: audio)
    assert service.transcribe_pcm(audio) == ("launch the rockets", "en")
    assert service.transcribe_for_review(audio, ["Build"])[0] == "launch the rockets"
    assert service.transcribe(tmp_path / "clip.wav")[0] == "launch the rockets"
    assert len(model.calls) == 3
    for options in model.calls:
        assert options["temperature"] == 0.0 and options["best_of"] == 1
        assert options["condition_on_previous_text"] is False
        assert options["beam_size"] == 1 and options["vad_filter"] is True and options["language"] == "en"
    assert model.calls[1]["initial_prompt"] == "Agents: Claude, Codex. Sessions: Build."


@pytest.mark.parametrize(("settings", "temperature", "conditioned"), [
    ({}, 0.0, False),
    ({"stt_temperature": 0.2}, 0.2, False),
    ({"stt_temperature": [0.0, 0.4]}, (0.0, 0.4), False),
    ({"stt_temperature": (0, 1)}, (0.0, 1.0), False),
    ({"stt_condition_on_previous": True}, 0.0, True),
    ({"stt_condition_on_previous": "yes"}, 0.0, False),
    ({"stt_temperature": "hot"}, 0.0, False),
    ({"stt_temperature": True}, 0.0, False),
    ({"stt_temperature": -0.1}, 0.0, False),
    ({"stt_temperature": 1.5}, 0.0, False),
    ({"stt_temperature": math.nan}, 0.0, False),
    ({"stt_temperature": []}, 0.0, False),
    ({"stt_temperature": [0.0] * 7}, 0.0, False),
    ({"stt_temperature": [0.0, "0.2"]}, 0.0, False),
])
def test_settings_override_temperature_and_conditioning(monkeypatch, settings, temperature, conditioned):
    model = Model()
    service = recognizer(monkeypatch, model, **stt.options(settings))
    service.transcribe_pcm(np.zeros(160, dtype=np.float32))
    options, = model.calls
    assert options["temperature"] == temperature and type(options["temperature"]) is type(temperature)
    assert options["condition_on_previous_text"] is conditioned
    assert options["best_of"] == 1


def test_hub_passes_configured_recognition_options(tmp_path, monkeypatch):
    service = hub.Hub(tmp_path, render_phone=False, verification=Mock(),
                      stt_options=stt.options({"stt_temperature": [0.0, 0.4], "stt_condition_on_previous": True}))
    assert service.stt.temperature == (0.0, 0.4) and service.stt.condition_on_previous is True
    (tmp_path / "plain").mkdir()
    assert hub.Hub(tmp_path / "plain", render_phone=False, verification=Mock()).stt.temperature == 0.0

    seen = {}
    monkeypatch.setattr(hub, "serve", lambda *args, **kwargs: seen.update(kwargs) or 0)
    monkeypatch.setattr(hub.Path, "home", classmethod(lambda cls: tmp_path))
    routing = SimpleNamespace(error=None, directory="hub-root", host="relay", device="desk", default_device=lambda: "desk",
                              settings={"no_hooks": True, "stt_temperature": 0.4, "stt_condition_on_previous": True})
    assert hub.cli(SimpleNamespace(cmd="hub", action="serve", port=1), routing) == 0
    assert seen["stt_options"] == stt.options(routing.settings)


# Recognition metadata


def test_last_timing_splits_lock_wait_model_and_recognition(monkeypatch):
    service = recognizer(monkeypatch, Model(temperatures=(0.0, 0.4, 0.2)))
    monkeypatch.setattr(stt, "monotonic", iter([10.0, 10.25, 10.75, 13.0]).__next__)
    assert service.last_timing() == {}
    text, _, _ = service.transcribe_for_review(np.zeros(160, dtype=np.float32))
    assert service.last_timing() == dict(lock_wait_s=0.25, model_ready_s=0.5, recognize_s=2.25,
                                         segments=3, max_temperature=0.4)
    assert text not in repr(service.last_timing())
    other = []
    worker = threading.Thread(target=lambda: other.append(service.last_timing()))
    worker.start()
    worker.join(WAIT_TIMEOUT)
    assert other == [{}]   # per thread: a concurrent request cannot read another's numbers


def test_lock_wait_is_measured_around_the_recognizer_lock(monkeypatch):
    service = recognizer(monkeypatch)
    now = [0.0]
    waiting = threading.Event()

    def clock():
        value = now[0]
        waiting.set()
        return value

    monkeypatch.setattr(stt, "monotonic", clock)
    found = []
    with service._lock:
        worker = threading.Thread(target=lambda: found.append(
            (service.transcribe_pcm(np.zeros(160, dtype=np.float32)), service.last_timing())))
        worker.start()
        assert waiting.wait(WAIT_TIMEOUT)
        now[0] = 5.0
    worker.join(WAIT_TIMEOUT)
    (_, timing), = found
    assert timing["lock_wait_s"] == 5.0 and timing["model_ready_s"] == 0.0


def test_segments_without_temperature_and_failed_loads_keep_partial_timing(monkeypatch):
    service = recognizer(monkeypatch)
    service._models["en"].transcribe = lambda audio, **_: (iter([SimpleNamespace(text="ok")]), None)
    service.transcribe_pcm(np.zeros(160, dtype=np.float32))
    assert service.last_timing()["max_temperature"] is None and service.last_timing()["segments"] == 1

    def unavailable(language):
        raise stt.ModelUnavailable("missing")

    monkeypatch.setattr(service, "_load_locked", unavailable)
    with pytest.raises(stt.ModelUnavailable):
        service.transcribe_pcm(np.zeros(160, dtype=np.float32))
    assert set(service.last_timing()) == {"lock_wait_s"}


# ffmpeg


def test_missing_ffmpeg_logs_one_line_and_keeps_the_503(tmp_path, monkeypatch, capsys):
    def missing(*_args, **_kwargs):
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(stt.subprocess, "Popen", missing)
    clip = tmp_path / "secret-clip.m4a"
    clip.write_bytes(b"not a wave file")
    with pytest.raises(FileNotFoundError):
        stt._decode(clip)
    line, = capsys.readouterr().err.splitlines()
    assert "ffmpeg" in line and "No such file or directory" in line and "secret-clip" not in line

    (tmp_path / "render").mkdir()
    handler = Mock()
    handler.hub.root = tmp_path
    handler.hub.stt_ffmpeg = None
    hub.Handler.transcribe_clip(handler, b"not a wave file", "m4a", (), "en")
    body, status = handler.reply.call_args.args
    assert status == 503 and body["code"] == "missing_dependency"
    assert len(capsys.readouterr().err.splitlines()) == 1


# Hub upload timing


def handler_for(tmp_path, path, *, content_type="audio/mp4", capture=CAPTURE, service=None):
    (tmp_path / "render").mkdir(exist_ok=True)
    service = service or Mock(root=tmp_path, language="en", auto_send_voice=False, stt_ffmpeg=None,
                 stt_voice_policy=lambda: {"auto_send_voice": False, "cooldown_seconds": 2.0},
                 borderline_hold=lambda *_a, **_kw: False)
    handler = object.__new__(hub.Handler)
    handler.server = SimpleNamespace(hub=service)
    handler.command, handler.path = "POST", path
    handler.headers = Message()
    handler.headers["Content-Type"] = content_type
    if capture is not None:
        handler.headers[voice_timing.CAPTURE_HEADER] = capture
    handler.wfile = BytesIO()
    handler.device, handler.device_form, handler.control_only = "phone", "phone", False
    handler.send_response = Mock()
    handler.send_header = handler.end_headers = Mock()
    return handler


@pytest.fixture
def timed(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARWIRE_CAPTURE_TIMING", "1")
    monkeypatch.setattr(hub, "monotonic", itertools.count().__next__)   # one second per stamp
    monkeypatch.setattr(stt, "monotonic", iter([100.0, 100.25, 100.5, 102.0]).__next__)
    monkeypatch.setattr(hub.device_scope, "permits", lambda *_: True)
    monkeypatch.setattr(hub.device_scope, "sessions", lambda _: [
        dict(origin="desk-origin", thread="t:secret-thread", title="Secret Planning", at=1)])
    monkeypatch.setattr(hub.rich_cards, "read_bounded", lambda *_: b"fixture audio")
    monkeypatch.setattr(hub, "_decode", lambda path: np.zeros(40000, dtype=np.float32))


def dictate(tmp_path, monkeypatch, **options):
    service = Mock(root=tmp_path, language="en", auto_send_voice=False, stt_ffmpeg=None,
                 stt_voice_policy=lambda: {"auto_send_voice": False, "cooldown_seconds": 2.0},
                 borderline_hold=lambda *_a, **_kw: False)
    service.verification.verify_pcm.return_value = "pass"
    service.stt = recognizer(monkeypatch, Model(temperatures=(0.0, 0.4)))
    handler = handler_for(tmp_path, "/v1/thread/dictate?origin=desk-origin&thread=t:secret-thread",
                          service=service, **options)
    return handler, service


def rows(tmp_path):
    path = tmp_path / voice_timing.FILE
    text = path.read_text(encoding="utf-8")
    assert not any(secret in text for secret in SECRETS) and "fixture audio" not in text
    return voice_timing.read(path)


def test_dictation_records_every_stage_and_recognition_numbers(tmp_path, monkeypatch, timed):
    handler, _ = dictate(tmp_path, monkeypatch)
    hub.Handler.thread_dictate(handler)
    assert handler.send_response.call_args.args == (200,)
    assert b"launch the rockets" in handler.wfile.getvalue()
    row, = rows(tmp_path)
    assert row["kind"] == "dictate" and row["capture_id"] == CAPTURE
    assert row["stages"] == dict(dictate_received=0, dictate_body_read=1, dictate_decode_start=2, dictate_decoded=3,
                                 dictate_verified=4, dictate_stt_locked=4.25, dictate_recognized=5,
                                 dictate_responded=6)
    assert {key: row[key] for key in ("outcome", "status", "audio", "bytes", "clip_s", "max_temperature", "segments",
                                      "lock_wait_s", "model_ready_s", "recognize_s")} == dict(
        outcome="ok", status=200, audio="m4a", bytes=13, clip_s=2.5, max_temperature=0.4, segments=2,
        lock_wait_s=0.25, model_ready_s=0.25, recognize_s=1.5)
    spans = {label: seconds for label, seconds, _ in voice_timing.intervals(row)}
    assert spans["hub dictation: STT lock wait"] == 0.25 and spans["hub dictation: model and inference"] == 0.75
    assert spans["hub dictation: upload"] == 1 and spans["hub dictation: total"] == 6
    out = StringIO()
    voice_timing.report([row], out)
    assert f"dictate outcome=ok audio=m4a capture_id={CAPTURE} status=200 clip_s=2.5 max_temperature=0.4" in out.getvalue()


def test_request_arrival_is_taken_before_routing_and_the_body(tmp_path, monkeypatch, timed):
    handler, _ = dictate(tmp_path, monkeypatch)
    handler.authenticate = lambda: hub.monotonic() >= 0   # authentication takes one tick
    handler.dispatch_request()
    row, = rows(tmp_path)
    # Arrival was stamped when dispatch began, before authentication and the body.
    assert row["stages"]["dictate_received"] == 0 and row["stages"]["dictate_body_read"] == 2
    assert row["outcome"] == "ok"


def missing_ffmpeg(path):
    raise FileNotFoundError(2, "No such file or directory")


def bad_audio(path):
    raise ValueError("Invalid audio recording")


def timeout(*_args):
    raise BodyError(408, "upload_timeout")


def unavailable(language):
    raise stt.ModelUnavailable("missing")


@pytest.mark.parametrize(("case", "outcome", "status", "last_stage"), [
    ("reject", "rejected", 403, "dictate_verified"),
    ("bad-audio", "422", 422, "dictate_decode_start"),
    ("no-ffmpeg", "503", 503, "dictate_decode_start"),
    ("no-model", "503", 503, "dictate_stt_locked"),
    ("timeout", "408", 408, "dictate_received"),
    ("bad-query", "error", 400, "dictate_received"),
    ("crash", "error", None, "dictate_received"),
])
def test_each_dictation_failure_still_records_an_outcome(tmp_path, monkeypatch, timed, case, outcome, status,
                                                         last_stage):
    handler, service = dictate(tmp_path, monkeypatch)
    if case == "reject":
        service.verification.verify_pcm.return_value = "reject"
    elif case == "bad-audio":
        monkeypatch.setattr(hub, "_decode", bad_audio)
    elif case == "no-ffmpeg":
        monkeypatch.setattr(hub, "_decode", missing_ffmpeg)
    elif case == "no-model":
        monkeypatch.setattr(service.stt, "_load_locked", unavailable)
    elif case == "timeout":
        monkeypatch.setattr(hub.rich_cards, "read_bounded", timeout)
    elif case == "bad-query":
        handler.path = "/v1/thread/dictate?origin=desk-origin"
    elif case == "crash":
        monkeypatch.setattr(hub.device_scope, "sessions", Mock(side_effect=RuntimeError("boom")))
    if case in ("timeout", "crash"):
        with pytest.raises((BodyError, RuntimeError)):
            hub.Handler.thread_dictate(handler)
    else:
        hub.Handler.thread_dictate(handler)
        assert handler.send_response.call_args.args == (status,)
    row, = rows(tmp_path)
    assert row["kind"] == "dictate" and row["outcome"] == outcome and row.get("status") == status
    stages = row["stages"]
    assert "dictate_responded" in stages and "dictate_recognized" not in stages
    assert max((value, name) for name, value in stages.items() if name != "dictate_responded")[1] == last_stage
    if case == "no-model":
        assert row["lock_wait_s"] == 0.25 and "recognize_s" not in row
    assert handler._upload_timer is None


@pytest.mark.parametrize("verdict", ["pass", "reject"])
def test_utterance_uploads_are_timed_too(tmp_path, monkeypatch, timed, verdict):
    service = Mock(root=tmp_path, language="en", auto_send_voice=False, stt_ffmpeg=None,
                 stt_voice_policy=lambda: {"auto_send_voice": False, "cooldown_seconds": 2.0},
                 borderline_hold=lambda *_a, **_kw: False)
    service.verification.verify_pcm.return_value = verdict
    service.stt = recognizer(monkeypatch, Model(temperatures=(0.2,)))
    monkeypatch.setattr(hub.rich_cards, "for_upload", lambda *_: None)
    handler = handler_for(tmp_path, "/v1/utterance?language=en", content_type="audio/wav", capture="bad id!",
                          service=service)
    handler.skip_or_suggest = Mock(return_value=dict(verdict="send", risky=False, message="launch the rockets"))
    hub.Handler.utterance(handler)
    assert handler.send_response.call_args.args == (200,)
    row, = rows(tmp_path)
    assert row["kind"] == "utterance" and row["audio"] == "wav" and "capture_id" not in row
    if verdict == "pass":
        assert row["outcome"] == "ok" and row["max_temperature"] == 0.2
        assert row["stages"]["dictate_stt_locked"] == 4.25 and row["stages"]["dictate_recognized"] == 5
    else:
        assert row["outcome"] == "rejected" and "dictate_recognized" not in row["stages"]


def test_timing_stays_off_without_the_opt_in(tmp_path, monkeypatch, timed):
    monkeypatch.delenv("HEARWIRE_CAPTURE_TIMING")
    handler, _ = dictate(tmp_path, monkeypatch)
    hub.Handler.thread_dictate(handler)
    assert handler.send_response.call_args.args == (200,)
    assert not (tmp_path / voice_timing.FILE).exists()


@pytest.mark.parametrize(("value", "kept"), [
    ("abcd1234", True), ("A-b-C-1-2-3-4", True), ("x" * 64, True),
    ("short7x", False), ("x" * 65, False), ("has space 1", False), ("under_score1", False),
    ("ümlaut1234", False), ("abcd1234\n", False), (12345678, False), (None, False),
])
def test_capture_id_must_fully_match(tmp_path, value, kept):
    assert voice_timing.record(tmp_path, "dictate", {"dictate_received": 0.0}, capture_id=value)
    row, = voice_timing.read(tmp_path / voice_timing.FILE)
    assert row.get("capture_id") == (value if kept else None)


def test_upload_rows_keep_only_known_numbers_and_labels(tmp_path):
    timer = voice_timing.Upload("utterance", itertools.count(5).__next__, audio="aac", capture_id=CAPTURE)
    timer.fields.update(max_temperature=None, transcript="launch the rockets", segments=float("inf"))
    timer.recognition({"lock_wait_s": "soon", "recognize_s": 1.0})
    timer.respond(201)
    assert timer.save(tmp_path)
    row, = voice_timing.read(tmp_path / voice_timing.FILE)
    assert row["audio"] == "other" and row["outcome"] == "error" and row["status"] == 201
    assert "transcript" not in row and "segments" not in row and "max_temperature" not in row
    assert "lock_wait_s" not in row and row["recognize_s"] == 1.0
    assert "dictate_stt_locked" not in row["stages"]
    assert "rockets" not in (tmp_path / voice_timing.FILE).read_text()


def test_default_settings_keep_the_serve_call_unchanged(tmp_path, monkeypatch):
    monkeypatch.setattr(hub, "serve", lambda *args: None)   # an older stub that takes no keywords
    monkeypatch.setattr(hub.Path, "home", classmethod(lambda cls: tmp_path))
    routing = SimpleNamespace(error="", directory="state", host="", settings={"no_hooks": True},
                              default_device=lambda: "test")
    assert hub.cli(SimpleNamespace(cmd="hub", action="serve", port=1), routing) == 0


# Idempotent push-to-talk: the receipt reads the body before the endpoint runs


KEY = "0123456789abcdef0123456789abcdef"


def receipt_utterance(tmp_path, monkeypatch, *, key=KEY):
    service = Mock(root=tmp_path, language="en", auto_send_voice=False, stt_ffmpeg=None,
                 stt_voice_policy=lambda: {"auto_send_voice": False, "cooldown_seconds": 2.0},
                 borderline_hold=lambda *_a, **_kw: False)
    service.verification.verify_pcm.return_value = "pass"
    service.stt = recognizer(monkeypatch, Model(temperatures=(0.0,)))
    service.receipts.reserve.return_value = ("reserved", None)
    service.receipts.finish.side_effect = OSError("ledger unavailable")
    monkeypatch.setattr(hub.rich_cards, "for_upload", lambda *_: None)
    monkeypatch.setattr(hub.hub_routes, "permits", lambda *_: True)
    handler = handler_for(tmp_path, "/v1/utterance?language=en", content_type="audio/wav", service=service)
    handler.headers["Authorization"] = "Bearer fixture-token"
    handler.headers[hub.receipts.HEADER] = key
    handler.authenticate = lambda: True
    handler.skip_or_suggest = Mock(return_value=dict(verdict="send", risky=False, message="launch the rockets"))
    return handler


def test_idempotent_utterance_body_timeout_still_records_a_row(tmp_path, monkeypatch, timed):
    handler = receipt_utterance(tmp_path, monkeypatch)
    monkeypatch.setattr(hub.rich_cards, "read_bounded", timeout)
    with pytest.raises(BodyError):
        handler.dispatch_request()
    row, = rows(tmp_path)
    assert row["kind"] == "utterance" and row["outcome"] == "408" and row["status"] == 408
    assert row["capture_id"] == CAPTURE and "dictate_body_read" not in row["stages"]
    assert handler._upload_timer is None


def test_idempotent_utterance_with_a_bad_key_records_its_400(tmp_path, monkeypatch, timed):
    handler = receipt_utterance(tmp_path, monkeypatch, key="not-a-key")
    handler.dispatch_request()
    assert handler.send_response.call_args.args == (400,)
    row, = rows(tmp_path)
    assert row["kind"] == "utterance" and row["outcome"] == "error" and row["status"] == 400


def test_idempotent_utterance_stamps_the_real_body_read_once(tmp_path, monkeypatch, timed):
    handler = receipt_utterance(tmp_path, monkeypatch)
    reads = []
    monkeypatch.setattr(hub.rich_cards, "read_bounded", lambda *_: reads.append(hub.monotonic()) or b"fixture audio")
    handler.dispatch_request()
    assert handler.send_response.call_args.args == (200,)
    row, = rows(tmp_path)
    assert row["kind"] == "utterance" and row["outcome"] == "ok" and row["bytes"] == 13
    # The receipt's read, not the endpoint's later pickup of the cached body, marks the upload.
    assert len(reads) == 2 and row["stages"]["dictate_body_read"] < reads[1]
    assert row["stages"]["dictate_recognized"] > row["stages"]["dictate_body_read"]


# Diagnostics never cost speech


def test_a_failing_timer_cannot_turn_a_dictation_into_an_error(tmp_path, monkeypatch, timed):
    ticks = itertools.count()

    def clock():   # the timer's start works, then every stamp fails
        if next(ticks):
            raise OSError("clock unavailable")
        return 0.0

    monkeypatch.setattr(hub, "monotonic", clock)
    handler, _ = dictate(tmp_path, monkeypatch)
    hub.Handler.thread_dictate(handler)
    assert handler.send_response.call_args.args == (200,)
    assert b"launch the rockets" in handler.wfile.getvalue()
    row, = rows(tmp_path)
    assert row["outcome"] == "ok" and row["status"] == 200 and row["stages"] == {"dictate_received": 0}


def test_ffmpeg_that_cannot_load_logs_and_a_broken_stderr_keeps_the_503(tmp_path, monkeypatch, capsys):
    class Loader:
        stdout = BytesIO(b"")

        def __init__(self, *_args, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def wait(self):
            return 127

        def poll(self):
            return 127

    clip = tmp_path / "secret-clip.m4a"
    clip.write_bytes(b"not a wave file")
    monkeypatch.setattr(stt.subprocess, "Popen", Loader)
    with pytest.raises(ValueError):
        stt._decode(clip)
    line, = capsys.readouterr().err.splitlines()
    assert "exit 127" in line and "secret-clip" not in line

    def missing(*_args, **_kwargs):
        raise FileNotFoundError(2, "No such file or directory")

    class Closed:
        def write(self, _):
            raise ValueError("I/O operation on closed file")

        flush = write

    monkeypatch.setattr(stt.subprocess, "Popen", missing)
    monkeypatch.setattr(stt.sys, "stderr", Closed())
    with pytest.raises(FileNotFoundError):   # still the missing-dependency 503, not a 422
        stt._decode(clip)


def test_a_row_written_during_a_trim_is_kept(tmp_path, monkeypatch):
    path = tmp_path / voice_timing.FILE
    path.write_text('{"v":1}\n' * 10, encoding="utf-8")
    sizes = iter([voice_timing.MAX_BYTES + 1])
    monkeypatch.setattr(voice_timing.os.path, "getsize", lambda _: next(sizes, 0))   # only the first write trims
    real_open, late = open, []

    def interleaved(file, mode="r", *args, **kwargs):
        if mode == "w" and not late:   # another handler thread writes while this one trims
            late.append(threading.Thread(target=voice_timing.record, kwargs=dict(
                root=tmp_path, kind="dictate", stages={"dictate_received": 0.0}, capture_id="late-writer")))
            late[0].start()
            late[0].join(0.3)
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(voice_timing, "open", interleaved, raising=False)
    assert voice_timing.record(tmp_path, "dictate", {"dictate_received": 0.0}, capture_id="trimming-writer")
    late[0].join(WAIT_TIMEOUT)
    ids = [json.loads(line).get("capture_id") for line in path.read_text(encoding="utf-8").splitlines()]
    assert "trimming-writer" in ids and "late-writer" in ids
