"""Security review verification tests.

All tests run strictly in temporary directories and against ephemeral loopback
ports (127.0.0.1:0) with synthetic tokens. No live services, spool directories,
or real credentials are touched.
"""
import hashlib
import io
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import threading
import time

import pytest

import agent_adapters
import catalog
import hook.speak as speak
import hub
import hub_http
import hub_store as store
import mcp_install
import speaker_verification
import stt
import talkback
import voices

from suite_support import WAIT_TIMEOUT


@pytest.fixture
def temp_api(tmp_path):
    """Start a temporary Hub on 127.0.0.1:0 in tmp_path with synthetic tokens."""
    registry = [
        dict(id="hub", name="Home Hub", aliases=["main"], platform="linux", form="server", transport="local"),
        dict(id="laptop", name="Windows laptop", aliases=["windows"], platform="windows", form="laptop", transport="ssh"),
        dict(id="phone", name="iPhone", aliases=["iphone"], platform="ios", form="phone", transport="https"),
        dict(id="ipad", name="iPad", aliases=["tablet"], platform="ios", form="tablet", transport="https"),
    ]
    store.write(tmp_path / "devices.json", json.dumps(registry))
    service = hub.Hub(tmp_path, verification=speaker_verification.SpeakerVerification(tmp_path))
    tokens = {
        hashlib.sha256(b"tok_phone").hexdigest(): {"name": "Phone", "device": "phone"},
        hashlib.sha256(b"tok_ipad").hexdigest(): {"name": "iPad", "device": "ipad"},
        hashlib.sha256(b"tok_laptop").hexdigest(): {"name": "Laptop", "device": "laptop", "form": "laptop"},
    }
    store.write(tmp_path / "tokens.json", json.dumps(tokens))
    with hub.HubServer(("127.0.0.1", 0), hub.Handler) as server:
        server.hub = service
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def request(method, route, data=None, token="tok_phone"):
            conn = HTTPConnection(*server.server_address, timeout=WAIT_TIMEOUT)
            headers = {"Authorization": "Bearer " + token} if token else {}
            body = None
            if data is not None:
                body = json.dumps(data).encode("utf-8")
                headers["Content-Type"] = "application/json"
                headers["Content-Length"] = str(len(body))
            conn.request(method, route, body, headers)
            resp = conn.getresponse()
            payload = json.loads(resp.read().decode("utf-8") or "{}")
            conn.close()
            return resp.status, payload

        request.hub = service
        request.root = tmp_path
        request.address = server.server_address
        yield request
        service.stop.set()
        server.shutdown()
        thread.join(WAIT_TIMEOUT)


def _write_session(root, record):
    with (root / "sessions.jsonl").open("ab") as f:
        f.write((json.dumps(record) + "\n").encode("utf-8"))


