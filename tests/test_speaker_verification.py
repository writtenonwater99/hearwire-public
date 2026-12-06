import io
import json
import os
import wave

import numpy as np
import pytest

import speaker_verification as sv


def wav(freq=300, seconds=2, rate=16000):
    pcm = (np.sin(2 * np.pi * freq * np.arange(int(seconds * rate)) / rate) * 4000).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as dst:
        dst.setparams((1, 2, rate, len(pcm), "NONE", ""))
        dst.writeframes(pcm.tobytes())
    return buf.getvalue()


@pytest.fixture
def verifier(tmp_path, monkeypatch):
    verifier = sv.SpeakerVerification(tmp_path)

    def fake_embedding(samples, download=False):
        frequency = np.count_nonzero(np.diff(np.signbit(samples))) / (2 * len(samples) / sv.RATE)
        v = np.zeros(256)
        v[0 if frequency < 400 else 1] = 1
        return v

    monkeypatch.setattr(verifier, "_embed", fake_embedding)
    return verifier


def enroll(verifier):
    return verifier.enroll([wav(300), wav(310)], [wav(500), wav(510)])


def test_opt_in(verifier, tmp_path):
    assert verifier.status() == {"enrolled": False}
    assert verifier.verify(tmp_path / "absent") == "off"
    assert list(tmp_path.iterdir()) == []


def test_enrollment_and_verification(verifier, tmp_path):
    assert enroll(verifier) == {"enrolled": True}
    assert list(verifier.directory.iterdir()) == [verifier.profile]
    if os.name == "posix":
        assert verifier.profile.stat().st_mode & 0o077 == 0
        assert verifier.directory.stat().st_mode & 0o077 == 0
    assert set(json.loads(verifier.profile.read_bytes())) == {"model", "owner", "bella"}
    recording = tmp_path / "utterance.wav"
    for frequency, seconds, verdict in [(310, 2.5, "pass"), (310, .6, "borderline"),
                                        (510, 2, "reject"), (510, .6, "reject"), (0, 4, "reject")]:
        recording.write_bytes(wav(frequency, seconds, 44100))
        assert verifier.verify(recording) == verdict
    assert verifier.delete() == {"enrolled": False}
    assert verifier.verify(recording) == "off"


@pytest.mark.parametrize("bad", [[b"bad", b"bad"], [wav()], [wav(0), wav()], [wav(300), wav(310)]])
def test_invalid_second_group_preserves_previous_pair(verifier, bad):
    enroll(verifier)
    old = verifier.profile.read_bytes()
    with pytest.raises(sv.InvalidEnrollment):
        verifier.enroll([wav(), wav(310)], bad)
    assert verifier.profile.read_bytes() == old


def test_corrupt_profile_fails_closed(verifier):
    enroll(verifier)
    verifier.profile.write_text('{"model":"old"}')
    with pytest.raises(sv.VerificationUnavailable):
        verifier.verify("any.wav")


@pytest.mark.skipif(os.name != "nt", reason="Windows voiceprint ACL enforcement")
def test_windows_voiceprint_read_requires_private_acl(verifier, monkeypatch):
    enroll(verifier)
    calls = []
    def check_open_file(path, stream):
        assert not stream.closed and stream.tell() == 0
        assert os.path.samestat(os.fstat(stream.fileno()), verifier.profile.stat())
        calls.append(path)
        return False

    monkeypatch.setattr(sv.windows_acl, "check_open_file", check_open_file)
    with pytest.raises(sv.VerificationUnavailable, match="owner-only"):
        verifier.status()
    assert calls == [verifier.profile]


@pytest.mark.skipif(os.name != "nt", reason="Windows voiceprint ACL enforcement")
def test_windows_verification_directory_must_have_private_acl(verifier, monkeypatch):
    verifier._prepare()
    assert sv.windows_acl.check_path(verifier.directory)
    monkeypatch.setattr(sv.windows_acl, "check_path", lambda *args, **kwargs: False)
    with pytest.raises(sv.VerificationUnavailable, match="directory must be owner-only"):
        verifier._prepare()


@pytest.mark.parametrize("owner,bella,seconds,result", [
    (.85, .6, 3, "reject"), (.65, .51, .8, "reject"), (.45, .35, 3, "reject"),
    (.45, .1, 3, "pass"), (.38, .1, 1.8, "pass"), (.35, .1, 3, "borderline"),
    (.25, .05, 1.8, "reject"), (.25, .05, .6, "borderline"), (.19, 0, .6, "reject"),
])
def test_tiers(owner, bella, seconds, result):
    assert sv._tier(owner, bella, seconds) == result


def test_bad_download_never_published(tmp_path, monkeypatch):
    monkeypatch.setattr(sv.verified_download, "urlopen", lambda *a, **kw: io.BytesIO(b"..."))
    monkeypatch.setattr(sv, "MODEL_BYTES", 3)
    with pytest.raises(sv.VerificationUnavailable):
        sv._download(tmp_path / sv.MODEL)
    assert list(tmp_path.iterdir()) == []


def test_mp4_decodes_to_mono_for_scoring(verifier, tmp_path, monkeypatch):
    enroll(verifier)
    path = tmp_path / "utterance.m4a"
    path.write_bytes(b"mock AAC")

    import stt

    monkeypatch.setattr(stt, "_decode", lambda p: sv._wav(wav(500)))
    assert verifier.verify(path) == "reject"


def test_weakest_active_window_controls_verdict(verifier, monkeypatch):
    enroll(verifier)
    speech = sv._wav(wav(300))
    samples = np.concatenate((speech, np.zeros(5 * sv.RATE, np.float32), speech))
    scores = iter([(.9, .0), (.35, .0), (.9, .0)])
    windows = []

    def embed(segment):
        windows.append(len(segment))
        owner, bella = next(scores)
        return np.array([owner, bella] + [0.] * 254)

    monkeypatch.setattr(verifier, "_embed", embed)
    assert verifier.verify_pcm(samples) == "borderline"
    assert windows == [2 * sv.RATE] * 3


def test_final_partial_stride_is_scored(verifier, monkeypatch):
    enroll(verifier)
    samples = sv._wav(wav(300, 3.5))
    scores = iter([(1., .0), (1., .0), (.1, .8)])
    monkeypatch.setattr(verifier, "_embed", lambda _: np.array([*next(scores)] + [0.] * 254))
    assert verifier.verify_pcm(samples) == "reject"
