"""A switch cue of the user's own (switch_cue_file): loading, stereo stream, the tail under the name."""
import collections
import time
import wave

import numpy as np
import pytest

from test_speaker_fakes import FakeEngine, load_speaker, make_speaker


@pytest.fixture
def mod(tmp_path, monkeypatch):
    return load_speaker(tmp_path, monkeypatch)


def _wav(path, sr=24000, ch=2, secs=1.0, silence=1.0, tau=0.05):
    t = np.arange(int(sr * secs)) / sr
    body = np.sin(2 * np.pi * 440 * t) * np.exp(-t / tau)
    a = np.concatenate([body, np.zeros(int(sr * silence))])
    if ch == 2:
        a = np.stack([a, -0.6 * a], axis=1)              # out of phase and uneven, like the real file
    pcm = (a * 32767 * 0.9).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(ch)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())


def _log(mod):
    with open(mod.LOG, encoding="utf-8") as f:
        return f.read()


def test_loader_scales_trims_and_marks_the_tail(mod, tmp_path):
    _wav(tmp_path / "c.wav")
    audio, lead = mod.load_cue_file(str(tmp_path / "c.wav"), 0.10)
    assert audio.ndim == 2 and audio.shape[1] == 2 and audio.dtype == np.float32
    assert float(np.max(np.abs(audio))) == pytest.approx(0.10, abs=0.002)
    assert len(audio) < 24000 * 0.6                      # the silence after it, and the inaudible tail, are gone
    assert 0 < lead < len(audio)                         # a body, then a tail
    assert float(np.abs(audio[-1]).max()) == 0.0         # faded out: no click
    assert np.abs(audio[lead:]).max() < 0.25 * np.abs(audio[:lead]).max()


def test_loader_mono_and_rejections(mod, tmp_path):
    _wav(tmp_path / "m.wav", ch=1)
    audio, lead = mod.load_cue_file(str(tmp_path / "m.wav"), 0.2)
    assert audio.ndim == 1 and float(np.max(np.abs(audio))) == pytest.approx(0.2, abs=0.004)
    _wav(tmp_path / "r.wav", sr=44100)
    with pytest.raises(ValueError):
        mod.load_cue_file(str(tmp_path / "r.wav"))
    with pytest.raises(Exception):
        mod.load_cue_file(str(tmp_path / "missing.wav"))


def _speaker_with_cue(mod, tmp_path, ch):
    _wav(tmp_path / "c.wav", ch=ch)
    sp = make_speaker(mod, FakeEngine(chunks=1), config={"switch_cue_file": str(tmp_path / "c.wav")})
    sp._cue_file = sp._load_cue_file()
    sp.out_channels = 2 if sp._cue_file is not None and sp._cue_file[0].ndim == 2 else 1
    sp._tail = None
    return sp


def test_stereo_cue_plays_in_stereo_and_its_tail_sounds_under_the_name(mod, tmp_path):
    sp = _speaker_with_cue(mod, tmp_path, 2)
    name = np.full(8000, 0.2, np.float32)
    sp._names = collections.OrderedDict({"Alpha thread": name})
    sp.speak({"kind": "speak", "text": "x", "ts": time.time(), "session": "A", "title": "Alpha thread"})
    audio, lead = sp._cue_file
    w = sp.sd.writes
    assert sp.sd.kw["channels"] == 2
    assert all(a.ndim == 2 and a.shape[1] == 2 for a in w)                  # everything goes out in stereo
    assert np.allclose(w[0], audio[:lead])                                   # the body alone
    k = len(audio) - lead
    assert 0 < k < len(name)
    assert np.allclose(w[1][:k], np.repeat(name[:k, None], 2, axis=1) + audio[lead:], atol=1e-6)
    assert np.allclose(w[1][k:], 0.2)                                        # after the tail: just the name
    assert np.allclose(name, 0.2)                                            # the cached name was not altered
    speech = [a for a in w if sp.fake.decode(a[:, 0]) is not None]
    assert speech and all(np.array_equal(a[:, 0], a[:, 1]) for a in speech)  # speech: the same in both ears
    assert "announce: cue=file name=Alpha thread" in _log(mod)
    assert sp._tail is None


def test_mono_cue_keeps_a_mono_stream(mod, tmp_path):
    sp = _speaker_with_cue(mod, tmp_path, 1)
    sp.speak({"kind": "speak", "text": "x", "ts": time.time(), "session": "A"})
    assert sp.sd.kw["channels"] == 1 and all(a.ndim == 1 for a in sp.sd.writes)


def test_unusable_file_falls_back_to_the_generated_cue(mod, tmp_path):
    sp = make_speaker(mod, FakeEngine(chunks=1), config={"switch_cue_file": str(tmp_path / "nope.wav")})
    sp._cue_file = sp._load_cue_file()
    assert sp._cue_file is None and "unusable" in _log(mod)
    sp.speak({"kind": "speak", "text": "x", "ts": time.time(), "session": "A"})
    cue = mod.cue_wave("two-note", 0.10)
    assert len(sp.sd.writes[0]) == len(cue) and np.allclose(sp.sd.writes[0], cue)


def test_no_file_means_no_change(mod):
    sp = make_speaker(mod, FakeEngine(chunks=1))
    assert sp._load_cue_file() is None
    sp.speak({"kind": "speak", "text": "x", "ts": time.time(), "session": "A"})
    assert sp.sd.kw["channels"] == 1


def test_tail_never_carries_into_the_next_burst(mod, tmp_path):
    sp = _speaker_with_cue(mod, tmp_path, 2)
    sp._tail = sp._cue_file[0][sp._cue_file[1]:]
    sp._open()
    sp._close()
    assert sp._tail is None
