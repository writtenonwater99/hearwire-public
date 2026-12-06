"""Wire-level regressions for the Windows RemoteBackend/Composer and StartAttempt paths.

These checks drive the real ``desktop.windows.backend.RemoteBackend``, ``threads.Composer``
and ``threads.StartAttempt`` over a loopback socket into the *real* authenticated hub route
table, its session store and its delivery-receipt ledger. The receiver is stubbed only at
the machine boundary (``store.talk`` / ``store.read``), so a pass means the hub accepted,
recorded and delivered the attempt — not that the client optimistically assumed it.

No tray widget, audio device, real provider, profile, service or network is loaded, so the
Smart App Control restriction on this host is respected.

The ``WireHandler`` subclasses the production ``hub.Handler`` and records each request's
literal method, path, headers and body before delegating to the unchanged dispatch path,
and can drop one response to model a lost reply after the hub has already accepted and
recorded the attempt.
"""

import hashlib
import io
import json
import threading
import time
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import device_scope
import hub
import hub_store as store
from desktop.windows import backend, threads
from suite_support import WAIT_TIMEOUT

# The real store primitive, captured before any test monkeypatches store.talk, so the
# synthetic receiver can still forward audit/result writes to the real store.
_REAL_TALK = store.talk

DESK = "desk"          # the paired desktop controller (form="desktop")
MAC = "mac"            # a synthetic sibling machine hosting the same title
DESK_TOKEN = "desk-token"
MAC_TOKEN = "mac-token"
PHONE_TOKEN = "phone-token"
KEY = "0123456789abcdef" * 2                 # 32 hex chars: a valid Idempotency-Key
SAME_TITLE = "Refactor the auth flow"
CANARY = "synthetic-marker desktop reply"
START_THREAD = "mcp:synthetic"


def key_hash(key):
    return hashlib.sha256(key.encode("ascii")).hexdigest()


def token_registry(root, entries):
    store.write(root / "tokens.json", json.dumps(
        {hashlib.sha256(token.encode()).hexdigest(): entry for token, entry in entries.items()}),
        private=True)


def seed_sessions(root, rows):
    store.write(root / "sessions.jsonl", "".join(json.dumps(r) + "\n" for r in rows))


def test_question_answered_elsewhere_leaves_sibling_pending(wire):
    client = wire.client()
    phone = wire.client(PHONE_TOKEN)
    cards = wire.hub.cards
    questions = []
    for suffix in ("a", "b"):
        thread = "mcp:" + suffix * 32
        cards.register(DESK, dict(thread=thread, title=SAME_TITLE, agent="fixture"))
        cards.publish(DESK, dict(thread=thread, id="question-" + suffix,
                                 content=dict(type="ask", question="Which target?",
                                              options=["First", "Second"])))
        reviewed, = client.thread_questions(DESK, thread)
        questions.append(reviewed)
    a, b = questions
    assert phone.answer_question(a, 1, "phone-choice") == "answered"
    after_phone = len(wire.requests)
    assert client.answer_question(a, 0, "tray-choice-a") == "answered"
    closed, = client.thread_questions(DESK, a["thread"])
    assert closed["index"] == 1
    assert client.question_status(b["id"], b) == "pending"
    assert all(r["method"] == "GET" for r in wire.requests[after_phone:])
    assert client.answer_question(b, 0, "tray-choice-b") == "answered"
    posts = [r for r in wire.requests[after_phone:] if r["method"] == "POST"]
    assert [r["path"] for r in posts] == ["/v1/cards/question-b/answer"]
    assert json.loads(posts[0]["body"]) == dict(origin=DESK, thread=b["thread"], index=0,
                                               requestId="tray-choice-b", confirmed=True)


def test_attention_inbox_reads_nested_rows_under_desktop_scope(wire):
    inbox = wire.hub.inbox
    for origin, thread, parent in [(DESK, "first", ""), (DESK, "second", "first"),
                                   (MAC, "other", "")]:
        inbox.records[origin, thread] = dict(origin=origin, thread=thread, parent=parent,
                                             project="demo", title=SAME_TITLE, agent="fixture",
                                             phase="needs", revision="1", at=1, t3=True,
                                             settled=False, snoozed_until=None)
    inbox.issues = [dict(origin=DESK, reason="fixture issue"),
                    dict(origin=MAC, reason="other origin")]
    client = wire.client()
    rows, issues = client.attention_threads()
    assert [threads.thread_key(row) for row in rows] == [(DESK, "first"), (DESK, "second")]
    labels = threads.label_rows(rows)
    assert [row["title"] for row in labels] == [SAME_TITLE, SAME_TITLE]
    assert labels[0]["display"] != labels[1]["display"]
    assert issues == [inbox.issues[0]]
    assert client.attention_threads(snoozed=True) == ([], [inbox.issues[0]])
    inbox.issues.clear()
    assert client.attention_threads(snoozed=True) == ([], [])
    assert all(request["method"] == "GET" for request in wire.requests)
    assert wire.receiver.sent == []


