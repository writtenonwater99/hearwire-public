"""Authorized, pageable T3 thread inventory.

Two layers share one contract:

- The origin reads its own projection DB with a keyset query ``(updated_at, thread_id)``,
  deleted excluded, archive filtered, so it can page threads older than the 200 / 30-day
  inbox snapshot and reach archived threads.
- The hub serves ``GET /v1/threads`` per origin, relaying that query behind the same
  desktop scope that governs ``/v1/thread`` and ``POST /v1/threads``, and it can open an
  older result through the ordinary read path.

The machine boundary is stubbed exactly like the desktop thread journey: assertions read
the relayed command and the synthetic projection, never a live T3 install.
"""

import hashlib
import json
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from threading import Thread
from unittest.mock import Mock

import pytest

import device_scope
import hub
import hub_store as store
import inbox_t3
from suite_support import WAIT_TIMEOUT


# --- origin-side keyset pagination -------------------------------------------

def stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")


def delegated_thread_id():
    """The canonical native T3 delegated-thread id (percent-encoded colon components)."""
    return f"thread:delegated-task:command%3Amcp%3A{uuid.uuid4()}%3Adelegate-task%3A{uuid.uuid4()}"


@pytest.fixture
def projection(tmp_path):
    path = tmp_path / "inventory.sqlite"
    writer = sqlite3.connect(path)
    writer.executescript("""
        CREATE TABLE projection_projects(project_id TEXT PRIMARY KEY, title TEXT);
        INSERT INTO projection_projects VALUES ('p', 'Display Name');
        CREATE TABLE orchestration_v2_projection_threads (
            thread_id TEXT PRIMARY KEY, project_id, title, provider_instance_id, default_provider,
            updated_at TEXT, archived_at, deleted_at, payload_json);
        CREATE TABLE orchestration_v2_projection_runs (
            run_id TEXT PRIMARY KEY, thread_id, ordinal INTEGER, status);
        CREATE TABLE orchestration_v2_projection_runtime_requests (
            runtime_request_id TEXT PRIMARY KEY, thread_id, status, created_at);
    """)
    yield writer, path
    writer.close()


def insert_thread(writer, tid, at, title="Title", *, archived=None, deleted=None, payload=None):
    writer.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?, 'p', ?, 'codex', 'driver', ?, ?, ?, ?)",
        (tid, title, stamp(at), archived, deleted, json.dumps(payload or {})))


def test_inventory_pages_over_200_rows_without_duplicates(projection):
    writer, path = projection
    now = int(time.time())
    for i in range(205):
        insert_thread(writer, f"t{i:03d}", now - i, title=f"Thread {i}")
    writer.commit()
    seen, cursor = [], None
    for _ in range(3):
        rows, cursor, has_more = inbox_t3.inventory(path, cursor=cursor, limit=100, archived="all")
        seen.extend(r["thread"] for r in rows)
    assert has_more is False
    assert len(seen) == 205 and len(set(seen)) == 205
    assert seen == [f"t{i:03d}" for i in range(205)]


def test_inventory_includes_old_threads_and_filters_archive_and_deleted(projection):
    writer, path = projection
    now = int(time.time())
    insert_thread(writer, "old", now - inbox_t3.AGE - 100)          # older than 30 days
    insert_thread(writer, "new", now)
    insert_thread(writer, "archived", now - 1, archived=stamp(now))
    insert_thread(writer, "deleted", now - 2, deleted=stamp(now))
    writer.commit()
    active, _, _ = inbox_t3.inventory(path, limit=50, archived="active")
    assert [r["thread"] for r in active] == ["new", "old"]
    archived, _, _ = inbox_t3.inventory(path, limit=50, archived="archived")
    assert [r["thread"] for r in archived] == ["archived"]
    assert {r["thread"] for r in archived} == {"archived"}
    everything, _, _ = inbox_t3.inventory(path, limit=50, archived="all")
    assert {r["thread"] for r in everything} == {"new", "old", "archived"}


def test_inventory_duplicate_titles_and_identical_timestamps_are_distinct(projection):
    writer, path = projection
    now = int(time.time())
    insert_thread(writer, "aaa", now, title="Same title")
    insert_thread(writer, "bbb", now, title="Same title")   # identical updated_at: tie-breaker
    writer.commit()
    rows, _, _ = inbox_t3.inventory(path, limit=50, archived="all")
    assert [(r["thread"], r["title"]) for r in rows] == [("bbb", "Same title"), ("aaa", "Same title")]


