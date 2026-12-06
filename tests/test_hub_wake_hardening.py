"""Playback receipts never take the cards write lock or crash serve(); one device cannot hold every SSE slot."""
from contextlib import ExitStack, closing
import json
import sqlite3
import time

import pytest

import hub
import rich_cards as rc
from test_rich_cards import CID, THREAD, api, publish, register  # noqa: F401  (api is a fixture)


def hold_write_lock(path):
    """Another process mid-transaction: BEGIN IMMEDIATE holds the RESERVED lock."""
    db = sqlite3.connect(path, timeout=0, isolation_level=None)
    db.execute("BEGIN IMMEDIATE")
    return db


def test_playback_receipt_reads_cards_while_a_writer_holds_the_lock(api):
    register(api)
    publish(api)
    h = api.hub
    h.cards.voice = True
    with closing(hold_write_lock(h.cards.path)):
        started = time.monotonic()
        assert h.complete_playback(h.last_owner[0], "2" * 32, "desk", THREAD, CID)
        assert time.monotonic() - started < 2  # transaction() would wait 5 s, then raise
    assert h.cards.capture[:3] == (CID, "desk", THREAD)
    assert h.cards.capture[3] is not None  # the pending ask was found through the read-only lookup


def test_readonly_session_and_card_reads_match_the_sweep(api):
    register(api)
    publish(api)
    cards = api.hub.cards
    native = []
    assert cards.sessions(native, readonly=True) == cards.sessions(native)
    assert cards.lookup(CID, "desk", readonly=True)["state"] == "pending"
    with closing(sqlite3.connect(cards.path)) as db, db:
        db.execute("UPDATE cards SET at=?", (time.time() - rc.ASK_TTL - 1,))
    assert cards.lookup(CID, "desk", readonly=True)["state"] == "expired"
    with closing(sqlite3.connect(cards.path)) as db, db:
        db.execute("UPDATE cards SET at=?", (time.time() - rc.DAY - 1,))
        db.execute("UPDATE sessions SET at=?", (time.time() - rc.DAY - 1,))
    with pytest.raises(rc.CardError, match="unknown_card"):
        cards.lookup(CID, "desk", readonly=True)
    assert cards.sessions([], readonly=True) == []
    with pytest.raises(rc.CardError, match="unknown_card"):
        cards.lookup(CID, "other", readonly=True)


def test_readonly_snapshot_never_writes(api):
    register(api)
    cards = api.hub.cards
    before = cards.path.read_bytes()
    with cards.snapshot() as db, pytest.raises(sqlite3.OperationalError):
        db.execute("DELETE FROM sessions")
    assert cards.path.read_bytes() == before


def desktop_event(device="desk-pc"):
    return dict(hook_event_name="PlaybackComplete", device=device, line="2" * 32, origin="desk", thread=THREAD,
                _spooled_at=time.time())


def test_sqlite_contention_at_the_desktop_playback_receipt_does_not_raise(api, monkeypatch, capsys):
    h = api.hub
    monkeypatch.setattr(h, "changed", lambda: None)
    h.last_owner = ("desk-pc", False)
    h.last_devices = [dict(id="desk-pc", transport="ssh")]
    monkeypatch.setattr(h.reply_windows, "take_offer", lambda *_, **__: ("desk", THREAD, None))

    def locked(*_):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(h.cards, "sessions", lambda *_, **__: locked())
    assert h.desktop_playback(desktop_event()) is None
    assert "playback receipt" in capsys.readouterr().err


def test_serve_loop_survives_sqlite_contention(api, monkeypatch):
    h = api.hub
    seen = []

    def accept(event):
        seen.append(event)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(h, "accept", accept)
    monkeypatch.setattr(h, "tick", lambda: None)
    h.run(iter([json.dumps(desktop_event()), json.dumps(desktop_event())]))
    assert len(seen) == 2


def test_one_device_cannot_hold_more_than_its_stream_cap(api):
    h = api.hub
    with ExitStack() as stack:
        phone = [stack.enter_context(h.subscribe("phone", sse=True)) for _ in range(hub.MAX_DEVICE_STREAMS)]
        tablet = stack.enter_context(h.subscribe("tablet", sse=True))
        assert all(client in h.clients for client in phone)
        newest = stack.enter_context(h.subscribe("phone", sse=True))
        # The oldest stream for that device is evicted and woken; other streams and devices keep theirs.
        assert phone[0] not in h.clients
        drained = []
        while not phone[0].empty():
            drained.append(phone[0].get_nowait())
        assert drained[-1] is None
        assert all(client in h.clients for client in phone[1:] + [newest, tablet])
        assert h.device_streams["phone"] == phone[1:] + [newest]
        assert sum(1 for device in h.clients.values() if device == "phone") == hub.MAX_DEVICE_STREAMS
    assert h.device_streams == {} and not h.clients


def test_evicted_stream_ends_its_sse_loop(api):
    """A real /v1/events stream closes once a newer stream from the same device evicts it."""
    import hashlib
    import threading
    from http.client import HTTPConnection
    from http.server import ThreadingHTTPServer

    h = api.hub
    hub.store.write(h.root / "tokens.json", json.dumps({hashlib.sha256(b"app").hexdigest(): {"device": "phone"}}))
    with ThreadingHTTPServer(("127.0.0.1", 0), hub.Handler) as server:
        server.hub = h
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            def stream():
                conn = HTTPConnection(*server.server_address, timeout=10)
                conn.request("GET", "/v1/events", headers={"Authorization": "Bearer app",
                                                           "Accept": "text/event-stream"})
                response = conn.getresponse()
                assert response.status == 200
                response.readline()
                return conn, response

            first = stream()
            deadline = time.monotonic() + 5
            while not h.device_streams.get("phone") and time.monotonic() < deadline:
                time.sleep(0.01)
            others = [stream() for _ in range(hub.MAX_DEVICE_STREAMS)]
            started = time.monotonic()
            assert first[1].read() is not None  # returns at EOF once the evicted loop exits
            assert time.monotonic() - started < 5
            deadline = time.monotonic() + 5
            while len(h.device_streams.get("phone", ())) != hub.MAX_DEVICE_STREAMS and time.monotonic() < deadline:
                time.sleep(0.01)
            assert len(h.device_streams["phone"]) == hub.MAX_DEVICE_STREAMS
            for conn, _ in [first, *others]:
                conn.close()
        finally:
            h.stop.set()
            server.shutdown()
