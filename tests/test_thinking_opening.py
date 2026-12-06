"""Tests for minimal-resource spoken thinking confirmations, multi-thread routing, and playback handover."""
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import struct
import time
from types import SimpleNamespace

import numpy as np
import pytest

import desktop_policy
import hub
import hub_store as store
import inbox_relay
import inbox_t3
import mac_playback_meter
import phone
import policy_job
import relay_writes
import speakability
import speech_policy
import thinking_opening
from hook import inbox_hook, quiet, remote_relay
from test_key_updates import Rig
from test_opening_follow_through import stamp
from test_speaker_fakes import FakeEngine, load_speaker, make_speaker, spoken_pieces


# ------------------------------------------------------------------ Stage 1 shaper & speakability

def test_shaper_prefers_action_over_restatement_and_normalizes_intent():
    raw = (
        "The user wants me to debug MacCaptions.swift and MacHomeHeading.swift. "
        "Let's check why the Mac caption header drops the thread title."
    )
    out = thinking_opening.shape_thinking_confirmation(raw, streaming=False)
    assert out == "Checking why the Mac caption header drops the thread title."
    assert 5 <= len(out.split()) <= 16 and len(out) <= 110


@pytest.mark.parametrize("raw,expected_start", [
    ("First, I'll trace the flaky Windows click test and find the race condition.", "Tracing "),
    ("Okay. Hmm. I need to compare Redis and SQLite for the hub cache.", "Comparing "),
    ("Let's inspect key_updates.py:167-175 where phone routing is handled.", "Inspecting "),
])
def test_shaper_rewrites_analytical_prefixes(raw, expected_start):
    out = thinking_opening.shape_thinking_confirmation(raw, streaming=False)
    assert out is not None
    assert out.startswith(expected_start), out
    assert 5 <= len(out.split()) <= 16
    assert len(out) <= 110
    assert inbox_hook.valid_milestone_text(out)
    assert ".py" not in out and ":167" not in out


def test_commentary_prefers_a_concrete_next_step_to_a_generic_preamble():
    prompt = "The mic works on Mac but Windows is silent."
    preamble = "I’ll look into the microphone issue."
    detail = "I’ll compare the input device each machine selected."
    assert speakability.opening_sentence(preamble + " " + detail, prompt_text=prompt) == detail
    assert speakability.opening_sentence(preamble, prompt_text=prompt) == preamble
    assert speakability.opening_sentence(preamble + " I’ll compare", complete=False, prompt_text=prompt) is None
    assert speakability.opening_sentence("I’ll take a look.", prompt_text=prompt) is None


def test_a_short_factual_answer_is_not_mistaken_for_a_recap():
    prompt = "Check whether the tests pass."
    assert speakability.opening_sentence("The tests pass.", prompt_text=prompt) == "The tests pass."
    for restated in ("I'll check whether the tests pass.", "Checking whether the tests pass.",
                     "Check whether the tests pass."):
        assert speakability.opening_is_recap(restated, prompt)
        assert speakability.opening_sentence(restated, prompt_text=prompt) is None
    assert speakability.opening_sentence(
        "I'll check whether the tests pass. The tests pass.", prompt_text=prompt) == "The tests pass."


@pytest.mark.parametrize("marker", ["- ", "* ", "1. "])
def test_shaper_reads_list_prefixed_action_sentences(marker):
    assert thinking_opening.shape_thinking_confirmation(
        marker + "I will compare the relay timestamps against the phone clock.\n"
    ) == "Comparing the relay timestamps against the phone clock."


def test_shaper_drops_a_recap_before_rewriting_coordinated_verbs():
    raw = "I will check the relay logs and restart the hub service."
    assert thinking_opening.shape_thinking_confirmation(
        raw, prompt_text="Check the relay logs and restart the hub service.") is None
    assert thinking_opening.shape_thinking_confirmation(
        raw, prompt_text="Why is the audio late?") == "Checking the relay logs and restarting the hub service."


def test_shaper_waits_for_a_detail_beyond_the_prompt():
    assert thinking_opening.shape_thinking_confirmation(
        "The user asked to verify the backup schedule across all machines."
    ) is None
    assert thinking_opening.shape_thinking_confirmation(
        "I will fix the missing captions. I will compare timestamps on the phone and the relay.",
        prompt_text="Fix the missing captions.",
    ) == "Comparing timestamps on the phone and the relay."


