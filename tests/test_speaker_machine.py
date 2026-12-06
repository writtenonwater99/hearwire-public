"""One codebase, two machines: per-machine settings (config.local.json), the output gain
on every sound, and the macOS branches (device refresh, lock file, recovery).

load_speaker() puts every test on the Windows device path; a test here that wants the Mac's
sets mod.MACOS, so both paths are tested on both machines."""
import json
import time

import numpy as np
import pytest

from test_speaker_fakes import FakeEngine, load_speaker, make_speaker, spoken_pieces


@pytest.fixture
def mod(tmp_path, monkeypatch):
    return load_speaker(tmp_path, monkeypatch)


def _point_config(mod, tmp_path, monkeypatch, shared=None, local=None):
    s, l = tmp_path / "config.json", tmp_path / "config.local.json"
    if shared is not None:
        s.write_text(shared, encoding="utf-8")
    if local is not None:
        l.write_text(local, encoding="utf-8")
    monkeypatch.setattr(mod, "CONFIG", str(s))
    monkeypatch.setattr(mod, "CONFIG_LOCAL", str(l))


def test_shared_config_alone(mod, tmp_path, monkeypatch):
    _point_config(mod, tmp_path, monkeypatch, shared=json.dumps({"speed": 1.2}))
    c = mod.cfg()
    assert c["speed"] == 1.2
    assert c["output_gain_db"] == 0.0            # the default: no gain stage


def test_local_config_wins_and_keeps_the_rest(mod, tmp_path, monkeypatch):
    _point_config(mod, tmp_path, monkeypatch,
                  shared=json.dumps({"speed": 1.2, "output_gain_db": 0.0}),
                  local=json.dumps({"output_gain_db": 3.0}))
    c = mod.cfg()
    assert c["output_gain_db"] == 3.0
    assert c["speed"] == 1.2                      # untouched keys come from the shared file
    assert c["sentence_pause_ms"] == mod.DEFAULTS["sentence_pause_ms"]


def test_broken_local_config_costs_only_itself(mod, tmp_path, monkeypatch):
    _point_config(mod, tmp_path, monkeypatch,
                  shared=json.dumps({"speed": 1.2}), local="{ not json")
    c = mod.cfg()
    assert c["speed"] == 1.2 and c["output_gain_db"] == 0.0


def test_shared_config_in_the_repo_carries_no_machine_gain():
    """The Mac's +3 dB lives in its config.local.json; in the shared file it would make the
    laptop louder too."""
    import os
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(here, "config.json"), encoding="utf-8") as f:
        assert "output_gain_db" not in json.load(f)


def _levels(sp):
    return [float(np.max(np.abs(a))) for a in sp.sd.writes if len(a)]


def test_output_gain_reaches_speech_cue_and_name(mod):
    """A machine that plays louder plays everything louder: the cue keeps its balance with the voice."""
    job = dict(text="one", session="s-1", title="Alpha thread")
    quiet = make_speaker(mod, engine=FakeEngine(chunks=1, size=2400))
    quiet.speak(dict(job), "1-1-1.json")
    loud = make_speaker(mod, engine=FakeEngine(chunks=1, size=2400), config=dict(output_gain_db=6.0))
    loud.speak(dict(job), "1-1-1.json")
    q, l = _levels(quiet), _levels(loud)
    assert len(q) == len(l) and len(q) >= 3       # cue, name, ..., speech
    ratios = [b / a for a, b in zip(q, l) if a > 1e-6]
    assert ratios and all(abs(r - 10 ** (6 / 20)) < 0.02 for r in ratios), ratios


def test_zero_gain_writes_what_it_wrote_before(mod):
    sp = make_speaker(mod, engine=FakeEngine(chunks=1, size=64))
    sp.speak(dict(text="one"), "1-1-1.json")
    key = sp.fake.code("one", 0)
    assert any(np.allclose(a, key) for a in sp.sd.writes)      # sample for sample


def test_mac_refreshes_the_device_list_on_every_open(mod, monkeypatch):
    sp = make_speaker(mod)
    calls = []
    sp._follow_default = lambda: calls.append("follow")
    monkeypatch.setattr(mod, "MACOS", True)
    sp._open()
    assert sp.sd.reinits == 1 and calls == []                  # PortAudio re-read, no Windows check
    assert sp.sd.events[-1] == ("open",)                       # ...before the stream opens


def test_windows_follows_the_default_only_on_a_change(mod):
    sp = make_speaker(mod)
    assert mod.MACOS is False                                  # the fixture's default
    sp._open()
    assert sp.sd.reinits == 0 and sp.sd.opens == 1


def test_mac_write_failure_restarts_that_piece_and_loses_nothing(mod, monkeypatch):
    """The promise that matters on either machine: an audio error costs a repeat, never a line.
    (How often PortAudio is re-read differs: the Mac re-reads on every open.)"""
    monkeypatch.setattr(mod, "MACOS", True)
    monkeypatch.setattr(mod, "BACKOFF_S", (0.0, 0.0, 0.0, 0.0, 0.0))
    sp = make_speaker(mod, FakeEngine(chunks=2))
    sp.sd.write_fails_at = 4                                   # a0 a1 pause b0 [b1 fails]
    assert sp.speak({"kind": "speak", "text": "a | b | c", "ts": time.time()}) is True
    assert spoken_pieces(sp) == [("a", 0), ("a", 1), ("b", 0),
                                 ("b", 0), ("b", 1), ("c", 0), ("c", 1)]
    assert sp.sd.opens == 2 and sp.sd.reinits >= 2            # first open, recovery, reopen


def test_mac_device_stays_down_requeues_the_rest(mod, monkeypatch):
    monkeypatch.setattr(mod, "MACOS", True)
    monkeypatch.setattr(mod, "BACKOFF_S", (0.0, 0.0, 0.0, 0.0, 0.0))
    sp = make_speaker(mod, FakeEngine(chunks=1))
    sp.sd.write_fails_at = 0
    sp.sd.open_fails = 99                                      # nothing reopens
    assert sp.speak({"kind": "speak", "text": "a | b", "ts": time.time()}, "1-5-5.json") is False
    assert mod._pending() == ["1-5-5.json"]                    # back in the spool under its own name


def test_mac_lock_file_allows_one_instance(mod, tmp_path, monkeypatch):
    pytest.importorskip("fcntl")                               # not on Windows
    monkeypatch.setattr(mod, "MACOS", True)
    monkeypatch.setattr(mod, "LOCKFILE", str(tmp_path / "speaker.lock"))
    first = mod._single_instance()
    assert first not in (None, True)
    assert mod._single_instance() is None                      # held: a second run is refused
    first.close()
    again = mod._single_instance()                             # released: the next start succeeds
    assert again not in (None, True)
    again.close()


def test_ducker_is_off_on_the_mac(mod, monkeypatch):
    monkeypatch.setattr(mod, "MACOS", True)
    d = mod.Ducker(0.4, repair=False)
    assert d.ok is False
    d.hold()
    d.release()                                                # both are harmless no-ops