class Receiver:
    """An in-memory synthetic machine receiver: records the exact record the hub addressed
    to a machine and reports delivery, without a provider or agent."""

    def __init__(self):
        self.sent = []       # talkback send records

    def talk(self, root, op, payload=""):
        if op == "send":
            record = json.loads(payload)
            self.sent.append(record)
            return {"status": "delivered", "id": record["id"], "detail": ""}
        # result/log/other: forward to the real store so the audit path still works.
        return _REAL_TALK(root, op, payload)


class StartReceiver:
    """An in-memory synthetic machine receiver for ``/v1/threads``: counts the actual
    ``start`` commands that reach the machine and names a single synthetic thread."""

    def __init__(self):
        self.starts = []    # (kind, record) for every start command

    def read(self, root, record, wait=None, kind="read"):
        if kind == "start":
            self.starts.append((kind, record))
            return {"status": "ok", "data": {"thread": START_THREAD}}
        return {"id": record.get("id"), "kind": "reply", "status": "ok",
                "data": {"status": "idle", "messages": []}}


class WireHandler(hub.Handler):
    """Record every request and drop one response, over the production dispatch path."""

    requests = []
    drop = None
    _lock = threading.Lock()

    def _record(self, raw=b""):
        with WireHandler._lock:
            WireHandler.requests.append(dict(
                method=self.command, path=self.path,
                headers={k.lower(): v for k, v in self.headers.items()},
                body=raw))

    def _take_drop(self):
        with WireHandler._lock:
            if WireHandler.drop is not None and WireHandler.drop[0] == self.command \
                    and self.path == WireHandler.drop[1]:
                WireHandler.drop = None
                return True
            return False

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        self._record(raw)
        if raw:
            self.rfile = io.BytesIO(raw)
        drop = self._take_drop()
        if drop:
            self.wfile = io.BytesIO()   # accept + record, but send no reply bytes
        try:
            self.dispatch_request()
        finally:
            if drop:
                self.close_connection = True

    def do_GET(self):
        self._record()
        self.dispatch_request()

    do_PUT = do_DELETE = do_GET


@pytest.fixture
def wire(tmp_path, monkeypatch):
    root = tmp_path / "spool"
    root.mkdir()
    store.write(root / "devices.json", json.dumps([
        dict(id="desk", name="Windows desktop", platform="windows", form="desktop"),
        dict(id="mac", name="MacBook", platform="macos", form="desktop"),
        dict(id="phone", name="iPhone", platform="ios", form="phone"),
    ]))
    token_registry(root, {
        DESK_TOKEN: {"name": "Windows tray", "device": DESK, "form": "desktop"},
        MAC_TOKEN: {"name": "Mac menu bar", "device": MAC, "form": "desktop"},
        PHONE_TOKEN: {"name": "iPhone", "device": "phone", "form": "phone"},
    })
    now = time.time()
    seed_sessions(root, [
        dict(origin=DESK, thread="t-auth", at=now - 60, title=SAME_TITLE, agent="codex", t3=True),
        dict(origin=MAC, thread="t-auth", at=now - 30, title=SAME_TITLE, agent="codex", t3=True),
        dict(origin=DESK, thread="t-old", at=now - 600, title="Hearwire site", agent="claude", t3=True),
    ])
    # A synthetic catalog on the desktop's own origin makes /v1/threads usable.
    (root / "catalogs").mkdir()
    (root / "catalogs" / "desk.json").write_text(json.dumps(dict(
        origin=DESK, name="Windows desktop", observed=now, rev="r1", t3=True,
        projects=[dict(id="p1", name="Budget app")],
        agents=[dict(instance="codex", name="Codex", models=[dict(id="synth-model")])],
        summary=dict(mode="claude", model=None))))

    receiver = Receiver()
    monkeypatch.setattr(store, "talk", receiver.talk)
    monkeypatch.setattr(device_scope, "settings", lambda: {})
    monkeypatch.setattr(hub.policy_commands, "local_command", lambda *a, **kw: None)

    service = hub.Hub(root, render_phone=False, verification=Mock())
    WireHandler.requests = []
    WireHandler.drop = None
    with ThreadingHTTPServer(("127.0.0.1", 0), WireHandler) as httpd:
        httpd.hub = service
        worker = threading.Thread(target=httpd.serve_forever, daemon=True)
        worker.start()
        host, port = httpd.server_address
        state = SimpleNamespace(root=root, hub=service, receiver=receiver,
                                requests=WireHandler.requests)

        def client(token=DESK_TOKEN):
            return backend.RemoteBackend(f"http://127.0.0.1:{port}", token)

        def drop_response(method, path):
            WireHandler.drop = (method, path)

        state.client = client
        state.drop_response = drop_response
        try:
            yield state
        finally:
            httpd.shutdown()
            worker.join(WAIT_TIMEOUT)


# --- literal tell wire: POST /v1/tell, Idempotency-Key header, explicit origin/thread ---