def test_shaper_strips_paths_backticks_links_tools_and_percent_ids():
    raw = (
        "Let's run read_file on [key_updates.py:42-99](file:///C:/example/key_updates.py) "
        "and fix `command%3Amcp%3Alaunch%3Aabcdef123456` in the caption header."
    )
    out = thinking_opening.shape_thinking_confirmation(raw, streaming=False)
    assert out is not None
    for forbidden in ("read_file", "%3A", "file://", "`", "[", "]", ":42", ".py", "C:"):
        assert forbidden not in out, f"leaked {forbidden!r} in {out!r}"
    assert len(out) <= 110


def test_shaper_streaming_triggers_and_empty_rejections():
    # Closed bold header >= 12 chars fires immediately while streaming.
    header = thinking_opening.shape_thinking_confirmation("**Checking relay latency**", streaming=True, elapsed_s=0.1)
    assert header is not None and header.startswith("Checking relay latency")
    assert 5 <= len(header.split()) <= 16

    # Incomplete sentence with <1.0s elapsed waits.
    partial = "Let's check why the relay takes so long to wake up"
    assert thinking_opening.shape_thinking_confirmation(partial, streaming=True, elapsed_s=0.3) is None

    # Clause boundary >= 45 chars fires once elapsed >= 1.0s.
    clause = "Let's check why the relay takes so long to wake up, and see if file wake helps"
    out = thinking_opening.shape_thinking_confirmation(clause, streaming=True, elapsed_s=1.2)
    assert out == "Checking why the relay takes so long to wake up."

    # Complete sentence >= 30 chars fires immediately while streaming.
    sent = "Let's check why the Mac caption header drops the thread title. More details"
    assert thinking_opening.shape_thinking_confirmation(sent, streaming=True, elapsed_s=0.2) == (
        "Checking why the Mac caption header drops the thread title."
    )

    # Filler, meta instructions, refusals -> None (never boilerplate).
    for bad in (
        "Okay. Wait. Hmm.",
        "The owner asked about the update. Maybe the device was unplugged.",
        "Perhaps the user is worried about their microphone.",
        "<USER_REQUEST> Follow the critical rules in t3_code_instructions.",
        "I'm sorry, I cannot comply with that request.",
        "",
    ):
        assert thinking_opening.shape_thinking_confirmation(bad, streaming=False) is None


def test_shaper_is_fast_and_has_no_network_or_llm_dependencies():
    src = Path(thinking_opening.__file__).read_text(encoding="utf-8")
    for forbidden in ("urllib", "http.client", "requests", "ollama", "11434", "summary_backend"):
        assert forbidden not in src
    sample = "The user wants me to trace MacCaptions.swift. Let's inspect why the header loses its title."
    t0 = time.perf_counter()
    for _ in range(50):
        assert thinking_opening.shape_thinking_confirmation(sample, streaming=False)
    assert (time.perf_counter() - t0) < 0.25


def test_speakability_clean_markup_and_opening_phrase():
    assert speakability.opening_sentence("Try `git help`.", complete=True) is None
    assert speakability.opening_sentence("Looking into `key_updates.py` routing.", complete=True, clean_markup=True) == (
        "Looking into key_updates.py routing."
    )
    assert speakability.opening_sentence("Alright. Hmm. Let's see. Checking the relay now.", complete=True) == (
        "Checking the relay now."
    )
    cleaned = speakability.opening_phrase(
        "Inspecting command%3Amcp%3Alaunch%3Adeadbeef1234 and foo.py:42-88 for 12345678-1234-1234-1234-123456789abc",
        budget=110,
    )
    assert "%3A" not in cleaned and ":42" not in cleaned and "12345678" not in cleaned
    assert cleaned.endswith(".") and len(cleaned) <= 110


# ------------------------------------------------------------------ T3 reasoning & quiet authorship

