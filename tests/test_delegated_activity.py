"""Turn-scoped delegated activity: the shared foundation and its read path.

Every fixture here is synthetic — plain dict rows for the pure functions and an
isolated SQLite projection for the read path. Nothing touches a live T3 database,
provider, network or GUI.
"""

import sqlite3

import delegated_activity as da
from t3_relay_schema import t3_reply
import t3_controls as controls


def sub(i, run, *, status="completed", updated=None, **overrides):
    """One fully-populated synthetic subagent row for child ``i`` of turn ``run``."""
    hex_id = f"{i:016x}"
    row = dict(
        subagent_id=f"node:provider:codex:native-item:task%3A{hex_id}",
        child_thread_id=f"thread:subagent:{hex_id}",
        run_id=run,
        parent_node_id=f"node:run:run%3Athread%3Amcp%3Aone%3Aordinal%3A{hex_id[:1]}:root",
        origin="provider_native",
        status=status,
        started_at="2026-11-19T05:30:09.800Z",
        completed_at="2026-11-19T05:35:32.430Z" if status == "completed" else None,
        updated_at=updated or "2026-11-19T05:35:32.436Z",
        completion_delivery_state="delivered" if status == "completed" else None,
        provider_instance_id="codex",
        title=f"Child {i}",
    )
    row.update(overrides)
    return row


def test_record_keeps_existing_fields_and_adds_optional_ones():
    rec = da.record(sub(1, "run:thread:mcp:one:ordinal:1"))
    assert rec["thread"] == "thread:subagent:0000000000000001"
    assert rec["title"] == "Child 1"
    assert rec["status"] == "completed"
    assert rec["provider"] == "codex"
    # relationship, timing and completeness preserved as optional fields
    assert rec["id"] == "node:provider:codex:native-item:task%3A0000000000000001"
    assert rec["run"] == "run:thread:mcp:one:ordinal:1"
    assert rec["parentNode"].startswith("node:run:run%3Athread")
    assert rec["origin"] == "provider_native"
    assert rec["startedAt"] == "2026-11-19T05:30:09.800Z"
    assert rec["completedAt"] == "2026-11-19T05:35:32.430Z"
    assert rec["updatedAt"] == "2026-11-19T05:35:32.436Z"
    assert rec["delivery"] == "delivered"


def test_record_omits_absent_fields_instead_of_fabricating_them():
    rec = da.record(sub(1, None, status="running", completed_at=None, completion_delivery_state=None,
                        parent_node_id=None, origin=None))
    # existing fields always present; title and provider stay, thread survives
    assert rec["thread"] == "thread:subagent:0000000000000001"
    assert rec["title"] == "Child 1"
    assert rec["status"] == "running"
    assert rec["provider"] == "codex"
    # absent relationship/timing/completeness are dropped, never "" or None placeholders
    for key in ("run", "parentNode", "origin", "completedAt", "delivery"):
        assert key not in rec
    assert "startedAt" in rec  # supplied even for a running child


def test_record_legacy_row_has_only_the_existing_four_fields():
    rec = da.record(dict(child_thread_id="mcp:child", title="Child",
                         status="completed", provider_instance_id="codex"))
    assert rec == dict(thread="mcp:child", title="Child", status="completed", provider="codex")


def test_latest_collapses_duplicate_updates_to_the_newest_state():
    # the same child appears twice: a stale "running" update, then a newer "completed".
    stale = sub(1, "run:thread:mcp:one:ordinal:1", status="running",
                updated="2026-11-19T05:00:00.000Z", completed_at=None, completion_delivery_state=None)
    fresh = sub(1, "run:thread:mcp:one:ordinal:1", status="completed",
                updated="2026-11-19T05:35:32.436Z")
    other = sub(2, "run:thread:mcp:one:ordinal:1")

    result = da.latest([da.record(stale), da.record(fresh), da.record(other)])
    assert len(result) == 2
    kept = next(r for r in result if r["thread"].endswith("0000000000000001"))
    assert kept["status"] == "completed"
    assert kept["delivery"] == "delivered"


def test_group_by_turn_keeps_distinct_groups_of_three_and_nine():
    three = [sub(i, "run:thread:mcp:one:ordinal:1") for i in range(1, 4)]
    nine = [sub(i, "run:thread:mcp:one:ordinal:2") for i in range(10, 19)]
    groups = da.group_by_turn([da.record(r) for r in three + nine])

    assert set(groups) == {"run:thread:mcp:one:ordinal:1", "run:thread:mcp:one:ordinal:2"}
    assert len(groups["run:thread:mcp:one:ordinal:1"]) == 3
    assert len(groups["run:thread:mcp:one:ordinal:2"]) == 9
    # the two groups never merge: distinct turns stay distinct
    assert groups["run:thread:mcp:one:ordinal:1"] != groups["run:thread:mcp:one:ordinal:2"]


