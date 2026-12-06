"""The sound mix: its contract, bgfx's filter following it live (file-sink DSP), the speaker's
voice level and duck hand-off, and the Settings preview render. No audio device is opened."""
import json
import math
import wave

import numpy as np
import pytest

import sound_mix
from sound_mix import Mix


# ------------------------------------------------------------------ contract

def test_legacy_mix_reproduces_the_old_settings_and_counts_the_double_lowering():
    flat = sound_mix.legacy({"duck_factor": 0.35})
    assert flat == Mix(100, 35, 80, legacy=True)            # 600 Hz is muffle 80
    both = sound_mix.legacy({"duck_factor": 0.35, "bgfx": True, "bgfx_gain_db": -2.0, "bgfx_cutoff_hz": 600})
    assert both.background_level == 28                      # 0.35 x -2 dB: what the ear got before
    assert abs(sound_mix.cutoff_for(both.muffle) - 600) / 600 < 0.05
    assert sound_mix.legacy({"duck_factor": "loud"}) == Mix(100, 35, 80, legacy=True)


def test_parse_clamps_and_rejects_bad_values():
    base = Mix()
    assert sound_mix.parse({"voice_volume": 0, "background_level": 140, "muffle": -3}, base) == Mix(10, 100, 0)
    assert sound_mix.parse({"voice_volume": True, "background_level": float("nan"), "muffle": "9"}, base) == base
    assert sound_mix.parse([1, 2], base) is base


def test_load_save_and_damaged_file(tmp_path):
    (tmp_path / "config.json").write_text(json.dumps({"duck_factor": 0.5}), encoding="utf-8")
    assert sound_mix.load(tmp_path).legacy
    saved = sound_mix.save(tmp_path, Mix(60, 20, 40))
    assert saved == Mix(60, 20, 40) and sound_mix.load(tmp_path) == saved
    assert not list(tmp_path.glob("*.tmp"))
    (tmp_path / sound_mix.FILE).write_text("{half", encoding="utf-8")
    damaged = sound_mix.load(tmp_path)
    assert not damaged.legacy and damaged.background_level == 50   # customised, values from config


def test_watcher_rereads_only_on_change_and_at_most_every_quarter_second(tmp_path):
    now = [0.0]
    watch = sound_mix.Watcher(str(tmp_path), {"duck_factor": 0.35}, clock=lambda: now[0])
    assert watch.current().legacy
    sound_mix.save(tmp_path, Mix(50, 10, 0))
    assert watch.current().legacy                                   # within the quarter second
    now[0] = 0.3
    assert watch.current() == Mix(50, 10, 0)
    first = watch.current()
    now[0] = 0.6
    assert watch.current() is first                                 # unchanged file: same object


def test_one_owner_lowers_the_background():
    config = {"duck_factor": 0.35, "bgfx": True}
    legacy = sound_mix.legacy(config)
    assert sound_mix.duck_factor(legacy, config, True) == 0.35      # old behaviour untouched
    mix = Mix(100, 20, 50)
    assert sound_mix.duck_factor(mix, config, True) is None         # bgfx applies it on the cable
    assert sound_mix.duck_factor(mix, config, False) == 0.2         # flat / no cable: the ducker does
    hz, gain = sound_mix.filter_targets(mix, config)
    assert gain == 0.2 and 1000 < hz < 3000
    assert sound_mix.filter_targets(Mix(100, 35, 0), config)[0] == pytest.approx(sound_mix.OPEN_HZ)
    assert sound_mix.voice_gain(Mix(50, 0, 0)) == 0.25 and sound_mix.voice_gain(Mix(100, 0, 0)) == 1.0


def test_shared_lowpass_matches_the_previous_bgfx_coefficients():
    import bgfx
    for fc in (250.0, 600.0, 5000.0, 20000.0):
        w = 2 * np.pi * fc / bgfx.SR
        c, al = np.cos(w), np.sin(w) / (2 * 0.8)
        b = np.array([(1 - c) / 2, 1 - c, (1 - c) / 2]) / (1 + al)
        a = np.array([1 + al, -2 * c, 1 - al]) / (1 + al)
        nb, na = bgfx._lowpass(fc, 0.8)
        assert np.allclose(nb, b) and np.allclose(na, a)