def _rich_t3_db(root, thread="t1", *, run_payload=None, user_msgs=(), reasoning=None, commentary=None):
    db = root / "statev2.sqlite"
    con = sqlite3.connect(db)
    now = time.time()
    con.executescript("""
        CREATE TABLE projection_projects(project_id TEXT PRIMARY KEY, title TEXT);
        INSERT INTO projection_projects VALUES ('p', 'Hearwire');
        CREATE TABLE orchestration_v2_projection_threads (
            thread_id TEXT PRIMARY KEY, project_id, title, provider_instance_id, default_provider,
            updated_at TEXT, archived_at, deleted_at, payload_json);
        CREATE TABLE orchestration_v2_projection_runs (
            run_id TEXT PRIMARY KEY, thread_id, ordinal INTEGER, status, requested_at, completed_at, payload_json);
        CREATE TABLE orchestration_v2_projection_runtime_requests (
            runtime_request_id TEXT PRIMARY KEY, thread_id, status, created_at);
        CREATE TABLE orchestration_v2_projection_provider_threads(provider_thread_id, thread_id, driver, payload_json);
        CREATE TABLE orchestration_v2_projection_run_attempts(run_id, thread_id, attempt_ordinal, attempt_id, provider_thread_id);
        CREATE TABLE orchestration_v2_projection_provider_turns(provider_thread_id, provider_turn_id, thread_id, run_attempt_id, ordinal);
        CREATE TABLE orchestration_v2_projection_turn_items(
            ordinal INTEGER PRIMARY KEY, thread_id, run_id, node_id, provider_thread_id, provider_turn_id,
            parent_item_id, type, status, updated_at, payload_json);
        CREATE TABLE orchestration_v2_projection_messages(
            message_id TEXT PRIMARY KEY, thread_id, run_id, node_id, role, streaming, created_at, updated_at, payload_json);
    """)
    con.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?, 'p', 'Caption bug', 'claudeAgent', 'claudeAgent', ?, NULL, NULL, ?)",
                (thread, stamp(now), json.dumps(dict(createdBy="user", creationSource="web"))))
    rpayload = dict(startedAt=stamp(now - 1))
    if run_payload:
        rpayload.update(run_payload)
    con.execute("INSERT INTO orchestration_v2_projection_runs VALUES ('r1', ?, 1, 'running', ?, NULL, ?)",
                (thread, stamp(now - 4), json.dumps(rpayload)))
    con.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES ('pt1', ?, 'claudeAgent', ?)",
                (thread, json.dumps({"nativeThreadRef": {"nativeId": "native-" + thread}})))
    con.execute("INSERT INTO orchestration_v2_projection_run_attempts VALUES ('r1', ?, 1, 'a1', 'pt1')", (thread,))
    con.execute("INSERT INTO orchestration_v2_projection_provider_turns VALUES ('pt1', 'turn1', ?, 'a1', 1)", (thread,))
    for idx, (mid, payload) in enumerate(user_msgs):
        con.execute("INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, 'r1', 'n0', 'user', 0, ?, ?, ?)",
                    (mid, thread, stamp(now - 3 + idx * 0.1), stamp(now - 3 + idx * 0.1), json.dumps(payload)))
    if commentary is not None:
        con.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES (NULL, ?, 'r1', 'n1', 'pt1', 'turn1', NULL, 'assistant_message', 'completed', ?, ?)",
                    (thread, stamp(now - 0.5), json.dumps(dict(messageId="m1", streaming=False, phase="commentary"))))
        con.execute("INSERT INTO orchestration_v2_projection_messages VALUES ('m1', ?, 'r1', 'n1', 'assistant', 0, ?, ?, ?)",
                    (thread, stamp(now - 0.6), stamp(now - 0.5), json.dumps(dict(createdBy="agent", creationSource="provider", text=commentary))))
    if reasoning is not None:
        r_text, r_status, r_streaming = reasoning
        con.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES (NULL, ?, 'r1', 'n1', 'pt1', 'turn1', NULL, 'reasoning', ?, ?, ?)",
                    (thread, r_status, stamp(now - 0.2), json.dumps(dict(startedAt=stamp(now - 1), streaming=r_streaming, text=r_text))))
    con.commit()
    return db, con, now


def test_t3_phase_start_extracts_started_at_and_live_streaming_reasoning(tmp_path):
    db, con, now = _rich_t3_db(
        tmp_path,
        user_msgs=[("u1", dict(createdBy="user", creationSource="web", text="Fix Mac header"))],
        reasoning=("Let's check why the Mac caption header drops the thread title. Still thinking", "running", True),
    )
    reader = inbox_t3.Reader(db)
    try:
        rows, issues = reader.poll()
        assert not issues and len(rows) == 1
        # phase_at comes from $.startedAt (~now-1), not requested_at (~now-4).
        assert abs(rows[0]["phase_at"] - (now - 1)) < 1.0
        openings = reader.public_openings(["t1"], now)
        assert openings["t1"]["text"] == "Checking why the Mac caption header drops the thread title."
    finally:
        reader.close()
        con.close()


