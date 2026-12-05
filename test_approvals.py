"""Fixtures for approval attacks. All settings, keys and hub state are disposable."""
import base64
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
import hashlib
from http.server import ThreadingHTTPServer
import io
import json
import subprocess
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

import approval_api
import approval_protocol as wire
import approvals
import hub
import install_user
import mcp_backend
from mcp_transport import Transport
import windows_acl
from hook import approval_hook

from suite_support import WAIT_TIMEOUT


APP = "/v1/approvals"
RELAY = "/v1/relay/approvals"
LOOPBACK_TOKEN = "d" * 32
RELAY_KEY = "a" * 64
COMMAND = dict(agent="claude", session="session", thread="thread", project="/repo",
               tool="Bash", input={"command": "git status"}, actionable=True)
READ = dict(COMMAND, tool="Read", input={"file_path": "/repo/README.md"})


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setattr(windows_acl, "check_open_file", lambda path, stream: path.is_relative_to(tmp_path))
    service = hub.Hub(tmp_path, render_phone=False, verification=Mock())
    def registry(name, values):
        hub.store.write(tmp_path / name, json.dumps({
            hashlib.sha256(token.encode()).hexdigest(): entry for token, entry in values.items()
        }), private=True)
    registry("tokens.json", {"owner": {"device": "phone", "form": "phone"}, "other": {"device": "tablet"}})
    registry("rich-relays.json", {"desk": {"origin": "desk"}, "peer": {"origin": "peer"},
                                  LOOPBACK_TOKEN: {"origin": "desk"}})
    config = dict(phone_approvals=True, decision_transport="locked_down", activation="e" * 32,
                  relay_keys={"desk": RELAY_KEY, "peer": "b" * 64})
    monkeypatch.setattr(approvals.routing, "load", lambda **kwargs: ({"hub_locked_down": True}, "", "hub", "", ""))
    monkeypatch.setattr(approvals.secret_lockdown, "verified", lambda root, machine, *, recent: recent)
    from relay_broker import ready
    for origin in config["relay_keys"]:
        ready(tmp_path, origin)
    private = ec.generate_private_key(ec.SECP256R1())
    def pin(key):
        public = key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
        hub.store.write(tmp_path / approvals.ENROLLMENT, json.dumps({
            "device": "phone", "public_key": base64.b64encode(public).decode()
        }), private=True)
    pin(private)

    def save(**overrides):
        config.update(overrides)
        hub.store.write(tmp_path / "approvals.json", json.dumps(config), private=True)
    save()

    def request(method, route, data=None, *, token="owner", media="application/json", headers=()):
        handler = object.__new__(hub.Handler)
        handler.server = SimpleNamespace(hub=service)
        handler.path, handler.command = route, method
        handler.headers = Message()
        for key, value in headers:
            handler.headers[key] = value
        handler.headers["Authorization"] = "Bearer " + token
        handler.headers["Content-Type"] = media
        data = data if isinstance(data, bytes) else json.dumps(data).encode()
        handler.headers["Content-Length"] = str(len(data))
        handler.connection, handler.rfile = Mock(), io.BytesIO(data)
        handler.reply = Mock()
        getattr(handler, "do_" + method)()
        handler.reply.assert_called_once()
        args = handler.reply.call_args.args
        return (args[1] if len(args) > 1 else 200), args[0]

    request.hub, request.save = service, save
    request.key = private
    request.restart = lambda: setattr(service, "approvals", approvals.Approvals(tmp_path, service.emit))
    return request


def create(api, obj=COMMAND, token="desk"):
    status, item = api("POST", RELAY, dict(obj, nonce="1" * 32), token=token)
    assert status == 201, item
    return item


def details(api, item, token="owner"):
    return api("GET", f"{APP}/{item['id']}", token=token)


def answer(api, item, decision="approve", *, token="owner", **fields):
    return api("POST", f"{APP}/{item['id']}/answer", dict(decision=decision, **fields), token=token)


def take(api, item, *, digest=None, session="session", token="desk"):
    return api("POST", f"{RELAY}/{item['id']}/take", dict(session=session, digest=digest or item["digest"]),
               token=token)


