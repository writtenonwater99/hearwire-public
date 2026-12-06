"""Exercise secret entry using fake credentials and disposable loopback hubs."""
from concurrent.futures import ThreadPoolExecutor
import base64
from hashlib import sha256
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import stat
import threading
import time
import traceback

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey
from cryptography.hazmat.primitives.hpke import AEAD, KDF, KEM, Suite
import pytest

import hub
import hub_store
from mcp_backend import Backend, Binding
import mcp_server
from mcp_transport import Transport
from secret_identity import DEVICE_PIN, FILENAME, device_fingerprint, enroll, pin_device
from secret_protocol import WAIT, answer_message, decode, encode, request_message, verify_card
from secret_requests import ANSWER_TTL, APP, DEFAULTS, EVENT, RELAY, SETTINGS, SecretError, SecretRequests

from suite_support import WAIT_TIMEOUT, wait_until

CANARY = b"FAKE-only-not-an-actual-key-c2f580"
PHONE, TABLET, DESKTOP = (name + "-fake" for name in ("phone", "tablet", "desktop"))
LAPTOP = "test-relay-laptop-" + "a" * 24
OTHER = "test-relay-other-" + "b" * 24
THREAD = "mcp:" + "c" * 32


def digest(token):
    return sha256(token.encode()).hexdigest()


class Clock:
    value = 100

    def __call__(self):
        return self.value


class App:
    def __init__(self, server, service, clock, root):
        self.server = server
        self.hub = service
        self.clock = clock
        self.root = root
        self.phone_key = ec.generate_private_key(ec.SECP256R1())
        self.machine_key = Ed25519PrivateKey.generate()

    def http(self, method, path, data=None, token=PHONE):
        if method == "POST" and path == RELAY and isinstance(data, dict) and "id" not in data:
            status, challenge = self.http("POST", RELAY + "/challenge", proof(data), token)
            if status != 200:
                return status, challenge
            data = sign_card(self.machine_key, dict(challenge, **data))
        conn = HTTPConnection(*self.server.server_address, timeout=WAIT_TIMEOUT)
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
        try:
            body = data if isinstance(data, bytes) else json.dumps(data) if data is not None else None
            conn.request(method, path, body, headers)
            with conn.getresponse() as response:
                assert response.headers["Content-Type"] == "application/json"
                payload = json.load(response)
                if path.startswith((APP, RELAY, SETTINGS)):
                    assert response.headers["Cache-Control"] == "no-store"
                assert CANARY not in repr(payload).encode()
                return response.status, payload
        finally:
            conn.close()

    def enable(self, **settings):
        device = settings.pop("answer_device", "the-phone")
        fixture_owner(self.hub.secret_requests, self.phone_key, device)
        return self.hub.secret_requests.update_local(dict(secret_requests=True, answer_device=device, **settings))

    def backend(self, *, identity_path=None):
        host, port = self.server.server_address
        transport = Transport(f"http://{host}:{port}", LAPTOP)
        transport._test_only_allow_plaintext_secrets = True
        binding = Binding(THREAD, "Budget Q1", "Codex", self.root, time.time() + 120, project="Budget")
        path = identity_path
        if path is None:
            path = self.root / "test-identity.json"
            enroll(path, "laptop")
            public = phone_public_key(self.phone_key)
            pin_device(path.with_name(DEVICE_PIN), public, device_fingerprint(public))
        return Backend(binding, transport, path)

    def pending(self):
        def pending():
            status, result = self.http("GET", APP)
            assert status == 200
            return result["pending"] and result["pending"][0]
        return wait_until(pending, interval=.02)


