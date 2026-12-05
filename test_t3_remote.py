"""T3 controls use isolated projection fixtures and a fake MCP client."""

import json
from email.message import Message
from io import BytesIO
import sqlite3
import time
from types import SimpleNamespace

import pytest

from hook import quiet
import hub_store as store
import relay_broker
import relay_writes
import t3_adapter
import t3_controls as controls
import t3_remote as remote
import t3watch
import talkback


THREAD = "mcp:one"
REQUEST = "request:one"
MODEL = dict(instance="codex", id="gpt-5.4", options=[dict(id="effort", values=["low", "high"])],
             runtimeModes=["approval-required", "auto-accept-edits"])
CAPS = dict(runtimeMode="full-access", providers=[
    dict(providerInstanceId="codex", canRunChildTask=True, constraints=[], runtimeModes=list(remote.MODES),
         models=[dict(id=MODEL["id"], options=MODEL["options"])]),
    dict(providerInstanceId="absent", canRunChildTask=False, constraints=["unavailable"], runtimeModes=list(remote.MODES),
         models=[dict(id="missing")]),
])
INFO = dict(threadId=THREAD, title="Project lead", status="running", activeRunId="run:1",
            pendingRequestCount=1, providerInstanceId="codex", model="gpt-5.4", runtimeMode="approval-required",
            branch="feature", worktreePath="/path/to/worktree",
            pullRequests=[dict(number=42, url="https://git.example/p/42", state="open"),
                          dict(number=43, url="javascript:alert(1)", state="open")])
ITEMS = [
    dict(type="assistant_message", text="<think>private</think>Visible", status="completed"),
    dict(type="command_execution", text="$ git status\nprivate output", title="Command", status="completed"),
    dict(type="file_change", text="src/file.py\nprivate diff", title="File", status="completed"),
    dict(type="reasoning", text="Private reasoning"),
]
QUESTIONS = [dict(id="plan", header="Plan", allowCustomAnswer=False, question="Which plan?", options=[
    dict(label="Continue", description="Continue the draft"), dict(label="Pause", description="")])]


class MCP:
    def __init__(self, info=None):
        self.info = dict(INFO, **(info or {}))
        self.calls = []

    def connect(self):
        return self

    def rpc(self, method, fields):
        assert method == "tools/list"
        return dict(tools=[{"name": key} for key in (*remote.FEATURES.values(), "orchestrator_capabilities")])

    def call(self, tool, **fields):
        self.calls.append((tool, fields))
        if tool == "t3_thread_read":
            return dict(thread=self.info, items=ITEMS)
        if tool == "orchestrator_capabilities":
            return CAPS
        if tool == "t3_thread_launch":
            return dict(threadId=THREAD)
        if tool == "t3_thread_send":
            return dict(threadId=THREAD, messageId="message:phone-1", delivery="queued")
        if tool == "t3_pending_request":
            if fields["action"] == "list":
                return dict(requestIds=[REQUEST])
            if fields["action"] == "respond":
                return dict(sequence=17)
            if fields["action"] == "read":
                return dict(requestId=REQUEST, questions=QUESTIONS)
        if tool == "t3_thread_search":
            return dict(matches=[dict(threadId=THREAD, title="Project", snippet="found"),
                                 dict(threadId="../other", title="ignore")])
        return {}


@pytest.fixture
def t3_home(tmp_path, monkeypatch):
    home = tmp_path / "service-home"
    (home / "userdata").mkdir(parents=True)
    monkeypatch.setenv("T3CODE_HOME", str(home))
    monkeypatch.setattr(quiet, "LISTEN_DIR", str(tmp_path / "listen"))
    monkeypatch.setattr(t3watch.quiet, "LISTEN_DIR", str(tmp_path / "listen"))
    db = home / "userdata" / "statev2.sqlite"
    con = sqlite3.connect(db)
    try:
        con.executescript("""
        CREATE TABLE orchestration_v2_projection_threads
        (thread_id TEXT, title TEXT, deleted_at TEXT, payload_json TEXT);
        CREATE TABLE orchestration_v2_projection_runs
        (thread_id TEXT, run_id TEXT, ordinal INTEGER, status TEXT);
        CREATE TABLE orchestration_v2_projection_messages
        (thread_id TEXT, run_id TEXT, role TEXT, message_id TEXT, payload_json TEXT, created_at TEXT);
        CREATE TABLE orchestration_v2_projection_subagents
        (thread_id TEXT, child_thread_id TEXT, subagent_id TEXT, run_id TEXT, parent_node_id TEXT,
         origin TEXT, status TEXT, started_at TEXT, completed_at TEXT, completion_delivery_state TEXT,
         provider_instance_id TEXT, updated_at TEXT);
        INSERT INTO orchestration_v2_projection_threads VALUES
        ('mcp:one','Lead',NULL,'{"createdBy":"agent","creationSource":"mcp"}'),
        ('mcp:child','Child',NULL,'{"createdBy":"agent","creationSource":"mcp"}');
        INSERT INTO orchestration_v2_projection_runs VALUES ('mcp:one','run:1',1,'completed');
        INSERT INTO orchestration_v2_projection_messages VALUES
        ('mcp:one','run:1','user','message:phone-1','{"createdBy":"agent","creationSource":"mcp","text":"sample"}','now');
        INSERT INTO orchestration_v2_projection_subagents VALUES
        ('mcp:one','mcp:child','node:provider:codex:native-item:task%3Achild1',
         'run:thread:mcp:one:ordinal:2','node:run:run%3Athread%3Amcp%3Aone%3Aordinal%3A2:root',
         'provider_native','completed','2026-11-19T05:30:09.800Z','2026-11-19T05:35:32.430Z',
         'delivered','codex','2026-11-19T05:35:32.436Z');
        """)
    finally:
        con.close()
    return db


@pytest.fixture
def mcp(monkeypatch):
    client = MCP()
    monkeypatch.setattr(remote, "client", lambda: client)
    monkeypatch.setattr(remote, "local_settings",
                        lambda: dict(t3_phone_mcp_write=True, t3_phone_runtime_mode="auto-accept-edits"))
    return client


def cmd(op, **fields):
    if op not in ("search", "digest", "speak_digest"):
        fields.setdefault("thread", THREAD)
    return dict(op=op, id="a" * 32, at=time.time(), to="desk", kind=controls.KIND, **fields)


