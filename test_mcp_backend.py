import os
import time
import threading

import pytest

import hub_store
from mcp_backend import Backend, Binding, _read_image
import mcp_inbox
from mcp_server import ToolError
from mcp_transport import Transport


PNG = b"\x89PNG\r\n\x1a\n"


class Stub:
    def __init__(self):
        self.calls = []

    def request(self, method, path, body=None, **headers):
        self.calls.append((method, path, body, headers))
        if path == "assets":
            return {"asset": "example"}
        if path == "cards":
            return {"state": "pending"}
        if path.startswith("cards/") and method == "GET":
            return {"state": "answered", "index": 1}
        return {"queued": True}


def backend(root):
    return Backend(Binding("mcp:" + "a"*32, "Budget", "Cursor", root, time.time()+60,
                           True, ("example.com",), (5173,)), Stub())


def test_image_then_external_link_publish_safe_blocks(tmp_path, monkeypatch):
    b = backend(tmp_path)
    (tmp_path / "image.png").write_bytes(PNG + b"private metadata")
    monkeypatch.setattr("rich_cards.sanitize", lambda data, mime: (PNG, 1, 1))
    image = b.show_image("image.png", invocation_id="img")
    link = b.share_link("https://example.com/receipt", invocation_id="url")
    session, asset, image_call, link_call = b.transport.calls
    assert session[1] == "session"
    assert asset[2:] == (PNG, {"media": "image/png", "thread": b.binding.thread})
    assert image_call[2]["content"] == {"type": "image", "asset": "example"}
    assert image["card"] != link["card"]
    assert link_call[2]["content"]["url"] == "https://example.com/receipt"
    assert str(tmp_path) not in repr(b.transport.calls)


def test_image_rejects_absolute_relative_escape_and_wrong_type(tmp_path):
    root = tmp_path / "artifacts"
    root.mkdir()
    outside = tmp_path / "outside.png"
    outside.write_bytes(PNG)
    (root / "not.png").write_bytes(b"<svg>")
    for value in ("../outside.png", str(outside), "not.png", "NUL", "x.png:stream"):
        with pytest.raises((ValueError, OSError)):
            _read_image(root, value)
    if os.name != "nt":
        (root / "escape.png").symlink_to(outside)
        with pytest.raises((ValueError, OSError)):
            _read_image(root, "escape.png")


def test_ask_ties_speech_receipt_to_card(tmp_path):
    b = backend(tmp_path)
    answer = b.ask("Which one?", ["Red", "Blue"], invocation_id="ask")
    _, publish, receipt, poll = b.transport.calls
    assert answer == {"card": publish[2]["id"], "answer": "Blue", "index": 1}
    assert receipt[2]["card"] == answer["card"]
    assert poll[1] == "cards/" + answer["card"]


def test_cancelled_or_unbound_asks_do_not_publish(tmp_path):
    b = backend(tmp_path)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(ToolError, match="cancelled"):
        b.ask("Which one?", ["Red", "Blue"], cancel=cancel)
    assert [call[1] for call in b.transport.calls] == ["session"]
    with pytest.raises(ToolError) as error:
        Backend().inbox()
    assert error.value.code == "unbound_session"


def test_inbox_isolated_and_batched_for_wire_budget(tmp_path):
    first = mcp_inbox._queue(tmp_path, "machine", "thread", "😀" * 4000, "text")
    second = mcp_inbox._queue(tmp_path, "machine", "thread", "😀" * 4000, "voice")
    assert mcp_inbox.pull(tmp_path, "other", "thread") == {"messages": []}
    assert mcp_inbox.pull(tmp_path, "machine", "other") == {"messages": []}
    assert [m["id"] for m in mcp_inbox.pull(tmp_path, "machine", "thread")["messages"]] == [first]
    assert [m["id"] for m in mcp_inbox.pull(tmp_path, "machine", "thread")["messages"]] == [second]
    assert mcp_inbox.pull(tmp_path, "machine", "thread") == {"messages": []}


def test_playback_meta_only_for_relay(monkeypatch):
    card = "0"*32
    event = dict(_mcp=True, _origin="machine", _thread="mcp:" + card, _mcp_card=card, _reply_line="1" * 32)
    monkeypatch.delenv("HEARWIRE_FROM_RELAY", raising=False)
    assert mcp_inbox.playback_metadata(event) == ({}, {})
    monkeypatch.setenv("HEARWIRE_FROM_RELAY", "1")
    who, receipt = mcp_inbox.playback_metadata(event)
    assert who["session"] == event["_thread"]
    assert receipt["reply_stage"] == "final" and receipt["_mcp_card"] == card
    assert hub_store.GROUP_ID.fullmatch(receipt["reply_line"])


@pytest.mark.parametrize("url", [
    "https://example.com",
    "https://192.168.1.2",
    "http://100.64.0.1",
    "http://localhost",
    "http://127.0.0.1:0",
    "https://owner@machine.tailnet.ts.net",
    "https://machine.tailnet.ts.net/path",
])
def test_transport_rejects_other_destinations(url):
    with pytest.raises(ValueError):
        Transport(url, "a"*43)


def test_tailnet_dns_pin_blocks_public_answers(monkeypatch):
    transport = Transport("https://machine.tailnet.ts.net", "a"*43)
    monkeypatch.setattr("socket.getaddrinfo", lambda *a, **kw: [(None, None, None, "", ("8.8.8.8", 443))])
    with pytest.raises(OSError, match="tailnet"):
        transport._connect(("ignored", 443), 1, None)


def test_owner_creates_a_new_private_binding_per_session(tmp_path):
    import json
    import secrets
    from mcp_backend import create_binding, load

    credentials = tmp_path / "mcp-relay.json"
    if os.name == "nt":
        from windows_acl import create_private_file
        stream = create_private_file(credentials, owner_only=True)
    else:
        stream = os.fdopen(os.open(credentials, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")
    with stream:
        stream.write(json.dumps(dict(url="http://127.0.0.1:3790", token=secrets.token_urlsafe(32))).encode())
    artifacts = (tmp_path / "images").resolve()
    artifacts.mkdir()
    paths = [create_binding("Design review", "codex", artifacts, credentials) for _ in range(2)]
    bindings = [load(path, credentials).binding for path in paths]
    assert bindings[0].thread != bindings[1].thread
    assert all(b.artifacts == artifacts and not b.preview_ports and not b.external_hosts for b in bindings)
    if os.name == "posix":
        assert all(path.stat().st_mode & 0o077 == 0 for path in paths)
    assert all("token" not in json.loads(path.read_bytes()) for path in paths)
    with pytest.raises((OSError, ValueError)):
        create_binding("Design review", "codex", artifacts / "missing", credentials)
