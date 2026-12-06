"""Synthetic PCM only. No microphone, live state, Whisper, or network."""
from concurrent.futures import Future
import hashlib
import io
import json
import socket
import tarfile
import time
from types import SimpleNamespace
import wave

import numpy as np
import pytest

import catalog
from desktop.windows.backend import LocalBackend
from desktop.windows.talk import Talk
import hub_store
import wake
import wake_cli
import wake_model

BEFORE = b"\xff\x7f" * 512
KEYWORD = b"\x17\x42" * 512
COMMAND = b"\x31\x18" * 512


class Inline:
    def submit(self, fn, *args):
        result = Future()
        try:
            result.set_result(fn(*args))
        except Exception as exc:
            result.set_exception(exc)
        return result


class Mic:
    def __init__(self):
        self.frames = []
        self.discarded = []
        self.closed = False

    def drain(self):
        got, self.frames = self.frames, []
        return got

    def discard(self, flag):
        self.discarded.append(flag)
        self.frames.clear()

    def close(self):
        self.frames.clear()
        self.closed = True


class Detector:
    def reset(self):
        pass

    def feed(self, frame):
        return ("hey_bella", []) if frame == KEYWORD else None


class Vad:
    def __init__(self):
        self.frames = []
        self.started = self.finished = False

    def feed(self, frame):
        self.frames.append(frame)
        self.started = True
        self.finished = len(self.frames) == 3


def test_pre_detection_ring_is_bounded_and_only_post_cue_frames_leave_capture(tmp_path):
    now = 0
    cues = []
    capture = wake.Capture(Detector(), wake.Options(), vad=Vad, cue=lambda: cues.append("cue"), clock=lambda: now)
    mic = Mic()
    now = 1
    for _ in range(200):
        mic.frames = [BEFORE]
        assert capture.poll(mic) is None
    assert capture.vad is None and not cues and not list(tmp_path.iterdir())
    assert len(capture.ring) == 64
    mic.frames = [KEYWORD, BEFORE]
    assert capture.poll(mic) is None and capture.detected
    assert capture.phrase == BEFORE * 63 + KEYWORD
    assert not capture.ring
    mic.discard(True)
    capture.preparing = Inline().submit(capture.prepare)
    capture.begin(mic)
    assert cues == ["cue"]
    assert mic.discarded == [True, False]
    mic.frames = [BEFORE]
    assert capture.poll(mic) is None  # ignore the cue's acoustic tail
    now = 2
    mic.frames = [COMMAND] * 3
    result = capture.poll(mic)
    assert result.frames == [COMMAND] * 3
    assert result.phrase.endswith(KEYWORD)


def test_monitor_never_opens_when_off_or_busy_and_closes_on_revocation(tmp_path, monkeypatch):
    events = []
    mic = Mic()
    monkeypatch.setattr(wake, "Spotter", lambda *args: events.append("model") or Detector())
    monitor = wake.Monitor(tmp_path, wake.Options(), Inline(), events.append,
                           microphone=lambda _: events.append("mic") or mic)
    assert monitor.tick(lambda: True) is None
    assert not events and not wake.status(tmp_path, tmp_path)["mic_open"]
    wake.save_grant(tmp_path, True)
    assert monitor.tick(lambda: False) is None and not events
    assert monitor.tick(lambda: True) is None and events == ["model", "mic"]
    assert wake.status(tmp_path, tmp_path)["mic_open"]
    wake.save_grant(tmp_path, False)
    report = wake.status(tmp_path, tmp_path)
    assert report["mic_open"] and not report["enabled"]
    monitor.tick(lambda: True)
    assert mic.closed and "microphone closed" in wake.status(tmp_path, tmp_path)["detail"]


def test_monitor_drops_a_detection_if_bella_starts_before_the_cue(tmp_path, monkeypatch):
    mic = Mic()
    monkeypatch.setattr(wake, "Spotter", lambda *args: Detector())
    wake.save_grant(tmp_path, True)
    monitor = wake.Monitor(tmp_path, wake.Options(), Inline(), pytest.fail, microphone=lambda _: mic)
    monitor.tick(lambda: True)
    monitor.capture.guard = 0
    mic.frames = [KEYWORD]
    idle_then_speaking = iter((True, False))
    assert monitor.tick(lambda: next(idle_then_speaking)) is None
    assert mic.closed and not mic.discarded


def test_status_does_not_report_a_dead_process_mic(tmp_path):
    wake.save_grant(tmp_path, True)
    (wake.directory(tmp_path) / "status.json").write_text(json.dumps(dict(mic_open=True, grant=wake.grant(tmp_path))))
    report = wake.status(tmp_path, tmp_path)
    assert report["enabled"] and not report["mic_open"]
    assert "anyone in the room" in report["voice"]


def test_off_cancels_an_enable_waiting_for_download(tmp_path):
    request = wake.request_grant(tmp_path)
    wake.save_grant(tmp_path, False)
    assert not wake.save_grant(tmp_path, True, expected=request)
    assert wake.grant(tmp_path) is None


