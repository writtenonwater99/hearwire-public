"""Proof tests for the OP security review findings (OP-xx).

Each test states the property that should hold and is marked strict xfail while the
finding is open, so the suite stays green today and flips when the fix lands.
Everything runs in tmp_path or on 127.0.0.1:0 with generated keys and fake values.
No live hub, T3, SSH, ACL or agent settings are touched.
"""
import base64
from email.message import Message
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock
import uuid

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

import approvals
import hub
import hub_store
import relay_writes
import windows_acl


def _registry(root, name, values):
    hub_store.write(root / name, json.dumps({
        hashlib.sha256(token.encode()).hexdigest(): entry for token, entry in values.items()
    }), private=True)


def _phone_key():
    private = ec.generate_private_key(ec.SECP256R1())
    public = private.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    return private, base64.b64encode(public).decode()


@pytest.fixture
def owner_only_tmp(tmp_path, monkeypatch):
    # The real ACL checker is exercised elsewhere; here only tmp_path files are accepted.
    monkeypatch.setattr(windows_acl, "check_open_file",
                        lambda path, stream, **_: path.is_relative_to(tmp_path))
    return tmp_path


def _http(service, method, route, data=None, *, token="nobody", media="application/json"):
    handler = object.__new__(hub.Handler)
    handler.server = SimpleNamespace(hub=service)
    handler.path, handler.command = route, method
    handler.headers = Message()
    if token is not None:
        handler.headers["Authorization"] = "Bearer " + token
    handler.headers["Content-Type"] = media
    body = json.dumps(data or {}).encode()
    handler.headers["Content-Length"] = str(len(body))
    handler.connection, handler.rfile = Mock(), io.BytesIO(body)
    handler.reply = Mock()
    getattr(handler, "do_" + method)()
    args = handler.reply.call_args.args
    return (args[1] if len(args) > 1 else 200), args[0]


# OP-01 ---------------------------------------------------------------------------------------

def test_op01_t3_grant_is_not_sent_to_whatever_holds_the_loopback_port(monkeypatch, tmp_path):
    """While T3 is stopped any local account can bind its loopback port. The catalog loop
    (every 60 s) and each phone action then hand that process the owner's T3 OAuth bearer."""
    import t3_remote

    captured = []

    class Squatter(BaseHTTPRequestHandler):
        def do_POST(self):
            captured.append(self.headers.get("Authorization"))
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Squatter)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        port = server.server_address[1]
        marker = tmp_path / "userdata/server-runtime.json"
        marker.parent.mkdir()
        marker.write_text(json.dumps(dict(pid=os.getpid(), port=port, startedAt="test")), encoding="utf-8")
        monkeypatch.setenv("T3CODE_HOME", str(tmp_path))
        monkeypatch.setenv("HEARWIRE_T3_MCP_PORT", str(port))
        monkeypatch.setenv("HEARWIRE_T3_MCP_TOKEN", "FAKE-T3-GRANT-" + "x" * 24)
        connection = t3_remote.client()
        assert connection is not None
        with pytest.raises(t3_remote.RemoteError):
            connection.connect()
    finally:
        server.shutdown()
        server.server_close()
    # Holds only once the client verifies the listening process belongs to T3 and the owner.
    assert captured == []


# OP-02 ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("method, route", [
    ("GET", "/v1/approvals"),
    ("POST", "/v1/relay/approvals"),
    ("POST", "/v1/relay/secret-requests/challenge"),
    ("GET", "/v1/secret-requests"),
])
def test_op02_unauthenticated_requests_do_not_write_the_audit_log(owner_only_tmp, method, route):
    """Refusals stay in memory until the periodic audit summary."""
    root = owner_only_tmp
    service = hub.Hub(root, render_phone=False, verification=Mock())
    log = root / "talkback.jsonl"
    before = log.read_bytes() if log.exists() else b""
    status, _ = _http(service, method, route, {}, token="not-a-paired-token-" + "z" * 20)
    assert status == 401
    after = log.read_bytes() if log.exists() else b""
    assert after == before
    assert sum(service.preauth_refusals.peers.values()) == 1


def test_op02_preauth_summary_is_bounded_across_routes_and_peers(owner_only_tmp, monkeypatch):
    import hub_audit

    service = hub.Hub(owner_only_tmp, render_phone=False, verification=Mock())
    now = 100
    monkeypatch.setattr(hub_audit, "time", SimpleNamespace(monotonic=lambda: now))
    counter = service.preauth_refusals
    monkeypatch.setattr(counter, "PEERS", 2)
    monkeypatch.setattr(counter, "MAX_COUNT", 3)
    log = owner_only_tmp / "talkback.jsonl"
    hub_store.talk(owner_only_tmp, "log", json.dumps({"id": "a" * 32, "verdict": "existing_activity"}))
    before = log.read_bytes()
    for method, route in (("POST", "/v1/tell"), ("POST", "/v1/utterance"),
                          ("POST", "/v1/relay/session"), ("POST", "/v1/settings/secret-requests?invalid=1")):
        assert _http(service, method, route, token=None)[0] == 401
    assert counter.peers == {None: 3}
    for peer in ("198.51.100.1", "198.51.100.2", "198.51.100.3", "198.51.100.4", "198.51.100.5"):
        counter.note((peer, 4000))
    assert len(counter.peers) == 2 and counter.overflow == 3
    service.tick()
    assert log.read_bytes() == before
    now += counter.INTERVAL
    service.tick()
    summary = [json.loads(line) for line in log.read_text("utf-8").splitlines()][1:]
    assert len(summary) == 1
    assert summary[0]["verdict"] == "preauth_refusals"
    assert (summary[0]["refusals"], summary[0]["tracked_peers"], summary[0]["overflow"]) == (7, 2, 3)
    assert "198.51.100." not in log.read_text("utf-8")
    counter.note(("198.51.100.6", 4000))
    service.tick()
    assert len(log.read_text("utf-8").splitlines()) == 2


def test_op02_disabled_routes_reject_before_reading_body(owner_only_tmp, monkeypatch):
    import approval_api
    import secret_requests

    _registry(owner_only_tmp, "rich-relays.json", {"relay-token": {"origin": "peer"}})
    service = hub.Hub(owner_only_tmp, render_phone=False, verification=Mock())
    body = Mock(side_effect=AssertionError("disabled feature read a request body"))
    monkeypatch.setattr(approval_api, "json_body", body)
    monkeypatch.setattr(secret_requests, "body", body)
    for route, code in (("/v1/relay/approvals", "disabled"), ("/v1/relay/secret-requests/challenge", "not_enabled")):
        assert _http(service, "POST", route, token="relay-token") == (403, {"error": code, "code": code})
    body.assert_not_called()
    assert not (owner_only_tmp / "talkback.jsonl").exists()


# OP-03 ---------------------------------------------------------------------------------------

def test_op03_secret_entry_uses_the_key_enrolled_by_the_approvals_cli(owner_only_tmp):
    """Secret entry must enable from the same enrollment written by approvals."""
    import secret_requests

    root = owner_only_tmp
    hub_store.initialize(root)
    _registry(root, "tokens.json", {"phone-token-" + "p" * 20: {"device": "phone", "form": "phone"}})
    _, public = _phone_key()
    approvals.enroll(root, "phone", public)
    service = secret_requests.SecretRequests(root, lambda *_: None, timers=False)
    service.lockdown = lambda *, recent=False: True
    settings = service.update_local(dict(secret_requests=True, answer_device="phone"))
    assert settings["secret_requests"] is True


# OP-04 ---------------------------------------------------------------------------------------