def test_inventory_cursor_skips_a_thread_that_moves_ahead_during_traversal(projection):
    writer, path = projection
    now = int(time.time())
    for i, tid in enumerate(("a", "b", "c", "d", "e")):
        insert_thread(writer, tid, now - i)
    writer.commit()
    rows, cursor, has_more = inbox_t3.inventory(path, limit=2, archived="all")
    assert [r["thread"] for r in rows] == ["a", "b"] and has_more
    # 'd' updates and moves ahead of the 'b' cursor during traversal.
    writer.execute("UPDATE orchestration_v2_projection_threads SET updated_at=? WHERE thread_id='d'",
                   (stamp(now + 10),))
    writer.commit()
    seen = [r["thread"] for r in rows]
    page2, _, has_more2 = inbox_t3.inventory(path, cursor=cursor, limit=2, archived="all")
    seen.extend(r["thread"] for r in page2)
    assert len(seen) == len(set(seen)) and "a" not in page2 and "b" not in page2
    assert [r["thread"] for r in page2] == ["c", "e"] and has_more2 is False


def test_inventory_phases_from_runs_and_requests(projection):
    writer, path = projection
    now = int(time.time())
    for tid in ("working", "needs", "finished", "idle"):
        insert_thread(writer, tid, now)
    writer.execute("INSERT INTO orchestration_v2_projection_runs VALUES ('rw','working',1,'running')")
    writer.execute("INSERT INTO orchestration_v2_projection_runs VALUES ('rf','finished',1,'completed')")
    writer.execute("INSERT INTO orchestration_v2_projection_runtime_requests VALUES ('q','needs','pending',NULL)")
    writer.commit()
    rows, _, _ = inbox_t3.inventory(path, limit=50, archived="all")
    phases = {r["thread"]: r["phase"] for r in rows}
    assert phases == {"working": "working", "needs": "needs", "finished": "finished", "idle": "idle"}


def test_inventory_cursor_roundtrips_a_delegated_id_at_the_page_boundary(projection):
    writer, path = projection
    now = int(time.time())
    delegated = delegated_thread_id()
    for i, tid in enumerate(("a", "b", delegated, "older")):
        insert_thread(writer, tid, now - i)
    writer.commit()
    # The delegated id lands on the last row of the page, so its exact id is in the cursor.
    rows, cursor, has_more = inbox_t3.inventory(path, limit=3, archived="all")
    assert [r["thread"] for r in rows] == ["a", "b", delegated] and has_more
    assert store.NATIVE_THREAD.fullmatch(delegated) and not store.THREAD.fullmatch(delegated)
    # The next page decodes the same bytes and resumes after the boundary row.
    page2, _, has_more2 = inbox_t3.inventory(path, cursor=cursor, limit=3, archived="all")
    assert [r["thread"] for r in page2] == ["older"] and has_more2 is False
    edge = inbox_t3.decode_cursor(cursor)
    assert edge["t"] == delegated   # the id survives encode -> decode verbatim


def test_inventory_cursor_roundtrips_a_long_native_id_beyond_256_chars(projection):
    writer, path = projection
    now = int(time.time())
    prefix = "thread:delegated-task:command%3Amcp%3A"
    long_id = prefix + "x" * (256 - len(prefix))
    assert len(long_id) == 256 and store.NATIVE_THREAD.fullmatch(long_id)
    insert_thread(writer, long_id, now)
    insert_thread(writer, "older", now - 1)
    writer.commit()
    rows, cursor, has_more = inbox_t3.inventory(path, limit=1, archived="all")
    assert rows[0]["thread"] == long_id and has_more
    # A 256-character id plus timestamp overflows the old 256-character token, but stays
    # within the shared bound shared by every producer and consumer.
    assert len(cursor) > 256 and len(cursor) <= store.CURSOR_MAX
    page2, _, _ = inbox_t3.inventory(path, cursor=cursor, limit=1, archived="all")
    assert [r["thread"] for r in page2] == ["older"]


def test_inventory_archive_scopes_preserve_native_delegated_ids(projection):
    writer, path = projection
    now = int(time.time())
    active_id, archived_id = delegated_thread_id(), delegated_thread_id()
    insert_thread(writer, active_id, now)
    insert_thread(writer, archived_id, now - 1, archived=stamp(now))
    writer.commit()
    active, _, _ = inbox_t3.inventory(path, limit=50, archived="active")
    assert [r["thread"] for r in active] == [active_id]
    archived, _, _ = inbox_t3.inventory(path, limit=50, archived="archived")
    assert [r["thread"] for r in archived] == [archived_id]
    everything, _, _ = inbox_t3.inventory(path, limit=50, archived="all")
    assert {r["thread"] for r in everything} == {active_id, archived_id}


