"""Exercise receipt hooks through actual requests, including an interrupted response."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from hashlib import sha256
from http.client import HTTPConnection, RemoteDisconnected
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import sqlite3
from threading import Event, Thread
import time
from unittest.mock import Mock

import pytest

import delivery_receipts as receipts
import hub
import hub_store as store
import privacy
import relay_writes
import t3_remote
import talkback
from suite_support import WAIT_TIMEOUT, wait_until
from test_approvals import api as approval_api, create as create_approval, fast_signing
from test_rich_cards import BLOCK, CID, THREAD, api as card_api, publish, register
from test_secret_requests import APP, LAPTOP, PHONE, RELAY, SETTINGS, TABLET, app, proof, raw_request, seal
from test_t3_remote import THREAD as T3_THREAD, mcp, t3_home


KEY = "0123456789abcdef" * 2
KEY_HASH = sha256(KEY.encode("ascii")).hexdigest()
UNKNOWN_FOR_KEY = dict(receipts.UNKNOWN, keySha256=KEY_HASH)
CANARY = "Private example from the generated fixture"
PAIR = "fixture-phone"
OTHER = "same-device-different-pairing"


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt publication uses hard links")
def test_posix_receipt_publication_cannot_replace_an_existing_ledger(tmp_path, monkeypatch):
    staged, destination = (tmp_path / name for name in ("staged", "destination"))
    staged.write_bytes(b"new")
    link = os.link

    def racing_link(src, dst):
        destination.write_bytes(b"existing")
        return link(src, dst)

    monkeypatch.setattr(os, "link", racing_link)
    with pytest.raises(FileExistsError):
        receipts.publish_database(staged, destination)
    assert destination.read_bytes() == b"existing"
    assert staged.read_bytes() == b"new"


@pytest.mark.skipif(os.name == "nt", reason="POSIX receipt publication uses hard links")
def test_posix_receipt_reopens_after_interruption_between_link_and_unlink(delivery):
    ledger = delivery.receipts
    assert ledger.ensure_private(create=True)
    _, staged = ledger.staging(ledger.path.parent)
    os.link(ledger.path, staged)
    assert ledger.path.stat().st_nlink == 2
    with ledger.transaction(create=True) as db:
        assert db.execute("SELECT COUNT(*) FROM receipts").fetchone() == (0,)
    assert not staged.exists()
    assert ledger.path.stat().st_nlink == 1
DESK = "fixture-desktop"


def request(server, method, path, data=None, *, token=PAIR, key=None, media="application/json", extra=None):
    conn = HTTPConnection(*server.server_address, timeout=WAIT_TIMEOUT)
    headers = {"Authorization": "Bearer " + token, "Content-Type": media}
    if key is not None:
        headers[receipts.HEADER] = key
    headers.update(extra or {})
    body = data if isinstance(data, bytes) or data is None else json.dumps(data).encode()
    try:
        conn.request(method, path, body, headers)
        with conn.getresponse() as response:
            assert response.getheader("Content-Type") == "application/json"
            if key is not None and response.status not in (401, 403) or path.startswith(receipts.BASE):
                assert response.getheader("Cache-Control") == "no-store" or response.status == 401
            return response.status, json.load(response)
    finally:
        conn.close()


@contextmanager
def running(service, handler=hub.Handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        server.hub = service
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join(WAIT_TIMEOUT)


def token_registry(root, entries):
    store.write(root / "tokens.json", json.dumps({sha256(token.encode()).hexdigest(): entry
                                                 for token, entry in entries.items()}), private=True)


@pytest.fixture
def delivery(tmp_path, monkeypatch):
    root = tmp_path / "spool"
    service = hub.Hub(root, render_phone=False, verification=Mock())
    monkeypatch.setattr(hub.device_scope, "settings", lambda: {})
    token_registry(root, {PAIR: {"device": "phone"}, OTHER: {"device": "phone"},
                          DESK: {"device": "desk", "form": "desktop"}})
    row = dict(origin="desk", thread="target", agent="codex", t3=True, at=time.time())
    store.write(root / "sessions.jsonl", json.dumps(row) + "\n")
    return service


def check_receipt(server, path, body, *, token, other, outcome, status=200, media="application/json",
                  extra=None, action_count=None, expected=None, forbidden=(CANARY,)):
    original = server.hub
    now = [time.time()]
    original.receipts.clock = lambda: now[0]
    reply, first = request(server, "POST", path, body, token=token, key=KEY, media=media, extra=extra)
    assert reply == status, first
    record = first["receipt"]
    assert record["outcome"] == outcome and first["replayed"] is False
    assert record["keySha256"] == KEY_HASH
    ledger_bytes = original.receipts.path.read_bytes()
    assert all(secret.encode() not in ledger_bytes for secret in forbidden)
    assert KEY.encode("ascii") not in ledger_bytes and KEY_HASH.encode("ascii") not in ledger_bytes
    for k, v in (expected or {}).items():
        assert record[k] == v
    if action_count:
        assert action_count() == 1
    lookup = receipts.BASE + "/" + KEY
    assert request(server, "GET", lookup, token=token) == (200, record)
    assert request(server, "GET", lookup, token=other) == (200, UNKNOWN_FOR_KEY)
    assert request(server, "POST", path, body, token=token, key=KEY, media=media, extra=extra) == (
        status, {"receipt": record, "replayed": True})
    other_body = body + b" " if isinstance(body, bytes) else (json.dumps(body) + " ").encode()
    assert request(server, "POST", path, other_body, token=token, key=KEY, media=media, extra=extra) == (
        409, {"code": "idempotency_conflict", "error": "idempotency_conflict"})
    try:
        server.hub = hub.Hub(original.root, render_phone=False, verification=Mock())
        server.hub.receipts.clock = lambda: now[0]
        assert request(server, "GET", lookup, token=token) == (200, record)
        assert request(server, "POST", path, body, token=token, key=KEY, media=media, extra=extra) == (
            status, {"receipt": record, "replayed": True})
        registry = original.root / "tokens.json"
        stored_tokens = registry.read_text(encoding="utf8")
        entries = json.loads(stored_tokens)
        entries.pop(sha256(token.encode()).hexdigest())
        try:
            store.write(registry, json.dumps(entries), private=True)
            assert request(server, "GET", lookup, token=token) == (401, {"error": "unauthorized"})
            assert request(server, "POST", path, body, token=token, key=KEY, media=media, extra=extra) == (
                401, {"error": "unauthorized"})
        finally:
            store.write(registry, stored_tokens, private=True)
        now[0] += receipts.TTL_S
        assert request(server, "GET", lookup, token=token) == (200, UNKNOWN_FOR_KEY)
        server.hub.tick()
        with sqlite3.connect(server.hub.receipts.path) as db:
            assert db.execute("SELECT count(*) FROM receipts").fetchone()[0] == 0
    finally:
        server.hub = original
    if action_count:
        assert action_count() == 1
    return first


@pytest.mark.parametrize("via,returned", [("text", "delivered"), ("voice", "queued")])
def test_tell_receipt_and_legacy_reply(delivery, monkeypatch, via, returned):
    calls = []
    talk = store.talk

    def send(root, op, payload):
        if op != "send":
            return talk(root, op, payload)
        calls.append(json.loads(payload))
        return {"status": returned, "id": calls[-1]["id"], "detail": CANARY}

    monkeypatch.setattr(store, "talk", send)
    body = dict(origin="desk", thread="target", text=CANARY, via=via, confirmed=True)
    with running(delivery) as server:
        first = check_receipt(server, "/v1/tell", body, token=PAIR, other=OTHER, outcome=returned,
                              action_count=lambda: len(calls), expected={"thread": "target", "origin": "desk"})
        assert first["detail"] == CANARY and first["target"] == "untitled (Codex on desk)"
        assert first["status"] == returned and first["receipt"]["deliveryId"] == first["id"]
        assert "deliveryStage" not in first["receipt"]
        _, legacy = request(server, "POST", "/v1/tell", body)
        assert "receipt" not in legacy and "replayed" not in legacy
        assert len(calls) == 2
    assert CANARY.encode() not in delivery.receipts.path.read_bytes()


@pytest.mark.parametrize("via,words", [("text", "say more"), ("voice", "tell Mac to skip")])
def test_thread_message_is_literal_and_receipted(delivery, monkeypatch, via, words):
    writes = []
    def send(root, op, payload):
        assert op == "send"
        record = json.loads(payload)
        writes.append((record["to"], record["thread"], record["text"]))
        return {"status": "queued", "id": record["id"]}

    monkeypatch.setattr(hub.policy_commands, "local_command", lambda *a, **kw: pytest.fail("global command"))
    monkeypatch.setattr(store, "talk", send)
    body = dict(origin="desk", thread="target", text=words, via=via, confirmed=True)
    with running(delivery) as server:
        path = "/v1/thread/message"
        status, missing = request(server, "POST", path, dict(body, origin="elsewhere"))
        assert status == 404 and missing["code"] == "reply_target_unavailable"
        assert request(server, "POST", path, dict(body, via="voice", confirmed=False))[0] == 409
        check_receipt(server, path, body, token=PAIR, other=OTHER, outcome="queued",
                      action_count=lambda: len(writes), expected={"origin":"desk", "thread":"target", "route":"tell"})
        assert writes == [("desk", "target", words)]


def test_thread_dictation_returns_words_only_to_its_draft(delivery, monkeypatch):
    monkeypatch.setattr(hub, "_decode", lambda path: path.read_bytes())
    delivery.verification.verify_pcm.return_value = "pass"
    words = "Skip. Tell Mac to say more."
    transcribe = Mock(return_value=(words, "en", True))
    monkeypatch.setattr(delivery.stt, "transcribe_for_review", transcribe)
    monkeypatch.setattr(hub.Handler, "skip_or_suggest", lambda *args: pytest.fail("global router"))
    path = "/v1/thread/dictate?origin=desk&thread=target"
    with running(delivery) as server:
        def dictate(route, token=PAIR):
            return request(server, "POST", route, b"fixture", token=token, media="audio/wav")
        assert dictate(path + "&reply_to=other")[0] == 400
        assert dictate(path.replace("desk", "other"), DESK)[0] == 403
        status, missing = dictate(path.replace("target", "other"))
        assert status == 404 and missing["code"] == "reply_target_unavailable"
        assert dictate(path) == (200, dict(origin="desk", thread="target", transcript=words,
                                           verification="pass", language="en", uncertain=True,
                                           risky=False, tripwire_risky=False,
                                           auto_send_voice=False, cooldown_seconds=2.0))
        delivery.verification.verify_pcm.return_value = "reject"
        assert dictate(path)[0] == 403
        transcribe.assert_called_once_with(b"fixture", (), None)
    assert not (delivery.root / "inbox.jsonl").exists()
    assert not list((delivery.root / "render").glob("utterance-*"))


@pytest.mark.parametrize("status,outcome,code", [
    ("failed", "unknown", None), ("expired", "refused", "expired"),
])
def test_tell_failed_and_expired_wire_results(delivery, monkeypatch, status, outcome, code):
    def send(root, op, payload):
        return {"status": status, "id": json.loads(payload)["id"], "detail": "relay fixture"}

    monkeypatch.setattr(store, "talk", send)
    body = dict(origin="desk", thread="target", text=CANARY, via="text", confirmed=True)
    with running(delivery) as server:
        response, first = request(server, "POST", "/v1/tell", body, key=KEY)
        assert response == 200 and first["status"] == status
        assert receipts.KEY.fullmatch(first["id"]) and first["target"] == "untitled (Codex on desk)"
        assert first["receipt"]["outcome"] == outcome and first["receipt"].get("code") == code


@pytest.mark.parametrize("status,outcome,code", [
    ("ok", "settled", None), ("empty", "refused", "unavailable"), ("unavailable", "refused", "unavailable"),
])
def test_tell_speech_command_receipt_reports_the_effect(delivery, monkeypatch, status, outcome, code):
    import speech_policy

    speech_policy.update(delivery.root, {"replay": True})
    if status != "empty":
        delivery.policy.last = (time.time(), {"text": "Previously spoken"}, "Previously spoken")
    monkeypatch.setattr(delivery.policy, "decision", lambda *args: {"targets": ["desk"] if status == "ok" else []})
    dispatch = Mock()
    monkeypatch.setattr(delivery.policy, "dispatch", dispatch)
    route = "/v1/tell"
    body = {"text": "repeat that", "via": "text"}
    expected = dict(transcript="repeat that", address="", message="", verdict="speech_command", risky=False,
                    candidates=[], sessions=[], echo=None, command="repeat", status=status)
    action_count = (lambda: dispatch.call_count) if status == "ok" else None
    with running(delivery) as server:
        first = check_receipt(server, route, body, token=PAIR, other=OTHER, outcome=outcome,
                              expected={"route": "tell"}, action_count=action_count)
        receipt = first.pop("receipt")
        assert first.pop("replayed") is False and first == expected
        assert receipt.get("code") == code and "deliveryId" not in receipt
        assert request(server, "POST", route, body) == (200, expected)
        assert dispatch.call_count == (2 if status == "ok" else 0)


@pytest.mark.parametrize("status,code", [
    ("disabled", "unavailable"), ("empty", "unavailable"), ("unavailable", "unavailable"),
    ("confirmation_required", "refused"),
])
def test_tell_command_receipt_refusals_use_fixed_codes(status, code):
    assert receipts.status_fields("tell", 200, {"verdict": "speech_command", "status": status}) == {
        "outcome": "refused", "code": code}


@pytest.mark.parametrize("status", ["failed", "refused", "unknown_command", CANARY, None, 7])
def test_tell_command_receipt_is_unknown_unless_the_result_is_a_known_non_effect(status):
    # "refused" tells a client that nothing happened. Only results known to have done nothing may say so.
    assert receipts.status_fields("tell", 200, {"verdict": "speech_command", "status": status}) == {
        "outcome": "unknown"}


def test_mcp_tell_is_queued_and_not_sent_twice(delivery, monkeypatch):
    import mcp_inbox

    delivery.cards.register("desk", dict(thread=THREAD, title="Editor", agent="codex"))
    body = dict(origin="desk", thread=THREAD, text=CANARY, via="text", confirmed=True)
    with running(delivery) as server:
        first = check_receipt(server, "/v1/tell", body, token=PAIR, other=OTHER, outcome="queued", status=202)
        assert first["target"] == "Editor (Codex on desk)"
        assert "unanswered" not in first
        [queued] = mcp_inbox.pull(delivery.root, "desk", THREAD)["messages"]
        assert queued["id"] == first["id"] == first["receipt"]["deliveryId"]
        monkeypatch.setattr(mcp_inbox, "_queue", lambda *args, **kwargs: None)
        assert request(server, "POST", "/v1/tell", body) == (
            429, {"code": "busy", "error": "MCP inbox is full"})


@pytest.mark.parametrize("restricted", [False, True])
@pytest.mark.parametrize("native_status,wire_status,detail", [
    ("queued", "queued", "Queued."),
    ("started", "delivered", "Sent."),
    (None, "queued", "Queued."),
    ("later-runtime-state", "queued", "Queued."),
])
def test_native_t3_tell_reports_the_result_on_the_wire(
        delivery, mcp, t3_home, monkeypatch, restricted, native_status, wire_status, detail):
    call = mcp.call

    def native(tool, **fields):
        result = call(tool, **fields)
        if tool == "t3_thread_send":
            if native_status is None:
                result.pop("delivery")
            else:
                result["delivery"] = native_status
        return result

    monkeypatch.setattr(mcp, "call", native)
    monkeypatch.setattr(store, "SEND_WAIT_S", WAIT_TIMEOUT)
    session = dict(origin="desk", thread=T3_THREAD, agent="codex", title="Build", t3=True, at=time.time())
    store.write(delivery.root / "sessions.jsonl", json.dumps(session) + "\n")
    inbox = delivery.root / "inbox.jsonl"

    def receive():
        wait_until(lambda: inbox.exists() and inbox.stat().st_size)
        record = json.loads(inbox.read_text(encoding="utf-8").splitlines()[-1])
        result = talkback.handle(record, "desk")
        if restricted:
            assert relay_writes.dispatch(delivery.root, "desk", "result", result) == {"ok": True}
        else:
            store.talk(delivery.root, "result", json.dumps(result))
        return result

    body = dict(origin="desk", thread=T3_THREAD, text=CANARY, via="text")
    with running(delivery) as server, ThreadPoolExecutor(max_workers=1) as relay:
        received = relay.submit(receive)
        first = check_receipt(server, "/v1/tell", body, token=PAIR, other=OTHER, outcome=wire_status,
                              expected={"route": "tell", "origin": "desk", "thread": T3_THREAD})
        assert received.result(timeout=WAIT_TIMEOUT) == {"id": first["id"], "status": wire_status, "detail": detail}
    assert (first["status"], first["detail"], first["target"]) == (wire_status, detail, "Build (Codex on desk)")
    assert "unanswered" not in first
    assert first["receipt"]["deliveryId"] == first["id"]
    assert sum(tool == "t3_thread_send" for tool, _ in mcp.calls) == 1


@pytest.mark.parametrize("failure,code,outcome,attempts", [
    ("preflight", "access_unavailable", "refused", 0),
    ("denied", "write_refused", "refused", 1),
    ("after_dispatch", "tell_unconfirmed", "unknown", 1),
])
def test_tell_outcome_distinguishes_refusal_from_lost_acknowledgment(delivery, mcp, monkeypatch,
                                                                    failure, code, outcome, attempts):
    call, sent = mcp.call, []
    def native(tool, **args):
        if tool == "t3_thread_send":
            sent.append(args["clientRequestId"])
            if failure == "denied":
                raise t3_remote.Refused("thread_not_sendable")
            raise t3_remote.RemoteError("connection dropped")
        if failure == "preflight":
            raise t3_remote.RemoteError("cannot check access")
        return call(tool, **args)
    monkeypatch.setattr(mcp, "call", native)
    row = dict(origin="desk", thread=T3_THREAD, title="Build", t3=True, at=time.time())
    store.write(delivery.root / "sessions.jsonl", json.dumps(row) + "\n")
    inbox = delivery.root / "inbox.jsonl"
    def receive():
        wait_until(lambda: inbox.exists() and inbox.stat().st_size)
        record = json.loads(inbox.read_text(encoding="utf8").splitlines()[-1])
        result = talkback.handle(record, "desk")
        assert record["deliveryFacts"] is True and result["code"] == code
        assert relay_writes.dispatch(delivery.root, "desk", "result", result) == {"ok": True}
    body = dict(origin="desk", thread=T3_THREAD, text=CANARY, via="text")
    with running(delivery) as server, ThreadPoolExecutor(max_workers=1) as relay:
        received = relay.submit(receive)
        first = check_receipt(server, "/v1/tell", body, token=PAIR, other=OTHER, outcome=outcome,
                              expected={"route": "tell", "code": code, "origin": "desk", "thread": T3_THREAD})
        assert first["code"] == code
        received.result(timeout=WAIT_TIMEOUT)
    assert len(sent) == attempts


def test_receipt_key_binding_distinguishes_otherwise_identical_same_thread_sends(delivery, monkeypatch):
    monkeypatch.setattr(store, "talk", lambda *_: {"status": "delivered", "id": "e" * 32})
    at = time.time()
    delivery.receipts.clock = lambda: at
    keys = [KEY, "9" * 32]
    body = dict(origin="desk", thread="target", text=CANARY, confirmed=True)
    with running(delivery) as server:
        first = []
        for key in keys:
            status, body_with_receipt = request(server, "POST", "/v1/tell", body, key=key)
            assert status == 200
            record = body_with_receipt["receipt"]
            assert record["keySha256"] == sha256(key.encode("ascii")).hexdigest()
            assert request(server, "POST", "/v1/tell", body, key=key) == (
                200, {"receipt": record, "replayed": True})
            assert request(server, "GET", receipts.BASE + "/" + key) == (200, record)
            first.append(record)
    assert first[0] != first[1]
    assert {k: v for k, v in first[0].items() if k != "keySha256"} == {
        k: v for k, v in first[1].items() if k != "keySha256"}


def test_unrecorded_first_outcome_still_binds_key(delivery, monkeypatch):
    monkeypatch.setattr(store, "talk", lambda *_: {"status": "delivered", "id": "e" * 32})
    monkeypatch.setattr(delivery.receipts, "finish", Mock(side_effect=OSError))
    body = dict(origin="desk", thread="target", text=CANARY, confirmed=True)
    with running(delivery) as server:
        status, response = request(server, "POST", "/v1/tell", body, key=KEY)
        assert status == 200 and response["status"] == "delivered"
        assert response["receipt"] == UNKNOWN_FOR_KEY and response["replayed"] is False


def test_desktop_wake_send_reuses_claim_result(delivery, monkeypatch):
    import wake_remote
    from test_wake_handoff import send, upload

    calls = Mock(return_value={"status": "delivered"})
    monkeypatch.setattr(store, "talk", calls)
    delivery.verification.profile_digest.return_value = "a" * 64
    delivery.auto_send_voice = True
    drafts = upload("Tell Codex to summarize the current build status.", profile="a" * 64, verification="pass")
    with running(delivery) as server:
        _, draft = request(server, "POST", "/v1/wake", drafts, token=DESK)
        plan = send(draft["candidates"][0], draft, False)
        check_receipt(server, "/v1/wake", plan, token=DESK, other=OTHER, outcome="delivered",
                      action_count=lambda: sum(call.args[1] == "send" for call in calls.call_args_list),
                      expected={"origin": "desk", "thread": "target"})


def test_review_capture_keeps_transcript_only_in_first_response(card_api):
    register(card_api)
    assert publish(card_api, dict(BLOCK, options=["Red", "Delete the draft"]))[0] == 201
    service = card_api.hub
    service.auto_send_voice = True
    service.cards.voice = True
    assert service.complete_playback(service.last_owner[0], "2" * 32, "desk", THREAD, CID)
    with running(service) as server:
        first = check_receipt(server, "/v1/utterance?card=" + CID, b"fake voice fixture", token="app", other="other-app",
                              outcome="review", media="audio/wav", expected={"index": 1})
        assert first["risky"] is True and first["verdict"] == "card_retry"
        assert service.cards.lookup(CID)["state"] == "pending"


def test_send_refusal_and_revoked_pairing(delivery):
    body = dict(origin="desk", thread="target", text=CANARY)
    with running(delivery) as server:
        reply, first = request(server, "POST", "/v1/tell", body, key=KEY)
        assert reply == 409
        record = first["receipt"]
        assert record["outcome"] == "refused" and record["code"] == "confirmation_required"
        assert request(server, "POST", "/v1/tell", dict(body, confirmed=True), key=KEY)[1]["code"] == "idempotency_conflict"
        delivery.auto_send_voice = True
        assert request(server, "POST", "/v1/tell", body, key=KEY) == (409, {"receipt": record, "replayed": True})
        token_registry(delivery.root, {OTHER: {"device": "phone"}})
        for method, path, data in (("POST", "/v1/tell", body), ("GET", receipts.BASE + "/" + KEY, None)):
            assert request(server, method, path, data, key=KEY if method == "POST" else None) == (
                401, {"error": "unauthorized"})
    assert not (delivery.root / "inbox.jsonl").exists()


def test_desktop_read_and_repeat_follow_current_origin(delivery, monkeypatch):
    cfg = {"desktop_cross_machine": ["desk"]}
    monkeypatch.setattr(hub.device_scope, "settings", lambda: cfg)
    monkeypatch.setattr(store, "talk", lambda *args, **kwargs: {"status": "delivered"})
    row = dict(origin="mac", thread="remote", agent="codex", t3=True, at=time.time())
    with (delivery.root / "sessions.jsonl").open("a") as out:
        out.write(json.dumps(row) + "\n")
    body = dict(origin="mac", thread="remote", text=CANARY, confirmed=True)
    with running(delivery) as server:
        assert request(server, "POST", "/v1/tell", body, key=KEY, token=DESK)[1]["receipt"]["origin"] == "mac"
        path = receipts.BASE + "/" + KEY
        assert request(server, "GET", path, token=DESK)[1]["outcome"] == "delivered"
        cfg.clear()
        assert request(server, "GET", path, token=DESK) == (200, UNKNOWN_FOR_KEY)
        assert request(server, "POST", "/v1/tell", body, key=KEY, token=DESK)[0] == 403


def test_thread_start_records_identity_and_preserves_first_session(delivery, monkeypatch):
    calls = []
    info = dict(rev="r1", observed=time.time(), projects=[{"id": "p"}],
                agents=[{"instance": "local", "models": [{"id": "model"}]}])
    monkeypatch.setattr(delivery, "catalog", lambda _: info)
    monkeypatch.setattr(delivery, "command", lambda *a, **kw: calls.append(a) or {
        "status": "ok", "data": {"thread": "local:new-thread"}})
    body = dict(origin="desk", catalogRev="r1", project="p", instance="local", model="model", message=CANARY)
    with running(delivery) as server:
        first = check_receipt(server, "/v1/threads", body, token=PAIR, other=OTHER, outcome="delivered", status=201,
                              action_count=lambda: len(calls), expected={"thread": "local:new-thread", "route": "start"})
        assert first["session"]["name"] == CANARY
        assert first["thread"] == first["session"]["thread"] == "local:new-thread"
        assert first["origin"] == first["session"]["origin"] == "desk"
    assert CANARY.encode() not in delivery.receipts.path.read_bytes()


def test_help_start_uses_start_receipt_slug(delivery, monkeypatch):
    info = dict(rev="help", observed=time.time(), projects=[{"id": "p", "name": "Hearwire"}],
                agents=[{"instance": "codex", "models": [{"id": "model"}]}])
    monkeypatch.setattr(delivery, "catalog", lambda _: info)
    monkeypatch.setattr(delivery, "command", lambda *_, **kw: {
        "status": "ok", "data": {"thread": "mcp:help-thread"}})
    with running(delivery) as server:
        first = check_receipt(server, "/v1/threads/help", {"origin": "desk"}, token=PAIR, other=OTHER,
                              outcome="delivered", status=201,
                              expected={"thread": "mcp:help-thread", "origin": "desk", "route": "start"})
        assert first["thread"] == first["session"]["thread"] == "mcp:help-thread"
        assert first["origin"] == first["session"]["origin"] == "desk"


def test_t3_held_answer_records_native_question(delivery, monkeypatch):
    calls = []
    monkeypatch.setattr(delivery.inbox, "find", lambda *_: {"t3": True})
    monkeypatch.setattr(delivery, "catalog", lambda _: {"t3Remote": {"features": ["answer"]}})
    monkeypatch.setattr(delivery, "command", lambda *a, **kw: calls.append(a) or {"status": "ok", "data": {"ok": True}})
    body = dict(action="answer", origin="desk", thread="target", requestId="request:17",
                answers={"plan": [CANARY]}, confirmed=True)
    with running(delivery) as server:
        first = check_receipt(server, "/v1/t3/action", body, token=PAIR, other=OTHER, outcome="settled",
                              action_count=lambda: len(calls), expected={
                                  "requestId": "request:17", "thread": "target", "route": "t3_answer"})
        assert first.keys() == {"ok", "receipt", "replayed"} and first["ok"] is True
    assert CANARY.encode() not in delivery.receipts.path.read_bytes()


@pytest.mark.parametrize("action,outcome", [("queue", "queued"), ("steer", "delivered")])
def test_t3_message_action_uses_action_specific_receipt(delivery, monkeypatch, action, outcome):
    monkeypatch.setattr(delivery.inbox, "find", lambda *_: {"t3": True})
    monkeypatch.setattr(delivery, "catalog", lambda _: {"t3Remote": {"features": [action]}})
    monkeypatch.setattr(delivery, "command", lambda *_: {"status": "ok", "data": {"ok": True}})
    body = dict(action=action, origin="desk", thread="target", text=CANARY, confirmed=True)
    with running(delivery) as server:
        first = check_receipt(server, "/v1/t3/action", body, token=PAIR, other=OTHER, outcome=outcome,
                              expected={"thread": "target", "origin": "desk", "route": "t3_" + action})
        assert first.keys() == {"ok", "receipt", "replayed"} and first["ok"] is True


@pytest.mark.parametrize("voice", [False, True])
def test_card_answer_preserves_first_result_and_is_bound_to_origin(card_api, voice):
    register(card_api)
    assert publish(card_api, dict(BLOCK, options=[CANARY, "Blue"]))[0] == 201
    service = card_api.hub
    if voice:
        service.auto_send_voice = True
        service.cards.voice = True
        assert service.complete_playback(service.last_owner[0], "2" * 32, "desk", THREAD, CID)
        path, data, media = "/v1/utterance?card=" + CID, b"fake voice fixture", "audio/wav"
    else:
        path, data, media = "/v1/cards/" + CID + "/answer", dict(index=0, requestId="draft"), "application/json"
    with running(service) as server:
        first = check_receipt(server, path, data, token="app", other="other-app", outcome="settled", media=media,
                              expected={"requestId": CID, "thread": THREAD, "index": 1 if voice else 0})
        assert first["verdict" if voice else "answer"] == ("card_answered" if voice else CANARY)
        if voice:
            assert (first["card"], first["index"]) == (CID, 1)
        else:
            assert (first["id"], first["state"], first["index"]) == (CID, "answered", 0)
            assert "requestId" not in first
            status, readback = request(server, "GET", f"/v1/cards/{CID}", token="app")
            assert status == 200 and "requestId" not in readback
            assert (readback["id"], readback["origin"], readback["thread"], readback["index"]) == (
                CID, "desk", THREAD, 0)
    assert service.cards.lookup(CID)["state"] == "answered"
    assert CANARY.encode() not in service.receipts.path.read_bytes()


def test_held_card_answer_and_unmatched_retry_on_the_wire(card_api):
    register(card_api)
    publish(card_api)
    service = card_api.hub
    service.cards.voice = True
    assert service.complete_playback(service.last_owner[0], "2" * 32, "desk", THREAD, CID)
    route = f"/v1/cards/{CID}/answer"
    with running(service) as server:
        service.transcribe.return_value = ("unmatched speech", "en")
        capture = f"/v1/utterance?card={CID}"
        status, result = request(server, "POST", capture, b"clip", token="app", media="audio/wav")
        assert status == 200 and (result["verdict"], result["card"]) == ("card_retry", CID)
        assert "index" not in result
        service.transcribe.return_value = ("two", "en")
        status, result = request(server, "POST", capture, b"clip", token="app", media="audio/wav")
        assert status == 200 and (result["verdict"], result["card"], result["index"]) == ("card_retry", CID, 1)
        assert result["risky"] is True
        body = {"index": 1, "requestId": "held-answer"}
        assert request(server, "POST", route, body, token="app") == (
            409, {"error": "confirmation_required", "code": "confirmation_required"})
        assert request(server, "POST", route, dict(body, confirmed=True), token="app") == (
            200, {"id": CID, "state": "answered", "index": 1, "answer": BLOCK["options"][1]})


def test_card_answer_refusal_bodies_on_the_wire(card_api, monkeypatch):
    register(card_api)
    assert publish(card_api)[0] == 201
    service = card_api.hub
    body = {"index": 0, "requestId": "choose"}
    route = f"/v1/cards/{CID}/answer"
    with running(service) as server:
        for path, fields, media, status, code in (
            (route, dict(body, index=2), "application/json", 400, "invalid_input"),
            (route, body, "text/plain", 415, "unsupported_media"),
            ("/v1/cards/missing/answer", body, "application/json", 404, "unknown_card"),
        ):
            assert request(server, "POST", path, fields, token="app", media=media) == (
                status, {"error": code, "code": code})
        assert request(server, "POST", route, body, token="app")[0] == 200
        assert request(server, "POST", route, dict(body, requestId="new"), token="app") == (
            409, {"error": "card_closed", "code": "card_closed"})
        monkeypatch.setattr(service.cards, "resolve", Mock(side_effect=OSError("synthetic store failure")))
        assert request(server, "POST", route, body, token="app") == (
            503, {"error": "unavailable", "code": "unavailable"})


@pytest.mark.parametrize("decision", ["approve", "deny", "voice"])
def test_approval_receipt_does_not_reapply_decision(approval_api, fast_signing, monkeypatch, decision):
    import approval_api as approvals_http

    item = create_approval(approval_api)
    service = approval_api.hub
    suffix, headers = "answer", None
    media = "application/json"
    if decision == "voice":
        suffix, data, media = "voice", b"fake approval speech", "audio/wav"
        headers = {"X-Hearwire-Device-Auth": CANARY}
        # Existing native signature/voice/expiry chains are covered in test_approvals.
        monkeypatch.setattr(approvals_http, "voice", lambda h, state, config, key, dev:
                            state.finish_answer(key, dev, "approve"))
    else:
        data = dict(decision=decision, **(fast_signing if decision == "approve" else {}))
    expected = "denied" if decision == "deny" else "approve_pending"
    calls = Mock(wraps=service.approvals.finish_answer)
    monkeypatch.setattr(service.approvals, "finish_answer", calls)
    with running(service) as server:
        first = check_receipt(server, f"/v1/approvals/{item['id']}/{suffix}", data, token="owner", other="other",
                              outcome="settled", media=media, extra=headers, action_count=lambda: calls.call_count,
                              expected={"requestId": item["id"], "state": expected})
        assert first.keys() == {"id", "state", "receipt", "replayed"}
        assert (first["id"], first["state"]) == (item["id"], expected)
    assert CANARY.encode() not in service.receipts.path.read_bytes()


@pytest.mark.parametrize("action", ["answer", "deny"])
def test_secret_receipt_retains_neither_envelope_nor_signature(app, monkeypatch, action):
    app.enable()
    native = raw_request()
    status, item = app.http("POST", RELAY, native, LAPTOP)
    assert status == 201
    card = app.pending()
    data = seal(app.phone_key, card) if action == "answer" else {}
    calls = Mock(wraps=app.hub.secret_requests.resolve)
    monkeypatch.setattr(app.hub.secret_requests, "resolve", calls)
    expected = "answered" if action == "answer" else "denied"
    path = f"{APP}/{item['id']}/{action}"
    first = check_receipt(app.server, path, data, token=PHONE, other=TABLET, outcome="settled",
                          action_count=lambda: calls.call_count, expected={"requestId": item["id"], "state": expected},
                          forbidden=(*data["envelope"].values(), data["signature"]) if action == "answer" else ())
    assert first.keys() == {"id", "state", "receipt", "replayed"}
    assert (first["id"], first["state"]) == (item["id"], expected)
    if action == "answer":
        assert app.http("POST", f"{RELAY}/{item['id']}/claim", proof(native), LAPTOP)[0] == 200
        assert app.http("POST", f"{RELAY}/{item['id']}/claim", proof(native), LAPTOP)[0] == 409


def test_approval_settings_only_acknowledges_disabling(approval_api):
    with running(approval_api.hub) as server:
        route = "/v1/approvals/settings"
        assert request(server, "POST", route, {"phone_approvals": True}, token="owner") == (
            403, {"error": "local_only", "code": "local_only"})
        assert request(server, "POST", route, {"phone_approvals": False}, token="other") == (
            404, {"error": "not_found", "code": "not_found"})
        status, disabled = request(server, "POST", route, {"phone_approvals": False}, token="owner")
        assert status == 200 and disabled.keys() == {"phone_approvals"} and disabled["phone_approvals"] is False


def test_secret_settings_echo_the_requested_restrictions(app):
    app.enable()
    patch = {"file_lifetime": 20, "allow_machines": ["laptop"], "allow_projects": ["Budget"]}
    status, updated = request(app.server, "POST", SETTINGS, patch, token=PHONE)
    assert status == 200 and updated == dict(patch, secret_requests=True, answer_device="the-phone")
    assert updated["secret_requests"] is True and type(updated["file_lifetime"]) is int
    for rejected in ({"secret_requests": True}, {"answer_device": "the-phone"}, updated,
                     {"allow_machines": ["laptop", "mac"]}):
        assert request(app.server, "POST", SETTINGS, rejected, token=PHONE) == (
            403, {"error": "forbidden", "code": "forbidden"})
    assert request(app.server, "GET", SETTINGS, token=PHONE) == (200, updated)
    status, disabled = request(app.server, "POST", SETTINGS, {"secret_requests": False}, token=PHONE)
    assert status == 200 and disabled["secret_requests"] is False
    assert request(app.server, "POST", SETTINGS, {"file_lifetime": 4}, token=PHONE) == (
        400, {"error": "invalid_input", "code": "invalid_input"})


@pytest.mark.parametrize("flow", ["tell", "phone_wake", "desktop_wake"])
def test_disconnect_after_pty_staging_recovers_receipt(delivery, tmp_path, monkeypatch, flow):
    import phone_wake
    import terminal_wrapper
    import wake_remote
    from test_wake_handoff import send, upload

    thread = "pty-" + "d" * 32
    target = dict(origin="desk", thread=thread)
    session = dict(target, title="Build", agent="codex", at=time.time())
    store.write(delivery.root / "sessions.jsonl", json.dumps(session) + "\n")
    inbox = delivery.root / "inbox.jsonl"
    monkeypatch.setattr(terminal_wrapper, "_path", lambda _: tmp_path / "terminal.db")
    monkeypatch.setattr(store, "SEND_WAIT_S", WAIT_TIMEOUT)
    monkeypatch.setattr(phone_wake, "enabled", lambda _: True)
    monkeypatch.setattr(wake_remote, "playback_status", lambda *_: dict(speaking=False, muted=False))
    delivery.verification.profile_digest.return_value = "a" * 64

    class DropResponse(hub.Handler):
        def send_response(self, code, message=None):
            if self.command == "POST" and self.headers.get(receipts.HEADER) == KEY and DropResponse.drop:
                DropResponse.drop = False
                self.connection.shutdown(socket.SHUT_RDWR)
                raise BrokenPipeError
            return super().send_response(code, message)

        drop = True

    def receive():
        wait_until(lambda: inbox.exists() and inbox.stat().st_size)
        [line] = inbox.read_text(encoding="utf-8").splitlines()
        record = json.loads(line)
        result = talkback.handle(record, target["origin"])
        assert result["status"] == "delivered"
        assert relay_writes.dispatch(delivery.root, target["origin"], "result", result) == {"ok": True}
        return record

    path, token, route = "/v1/tell", PAIR, "tell"
    body = dict(target, text=CANARY, via="text", confirmed=True)
    lookup = receipts.BASE + "/" + KEY
    with terminal_wrapper._mailbox(thread) as mailbox, running(delivery, DropResponse) as server:
        if flow == "phone_wake":
            status, draft = request(server, "POST", "/v1/route", dict(body, trigger="wake"))
            assert status == 200, draft
            body = dict(body, trigger="wake", wake_ticket=draft["wake_ticket"], text=draft["message"], via="voice")
        elif flow == "desktop_wake":
            path, token, route = "/v1/wake", DESK, "wake_tell"
            status, draft = request(server, "POST", path, upload(profile="a" * 64, verification="pass"), token=token)
            assert status == 200, draft
            body = send(draft["candidates"][0], draft, True)

        with ThreadPoolExecutor(max_workers=1) as relay:
            received = relay.submit(receive)
            with pytest.raises(RemoteDisconnected):
                request(server, "POST", path, body, token=token, key=KEY)
            record = received.result(timeout=WAIT_TIMEOUT)
        text, = mailbox.execute("SELECT draft FROM mailbox").fetchone()
        assert text == talkback.PREFIX[record["via"]] + body["text"]
        status, receipt = request(server, "GET", lookup, token=token)
        assert status == 200 and receipt["outcome"] == "delivered"
        assert receipt["deliveryStage"] == "staged"
        assert receipt["route"] == route and receipt["deliveryId"] == record["id"]
        assert (receipt["origin"], receipt["thread"]) == (target["origin"], thread)
        assert request(server, "GET", lookup, token=OTHER) == (200, UNKNOWN_FOR_KEY)
        assert request(server, "POST", path, body, token=token, key=KEY) == (
            200, {"receipt": receipt, "replayed": True})
        assert len(inbox.read_bytes().splitlines()) == 1


def test_crash_reservation_and_pairing_quota(delivery, monkeypatch):
    monkeypatch.setattr(receipts, "PAIR_LIMIT", 1)
    calls = Mock(return_value={"status": "delivered"})
    monkeypatch.setattr(store, "talk", calls)
    body = dict(origin="desk", thread="target", text=CANARY, confirmed=True)
    with running(delivery) as server:
        entered, release = Event(), Event()

        def paused(*args):
            entered.set()
            assert release.wait(WAIT_TIMEOUT)
            return calls(*args)

        monkeypatch.setattr(store, "talk", paused)
        with ThreadPoolExecutor(1) as pool:
            try:
                original = pool.submit(request, server, "POST", "/v1/tell", body, key=KEY)
                assert entered.wait(WAIT_TIMEOUT)
                server.hub = hub.Hub(delivery.root, render_phone=False, verification=Mock())
                assert request(server, "GET", receipts.BASE + "/" + KEY)[1]["outcome"] == "unknown"
                assert request(server, "POST", "/v1/tell", body, key=KEY)[1]["receipt"]["outcome"] == "unknown"
                assert request(server, "POST", "/v1/tell", body, key="f" * 32) == (429, {
                    "error": "receipts_full", "code": "receipts_full"})
            finally:
                release.set()
            assert original.result(timeout=WAIT_TIMEOUT)[1]["receipt"]["outcome"] == "delivered"
        assert request(server, "POST", "/v1/tell", body, key=KEY, token=OTHER)[1]["receipt"]["outcome"] == "delivered"
    assert calls.call_count == 2


def test_receipts_are_private_reported_and_purged(delivery, monkeypatch, capsys):
    monkeypatch.setattr(store, "talk", lambda *args, **kwargs: {"status": "delivered"})
    body = dict(origin="desk", thread="target", text=CANARY, confirmed=True)
    with running(delivery) as server:
        assert request(server, "POST", "/v1/tell", body, key=KEY)[0] == 200
        path = delivery.receipts.path
        assert not path.is_relative_to(delivery.root)
        from test_secret_requests import file_acl

        file_acl(path)
        assert KEY.encode() not in path.read_bytes() and CANARY.encode() not in path.read_bytes()
        assert privacy.report((), delivery.root) == 0
        assert "Retained delivery receipts: 1" in capsys.readouterr().out
        base = "/v1/privacy/purge"
        _, preview = request(server, "POST", base + "/preview", {"origin": None, "categories": ["delivery_receipts"]})
        assert preview["categories"]["delivery_receipts"]["count"] == 1
        assert request(server, "POST", base, {"reviewId": preview["reviewId"], "confirmed": True})[0] == 200
        assert request(server, "GET", receipts.BASE + "/" + KEY) == (200, UNKNOWN_FOR_KEY)
        assert request(server, "POST", "/v1/tell", body, key=KEY)[0] == 200
        monkeypatch.setattr("builtins.input", lambda _prompt: "PURGE")
        assert privacy.purge((), delivery.root) == 0
        assert request(server, "GET", receipts.BASE + "/" + KEY) == (200, UNKNOWN_FOR_KEY)


def test_reservation_and_outcome_have_separate_sync_modes(delivery, monkeypatch):
    levels = []
    transaction = delivery.receipts.transaction

    @contextmanager
    def observe(**options):
        with transaction(**options) as db:
            levels.append(db.execute("PRAGMA synchronous").fetchone()[0])
            yield db

    monkeypatch.setattr(delivery.receipts, "transaction", observe)
    decision, reservation = delivery.receipts.reserve(b"pair", b"key", b"body", "tell", {})
    assert decision == "reserved"
    assert delivery.receipts.finish(b"pair", b"key", reservation, {}, 200, {"outcome": "delivered"})
    assert levels == [2, 1]  # FULL reservation, NORMAL outcome


def test_busy_receipt_sweep_skips_without_waiting_and_retries_next_tick(delivery, monkeypatch):
    now = [time.time()]
    ledger = delivery.receipts
    ledger.clock = lambda: now[0]
    assert ledger.reserve(b"pair", b"key", b"body", "tell", {})[0] == "reserved"
    now[0] += receipts.TTL_S
    connect = sqlite3.connect
    timeouts = []

    def observe(path, *args, **kwargs):
        if path == ledger.path:
            timeouts.append(kwargs.get("timeout"))
        return connect(path, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", observe)
    with closing(connect(ledger.path)) as locked:
        locked.execute("BEGIN IMMEDIATE")
        delivery.tick()
        assert timeouts == [0]
        assert locked.execute("SELECT count(*) FROM receipts").fetchone() == (1,)
        locked.commit()
    delivery.tick()
    assert timeouts == [0, 0]
    assert ledger.storage()["count"] == 0


def test_doctor_reports_receipt_presence_and_private_mode(delivery, tmp_path, monkeypatch):
    import os
    from pathlib import Path

    import diagnostics
    import t3_remote

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(diagnostics.routing, "directory", str(delivery.root))
    monkeypatch.setattr(diagnostics.routing, "host", "")
    monkeypatch.setattr(diagnostics.routing, "settings", {"hub_serve": True, "local_speaker": False, "no_hooks": True})
    monkeypatch.setattr(diagnostics, "probe", lambda *args, **kwargs: (True, ""))
    monkeypatch.setattr(t3_remote, "start_diagnostic", lambda: ("skip", "", ""))

    def report():
        data = diagnostics.report(tmp_path, lambda: False, tmp_path / "off")
        detail = next(check["detail"] for check in data["checks"] if check["id"] == "hub.delivery_receipts")
        return data["delivery_receipts"], detail

    assert report() == ({"present": False, "mode": None, "private": None}, "Absent")
    assert not delivery.receipts.path.exists()
    assert delivery.receipts.reserve(b"pair", b"key", b"body", "tell", {})[0] == "reserved"
    mode = "owner-only ACL" if os.name == "nt" else "0600"
    assert report() == ({"present": True, "mode": mode, "private": True}, f"Present, {mode}")


@pytest.mark.parametrize("kind", ["unreadable_header", "quick_check", "empty_file"])
def test_corrupt_receipt_ledger_recovers_after_window_only(delivery, monkeypatch, kind):
    import os

    import diagnostics

    ledger = delivery.receipts
    calls = Mock(return_value={"status": "delivered"})
    monkeypatch.setattr(store, "talk", calls)
    body = dict(origin="desk", thread="target", text=CANARY, confirmed=True)
    with running(delivery) as server:
        assert request(server, "POST", "/v1/tell", body, key=KEY)[0] == 200
        if kind == "unreadable_header":
            ledger.path.write_bytes(b"not a sqlite ledger" * 512)
        elif kind == "empty_file":
            ledger.path.write_bytes(b"")
        else:
            with closing(sqlite3.connect(ledger.path)) as db, db:
                db.execute("CREATE TABLE broken (n INTEGER CHECK(n > 0))")
                db.execute("PRAGMA ignore_check_constraints=ON")
                db.execute("INSERT INTO broken VALUES (-1)")
            with closing(sqlite3.connect(ledger.path)) as db:
                assert db.execute("PRAGMA quick_check(1)").fetchall() != [("ok",)]
        damaged = ledger.path.read_bytes()
        now = [time.time()]
        os.utime(ledger.path, (now[0], now[0]))
        ledger.clock = lambda: now[0]
        now[0] += receipts.TTL_S - 1
        assert request(server, "POST", "/v1/tell", body, key=KEY) == (
            503, {"error": "receipts_unavailable", "code": "receipts_unavailable"})
        assert privacy.receipt_storage(delivery.root, remove=True)["failed"] == 1
        assert ledger.path.read_bytes() == damaged and not list(ledger.quarantines()) and calls.call_count == 1

        now[0] += 2
        assert request(server, "GET", receipts.BASE + "/" + KEY) == (200, UNKNOWN_FOR_KEY)
        [(at, archive)] = ledger.quarantines()
        assert (archive / ledger.path.name).read_bytes() == damaged
        from test_secret_requests import file_acl

        file_acl(archive / ledger.path.name)
        info = ledger.permissions()
        assert info["present"] is False and info["quarantined_at"] == store.iso(at / 1_000_000_000)
        assert "set aside" in diagnostics.receipt_detail(info)
        assert request(server, "POST", "/v1/tell", body, key="a" * 32)[1]["receipt"]["outcome"] == "delivered"
        assert privacy.receipt_storage(delivery.root, remove=True)["count"] == 2
        assert not archive.exists() and ledger.storage()["count"] == 0
    assert calls.call_count == 2


def test_recent_journal_keeps_old_corrupt_receipt_ledger_from_being_replaced(delivery):
    import os

    ledger = delivery.receipts
    assert ledger.ensure_private(create=True)
    ledger.path.write_bytes(b"not a sqlite ledger" * 512)
    os.utime(ledger.path, (1, 1))
    journal = ledger.path.with_name(ledger.path.name + "-journal")
    journal.write_bytes(b"recent transaction marker")
    with ledger.access():
        assert not ledger.quarantine(ledger.stamp())
    assert ledger.path.exists() and not list(ledger.quarantines())


@pytest.mark.parametrize("after_rotation", [False, True])
def test_interrupted_schema_creation_does_not_publish_an_empty_ledger(delivery, monkeypatch, after_rotation):
    import os
    import subprocess
    import sys

    ledger = delivery.receipts
    if after_rotation:
        assert ledger.ensure_private(create=True)
        ledger.path.write_bytes(b"old corrupt ledger")
        os.utime(ledger.path, (1, 1))
    child = subprocess.run([sys.executable, "-B", "-c", """