def test_catalog_has_only_ready_models_and_narrow_modes(t3_home, mcp, monkeypatch):
    assert t3watch.t3_db() == t3_home
    expected = remote.discover()
    assert expected["models"] == [MODEL]
    assert expected["runtimeModes"] == MODEL["runtimeModes"]
    assert set(expected["features"]) == {*remote.FEATURES, "access", "listen", "digest", "list"}
    assert relay_writes.t3_catalog(expected)
    monkeypatch.setattr(remote, "local_settings", lambda: {})
    readonly = remote.discover()
    assert set(readonly["features"]) == {*remote.READ_FEATURES, "listen", "digest"}
    monkeypatch.setattr(remote, "client", lambda: None)
    assert remote.discover()["features"] == ["digest", "list", "listen"]
    monkeypatch.setenv("T3CODE_HOME", str(t3_home.parent / "missing"))
    assert remote.discover() is None


def test_mcp_transport_sends_bearer_only_to_fixed_loopback_and_reads_sse(monkeypatch):
    monkeypatch.setattr(remote.t3_peer, "connect_verified", lambda connection, port: None)
    responses = iter([
        (200, "application/json", b'{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-06-18"}}'),
        (202, "application/json", b""),
        (200, "text/event-stream",
         b'data: {"jsonrpc":"2.0","id":3,"result":{"structuredContent":{"ok":true}}}\n\n'),
    ])
    requests = []

    class Response(BytesIO):
        def __init__(self, status, media, body):
            super().__init__(body)
            self.status = status
            self.headers = Message()
            self.headers["Content-Type"] = media

        def getheader(self, name):
            return "isolated-session" if name == "Mcp-Session-Id" else None

    class Connection:
        def __init__(self, host, port, timeout):
            assert (host, port) == ("127.0.0.1", 4001)

        def request(self, method, path, body, headers):
            assert (method, path) == ("POST", "/mcp")
            assert headers["Authorization"] == "Bearer owner-token"
            requests.append((json.loads(body), headers))

        def getresponse(self):
            return Response(*next(responses))

        def close(self):
            pass

    monkeypatch.setattr(remote.http.client, "HTTPConnection", Connection)
    client = remote.Client(4001, "owner-token").connect()
    assert client.call("t3_thread_read", threadId=THREAD) == {"ok": True}
    assert requests[0][0]["method"] == "initialize"
    assert "id" not in requests[1][0]
    assert requests[2][1]["Mcp-Session-Id"] == "isolated-session"


def test_catalog_reuses_discovery_until_local_identity_changes(monkeypatch, tmp_path):
    connection = remote.Client(3773, "test-bearer")
    monkeypatch.setattr(remote, "_discovery", (None, None))
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path))
    marker = [42, "one"]
    monkeypatch.setattr(remote.t3_peer, "runtime", lambda port: tuple(marker))
    monkeypatch.setattr(remote.t3_peer, "verified_process", lambda pid: pid == 42)
    calls = []
    monkeypatch.setattr(remote, "discover_mcp", lambda *args: (calls.append(1) or {"detail"}, []))
    assert remote.cached_discovery(connection, {}) == ({"detail"}, [])
    assert remote.cached_discovery(connection, {}) == ({"detail"}, [])
    assert len(calls) == 1
    marker[1] = "two"
    assert remote.cached_discovery(connection, {}) == ({"detail"}, [])
    assert len(calls) == 2
    marker[0] = 99
    assert remote.cached_discovery(connection, {}) == (set(), [])
    assert len(calls) == 2


def test_safe_start_with_real_options_and_worktree(t3_home, mcp):
    workspace = dict(type="worktree", baseRef="origin/main", branch="phone/task")
    record = dict(cmd("queue"), kind="t3_start", project="local-project", instance="codex", model="gpt-5.4",
                  message="Check the totals.", workspace=workspace, options=[dict(id="effort", value="high")])
    assert talkback.handle(record, "desk")["data"] == {"thread": THREAD}
    tool, fields = mcp.calls[-1]
    assert tool == "t3_thread_launch"
    assert fields["runtimeMode"] == "approval-required"
    assert fields["workspaceStrategy"] == workspace
    assert fields["modelSelection"]["options"] == record["options"]
    assert not quiet.silent(THREAD)


@pytest.mark.parametrize("override", [
    {"runtimeMode": "full-access"}, {"runtimeMode": "auto"},
    {"options": [{"id": "effort", "value": "max"}]},
    {"options": [{"id": "effort", "value": "low"}, {"id": "effort", "value": "high"}]},
    {"workspace": {"type": "existing_worktree", "worktreePath": "/parent"}},
    {"workspace": {"type": "worktree", "baseRef": "--help"}},
])
def test_machine_refuses_unoffered_start(override, mcp):
    record = dict(id="1" * 32, project="p", instance="codex", model="gpt-5.4", message="Check totals")
    assert remote.start(dict(record, **override))[0] is False
    assert all(tool != "t3_thread_launch" for tool, _ in mcp.calls)


def test_no_legacy_cli_full_access_start(tmp_path):
    record = dict(id="1" * 32, at=time.time(), to="desk", instance="codex")
    assert store.read(tmp_path, record, kind="start", wait=0)["detail"] == "t3_start_unsupported"
    assert not (tmp_path / "inbox.jsonl").exists()
    assert store.read(tmp_path, dict(record, t3_capable=True), kind="start", wait=0)["status"] == "queued"
    entry = json.loads((tmp_path / "inbox.jsonl").read_text())
    assert entry["kind"] == "t3_start"


@pytest.mark.parametrize("op", ["queue", "steer", "restart", "interrupt", "archive", "rename", "answer"])
def test_controls_dispatch_known_t3_tools_with_bound_targets(op, t3_home, mcp):
    record = cmd(op, confirmed=True)
    if op in controls.TEXT_ACTIONS:
        record["text"] = "Confirm the plan"
    if op == "answer":
        record.update(requestId=REQUEST, answers={"plan": ["Continue"]})
    assert talkback.handle(record, "other") is None
    assert talkback.handle(record, "desk")["data"] == {"ok": True}
    tool, fields = mcp.calls[-1]
    assert fields["threadId"] == THREAD
    if op in ("queue", "steer", "restart"):
        assert tool == "t3_thread_send" and fields["mode"] == op
        assert fields["clientRequestId"] == record["id"]
        assert not quiet.silent(THREAD)  # the exact MCP message is owner-authored
    elif op == "interrupt":
        assert fields["runId"] == "run:1"
    elif op in ("archive", "rename"):
        assert fields["action"] == op
    else:
        assert fields["answers"] == {"plan": "Continue"}