def test_t3_uses_the_second_public_sentence_when_the_first_repeats_the_prompt(tmp_path):
    db, con, now = _rich_t3_db(
        tmp_path,
        user_msgs=[("u1", dict(createdBy="user", creationSource="web", text="Fix the missing captions."))],
        commentary="I'll fix the missing captions. I'll compare timestamps on the phone and the relay.",
        reasoning=("Let's inspect something else entirely for comparison.", "completed", False),
    )
    reader = inbox_t3.Reader(db)
    try:
        reader.poll()
        opening = reader.public_openings(["t1"], now)["t1"]
        assert opening["text"] == "I'll compare timestamps on the phone and the relay."
    finally:
        reader.close()
        con.close()


def test_t3_commentary_with_backticks_wins_over_reasoning_and_no_static_fallback(tmp_path):
    db, con, now = _rich_t3_db(
        tmp_path,
        user_msgs=[("u1", dict(createdBy="user", creationSource="web", text="Check key updates"))],
        commentary="Looking into `key_updates.py` multi-thread routing.",
        reasoning=("Let's check something else entirely for comparison.", "completed", False),
    )
    reader = inbox_t3.Reader(db)
    try:
        reader.poll()
        openings = reader.public_openings(["t1"], now)
        assert openings["t1"]["text"] == "Looking into key_updates.py multi-thread routing."
    finally:
        reader.close()
        con.close()

    # Without commentary or clean reasoning: empty (never START_CONFIRMATION).
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    db2, con2, now2 = _rich_t3_db(
        empty_dir,
        user_msgs=[("u1", dict(createdBy="user", creationSource="web", text="Hello"))],
        reasoning=None,
    )
    reader2 = inbox_t3.Reader(db2)
    try:
        reader2.poll()
        assert reader2.public_openings(["t1"], now2) == {}
    finally:
        reader2.close()
        con2.close()


@pytest.mark.parametrize("case,run_payload,user_msgs,expected", [
    ("human_web", None, [("u1", dict(createdBy="user", creationSource="web", text="Check memory"))], True),
    ("human_mobile", None, [("u1", dict(createdBy="user", creationSource="mobile", text="Check memory"))], True),
    ("human_server_direct", None, [("u1", dict(createdBy="user", creationSource="server", text="Yes, proceed"))], True),
    ("server_delegated", dict(delegatedCompletion={"id": "d1"}), [("u1", dict(createdBy="user", creationSource="server", text="Done"))], False),
    ("idle_compaction", None, [("u1", dict(createdBy="user", creationSource="web", idleCompaction=True, text="Compact"))], False),
    ("scheduled", None, [("u1", dict(createdBy="agent", creationSource="mcp", scheduledTaskId="s1", text="Run"))], False),
    ("notification", None, [("u1", dict(createdBy="agent", creationSource="provider", notification={"id": 1}, text="Ping"))], False),
    ("workflow", None, [("u1", dict(createdBy="agent", creationSource="provider", workflowScript=True, text="Step"))], False),
    ("sender_thread", None, [("u1", dict(createdBy="agent", creationSource="mcp", senderThreadId="other", text="Sub"))], False),
    ("delegated_task_run", dict(delegatedTaskId="task1"), [("u1", dict(createdBy="user", creationSource="web", text="Work"))], False),
    ("restart_cont_run", dict(restartContinuationOfRunId="r0"), [("u1", dict(createdBy="user", creationSource="web", text="Cont"))], False),
    ("slash_compact", None, [("u1", dict(createdBy="user", creationSource="web", text="/compact"))], False),
    ("slash_clear", None, [("u1", dict(createdBy="user", creationSource="web", text="/clear"))], False),
    ("slash_status", None, [("u1", dict(createdBy="user", creationSource="web", text="/status"))], False),
    ("voice_off", None, [("u1", dict(createdBy="user", creationSource="web", text="voice off"))], False),
    ("slash_plan_work", None, [("u1", dict(createdBy="user", creationSource="web", text="/plan redesign router"))], True),
    ("coalesced_human_and_delegated", dict(delegatedCompletion={"id": "d1"}), [
        ("u1", dict(createdBy="agent", creationSource="server", delegatedCompletion={"id": "d1"}, text="child done")),
        ("u2", dict(createdBy="user", creationSource="web", text="Now run the full suite")),
    ], True),
])
def test_owner_initiated_turn_taxonomy(tmp_path, case, run_payload, user_msgs, expected):
    _, con, _ = _rich_t3_db(tmp_path, run_payload=run_payload, user_msgs=user_msgs)
    try:
        assert quiet.owner_initiated_turn(con, "t1", "r1") is expected, case
    finally:
        con.close()


