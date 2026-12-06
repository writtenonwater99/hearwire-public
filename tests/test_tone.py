"""Playback tone filter (speaker.tone_sos / speaker.Tone). Run with the Windows venv:
    .venv\\Scripts\\python.exe -m pytest -q test_tone.py"""
import numpy as np
import pytest
from scipy.signal import sosfilt, sosfreqz

import speaker

ON = {"tone_eq": True}   # defaults = his 10-08 pick (shelf -4 dB @ 6 kHz, +2.5 dB bell @ 2.8 kHz)


def _db(sos, f):
    _, h = sosfreqz(sos, worN=[f], fs=speaker.SR)
    return 20 * np.log10(abs(h[0]))


def test_off_is_identity():
    assert speaker.tone_sos({}) is None
    assert speaker.tone_sos({"tone_eq": False}) is None
    a = np.random.default_rng(0).standard_normal(1000).astype(np.float32) * 0.1
    assert speaker.Tone(None)(a) is a


def test_response_matches_the_ear_pick():
    sos = speaker.tone_sos(ON)
    assert abs(_db(sos, 200)) < 0.2            # body untouched
    assert 2.2 < _db(sos, 2800) < 2.7          # presence lift
    assert -4.2 < _db(sos, 11000) < -3.7       # high shelf cut


def test_chunked_equals_one_shot():
    """Pocket streams small chunks; carrying filter state must give the same samples as one pass."""
    sos = speaker.tone_sos(ON)
    a = (np.random.default_rng(1).standard_normal(24000) * 0.1).astype(np.float32)
    whole = sosfilt(sos, a)
    t = speaker.Tone(sos)
    pieces = np.concatenate([t(c) for c in np.array_split(a, 37)])
    assert pieces.dtype == np.float32
    assert np.max(np.abs(pieces - whole)) < 1e-5


def test_output_is_clipped():
    t = speaker.Tone(speaker.tone_sos(ON))
    out = t(np.full(2000, 0.99, np.float32))
    assert np.max(np.abs(out)) <= 1.0


@pytest.mark.parametrize('sos', [None, speaker.tone_sos(ON)])
def test_output_gain_and_soft_ceiling(sos):
    a = (0.1 * np.sin(2 * np.pi * 440 * np.arange(24000) / speaker.SR)).astype(np.float32)
    reference = speaker.Tone(sos)(a)
    boosted = speaker.Tone(sos, 3.0)(a)
    rms = lambda x: np.sqrt(np.mean(x.astype(np.float64) ** 2))
    assert abs(20 * np.log10(rms(boosted) / rms(reference)) - 3.0) < 0.1

    hot = np.linspace(-4, 4, 24000, dtype=np.float32)
    out = speaker.Tone(sos, 3.0)(hot)
    assert out.dtype == np.float32
    assert np.all(np.isfinite(out))
    assert np.max(np.abs(out).astype(np.float64)) <= 10 ** (-1 / 20)
    assert out.min() < -0.8 and out.max() > 0.8
    streamed = speaker.Tone(sos, 3.0)
    chunks = np.concatenate([streamed(c) for c in np.array_split(hot, 37)])
    np.testing.assert_allclose(chunks, out, atol=1e-6)


def test_limiter_has_a_soft_knee():
    a = np.array([0.51, 0.55, 0.60, 0.65], dtype=np.float32)
    out = speaker.Tone(None, 3.0)(a)
    assert np.all(out < a * 10 ** (3 / 20))
    assert np.all(np.diff(out) > 0)
    assert np.all(np.diff(np.diff(out)) < 0)
