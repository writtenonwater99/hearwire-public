"""Auto-quiet: threads an agent started stay silent until the owner asks or approval is needed."""
import json
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hook"))
import quiet  # noqa: E402
import speak  # noqa: E402
import t3watch  # noqa: E402


class T3:
    def __init__(self, home):
        (home / "userdata").mkdir(parents=True)
        self.path = home / "userdata" / "statev2.sqlite"
        con = self.con = sqlite3.connect(str(self.path))
        con.execute("CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT PRIMARY KEY, title TEXT, payload_json TEXT)")
        con.execute("CREATE TABLE orchestration_v2_projection_runs (run_id TEXT PRIMARY KEY, thread_id TEXT, ordinal INTEGER, "
                    "provider TEXT, provider_instance_id TEXT, status TEXT, completed_at TEXT)")
        con.execute("CREATE TABLE orchestration_v2_projection_messages (message_id TEXT PRIMARY KEY, thread_id TEXT, run_id TEXT, "
                    "role TEXT, streaming INTEGER, created_at TEXT, payload_json TEXT)")
        con.commit()
        self.n = 0

    def thread(self, tid, by="user", source="web", parent=None):
        payload = dict(createdBy=by, creationSource=source, lineage=dict(parentThreadId=parent))
        self.con.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?)", (tid, "Lead", json.dumps(payload)))
        self.con.commit()

    def run(self, tid, ordinal, by="agent", source="mcp", status="running"):
        rid = f"run:{tid}:{ordinal}"
        self.con.execute("INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,?,?)",
                         (rid, tid, ordinal, "codex", "codex", status, None))
        self.message(tid, rid, by, source)
        return rid

    def message(self, tid, rid, by, source, text=""):
        self.n += 1
        self.con.execute("INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?,?)",
                         (f"m{self.n}", tid, rid, "user", 0, f"2026-11-21T00:00:{self.n:02d}Z",
                          json.dumps(dict(createdBy=by, creationSource=source, text=text))))
        self.con.commit()


@pytest.fixture
def t3(tmp_path, monkeypatch):
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path / "t3"))
    monkeypatch.setattr(quiet, "LISTEN_DIR", str(tmp_path / "listen"))
    monkeypatch.delenv("HEARWIRE_FROM_RELAY", raising=False)
    return T3(tmp_path / "t3")


def test_thread_started_by_an_agent_is_quiet(t3):
    t3.thread("lead", by="agent", source="mcp")
    t3.run("lead", 1)
    assert quiet.silent("lead")


def test_thread_the_owner_started_always_speaks_even_for_agent_messages(t3):
    t3.thread("main")
    t3.run("main", 1, by="agent", source="server")     # a helper's report arriving in the owner's thread
    assert not quiet.silent("main")


def test_owner_writing_in_an_agent_thread_is_spoken_then_it_goes_quiet_again(t3):
    t3.thread("lead", by="agent", source="mcp")
    t3.run("lead", 1, status="completed")
    t3.run("lead", 2, by="user", source="web")
    assert not quiet.silent("lead")
    t3.run("lead", 3)
    assert quiet.silent("lead")


def test_owner_steering_mid_run_counts_as_the_owner_asking(t3):
    t3.thread("lead", by="agent", source="mcp")
    rid = t3.run("lead", 1)
    t3.message("lead", rid, "user", "web")
    assert not quiet.silent("lead")


def test_a_queued_follow_up_does_not_decide_the_run_that_is_finishing(t3):
    t3.thread("lead", by="agent", source="mcp")
    t3.run("lead", 1, by="user", source="web")
    t3.run("lead", 2, status="queued")
    assert not quiet.silent("lead")


def test_message_sent_through_the_t3_command_line_counts_as_the_owner(t3):
    t3.thread("lead", by="agent", source="mcp")
    t3.run("lead", 1, by="agent", source="cli")        # how a phone Tell arrives
    assert not quiet.silent("lead")


def test_delegated_child_is_quiet(t3):
    t3.thread("child", by="agent", source="provider", parent="lead")
    t3.run("child", 1, source="provider")
    assert quiet.silent("child")


def test_setting_off_and_unknown_threads_speak(t3):
    t3.thread("lead", by="agent", source="mcp")
    t3.run("lead", 1)
    assert not quiet.silent("lead", enabled=False)
    assert not quiet.silent("never-seen")
    assert not quiet.silent("")


def test_a_missing_or_changed_database_never_silences(tmp_path, monkeypatch):
    monkeypatch.setattr(quiet, "LISTEN_DIR", str(tmp_path / "listen"))
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path / "nothing"))
    assert not quiet.silent("lead")
    assert not quiet.owner_wrote_last("lead")
    (tmp_path / "nothing" / "userdata").mkdir(parents=True)
    sqlite3.connect(str(tmp_path / "nothing" / "userdata" / "statev2.sqlite")).close()   # no tables
    assert not quiet.silent("lead")
    assert not quiet.owner_wrote_last("lead")