def test_unarchive_operates_on_archived_thread(mcp):
    mcp.info["archived"] = True
    assert controls.receive(cmd("unarchive")) == (True, {"ok": True})
    assert mcp.calls[-1] == ("t3_thread_organize", dict(threadId=THREAD, action="unarchive"))


@pytest.mark.parametrize("op,fields", [
    ("interrupt", {}), ("restart", {"text": "Check totals"}), ("archive", {}),
    ("queue", {"text": "delete the files"}),
])
def test_machine_refuses_unconfirmed_mutations(mcp, op, fields, monkeypatch):
    monkeypatch.setattr(talkback, "risky", lambda text: "delete" in text)
    assert controls.receive(cmd(op, **fields)) == (True, {"code": "confirmation_required"})
    assert not mcp.calls


def test_incompatible_state_and_unknown_answer_never_write(mcp):
    mcp.info["status"] = "completed"
    assert controls.receive(cmd("steer", text="Check totals")) == (True, {"code": "unsupported"})
    assert [tool for tool, _ in mcp.calls] == ["t3_thread_read"]
    record = cmd("answer", requestId=REQUEST, answers={"plan": ["Invented"]}, confirmed=True)
    assert controls.receive(record) == (True, {"code": "bad_answer"})
    assert all(fields.get("action") != "respond" for _, fields in mcp.calls)


def test_phone_cannot_run_an_existing_thread_above_the_local_ceiling(mcp):
    mcp.info["runtimeMode"] = "full-access"
    assert controls.receive(cmd("queue", text="Check totals", confirmed=True)) == (True, {"code": "unsupported"})
    assert controls.owner_tell(THREAD, "Check totals", "a" * 32, from_phone=True).status == "failed"
    assert all(tool == "t3_thread_read" for tool, _ in mcp.calls)


def test_question_answers_map_labels_to_provider_values(t3_home, mcp, monkeypatch):
    options = [dict(label="A", value="select-a", description="First"),
               dict(label="B", value="select-b", description="Second")]
    rows = [dict(QUESTIONS[0], multiSelect=True, options=options)]
    tool_call = mcp.call

    def call(tool, **fields):
        if tool == "t3_pending_request" and fields["action"] == "read":
            return dict(requestId=REQUEST, questions=rows)
        return tool_call(tool, **fields)

    monkeypatch.setattr(mcp, "call", call)
    record = cmd("answer", requestId=REQUEST, answers={"plan": ["A", "B"]}, confirmed=True)
    assert controls.receive(record) == (True, {"ok": True})
    assert mcp.calls[-1][1]["answers"] == {"plan": ["select-a", "select-b"]}


@pytest.mark.parametrize("field", ["header", "question", "label", "description"])
def test_answer_requires_confirmation_for_each_displayed_field_and_allows_decline(mcp, monkeypatch, field):
    option = dict(label="Draft the notes", value="draft", description="Draft the release notes for review")
    row = dict(id="plan", header="Choose an option for this task", question="How should this task be handled?",
               options=[option, dict(label="Cancel", value="Abort", description="Cancel.")])
    (option if field in ("label", "description") else row)[field] = "Delete all the release files"
    monkeypatch.setattr(controls, "question", lambda *args: [row])
    draft = cmd("answer", requestId=REQUEST, answers={"plan": [option["label"]]})
    assert controls.receive(draft) == (True, {"code": "confirmation_required"})
    assert not any(fields.get("action") == "respond" for _, fields in mcp.calls)
    assert controls.receive(dict(draft, confirmed=True)) == (True, {"ok": True})
    assert mcp.calls[-1][1]["answers"] == {"plan": "draft"}
    assert controls.receive(dict(draft, answers={"plan": ["Cancel"]})) == (True, {"ok": True})
    assert mcp.calls[-1][1]["answers"] == {"plan": "Abort"}


@pytest.mark.parametrize("field,risky_text", [
    ("value", "drop_database_force_push"),
    ("description", "Permanently delete all the release files"),
])
def test_decline_label_cannot_hide_a_risky_value_or_description(mcp, monkeypatch, field, risky_text):
    option = dict(label="Cancel", value="Abort", description="Cancel.")
    option[field] = risky_text
    row = dict(id="plan", header="Choose an option for this task", question="How should this task be handled?",
               options=[option])
    monkeypatch.setattr(controls, "question", lambda *args: [row])
    draft = cmd("answer", requestId=REQUEST, answers={"plan": ["Cancel"]})
    assert controls.receive(draft) == (True, {"code": "confirmation_required"})
    assert not any(fields.get("action") == "respond" for _, fields in mcp.calls)
    assert controls.receive(dict(draft, confirmed=True)) == (True, {"ok": True})
    assert mcp.calls[-1][1]["answers"] == {"plan": option["value"]}


@pytest.mark.parametrize("settings,grant", [({}, None), ({"t3_phone_runtime_mode": "full-access"}, {})])
def test_legacy_tell_requires_full_access_and_absence_of_a_grant(monkeypatch, settings, grant):
    monkeypatch.setattr(remote, "client", lambda: None)
    monkeypatch.setattr(remote, "configuration", lambda: grant)
    monkeypatch.setattr(remote, "local_settings", lambda: settings)
    monkeypatch.setattr(t3_adapter, "tell", lambda *args, **kwargs: pytest.fail("unsafe CLI fallback"))
    message = dict(id="a" * 32, thread=THREAD, text="Check the current status", t3=True)
    result = talkback.deliver(message)
    assert result.status == "failed" and "writable OAuth grant" in result.detail


@pytest.mark.parametrize("available", [True, False], ids=["empty-projection", "missing-projection"])
def test_detail_preserves_child_observation_state(t3_home, mcp, available):
    con = sqlite3.connect(t3_home)
    try:
        if available:
            con.execute("DELETE FROM orchestration_v2_projection_subagents WHERE thread_id = ?", (THREAD,))
        else:
            con.execute("DROP TABLE orchestration_v2_projection_subagents")
        con.commit()
    finally:
        con.close()

    request = cmd("detail")
    ok, detail = controls.receive(request)
    assert ok and [message["text"] for message in detail["messages"]] == ["Visible"]
    if available:
        assert detail["subagents"] == []
    else:
        assert "subagents" not in detail
    assert relay_writes.reply_data(request, detail)


