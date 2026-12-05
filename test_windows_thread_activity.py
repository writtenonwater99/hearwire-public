"""Windows delegated-activity presenter, driven through the production module.

``thread_activity`` is the GUI-free decision layer the tray's activity section
renders; ``thread_pages`` is a thin Tk shell. These checks exercise the exact
``build``, ``parse_subagents``, ``run_label``, ``child_line`` and
``reconcile_expansion`` the widgets call, with sanitized synthetic records only —
no live T3 database, provider, network or GUI. A record here is what
``delegated_activity.records`` already emits, so the desktop never sees raw rows.

The pinned behaviours:

* distinct parent turns stay distinct groups (three vs nine, never merged);
* out-of-order input and duplicate updates (a stale then a fresh row for one child)
  collapse to the newest state before grouping;
* a parent-only thread, an unavailable reply, an unknown-parent child and the
  20-record cap are each reported distinctly, never guessed away.
"""
import delegated_activity as da

from desktop.windows import thread_activity, thread_presenter


def child(i, run, *, status="completed", updated=None, **overrides):
    """One already-shaped child record, as ``delegated_activity.records`` emits."""
    rec = dict(
        thread=f"thread:subagent:{i:016x}",
        title=f"Child {i}",
        status=status,
        provider="codex",
        id=f"node:provider:codex:native-item:task%3A{i:016x}",
    )
    if run is not None:
        rec["run"] = run
    if updated:
        rec["updatedAt"] = updated
    rec.update(overrides)
    return rec


RUN_A = "run:thread:mcp:one:ordinal:1"
RUN_B = "run:thread:mcp:one:ordinal:2"


def test_reader_places_each_group_once_at_its_last_visible_message():
    session = {"origin": "desk", "thread": "mcp:one"}
    messages = [
        dict(id="a1", role="user", text="Review this", run=RUN_A),
        dict(id="a2", role="assistant", text="Reviewed", run=RUN_A),
        dict(id="b1", role="assistant", text="Next review", run=RUN_B),
    ]
    history = thread_presenter.render_history(session, messages)
    three = [child(i, RUN_A) for i in range(1, 4)]
    nine = [child(i, RUN_B) for i in range(10, 19)]
    groups = thread_activity.build(nine + three)["groups"]
    collapsed = thread_presenter.place_activity(history, groups, set())
    assert [(f["kind"], f["key"]) for f in collapsed.frames] == [
        ("id", "a1"), ("id", "a2"), ("activity", RUN_A),
        ("id", "b1"), ("activity", RUN_B),
    ]
    position = thread_presenter.capture_anchor(collapsed, collapsed.frames[3]["start"] + 4, following=False)
    expanded = thread_presenter.place_activity(history, list(reversed(groups)), {RUN_A})
    assert expanded.frames[2]["text"].splitlines()[1:] == [thread_activity.child_line(c) for c in three]
    assert len(expanded.frames[4]["text"].splitlines()) == 1
    assert thread_presenter.restore_offset(position, expanded) == expanded.frames[3]["start"] + 4
    for frame in expanded.frames:
        assert expanded.body[frame["start"]:frame["end"]] == frame["text"]
    assert [f["key"] for f in history.frames] == ["a1", "a2", "b1"]


def test_reader_leaves_unmatched_and_unknown_runs_in_the_activity_section():
    session = {"origin": "desk", "thread": "mcp:one"}
    groups = thread_activity.build([child(1, RUN_A), child(2, None)])["groups"]
    # A missing run and a different run with the same displayed ordinal both lack an exact match.
    messages = [dict(id="legacy", role="user", text="First"),
                dict(id="other", role="assistant", text="Second", run="other:ordinal:1")]
    history = thread_presenter.render_history(session, messages)
    assert thread_presenter.place_activity(history, groups, {RUN_A, None}) is history
    assert {g["key"] for g in groups} == {RUN_A, None}


def test_build_keeps_groups_of_three_and_nine_distinct():
    three = [child(i, RUN_A) for i in range(1, 4)]
    nine = [child(i, RUN_B) for i in range(10, 19)]
    model = thread_activity.build(three + nine)

    assert model["kind"] == "groups"
    assert model["count"] == 12
    assert model["partial"] is False
    assert model["has_unknown_parent"] is False
    by_label = {g["label"]: g for g in model["groups"]}
    assert set(by_label) == {"Turn 1", "Turn 2"}
    assert len(by_label["Turn 1"]["children"]) == 3
    assert len(by_label["Turn 2"]["children"]) == 9


