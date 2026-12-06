"""Offline STT lifetime and Windows/hub voice cooldown regressions."""
import json
import sys
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock
import time
import weakref

import numpy as np
import pytest

import hub
import hub_store as store
import listener
import stt
from desktop.windows.backend import RemoteBackend
from desktop.windows.capture import FRAME_BYTES, ReplyVAD
from suite_support import WAIT_TIMEOUT
from test_delivery_receipts import DESK, delivery, request, running
from test_windows_talk import FakeDesk


@pytest.mark.parametrize("device", ["auto", "cuda"])
def test_cuda_probe_falls_back_once_even_after_eviction(tmp_path, monkeypatch, device):
    devices, probes = [], []
    (tmp_path / "tokenizer.json").touch()

    def create(_model, *, device, compute_type, local_files_only):
        assert local_files_only
        devices.append((device, compute_type))

        def transcribe(audio, **_):
            if device == "cuda":
                probes.append(len(audio))
                raise RuntimeError("Library cublas64_12.dll is not found or cannot be loaded")
            yield SimpleNamespace(text="Check tests")

        return SimpleNamespace(transcribe=lambda audio, **kw: (transcribe(audio, **kw), None))

    monkeypatch.setitem(sys.modules, "ctranslate2", SimpleNamespace(get_cuda_device_count=lambda: 1))
    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=create))
    service = stt.SpeechToText(str(tmp_path), device=device, idle_unload_s=0)
    for _ in range(2):
        assert service.transcribe_pcm(np.zeros(1600)) == ("Check tests", "en")
        assert not service._models
    assert devices == [("cuda", "float16"), ("cpu", "int8"), ("cpu", "int8")]
    assert probes == [1600]


def test_idle_evicts_weights_once_and_ignores_cancelled_timer(monkeypatch):
    scheduled = []

    class Timer:
        def __init__(self, seconds, callback):
            self.seconds, self.callback, self.cancelled = seconds, callback, False

        def start(self):
            scheduled.append(self)

        def cancel(self):
            self.cancelled = True

    class Model:
        def transcribe(self, _audio, **_):
            return iter([SimpleNamespace(text="Ready")]), None

    def load(_folder, _language):
        nonlocal weights
        model = Model()
        weights = weakref.ref(model)
        return model

    weights = None
    service = stt.SpeechToText()
    monkeypatch.setattr(stt.threading, "Timer", Timer)
    monkeypatch.setattr(hub.speech_input, "model_path", lambda *_: None)
    monkeypatch.setattr(service, "_load_model", load)
    service.prewarm()
    signal = np.zeros(1600)
    service.transcribe_pcm(signal)
    first, last = scheduled
    assert first.cancelled and last.seconds == 300 and last.daemon
    first.callback()
    assert weights() is not None
    last.callback()
    assert weights() is None and service._timer is None
    service.transcribe_pcm(signal)
    service.set_idle_unload(0)
    assert weights() is None and scheduled[-1].cancelled
    assert service.transcribe_partial_pcm(signal) is None


def test_stt_hints_and_policy_are_scoped(delivery, monkeypatch):
    delivery.verification.status.return_value = {"enrolled": False}
    delivery.auto_send_voice = True
    delivery.voice_cooldown_seconds = 1.8
    own = [dict(origin="desk", thread=f"t-{i}", title=f"Work {i}", agent="codex", t3=True,
                at=time.time() - i) for i in range(13)]
    foreign = dict(origin="elsewhere", thread="private", title="Hidden", at=time.time())
    store.write(delivery.root / "sessions.jsonl", "\n".join(map(json.dumps, [*own, foreign])) + "\n")
    monkeypatch.setattr(hub.router_language, "read_heard_as", lambda: {"codecs": "Codex"})
    with running(delivery) as server:
        assert request(server, "GET", "/v1/stt-hints", token="invalid")[0] == 401
        status, result = request(server, "GET", "/v1/stt-hints", token=DESK)
        assert status == 200
        assert result == dict(names=[f"Work {i}" for i in range(12)], heard_as={"codecs": "Codex"},
                              language="en", verification_enabled=False, auto_send_voice=True,
                              cooldown_seconds=1.8)
        for path in ("/v1/state", "/v1/sessions"):
            _, policy = request(server, "GET", path, token=DESK)
            assert policy["auto_send_voice"] is True
            assert policy["voice_cooldown_seconds"] == 1.8
        delivery.verification.status.return_value = {"enrolled": True}
        assert request(server, "GET", "/v1/stt-hints", token=DESK)[1]["verification_enabled"] is True
        assert request(server, "POST", "/v1/route", {"text": "Check tests", "via": "voice"},
                       token=DESK)[1]["code"] == "verification_required"


