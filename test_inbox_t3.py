import json
import sqlite3
import time
from datetime import datetime, timezone

import pytest

from inbox_t3 import AGE, Reader


def stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "private name %#.sqlite"
    writer = sqlite3.connect(path)
    writer.executescript("""
        CREATE TABLE projection_projects(project_id TEXT PRIMARY KEY, title TEXT);
        INSERT INTO projection_projects VALUES ('p', 'Display Name');
        CREATE TABLE orchestration_v2_projection_threads (
            thread_id TEXT PRIMARY KEY, project_id, title, provider_instance_id, default_provider,
            updated_at TEXT, archived_at, deleted_at, payload_json);
        CREATE TABLE orchestration_v2_projection_runs (
            run_id TEXT PRIMARY KEY, thread_id, ordinal INTEGER, status, requested_at, completed_at);
        CREATE TABLE orchestration_v2_projection_runtime_requests (
            runtime_request_id TEXT PRIMARY KEY, thread_id, status, created_at);
    """)
    reader = Reader(path)
    yield writer, reader
    reader.close()
    writer.close()


def thread(writer, tid, at, payload=None):
    writer.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?, 'p', 'Title', 'codex', "
                   "'driver', ?, NULL, NULL, ?)", (tid, stamp(at), json.dumps(payload or {})))


def test_phases_lineage_generation_and_cache(database):
    writer, reader = database
    now = int(time.time())
    thread(writer, 'parent', now, {'lineage': {'relationshipToParent': 'fork', 'parentThreadId': 'sibling'}})
    thread(writer, 'child', now, {'lineage': {'relationshipToParent': 'subagent', 'parentThreadId': 'parent'},
                                  'settledOverride': 'settled', 'snoozedUntil': stamp(now + 99),
                                  'modelSelection': {'model': 'gpt'}})
    writer.execute("INSERT INTO orchestration_v2_projection_runs VALUES ('r','child',1,'running',?,NULL)",
                   (stamp(now),))
    writer.commit()
    rows, issues = reader.poll()
    assert not issues
    parent, child = rows
    assert parent['parent'] is None and parent['phase'] == 'idle'
    assert child == dict(thread='child', title='Title', project='Display Name', agent='codex', model='gpt',
                         parent='parent', at=now, phase_at=now, phase='working', revision='working:r', t3=True, settled=True,
                         snoozed_until=now + 99, lineage='subagent', run_status='running')
    rows.clear()
    statements = []
    reader._con.set_trace_callback(statements.append)
    assert len(reader.poll()[0]) == 2
    assert statements == ['PRAGMA data_version']
    with pytest.raises(sqlite3.OperationalError):
        reader._con.execute("DELETE FROM projection_projects")

    writer.execute("INSERT INTO orchestration_v2_projection_runtime_requests VALUES ('q','child','pending',?)",
                   (stamp(now + 1),))
    writer.commit()
    child = reader.poll()[0][0]
    assert (child['phase'], child['revision'], child['at']) == ('needs', 'request:q', now + 1)
    writer.execute("UPDATE orchestration_v2_projection_threads SET updated_at=? WHERE thread_id='child'", (stamp(now+60),))
    writer.commit()
    pending = reader.poll()[0][0]
    assert (pending["at"], pending["phase_at"]) == (now+60, now+1)
    writer.execute("UPDATE orchestration_v2_projection_threads SET updated_at=? WHERE thread_id='child'", (stamp(now),))
    from inbox import clean_thread, revision_key
    long_id = "runtime-request:" + "a" * 215
    writer.execute("UPDATE orchestration_v2_projection_runtime_requests SET runtime_request_id=?", (long_id,))
    writer.commit()
    pending = reader.poll()[0][0]
    assert pending["revision"] == revision_key("request:" + long_id)
    assert clean_thread(dict(pending, revision="request:" + long_id), "mac")["revision"] == pending["revision"]
    writer.execute("UPDATE orchestration_v2_projection_runtime_requests SET status='resolved'")
    writer.execute("UPDATE orchestration_v2_projection_runs SET status='completed', completed_at=?", (stamp(now + 2),))
    writer.commit()
    child = reader.poll()[0][0]
    assert (child['phase'], child['revision'], child['at']) == ('finished', 'run:r', now + 2)


