import io
import json
import os
import sys
import threading
import time
from unittest.mock import Mock

import pytest

from desktop.windows import backend


@pytest.mark.parametrize("listing", [{}, {"projects": [{}], "issues": []},
                                     {"projects": [{"threads": [{"origin": "desk"}]}], "issues": []}])
def test_attention_inbox_rejects_malformed_listing(listing):
    client = backend.RemoteBackend(None, "fixture")
    client._json = Mock(return_value=listing)
    with pytest.raises(backend.BackendError, match="inbox listing"):
        client.attention_threads()


def test_changed_question_options_require_a_new_review():
    client = backend.RemoteBackend(None, "fixture")
    reviewed = dict(id="card-a", origin="desk", thread="t-a", question="Which target?",
                    options=["First", "Second"])
    current = dict(type="ask", question=reviewed["question"], options=["Second", "First"])
    client._json = Mock(return_value=dict(id="card-a", origin="desk", thread="t-a",
                                          state="pending", message=dict(id="card-a", content=[current])))
    with pytest.raises(backend.BackendError, match="question changed"):
        client.answer_question(reviewed, 0, "fixture-answer")
    client._json.assert_called_once_with("/v1/cards/card-a", acknowledgement=True)


def test_settings_and_separate_token(tmp_path, monkeypatch):
    path = tmp_path / "tray" / "settings.json"
    assert backend.load_settings(path) == {}
    assert backend.load_token(path) == ""
    backend.save_settings(path, {"token": "sample-secret", "mode": "local"})
    assert json.loads(path.read_bytes()) == {"mode": "local"}
    transforms = []

    def fake(data, encrypt):
        transforms.append(encrypt)
        return b"protected" if encrypt else b"sample-secret"

    monkeypatch.setattr(backend, "_dpapi", fake)
    backend.save_token(path, "sample-secret", url="https://hub.test")
    assert all(b"sample-secret" not in p.read_bytes() for p in path.parent.iterdir())
    backend.save_settings(path, {"mode": "remote", "url": "https://hub.test"})
    clear = backend.TOKEN_V2 + json.dumps({"url": "https://hub.test", "token": "sample-secret"})
    monkeypatch.setattr(backend, "_dpapi", lambda data, encrypt: transforms.append(encrypt) or clear.encode())
    assert backend.load_token(path) == "sample-secret"
    assert transforms == [True, False]
    backend.save_token(path, "")
    assert backend.load_token(path) == ""


@pytest.mark.skipif(sys.platform != "win32", reason="Windows current-user DPAPI")
def test_dpapi_round_trip(tmp_path):
    path = tmp_path / "tray.json"
    backend.save_settings(path, {"mode": "remote", "url": "https://hub.test"})
    backend.save_token(path, "test-only", url="https://hub.test")
    assert backend.load_token(path) == "test-only"


@pytest.mark.parametrize(("mode", "url"), [
    ("local", "https://hub.test"), ("remote", "http://hub.test"),
    ("remote", "https://user:secret@hub.test"), ("remote", "https://hub.test/?token=secret"),
    ("remote", "file:///settings"), ("local", "http://localhost.attacker.test"),
])
def test_url_validation(tmp_path, mode, url):
    with pytest.raises(backend.BackendError) as err:
        backend.make_backend(dict(mode=mode, url=url), "sample", "pc", tmp_path)
    assert "secret" not in str(err.value)


def test_local_controls_and_live_threads(tmp_path, monkeypatch):
    store = backend.store
    store.initialize(tmp_path)
    store.register(tmp_path, "pc", "Laptop", "windows", "laptop", "ssh")
    db = backend.make_backend({}, "", "pc", tmp_path)
    assert db.speaker("pc")["speaker"] == "pc"
    assert db.mute(True)["muted"]
    assert not db.mute(False)["muted"]
    db.listening(True)
    db.listening(False)
    db.skip()
    events = [json.loads(s) for s in (tmp_path / "events.jsonl").read_text().splitlines()]
    assert [(e["control"], e.get("on")) for e in events[-3:]] == [
        ("hold", True), ("hold", False), ("skip", None)]
    live = dict(origin="pc", thread="t:live", t3=True, at=time.time())
    (tmp_path / "sessions.jsonl").write_text("\n".join([
        json.dumps(live), json.dumps(dict(live, thread="old", at=0))]))
    card, = db.sessions()
    assert card["thread"] == "t:live"
    def send(root, action, payload):
        record = json.loads(payload)
        assert (root, action, record["language"], record["text"]) == (tmp_path, "send", "es", "Hola")
        return {"status": "sent"}

    monkeypatch.setattr(store, "talk", send)
    assert db.tell(card, "Hola", "es")["status"] == "sent"
    with pytest.raises(backend.BackendError, match="pairing"):
        db.utterance(b"wav")
    with pytest.raises(backend.BackendError, match="pairing"):
        list(db.events(threading.Event()))