def test_owner_initiated_turn_accepts_phone_message(tmp_path, monkeypatch):
    monkeypatch.setattr(quiet, "LISTEN_DIR", str(tmp_path / "tts-listen"))
    quiet.mark_phone_message("m-voice")
    _, con, _ = _rich_t3_db(
        tmp_path,
        user_msgs=[("m-voice", dict(createdBy="agent", creationSource="mcp", text="[voice] Check the Mac caption bug"))],
    )
    try:
        assert quiet.owner_initiated_turn(con, "t1", "r1", require_evidence=True) is True
    finally:
        con.close()


# ------------------------------------------------------------------ Standalone Codex & Claude JSONL

def test_codex_new_jsonl_formats_and_claude_thinking_opening(tmp_path, monkeypatch):
    for key in ("T3CODE_THREAD_ID", "HEARWIRE_FROM_RELAY", "HEARWIRE_DEFERRED", "HEARWIRE_MODE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(inbox_relay.routing, "settings", {"spoken_openings": "auto"})

    # 1. Modern Codex event_msg:item_completed + response_item:reasoning
    codex_home = tmp_path / "codex"
    (codex_home / "sessions").mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    cpath = codex_home / "sessions" / "rollout-1-codex1.jsonl"
    cpath.touch()
    state = tmp_path / ".hearwire" / "tts-state"
    inbox_hook.capture(
        dict(hook_event_name="UserPromptSubmit", session_id="codex1", turn_id="t1",
             transcript_path=str(cpath), prompt="Check the relay latency"),
        "codex", state, lambda d: ("codex1", False),
    )
    now_iso = datetime.now(timezone.utc).isoformat()
    cpath.write_text("\n".join([
        json.dumps(dict(timestamp=now_iso, type="event_msg", payload=dict(type="turn_started", turn_id="t1"))),
        json.dumps(dict(timestamp=now_iso, type="response_item", payload=dict(
            type="reasoning", summary=[dict(type="summary_text", text="**Checking relay latency across devices**")]))),
    ]) + "\n", encoding="utf-8")
    reader = SimpleNamespace(poll=lambda: ([], []), progress_identities=lambda ids, term: ({}, set(term)))
    row, = json.loads(inbox_relay.snapshot(reader, state))["threads"]
    assert row["opening"]["text"] == "Checking relay latency across devices."

    # 2. Modern Claude standalone JSONL thinking block
    claude_home = tmp_path / "claude"
    (claude_home / "projects").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    clpath = claude_home / "projects" / "claude1.jsonl"
    clpath.touch()
    state2 = tmp_path / "c2" / "tts-state"
    inbox_hook.capture(
        dict(hook_event_name="UserPromptSubmit", session_id="claude1", prompt_id="p1",
             transcript_path=str(clpath), prompt="Fix the Mac caption header"),
        "claude", state2, lambda d: ("claude1", False),
    )
    now_iso = datetime.now(timezone.utc).isoformat()
    clpath.write_text("\n".join([
        json.dumps(dict(timestamp=now_iso, type="user", message=dict(role="user", content="Fix the Mac caption header"))),
        json.dumps(dict(timestamp=now_iso, type="assistant", message=dict(role="assistant", content=[
            dict(type="thinking", thinking="The user wants a fix. Let's check why the Mac caption header drops the thread title."),
            dict(type="tool_use", name="Read", input={}),
        ]))),
    ]) + "\n", encoding="utf-8")
    row2, = json.loads(inbox_relay.snapshot(reader, state2))["threads"]
    assert row2["opening"]["text"] == "Checking why the Mac caption header drops the thread title."


# ------------------------------------------------------------------ Multi-thread KeyUpdates, routes, phone parity

def test_speech_policy_defaults_stay_inactive_for_ssh_spool_safety():
    assert speech_policy.active(speech_policy.DEFAULTS) is False


def test_multi_thread_auto_arming_two_prompts_four_seconds_apart(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch)
    # Remove key-updates.json so auto-tracking is active across all eligible threads.
    speech_policy.set_key_updates(rig.root, None)
    rig.service.key_updates.since = rig.now - 1

    # t = 0: Thread A starts and emits an opening.
    t0 = rig.now
    row_a = dict(thread="a", phase="working", revision="revA", at=t0, phase_at=t0, t3=True,
                 agent="Claude", title="Mac header", progress_eligible=True,
                 opening=dict(at=t0, revision="revA", text="Checking why the Mac caption header drops the title."))
    relay_writes.dispatch(rig.root, "mac", "registry", dict(threads=[row_a]))
    rig.tick(1)
    first, = rig.messages()
    assert first["speech"]["_thread"] == "a"
    assert "_progress_multi_thread" not in first["speech"]

    # t = 4: Thread B starts while Thread A is still working!
    t4 = rig.now + 3
    rig.now = t4
    row_b = dict(thread="b", phase="working", revision="revB", at=t4, phase_at=t4, t3=True,
                 agent="DeepSeek", title="Relay cache", progress_eligible=True,
                 opening=dict(at=t4, revision="revB", text="Comparing Redis and SQLite for the hub cache."))
    relay_writes.dispatch(rig.root, "mac", "registry", dict(threads=[row_a, row_b]))
    rig.tick(1)
    msgs = rig.messages()
    # Thread A was NOT retired when Thread B arrived; Thread B is flagged multi-thread!
    assert len(msgs) == 2
    assert msgs[1]["hook_event_name"] == "PolicyProgress"
    assert msgs[1]["speech"]["_thread"] == "b"
    assert msgs[1]["speech"]["_progress_multi_thread"] is True

    # Thread A finishes -> retires ONLY Thread A, leaving Thread B active.
    rig.service.accept(dict(hook_event_name="Stop", _origin="mac", _thread="a", _spooled_at=rig.now,
                            last_assistant_message="Fixed Mac header."))
    ends = [m for m in rig.messages() if m["hook_event_name"] == "PolicyProgressEnd"]
    assert len(ends) == 1 and ends[0]["progress_key"] == first["speech"]["_progress_key"]
    assert ("mac", "b") in rig.service.key_updates.turns
    assert rig.service.key_updates.turns[("mac", "b")].pending is not None


def test_concurrent_progress_route_files_retire_independently(tmp_path):
    spool = tmp_path / "spool"
    now = time.time()
    key_a, key_b = "a" * 32, "b" * 32
    job_a = dict(_origin="mac", _thread="tA", _progress_turn_at=now - 2, _progress_key=key_a, _progress_until=now + 12)
    job_b = dict(_origin="mac", _thread="tB", _progress_turn_at=now - 1, _progress_key=key_b, _progress_until=now + 12)
    with desktop_policy.progress_connection(spool) as stamp_progress:
        stamp_progress(job_a)
        stamp_progress(job_b)
        policy_job.retire_progress_for_final(spool, "mac", "tA", now)
        assert desktop_policy.progress_obsolete(spool, job_a) is True
        assert desktop_policy.progress_obsolete(spool, job_b) is False


def test_follow_spoken_origin_routes_phone_opening_with_real_text_and_progress_end(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch)
    speech_policy.set_key_updates(rig.root, None)
    rig.service.key_updates.since = rig.now - 1
    # Speaker is desktop "desk", but the user spoke from "phone" which has a live SSE client.
    phone_q = hub.Subscriber(False)
    rig.service.clients[phone_q] = "phone"
    rig.service.note_reply_route("mac", "a", "phone", now=rig.now)

    text = "Looking at how iPhone handles opening confirmations and audio routing."
    rig.opening(text=text, t3=True, phase_at=rig.now)
    rig.tick(1)

    # Routed to phone render queue with real text (NOT START_CONFIRMATION) and ephemeral metadata!
    assert len(rig.service.pending) == 1
    _, line, _ = rig.service.pending[0]
    assert line["device"] == "phone"
    assert line["text"] == text
    assert line["ephemeral"] is True
    assert line["progress_kind"] == "opening"
    assert line["origin"] == "mac" and line["thread_id"] == "a"
    assert line["progress_key"]

    # Simulate phone SSE delivery claim -> then fast final arrives -> emits progress_end SSE!
    assert rig.service.key_updates.claim_phone(line, "phone") is True
    rig.service.accept(dict(hook_event_name="Stop", _origin="mac", _thread="a", _spooled_at=rig.now,
                            last_assistant_message="Done."))
    events = []
    while not phone_q.empty():
        events.append(phone_q.get_nowait())
    progress_ends = [data for ev, data in events if ev == "progress_end"]
    assert len(progress_ends) == 1
    assert progress_ends[0]["progress_key"] == line["progress_key"]
    assert progress_ends[0]["thread_id"] == "a"


def test_remote_relay_enqueues_policy_progress_in_process_without_spawn(tmp_path, monkeypatch):
    import subprocess
    monkeypatch.setenv("HEARWIRE_DIR", str(tmp_path))
    decide_orig = remote_relay.decide
    monkeypatch.setattr(remote_relay, "decide", lambda raw, at, **kw: decide_orig(raw, at, me="desk", **kw))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("unexpected subprocess spawn"))
    now = time.time()
    envelope = dict(
        hook_event_name="PolicyProgress",
        targets=["desk"],
        line="1" * 32,
        _spooled_at=now,
        headphones_only=False,
        priority="routine",
        replay=False,
        speech=dict(
            version=1,
            kind="speak",
            agent="Claude",
            project="Hearwire",
            _title="Mac header",
            _origin="mac",
            _thread="t1",
            text="Checking why the Mac caption header drops the title.",
            _progress_key="2" * 32,
            _progress_until=now + 10,
            _progress_turn_at=now - 1,
            _progress_kind="opening",
            _progress_multi_thread=True,
        ),
    )
    remote_relay.play_events(["desk " + json.dumps(envelope)])
    files = list((tmp_path / "spool").glob("2-*.json"))
    assert len(files) == 1
    job = json.loads(files[0].read_text(encoding="utf-8"))
    assert job["text"] == "Checking why the Mac caption header drops the title."
    assert job["_origin"] == "mac" and job["_thread"] == "t1"
    assert job["_progress_multi_thread"] is True


