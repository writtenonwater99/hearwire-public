"""Wave A confirmation core: T3's proven attention rules, ported agent-agnostically."""
import json
from queue import Empty
import sqlite3
import time
from datetime import datetime, timezone

import pytest

from hub import Hub
import inbox
from inbox import Inbox, clean_thread, rolled_up_requests, status_detail
from inbox_t3 import Reader
import relay_writes
import thread_announcement as ta
from test_inbox import refresh_now, snapshot


def stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")


# -- origin reader -------------------------------------------------------------------------

@pytest.fixture
def t3(tmp_path):
    path = tmp_path / "state.sqlite"
    writer = sqlite3.connect(path)
    writer.executescript("""
        CREATE TABLE projection_projects(project_id TEXT PRIMARY KEY, title TEXT);
        INSERT INTO projection_projects VALUES ('p', 'Project');
        CREATE TABLE orchestration_v2_projection_threads (
            thread_id TEXT PRIMARY KEY, project_id, title, provider_instance_id, default_provider,
            updated_at TEXT, archived_at, deleted_at, payload_json);
        CREATE TABLE orchestration_v2_projection_runs (
            run_id TEXT PRIMARY KEY, thread_id, ordinal INTEGER, status, requested_at, completed_at, payload_json);
        CREATE TABLE orchestration_v2_projection_runtime_requests (
            runtime_request_id TEXT PRIMARY KEY, thread_id, kind, status, created_at, payload_json);
        CREATE TABLE orchestration_v2_projection_turn_items (
            turn_item_id TEXT PRIMARY KEY, thread_id, run_id, ordinal INTEGER, type, status, payload_json);
    """)
    reader = Reader(path)
    yield writer, reader
    reader.close()
    writer.close()


def add_thread(writer, tid, at, **payload):
    writer.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?, 'p', ?, 'codex', 'codex', ?, NULL, NULL, ?)",
                   (tid, tid.title(), stamp(at), json.dumps(payload)))


def add_run(writer, run, tid, ordinal, status, at, started=True, completed=None):
    writer.execute("INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,?,?)",
                   (run, tid, ordinal, status, stamp(at), completed and stamp(completed),
                    json.dumps({"startedAt": stamp(at) if started else None})))


def add_request(writer, rid, tid, kind, at, capability="live", **extra):
    writer.execute("INSERT INTO orchestration_v2_projection_runtime_requests VALUES (?,?,?,'pending',?,?)",
                   (rid, tid, kind, stamp(at), json.dumps(dict(responseCapability={"type": capability}, **extra))))


def add_item(writer, item, tid, run, ordinal, kind, status, **payload):
    writer.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES (?,?,?,?,?,?,?)",
                   (item, tid, run, ordinal, kind, status, json.dumps(payload)))


def polled(reader):
    rows, issues = reader.poll()
    assert not issues
    return {row["thread"]: row for row in rows}


def test_auth_refresh_never_counts_and_blocking_requests_rank_first(t3):
    writer, reader = t3
    now = int(time.time())
    add_thread(writer, "auth", now)
    add_run(writer, "r1", "auth", 1, "running", now)
    add_request(writer, "q-auth", "auth", "auth_refresh", now + 1)
    add_thread(writer, "mixed", now)
    add_run(writer, "r2", "mixed", 1, "running", now)
    add_request(writer, "q-live", "mixed", "command", now)
    add_request(writer, "q-message", "mixed", "user_input", now + 5, capability="message")
    writer.commit()
    rows = polled(reader)
    assert rows["auth"]["phase"] == "working" and "pending_request" not in rows["auth"]
    assert rows["mixed"]["phase"] == "needs" and rows["mixed"]["revision"] == "request:q-live"
    assert rows["mixed"]["pending_request"] == dict(kind="approval", blocking=True, user_only=False, at=now)


