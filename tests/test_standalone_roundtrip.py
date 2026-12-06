"""Phone HTTP routes through an actual bound stdio subprocess with an isolated local hub."""
import base64
from contextlib import contextmanager
from hashlib import sha256
import io
import json
import os
from pathlib import Path
from queue import Queue
import secrets
import subprocess
import sys
from threading import Thread
import time
from urllib.parse import urlencode
import uuid
from unittest.mock import Mock

import pytest

import hub
from mcp_backend import create_binding
from suite_support import WAIT_TIMEOUT, wait_until
from test_delivery_receipts import request, running, token_registry


@contextmanager
def bound_process(binding, home):
    env = dict(os.environ, USERPROFILE=str(home), HOME=str(home))
    command = [sys.executable, str((Path(__file__).resolve().parents[1] / "hearwire.py")), "mcp", "serve", "--binding", str(binding)]
    with subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          text=True, encoding="utf-8") as child:
        replies = Queue()
        def read():
            for line in child.stdout:
                replies.put(json.loads(line))
            replies.put(None)

        reader = Thread(target=read, daemon=True)
        reader.start()

        def send(method, rid=None, **params):
            message = dict(jsonrpc="2.0", method=method, params=params)
            if rid is not None:
                message["id"] = rid
            child.stdin.write(json.dumps(message) + "\n")
            child.stdin.flush()

        def result(rid):
            message = replies.get(timeout=WAIT_TIMEOUT)
            assert message and message["id"] == rid and "error" not in message
            value = message["result"]
            assert not value.get("isError"), value.get("structuredContent")
            return value

        try:
            send("initialize", 1, protocolVersion="2025-06-18", capabilities={},
                 clientInfo={"name": "standalone-wire-test", "version": "1"})
            assert result(1)["protocolVersion"] == "2025-06-18"
            send("notifications/initialized")
            yield send, result
        finally:
            child.stdin.close()
            try:
                child.wait(timeout=WAIT_TIMEOUT)
            except subprocess.TimeoutExpired:
                child.kill()
                raise
            reader.join(WAIT_TIMEOUT)
            assert child.returncode == 0


def credentials_file(path, port, token):
    path.parent.mkdir()
    if os.name == "nt":
        from windows_acl import create_private_file
        stream = create_private_file(path, owner_only=True)
    else:
        stream = os.fdopen(os.open(path, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600), "wb")
    with stream:
        stream.write(json.dumps(dict(url=f"http://127.0.0.1:{port}", token=token)).encode())


def swatches():
    image = pytest.importorskip("PIL.Image")
    colors = [(230, 30, 20), (15, 40, 230)]
    encoded = []
    for color in colors:
        buffer = io.BytesIO()
        image.new("RGB", (24, 24), color).save(buffer, format="JPEG")
        encoded.append(base64.b64encode(buffer.getvalue()).decode())
    return encoded


