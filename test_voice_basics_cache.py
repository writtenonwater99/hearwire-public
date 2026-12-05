from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest.mock import Mock

import pytest

import listener
import speaker_verification
import stt
import wake_cli
from desktop.windows.backend import BackendError, LocalBackend
from desktop.windows.capture import FRAME_BYTES, pcm_wav
from suite_support import WAIT_TIMEOUT


def test_local_recognizer_and_verifier_reuse_during_overlapping_requests(monkeypatch, tmp_path):
    local = LocalBackend(tmp_path, "pc", None, None)
    settings = {}
    monkeypatch.setattr(LocalBackend, "push_enabled", True)
    monkeypatch.setattr(local, "_live", lambda: [])
    monkeypatch.setattr(listener, "cfg", lambda: dict(settings))
    monkeypatch.setattr(wake_cli, "profile_root", lambda: tmp_path)
    verifier = Mock()
    verifier.verify_pcm.return_value = "off"
    verifier_factory = Mock(return_value=verifier)
    monkeypatch.setattr(speaker_verification, "SpeakerVerification", verifier_factory)
    overlapping = Barrier(2, timeout=WAIT_TIMEOUT)

    def recognize(*args):
        overlapping.wait()
        return "Check the build", "en", False

    decoder = Mock()
    decoder.transcribe_for_review.side_effect = recognize
    decoder_factory = Mock(return_value=decoder)
    monkeypatch.setattr(stt, "SpeechToText", decoder_factory)
    wav = pcm_wav([bytes(FRAME_BYTES)])
    assert not decoder_factory.called and not verifier_factory.called

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert len(list(pool.map(local.utterance, [wav, wav]))) == 2
    decoder_factory.assert_called_once()
    # model, language, detection; the decoding options (temperature, device, ...) are keyword-only
    assert decoder_factory.call_args.args == ("small.en", "en", False)
    verifier_factory.assert_called_once_with(tmp_path)

    decoder.transcribe_for_review.side_effect = None
    decoder.transcribe_for_review.return_value = "Check the build", "en", False
    for key, value in (("language", "es"), ("stt_language_detection", True), ("stt_model", "small")):
        settings[key] = value
        local.utterance(wav)
    assert decoder_factory.call_count == 4
    verifier_factory.assert_called_once()
    decoding, finish = Event(), Event()

    def in_flight(*args):
        decoding.set()
        assert finish.wait(WAIT_TIMEOUT)
        return "Check the build", "en", False

    decoder.transcribe_for_review.side_effect = in_flight
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(local.utterance, wav)
        try:
            assert decoding.wait(WAIT_TIMEOUT)
            local.close_voice()
            assert local._recognizer is None and local._verifier is None
            assert not pending.done()
            with pytest.raises(BackendError, match="closed"):
                local.utterance(wav)
        finally:
            finish.set()
        assert pending.result(timeout=WAIT_TIMEOUT)["transcript"] == "Check the build"
