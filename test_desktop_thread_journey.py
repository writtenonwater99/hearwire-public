"""Desktop thread journey: list, read, send and reconcile against a fixture hub.

Milestone 1 of the thread rework is one ordinary conversation on a desktop:
find a thread, read its last exchange, send a uniquely marked reply, and recover
the outcome when the receiver never acknowledges. These tests bind the same
loopback hub and an in-memory synthetic receiver to the real authenticated
route table, the real session store and the real delivery-receipt ledger, so a
pass means the *hub* delivered and recorded the attempt - not that the client
optimistically assumed it.

The receiver is stubbed at the machine boundary (``store.talk`` / ``store.read``
/ ``talkback.deliver``), because a real T3 or terminal adapter would need a
provider and a live agent. Every assertion about what the receiver saw reads the
captured record, independently of the HTTP response.
"""

import hashlib
import json
import time
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from threading import Event, Thread
from unittest.mock import Mock

import pytest

import delivery_receipts as receipts
import device_scope
import hub
import hub_store as store
import talkback
from suite_support import WAIT_TIMEOUT, wait_until

# The real store primitive, captured before any test monkeypatches store.talk.
# The synthetic receiver must still forward audit/result writes to the real store.
_REAL_TALK = store.talk

DESK = "desk"        # the paired desktop controller (form="desktop")
MAC = "mac"          # a sibling machine hosting the same title
DESK_TOKEN = "desk-token"
MAC_TOKEN = "mac-token"
PHONE_TOKEN = "phone-token"
KEY = "0123456789abcdef" * 2
KEY2 = "fedcba9876543210" * 2
SAME_TITLE = "Refactor the auth flow"
CANARY = "marker-4f9c desktop reply"


def key_hash(key):
    return hashlib.sha256(key.encode("ascii")).hexdigest()


def token_registry(root, entries):
    store.write(root / "tokens.json", json.dumps(
        {hashlib.sha256(token.encode()).hexdigest(): entry for token, entry in entries.items()}),
        private=True)


def seed_sessions(root, rows):
    store.write(root / "sessions.jsonl", "".join(json.dumps(r) + "\n" for r in rows))


def request(server, method, path, data=None, *, token=DESK_TOKEN, key=None, media="application/json"):
    conn = HTTPConnection(*server.server_address, timeout=WAIT_TIMEOUT)
    headers = {"Authorization": "Bearer " + token}
    if data is not None or method == "POST":
        headers["Content-Type"] = media
    if key is not None:
        headers[receipts.HEADER] = key
    body = data if isinstance(data, bytes) or data is None else json.dumps(data).encode()
    conn.request(method, path, body, headers)
    with conn.getresponse() as response:
        payload = json.load(response)
        return response.status, payload


class Receiver:
    """An in-memory machine boundary: records the exact payload the hub addressed
    to a machine and returns a scripted result, without a provider or agent."""

    def __init__(self):
        self.sent = []       # talkback send records
        self.reads = []      # thread read records
        self.deliveries = []  # (origin, thread, text, via) as the machine delivered them

    def talk(self, root, op, payload=""):
        if op == "send":
            record = json.loads(payload)
            self.sent.append(record)
            status = self.send_status(record)
            if status == "delivered":
                return {"status": "delivered", "id": record["id"], "detail": ""}
            if status == "lost":
                return {"status": "queued", "detail": "", "unanswered": True}
            return {"status": "failed", "detail": status}
        # result/log/other: forward to the real store so the audit path still works.
        return _REAL_TALK(root, op, payload)

    def read(self, root, record, wait=None, kind="read"):
        self.reads.append(record)
        return {"id": record["id"], "kind": "reply", "status": "ok",
                "data": {"status": "idle", "messages": self.messages()}}

    def send_status(self, record):
        return "delivered"

    def messages(self):
        return [{"role": "user", "text": "show the totals"},
                {"role": "assistant", "text": "Totals are off by a cent."}]


class LostReceiver(Receiver):
    def send_status(self, record):
        return "lost"