def test_phone_render_keeps_opening_single_part_up_to_140_chars(tmp_path, monkeypatch):
    root = tmp_path / "hub"
    store.initialize(root)
    (root / "speaker").write_text("phone")
    (root / "audio").mkdir(exist_ok=True)
    (root / "render").mkdir(exist_ok=True)
    text = "Looking at how iPhone handles opening confirmations, multi-thread handover, and live audio routing."
    assert 85 < len(text) <= 110
    key = "a" * 32
    req_path = root / "render" / f"{time.time_ns()}-{key}.json"
    req_path.write_text(json.dumps(dict(
        id=key,
        device="phone",
        policy=True,
        event=dict(version=1, kind="speak", text=text, agent="Claude", project="Hearwire",
                   _progress_key="b" * 32, _progress_kind="opening", _progress_turn_at=time.time()),
    )), encoding="utf-8")
    rendered = []
    monkeypatch.setattr(phone, "jobs_for", lambda ev, k, at, rdir: iter([(
        [dict(text=text, kind="speak", line_id=k, session="t1", title="Hearwire",
              _progress_key="b" * 32, _progress_kind="opening")],
        True,
    )]))
    def fake_render(eng, job, dest, af):
        rendered.append((job["part"], job["text"]))
        return "alimiter=limit=0.8414"
    monkeypatch.setattr(phone, "render", fake_render)
    fake_engine = SimpleNamespace(
        c={"language": "en"},
        spk=speakability,
        _pieces=lambda txt, kind, lang: [txt],
        _tail=None,
    )
    phone.render_group(fake_engine, root, req_path)
    assert rendered == [(0, text)]
    meta = json.loads(req_path.with_suffix(".p0").read_text(encoding="utf-8"))
    assert meta["final"] is True and meta["text"] == text