def test_cutoff_active_exceptions_and_bound(database, monkeypatch):
    writer, reader = database
    now = int(time.time())
    for tid in ('old', 'open', 'request'):
        thread(writer, tid, now - AGE - 10)
    writer.execute("INSERT INTO orchestration_v2_projection_runtime_requests VALUES ('q','request','pending',NULL)")
    writer.execute("INSERT INTO orchestration_v2_projection_runs VALUES ('r','open',1,'running',NULL,NULL)")
    thread(writer, 'edge', now - AGE + 5)
    writer.commit()
    assert {r['thread'] for r in reader.poll()[0]} == {'edge', 'open', 'request'}
    monkeypatch.setattr('inbox_t3.time.time', lambda: now + 6)
    assert {r['thread'] for r in reader.poll()[0]} == {'open', 'request'}
    for i in range(205):
        thread(writer, str(i), now + i)
    writer.execute("UPDATE orchestration_v2_projection_threads SET archived_at=1 WHERE thread_id='204'")
    writer.execute("UPDATE orchestration_v2_projection_threads SET deleted_at=1 WHERE thread_id='203'")
    writer.commit()
    rows, issues = reader.poll()
    assert not issues
    assert [r['thread'] for r in rows] == [str(i) for i in range(202, 4, -1)] + ['request', 'open']
    # Even a full page of newer running threads must leave room for an unanswered request.
    writer.executemany("INSERT INTO orchestration_v2_projection_runs VALUES (?,?,1,'running',NULL,NULL)",
                       [(f'r{i}', str(i)) for i in range(203)])
    writer.commit()
    rows, issues = reader.poll()
    assert not issues and len(rows) == 200
    assert [r['thread'] for r in rows if r['phase'] == 'needs'] == ['request']


def test_progress_lineage_and_native_ids_require_current_projected_rows(database):
    writer, reader = database
    now = int(time.time())
    thread(writer, "mine", now, {"createdBy": "user", "creationSource": "client"})
    thread(writer, "helper", now, {"createdBy": "agent", "creationSource": "mcp"})
    thread(writer, "child", now, {"createdBy": "user", "lineage": {"parentThreadId": "mine"}})
    writer.commit()
    reader.poll()
    assert reader.progress_identities(["mine"], ["a"]) == ({}, set())  # no native mapping table
    writer.execute("CREATE TABLE orchestration_v2_projection_provider_threads (thread_id, payload_json)")
    for tid, native in (("mine", "a"), ("mine", "b"), ("helper", "c"), ("child", "d")):
        writer.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?)",
                       (tid, json.dumps({"nativeThreadRef": {"nativeId": native}})))
    writer.commit()
    # Bindings T3 adds after the lifecycle read count at once: they are never older than it.
    assert reader.progress_identities(["mine"], ["a"]) == ({"mine": (True, ["a", "b"])}, set())
    reader.poll()
    ids, native = reader.progress_identities(["mine", "helper", "child"], ["a", "c", "standalone"])
    assert native == {"standalone"}
    assert ids["mine"][0] and sorted(ids["mine"][1]) == ["a", "b"]
    assert ids["helper"] == (False, ["c"]) and ids["child"] == (False, ["d"])
    writer.execute("UPDATE orchestration_v2_projection_provider_threads SET payload_json='malformed'")
    writer.commit()
    reader.poll()
    assert reader.progress_identities(["mine"], ["a"]) == ({}, set())
    missing = Reader(reader.db.parent / "no-t3-installed")
    assert missing.progress_identities([], ["terminal"]) == ({}, {"terminal"})