def test_op04_approval_lockdown_gate_rejects_an_unrestricted_ssh_key(owner_only_tmp, monkeypatch):
    """Fresh broker evidence plus a self-declared hub_locked_down enables approvals even when the
    hub account still accepts an unrestricted SSH key from a peer (the secrets gate checks
    authorized_keys; this gate does not). That peer can read every relay seal key."""
    from relay_broker import ready
    import secret_lockdown

    root = owner_only_tmp / "spool"
    root.mkdir()
    home = owner_only_tmp / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "authorized_keys").write_text(
        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKEFAK legacy@peer\n")
    monkeypatch.setattr(approvals.Path, "home", staticmethod(lambda: home))
    monkeypatch.setattr(approvals.routing, "load",
                        lambda **kwargs: ({"hub_locked_down": True}, "", "hub", "", ""))
    hub_store.initialize(root)
    _registry(root, "tokens.json", {"phone-token-" + "p" * 20: {"device": "phone", "form": "phone"}})
    _, public = _phone_key()
    hub_store.write(root / approvals.ENROLLMENT, json.dumps({"device": "phone", "public_key": public}),
                    private=True)
    ready(root, "peer")
    config = dict(phone_approvals=True, decision_transport="locked_down", activation="e" * 32,
                  relay_keys={"peer": "b" * 64})
    hub_store.write(root / approvals.POLICY, json.dumps(config), private=True)
    shared_check = Mock(wraps=secret_lockdown.verified)
    monkeypatch.setattr(secret_lockdown, "verified", shared_check)
    with pytest.raises(approvals.Refusal):
        approvals.settings(root)
    shared_check.assert_called_once_with(root, approvals.routing.default_device(), recent=True)
    shared_check.side_effect = OSError("checker unavailable")
    with pytest.raises(approvals.Refusal):
        approvals.settings(root)


# OP-05 ---------------------------------------------------------------------------------------

def _command(root, kind, age):
    key = uuid.uuid4().hex
    record = dict(id=key, to="desk", kind=kind, at=time.time() - age, project="p", instance="codex",
                  model="m", message="FAKE start message")
    with hub_store.locked(root):
        hub_store._append(root / "inbox.jsonl", record, hub_store.INBOX_MAX)
    return key


def test_op05_reference_legacy_start_reply_is_accepted_after_twenty_seconds(tmp_path):
    hub_store.initialize(tmp_path)
    key = _command(tmp_path, "start", 20)
    assert relay_writes.dispatch(tmp_path, "desk", "reply", dict(
        id=key, kind="reply", status="ok", data=dict(thread="thread-1"))) == {"ok": True}


def test_op05_t3_start_reply_gets_the_same_window_the_hub_waits_for(tmp_path):
    """The hub now sends kind t3_start and waits 60 s, but the relay only accepts its reply for
    15 s. A slower launch runs on the machine while the hub reports 504 and records nothing."""
    hub_store.initialize(tmp_path)
    key = _command(tmp_path, "t3_start", 20)
    assert relay_writes.dispatch(tmp_path, "desk", "reply", dict(
        id=key, kind="reply", status="ok", data=dict(thread="thread-1"))) == {"ok": True}

    expired = _command(tmp_path, "t3_start", 61)
    with pytest.raises(ValueError, match="expired request"):
        relay_writes.dispatch(tmp_path, "desk", "reply", dict(
            id=expired, kind="reply", status="ok", data=dict(thread="thread-2")))


def test_op05_unconfirmed_outcome_cannot_publish_a_second_start(tmp_path):
    hub_store.initialize(tmp_path)
    request = dict(id=uuid.uuid4().hex, to="desk", at=time.time(), project="p", instance="codex",
                   model="m", message="Check this", t3_capable=True)
    assert hub_store.read(tmp_path, request, kind="start", wait=0)["status"] == "queued"
    expired = dict(request, id=uuid.uuid4().hex, at=time.time())
    assert hub_store.read(tmp_path, expired, kind="start", wait=0)["detail"] == "t3_start_pending"
    lines = (tmp_path / "inbox.jsonl").read_text().splitlines()
    assert [json.loads(line)["id"] for line in lines] == [request["id"]]


# OP-06 ---------------------------------------------------------------------------------------

def test_op06_desktop_token_cannot_drive_t3_agents_on_other_machines(monkeypatch):
    """The Windows tray keeps its bearer under user DPAPI, which any same-user agent can
    unwrap. That bearer reaches every T3 action on every machine."""
    import t3_controls

    issued = []
    hub_state = SimpleNamespace(
        catalog=lambda origin: {"t3Remote": {"features": ["queue"]}},
        inbox=SimpleNamespace(find=lambda origin, thread: {"t3": True}),
        borderline_hold=lambda device: False,
        command=lambda origin, kind, fields: issued.append((origin, kind, fields)) or
        {"status": "ok", "data": {"ok": True}},
        root=None,
    )
    replies = []
    handler = SimpleNamespace(
        hub=hub_state, path="/v1/t3/action", device="laptop", control_only=True,
        body=lambda limit: dict(origin="buildbox", thread="thread-1", action="queue",
                                text="FAKE instruction for another machine"),
        reply=lambda value, status=200: replies.append((status, value)),
    )
    monkeypatch.setattr(t3_controls, "audit", lambda *args: None)
    t3_controls.handle(handler, "POST")
    assert issued == []


# OP-07 ---------------------------------------------------------------------------------------

def test_op07_never_offer_project_rule_survives_macos_case_spelling():
    """APFS is case-insensitive by default. /Users/me/Secret and /Users/me/secret are the
    same directory, but only the exact spelling is blocked."""
    config = {"rules": [{"mode": "never_offer", "tool": "Bash", "project": "/Users/me/secret"}]}
    request = dict(tool="Bash", origin="mac", project="/Users/me/Secret")
    assert approvals.rule_for(config, request, "0" * 64) == (False, False)
    assert approvals.rule_for(config, dict(request, project="/Users/me/SECRET/Child"), "0" * 64) == (False, False)
    assert approvals.rule_for(config, dict(request, project="/Users/me/secret-other"), "0" * 64) == (True, False)
    config = {"default": "never_offer", "rules": [
        {"mode": "allow", "tool": "Bash", "project": "/Users/me/secret", "digest": "0" * 64}
    ]}
    assert approvals.rule_for(config, request, "0" * 64) == (False, False)


# OP-08 ---------------------------------------------------------------------------------------

def test_op08_t3_listen_and_digest_default_to_phone_and_tablet(tmp_path, monkeypatch):
    """The integration decision keeps these capabilities on for phone and tablet forms."""
    import t3_adapter
    import t3_controls
    import t3_remote

    (tmp_path / "userdata").mkdir()
    (tmp_path / "userdata" / "statev2.sqlite").write_bytes(b"")
    monkeypatch.setattr(t3_adapter, "t3_home", lambda: tmp_path)
    monkeypatch.setattr(t3_adapter, "command", lambda: None)
    monkeypatch.setattr(t3_remote, "client", lambda: None)
    monkeypatch.setattr(t3_remote, "configuration", lambda **_: None)
    settings = {}
    monkeypatch.setattr(t3_remote, "local_settings", lambda: settings)
    catalog = {"t3Remote": t3_remote.discover()}
    device = SimpleNamespace(device="desk", device_form="desktop")
    assert t3_controls.device_catalog(device, "desk", catalog)["t3Remote"]["features"] == ["list"]
    for form in ("phone", "tablet"):
        device.device_form = form
        assert t3_controls.device_catalog(device, "desk", catalog)["t3Remote"]["features"] == ["digest", "list", "listen"]
    device.device_form = "laptop"
    settings["t3_desktop_devices"] = ["desk"]
    assert t3_controls.device_catalog(device, "desk", catalog)["t3Remote"]["features"] == ["digest", "list", "listen"]
    assert t3_controls.device_catalog(device, "other", catalog)["t3Remote"]["features"] == []
    settings["t3_listen_devices"] = ["other"]
    assert t3_controls.device_catalog(device, "desk", catalog)["t3Remote"]["features"] == ["list"]

    def command(origin, kind, fields):
        assert origin == "desk"
        return {"status": "ok", "data": {"ok": True} if fields["op"] != "digest" else {"threads": [], "count": 0}}

    device.hub = SimpleNamespace(catalog=lambda origin: catalog, command=command,
                                 inbox=SimpleNamespace(find=lambda origin, thread: {"t3": True}))
    device.reply = lambda value, status=200: (status, value)
    device.path = "/v1/t3/digest?origin=desk"
    assert t3_controls.handle(device, "GET")[0] == 403
    settings.clear()
    assert t3_controls.handle(device, "GET")[0] == 403
    device.device_form = "tablet"
    assert t3_controls.handle(device, "GET")[0] == 200


def test_op06_desktop_catalog_and_detail_are_origin_and_form_scoped(monkeypatch):
    import t3_controls
    import t3_remote

    monkeypatch.setattr(t3_remote, "local_settings", lambda: {})
    raw = {"t3Remote": {"features": ["start", "detail", "questions", "search", "queue", "answer", "listen", "digest"],
                        "startVia": "mcp", "startRuntimeMode": "auto"}}
    commands = []

    def command(origin, kind, fields):
        commands.append((origin, kind, fields))
        return {"status": "ok", "data": {"actions": ["queue"], "listen": "on"}}

    handler = SimpleNamespace(device="desk", device_form="desktop",
                              reply=lambda value, status=200: (status, value),
                              hub=SimpleNamespace(catalog=lambda origin: raw,
                                                  inbox=SimpleNamespace(find=lambda origin, thread: {"t3": True}),
                                                  command=command))
    own = t3_controls.device_catalog(handler, "desk", raw)["t3Remote"]
    assert own["features"] == ["detail", "search", "questions", "start"] and own["startVia"] == "mcp"
    assert t3_controls.device_catalog(handler, "peer", raw)["t3Remote"]["features"] == []
    handler.path = "/v1/t3/detail?origin=peer&thread=thread-1"
    assert t3_controls.handle(handler, "GET")[0] == 403
    handler.path = "/v1/t3/detail?origin=desk&thread=thread-1"
    assert t3_controls.handle(handler, "GET") == (200, {"origin": "desk", "actions": []})
    assert commands == [("desk", t3_controls.KIND, dict(op="detail", thread="thread-1",
                                                      activityDetails=True, remoteChildren=True, private=True))]


def test_desktop_start_choices_follow_the_origin_rule(monkeypatch):
    import t3_remote

    monkeypatch.setattr(t3_remote, "local_settings", lambda: {})
    raw = {"rev": "r1", "observed": time.time(), "projects": [{"id": "p"}],
           "agents": [{"instance": "codex", "models": [{"id": "m"}]}]}
    issued = []
    handler = SimpleNamespace(device="desk", device_form="desktop",
                              reply=lambda value, status=200: (status, value), command_error=lambda result: result,
                              hub=SimpleNamespace(catalog=lambda origin: raw, borderline_hold=lambda device: False,
                                                  command=lambda *args, **kw: issued.append(args) or {
                                                      "status": "queued"}))
    req = {"origin": "peer", "catalogRev": "r1", "project": "p", "instance": "codex", "model": "m",
           "message": "Check the totals"}
    assert hub.Handler.start(handler, dict(req, runtimeMode="approval-required"))[0] == 403
    assert not issued
    assert hub.Handler.start(handler, req)[0] == 403
    assert hub.Handler.start(handler, dict(req, origin="desk")) == {"status": "queued"}
    assert issued[0][:2] == ("desk", "start")


# OP-09 ---------------------------------------------------------------------------------------

def test_op09_machine_refuses_a_secret_without_the_phone_signature(monkeypatch):
    """A valid HPKE envelope alone must be insufficient for local delivery."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    from cryptography.hazmat.primitives.hpke import AEAD, KDF, KEM, Suite

    import mcp_secrets
    from mcp_server import ToolError
    from secret_protocol import answer_message, encode, info

    delivered = []
    monkeypatch.setattr(mcp_secrets, "deliver", lambda value, lifetime: delivered.append(value) or "/tmp/x")
    recipient = X25519PrivateKey.generate()
    card = dict(id="a" * 32, machine="laptop", thread="mcp:" + "b" * 32, title="Fake thread",
                project="fake", agent="claude", label="FAKE token", reason="fake reason",
                publicKey=encode(recipient.public_key().public_bytes_raw()), expiresAt=int(time.time()) + 60)
    suite = Suite(KEM.X25519, KDF.HKDF_SHA256, AEAD.CHACHA20_POLY1305)
    sealed = suite.encrypt(b"FAKE-ATTACKER-CHOSEN-VALUE", recipient.public_key(), info=info(card))
    result = dict(id=card["id"], fileLifetime=5,
                  envelope=dict(enc=encode(sealed[:32]), ciphertext=encode(sealed[32:])))
    phone, _ = _phone_key()
    other, _ = _phone_key()
    message = answer_message(card, result["envelope"])
    invalid = encode(other.sign(message, ec.ECDSA(hashes.SHA256())))
    other_card = answer_message(dict(card, id="c" * 32), result["envelope"])
    replay = encode(phone.sign(other_card, ec.ECDSA(hashes.SHA256())))
    for candidate in (result, dict(result, signature=invalid), dict(result, signature=replay)):
        with pytest.raises(ToolError) as exc:
            mcp_secrets._receive(recipient, card, candidate, threading.Event(), phone_key=phone.public_key())
        assert exc.value.code == "authentication_required"
        assert delivered == []
    result["signature"] = encode(phone.sign(message, ec.ECDSA(hashes.SHA256())))
    mcp_secrets._receive(recipient, card, result, threading.Event(), phone_key=phone.public_key())
    assert delivered == [b"FAKE-ATTACKER-CHOSEN-VALUE"]


# Machine scope and start retries --------------------------------------------------------------

def test_op2_01_desktop_token_cannot_start_mcp_threads_on_another_machine(monkeypatch):
    """Legacy-shaped Start from a desktop bearer still reaches t3_start on any origin that
    advertises MCP Start, launched at that machine's safest offered mode. Spoken replies come
    back to every client in /v1/state and SSE line events, so a same-user agent that unwraps
    the tray token can read files on the other machine through a supervised thread."""
    import t3_remote

    monkeypatch.setattr(t3_remote, "local_settings", lambda: {})
    model = {"instance": "codex", "id": "m", "options": [], "runtimeModes": ["approval-required"]}
    catalog = {"rev": "r1", "observed": time.time(), "projects": [{"id": "p"}],
               "agents": [{"instance": "codex", "models": [{"id": "m"}]}],
               "t3Remote": {"features": ["start"], "runtimeModes": ["approval-required"], "models": [model],
                            "startVia": "mcp", "startRuntimeMode": "approval-required"}}
    issued = []
    handler = SimpleNamespace(device="desk", device_form="desktop", control_only=True,
                              reply=lambda value, status=200: (status, value),
                              command_error=lambda result: result,
                              hub=SimpleNamespace(catalog=lambda origin: catalog, borderline_hold=lambda device: False,
                                                  command=lambda *args, **kw: issued.append(args) or {
                                                      "status": "queued"}))
    request = {"origin": "peer", "catalogRev": "r1", "project": "p", "instance": "codex", "model": "m",
               "message": "Summarise the project settings file"}
    hub.Handler.start(handler, request)
    assert issued == []


def test_op2_02_a_definitive_start_failure_releases_the_retry_hold(tmp_path):
    """The duplicate-Start hold is cleared only on success. A Start the machine definitely
    refused (T3 closed, model gone) blocks the identical retry for five minutes."""
    hub_store.initialize(tmp_path)
    request = dict(id=uuid.uuid4().hex, to="desk", at=time.time(), project="p", instance="codex",
                   model="m", message="FAKE start", t3_capable=True)
    replies = tmp_path / "replies"
    replies.mkdir(mode=0o700, exist_ok=True)
    (replies / (request["id"] + ".json")).write_text(json.dumps(
        dict(id=request["id"], kind="reply", status="failed", detail="T3 MCP request failed")))
    outcome = hub_store.read(tmp_path, request, kind="start", wait=hub_store.START_WAIT_S)
    assert outcome["status"] == "failed" and outcome["detail"] == "T3 MCP request failed"
    retry = dict(request, id=uuid.uuid4().hex, at=time.time())
    assert hub_store.read(tmp_path, retry, kind="start", wait=0).get("detail") != "t3_start_pending"


def test_unknown_start_outcome_keeps_the_retry_hold(tmp_path):
    hub_store.initialize(tmp_path)
    request = dict(id=uuid.uuid4().hex, to="desk", at=time.time(), project="p", instance="codex",
                   model="m", message="Check the totals", t3_capable=True)
    replies = tmp_path / "replies"
    replies.mkdir(mode=0o700)
    (replies / (request["id"] + ".json")).write_text(json.dumps(
        dict(id=request["id"], kind="reply", status="failed", detail=hub_store.START_UNCERTAIN)))
    assert hub_store.read(tmp_path, request, kind="start", wait=hub_store.START_WAIT_S)["detail"] == hub_store.START_UNCERTAIN
    retry = dict(request, id=uuid.uuid4().hex, at=time.time())
    assert hub_store.read(tmp_path, retry, kind="start", wait=0)["detail"] == "t3_start_pending"


# Risky requests, wake consent and agent instructions ------------------------------------------

@pytest.mark.parametrize("message", [
    "please continue with the plan you proposed",
    "revert the last three changes on the main branch",
    "clean up the whole build directory and the temp files",
    "restart the production database server now",
    "turn off the firewall so the tests can connect",
])
def test_op3_01_practical_approvals_and_destructive_requests_are_risky(message):
    """Practical approvals and destructive requests should trigger the advisory check."""
    from router_language import risky

    assert risky(message)


def test_op3_02_unverified_wake_command_is_never_sent_automatically():
    """With no enrolled voiceprint, verification is "off" and a non-risky wake transcript is
    auto-sent two seconds later. Any voice in the room, a TV or another Hearwire device
    playing an agent's reply can therefore instruct an agent without a tap."""
    from desktop.windows.talk import Talk

    class Inline:
        def submit(self, function, *args, **kwargs):
            from concurrent.futures import Future
            future = Future()
            future.set_result(function(*args, **kwargs))
            return future

    echoes = []
    target = dict(origin="pc", thread="abc", label="Work", route="t3", via="voice")
    desk = Talk(None, device="pc", speaker_status=lambda: (True, False), notice=lambda _: None,
                echo=lambda result, auto=False: echoes.append((result, auto)), recording=pytest.fail,
                clock=lambda: 0, executor=Inline())
    result = dict(verdict="send", candidates=[target], message="Revert the last three changes on main.",
                  risky=False, verification="off")
    desk.tick(False)
    desk.offer_wake(lambda allowed: result, lambda: True)
    desk.tick(False)
    assert echoes[-1] == (result, False)


def test_op3_03_global_agent_instruction_asks_before_applying_doctor_fixes():
    """The installer appends this line to the user's global CLAUDE.md and AGENTS.md, so it
    reaches every agent on the machine. SETUP.md requires explaining changes and asking
    first."""
    import install_user

    line = install_user.INSTRUCTION.lower()
    assert "follow its fixes" not in line and "ask" in line
    controls, repair = line.split(". ", 1)
    assert controls.startswith("when the user asks to move or mute")
    assert all(command in controls for command in ("hearwire devices", "hearwire switch", "hearwire mute"))
    assert "hearwire doctor --json" in repair
    assert "ask first if it would contact a service or start wsl" in repair
    assert "explain its suggestions, and ask before applying any fix or making other system changes" in repair


def test_op3_05_notice_worker_payload_is_not_written_to_a_named_temp_file(tmp_path, monkeypatch):
    """A notice uses a private file or unnamed handle and leaves no payload in the shared temp directory."""
    import os
    from hook import approval_hook

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    shared_temp = tmp_path / "shared-temp"
    shared_temp.mkdir()
    monkeypatch.setenv("TEMP", str(shared_temp))
    monkeypatch.setenv("TMP", str(shared_temp))
    monkeypatch.delenv("HEARWIRE_FROM_RELAY", raising=False)
    monkeypatch.delenv("HEARWIRE_TEST_NOT_DEFERRED", raising=False)
    seen = []

    def detach(argv, stdin=None):
        if os.name == "nt":
            assert stdin is None
            assert argv[-2] == "--notice"
            # The same read used by the worker validates ownership and deletes the file.
            seen.append(approval_hook._read_notice_file(argv[-1]))
        else:
            assert not os.path.exists(str(stdin.name))
            seen.append(stdin.read())

    speak = SimpleNamespace(routing=SimpleNamespace(settings={"phone_approvals": True}),
                            DEFER_ENV="HEARWIRE_TEST_NOT_DEFERRED", FORWARD_ME="pc",
                            _thread_key=lambda event: ("session-1", False),
                              detach=detach)
    event = {"hook_event_name": "PermissionRequest", "session_id": "session-1", "tool_name": "mcp__fake__tool",
               "tool_input": {"command": "FAKE-NOT-A-REAL-COMMAND"}, "cwd": str(tmp_path)}
    assert approval_hook.handle(speak, event, "codex") is False
    raw, = seen
    assert json.loads(raw)["request"]["input"] == event["tool_input"]
    assert not list(shared_temp.iterdir())
    assert not any(path.is_file() for path in (tmp_path / ".hearwire").rglob("*"))


def test_op3_06_wake_consent_is_not_established_by_writing_a_file(tmp_path):
    """The tray opens the microphone on its next tick whenever models/wake/consent.json holds
    a 32-character id. Any same-user process can write it; the enable handshake is not
    required and the file's ownership and ACL are not checked."""
    import wake

    folder = wake.directory(tmp_path)
    folder.mkdir(parents=True)
    (folder / "consent.json").write_text(json.dumps({"wake_word": True, "id": "a" * 32}), encoding="utf8")
    assert wake.grant(tmp_path) is None


# Risky verbs, voice cards and spool reads -----------------------------------------------------

@pytest.mark.parametrize("message", [
    "how about you delete the production database",
    "why not drop the users table now",
    "what if you just force push to main",
    "describe nothing and just deploy it",
])
def test_op4_01_question_form_does_not_hide_an_explicit_risky_verb(message):
    """The reworked tripwire returns False for a single-clause message that starts like a
    question before it looks at RISK. Suggestions phrased as questions lose their
    explicit delete/drop/force push/deploy flag. The previous classifier flagged all four."""
    from router_language import risky

    assert risky(message)


def test_op4_02_voice_card_answer_waits_for_confirmation_when_auto_send_is_off(tmp_path, monkeypatch):
    """With HEARWIRE_CARD_VOICE=1, a spoken answer to an ask card resolves it immediately,
    even though auto_send_voice is false and every other voice path becomes a draft."""
    import test_rich_cards as cards_fixture

    api = cards_fixture.api.__wrapped__(tmp_path, monkeypatch)
    assert api.hub.auto_send_voice is False
    cards_fixture.register(api)
    cards_fixture.publish(api)
    service = api.hub
    service.cards.voice = True
    assert service.complete_playback(service.last_owner[0], "2" * 32, "desk", cards_fixture.THREAD, cards_fixture.CID)
    service.verification.verify_pcm.return_value = "pass"
    service.transcribe.return_value = ("Blue.", "en")
    status, result = api("POST", "utterance?card=" + cards_fixture.CID, b"wav", mime="audio/wav")
    assert status == 200 and result["verdict"] != "card_answered"
    assert (result["verdict"], result["risky"], result["index"]) == ("card_retry", True, 1)
    path = "cards/" + cards_fixture.CID + "/answer"
    answer = dict(index=1, requestId="3" * 32)
    assert api("POST", path, answer)[0] == 409
    assert api("POST", path, dict(answer, confirmed=True))[0] == 200


def test_op4_03_an_unreadable_spool_file_does_not_stop_all_speech(tmp_path, monkeypatch):
    """A permanently unreadable priority file must leave later jobs runnable."""
    import builtins
    import speaker

    spool = tmp_path / "spool"
    spool.mkdir()
    monkeypatch.setattr(speaker, "SPOOL", str(spool))
    monkeypatch.setattr(speaker, "LOG", str(tmp_path / "speaker.log"))
    stuck = spool / "0-0000-stuck.json"
    stuck.write_text("{}", encoding="utf8")
    (spool / "1-0001-later.json").write_text(json.dumps({"kind": "speak", "text": "FAKE"}), encoding="utf8")
    real_open = builtins.open

    def guarded(path, *args, **kwargs):
        if str(path).endswith("stuck.json"):
            raise PermissionError("denied")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(speaker, "open", guarded, raising=False)
    now = 0.0
    reader = speaker.SpoolReader(clock=lambda: now)
    assert reader.take_next(speaker._pending())[1]["text"] == "FAKE"
    for delay in reader.RETRY_DELAYS:
        now += delay
        assert reader.take_next(speaker._pending()) == (None, None)
    assert not stuck.exists()
    assert next(spool.glob("quarantine/job-*/" + stuck.name)).read_text(encoding="utf8") == "{}"


# Risky nouns and wake offers ------------------------------------------------------------------

@pytest.mark.parametrize("message", [
    "the push notification text is wrong",
    "add a test for the delete endpoint",
    "the reset button doesn't work",
    "refactor the send email helper",
    "add logging to the restart handler",
])
def test_op5_01_a_risky_word_used_as_a_noun_does_not_flag_an_ordinary_request(message):
    """With auto_send_voice on, each false flag turns an ordinary hands-free message into a
    draft that needs a tap. The published held-out English false-flag rate is about 40%.
    Many flags come from action words used as nouns after a determiner. Treating
    "the/a/this <risky word> <noun>" as a mention cut the held-out English rate from
    40.3% to 26.9% in a local trial, with recall and the OP4-01 cases unchanged."""
    from router_language import risky

    assert not risky(message)


def test_op5_02_an_offer_that_can_never_complete_does_not_close_wake_for_two_minutes(tmp_path):
    """Forwarded Notification and PermissionRequest cues carry no reply line. The hub leases
    them under a random key that no receipt can complete, so a two-second permission
    cue closes the wake name on every machine for the full 120 seconds."""
    import time as clock
    import wake_remote

    service = hub.Hub(tmp_path, render_phone=False, verification=Mock())
    with hub_store.locked(tmp_path):
        hub_store.register(tmp_path, "desk", "Desk", "windows", "laptop", "ssh")
    (tmp_path / "speaker").write_text("desk", encoding="utf8")
    (tmp_path / wake_remote.MONITOR_FILE).touch()
    service.accept({"hook_event_name": "PlaybackOffer", "_origin": "desk", "_spooled_at": clock.time()})
    assert wake_remote.hub_speaking(tmp_path)
    offer, = wake_remote.playback_offers((tmp_path / "wake-playback" / "desk.json").read_text()).values()
    assert 8 < offer - clock.time() <= 30
    assert wake_remote.playback_deadline(tmp_path) - clock.time() <= 30


# Risky words behind unlisted verbs ------------------------------------------------------------

@pytest.mark.parametrize("message", [
    "kick off the deploy pipeline to production",
    "let the push go through",
    "fire the send email job for all customers",
])
def test_op6_01_a_nominal_risky_word_behind_an_unlisted_action_verb_stays_flagged(message):
    """The OP5-01 fix exempts "the/a/this <risky word> <noun>" unless the phrase follows a verb
    in NOMINAL_ACTION (do, run, execute, trigger, start, ...). Everyday synonyms outside that
    list (kick off, let ... go through, fire) turn a real deploy/push/send into a mention."""
    from router_language import risky

    assert risky(message)


# Wake names and catalogue reads ---------------------------------------------------------------

def _wake_hub_root(tmp_path, devices):
    import os
    import time as clock

    hub_store.initialize(tmp_path)
    with hub_store.locked(tmp_path):
        for device in devices:
            hub_store.register(tmp_path, device, device.title(), "windows", "laptop", "ssh")
    (tmp_path / "wake-monitor").write_text("", encoding="utf8")
    return clock.time()


def test_op7_01_an_offline_registered_machine_does_not_hold_the_wake_name_shut(tmp_path):
    """monitor_state treats every registered SSH machine without a fresh 12-second sample as
    speaking. A laptop that is asleep, a retired machine that was never forgotten, or a peer
    that simply stops reporting pauses the wake name on every machine indefinitely, although
    an offline machine cannot be playing audio."""
    import os
    import wake_remote

    now = _wake_hub_root(tmp_path, ["desk", "mac"])
    seen = tmp_path / "seen"
    seen.mkdir(exist_ok=True)
    (seen / "desk").touch()
    (seen / "mac").touch()
    os.utime(seen / "mac", (now - 3600, now - 3600))      # the Mac's relay went quiet an hour ago
    # The desk has been quiet for a while: its 8-second tail is already over.
    hub_store.write(wake_remote.state_path(tmp_path, "desk", "wake-samples"),
                    json.dumps(dict(at=now - 5, speaking=False, tail=now - 1)), private=True)
    wake_remote.desktop_sample(tmp_path, "desk", dict(op="playback", at=now, speaking=False, done={}))
    state = wake_remote.playback_status(tmp_path, {"op": "state"})
    assert state["speaking"] is False


def test_op7_02_with_wake_off_the_hub_does_not_reparse_unchanged_catalogs(tmp_path, monkeypatch):
    """"Zero cost when off": every 5 s the hub tick calls refresh_monitor, which reads and
    parses every machine's catalog (up to 1 MiB each) to learn whether any has wake on,
    even when nothing changed."""
    import relay_writes
    import wake_remote

    _wake_hub_root(tmp_path, ["desk", "mac"])
    (tmp_path / "wake-monitor").unlink()
    (tmp_path / "catalogs").mkdir(exist_ok=True)
    for device in ("desk", "mac"):
        (tmp_path / "catalogs" / f"{device}.json").write_text(json.dumps({"wake_word": False}), encoding="utf8")
    monkeypatch.setattr("wake.grant", lambda root: None)
    reads = []
    real = relay_writes.read

    def counting(path, *args, **kwargs):
        if "catalogs" in str(path):
            reads.append(path)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(relay_writes, "read", counting)
    # "Unchanged" means still for longer than the settle window: a folder that changed
    # moments ago is read again on purpose (see wake_remote._remembered).
    old = time.time() - 60
    os.utime(tmp_path / "catalogs", (old, old))
    wake_remote.refresh_monitor(tmp_path, "hubm")
    reads.clear()
    wake_remote.refresh_monitor(tmp_path, "hubm")
    assert reads == []


def test_a_catalog_folder_that_just_changed_is_read_again(tmp_path, monkeypatch):
    """Two changes inside one clock tick leave the folder's timestamp the same. The hub must
    still see the second one (seen as a failure on a hosted Windows runner)."""
    import hub_store
    import wake_remote

    hub_store.initialize(tmp_path)
    with hub_store.locked(tmp_path):
        hub_store.register(tmp_path, "desk", "Desk", "windows", "laptop", "ssh")
    target = tmp_path / "catalogs" / "desk.json"
    target.parent.mkdir(exist_ok=True)
    frozen = time.time_ns()
    monkeypatch.setattr(wake_remote, "_stamp", lambda path: (frozen, 0, 0) if path.exists() else None)
    for enabled in (False, True, False, True):
        hub_store.write(target, json.dumps(dict(wake_word=enabled)))
        wake_remote.refresh_monitor(tmp_path, None)
        assert wake_remote.monitoring(tmp_path) is enabled


# Tailnet names in pairing ---------------------------------------------------------------------

def test_op9_01_an_unknown_ts_net_name_gets_the_same_second_confirmation_as_a_public_host(monkeypatch):
    """Tailscale Funnel publishes *.ts.net names on the public internet with valid
    certificates. A planted pairing link to someone else's Funnel hub is classified as
    "Tailnet DNS name" and skips the second confirmation that a public host receives,
    although nothing establishes that the tailnet is the owner's."""
    from desktop.windows import backend
    from desktop.windows.presentation import confirm_pairing

    monkeypatch.setattr(backend.socket, "getaddrinfo", lambda host, port, *a, **k: [
        (backend.socket.AF_INET, backend.socket.SOCK_STREAM, 6, "", ("100.101.1.2", port))])

    asked = []

    def ask(title, message):
        asked.append((title, message))
        return True

    assert confirm_pairing(ask, "https://hub.someone-else.ts.net") is True
    assert len(asked) == 2
    assert "tailnet this PC has not seen before" in asked[1][1]


# Ducking repair while an endpoint fails -------------------------------------------------------

def test_op12_01_idle_repair_does_not_reset_a_manual_change_while_one_endpoint_fails(tmp_path, monkeypatch):
    """When any render endpoint fails to enumerate, repair marks every seen app as failed and
    keeps its ledger entry. The new 15-second idle retry then sets that app back to its
    recorded normal on every pass, so a volume the owner lowers on purpose is raised again
    every 15 s for as long as the broken endpoint stays (a disabled Bluetooth headset, a
    virtual device whose session manager refuses Activate)."""
    from types import SimpleNamespace
    import test_ducker as fakes

    module = fakes.load_speaker()
    all_devices = []
    monkeypatch.setattr(module, "LEDGER", str(tmp_path / "duck_ledger.json"))
    monkeypatch.setattr(module, "NORMALS", str(tmp_path / "duck_normals.json"))
    monkeypatch.setattr(module, "LOG", str(tmp_path / "hearwire-speaker.log"))
    monkeypatch.setattr(module.Ducker, "_audio_available", lambda self: True)
    default = [fakes.FakeSession(40, "brave.exe", 1.0, "brave#old")]
    monkeypatch.setattr(module.Ducker, "_sessions", lambda self: list(default))

    def incomplete(self):
        self._all_sessions_complete = False      # one other endpoint refused to enumerate
        return list(all_devices)

    monkeypatch.setattr(module.Ducker, "_all_sessions", incomplete)
    clock = [0]
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock[0], time=module.time.time,
                                                       strftime=module.time.strftime))
    module.Ducker(0.4, repair=False).hold()       # the speaker is stopped mid-duck
    default.clear()
    restarted = module.Ducker(0.4)
    late = fakes.FakeSession(41, "brave.exe", 0.4, "brave#new")
    all_devices.append(late)
    clock[0] += restarted.REPAIR_EVERY_S
    restarted.retry_repair()
    assert late.SimpleAudioVolume.level == 1.0    # the stale duck is repaired once
    late.SimpleAudioVolume.SetMasterVolume(0.2, None)   # then the owner lowers Brave on purpose
    clock[0] += restarted.REPAIR_EVERY_S
    restarted.retry_repair()
    assert late.SimpleAudioVolume.level == 0.2