@pytest.fixture
def hub_root(tmp_path):
    root = tmp_path / "spool"
    root.mkdir(parents=True, exist_ok=True)
    store.write(root / "devices.json", json.dumps([
        dict(id="desk", name="Windows desktop", platform="windows", form="desktop"),
        dict(id="mac", name="MacBook", platform="macos", form="desktop"),
        dict(id="phone", name="iPhone", platform="ios", form="phone"),
    ]))
    token_registry(root, {
        DESK_TOKEN: {"name": "Windows tray", "device": "desk", "form": "desktop"},
        MAC_TOKEN: {"name": "Mac menu bar", "device": "mac", "form": "desktop"},
        PHONE_TOKEN: {"name": "iPhone", "device": "phone", "form": "phone"},
    })
    now = time.time()
    seed_sessions(root, [
        dict(origin="desk", thread="t-auth", at=now - 60, title=SAME_TITLE, agent="codex", t3=True),
        dict(origin="mac", thread="t-auth", at=now - 30, title=SAME_TITLE, agent="codex", t3=True),
        dict(origin="desk", thread="t-old", at=now - 600, title="Hearwire site", agent="claude", t3=True),
    ])
    return root


@pytest.fixture
def hub_service(hub_root, monkeypatch):
    service = hub.Hub(hub_root, render_phone=False, verification=Mock())
    monkeypatch.setattr(hub.device_scope, "settings", lambda: {})
    return service


@pytest.fixture
def server(hub_service, monkeypatch, tmp_path):
    # The real authenticated route table + ledger run over a loopback socket.
    with ThreadingHTTPServer(("127.0.0.1", 0), hub.Handler) as httpd:
        httpd.hub = hub_service
        worker = Thread(target=httpd.serve_forever, daemon=True)
        worker.start()
        try:
            yield httpd
        finally:
            httpd.shutdown()
            worker.join(WAIT_TIMEOUT)


def scope(cfg):
    import device_scope as ds
    return lambda: cfg


def test_desktop_list_is_scoped_to_own_origin_and_distinguishes_same_title(server, hub_service, monkeypatch):
    cfg = {}
    monkeypatch.setattr(device_scope, "settings", lambda: cfg)
    status, body = request(server, "GET", "/v1/sessions")
    assert status == 200
    names = [(s["origin"], s["thread"], s["name"]) for s in body["sessions"]]
    # Own origin only, newest first.
    assert names == [("desk", "t-auth", SAME_TITLE), ("desk", "t-old", "Hearwire site")]
    # The identity that survives a title change is (origin, thread), never the title.
    assert body["sessions"][0]["machine"] == "Windows desktop"
    assert body["sessions"][0]["agent"] == "Codex"
    # Cross-machine grant widens the list but never merges the two same-titled threads.
    cfg["desktop_cross_machine"] = ["desk"]
    status, body = request(server, "GET", "/v1/sessions")
    by_title = [s for s in body["sessions"] if s["name"] == SAME_TITLE]
    assert {(s["origin"], s["thread"]) for s in by_title} == {("desk", "t-auth"), ("mac", "t-auth")}
    assert len({(s["origin"], s["thread"]) for s in by_title}) == 2


def test_thread_read_identity_pagination_and_forbidden_scope(server, hub_service, monkeypatch):
    receiver = Receiver()
    monkeypatch.setattr(store, "read", receiver.read)
    monkeypatch.setattr(device_scope, "settings", lambda: {})

    status, body = request(server, "GET", "/v1/thread?origin=desk&thread=t-auth&limit=999")
    assert status == 200
    # The header echoes the thread identity, not the display title.
    assert body["session"]["origin"] == "desk" and body["session"]["thread"] == "t-auth"
    assert body["session"]["name"] == SAME_TITLE
    # Ordering follows the machine's history; the hub clamps the page to READ_MAX.
    assert [m["text"] for m in body["messages"]] == ["show the totals", "Totals are off by a cent."]
    assert receiver.reads[-1]["limit"] == talkback.READ_MAX
    assert receiver.reads[-1]["to"] == "desk" and receiver.reads[-1]["thread"] == "t-auth"

    # A sibling origin is out of scope without a grant: 403, not a fallback.
    assert request(server, "GET", "/v1/thread?origin=mac&thread=t-auth")[0] == 403
    # Same title on another machine is not a fallback destination either.
    assert request(server, "GET", "/v1/thread?origin=desk&thread=nope")[0] == 404
    assert request(server, "GET", "/v1/thread?origin=desk&thread=t-auth", token="bad")[0] == 401


