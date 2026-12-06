"""Unit tests for listener.py's inbox/audio disk cap (keep_audio_max_mb /
keep_audio_max_age_days). Style copied from test_speakability.py: plain
pytest functions, stdlib + pytest only, module loaded by absolute path so
this runs under any interpreter and from any cwd --

    python3 -m pytest test_audio_prune.py -q

listener.py imports numpy/sounddevice/faster_whisper only inside class
methods (Vad.__init__, Listener.__init__), never at module level, so the
module itself loads fine under a plain stdlib python3 -- no separate helper
module was needed to keep this testable on WSL.
"""
import importlib.util
import os
import time

import pytest

LISTENER_PATH = os.environ.get("LISTENER_PATH") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "core", "listener.py")

_LOADED = []


def lst():
    if not _LOADED:
        spec = importlib.util.spec_from_file_location("listener_under_test", LISTENER_PATH)
        if spec is None or spec.loader is None:
            raise ModuleNotFoundError(LISTENER_PATH)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        _LOADED.append(m)
    return _LOADED[0]


def touch_wav(path, size_bytes, mtime):
    with open(path, "wb") as f:
        f.write(b"\0" * size_bytes)
    os.utime(path, (mtime, mtime))


def test_missing_dir_is_a_noop(tmp_path):
    m = lst()
    missing = tmp_path / "does-not-exist"
    assert m._prune_audio_dir(str(missing), max_mb=1, max_age_days=1) == []


def test_non_wav_files_are_never_touched(tmp_path):
    m = lst()
    keep = tmp_path / "notes.json"
    keep.write_text("{}")
    old_wav = tmp_path / "a.wav"
    touch_wav(str(old_wav), 10, time.time() - 999 * 86400)
    removed = m._prune_audio_dir(str(tmp_path), max_mb=None, max_age_days=1)
    assert str(old_wav) in removed
    assert keep.exists()


def test_age_cap_deletes_only_the_old_one(tmp_path):
    m = lst()
    old = tmp_path / "old.wav"
    new = tmp_path / "new.wav"
    touch_wav(str(old), 100, time.time() - 30 * 86400)
    touch_wav(str(new), 100, time.time() - 1 * 86400)
    removed = m._prune_audio_dir(str(tmp_path), max_mb=None, max_age_days=14)
    assert removed == [str(old)]
    assert new.exists()
    assert not old.exists()


def test_age_cap_disabled_when_falsy(tmp_path):
    m = lst()
    old = tmp_path / "old.wav"
    touch_wav(str(old), 100, time.time() - 999 * 86400)
    assert m._prune_audio_dir(str(tmp_path), max_mb=None, max_age_days=0) == []
    assert old.exists()


def test_size_cap_removes_oldest_first(tmp_path):
    m = lst()
    now = time.time()
    # three 1 MB files, cap at 2 MB total -> the single oldest must go
    paths = []
    for i, age_days in enumerate((3, 2, 1)):
        p = tmp_path / f"f{i}.wav"
        touch_wav(str(p), 1024 * 1024, now - age_days * 86400)
        paths.append(p)
    removed = m._prune_audio_dir(str(tmp_path), max_mb=2, max_age_days=None)
    assert removed == [str(paths[0])]           # age_days=3 is oldest
    assert paths[1].exists() and paths[2].exists()


def test_size_cap_can_remove_several(tmp_path):
    m = lst()
    now = time.time()
    paths = []
    for i, age_days in enumerate((5, 4, 3, 2, 1)):
        p = tmp_path / f"f{i}.wav"
        touch_wav(str(p), 1024 * 1024, now - age_days * 86400)
        paths.append(p)
    removed = m._prune_audio_dir(str(tmp_path), max_mb=2, max_age_days=None)
    # 5 MB kept down to <=2MB -> the three oldest go, two newest remain
    assert set(removed) == {str(paths[0]), str(paths[1]), str(paths[2])}
    assert paths[3].exists() and paths[4].exists()


def test_size_cap_disabled_when_falsy(tmp_path):
    m = lst()
    p = tmp_path / "big.wav"
    touch_wav(str(p), 10 * 1024 * 1024, time.time())
    assert m._prune_audio_dir(str(tmp_path), max_mb=None, max_age_days=None) == []
    assert p.exists()


def test_prune_audio_wraps_config_and_never_raises(tmp_path, monkeypatch):
    """prune_audio() is what listener.py actually calls -- it reads AUDIO_DIR
    off the module and must swallow errors rather than break _emit."""
    m = lst()
    monkeypatch.setattr(m, "AUDIO_DIR", str(tmp_path))
    old = tmp_path / "old.wav"
    touch_wav(str(old), 10, time.time() - 999 * 86400)
    m.prune_audio({"keep_audio_max_mb": 500, "keep_audio_max_age_days": 14})
    assert not old.exists()

    # a directory that can't even be listed must not raise out of prune_audio
    monkeypatch.setattr(m, "AUDIO_DIR", str(tmp_path / "nested" / "missing"))
    m.prune_audio({"keep_audio_max_mb": 500, "keep_audio_max_age_days": 14})