def test_inventory_skips_unsupported_stored_ids_without_stalling(projection):
    writer, path = projection
    now = int(time.time())
    # A stored thread_id outside the native grammar sits between two valid neighbours.
    for i, tid in enumerate(("first", "bad+id", "second", "third")):
        insert_thread(writer, tid, now - i)
    writer.commit()
    rows, cursor, has_more = inbox_t3.inventory(path, limit=2, archived="all")
    assert [r["thread"] for r in rows] == ["first", "second"] and has_more
    # The cursor is bound to the last *valid* row, so the older valid row stays reachable.
    page2, _, has_more2 = inbox_t3.inventory(path, cursor=cursor, limit=2, archived="all")
    assert [r["thread"] for r in page2] == ["third"] and has_more2 is False
    # The unsupported id never appears and never becomes a boundary.
    everything, _, _ = inbox_t3.inventory(path, limit=50, archived="all")
    assert [r["thread"] for r in everything] == ["first", "second", "third"]


def test_origin_serves_list_and_reply_passes_relay_validation(projection, monkeypatch):
    import relay_writes
    import talkback

    writer, path = projection
    now = int(time.time())
    insert_thread(writer, "t1", now, title="One")
    writer.commit()
    monkeypatch.setattr(inbox_t3, "t3_db", lambda: path)
    record = dict(kind="t3_remote", op="list", limit=50, archived="all",
                  id="a" * 32, at=time.time(), to="desk")
    result = talkback.handle(record, "desk")
    assert result["status"] == "ok"
    data = result["data"]
    assert [r["thread"] for r in data["threads"]] == ["t1"]
    assert data["hasMore"] is False and data["nextCursor"] is None
    # The origin's reply satisfies the strict relay reply schema the hub enforces.
    assert relay_writes.reply_data(dict(record, kind="t3_remote"), data)
    # Invalid cursor/archive filters are refused by the request decoder.
    assert talkback.handle(dict(record, cursor="not-base64url!!"), "desk")["status"] == "failed"
    assert talkback.handle(dict(record, archived="bogus"), "desk")["status"] == "failed"
    # A missing projection reports unsupported, not a crash.
    monkeypatch.setattr(inbox_t3, "t3_db", lambda: path.parent / "absent.sqlite")
    assert talkback.handle(record, "desk") == {"id": record["id"], "kind": "reply", "status": "ok",
                                               "data": {"code": "unsupported"}}


# --- hub wire contract -------------------------------------------------------

DESK = "desk"
MAC = "mac"
DESK_TOKEN = "desk-token"
MAC_TOKEN = "mac-token"

ROW = dict(thread="t1", title="Refactor", project="Budget", agent="codex", model="m", at=1.0,
           phase="idle", archived=False, settled=False, pinned=False, parent=None, snoozed_until=None)


def token_registry(root, entries):
    store.write(root / "tokens.json", json.dumps(
        {hashlib.sha256(token.encode()).hexdigest(): entry for token, entry in entries.items()}),
        private=True)


def seed_catalog(root, origin, *, features=("list",), t3=True, observed=None):
    folder = root / "catalogs"
    folder.mkdir(exist_ok=True)
    cat = dict(origin=origin, name=origin, observed=time.time() if observed is None else observed,
               rev="r1", t3=t3)
    if features:
        cat["t3Remote"] = dict(features=list(features), runtimeModes=[], models=[])
    (folder / (origin + ".json")).write_text(json.dumps(cat))


@pytest.fixture
def hub_root(tmp_path):
    root = tmp_path / "spool"
    root.mkdir(parents=True, exist_ok=True)
    store.write(root / "devices.json", json.dumps([
        dict(id="desk", name="Windows desktop", platform="windows", form="desktop"),
        dict(id="mac", name="MacBook", platform="macos", form="desktop"),
    ]))
    token_registry(root, {
        DESK_TOKEN: {"name": "Windows tray", "device": "desk", "form": "desktop"},
        MAC_TOKEN: {"name": "Mac menu bar", "device": "mac", "form": "desktop"},
    })
    return root


@pytest.fixture
def hub_service(hub_root, monkeypatch):
    service = hub.Hub(hub_root, render_phone=False, verification=Mock())
    monkeypatch.setattr(device_scope, "settings", lambda: {})
    return service


