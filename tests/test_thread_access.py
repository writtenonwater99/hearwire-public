"""Authenticated picker and composer checks against the same thread and grants as Send."""
import os
import shutil
import signal
import subprocess
import sys
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from hook import inject
import relay_writes
import t3_controls
import t3_media
import t3_remote
import talkback
import terminal_wrapper
from test_desktop_scope import tray
from test_hub import api, json_reply, legacy_hub
from test_t3_remote import MCP, THREAD


def path(origin="laptop", thread=THREAD):
    return f"/v1/thread/access?origin={origin}&thread={thread}"


@pytest.fixture
def paired(api, monkeypatch):
    clients = {"mac": MCP(), "laptop": MCP()}
    clients["laptop"].info["runtimeMode"] = "full-access"
    sessions = [dict(origin=origin, thread=THREAD, t3=True, title="Same name", online=True)
                for origin in clients]
    monkeypatch.setattr(api.hub, "live_sessions", lambda: sessions)
    features = ["photo", "photo_group", "access", "answer", "queue"]
    monkeypatch.setattr(api.hub, "catalog", lambda _: {"t3Remote": {"features": features}})
    monkeypatch.setattr(t3_remote, "local_settings", lambda: dict(t3_phone_mcp_write=True))
    monkeypatch.setattr(t3_remote, "tools_available", lambda _: t3_remote.PHOTO_TOOLS | set(t3_remote.FEATURES.values()))

    def command(origin, kind, fields, **kwargs):
        assert kind == t3_controls.KIND
        monkeypatch.setattr(t3_remote, "client", lambda: clients[origin])
        monkeypatch.setattr(t3_remote, "photo_connection", lambda _: (clients[origin], "approval-required"))
        request = dict(fields, to=origin, id=uuid4().hex, at=time.time(), kind=kind)
        result = talkback.handle(request, origin)
        assert relay_writes.reply_data(request, result["data"])
        return result

    monkeypatch.setattr(api.hub, "command", command)
    return clients, sessions, features


def test_same_name_cross_origin_and_revocation(paired, api):
    clients, sessions, features = paired
    first = json_reply(api("GET", path("laptop")))
    assert first["runtimeMode"] == "full-access" and first["maximum"] == "approval-required"
    assert all(first[name]["state"] == "forbidden" for name in ("text", "photos", "answer"))
    # Changing a display label cannot change which host gets the probe.
    sessions[1]["origin_name"] = "Mac"
    other = json_reply(api("GET", path("mac")))
    assert other["origin"] == "mac" and other["thread"] == THREAD
    assert other["text"] == dict(state="ready", delivery="submitted")
    assert other["photos"] == dict(state="ready", maxCount=4, maxTotalBytes=73728)
    assert other["answer"] == {"state": "ready"}
    # Grant no longer covers this thread after the picker was shown.
    clients["mac"].info["runtimeMode"] = "full-access"
    refused = api("POST", "/v1/t3/photo", dict(origin="mac", thread=THREAD, image="/9j/2Q==", attempt=str(uuid4())))
    assert json_reply(refused, 409)["code"] == "photo_runtime"
    assert not any(name == "t3_attachment_prepare_upload" for name, _ in clients["mac"].calls)
    clients["mac"].info["runtimeMode"] = "approval-required"
    clients["mac"].info["pendingRequestCount"] = 0
    features.remove("photo_group")
    current = json_reply(api("GET", path("mac")))
    assert current["photos"]["maxCount"] == 1 and current["answer"]["state"] == "no_request"
    clients["mac"].info["archivedAt"] = "2026-11-23T00:00:00Z"
    archived = json_reply(api("GET", path("mac")))
    assert all(archived[key]["state"] == "unsupported" for key in ("text", "photos", "answer"))


