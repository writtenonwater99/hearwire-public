import json
import os
from pathlib import Path
import subprocess
import sys
import time
import types

import pytest
from suite_support import WAIT_TIMEOUT

import inbox_relay as relay
from hook import inbox_hook as hook


@pytest.mark.parametrize(("script", "needs"), [("speak", "Elicitation"), ("codex", "PermissionRequest")])
def test_muted_hook_lifecycle(tmp_path, script, needs):
    root = Path(__file__).resolve().parents[1]
    state = tmp_path / ".hearwire"
    state.mkdir()
    (state / "tts-off").touch()
    env = {**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path),
           "HEARWIRE_CONFIG": str(tmp_path / "config.json"), "T3CODE_HOME": str(tmp_path / "absent")}
    for k in ("T3CODE_THREAD_ID", "HEARWIRE_FROM_RELAY", "HEARWIRE_DEFERRED", "HEARWIRE_SUMMARIZER"):
        env.pop(k, None)
    versions = []
    for kind, phase in [("SessionStart", "idle"), ("UserPromptSubmit", "working"),
                        (needs, "needs"), ("Stop", "finished"), ("Stop", "finished")]:
        event = dict(session_id="abc", hook_event_name=kind, cwd="/private/code/demo",
                     prompt="never-store", last_assistant_message="never-store")
        proc = subprocess.run([sys.executable, str(root / "hook" / (script + ".py"))],
                              env=env, input=json.dumps(event).encode(), capture_output=True, timeout=WAIT_TIMEOUT)
        assert (proc.returncode, proc.stdout, proc.stderr) == (0, b"", b"")
        row, = hook.records(state / "tts-state")
        assert (row["thread"], row["project"], row["phase"]) == ("abc", "demo", phase)
        assert "never-store" not in (state / "tts-state" / hook.DB_NAME).read_bytes().decode("latin1")
        versions.append(row["revision"])
    assert len(set(versions[:4])) == 4 and versions[-1] == versions[-2]


