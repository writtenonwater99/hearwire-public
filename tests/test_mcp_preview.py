from email.message import Message
from io import BytesIO
import json
from unittest.mock import MagicMock

import pytest

import mcp_preview as preview


ORIGIN = "https://preview.owner.ts.net:45000"
HOST = ("Host", "preview.owner.ts.net:45000")
BINDING = ("hub", "thread-a")


def lease(clock=lambda: 0, **kwargs):
    config = dict(approved_ports=[5173], origin=ORIGIN, control_origin="https://hub.owner.ts.net",
                  binding=BINDING, clock=clock)
    config.update(kwargs)
    return preview.TextPreviewLease("http://localhost:5173/readme", **config)


def exchange(instance):
    ticket = instance.open(BINDING)["ticket"]
    auth = ("Authorization", "Preview " + ticket)
    status, headers, body = instance.handle(ORIGIN, "POST", "/.hearwire/open", [HOST, auth])
    assert status == 204 and body == b""
    cookie, flags = headers["Set-Cookie"].split("; ", 1)
    assert flags == "Secure; HttpOnly; SameSite=Strict; Path=/"
    return auth, ("Cookie", cookie)


@pytest.mark.parametrize("url", [
    "http://localhost:11434/x", "http://localhost:3790", "http://localhost:22",
    "http://localhost:43000", "http://127.1:5173", "http://localhost.:5173",
    "http://127.0.0.1:5173@a.test/x", "http://127.0.0.1:5173//else",
    "http://localhost:5173/%2F", "http://localhost:5173/a/../b",
    "http://localhost:5173/.hearwire/open", "http://localhost:5173/?token=x",
    "http://localhost:5173/#secret", " http://localhost:5173", "https://localhost:5173",
    "https://169.254.1.1", "https://[::ffff:127.0.0.1]", "https://100.64.0.1",
    "https://example.com\\x", "https://example.local", "https://2130706433",
    "https://0x7f000001", "https://example.com:444", "https://example.com/%0a",
])
def test_reject_ambiguous_or_unapproved(url):
    with pytest.raises(preview.PreviewError):
        preview.classify_url(url, approved_ports=[5173, 22, 3790, 11434],
                             allow_external=True, external_hosts=["example.com", "example.local"])


def test_admission_requires_owner_policy(monkeypatch):
    monkeypatch.setattr(preview.socket, "getaddrinfo", lambda *a: pytest.fail("DNS lookup"))
    for host, pinned in [("localhost", "127.0.0.1"), ("127.0.0.1", "127.0.0.1"), ("[::1]", "::1")]:
        url = f"http://{host}:5173/file"
        assert preview.classify_url(url, approved_ports=[5173]) == {
            "kind": "local", "host": pinned, "port": 5173, "path": "/file"}
        with pytest.raises(preview.PreviewError):
            preview.classify_url(url)
    url = "https://example.com/demo"
    with pytest.raises(preview.PreviewError):
        preview.classify_url(url, external_hosts=["example.com"])
    with pytest.raises(preview.PreviewError):
        preview.classify_url(url, allow_external=True)
    assert preview.classify_url(url, allow_external=True, external_hosts=["example.com"]) == {
        "kind": "external", "url": url}
    assert preview.classify_url("https://8.8.8.8", allow_external=True)["kind"] == "external"


@pytest.mark.parametrize("config", [
    {"origin": "http://preview.owner.ts.net:44000"}, {"origin": "https://public.example:44000"},
    {"control_origin": "https://preview.owner.ts.net:443"},
    {"control_origin": "http://other.ts.net:5173"}, {"origin": "https://preview.owner.ts.net"},
])
def test_separate_configured_origin(config):
    with pytest.raises(preview.PreviewError):
        lease(**config)


def test_binding_replay_and_request_boundary(monkeypatch):
    first, second = lease(), lease()
    with pytest.raises(preview.PreviewError):
        first.open(("hub", "different-thread"))
    auth, cookie = exchange(first)
    for instance, origin, method, path, headers in [
        (first, ORIGIN, "POST", "/.hearwire/open", [HOST, auth]),
        (first, ORIGIN, "GET", "/readme", [HOST, auth]),
        (second, ORIGIN, "GET", "/readme", [HOST, cookie]),
        (first, "http://hub", "GET", "/readme", [HOST, cookie]),
        (first, ORIGIN, "POST", "/readme", [HOST, cookie]),
        (first, ORIGIN, "GET", "/other", [HOST, cookie]),
        (first, ORIGIN, "GET", "/readme", [HOST, cookie, HOST]),
        (first, ORIGIN, "GET", "/readme", [HOST, cookie, ("Origin", "https://other")]),
        (first, ORIGIN, "GET", "/readme", [HOST, cookie, ("Upgrade", "websocket")]),
        (first, ORIGIN, "GET", "/readme", [HOST, cookie, ("Service-Worker", "script")]),
    ]:
        with pytest.raises(preview.PreviewError):
            instance.handle(origin, method, path, headers)
    read = MagicMock(return_value="<script>")
    monkeypatch.setattr(preview, "_read_text", read)
    status, fields, body = first.handle(ORIGIN, "GET", "/readme", [HOST, cookie, ("X-Foo", "bar")])
    assert status == 200 and fields["Content-Type"] == "application/json"
    assert json.loads(body) == {"text": "<script>"}
    read.assert_called_once_with("127.0.0.1", 5173, "/readme")
    first.close()
    with pytest.raises(preview.PreviewError, match="gone"):
        first.handle(ORIGIN, "GET", "/readme", [HOST, cookie])


def test_deadlines():
    now = [0]
    item = lease(lambda: now[0])
    ticket = item.open(BINDING)["ticket"]
    now[0] = 20
    with pytest.raises(preview.PreviewError):
        item.exchange(ORIGIN, ticket)
    now[0] = 600
    with pytest.raises(preview.PreviewError, match="gone"):
        item.open(BINDING)
    item = lease(lambda: now[0])
    for now[0] in range(1100, 4200, 500):
        item.open(BINDING)
    now[0] = 4200
    with pytest.raises(preview.PreviewError, match="gone"):
        item.open(BINDING)


@pytest.mark.parametrize("status,typ,length,extra,ok", [
    (200, "text/plain", "4", {}, True), (302, "text/plain", "4", {"Location": "/"}, False),
    (200, "text/html", "4", {}, False), (200, "text/plain", "65537", {}, False),
    (200, "text/plain", "5", {}, False), (200, "text/plain", "4", {"Transfer-Encoding": "chunked"}, False),
])
def test_bounded_upstream(monkeypatch, status, typ, length, extra, ok):
    factory = MagicMock()
    monkeypatch.setattr(preview.http.client, "HTTPConnection", factory)
    response = factory.return_value.getresponse.return_value.__enter__.return_value
    response.status = status
    response.headers = Message()
    for k, v in {"Content-Type": typ, "Content-Length": length, **extra}.items():
        response.headers[k] = v
    response.getheader.side_effect = response.headers.get
    response.read.side_effect = BytesIO(b"text").read
    if ok:
        assert preview._read_text("127.0.0.1", 5173, "/x") == "text"
    else:
        with pytest.raises(preview.PreviewError):
            preview._read_text("127.0.0.1", 5173, "/x")
    factory.return_value.close.assert_called_once()
