"""Local storage regressions. All writes go into individual temp directories."""
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from hook import inject
from hook.auxiliary_log import LOG_CAP
import listener
import localchat
import mcp_install
from settings_lock import settings_lock
import t3watch

from suite_support import WAIT_TIMEOUT


def test_c2_listener_default_preserves_old_wavs_and_honors_opt_in(tmp_path, monkeypatch):
    config = tmp_path / "settings.json"
    monkeypatch.setenv("HEARWIRE_CONFIG", str(config))
    monkeypatch.setattr(listener, "CONFIG", str(tmp_path / "defaults.json"))
    monkeypatch.setattr(listener, "INBOX", str(tmp_path))
    monkeypatch.setattr(listener, "LOG", str(tmp_path / "listener.log"))
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    old = audio_dir / "old.wav"
    old.write_bytes(b"legacy")
    os.utime(old, (1, 1))
    monkeypatch.setattr(listener, "AUDIO_DIR", str(audio_dir))
    monkeypatch.setitem(sys.modules, "sounddevice", object())
    monkeypatch.setitem(sys.modules, "numpy", object())
    def halt(*args):
        raise RuntimeError("before mic")
    monkeypatch.setattr(listener, "Vad", halt)
    with pytest.raises(RuntimeError, match="before mic"):
        listener.Listener()
    obj = listener.Listener.__new__(listener.Listener)
    obj.c = listener.cfg()
    obj._emit("private phrase", 1, .1, object())
    assert list(audio_dir.iterdir()) == [old]
    assert old.read_bytes() == b"legacy"
    assert "private phrase" not in (tmp_path / "listener.log").read_text()
    config.write_text('{"keep_audio": true, "keep_audio_max_age_days": 0}')
    obj.c = listener.cfg()
    written = []
    monkeypatch.setitem(sys.modules, "soundfile", SimpleNamespace(write=lambda *a, **k: written.append(a)))
    obj._emit("another phrase", 1, .1, object())
    assert written and written[0][0].endswith(".wav")


@pytest.mark.parametrize("module", [listener, inject])
def test_h5_diagnostic_log_cap(tmp_path, monkeypatch, module):
    path = tmp_path / "hearwire.log"
    monkeypatch.setattr(module, "LOG", str(path))
    previous = b"x" * LOG_CAP
    path.write_bytes(previous)
    module.log("bounded diagnostic")
    assert path.stat().st_size <= LOG_CAP
    assert path.with_suffix(".log.old").read_bytes() == previous
    assert "bounded diagnostic" in path.read_text()


def test_h5_inject_logs_delivery_without_transcript(tmp_path, monkeypatch):
    path = tmp_path / "log"
    monkeypatch.setattr(inject, "INBOX", str(tmp_path))
    monkeypatch.setattr(inject, "LOG", str(path))
    monkeypatch.setattr(inject, "cfg", lambda: inject.DEFAULTS)
    monkeypatch.setattr(inject, "target", lambda settings: "%1")
    monkeypatch.setattr(inject, "send", lambda *a: True)
    def finish(seconds):
        raise RuntimeError("finished")
    monkeypatch.setattr(inject.time, "sleep", finish)
    (tmp_path / "one.json").write_text(json.dumps({"text": "private phrase"}))
    with pytest.raises(RuntimeError, match="finished"):
        inject.run()
    assert not (tmp_path / "one.json").exists()
    assert "chars" in path.read_text() and "private phrase" not in path.read_text()


def test_m7_retention_delete_and_clear(tmp_path, monkeypatch):
    monkeypatch.setattr(localchat, "DB", tmp_path / "chat.sqlite")
    monkeypatch.setattr(localchat, "MAX_THREADS", 2)
    monkeypatch.setattr(localchat, "MAX_TURNS", 4)
    old, keep, last = [localchat.create("m") for i in range(3)]
    assert localchat.thread(old) is None
    for i in range(5):
        localchat.reply(keep, str(i), ask=lambda *a: "answer")
    assert [m["text"] for m in localchat.messages(keep)] == ["3", "answer", "4", "answer"]
    assert localchat.cli(["--delete", keep]) == 0
    assert localchat.thread(keep) is None and not localchat.messages(keep)
    assert localchat.thread(last)
    assert localchat.cli(["--clear"]) == 0 and localchat.threads() == []


