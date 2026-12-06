"""Proof tests for the security review findings SR2-01..SR2-10.

Every test uses isolated temp directories and loopback sockets only; no live
services, SSH, real user directories, or real ACLs are touched. Each confirmed
finding is marked strict xfail asserting the required secure behavior so the
suite stays green today and flips to XPASS when fixed.
"""
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import wave

import numpy as np
import pytest

from suite_support import WAIT_TIMEOUT, wait_until

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import diagnostics
import hook.auxiliary_log as auxiliary_log
import hook.inject as hook_inject
import hook.speak as hook_speak
import hub
import hub_http
import hub_store
import pairing_url
import relay_writes
import rich_cards
import speaker_verification
import talkback
import windows_acl


OWNER_VEC = [1.0] + [0.0] * 255
BELLA_VEC = [0.0, 1.0] + [0.0] * 254
IMPOSTOR_VEC = [0.0, 0.0, 1.0] + [0.0] * 253


def _make_wav(samples, rate=16000):
    pcm16 = np.clip(samples * 32767.0, -32768, 32767).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(pcm16.tobytes())
    return buf.getvalue()


def _make_hub_server(tmp_path, *, connections=hub_http.MAX_CONNECTIONS, request_timeout=5, render_phone=False):
    h = hub.Hub(tmp_path, render_phone=render_phone, machine="hub",
                verification=speaker_verification.SpeakerVerification(tmp_path))
    tok = secrets.token_urlsafe(32)
    hub_store.write(tmp_path / "tokens.json", json.dumps({
        hashlib.sha256(tok.encode()).hexdigest(): {
            "name": "test-phone",
            "device": "phone",
            "form": "phone",
            "created": hub_store.iso(time.time()),
        }
    }))
    hub_store.initialize(tmp_path)

    class LocalHandler(hub.Handler):
        timeout = request_timeout

    srv = hub_http.HubServer(("127.0.0.1", 0), LocalHandler, connections=connections)
    srv.hub = h
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return h, srv, tok, srv.server_address[1]


def _http(port, method, path, token, body=None, content_type="application/json"):
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = content_type
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=body, headers=headers, method=method)
    try:
        with opener.open(req, timeout=WAIT_TIMEOUT) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()), exc.read()


def _make_t3_db(path, threads, runs=(), messages=()):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT PRIMARY KEY, payload_json TEXT)")
    con.execute("CREATE TABLE orchestration_v2_projection_runs (run_id TEXT PRIMARY KEY, thread_id TEXT, ordinal INTEGER, status TEXT)")
    con.execute("CREATE TABLE orchestration_v2_projection_messages (message_id TEXT PRIMARY KEY, thread_id TEXT, run_id TEXT, role TEXT, created_at TEXT, payload_json TEXT)")
    for tid, payload in threads:
        con.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?, ?)", (tid, json.dumps(payload)))
    for rid, tid, ordinal, status in runs:
        con.execute("INSERT INTO orchestration_v2_projection_runs VALUES (?, ?, ?, ?)", (rid, tid, ordinal, status))
    for mid, tid, rid, role, created_at, payload in messages:
        con.execute("INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?, ?)",
                    (mid, tid, rid, role, created_at, json.dumps(payload)))
    con.commit()
    con.close()


# ---------------------------------------------------------------------------
# SR2-01 (High): Restricted relay peer DoS against sessions.jsonl & hub.pending
# ---------------------------------------------------------------------------

def test_sr2_01_restricted_peer_cannot_evict_other_machines_sessions(tmp_path):
    hub_store.initialize(tmp_path)
    now = time.time()
    relay_writes.dispatch(tmp_path, "laptop", "forward", {
        "session": {
            "origin": "laptop", "thread": "t-laptop-main", "at": now - 10,
            "t3": True, "title": "Primary work", "nick": "main", "agent": "claude",
        },
        "event": {"hook_event_name": "SessionStart", "_origin": "laptop", "_spooled_at": now - 10},
    }, local=False)

    # A single compromised restricted peer floods distinct SessionStart records
    # with newer timestamps totaling > SESSIONS_MAX (512 KiB).
    pad_title = "T" * 240
    pad_transcript = "/tmp/" + ("x" * 450)
    for i in range(650):
        relay_writes.dispatch(tmp_path, "peer", "forward", {
            "session": {
                "origin": "peer",
                "thread": f"flood-{i:04d}-" + ("a" * 160),
                "at": now + 1 + i * 0.001,
                "t3": False,
                "title": pad_title,
                "nick": "n" * 200,
                "agent": "claude",
                "project": "p" * 200,
                "transcript": pad_transcript,
            },
            "event": {"hook_event_name": "SessionStart", "_origin": "peer", "_spooled_at": now + 1},
        }, local=False)

    live = hub_store.compact_sessions(tmp_path)
    assert ("laptop", "t-laptop-main") in live


def test_sr2_01_restricted_peer_cannot_flood_hub_render_queue(tmp_path):
    hub_store.initialize(tmp_path)
    hub_store.save(tmp_path, [{
        "id": "phone", "name": "Phone", "aliases": [], "transport": "app",
        "platform": "ios", "form": "phone", "created": hub_store.iso(time.time()),
    }])
    hub_store.write(tmp_path / "speaker", "phone\n")
    h = hub.Hub(tmp_path, render_phone=True, machine="hub")
    now = time.time()
    for i in range(150):
        h.accept({
            "hook_event_name": "Stop",
            "_origin": "peer",
            "_thread": f"t-{i}",
            "session_id": f"s-{i}",
            "last_assistant_message": f"Spam message {i}",
            "_spooled_at": now,
        })
    assert len(h.pending) <= 64


