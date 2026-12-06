from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
import time

import pytest

import hub
import hub_retention
import hub_store
import managed_voice as voice
import privacy
from test_managed_host import db, history, request, tell
from test_rich_cards import api, THREAD


class SimulatedCrash(BaseException):
    pass


def start(api, db):
    request(api, db, "open")
    assert tell(api, "One turn.")[0] == 202
    return request(api, db, "next")[1]["id"]


def finish(api, db, turn):
    return request(api, db, "finish", id=turn, outcome="replied", text="One reply.")


def spoken(root):
    return [r for line in (root/"events.jsonl").read_bytes().splitlines()
            if line and (r := json.loads(line)).get("_managed_voice")]


@pytest.mark.parametrize("already_appended", [False, True])
@pytest.mark.parametrize("rotation", [False, True])
def test_restart_before_or_after_spool_append_preserves_one_voice_event(api, db, monkeypatch,
                                                                       already_appended, rotation):
    root = api.hub.root
    # Include unrelated events on each side of the reservation.
    hub_store.append_event(root, {"text":"unrelated"})
    turn = start(api, db)
    append = voice._append
    def crashed(stream, event):
        if already_appended:
            append(stream, event)
        raise SimulatedCrash()
    monkeypatch.setattr(voice, "_append", crashed)
    with pytest.raises(SimulatedCrash):
        finish(api, db, turn)
    monkeypatch.setattr(voice, "_append", append)
    assert history(api)[-1] == ("assistant", "One reply.")
    hub_store.append_event(root, {"text":"another event"})
    retired = []
    rotate = hub_retention.rotate_events
    if rotation:
        monkeypatch.setattr(hub_retention, "EVENT_MAX_BYTES", 1)
        def record_rotation(path):
            retired.extend(spoken(root))
            rotate(path)
        monkeypatch.setattr(hub_retention, "rotate_events", record_rotation)
    restarted = hub.Hub(root, render_phone=False)
    restarted.tick()
    # Retry original finish and exercise simultaneous recovery ticks.
    assert finish(api, db, turn) == (200, {"status":"recorded"})
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: voice.drain(restarted), range(8)))
    events = retired + spoken(root)
    assert len(events) == 1 and events[0]["text"] == "One reply."
    assert events[0]["_thread"] == THREAD and events[0]["_origin"] == "desk"
    assert events[0]["_reply_line"] == events[0]["_managed_voice"]
    assert request(api, db, "next")[1] == {"status":"waiting"}
    timeline = api("GET", "thread?origin=desk&thread="+THREAD)[1]["messages"]
    assert timeline[-1]["speechDelivery"] == "queued"


@pytest.mark.parametrize("operation", ["clear", "mute_unmute", "privacy_purge", "expiry", "muted_at_finish"])
def test_delayed_intent_respects_mute_clear_expiry_and_privacy(api, db, monkeypatch, operation):
    root = api.hub.root
    turn = start(api, db)
    real_drain = voice.drain
    monkeypatch.setattr(voice, "drain", lambda *_args, **_kwargs: None)
    if operation == "muted_at_finish":
        hub_store.change(root, "mute")
    assert finish(api, db, turn)[0] == 200
    if operation == "clear":
        assert api("DELETE", "cards?origin=desk&thread="+THREAD)[0] == 200
    elif operation == "mute_unmute":
        hub_store.change(root, "mute")
        hub_store.change(root, "unmute")
    elif operation == "muted_at_finish":
        hub_store.change(root, "unmute")
    elif operation == "privacy_purge":
        monkeypatch.setattr(privacy, "local_roots", lambda: ())
        privacy.selected_storage(["events"], remove=True, hub_root=root)
    else:
        now = time.time()
        monkeypatch.setattr(time, "time", lambda: now + voice.TTL + 1)
    monkeypatch.setattr(voice, "drain", real_drain)
    api.hub.tick()
    assert spoken(root) == []
    timeline = api("GET", "thread?origin=desk&thread="+THREAD)[1]["messages"]
    if operation != "clear":
        expected = {"expiry":"unconfirmed", "muted_at_finish":"muted"}.get(operation, "suppressed")
        assert timeline[-1]["speechDelivery"] == expected
    with api.hub.cards.transaction() as sql:
        assert sql.execute("SELECT count(*) FROM managed_voice").fetchone()[0] == 0