def test_thread_message_receipt_and_duplicate_submission_deliver_once(server, hub_service, monkeypatch):
    receiver = Receiver()
    monkeypatch.setattr(store, "talk", receiver.talk)
    monkeypatch.setattr(hub.policy_commands, "local_command", lambda *a, **kw: pytest.fail("global command"))
    monkeypatch.setattr(device_scope, "settings", lambda: {})

    body = dict(origin="desk", thread="t-auth", text=CANARY, via="text", confirmed=True)
    status, first = request(server, "POST", "/v1/thread/message", body, key=KEY)
    assert status == 200
    # The receipt binds to the resolved destination and the outcome of this attempt.
    assert first["receipt"]["outcome"] == "delivered"
    assert first["receipt"]["route"] == "tell"
    assert first["receipt"]["origin"] == "desk" and first["receipt"]["thread"] == "t-auth"
    assert first["receipt"]["keySha256"] == key_hash(KEY)
    assert first["replayed"] is False

    # The actual receiver saw exactly one send with the right destination and text.
    assert len(receiver.sent) == 1
    sent = receiver.sent[0]
    assert (sent["to"], sent["thread"], sent["text"], sent["via"], sent["mic"]) == (
        "desk", "t-auth", CANARY, "typed", "desk")

    # Replaying the same key returns the stored outcome and sends nothing again.
    status, replay = request(server, "POST", "/v1/thread/message", body, key=KEY)
    assert status == 200 and replay["replayed"] is True and replay["receipt"] == first["receipt"]
    assert len(receiver.sent) == 1

    # A different payload under the same key is a conflict, not a second send.
    status, conflict = request(server, "POST", "/v1/thread/message",
                               dict(body, text="a different message"), key=KEY)
    assert status == 409 and conflict["code"] == "idempotency_conflict"
    assert len(receiver.sent) == 1

    # A second key for the same thread is an independent attempt.
    status, second = request(server, "POST", "/v1/thread/message", dict(body, text="another reply"), key=KEY2)
    assert status == 200 and second["replayed"] is False
    assert len(receiver.sent) == 2

    # The receipt lookup path returns the same record by key.
    status, lookup = request(server, "GET", receipts.BASE + "/" + KEY)
    assert status == 200 and lookup == first["receipt"]


def test_thread_message_response_loss_is_unknown_and_reconciles(server, hub_service, monkeypatch):
    receiver = LostReceiver()
    monkeypatch.setattr(store, "talk", receiver.talk)
    monkeypatch.setattr(hub.policy_commands, "local_command", lambda *a, **kw: pytest.fail("global command"))
    monkeypatch.setattr(device_scope, "settings", lambda: {})

    body = dict(origin="desk", thread="t-auth", text=CANARY, via="text", confirmed=True)
    status, first = request(server, "POST", "/v1/thread/message", body, key=KEY)
    assert status == 200
    # The hub queued it but the machine never acknowledged: the receipt must not
    # pretend it was delivered.
    assert first["receipt"]["outcome"] == "unknown"
    assert first["receipt"]["route"] == "tell"
    assert first["status"] == "queued" and first["unanswered"] is True
    assert len(receiver.sent) == 1

    status, lookup = request(server, "GET", receipts.BASE + "/" + KEY)
    assert status == 200 and lookup["outcome"] == "unknown"