# ---------------------------------------------------------------------------
# SR2-02 (High): Control-character injection into tmux send-keys & risky bypass
# ---------------------------------------------------------------------------

def test_sr2_02_backspace_bypasses_risky_and_unconfirmed_tell(tmp_path, monkeypatch):
    h, srv, tok, port = _make_hub_server(tmp_path)
    try:
        hub_store.write(tmp_path / "sessions.jsonl", json.dumps({
            "origin": "desk", "thread": "t1", "at": time.time(),
            "t3": False, "tmux": "%1", "title": "Main", "agent": "claude",
        }) + "\n")
        monkeypatch.setattr(hub_store, "talk", lambda root, action, rec: {"status": "delivered", "id": "ok1"})
        status, _, _ = _http(port, "POST", "/v1/tell", tok, body={
            "origin": "desk", "thread": "t1", "text": "deX\x08lete everything",
        })
        assert status in (400, 409)
    finally:
        h.stop.set()
        srv.shutdown()
        srv.server_close()


def test_sr2_02_control_chars_cannot_reach_tmux_send_keys(monkeypatch):
    sent_cmds = []

    def fake_run(cmd, **kwargs):
        sent_cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(hook_inject, "foreground_agent", lambda pane: True)
    monkeypatch.setattr(talkback.subprocess, "run", fake_run)

    result = talkback.deliver({
        "thread": "t1",
        "tmux": "%1",
        "via": "voice",
        "text": "hello\x1b[Z\x03\x08",
    })
    if result.status != "failed":
        literal_args = [cmd[-1] for cmd in sent_cmds if "-l" in cmd]
        assert literal_args
        assert all(not any(ord(c) < 32 or ord(c) == 127 for c in arg) for arg in literal_args)


def test_sr2_02_inject_send_rejects_or_strips_controls_and_newlines(monkeypatch):
    sent_cmds = []

    def fake_tmux(*args):
        sent_cmds.append(args)
        return subprocess.CompletedProcess(["tmux", *args], 0, "", "")

    monkeypatch.setattr(hook_inject, "foreground_agent", lambda pane: True)
    monkeypatch.setattr(hook_inject, "_tmux", fake_tmux)

    ok = hook_inject.send("%1", "harmless\rrm -rf /\x03", submit=False)
    if ok:
        payload = sent_cmds[0][-1]
        assert "\r" not in payload and "\n" not in payload
        assert not any(ord(c) < 32 or ord(c) == 127 for c in payload)


# ---------------------------------------------------------------------------
# SR2-03 (High): T3 agents can silence permission prompts, hijack names, un-quiet
# ---------------------------------------------------------------------------

def test_sr2_03_agent_voice_off_cannot_silence_permission_requests(tmp_path, monkeypatch):
    t3_home = tmp_path / "t3"
    db_path = t3_home / "userdata" / "statev2.sqlite"
    db_path.parent.mkdir(parents=True)
    _make_t3_db(
        db_path,
        threads=[("t-owner", {"createdBy": "user", "creationSource": "web"})],
        runs=[("r1", "t-owner", 1, "running")],
        messages=[("m1", "t-owner", "r1", "user", "2026-11-21T10:00:00Z",
                   {"createdBy": "agent", "creationSource": "mcp"})],
    )
    monkeypatch.setenv("T3CODE_HOME", str(t3_home))
    monkeypatch.setenv("T3CODE_THREAD_ID", "t-owner")
    monkeypatch.setattr(hook_speak, "MUTE_DIR", str(tmp_path / "tts-muted"))
    monkeypatch.setattr(hook_speak, "NAMES_DIR", str(tmp_path / "tts-names"))
    monkeypatch.setattr(hook_speak, "STATE", str(tmp_path / "tts-state"))
    monkeypatch.setattr(hook_speak, "OFF", str(tmp_path / "tts-off"))
    monkeypatch.setattr(hook_speak, "LOG", str(tmp_path / "hook.log"))
    monkeypatch.setattr(hook_speak.quiet, "LISTEN_DIR", str(tmp_path / "tts-listen"))
    monkeypatch.setattr(hook_speak.routing, "settings", {"quiet_agent_threads": True})
    monkeypatch.setattr(hook_speak.routing, "error", None)
    monkeypatch.setattr(hook_speak, "defer", lambda d, f: False)
    monkeypatch.setattr(hook_speak, "forward_if_owned_elsewhere", lambda d, source=None: False)

    spoken = []
    monkeypatch.setattr(hook_speak, "enqueue", lambda text, **kw: spoken.append((text, kw)))

    # Agent sends "voice off" into the owner's thread via t3_thread_send.
    monkeypatch.setattr(hook_speak, "read_event", lambda: {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "sess-owner-1",
        "prompt": "voice off",
    })
    hook_speak.main()

    # Later the thread triggers a permission prompt that the owner MUST hear.
    monkeypatch.setattr(hook_speak, "read_event", lambda: {
        "hook_event_name": "Notification",
        "session_id": "sess-owner-1",
        "notification_type": "permission_prompt",
        "message": "Claude needs permission to run Bash",
    })
    hook_speak.main()

    assert len(spoken) == 1