@pytest.fixture
def fast_signing(monkeypatch):
    monkeypatch.setattr(approvals, "verify_signature", lambda config, signature, message: signature == "verified")
    monkeypatch.setattr(approvals, "DENY_GRACE", 0)
    return dict(confirmed=True, device_auth="verified")


@pytest.mark.parametrize("mode", ["locked_down", "isolated"])
def test_scoped_relay_for_both_modes_and_sse(api, mode):
    api.save(decision_transport=mode)
    with api.hub.subscribe("phone") as owner, api.hub.subscribe("tablet") as other:
        owner.get_nowait()
        other.get_nowait()
        item = create(api)
        assert owner.get_nowait() == ("approval", {"id": item["id"], "state": "pending"})
        assert other.empty()
        assert api("GET", APP)[1]["requests"] == [details(api, item)[1]]
        assert api("GET", APP, token="other")[1]["requests"] == []
        assert api("POST", RELAY, dict(COMMAND, origin="desk"), token="peer")[0] == 400
        assert create(api, token="peer")["origin"] == "peer"
        assert details(api, item, "other")[0] == 404
        assert take(api, item, token="peer")[0] == 404
        assert take(api, item, token="owner")[0] == 401
        assert api("GET", APP, token="desk")[0] == 401


def test_device_and_session_binding_replay_and_changed_input(api, fast_signing):
    item = create(api)
    assert answer(api, item, token="other", **fast_signing) == (
        404, {"error": "not_found", "code": "not_found"})
    assert answer(api, item, **fast_signing)[1]["state"] == "approve_pending"
    assert answer(api, item, **fast_signing) == (409, {"error": "closed", "code": "closed"})
    assert take(api, item, session="other")[0] == 400
    changed = dict(COMMAND, input={"command": "git status; git reset --hard"})
    assert take(api, item, digest=wire.digest(changed["input"]))[0] == 400
    second = create(api, changed)
    assert second["digest"] != item["digest"] and second["id"] != item["id"]
    assert take(api, second)[1]["state"] == "pending"
    assert take(api, item)[1]["state"] == "approved"
    assert take(api, item)[0] == 409
    assert answer(api, item, "deny")[0] == 409


def test_native_worker_round_trip_over_loopback(api, fast_signing):
    with ThreadingHTTPServer(("127.0.0.1", 0), hub.Handler) as server:
        server.hub = api.hub
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        try:
            transport = Transport(f"http://127.0.0.1:{server.server_port}", LOOPBACK_TOKEN)
            with api.hub.subscribe("phone") as stream, ThreadPoolExecutor() as pool:
                stream.get_nowait()
                future = pool.submit(approval_hook.exchange, transport, COMMAND, "desk",
                                     deadline=approval_hook.time.monotonic() + WAIT_TIMEOUT, relay_key=RELAY_KEY)
                name, item = stream.get(timeout=WAIT_TIMEOUT)
                assert name == "approval" and item["state"] == "pending"
                assert answer(api, item, **fast_signing)[0] == 200
                assert future.result(timeout=WAIT_TIMEOUT) == "approved"
        finally:
            server.shutdown()
            server_thread.join(timeout=WAIT_TIMEOUT)


def test_deny_wins_during_signature_verification_and_grace(api, monkeypatch):
    entered, resume = threading.Event(), threading.Event()
    def verify(*args):
        entered.set()
        assert resume.wait(WAIT_TIMEOUT)
        return True
    monkeypatch.setattr(approvals, "verify_signature", verify)
    item = create(api)
    with ThreadPoolExecutor(max_workers=2) as workers:
        approval = workers.submit(answer, api, item, confirmed=True, device_auth="proof")
        try:
            assert entered.wait(WAIT_TIMEOUT)
            assert answer(api, item, "deny")[1]["state"] == "denied"
        finally:
            resume.set()
        assert approval.result()[0] == 409
    assert take(api, item)[1]["state"] == "denied"

    item = create(api)
    assert answer(api, item, confirmed=True, device_auth="proof")[1]["state"] == "approve_pending"
    assert take(api, item)[1]["state"] == "approve_pending"
    assert answer(api, item, "deny")[1]["state"] == "denied"
    assert take(api, item)[1]["state"] == "denied"