def test_read_only_file_edit_outcomes_match_foreground_attempt_and_turn(database):
    writer, reader = database
    now = int(time.time())
    thread(writer, "mine", now)
    writer.execute("INSERT INTO orchestration_v2_projection_runs VALUES ('run','mine',1,'running',?,NULL)",
                   (stamp(now-120),))
    writer.commit()
    active = reader.poll()[0][0]
    assert (active["phase_at"], active["at"]) == (now-120, now)
    assert reader.file_edit_milestones(["mine"], now) == {}  # older projection
    writer.executescript("""
        CREATE TABLE orchestration_v2_projection_provider_threads(provider_thread_id, thread_id, driver);
        INSERT INTO orchestration_v2_projection_provider_threads VALUES ('agent','mine','codex');
        CREATE TABLE orchestration_v2_projection_run_attempts(run_id, thread_id, attempt_ordinal,attempt_id,provider_thread_id);
        INSERT INTO orchestration_v2_projection_run_attempts VALUES ('run','mine',1,'old','agent'), ('run','mine',2,'current','agent');
        CREATE TABLE orchestration_v2_projection_provider_turns(provider_thread_id, provider_turn_id, thread_id, run_attempt_id, ordinal);
        INSERT INTO orchestration_v2_projection_provider_turns VALUES ('agent','turn','mine','current',1),
            ('agent','old-attempt','mine','old',20), ('agent','old-turn','mine','current',0);
        CREATE TABLE orchestration_v2_projection_turn_items(
            ordinal INTEGER PRIMARY KEY, thread_id, run_id, provider_thread_id, provider_turn_id,
            parent_item_id, type, status, updated_at, payload_json);
    """)
    def item(run="run", tid="mine", native="agent", turn="turn", parent=None,
             kind="file_change", status="completed", age=0):
        writer.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES(NULL,?,?,?,?,?,?,?,?,'private')",
                       (tid, run, native, turn, parent, kind, status, stamp(now-age)))
    item(age=3)
    item(turn="old-turn")
    item(turn="old-attempt")
    item(native="helper")
    item(tid="other")
    item(run="different")
    item(parent="helper-item")
    item(status="running")
    item(kind="command_execution")
    writer.commit()
    assert reader.file_edit_milestones(["mine"], now) == {}  # changed since lifecycle read
    reader.poll()
    def deny_contents(op, table, column, *rest):
        if op == sqlite3.SQLITE_READ and column in ("payload_json", "inline_work_output"):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK
    reader._con.set_authorizer(deny_contents)
    def notes():
        return reader.file_edit_milestones(["mine"], now)
    assert notes() == {"mine": {"revision":"working:run", "at":now-3, "text":"The file edit is complete."}}
    reader._con.set_authorizer(None)
    item(status="failed")
    writer.execute("UPDATE orchestration_v2_projection_provider_threads SET driver='claudeAgent'")
    writer.commit()
    reader.poll()
    assert notes()["mine"]["text"] == "The file edit did not complete."
    assert not reader.file_edit_milestones(["mine"], now+31)
    writer.execute("UPDATE orchestration_v2_projection_provider_threads SET driver='different'")
    writer.commit()
    reader.poll()
    assert not notes()


def test_errors_recovery_and_replacement(database, tmp_path):
    writer, reader = database
    original = reader.db
    reader.db = tmp_path / 'secret.sqlite'
    assert reader.poll() == ([], ['missing'])
    assert not reader.db.exists()
    reader.db.write_bytes(b'private broken database')
    assert reader.poll() == ([], ['unreadable'])
    reader.db = original
    thread(writer, 'a', time.time())
    writer.commit()
    assert reader.poll()[0][0]['thread'] == 'a'
    # Simulate a file-identity change without unlinking a Windows file open by SQLite.
    replacement = tmp_path / 'replacement.sqlite'
    with sqlite3.connect(replacement) as other:
        writer.backup(other)
        other.execute("DELETE FROM orchestration_v2_projection_threads")
    other.close()
    reader.db = replacement
    assert reader.poll() == ([], [])
    with sqlite3.connect(replacement) as other:
        other.execute("DROP TABLE projection_projects")
    other.close()
    assert reader.poll() == ([], ['schema'])