def test_build_collapses_out_of_order_duplicate_updates():
    stale = child(1, RUN_A, status="running", updated="2026-11-19T05:00:00.000Z")
    fresh = child(1, RUN_A, status="completed", updated="2026-11-19T05:35:32.436Z")
    other = child(2, RUN_A)
    # Interleave so the stale row arrives after its fresher duplicate in input order.
    model = thread_activity.build([other, fresh, stale])

    assert model["count"] == 2                 # duplicate child 1 collapsed
    group = model["groups"][0]
    assert group["label"] == "Turn 1"
    kept = next(r for r in group["children"] if r["thread"].endswith("0000000000000001"))
    assert kept["status"] == "completed"       # newest update won


def test_build_parent_only_thread_has_no_children():
    model = thread_activity.build([])
    assert model["kind"] == "parent_only"
    assert model["note"] == thread_activity.PARENT_ONLY_NOTE
    assert model["groups"] == [] and model["count"] == 0


def test_build_unavailable_when_the_reply_could_not_be_read():
    model = thread_activity.build([], unavailable=True)
    assert model["kind"] == "unavailable"
    assert model["note"] == thread_activity.UNAVAILABLE_NOTE


def test_build_puts_a_child_with_no_parent_turn_under_unknown_parent():
    parented = child(1, RUN_A)
    orphan = child(99, None)
    model = thread_activity.build([parented, orphan])

    assert model["has_unknown_parent"] is True
    unknown = next(g for g in model["groups"] if g["unknown_parent"])
    assert unknown["label"] == thread_activity.UNKNOWN_PARENT_LABEL
    assert unknown["children"][0]["thread"] == orphan["thread"]


def test_build_flags_the_twenty_record_cap():
    at_cap = [child(i, RUN_A) for i in range(1, da.OUTPUT_LIMIT + 1)]
    under = [child(i, RUN_A) for i in range(1, da.OUTPUT_LIMIT)]
    assert thread_activity.build(at_cap)["partial"] is True
    assert thread_activity.build(under)["partial"] is False


def test_build_ignores_malformed_rows_instead_of_raising():
    model = thread_activity.build([child(1, RUN_A), "not a record", None])
    assert model["count"] == 1


def test_run_label_parses_the_turn_ordinal_and_never_invents_one():
    assert thread_activity.run_label("run:thread:mcp:one:ordinal:1") == "Turn 1"
    assert thread_activity.run_label("run:thread:mcp:one:ordinal:12") == "Turn 12"
    assert thread_activity.run_label("run:thread:mcp:one:ordinal:xyz") == "run:thread:mcp:one:ordinal:xyz"
    assert thread_activity.run_label("") == thread_activity.UNKNOWN_PARENT_LABEL


def test_child_line_reads_title_status_and_provider():
    assert thread_activity.child_line(child(1, RUN_A)) == "Child 1 · completed · codex"
    assert thread_activity.child_line({}) == "Untitled child · unknown"


def test_parse_subagents_accepts_only_the_requested_thread():
    good = {"thread": "mcp:one", "origin": "laptop", "subagents": [child(1, RUN_A)]}
    assert thread_activity.parse_subagents(good, "laptop", "mcp:one") == good["subagents"]

    assert thread_activity.parse_subagents({"thread": "mcp:two", "subagents": []}, "laptop", "mcp:one") is None
    assert thread_activity.parse_subagents({"thread": "mcp:one", "origin": "mac", "subagents": []},
                                           "laptop", "mcp:one") is None
    assert thread_activity.parse_subagents({"thread": "mcp:one"}, "laptop", "mcp:one") is None  # no list
    assert thread_activity.parse_subagents("junk", "laptop", "mcp:one") is None


def test_reconcile_expansion_keeps_present_groups_and_drops_gone_ones():
    groups = [{"key": RUN_A}, {"key": RUN_B}, {"key": None}]
    expanded = {RUN_A, "run:gone:ordinal:9", None}
    kept = thread_activity.reconcile_expansion(expanded, groups)
    assert kept == {RUN_A, None}                # RUN_B stays collapsed (new), gone key dropped