def test_parallel_drainers_read_only_the_reserved_tail(api, db, monkeypatch):
    root = api.hub.root
    with (root / "events.jsonl").open("ab") as spool:
        spool.write(b"X"*1024*1024 + b"\n")
    large_prefix = (root / "events.jsonl").stat().st_size
    turn = start(api, db)
    drain = voice.drain
    monkeypatch.setattr(voice, "drain", lambda *args, **kwargs: None)
    finish(api, db, turn)
    seen = voice._seen
    def tail(stream, row):
        assert row["offset"] >= large_prefix
        return seen(stream, row)
    monkeypatch.setattr(voice, "_seen", tail)
    with ThreadPoolExecutor(max_workers=5) as pool:
        list(pool.map(lambda _: drain(api.hub), range(8)))
    with (root / "events.jsonl").open("rb") as stream:
        stream.seek(large_prefix)
        assert len(stream.read().splitlines()) == 1


def test_replaced_spool_reports_uncertain_without_second_append(api, db, monkeypatch):
    root = api.hub.root
    turn = start(api, db)
    append = voice._append
    def stopped(stream, event):
        append(stream, event)
        raise SimulatedCrash()
    with monkeypatch.context() as patch:
        patch.setattr(voice, "_append", stopped)
        with pytest.raises(SimulatedCrash):
            finish(api, db, turn)
    # External rotation bypassed the managed append journal and destroyed its evidence.
    hub_retention.rotate_events(root / "events.jsonl")
    api.hub.tick()
    timeline = api("GET", "thread?origin=desk&thread="+THREAD)[1]["messages"]
    assert timeline[-1]["speechDelivery"] == "unconfirmed"
    assert spoken(root) == []


def test_outbox_backpressure_rolls_back_only_the_finish_and_can_be_retried(api, db, monkeypatch):
    turn = start(api, db)
    with monkeypatch.context() as patch:
        patch.setattr(voice, "MAX_PENDING", 0)
        assert finish(api, db, turn)[0] == 503
    assert history(api) == [("user", "One turn.")]
    assert request(api, db, "next")[1] == {"status":"claimed", "id":turn}
    assert finish(api, db, turn)[0] == 200
    assert len(spoken(api.hub.root)) == 1


@pytest.mark.parametrize("phase", ["before", "after"])
def test_actual_process_exit_with_sqlite_transaction_open(api, db, monkeypatch, phase):
    root = api.hub.root
    turn = start(api, db)
    with monkeypatch.context() as patch:
        patch.setattr(voice, "drain", lambda *args, **kwargs: None)
        finish(api, db, turn)
    code = """
import os, sys
from pathlib import Path
from types import SimpleNamespace
import managed_voice, rich_cards
root = Path(sys.argv[1])
append = managed_voice._append
def stop(stream, event):
    if sys.argv[2] == "after":
        append(stream, event)
    os._exit(71)
managed_voice._append = stop
managed_voice.drain(SimpleNamespace(root=root, cards=rich_cards.Cards(root, lambda *a: None)))
"""
    child = subprocess.run([sys.executable, "-c", code, str(root), phase], timeout=15, cwd=Path(__file__).resolve().parents[1] / "core")
    assert child.returncode == 71
    assert len(spoken(root)) == (phase == "after")
    restarted = hub.Hub(root, render_phone=False)
    restarted.tick()
    events = spoken(root)
    assert len(events) == 1 and events[0]["text"] == "One reply."
    assert request(api, db, "next")[1] == {"status":"waiting"}


class _CommitWindow:
    """Hold the ledger's EXCLUSIVE lock, as another connection does while it commits."""

    def __init__(self, path, hold):
        import sqlite3
        import threading
        self.db = sqlite3.connect(path, timeout=5, check_same_thread=False)
        self.db.isolation_level = None
        self.db.execute("BEGIN EXCLUSIVE")
        self.timer = threading.Timer(hold, self.db.rollback)
        self.timer.start()

    def close(self):
        self.timer.join()
        self.db.close()


def test_drainer_waits_out_another_connections_commit(api, db, monkeypatch):
    turn = start(api, db)
    with monkeypatch.context() as patch:
        patch.setattr(voice, "drain", lambda *args, **kwargs: None)
        finish(api, db, turn)
    window = _CommitWindow(api.hub.cards.path, 0.2)
    try:
        voice.drain(api.hub)
    finally:
        window.close()
    assert len(spoken(api.hub.root)) == 1


def test_committed_finish_is_not_reported_unavailable_when_the_drain_is_busy(api, db, monkeypatch):
    import sqlite3
    turn = start(api, db)
    def busy(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(voice, "drain", busy)
    status, body = finish(api, db, turn)
    assert status == 200, body
    assert history(api)[-1] == ("assistant", "One reply.")
    monkeypatch.undo()
    api.hub.next_managed_voice = 0
    api.hub.tick()
    assert len(spoken(api.hub.root)) == 1