def test_group_by_turn_puts_a_child_with_no_parent_turn_under_none():
    parented = sub(1, "run:thread:mcp:one:ordinal:1")
    orphan = sub(2, None)
    groups = da.group_by_turn([da.record(parented), da.record(orphan)])
    assert groups[None] == [da.record(orphan)]
    assert len(groups["run:thread:mcp:one:ordinal:1"]) == 1


def test_records_caps_at_the_read_path_limit():
    rows = [sub(i, "run:thread:mcp:one:ordinal:1") for i in range(1, da.OUTPUT_LIMIT + 6)]
    assert len(da.records(rows)) == da.OUTPUT_LIMIT


def test_parent_only_thread_has_no_children():
    assert da.records([]) == []
    assert da.group_by_turn([]) == {}


def test_query_subagents_reads_legacy_projection(monkeypatch):
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT, title TEXT);
        CREATE TABLE orchestration_v2_projection_subagents
            (thread_id TEXT, child_thread_id TEXT, status TEXT, provider_instance_id TEXT, updated_at TEXT);
        INSERT INTO orchestration_v2_projection_threads VALUES ('mcp:child', 'Review');
        INSERT INTO orchestration_v2_projection_subagents VALUES
            ('mcp:parent', 'mcp:child', 'running', 'fixture', '2026-11-19T05:00:00Z'),
            ('mcp:sibling', 'mcp:other', 'running', 'fixture', '2026-11-19T06:00:00Z');
    """)
    monkeypatch.setattr(controls.quiet, "_connect", lambda: con)
    assert controls.query_subagents("mcp:parent") == [dict(
        thread="mcp:child", title="Review", status="running", provider="fixture",
        updatedAt="2026-11-19T05:00:00Z")]


def test_query_subagents_read_path_groups_deduplicates_and_validates(tmp_path, monkeypatch):
    home = tmp_path / "t3-home"
    (home / "userdata").mkdir(parents=True)
    monkeypatch.setenv("T3CODE_HOME", str(home))
    db = home / "userdata" / "statev2.sqlite"
    con = sqlite3.connect(db)
    try:
        con.executescript("""
        CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT, title TEXT);
        CREATE TABLE orchestration_v2_projection_subagents
        (thread_id TEXT, child_thread_id TEXT, subagent_id TEXT, run_id TEXT, parent_node_id TEXT,
         origin TEXT, status TEXT, started_at TEXT, completed_at TEXT, completion_delivery_state TEXT,
         provider_instance_id TEXT, updated_at TEXT);
        """)
        children = [sub(i, "run:thread:mcp:one:ordinal:1") for i in range(1, 4)]  # turn A: three
        children += [sub(i, "run:thread:mcp:one:ordinal:2") for i in range(10, 19)]  # turn B: nine
        # a duplicate update for child 1: a newer completed row supersedes the first
        children.append(sub(1, "run:thread:mcp:one:ordinal:1", updated="2026-11-19T06:00:00.000Z"))
        # an orphan with no parent turn and no completed marker
        children.append(sub(99, None, status="running", completed_at=None,
                            completion_delivery_state=None))
        con.executemany(
            "INSERT INTO orchestration_v2_projection_subagents VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [("mcp:one",) + _subagent_row(r) for r in children])
        for r in children:
            con.execute("INSERT OR IGNORE INTO orchestration_v2_projection_threads VALUES (?,?)",
                        (r["child_thread_id"], r["title"]))
    finally:
        con.commit()
        con.close()

    result = controls.query_subagents("mcp:one")
    # duplicate child 1 collapsed; orphan retained; turn groups of 3 and 9 preserved.
    assert len(result) == 3 + 9 + 1
    by_thread = {r["thread"]: r for r in result}
    child1 = by_thread["thread:subagent:0000000000000001"]
    assert child1["updatedAt"] == "2026-11-19T06:00:00.000Z"   # newest duplicate won
    orphan_rec = by_thread["thread:subagent:0000000000000063"]
    assert "run" not in orphan_rec and "completedAt" not in orphan_rec and "delivery" not in orphan_rec

    # every record still satisfies the authorized read path's reply schema
    detail = dict(thread="mcp:one", listen="auto", status="running", actions=[],
                  messages=[], activity=[], title="Lead", subagents=result)
    assert t3_reply({"op": "detail", "thread": "mcp:one"}, detail)


def _subagent_row(r):
    """A subagent projection row (thread_id supplied separately by the caller)."""
    return (
        r["child_thread_id"], r["subagent_id"], r["run_id"], r["parent_node_id"], r["origin"],
        r["status"], r["started_at"], r["completed_at"], r["completion_delivery_state"],
        r["provider_instance_id"], r["updated_at"],
    )