def test_m7_deleted_pending_reply_stays_deleted(tmp_path):
    db = tmp_path / "chat.sqlite"
    tid = localchat.create("m", path=db)
    def ask(*args):
        assert localchat.delete(tid, db)
        return "late answer"
    spoken = []
    assert not localchat.reply(tid, "question", db, ask=ask, speak=spoken.append)[0]
    assert not spoken and not localchat.messages(tid, path=db)


def test_l3_l5_watcher_caps_snapshot_and_cleans_failed_write(tmp_path, monkeypatch):
    path = tmp_path / "watch.json"
    monkeypatch.setattr(t3watch, "MAX_CHECKPOINTS", 2)
    w = t3watch.Watcher(None, state=path)
    w.state["done"] = dict(a=1, b=2, c=3)
    w._save()
    assert json.loads(path.read_text())["done"] == dict(b=2, c=3)
    before = path.read_bytes()
    def fail(*args):
        raise OSError("replace failed")
    monkeypatch.setattr(t3watch.os, "replace", fail)
    with pytest.raises(OSError):
        w._save()
    assert list(tmp_path.iterdir()) == [path] and path.read_bytes() == before


def test_m5_advisory_lock_excludes_and_releases_after_exit(tmp_path):
    settings = tmp_path / "settings.json"
    with settings_lock(settings), pytest.raises(FileExistsError):
        mcp_install._commit(settings, None, b"{}")
    script = ("from settings_lock import settings_lock; import os, sys; from pathlib import Path; "
              "lock = settings_lock(Path(sys.argv[1])); lock.__enter__(); os._exit(0)")
    subprocess.run([sys.executable, "-c", script, str(settings)], check=True, timeout=WAIT_TIMEOUT,
                   cwd=Path(__file__).resolve().parents[1] / "core")
    mcp_install._commit(settings, None, b"{}")
    assert settings.read_bytes() == b"{}"


def test_m7_version_zero_store_is_trimmed_on_open(tmp_path, monkeypatch):
    db = tmp_path / "legacy.sqlite"
    monkeypatch.setattr(localchat, "MAX_TURNS", 2)
    first = localchat.create("m", path=db)
    second = localchat.create("m", path=db)
    with localchat.connect(db) as con:
        con.execute("PRAGMA user_version = 0")
        for tid in (first, second, second, second):
            con.execute("INSERT INTO turns (thread,role,text,status,at) VALUES (?, 'user', ?, 'done', 0)",
                        (tid, "x" * 100))
    monkeypatch.setattr(localchat, "MAX_THREADS", 1)
    monkeypatch.setattr(localchat, "TEXT_MAX", 10)
    assert not localchat.thread(first, db)
    assert [m["text"] for m in localchat.messages(second, path=db)] == ["x" * 10] * 2


def test_l3_overflow_keeps_history_silent_and_tracks_new_runs(tmp_path, monkeypatch):
    from test_t3watch import NOW, T3, cycle, watcher
    monkeypatch.setattr(t3watch, "MAX_CHECKPOINTS", 1)
    db = T3(tmp_path / "state.sqlite")
    spoken = []
    for tid in ("first", "second"):
        db.thread(tid)
        db.run(tid, 1)
    cycle(watcher(tmp_path, spoken))
    w = watcher(tmp_path, spoken, clock=lambda: NOW + 5)
    cycle(w)
    assert not spoken
    db.run("first", 2, at=NOW + 5)
    cycle(w)
    assert [s["thread"] for s in spoken] == ["first"]