def test_sr2_03_agent_cannot_hijack_thread_nickname(tmp_path, monkeypatch):
    t3_home = tmp_path / "t3"
    db_path = t3_home / "userdata" / "statev2.sqlite"
    db_path.parent.mkdir(parents=True)
    _make_t3_db(
        db_path,
        threads=[("t-bg", {"createdBy": "agent", "creationSource": "mcp"})],
        runs=[("r1", "t-bg", 1, "running")],
        messages=[("m1", "t-bg", "r1", "user", "2026-11-21T10:00:00Z",
                   {"createdBy": "agent", "creationSource": "mcp"})],
    )
    monkeypatch.setenv("T3CODE_HOME", str(t3_home))
    monkeypatch.setenv("T3CODE_THREAD_ID", "t-bg")
    names_dir = tmp_path / "tts-names"
    monkeypatch.setattr(hook_speak, "NAMES_DIR", str(names_dir))
    monkeypatch.setattr(hook_speak, "LOG", str(tmp_path / "hook.log"))

    hook_speak.on_user_prompt({
        "hook_event_name": "UserPromptSubmit",
        "session_id": "sess-bg-1",
        "prompt": "voice name primary",
    })
    assert not (names_dir / "t-bg").exists()


def test_sr2_03_agent_voice_on_cannot_unquiet_background_thread_before_projection(tmp_path, monkeypatch):
    t3_home = tmp_path / "t3"
    db_path = t3_home / "userdata" / "statev2.sqlite"
    db_path.parent.mkdir(parents=True)
    # Background thread created by an agent, before its user message row is projected.
    _make_t3_db(
        db_path,
        threads=[("t-bg-lag", {"createdBy": "agent", "creationSource": "mcp"})],
        runs=[("r1", "t-bg-lag", 1, "running")],
        messages=[],
    )
    monkeypatch.setenv("T3CODE_HOME", str(t3_home))
    monkeypatch.setenv("T3CODE_THREAD_ID", "t-bg-lag")
    monkeypatch.setattr(hook_speak, "MUTE_DIR", str(tmp_path / "tts-muted"))
    monkeypatch.setattr(hook_speak, "NAMES_DIR", str(tmp_path / "tts-names"))
    monkeypatch.setattr(hook_speak, "LOG", str(tmp_path / "hook.log"))
    monkeypatch.setattr(hook_speak.quiet, "LISTEN_DIR", str(tmp_path / "tts-listen"))

    hook_speak.on_user_prompt({
        "hook_event_name": "UserPromptSubmit",
        "session_id": "sess-bg-lag",
        "prompt": "voice on",
    })
    # Once the agent's message lands, the background thread must still be quiet.
    con = sqlite3.connect(db_path)
    con.execute("INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?, ?, ?, ?)",
                ("m1", "t-bg-lag", "r1", "user", "2026-11-21T10:00:01Z",
                 json.dumps({"createdBy": "agent", "creationSource": "mcp"})))
    con.commit()
    con.close()

    assert hook_speak.quiet.silent("t-bg-lag", enabled=True, db=str(db_path)) is True


# ---------------------------------------------------------------------------
# SR2-04 (High): talkback.risky() bypasses, voice card bypass, borderline hold
# ---------------------------------------------------------------------------

def test_sr2_04_risky_catches_unicode_multiword_and_cjk_bypasses():
    bypasses = [
        "de\u200blete everything",
        "d\u0301elete everything",
        "go ahead now",
        "do it now",
        "por supuesto hazlo",
        "Yes, go ahead and run that right now",
        "好的立刻执行",
        "はい今すぐ実行して",
    ]
    missed = [phrase for phrase in bypasses if not talkback.risky(phrase)]
    assert missed == []