def test_transcript_boundary(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    projects = tmp_path / "projects"
    projects.mkdir()
    good = projects / "abc.jsonl"
    good.touch()
    assert hook.transcript_path(str(good), "claude", "abc") == str(good.resolve())
    outside = tmp_path / "abc.jsonl"
    outside.touch()
    assert hook.transcript_path(str(outside), "claude", "abc") is None
    assert hook.transcript_path(str(good), "claude", "xyz") is None


def test_relay_retry_and_refresh(tmp_path, monkeypatch):
    calls = []
    waits = []
    reader = types.SimpleNamespace(poll=lambda: ([{"thread": "t", "transcript": "private"}], []), close=lambda: None)
    monkeypatch.setattr("inbox_t3.Reader", lambda: reader)
    monkeypatch.setattr(relay.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(relay.time, "monotonic", iter([0, 1, 2, 61]).__next__)
    stop = types.SimpleNamespace(is_set=lambda: len(waits) == 4, wait=waits.append)
    def publish(body):
        calls.append(body)
        if len(calls) == 1:
            raise OSError()
        relay.write_local(tmp_path, "laptop", body)
    relay.run(stop, publish)
    assert len(calls) == 3
    assert json.loads((tmp_path / "thread-registry/laptop.json").read_bytes()) == {
        "threads": [{"thread": "t", "t3": True}], "issues": [], "native_actions": []}


def test_remote_metadata_only_on_stdin(monkeypatch):
    calls = []
    monkeypatch.setattr(relay, "start", lambda publish, stop: publish(b"private-metadata"))
    monkeypatch.setattr(relay.subprocess, "run", lambda *args, **kw: calls.append((args, kw)))
    relay.start_remote(["ssh"], "myhub", ".hearwire", "machine")
    (cmd,), kwargs = calls[0]
    assert kwargs["input"] == b"private-metadata"
    assert "private-metadata" not in str(cmd) and "umask 077" in cmd[-1]
    with pytest.raises(ValueError):
        relay.start_remote(["ssh"], "myhub", ".hearwire", "../unsafe")

def test_terminal_subagent_and_t3_exclusion(tmp_path, monkeypatch):
    for key in ("T3CODE_THREAD_ID", "HEARWIRE_FROM_RELAY", "HEARWIRE_DEFERRED"):
        monkeypatch.delenv(key, raising=False)
    event = dict(hook_event_name="SubagentStop", agent_id="child", session_id="parent",
                 last_assistant_message="private")
    hook.capture(event, "claude", tmp_path, lambda d: ("parent", False))
    record, = hook.records(tmp_path)
    assert (record["thread"], record["parent"], record["phase"]) == ("child", "parent", "finished")
    monkeypatch.setattr(hook, "transcript_path", lambda *args: pytest.fail("T3 path lookup"))
    hook.capture({**event, "session_id": "native"}, "codex", tmp_path, lambda d: ("t3", True))
    assert hook.records(tmp_path) == [record]


def test_explicit_terminal_progress_is_public_and_bound_to_working_revision(tmp_path, monkeypatch):
    for key in ("T3CODE_THREAD_ID", "HEARWIRE_FROM_RELAY", "HEARWIRE_DEFERRED"):
        monkeypatch.delenv(key, raising=False)
    reader = types.SimpleNamespace(poll=lambda: ([], []), progress_identities=lambda ids, terminal: ({}, set(terminal)))
    now = [1700000000.]
    monkeypatch.setattr(hook.time, "time", lambda: now[0])
    def event(kind, **fields):
        hook.capture(dict(hook_event_name=kind, session_id="native", **fields), "claude", tmp_path,
                     lambda d: ("native", False))

    event("UserPromptSubmit", prompt_id="first")
    revision = hook.progress(tmp_path, "native")
    now[0] += 3
    hook.progress(tmp_path, "native", revision=revision, text="The tests passed.")
    row, = json.loads(relay.snapshot(reader, tmp_path))["threads"]
    assert row["milestone"] == dict(text="The tests passed.", revision=revision, at=now[0])
    assert row["at"] < row["milestone"]["at"]
    for value in ("<think>private</think>", "two\nlines", "Look at https://private.", "x"*181,
                  "One sentence. Another.", "Contains a \u202e control", "`raw code`"):
        with pytest.raises(ValueError):
            hook.progress(tmp_path, "native", revision=revision, text=value)

    now[0] += hook.MILESTONE_SECONDS + 1
    assert "milestone" not in hook.records(tmp_path)[0]
    event("UserPromptSubmit", prompt_id="second")
    with pytest.raises(ValueError, match="no longer working"):
        hook.progress(tmp_path, "native", revision=revision, text="An old update.")
    new_revision = hook.progress(tmp_path, "native")
    assert new_revision != revision
    event("Stop", prompt_id="second")
    with pytest.raises(ValueError, match="no matching working"):
        hook.progress(tmp_path, "native", revision=new_revision, text="Already finished.")
    assert "milestone" not in hook.records(tmp_path)[0]


@pytest.mark.parametrize(("script", "agent", "turn", "tool", "response"), [
    ("speak", "claude", "prompt_id", "Edit", {}),
    ("codex", "codex", "turn_id", "apply_patch", {"metadata": {"exit_code": 0}}),
])
def test_private_hook_milestones_require_opt_in_and_a_matching_turn(tmp_path, script, agent, turn, tool, response):
    root = Path(__file__).resolve().parents[1]
    state = tmp_path / ".hearwire" / "tts-state"
    config = tmp_path / "config.json"
    env = {**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path),
           "HEARWIRE_CONFIG": str(config), "HEARWIRE_DIR": str(tmp_path), "T3CODE_HOME": str(tmp_path / "absent")}
    for k in ("T3CODE_THREAD_ID", "HEARWIRE_FROM_RELAY", "HEARWIRE_DEFERRED", "HEARWIRE_SUMMARIZER"):
        env.pop(k, None)
    def run(kind, turn_id="first", **extra):
        event = dict(session_id="native", hook_event_name=kind, **{turn: turn_id}, **extra)
        proc = subprocess.run([sys.executable, str(root / "hook" / (script + ".py"))],
                              env=env, input=json.dumps(event).encode(), capture_output=True, timeout=WAIT_TIMEOUT)
        assert (proc.returncode, proc.stdout, proc.stderr) == (0, b"", b"")

    result = dict(tool_name=tool, tool_input={"file_path": "private-input"}, tool_response=response)
    config.write_text("{}")
    run("UserPromptSubmit")
    run("PostToolUse", **result)
    assert "milestone" not in hook.records(state)[0]
    config.write_text('{"report_tool_milestones":true}')
    run("PostToolUse", turn_id="wrong", **result)
    run("PostToolUse", agent_id="child", **result)
    run("PostToolUse", tool_name="Bash", tool_input={"command": "private-input"})
    assert "milestone" not in hook.records(state)[0]
    run("PostToolUse", **result)
    row, = hook.records(state)
    assert row["agent"] == agent and row["phase"] == "working"
    assert row["milestone"]["revision"] == row["revision"]
    assert row["milestone"]["text"] == "The file edit is complete."
    assert b"private-input" not in (state / hook.DB_NAME).read_bytes()
    run("UserPromptSubmit", turn_id="second")
    run("PostToolUse", **result)
    assert "milestone" not in hook.records(state)[0]


def test_terminal_progress_cli_reports_one_milestone(tmp_path, monkeypatch):
    import hearwire

    for key in ("T3CODE_THREAD_ID", "HEARWIRE_FROM_RELAY", "HEARWIRE_DEFERRED"):
        monkeypatch.delenv(key, raising=False)
    state = tmp_path / ".hearwire" / "tts-state"
    hook.capture(dict(hook_event_name="UserPromptSubmit", session_id="abc"), "claude", state,
                 lambda event: ("abc", False))
    env = {**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path),
           "HEARWIRE_CONFIG": str(tmp_path / "empty"), "HEARWIRE_DIR": str(tmp_path)}
    def progress(*args):
        return subprocess.run([sys.executable, hearwire.__file__, "progress", "--thread", "abc", *args],
                              env=env, capture_output=True, text=True, timeout=WAIT_TIMEOUT)

    query = progress()
    assert query.returncode == 0, query.stderr
    revision = query.stdout.strip()
    assert len(revision) == 32
    sent = progress("--turn", revision, "Two photos arrived.")
    assert (sent.returncode, sent.stdout) == (0, ""), sent.stderr
    assert hook.records(state)[0]["milestone"]["text"] == "Two photos arrived."
    stale = progress("--turn", "invalid", "Never send this.")
    assert stale.returncode != 0 and "no longer working" in stale.stderr
    assert hook.records(state)[0]["milestone"]["text"] == "Two photos arrived."