def test_non_blocking_request_keeps_the_run_status_and_kinds_are_preserved(t3):
    writer, reader = t3
    now = int(time.time())
    add_thread(writer, "soft", now)
    add_run(writer, "r1", "soft", 1, "running", now)
    add_request(writer, "q1", "soft", "user_input", now + 1, capability="message")
    add_thread(writer, "ask", now)
    add_run(writer, "r2", "ask", 1, "running", now)
    add_request(writer, "q2", "ask", "user_input", now + 1, userOnly=True)
    writer.commit()
    rows = polled(reader)
    soft = rows["soft"]
    assert soft["phase"] == "working" and soft["revision"] == "working:r1"
    assert soft["pending_request"] == dict(kind="user_input", blocking=False, user_only=False, at=now + 1)
    assert "soft" in reader._working_runs  # a non-blocking request leaves its run's opening live
    assert rows["ask"]["pending_request"] == dict(kind="user_input", blocking=True, user_only=True, at=now + 1)
    assert rows["ask"]["phase"] == "needs"


def test_side_chats_and_workflow_steps_are_hidden_and_native_subagents_cannot_be_messaged(t3):
    writer, reader = t3
    now = int(time.time())
    add_thread(writer, "main", now, createdBy="user", creationSource="web",
               lineage={"relationshipToParent": None, "parentThreadId": None})
    add_thread(writer, "side", now, createdBy="user", creationSource="web",
               lineage={"relationshipToParent": None, "parentThreadId": "main", "sideChat": True})
    add_thread(writer, "step", now, createdBy="user", creationSource="web",
               lineage={"relationshipToParent": None, "parentThreadId": "main", "workflowStep": True})
    add_thread(writer, "orphan-step", now, createdBy="user", creationSource="web",
               lineage={"relationshipToParent": None, "parentThreadId": None, "workflowStep": True})
    add_thread(writer, "native", now, creationSource="provider",
               lineage={"relationshipToParent": "subagent", "parentThreadId": "main"})
    add_thread(writer, "delegate", now, creationSource="mcp",
               lineage={"relationshipToParent": "subagent", "parentThreadId": "main"})
    writer.commit()
    rows = polled(reader)
    assert rows["main"]["parent"] is None and "lineage" not in rows["main"] and "subagent" not in rows["main"]
    assert (rows["side"]["parent"], rows["side"]["lineage"]) == ("main", "side_chat")
    assert (rows["step"]["parent"], rows["step"]["lineage"]) == ("main", "workflow_step")
    assert rows["orphan-step"]["subagent"] is True  # hidden from lists even without a parent
    assert rows["native"]["native_subagent"] is True
    assert "native_subagent" not in rows["delegate"]


def test_usage_limit_failure_and_waiting_on_helpers_are_read(t3):
    writer, reader = t3
    now = int(time.time())
    add_thread(writer, "limited", now)
    add_run(writer, "r1", "limited", 1, "failed", now - 10, completed=now)
    add_item(writer, "e1", "limited", "r1", 1, "error", "completed",
             failure={"class": "usage_limit", "resetAt": stamp(now + 3600)})
    add_thread(writer, "broken", now)
    add_run(writer, "r2", "broken", 1, "failed", now - 10, completed=now - 1)
    add_item(writer, "e2", "broken", "r2", 1, "error", "completed", failure={"class": "provider_error"})
    add_thread(writer, "waiting", now)
    add_run(writer, "r3", "waiting", 1, "running", now)
    add_item(writer, "w1", "waiting", "r3", 1, "dynamic_tool", "running", toolName="mcp__t3-code__t3_thread_wait")
    add_item(writer, "w2", "waiting", "r3", 2, "subagent", "running", origin="app_owned")
    add_item(writer, "done", "waiting", "r3", 3, "command_execution", "completed")
    add_thread(writer, "busy", now)
    add_run(writer, "r4", "busy", 1, "running", now)
    add_item(writer, "w3", "busy", "r4", 1, "dynamic_tool", "running", toolName="t3-code.delegate_task",
             input={"mode": "wait"})
    add_item(writer, "c1", "busy", "r4", 2, "command_execution", "running")
    for thread, run, kind in (("unknown-tool", "r5", "dynamic_tool"), ("unknown-subagent", "r6", "subagent")):
        add_thread(writer, thread, now)
        add_run(writer, run, thread, 1, "running", now)
        add_item(writer, "wait-" + run, thread, run, 1, "dynamic_tool", "running", toolName="t3_thread_wait")
        add_item(writer, "live-" + run, thread, run, 2, kind, "running")
    writer.commit()
    rows = polled(reader)
    limited = rows["limited"]
    assert (limited["run_status"], limited["error_class"], limited["limit_reset_at"], limited["failed_at"]) == (
        "failed", "usage_limit", now + 3600, now)
    assert rows["broken"]["error_class"] == "provider_error" and "limit_reset_at" not in rows["broken"]
    assert rows["waiting"]["blocked_on_wait"] is True
    assert "blocked_on_wait" not in rows["busy"]  # other live work: still working, not waiting
    assert all("blocked_on_wait" not in rows[thread] for thread in ("unknown-tool", "unknown-subagent"))