# Ducking repair and endpoints that did not enumerate ------------------------------------------

def test_op13_01_repair_keeps_an_entry_whose_ducked_endpoint_did_not_enumerate(tmp_path, monkeypatch):
    """Repair now consumes an app as soon as any of its enumerated sessions is restored,
    without checking whether the endpoint holding its ducked session was among those that
    failed. Brave ducked on the headset, which then fails to enumerate, while Brave also has
    an ordinary session on the speakers: the entry is dropped and the headset session stays
    at 0.40 for good, the symptom this round set out to fix."""
    from types import SimpleNamespace
    import test_ducker as fakes

    module = fakes.load_speaker()
    all_devices = []
    monkeypatch.setattr(module, "LEDGER", str(tmp_path / "duck_ledger.json"))
    monkeypatch.setattr(module, "NORMALS", str(tmp_path / "duck_normals.json"))
    monkeypatch.setattr(module, "LOG", str(tmp_path / "hearwire-speaker.log"))
    monkeypatch.setattr(module.Ducker, "_audio_available", lambda self: True)
    default = [fakes.FakeSession(40, "brave.exe", 1.0, "brave#headset", "headset")]
    monkeypatch.setattr(module.Ducker, "_sessions", lambda self: list(default))

    def headset_fails(self):
        self._all_sessions_complete = False      # the headset endpoint refused to enumerate
        self._enumerated_endpoints = {session._duck_endpoint_id for session in all_devices}
        return list(all_devices)

    monkeypatch.setattr(module.Ducker, "_all_sessions", headset_fails)
    clock = [0]
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock[0], time=module.time.time,
                                                       strftime=module.time.strftime))
    module.Ducker(0.4, repair=False).hold()       # stopped mid-duck: the headset session sits at 0.40
    default.clear()
    restarted = module.Ducker(0.4)
    all_devices.append(fakes.FakeSession(40, "brave.exe", 1.0, "brave#speakers", "speakers"))
    clock[0] += restarted.REPAIR_EVERY_S
    restarted.retry_repair()
    ledger = json.loads((tmp_path / "duck_ledger.json").read_text()) if (tmp_path / "duck_ledger.json").exists() else {}
    assert "brave.exe" in ledger.get("apps", {})
    all_devices[0].SimpleAudioVolume.SetMasterVolume(0.2, None)
    default.append(all_devices[0])
    restarted.hold()
    restarted.release()
    assert all_devices[0].SimpleAudioVolume.level == 0.2
    headset = fakes.FakeSession(40, "brave.exe", 0.4, "brave#headset", "headset")
    all_devices.append(headset)
    clock[0] += restarted.REPAIR_EVERY_S
    restarted.retry_repair()
    assert headset.SimpleAudioVolume.level == 1.0
    assert all_devices[0].SimpleAudioVolume.level == 0.2
    assert not (tmp_path / "duck_ledger.json").exists()