def test_local_skip_requires_fresh_playing_evidence(tmp_path):
    root = tmp_path / "hub"
    root.mkdir()
    backend.store.initialize(root)
    backend.store.register(root, "pc", "Laptop", "windows", "laptop", "ssh")
    db = backend.LocalBackend(root, "pc", "", "")
    db.speaker_root = tmp_path / "player"
    db.speaker_root.mkdir()
    db.speaker("pc")
    stamp = db.speaker_root / "heartbeat"
    marker = db.speaker_root / "speaking"
    now = time.time()
    stamp.touch()
    os.utime(stamp, times=(now, now))
    assert "speaking" not in db.state()
    marker.touch()
    assert db.state()["speaking"] == {"active": True, "until": stamp.stat().st_mtime + 6}
    assert "speaking" not in db.mute(True)
    db.mute(False)
    os.utime(stamp, times=(now-10, now-10))
    assert "speaking" not in db.state()


def test_keyed_paired_local_send_uses_hub_instead_of_direct_delivery(tmp_path, monkeypatch):
    db = backend.LocalBackend(tmp_path, "pc", "http://127.0.0.1:8912", "fixture")
    write = Mock(return_value={"status": "queued"})
    monkeypatch.setattr(db, "_json", write)
    direct = Mock(side_effect=AssertionError("keyed send must not access the local delivery store"))
    monkeypatch.setattr(db, "_target", direct)
    key = "b" * 32
    target = {"origin": "pc", "thread": "thread", "via": "voice"}
    assert db.tell(target, "Hello", "en", confirmed=True, receipt_key=key) == {"status": "queued"}
    write.assert_called_once_with("/v1/tell", dict(origin="pc", thread="thread", via="voice", text="Hello",
                                                  language="en", confirmed=True), receipt_key=key, delivery=True)
    direct.assert_not_called()


def test_paired_local_output_controls_use_the_same_hub_contract(tmp_path, monkeypatch):
    db = backend.LocalBackend(tmp_path, "pc", "http://127.0.0.1:8912", "fixture")
    state = {"you": "pc", "speaker": "pc", "muted": False}
    write = Mock(side_effect=[state, dict(state, speaker="other"), dict(state, muted=True), {"ok": True}])
    monkeypatch.setattr(db, "_json", write)
    assert db.state() == state
    assert db.speaker("other")["speaker"] == "other"
    assert db.mute(True)["muted"] is True
    assert db.skip() == {"ok": True}
    assert [call.args[0] for call in write.call_args_list] == [
        "/v1/state", "/v1/speaker", "/v1/mute", "/v1/skip"]
    assert not list(tmp_path.iterdir())


class Response(io.BytesIO):
    status = 200

    def getheader(self, name, default=None):
        return "application/json" if name == "Content-Type" else default


@pytest.mark.parametrize(("on", "body", "status", "media", "accepted"), [
    (True, {"ok": True, "holding": True}, 200, "application/json", True),
    (False, {"ok": True, "holding": False}, 200, "application/json; charset=utf-8", True),
    (True, {"ok": True}, 200, "application/json", True),
    (True, {"ok": True, "holding": False}, 200, "application/json", False),
    (True, {"ok": True, "holding": 1}, 200, "application/json", False),
    (True, {"ok": 1, "holding": True}, 200, "application/json", False),
    (True, {"ok": True, "holding": True}, 202, "application/json", False),
    (True, {"ok": True, "holding": True}, 200, "text/html", False),
])
def test_listening_acknowledges_the_hubs_recorded_hold(monkeypatch, on, body, status, media, accepted):
    response = Response(json.dumps(body).encode("ascii"))
    response.status = status
    response.getheader = lambda _name, _default: media
    connection = Mock()
    connection.getresponse.return_value = response
    monkeypatch.setattr(backend.http.client, "HTTPSConnection", Mock(return_value=connection))
    client = backend.RemoteBackend("https://hub.test", "fixture")
    if accepted:
        assert client.listening(on) == body
    else:
        with pytest.raises(backend.BackendError):
            client.listening(on)
    connection.request.assert_called_once_with(
        "POST", "/v1/listening", body=backend.json_body({"on": on}),
        headers={"Authorization": "Bearer fixture", "Content-Type": "application/json"})


@pytest.mark.parametrize(("status", "body", "accepted"), [
    (200, {"ok": True}, True), (200, {"ok": 1}, False), (200, {}, False),
    (200, {"ok": True, "error": "unknown"}, False),
    (202, {"ok": True}, False),
])
def test_skip_requires_documented_reply(monkeypatch, status, body, accepted):
    response = Response(json.dumps(body).encode("ascii"))
    response.status = status
    connection = Mock()
    connection.getresponse.return_value = response
    monkeypatch.setattr(backend.http.client, "HTTPSConnection", Mock(return_value=connection))
    db = backend.RemoteBackend("https://hub.test", "fixture")
    if accepted:
        assert db.skip() == {"ok": True}
    else:
        with pytest.raises(backend.BackendError):
            db.skip()


