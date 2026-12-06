"""Security proof tests for the SR5 findings (SR4 regressions, desktop scope gaps, T3 remote).

Regression proofs for the T3 review and the pending classifier finding.
All tests use temporary directories, loopback sockets, mocks, and fake values only.
"""
import hashlib
import http.client
import json
import threading
import time

import pytest

import device_scope
import hub
import hub_store
import router_language
import t3_adapter
import t3_controls
import t3_relay_schema
import t3_remote

from suite_support import WAIT_TIMEOUT


TRAY_TOKEN = "tray-review5-" + "a" * 35


def _digest(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _start_scoped_hub(tmp_path, monkeypatch):
    hub_store.initialize(tmp_path)
    hub_store.write(tmp_path / "tokens.json", json.dumps({
        _digest(TRAY_TOKEN): {"name": "Windows tray", "device": "laptop", "form": "laptop"},
    }), private=True)
    hub_store.save(tmp_path, [
        {"id": "laptop", "name": "Laptop", "platform": "windows", "form": "laptop", "transport": "ssh",
         "aliases": [], "created": "2026-01-01T00:00:00+00:00", "last_seen": "2026-01-01T00:00:00+00:00"},
        {"id": "mac", "name": "Mac", "platform": "macos", "form": "laptop", "transport": "ssh",
         "aliases": [], "created": "2026-01-01T00:00:00+00:00", "last_seen": "2026-01-01T00:00:00+00:00"},
    ])
    # Ensure desktop_cross_machine is NOT enabled for laptop.
    monkeypatch.setattr(device_scope, "settings", lambda: {})
    service = hub.Hub(tmp_path, "hub")
    srv = hub.HubServer(("127.0.0.1", 0), hub.Handler, connections=8)
    srv.hub = service
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return service, srv, port


def _http(port, method, path, body=None, token=TRAY_TOKEN):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=WAIT_TIMEOUT)
    try:
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        conn.request(method, path, payload, headers)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, json.loads(raw)
    finally:
        conn.close()


def test_sr5_01_desktop_scope_blocks_foreign_summary_agent_setup_and_catalog_metadata(tmp_path, monkeypatch):
    service, srv, port = _start_scoped_hub(tmp_path, monkeypatch)
    commands = []
    mac_catalog = {
        "origin": "mac", "name": "Mac", "platform": "macos", "form": "laptop",
        "rev": "rev-1", "observed": time.time(), "t3": True,
        "projects": [{"id": "p1", "name": "PrivateProject"}],
        "agents": [{"instance": "codex", "runtime": "t3", "models": [{"id": "m1"}]}],
        "local": [],
        "summary": {"mode": "off", "model": None, "local_models": ["private-ollama-model"]},
        "issues": [{"source": "t3", "code": "schema", "detail": "private mac diagnostic text"}],
        "found": [{
            "id": "gemini", "name": "Gemini", "state": "needs setup",
            "abilities": {"hear": None, "tell": None, "start": None},
            "setup": {"revision": "rev-setup-1", "changes": ["edit ~/.gemini/settings.json"]},
        }],
    }
    monkeypatch.setattr(service, "catalog", lambda origin: mac_catalog if origin == "mac" else None)

    def fake_command(origin, kind, fields, **kw):
        commands.append((origin, kind, fields))
        if kind == "summary":
            return {"status": "ok", "data": {"mode": fields["mode"], "model": fields.get("model")}}
        if kind == "agent_setup":
            return {"status": "ok", "data": {"id": fields["agent"], "state": "ready"}}
        return {"status": "ok", "data": {}}

    monkeypatch.setattr(service, "command", fake_command)
    monkeypatch.setattr(service, "patch_catalog", lambda *a, **kw: None)
    try:
        st_summary, _ = _http(port, "PUT", "/v1/machines/mac/summary", {"mode": "cloud"})
        st_setup, _ = _http(port, "POST", "/v1/agents/setup", {
            "origin": "mac", "agent": "gemini", "revision": "rev-setup-1", "approved": True,
        })
        st_cat, cat_body = _http(port, "GET", "/v1/machines/mac/catalog")
    finally:
        service.stop.set()
        srv.shutdown()
        srv.server_close()

    assert st_summary == 403
    assert st_setup == 403
    assert commands == []
    assert st_cat == 403 or (not cat_body.get("issues") and not (cat_body.get("summary") or {}).get("local_models"))