def test_downsampling_stereo_44100_keeps_frame_boundaries():
    rate = 44100
    adapter = wake.FrameAdapter(rate, 2)
    blocksize = wake.input_format(rate)
    raw = np.tile(np.array([2000, 6000], dtype="<i2"), blocksize)
    frames = [frame for _ in range(16) for frame in adapter.feed(raw.tobytes())]
    assert len(frames) == 15 and not adapter.carry
    assert all(len(frame) == 1024 for frame in frames)
    assert abs(np.mean(np.frombuffer(b"".join(frames), "<i2")) - 4000) < 1


def test_no_wake_setting_can_be_inherited_from_remote_catalog(tmp_path, monkeypatch):
    monkeypatch.setattr(catalog, "__file__", str(tmp_path / "core" / "catalog.py"))
    monkeypatch.setattr(catalog.t3_adapter, "catalog", lambda *args, **kwargs: ([], []))
    monkeypatch.setattr(catalog.t3_adapter, "discover", lambda *args: None)
    base = {"catalog_probe_ollama": False, "wake_word": True}
    assert catalog.build(base)["wake_word"] is False
    wake.save_grant(tmp_path, True)
    assert catalog.build({"catalog_probe_ollama": False, "wake_word": False})["wake_word"] is True


def test_download_announces_before_verified_fetch_and_only_publishes_pinned_members(tmp_path, monkeypatch):
    data = b"small pinned test weights"
    allowed = next(iter(wake_model.FILES))
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:bz2") as f:
        for name in (f"{wake_model.MODEL}/{allowed}", "../../unexpected"):
            member = tarfile.TarInfo(name)
            member.size = len(data)
            f.addfile(member, io.BytesIO(data))
    contents = archive.getvalue()
    digest = hashlib.sha256(contents).hexdigest()
    monkeypatch.setattr(wake_model, "SIZE", len(contents))
    monkeypatch.setattr(wake_model, "SHA256", digest)
    monkeypatch.setattr(wake_model, "FILES", {allowed: (len(data), hashlib.sha256(data).hexdigest())})
    events = []

    def download(url, path, **pin):
        assert url.startswith("https://") and events[-1].startswith("Wake model download:")
        assert pin == dict(size=len(contents), max_bytes=len(contents), sha256=digest)
        wake_model.verified_download.publish(io.BytesIO(contents), path, **pin)
        events.append("verified fetch")

    monkeypatch.setattr(wake_model.verified_download, "download", download)
    model = tmp_path / "model"
    wake_model.install(model, events.append)
    assert list(model.iterdir()) == [model / allowed]
    assert (model / allowed).read_bytes() == data
    assert not (tmp_path / "unexpected").exists()
    wake_model.install(model, pytest.fail)
    assert len(events) == 2


@pytest.fixture
def local(tmp_path, monkeypatch):
    talk_root = tmp_path / "talk"
    hub_store.initialize(talk_root)
    backend = LocalBackend(talk_root, "pc", None, None)
    session = dict(origin="pc", thread="abc", title="Work", t3=True, at=time.time())
    monkeypatch.setattr(backend, "_live", lambda: [session])
    monkeypatch.setattr(socket, "socket", lambda *args, **kwargs: pytest.fail("wake opened a socket"))
    monkeypatch.setattr(socket, "create_connection", lambda *args, **kwargs: pytest.fail("wake made a network call"))
    return tmp_path, backend


@pytest.mark.parametrize("verdicts,expected", [(("pass", "pass"), "pass"), (("pass", "borderline"), "borderline"),
                                               (("reject", "pass"), "reject"), (("pass", "off"), "reject")])
def test_local_verifier_checks_both_clips_and_only_command_reaches_stt_and_audit(local, verdicts, expected):
    root, backend = local
    checked = []
    decoded = []

    def verify(audio):
        checked.append(audio.copy())
        return verdicts[len(checked) - 1]

    def decode(audio, names):
        decoded.append(audio.copy())
        assert names == ["Work"]
        return "Check the Work project for failing tests.", "en", False

    verifier = SimpleNamespace(status=lambda: {"enrolled": True}, verify_pcm=verify)
    processor = wake_cli.Processor(root, backend, wake.Options(),
                                   verifier=verifier, decoder=SimpleNamespace(transcribe_for_review=decode))
    result = processor.process("grant", wake.Utterance(BEFORE + KEYWORD, [COMMAND] * 3), lambda: True)
    assert len(checked) == 2 and len(checked[0]) == 1024 and len(checked[1]) == 1536
    assert result["verification"] == expected
    if expected == "reject":
        assert not decoded and not result["transcript"]
    else:
        assert len(decoded) == 1 and np.array_equal(decoded[0], checked[1])
        assert result["risky"] is (expected == "borderline")
    audit = json.loads((backend.root / "talkback.jsonl").read_text(encoding="utf8"))
    assert audit["mic"] == "pc" and audit["transcript"] == result["transcript"]
    assert audit["verification"] == expected and not list(root.rglob("*.wav"))