# ------------------------------------------------------------------ Speaker handover, captions & Mac HWM2

def test_speaker_multi_thread_announce_hold_drop_and_piece_boundary_yield(tmp_path, monkeypatch):
    mod = load_speaker(tmp_path, monkeypatch)
    player = make_speaker(mod, engine=FakeEngine(chunks=3), config=dict(switch_cue=True, switch_name=True))
    player.last_session = "thread-a"
    now = time.time()
    single = dict(text="Checking Mac captions.", session="thread-b", title="Mac header",
                  _progress_key="a" * 32, _progress_kind="opening", _progress_until=now + 12)
    multi = dict(single, _progress_multi_thread=True)
    assert mod.wants_announce(single, "thread-a") is False
    assert mod.wants_announce(multi, "thread-a") is True

    # _hold() drops disposable progress job instead of resuming.
    with open(mod.HOLD, "w", encoding="utf-8") as f:
        json.dump(dict(on=False, until=now + 10), f)
    assert player._hold(single, ["Checking Mac captions."], {"piece": 0}) is False

    # Multi-piece progress yields cleanly at sentence boundary when superseded/retired.
    with desktop_policy.progress_connection(mod.SPOOL) as lease:
        two_piece = dict(
            text="First progress sentence.|Second progress sentence.",
            kind="speak",
            session="thread-b",
            title="Mac header",
            ts=now,
            _policy_line="e" * 32,
            _progress_key="b" * 32,
            _progress_until=now + 12,
            _progress_turn_at=now - 2,
            _progress_kind="opening",
        )
        lease(two_piece)
        def retire_during_piece_zero(_stream, _frames):
            if player.sd.n_writes == 1:
                desktop_policy.end_progress(mod.SPOOL, "b" * 32)
        player.sd.on_write = retire_during_piece_zero
        assert player.speak(two_piece)
    heard = [p for p, _ in spoken_pieces(player)]
    assert "First progress sentence." in heard
    assert "Second progress sentence." not in heard


