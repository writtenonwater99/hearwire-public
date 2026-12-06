"""Local filesystem regressions for the hub's live-delivery retention."""
from contextlib import closing
import json
import os
import time
from types import SimpleNamespace

import pytest
import hub_retention as retention
import hub_store as store
from inbox import Inbox


def test_rotating_events_preserves_open_tail_and_new_appends(tmp_path, monkeypatch):
    store.initialize(tmp_path)
    path = tmp_path / "events.jsonl"
    path.write_bytes(b"old text\n")
    monkeypatch.setattr(retention, "EVENT_MAX_BYTES", 4)
    original = retention.rotate_events

    def append_before_swap(target):
        with target.open("ab", buffering=0) as writer:
            writer.write(b"legacy append\n")
        original(target)

    monkeypatch.setattr(retention, "rotate_events", append_before_swap)
    with retention.open_tail(path) as old:
        retention.sweep(tmp_path)
        assert path.read_bytes() == b""
        with path.open("ab", buffering=0) as writer:
            writer.write(b"fresh\n")
        assert old.read() == b"old text\nlegacy append\n"
        assert path.read_bytes() == b"fresh\n"


def test_small_spool_is_removed_after_delivery_grace(tmp_path):
    store.initialize(tmp_path)
    path = tmp_path / "events.jsonl"
    store.append_event(tmp_path, {"text": "hello"})
    retention.sweep(tmp_path)
    assert b"hello" in path.read_bytes()
    past = time.time() - retention.EVENT_GRACE_S - 1
    os.utime(path, (past, past))
    retention.sweep(tmp_path)
    assert path.read_bytes() == b""


def test_sweep_removes_sessions_text_and_preserves_racing_appends(tmp_path, monkeypatch):
    store.initialize(tmp_path)
    now = time.time()
    path = tmp_path / "sessions.jsonl"
    rows = [dict(origin="me", thread="current", at=now, last="private"),
            dict(origin="me", thread="expired", at=now - store.SESSION_TTL_S - 1)]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    original = store._restore_sessions

    def concurrent_append(target, batch, now):
        with path.open("ab", buffering=0) as writer:
            writer.write((json.dumps(dict(origin="me", thread="new", at=now, t3=True)) + "\n").encode())
        original(target, batch, now)

    monkeypatch.setattr(store, "_restore_sessions", concurrent_append)
    retention.sweep(tmp_path, startup=True)
    assert "private" not in path.read_text() and "expired" not in path.read_text()
    assert {row["thread"] for row in store.sessions(tmp_path)} == {"current", "new"}


def test_standalone_hooks_schedule_session_cleanup_without_waiting(tmp_path):
    now = time.time()
    path = tmp_path / "sessions.jsonl"
    path.write_text(json.dumps(dict(origin="me", thread="old", at=now - store.SESSION_TTL_S - 1)) + "\n")
    pending = []
    store.schedule_session_compaction(tmp_path, pending.append)
    store.schedule_session_compaction(tmp_path, pending.append)
    command, = pending
    assert command[2:] == [str(tmp_path), "compact-sessions"]
    assert path.stat().st_size > 0
    assert store.compact_sessions(tmp_path) == {}
    assert path.read_bytes() == b""


def test_startup_and_periodic_cleanup(tmp_path):
    store.initialize(tmp_path)
    replies = tmp_path / "replies"
    replies.mkdir()
    temporary = [tmp_path / "render" / "utterance-a.wav", replies / ("a" * 32 + ".json")]
    staging = tmp_path / "render" / "phone-work"
    staging.mkdir()
    (staging / "summary.json").write_text("private")
    for path in temporary:
        path.write_bytes(b"private")
    key = "b" * 32
    audio = tmp_path / "audio" / (key + ".m4a")
    audio.write_bytes(b"clip")
    inbox = Inbox(tmp_path, "desk")
    retention.sweep(tmp_path, startup=True)
    assert not staging.exists() and all(not path.exists() for path in temporary)
    assert inbox.clip(key) and inbox.clip("../unrelated") is None
    for path in [audio, *temporary]:
        path.touch()
        past = time.time() - store.AUDIO_TTL_S - 1
        os.utime(path, (past, past))
    assert inbox.clip(key) is None
    retention.sweep(tmp_path)
    assert all(not path.exists() for path in [audio, *temporary])


def test_follow_drains_old_and_new_generations_once(tmp_path, monkeypatch):
    import threading
    from hub import follow

    store.initialize(tmp_path)
    path = tmp_path / "events.jsonl"
    reader = follow(path, threading.Event())
    try:
        assert next(reader) is None
        store.append_event(tmp_path, {"text": "before rotation"})
        monkeypatch.setattr(retention, "EVENT_MAX_BYTES", 4)
        retention.sweep(tmp_path)
        store.append_event(tmp_path, {"text": "after rotation"})
        assert json.loads(next(reader))["text"] == "before rotation"
        assert next(reader) is None
        assert json.loads(next(reader))["text"] == "after rotation"
        assert next(reader) is None
    finally:
        reader.close()


@pytest.mark.parametrize('denials', [3, None], ids=['transient', 'permanent'])
def test_windows_tail_bounds_successor_permission_retries(tmp_path, monkeypatch, denials):
    import hub
    from hook import file_wake

    store.initialize(tmp_path)
    path = tmp_path / 'events.jsonl'
    original_open = retention.open_tail
    rotated = False
    attempts = 0
    now = 0.0

    def open_tail(target):
        nonlocal attempts
        if rotated:
            attempts += 1
            if denials is None or attempts <= denials:
                raise PermissionError('successor access denied')
        return original_open(target)

    def wait(seconds):
        nonlocal now
        now += seconds
        assert now <= 4, 'tail exceeded the retry window'

    monkeypatch.setattr(retention, 'open_tail', open_tail)
    monkeypatch.setattr(hub, 'os', SimpleNamespace(name='nt', path=os.path, fstat=os.fstat))
    monkeypatch.setattr(hub, 'monotonic', lambda: now)
    monkeypatch.setattr(file_wake, 'open_watch', lambda *args, **kwargs: None)
    stop = SimpleNamespace(is_set=lambda: False, wait=wait)
    with closing(hub.follow(path, stop)) as reader:
        assert next(reader) is None
        retention.rotate_events(path)
        store.append_event(tmp_path, {'text': 'successor record'})
        rotated = True
        records = (record for record in reader if record is not None)
        if denials is None:
            with pytest.raises(PermissionError, match='successor access denied'):
                next(records)
            assert now == pytest.approx(3)
            assert attempts > 1
        else:
            assert json.loads(next(records))['text'] == 'successor record'
            assert attempts == denials + 1