@pytest.fixture
def server(hub_service):
    with ThreadingHTTPServer(("127.0.0.1", 0), hub.Handler) as httpd:
        httpd.hub = hub_service
        worker = Thread(target=httpd.serve_forever, daemon=True)
        worker.start()
        try:
            yield httpd
        finally:
            httpd.shutdown()
            worker.join(WAIT_TIMEOUT)


def request(server, method, path, *, token=DESK_TOKEN):
    conn = HTTPConnection(*server.server_address, timeout=WAIT_TIMEOUT)
    conn.request(method, path, headers={"Authorization": "Bearer " + token})
    with conn.getresponse() as response:
        return response.status, json.load(response)


def test_inventory_endpoint_is_scoped_and_relays_the_op(server, hub_root, monkeypatch):
    seed_catalog(hub_root, "desk", features=["list"])
    seed_catalog(hub_root, "mac", features=["list"])
    calls = []

    def command(root, record, wait=None, kind="read"):
        calls.append(record)
        return {"status": "ok", "data": {"threads": [dict(ROW)], "nextCursor": "abc", "hasMore": True}}

    monkeypatch.setattr(store, "read", command)
    status, body = request(server, "GET", "/v1/threads?origin=desk")
    assert status == 200
    assert body["origin"] == "desk" and body["archived"] == "active"
    assert body["threads"] == [dict(ROW)]
    assert body["nextCursor"] == "abc" and body["hasMore"] is True
    assert calls[-1]["op"] == "list" and calls[-1]["to"] == "desk"
    assert calls[-1]["limit"] == 50 and calls[-1]["archived"] == "active"

    # A sibling origin is refused by scope before any catalog work.
    assert request(server, "GET", "/v1/threads?origin=mac")[0] == 403

    # A cross-machine grant widens the list to the permitted origin.
    cfg = {"desktop_cross_machine": ["desk"]}
    monkeypatch.setattr(device_scope, "settings", lambda: cfg)
    assert request(server, "GET", "/v1/threads?origin=mac")[0] == 200
    assert calls[-1]["to"] == "mac"


def test_inventory_endpoint_clamps_limit_and_forwards_archive_and_cursor(server, hub_root, monkeypatch):
    seed_catalog(hub_root, "desk", features=["list"])
    calls = []

    def command(root, record, wait=None, kind="read"):
        calls.append(record)
        return {"status": "ok", "data": {"threads": [], "nextCursor": None, "hasMore": False}}

    monkeypatch.setattr(store, "read", command)
    status, _ = request(server, "GET", "/v1/threads?origin=desk&limit=9999&archived=archived&cursor=abc123")
    assert status == 200
    record = calls[-1]
    assert record["limit"] == inbox_t3.INVENTORY_MAX and record["archived"] == "archived"
    assert record["cursor"] == "abc123"


def test_inventory_endpoint_rejects_invalid_input(server, hub_root, monkeypatch):
    seed_catalog(hub_root, "desk", features=["list"])
    monkeypatch.setattr(store, "read", lambda *a, **k: {
        "status": "ok", "data": {"threads": [], "nextCursor": None, "hasMore": False}})
    assert request(server, "GET", "/v1/threads?origin=desk&archived=bogus")[0] == 400
    assert request(server, "GET", "/v1/threads?origin=desk&limit=abc")[0] == 400
    assert request(server, "GET", "/v1/threads?origin=desk&cursor=!!not-base64url")[0] == 400


def test_inventory_endpoint_reports_offline_unsupported_and_unknown(server, hub_root, monkeypatch):
    monkeypatch.setattr(device_scope, "settings", lambda: {"desktop_cross_machine": ["desk"]})
    monkeypatch.setattr(store, "read", lambda *a, **k: {
        "status": "ok", "data": {"threads": [], "nextCursor": None, "hasMore": False}})
    seed_catalog(hub_root, "offline", features=["list"], observed=time.time() - 600)
    assert request(server, "GET", "/v1/threads?origin=offline")[0] == 504
    seed_catalog(hub_root, "oldpeer", features=["detail"])   # older peer: no list feature
    assert request(server, "GET", "/v1/threads?origin=oldpeer")[0] == 409
    assert request(server, "GET", "/v1/threads?origin=ghost")[0] == 404