# ------------------------------------------------------------------ bgfx DSP into a file sink

def _band_db(x, sr, lo, hi):
    spec = np.abs(np.fft.rfft(x * np.hanning(len(x)))) ** 2
    f = np.fft.rfftfreq(len(x), 1 / sr)
    return 10 * np.log10(spec[(f >= lo) & (f < hi)].sum() / len(x) ** 2 + 1e-20)   # Parseval: per sample


def _run_filter(path, mix, plan, config=None):
    """Feed noise + 200 Hz through BackgroundFilter block by block; plan = [(seconds, speaking, mix|None)]."""
    import bgfx
    c = dict(bgfx.DEFAULTS, **(config or {}))
    fx = bgfx.BackgroundFilter(c, *sound_mix.filter_targets(mix, c), vol=1.0)
    rng = np.random.default_rng(7)
    out = []
    for seconds, speaking, change in plan:
        if change is not None:
            fx.target(*sound_mix.filter_targets(change, c))
        for _ in range(int(seconds * bgfx.SR / bgfx.BLOCK)):
            n = np.arange(bgfx.BLOCK)
            x = rng.standard_normal((bgfx.BLOCK, 2)) * 0.05
            x += 0.2 * np.sin(2 * np.pi * 200 * (n + len(out) * bgfx.BLOCK) / bgfx.SR)[:, None]
            out.append(fx.process(x, speaking, 1.0))
    y = np.concatenate(out)
    with wave.open(str(path), "wb") as w:                         # the sink: a real WAV, read back below
        w.setnchannels(2), w.setsampwidth(2), w.setframerate(bgfx.SR)
        w.writeframes((np.clip(y, -1, 1) * 32767).astype("<i2").tobytes())
    with wave.open(str(path), "rb") as r:
        data = np.frombuffer(r.readframes(r.getnframes()), dtype="<i2").reshape(-1, 2) / 32767
    return data[:, 0]


def test_filter_muffles_and_levels_while_speaking_then_opens(tmp_path):
    import bgfx
    sr = bgfx.SR
    y = _run_filter(tmp_path / "mix.wav", Mix(100, 25, 80), [(1.0, False, None), (2.0, True, None),
                                                              (4.0, False, None)])
    # bgfx releases over 900 ms (a time constant), so by 3 s after she stops the filter is open again.
    open_, closed, after = y[int(.3 * sr):int(.9 * sr)], y[int(2.2 * sr):int(2.9 * sr)], y[int(6.2 * sr):int(6.9 * sr)]
    hf_drop = _band_db(open_, sr, 4000, 16000) - _band_db(closed, sr, 4000, 16000)
    low_drop = _band_db(open_, sr, 150, 250) - _band_db(closed, sr, 150, 250)
    assert hf_drop > 40                                          # muffled: the highs are gone
    # 200 Hz sits under the 600 Hz corner but not far: the drop is the level (12 dB) less a little
    # resonance from Q 0.8. Lowered twice (duck + bgfx) it would be about 21 dB.
    assert 9 < low_drop < 14
    assert abs(_band_db(after, sr, 4000, 16000) - _band_db(open_, sr, 4000, 16000)) < 1.0   # back to open


def test_flat_mix_only_lowers_and_mid_sentence_changes_glide(tmp_path):
    import bgfx
    sr = bgfx.SR
    y = _run_filter(tmp_path / "flat.wav", Mix(100, 50, 0), [(0.5, False, None), (1.5, True, None),
                                                             (1.5, True, Mix(100, 10, 0))])
    early, late = y[int(1.4 * sr):int(1.9 * sr)], y[int(2.8 * sr):int(3.4 * sr)]
    open_ = y[int(.1 * sr):int(.45 * sr)]
    assert abs(_band_db(open_, sr, 4000, 16000) - _band_db(early, sr, 4000, 16000) - 6.0) < 1.0  # no muffle
    assert abs(_band_db(early, sr, 150, 250) - _band_db(late, sr, 150, 250) - 14.0) < 1.0     # 50% -> 10%