@pytest.fixture
def app(tmp_path, monkeypatch):
    for key in ("HOME", "USERPROFILE", "TEMP", "TMP", "TMPDIR"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)
    root = tmp_path / "hub"
    root.mkdir()
    devices = {digest(token): dict(device=name, form=form) for token, name, form in (
        (PHONE, "the-phone", "phone"), (TABLET, "the-tablet", "tablet"),
        (DESKTOP, "the-desktop", "desktop"),
    )}
    hub_store.write(root / "tokens.json", json.dumps(devices))
    hub_store.write(root / "rich-relays.json", json.dumps({
        digest(LAPTOP): {"origin": "laptop"}, digest(OTHER): {"origin": "second"},
    }))
    service = hub.Hub(root)
    clock = Clock()
    service.secret_requests = SecretRequests(root, service.emit, clock=clock, timers=False)
    with ThreadingHTTPServer(("127.0.0.1", 0), hub.Handler) as server:
        server.hub = service
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield App(server, service, clock, tmp_path)
        finally:
            service.stop.set()
            server.shutdown()
            worker.join(WAIT_TIMEOUT)


def no_leak(app, caplog, capsys, *, except_file=None):
    captured = capsys.readouterr()
    for channel in (caplog.text, captured.out, captured.err):
        assert CANARY not in channel.encode()
    for path in app.root.rglob("*"):
        if path.is_file() and path != except_file:
            assert CANARY not in path.read_bytes(), path
    status, sessions = app.http("GET", "/v1/sessions", token=TABLET)
    assert status == 200
    assert not sessions["sessions"]


def raw_request(index=0, **overrides):
    return dict(dict(thread=f"mcp:{index:032x}", claimToken=f"{index:064x}",
                     title="Budget Q1", project="Budget", agent="Codex", label="Test token",
                     reason="Authenticate a test command", publicKey=encode(b"p" * 32)), **overrides)


def proof(body):
    return {key: body[key] for key in ("thread", "claimToken")}


def create(app, body, token=LAPTOP):
    status, result = app.http("POST", RELAY, body, token)
    assert status == 201
    return result["id"]


def phone_public_key(device_key):
    public = device_key.public_key().public_bytes(serialization.Encoding.X962,
                                                   serialization.PublicFormat.UncompressedPoint)
    return base64.b64encode(public).decode()


def fixture_owner(service, device_key, device):
    from approvals import ENROLLMENT

    hub_store.write(service.root / ENROLLMENT, json.dumps(
        dict(device=device, public_key=phone_public_key(device_key))), private=True)
    service.lockdown = lambda *, recent=False: True


def sign_card(identity, card):
    card["identityKey"] = encode(identity.public_key().public_bytes_raw())
    card["identitySignature"] = encode(identity.sign(request_message(card)))
    return card


def seal(device_key, card, plaintext=CANARY, *, override_thread=None):
    public = X25519PublicKey.from_public_bytes(decode(card["publicKey"], 32, 32))
    suite = Suite(KEM.X25519, KDF.HKDF_SHA256, AEAD.CHACHA20_POLY1305)
    # Construct the app's context independently of the Python wire helper.
    fields = [card[k] for k in ("id", "machine", "thread", "title", "project", "agent", "label", "reason",
                                "publicKey", "expiresAt")]
    if override_thread:
        fields[2] = override_thread
    parts = [str(v).encode("utf8") for v in fields]
    context = b"hearwire-secret-hpke-v2\x00" + sha256(b"hearwire-secret-request-v1\x00" + b"".join(
        len(v).to_bytes(4, "big") + v for v in parts)).digest()
    encrypted = suite.encrypt(plaintext, public, info=context)
    envelope = dict(enc=encode(encrypted[:32]), ciphertext=encode(encrypted[32:]))
    signature = device_key.sign(answer_message(card, envelope), ec.ECDSA(hashes.SHA256()))
    return dict(deviceAuthenticated=False, envelope=envelope, signature=encode(signature))


def file_acl(path):
    if os.name == "nt":
        from windows_acl import descriptor, parse_descriptor, user_sid

        for entry, flags in ((path, ""), (path.parent, "OICI")):
            owner, dacl_flags, grants = parse_descriptor(descriptor(entry))
            assert owner == user_sid()
            assert "P" in dacl_flags
            assert grants == {(user_sid(), "FA", flags)}
    else:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        assert path.stat().st_uid == os.getuid()


