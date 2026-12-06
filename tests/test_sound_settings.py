"""The shared sound mix as speaker.py reads it on the Mac (sound_settings.py: the saved mix and the Mac
app's live draft), the speaker's voice level following the draft, and the Mac playback meter."""

import json
import os
from pathlib import Path

import numpy as np
import pytest

import speaker
from sound_settings import SoundSettings

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_000_000.0


_STAMP = [1_700_000_000 * 10**9]


def write(path, obj):
    """Each write gets a new mtime. SoundSettings re-parses on (inode, size, mtime_ns); a same-size rewrite
    within one tick of Linux's coarse file clock would otherwise keep the same key (macOS APFS stamps ns)."""
    path.write_text(json.dumps(obj) if not isinstance(obj, str) else obj)
    _STAMP[0] += 10**7
    if not path.is_symlink():
        os.utime(path, ns=(_STAMP[0], _STAMP[0]))


def test_no_files_keeps_output_gain_db(tmp_path):
    s = SoundSettings(str(tmp_path))
    assert s.overrides(NOW) == {"source": "config"}
    assert s.voice_gain_db({"output_gain_db": 3.0}, NOW) == 3.0
    assert s.voice_gain_db({}, NOW) == 0.0


def test_voice_volume_is_squared_gain_on_top_of_output_gain_db(tmp_path):
    s = SoundSettings(str(tmp_path))
    for volume, expected in ((100, 3.0), (50, 3.0 - 12.0412), (10, 3.0 - 40.0)):
        write(tmp_path / "sound-mix.json", {"voice_volume": volume})
        assert s.voice_gain_db({"output_gain_db": 3.0}, NOW) == pytest.approx(expected, abs=1e-3)
    write(tmp_path / "sound-mix.json", {"voice_volume": 71})
    assert 10 ** ((s.voice_gain_db({}, NOW)) / 20) == pytest.approx(0.71 ** 2)


def test_saved_then_live_draft_then_expiry(tmp_path):
    s = SoundSettings(str(tmp_path))
    write(tmp_path / "sound-mix.json", {"voice_volume": 50, "muffle": 50})        # Windows writes no version
    assert s.overrides(NOW) == {"source": "saved", "voice_volume": 50, "muffle": 50}
    write(tmp_path / "sound-mix.draft.json", {"version": 1, "voice_volume": 100, "expires": NOW + 5})
    assert s.overrides(NOW) == {"source": "draft", "voice_volume": 100, "muffle": 50}
    assert s.overrides(NOW + 6)["voice_volume"] == 50                   # the app died: the lease ran out
    write(tmp_path / "sound-mix.draft.json", {"version": 1, "voice_volume": 100, "expires": NOW + 3600})
    assert s.overrides(NOW)["voice_volume"] == 50                       # an over-long lease is not trusted


@pytest.mark.parametrize("saved, expected", [
    ({"voice_volume": 400}, 100),
    ({"voice_volume": 1}, 10),
    ({"voice_volume": 49.6}, 50),
    ({"voice_volume": True}, None),
    ({"voice_volume": "60"}, None),
    ({"version": 2, "voice_volume": 60}, None),
    ({"version": True, "voice_volume": 60}, None),
    ({"version": 1, "voice_volume": 60}, 60),
    ("{broken", None),
    ([1, 2], None),
])
def test_validation_matches_the_tap(tmp_path, saved, expected):
    write(tmp_path / "sound-mix.json", saved)
    assert SoundSettings(str(tmp_path)).overrides(NOW).get("voice_volume") == expected


def test_zero_and_one_are_numbers(tmp_path):
    write(tmp_path / "sound-mix.json", {"background_level": 1, "muffle": 0})
    assert SoundSettings(str(tmp_path)).overrides(NOW) == {"source": "saved", "background_level": 1, "muffle": 0}


def test_symlink_and_oversize_refused(tmp_path):
    write(tmp_path / "elsewhere.json", {"voice_volume": 50})
    os.symlink(tmp_path / "elsewhere.json", tmp_path / "sound-mix.json")
    assert SoundSettings(str(tmp_path)).voice_gain_db({}, NOW) == 0.0
    os.unlink(tmp_path / "sound-mix.json")
    write(tmp_path / "sound-mix.json", json.dumps({"voice_volume": 50, "pad": "x" * 70000}))
    assert SoundSettings(str(tmp_path)).voice_gain_db({}, NOW) == 0.0