def test_only_first_public_foreground_commentary_can_supply_an_opening(database):
    writer, reader = database
    now = int(time.time())
    thread(writer, "mine", now)
    writer.execute("INSERT INTO orchestration_v2_projection_runs VALUES ('r','mine',1,'running',?,NULL)",
                   (stamp(now-3),))
    writer.commit()
    reader.poll()
    assert reader.public_openings(["mine"], now) == {}  # Old projections provide lifecycle only.
    writer.executescript("""
        CREATE TABLE orchestration_v2_projection_provider_threads(provider_thread_id, thread_id);
        INSERT INTO orchestration_v2_projection_provider_threads VALUES ('agent','mine');
        CREATE TABLE orchestration_v2_projection_run_attempts(run_id, thread_id, attempt_ordinal,attempt_id,provider_thread_id);
        INSERT INTO orchestration_v2_projection_run_attempts VALUES ('r','mine',1,'old','agent'), ('r','mine',2,'attempt','agent');
        CREATE TABLE orchestration_v2_projection_provider_turns(provider_thread_id, provider_turn_id, thread_id, run_attempt_id, ordinal);
        INSERT INTO orchestration_v2_projection_provider_turns VALUES ('agent','current','mine','attempt',2),
             ('agent','previous','mine','attempt',1), ('agent','retry','mine','old',3);
        CREATE TABLE orchestration_v2_projection_turn_items(
            ordinal INTEGER PRIMARY KEY, thread_id, run_id, node_id, provider_thread_id, provider_turn_id,
            parent_item_id, type, status, payload_json);
        CREATE TABLE orchestration_v2_projection_messages(
            message_id TEXT PRIMARY KEY, thread_id, run_id, node_id, role, streaming, created_at, payload_json);
    """)
    def add(ix, kind="assistant_message", parent=None, turn="current", native="agent", tid="mine", run="r"):
        item = dict(messageId=str(ix), streaming=False, phase="commentary", text="Private raw provider item.")
        writer.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES(?,?,?,'node',?,?,?,?,'completed',?)",
                       (ix, tid, run, native, turn, parent, kind, json.dumps(item)))
        msg = dict(createdBy="agent",creationSource="provider",text="This must stay silent.")
        writer.execute("INSERT INTO orchestration_v2_projection_messages VALUES(?,?,?,'node','assistant',0,?,?)",
                       (str(ix), tid, run, stamp(now), json.dumps(msg)))
    add(1, "reasoning")
    add(2, "dynamic_tool")
    add(3, parent="child")
    add(4, turn="previous")
    add(5, turn="retry")
    add(6, native="helper")
    add(7, tid="another")
    add(8, run="another")
    add(9)
    add(10)  # A second commentary item must never stand in for the first.
    writer.execute("""UPDATE orchestration_v2_projection_messages SET payload_json=json_set(payload_json,
                      '$.text','I will check your log. Then I can suggest a fix.') WHERE message_id='9'""")
    writer.commit()
    assert not reader.public_openings(["mine"], now)  # Lifecycle and message must be from the same read snapshot.
    def note():
        writer.commit()
        reader.poll()
        return reader.public_openings(["mine"], now)
    expected = {"mine": dict(revision="working:r", at=now, text="I will check your log.")}
    assert note() == expected
    # A follow-up prompt on the same run qualifies the revision; its real opening stays eligible.
    reader._working_prompts["mine"] = ("working:r:m2", now, "Why did the deploy fail?", "Title")
    reader._prompt_runs["mine"] = "r"
    assert reader.public_openings(["mine"], now) == {"mine": dict(expected["mine"], revision="working:r:m2")}
    # An opening that began before the follow-up prompt answered the earlier one.
    reader._working_prompts["mine"] = ("working:r:m2", now + 1, "Why did the deploy fail?", "Title")
    assert not reader.public_openings(["mine"], now + 1)
    reader._working_prompts["mine"] = ("working:r:m2", now, "Why did the deploy fail?", "Title")
    reader._prompt_runs["mine"] = "another"  # A prompt read on another run is never compared.
    assert not reader.public_openings(["mine"], now)
    reader._working_prompts.pop("mine")
    reader._prompt_runs.pop("mine")
    assert not reader.public_openings(["mine"], now + 13)
    writer.execute("UPDATE orchestration_v2_projection_provider_threads SET thread_id='other'")
    assert not note()
    writer.execute("UPDATE orchestration_v2_projection_provider_threads SET thread_id='mine'")
    for field, value in (("phase","final_answer"), ("phase",None), ("phase","analysis"), ("messageId","unpublished")):
        writer.execute("UPDATE orchestration_v2_projection_turn_items SET payload_json=json_set(payload_json,?,?) "
                       "WHERE ordinal=9", ("$." + field, value))
        assert not note()
        writer.execute("UPDATE orchestration_v2_projection_turn_items SET payload_json=json_set(payload_json,?,?) "
                       "WHERE ordinal=9", ("$." + field, "9" if field == "messageId" else "commentary"))
    for column, wrong, restored in (("thread_id","other","mine"), ("run_id","wrong","r"), ("node_id","child","node"),
                                     ("role","user","assistant")):
        writer.execute(f"UPDATE orchestration_v2_projection_messages SET {column}=? WHERE message_id='9'", (wrong,))
        assert not note()
        writer.execute(f"UPDATE orchestration_v2_projection_messages SET {column}=? WHERE message_id='9'", (restored,))
    for field, wrong, restored in (("createdBy", "user","agent"), ("creationSource","mcp","provider")):
        writer.execute("UPDATE orchestration_v2_projection_messages SET payload_json=json_set(payload_json,?,?) "
                       "WHERE message_id='9'", ("$." + field,wrong))
        assert not note()
        writer.execute("UPDATE orchestration_v2_projection_messages SET payload_json=json_set(payload_json,?,?) "
                       "WHERE message_id='9'", ("$." + field,restored))
    writer.execute("""UPDATE orchestration_v2_projection_messages SET streaming=1,
                      payload_json=json_set(payload_json,'$.text','I will check your') WHERE message_id='9'""")
    writer.execute("""UPDATE orchestration_v2_projection_turn_items SET status='running',
                      payload_json=json_set(payload_json,'$.streaming',json('true')) WHERE ordinal=9""")
    assert not note()
    writer.execute("""UPDATE orchestration_v2_projection_messages SET payload_json=json_set(payload_json,
                      '$.text','I will check your log. Then I') WHERE message_id='9'""")
    assert note() == expected
    writer.execute("UPDATE orchestration_v2_projection_runs SET status='completed'")
    assert not note()


