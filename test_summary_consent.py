"""Summary consent, loopback transport and hook storage regressions (isolated fixtures)."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import threading
import time

import pytest
from suite_support import WAIT_TIMEOUT

import hook_storage
import policy_hub
import summary_backend as backend
from hook.test_speak import sp


@pytest.mark.parametrize("settings,source,allowed", [
    ({}, "claude", False), ({"summary": "other"}, "claude", False),
    ({"summary": "off"}, "claude", False), ({"summary": "cloud"}, "claude", True),
    ({"summary": "cloud"}, "claudeAgent", True), ({"summary": "cloud"}, "local", False),
    ({"summary": "cloud"}, None, False), ({"summary": "cloud"}, "codex", False),
    ({"summary": "cloud", "summary_cross_vendor": "true"}, "codex", False),
    ({"summary": "cloud", "summary_cross_vendor": True}, "codex", True),
    ({"summary": "claude"}, "codex", True),
])
def test_hook_consent(sp, tmp_path, monkeypatch, settings, source, allowed):
    monkeypatch.setattr(sp.routing, "settings", settings)
    payload = tmp_path / "summary.json"
    monkeypatch.setenv("HEARWIRE_PHONE_SUMMARY", str(payload))
    sp._spawn_summarizer("m", "head", "rest", who={"source": source})
    assert payload.exists() == allowed
    if allowed:
        calls = []
        monkeypatch.setattr(backend.subprocess, "run", lambda *a, **kw: calls.append(kw["input"]))
        sp.summarize(str(payload))
        assert len(calls) == 1


def test_revoked_payload_rechecked(sp, tmp_path, monkeypatch):
    payload = tmp_path / "payload.json"
    payload.write_text(json.dumps(dict(head="h", rest="r", message_id="m", who={"source": "codex"})))
    monkeypatch.setattr(sp.routing, "settings", {"summary": "cloud"})
    monkeypatch.setattr(sp, "request_summary", lambda *a, **kw: pytest.fail("sent after revocation"))
    sp.summarize(str(payload))
    assert not payload.exists()


def test_digest_checks_every_source(monkeypatch):
    from hook import speak
    events = [{"_source": s, "hook_event_name": "Stop", "last_assistant_message": s}
              for s in ("claude", "local")]
    calls = []
    monkeypatch.setattr(speak, "request_summary", lambda *a, **kw: calls.append(a) or "done")
    policy_hub.digest_text(events, {"summary": "cloud"})
    assert not calls
    policy_hub.digest_text(events[:1], {"summary": "cloud"})
    assert len(calls) == 1


@contextmanager
def endpoint(redirect=None):
    hits = []
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            hits.append(self.path)
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(302 if redirect else 200)
            if redirect:
                self.send_header("Location", redirect)
            self.end_headers()
            self.wfile.write(b'{"choices":[{"message":{"content":"result"}}]}')

        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", hits
        finally:
            server.shutdown()
            thread.join()


def test_local_skips_proxy_and_rejects_redirect(monkeypatch):
    with endpoint() as (proxy, proxy_hits), endpoint(proxy) as (redirect, redirect_hits), endpoint() as (url, hits):
        monkeypatch.setenv("http_proxy", proxy)
        monkeypatch.setenv("no_proxy", "")
        def run(target):
            settings = dict(summary="local", summary_url=target, summary_model="local-model")
            return backend.summarize("private", "local", settings, model="", timeout=WAIT_TIMEOUT, log=lambda _: None)
        assert run(url) == "result"
        assert run(redirect) == ""
        assert hits == redirect_hits == ["/chat/completions"]
        assert not proxy_hits


@pytest.mark.parametrize("url", ["http://192.0.2.1/v1", "http://example.invalid/v1",
                                 "file:///private", "http://127.0.0.1@external.invalid",
                                 "http://external@127.0.0.1", "http://[::1%25eth0]"])
def test_local_rejects_invalid_before_io(monkeypatch, url):
    monkeypatch.setattr(backend, "local_request", lambda *a, **kw: pytest.fail("attempted I/O"))
    assert not backend.summarize("private", "local", {"summary": "local", "summary_url": url},
                                 model="", timeout=1, log=lambda _: None)


def test_defer_prunes_old_payloads(sp, monkeypatch):
    monkeypatch.setattr(sp, "FORWARD_HOST", "test")
    monkeypatch.delenv("HEARWIRE_FROM_RELAY", raising=False)
    monkeypatch.delenv(sp.DEFER_ENV, raising=False)
    state = Path(sp.STATE)
    state.mkdir()
    old = state / "evt-old.json"
    old.write_text("private")
    os.utime(old, (1, 1))
    assert sp.defer({"new": True}, "script")
    assert not old.exists()
    assert len(list(state.glob("evt-*.json"))) == 1


@pytest.mark.parametrize("directory", ["NAMES_DIR", "MUTE_DIR"])
def test_metadata_retention(sp, monkeypatch, directory):
    folder = Path(getattr(sp, directory))
    folder.mkdir()
    for key, age in (("old", 181 * 86400), ("older", 3600), ("new", 1)):
        path = folder / key
        path.touch()
        when = time.time() - age
        os.utime(path, (when, when))
    monkeypatch.setattr(hook_storage, "METADATA_LIMIT", 1)
    hook_storage.prune_metadata(folder)
    assert [p.name for p in folder.iterdir()] == ["new"]


def test_atomic_failure_cleans_reply_fragment(tmp_path, monkeypatch):
    path = tmp_path / "saved.json"
    path.write_text("previous")
    def fail(*args):
        raise OSError("disk error")
    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError), hook_storage.atomic_writer(path) as f:
        f.write("private")
    assert list(tmp_path.iterdir()) == [path]
    assert path.read_text() == "previous"


def test_new_app_selection_saves_scoped_consent(tmp_path, monkeypatch):
    import talkback
    config = tmp_path / "config.local.json"
    config.write_text('{"device": "desk", "summary": "claude"}')
    monkeypatch.setattr(talkback, "CONFIG", config)
    assert talkback.apply_summary({"mode": "claude"}) == (True, {"mode": "cloud", "model": None})
    assert json.loads(config.read_text()) == {"device": "desk", "summary": "cloud"}


def test_relay_preserves_source_for_cloud_consent(sp, monkeypatch):
    from hook import remote_relay
    monkeypatch.setenv("HEARWIRE_FROM_RELAY", "1")
    now = time.time()
    for source in ("local", "gemini", "claude", None):
        event = dict(hook_event_name="Stop", _spooled_at=now)
        if source:
            event["_source"] = source
        script, payload = remote_relay.decide("test " + json.dumps(event), now, me="test")
        assert script == remote_relay.SPEAK
        assert backend.permitted({"summary": "cloud"}, sp._event_source(payload)) == (source == "claude")