def test_conflict_is_a_plain_refusal():
    assert backend.RemoteBackend._delivery_response(409, {"error": "conflict", "code": "idempotency_conflict"}) == {
        "status": "refused", "code": "refused"}


def test_remote_requests_and_disconnect(monkeypatch, tmp_path):
    requests = []
    data = Response(b'{"sessions":[]}')
    class Connection:
        sock = None

        def __init__(self, host, port, timeout):
            assert (host, port) == ("hub.test", 8443)

        def connect(self):
            pass

        def request(self, method, path, body, headers):
            requests.append((method, path, body, headers))

        def getresponse(self):
            return data

        def close(self):
            pass

    monkeypatch.setattr(backend.http.client, "HTTPSConnection", Connection)
    db = backend.make_backend({"mode": "remote", "url": "https://hub.test:8443"}, "example", "pc", tmp_path)
    assert db.sessions() == []
    assert requests[-1] == ("GET", "/v1/sessions", None, {"Authorization": "Bearer example"})
    data = Response(b'{"echo":"ok","transcript":"hello","address":"","message":"hello","verdict":"send",'
                    b'"risky":false,"verification":"off","sessions":[],"candidates":[{"origin":"pc","thread":"t:1"}]}')
    key = "a" * 32
    suggestion = db.utterance(b"wave", "t:1", "abc", receipt_key=key)
    assert suggestion["echo"] == "ok"
    assert requests[-1][:3] == ("POST", "/v1/utterance?reply_to=t%3A1&window_id=abc", b"wave")
    assert requests[-1][3]["Content-Type"] == "audio/wav"
    assert requests[-1][3]["Idempotency-Key"] == key
    data = Response(b'{}')
    db.tell(suggestion["candidates"][0], "Hola", "es", receipt_key=key)
    assert json.loads(requests[-1][2]) == dict(origin="pc", thread="t:1", via="voice", text="Hola", language="es")
    assert requests[-1][3]["Idempotency-Key"] == key
    data = Response(b'{"outcome":"queued"}')
    assert db.delivery_receipt(key) == {"outcome": "queued"}
    assert requests[-1] == ("GET", "/v1/delivery-receipts/" + key, None, {"Authorization": "Bearer example"})
    data = Response(b'{"code":"receipts_full"}')
    data.status = 429
    assert db.tell(suggestion["candidates"][0], "Hola", "es", receipt_key=key) == {
        "status": "refused", "code": "receipts_full"}
    data = Response(b'{"code":"receipts_full"}')
    data.status = 429
    assert db.utterance(b"wave", receipt_key=key) == {"status": "refused", "code": "receipts_full"}
    data = Response(b': keepalive\r\nevent: window\r\ndata: {\r\ndata: "id":"w"}\r\n\r\nevent: incomplete')
    assert list(db.events(threading.Event())) == [("window", {"id": "w"})]
    data = Response(b"secret in redirect body: example")
    data.status = 307
    with pytest.raises(backend.BackendError, match="HTTP 307") as err:
        db.claim("w")
    assert requests[-1][1] == "/v1/reply-window/claim"
    assert len(requests) == 8 and "example" not in str(err.value)

@pytest.mark.parametrize("route", ("/v1/state", "/v1/t3/listen", "/v1/t3/digest", "/v1/wake"))
def test_desktop_403_has_the_same_plain_message(monkeypatch, route):
    class Connection:
        def __init__(self, *_args, **_kwargs):
            pass

        def connect(self):
            pass

        def request(self, *_args, **_kwargs):
            pass

        def getresponse(self):
            value = Response(b'{"error":"untrusted"}')
            value.status = 403
            return value

        def close(self):
            pass

    monkeypatch.setattr(backend.http.client, "HTTPSConnection", Connection)
    client = backend.RemoteBackend("https://hub.test", "test-code")
    with pytest.raises(backend.ScopeError) as err:
        client._json(route)
    assert str(err.value) == "This PC is limited to its own machine."

def test_digest_uses_advertised_desktop_routes():
    from unittest.mock import Mock, call

    client = backend.RemoteBackend("https://hub.test", "test-code")
    client._json = Mock(return_value={"t3Remote": {"features": ["listen", "digest", "start"]}})
    assert client.supports_digest("pc")
    client._json.return_value = {}
    assert not client.supports_digest("pc")
    client.digest("pc")
    client._json.return_value = {"ok": True}
    client.digest("pc", speak=True)
    assert client._json.call_args_list == [
        call("/v1/machines/pc/catalog"), call("/v1/machines/pc/catalog"),
        call("/v1/t3/digest?origin=pc"),
        call("/v1/t3/digest", {"origin": "pc", "confirmed": True}, acknowledgement=True),
    ]