@pytest.mark.parametrize("locked_down", [False, True])
def test_private_delivery_and_events_in_both_relay_modes(app, capsys, caplog, monkeypatch, locked_down):
    # Existing mode selection changes SSH only; the authenticated MCP transport
    # never enters either forwarding path.
    import relay_client
    from hook import remote_relay

    assert relay_client.enabled({"hub_locked_down": locked_down}) is locked_down
    def unexpected(*args, **kwargs):
        pytest.fail("secret delivery reached an SSH or spool path")
    monkeypatch.setattr(remote_relay, "SSH", unexpected)
    monkeypatch.setattr("relay_writes.dispatch", unexpected)
    if not locked_down:
        app.hub.secret_requests.lockdown = lambda *, recent=False: False
        with pytest.raises(SecretError) as error:
            app.hub.secret_requests.update_local(dict(secret_requests=True, answer_device="the-phone"))
        assert error.value.code == "lockdown_required"
        no_leak(app, caplog, capsys)
        return
    assert app.enable(file_lifetime=5)["file_lifetime"] == 5
    backend = app.backend()
    with app.hub.subscribe("the-phone") as events, ThreadPoolExecutor(1) as executor:
        future = executor.submit(backend.request_secret, "  Sandbox  API key ", "Run the fake consumer")
        card = app.pending()
        assert card == dict(id=card["id"], machine="laptop", thread=THREAD, title="Budget Q1",
                            project="Budget", agent="Codex", label="Sandbox API key",
                            reason="Run the fake consumer", publicKey=card["publicKey"],
                            expiresAt=pytest.approx(time.time() + WAIT, abs=3),
                            identityKey=card["identityKey"], identitySignature=card["identitySignature"])
        assert verify_card(card, card["identityKey"])
        answer = seal(app.phone_key, card)
        route = f"{APP}/{card['id']}/answer"
        assert app.http("POST", route, answer)[1]["state"] == "answered"
        result = future.result(WAIT_TIMEOUT)
        assert set(result) == {"path", "expiresIn"} and result["expiresIn"] == 5
        path = Path(result["path"])
        assert path.is_absolute() and path.read_bytes() == CANARY
        file_acl(path)
        no_leak(app, caplog, capsys, except_file=path)
        queued = []
        while True:
            try:
                queued.append(events.get_nowait())
            except queue.Empty:
                break
        assert queued.count((EVENT, {})) >= 3
        assert all(data == {} for event, data in queued if event == EVENT)
        assert answer["envelope"]["ciphertext"] not in repr(queued)
        assert app.hub.secret_requests.requests[card["id"]].envelope is None
        assert app.http("POST", route, answer) == (409, dict(error="already_resolved", code="already_resolved"))
        assert app.http("GET", APP)[1]["recent"] == [
            dict(label=card["label"], machine="laptop", at=card["expiresAt"] - WAIT, outcome="delivered")]
    wait_until(lambda: not path.parent.exists(), interval=.05)
    no_leak(app, caplog, capsys)


def test_disabled_settings_allowlists_and_device_selection(app, capsys, caplog):
    assert app.http("GET", SETTINGS) == (200, DEFAULTS)
    with pytest.raises(mcp_server.ToolError) as error:
        app.backend().request_secret("Fixture", "Test a disabled tool")
    assert error.value.code == "not_enabled"
    assert app.http("GET", APP) == (200, {"pending": [], "recent": []})
    assert app.http("GET", SETTINGS, token=DESKTOP)[0] == 403
    assert app.http("POST", SETTINGS, {"secret_requests": True}, token=LAPTOP)[0] == 401
    assert app.enable(allow_machines=["laptop"], allow_projects=["Budget"])["answer_device"] == "the-phone"
    assert app.http("POST", RELAY, raw_request(), OTHER)[0] == 403
    assert app.http("POST", RELAY, raw_request(project="Other"), LAPTOP)[0] == 403
    assert app.http("POST", SETTINGS, {"file_lifetime": True})[0] == 400
    assert app.http("POST", SETTINGS, {"file_lifetime": 4})[0] == 400
    body = raw_request()
    key = create(app, body)
    assert app.http("GET", APP, token=TABLET)[1] == {"pending": [], "recent": []}
    assert app.http("POST", f"{APP}/{key}/deny", {}, token=TABLET)[0] == 404
    assert app.http("POST", SETTINGS, {"secret_requests": True}, token=TABLET)[0] == 403
    assert app.enable(answer_device="the-tablet")["answer_device"] == "the-tablet"
    assert app.http("POST", f"{RELAY}/{key}/claim", proof(body), LAPTOP)[1]["state"] == "cancelled"
    assert app.http("POST", SETTINGS, {"secret_requests": False}, token=TABLET)[1]["secret_requests"] is False
    assert app.http("POST", RELAY, raw_request(1), LAPTOP)[1]["code"] == "not_enabled"
    no_leak(app, caplog, capsys)