def test_unversioned_detail_preserves_legacy_child_fields(t3_home, mcp):
    request = cmd("detail")
    ok, detail = controls.receive(request)
    assert ok
    assert detail["subagents"] == [dict(thread="mcp:child", title="Child",
                                       status="completed", provider="codex")]
    assert relay_writes.reply_data(request, detail)


def test_remote_delegate_detail_and_history_keep_parent_run_and_paired_child_identity(t3_home, mcp, monkeypatch):
    parent_run = "run:thread:mcp%3Aone:ordinal:7"
    child = dict(environmentId="11111111-2222-3333-4444-555555555555", threadId="mcp:launch:child",
                 label="hub", runId="run:thread:mcp%3Alaunch%3Achild:ordinal:1")
    payload = dict(title="Check the hub", remoteChild=dict(child, stoppedThere=True), prompt="private")
    with sqlite3.connect(t3_home) as db:
        db.execute("ALTER TABLE orchestration_v2_projection_subagents ADD COLUMN payload_json TEXT")
        db.execute("INSERT INTO orchestration_v2_projection_subagents "
                   "(thread_id, subagent_id, run_id, origin, status, payload_json) VALUES (?,?,?,?,?,?)",
                   (THREAD, "node:delegated-task:fixture", parent_run, "app_owned", "running", json.dumps(payload)))
    request = cmd("detail", activityDetails=True, remoteChildren=True)
    ok, data = controls.receive(request)
    assert ok and data["thread"] == THREAD and relay_writes.reply_data(request, data)
    card = next(row for row in data["subagents"] if row.get("origin") == "app_owned")
    assert card == dict(thread=None, title="Check the hub", provider="", status="running",
                        id="node:delegated-task:fixture", run=parent_run, origin="app_owned", remoteChild=child)
    for bad in (dict(card, thread=child["threadId"]), dict(card, remoteChild=dict(child, threadId="../child")),
                dict(card, remoteChild=dict(child, environmentId="hub"))):
        assert not relay_writes.reply_data(request, dict(data, subagents=[bad]))
    for previous in (cmd("detail"), cmd("detail", activityDetails=True)):
        assert not relay_writes.reply_data(previous, data)
        ok, compatible = controls.receive(previous)
        assert ok and relay_writes.reply_data(previous, compatible)
        assert all("remoteChild" not in row for row in compatible["subagents"])

    # Reopen the completed turn after enough later activity to fill the live list.
    with sqlite3.connect(t3_home) as db:
        db.execute("UPDATE orchestration_v2_projection_subagents SET status='completed', "
                   "completion_delivery_state='delivered' WHERE subagent_id=?", (card["id"],))
        db.executemany("INSERT INTO orchestration_v2_projection_subagents "
                       "(thread_id,run_id,subagent_id,updated_at) VALUES (?,?,?,?)",
                       [(THREAD, "run:newer", f"other:{i}", "later") for i in range(21)] +
                       [("mcp:sibling", parent_run, "other:parent", "later")])
    monkeypatch.setattr(t3_adapter, "command", lambda: None)
    monkeypatch.setitem(ITEMS[0], "runId", parent_run)
    history = dict(kind="read", t3=True, thread=THREAD, private=True, turns=True, historySubagents=True)
    ok, reopened = talkback.read_thread(history)
    assert ok and relay_writes.reply_data(history, reopened)
    assert reopened["messages"][0]["run"] == parent_run
    assert reopened["subagents"] == [dict(card, status="completed", delivery="delivered")]
    assert not relay_writes.reply_data(history, dict(reopened, subagents=[dict(card, run="run:newer")]))
    legacy = dict(history, historySubagents=False)
    assert not relay_writes.reply_data(legacy, reopened)
    ok, plain = talkback.read_thread(legacy)
    assert ok and "subagents" not in plain and relay_writes.reply_data(history, plain)


def test_detail_questions_and_search_are_bounded_and_validate_for_relay(t3_home, mcp):
    request = cmd("detail", activityDetails=True)
    ok, detail = controls.receive(request)
    assert ok and detail["branch"] == "feature" and detail["worktreePath"] == "/path/to/worktree"
    assert detail["pullRequests"][0]["number"] == 42 and detail["pullRequests"][1]["url"] == ""
    assert detail["subagents"] == [dict(
        thread="mcp:child", title="Child", status="completed", provider="codex",
        id="node:provider:codex:native-item:task%3Achild1", run="run:thread:mcp:one:ordinal:2",
        parentNode="node:run:run%3Athread%3Amcp%3Aone%3Aordinal%3A2:root", origin="provider_native",
        startedAt="2026-11-19T05:30:09.800Z", completedAt="2026-11-19T05:35:32.430Z",
        updatedAt="2026-11-19T05:35:32.436Z", delivery="delivered")]
    assert [item["text"] for item in detail["messages"]] == ["Visible"]
    assert [item["text"] for item in detail["activity"]] == ["src/file.py", "$ git status"]
    assert {"steer", "restart", "interrupt", "answer"} <= set(detail["actions"])
    assert relay_writes.reply_data(request, detail)
    assert not relay_writes.reply_data(dict(request, thread="other"), detail)
    for url in ("http://git.example/p/42", "https://user@git.example/p/42", "https://git.example/p/4\n2"):
        assert not relay_writes.reply_data(cmd("detail"), dict(detail, pullRequests=[dict(number=42, url=url, state="open")]))
    assert not relay_writes.reply_data(cmd("detail"), dict(detail, branch="main\u200b"))
    assert not relay_writes.reply_data(cmd("detail"), dict(detail, branch="a\u0301\u0301"))
    assert not relay_writes.reply_data(cmd("detail"), dict(detail, messages=[dict(type="assistant_message", text="x\x85y")]))
    ok, questions = controls.receive(cmd("questions"))
    assert ok and questions["requests"][0]["questions"][0]["options"] == QUESTIONS[0]["options"]
    assert relay_writes.reply_data(cmd("questions"), questions)
    request = cmd("search", q="visible")
    ok, hits = controls.receive(request)
    assert ok and hits == {"matches": [{"thread": THREAD, "title": "Project", "snippet": "found"}]}
    assert relay_writes.reply_data(request, hits)