def test_offline_stale_wrong_identity_and_legacy(paired, api, monkeypatch):
    _, sessions, _ = paired
    calls = []
    def legacy(origin, kind, fields, **kwargs):
        assert kwargs["wait"] == 5
        calls.append(origin)
        return dict(status="ok", data=dict(thread=THREAD, runtimeMode="approval-required",
                                           maximum="approval-required", photo=True, answer=False))
    monkeypatch.setattr(api.hub, "command", legacy)
    sessions[0]["online"] = False
    offline = json_reply(api("GET", path("mac")))
    assert all(offline[k]["state"] == "offline" for k in ("text", "photos", "answer"))
    assert not calls
    assert json_reply(api("GET", path("laptop")))["text"]["state"] == "unknown"
    assert calls == ["laptop"]
    for query in (path() + "&thread=another", path() + "&title=x", "/v1/thread/access?thread=somewhere"):
        assert api("GET", query).status == 400
    assert api("GET", path("other")).status == 404
    assert api("GET", path(), token="bad").status == 401
    for data in (dict(thread="foreign", runtimeMode="auto", maximum="auto", photo=True, answer=True),
                 dict(thread=THREAD, runtimeMode="auto", maximum="auto", photo=True, answer=True,
                      text=False, states={"photo": "ready", "answer": "ready", "text": "ready"})):
        monkeypatch.setattr(api.hub, "command", lambda *args, **kw: dict(status="ok", data=data))
        denied = json_reply(api("GET", path()))
        assert all(denied[k]["state"] == "unknown" for k in ("text", "photos", "answer"))


def test_app_scope(tray, paired):
    assert tray("GET", path("mac")).status == 403
    tray.settings["desktop_cross_machine"] = ["laptop"]
    result = json_reply(tray("GET", path("mac")))
    assert result["text"]["state"] == "ready"
    assert result["answer"]["state"] == result["photos"]["state"] == "forbidden"


def test_bound_agent_tracks_inbox_lease_and_questions(api):
    cards = api.hub.cards
    origin, thread = "laptop", "mcp:" + "a" * 32
    cards.register(origin, dict(thread=thread, title="Same name", agent="codex"))
    def read():
        return json_reply(api("GET", path(origin, thread)))
    result = read()
    assert result["connector"] == "mcp" and result["text"] == dict(state="ready", delivery="queued")
    assert result["answer"]["state"] == "no_request" and result["photos"]["maxCount"] == 0
    # A previously verified receiver's lease, represented as persisted by receive_photo().
    with cards.transaction() as db:
        db.execute("INSERT INTO photo_receivers VALUES (?,?,?,?,?)", (origin, thread, "hash", time.time()+30, 2))
    assert read()["photos"] == dict(state="ready", maxCount=2, maxTotalBytes=t3_media.MAX_IMAGE)
    with cards.transaction() as db:
        db.execute("UPDATE photo_receivers SET until=0")
    assert read()["photos"]["state"] == "unsupported"
    assert api("GET", path("mac", thread)).status == 404


def test_native_thread_addressed_probes(api, monkeypatch, tmp_path):
    thread = "pty-" + uuid4().hex
    monkeypatch.setattr(terminal_wrapper, "_path", lambda _: tmp_path / "terminal.db")
    target = dict(origin="mac", thread=thread, online=True)
    monkeypatch.setattr(api.hub, "live_sessions", lambda: [target])
    def command(origin, kind, fields, **kwargs):
        req = dict(fields, kind=kind, to=origin, id=uuid4().hex, at=time.time())
        reply = talkback.handle(req, origin)
        assert relay_writes.reply_data(req, reply["data"])
        return reply
    monkeypatch.setattr(api.hub, "command", command)
    def read():
        return json_reply(api("GET", path("mac", target["thread"])))["text"]
    assert read()["state"] == "unsupported"
    with terminal_wrapper._mailbox(thread):
        assert read() == dict(state="ready", delivery="staged")
        assert terminal_wrapper.deliver(thread, "draft")[0]
        assert read()["state"] == "unsupported"
    target.update(thread="no-input")
    assert read()["state"] == "unsupported"
    target.update(tmux="%1")
    monkeypatch.setattr(inject, "bound_foreground_agent", lambda *args: False)
    assert read()["state"] == "unknown"
    refused = api("POST", "/v1/tell", dict(origin="mac", thread="no-input", text="Check totals", via="text"))
    assert json_reply(refused, 409)["code"] == "unverified_session"
    keys = []
    checks = iter([True, False])
    monkeypatch.setattr(inject, "bound_foreground_agent", lambda pane, sid: next(checks))
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: keys.append(argv) or SimpleNamespace(returncode=0))
    result = talkback.deliver(dict(target, mic="phone", text="Check the tests"))
    assert result.status == "failed" and len(keys) == 1 and "Enter" not in keys[0]
    monkeypatch.setattr(inject, "bound_foreground_agent", lambda pane, sid: (pane, sid) == ("%1", "no-input"))
    assert read() == dict(state="ready", delivery="submitted")
    assert talkback.deliver(dict(target, mic="phone", text="Check the tests")).status == "delivered"
    assert keys[-1][-1] == "Enter"