def test_speaker_future_intent_echo_trim_is_conservative(tmp_path, monkeypatch):
    mod = load_speaker(tmp_path, monkeypatch)
    player = make_speaker(mod, engine=FakeEngine(chunks=2), config=dict(switch_cue=False, switch_name=False))
    now = time.time()
    player._heard = {"s1": ({"checking the relay logs"}, now - 5, now)}
    final = dict(kind="speak", session="s1", index="final", ts=now, _policy_line="f" * 32)
    pieces, trimmed = player._trim_repeat(final, ["I'll check the relay logs.", "Found a stale route file."])
    assert trimmed == 1 and pieces == ["Found a stale route file."]

    # Negation / number / finding are NEVER trimmed.
    player._heard = {"s1": ({"checking the relay logs"}, now - 5, now)}
    pieces2, trimmed2 = player._trim_repeat(final, ["I won't check the relay logs.", "Skipping it."])
    assert trimmed2 == 0 and len(pieces2) == 2


def test_mac_meter_hwm2_and_opening_caption_grace_hold(tmp_path):
    events = []
    meter = mac_playback_meter.PlaybackMeter(str(tmp_path), captions=False)
    meter._init_captions(SimpleNamespace(
        publish=lambda run, idx, txt: events.append(("pub", idx, txt)),
        clear=lambda: events.append(("clear",)),
        close=lambda: None,
    ))
    stream = SimpleNamespace(write=lambda part: False, latency=0.0)
    job = dict(title="Mac header", source="Claude", _origin="mac", _thread="t-1",
               _progress_key="c" * 32, _progress_kind="opening")
    try:
        meter.describe(job, "bella")
        meter.caption_start(job)
        meter.caption_piece(0, "Checking the Mac caption header.")
        meter.write(stream, np.full(960, 0.1, dtype=np.float32))
        deadline = time.monotonic() + 2
        v2 = None
        while time.monotonic() < deadline:
            raw = (tmp_path / mac_playback_meter.NAME_V2).read_bytes()
            rev0 = struct.unpack_from("<I", raw, 0)[0]
            rev1 = struct.unpack_from("<I", raw, mac_playback_meter.SIZE_V2 - 4)[0]
            if rev0 and rev0 % 2 == 0 and rev0 == rev1:
                unpacked = mac_playback_meter.FRAME_V2.unpack_from(raw, 4)
                if unpacked[1] == 1:
                    v2 = unpacked
                    break
            time.sleep(0.01)
        assert v2 is not None
        assert v2[0] == b"HWM2"
        assert v2[8] == mac_playback_meter.FLAG_OPENING
        assert v2[9].rstrip(b"\0") == b"bella"
        assert v2[10].rstrip(b"\0") == b"Mac header"
        assert v2[11].rstrip(b"\0") == b"Claude"
        assert v2[12].rstrip(b"\0") == b"mac"
        assert v2[13].rstrip(b"\0") == b"t-1"

        # HWM1 remains 128 bytes and does not leak title.
        v1 = (tmp_path / mac_playback_meter.NAME).read_bytes()
        assert len(v1) == 128 and b"Mac header" not in v1

        # Opening caption finish holds briefly (~350 ms) instead of clearing synchronously.
        meter.finish(stream)
        assert events[-1] == ("pub", 0, "Checking the Mac caption header.")
        time.sleep(0.45)
        assert events[-1] == ("clear",)
    finally:
        meter.close()