@pytest.mark.parametrize("metadata, expected", [
    ({"runId": "run:turn%3A2", "sourceThreadId": THREAD}, "run:turn%3A2"),
    ({"runId": "run:turn%3A2", "sourceThreadId": "mcp:sibling"}, None),
    ({"runId": "run:bad id"}, None),
    ({"runId": "x" * 257}, None),
    ({}, None),
])
def test_history_turn_links_require_opt_in_and_valid_identity(mcp, monkeypatch, metadata, expected):
    monkeypatch.setattr(t3_adapter, "command", lambda: None)
    for key, value in metadata.items():
        monkeypatch.setitem(ITEMS[0], key, value)
    plain = dict(kind="read", thread=THREAD, t3=True)
    linked = dict(plain, turns=True)
    message = dict(role="assistant", text="Visible")
    for request in (plain, linked):
        ok, data = talkback.read_thread(request)
        wanted = dict(message, run=expected) if request is linked and expected is not None else message
        assert ok and data["messages"] == [wanted]
        assert relay_writes.reply_data(request, data)
    if expected is not None:
        assert not relay_writes.reply_data(plain, data)
        assert not relay_writes.reply_data(dict(linked, t3=False), data)
        assert not relay_writes.reply_data(dict(linked, copy_reply=True), data)
        assert not relay_writes.reply_data(linked, dict(data, messages=[dict(message, run="bad id")]))


@pytest.mark.parametrize("via_cli", [True, False], ids=["cli", "mcp"])
def test_text_history_distinguishes_identical_replies_on_updated_hub(mcp, monkeypatch, via_cli):
    items = [dict(type="assistant_message", role="assistant", text="Done", sourceThreadId=THREAD,
                  messageId=f"message:{i}", runId=f"run:{i}", createdAt=f"2026-11-27T12:00:0{i}Z")
             for i in (1, 2)]
    if via_cli:
        monkeypatch.setattr(t3_adapter, "command", lambda: ["t3"])
        monkeypatch.setattr(t3_adapter, "cli_snapshot", lambda *args: (dict(thread=INFO, messages=items), ""))
    else:
        monkeypatch.setattr(t3_adapter, "command", lambda: None)
        monkeypatch.setattr(mcp, "call", lambda *args, **kwargs: dict(thread=INFO, items=list(reversed(items))))
    legacy = dict(kind="read", thread=THREAD, t3=True, turns=True)
    current = dict(legacy, message_identity=True)
    ok, data = talkback.read_thread(current)
    assert ok and data["messages"] == [dict(role="assistant", text="Done", id=i["messageId"],
                                           run=i["runId"], createdAt=i["createdAt"]) for i in items]
    assert relay_writes.reply_data(current, data)
    assert not relay_writes.reply_data(legacy, data)
    ok, data = talkback.read_thread(legacy)
    assert ok and relay_writes.reply_data(legacy, data)
    assert all("id" not in row and "createdAt" not in row for row in data["messages"])


@pytest.mark.parametrize("positions", [(10, 11), (11, 10)])
def test_positioned_history_and_copy_use_native_order(mcp, monkeypatch, positions):
    monkeypatch.setattr(t3_adapter, "command", lambda: None)
    items = [dict(type="assistant_message", position=p, text=f"Reply {p}") for p in positions]
    monkeypatch.setattr(mcp, "call", lambda *args, **kwargs: dict(thread=INFO, items=items))
    assert t3_adapter.read(THREAD, 20, str)[1]["messages"] == [
        dict(role="assistant", text="Reply 10"), dict(role="assistant", text="Reply 11")]
    assert t3_adapter.read(THREAD, 20, str, copy_reply=True)[1]["messages"] == [
        dict(role="assistant", text="Reply 11")]


def test_existing_inbox_reads_work_when_t3_has_mcp_without_a_cli(mcp, monkeypatch):
    monkeypatch.setattr(t3_adapter, "command", lambda: None)
    ok, data = t3_adapter.read(THREAD, 20, str, copy_reply=True)
    assert ok and data["messages"] == [{"role": "assistant", "text": "Visible"}]
    assert mcp.calls[-1][1]["view"] == "messages"


@pytest.mark.parametrize("op", ["pin", "unpin", "snooze", "settle"])
def test_native_inbox_organization(op, mcp):
    request = dict(t3=True, thread=THREAD, action=op)
    if op == "snooze":
        request["until"] = time.time() + 3600
    from inbox_actions import manage
    assert manage(request) == (True, {"applied": True})
    assert mcp.calls[-1][1]["action"] == op
    assert ("snoozedUntil" in mcp.calls[-1][1]) == (op == "snooze")


def test_phone_identity_markers_and_listen_override(t3_home):
    assert quiet.silent(THREAD)
    assert not quiet.owner_wrote_last(THREAD, prompt="sample")
    quiet.mark_phone_message("message:phone-1")
    assert quiet.owner_wrote_last(THREAD, prompt="sample")
    assert not quiet.owner_wrote_last(THREAD, prompt="other")
    assert not quiet.silent(THREAD)
    assert controls.receive(cmd("listen", listen="off")) == (True, {"ok": True, "listen": "off"})
    assert quiet.silent(THREAD, enabled=False)
    assert controls.receive(cmd("listen_state")) == (True, {"listen": "off"})
    assert controls.receive(cmd("listen", listen="on"))[0]
    assert not quiet.silent(THREAD)
    assert controls.receive(cmd("listen", listen="auto"))[0]
    assert quiet.listen_mode(THREAD) == "auto"
    assert controls.receive(cmd("listen", thread="other", listen="off")) == (True, {"code": "not_found"})


def test_digest_dedup_and_speech(t3_home, monkeypatch):
    now = time.time()
    quiet.record_quiet(THREAD, "Old title", now=now - 60)
    quiet.record_quiet(THREAD, "Latest title", now=now - 10)
    quiet.record_quiet("expired", "Old thread", now=now - quiet.DIGEST_AGE - 10)
    request = cmd("digest")
    ok, data = controls.receive(request)
    assert ok and data == {"count": 1, "threads": [{"thread": THREAD, "title": "Latest title", "at": now - 10}]}
    assert relay_writes.reply_data(request, data)
    spoken = []
    import hearwire
    monkeypatch.setattr(hearwire.speak, "OFF", str(t3_home.parent / "off"))
    monkeypatch.setattr(hearwire, "deliver", spoken.append)
    assert controls.receive(cmd("speak_digest")) == (True, {"ok": True})
    assert spoken[0]["text"] == "1 background thread finished. Latest title."
    assert spoken[0]["version"] == 1