@pytest.mark.parametrize("reply", [{}, {"ok": False}, {"ok": 1}])
def test_digest_read_aloud_rejects_empty_ack(reply):
    client = backend.RemoteBackend("https://hub.test", "fixture")
    client._json = Mock(return_value=reply)
    with pytest.raises(backend.BackendError, match="Couldn't confirm"):
        client.digest("pc", speak=True)


def test_needs_you_falls_back_only_on_an_old_hubs_filter_refusal():
    from unittest.mock import call

    client = backend.RemoteBackend("https://hub.test", "fixture")
    listing = {"projects": [], "issues": []}
    client._json = Mock(side_effect=[backend.SettingError(400), listing])
    assert client.attention_threads() == ([], [])
    assert client._json.call_args_list == [
        call("/v1/inbox?needs_you=true&snoozed=false&settled=false", setting=True),
        call("/v1/inbox?status=needs&snoozed=false&settled=false"),
    ]
    client._json = Mock(side_effect=backend.SettingError(403))
    with pytest.raises(backend.ScopeError):
        client.attention_threads()
    client._json.assert_called_once()


@pytest.mark.parametrize(("status", "body", "message"), [
    (200, {"ok": False}, "didn’t confirm"),
    (200, {"ok": 1}, "didn’t confirm"),
    (202, {"ok": True}, "HTTP 202"),
    (409, {"error": "write_refused"}, "refused the photo send"),
    (409, {"code": "photo_unconfirmed"}, "Check the thread before retrying"),
])
def test_photo_requires_a_positive_http_200_acknowledgement(monkeypatch, status, body, message):
    response = Response(json.dumps(body).encode())
    response.status = status
    connection = Mock()
    connection.getresponse.return_value = response
    monkeypatch.setattr(backend.http.client, "HTTPSConnection", Mock(return_value=connection))
    client = backend.RemoteBackend("https://hub.test", "fixture")

    with pytest.raises(backend.BackendError, match=message):
        client.t3_photo("pc", "target", ["encoded"], caption="caption", attempt="retry-id")

    response = Response(b'{"ok": true}')
    connection.getresponse.return_value = response
    assert client.t3_photo("pc", "target", ["encoded"], caption="caption", attempt="retry-id") == {"ok": True}
    assert all(json.loads(request.kwargs["body"])["attempt"] == "retry-id"
               for request in connection.request.call_args_list)


def test_shutdown_interrupts_a_request_before_its_thread_start_timeout():
    from concurrent.futures import ThreadPoolExecutor
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    received, release = threading.Event(), threading.Event()

    class SilentHub(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            received.set()
            release.wait(5)

    with ThreadingHTTPServer(("127.0.0.1", 0), SilentHub) as server, ThreadPoolExecutor() as workers:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        client = backend.RemoteBackend(f"http://127.0.0.1:{server.server_port}", "fixture")
        result = workers.submit(client.start_thread, {})
        try:
            assert received.wait(2)
            client.shutdown()
            with pytest.raises(backend.BackendError):
                result.result(timeout=2)
            with pytest.raises(backend.CancelledRequest):
                client.state()
        finally:
            release.set()
            server.shutdown()


def test_close_voice_detaches_before_an_active_decoder_releases_its_lock():
    from stt import ModelUnavailable, SpeechToText

    client = backend.RemoteBackend(None, "fixture")
    decoder = client._local_voice = SpeechToText()
    decoder._models["en"] = object()
    unloaded, closed = threading.Event(), threading.Event()
    unload = decoder.unload

    def signal_unload():
        unload()
        unloaded.set()

    decoder.unload = signal_unload

    def close():
        client.close_voice()
        closed.set()

    with decoder._lock:
        worker = threading.Thread(target=close, daemon=True)
        worker.start()
        assert closed.wait(1)
        assert client._voice_decoder() is None
        assert decoder._models and not unloaded.is_set()
    worker.join(1)
    assert unloaded.wait(1)
    assert not decoder._models
    with pytest.raises(ModelUnavailable, match="decoder has closed"):
        decoder.transcribe_for_review(())


@pytest.mark.parametrize("invalid", [float("nan"), float("inf"), -float("inf")])
def test_nonfinite_panel_dimensions_are_discarded_when_loading(tmp_path, invalid):
    from desktop.windows.tray import Tray

    path = tmp_path / "tray.json"
    backend.save_settings(path, {"tray_window_size": [invalid, 560]})
    assert "tray_window_size" not in backend.load_settings(path)
    assert Tray._valid_custom_size([408, invalid]) is None