def test_tool_milestones_require_verified_outcomes():
    failure = {"tool_name": "Edit", "hook_event_name": "PostToolUseFailure", "error": "private details"}
    assert hook.tool_milestone(failure, "claude") == "The file edit did not complete."
    event = {"tool_name": "apply_patch", "hook_event_name": "PostToolUse"}
    assert not hook.tool_milestone(dict(event, tool_response="unverified"), "codex")
    assert not hook.tool_milestone(dict(event, tool_response={"metadata": {"exit_code": False}}), "codex")
    assert hook.tool_milestone(dict(event, tool_response={"metadata": {"exit_code": 1}}),
                               "codex") == "The file edit did not complete."


def test_older_restricted_registry_keeps_lifecycle_when_it_rejects_milestones(monkeypatch):
    body = {"threads": [dict(thread="thread", at=123, phase="working", revision="one",
                             progress_eligible=True, phase_at=123,
                             opening=dict(text="I can test that.", at=124, revision="one"),
                             milestone=dict(text="Test suite passed.", at=124, revision="one"))]}
    now = [0.]
    monkeypatch.setattr(relay.time, "monotonic", lambda: now[0])
    def start(publish, stop):
        for now[0] in (1., 2., 3., 350.):
            publish(json.dumps(body).encode())
    monkeypatch.setattr(relay, "start", start)
    monkeypatch.setattr(relay.relay_client, "enabled", lambda: True)
    sent = []
    def run(argv, input, **opts):
        assert argv[-1] == "hearwire-relay-v1 registry"
        data = json.loads(input)
        sent.append(data)
        if "milestone" in data["threads"][0]:
            return subprocess.CompletedProcess(argv, 1, b"", b'{"ok":false,"error":"request rejected"}')
        return subprocess.CompletedProcess(argv, 0, b'{"ok":true}', b"")
    monkeypatch.setattr(subprocess, "run", run)
    relay.start_remote(["ssh"], "myhub", ".hearwire", "machine")
    legacy = {"threads": [dict(thread="thread", at=123, phase="working", revision="one")]}
    assert sent == [body, legacy, legacy, legacy, body, legacy]