def test_expiry_and_restart_discard_unconsumed_approval(api, fast_signing):
    item = create(api)
    assert answer(api, item, **fast_signing)[0] == 200
    record = api.hub.approvals.requests[item["id"]]
    record.deadline = approvals.time.monotonic() - .01
    api.hub.tick()
    assert answer(api, item, **fast_signing)[0] == 409
    assert take(api, item)[0] == 409 and details(api, item)[1]["state"] == "expired"
    item = create(api)
    assert answer(api, item, **fast_signing)[0] == 200
    api.restart()
    assert take(api, item)[0] == 404
    assert answer(api, item, **fast_signing)[0] == 404


def test_expiry_is_audited_and_inputs_never_are(api):
    item = create(api, dict(COMMAND, input={"command": "export TOKEN=very-secret; touch foo"}))
    assert answer(api, item, confirmed=True) == (
        403, {"error": "device_auth_required", "code": "device_auth_required"})
    api.hub.approvals.requests[item["id"]].deadline = approvals.time.monotonic() - .01
    assert take(api, item)[0] == 409
    audit = (api.hub.root / "talkback.jsonl").read_text("utf8")
    assert "very-secret" not in audit and "touch foo" not in audit and item["digest"] not in audit
    assert {json.loads(line)["verdict"] for line in audit.splitlines()} == {
        "approval_request", "approval_refusal", "approval_expiry"
    }


def test_audit_failure_refuses_to_commit(api, fast_signing, monkeypatch):
    item = create(api)
    assert answer(api, item, **fast_signing)[0] == 200
    monkeypatch.setattr(api.hub.approvals, "audit", Mock(side_effect=OSError("read-only")))
    assert take(api, item)[0] == 503
    assert not api.hub.approvals.requests[item["id"]].consumed


def test_display_preserves_control_and_bidi_text_and_long_tail(api):
    command = "echo \u202ebad\u202c\u200b\u001b\n" + "x" * 4000 + " && remove last"
    item = create(api, dict(COMMAND, project="/repo\u202e", input={"command": command}))
    _, review = details(api, item)
    assert review["project"] == "/repo\\u202e"
    assert review["input_text"].isascii()
    assert "\\u202e" in review["input_text"] and "\\u001b" in review["input_text"]
    assert " && remove last" in review["input_text"]
    assert json.loads(review["input_text"]) == {"command": command}
    assert api("POST", RELAY, dict(COMMAND, input={"command": "x" * wire.INPUT_MAX}), token="desk")[0] == 413
    assert api("POST", RELAY, b'{"agent":"claude","agent":"codex"}', token="desk")[0] == 400


def test_origin_flood_leaves_capacity_for_another_peer(api):
    for _ in range(approvals.PER_ORIGIN):
        create(api)
    for _ in range(approvals.BURST * 2):
        assert api("POST", RELAY, COMMAND, token="desk")[0] == 429
    assert create(api, token="peer")["state"] == "pending"


def test_off_and_local_only_agents(api):
    api.save(phone_approvals=False)
    assert api("GET", APP)[1] == {"enabled": False, "requests": []}
    assert api("POST", RELAY, COMMAND, token="desk")[0] == 403
    api.save(phone_approvals=True)
    for source in ("codex", "t3"):
        item = create(api, dict(COMMAND, agent=source))
        assert item["state"] == "answer_on_machine"
        assert answer(api, item, "deny")[0] == 409
        assert take(api, item)[0] == 409


@pytest.mark.parametrize(("tool", "data", "state"), [
    ("Read", {"file_path": "/repo/log"}, "pending"),
    ("Write", {"file_path": "/repo/a", "content": "new"}, "pending"),
    ("Edit", {"file_path": "/repo/a", "old_string": "old", "new_string": ""}, "pending"),
    ("Edit", {"file_path": "/repo/a", "old_string": "old"}, "answer_on_machine"),
    ("mcp__custom", {"value": "arg"}, "answer_on_machine"),
])
def test_native_file_reviews_include_full_change(api, tool, data, state):
    item = create(api, dict(COMMAND, tool=tool, input=data))
    assert item["state"] == state
    assert json.loads(details(api, item)[1]["input_text"]) == data