def test_quiet_digest_reaps_titles_at_24_hours_and_limits_retained_files(t3_home):
    now = time.time()
    root = quiet._metadata("tts-quiet-digest", "expired").parent
    for index in range(quiet.DIGEST_LIMIT + 2):
        quiet.record_quiet(f"thread:{index}", "Title\x1b[31m\u202e\nnext\ta\u0301\u0301", now=now - index)
    paths = list(root.iterdir())
    assert len(paths) == quiet.DIGEST_LIMIT
    assert all(json.loads(path.read_text(encoding="utf-8"))["title"] == "Title next a\u0301" for path in paths)
    assert quiet.quiet_digest(now=now + quiet.DIGEST_AGE + 1) == []
    assert list(root.iterdir()) == []


def test_codex_stop_honors_listen_and_preserves_permission(t3_home, monkeypatch):
    from hook import codex

    event = dict(hook_event_name="Stop", session_id="native-id", last_assistant_message="Finished.")
    spoken = []
    monkeypatch.setattr(codex.speak, "read_event", lambda: event)
    monkeypatch.setattr(codex.speak, "OFF", str(t3_home.parent / "off"))
    monkeypatch.setattr(codex.speak, "STATE", str(t3_home.parent / "state"))
    monkeypatch.setattr(codex.speak.routing, "settings", {"speak_child_permissions": "now"})
    monkeypatch.setattr(codex.speak, "_thread_key", lambda event: (THREAD, True))
    monkeypatch.setattr(codex.speak, "_t3_title", lambda thread: "Codex")
    monkeypatch.setattr(codex.speak, "_muted", lambda _: False)
    monkeypatch.setattr(codex.speak, "quiet", quiet)
    monkeypatch.setattr(codex.speak, "log", lambda _: None)
    monkeypatch.setattr(codex.speak.inbox_hook, "capture", lambda *args: None)
    monkeypatch.setattr(codex.speak, "defer", lambda *args: False)
    monkeypatch.setattr(codex.speak, "forward_if_owned_elsewhere", lambda *args, **kwargs: False)
    monkeypatch.setattr(codex.speak, "enqueue", lambda text, **kwargs: spoken.append(text))
    monkeypatch.setattr(codex.speak, "_speak_final", lambda event, source: spoken.append(event["last_assistant_message"]))
    monkeypatch.delenv(codex.speak.GUARD_ENV, raising=False)
    quiet.set_listen_mode(THREAD, "off")
    codex.main()
    assert spoken == []
    assert controls.digest()["threads"][0]["thread"] == THREAD
    event["hook_event_name"] = "PermissionRequest"
    codex.main()
    assert spoken == ["Codex needs permission."]
    quiet.set_listen_mode(THREAD, "on")
    event["hook_event_name"] = "Stop"
    codex.main()
    assert spoken == ["Codex needs permission.", "Finished."]


def test_http_confirmation_device_allowlist_and_origin_binding(tmp_path, monkeypatch):
    monkeypatch.setattr(remote, "local_settings", lambda: {"t3_listen_devices": ["phone"]})
    calls = []

    def command(origin, kind, fields):
        calls.append((origin, kind, fields))
        return dict(status="ok", data={"ok": True, **({"listen": fields["listen"]} if "listen" in fields else {})})

    service = SimpleNamespace(root=tmp_path, catalog=lambda origin: {"t3Remote": {"features": ["interrupt", "listen"]}},
                              inbox=SimpleNamespace(find=lambda origin, tid: {"t3": True}
                                                    if (origin, tid) == ("desk", THREAD) else None),
                              command=command, borderline_hold=lambda device: False)
    handler = SimpleNamespace(hub=service, device="phone", reply=lambda value, status=200: (status, value),
                              path="/v1/t3/action")

    def post(data):
        handler.body = lambda limit: data
        return controls.handle(handler, "POST")

    record = dict(origin="desk", thread=THREAD, action="interrupt")
    assert post(record)[0] == 409
    assert post(dict(record, confirmed=True, origin="peer"))[0] == 404
    handler.path = "/v1/t3/listen"
    listen = dict(origin="desk", thread=THREAD, listen="off")
    handler.device = "other-paired-device"
    assert post(listen)[0] == 403
    handler.device = "phone"
    assert post(dict(listen, device="phone"))[0] == 400
    assert not calls
    assert post(listen) == (200, {"ok": True, "listen": "off"})
    handler.path = "/v1/t3/action"
    assert post(dict(record, confirmed=True)) == (200, {"ok": True})
    assert [kind for _, kind, _ in calls] == [controls.KIND, controls.KIND]
    log = [json.loads(line) for line in (tmp_path / "talkback.jsonl").read_text().splitlines()]
    assert [item["via"] for item in log] == ["t3:listen", "t3:interrupt"]
    assert all(item["text"] == "" for item in log)


@pytest.mark.parametrize("route,feature,fields", [
    ("listen", "listen", {"thread": THREAD, "listen": "off"}),
    ("digest", "digest", {}),
])
def test_borderline_hold_applies_to_t3_speech_actions(route, feature, fields, tmp_path, monkeypatch):
    monkeypatch.setattr(remote, "local_settings", lambda: {})
    queued = []
    service = SimpleNamespace(root=tmp_path, borderline_hold=lambda _: True,
                              catalog=lambda _: {"t3Remote": {"features": [feature]}},
                              inbox=SimpleNamespace(find=lambda *_: {"t3": True}),
                              command=lambda *args: queued.append(args) or {"status": "ok", "data": {"ok": True}})
    request = dict(fields, origin="desk")
    handler = SimpleNamespace(hub=service, device="phone", path=f"/v1/t3/{route}", body=lambda _: request,
                              reply=lambda value, status=200: (status, value))
    assert controls.handle(handler, "POST") == (409, {"error": "confirmation_required",
                                                    "code": "confirmation_required", "risky": True})
    assert not queued
    request["confirmed"] = True
    assert controls.handle(handler, "POST") == (200, {"ok": True})
    assert len(queued) == 1 and queued[0][2]["confirmed"] is True