@pytest.mark.skipif(sys.platform != "linux", reason="Live PTY and Linux process descriptor attestation")
def test_foreground_process_binds_only_its_single_writable_session(tmp_path, monkeypatch):
    import pty

    agent = tmp_path / "codex"
    shutil.copy(shutil.which("sleep"), agent)
    home = tmp_path / "codex-home"
    sessions = home / "sessions"
    sessions.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(home))
    sid = uuid4().hex
    transcript = sessions / f"rollout-test-{sid}.jsonl"
    another = sessions / "rollout-test-other.jsonl"

    def check(*files):
        pid, master = pty.fork()
        if pid == 0:
            try:
                for entry in files:
                    fd = os.open(entry, os.O_WRONLY | os.O_CREAT, 0o600)
                    os.set_inheritable(fd, True)
                os.execv(agent, [str(agent), "15"])
            finally:
                os._exit(127)
        try:
            for _ in range(400):
                try:
                    if os.readlink(f"/proc/{pid}/exe") == str(agent):
                        break
                except FileNotFoundError:
                    # The kernel can temporarily remove exe as the PTY child execs.
                    pass
                time.sleep(.005)
            else:
                pytest.fail("The foreground process did not start")
            monkeypatch.setattr(inject, "_tmux", lambda *args, **kwargs: SimpleNamespace(
                returncode=0, stdout=str(pid)))
            return inject.bound_foreground_agent("%1", sid)
        finally:
            os.kill(pid, signal.SIGTERM)
            os.waitpid(pid, 0)
            os.close(master)

    assert check(transcript)
    assert not check(another)
    assert not check(transcript, another)