@pytest.mark.parametrize("scoped", [False, True], ids=["legacy-origin", "conversation-only-origin"])
def test_phone_conversation_through_standalone_process(tmp_path, monkeypatch, scoped):
    image = pytest.importorskip("PIL.Image")
    service = hub.Hub(tmp_path / "spool", render_phone=False, verification=Mock())
    monkeypatch.setattr(hub.device_scope, "settings", lambda: {})
    phone, relay = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    token_registry(service.root, {phone: {"device": "phone", "form": "phone"}})
    hub.store.write(service.root / "rich-relays.json", json.dumps({sha256(relay.encode()).hexdigest(): {"origin": "desk"}}))
    hub.store.write(service.root / "speaker", "phone")
    observed = dict(origin="desk", thread="observed", agent="codex", title="Same title", t3=False, at=time.time())
    hub.store.write(service.root / "sessions.jsonl", json.dumps(observed) + "\n")
    service.changed()
    home = tmp_path / "origin"
    home.mkdir()
    with running(service) as server:
        if scoped:
            import conversation_grants
            credentials = home / ".hearwire" / conversation_grants.LOCAL
            credentials.parent.mkdir()
            conversation_grants.issue(service.root, "desk", f"http://127.0.0.1:{server.server_port}", credentials)
        else:
            credentials = home / ".hearwire" / "mcp-relay.json"
            credentials_file(credentials, server.server_address[1], relay)
        binding, other = [create_binding("Same title", provider, home, credentials, conversation_only=True)
                          for provider in ("codex", "claude")]
        original, second = [json.loads(path.read_bytes())["thread"] for path in (binding, other)]
        target = {"origin": "desk", "thread": original}
        def app(method, path, body=None, key=None):
            return request(server, method, "/v1/" + path, body, token=phone, key=key)

        with bound_process(binding, home) as (send, result), bound_process(other, home) as (send2, result2):
            send("tools/list", 2)
            names = {tool["name"] for tool in result(2)["tools"]}
            assert {"inbox", "ask", "speak", "receive_photo", "share_preview"} <= names
            assert "request_secret" not in names
            wait_until(lambda: {row["thread"] for row in service.live_sessions()} >= {original, second})
            status, _ = app("POST", "tell", dict(target, thread="observed", text="Hello", confirmed=True))
            assert status == 409
            code, queued = app("POST", "tell", dict(target, text="Review these colors", via="text", confirmed=True))
            assert (code, queued.get("status")) == (202, "queued"), queued
            send2("tools/call", 3, name="inbox", arguments={})
            assert result2(3)["structuredContent"]["messages"] == []
            send("tools/call", 3, name="inbox", arguments={})
            message, = result(3)["structuredContent"]["messages"]
            assert message["text"] == "Review these colors"

            send("tools/call", 4, name="receive_photo", arguments={})
            assert result(4)["structuredContent"]["status"] == "waiting"
            batch = dict(target, text="Read both in order", images=swatches(), attempt=str(uuid.uuid4()), confirmed=True)
            key = uuid.uuid4().hex
            assert app("POST", "cards/photo", dict(batch, thread=second))[0] == 409
            status, queued = app("POST", "cards/photo", batch, key)
            assert (status, queued["status"]) == (202, "photo_queued")
            assert app("POST", "cards/photo", batch, key)[1]["replayed"] is True
            send("tools/call", 5, name="receive_photo", arguments={})
            group = result(5)
            assert group["structuredContent"]["caption"] == batch["text"]
            channels = []
            for item in group["content"][1:]:
                assert (item["type"], item["mimeType"]) == ("image", "image/jpeg")
                with image.open(io.BytesIO(base64.b64decode(item["data"], validate=True))) as decoded:
                    rgb = decoded.convert("RGB").getpixel((12, 12))
                    channels.append(rgb.index(max(rgb)))
            assert channels == [0, 2]
            send("tools/call", 6, name="receive_photo", arguments={})
            assert result(6)["structuredContent"]["status"] == "waiting"

            preview = "<button onclick='this.textContent=1'>0</button>"
            send("tools/call", 7, name="share_preview", arguments={"html": preview})
            card_id = result(7)["structuredContent"]["card"]
            status, data = app("GET", "thread?" + urlencode(target))
            assert status == 200
            block, = next(row for row in data["messages"] if row["id"] == card_id)["content"]
            assert base64.b64decode(block["bytes"]).decode() == preview

            send("tools/call", 8, name="ask", arguments={"question": "Choose a color", "options": ["Red", "Blue"]})
            pending = wait_until(lambda: app("GET", "cards?" + urlencode(target))[1]["pending"])
            question, = pending
            answer = dict(target, index=1, requestId=uuid.uuid4().hex)
            answer_path = "cards/" + question["id"] + "/answer"
            assert app("POST", answer_path, dict(answer, thread=second))[0] == 404
            assert app("POST", answer_path, answer)[1]["state"] == "answered"
            assert result(8)["structuredContent"]["answer"] == "Blue"

            send("tools/call", 9, name="speak", arguments={"text": "Blue received"})
            assert result(9)["structuredContent"] == {"queued": True}
            events = [json.loads(line) for line in (service.root / "events.jsonl").read_bytes().splitlines()]
            spoken, = [event for event in events if event["text"] == "Blue received"]
            assert (spoken["_origin"], spoken["_thread"]) == ("desk", original)
            assert app("POST", "mute", {"muted": True})[0] == 200
            send("tools/call", 10, name="speak", arguments={"text": "Muted final reply"})
            assert result(10)["structuredContent"] == {"queued": False}
            assert "Muted final reply" not in (service.root / "events.jsonl").read_text()
        # Reopen the same thread after the actual native-side stdio processes have exited.
        messages = app("GET", "thread?" + urlencode(target))[1]["messages"]
        assert [(m["role"], m["text"]) for m in messages] == [
            ("user", "Review these colors"), ("user", "Read both in order"), ("assistant", None),
            ("assistant", "Choose a color"), ("assistant", "Blue received"), ("assistant", "Muted final reply")]
        assert len({m["id"] for m in messages}) == len(messages)
        assert [m["createdAt"] for m in messages] == sorted(m["createdAt"] for m in messages)
        assert app("GET", "thread?" + urlencode(dict(target, thread=second)))[1]["messages"] == []
        assert app("DELETE", "cards?" + urlencode(target))[0] == 200
        assert app("GET", "thread?" + urlencode(target))[1]["messages"] == []