def test_inventory_endpoint_maps_relay_failure_and_code(server, hub_root, monkeypatch):
    seed_catalog(hub_root, "desk", features=["list"])
    monkeypatch.setattr(store, "read", lambda *a, **k: {"status": "queued"})
    assert request(server, "GET", "/v1/threads?origin=desk")[0] == 504
    monkeypatch.setattr(store, "read", lambda *a, **k: {"status": "ok", "data": {"code": "unsupported"}})
    assert request(server, "GET", "/v1/threads?origin=desk")[0] == 409


def test_thread_opens_and_reads_an_older_result(server, hub_root, monkeypatch):
    # A T3 origin whose thread never landed in the live window or inbox snapshot.
    seed_catalog(hub_root, "desk", features=["list"])
    reads = []

    def command(root, record, wait=None, kind="read"):
        reads.append(record)
        if record.get("kind") == "t3_remote":
            return {"status": "ok", "data": {"threads": [dict(ROW, thread="t-ancient")],
                                             "nextCursor": None, "hasMore": False}}
        return {"status": "ok", "data": {"title": "Old thread", "status": "idle",
                                         "messages": [{"role": "user", "text": "opened"}]}}

    monkeypatch.setattr(store, "read", command)
    status, body = request(server, "GET", "/v1/thread?origin=desk&thread=t-ancient")
    assert status == 200
    assert body["session"]["thread"] == "t-ancient"
    assert body["session"]["name"] == "Old thread"
    assert [m["text"] for m in body["messages"]] == ["opened"]
    assert reads[-1]["to"] == "desk" and reads[-1]["thread"] == "t-ancient" and reads[-1]["t3"] is True

    # A non-T3 origin never establishes access from a bare client-supplied id.
    seed_catalog(hub_root, "desk", features=["list"], t3=False)
    assert request(server, "GET", "/v1/thread?origin=desk&thread=whatever")[0] == 404


def test_list_then_open_reaches_the_stub_reader_with_the_canonical_delegated_id(server, hub_root, monkeypatch):
    from urllib.parse import urlencode

    seed_catalog(hub_root, "desk", features=["list"])
    canonical = delegated_thread_id()
    dispatched = []

    def command(root, record, wait=None, kind="read"):
        dispatched.append((record, kind))
        if kind == "t3_remote":
            return {"status": "ok", "data": {
                "threads": [dict(ROW, thread=canonical)],
                "nextCursor": inbox_t3.encode_cursor("2026-11-26T00:00:00Z", canonical),
                "hasMore": True}}
        return {"status": "ok", "data": {"title": "Delegated", "status": "idle",
                                         "messages": [{"role": "assistant", "text": "delegated result"}]}}

    monkeypatch.setattr(store, "read", command)

    # List: the canonical id is the row identity and the cursor it produced round-trips.
    status, page = request(server, "GET", "/v1/threads?origin=desk")
    assert status == 200
    assert page["threads"][0]["thread"] == canonical
    assert page["nextCursor"] == inbox_t3.encode_cursor("2026-11-26T00:00:00Z", canonical)
    assert dispatched[-1][1] == "t3_remote" and dispatched[-1][0]["op"] == "list"

    # Open: the same id travels the query string percent-encoded and reaches the reader verbatim.
    status, body = request(server, "GET", "/v1/thread?" + urlencode({"origin": "desk", "thread": canonical}))
    assert status == 200
    assert body["session"]["thread"] == canonical
    assert [m["text"] for m in body["messages"]] == ["delegated result"]
    assert dispatched[-1][1] == "read"
    assert dispatched[-1][0]["thread"] == canonical and dispatched[-1][0]["t3"] is True


def test_inventory_endpoint_accepts_a_full_width_cursor_and_refuses_one_over(server, hub_root, monkeypatch):
    seed_catalog(hub_root, "desk", features=["list"])
    monkeypatch.setattr(store, "read", lambda *a, **k: {
        "status": "ok", "data": {"threads": [], "nextCursor": None, "hasMore": False}})
    full = "a" * store.CURSOR_MAX
    assert request(server, "GET", "/v1/threads?origin=desk&cursor=" + full)[0] == 200
    assert request(server, "GET", "/v1/threads?origin=desk&cursor=" + full + "a")[0] == 400