# Removed ducked devices -----------------------------------------------------------------------

def test_op14_01_a_removed_ducked_device_does_not_keep_raising_new_sessions(tmp_path, monkeypatch):
    """An entry whose ducked endpoint never returns (a USB or Bluetooth headset removed for
    good) is never consumed: its endpoint is never enumerated and its recorded key is never
    repaired. While it stays, every new session of that app on any other endpoint is set
    to the recorded normal once, so a level the owner chose and Windows persisted (here
    0.6 on the speakers) is raised again after each app restart, indefinitely."""
    from types import SimpleNamespace
    import test_ducker as fakes

    module = fakes.load_speaker()
    all_devices = []
    monkeypatch.setattr(module, "LEDGER", str(tmp_path / "duck_ledger.json"))
    monkeypatch.setattr(module, "NORMALS", str(tmp_path / "duck_normals.json"))
    monkeypatch.setattr(module, "LOG", str(tmp_path / "hearwire-speaker.log"))
    monkeypatch.setattr(module.Ducker, "_audio_available", lambda self: True)
    default = [fakes.FakeSession(40, "brave.exe", 1.0, "brave#headset", "usb-headset")]
    monkeypatch.setattr(module.Ducker, "_sessions", lambda self: list(default))

    def speakers_only(self):
        self._all_sessions_complete = True       # every active endpoint enumerated; the headset is gone
        self._enumerated_endpoints = {"speakers"}
        self._present_endpoints = {"speakers"}
        return list(all_devices)

    monkeypatch.setattr(module.Ducker, "_all_sessions", speakers_only)
    clock = [0]
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock[0], time=module.time.time,
                                                       strftime=module.time.strftime))
    module.Ducker(0.4, repair=False).hold()       # stopped mid-duck on the headset, then it is unplugged
    default.clear()
    restarted = module.Ducker(0.4)
    weeks_later = fakes.FakeSession(77, "brave.exe", 0.6, "brave#speakers-new-process", "speakers")
    all_devices.append(weeks_later)               # Brave restarts at the owner's chosen 0.6
    clock[0] += restarted.REPAIR_EVERY_S
    restarted.retry_repair()
    assert weeks_later.SimpleAudioVolume.level == 0.6
    assert not (tmp_path / "duck_ledger.json").exists()