def test_thread_message_auto_send_gates_and_delivered_ack(delivery, monkeypatch):
    send = Mock(return_value={"status": "delivered", "id": "sample"})
    monkeypatch.setattr(store, "talk", send)
    path = "/v1/thread/message"
    msg = dict(origin="desk", thread="target", text="Check the tests", via="voice", confirmed=False)
    with running(delivery) as server:
        assert request(server, "POST", path, msg, token=DESK)[0] == 409
        delivery.auto_send_voice = True
        for refused in (dict(msg, uncertain=True), dict(msg, text="delete everything"), dict(msg, via="text")):
            assert request(server, "POST", path, refused, token=DESK)[0] == 409
        send.assert_not_called()
        status, result = request(server, "POST", path, msg, token=DESK)
        assert status == 200 and result["ack"] == "sent"
        send.return_value = {"status": "queued", "id": "sample", "detail": "Queued."}
        status, result = request(server, "POST", "/v1/tell", msg, token=DESK)
        assert status == 200 and result["ack"] == "queued"
        assert send.call_count == 2


@pytest.mark.parametrize("dictation", [False, True])
def test_silero_tap_or_dictation_stops_after_speech_and_1150ms_silence(monkeypatch, dictation):
    class FrameVad:
        def __init__(self, _threshold):
            pass

        def prob(self, samples):
            return 1 if samples[0] else 0

    monkeypatch.setattr(listener, "Vad", FrameVad)
    desk = FakeDesk()
    desk.talk.vad = ReplyVAD
    desk.dictate = Mock(return_value=dict(transcript="Check tests", verification="off", language="en", uncertain=False,
                                         auto_send_voice=True, risky=False, tripwire_risky=False))
    queue = []
    desk.drain = lambda: [queue.pop(0)] if queue else []
    if dictation:
        assert desk.talk.dictate("pc", "thread", desk.target)
    else:
        desk.talk.tap()
    quiet, voiced = bytes(FRAME_BYTES), bytes([255]) * FRAME_BYTES
    for time_step, frame in enumerate([quiet] * 40 + [voiced] * 7 + [quiet] * 35, start=1):
        queue.append(frame)
        desk.tick(time_step * .032)
        assert desk.talk.capture is not None
    queue.append(quiet)
    desk.tick(time_step * .032 + .032)
    assert desk.talk.capture is None and desk.talk.draft is not None
    assert desk.talk.draft[3] is not None


def test_mic_opens_while_hold_check_is_pending_and_upload_waits():
    desk = FakeDesk()
    entered, release = Event(), Event()

    def holding(on):
        if on:
            entered.set()
            assert release.wait(WAIT_TIMEOUT)

    desk.listening = holding
    from desktop.windows.talk import Talk
    talk = Talk(desk, device="pc", speaker_status=lambda: (True, False), notice=Mock(), echo=Mock(),
                recording=Mock(), mic=desk.mic, vad=lambda: None)
    try:
        talk.tap()
        assert entered.wait(WAIT_TIMEOUT)
        assert ("open",) in desk.log and talk.capture is not None
        talk.tap()
        assert talk.capture is None and talk.pending is not None
        assert not any(row[0] == "utterance" for row in desk.log)
        release.set()
        talk.pending[0].result(WAIT_TIMEOUT)
        assert any(row[0] == "utterance" for row in desk.log)
    finally:
        release.set()
        talk.close()


@pytest.mark.parametrize("change", [{}, {"risky": True}, {"uncertain": True},
                                   {"verification": "borderline"}, {"auto_send_voice": False}])
def test_thread_countdown_and_ack(change):
    desk = FakeDesk()
    backend = RemoteBackend("http://127.0.0.1:1", "fixture")
    backend.voice_hints = Mock(return_value=None)
    backend.listening = Mock()
    backend.dictate = Mock(return_value=dict(dict(transcript="Check tests", verification="off", language="en", uncertain=False,
                                                  auto_send_voice=True, risky=False, tripwire_risky=False,
                                                  cooldown_seconds=1.6), **change))
    backend.send_dictation = Mock(return_value={"id": "sent-1", "target": "Work", "status": "delivered", "ack": "sent"})
    desk.talk.backend = backend
    assert desk.talk.dictate("pc", "thread", desk.target)
    desk.talk.tap()
    assert bool(desk.talk.draft[3]) is not bool(change)
    desk.tick(1.59)
    backend.send_dictation.assert_not_called()
    desk.tick(1.6)
    if change:
        backend.send_dictation.assert_not_called()
        assert ("cue", None) not in desk.log
    else:
        backend.send_dictation.assert_called_once()
        assert backend.send_dictation.call_args.kwargs["confirmed"] is False
        assert ("cue", None) in desk.log