def test_answer_requires_device_auth_and_one_atomic_claim(app, capsys, caplog):
    app.enable()
    body = raw_request()
    key = create(app, body)
    card = app.pending()
    answer = seal(app.phone_key, card)
    route = f"{APP}/{key}/answer"
    for data, token, status, code in (
        (dict(envelope=answer["envelope"], deviceAuthenticated=True), PHONE, 409, "authentication_required"),
        (dict(answer, signature="wrong"), PHONE, 409, "authentication_required"),
        ({"secret": CANARY.decode()}, PHONE, 400, "invalid_input"),
        (dict(answer, envelope={"enc": CANARY.decode(), "ciphertext": "bad"}), PHONE, 400, "invalid_input"),
        (answer, TABLET, 404, "not_found"),
    ):
        assert app.http("POST", route, data, token) == (status, {"error": code, "code": code})
    with ThreadPoolExecutor(2) as executor:
        answers = [executor.submit(app.http, "POST", route, answer) for _ in range(2)]
        assert sorted(f.result()[0] for f in answers) == [200, 409]
    claim = f"{RELAY}/{key}/claim"
    assert app.http("POST", claim, proof(body), OTHER)[0] == 404
    assert app.http("POST", claim, dict(proof(body), thread=THREAD), LAPTOP)[0] == 404
    assert app.http("POST", claim, dict(proof(body), claimToken="b" * 64), LAPTOP)[0] == 404
    assert app.http("POST", claim, proof(body), PHONE)[0] == 401
    with ThreadPoolExecutor(2) as executor:
        claims = [executor.submit(app.http, "POST", claim, proof(body), LAPTOP) for _ in range(2)]
        results = sorted([f.result() for f in claims])
    assert results == [(200, dict(id=key, state="delivered", envelope=answer["envelope"],
                                 signature=answer["signature"], fileLifetime=30)),
                       (409, dict(error="already_resolved", code="already_resolved"))]
    assert app.http("POST", RELAY, body, LAPTOP)[1]["code"] == "already_resolved"
    assert app.http("POST", RELAY, dict(raw_request(1), machine="second"), LAPTOP)[0] == 400
    no_leak(app, caplog, capsys)


@pytest.mark.parametrize("outcome", ["deny", "expiry", "restart", "cancel", "wrong_context", "invalid_utf8"])
def test_mcp_failure_paths_do_not_leak(app, capsys, caplog, outcome):
    app.enable()
    cancel = threading.Event()
    expected = {"deny": "denied", "expiry": "expired", "restart": "expired", "cancel": "cancelled",
                "wrong_context": "unavailable", "invalid_utf8": "unavailable"}[outcome]
    with ThreadPoolExecutor(1) as executor:
        future = executor.submit(app.backend().request_secret, "Test API key", "Test agent behavior", cancel=cancel)
        card = app.pending()
        if outcome == "deny":
            assert app.http("POST", f"{APP}/{card['id']}/deny", {})[0] == 200
        elif outcome == "expiry":
            app.clock.value += WAIT
            assert app.http("POST", f"{APP}/{card['id']}/answer", seal(app.phone_key, card))[0] == 410
        elif outcome == "restart":
            app.hub.secret_requests = SecretRequests(app.hub.root, app.hub.emit, clock=app.clock, timers=False)
            fixture_owner(app.hub.secret_requests, app.phone_key, "the-phone")
            assert app.http("POST", f"{APP}/{card['id']}/answer", seal(app.phone_key, card))[0] == 404
            assert app.http("GET", APP)[1]["pending"] == []
            assert create(app, raw_request()) != card["id"]
        elif outcome == "cancel":
            cancel.set()
        else:
            override = "mcp:" + "0" * 32 if outcome == "wrong_context" else None
            plaintext = CANARY + b"\xff" if outcome == "invalid_utf8" else CANARY
            assert app.http("POST", f"{APP}/{card['id']}/answer", seal(
                app.phone_key, card, plaintext, override_thread=override))[0] == 200
        with pytest.raises(mcp_server.ToolError) as error:
            future.result(WAIT_TIMEOUT)
        assert error.value.code == expected
        assert CANARY not in "".join(traceback.format_exception(error.value)).encode()
        assert not list(app.root.glob("hearwire-secret-*"))
    no_leak(app, caplog, capsys)