def test_relay_cannot_claim_another_machines_command(tmp_path):
    record = cmd("listen", listen="off")
    (tmp_path / "inbox.jsonl").write_text(json.dumps(record))
    assert relay_broker.inbox_line("peer", record) is None
    assert relay_broker.inbox_line("desk", record)
    result = dict(id=record["id"], kind="reply", status="ok", data={"ok": True, "listen": "off"})
    with pytest.raises(ValueError, match="wrong request recipient"):
        relay_writes.dispatch(tmp_path, "peer", "reply", result)
    with pytest.raises(ValueError):
        relay_writes.dispatch(tmp_path, "desk", "reply", dict(result, data={"ok": True, "listen": "on"}))
    assert relay_writes.dispatch(tmp_path, "desk", "reply", result) == {"ok": True}


@pytest.mark.parametrize("owner,mic", [(False, None), (True, None), (False, "phone")])
def test_legacy_cli_tell_reports_queue_and_marks_only_owner_messages(t3_home, monkeypatch, owner, mic):
    path = t3_home.parent / "t3.exe"
    path.touch()
    monkeypatch.setenv("T3CODE_CLI_PATH", str(path))
    monkeypatch.setattr(remote, "client", lambda: None)
    monkeypatch.setattr(remote, "configuration", lambda: None)
    monkeypatch.setattr(remote, "local_settings", lambda: {"t3_phone_runtime_mode": "full-access"})

    def run(argv, *, input=None, **kwargs):
        if argv[-1] == "--help":
            assert argv[-3:] == ["thread", "send", "--help"]
            assert input is None and kwargs["stdin"] == t3_adapter.subprocess.DEVNULL
            return SimpleNamespace(returncode=0, stdout=b"--json  Output JSON", stderr=b"")
        assert argv[-5:] == ["thread", "send", THREAD, "-", "--json"]
        assert input == b"[hearwire] Check totals"
        return SimpleNamespace(returncode=0, stderr=b"", stdout=json.dumps(
            {"threadId": THREAD, "messageId": "message:phone-1", "delivery": "queued"}).encode())

    monkeypatch.setattr(t3_adapter.subprocess, "run", run)
    assert quiet.silent(THREAD)
    record = talkback.record_for(dict(origin="desk", thread=THREAD, t3=True), "Check totals")
    record.update(ownerAuthored=owner, mic=mic)
    assert talkback.deliver(record) == talkback.DeliveryResult("queued", "Queued.")
    assert quiet.silent(THREAD) is (not (owner or mic))


@pytest.mark.parametrize("help_text", [b"Usage: thread send <thread> <message>", b"  --json-output  Other option", None])
def test_older_cli_without_json_sends_once_and_claims_only_acceptance(tmp_path, monkeypatch, help_text):
    bin_path = [str(tmp_path / "t3")]
    monkeypatch.setattr(t3_adapter, "command", lambda: bin_path)
    calls = []

    def run(argv, args, **kwargs):
        calls.append(args)
        if args[-1] == "--help":
            assert kwargs["stdin"] == t3_adapter.subprocess.DEVNULL
            if help_text is None:
                raise t3_adapter.subprocess.TimeoutExpired(args, kwargs["timeout"])
            return SimpleNamespace(returncode=0, stdout=help_text, stderr=b"")
        assert kwargs["input"] == b"Check totals"
        return SimpleNamespace(returncode=0, stdout=b"Message submitted", stderr=b"")

    monkeypatch.setattr(t3_adapter, "run_cli", run)
    assert t3_adapter.tell(THREAD, "Check totals", track_owner=True) == talkback.DeliveryResult("queued", "Queued.")
    assert calls == [["thread", "send", "--help"], ["thread", "send", THREAD, "-"]]


@pytest.mark.parametrize("reply", [b"ok", b"{}", b'{"threadId":"different","delivery":"queued"}',
                                   json.dumps({"threadId": THREAD, "delivery": "maybe"}).encode()])
def test_structured_cli_requires_matching_ack_before_claiming_delivery(monkeypatch, reply):
    monkeypatch.setattr(t3_adapter, "command", lambda: ["t3"])
    monkeypatch.setattr(t3_adapter, "cli_send_supports_json", lambda _: True)
    monkeypatch.setattr(t3_adapter, "run_cli", lambda *args, **kwargs: SimpleNamespace(
        returncode=0, stdout=reply, stderr=b""))
    assert t3_adapter.tell(THREAD, "check").code == "tell_unconfirmed"


@pytest.mark.parametrize("failure", ["timeout", "missing", "nonzero", "no_flag"])
def test_send_reprobes_negative_help_after_ten_minutes_and_remembers_success(tmp_path, monkeypatch, failure):
    clock = [10.]
    monkeypatch.setattr(t3_adapter, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(t3_adapter, "command", lambda: [str(tmp_path / "t3")])
    probes, sends = [], []

    def run(argv, args, **kwargs):
        if args == ["thread", "send", "--help"]:
            assert kwargs == {"stdin": t3_adapter.subprocess.DEVNULL, "timeout": 3}
            probes.append(clock[0])
            if len(probes) == 1:
                if failure == "timeout":
                    clock[0] += 3
                    raise t3_adapter.subprocess.TimeoutExpired(args, 3)
                if failure == "missing":
                    raise OSError("fixture launch error")
                if failure == "nonzero":
                    return SimpleNamespace(returncode=1, stdout=b"--json", stderr=b"")
                return SimpleNamespace(returncode=0, stdout=b"Usage: thread send", stderr=b"")
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b" --json  JSON output")
        assert kwargs["input"] == b"Check totals"
        sends.append(args)
        result = json.dumps({"threadId": THREAD, "delivery": "started"}).encode()
        return SimpleNamespace(returncode=0, stdout=result if "--json" in args else b"Accepted", stderr=b"")

    monkeypatch.setattr(t3_adapter, "run_cli", run)
    assert t3_adapter.tell(THREAD, "Check totals").status == "queued"
    clock[0] += 599
    assert t3_adapter.tell(THREAD, "Check totals").status == "queued"
    assert probes == [10]
    clock[0] += 1
    assert t3_adapter.tell(THREAD, "Check totals").status == "delivered"
    recovered = clock[0]
    clock[0] += 3600
    assert t3_adapter.tell(THREAD, "Check totals").status == "delivered"
    assert probes == [10, recovered]
    plain = ["thread", "send", THREAD, "-"]
    assert sends == [plain, plain, plain + ["--json"], plain + ["--json"]]