@pytest.mark.parametrize(("option", "expected"), [(True, {"chosen", "other"}),
                                                   (["chosen"], {"chosen"}), (False, set()), (None, set())])
def test_t3_edit_opt_in_scopes_database_reads_and_publications(tmp_path, monkeypatch, option, expected):
    now = time.time()
    state = tmp_path / "tts-state"
    (tmp_path / "tts-mute").mkdir()
    (tmp_path / "tts-mute" / "native-muted").touch()
    rows = [dict(thread=tid, at=now, phase_at=now-180, revision="working:" + tid,
                 t3=True, phase="working") for tid in ("chosen", "other", "muted")]
    requests = []
    def milestones(tids, at):
        requests.extend(tids)
        return {tid: dict(revision="working:" + tid, text="The file edit is complete.", at=now) for tid in tids}
    reader = types.SimpleNamespace(
        progress_identities=lambda ids, terminal: ({tid: (True, ["native-" + tid]) for tid in ids}, set()),
        file_edit_milestones=milestones)
    monkeypatch.setitem(relay.routing.settings, "report_tool_milestones", option)
    relay._progress_fields(reader, rows, state)
    assert set(requests) == expected
    assert {row["thread"] for row in rows if "milestone" in row} == expected


@pytest.mark.parametrize("setting", [None, True, False, "mine", ["mine", "muted", "child", "done", "old", "snoozed"]])
def test_first_sentence_requires_exact_local_allowlist_and_eligible_turn(tmp_path, monkeypatch, setting):
    now = time.time()
    (tmp_path / "tts-mute").mkdir()
    (tmp_path / "tts-mute" / "native-muted").touch()
    monkeypatch.setitem(relay.routing.settings, "spoken_opening_threads", setting)
    monkeypatch.setitem(relay.routing.settings, "report_tool_milestones", True)
    tids = ["mine", "other", "muted", "child", "done", "old", "snoozed"]
    rows = {tid: dict(thread=tid, t3=True, revision="working:" + tid, phase="working", phase_at=now - 2)
            for tid in tids}
    rows["child"]["parent"] = "mine"
    rows["old"]["phase_at"] = now - 45
    rows["snoozed"]["snoozed_until"] = now + 60
    rows["done"]["phase"] = "finished"
    reads, edit_reads = [], []
    eligible = isinstance(setting, list)

    def openings(ids, clock):
        reads.extend(ids)
        return {tid: dict(revision="working:" + tid, at=now, text="I can check that.") for tid in ids}

    def edits(ids, clock):
        edit_reads.extend(ids)
        return {tid: dict(revision="working:" + tid, at=now, text="The file edit is complete.") for tid in ids}

    reader = types.SimpleNamespace(
        progress_identities=lambda ids, native: ({tid: (True, ["native-" + tid]) for tid in ids}, set()),
        public_openings=openings, file_edit_milestones=edits)
    state = tmp_path / "tts-state"
    relay._progress_fields(reader, rows.values(), state)
    assert reads == (["mine"] if eligible else [])
    assert {tid for tid, row in rows.items() if "opening" in row} == set(reads)
    assert set(edit_reads) == ({"other"} if eligible else {"mine", "old", "other"})
    assert {tid for tid, row in rows.items() if "milestone" in row} == set(edit_reads)
    (tmp_path / "tts-off").touch()
    reads.clear()
    relay._progress_fields(reader, rows.values(), state)
    assert not reads and all("opening" not in row for row in rows.values())