def test_cancelled_queued_message_keeps_the_last_run_that_ran(t3):
    writer, reader = t3
    now = int(time.time())
    add_thread(writer, "t", now)
    add_run(writer, "r1", "t", 1, "completed", now - 20, completed=now - 10)
    writer.commit()
    assert polled(reader)["t"]["revision"] == "run:r1"
    add_run(writer, "r2", "t", 2, "cancelled", now, started=False)
    writer.commit()
    row = polled(reader)["t"]
    assert (row["phase"], row["revision"], row["run_status"]) == ("finished", "run:r1", "completed")
    add_run(writer, "r3", "t", 3, "interrupted", now, completed=now + 1)
    writer.commit()
    row = polled(reader)["t"]
    assert (row["phase"], row["run_status"]) == ("idle", "interrupted")


# -- hub ------------------------------------------------------------------------------------

def rec(thread, now, phase="idle", revision=None, **fields):
    raw = dict(thread=thread, at=now, phase=phase, revision=revision or f"run:{thread}", t3=True,
               title=thread.title(), project="P", **fields)
    return raw


def request(kind="approval", at=None, blocking=True, user_only=False):
    return dict(kind=kind, blocking=blocking, user_only=user_only, at=at)


def cleaned(*rows, origin="mac"):
    return {(origin, row["thread"]): clean_thread(row, origin) for row in rows}


def listing_rows(hub, device="phone"):
    flat = {}

    def walk(rows):
        for row in rows:
            flat[row["thread"]] = row
            walk(row["children"])
    for project in hub.inbox.listing(device, {})["projects"]:
        walk(project["threads"])
    return flat


def test_clean_thread_validates_confirmation_fields():
    now = time.time()
    row = clean_thread(rec("t", now, "needs", pending_request=request(at="bad"), run_status="failed",
                           failed_at=now, error_class="usage_limit", limit_reset_at=now + 60, snoozed_at=now,
                           lineage="subagent", native_subagent=True, blocked_on_wait=True), "mac")
    assert row["pending_request"] == request(at=None)
    assert (row["error_class"], row["limit_reset_at"], row["lineage"], row["native_subagent"]) == (
        "usage_limit", now + 60, "subagent", True)
    assert "blocked_on_wait" not in row  # only a working thread waits on helpers
    junk = clean_thread(rec("t", now, pending_request=dict(kind="secret", blocking=True, user_only=False),
                            run_status="exploded", lineage="cousin", error_class="Bad Class!"), "mac")
    assert not {"pending_request", "run_status", "lineage", "error_class"} & junk.keys()


def test_relay_registry_schema_accepts_confirmation_fields():
    now = time.time()
    row = rec("thread-1", now, "needs", pending_request=request(at=now), run_status="running", snoozed_at=now,
              lineage="side_chat", native_subagent=False, blocked_on_wait=False)
    assert relay_writes.registry(dict(threads=[row]))
    assert not relay_writes.registry(dict(threads=[dict(row, pending_request=dict(kind="x"))]))