def test_t3_provider_hook_and_claude_notification_are_local_only():
    event = dict(hook_event_name="PermissionRequest", session_id="session", cwd="/repo",
                 tool_name="Bash", tool_input=COMMAND["input"])
    speak = SimpleNamespace(_thread_key=lambda event: ("t3-thread", True))
    t3 = approval_hook.payload(speak, event, "claude")
    assert t3["agent"] == "t3" and t3["thread"] == "t3-thread" and not t3["actionable"]
    speak._thread_key = lambda event: ("session", False)
    notice = approval_hook.payload(speak, {
        "hook_event_name": "Notification", "session_id": "session", "cwd": "/repo",
        "message": "Permission needed", "notification_type": "permission_prompt",
    }, "claude")
    assert notice["input"] == {"notice": "Permission needed"} and not notice["actionable"]


def test_owner_rules_never_automatically_approve(api):
    api.save(default="never_offer", rules=[
        dict(tool="Read", mode="allow", project="/repo", digest=wire.digest(READ["input"]), voice=True),
        dict(tool="Bash", mode="always_ask"),
        dict(tool="Bash", mode="never_offer", origin="peer"),
    ])
    read = create(api, READ)
    assert take(api, read)[1]["state"] == "pending"
    assert details(api, read)[1]["voice"] is None
    assert api("POST", RELAY, dict(READ, project="/other"), token="desk")[0] == 403
    assert create(api)["state"] == "pending"
    assert api("POST", RELAY, COMMAND, token="peer")[0] == 403
    assert api("POST", RELAY, dict(COMMAND, rules=[]), token="desk")[0] == 400
    assert api("POST", APP, {"rules": []})[0] == 404


def test_malformed_rules_disable_decisions_and_show_in_doctor(api):
    item = create(api)
    api.save(rules=[dict(tool="Bash", mode="always_ask", origin="desk", machine="typo")])
    assert api("GET", APP) == (503, {"error": "invalid_approval_rules", "code": "invalid_approval_rules"})
    assert answer(api, item, "deny")[0] == 503
    assert "Invalid approval rules" in approvals.doctor_status(api.hub.root)[1]
    api.save(rules=[dict(tool="Bash", mode="never_offer", project="/repo")])
    for cwd in ("/repo/sub", "/repo/../repo/./sub", "//repo/sub"):
        assert api("POST", RELAY, dict(COMMAND, project=cwd), token="desk")[0] == 403
    assert create(api, dict(COMMAND, project="/repository"))["state"] == "pending"