def test_thread_cooldown_can_append_pause_and_cancel():
    desk = FakeDesk()
    desk.dictate = Mock(side_effect=[
        dict(transcript=text, verification="off", language="en", auto_send_voice=True, uncertain=False,
             risky=False, tripwire_risky=False)
        for text in ("Review the tests", "and summarize the failures")])
    assert desk.talk.dictate("pc", "thread", desk.target)
    desk.talk.tap()
    assert desk.talk.draft[3] == 2
    desk.time = 1
    assert desk.talk.dictate("pc", "thread", desk.target)
    desk.talk.tap()
    assert desk.talk.draft[0]["message"] == "Review the tests and summarize the failures"
    assert desk.talk.pause_auto_send()
    assert desk.talk.edit_draft("Review only the failures")
    desk.tick(5)
    desk.talk.cancel()
    desk.tick(10)
    assert desk.talk.draft is None
    assert not any(row[0] == "tell" for row in desk.log)


def test_local_transcription_applies_hub_hints_and_skips_upload(delivery, monkeypatch):
    delivery.verification.status.return_value = {"enrolled": False}
    delivery.auto_send_voice = True
    monkeypatch.setattr(hub.router_language, "read_heard_as", lambda: {"codecs": "Codex"})
    from desktop.windows.backend import RequestCancellation

    with running(delivery) as server:
        backend = RemoteBackend(f"http://127.0.0.1:{server.server_port}", DESK)
        decoder = Mock()
        decoder.transcribe_for_review.return_value = ("Check Codex", "en", False)
        monkeypatch.setattr(backend, "_voice_decoder", lambda: decoder)
        clip = bytes(FRAME_BYTES)
        data = backend.recognize_voice(clip, cancellation=RequestCancellation(), dictation=("desk", "target"))
        assert data["transcript"] == "Check Codex" and data["auto_send_voice"] is True
        args, options = decoder.transcribe_for_review.call_args
        assert args[0].shape == (512,) and args[2] == "en"
        assert options == dict(corrections={"codecs": "Codex"}, wait=False)
        assert backend.recognize_voice(clip, cancellation=RequestCancellation())["transcript"] == "Check Codex"
        delivery.verification.status.return_value = {"enrolled": True}
        assert backend.recognize_voice(clip, cancellation=RequestCancellation()) is None
        assert decoder.transcribe_for_review.call_count == 2


def test_partial_decode_is_bounded_and_never_holds_finalization_waiting():
    started, release = Event(), Event()
    calls = []

    def transcribe(audio, **options):
        calls.append((len(audio), options))
        started.set()
        assert release.wait(WAIT_TIMEOUT)
        return iter([SimpleNamespace(text="Check tests")]), None

    from concurrent.futures import ThreadPoolExecutor

    service = stt.SpeechToText()
    service._models["en"] = SimpleNamespace(transcribe=transcribe)
    with ThreadPoolExecutor(1) as pool:
        partial = pool.submit(service.transcribe_partial_pcm, np.zeros(8 * stt.RATE))
        try:
            assert started.wait(WAIT_TIMEOUT)
            assert service.transcribe_for_review(np.zeros(stt.RATE), wait=False) is None
            assert service.transcribe_partial_pcm(np.zeros(stt.RATE)) is None
        finally:
            release.set()
        assert partial.result(WAIT_TIMEOUT) == "Check tests"
    assert len(calls) == 1
    samples, options = calls[0]
    assert samples == 5 * stt.RATE
    assert options["beam_size"] == 1 and not options["vad_filter"]
    service.unload()


def test_visible_normal_review_allows_either_foreground():
    from test_windows_shortcut import evidence

    review, _ = evidence()
    review.shell.get_style.return_value = 0
    for foreground in (10, 20):
        review.shell.active_window.return_value = foreground
        assert review.blocker(10, require_passive=False) is None
        assert review.blocker(10) is not None
    review.unobstructed.return_value = False
    assert review.blocker(10, require_passive=False) == "occlusion"