def test_delegated_from_and_user_priority_survive_subagent_burst(database, monkeypatch, tmp_path):
    from hook import quiet

    monkeypatch.setattr(quiet, "LISTEN_DIR", str(tmp_path / "tts-listen"))
    writer, reader = database
    now = int(time.time())
    thread(writer, "user-main", now - 500, {"createdBy": "user", "creationSource": "web"})
    thread(writer, "mcp:launch:phone1", now - 400, {"createdBy": "agent", "creationSource": "mcp"})
    quiet.mark_phone_thread("mcp:launch:phone1")
    thread(writer, "mcp:launch:remote1", now - 10, {
        "createdBy": "agent",
        "creationSource": "mcp",
        "delegatedFrom": {"environmentId": "22222222-3333-4444-8555-666666666666", "threadId": "user-main", "title": "Main"},
        "lineage": {"parentThreadId": None, "relationshipToParent": None},
    })
    for i in range(210):
        thread(writer, f"thread:subagent:{i:04d}", now + i, {
            "createdBy": "agent",
            "creationSource": "provider",
            "lineage": {"parentThreadId": "user-main", "relationshipToParent": "subagent"},
        })
    writer.commit()
    rows, issues = reader.poll()
    assert not issues and len(rows) == 200
    by_id = {r["thread"]: r for r in rows}
    # User thread survives even when >200 newer subagents exist.
    assert "user-main" in by_id
    assert by_id["user-main"]["parent"] is None and "subagent" not in by_id["user-main"]
    # Insert a fresh remote-delegated thread inside the top window and verify parent extraction.
    thread(writer, "mcp:launch:remote2", now + 300, {
        "createdBy": "agent",
        "creationSource": "mcp",
        "delegatedFrom": {"environmentId": "22222222-3333-4444-8555-666666666666", "threadId": "user-main"},
    })
    thread(writer, "mcp:helper-bg", now + 301, {"createdBy": "agent", "creationSource": "mcp"})
    thread(writer, "mcp:launch:phone2", now + 302, {"createdBy": "agent", "creationSource": "mcp"})
    quiet.mark_phone_thread("mcp:launch:phone2")
    writer.commit()
    rows2, _ = reader.poll()
    by_id2 = {r["thread"]: r for r in rows2}
    assert by_id2["mcp:launch:remote2"]["parent"] == "user-main"
    assert by_id2["mcp:helper-bg"].get("subagent") is True
    assert "subagent" not in by_id2["mcp:launch:phone2"]