def test_ciphertext_is_dropped_at_deadline_and_on_device_revocation(app, caplog, capsys):
    app.enable()
    body = raw_request()
    key = create(app, body)
    assert app.http("POST", f"{APP}/{key}/answer", seal(app.phone_key, app.pending()))[0] == 200
    app.clock.value += ANSWER_TTL
    assert app.http("POST", f"{RELAY}/{key}/claim", proof(body), LAPTOP)[1]["state"] == "expired"
    assert app.hub.secret_requests.requests[key].envelope is None
    body = raw_request(1)
    key = create(app, body)
    assert app.http("POST", f"{APP}/{key}/answer", seal(app.phone_key, app.pending()))[0] == 200
    path = app.hub.root / "tokens.json"
    registry = hub_store.token_registry(path)
    del registry[digest(PHONE)]
    hub_store.write(path, json.dumps(registry))
    assert app.http("POST", f"{RELAY}/{key}/claim", proof(body), LAPTOP)[1]["state"] == "cancelled"
    assert app.http("POST", RELAY, raw_request(2), LAPTOP)[1]["code"] == "no_answer_device"
    no_leak(app, caplog, capsys)


def test_expiry_timer_discards_ciphertext_without_polling(app, monkeypatch):
    monkeypatch.setattr("secret_requests.ANSWER_TTL", 0.06)
    app.hub.secret_requests = SecretRequests(app.hub.root, app.hub.emit)
    app.enable()
    key = create(app, raw_request())
    assert app.http("POST", f"{APP}/{key}/answer", seal(app.phone_key, app.pending()))[0] == 200
    request = app.hub.secret_requests.requests[key]
    wait_until(lambda: request.state == "expired")
    assert request.envelope is None


def test_rolling_rate_limits_bound_floods(app, caplog, capsys):
    app.enable()
    first = raw_request()
    key = create(app, first)
    assert app.http("POST", RELAY, raw_request(1, thread=first["thread"]), LAPTOP)[0] == 429
    assert app.http("POST", f"{RELAY}/{key}/cancel", proof(first), LAPTOP)[1]["state"] == "cancelled"
    second = raw_request(1, thread=first["thread"])
    key = create(app, second)
    assert app.http("POST", f"{RELAY}/{key}/cancel", proof(second), LAPTOP)[0] == 200
    assert app.http("POST", RELAY, raw_request(2, thread=first["thread"]), LAPTOP)[0] == 429
    for index in range(2, 8):
        create(app, raw_request(index))
    for index in range(8, 32):
        assert app.http("POST", RELAY, raw_request(index), LAPTOP)[1]["code"] == "rate_limited"
    assert len(app.hub.secret_requests.requests) == 8
    create(app, raw_request(32), OTHER)
    app.clock.value += WAIT
    create(app, raw_request(33, thread=first["thread"]))
    no_leak(app, caplog, capsys)


@pytest.mark.parametrize("character", ["\x00", "\x1b", "\x7f", "\u202e", "\u2067", "\u200b", "\u034f", "\ufe0f"])
def test_untrusted_display_metadata_rejects_invisible_characters(app, character):
    app.enable()
    for field in ("label", "title", "agent", "reason", "project"):
        status, body = app.http("POST", RELAY, raw_request(**{field: "Pick" + character + "this"}), LAPTOP)
        assert (status, body["code"]) == (400, "invalid_input")
    assert app.http("GET", APP)[1]["pending"] == []