def test_only_local_cli_enrolls_and_enables_shared_key(api, tmp_path, monkeypatch):
    api.save(phone_approvals=False)
    path = tmp_path / approvals.ENROLLMENT
    path.unlink()
    assert api("POST", APP + "/settings", {"phone_approvals": True})[0] == 403
    assert api("POST", APP + "/enroll", {"device": "phone", "public_key": "forged"})[0] == 404
    assert api("POST", RELAY + "/enroll", {"device": "phone", "public_key": "forged"}, token="desk")[0] == 404
    assert not path.exists()
    api.save(phone_approvals=True, activation=None)
    assert api("GET", APP)[0] == 503
    api.save(phone_approvals=False)

    key_bytes = api.key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    key_file = tmp_path / "phone-key.txt"
    key_file.write_bytes(base64.b64encode(key_bytes) + b"\n")
    monkeypatch.setattr(approvals.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(approvals.sys, "stdin", Mock(isatty=lambda: True))
    monkeypatch.setattr(approvals.sys.stdout, "isatty", lambda: True)
    args = SimpleNamespace(approval_action="enroll", device="phone", public_key_file=key_file)
    with pytest.raises(ValueError):
        approvals.cli(args, SimpleNamespace(directory=".", host="ssh-hub", error=""))
    local = SimpleNamespace(directory=".", host="", error="")
    assert approvals.cli(args, local) == 0
    assert api("GET", APP)[1]["enabled"] is False
    assert approvals.cli(SimpleNamespace(approval_action="enable"), local) == 0
    assert api("GET", APP)[1]["enabled"] is True
    item = create(api)
    approval_sig = sign(api.key, wire.signing_message(details(api, item)[1], "approve"))
    domain, payload = "hearwire-secret-answer-v1", b"one-use payload"
    secret_sig = sign(api.key, domain.encode("ascii") + b"\n" + payload)
    assert approvals.verify_enrolled_signature(tmp_path, "phone", domain, payload, secret_sig)
    assert not approvals.verify_enrolled_signature(tmp_path, "tablet", domain, payload, secret_sig)
    assert not approvals.verify_enrolled_signature(tmp_path, "phone", "hearwire-secret-settings-v1", payload, secret_sig)
    assert not approvals.verify_enrolled_signature(tmp_path, "phone", domain, payload, approval_sig)
    assert not approvals.verify_enrolled_signature(tmp_path, "phone", "hearwire-approval-v2", payload, secret_sig)
    assert api("POST", APP + "/settings", {"phone_approvals": False}, token="other")[0] == 404
    assert api("POST", APP + "/settings", {"phone_approvals": False}) == (200, {"phone_approvals": False})
    assert approvals.verify_enrolled_signature(tmp_path, "phone", domain, payload, secret_sig)
    assert approvals.cli(SimpleNamespace(approval_action="enable"), local) == 0
    assert answer(api, item, confirmed=True, device_auth=approval_sig)[0] == 409
    audit = (tmp_path / "talkback.jsonl").read_text("utf8")
    assert "approval_device_enrolled" in audit and "approval_disabled" in audit


def sign(key, message):
    der = key.sign(message, ec.ECDSA(hashes.SHA256()))
    return base64.urlsafe_b64encode(der).rstrip(b"=").decode()


def test_signed_device_proof_and_confirmation_are_both_required(api, monkeypatch):
    monkeypatch.setattr(approvals, "DENY_GRACE", 0)
    item = create(api)
    review = details(api, item)[1]
    signature = sign(api.key, wire.signing_message(review, "approve"))
    assert answer(api, item, confirmed=False, device_auth=signature)[0] == 403
    assert answer(api, item, confirmed=True, device_auth="made-up")[0] == 403
    assert answer(api, create(api), confirmed=True, device_auth=signature)[0] == 403
    assert answer(api, item, confirmed=True, device_auth=signature)[0] == 200
    assert take(api, item)[1]["state"] == "approved"


@pytest.mark.parametrize(("verdict", "utterance", "status"), [
    ("off", "phrase", 403), ("borderline", "phrase", 403), ("reject", "phrase", 403),
    ("pass", "yes", 403), ("pass", "phrase extra words", 403), ("pass", "phrase", 200),
])
def test_voice_requires_pinned_pass_and_exact_phrase(api, fast_signing, monkeypatch, verdict, utterance, status):
    profile = "d" * 64
    api.save(voice_approvals=True, voice_profile_sha256=profile, rules=[
        dict(tool="Read", mode="allow", project="/repo", digest=wire.digest(READ["input"]), voice=True),
    ])
    item = create(api, READ)
    prompt = details(api, item)[1]["voice"]
    assert "Read file" in prompt["echo"] and "README dot md" in prompt["echo"]
    assert prompt["phrase"].startswith("approve ") and len(prompt["phrase"].split()) == 5
    pcm = object()
    monkeypatch.setattr(approval_api, "_decode", lambda path: pcm)
    api.hub.verification.verify_pcm.return_value = verdict
    api.hub.stt.transcribe_pcm = Mock(return_value=(utterance.replace("phrase", prompt["phrase"]), "en"))
    route = f"{APP}/{item['id']}/voice"
    assert api("POST", route, b"clip", media="audio/wav") == (
        403, {"error": "device_auth_required", "code": "device_auth_required"})
    response = api("POST", route, b"clip", media="audio/wav", headers=[("X-Hearwire-Device-Auth", "verified")])
    expected = {"id": item["id"], "state": "approve_pending"} if status == 200 else {
        "error": "voice_refused", "code": "voice_refused"}
    assert response == (status, expected)
    api.hub.verification.verify_pcm.assert_called_once_with(pcm, profile_sha256=profile)
    assert take(api, item)[1]["state"] == ("approved" if status == 200 else "pending")
    assert api("POST", route, b"clip", media="audio/wav",
               headers=[("X-Hearwire-Device-Auth", "verified")])[0] in (403, 409)


def test_ordinary_routes_cannot_answer_or_enroll_approval_keys(api):
    item = create(api)
    api("POST", "/v1/route", {"text": "yes"})
    assert api("POST", "/v1/reply-window/claim", {"window_id": item["id"]})[0] == 409
    assert api("POST", "/v1/approvals/settings", {"device_auth": "replacement"})[0] == 400
    assert take(api, item)[1]["state"] == "pending"


def test_voice_rule_or_owner_profile_revocation_closes_voice_decision(api, fast_signing, monkeypatch):
    profile = "d" * 64
    api.save(voice_approvals=True, voice_profile_sha256=profile, rules=[
        dict(tool="Read", mode="allow", project="/repo", digest=wire.digest(READ["input"]), voice=True),
    ])
    item = create(api, READ)
    monkeypatch.setattr(approval_api, "_decode", lambda path: object())
    api.hub.verification.verify_pcm.return_value = "pass"
    api.hub.stt.transcribe_pcm = Mock(return_value=(details(api, item)[1]["voice"]["phrase"], "en"))
    route = f"{APP}/{item['id']}/voice"
    assert api("POST", route, b"clip", media="audio/wav", headers=[("X-Hearwire-Device-Auth", "verified")])[0] == 200
    api.save(voice_profile_sha256="e" * 64)
    assert take(api, item)[0] == 409


def test_hook_is_inactive_by_default_and_bounded_when_unavailable(monkeypatch, capsys):
    speak = SimpleNamespace(routing=SimpleNamespace(settings={}), DEFER_ENV="HEARWIRE_TEST_DEFERRED",
                            _thread_key=lambda event: ("thread", False), FORWARD_ME="desk")
    event = dict(hook_event_name="PermissionRequest", session_id="session", cwd="/repo",
                 tool_name="Bash", tool_input=COMMAND["input"])
    run = Mock(side_effect=subprocess.TimeoutExpired("worker", wire.TTL))
    monkeypatch.setattr(approval_hook.subprocess, "run", run)
    assert not approval_hook.handle(speak, event, "claude")
    run.assert_not_called()
    speak.routing.settings["phone_approvals"] = True
    assert not approval_hook.handle(speak, event, "claude")
    assert run.call_args.kwargs["timeout"] == wire.TTL
    assert not capsys.readouterr().out
    monkeypatch.setenv("HEARWIRE_FROM_RELAY", "1")
    run.reset_mock()
    assert not approval_hook.handle(speak, event, "claude")
    run.assert_not_called()


@pytest.mark.parametrize(("result", "behavior"), [(b"approved", "allow"), (b"denied", "deny")])
def test_hook_emits_only_documented_native_decision(monkeypatch, capsys, result, behavior):
    speak = SimpleNamespace(routing=SimpleNamespace(settings={"phone_approvals": True}),
                            DEFER_ENV="HEARWIRE_TEST_DEFERRED", FORWARD_ME="desk",
                            _thread_key=lambda event: ("thread", False))
    event = dict(hook_event_name="PermissionRequest", session_id="session", cwd="/repo",
                 tool_name="Bash", tool_input=COMMAND["input"])
    monkeypatch.setattr(approval_hook.subprocess, "run", Mock(return_value=SimpleNamespace(returncode=0, stdout=result)))
    assert approval_hook.handle(speak, event, "claude")
    assert json.loads(capsys.readouterr().out) == {
        "hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": {"behavior": behavior}}
    }