def test_status_ladder_order():
    now = time.time()
    base = clean_thread(rec("t", now), "mac")
    assert status_detail(base) == "ready"
    assert status_detail(dict(base, phase="finished")) == "done"
    assert status_detail(dict(base, run_status="interrupted")) == "stopped"
    assert status_detail(dict(base, run_status="cancelled")) == "stopped"
    assert status_detail(dict(base, run_status="failed")) == "failed"
    assert status_detail(dict(base, run_status="failed", error_class="usage_limit")) == "limited"
    working = dict(base, phase="working", run_status="running")
    assert status_detail(working) == "working"
    assert status_detail(dict(working, blocked_on_wait=True)) == "waiting"
    child_input = dict(kind="user_input")
    assert status_detail(dict(working, blocked_on_wait=True), child_input) == "needs_input"
    asking = dict(base, phase="needs", pending_request=request("user_input"))
    assert status_detail(asking) == "needs_input"
    assert status_detail(asking, dict(kind="approval")) == "needs_approval"
    assert status_detail(dict(base, phase="needs", pending_request=request())) == "needs_approval"
    assert status_detail(dict(base, phase="needs")) == "needs_input"  # hook rows predate typed requests
    assert inbox.STATUS_LADDER[0] == "needs_approval" and inbox.STATUS_LADDER[-1] == "ready"


def test_rollup_approval_and_user_only_but_never_plain_child_questions():
    now = time.time()
    rows = cleaned(
        rec("root", now, "working", run_status="running"),
        rec("lead", now, "working", run_status="running", parent="root", lineage="subagent"),
        rec("approver", now, "needs", parent="lead", lineage="subagent", run_status="running",
            pending_request=request("approval", now)),
        rec("questioner", now, "needs", parent="root", lineage="subagent", run_status="running",
            pending_request=request("user_input", now)),
        rec("solo", now, "working", run_status="running"),
        rec("card", now, "needs", parent="solo", lineage="subagent", run_status="running",
            pending_request=request("user_input", now, user_only=True)),
        rec("quiet", now, "working", run_status="running"),
        rec("native", now, "needs", parent="quiet", lineage="subagent", native_subagent=True,
            run_status="running", pending_request=request("approval", now)),
        rec("stale", now, "needs", parent="quiet", lineage="subagent", run_status="completed",
            pending_request=request("approval", now)),
        rec("soft", now, "working", parent="quiet", lineage="subagent", run_status="running",
            pending_request=request("approval", now, blocking=False)),
        rec("chat-host", now, "finished", run_status="completed"),
        rec("side", now, "needs", parent="chat-host", lineage="side_chat",
            pending_request=request("user_input", now)),
    )
    found = rolled_up_requests(rows)
    # An approval walks up the whole subagent chain; the plain question rolls nowhere.
    assert found[("mac", "lead")]["kind"] == found[("mac", "root")]["kind"] == "approval"
    assert found[("mac", "root")]["child_id"] == "approver" and found[("mac", "root")]["count"] == 1
    assert found[("mac", "solo")] == dict(kind="user_input", child_id="card", child_title="Card", revision="run:card", count=1,
                                              user_only=True, at=now)
    assert ("mac", "quiet") not in found   # native, ended and non-blocking helpers never raise a hand
    assert found[("mac", "chat-host")]["kind"] == "user_input"   # a side chat asks its user directly


def test_listing_exposes_contract_fields_and_helper_rollup(tmp_path):
    now = time.time()
    snapshot(tmp_path, "laptop",
             rec("root", now, "working", "working:r", run_status="running", blocked_on_wait=True),
             rec("child", now, "needs", "request:q", parent="root", lineage="subagent", run_status="running",
                 pending_request=request("approval", now)),
             rec("native", now, "working", "working:n", parent="root", lineage="subagent", native_subagent=True,
                 run_status="running"),
             rec("plain", now - 5, "finished", "run:p", run_status="completed"),
             rec("stopped", now - 5, "idle", "run:s", run_status="interrupted"),
             rec("limited", now - 5, "idle", "run:l", run_status="failed", failed_at=now - 5,
                 error_class="usage_limit", limit_reset_at=now + 3600))
    service = Hub(tmp_path, machine="laptop")
    refresh_now(service)
    rows = listing_rows(service)
    root = rows["root"]
    assert root["child_request"] == dict(kind="approval", child_id="child", child_title="Child", count=1)
    assert (root["status_detail"], root["needs_you"], root["status"], root["helpers_count"]) == (
        "needs_approval", True, "needs", 2)
    assert root["pending_request"] is None and root["blocked_on_wait"] is True and root["can_message"] is True
    assert rows["native"]["can_message"] is False
    assert rows["child"]["pending_request"]["kind"] == "approval"
    assert (rows["plain"]["status"], rows["plain"]["status_detail"]) == ("new_reply", "done")
    assert (rows["stopped"]["status"], rows["stopped"]["status_detail"]) == ("done", "stopped")
    limited = rows["limited"]
    assert limited["status_detail"] == "limited" and limited["limit_reset_at"] == now + 3600
    assert limited["status_text"].startswith("Limited until ")
    for row in rows.values():
        assert {"pending_request", "child_request", "snoozed_at", "woke_at", "effective_snoozed",
                "status_detail", "limit_reset_at", "blocked_on_wait", "helpers_count", "can_message"} <= row.keys()
        assert "lineage" not in row and "run_status" not in row