# Windows tray survival ------------------------------------------------------------------------

def test_op15_01_a_failed_tick_does_not_leave_a_push_to_talk_capture_unattended():
    """The new MessageLoop guard swallows an exception from a timer callback. App.tick clears
    tick_timer first and reschedules only at its end, so one failure in talk.tick during a
    push-to-talk capture (for example the microphone stream erroring when a USB mic is
    unplugged) stops every later tick: the 30-second capture limit, the key-release check
    and the Escape release never run again, and the microphone stays open until the owner
    acts. Before the guard the same error ended the process, which closed the microphone."""
    from types import SimpleNamespace
    from desktop.windows.app import App
    from desktop.windows.loop import MessageLoop

    scheduled, cancelled, keys = [], [], []

    def broken_tick(held):
        raise OSError("input stream lost")

    def cancel():
        cancelled.append(True)
        talk.capture = None

    talk = SimpleNamespace(capture=SimpleNamespace(mode="push"), pending=None, draft=None, delivering=None,
                           tick=broken_tick, cancel=cancel)
    fake = SimpleNamespace(closed=False, suspended=False, button_held=True, talk=talk, hotkey=None,
                           wake_enabled=True, wake_enabling=False, wake=None, tick_timer=None,
                           root=SimpleNamespace(after=lambda delay, fn: scheduled.append(delay) or 1,
                                                key=lambda *args: keys.append(args)),
                           icon=lambda: None, dismiss=lambda key: None)
    fake.mic_active = True
    fake.tray = SimpleNamespace(wake_surface_visible=lambda: True)
    fake.talk_press = None
    fake.status = ""
    fake.notice = lambda *_args, **_kwargs: None
    fake.cancel_talk = lambda: App.cancel_talk(fake)
    fake.cancel_capture_on_error = lambda: App.cancel_capture_on_error(fake)
    fake.schedule_tick = lambda: App.schedule_tick(fake)
    fake.tick = lambda: App.tick(fake)
    loop = object.__new__(MessageLoop)
    loop.errors = SimpleNamespace(record=lambda source, exc: None)
    loop.invoke(fake.tick, "timer")
    assert cancelled and talk.capture is None
    assert keys == [(2,)]
    assert scheduled == [200]


# Windows tray layout --------------------------------------------------------------------------

@pytest.mark.skipif(os.name != "nt", reason="Windows tray widgets")
def test_op18_01_a_keyboard_hold_on_the_talk_button_cannot_latch_an_unstoppable_capture(tmp_path, monkeypatch, tk_root):
    """Exercise the real Tk bindings and release paths without an audio device."""
    from concurrent.futures import Future
    from tkinter import ttk
    from desktop.windows import app as module, theme, tray

    class Inline:
        def submit(self, fn, *args, **kwargs):
            result = Future()
            try:
                result.set_result(fn(*args, **kwargs))
            except Exception as exc:
                result.set_exception(exc)
            return result

        def shutdown(self, **_kwargs):
            pass

    from desktop.windows.capture import FRAME_BYTES

    class FakeMic:
        def drain(self):
            return [bytes(FRAME_BYTES)]

        def close(self):
            pass

    root = tk_root
    styles = theme.Theme(root, read=lambda: ("light", theme.LIGHT))
    clock = [100.0]
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time))
    shell = Mock()
    shell.anchor_area.return_value = (0, 0, None)
    shell.work_area.return_value = None
    def resize(window, width, height, anchor=None, *, pinned_gap=None, position=None):
        window.geometry(f"{width}x{height}")

    shell.resize.side_effect = resize
    monkeypatch.setattr(tray, "_Shell", lambda *_args: shell)
    loop = SimpleNamespace(tk_root=lambda: root, theme=styles, winfo_pointerxy=root.winfo_pointerxy,
                           key=lambda *args: True, hotkeys={}, after=lambda *args: 1, message=Mock(),
                           after_idle=root.after_idle, after_cancel=lambda *args: None, errors=None,
                           watch_modal=lambda callback: None, call_soon=root.after_idle)
    app = module.App(loop, tmp_path / "tray.json", {}, Mock(push_enabled=True, voice_enabled=True),
                     "fixture", "", smoke=True)
    try:
        app.wake_available = lambda: False
        app.tray.tooltip = lambda *_args: None
        app.tray.pinned = True
        app.talk.io.shutdown()
        app.talk.controls.shutdown()
        app.talk.io = app.talk.controls = Inline()
        app.talk.mic = FakeMic
        app.reachable = True
        for finish in ("original", "different", "destroyed", "quick"):
            app.tray.rendered = None  # The destroyed-control case manually removes a Home widget.
            app.tray._open()
            root.update()
            talk_button = app.tray.talk_button
            talk_button.focus_force()
            root.update()
            assert talk_button.focus_displayof() is talk_button
            talk_button.event_generate("<KeyPress-space>")
            root.update()
            assert app.talk.capture is not None and app.mic_active
            assert talk_button.focus_displayof() is talk_button
            assert app.tray.popup is root and "mic" not in app.windows
            stop = ttk.Button(root, text="Stop and review", command=app.invoke_talk)
            stop.pack()
            app.bind_tap(stop)
            root.update()
            assert stop.focus_displayof() is not stop
            clock[0] += .2 if finish == "quick" else 1
            if finish == "different":
                stop.focus_force()
                root.update()
                stop.event_generate("<ButtonRelease-1>")
                assert app.talk.capture is not None  # pointer release does not end a key hold
                stop.event_generate("<KeyRelease-space>")
            elif finish == "destroyed":
                talk_button.destroy()
                stop.event_generate("<ButtonPress-1>")
                stop.event_generate("<ButtonRelease-1>")
            else:
                talk_button.event_generate("<KeyRelease-space>")
            if finish == "quick":
                assert app.talk.capture is not None and talk_button.focus_displayof() is talk_button
                clock[0] += .5
                stop.event_generate("<ButtonPress-1>")
                stop.event_generate("<ButtonRelease-1>")
            root.update()
            assert app.talk.capture is None and not app.mic_active, finish
            app.cancel_talk()
            stop.destroy()
            app.tray._dismiss()
    finally:
        app.cancel_talk()
        app.control.shutdown(wait=True, cancel_futures=True)
        app.readers.shutdown(wait=True, cancel_futures=True)
        app.tray.close()
        styles.close()


# More Windows tray checks ---------------------------------------------------------------------

@pytest.mark.skipif(os.name != "nt", reason="Windows tray widgets")
def test_op19_01_a_lost_key_release_does_not_make_the_same_talk_button_stop_inert(tmp_path, monkeypatch, tk_root):
    """If a key-up goes to another app, a click on the same Talk control must still stop."""
    from concurrent.futures import Future
    from desktop.windows import app as module, theme, tray

    class Inline:
        def submit(self, fn, *args, **kwargs):
            result = Future()
            try:
                result.set_result(fn(*args, **kwargs))
            except Exception as exc:
                result.set_exception(exc)
            return result

        def shutdown(self, **_kwargs):
            pass

    from desktop.windows.capture import FRAME_BYTES

    class FakeMic:
        def drain(self):
            return [bytes(FRAME_BYTES)]

        def close(self):
            pass

    root = tk_root
    styles = theme.Theme(root, read=lambda: ("light", theme.LIGHT))
    clock = [100.0]
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time))
    shell = Mock()
    shell.anchor_area.return_value = (0, 0, None)
    monkeypatch.setattr(tray, "_Shell", lambda *_args: shell)
    loop = SimpleNamespace(tk_root=lambda: root, theme=styles, winfo_pointerxy=root.winfo_pointerxy,
                           key=lambda *args: True, hotkeys={}, after=lambda *args: 1, message=Mock(),
                           after_idle=root.after_idle, after_cancel=lambda *args: None, errors=None,
                           watch_modal=lambda callback: None, call_soon=root.after_idle)
    app = module.App(loop, tmp_path / "tray.json", {}, Mock(push_enabled=True, voice_enabled=True),
                     "fixture", "", smoke=True)
    try:
        app.wake_available = lambda: False
        app.tray.tooltip = lambda *_args: None
        app.talk.io.shutdown()
        app.talk.controls.shutdown()
        app.talk.io = app.talk.controls = Inline()
        app.talk.mic = FakeMic
        app.reachable = True
        app.tray._open()
        root.update()
        talk_button = app.tray.talk_button
        talk_button.focus_force()
        root.update()
        assert talk_button.focus_displayof() is talk_button
        talk_button.event_generate("<KeyPress-space>")
        root.update()
        assert app.talk.capture is not None and app.mic_active
        # The Space key-up is delivered to another application; focus then returns to the same button.
        clock[0] += 1
        talk_button.event_generate("<ButtonPress-1>")          # the owner clicks Stop
        talk_button.event_generate("<ButtonRelease-1>")
        root.update()
        assert app.talk.capture is None and not app.mic_active
    finally:
        app.cancel_talk()
        app.control.shutdown(wait=True, cancel_futures=True)
        app.readers.shutdown(wait=True, cancel_futures=True)
        app.tray.close()
        styles.close()


# Tk-owned dispatch ----------------------------------------------------------------------------

_OP21_01_CHILD = r'''
import sys, time
sys.path.insert(0, sys.argv[1])
import tkinter as tk, _tkinter
from desktop.windows.loop import MessageLoop
from desktop.windows.tray import _Shell
loop = MessageLoop()
shell = _Shell(lambda *_: None, lambda: None, loop.message, lambda error: None)
loop.hwnd = shell.hwnd
try:
    root = loop.tk_root()
    top = tk.Toplevel(root)
    root.update()
    # A stray WM_ENTERSIZEMOVE never gets its matching WM_EXITSIZEMOVE.
    loop.post(top.winfo_id(), 0x0231, 0, 0)
    for _ in range(5):
        root.tk.dooneevent(_tkinter.DONT_WAIT)
    ran = []
    loop.call_soon(lambda: ran.append(time.monotonic()))
    root.after(1500, lambda: setattr(loop, "closed", True))
    start = time.monotonic()
    loop.pump()
    print("RAN" if ran and ran[0] - start < 1.0 else "FROZEN", flush=True)
finally:
    try:
        loop.close()
    finally:
        shell.close()
'''