def test_thread_start_is_own_origin_and_records_receipt(server, hub_service, hub_root, monkeypatch):
    monkeypatch.setattr(device_scope, "settings", lambda: {})
    # A synthetic catalog on the desktop's own origin makes /v1/threads usable.
    folder = hub_root / "catalogs"
    folder.mkdir()
    cat = dict(origin="desk", name="Windows desktop", observed=time.time(), rev="r1", t3=True,
               projects=[dict(id="p1", name="Budget app")],
               agents=[dict(instance="codex", name="Codex", models=[dict(id="gpt-6.2-astra")])],
               summary=dict(mode="claude", model=None))
    (folder / "desk.json").write_text(json.dumps(cat))

    start = dict(origin="desk", catalogRev="r1", project="p1", instance="codex",
                 model="gpt-6.2-astra", message="Check the totals.")

    launches = []

    def command(root, record, wait=None, kind="read"):
        launches.append(record["client_request_id"])
        return {"status": "ok", "data": {"thread": "mcp:new-thread"}}

    monkeypatch.setattr(store, "read", command)
    status, first = request(server, "POST", "/v1/threads", start, key=KEY)
    assert status == 201
    assert first["origin"] == first["session"]["origin"] == "desk"
    assert first["thread"] == first["session"]["thread"] == "mcp:new-thread"
    assert first["receipt"]["outcome"] == "delivered" and first["receipt"]["route"] == "start"
    assert first["receipt"]["origin"] == "desk" and first["receipt"]["thread"] == "mcp:new-thread"

    # Replaying an attempt never launches again. A new Start with identical
    # content must reach T3 under a different launch ID.
    status, replay = request(server, "POST", "/v1/threads", start, key=KEY)
    assert 200 <= status < 300 and replay["replayed"] is True
    status, _ = request(server, "POST", "/v1/threads", start, key=KEY2)
    assert status == 201 and len(launches) == len(set(launches)) == 2

    # Starting on a sibling machine is refused by scope before any catalog work.
    status, _ = request(server, "POST", "/v1/threads", dict(start, origin="mac"))
    assert status == 403


def test_receiver_sees_the_delivery_independently_of_the_response(server, hub_service, monkeypatch):
    """Run the real inbox -> result plumbing with a stub that actually delivers.

    The desktop's send is queued into the hub inbox, a background receiver tail
    delivers it (recording the exact text and destination), and only the machine's
    result turns the hub's optimistic response into a confirmed receipt. The
    assertion checks what the receiver delivered, not what the API said."""
    delivered = []
    event = Event()

    def deliver(record):
        delivered.append((record["to"], record["thread"], record["text"], record["via"]))
        event.set()
        return talkback.DeliveryResult("delivered", "")

    monkeypatch.setattr(talkback, "deliver", deliver)
    monkeypatch.setattr(hub.policy_commands, "local_command", lambda *a, **kw: pytest.fail("global command"))
    monkeypatch.setattr(device_scope, "settings", lambda: {})

    def receive(root):
        inbox = root / "inbox.jsonl"
        seen = set()
        while not event.is_set():
            if not inbox.exists():
                time.sleep(.01)
                continue
            for line in inbox.read_text(encoding="utf8").splitlines():
                if not line.strip():
                    continue
                record = json.loads(line)
                if record.get("id") in seen or record.get("to") != "desk":
                    continue
                seen.add(record["id"])
                result = talkback.handle(record, "desk")
                store.talk(root, "result", json.dumps(result))
            time.sleep(.01)

    body = dict(origin="desk", thread="t-auth", text=CANARY, via="text", confirmed=True)
    receiver_thread = Thread(target=receive, args=(hub_service.root,), daemon=True)
    receiver_thread.start()
    try:
        status, first = request(server, "POST", "/v1/thread/message", body, key=KEY)
        assert status == 200
        assert first["receipt"]["outcome"] == "delivered"
        wait_until(event.is_set, timeout=WAIT_TIMEOUT)
        # Independent of the optimistic response, the machine delivered exactly the
        # destination and text the desktop typed.
        assert delivered == [("desk", "t-auth", CANARY, "typed")]
        assert first["receipt"]["deliveryId"] == first["id"]
    finally:
        event.set()
        receiver_thread.join(WAIT_TIMEOUT)