def test_tell_is_literal_post_with_idempotency_key_and_explicit_origin_thread(wire):
    client = wire.client()
    target = {"origin": DESK, "thread": "t-auth", "via": "text"}
    reply = client.tell(target, CANARY, confirmed=True, receipt_key=KEY)

    # The hub accepted and delivered; the response carries the production receipt shape.
    assert reply["status"] == "delivered"
    assert reply["replayed"] is False
    receipt = reply["receipt"]
    assert receipt["outcome"] == "delivered"
    assert receipt["route"] == "tell"
    assert receipt["origin"] == DESK and receipt["thread"] == "t-auth"
    assert receipt["keySha256"] == key_hash(KEY)
    assert receipt["deliveryId"] == reply["id"]

    # The literal request on the wire was exactly POST /v1/tell with the idempotency key
    # header and an explicit origin/thread body.
    [post] = [r for r in wire.requests if r["method"] == "POST" and r["path"] == "/v1/tell"]
    assert post["headers"]["idempotency-key"] == KEY
    body = json.loads(post["body"])
    assert body["origin"] == DESK and body["thread"] == "t-auth"
    assert body["text"] == CANARY and body["via"] == "text" and body["confirmed"] is True

    # The synthetic receiver saw exactly one delivery, none to the same-titled sibling.
    assert len(wire.receiver.sent) == 1
    assert sum(1 for r in wire.receiver.sent if r["to"] == DESK and r["thread"] == "t-auth") == 1
    assert sum(1 for r in wire.receiver.sent if r["to"] == MAC) == 0


# --- Composer: acceptance before response loss, repeat activation reconciles without resending ---

def test_composer_accepts_before_response_loss_and_repeat_without_second_delivery(wire, monkeypatch):
    monkeypatch.setattr(threads, "token_hex", lambda n: KEY)
    client = wire.client()
    drafts = threads.ThreadDrafts()
    pending = threads.PendingSends()

    # The first send's reply is lost after the hub accepted and delivered it.
    wire.drop_response("POST", "/v1/tell")
    first = threads.Composer(client, DESK, "t-auth", drafts=drafts, pending=pending)
    first.edit(CANARY)
    assert first.send().status == "unknown"

    # The hub accepted before the loss: the receiver delivered exactly one message, and the
    # same-titled sibling on the synthetic machine received none.
    assert len(wire.receiver.sent) == 1
    assert sum(1 for r in wire.receiver.sent if r["to"] == DESK and r["thread"] == "t-auth") == 1
    assert sum(1 for r in wire.receiver.sent if r["to"] == MAC) == 0
    assert drafts.text(DESK, "t-auth") == CANARY     # unresolved keeps the draft

    # Navigate away and back: the same pending key is read from the receipt instead of a
    # second send.
    again = threads.Composer(client, DESK, "t-auth", drafts=drafts, pending=pending)
    assert again.send().status == "delivered"
    assert drafts.text(DESK, "t-auth") == ""         # reconciled and cleared

    # Exactly one POST /v1/tell and one receipt read — no second delivery.
    assert sum(1 for r in wire.requests if r["method"] == "POST" and r["path"] == "/v1/tell") == 1
    assert sum(1 for r in wire.requests if r["method"] == "GET"
               and r["path"] == "/v1/delivery-receipts/" + KEY) == 1
    assert len(wire.receiver.sent) == 1


# --- StartAttempt: POST /v1/threads twice, one synthetic start, identity + route/key proof ---

def test_start_twice_reconciles_after_response_loss_with_single_synthetic_start(wire, monkeypatch):
    start_receiver = StartReceiver()
    monkeypatch.setattr(store, "read", start_receiver.read)
    client = wire.client()

    fields = dict(origin=DESK, catalogRev="r1", project="p1", instance="codex",
                  model="synth-model", message="Synthetic start check.",
                  title="Synthetic start check.", confirmed=True)
    attempt = threads.StartAttempt(client, fields, key=KEY)

    # The first reply is lost after the hub accepted and recorded the start.
    wire.drop_response("POST", "/v1/threads")
    kind, created = attempt.start()
    assert kind == "created"
    assert created["origin"] == DESK and created["thread"] == START_THREAD
    assert created["replayed"] is True                # resolved through the receipt
    assert len(start_receiver.starts) == 1

    # POST /v1/threads a second time with the same key: the ledger replays the stored
    # outcome and the machine is not asked to start again.
    kind, again = attempt.start()
    assert kind == "created"
    assert (again["origin"], again["thread"]) == (DESK, START_THREAD)
    assert again["replayed"] is True
    assert len(start_receiver.starts) == 1

    posts = [r for r in wire.requests if r["method"] == "POST" and r["path"] == "/v1/threads"]
    assert len(posts) == 2
    assert all(r["headers"]["idempotency-key"] == KEY for r in posts)

    # The receipt proves the route, the key binding and the returned identity.
    receipt = client.delivery_receipt(KEY)
    assert receipt["route"] == "start"
    assert receipt["keySha256"] == key_hash(KEY)
    assert receipt["outcome"] == "delivered"
    assert receipt["origin"] == DESK and receipt["thread"] == START_THREAD