def test_hook_worker_rejects_changed_binding_and_old_replies(monkeypatch):
    now = approval_hook.time.time()
    review = dict(id="1" * 32, origin="desk", digest=wire.digest(COMMAND["input"]),
                  expires_at=int(now + 15), state="pending")
    deadline = approval_hook.time.monotonic() + 15
    for field, value in (("id", "2" * 32), ("origin", "peer"), ("digest", "0" * 64), ("expires_at", int(now - 1))):
        transport = Mock()
        transport.request.side_effect = [review, dict(review, state="approved") | {field: value}]
        assert approval_hook.exchange(transport, COMMAND, "desk", deadline=deadline, relay_key=RELAY_KEY) is None
    monkeypatch.setattr(approval_hook.secrets, "token_hex", lambda size: "3" * 32)
    terminal = dict(review, state="approved")
    transport = Mock()
    transport.request.side_effect = [review, terminal]
    assert approval_hook.exchange(transport, COMMAND, "desk", deadline=deadline, relay_key=RELAY_KEY) is None
    terminal["seal"] = wire.decision_seal(RELAY_KEY, wire.digest(dict(COMMAND, nonce="2" * 32)), terminal)
    transport.request.side_effect = [review, terminal]
    assert approval_hook.exchange(transport, COMMAND, "desk", deadline=deadline, relay_key=RELAY_KEY) is None
    terminal["seal"] = wire.decision_seal(RELAY_KEY, wire.digest(dict(COMMAND, nonce="3" * 32, project="/other")),
                                          terminal)
    transport.request.side_effect = [review, terminal]
    assert approval_hook.exchange(transport, COMMAND, "desk", deadline=deadline, relay_key=RELAY_KEY) is None
    terminal["seal"] = wire.decision_seal(RELAY_KEY, wire.digest(dict(COMMAND, nonce="3" * 32)), terminal)
    transport = Mock()
    transport.request.side_effect = [review, terminal]
    assert approval_hook.exchange(transport, COMMAND, "desk", deadline=deadline, relay_key=RELAY_KEY) == "approved"
    assert transport.request.call_args.args[2] == {"session": "session", "digest": review["digest"]}