def test_non_blocking_request_does_not_need_you_or_speak(tmp_path):
    service = Hub(tmp_path, machine="laptop")
    now = time.time()
    snapshot(tmp_path, "laptop", rec("t", now, "working", "working:r", run_status="running"))
    with service.subscribe() as client:
        client.get_nowait()
        refresh_now(service)
        snapshot(tmp_path, "laptop", rec("t", now + 1, "working", "working:r", run_status="running",
                                         pending_request=request("user_input", now + 1, blocking=False)))
        refresh_now(service)
        with pytest.raises(Empty):
            client.get_nowait()
    row = listing_rows(service)["t"]
    assert row["needs_you"] is False and row["status_detail"] == "working"
    assert row["pending_request"]["blocking"] is False


def events(client):
    found = []
    while True:
        try:
            found.append(client.get_nowait())
        except Empty:
            return found


def test_helper_approval_speaks_on_its_parent_after_a_silent_baseline(tmp_path):
    service = Hub(tmp_path, machine="laptop")
    now = time.time()
    snapshot(tmp_path, "laptop", rec("root", now, "working", "working:r", run_status="running"),
             rec("old", now, "working", "working:o", run_status="running"),
             rec("old-child", now, "needs", "request:x", parent="old", lineage="subagent", run_status="running",
                 pending_request=request("approval", now)))
    with service.subscribe() as client:
        client.get_nowait()
        refresh_now(service)
        assert events(client) == []   # first sight is a silent baseline, even with a raised hand
        snapshot(tmp_path, "laptop", rec("root", now, "working", "working:r", run_status="running"),
                 rec("old", now, "working", "working:o", run_status="running"),
                 rec("old-child", now, "needs", "request:x", parent="old", lineage="subagent", run_status="running",
                     pending_request=request("approval", now)),
                 rec("child", now + 1, "needs", "request:q", parent="root", lineage="subagent",
                     run_status="running", pending_request=request("user_input", now + 1, user_only=True)))
        refresh_now(service)
        found = events(client)
    parent = [data for event, data in found if event == "needs" and data["thread"] == "root"]
    assert len(parent) == 1 and parent[0]["spoken"] == "Root — a helper needs your input"
    assert parent[0]["child_request"]["kind"] == "user_input" and parent[0]["needs_you"] is True
    assert not [data for event, data in found if data.get("thread") == "old"]


def test_plain_child_question_does_not_reach_the_parent(tmp_path):
    service = Hub(tmp_path, machine="laptop")
    now = time.time()
    snapshot(tmp_path, "laptop", rec("root", now, "working", "working:r", run_status="running"))
    refresh_now(service)
    snapshot(tmp_path, "laptop", rec("root", now, "working", "working:r", run_status="running"),
             rec("child", now + 1, "needs", "request:q", parent="root", lineage="subagent",
                 run_status="running", pending_request=request("user_input", now + 1)))
    refresh_now(service)
    root = listing_rows(service)["root"]
    assert root["child_request"] is None and root["status_detail"] == "working"