def test_grouped_question_revision_custom_values_and_one_submission(tmp_path, mcp, monkeypatch):
    import uuid

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    rows = [dict(QUESTIONS[0], multiSelect=True, allowCustomAnswer=True),
            dict(id="note", question="Optional note", options=[], required=False, allowCustomAnswer=True)]
    monkeypatch.setattr(controls, "question", lambda *args: rows)
    displayed = controls.questions(mcp, THREAD)["requests"][0]
    selected = {"plan": ["Pause", "Later"]}
    record = cmd("answer", requestId=REQUEST, answers=selected, confirmed=True,
                 attempt=str(uuid.uuid4()), revision=displayed["revision"])
    rows[0]["header"] = "Changed"
    assert controls.receive(record) == (True, {"code": "question_changed"})
    assert not any(fields.get("action") == "respond" for _, fields in mcp.calls)
    record["revision"] = controls.questions(mcp, THREAD)["requests"][0]["revision"]
    assert controls.receive(record) == (True, {"ok": True})
    assert mcp.calls[-1][1]["answers"] == selected
    assert controls.receive(dict(record, attempt=str(uuid.uuid4()))) == (True, {"code": "answer_unconfirmed"})
    assert sum(fields.get("action") == "respond" for _, fields in mcp.calls) == 1


def test_secret_and_wrong_thread_questions_are_never_answered(mcp, monkeypatch):
    for response in [dict(threadId="other", requestId=REQUEST, questions=QUESTIONS),
                     dict(requestId=REQUEST, questions=[dict(QUESTIONS[0], isSecret=True)])]:
        calls = []
        def call(tool, **fields):
            calls.append(fields["action"])
            return response
        monkeypatch.setattr(mcp, "call", call)
        with pytest.raises(remote.RemoteError):
            controls.answer(mcp, THREAD, REQUEST, {"plan": ["Pause"]}, True)
        assert calls == ["read"]


def test_supervised_grant_with_full_access_configuration_and_thread(mcp, monkeypatch):
    from uuid import uuid4
    read = mcp.call
    monkeypatch.setattr(remote, "local_settings", lambda: dict(t3_phone_mcp_write=True, t3_phone_runtime_mode="full-access"))
    monkeypatch.setattr(remote, "photo_connection", lambda settings: (mcp, remote.ceiling(settings)))
    monkeypatch.setattr(remote, "tools_available", lambda _: set(remote.FEATURES.values()) | remote.PHOTO_TOOLS)
    monkeypatch.setattr(mcp, "call", lambda tool, **args: dict(CAPS, runtimeMode="approval-required")
                        if tool == "orchestrator_capabilities" else read(tool, **args))
    mcp.info["runtimeMode"] = "full-access"
    access = controls.receive(cmd("access"))[1]
    assert access == dict(thread=THREAD, runtimeMode="full-access", maximum="approval-required", photo=False, answer=False, text=False)
    assert relay_writes.reply_data(cmd("access"), access)
    assert "answer" not in controls.receive(cmd("detail"))[1]["actions"]
    assert controls.receive(cmd("photo", image="/9j/2Q==", attempt=str(uuid4())))[1] == {"code": "photo_runtime"}
    assert controls.receive(cmd("answer", requestId=REQUEST, answers={"plan": ["Pause"]}))[1] == {"code": "thread_runtime"}
    refused = controls.owner_tell(THREAD, "Check totals", uuid4().hex, from_phone=True)
    assert refused.status == "failed"
    assert "Full Access" in refused.detail and "Supervised" in refused.detail
    assert not any(f.get("action") == "respond" or t in ("t3_attachment_prepare_upload", "t3_thread_send")
                   for t, f in mcp.calls)
    mcp.info["runtimeMode"] = "approval-required"
    assert controls.receive(cmd("access"))[1]["answer"] is True
    assert controls.receive(cmd("access"))[1]["photo"] is True


@pytest.mark.parametrize("result,expected", [("denied", "write_refused"), ("expired", "question_closed"),
                                            ("timeout", "answer_unconfirmed"), ("malformed", "answer_unconfirmed"),
                                            ("success", None)])
def test_answer_dispatch_outcome(mcp, tmp_path, monkeypatch, result, expected):
    import uuid
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    calls = []
    read = mcp.call
    def dispatch(tool, **args):
        if args.get("action") == "respond":
            calls.append(args)
            if result == "timeout":
                raise remote.RemoteError("lost response")
            if result in ("denied", "expired"):
                raise remote.Refused("capability_denied" if result == "denied" else "already_resolved")
            return {} if result == "malformed" else {"sequence": 1}
        return read(tool, **args)
    monkeypatch.setattr(mcp, "call", dispatch)
    args = cmd("answer", requestId=REQUEST, answers={"plan": ["Pause"]}, confirmed=True, attempt=str(uuid.uuid4()))
    ok, data = controls.receive(args)
    assert ok and data == ({"code": expected} if expected else {"ok": True})
    if expected in (None, "answer_unconfirmed"):
        assert controls.receive(args)[1] == {"code": "answer_unconfirmed"}
    assert len(calls) == 1


def test_ordinary_color_question_submits_without_policy_confirmation(mcp, monkeypatch):
    rows = [dict(id="color", question="Which color?", header="Question", options=[
        {"label": "Blue", "description": "Blue"}, {"label": "Orange", "description": "Orange"}])]
    monkeypatch.setattr(controls, "question", lambda *args: rows)
    assert controls.receive(cmd("answer", requestId=REQUEST, answers={"color": ["Blue"]})) == (True, {"ok": True})
    assert sum(fields.get("action") == "respond" for _, fields in mcp.calls) == 1


@pytest.mark.parametrize("code,refused", [("runtime_mode_escalation_denied", True), ("capability_denied", True),
                                         ("orchestration_error", False)])
def test_native_typed_error_separates_denial_from_uncertain_dispatch(monkeypatch, code, refused):
    client = remote.Client(1, "fixture")
    monkeypatch.setattr(client, "rpc", lambda *args: {"isError": True, "content": [{"text": json.dumps(
        {"_tag":"OrchestratorMcpFailure", "code":code, "message":"fixture"})}]})
    with pytest.raises(remote.RemoteError) as raised:
        client.call("t3_pending_request", action="respond")
    assert isinstance(raised.value, remote.Refused) is refused