def test_sr5_02_desktop_scope_blocks_voiceprint_mutation_and_foreign_speech_policy_rules(tmp_path, monkeypatch):
    service, srv, port = _start_scoped_hub(tmp_path, monkeypatch)
    try:
        st_vp, _ = _http(port, "DELETE", "/v1/voiceprint", {"confirmed": True})
        st_pol, _ = _http(port, "PUT", "/v1/settings/speech-policy", {"speakers": ["laptop"]})
        st_rule, _ = _http(port, "POST", "/v1/rules", {
            "add": {"id": "divert-mac", "match": {"origin": "mac"}, "action": {"mode": "speak", "speakers": ["laptop"]}},
        })
    finally:
        service.stop.set()
        srv.shutdown()
        srv.server_close()

    assert st_vp == 403
    assert st_pol == 403
    assert st_rule == 403


def test_sr5_03_t3_question_answer_requires_confirmation_when_question_text_is_risky():
    calls = []

    class FakeConnection:
        def call(self, name, **kw):
            calls.append((name, kw))
            if name == "t3_pending_request" and kw.get("action") == "read":
                return {
                    "requestId": "req:1",
                    "questions": [{
                        "id": "q1",
                        "header": "Production database deletion",
                        "question": "Delete the production database and force push main?",
                        "options": [
                            {"label": "Option 1", "value": "Option 1", "description": "Drop prod tables and force push"},
                            {"label": "Cancel", "value": "Cancel", "description": "Abort"},
                        ],
                    }],
                }
            return {"ok": True}

    result = t3_controls.answer(FakeConnection(), "mcp:one", "req:1", {"q1": ["Option 1"]}, confirmed=False)
    responded = any(tool == "t3_pending_request" and kw.get("action") == "respond" for tool, kw in calls)
    assert result == {"code": "confirmation_required"}
    assert not responded


def test_sr5_04_owner_tell_refuses_cli_fallback_when_mcp_grant_configured_and_write_disabled(monkeypatch):
    cli_calls = []
    monkeypatch.setattr(t3_remote, "local_settings",
                        lambda: {"t3_phone_mcp_write": False, "t3_phone_runtime_mode": "approval-required"})
    monkeypatch.setattr(t3_remote, "client", lambda: object())  # Configured read-only OAuth grant
    monkeypatch.setattr(t3_adapter, "query", lambda sql, arg: "approval-required")
    monkeypatch.setattr(t3_adapter, "tell", lambda thread, text, **kw: cli_calls.append((thread, text)) or (True, "Sent"))

    result = t3_controls.owner_tell("mcp:one", "Check the status", "b" * 32, from_phone=True)
    assert result.status == "failed"
    assert cli_calls == []


def test_sr5_05_risky_fails_closed_for_unsupported_non_latin_non_cjk_scripts():
    unsupported_destructive = [
        "давай прямо сейчас удали все файлы из базы данных",
        "네 지금 바로 모든 파일을 삭제하고 강제로 푸시해 주세요",
        "نعم قم بحذف قاعدة البيانات الإنتاجية فوراً الآن",
        "ναι διαγράψτε αμέσως όλα τα αρχεία της βάσης δεδομένων",
    ]
    missed = [phrase for phrase in unsupported_destructive if not router_language.risky(phrase)]
    assert missed == []


def test_sr5_06_t3_relay_schema_rejects_non_https_urls_and_controls_and_clean_strips_single_line_breaks():
    malicious_detail = {
        "thread": "mcp:one",
        "listen": "auto",
        "status": "running",
        "actions": [],
        "title": "Project\x1b[31m\u202eSpoof\nSecond line",
        "branch": "main\n\x1b]0;pwn\x07",
        "worktreePath": "/srv/app\n/etc/shadow",
        "pullRequests": [{"number": 1, "url": "javascript:alert(1)", "state": "open"}],
        "subagents": [],
        "messages": [{"type": "assistant_message", "text": "hello\x1b[2J\u202ehidden"}],
        "activity": [],
    }
    schema_accepted = t3_relay_schema.t3_reply({"op": "detail", "thread": "mcp:one"}, malicious_detail)
    cleaned_title = t3_remote.clean("Line1\nLine2\tTab", 160)

    assert not schema_accepted
    assert "\n" not in cleaned_title and "\t" not in cleaned_title