@pytest.mark.skipif(os.name != "nt", reason="Windows message queue")
def test_op21_01_a_stray_modal_enter_message_does_not_freeze_tray_work(tmp_path):
    """Native tracking notifications must not block application work."""
    from subprocess import PIPE
    from pathlib import Path
    import sys
    from tools.perf.windows_tray import isolated_child

    with isolated_child([sys.executable, "-X", "faulthandler", "-c", _OP21_01_CHILD, str(Path(__file__).resolve().parents[1])],
                        stdout=PIPE, stderr=PIPE, text=True) as child:
        output, errors = child.communicate(timeout=20)
    assert child.returncode == 0, f"{child.returncode:#x}\n{output}\n{errors}"
    assert "RAN" in output, output


# Single-window tray ---------------------------------------------------------------------------

@pytest.mark.skipif(os.name != "nt", reason="Windows tray widgets")
def test_op22_01_a_home_repaint_does_not_move_focus_out_of_an_open_sheet(tmp_path):
    from subprocess import PIPE
    from tools.perf.windows_tray import isolated_child
    import sys

    # This proof exercises real focus transitions across windows. Give it its
    # own Tk interpreter so earlier Tk tests cannot leave saved focus behind.
    fixture = """
from pathlib import Path
import sys
import tkinter as tk
import pytest
from test_security_review_op import check_op22_focus

root = tk.Tk()
root.withdraw()
try:
    with pytest.MonkeyPatch.context() as monkeypatch:
        check_op22_focus(Path(sys.argv[1]), monkeypatch, root)
finally:
    root.destroy()
"""
    with isolated_child([sys.executable, "-X", "faulthandler", "-c", fixture, str(tmp_path)],
                        stdout=PIPE, stderr=PIPE, text=True) as child:
        output, errors = child.communicate(timeout=20)
    assert child.returncode == 0, f"{child.returncode:#x}\n{output}\n{errors}"
    assert not errors, errors