def test_registry_only_t3_threads_support_access_dictate_message_and_hint_route(api, tmp_path, monkeypatch):
    import hub
    import hub_store as store
    import json
    from unittest.mock import Mock

    now = time.time()
    recent_tid = "t3-recent-registry-only"
    older_tid = "t3-older-24h-registry-only"
    archived_tid = "t3-archived-registry-only"

    reg_dir = tmp_path / "thread-registry"
    reg_dir.mkdir(exist_ok=True)
    (reg_dir / "laptop.json").write_text(json.dumps({
        "threads": [
            {"thread": recent_tid, "phase": "working", "at": now - 60, "revision": "r1",
             "t3": True, "title": "CarPlay Retrofit", "project": "bmw", "agent": "codex"},
            {"thread": older_tid, "phase": "finished", "at": now - 86400, "revision": "r2",
             "t3": True, "title": "Older Audit Thread", "project": "audit", "agent": "claude"},
            {"thread": archived_tid, "phase": "finished", "at": now - 120, "revision": "r3",
             "t3": True, "title": "Archived Thread", "project": "old", "agent": "claude"},
        ]
    }), encoding="utf-8")
    store.write(tmp_path / "devices.json", json.dumps([
        {"id": "laptop", "name": "Laptop", "platform": "windows", "transport": "ssh", "form": "desktop"}
    ]))
    (tmp_path / "seen").mkdir(exist_ok=True)
    (tmp_path / "seen" / "laptop").touch()
    with api.hub.inbox.lock:
        api.hub.inbox.next_scan = 0
    api.hub.inbox.refresh([{"id": "laptop", "name": "Laptop", "transport": "ssh", "online": True}])
    api.hub.inbox.annotate(("laptop", archived_tid), archived=True)

    # 1. Recent (<12h) registry-only T3 thread appears in live_sessions() even with empty sessions.jsonl.
    live_ids = {(s["origin"], s["thread"]) for s in api.hub.live_sessions()}
    assert ("laptop", recent_tid) in live_ids
    assert ("laptop", archived_tid) not in live_ids

    # 2. /v1/thread/access marks text="ready" even for the >12h registry-only T3 thread.
    client = MCP()
    client.info["threadId"] = older_tid
    client.info["runtimeMode"] = "approval-required"
    features = ["access", "queue", "photo", "answer"]
    monkeypatch.setattr(api.hub, "catalog", lambda _: {"t3": True, "t3Remote": {"features": features}})
    monkeypatch.setattr(t3_remote, "local_settings", lambda: dict(t3_phone_mcp_write=True))
    monkeypatch.setattr(t3_remote, "tools_available", lambda _: t3_remote.PHOTO_TOOLS | set(t3_remote.FEATURES.values()))

    def command(origin, kind, fields, **_kwargs):
        monkeypatch.setattr(t3_remote, "client", lambda: client)
        monkeypatch.setattr(t3_remote, "photo_connection", lambda _: (client, "approval-required"))
        req = dict(fields, to=origin, id=uuid4().hex, at=time.time(), kind=kind)
        return talkback.handle(req, origin)

    monkeypatch.setattr(api.hub, "command", command)
    older_access = json_reply(api("GET", path("laptop", older_tid)))
    assert older_access["text"] == dict(state="ready", delivery="submitted")
    assert api("GET", path("laptop", "nonexistent-thread-id")).status == 404

    # 3. /v1/thread/dictate succeeds on both recent and >12h registry-only T3 threads and biases Whisper names.
    monkeypatch.setattr(hub, "_decode", lambda p, *_a: p.read_bytes())
    api.hub.verification.verify_pcm = Mock(return_value="off")
    transcribe = Mock(return_value=("Check the harness wiring", "en", False))
    monkeypatch.setattr(api.hub.stt, "transcribe_for_review", transcribe)
    dictate_resp = json_reply(api(
        "POST",
        f"/v1/thread/dictate?origin=laptop&thread={older_tid}",
        b"RIFF____WAVE",
        content_type="audio/wav",
    ))
    assert dictate_resp["origin"] == "laptop" and dictate_resp["thread"] == older_tid
    assert dictate_resp["transcript"] == "Check the harness wiring"
    assert transcribe.call_args.args[1][0] == "Older Audit Thread"
    assert api("POST", f"/v1/thread/dictate?origin=laptop&thread={archived_tid}",
               b"RIFF____WAVE", content_type="audio/wav").status == 404

    # 4. /v1/thread/message delivers to the >12h registry-only T3 thread.
    sent = []

    def fake_talk(_root, op, payload):
        if op == "send":
            rec = json.loads(payload)
            sent.append((rec["to"], rec["thread"], rec["t3"], rec["text"]))
            return {"status": "delivered", "id": rec["id"]}
        return {}

    monkeypatch.setattr(store, "talk", fake_talk)
    msg_resp = json_reply(api("POST", "/v1/thread/message", {
        "origin": "laptop", "thread": older_tid, "text": "Check the harness wiring",
        "via": "voice", "confirmed": True,
    }))
    assert msg_resp["status"] == "delivered"
    assert sent == [("laptop", older_tid, True, "Check the harness wiring")]

    # 5. /v1/route with UI hint includes the >12h registry-only T3 thread and routes explicit addressing to it.
    api.hub.voice_router = "deterministic"
    routed = json_reply(api("POST", "/v1/route", {
        "text": "Check the findings",
        "via": "voice",
        "uncertain": False,
        "hint_origin": "laptop",
        "hint_thread": older_tid,
    }))
    assert older_tid in {c["thread"] for c in (routed.get("candidates") or []) + (routed.get("sessions") or [])}
    addressed = json_reply(api("POST", "/v1/route", {
        "text": "on the older audit thread, check the findings",
        "via": "voice",
        "uncertain": False,
        "hint_origin": "laptop",
        "hint_thread": older_tid,
    }))
    assert addressed["verdict"] == "send" and addressed["candidates"][0]["thread"] == older_tid