def test_mcp_registration_and_t3_preference(app, monkeypatch):
    from test_mcp_server import Output

    backend = app.backend()
    def tools(names):
        assert ("request_secret" in names) is backend.secret_tool_available

    rd, wr = os.pipe()
    output = Output()
    with os.fdopen(rd, "rb") as reader, os.fdopen(wr, "wb", buffering=0) as writer:
        worker = threading.Thread(target=mcp_server.serve, args=(backend, reader, output), daemon=True)
        worker.start()

        def send(method, request_id=None, **params):
            frame = dict(jsonrpc="2.0", method=method, params=params)
            if request_id is not None:
                frame["id"] = request_id
            writer.write(json.dumps(frame).encode() + b"\n")

        def receive():
            return output.messages.get(timeout=WAIT_TIMEOUT)["result"]

        try:
            send("initialize", 1, protocolVersion=mcp_server.VERSIONS[0])
            receive()
            send("notifications/initialized")
            send("tools/list", 2)
            tools([t["name"] for t in receive()["tools"]])
            send("tools/call", 3, name="request_secret", arguments=dict(label="Test key", reason="Use it"))
            result = receive()
            assert result["isError"] and result["structuredContent"] == {"code": "not_enabled"}
            monkeypatch.setenv("T3CODE_THREAD_ID", "fake-t3-thread")
            send("tools/list", 4)
            tools([t["name"] for t in receive()["tools"]])
            send("tools/call", 5, name="request_secret", arguments=dict(label="Test key", reason="Use it"))
            assert receive()["structuredContent"] == {"code": "unsupported_runtime"}
        finally:
            writer.close()
            worker.join(WAIT_TIMEOUT)

def test_orphan_sweep_honors_configured_expiry_and_leaves_unrelated_paths(tmp_path, monkeypatch):
    import secret_file

    now = time.time()
    monkeypatch.setattr(secret_file.time, "time", lambda: now)
    old = secret_file._directory(tmp_path, 5)
    active = secret_file._directory(tmp_path, 30)
    for directory in (old, active):
        with secret_file._open(directory / "value") as file:
            file.write(CANARY)
    unrelated = tmp_path / "hearwire-secret-unrelated"
    unrelated.mkdir()
    monkeypatch.setattr(secret_file.time, "time", lambda: now + 6)
    secret_file._sweep(tmp_path)
    assert not old.exists()
    assert active.exists() and unrelated.exists()
    secret_file._sweep(tmp_path)
    assert active.exists()
    monkeypatch.setattr(secret_file.time, "time", lambda: now + 31)
    secret_file._sweep(tmp_path)
    assert not active.exists()
    assert not any(CANARY in path.read_bytes() for path in tmp_path.rglob("*") if path.is_file())


def test_machine_fingerprint_persists_and_identity_is_bound_to_origin(tmp_path):
    from secret_identity import fingerprint, load

    path = tmp_path / "identity.json"
    first = enroll(path, "laptop").public_key().public_bytes_raw()
    assert enroll(path, "laptop").public_key().public_bytes_raw() == first
    origin, identity = load(path)
    assert origin == "laptop"
    assert fingerprint(first) == fingerprint(identity.public_key().public_bytes_raw())
    assert len(fingerprint(first).split("-")) == 6
    with pytest.raises(ValueError, match="another name"):
        enroll(path, "other")

def test_lockdown_requires_complete_forced_command_inventory(tmp_path):
    from relay_lockdown import authorized_line
    from secret_lockdown import restricted_lines

    key = "ssh-ed25519 " + base64.b64encode(
        b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + b"k" * 32).decode("ascii")
    restricted = authorized_line(tmp_path, "laptop", key)
    assert restricted_lines(tmp_path, (restricted + "\n").encode(), {"laptop"})
    assert not restricted_lines(tmp_path, (restricted + "\n").encode(), {"laptop", "other"})
    assert not restricted_lines(tmp_path, (restricted + "\n" + key + "\n").encode(), {"laptop"})
    assert not restricted_lines(tmp_path, (restricted.replace("restrict,", "") + "\n").encode(), {"laptop"})


