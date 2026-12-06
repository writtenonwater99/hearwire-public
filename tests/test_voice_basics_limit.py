import io
from types import SimpleNamespace
import wave
from unittest.mock import Mock

import pytest

from desktop.windows.backend import RemoteBackend
from desktop.windows.capture import FRAME_BYTES, FRAME_SAMPLES
from desktop.windows.talk import MAX_CAPTURE_FRAMES
from test_windows_talk import FakeDesk, hybrid_app


@pytest.mark.parametrize("mode", ["push", "tap"])
def test_at_limit_keeps_bounded_audio_and_requires_explicit_send(mode):
    desk = FakeDesk()
    captured = []
    original_upload = desk.utterance

    def upload(wav, *args, **kwargs):
        with wave.open(io.BytesIO(wav), "rb") as audio:
            captured.append(audio.getnframes())
        return original_upload(wav, *args, **kwargs)

    desk.utterance = upload
    if mode == "tap":
        # Tap takes are hands-free: the speaker keeps talking, so the silence detector never ends it.
        desk.talk.vad = lambda: SimpleNamespace(started=True, finished=False, frames=[],
                                                suppress_cue=lambda _n: None, feed=lambda _f: None)
    desk.tick(0)
    desk.talk._begin_manual(mode, 0)
    held = mode == "push"
    desk.talk.previous_held = held
    desk.tick(.1, held)
    desk.tick(25, held)
    desk.tick(26, held)
    assert desk.talk.capture.limit_warned
    assert sum(row[0] == "notice" and "ends in" in row[1] for row in desk.log) == 1
    desk.drain = lambda: [bytes(FRAME_BYTES)] * 950
    desk.tick(30, held)
    desk.tick(33)
    assert captured == [30 * 16000 // FRAME_SAMPLES * FRAME_SAMPLES]
    result, automatic = desk.current_echo
    assert result["incomplete"] is True and not automatic
    desk.talk.send(confirmed=False)
    assert not any(row[0] == "tell" for row in desk.log)
    desk.talk.send()
    assert desk.confirmed is True


def test_cancel_after_warning_discards_capture():
    desk = FakeDesk()
    desk.tick(0)
    desk.tick(1, True)
    desk.tick(26, True)
    assert desk.talk.capture.limit_warned
    desk.talk.cancel()
    desk.tick(31, True)
    assert not any(row[0] == "utterance" for row in desk.log)


@pytest.mark.parametrize("by_samples", [True, False])
def test_reply_window_limit_keeps_bounded_draft_for_explicit_send(by_samples):
    desk = FakeDesk(consent=True)
    captured = []
    original_upload = desk.utterance

    def upload(wav, *args, **kwargs):
        with wave.open(io.BytesIO(wav), "rb") as audio:
            captured.append(audio.getnframes())
        return original_upload(wav, *args, **kwargs)

    desk.utterance = upload
    desk.tick(0)
    desk.window()
    desk.tick(.1)
    desk.tick(.5)
    vad = desk.talk.capture.vad

    def feed(frame):
        vad.started = True
        vad.frames.append(frame)

    vad.feed = feed
    desk.tick(.6)
    if by_samples:
        desk.drain = lambda: [bytes(FRAME_BYTES)] * (MAX_CAPTURE_FRAMES + 10)
    desk.tick(.7 if by_samples else 31)
    assert captured == [(MAX_CAPTURE_FRAMES if by_samples else 3) * FRAME_SAMPLES]
    result, automatic = desk.current_echo
    assert result["incomplete"] is True and not automatic
    desk.tick(35)
    assert not any(row[0] == "tell" for row in desk.log)
    desk.talk.send()
    assert desk.confirmed is True


def test_partial_card_reply_releases_claim_and_shows_notice_when_tray_is_closed(monkeypatch):
    desk = FakeDesk(consent=True)
    app = hybrid_app(desk, monkeypatch)
    app.tray.popup = None
    app.return_to_hidden = True
    app.notice = Mock()
    backend = RemoteBackend("http://127.0.0.1:3790", "fixture")
    backend.claim = Mock(return_value=dict(desk.target, upload_within_s=60, card="a" * 32))
    backend.listening = Mock()
    backend.cancel_claim = Mock()
    backend.utterance = Mock()
    desk.talk.backend = backend
    desk.talk.upload_notice = app.upload_notice
    desk.tick(0)
    desk.window()
    desk.tick(.1)
    desk.tick(.5)
    vad = desk.talk.capture.vad
    vad.started = True
    vad.feed = vad.frames.append
    desk.tick(.6)
    desk.tick(31)
    backend.cancel_claim.assert_called_once_with("window")
    backend.utterance.assert_not_called()
    app.notice.assert_called_once_with(
        "The recording reached the limit. Answer the question from its card.", show=True)
    assert app.return_to_hidden is False