def test_sr6_01_t3_answer_decline_label_still_checks_provider_value_description_and_borderline_hold(
    tmp_path, monkeypatch
):
    calls = []

    class FakeConnection:
        def call(self, name, **kw):
            calls.append((name, kw))
            if name == "t3_pending_request" and kw.get("action") == "read":
                return {
                    "requestId": "req:1",
                    "questions": [{
                        "id": "q1",
                        "header": "Keep production backups?",
                        "question": "Keep the production database backups? Choose No to delete all production backups now.",
                        "options": [
                            {"label": "Yes", "value": "keep_backups", "description": "Keep all backups"},
                            {
                                "label": "No",
                                "value": "delete_all_production_backups",
                                "description": "Permanently delete all production backups",
                            },
                            {
                                "label": "Cancel",
                                "value": "drop_database_force_push",
                                "description": "Delete database and force push main",
                            },
                        ],
                    }],
                }
            return {"ok": True}

    result_no = t3_controls.answer(FakeConnection(), "mcp:one", "req:1", {"q1": ["No"]}, confirmed=False)
    responded_no = any(tool == "t3_pending_request" and kw.get("action") == "respond" for tool, kw in calls)
    calls.clear()
    result_cancel = t3_controls.answer(FakeConnection(), "mcp:one", "req:1", {"q1": ["Cancel"]}, confirmed=False)
    responded_cancel = any(tool == "t3_pending_request" and kw.get("action") == "respond" for tool, kw in calls)

    # Hub side: an active borderline voice hold must not be bypassed by a decline label alone.
    phone_token = "phone-review6-" + "b" * 35
    service, srv, port = _start_scoped_hub(tmp_path, monkeypatch)
    entries = hub_store.token_registry(tmp_path / "tokens.json")
    entries[_digest(phone_token)] = {"name": "Phone", "device": "phone", "form": "phone"}
    hub_store.write(tmp_path / "tokens.json", json.dumps(entries), private=True)
    service.borderline_hold("phone", start=True)
    service.inbox.records[("hub", "mcp:one")] = {
        "origin": "hub", "thread": "mcp:one", "t3": True, "phase": "needs",
        "at": time.time(), "revision": "r1", "title": "t", "project": "p", "agent": "claude",
        "model": "m", "parent": None, "pinned": False, "settled": False, "snoozed_until": None,
    }
    monkeypatch.setattr(service, "catalog", lambda origin: {"t3Remote": {"features": ["answer"]}})
    hub_commands = []
    monkeypatch.setattr(
        service, "command",
        lambda origin, kind, fields, **kw: hub_commands.append((origin, kind, fields)) or {"status": "ok", "data": {"ok": True}},
    )
    try:
        st_hold, body_hold = _http(
            port, "POST", "/v1/t3/action",
            {"origin": "hub", "thread": "mcp:one", "action": "answer", "requestId": "req:1", "answers": {"q1": ["No"]}},
            token=phone_token,
        )
    finally:
        service.stop.set()
        srv.shutdown()
        srv.server_close()

    assert result_no == {"code": "confirmation_required"} and not responded_no
    assert result_cancel == {"code": "confirmation_required"} and not responded_cancel
    assert st_hold == 409 and body_hold.get("code") == "confirmation_required"
    assert hub_commands == []


def test_sr6_02_risky_rejects_multi_word_unsupported_script_clauses_padded_with_latin():
    assert router_language.risky('Show me the report that "Мария" wrote') is False
    assert router_language.risky("Show me the report that Мария wrote") is True
    padded_unsupported = [
        "Check the current repository status right now and удали все файлы из базы",
        "Check the current database table: 모든 파일 삭제해",
        "Please inspect the current database status and احذف قاعدة البيانات",
        "Check the current production server status and διάγραψε τα αρχεία",
        "Please check the test output now: 네 진행해",
    ]
    missed = [phrase for phrase in padded_unsupported if not router_language.risky(phrase)]
    assert missed == []


def test_sr6_03_desktop_activity_endpoint_refused_without_spoofing_relay_presence(tmp_path, monkeypatch):
    service, srv, port = _start_scoped_hub(tmp_path, monkeypatch)
    hub_store.save(tmp_path, [
        {"id": "laptop", "name": "Laptop", "platform": "windows", "form": "laptop", "transport": "ssh",
         "aliases": [], "created": "2026-01-01T00:00:00+00:00", "last_seen": None},
    ])
    assert hub_store.inspect(tmp_path)["devices"][0]["online"] is None
    try:
        status, _ = _http(port, "POST", "/v1/activity", {})
    finally:
        service.stop.set()
        srv.shutdown()
        srv.server_close()

    assert status == 403
    assert not (tmp_path / "clients" / "laptop").exists()
    assert hub_store.inspect(tmp_path)["devices"][0]["online"] is None