def test_real_approval_enroll_and_secret_pin_commands_enable_signed_delivery(app, monkeypatch, capsys):
    import sys
    from types import SimpleNamespace

    import approvals
    import hearwire
    from secret_file import discard

    monkeypatch.setattr(hearwire, "routing", SimpleNamespace(
        directory="hub", host="", error="", settings={"hub_serve": True}, default_device=lambda: "hub",
    ))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(os, "umask", lambda _: 0)
    monkeypatch.setattr(SecretRequests, "lockdown", lambda self, *, recent=False: True)
    def command(*args):
        monkeypatch.setattr(sys, "argv", ["hearwire", *map(str, args)])
        return hearwire.main()

    export = app.root / "phone-public.txt"
    export.write_text(phone_public_key(app.phone_key), encoding="ascii")
    assert command("approvals", "enroll", "--device", "the-phone", "--public-key-file", export) == 0
    assert approvals.enrollment(app.hub.root)[0]["device"] == "the-phone"
    assert not (app.hub.root / "approvals.json").exists()
    assert command("secrets", "configure", "--enable", "--device", "the-phone", "--file-lifetime", 5) == 0
    assert command("secrets", "fingerprint", "--machine", "laptop") == 0
    capsys.readouterr()
    assert command("secrets", "device-fingerprint", "--public-key-file", export) == 0
    known = capsys.readouterr().out.strip()
    assert command("secrets", "pin-device", "--public-key-file", export, "--fingerprint", "wrong") == 1
    assert not (app.root / ".hearwire" / DEVICE_PIN).exists()
    assert command("secrets", "pin-device", "--public-key-file", export, "--fingerprint", known) == 0

    backend = app.backend(identity_path=app.root / ".hearwire" / FILENAME)
    with ThreadPoolExecutor(1) as executor:
        future = executor.submit(backend.request_secret, "Test key", "Test CLI enrollment")
        card = app.pending()
        assert app.http("POST", f"{APP}/{card['id']}/answer", seal(app.phone_key, card))[0] == 200
        result = future.result(WAIT_TIMEOUT)
        path = Path(result["path"])
        try:
            assert result["expiresIn"] == 5 and path.is_absolute()
            assert path.read_bytes() == CANARY
            file_acl(path)
        finally:
            discard(path)

def test_secret_cards_require_current_ascii_relay_enrollment(app):
    app.enable()
    service = app.hub.secret_requests
    body = raw_request()
    with pytest.raises(SecretError, match="forbidden"):
        service.challenge("unregistered", proof(body))
    registry_path = app.hub.root / "rich-relays.json"
    registry = hub_store.token_registry(registry_path)
    registry[digest(OTHER)] = dict(origin="l\u0430ptop")
    hub_store.write(registry_path, json.dumps(registry))
    with pytest.raises(SecretError, match="forbidden"):
        service.challenge("l\u0430ptop", proof(body))
    key = create(app, body)
    assert app.pending()["id"] == key
    challenge = service.challenge("laptop", proof(raw_request(1)))
    del registry[digest(LAPTOP)]
    hub_store.write(registry_path, json.dumps(registry))
    with pytest.raises(SecretError, match="forbidden"):
        service.create("laptop", sign_card(app.machine_key, dict(challenge, **raw_request(1))))
    assert app.http("GET", APP)[1]["pending"] == []


def test_secret_fingerprint_qr_binds_machine_and_fingerprint(tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace

    import qrcode
    from secret_identity import cli

    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    payloads = []
    monkeypatch.setattr(qrcode, "QRCode", lambda: SimpleNamespace(
        add_data=lambda payload: payloads.append(json.loads(payload)),
        print_ascii=lambda *, tty: None,
    ))
    routing = SimpleNamespace(host="relay", device="test-laptop", error="")
    assert cli(["fingerprint", "--qr"], routing) == 0
    code = capsys.readouterr().out.strip()
    assert payloads == [dict(type="hearwire-secret-fingerprint-v1", machine="test-laptop", fingerprint=code)]
    assert len(code.split("-")) == 6
    assert cli(["fingerprint"], routing) == 0
    assert capsys.readouterr().out.strip() == code