def test_spoken_stop_only_disarms_its_own_consent_generation(local):
    root, backend = local
    wake.save_grant(root, True)
    old = wake.grant(root)
    wake.save_grant(root, True)
    token = wake.grant(root)
    verifier = SimpleNamespace(status=lambda: {"enrolled": False})
    decoder = SimpleNamespace(transcribe_for_review=lambda *args: ("Stop listening.", "en", False))
    processor = wake_cli.Processor(root, backend, wake.Options(), verifier=verifier, decoder=decoder)
    clip = wake.Utterance(KEYWORD, [COMMAND] * 3)
    assert not processor.process(old, clip, lambda: True)
    assert wake.grant(root) == token
    assert not processor.process(token, clip, lambda: True)
    assert not wake.grant(root) and not (backend.root / "talkback.jsonl").exists()


def test_keep_audio_opt_in_writes_only_command_pcm(local, monkeypatch):
    import listener

    root, backend = local
    monkeypatch.setattr(listener, "cfg", lambda: dict(listener.DEFAULTS, keep_audio=True))
    verifier = SimpleNamespace(status=lambda: {"enrolled": False})
    decoder = SimpleNamespace(transcribe_for_review=lambda *args: ("Check the latest build.", "en", True))
    processor = wake_cli.Processor(root, backend, wake.Options(), verifier=verifier, decoder=decoder)
    result = processor.process("grant", wake.Utterance(BEFORE + KEYWORD, [COMMAND] * 3), lambda: True)
    assert result["risky"] is True
    path, = (root / "inbox" / "audio").glob("*.wav")
    with wave.open(str(path), "rb") as audio:
        assert audio.readframes(2000) == COMMAND * 3


@pytest.mark.parametrize("logprob,no_speech,uncertain", [(-0.2, 0.1, False), (-1.1, 0.1, True), (-0.2, 0.7, True)])
def test_whisper_review_checks_recognition_scores(monkeypatch, logprob, no_speech, uncertain):
    from stt import SpeechToText

    decoder = SpeechToText()
    segments = [SimpleNamespace(text=" Check the build. ", avg_logprob=logprob, no_speech_prob=no_speech)]
    engine = SimpleNamespace(transcribe=lambda *args, **kwargs: (iter(segments), None))
    monkeypatch.setattr(decoder, "_load_locked", lambda _: engine)
    audio = np.zeros(512, dtype=np.float32)
    assert decoder.transcribe_for_review(audio) == ("Check the build.", "en", uncertain)
    assert decoder.transcribe_pcm(audio) == ("Check the build.", "en")


def test_risky_wake_is_draft_only_and_disabling_cancels_delivery():
    now = 0
    active = True
    sent = []
    echoes = []
    target = dict(origin="pc", thread="abc", label="Work", route="t3", via="voice")
    backend = SimpleNamespace(tell=lambda *args, **kwargs: sent.append((args, kwargs)) or {"status": "queued"})
    desk = Talk(backend, device="pc", speaker_status=lambda: (True, False), notice=lambda _: None,
                echo=lambda result, auto=False: echoes.append((result, auto)), recording=pytest.fail,
                clock=lambda: now, executor=Inline())
    result = dict(verdict="send", candidates=[target], message="Approve the command.", risky=True, verification="off")
    desk.tick(False)
    desk.offer_wake(lambda allowed: result if allowed() else {}, lambda: active)
    desk.tick(False)
    assert echoes[-1] == (result, False)
    now = 4
    desk.tick(False)
    assert desk.draft and not sent
    desk.send(confirmed=True)
    assert not sent
    desk.send(0, confirmed=True)
    assert sent[-1][1] == {"confirmed": True}
    desk.tick(False)
    desk.offer_wake(lambda allowed: result if allowed() else {}, lambda: active)
    desk.tick(False)
    active = False
    desk.send(0, confirmed=True)
    assert len(sent) == 1 and desk.draft is None


def test_borderline_wake_holds_later_drafts_for_sixty_seconds():
    now = 0
    echoes = []
    target = dict(origin="pc", thread="abc", label="Work", route="t3", via="voice")
    desk = Talk(None, device="pc", speaker_status=lambda: (True, False), notice=lambda _: None,
                echo=lambda result, auto=False: echoes.append((result, auto)), recording=pytest.fail,
                clock=lambda: now, executor=Inline())
    safe = dict(verdict="send", candidates=[target], message="Check the build.", risky=False,
                verification="pass", owner_enrolled=True, auto_send_voice=True)
    desk.tick(False)
    for when, result, automatic in ((0, dict(safe, verification="borderline"), False),
                                    (10, safe, False), (61, safe, True)):
        now = when
        desk.offer_wake(lambda active: result, lambda: True)
        desk.tick(False)
        assert echoes[-1] == (result, automatic)
        desk.cancel()


def test_hub_selected_other_device_or_explicit_speech_blocks_capture():
    assert wake_cli.speaking_elsewhere({"speaker": "mac"}, "pc")
    assert wake_cli.speaking_elsewhere({"speaker": "pc", "speaking": {"active": True}}, "pc")
    assert wake_cli.speaking_elsewhere({"speaker": "pc", "muted": True}, "pc")
    assert not wake_cli.speaking_elsewhere({"speaker": "pc"}, "pc")