def test_reparses_only_changed_files(tmp_path, monkeypatch):
    s = SoundSettings(str(tmp_path))
    write(tmp_path / "sound-mix.json", {"voice_volume": 50})
    assert s.overrides(NOW)["voice_volume"] == 50
    calls = []
    real = json.loads
    monkeypatch.setattr(json, "loads", lambda *a, **k: calls.append(1) or real(*a, **k))
    for _ in range(5):
        s.voice_gain_db({}, NOW)
    assert calls == []
    write(tmp_path / "sound-mix.json", {"voice_volume": 60, "muffle": 1})
    assert s.overrides(NOW)["voice_volume"] == 60



def _mac_speaker(tmp_path, monkeypatch, mac=True):
    import sound_mix
    monkeypatch.setattr(speaker, "MACOS", mac)
    eng = speaker.Speaker.__new__(speaker.Speaker)
    eng.np = np
    eng.mix = sound_mix.Watcher(str(tmp_path), {}, every=0)
    eng._voice_gain = None
    return eng


def steady(eng):
    one = np.ones(240, dtype=np.float32)
    eng._voice_level(one)                                        # a change ramps across one chunk
    return eng._voice_level(one)


def test_mac_speaker_hears_the_live_draft_volume_then_the_saved_one(tmp_path, monkeypatch):
    import time
    eng = _mac_speaker(tmp_path, monkeypatch)
    assert np.allclose(steady(eng), 1.0)                         # no files: Bella exactly as before
    write(tmp_path / "sound-mix.json", {"voice_volume": 50})
    assert np.allclose(steady(eng), 0.25)                        # saved: (v/100)^2, via sound_mix
    write(tmp_path / "sound-mix.draft.json", {"version": 1, "voice_volume": 100, "expires": time.time() + 5})
    assert np.allclose(steady(eng), 1.0)                         # the slider being moved is heard live
    write(tmp_path / "sound-mix.draft.json", {"version": 1, "voice_volume": 100, "expires": time.time() - 1})
    assert np.allclose(steady(eng), 0.25)                        # the app went away: the lease ran out


def test_draft_is_mac_only_and_a_broken_draft_keeps_the_saved_volume(tmp_path, monkeypatch):
    import time
    write(tmp_path / "sound-mix.json", {"voice_volume": 50})
    write(tmp_path / "sound-mix.draft.json", {"version": 1, "voice_volume": 100, "expires": time.time() + 5})
    assert np.allclose(steady(_mac_speaker(tmp_path, monkeypatch, mac=False)), 0.25)
    write(tmp_path / "sound-mix.draft.json", "{broken")
    assert np.allclose(steady(_mac_speaker(tmp_path, monkeypatch)), 0.25)


def test_mac_playback_meter_follows_the_speaker_meter_interface(tmp_path):
    import time
    from mac_playback_meter import FRAME, PlaybackMeter

    class Stream:
        def __init__(self):
            self.parts = []

        def write(self, part):
            self.parts.append(len(part))
            return False

    def frame():
        data = (tmp_path / "mac-playback-v1").read_bytes()
        magic, active, _, _, *rest = FRAME.unpack_from(data, 4)
        return magic, active, rest[4].rstrip(b"\0")

    meter, stream = PlaybackMeter(str(tmp_path)), Stream()
    try:
        meter.describe({"title": "never published"}, "bella")
        assert meter.write(stream, np.full(1920, 0.1, dtype=np.float32)) is False
        assert stream.parts == [960, 960]                         # 40 ms blocks, each accepted once
        deadline = time.monotonic() + 3
        while frame()[1:] != (1, b"bella") and time.monotonic() < deadline:
            time.sleep(0.01)
        assert frame() == (b"HWM1", 1, b"bella")
        with meter.inline():
            meter.describe({}, "notify")
            assert meter.voice == "notify"
        assert meter.voice == "bella"                             # the interrupted line's label returns
        meter.finish(stream)
        meter.clear()
        assert meter.voice == ""
    finally:
        meter.close()
    assert frame()[1] == 0 and b"never published" not in (tmp_path / "mac-playback-v1").read_bytes()


def test_speaker_publishes_the_mac_meter_only_on_macos():
    src = (ROOT / "core" / "speaker.py").read_text(encoding="utf-8")
    assert "from mac_playback_meter import PlaybackMeter" in src
    assert src.index("elif MACOS:\n                try:\n                    from mac_playback_meter") > 0


def test_mac_speaker_never_ducks_so_the_tap_level_is_the_only_reduction(monkeypatch):
    monkeypatch.setattr(speaker, "MACOS", True)
    assert speaker.Ducker(0.4, repair=False).ok is False