import os
from pathlib import Path
import sys
import delivery_receipts as receipts

ledger = receipts.Ledger(Path(sys.argv[1]))
create = receipts.create_schema

def interrupt(db):
    assert not ledger.path.exists()
    create(db)
    assert not ledger.path.exists()
    os._exit(41)

receipts.create_schema = interrupt
ledger.reserve(b"pair", b"key", b"body", "tell", {})
""", str(delivery.root)], timeout=WAIT_TIMEOUT, capture_output=True,
                           cwd=Path(__file__).resolve().parents[1] / "core")
    assert child.returncode == 41, child.stderr.decode(errors="replace")
    assert not ledger.path.exists()
    _, staged = ledger.staging(ledger.path.parent)
    assert staged.is_file()
    from test_secret_requests import file_acl

    file_acl(staged)
    calls = Mock(return_value={"status": "delivered"})
    monkeypatch.setattr(store, "talk", calls)
    body = dict(origin="desk", thread="target", text=CANARY, confirmed=True)
    with running(delivery) as server:
        status, first = request(server, "POST", "/v1/tell", body, key=KEY)
        assert status == 200 and first["receipt"]["outcome"] == "delivered"
        assert request(server, "POST", "/v1/tell", body, key=KEY)[1]["replayed"] is True
    assert calls.call_count == 1
    assert not any(path.exists() for path in ledger.staging(ledger.path.parent))
    assert len(list(ledger.quarantines())) == int(after_rotation)
    file_acl(ledger.path)


def test_fresh_truncated_receipt_database_with_journal_fails_closed(delivery, monkeypatch):
    ledger = delivery.receipts
    assert ledger.reserve(b"pair", b"key", b"body", "tell", {})[0] == "reserved"
    ledger.path.write_bytes(b"")
    journal = ledger.path.with_name(ledger.path.name + "-journal")
    journal.write_bytes(b"existing rollback journal")
    calls = Mock(return_value={"status": "delivered"})
    monkeypatch.setattr(store, "talk", calls)
    body = dict(origin="desk", thread="target", text=CANARY, confirmed=True)
    with running(delivery) as server:
        assert request(server, "POST", "/v1/tell", body, key=KEY) == (
            503, {"error": "receipts_unavailable", "code": "receipts_unavailable"})
    assert calls.call_count == 0
    assert ledger.path.read_bytes() == b"" and journal.read_bytes() == b"existing rollback journal"
    assert not list(ledger.quarantines())


def test_serve_claims_the_spool_instance_before_binding_a_port(delivery, monkeypatch):
    def unexpected(*args):
        pytest.fail("a second hub tried to bind a port for the same spool")

    monkeypatch.setattr(hub, "HubServer", unexpected)
    with receipts.hub_instance(delivery.root), pytest.raises(FileExistsError):
        hub.serve(delivery.root, 0, render_phone=False)


@pytest.mark.parametrize("result,outcome,status", [({"ok": True}, "settled", 200),
    ({"code": "write_refused"}, "refused", 409), ({"code": "photo_unconfirmed"}, "unknown", 409)])
def test_photo_receipt_correlates_without_a_second_upload(delivery, monkeypatch, result, outcome, status):
    import uuid
    calls = []
    monkeypatch.setattr(delivery.inbox, "find", lambda *_: {"t3": True})
    monkeypatch.setattr(delivery, "catalog", lambda _: {"t3Remote": {"features": ["photo"]}})
    monkeypatch.setattr(delivery, "command", lambda *args: calls.append(args) or {"status": "ok", "data": result})
    body = dict(origin="desk", thread="target", image="/9j/2Q==", text=CANARY, attempt=str(uuid.uuid4()), confirmed=True)
    with running(delivery) as server:
        check_receipt(server, "/v1/t3/photo", body, token=PAIR, other=OTHER, outcome=outcome, status=status,
                      action_count=lambda: len(calls), expected={"route": "t3_photo", "origin": "desk", "thread": "target"})


def test_bound_provider_photo_receipt(card_api):
    import base64
    import io
    import uuid
    Image = pytest.importorskip("PIL.Image")

    register(card_api)
    with running(card_api.hub) as server:
        photo = io.BytesIO()
        Image.new("RGB", (12, 18), "blue").save(photo, "JPEG")
        proof = dict(thread=THREAD, proof="z"*43, until=time.time()+120)
        assert request(server,"POST","/v1/relay/photo-inbox",proof,token="relay")[0] == 200
        body = dict(origin="desk", thread=THREAD, attempt=str(uuid.uuid4()), image=base64.b64encode(photo.getvalue()).decode(),
                    text="Read the picture", confirmed=True)
        check_receipt(server,"/v1/cards/photo",body,token="app",other="other-app",outcome="settled",status=202,
                      expected={"origin":"desk","thread":THREAD,"route":"card_photo"})
        status, received = request(server,"POST","/v1/relay/photo-inbox",proof,token="relay")
        assert status == 200 and received["caption"] == "Read the picture"
        assert Image.open(io.BytesIO(base64.b64decode(received["image"]))).size == (12,18)


def test_access_through_authenticated_http_router(delivery, monkeypatch):
    calls = []
    def command(origin, kind, fields):
        calls.append((origin, kind, fields))
        return dict(status="ok", data=dict(thread="target", runtimeMode="full-access", maximum="approval-required",
                                           answer=False, photo=False))
    monkeypatch.setattr(delivery, "catalog", lambda _: {"t3Remote": {"features": ["access", "photo", "answer"]}})
    monkeypatch.setattr(delivery.inbox, "find", lambda origin, thread: {"t3": True} if (origin, thread) == ("desk", "target") else None)
    monkeypatch.setattr(delivery, "command", command)
    with running(delivery) as server:
        path = "/v1/t3/access?origin=desk&thread=target"
        assert request(server, "GET", path, token="invalid")[0] == 401
        assert request(server, "GET", path) == (200, dict(origin="desk", thread="target", runtimeMode="full-access",
                                                          maximum="approval-required", answer=False, photo=False))
        assert request(server, "GET", path.replace("desk", "other"), token=DESK)[0] == 403
    assert len(calls) == 1 and calls[0][2]["op"] == "access"
