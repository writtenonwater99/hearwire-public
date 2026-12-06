"""Origin-only opening publication from native terminal sessions."""
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import inbox_relay
from hook import inbox_hook as hook
from suite_support import WAIT_TIMEOUT


@pytest.fixture
def terminal(tmp_path, monkeypatch):
    for key in ("T3CODE_THREAD_ID", "HEARWIRE_FROM_RELAY", "HEARWIRE_DEFERRED", "HEARWIRE_MODE"):
        monkeypatch.delenv(key, raising=False)
    home = tmp_path / "codex"
    sessions = home / "sessions"
    sessions.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setitem(inbox_relay.routing.settings, "spoken_opening_threads", ["native"])
    path = sessions / "rollout-sample-native.jsonl"
    path.touch()
    state = tmp_path / ".hearwire" / "tts-state"
    reader = SimpleNamespace(poll=lambda: ([], []),
                             progress_identities=lambda ids, native: ({}, set(native)))
    def event(kind="UserPromptSubmit", turn="first", agent="codex", **fields):
        hook.capture(dict(hook_event_name=kind, session_id="native", turn_id=turn,
                          transcript_path=str(path), **fields), agent, state, lambda d: ("native", False))
    def append(kind, **fields):
        entry = dict(timestamp=datetime.now(timezone.utc).isoformat(), type="event_msg",
                     payload=dict(type=kind, **fields))
        with path.open("a", encoding="utf8") as out:
            out.write(json.dumps(entry) + "\n")
    def snapshot():
        row, = json.loads(inbox_relay.snapshot(reader, state))["threads"]
        return row
    return SimpleNamespace(event=event, append=append, snapshot=snapshot, state=state, path=path)


def test_standalone_codex_public_commentary_published_once(terminal):
    t = terminal
    t.event()
    t.append("task_started", turn_id="first")
    t.append("user_message", message="Private prompt.")
    t.append("agent_reasoning", text="Private reasoning.")
    t.append("agent_reasoning_raw_content", text="Private raw reasoning.")
    t.append("agent_message", phase="commentary", message="I'll check both drafts. More details.")
    t.append("exec_command_begin", command=["private-tool"])
    t.append("agent_message", phase="commentary", message="A later update.")
    row = t.snapshot()
    assert row["opening"]["text"] == "I'll check both drafts."
    assert row["opening"]["revision"] == row["revision"]
    assert all(term not in json.dumps(row) for term in ("Private", "More details", "private-tool", "later update"))
    t.event()
    again = t.snapshot()
    assert (again["opening"], again["at"]) == (row["opening"], row["at"])
    t.event("Stop")
    assert "opening" not in t.snapshot()
    t.event(turn="second")
    assert "opening" not in t.snapshot()


def test_terminal_skips_a_literal_echo_and_does_not_publish_the_prompt(terminal):
    terminal.event()
    terminal.append("task_started", turn_id="first")
    terminal.append("user_message", message="Fix the missing captions. This is private sample context.")
    terminal.append("agent_message", phase="commentary",
                    message="I'll fix the missing captions. I'll compare the phone and relay timestamps.")
    row = terminal.snapshot()
    assert row["opening"]["text"] == "I'll compare the phone and relay timestamps."
    assert "private sample context" not in json.dumps(row)


@pytest.mark.parametrize("case", ["prior", "hidden", "unknown", "final", "finished", "moderated",
                                  "tool_first", "later_turn", "streaming", "private_tag", "partial_line"])
def test_standalone_ambiguous_or_unavailable_public_text_is_silent(terminal, monkeypatch, case):
    t = terminal
    if case == "streaming":
        monkeypatch.setenv("HEARWIRE_MODE", "stream")
    t.event()
    monkeypatch.delenv("HEARWIRE_MODE", raising=False)
    t.append("task_started", turn_id="prior" if case == "prior" else "first")
    if case == "tool_first":
        t.append("exec_command_begin", command=["private"])
    if case == "hidden":
        t.append("agent_reasoning", text="I will inspect the docs.")
    else:
        phase = {"final": "final_answer", "unknown": None}.get(case, "commentary")
        text = "<think>private</think>" if case == "private_tag" else "I will inspect the docs."
        extra = {"moderation": {"moderated": True}} if case == "moderated" else {}
        t.append("agent_message", phase=phase, message=text, **extra)
    if case == "finished":
        t.append("task_complete", turn_id="first")
    if case == "later_turn":
        t.append("task_started", turn_id="second")
    if case == "partial_line":
        with t.path.open("ab") as out:
            out.write(b'{"type":')
    assert "opening" not in t.snapshot()


def test_quiet_and_unselected_sessions_do_not_read_rollout(terminal, monkeypatch):
    t = terminal
    t.event()
    monkeypatch.setattr(hook, "transcript_tail", lambda *a, **kw: pytest.fail("unexpected read"))
    monkeypatch.setitem(inbox_relay.routing.settings, "spoken_opening_threads", True)
    assert "opening" not in t.snapshot()
    monkeypatch.setitem(inbox_relay.routing.settings, "spoken_opening_threads", ["different"])
    assert "opening" not in t.snapshot()
    monkeypatch.setitem(inbox_relay.routing.settings, "spoken_opening_threads", ["native"])
    (t.state.parent / "tts-off").touch()
    assert "opening" not in t.snapshot()


def test_codex_interrupt_closes_only_its_own_turn(terminal):
    t = terminal
    t.event(turn="earlier")
    t.event(turn="active")
    t.event("Interrupt", turn="earlier")
    row = t.snapshot()
    assert row["phase"] == "working"
    t.event("Interrupt", turn="active")
    assert t.snapshot()["phase"] == "finished"
    with pytest.raises(ValueError, match="no matching working"):
        hook.progress(t.state, "native", revision=row["revision"], text="Too late.", opening=True)


def test_explicit_opening_cli_exact_opted_in_working_turn_retains_first(tmp_path, terminal):
    t = terminal
    t.event(agent="claude")
    config = tmp_path / "config.json"
    env = {**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path),
           "HEARWIRE_DIR": str(tmp_path), "HEARWIRE_CONFIG": str(config)}
    def cli(*args):
        return subprocess.run([sys.executable, str((Path(__file__).resolve().parents[1] / "hearwire.py")),
                               "progress", "--thread", "native", *args],
                              env=env, capture_output=True, text=True, timeout=WAIT_TIMEOUT)
    rev = cli().stdout.strip()
    assert len(rev) == 32
    def opening(sentence, turn=rev):
        return cli("--opening", "--turn", turn, sentence)
    words = "I'll check both drafts."
    assert opening(words).returncode != 0
    config.write_text(json.dumps({"spoken_opening_threads": ["native"]}))
    assert opening("<think>private</think>").returncode != 0
    sent = opening(words)
    assert sent.returncode == 0, sent.stderr
    first = t.snapshot()["opening"]
    assert first["text"] == words and first["revision"] == rev
    assert opening(words).returncode == 0 and t.snapshot()["opening"] == first
    assert opening("Later progress.").returncode != 0 and t.snapshot()["opening"] == first
    t.event(turn="second", agent="claude")
    assert opening("Obsolete.").returncode != 0 and "opening" not in t.snapshot()
    new = cli().stdout.strip()
    t.event("Stop", turn="second", agent="claude")
    assert opening("Already done.", new).returncode != 0