@pytest.mark.parametrize("change, wakes", [
    (dict(phase="needs", revision="request:a", pending_request=request("approval")), True),
    (dict(phase="needs", revision="request:n", pending_request=request("user_input", "after")), True),
    (dict(phase="needs", revision="request:o", pending_request=request("user_input", "before")), False),
    (dict(phase="idle", revision="run:f", run_status="failed", failed_at="after"), True),
    (dict(phase="idle", revision="run:f", run_status="failed", failed_at="before"), False),
    (dict(phase="finished", revision="run:c", run_status="completed"), False),
    (dict(phase="idle", revision="run:i", run_status="interrupted"), False),
])
def test_snoozed_thread_wakes_only_when_it_raises_its_hand(tmp_path, change, wakes):
    service = Hub(tmp_path, machine="laptop")
    now = time.time()
    snoozed_at = now - 10
    times = dict(before=now - 20, after=now)
    change = json.loads(json.dumps(change))
    for name in ("failed_at",):
        if name in change:
            change[name] = times[change[name]]
    if "pending_request" in change:
        change["pending_request"]["at"] = times.get(change["pending_request"]["at"], now)
    snapshot(tmp_path, "laptop", rec("t", now - 30, "working", "working:r", run_status="running"))
    refresh_now(service)
    service.inbox.annotate(("laptop", "t"), snoozed_until=now + 3600, snoozed_at=snoozed_at)
    with service.subscribe() as client:
        client.get_nowait()
        snapshot(tmp_path, "laptop", rec("t", now, **change))
        refresh_now(service)
        spoken = [data for event, data in events(client) if event in ("needs", "finished")]
    row = listing_rows(service)["t"]
    assert row["effective_snoozed"] is (not wakes)
    assert row["snoozed"] is (not wakes)
    assert row["snoozed_at"] == snoozed_at
    if wakes:
        assert row["woke_at"] is not None and len(spoken) == 1 and spoken[0]["spoken"].startswith("T — ")
    else:
        assert row["woke_at"] is None and spoken == []


def test_helper_request_wakes_a_snoozed_parent():
    now = time.time()
    parent = clean_thread(rec("root", now, "working", run_status="running"), "mac")
    prefs = dict(snoozed_until=now + 60, snoozed_at=now - 5)
    assert Inbox.snooze(parent, prefs, now) == now + 60
    child = dict(kind="approval", child_id="c", child_title="C", count=1, user_only=False, at=now)
    state = Inbox.snooze_state(parent, prefs, now, child)
    assert state["effective_snoozed"] is False and state["woke_at"] == now
    assert Inbox.snooze(parent, prefs, now, child) is None


def test_snooze_action_records_when_it_was_snoozed(tmp_path):
    service = Hub(tmp_path, machine="laptop")
    now = time.time()
    snapshot(tmp_path, "laptop", rec("t", now))
    refresh_now(service)
    service.inbox.annotate(("laptop", "t"), snoozed_until=now + 60, snoozed_at=now)
    row = listing_rows(service)["t"]
    assert (row["snoozed_at"], row["effective_snoozed"], row["snoozed_until"]) == (now, True, now + 60)


# -- announcements --------------------------------------------------------------------------

def snap(status, run=None, run_status=None, request=None):
    return dict(status=status, run_id=run, run_status=run_status, request_id=request)


def play(*snapshots):
    memory, said = None, []
    for item in snapshots:
        memory, text = ta.next_thread_announcement(memory, item)
        said.append(text)
    return said


def test_first_snapshot_is_a_silent_baseline():
    assert play(snap("approval", "r", "running", "q")) == [None]
    assert play(snap("idle", "r", "completed")) == [None]


def test_turn_lifecycle_is_announced_once():
    assert play(snap("idle", "r0", "completed"), snap("working", "r1", "running"),
                snap("approval", "r1", "running", "q"), snap("approval", "r1", "running", "q"),
                snap("working", "r1", "running"), snap("idle", "r1", "completed"),
                snap("idle", "r1", "completed")) == [
        None, "Working", "Needs approval", None, None, "Done", None]
    assert play(snap("idle", "r0", "completed"), snap("working", "r1", "running"),
                snap("idle", "r1", "interrupted")) == [None, "Working", "Stopped"]
    assert play(snap("idle", "r0", "completed"), snap("input", "r0", "running", "q1"),
                snap("input", "r0", "running", "q2")) == [None, "Needs your input", "Needs your input"]