def test_native_worker_never_trusts_plaintext_loopback(monkeypatch, capsys):
    command = dict(request=COMMAND, origin="desk")
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(wire.canonical(command).encode())))
    monkeypatch.setattr(mcp_backend, "_private_json", lambda path: {
        "url": "http://127.0.0.1:3790", "token": LOOPBACK_TOKEN,
    })
    exchange = Mock(return_value="approved")
    monkeypatch.setattr(approval_hook, "exchange", exchange)
    approval_hook.worker()
    exchange.assert_not_called()
    assert not capsys.readouterr().out


def test_unsealed_origins_and_missing_nonce_are_display_only(api):
    status, item = api("POST", RELAY, COMMAND, token="desk")
    assert status == 201 and item["state"] == "answer_on_machine"
    api.save(relay_keys={"peer": "b" * 64})
    assert create(api)["state"] == "answer_on_machine"
    assert create(api, token="peer")["state"] == "pending"


def test_installation_is_opt_in_and_does_not_trust_codex(tmp_path, monkeypatch):
    monkeypatch.setattr(install_user.shutil, "which", lambda agent: None)
    for agent in ("claude", "codex"):
        (tmp_path / ("." + agent)).mkdir()
    assert install_user.wire(tmp_path, phone_approvals=True) == []
    claude = tmp_path / ".claude" / "settings.json"
    codex = tmp_path / ".codex" / "hooks.json"
    for path in (claude, codex):
        entry = json.loads(path.read_bytes())["hooks"]["PermissionRequest"][0]["hooks"][0]
        assert entry["timeout"] == 35 and "async" not in entry
    assert sorted(p.name for p in codex.parent.iterdir()) == ["AGENTS.md", "hooks.json"]
    assert install_user.wire(tmp_path) == []
    assert "PermissionRequest" not in json.loads(claude.read_bytes())["hooks"]
    assert json.loads(codex.read_bytes())["hooks"]["PermissionRequest"][0]["hooks"][0]["timeout"] == 10