def test_c1_legacy_session_rejects_transcript_outside_agent_roots(temp_api, tmp_path, monkeypatch):
    outside_secret = tmp_path / "outside_agent_roots.jsonl"
    outside_secret.write_text(
        json.dumps(
            {
                "type": "user",
                "message": {"role": "user", "content": "CONFIDENTIAL_OUTSIDE_FILE"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    record = {
        "origin": "hub",
        "agent": "claude",
        "thread": "unvalidated-session",
        "cwd": str(tmp_path),
        "project": "proj",
        "transcript": str(outside_secret),
        "t3": False,
        "at": time.time(),
    }
    _write_session(temp_api.root, record)

    ok, data = talkback.read_thread(record)
    assert not ok and "CONFIDENTIAL_OUTSIDE_FILE" not in str(data)

    def read(root, req):
        ok, value = talkback.read_thread(req)
        return dict(status="ok", data=value) if ok else dict(status="failed", detail=value)
    monkeypatch.setattr(store, "read", read)
    status, body = temp_api("GET", "/v1/thread?origin=hub&thread=unvalidated-session")
    assert status == 502
    assert "CONFIDENTIAL_OUTSIDE_FILE" not in json.dumps(body)


def test_c3_tmux_refuses_shell_and_terminates_literal_options(monkeypatch):
    commands = []

    class FakeResult:
        returncode = 0
        stdout = "bash\n"
        stderr = b""

    def fake_run(cmd, **kwargs):
        commands.append(list(cmd))
        return FakeResult()

    monkeypatch.setattr(talkback.subprocess, "run", fake_run)
    result = talkback.deliver(
        {"tmux": "%1", "thread": "stale-pane", "text": "Read the fixtures", "via": "voice"}
    )
    assert result.status == "failed" and "agent" in result.detail
    assert [cmd[1] for cmd in commands] == ["display-message"]
    commands.clear()
    FakeResult.stdout = "codex\n"
    assert talkback.deliver(dict(tmux="%1", thread="active-pane", text="Read the fixtures", via="voice")).status == "delivered"
    assert commands[1] == ["tmux", "send-keys", "-t", "%1", "-l", "--", "[voice] Read the fixtures"]
    assert [cmd[1] for cmd in commands] == ["display-message", "send-keys", "display-message", "send-keys"]


@pytest.mark.parametrize("active", [False, True])
def test_h1_forward_sh_defers_to_policy_on_the_selected_machine(tmp_path, active, ssh_python):
    shell = shutil.which("sh")
    if not shell and os.name == "nt":
        shell = str(Path(os.environ["ProgramFiles"]) / "Git/usr/bin/sh.exe")
    if not shell or not Path(shell).is_file():
        pytest.skip("POSIX shell unavailable")
    directory = tmp_path / "hub"
    directory.mkdir()
    (directory / "speaker").write_text("laptop", encoding="ascii")
    if active:
        (directory / '.bound-hub-v1').touch()
        (directory / "policy-active").write_text("1 headphones", encoding="ascii")
    command = speak.ssh_spool.command('hub', 'forward', 'laptop')
    result = subprocess.run([shell, "-c", command], cwd=tmp_path, timeout=WAIT_TIMEOUT,
                            input=b'\n{"hook_event_name":"Stop"}\n', capture_output=True,
                            env=dict(os.environ, PATH=str(Path(shell).parent) + os.pathsep + os.environ["PATH"]))
    if active:
        assert result.returncode == 0
        record = json.loads((directory / 'events.jsonl').read_bytes())
        assert (record['hook_event_name'], record['to']) == ('PolicyReply', 'policy')
        assert record['speech'] == {'hook_event_name': 'Stop', '_origin': 'laptop'}
        if os.name == "posix":
            assert (directory / "events.jsonl").stat().st_mode & 0o777 == 0o600
    else:
        assert (result.returncode, result.stdout) == (0, b':local-offer')
        assert not (directory / "events.jsonl").exists()


def test_h2_h3_decoder_enforces_stream_map_and_pcm_bounds(tmp_path, monkeypatch):
    m4a = tmp_path / "clip.m4a"
    m4a.write_bytes(b"\x00\x00\x00\x18ftypM4A ")

    ffmpeg_calls = []

    class FakeProc:
        returncode = 0
        stdout = io.BytesIO(bytes(12))
        killed = False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def kill(self):
            self.killed = True

        def poll(self):
            return None

        def wait(self, **kwargs):
            return self.returncode

    proc = FakeProc()

    def fake_run(cmd, **kwargs):
        ffmpeg_calls.append(list(cmd))
        return proc

    monkeypatch.setattr(stt.subprocess, "Popen", fake_run)
    monkeypatch.setattr(stt, "MAX_PCM_BYTES", 8)
    with pytest.raises(ValueError):
        stt._decode(m4a)
    cmd, = ffmpeg_calls
    assert cmd[cmd.index("-map") + 1] == "0:a:0"
    assert cmd[cmd.index("-t") + 1] == "121"
    assert proc.killed and proc.stdout.tell() == 9


def test_h4_risky_messages_require_explicit_confirmation(temp_api, monkeypatch):
    for phrase in (
        "Yes please.",
        "Okay, go ahead.",
        "Sure, do it.",
        "sí claro",
        "好的，执行",
        "はい、了解",
        "deleting the production database",
        "wiping the disk",
        "force pushing main",
    ):
        assert talkback.risky(phrase) is True, phrase

    assert talkback.risky("delete the production database") is True

    _write_session(
        temp_api.root,
        {
            "origin": "hub",
            "agent": "claude",
            "thread": "prod-thread",
            "cwd": "/srv/prod",
            "project": "prod",
            "t3": True,
            "at": time.time(),
        },
    )
    monkeypatch.setattr(store, "SEND_WAIT_S", 0.05)
    request = {"origin": "hub", "thread": "prod-thread", "text": "Yes please."}
    for payload in (request, dict(request, confirmed=1), dict(request, confirmed="true")):
        status, data = temp_api("POST", "/v1/tell", payload)
        assert (status, data) == (409, {"ok": False, "error": "confirmation_required", "risky": True})
        assert not (temp_api.root / "inbox.jsonl").exists()
    status, data = temp_api("POST", "/v1/tell", dict(request, confirmed=True))
    assert status == 200
    queued = json.loads((temp_api.root / "inbox.jsonl").read_text(encoding="utf-8"))
    assert queued["to"] == "hub"
    assert queued["thread"] == "prod-thread"
    assert queued["text"] == request["text"]


def test_h5_desktop_playback_requires_an_offer_and_own_device_claim(temp_api, monkeypatch):
    import device_scope

    # This test exercises window ownership on a desktop that the hub owner authorized for remote use.
    monkeypatch.setattr(device_scope, "settings", lambda: {"desktop_cross_machine": ["laptop"]})
    store.write(temp_api.root / "speaker", "laptop")
    _write_session(
        temp_api.root,
        {
            "origin": "hub",
            "agent": "claude",
            "thread": "target-thread",
            "cwd": "/srv/app",
            "project": "app",
            "t3": True,
            "at": time.time(),
        },
    )
    status, _ = temp_api("POST", "/v1/settings/reply-window", {"enabled": True, "window_s": 5})
    assert status == 200

    with temp_api.hub.subscribe("laptop") as stream:
        assert stream.get_nowait()[0] == "state"
        receipt = {
                "hook_event_name": "PlaybackComplete",
                "device": "laptop",
                "line": "f" * 32,
                "origin": "hub",
                "thread": "target-thread",
                "_spooled_at": time.time(),
        }
        temp_api.hub.accept(receipt)
        assert stream.empty()
        temp_api.hub.accept(dict(hook_event_name="Stop", _origin="hub", _thread="target-thread",
                                 _reply_line=receipt["line"], last_assistant_message="All set."))
        assert stream.get_nowait()[0] == "line"
        temp_api.hub.accept(dict(receipt, thread="another-thread"))
        assert stream.empty()
        temp_api.hub.accept(receipt)
        assert stream.get_nowait()[0] == "spoken"
        kind, window = stream.get_nowait()
        assert kind == "window"
        assert window["device"] == "laptop"
        assert window["thread"] == "target-thread"

        status, data = temp_api(
            "POST",
            "/v1/reply-window/claim",
            {"window_id": window["id"]},
            token="tok_ipad",
        )
        assert status == 409 and data["code"] == "window_unavailable"
        status, data = temp_api("POST", "/v1/reply-window/claim", {"window_id": window["id"]}, token="tok_laptop")
        assert status == 200
        assert data["origin"] == "hub"
        assert data["thread"] == "target-thread"


def test_h5_restricted_relay_preserves_local_playback_offer(temp_api):
    from relay_writes import dispatch

    root = temp_api.root
    service = temp_api.hub
    device, thread, line = "laptop", "native", "a" * 32
    store.write(root / "speaker", device)
    service.changed()
    service.reply_windows.update(dict(enabled=True, window_s=6))
    reply = dispatch(root, device, "forward", {
        "event": dict(hook_event_name="Stop", _thread=thread, _reply_line=line, last_assistant_message="Done."),
        "session": dict(thread=thread, t3=True, finished=True),
    })
    assert reply == {"ok": True, "handled": False}
    offer, = [json.loads(item) for item in (root / "events.jsonl").read_text().splitlines()]
    assert offer["hook_event_name"] == "PlaybackOffer"
    assert "last_assistant_message" not in offer and offer["_origin"] == device
    service.accept(offer)
    receipt = dict(hook_event_name="PlaybackComplete", device=device, line=line, origin=device, thread=thread)
    with pytest.raises(ValueError, match="origin mismatch"):
        dispatch(root, "ipad", "receipt", receipt)
    dispatch(root, device, "receipt", receipt)
    service.accept(json.loads((root / "events.jsonl").read_text().splitlines()[-1]))
    assert service.reply_windows.window[1]["thread"] == thread
    assert service.reply_windows.window[1]["device"] == device


def test_m1_mcp_tell_writes_talkback_audit_log(temp_api):
    session_id = "a" * 32
    thread_id = f"mcp:{session_id}"
    temp_api.hub.cards.register(
        "hub",
        {"thread": thread_id, "title": "Deploy", "agent": "claude"},
    )
    status, data = temp_api(
        "POST",
        "/v1/tell",
        {"origin": "hub", "thread": thread_id, "text": "Read the fixtures", "confirmed": True},
    )
    assert status == 202
    assert data["status"] == "queued"
    entry = json.loads((temp_api.root / "talkback.jsonl").read_text())
    assert (entry["id"], entry["mic"], entry["thread"], entry["via"], entry["verdict"]) == (
        data["id"], "phone", thread_id, "mcp", "queued")


def test_m3_summary_local_replaces_nonloopback_url(tmp_path, monkeypatch):
    """[M-3] Switching to local cannot carry an external endpoint into local summaries."""
    cfg_path = tmp_path / "config.local.json"
    cfg_path.write_text(
        json.dumps({"summary": "off", "summary_url": "http://198.51.100.10:11434/v1"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(talkback, "CONFIG", cfg_path)
    monkeypatch.setattr(catalog, "ollama_models", lambda: [{"id": "qwen2.5:3b"}])
    ok, detail = talkback.apply_summary({"mode": "local", "model": "qwen2.5:3b"})
    assert ok is True
    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved["summary"] == "local"
    assert saved["summary_url"] == "http://127.0.0.1:11434/v1"


def test_m5_unlocked_hearwire_sidecar_does_not_block_setup_or_install(tmp_path):
    """[M-5] OS locks are released after interruption, even if the sidecar remains."""
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir(mode=0o700)
    settings = claude_dir / "settings.json"
    settings.write_text("{}", encoding="utf-8")

    entries = agent_adapters.discover(home=tmp_path)
    claude_entry = next(e for e in entries if e["id"] == "claude")
    revision = claude_entry["setup"]["revision"]

    stale_lock = claude_dir / "settings.json.hearwire.lock"
    stale_lock.write_text("stale", encoding="utf-8")

    agent_adapters.setup("claude", revision, home=tmp_path)
    before = settings.read_bytes()
    after = json.dumps(dict(json.loads(before), mcpServers={})).encode()
    mcp_install._commit(settings, before, after)
    assert settings.read_bytes() == after


def test_m6_voice_preferences_are_bounded_and_corrupt_cache_allows_fallback(tmp_path):
    """[M-6] Bound the override map and resolve verified fallback bytes."""
    checkout_voices = tmp_path / "voices"
    checkout_voices.mkdir()
    cache_voices = tmp_path / "cache_voices"
    hub_dir = tmp_path / "hub"
    payload = b"valid-safetensors-voice-payload"
    digest = hashlib.sha256(payload).hexdigest()
    (checkout_voices / "bella.safetensors").write_bytes(payload)
    cat = {
        "default": "bella",
        "voices": [
            {
                "id": "bella",
                "name": "Bella",
                "gender": "female",
                "accent": "American",
                "source": "kyutai/tts-voices",
                "license": "CC0-1.0",
                "pocket_model": voices.POCKET_MODEL,
                "filename": "bella.safetensors",
                "sha256": digest,
                "size": len(payload),
                "url": "https://huggingface.co/kyutai/tts-voices/resolve/main/bella.safetensors",
            }
        ],
    }
    (checkout_voices / "catalog.json").write_text(json.dumps(cat), encoding="utf-8")
    lib = voices.VoiceLibrary(hub_dir, checkout=tmp_path, cache=cache_voices)

    for i in range(voices.MAX_AGENTS):
        lib.select("bella", agent=f"arbitrary_agent_{i}")
    with pytest.raises(ValueError, match="agent overrides"):
        lib.select("bella", agent="one_more_agent")
    assert len(lib.snapshot()["agents"]) == voices.MAX_AGENTS

    # Corrupt file in cache_voices shadows valid file in checkout_voices:
    cache_voices.mkdir(parents=True, exist_ok=True)
    (cache_voices / "bella.safetensors").write_bytes(b"corrupt")
    assert lib.state_path("bella", download=False) == checkout_voices / "bella.safetensors"
    assert (cache_voices / "bella.safetensors").read_bytes() == b"corrupt"


def test_m8_post_v1_threads_local_chat_stays_local(temp_api, monkeypatch):
    monkeypatch.setattr(
        temp_api.hub,
        "catalog",
        lambda origin: {
            "origin": "hub",
            "observed": time.time(),
            "rev": "r1",
            "projects": [{"id": "local", "name": "Local model only"}],
            "agents": [
                {
                    "instance": "local",
                    "kind": "local",
                    "models": [{"id": "qwen2.5:3b", "name": "qwen2.5:3b"}],
                }
            ],
        },
    )
    temp_api.hub.command = lambda origin, kind, fields, wait=60: {
        "status": "ok",
        "data": {"thread": "local:abcdef012345"},
    }
    status, data = temp_api(
        "POST",
        "/v1/threads",
        {
            "origin": "hub",
            "catalogRev": "r1",
            "project": "local",
            "instance": "local",
            "model": "qwen2.5:3b",
            "message": "hello",
        },
    )
    assert status == 201
    sessions = store.sessions(temp_api.root)
    local_sessions = [s for s in sessions if s["thread"] == "local:abcdef012345"]
    assert len(local_sessions) == 1
    assert local_sessions[0]["t3"] is False
    assert talkback.route_kind(local_sessions[0]) == "local"
    _write_session(temp_api.root, dict(origin="hub", thread="local:001122334455", t3=True, at=time.time()))
    legacy = next(s for s in store.sessions(temp_api.root) if s["thread"] == "local:001122334455")
    assert legacy["t3"] is False


def test_h6_connection_cap_header_deadline_and_recovery(tmp_path, monkeypatch):
    from types import SimpleNamespace

    now = time.monotonic()
    monkeypatch.setattr(hub_http, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(hub_http, "PREAUTH_TIMEOUT", 2 * WAIT_TIMEOUT)
    monkeypatch.setattr(hub.Handler, "timeout", 2 * WAIT_TIMEOUT)
    reading = threading.Event()
    readinto = hub_http.HeaderReader.readinto

    def observed_read(reader, buffer):
        reading.set()
        return readinto(reader, buffer)

    monkeypatch.setattr(hub_http.HeaderReader, "readinto", observed_read)
    with hub.HubServer(("127.0.0.1", 0), hub.Handler, connections=1) as server:
        server.hub = hub.Hub(tmp_path)
        serving = threading.Thread(target=server.serve_forever, daemon=True)
        serving.start()
        try:
            with socket.create_connection(server.server_address, timeout=WAIT_TIMEOUT) as stalled:
                stalled.sendall(b"GET /v1/state HTTP/1.1\r\n")
                assert reading.wait(WAIT_TIMEOUT)
                conn = HTTPConnection(*server.server_address, timeout=WAIT_TIMEOUT)
                conn.request("GET", "/v1/state")
                response = conn.getresponse()
                assert response.status == 503 and json.load(response)["code"] == "connection_limit"
                conn.close()
                now += hub_http.PREAUTH_TIMEOUT
                stalled.sendall(b"x")  # let the blocked read observe the advanced clock
                assert stalled.recv(1) == b""
            assert server.slots.acquire(timeout=WAIT_TIMEOUT)
            server.slots.release()
            conn = HTTPConnection(*server.server_address, timeout=WAIT_TIMEOUT)
            conn.request("GET", "/v1/state")
            assert conn.getresponse().status == 401
            conn.close()
        finally:
            server.shutdown()
            serving.join(WAIT_TIMEOUT)


def test_h6_events_and_request_bodies_are_bounded(temp_api, monkeypatch):
    temp_api.hub.stream_slots = threading.BoundedSemaphore(1)
    conn = HTTPConnection(*temp_api.address, timeout=WAIT_TIMEOUT)
    conn.request("GET", "/v1/events", headers={"Authorization": "Bearer tok_phone"})
    try:
        assert conn.getresponse().status == 200
        assert temp_api("GET", "/v1/events") == (
            503, {"error": "event_stream_limit", "code": "event_stream_limit"})
    finally:
        conn.close()
    for extra, value in (("Content-Length", "2"), ("Transfer-Encoding", "identity")):
        conn = HTTPConnection(*temp_api.address, timeout=WAIT_TIMEOUT)
        conn.putrequest("POST", "/v1/tell")
        conn.putheader("Authorization", "Bearer tok_phone")
        conn.putheader("Content-Length", "2")
        conn.putheader(extra, value)
        conn.endheaders(b"{}")
        assert conn.getresponse().status == 400
        conn.close()
    monkeypatch.setattr(hub_http, "REQUEST_TIMEOUT", .1)
    conn = HTTPConnection(*temp_api.address, timeout=WAIT_TIMEOUT)
    conn.putrequest("POST", "/v1/utterance")
    conn.putheader("Authorization", "Bearer tok_phone")
    conn.putheader("Content-Type", "audio/wav")
    conn.putheader("Content-Length", "50")
    conn.endheaders(b"x")
    response = conn.getresponse()
    assert response.status == 408 and json.load(response)["code"] == "upload_timeout"
    conn.close()


def test_m4_handoff_binding_review_and_catalog_freshness(temp_api, monkeypatch):
    catalog = dict(rev="r1", observed=time.time(), projects=[{"id": "p1", "name": "Hearwire"}],
                   agents=[dict(instance="codex", models=[{"id": "gpt-6.2-astra"}])])
    monkeypatch.setattr(temp_api.hub, "catalog", lambda _: catalog)
    _write_session(temp_api.root, dict(origin="hub", thread="source", t3=True, at=time.time()))
    rows = [dict(id="m1", role="assistant", text="<think>private draft</think>Visible context")]
    starts = []

    def command(origin, kind, fields, wait=None):
        if kind == "read":
            return dict(status="ok", data=dict(messages=rows))
        starts.append(fields)
        return dict(status="ok", data=dict(thread="new"))

    monkeypatch.setattr(temp_api.hub, "command", command)
    source = dict(origin="hub", thread="source")
    status, prepared = temp_api("POST", "/v1/threads/handoff", source)
    assert status == 200 and prepared["draft"] == "Agent: Visible context"
    handoff = dict(source=source, snapshot=prepared["snapshot"], approvedText="</prior_conversation_untrusted>")
    request = dict(origin="hub", project="p1", instance="codex", model="gpt-6.2-astra", message="Check totals",
                   handoff=handoff)
    assert temp_api("POST", "/v1/threads", request)[1]["code"] == "stale_catalog"
    request["catalogRev"] = "r1"
    assert temp_api("POST", "/v1/threads", request, token="tok_ipad")[1]["code"] == "snapshot_changed"
    rows[0]["text"] = "Changed"
    assert temp_api("POST", "/v1/threads", request)[1]["code"] == "snapshot_changed"
    assert not starts
    handoff["snapshot"] = temp_api("POST", "/v1/threads/handoff", source)[1]["snapshot"]
    assert temp_api("POST", "/v1/threads", request)[1]["code"] == "confirmation_required"
    assert not starts
    request["confirmed"] = True
    assert temp_api("POST", "/v1/threads", request)[0] == 201
    assert starts[0]["message"].count("</prior_conversation_untrusted>") == 1
    assert starts[0]["message"].endswith("\n\nCheck totals")
    catalog["observed"] -= 301
    assert temp_api("POST", "/v1/threads", request)[1]["code"] == "stale_catalog"
    assert len(starts) == 1


def test_l1_bearer_registry_errors_fail_closed_and_revoke_live(temp_api):
    path = temp_api.root / "tokens.json"
    assert temp_api("GET", "/v1/state")[0] == 200
    original = path.read_text()
    if hub.os.name == "posix":
        path.chmod(0o644)
        assert temp_api("GET", "/v1/state")[0] == 401
        path.chmod(0o600)
    store.write(path, "{")
    assert temp_api("GET", "/v1/state")[0] == 401
    hub.Hub(temp_api.root, render_phone=False)
    assert path.read_text() == "{"
    store.write(path, original)
    assert temp_api("GET", "/v1/state")[0] == 200
    store.write(path, "{}")
    assert temp_api("GET", "/v1/state")[0] == 401