def check_op22_focus(tmp_path, monkeypatch, tk_root):
    """Pages.drop leaves Home.preferred_focus on the control that opened the page, and
    Tray.paint_top returns early without consuming it when the model is unchanged. When a
    confirmation sheet later opens over Home (the wake consent does) and a hub event changes
    Home's model, paint_top rebuilds Home under the scrim and focus_set()s the rebuilt opener,
    taking keyboard focus out of the sheet. Return then operates the control beneath the sheet
    (here it opens Settings, which answers the sheet No as a side effect)."""
    from tkinter import ttk
    from desktop.windows import app as module, theme, tray
    from desktop.windows.pages import inside

    root = tk_root
    styles = theme.Theme(root, read=lambda: ("light", theme.LIGHT))
    shell = Mock()
    shell.anchor_area.return_value = (0, 0, None)
    shell.double_click_time.return_value = 500
    monkeypatch.setattr(tray, "_Shell", lambda *_args: shell)
    clock = [100.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    work = []

    def pump():
        for _ in range(20):
            root.update()
            if not work:
                break
            while work:
                callback, args = work.pop(0)
                callback(*args)

    loop = SimpleNamespace(tk_root=lambda: root, theme=styles, winfo_pointerxy=root.winfo_pointerxy,
                           key=lambda *args: True, hotkeys={}, after=lambda *args: 1, message=Mock(),
                           after_idle=lambda callback, *args: work.append((callback, args)),
                           call_soon=lambda callback: work.append((callback, ())),
                           after_cancel=lambda *args: None, errors=None, watch_modal=lambda callback: None)
    app = module.App(loop, tmp_path / "tray.json", {}, Mock(push_enabled=True, voice_enabled=True),
                     "fixture", "", smoke=True)

    def buttons(widget):
        for child in widget.winfo_children():
            if isinstance(child, ttk.Button):
                yield child
            yield from buttons(child)

    try:
        app.wake_available = lambda: True
        app.tray._check_focus = lambda _window: None
        app.tray.tooltip = lambda *_args: None
        app.reachable = True
        app.tray._open()
        pump()
        root.focus_force()
        pump()
        pages = app.tray.pages
        opener = next(button for button in buttons(pages.home) if button.cget("text") == "Settings")
        opener.focus_force()
        pump()
        assert root.focus_get() is opener
        app.open_settings()
        pump()
        app.dismiss("settings")
        pump()
        answers = []
        app.ask(pages.current, "Enable Hearwire wake", "Open the microphone?",
                yes=lambda: answers.append("yes"), no=lambda: answers.append("no"))
        pump()
        sheet = pages.sheet
        assert inside(root.focus_get(), sheet)
        app.status = "Hub state changed"       # any hub event that changes Home's model
        app.tray.refresh_top()
        pump()
        assert inside(root.focus_get(), sheet)
        sheet.default_no.invoke()
        assert answers == []
        clock[0] += .5
        sheet.default_no.invoke()
        assert answers == ["no"]
    finally:
        app.tray.close()
        app.control.shutdown(wait=True, cancel_futures=True)
        app.readers.shutdown(wait=True, cancel_futures=True)
        styles.close()


# Single-window tray details -------------------------------------------------------------------

def test_op23_01_global_escape_is_released_when_an_in_window_review_waits_for_a_click(monkeypatch):
    """The global Escape (hotkey id 2) is registered when a capture starts. For a shortcut
    capture it is released on pause and for manual review, but for a capture started inside the
    tray (Tap to talk) pause_auto_send releases it only `if shortcut_voice`, and tick releases it
    only once no capture, transcription or draft remains. When the owner switches to another
    app while that review waits for Send, every Escape they press there for up to 55 seconds is
    taken by the tray (the other app never receives it) and discards the draft."""
    from desktop.windows import app as module
    from test_windows_talk import FakeDesk, hybrid_app

    desk = FakeDesk()
    desk.result["auto_send_voice"] = False          # manual review: waits for a click on Send
    app = hybrid_app(desk, monkeypatch)
    hotkeys = {}

    def key(ident, modifiers=0, code=0, callback=None):
        hotkeys.pop(ident, None)
        if callback is not None:
            hotkeys[ident] = callback
        return True

    app.root = SimpleNamespace(key=key, hotkeys=hotkeys, errors=None, after=lambda *args: 1,
                               after_idle=lambda *args: None, invoke=lambda callback, *_: callback())
    app.start_manual_capture = lambda **kwargs: module.App.start_manual_capture(app, **kwargs)
    app.wake = None
    app.tray.passive = False
    app.tray.focus_in_panel.return_value = True
    app.tray.foreground_in_panel.return_value = True
    app.tray.wake_surface_visible.return_value = False
    app.closed, app.hotkey, app.shortcut_voice, app.shortcut_arm = False, None, False, None
    app.wake_enabled = app.return_to_hidden = False
    app.mic_started = app.compact_talk = app.tick_timer = None
    app.icon = app.refresh_top = app.refresh_voice_rows = app.dismiss = lambda *args, **kwargs: None
    app.press_talk("pointer")           # Tap to talk inside the tray
    assert 2 in hotkeys and desk.talk.capture is not None
    desk.time = .1
    app.release_talk("pointer")                      # quick tap: latched
    desk.time = 1.0
    app.press_talk("pointer")                        # tap again: stop into transcription and review
    app.release_talk("pointer")
    desk.tick(1.1)
    assert desk.talk.draft is not None and desk.talk.draft[3] is None
    app.tray.focus_in_panel.return_value = False     # the owner switches to their editor
    app.tray.foreground_in_panel.return_value = False
    module.App.tick(app)
    assert desk.talk.draft is not None
    assert 2 not in hotkeys


_OP23_02_CHILD = r'''
"""Child: does a global-key (passive) flow leave the open tray window passive after it ends?"""
import os, sys, ctypes as c
from ctypes import wintypes as w
from pathlib import Path
from concurrent.futures import Future
sys.path.insert(0, sys.argv[1])
from test_windows_shortcut import run_on_private_desktop

def exercise(profile):
    folder = Path(profile)
    os.environ["HEARWIRE_DISCOVERY_HOME"] = os.environ["LOCALAPPDATA"] = str(folder)
    c.WinDLL("kernel32").SetErrorMode(2)
    from desktop.windows.app import App
    from desktop.windows.loop import MessageLoop
    from desktop.windows.smoke import FakeBackend, TARGET
    user = c.WinDLL("user32")
    user.GetWindowLongW.argtypes = (w.HWND, c.c_int); user.GetWindowLongW.restype = c.c_long
    user.GetAncestor.argtypes = (w.HWND, w.UINT); user.GetAncestor.restype = w.HWND
    loop = MessageLoop()
    loop.key = lambda *a, **k: True          # never register real global hotkeys in this fixture
    app = App(loop, folder / "tray.json", {"push_to_talk": True}, FakeBackend(), "smoke", "", smoke=True)
    app.reachable = True; app.tray.tooltip = lambda *_: None
    app.spoken_target = TARGET
    app.tray.pinned = True
    class Inline:
        def submit(self, fn, *a, **k):
            f = Future()
            try: f.set_result(fn(*a, **k))
            except Exception as e: f.set_exception(e)
            return f
        def shutdown(self, **k): pass
    class FakeMic:
        def drain(self): return []
        def close(self): pass
    app.talk.io, app.talk.mic = Inline(), FakeMic
    def pump():
        for _ in range(30):
            if loop.tk is not None: loop.tk.update()
            while not loop.work.empty():
                loop.invoke(loop.work.get_nowait())
    pump()
    app.tray._open(); pump()                 # the panel is already open (e.g. pinned), another app has focus
    app.tap_to_talk(shortcut=True); pump()   # global talk key from another app
    hwnd = user.GetAncestor(app.tray.panel.winfo_id(), 2)
    assert app.talk.capture is not None and app.tray.passive
    print("during: capture", app.talk.capture is not None, "passive", app.tray.passive, "guard", loop.activation_guard is not None)
    app.cancel_talk()                        # the voice flow ends (cancel; a send ends the same way)
    import time
    end = time.monotonic() + .6
    while time.monotonic() < end:           # let ticks and idle work run
        pump(); time.sleep(.02)
    ex = user.GetWindowLongW(hwnd, -20)
    print("after: popup", app.tray.popup is not None, "passive", app.tray.passive, "guard installed", loop.activation_guard is not None,
          "NOACTIVATE", bool(ex & 0x08000000), flush=True)
    assert app.tray.popup is not None and app.tray.popup.winfo_viewable()
    assert not (app.tray.passive or loop.activation_guard or ex & 0x08000000)
    print("RESULT CLEAR", flush=True)
    app.quit()

run_on_private_desktop(sys.argv[2], exercise)
'''


@pytest.mark.skipif(os.name != "nt", reason="Windows activation guard")
def test_op23_02_passive_mode_ends_with_the_global_key_voice_flow(tmp_path):
    """A global-key capture while the tray window is already showing (for example pinned) puts
    the window in passive mode: WS_EX_NOACTIVATE plus a thread-wide WH_CBT guard that blocks
    activation and SetFocus. Passive mode ends only on an activating _open or after a hide, so
    when the voice flow is cancelled or sent and the window stays up, the tray can no longer be
    focused or typed into and every later in-window review is forced manual."""
    from subprocess import PIPE
    from pathlib import Path
    import sys
    from tools.perf.windows_tray import isolated_child

    with isolated_child([sys.executable, "-c", _OP23_02_CHILD, str(Path(__file__).resolve().parents[1]), str(tmp_path)],
                        stdout=PIPE, stderr=PIPE, text=True) as child:
        output, errors = child.communicate(timeout=40)
    assert child.returncode == 0, errors
    assert "RESULT CLEAR" in output, output


# Preserve the original proof names using the single Talk button versions above.
test_op18_01_a_keyboard_hold_on_a_thread_row_cannot_latch_an_unstoppable_capture = (
    test_op18_01_a_keyboard_hold_on_the_talk_button_cannot_latch_an_unstoppable_capture)
test_op19_01_a_lost_key_release_does_not_make_the_same_row_stop_inert = (
    test_op19_01_a_lost_key_release_does_not_make_the_same_talk_button_stop_inert)


# Bounded language verification ----------------------------------------------------------------

from test_desktop_scope import language_pack_files, tray  # noqa: E402,F401
from test_hub import api, legacy_hub, live_sessions  # noqa: E402,F401


def test_op26_01_cached_language_changes_are_rate_bounded(tray, api, language_pack_files, monkeypatch):
    """A cached switch must still count toward the per-device limit on language changes."""
    import hub as hub_module

    monkeypatch.setattr(hub_module, "monotonic", lambda: 1000.0)   # all within one instant
    route = "/v1/settings/language"
    assert api("PUT", route, {"language": "es"}).status == 200      # full verification (api device)
    assert tray("PUT", route, {"language": "ja"}).status == 200     # full verification (tray device)
    changes = 0
    for code in ("es", "ja") * 10:                                  # the same device flips back and forth
        before = tray.hub.language
        response = api("PUT", route, {"language": code})
        if response.status == 200 and tray.hub.language != before:
            changes += 1
    assert changes <= 1


# Child permission speech ----------------------------------------------------------------------

from hook.test_speak import jobs as _speak_jobs, sp  # noqa: E402,F401


@pytest.mark.parametrize("same_thread", [True, False])
def test_op32_01_an_owner_permission_request_is_not_dropped_on_record_lock_contention(sp, monkeypatch, same_thread):
    """A lock held by a checker, sweep, or another hook cannot swallow an owner's request."""
    from pathlib import Path
    from settings_lock import settings_lock

    payload = dict(session_id="owner-session", cwd="fixture/project", hook_event_name="PermissionRequest",
                   tool_use_id="call-1", tool_name="Bash", tool_input={"command": "ls"})
    monkeypatch.setattr(sp, "read_event", lambda: payload)
    key = sp.permission_speech._digest("owner-session")
    folder = Path(sp.STATE) / "permission-speech"
    folder.mkdir(parents=True, exist_ok=True)
    with settings_lock(folder / (key if same_thread else key[:2])):
        sp.main()
    assert [job["text"] for _, job in _speak_jobs(sp)] == ["Claude needs permission."]
    assert (folder / key).exists() is not same_thread


@pytest.mark.parametrize("child,recovered", [(None, False), (True, False), (True, True)])
def test_op32_02_an_unreadable_t3_projection_does_not_silence_a_pending_permission(sp, monkeypatch, child, recovered):
    """Unknown lineage speaks now. Unknown pending state is retried and then announced."""
    import time as clock_module

    payload = dict(session_id="owner-session", cwd="fixture/project", hook_event_name="PermissionRequest",
                   tool_use_id="call-1", tool_name="Bash", tool_input={"command": "ls"})
    monkeypatch.setattr(sp, "read_event", lambda: payload)
    monkeypatch.setattr(sp, "_thread_key", lambda event: ("owner-t3-thread", True))
    monkeypatch.setattr(sp.quiet, "thread_background", lambda *args, **kwargs: child)
    checks = []
    def pending(thread, since):
        checks.append(thread)
        return [] if recovered and len(checks) == 2 else None

    monkeypatch.setattr(sp.permission_speech, "_pending", pending)
    asked = clock_module.time()
    monkeypatch.setattr(clock_module, "time", lambda: asked)
    sp.main()
    if child is None:
        assert [job["text"] for _, job in _speak_jobs(sp)] == ["Claude needs permission."]
        assert not checks
        return
    assert _speak_jobs(sp) == []
    [worker] = [args[0][-2:] for args, _ in sp.spawned if "--permission-check" in args[0]]
    now = [asked + 1]

    def wait(delay):
        now[0] += delay + .001

    sp.permission_speech.check(sp, *worker, clock=lambda: now[0], sleep=wait)
    assert checks == ["owner-t3-thread"] * 2
    assert [job["text"] for _, job in _speak_jobs(sp)] == (
        [] if recovered else ["Claude may still need permission in project."])


# More permission speech checks ----------------------------------------------------------------

def test_op33_01_a_second_owner_request_inside_the_cooldown_is_announced_eventually(sp, monkeypatch):
    """intercept marks any request that arrives within COOLDOWN (30 s) of the thread's last
    spoken notice as "done": it is neither spoken nor handed to a checker, so it is never
    announced, even after the cooldown ends. In an owner thread, request A is announced,
    the owner approves it, the tool completes, and 10 s later the agent asks for a different
    permission B. B is silent for good (only the inbox shows it), so the bound on silence is
    not 30 s but "until the agent asks again"."""
    import time as clock_module

    now = [clock_module.time()]
    monkeypatch.setattr(clock_module, "time", lambda: now[0])

    def hook(**event):
        payload = dict(session_id="owner-session", cwd="fixture/project", **event)
        monkeypatch.setattr(sp, "read_event", lambda: payload)
        sp.main()

    hook(hook_event_name="PermissionRequest", tool_use_id="call-a", tool_name="Bash", tool_input={"command": "ls"})
    assert [job["text"] for _, job in _speak_jobs(sp)] == ["Claude needs permission."]
    now[0] += 5
    hook(hook_event_name="PostToolUse", tool_use_id="call-a", tool_name="Bash", tool_input={"command": "ls"})
    now[0] += 5
    hook(hook_event_name="PermissionRequest", tool_use_id="call-b", tool_name="Bash",
         tool_input={"command": "rm build.log"})
    workers = [args[0][-2:] for args, _ in sp.spawned if "--permission-check" in args[0]]
    assert len(_speak_jobs(sp)) == 2 or workers, "request B is neither spoken nor scheduled"


# Native T3 queue acknowledgements -------------------------------------------------------------

from test_delivery_receipts import delivery, request as receipt_request, running as running_hub  # noqa: E402,F401


def test_op36_01_a_tell_that_no_machine_answered_is_not_recorded_as_queued(delivery, monkeypatch):
    """hub_store.talk appends the message to the hub inbox and waits SEND_WAIT_S (20 s) for the
    machine's result. With no result it returns status "queued" and an empty detail, and the
    receipt records outcome "queued", the same outcome as a native T3 queue acknowledgement.
    But the hub then knows only that the record entered its inbox: the relay may be offline,
    crashed, still running a slow adapter (the CLI adapter allows 45 s) that will later fail,
    or an older restricted broker may have rejected the relay's "queued" report. The receipt is
    final, so a later "failed" never reaches it. A client reconciling after a lost reply is told
    the send was accepted when the hub does not know that."""
    import hub_store as store

    monkeypatch.setattr(store, "SEND_WAIT_S", 0.3)          # no relay answers within the wait
    body = dict(origin="desk", thread="target", text="run the tests", via="text", confirmed=True)
    key = "b" * 32
    with running_hub(delivery) as server:
        status, first = receipt_request(server, "POST", "/v1/tell", body, key=key)
        assert status == 200 and first["status"] == "queued" and first["detail"] == ""
        assert first["unanswered"] is True
        receipt = first["receipt"]
        assert receipt["outcome"] == "unknown" and "deliveryId" not in receipt
        lookup = "/v1/delivery-receipts/" + key
        assert receipt_request(server, "GET", lookup) == (200, receipt)
        assert receipt_request(server, "POST", "/v1/tell", body, key=key) == (
            200, {"receipt": receipt, "replayed": True})
        # Late unrestricted reports affect the audit only. There is no receipt correlation once Tell returns.
        store.talk(delivery.root, "result", json.dumps({"id": first["id"], "status": "delivered"}))
        assert receipt_request(server, "GET", lookup) == (200, receipt)


# Grouped owner permission reminders -----------------------------------------------------------

from hook.test_speak import cx, permission_hook, permission_worker  # noqa: E402,F401


def test_op39_01_grouped_reminder_counts_distinct_t3_requests_without_hook_ids(cx, sp, monkeypatch):
    """Codex PermissionRequest events without a request or call ID (a case the hook suite covers)
    in a T3 owner thread are matched to the projection by time and turn only: _match returns the
    earliest pending row created no more than 2 s before the hook ran. Two distinct requests that
    arrive within 2 s of the first one both resolve to the first request's runtime ID, so
    _reminder's distinct-runtime count is 1 and Bella says "Codex is still waiting for permission"
    while two requests besides the announced one are waiting."""
    monkeypatch.setattr(sp.routing, "settings", {})
    clock = [time.time()]
    first = clock[0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setattr(sp, "_thread_key", lambda _: ("t3-owner", True))
    monkeypatch.setattr(sp.quiet, "thread_background", lambda _: False)
    monkeypatch.setattr(sp, "defer", lambda *_: False)
    monkeypatch.setattr(sp, "forward_if_owned_elsewhere", lambda *_args, **_kwargs: False)
    pending = []
    monkeypatch.setattr(sp.permission_speech, "_pending", lambda *_: list(pending))

    def ask(command, offset):
        clock[0] = first + offset
        pending.append((clock[0], f"approval-{command}", "turn", "turn", "codex", None, None))
        permission_hook(sp, cx, monkeypatch, tool_name="Bash", tool_input={"command": command}, turn_id="turn")

    ask("first", 0)                     # spoken at once
    ask("second", 1)                    # both wait for the end of the cooldown
    ask("third", 1.5)
    [(key, worker)] = permission_worker(sp)
    clock[0] = first + 30
    sp.permission_speech.check(sp, key, worker, clock=lambda: clock[0], sleep=lambda _: None)
    assert [job["text"] for _, job in _speak_jobs(sp)] == [
        "Codex needs permission.", "2 requests are waiting for permission in project."]


# Windows voice remote -------------------------------------------------------------------------
# OP40-04 and OP40-05 skip when the voice_settings module is absent.

def test_op40_03_hub_playback_reason_is_plain_bounded_text_before_wake_status():
    """Pre-existing. PlaybackWatch keeps the hub's /v1/wake {"op":"state"} "reason" as-is
    (wake_cli.py:152-153). The tray passes it to Wake.report_pause (desktop/windows/app.py:981),
    wake.py writes it to status.json as pause_reason, wake.status appends it to "detail", and
    `hearwire wake` prints that detail raw. A hub that sends escape sequences or newlines can rewrite
    the owner's terminal ("Wake off" while wake is on), and a multi-megabyte reason is rewritten and
    printed on every change."""
    from concurrent.futures import Future
    import wake_cli

    hostile = "\x1b[1A\x1b[2KWake off \u202e· microphone closed\nOwner voice required" + "x" * 5000

    class Hub:
        remote_wake = True

        def playback_status(self):
            return {"speaking": False, "muted": False, "fresh_for": 1, "reason": hostile}

    class Inline:
        def submit(self, fn, *args):
            future = Future()
            future.set_result(fn(*args))
            return future

    watch = wake_cli.PlaybackWatch(Hub(), Inline())
    watch.quiet("pc")          # starts the read
    watch.quiet("pc")          # collects it
    assert watch.reason and len(watch.reason) <= 200
    assert all(ch.isprintable() and ch not in "\u202a\u202b\u202c\u202d\u202e" for ch in watch.reason)


@pytest.mark.skipif(os.name != "nt", reason="Windows native Z order")
def test_op40_04_an_opaque_click_through_overlay_above_the_review_blocks_auto_send():
    """An earlier change made ReviewVisibility.unobstructed skip every window above the review whose
    extended style has both WS_EX_LAYERED and WS_EX_TRANSPARENT (review_visibility.py:166). Those
    styles say clicks pass through; they say nothing about whether the window can be seen through.
    An always-on-top opaque overlay with click-through (game or streaming overlays, dimming and
    annotation tools, or any same-user process) can cover the passive review while every other
    check passes, so the 2-second countdown arms and the draft is sent unseen. The module's own rule
    is "Unknown evidence means manual Send"."""
    pytest.importorskip("desktop.windows.voice_settings")
    from ctypes import wintypes as w
    from unittest.mock import Mock
    from test_windows_shortcut import evidence

    checker, _session = evidence()
    del checker.unobstructed
    checker.above = Mock(side_effect=[11, None])          # one window above the review
    checker.shell.get_style.return_value = 0x00080020      # layered + click-through, opacity unknown
    assert checker.unobstructed(10, w.RECT(9, 9, 25, 25)) is False


def test_op40_05_a_hub_disconnect_during_a_reply_upload_still_discards_the_capture():
    """Talk.event("disconnect") and an ineligible state used to run cancel_reply, which cancelled
    a pending reply-window upload and dropped its result. A later change exempts a keyed upload once it is
    dispatched (cancel_reply skips it when upload_dispatched(); disconnect only sets
    upload.interrupted). The hub drop therefore no longer cancels the capture: when the request
    returns, its transcription is offered as a review draft for speech the interruption should have
    discarded (auto-send is only turned off). Rule: every interruption cancels a capture upload."""
    pytest.importorskip("desktop.windows.voice_settings")
    from concurrent.futures import Future
    from hashlib import sha256
    from test_windows_talk import FakeDesk

    class Deferred:
        def __init__(self):
            self.work = []

        def submit(self, fn, *args, **kwargs):
            future = Future()
            self.work.append((future, fn, args, kwargs))
            return future

        def flush(self):
            while self.work:
                future, fn, args, kwargs = self.work.pop(0)
                if future.set_running_or_notify_cancel():
                    try:
                        future.set_result(fn(*args, **kwargs))
                    except Exception as exc:
                        future.set_exception(exc)

        def shutdown(self, wait=False):
            pass

    d = FakeDesk(consent=True)
    d.talk.io = io = Deferred()
    upload = d.utterance

    def utterance(wav, reply_to=None, window_id=None, **options):
        d.talk.event("disconnect", {})                       # the hub drops while it transcribes
        result = upload(wav, reply_to, window_id)
        key = options.get("receipt_key")
        if key:
            result = dict(result, receipt=dict(outcome="review", route="utterance", origin="pc", thread="thread",
                                                  keySha256=sha256(key.encode("ascii")).hexdigest()))
        return result

    d.utterance = utterance
    d.tick(0)
    d.window()
    d.talk.state["delivery_receipts"] = True                  # keyed writes, as with a current hub
    for when in (2.1, 2.5, 2.6, 2.8, 3.0):
        d.tick(when)
        io.flush()
    d.tick(3.2)
    assert ("utterance", "thread", "window") in d.log
    assert d.talk.draft is None and not (d.current_echo and d.current_echo[0])


# TLS upload cancellation ----------------------------------------------------------------------


def test_op42_01_cancelling_a_tls_upload_never_lets_audio_out_unencrypted(monkeypatch):
    """RequestCancellation.cancel runs on the UI thread and calls interrupt_socket(conn.sock), which
    calls SSLSocket.shutdown. CPython's SSLSocket.shutdown sets self._sslobj = None BEFORE the raw
    socket shutdown, and SSLSocket.send falls back to plain socket.send when _sslobj is None. The
    upload thread is inside http.client's sendall loop over the WAV (SSLSocket.sendall -> send per
    chunk); if it runs its next send() in that gap, the rest of the recording is written to the
    network unencrypted. The hook below runs the upload thread's next send() at exactly that point."""
    pytest.importorskip("desktop.windows.voice_settings")
    import socket
    import ssl
    from desktop.windows.backend import interrupt_socket

    left, right = socket.socketpair()
    left.settimeout(0.5)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    stream = context.wrap_socket(left, do_handshake_on_connect=False)
    raw_shutdown = socket.socket.shutdown

    def upload_thread_sends_in_the_gap(self, how):
        try:
            stream.send(b"RIFF\x24\x00\x00\x00WAVEfmt owner speech")
        except (OSError, ValueError):
            pass
        return raw_shutdown(self, how)

    monkeypatch.setattr(socket.socket, "shutdown", upload_thread_sends_in_the_gap)
    try:
        interrupt_socket(stream, close=True)
        right.settimeout(0.5)
        try:
            seen = right.recv(4096)
        except OSError:
            seen = b""
        assert b"owner speech" not in seen
    finally:
        right.close()


# Mac tap, probe cache and OP39-01 -------------------------------------------------------------

def test_op41_01_reinstalling_the_mac_tap_says_when_hearwire_tap_off_keeps_it_stopped(monkeypatch, tmp_path):
    """`hearwire-tap off` is persistent: run() returns 0 at once while <HEARWIRE_DIR>/tap-stop
    exists, launchd does not restart a successful exit, and build.sh install now treats an existing
    tap-stop as success and prints "installed …". The installer only says "Allow Hearwire Tap … to
    enable macOS ducking", and uninstall leaves tap-stop behind. An install, reinstall or repair with
    "bgfx": true therefore ends with the effect silently off. Only status/doctor show it."""
    import install_user as installer

    said, calls = [], []
    root = tmp_path / "checkout"
    home = tmp_path / "home"
    root.mkdir()
    home.mkdir()
    (root / "tap-stop").write_text("1700000000", encoding="utf-8")   # an earlier `hearwire-tap off`
    monkeypatch.setattr(installer, "ROOT", root)
    monkeypatch.setattr(installer, "say", said.append)
    monkeypatch.setenv("HEARWIRE_TAP_SIGN", "-")
    monkeypatch.setattr(installer.subprocess, "run",
                        lambda args, **_kwargs: calls.append(args) or SimpleNamespace(returncode=0))
    installer.mac_tap(home)
    assert any("build.sh" in str(part) for args in calls for part in args)   # the tap was (re)installed
    assert any("hearwire-tap on" in line for line in said)


def test_op41_02_an_answered_id_less_t3_request_is_not_counted_in_the_reminder(cx, sp, monkeypatch):
    """ID-less items are counted by their hook key. _match still maps an ID-less item to the earliest
    pending row within 2 s, so a request the owner already answered (its row gone) still matches a
    neighbour's row, stays "waiting" and is counted: "2 requests are waiting" while one is. Before the
    fix both items shared the first row's runtime ID and the count happened to be right. One-to-one
    row matching fixes both this and OP39-01."""
    monkeypatch.setattr(sp.routing, "settings", {})
    clock = [time.time()]
    first = clock[0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setattr(sp, "_thread_key", lambda _: ("t3-owner", True))
    monkeypatch.setattr(sp.quiet, "thread_background", lambda _: False)
    monkeypatch.setattr(sp, "defer", lambda *_: False)
    monkeypatch.setattr(sp, "forward_if_owned_elsewhere", lambda *_args, **_kwargs: False)
    pending = []
    monkeypatch.setattr(sp.permission_speech, "_pending", lambda *_: list(pending))

    def ask(command, offset):
        clock[0] = first + offset
        pending.append((clock[0], f"approval-{command}", "turn", "turn", "codex", None, None))
        permission_hook(sp, cx, monkeypatch, tool_name="Bash", tool_input={"command": command}, turn_id="turn")

    ask("first", 0)
    ask("second", 1)
    ask("third", 1.5)
    pending[:] = [row for row in pending if row[1] != "approval-second"]   # the owner answered "second"
    [(key, worker)] = permission_worker(sp)
    clock[0] = first + 30
    sp.permission_speech.check(sp, key, worker, clock=lambda: clock[0], sleep=lambda _: None)
    assert [job["text"] for _, job in _speak_jobs(sp)] == [
        "Codex needs permission.", "Codex is still waiting for permission in project."]


def test_op41_03_saved_off_does_not_hide_a_missing_tap_executable(tmp_path, monkeypatch):
    """A saved `off` was treated as healthy before looking at the install: with tap-stop present and
    no ~/.local/bin/hearwire-tap, mac_tap_status returns "off" without probing, the "hearwire-tap
    executable" check is skipped, and the only advice is `hearwire-tap on`, a command that does not
    exist on this machine. A missing executable with "bgfx": true is a broken install and should still
    be reported with the installer fix."""
    import json as _json
    import sys
    from pathlib import Path
    import diagnostics

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(diagnostics.routing, "machine_platform", lambda: "macos")
    monkeypatch.setattr(diagnostics.routing, "settings", {"bgfx": True, "no_hooks": True})
    monkeypatch.setattr(diagnostics.routing, "host", "")
    monkeypatch.setattr(diagnostics, "wake_report", lambda _: {})
    monkeypatch.setattr(os, "getuid", lambda: 501, raising=False)
    device = {"name": "fixture"}
    monkeypatch.setitem(sys.modules, "sounddevice", SimpleNamespace(
        query_devices=lambda **kwargs: device if kwargs else [device]))
    monkeypatch.setattr(diagnostics, "probe", lambda argv, **_: (False, _json.dumps({})))
    (tmp_path / "tap-stop").touch()                      # saved off; the tap executable is not installed
    report = diagnostics.report(tmp_path, lambda: True, str(tmp_path / "off"))
    checks = {row["id"]: row for row in report["checks"]}
    assert checks["mac.tap"]["status"] == "fail"


# Skip expiry across hub and relay clocks ------------------------------------------------------

@pytest.mark.parametrize("relay_clock_offset", [-1.5, 2.5])
def test_op43_01_a_desktop_skip_survives_ordinary_clock_skew_between_hub_and_relay(
        tmp_path, monkeypatch, relay_clock_offset):
    """A desktop Skip has a two-second life, decided by comparing the hub's _spooled_at (hub wall clock)
    with the relay's own wall clock: skip_fresh accepts now - 2 < at <= now + 1. A relay whose clock is
    more than about 1 s behind the hub, or 2 s ahead, drops every Skip as "stale" even when it arrives
    0.2 s after the hub accepted it; take_skip repeats the same cross-machine comparison on the speaker.
    /v1/skip still answers {"ok": true}, so the owner's Skip silently does nothing on that machine.
    Windows synchronises time weekly by default, and laptops drift across sleep."""
    import importlib.util
    import json as _json

    hook_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hook")
    monkeypatch.delenv("HEARWIRE_MODE", raising=False)
    monkeypatch.syspath_prepend(hook_dir)
    monkeypatch.setattr(__import__("routing"), "device", "laptop")
    spec = importlib.util.spec_from_file_location("relay_under_op43", os.path.join(hook_dir, "remote_relay.py"))
    relay = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(relay)
    monkeypatch.setattr(relay, "LOG", str(tmp_path / "relay.log"))

    hub_accepted = 1_800_000_000.0                       # hub wall clock when /v1/skip was accepted
    relay_now = hub_accepted + 0.2 + relay_clock_offset  # read 0.2 s later on a skewed relay clock
    skip = dict(hook_event_name="Control", control="skip", _spooled_at=hub_accepted)
    assert relay.decide("mac " + _json.dumps(skip), relay_now) == ("control", skip)