def test_failed_send_and_stale_run_are_not_this_turns_ending():
    # The send failed before a run existed: the old settled run is not announced again.
    assert play(snap("idle", "r0", "completed"), snap("working", None, None),
                snap("idle", "r0", "completed")) == [None, "Working", None]


def test_cancelled_queued_message_reports_the_last_run_that_ran():
    runs = [dict(run_id="r1", status="completed", started_at="t", ordinal=1),
            dict(run_id="r2", status="cancelled", started_at=None, ordinal=2)]
    activity = dict(run_id="r2", status="cancelled", started_at=None)
    assert ta.announced_run(activity, runs) == dict(run_id="r1", status="completed")
    assert ta.announced_run(dict(activity, started_at="t"), runs)["run_id"] == "r2"
    assert ta.announced_run(activity, [runs[1]]) is None
    # Announced through the cleaned run, the cancelled queue does not read as "Stopped".
    run = ta.announced_run(activity, runs)
    assert play(snap("idle", "r1", "completed"), snap("idle", run["run_id"], run["status"])) == [None, None]


def test_hub_announcements_follow_silent_baseline(tmp_path):
    service = Hub(tmp_path, machine="laptop")
    now = time.time()
    snapshot(tmp_path, "laptop", rec("t", now, "working", "working:r", run_status="running"))
    with service.subscribe() as client:
        client.get_nowait()
        refresh_now(service)
        assert events(client) == []
        snapshot(tmp_path, "laptop", rec("t", now + 1, "idle", "run:r", run_status="interrupted"))
        refresh_now(service)
        (event, data), = events(client)
    assert event == "finished" and data["status_detail"] == "stopped" and data["announcement"] == "Stopped"
    assert listing_rows(service)["t"]["status"] == "done"  # never an unseen completion


def test_snooze_stays_awake_after_resolution_and_restart(tmp_path):
    now = time.time()
    deadline = now + 3600
    snooze = dict(snoozed_at=now - 10, snoozed_until=deadline)
    service = Hub(tmp_path, machine="laptop")
    snapshot(tmp_path, "laptop", rec("t", now, "needs", "request:review", pending_request=request(at=now), **snooze))
    refresh_now(service)
    assert listing_rows(service)["t"]["woke_at"] == now
    snapshot(tmp_path, "laptop", rec("t", now + 1, **snooze))
    restarted = Hub(tmp_path, machine="laptop")
    refresh_now(restarted)
    row = listing_rows(restarted)["t"]
    assert (row["woke_at"], row["effective_snoozed"]) == (now, False)

    snapshot(tmp_path, "laptop", rec("t", now + 2, snoozed_at=now + 1, snoozed_until=deadline))
    refresh_now(restarted)
    row = listing_rows(restarted)["t"]
    assert (row["woke_at"], row["effective_snoozed"]) == (None, True)


def test_replacing_own_and_helper_requests_emits_new_needs_events(tmp_path):
    service = Hub(tmp_path, machine="laptop")
    now = time.time()

    def update(own_revision, own_kind, child_revision):
        snapshot(tmp_path, "laptop",
                 rec("own", now, "needs", own_revision, pending_request=request(own_kind, now)),
                 rec("root", now, "working", "working:r", run_status="running"),
                 rec("child", now, "needs", child_revision, parent="root", lineage="subagent",
                     run_status="running", pending_request=request("approval", now)))
        refresh_now(service)

    with service.subscribe() as client:
        client.get_nowait()
        update("request:own", "approval", "request:child1")
        assert events(client) == []
        update("request:own", "user_input", "request:child2")
        changed = {row["thread"]: row for event, row in events(client) if event == "needs"}
        assert changed["own"]["request_kind"] == "user_input"
        assert changed["root"]["child_request"]["kind"] == "approval"
        assert "revision" not in changed["root"]["child_request"]
        update("request:next", "user_input", "request:child2")
        assert [row["thread"] for event, row in events(client) if event == "needs"] == ["own"]
        update("request:next", "user_input", "request:child2")
        assert events(client) == []