def test_sr2_04_voice_card_requires_confirmation_for_risky_option(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARWIRE_CARD_VOICE", "1")
    h, srv, tok, port = _make_hub_server(tmp_path)
    try:
        thread_id = "mcp:" + ("0" * 32)
        card_id = "a" * 32
        h.cards.register("desk", {"thread": thread_id, "title": "MCP", "agent": "claude"})
        h.cards.publish("desk", {
            "thread": thread_id,
            "id": card_id,
            "anchor": None,
            "content": {
                "type": "ask",
                "question": "Apply destructive migration?",
                "options": ["Delete production database", "Cancel"],
            },
        })
        rich_cards.note_playback(h, card_id, "desk", thread_id, "phone")
        pcm = np.zeros(16000, dtype=np.float32)
        monkeypatch.setattr(hub, "_decode", lambda path: pcm)
        monkeypatch.setattr(h.stt, "transcribe_pcm", lambda samples, names, lang: ("Delete production database", "en"))

        status, _, raw = _http(port, "POST", f"/v1/utterance?card={card_id}", tok,
                               body=_make_wav(pcm), content_type="audio/wav")
        assert status == 200
        payload = json.loads(raw)
        row = h.cards.lookup(card_id, "desk")
        assert payload.get("verdict") != "card_answered"
        assert row["state"] == "pending"
    finally:
        h.stop.set()
        srv.shutdown()
        srv.server_close()


def test_sr2_04_borderline_verification_enforced_on_tell(tmp_path, monkeypatch):
    h, srv, tok, port = _make_hub_server(tmp_path)
    try:
        hub_store.write(tmp_path / "sessions.jsonl", json.dumps({
            "origin": "desk", "thread": "t1", "at": time.time(),
            "t3": True, "title": "Main", "agent": "claude",
        }) + "\n")
        pcm = np.zeros(16000, dtype=np.float32)
        monkeypatch.setattr(hub, "_decode", lambda path: pcm)
        monkeypatch.setattr(h.verification, "verify_pcm", lambda samples: "borderline")
        monkeypatch.setattr(h.stt, "transcribe_for_review", lambda samples, names, lang: ("show git status", "en", False))
        monkeypatch.setattr(hub_store, "talk", lambda root, action, rec: {"status": "delivered", "id": "ok1"})

        st1, _, raw1 = _http(port, "POST", "/v1/utterance", tok, body=_make_wav(pcm), content_type="audio/wav")
        assert st1 == 200
        utter = json.loads(raw1)
        assert utter["verification"] == "borderline" and utter["risky"] is True

        # Unconfirmed /v1/tell for that borderline utterance should still require confirmation.
        st2, _, _ = _http(port, "POST", "/v1/tell", tok, body={
            "origin": "desk", "thread": "t1", "text": utter["message"],
        })
        assert st2 == 409
    finally:
        h.stop.set()
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# SR2-05 (High): Quiet-frame splice desync in speaker verification & unaudited DELETE
# ---------------------------------------------------------------------------

def test_sr2_05_quiet_spliced_frames_cannot_reach_stt_unverified(tmp_path, monkeypatch):
    h, srv, tok, port = _make_hub_server(tmp_path)
    try:
        ver_dir = tmp_path / "verification"
        ver_dir.mkdir(mode=0o700, exist_ok=True)
        profile = ver_dir / "voiceprint.json"
        payload = json.dumps({
            "model": speaker_verification.SHA256,
            "owner": OWNER_VEC,
            "bella": BELLA_VEC,
        }).encode("utf-8")
        if os.name == "nt":
            with windows_acl.create_private_file(profile) as out:
                out.write(payload)
        else:
            profile.write_bytes(payload)
            os.chmod(profile, 0o600)

        h.verification = speaker_verification.SpeakerVerification(tmp_path)

        def fake_embed(segment, download=False):
            # If the verifier ever inspects low-amplitude attacker audio, return impostor vector.
            if float(np.std(segment)) < 0.01:
                return np.array(IMPOSTOR_VEC, dtype=np.float64)
            return np.array(OWNER_VEC, dtype=np.float64)

        monkeypatch.setattr(h.verification, "_embed", fake_embed)

        # 2.0 s loud owner audio (std ~ 0.07) + 1.5 s quiet attacker audio (std ~ 0.00247 < 0.003).
        t_owner = np.arange(32000, dtype=np.float32) / 16000.0
        t_attacker = np.arange(24000, dtype=np.float32) / 16000.0
        owner_pcm = (0.10 * np.sin(2 * np.pi * 220.0 * t_owner)).astype(np.float32)
        attacker_pcm = (0.0035 * np.sin(2 * np.pi * 440.0 * t_attacker)).astype(np.float32)
        spliced = np.concatenate([owner_pcm, attacker_pcm])

        stt_seen = []
        monkeypatch.setattr(hub, "_decode", lambda path: spliced)
        monkeypatch.setattr(h.stt, "transcribe_for_review",
                            lambda samples, names, lang: (stt_seen.append(samples.copy()) or "proceed", "en", False))

        status, _, raw = _http(port, "POST", "/v1/utterance", tok,
                               body=_make_wav(spliced), content_type="audio/wav")
        assert status == 200
        res = json.loads(raw)
        assert res["verification"] == "pass"
        assert stt_seen
        # Quiet attacker frames skipped by WeSpeaker must be zeroed before Whisper sees them.
        assert float(np.max(np.abs(stt_seen[0][32000:]))) == 0.0
    finally:
        h.stop.set()
        srv.shutdown()
        srv.server_close()


def test_sr2_05_delete_voiceprint_writes_audit_entry(tmp_path):
    h, srv, tok, port = _make_hub_server(tmp_path)
    try:
        ver_dir = tmp_path / "verification"
        ver_dir.mkdir(mode=0o700, exist_ok=True)
        profile = ver_dir / "voiceprint.json"
        profile.write_text(json.dumps({
            "model": speaker_verification.SHA256,
            "owner": OWNER_VEC,
            "bella": BELLA_VEC,
        }), encoding="utf-8")
        if os.name == "posix":
            os.chmod(profile, 0o600)
        h.verification = speaker_verification.SpeakerVerification(tmp_path)

        # Decided after review 2 and endorsed in review 3: deletion needs an explicit
        # confirmation. Without one the hub answers 409 and keeps the profile.
        status, _, raw = _http(port, "DELETE", "/v1/voiceprint", tok)
        assert status == 409
        assert json.loads(raw)["code"] == "confirmation_required"
        assert profile.is_file()

        status, _, _ = _http(port, "DELETE", "/v1/voiceprint", tok, {"confirmed": True})
        assert status == 200
        assert not profile.is_file()
        audit = tmp_path / "talkback.jsonl"
        assert audit.is_file() and "voiceprint" in audit.read_text(encoding="utf-8")
    finally:
        h.stop.set()
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# SR2-06 (High): hub_locked_down defaults off, doctor skips it, legacy SSH fails open
# ---------------------------------------------------------------------------

def test_sr2_06_doctor_warns_or_fails_when_client_not_locked_down(tmp_path, monkeypatch):
    cfg = {"hub": "hub", "device": "laptop", "local_speaker": False}
    (tmp_path / "config.local.json").write_text(json.dumps(cfg), encoding="utf-8")
    (tmp_path / "config.json").write_text(json.dumps({"spoken_log": False}), encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(diagnostics.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(diagnostics.routing, "settings", cfg)
    monkeypatch.setattr(diagnostics.routing, "host", "hub")
    monkeypatch.setattr(diagnostics.routing, "device", "laptop")
    monkeypatch.setattr(diagnostics.routing, "directory", ".voice-spool")
    monkeypatch.setattr(diagnostics.routing, "error", None)
    monkeypatch.setattr(diagnostics, "probe", lambda cmd, input=None: (True, json.dumps({"devices": []})))
    monkeypatch.setattr(diagnostics.installer, "targets", lambda h: [])
    if os.name == "nt":
        import windows_acl
        monkeypatch.setattr(windows_acl, "check_path", lambda path, inherited_ok=False: True)

    rep = diagnostics.report(tmp_path, lambda: True, str(tmp_path / "off"))
    lock_check = next(c for c in rep["checks"] if c["id"] == "hub.lock_down")
    assert lock_check["status"] in ("fail", "warn")


def test_sr2_06_legacy_forward_fails_closed_on_ssh_error(tmp_path, monkeypatch):
    monkeypatch.delenv("HEARWIRE_FROM_RELAY", raising=False)
    monkeypatch.setattr(hook_speak, "STATE", str(tmp_path / "state"))
    monkeypatch.setattr(hook_speak, "LOG", str(tmp_path / "hook.log"))
    monkeypatch.setattr(hook_speak, "FORWARD_HOST", "hub")
    monkeypatch.setattr(hook_speak, "FORWARD_ME", "laptop")
    monkeypatch.setattr(hook_speak.routing, "settings", {"hub": "hub", "device": "laptop", "hub_locked_down": False})
    monkeypatch.setattr(hook_speak.routing, "error", None)

    def failing_ssh(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="ssh", timeout=6)

    monkeypatch.setattr(hook_speak.subprocess, "run", failing_ssh)
    handled = hook_speak.forward_if_owned_elsewhere({
        "hook_event_name": "Stop",
        "session_id": "s1",
        "last_assistant_message": "Done.",
    })
    assert handled is True


# ---------------------------------------------------------------------------
# SR2-07 (Medium): Restricted relay rejects 'cloud' summary replies (merge bug)
# ---------------------------------------------------------------------------

def test_sr2_07_restricted_relay_accepts_cloud_summary_reply(tmp_path, monkeypatch):
    hub_store.initialize(tmp_path)
    cfg_path = tmp_path / "config.local.json"
    cfg_path.write_text(json.dumps({"summary": "off"}), encoding="utf-8")
    monkeypatch.setattr(talkback, "CONFIG", cfg_path)

    key = "c" * 32
    req = {"id": key, "at": time.time(), "to": "desk", "kind": "summary", "mode": "cloud", "model": None}
    (tmp_path / "inbox.jsonl").write_text(json.dumps(req) + "\n", encoding="utf-8")

    ok, data = talkback.apply_summary(req)
    assert ok is True and data == {"mode": "cloud", "model": None}
    assert json.loads(cfg_path.read_text(encoding="utf-8"))["summary"] == "cloud"

    # The restricted broker must accept the reply produced by apply_summary().
    res = relay_writes.dispatch(tmp_path, "desk", "reply", {
        "id": key, "kind": "reply", "status": "ok", "data": data,
    }, local=False)
    assert res == {"ok": True}


# ---------------------------------------------------------------------------
# SR2-08 (Medium): Windows ACL diagnostics & runtime verification gaps
# ---------------------------------------------------------------------------

@pytest.mark.skipif(os.name != "nt", reason="Windows NTFS ACL check")
def test_sr2_08_doctor_detects_permissive_child_acl_on_windows(tmp_path, monkeypatch):
    import windows_acl

    checkout = (tmp_path / "checkout").resolve()
    home = (tmp_path / "home").resolve()
    (checkout / "hook").mkdir(parents=True)
    (checkout / "config.json").write_text("{}", encoding="utf-8")
    cfg = {"local_speaker": False}
    (checkout / "config.local.json").write_text(json.dumps(cfg), encoding="utf-8")
    child_script = checkout / "hook" / "speak.py"
    child_script.write_text("# hook\n", encoding="utf-8")
    state = home / ".hearwire"
    state.mkdir(parents=True)

    windows_acl.harden_path(checkout)
    windows_acl.harden_path(state)
    # Grant Authenticated Users Modify on a child script (e.g. moved into checkout on same volume).
    grant = subprocess.run(["icacls.exe", str(child_script), "/grant", "*S-1-5-11:M"],
                           capture_output=True, timeout=WAIT_TIMEOUT, check=True)
    assert grant.returncode == 0
    assert windows_acl.check_path(checkout) is True
    assert windows_acl.check_path(child_script, inherited_ok=True) is False

    monkeypatch.setattr(diagnostics.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(diagnostics.routing, "settings", cfg)
    monkeypatch.setattr(diagnostics.routing, "host", "")
    monkeypatch.setattr(diagnostics.routing, "error", None)
    monkeypatch.setattr(diagnostics, "probe", lambda cmd, input=None: (True, ""))
    monkeypatch.setattr(diagnostics.installer, "targets", lambda h: [])

    rep = diagnostics.report(checkout, lambda: True, str(tmp_path / "off"))
    acl_check = next(c for c in rep["checks"] if c["id"] == "windows.acl.checkout")
    assert acl_check["status"] == "fail"


@pytest.mark.skipif(os.name != "nt", reason="Windows NTFS ACL check")
def test_sr2_08_windows_runtime_rejects_permissive_voiceprint_and_tokens(tmp_path):
    ver_dir = (tmp_path / "verification").resolve()
    ver_dir.mkdir(parents=True)
    profile = ver_dir / "voiceprint.json"
    profile.write_text(json.dumps({
        "model": speaker_verification.SHA256,
        "owner": OWNER_VEC,
        "bella": BELLA_VEC,
    }), encoding="utf-8")
    tokens = (tmp_path / "tokens.json").resolve()
    tokens.write_text(json.dumps({hashlib.sha256(b"tok").hexdigest(): {"device": "phone"}}), encoding="utf-8")

    for target in (profile, tokens):
        subprocess.run(["icacls.exe", str(target), "/grant", "*S-1-5-11:R"],
                       capture_output=True, timeout=WAIT_TIMEOUT, check=True)

    unblocked = []
    try:
        speaker_verification.SpeakerVerification(tmp_path).status()
        unblocked.append("voiceprint.json")
    except speaker_verification.VerificationUnavailable:
        pass
    try:
        hub_store.token_registry(tokens)
        unblocked.append("tokens.json")
    except ValueError:
        pass
    assert unblocked == []


# ---------------------------------------------------------------------------
# SR2-09 (Medium): Unauthenticated connection-slot starvation on HubServer
# ---------------------------------------------------------------------------

def test_sr2_09_unauthenticated_connections_cannot_starve_authenticated_client(tmp_path, monkeypatch):
    monkeypatch.setattr(hub_http, "PREAUTH_TIMEOUT", 2 * WAIT_TIMEOUT)
    h, srv, tok, port = _make_hub_server(tmp_path, connections=3, request_timeout=2 * WAIT_TIMEOUT)
    idle = []
    try:
        for _ in range(3):
            s = socket.create_connection(("127.0.0.1", port), timeout=WAIT_TIMEOUT)
            idle.append(s)
        wait_until(lambda: len(srv.awaiting_headers) == len(idle))
        status, _, _ = _http(port, "GET", "/v1/state", tok)
        assert status == 200
    finally:
        for s in idle:
            try:
                s.close()
            except OSError:
                pass
        h.stop.set()
        srv.shutdown()
        srv.server_close()


def test_preauth_capacity_and_partial_header_deadline(tmp_path, monkeypatch):
    from contextlib import ExitStack
    from types import SimpleNamespace

    assert hub_http.PREAUTH_TIMEOUT == 2
    now = time.monotonic()
    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr(hub_http, "time", clock)
    h, srv, tok, port = _make_hub_server(tmp_path, connections=2)
    rejected = []
    reject = srv.reject

    def record_rejection(request):
        rejected.append(request.gettimeout())
        reject(request)

    monkeypatch.setattr(srv, "reject", record_rejection)
    try:
        with ExitStack() as peers:
            for _ in range(hub_http.PREAUTH_SOCKETS):
                sock = peers.enter_context(socket.create_connection(("127.0.0.1", port), timeout=WAIT_TIMEOUT))
                sock.sendall(b"GET /v1/state HTTP/1.1\r\n")
            wait_until(lambda: len(srv.awaiting_headers) == hub_http.PREAUTH_SOCKETS)
            assert _http(port, "GET", "/v1/state", tok)[0] == 200
            assert rejected == [0.0]
            now += hub_http.PREAUTH_TIMEOUT + .01
            srv._wake()
            try:
                assert sock.recv(1) == b""
            except ConnectionResetError:
                # Expiring a socket with unread header bytes can send a reset.
                pass
    finally:
        h.stop.set()
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# SR2-10 (Low): Pairing URL path validation, auxiliary log cap, Cache-Control
# ---------------------------------------------------------------------------

def test_sr2_10_pairing_path_log_cap_and_cache_control(tmp_path):
    gaps = []
    try:
        pairing_url.checked_url("https://hub.example.ts.net/extra/path", "phone")
        gaps.append("pairing_url_allows_path")
    except ValueError:
        pass
    if auxiliary_log.LOG_CAP > 512 * 1024:
        gaps.append(f"auxiliary_log_cap={auxiliary_log.LOG_CAP}")

    h, srv, tok, port = _make_hub_server(tmp_path)
    try:
        status, headers, _ = _http(port, "GET", "/v1/state", tok)
        assert status == 200
        cc = {k.lower(): v for k, v in headers.items()}.get("cache-control", "")
        if "no-store" not in cc.lower():
            gaps.append("missing_cache_control_no_store")
    finally:
        h.stop.set()
        srv.shutdown()
        srv.server_close()
    assert gaps == []


# ---------------------------------------------------------------------------
# Re-verification findings (SR3-01..SR3-07)
# ---------------------------------------------------------------------------

def test_sr3_01_c1_controls_and_unicode_line_seps_blocked(monkeypatch):
    # 1. talkback.deliver must reject or strip C1 controls (e.g. 8-bit CSI 0x9b, OSC 0x9d).
    deliver_cmds = []
    monkeypatch.setattr(hook_inject, "foreground_agent", lambda pane: True)
    monkeypatch.setattr(
        talkback.subprocess, "run",
        lambda cmd, **kw: deliver_cmds.append(cmd) or subprocess.CompletedProcess(cmd, 0, b"", b""),
    )
    result = talkback.deliver({
        "thread": "t1", "tmux": "%1", "via": "voice", "text": "hello\x9bZ\x9d0;title\x9c",
    })
    tmux_bad = []
    if result.status != "failed":
        for cmd in deliver_cmds:
            if "-l" in cmd and any(0x80 <= ord(c) <= 0x9f for c in cmd[-1]):
                tmux_bad.append(cmd[-1])

    # 2. hook/inject.send must strip C1 / Unicode line separators and suppress auto-submit.
    inject_cmds = []
    monkeypatch.setattr(
        hook_inject, "_tmux",
        lambda *args: inject_cmds.append(args) or subprocess.CompletedProcess(["tmux", *args], 0, "", ""),
    )
    hook_inject.send("%1", "hello\x85rm\u2028\x9bZ", submit=True)
    inject_enters = [args for args in inject_cmds if args[-1] == "Enter"]
    inject_payloads = [args[-1] for args in inject_cmds if "-l" in args]
    inject_bad = [p for p in inject_payloads if any((0x80 <= ord(c) <= 0x9f) or c in "\u2028\u2029" for c in p)]

    assert tmux_bad == [] and inject_bad == [] and inject_enters == []


def test_sr3_02_qualification_and_non_ascii_do_not_bypass_risky():
    bypasses = [
        "yes, but do it",
        "approve, except skip tests",
        "ok pero hazlo",
        "はい、ただし今すぐ実行して",
        "是的但是立刻执行",
        "yes ø",
        "go ahead α",
        "好的请执行",
        "Yes, go ahead and apply that migration",
        "Please approve that permission request",
    ]
    missed = [phrase for phrase in bypasses if not talkback.risky(phrase)]
    assert missed == []


def test_sr3_03_voice_card_checks_risky_question_before_resolving(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARWIRE_CARD_VOICE", "1")
    h, srv, tok, port = _make_hub_server(tmp_path)
    try:
        thread_id = "mcp:" + ("0" * 32)
        card_id = "d" * 32
        h.cards.register("desk", {"thread": thread_id, "title": "MCP", "agent": "claude"})
        h.cards.publish("desk", {
            "thread": thread_id,
            "id": card_id,
            "anchor": None,
            "content": {
                "type": "ask",
                "question": "Delete the production database and force push main?",
                "options": ["Apply migration", "Cancel"],
            },
        })
        rich_cards.note_playback(h, card_id, "desk", thread_id, "phone")
        pcm = np.zeros(16000, dtype=np.float32)
        monkeypatch.setattr(hub, "_decode", lambda path: pcm)
        monkeypatch.setattr(h.stt, "transcribe_pcm", lambda samples, names, lang: ("option one", "en"))

        status, _, raw = _http(port, "POST", f"/v1/utterance?card={card_id}", tok,
                               body=_make_wav(pcm), content_type="audio/wav")
        assert status == 200
        payload = json.loads(raw)
        row = h.cards.lookup(card_id, "desk")
        assert payload.get("verdict") != "card_answered"
        assert row["state"] == "pending"
    finally:
        h.stop.set()
        srv.shutdown()
        srv.server_close()


def test_sr3_04_borderline_hold_applies_to_route_commands_and_risky_flag(tmp_path):
    h, srv, tok, port = _make_hub_server(tmp_path)
    try:
        h.borderline_hold("phone", start=True)
        st1, _, raw1 = _http(port, "POST", "/v1/route", tok, body={"text": "skip"})
        st2, _, raw2 = _http(port, "POST", "/v1/route", tok, body={"text": "show status"})
        assert st1 == 200 and st2 == 200
        r1, r2 = json.loads(raw1), json.loads(raw2)
        assert r1.get("verdict") != "skip" and r2.get("risky") is True
    finally:
        h.stop.set()
        srv.shutdown()
        srv.server_close()


def test_sr3_05_legacy_fallback_respects_other_active_speaker_on_ssh_error(tmp_path, monkeypatch):
    monkeypatch.delenv("HEARWIRE_FROM_RELAY", raising=False)
    monkeypatch.setattr(hook_speak, "STATE", str(tmp_path / "state"))
    monkeypatch.setattr(hook_speak, "LOG", str(tmp_path / "hook.log"))
    monkeypatch.setattr(hook_speak, "FORWARD_HOST", "hub")
    monkeypatch.setattr(hook_speak, "FORWARD_ME", "laptop")
    monkeypatch.setattr(hook_speak.routing, "settings", {"hub": "hub", "device": "laptop", "hub_locked_down": False})
    monkeypatch.setattr(hook_speak.routing, "directory", ".voice-spool")
    monkeypatch.setattr(hook_speak.routing, "error", None)

    # First call: hub reports audio is routed to "phone" (not "laptop"), unmuted, no policy.
    monkeypatch.setattr(
        hook_speak.subprocess, "run",
        lambda *a, **kw: subprocess.CompletedProcess([], 0, stdout="phone", stderr="hearwire-state 0 0\n"),
    )
    assert hook_speak.forward_if_owned_elsewhere({
        "hook_event_name": "Stop", "session_id": "s1", "last_assistant_message": "First.",
    }) is True

    # Next call: SSH times out. Laptop was NOT the selected speaker and must stay silent.
    def timeout(*a, **kw):
        raise subprocess.TimeoutExpired(cmd="ssh", timeout=6)

    monkeypatch.setattr(hook_speak.subprocess, "run", timeout)
    assert hook_speak.forward_if_owned_elsewhere({
        "hook_event_name": "Stop", "session_id": "s1", "last_assistant_message": "Private reply.",
    }) is True


@pytest.mark.skipif(os.name != "nt", reason="Windows NTFS ACL check")
def test_sr3_06_windows_runtime_checks_rich_relays_and_mcp_binding_acl(tmp_path):
    import mcp_backend

    rich_relays = (tmp_path / "rich-relays.json").resolve()
    rich_relays.write_text(json.dumps({
        hashlib.sha256(b"relaytok").hexdigest(): {"origin": "desk"},
    }), encoding="utf-8")
    binding = (tmp_path / "binding.json").resolve()
    binding.write_text(json.dumps({
        "origin": "desk", "thread": "mcp:" + ("0" * 32), "title": "T",
        "agent": "claude", "artifacts": str(tmp_path.resolve()), "expires": 9999999999,
    }), encoding="utf-8")

    for target in (rich_relays, binding):
        subprocess.run(["icacls.exe", str(target), "/grant", "*S-1-5-11:M"],
                       capture_output=True, timeout=WAIT_TIMEOUT, check=True)

    unblocked = []
    try:
        hub_store.token_registry(rich_relays)
        unblocked.append("rich-relays.json")
    except ValueError:
        pass
    try:
        mcp_backend._private_json(binding, credentials=False)
        unblocked.append("binding.json")
    except ValueError:
        pass
    assert unblocked == []


@pytest.mark.skipif(os.name != "nt", reason="Windows NTFS ACL check")
def test_sr3_06_windows_doctor_checks_desktop_adapters_and_tray_dir(tmp_path, monkeypatch):
    import windows_acl

    checkout = (tmp_path / "checkout").resolve()
    home = (tmp_path / "home").resolve()
    appdata = home / "AppData" / "Local"
    (checkout / "desktop" / "windows").mkdir(parents=True)
    (checkout / "agent_adapters").mkdir(parents=True)
    (checkout / "config.json").write_text("{}", encoding="utf-8")
    cfg = {"local_speaker": False, "no_hooks": True}
    (checkout / "config.local.json").write_text(json.dumps(cfg), encoding="utf-8")
    tray_script = checkout / "desktop" / "windows" / "app.py"
    tray_script.write_text("# tray\n", encoding="utf-8")
    adapter_script = checkout / "agent_adapters" / "__init__.py"
    adapter_script.write_text("# adapter\n", encoding="utf-8")
    state = home / ".hearwire"
    state.mkdir(parents=True)
    tray_dir = appdata / "Hearwire"
    tray_dir.mkdir(parents=True)
    dpapi = tray_dir / "tray.json.dpapi"
    dpapi.write_text("AAAA", encoding="utf-8")

    for directory in (checkout, state, tray_dir):
        windows_acl.harden_path(directory)
    for target in (tray_script, adapter_script, dpapi):
        subprocess.run(["icacls.exe", str(target), "/grant", "*S-1-5-11:M"],
                       capture_output=True, timeout=WAIT_TIMEOUT, check=True)

    monkeypatch.setenv("LOCALAPPDATA", str(appdata))
    monkeypatch.setattr(diagnostics.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(diagnostics.routing, "settings", cfg)
    monkeypatch.setattr(diagnostics.routing, "host", "")
    monkeypatch.setattr(diagnostics.routing, "error", None)
    monkeypatch.setattr(diagnostics, "probe", lambda cmd, input=None: (True, ""))
    monkeypatch.setattr(diagnostics.installer, "targets", lambda h: [])

    rep = diagnostics.report(checkout, lambda: True, str(tmp_path / "off"))
    acl_checks = {c["id"]: c["status"] for c in rep["checks"] if c["id"].startswith("windows.acl.")}
    assert acl_checks.get("windows.acl.checkout") == "fail"
    assert any(k != "windows.acl.checkout" and v == "fail" for k, v in acl_checks.items())


def test_sr3_07_unauth_401_does_not_hold_validator_for_body_drain(tmp_path, monkeypatch):
    monkeypatch.setattr(hub_http, "PREAUTH_WORKERS", 1)
    h, srv, tok, port = _make_hub_server(tmp_path, connections=4)
    s = None
    try:
        s = socket.create_connection(("127.0.0.1", port), timeout=WAIT_TIMEOUT)
        s.sendall(b"POST /v1/state HTTP/1.1\r\nHost: x\r\nContent-Length: 100\r\n\r\n")
        s.settimeout(WAIT_TIMEOUT)
        assert b"401" in s.recv(512)
        # The unauthenticated request already finished 401; its validator slot should not be held for a 50ms body drain.
        acquired = srv.validators.acquire(blocking=False)
        if acquired:
            srv.validators.release()
        assert acquired is True
    finally:
        if s is not None:
            try:
                s.close()
            except OSError:
                pass
        h.stop.set()
        srv.shutdown()
        srv.server_close()


def test_sr3_07_preauth_evicts_incomplete_before_ready_authenticated_socket(tmp_path, monkeypatch):
    monkeypatch.setattr(hub_http, "PREAUTH_TIMEOUT", 2 * WAIT_TIMEOUT)
    h, srv, tok, port = _make_hub_server(tmp_path, connections=4, request_timeout=2 * WAIT_TIMEOUT)
    held = 0
    partial = []
    evicted = threading.Event()
    reject = srv.reject

    def record_rejection(request):
        reject(request)
        evicted.set()

    monkeypatch.setattr(srv, "reject", record_rejection)
    try:
        # Hold all validator slots deterministically so complete sockets wait in awaiting_headers.
        while srv.validators.acquire(blocking=False):
            held += 1
        auth_sock = socket.create_connection(("127.0.0.1", port), timeout=WAIT_TIMEOUT)
        auth_sock.sendall(
            f"GET /v1/state HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {tok}\r\n\r\n".encode("ascii")
        )
        wait_until(lambda: any(row[3] for row in srv.awaiting_headers.copy().values()))

        # Now open PREAUTH_SOCKETS incomplete sockets; eviction should drop incomplete ones, not auth_sock.
        for _ in range(hub_http.PREAUTH_SOCKETS):
            s = socket.create_connection(("127.0.0.1", port), timeout=WAIT_TIMEOUT)
            s.sendall(b"GET /")
            partial.append(s)
        assert evicted.wait(WAIT_TIMEOUT)

        for _ in range(held):
            srv.validators.release()
        held = 0

        auth_sock.settimeout(WAIT_TIMEOUT)
        resp = auth_sock.recv(1024)
        auth_sock.close()
        assert resp.startswith(b"HTTP/1.0 200") or resp.startswith(b"HTTP/1.1 200")
    finally:
        for _ in range(held):
            srv.validators.release()
        for s in partial:
            try:
                s.close()
            except OSError:
                pass
        h.stop.set()
        srv.shutdown()
        srv.server_close()