def test_moving_a_slider_mid_sentence_fades_instead_of_stepping():
    import bgfx
    c = dict(bgfx.DEFAULTS)
    fx = bgfx.BackgroundFilter(c, *sound_mix.filter_targets(Mix(100, 80, 0), c))
    n = np.arange(bgfx.BLOCK)
    tone = lambda k: np.repeat((0.5 * np.sin(2 * np.pi * 100 * (n + k * bgfx.BLOCK) / bgfx.SR))[:, None], 2, 1)
    levels = []
    for k in range(200):
        if k == 100:
            fx.target(*sound_mix.filter_targets(Mix(100, 10, 0), c))   # Save pressed while she speaks
        levels.append(20 * np.log10(np.sqrt(np.mean(fx.process(tone(k), True, 1.0)[:, 0] ** 2))))
    steps = np.abs(np.diff(levels[100:]))
    assert max(steps) < 1.5                          # no block jumps more than 1.5 dB
    assert levels[-1] - levels[99] == pytest.approx(20 * math.log10(10 / 80), abs=0.3)
    settled = next(k for k, v in enumerate(levels[100:]) if abs(v - levels[-1]) < 1.0)
    assert 8 <= settled <= 50                        # 80..500 ms: a fade you hear, done quickly


def test_worker_logs_the_mix_and_follows_a_saved_change(tmp_path, monkeypatch):
    import bgfx
    calls = []
    monkeypatch.setattr(bgfx, "HERE", str(tmp_path))
    sound_mix.save(tmp_path, Mix(100, 30, 60))
    watch = sound_mix.Watcher(str(tmp_path), dict(bgfx.DEFAULTS), every=0)
    mix = watch.current()
    fx = bgfx.BackgroundFilter(dict(bgfx.DEFAULTS), *sound_mix.filter_targets(mix, bgfx.DEFAULTS))
    calls.append((fx.hz_goal, fx.gain_goal))
    sound_mix.save(tmp_path, Mix(100, 70, 20))
    latest = watch.current()
    assert latest is not mix
    fx.target(*sound_mix.filter_targets(latest, bgfx.DEFAULTS))
    assert fx.gain_goal == 0.7 and fx.hz_goal > calls[0][0]


# ------------------------------------------------------------------ speaker

def _speaker(tmp_path, monkeypatch):
    from test_speaker_fakes import load_speaker, make_speaker
    module = load_speaker(tmp_path, monkeypatch)
    sp = make_speaker(module)
    sp.mix = sound_mix.Watcher(str(tmp_path), sp.c, every=0)
    sp._voice_gain = None
    return module, sp


def test_voice_volume_scales_bella_live_with_a_ramp(tmp_path, monkeypatch):
    module, sp = _speaker(tmp_path, monkeypatch)
    sp._open()
    one = np.ones(240, dtype=np.float32)
    written = []
    monkeypatch.setattr(sp.stream, "write", lambda a: written.append(a.copy()) or False)
    sp._write(one)                                    # never customised: untouched, same object path
    assert np.array_equal(written[-1], one)
    sound_mix.save(tmp_path, Mix(50, 35, 80))
    ramp = sp._voice_level(one)
    assert ramp[0] == pytest.approx(1.0) and ramp[-1] == pytest.approx(0.25) and np.all(np.diff(ramp) <= 0)
    steady = sp._voice_level(one)
    assert np.allclose(steady, 0.25) and steady.dtype == np.float32
    sp._write(one)
    assert np.allclose(written[-1], 0.25)             # _write applies it on the way to the device
    stereo = sp._voice_level(np.ones((10, 2), dtype=np.float32))
    assert stereo.shape == (10, 2) and np.allclose(stereo, 0.25)


def test_duck_hold_has_one_owner(tmp_path, monkeypatch):
    module, sp = _speaker(tmp_path, monkeypatch)
    sp.duck.factor = 0.35
    live = [True]
    monkeypatch.setattr(module.audio_route, "live", lambda: live[0])
    sp._duck_hold()                                   # never customised: exactly as before
    assert sp.duck.holds == 1 and sp.duck.factor == 0.35
    sound_mix.save(tmp_path, Mix(100, 15, 70))
    sp._duck_hold()                                   # bgfx live: it lowers the background, not us
    assert sp.duck.holds == 1
    live[0] = False
    sp._duck_hold()                                   # no filter running: the ducker uses the level
    assert sp.duck.holds == 2 and sp.duck.factor == 0.15


