"""S4: session-switch cue and spoken thread name."""
import collections
import json
import os
import re
import time

import numpy as np
import pytest

from test_speaker_fakes import FakeEngine, load_speaker, make_speaker, spoken_pieces


@pytest.fixture
def mod(tmp_path, monkeypatch):
    m = load_speaker(tmp_path, monkeypatch)
    monkeypatch.setattr(m, "BACKOFF_S", (0.0,) * 5, raising=False)
    return m


def _log(mod):
    try:
        with open(mod.LOG, encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return ""


def _job(text="hello", **kw):
    j = {"kind": "speak", "text": text, "ts": time.time()}
    j.update(kw)
    return j


def _cue_writes(mod, sp):
    cue = mod.cue_wave("two-note", 0.10)
    return sum(1 for a in sp.sd.writes if len(a) == len(cue) and np.allclose(a, cue))


# ------------------------------------------------------------------ decision table

def test_decision_table_pure(mod):
    w = mod.wants_announce
    assert w({"session": "A"}, None)                    # first job after start
    assert not w({"session": "A"}, "A")                 # same thread
    assert w({"session": "B"}, "A")                     # another thread
    assert not w({}, "A") and not w({"session": ""}, "A")   # no session
    assert not w({"session": "A", "part": "tail"}, "A")      # tail after its head
    assert not w({"session": "B", "resumed": True}, "A")     # requeued remainder


def test_decision_table_through_speak(mod):
    sp = make_speaker(mod, FakeEngine(chunks=1))
    seq = [(_job(session="A", title="Alpha"), True),     # first job announces
           (_job(session="A", part="head"), False),
           (_job(session="A", part="tail"), False),
           (_job(), False),                              # no session: silent, keeps A
           (_job(session="A"), False),
           (_job(session="B", title="Beta"), True),
           (_job(session="B", resumed=True), False)]
    for job, expect in seq:
        before = _log(mod).count("announce:")
        sp.speak(job)
        assert (_log(mod).count("announce:") - before == 1) is expect, job
    assert sp.last_session == "B"


# ------------------------------------------------------------------ labels

@pytest.mark.parametrize("title,label", [
    ("Review and Improve Search", "Review Improve"),
    ("Acme \u2014 harbor camera motion test", "Acme harbor"),
    ("Restore Backup on Windows Laptop", "Restore Backup"),
    ("/srv/backup_procedure", "backup procedure"),
    ("Atlas", "Atlas"),
    ("", ""),
    ("   ", ""),
    ("The: [and] of", ""),
    ("C:\\Users\\alice\\my-project\\", "my project"),
    ("\"Quoted\" (thing) here", "Quoted thing"),
])
def test_label_shortening(mod, title, label):
    assert mod.switch_label({"title": title}, 2) == label


def test_nick_wins_and_cap(mod):
    assert mod.switch_label({"title": "Review and Improve Search", "nick": "search"}, 2) == "search"
    out = mod.switch_label({"title": "Supercalifragilistic Expialidocious"}, 2)
    assert out == "Supercalifragilistic" and len(out) <= 28
    assert len(mod.switch_label({"title": "x" * 40}, 2)) == 28


# ------------------------------------------------------------------ cue

@pytest.mark.parametrize("style,notes_ms", [("two-note", (70, 90)), ("tick", (40,)), ("soft-low", (140,))])
@pytest.mark.parametrize("gain", [0.10, 0.05])
def test_cue_styles(mod, style, notes_ms, gain):
    a = mod.cue_wave(style, gain)
    sr = mod.SR
    assert a.dtype == np.float32
    assert len(a) == sum(int(sr * ms / 1000) for ms in notes_ms) + int(sr * 0.120)
    assert np.max(np.abs(a)) == pytest.approx(gain, rel=1e-4)
    assert a[0] == 0.0 and a[-1] == 0.0
    edge = 0
    for ms in notes_ms:                   # every note starts and ends at zero amplitude
        n = int(sr * ms / 1000)
        assert a[edge] == 0.0 and abs(a[edge + n - 1]) < 1e-7
        assert np.max(np.abs(a[edge:edge + 24])) < gain * 0.25      # soft attack, no step
        edge += n
    assert not np.any(a[edge:])           # silent tail


def test_cue_peaks_near_documented_pitch(mod):
    a = mod.cue_wave("two-note", 0.1)
    n1 = int(mod.SR * 0.07)
    for seg, f in ((a[:n1], 587), (a[n1:n1 + int(mod.SR * 0.09)], 880)):
        spec = np.abs(np.fft.rfft(seg, 1 << 15))
        peak_hz = np.argmax(spec) * mod.SR / (1 << 15)
        assert abs(peak_hz - f) < 15


# ------------------------------------------------------------------ name level

def test_shape_name_trims_and_levels(mod):
    sr = mod.SR
    t = np.arange(int(sr * 0.4)) / sr
    word = (0.05 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)        # quiet: about -29 dBFS
    a = np.concatenate([np.zeros(int(sr * 0.3)), word, np.zeros(int(sr * 0.3))]).astype(np.float32)
    out = mod.shape_name(a)
    assert abs(len(out) - (len(word) + 2 * int(sr * 0.04))) < sr * 0.005
    frames = out[: len(out) // 480 * 480].reshape(-1, 480)
    e = np.mean(frames.astype(np.float64) ** 2, axis=1)
    active = np.sqrt(np.mean(e[e >= e.max() * 0.01]))
    assert 20 * np.log10(active) == pytest.approx(-25.0, abs=0.7)
    assert np.max(np.abs(out)) <= 0.6 + 1e-6
    assert out[0] == 0.0 and out[-1] == 0.0
    loud = np.full(4800, 0.9, np.float32) * np.sign(np.sin(np.arange(4800)))   # peak capped
    assert np.max(np.abs(mod.shape_name(loud))) <= 0.6 + 1e-6
    assert mod.shape_name(np.zeros(100, np.float32)) is None


# ------------------------------------------------------------------ playback

def test_write_order_is_cue_name_pause_speech(mod):
    sp = make_speaker(mod, FakeEngine(chunks=2), config={"switch_name_pause_ms": 200})
    sp.speak(_job("one | two", session="S-1234567890", title="Review and Improve Search"))
    w = sp.sd.writes
    cue = mod.cue_wave("two-note", 0.10)
    assert len(w[0]) == len(cue) and np.allclose(w[0], cue)          # raw, no EQ
    assert sp.fake.calls[0] == "Review Improve."                     # name synthesized first, as a sentence
    assert sp.fake.decode(w[1]) is None and np.max(np.abs(w[1])) > 0.01   # the shaped name
    assert len(w[2]) == int(mod.SR * 0.2) and not np.any(w[2])       # name pause
    assert sp.fake.decode(w[3]) == ("one", 0)                         # then the job as today
    assert spoken_pieces(sp) == [("one", 0), ("one", 1), ("two", 0), ("two", 1)]
    assert "announce: cue=two-note name=Review Improve session=34567890" in _log(mod)


def test_name_is_synthesized_once_per_label(mod):
    sp = make_speaker(mod, FakeEngine(chunks=1))
    for s, title in (("A", "Alpha thread"), ("B", "Beta thread"), ("A", "Alpha thread"),
                     ("B", "Beta thread")):
        sp.speak(_job("x", session=s, title=title))
    assert sp.fake.calls.count("Alpha thread.") == 1
    assert sp.fake.calls.count("Beta thread.") == 1
    assert _log(mod).count("announce:") == 4


def test_accented_switch_name_uses_available_speech_and_recovers_when_pack_is_added(mod, monkeypatch, tmp_path):
    import language_packs

    monkeypatch.setattr(language_packs, "ROOT", tmp_path / "packs")
    sp = make_speaker(mod, FakeEngine(chunks=1))
    job = _job("The tests passed.", session="A", title="Hearwire café", language="en")
    sp.speak(job)
    assert sp.fake.calls == ["Hearwire café.", "The tests passed."]
    assert "announce: cue=two-note name=Hearwire café session=A" in _log(mod)

    calls = []

    def spanish(text, lang, speed):
        calls.append((text, lang))
        yield np.ones(4800, dtype=np.float32) * 0.1

    monkeypatch.setattr(mod, "synthesize", spanish)
    sp.speak(dict(job, session="B"))
    sp.speak(dict(job, session="C"))
    assert calls == [("Hearwire café.", "es")]
    assert sp.fake.calls.count("Hearwire café.") == 1
    assert sp.fake.calls.count("The tests passed.") == 3


def test_switch_name_follows_reply_language_only_for_an_unavailable_pack(mod, monkeypatch, tmp_path):
    import language_packs

    monkeypatch.setattr(language_packs, "ROOT", tmp_path / "packs")
    sp = make_speaker(mod, FakeEngine(chunks=1))
    calls = []

    def multilingual(text, lang, speed):
        calls.append(lang)
        if lang == "es":
            language_packs.tts_pack_path("es")
        yield np.full(4800, 0.1, dtype=np.float32)

    monkeypatch.setattr(mod, "synthesize", multilingual)
    label, audio = sp._switch_audio(_job(nick="Hearwire café", language="ja"))
    assert label == "Hearwire café" and audio is not None
    assert calls == ["es", "ja"]

    def broken_engine(text, lang, speed):
        raise FileNotFoundError("engine data missing")

    monkeypatch.setattr(mod, "synthesize", broken_engine)
    label, audio = sp._switch_audio(_job(nick="Otro café", language="ja"))
    assert label == "Otro café" and audio is None
    assert not sp.fake.calls
    assert "name synth failed FileNotFoundError" in _log(mod)


def test_name_cache_is_bounded(mod):
    sp = make_speaker(mod, FakeEngine(chunks=1))
    for i in range(mod.NAME_CACHE + 5):
        sp._switch_audio({"session": str(i), "nick": f"n{i}"})
    assert len(sp._names) == mod.NAME_CACHE


def test_name_failure_still_plays_cue(mod):
    eng = FakeEngine(chunks=1)
    real = eng.stream

    def stream(piece):
        if piece == "Broken.":          # the name is synthesized as a sentence
            raise RuntimeError("engine hiccup")
        return real(piece)
    sp = make_speaker(mod, eng)
    sp._synth_stream = stream
    sp.speak(_job("x", session="Z", nick="Broken"))
    assert _cue_writes(mod, sp) == 1
    assert spoken_pieces(sp) == [("x", 0)]
    assert "announce: cue=two-note name=- session=Z" in _log(mod)


def test_cue_and_name_can_be_switched_off(mod):
    sp = make_speaker(mod, FakeEngine(chunks=1), config={"switch_cue": False, "switch_name": False})
    sp.speak(_job("x", session="Z", nick="Zed"))
    assert spoken_pieces(sp) == [("x", 0)] and len(sp.sd.writes) == 2     # speech + pause only
    assert "announce: cue=off name=- session=Z" in _log(mod)


def test_cue_style_from_config(mod):
    sp = make_speaker(mod, FakeEngine(chunks=1), config={"switch_cue_style": "tick", "switch_name": False})
    sp.speak(_job("x", session="Z"))
    tick = mod.cue_wave("tick", 0.10)
    assert len(sp.sd.writes[0]) == len(tick) and np.allclose(sp.sd.writes[0], tick)


def test_inline_notify_from_another_thread_announces_without_moving_last(mod):
    sp = make_speaker(mod, FakeEngine(chunks=1))
    sp.last_session = "MAIN"
    mod.enqueue("note", kind="notify", meta={"session": "OTHER", "nick": "Other"})
    mod.enqueue("same", kind="notify", meta={"session": "MAIN"})
    sp.speak(_job("a | b", session="MAIN"))
    assert _log(mod).count("announce:") == 1 and "name=Other session=OTHER" in _log(mod)
    assert sp.last_session == "MAIN"
    keys = [k[0] for k in spoken_pieces(sp)]
    assert keys == ["a", "note", "same", "b"]
    # the cue sits right before the inline notify's text
    idx = [i for i, a in enumerate(sp.sd.writes) if sp.fake.decode(a) == ("note", 0)][0]
    assert np.allclose(sp.sd.writes[idx - 3], mod.cue_wave("two-note", 0.10))


def test_recovery_does_not_announce_again(mod):
    sp = make_speaker(mod, FakeEngine(chunks=1))
    sp.sd.write_fails_at = 4          # cue name pause a0 [pause fails]
    sp.speak(_job("a | b", session="Q", nick="Queue"))
    assert _cue_writes(mod, sp) == 1
    assert _log(mod).count("announce:") == 1
    assert "recovered" in _log(mod)


def test_requeued_remainder_does_not_announce_again(mod):
    sp = make_speaker(mod, FakeEngine(chunks=1))
    name = mod.enqueue("a | b", meta={"session": "Q", "nick": "Queue"})
    job = mod._take(name)
    sp.sd.write_fails_at = 4
    sp.sd.on_write = lambda _s, _a: setattr(sp.sd, "open_fails", 99) if sp.sd.n_writes == 4 else None
    assert sp.speak(job, name) is False
    with open(os.path.join(mod.SPOOL, name), encoding="utf-8") as f:
        back = json.load(f)
    assert back["resumed"] is True and back["pieces"] == ["a", "b"]
    sp.last_session = "ELSEWHERE"        # even if another thread spoke in between
    sp.sd.open_fails = 0
    sp.speak(mod._take(name), name)
    assert _log(mod).count("announce:") == 1


def test_device_down_before_announce_keeps_it_pending(mod):
    sp = make_speaker(mod, FakeEngine(chunks=1))
    name = mod.enqueue("a", meta={"session": "Q", "nick": "Queue"})
    job = mod._take(name)
    sp.sd.open_fails = 99
    assert sp.speak(job, name) is False
    with open(os.path.join(mod.SPOOL, name), encoding="utf-8") as f:
        back = json.load(f)
    assert "resumed" not in back and sp.last_session is None


# ------------------------------------------------------------------ CLI

def test_cli_say_with_thread_fields(mod):
    mod.main(["speaker.py", "say", "--session", "abc", "--title", "My Thread", "--nick", "mt",
              "--source", "codex", "hello", "there"])
    names = os.listdir(mod.SPOOL)
    with open(os.path.join(mod.SPOOL, names[0]), encoding="utf-8") as f:
        job = json.load(f)
    assert names[0].startswith("1-")
    assert job["text"] == "hello there" and job["session"] == "abc" and job["title"] == "My Thread"
    assert job["nick"] == "mt" and job["source"] == "codex" and job["kind"] == "speak"


def test_cli_plain_say_and_notify_unchanged(mod):
    mod.main(["speaker.py", "say", "plain words"])
    mod.main(["speaker.py", "notify", "--session", "n1", "ping"])
    jobs = {}
    for n in os.listdir(mod.SPOOL):
        with open(os.path.join(mod.SPOOL, n), encoding="utf-8") as f:
            jobs[n[0]] = json.load(f)
    assert sorted(jobs["1"]) == ["kind", "text", "ts"] and jobs["1"]["text"] == "plain words"
    assert jobs["0"]["kind"] == "notify" and jobs["0"]["session"] == "n1" and jobs["0"]["text"] == "ping"


# ------------------------------------------------------------------ regression checks

def test_name_is_spoken_as_a_finished_sentence(mod):
    sp = make_speaker(mod, FakeEngine(chunks=1))
    sp.speak(_job("x", session="A", title="Alpha thread"))
    assert sp.fake.calls[0] == "Alpha thread."          # full stop added: a falling tone
    sp2 = make_speaker(mod, FakeEngine(chunks=1))
    sp2.speak(_job("x", session="B", nick="Ready?"))
    assert sp2.fake.calls[0] == "Ready?"                # existing end punctuation is kept


def test_first_audio_is_the_first_sound_not_the_first_word(mod):
    # cached name + slow engine: the cue plays at once, the first spoken chunk 0.3 s later
    sp = make_speaker(mod, FakeEngine(chunks=1, delay=0.3))
    sp._names = collections.OrderedDict({"Alpha thread": np.full(8, 0.1, np.float32)})
    sp.speak(_job("x", session="A", title="Alpha thread"))
    first = [float(v) for v in re.findall(r"first-audio=([\d.]+)s", _log(mod))]
    assert first[-1] < 0.2, first
    # no announce: unchanged, the first spoken chunk
    sp.speak(_job("Done.", session="A"))
    first = [float(v) for v in re.findall(r"first-audio=([\d.]+)s", _log(mod))]
    assert first[-1] >= 0.28, first


# ---------------------------------------------------- regression checks

def test_announce_is_replayed_when_the_device_fails_during_the_cue(mod):
    sp = make_speaker(mod, FakeEngine(chunks=1))
    sp.sd.write_fails_at = 0                       # the very first write (the cue) raises once
    assert sp.speak(_job("x", session="A", title="Alpha thread")) is True
    assert _cue_writes(mod, sp) == 1               # heard once, after the recovery
    assert spoken_pieces(sp) == [("x", 0)]
    assert sp.last_session == "A"
    assert sp.sd.reinits == 1


def test_last_session_moves_only_when_audio_is_on_its_way(mod):
    sp = make_speaker(mod, FakeEngine(chunks=1))
    sp.last_session = "B"
    sp.sd.open_fails = 99                          # the device never opens
    assert sp.speak(_job("x", session="A", resumed=True), "1-1-1.json") is False
    assert sp.last_session == "B"                  # nothing of A was heard


def test_flag_during_the_cue_skips_the_name(mod):
    sp = make_speaker(mod, FakeEngine(chunks=1))
    sp._names = collections.OrderedDict({"Alpha thread": np.full(8, 0.1, np.float32)})
    sp.sd.on_write = lambda stream, a: open(mod.FLUSH, "w").close()     # a flush lands during the cue
    sp.speak(_job("x", session="A", title="Alpha thread"))
    assert _cue_writes(mod, sp) == 1 and len(sp.sd.writes) == 1          # no name, no speech


@pytest.mark.parametrize("bad", [{"switch_name_words": "two"}, {"switch_name_pause_ms": "soon"},
                                 {"switch_cue_gain": "loud"}])
def test_bad_switch_settings_cost_the_announce_not_the_line(mod, bad):
    sp = make_speaker(mod, FakeEngine(chunks=1), config=bad)
    assert sp.speak(_job("x", session="A", title="Alpha thread")) is True
    assert spoken_pieces(sp) == [("x", 0)]
    assert "speak: ERROR" not in _log(mod)