def test_store_read_accepts_native_thread_for_t3_and_keeps_sessions_strict(tmp_path):
    store.initialize(tmp_path)
    native = delegated_thread_id()

    def record(thread, t3):
        return dict(id=uuid.uuid4().hex, at=time.time(), to="desk", thread=thread,
                    t3=t3, transcript="", limit=10)

    # A T3 read accepts the native delegated id (wait=0: the inbox record is written, no machine).
    assert store.read(tmp_path, record(native, True), wait=0)["status"] == "queued"
    # The same id on a non-T3 session keeps the strict delivery/session grammar.
    with pytest.raises(ValueError):
        store.read(tmp_path, record(native, False), wait=0)
    # An id outside both grammars is refused even for a T3 read.
    with pytest.raises(ValueError):
        store.read(tmp_path, record("not a native id!", True), wait=0)


def test_t3_adapter_read_accepts_native_thread_without_a_live_cli(monkeypatch):
    import t3_adapter
    import t3_controls

    monkeypatch.setattr(t3_adapter, "command", lambda: None)   # no CLI: force the MCP fallback
    received = []

    def read_messages(thread, limit, clip, **kwargs):
        received.append(thread)
        return True, {"status": "idle", "title": None, "messages": []}

    monkeypatch.setattr(t3_controls, "read_messages", read_messages)
    canonical = delegated_thread_id()
    ok, _ = t3_adapter.read(canonical, 5, lambda text: text)
    assert ok and received == [canonical]
    # An id the native grammar rejects never reaches the reader.
    assert t3_adapter.read("not a native id!", 5, lambda text: text) == (False, "invalid T3 thread id")


def test_relay_preserves_start_attempt_id_after_retry_hold(tmp_path):
    store.initialize(tmp_path)
    attempt_id = uuid.uuid4().hex

    def req():
        return dict(id=uuid.uuid4().hex, to="desk", at=time.time(), project="p", instance="codex",
                    model="m", message="Check the totals", t3_capable=True, client_request_id=attempt_id)

    assert store.read(tmp_path, req(), kind="start", wait=0)["status"] == "queued"
    # Simulate the 300 s retry hold expiring before a recovered retry.
    ledger = tmp_path / "t3-start-attempts.json"
    store.write(ledger, json.dumps({key: 0 for key in json.loads(ledger.read_text(encoding="utf8"))}))
    assert store.read(tmp_path, req(), kind="start", wait=0)["status"] == "queued"

    records = [json.loads(line) for line in (tmp_path / "inbox.jsonl").read_text(encoding="utf8").splitlines()]
    assert len(records) == 2
    assert records[0]["client_request_id"] == records[1]["client_request_id"] == attempt_id
    assert records[0]["id"] != records[1]["id"]


def test_inventory_marks_delegated_and_agent_threads_while_preserving_phone_starts(projection, monkeypatch, tmp_path):
    import relay_writes
    from hook import quiet

    monkeypatch.setattr(quiet, "LISTEN_DIR", str(tmp_path / "tts-listen"))
    writer, path = projection
    now = int(time.time())
    insert_thread(writer, "user-1", now, title="Actual User Thread",
                  payload={"createdBy": "user", "creationSource": "web"})
    insert_thread(writer, "mcp:launch:phone", now - 1, title="Started From Phone",
                  payload={"createdBy": "agent", "creationSource": "mcp"})
    quiet.mark_phone_thread("mcp:launch:phone")
    insert_thread(writer, "mcp:launch:delegate", now - 2, title="Remote Delegate Worker",
                  payload={"createdBy": "agent", "creationSource": "mcp",
                           "delegatedFrom": {"environmentId": "11111111-2222-4333-8444-555555555555",
                                             "threadId": "user-1"}})
    insert_thread(writer, "mcp:helper", now - 3, title="Coordinator Helper",
                  payload={"createdBy": "agent", "creationSource": "mcp"})
    writer.commit()

    rows, next_cursor, has_more = inbox_t3.inventory(path, limit=50, archived="active")
    by_id = {r["thread"]: r for r in rows}
    assert "subagent" not in by_id["user-1"] and by_id["user-1"]["parent"] is None
    assert by_id["mcp:launch:phone"]["subagent"] is False and by_id["mcp:launch:phone"]["parent"] is None
    assert by_id["mcp:launch:delegate"]["subagent"] is True and by_id["mcp:launch:delegate"]["parent"] == "user-1"
    assert by_id["mcp:helper"]["subagent"] is True

    # Verify strict relay schema accepts both subagent=True, subagent=False, and omitted subagent.
    req = dict(kind="t3_remote", op="list", limit=50, archived="active", id="b" * 32, at=time.time(), to="desk")
    data = dict(threads=rows, nextCursor=next_cursor, hasMore=has_more)
    assert relay_writes.t3_reply(req, data)