# ------------------------------------------------------------------ Settings preview render

def test_preview_is_deterministic_bounded_and_matches_the_path():
    from desktop.windows import mix_preview as p
    voice = p.read_clip()
    assert 1.0 < len(voice) / p.SR < 3.0
    mix = Mix(100, 30, 85)
    a, start, end = p.render(mix, filtered=True, voice=voice)
    b, *_ = p.render(mix, filtered=True, voice=voice)
    assert a == b and len(a) / p.SR < 6.0
    bed = np.array(p.bed(len(a)))
    filtered = np.array(p.render(Mix(10, 30, 85), filtered=True, voice=[0.0] * len(voice))[0])
    flat = np.array(p.render(Mix(10, 30, 85), filtered=False, voice=[0.0] * len(voice))[0])
    seg = slice(start + int(.5 * p.SR), end - int(.05 * p.SR))
    pre = slice(int(.2 * p.SR), int(1.0 * p.SR))
    hf = lambda x: _band_db(x, p.SR, 4000, 11000)
    lf = lambda x: _band_db(x, p.SR, 80, 140)
    assert hf(bed[seg]) - hf(filtered[seg]) > 30                     # muffled with the filter
    assert abs(hf(bed[seg]) - hf(flat[seg]) - 20 * math.log10(1 / .3)) < 1.5   # flat: level only
    assert abs(lf(bed[seg]) - lf(filtered[seg]) - 20 * math.log10(1 / .3)) < 2.0
    rms = lambda x: 20 * np.log10(np.sqrt(np.mean(x ** 2)))
    assert abs(rms(filtered[pre]) - rms(bed[pre])) < 0.5          # before she speaks: same loudness
    assert np.array_equal(flat[pre], bed[pre])                    # and the flat path does not touch it
    wav = p.preview_wav(mix, filtered=False)
    assert wav[:4] == b"RIFF" and wav[8:12] == b"WAVE"


def test_a_configured_filter_that_is_not_running_leaves_only_the_old_duck(tmp_path):
    config = {"duck_factor": 0.35, "bgfx": True, "bgfx_gain_db": -2.0, "bgfx_cutoff_hz": 600}
    assert sound_mix.legacy(config, filter_live=False).background_level == 35
    assert sound_mix.legacy(config, filter_live=True).background_level == 28
    assert sound_mix.legacy(config) == sound_mix.legacy(config, filter_live=True)      # old callers unchanged
    assert sound_mix.load(tmp_path, config, False) == Mix(100, 35, 80, legacy=True)
    assert sound_mix.duck_factor(sound_mix.load(tmp_path, config, False), config, False) == 0.35
    sound_mix.save(tmp_path, Mix(60, 20, 50))
    assert sound_mix.load(tmp_path, config, False) == Mix(60, 20, 50)                # saved wins


def test_preview_percent_edges():
    from desktop.windows import mix_preview as p
    voice = [0.5] * int(0.5 * p.SR)
    silent_bg = [0.0] * len(voice)
    out, start, end = p.render(Mix(10, 0, 0), filtered=False, voice=voice)
    v_at = start + int(p.VOICE_GAP_S * p.SR)
    ramp = int(p.DUCK_RAMP_S * p.SR)
    mid = slice(start + ramp, v_at)                                    # lowered to silence before she speaks
    assert max(abs(x) for x in out[mid]) == 0.0
    assert abs(out[v_at + 100] - 0.5 * 0.01) < 1e-12                   # floor: 10% is -40 dB, never mute
    full, *_ = p.render(Mix(100, 100, 0), filtered=False, voice=silent_bg)
    assert full == p.bed(len(full))                                    # 100% background: untouched
    opened, *_ = p.render(Mix(100, 100, 0), filtered=True, voice=silent_bg)
    seg = slice(start + int(.5 * p.SR), end)
    bed = np.array(p.bed(len(opened)))
    assert abs(_band_db(bed[seg], p.SR, 4000, 9000) - _band_db(np.array(opened)[seg], p.SR, 4000, 9000)) < 1.0
    loud, *_ = p.render(Mix(100, 100, 100), filtered=True, voice=voice)
    assert max(abs(x) for x in loud) < 1.0 and p.to_wav(loud)[:4] == b"RIFF"   # bounded at the top end
