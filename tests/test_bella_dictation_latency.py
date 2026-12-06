import hashlib
import sys
from unittest.mock import Mock

import pytest

import hub
import speaker_verification as sv
import voice_timing


def test_prewarm_only_loads_a_pinned_local_model_for_enrollment(tmp_path, monkeypatch):
    verifier = sv.SpeakerVerification(tmp_path)
    sherpa = Mock()
    monkeypatch.setitem(sys.modules, 'sherpa_onnx', sherpa)
    monkeypatch.setattr(sv, '_download', Mock(side_effect=AssertionError('unexpected download')))
    verifier.prewarm()
    assert list(tmp_path.iterdir()) == []
    sherpa.SpeakerEmbeddingExtractor.assert_not_called()

    monkeypatch.setattr(verifier, '_read', lambda: (object(), object()))
    monkeypatch.setattr(verifier, '_prepare', lambda: None)
    verifier.model.parent.mkdir()
    verifier.model.write_bytes(b'fixture model')
    with pytest.raises(sv.VerificationUnavailable):
        verifier.prewarm()
    sherpa.SpeakerEmbeddingExtractor.assert_not_called()
    monkeypatch.setattr(sv, 'SHA256', hashlib.sha256(b'fixture model').hexdigest())
    verifier.prewarm()
    verifier.prewarm()
    sherpa.SpeakerEmbeddingExtractor.assert_called_once()
    sherpa.SpeakerEmbeddingExtractor.return_value.create_stream.assert_not_called()


@pytest.mark.parametrize('verdict', ['pass', 'reject'])
def test_dictation_timing_records_only_completed_stages(tmp_path, monkeypatch, verdict):
    (tmp_path / 'render').mkdir()
    handler = Mock()
    handler.hub.root = tmp_path
    handler.hub.verification.verify_pcm.return_value = verdict
    handler.hub.stt.transcribe_for_review.return_value = ('fixture text', 'en', False)
    handler.hub.stt.last_timing.return_value = {'lock_wait_s': 0.5}
    pcm = object()
    monkeypatch.setattr(hub, '_decode', lambda path: pcm)
    timer = voice_timing.Upload('dictate', iter([9, 10, 11, 13, 16, 20]).__next__)
    result = hub.Handler.transcribe_clip(handler, b'fixture audio', 'm4a', (), 'en', timing=timer)
    assert result[2] == verdict
    handler.hub.verification.verify_pcm.assert_called_once_with(pcm)
    timer.respond(200)
    assert timer.save(tmp_path)
    path = tmp_path / voice_timing.FILE
    row, = voice_timing.read(path)
    expected = [('hub dictation: decode', 1, False), ('hub dictation: verification', 2, False)]
    if verdict == 'pass':
        expected += [('hub dictation: recognition', 3, False), ('hub dictation: STT lock wait', 0.5, False),
                     ('hub dictation: model and inference', 2.5, False),
                     ('hub dictation: recognized to reply', 4, False), ('hub dictation: total', 11, False)]
        handler.hub.stt.transcribe_for_review.assert_called_once_with(pcm, (), 'en')
        assert row['outcome'] == 'ok'
    else:
        expected.append(('hub dictation: total', 7, False))
        handler.hub.stt.transcribe_for_review.assert_not_called()
        handler.hub.stt.last_timing.assert_not_called()
        assert row['outcome'] == 'rejected'
    assert voice_timing.intervals(row) == expected
    assert 'fixture' not in path.read_text()
    assert list((tmp_path / 'render').iterdir()) == []