def test_relay_polls_quickly_only_while_waiting_for_a_followed_turn(tmp_path, monkeypatch):
    now = time.time()
    monkeypatch.setitem(relay.routing.settings, "spoken_opening_threads", ["mine"])
    row = dict(thread="mine", t3=True, revision="working:a", phase="working", phase_at=now - 1)
    reader = types.SimpleNamespace(progress_identities=lambda ids, native: ({"mine": (True, ["native"])}, set()),
                                   public_openings=lambda ids, clock: {})
    observed = set()
    def awaiting():
        return relay._progress_fields(reader, [row], tmp_path / "tts-state", observed)

    assert awaiting() and not observed
    reader.public_openings = lambda ids, clock: {"mine": dict(revision="working:a", at=now, text="I can help.")}
    assert not awaiting() and observed == {("mine", "working:a")}
    reader.public_openings = lambda ids, clock: {}
    assert not awaiting()  # The brief public row expired while the same turn is still working.
    row["revision"] = "working:b"
    assert awaiting() and not observed
    row["phase_at"] = now - 60
    assert not awaiting()


def test_progress_eligibility_tracks_mute_and_listen_between_polls(tmp_path):
    now = time.time()
    state = tmp_path / "tts-state"
    row = dict(thread="session", at=now, phase="working", milestone={"at": now}, t3=False)
    t3 = dict(thread="project", at=now, phase="needs", t3=True)
    reader = types.SimpleNamespace(progress_identities=lambda ids, terminal: ({"project": (True, ["native1", "native2"])}, set(terminal)))
    def read():
        rows = [dict(row), dict(t3)]
        relay._progress_fields(reader, rows, state)
        return [(r.get("progress_eligible"), "milestone" in r) for r in rows]
    assert read() == [(True, True), (True, False)]
    (tmp_path / "tts-off").touch()
    assert read() == [(None, False), (None, False)]
    (tmp_path / "tts-off").unlink()
    (tmp_path / "tts-mute").mkdir()
    (tmp_path / "tts-mute" / "native2").touch()
    (tmp_path / "tts-mute" / "session").touch()
    assert read() == [(None, False), (None, False)]
    (tmp_path / "tts-mute" / "native2").unlink()
    (tmp_path / "tts-mute" / "session").unlink()
    pref = relay.quiet._metadata("tts-listen-remote", "project", tmp_path)
    pref.parent.mkdir()
    pref.write_text('"off"')
    assert read() == [(True, True), (None, False)]
    pref.write_text("{invalid")
    assert read() == [(True, True), (None, False)]
    pref.unlink()
    reader.progress_identities = lambda ids, native: ({}, set(native))
    assert read() == [(True, True), (None, False)]
    reader.progress_identities = lambda ids, native: ({"project": (False, ["native1"])}, set(native))
    assert read() == [(True, True), (None, False)]
    pref.write_text('"on"')
    assert read() == [(True, True), (True, False)]
    reader.progress_identities = lambda ids, native: ({"project": (True, [None])}, set(native))
    assert read() == [(True, True), (None, False)]
    row.update(at=now-60, milestone={"at": now-60})
    assert read() == [(None, False), (None, False)]