def test_voice_on_makes_a_quiet_thread_speak_and_voice_off_undoes_it(t3):
    t3.thread("lead", by="agent", source="mcp")
    t3.run("lead", 1)
    quiet.set_listen("lead", True)
    assert not quiet.silent("lead")
    quiet.set_listen("lead", False)
    assert quiet.silent("lead")
    quiet.set_listen("lead", False)                    # removing twice is fine


def test_only_the_owner_can_switch_a_quiet_thread_on(t3):
    t3.thread("lead", by="agent", source="mcp")
    t3.run("lead", 1)
    assert not quiet.owner_wrote_last("lead")          # an agent sending "voice on" changes nothing
    t3.run("lead", 2, by="user", source="web")
    assert quiet.owner_wrote_last("lead")


def test_t3_voice_commands_require_current_owner_prompt(t3, tmp_path, monkeypatch, capsys):
    t3.thread("lead")
    run = t3.run("lead", 1, by="user", source="web")
    t3.message("lead", run, "user", "web", "voice off")
    monkeypatch.setenv("T3CODE_THREAD_ID", "lead")
    monkeypatch.setattr(speak, "MUTE_DIR", str(tmp_path / "mute"))
    monkeypatch.setattr(speak, "log", lambda message: None)

    def prompt(text):
        speak.on_user_prompt(dict(session_id="session", prompt=text))
        return capsys.readouterr().out

    assert prompt("voice on") == ""
    assert not speak._muted("session")
    assert "now off" in prompt("voice off")
    assert speak._muted("session")
    t3.message("lead", run, "agent", "mcp", "voice on")
    assert prompt("voice on") == ""
    assert speak._muted("session")
    t3.message("lead", run, "user", "web", "voice on")
    assert "now on" in prompt("voice on")
    assert not speak._muted("session")
    assert os.path.exists(quiet.listen_path("lead"))
    t3.message("lead", run, "agent", "mcp", "voice off")
    assert prompt("voice off") == ""
    assert not speak._muted("session")
    assert os.path.exists(quiet.listen_path("lead"))


def test_hook_keeps_permission_requests_and_drops_the_rest(t3, monkeypatch):
    t3.thread("lead", by="agent", source="mcp")
    t3.run("lead", 1)
    monkeypatch.setenv("T3CODE_THREAD_ID", "lead")
    monkeypatch.setattr(speak, "log", lambda m: None)
    monkeypatch.setattr(speak.routing, "settings", {})
    event = dict(session_id="s1")
    assert speak._quiet(event, "Stop")
    assert speak._quiet(event, "MessageDisplay")
    assert speak._quiet(dict(event, notification_type="idle_prompt"), "Notification")
    assert not speak._quiet(dict(event, notification_type="permission_prompt"), "Notification")
    assert not speak._quiet(event, "PermissionRequest")
    assert not speak._quiet(dict(event, _thread="lead"), "Stop")       # a relayed copy was already decided
    monkeypatch.setattr(speak.routing, "settings", {"quiet_agent_threads": False})
    assert not speak._quiet(event, "Stop")


def test_hook_leaves_terminal_sessions_alone(t3, monkeypatch):
    monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)
    monkeypatch.setattr(speak, "log", lambda m: None)
    monkeypatch.setattr(speak, "_t3_thread_for", lambda sid: None)
    assert not speak._quiet(dict(session_id="terminal-1"), "Stop")


def test_watcher_stays_quiet_for_agent_threads_and_speaks_for_the_owner(t3, tmp_path):
    spoken = []
    now = 1_800_000_000.0
    stamp = "2027-01-15T08:00:00Z"
    for tid, by, source in (("lead", "agent", "mcp"), ("mine", "user", "web")):
        t3.thread(tid, by=by, source=source)
    watcher = t3watch.Watcher(spoken.append, db=t3.path, state=tmp_path / "state.json", clock=lambda: now)
    watcher.connect()
    watcher.seed()
    for tid, by, source in (("lead", "agent", "mcp"), ("mine", "user", "web")):
        rid = t3.run(tid, 1, by=by, source=source, status="completed")
        t3.con.execute("UPDATE orchestration_v2_projection_runs SET provider_instance_id='antigravity', completed_at=? "
                       "WHERE run_id=?", (stamp, rid))
        t3.con.execute("INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?,?)",
                       (f"a-{tid}", tid, rid, "assistant", 0, stamp, json.dumps(dict(text=f"Done in {tid}."))))
        t3.con.commit()
    watcher.started = t3watch._when(stamp)
    watcher.poll()
    assert [s["thread"] for s in spoken] == ["mine"]
