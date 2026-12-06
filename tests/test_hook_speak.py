"""Unit tests for speak.py and codex.py (the WSL-side hooks). They run under the Windows venv
like the rest of the suite, so every path constant is pointed at tmp_path and every subprocess
call is replaced with a fake: nothing here spawns `claude`, ssh, powershell or a speaker.

    python -m pytest hook/test_speak.py -q
"""
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import types

import pytest

HOOK_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hook")
REAL_POPEN = subprocess.Popen


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.fixture
def sp(tmp_path, monkeypatch):
    """A fresh speak module per test with all state under tmp_path."""
    monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path / "t3"))
    monkeypatch.delenv("HEARWIRE_SUMMARY_MODEL", raising=False)
    m = _load("speak_under_test", os.path.join(HOOK_DIR, "speak.py"))
    monkeypatch.setitem(sys.modules, m.__name__, m)
    for attr, sub in (("SPOOL", "spool"), ("STATE", "state"), ("LOG", "hearwire-hook.log"), ("OFF", "tts-off"),
                      ("MUTE_DIR", "mute"), ("NAMES_DIR", "names"), ("HEARTBEAT", "heartbeat")):
        if hasattr(m, attr):
            monkeypatch.setattr(m, attr, str(tmp_path / sub))
    monkeypatch.setattr(m, "_ensure_speaker", lambda: None)
    monkeypatch.setattr(m.routing, "directory", str(tmp_path / "hub"))
    monkeypatch.setattr(m.quiet, "LISTEN_DIR", str(tmp_path / "listen"))
    monkeypatch.setattr(m.routing, "settings", {**m.routing.settings, "summary": "claude"})
    m.spawned = []
    def fake_popen(*args, **kwargs):
        m.spawned.append((args, kwargs))
        return types.SimpleNamespace(pid=os.getpid())

    monkeypatch.setattr(m.subprocess, "Popen", fake_popen)
    return m


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_approval_capture_precedes_mute_and_quiet_checks(sp, tmp_path, monkeypatch, agent):
    import approval_hook

    monkeypatch.setitem(sys.modules, sp.__name__, sp)
    monkeypatch.setitem(sys.modules, "speak", sp)
    monkeypatch.setattr(sp.routing, "settings", {"phone_approvals": True})
    monkeypatch.setattr(sp.inbox_hook, "capture", lambda *args: None)
    monkeypatch.setattr(sp, "_muted", lambda session: True)
    monkeypatch.setattr(sp, "_quiet", lambda *args: True)
    monkeypatch.setattr(sp, "read_event", lambda: {
        "hook_event_name": "PermissionRequest", "session_id": "test"
    })
    seen = []
    monkeypatch.setattr(approval_hook, "handle", lambda module, event, source: seen.append((event, source)))
    path = tmp_path / "tts-off"
    path.touch()
    module = sp if agent == "claude" else _load("codex_approval_test", os.path.join(HOOK_DIR, "codex.py"))
    module.main()
    assert seen == [({"hook_event_name": "PermissionRequest", "session_id": "test"}, agent)]
    assert not jobs(sp)


def jobs(m):
    """Spool jobs in the order the speaker would take them (it sorts names)."""
    if not os.path.isdir(m.SPOOL):
        return []
    out = []
    for n in sorted(os.listdir(m.SPOOL)):
        if n.endswith(".json"):
            with open(os.path.join(m.SPOOL, n), encoding="utf-8") as f:
                out.append((n, json.load(f)))
    return out


def fake_run(stdout="A short summary.", rc=0, calls=None):
    def run(cmd, **k):
        if calls is not None:
            calls.append((cmd, k))
        return types.SimpleNamespace(returncode=rc, stdout=stdout, stderr="")
    return run


def write_payload(m, tmp_path, **extra):
    p = tmp_path / "sum-x.json"
    d = {"head": "Opening.", "rest": "word " * 200, "message_id": "final-abc12345", "session": "s1"}
    d.update(extra)
    p.write_text(json.dumps(d), encoding="utf-8")
    return str(p)


# ------------------------------------------------------------------ H1

def test_summarizer_defaults_to_sonnet_5_5_with_20s_timeout(sp, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(sp.subprocess, "run", fake_run(calls=calls))
    sp.summarize(write_payload(sp, tmp_path))
    cmd, k = calls[0]
    assert cmd[cmd.index("--model") + 1] == "claude-sonnet-5-5"
    assert k["timeout"] == 20


def test_summary_model_env_still_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARWIRE_SUMMARY_MODEL", "some-other-model")
    m = _load("speak_env_override", os.path.join(HOOK_DIR, "speak.py"))
    assert m.SUMMARY_MODEL == "some-other-model"


def test_spoke_log_line_keeps_prefix_and_adds_time_and_model(sp, tmp_path, monkeypatch):
    monkeypatch.setattr(sp.subprocess, "run", fake_run())
    sp.summarize(write_payload(sp, tmp_path))
    line = [l for l in open(sp.LOG, encoding="utf-8") if "summarizer: spoke" in l][0]
    assert "summarizer: spoke 16 chars for final-ab in " in line
    assert line.rstrip().endswith("model=claude-sonnet-5-5")


# ------------------------------------------------------------------ H2

class Clock:
    """Deterministic time_ns: Windows clocks can repeat a value between two quick calls."""
    def __init__(self, start=1_700_000_000_000_000_000):
        self.n = start

    def __call__(self):
        self.n += 1000
        return self.n


LONG = ("This is the opening sentence of a long answer that keeps going. " * 9
        + "Now the remainder starts here and it is long enough to be summarized by the child. " * 6)
SHORTREST = "This is the opening sentence of a long answer that keeps going. " * 9 + "Short tail here."


def _num(name):
    return int(name.split("-")[1])


def test_enqueue_returns_the_number_in_the_file_name(sp, monkeypatch):
    monkeypatch.setattr(sp.time, "time_ns", Clock())
    n = sp.enqueue("hello")
    (name, job), = jobs(sp)
    assert _num(name) == n
    assert sp.enqueue("   ") is None


def test_summary_tail_sorts_after_its_head_and_before_a_later_head(sp, tmp_path, monkeypatch):
    monkeypatch.setattr(sp.time, "time_ns", Clock())
    sp.on_stop({"hook_event_name": "Stop", "session_id": "s1", "last_assistant_message": LONG})
    (head_name, head), = jobs(sp)
    assert head["part"] == "head"
    # another thread speaks before the summarizer finishes
    sp.on_stop({"hook_event_name": "Stop", "session_id": "s2", "last_assistant_message": "Other thread."})
    payload = sp.spawned[0][0][0][-1]
    with open(payload, encoding="utf-8") as f:
        assert json.load(f)["head_n"] == _num(head_name)
    monkeypatch.setattr(sp.subprocess, "run", fake_run("The summary of the rest."))
    monkeypatch.setattr(sp.time, "time", lambda: 1234.5)
    sp.summarize(payload)
    order = [(j["part"], j["text"]) for _, j in jobs(sp)]
    assert order[0][0] == "head" and order[1] == ("tail", "The summary of the rest.")
    assert order[2] == ("head", "Other thread.")
    tail = jobs(sp)[1][1]
    assert tail["ts"] == 1234.5            # real enqueue time, not derived from the name


def test_short_remainder_tail_is_head_plus_one(sp, monkeypatch):
    monkeypatch.setattr(sp.time, "time_ns", Clock())
    sp.on_stop({"hook_event_name": "Stop", "session_id": "s1", "last_assistant_message": SHORTREST})
    (hn, h), (tn, t) = jobs(sp)
    assert (h["part"], t["part"]) == ("head", "tail") and _num(tn) == _num(hn) + 1


def test_message_spoken_whole_is_part_head(sp, monkeypatch):
    sp.on_stop({"hook_event_name": "Stop", "session_id": "s1", "last_assistant_message": "Done."})
    (_, j), = jobs(sp)
    assert j["part"] == "head"


def test_tail_number_bumps_past_an_existing_name(sp, monkeypatch):
    os.makedirs(sp.SPOOL)
    for n in (101, 102):                    # someone else already holds head+1 and head+2
        open(os.path.join(sp.SPOOL, f"1-{n}-999.json"), "w").close()
    n = sp.enqueue("tail", after=100)
    assert n == 103
    assert any(x.startswith("1-103-") for x in os.listdir(sp.SPOOL))


def test_stream_mode_tail_follows_last_head_batch(sp, monkeypatch):
    monkeypatch.setattr(sp.time, "time_ns", Clock())
    sp.on_message_display({"message_id": "m1", "delta": "First batch of words here.\n", "index": 0})
    sp.on_message_display({"message_id": "m1", "delta": "Second batch of words.\n", "index": 1})
    big = "More words that go past the budget and keep going on. " * 30
    sp.on_message_display({"message_id": "m1", "delta": big, "index": 2, "final": True})
    names = [n for n, j in jobs(sp) if j["part"] == "head"]
    with open(sp.spawned[0][0][0][-1], encoding="utf-8") as f:
        assert json.load(f)["head_n"] == _num(names[-1])


# ------------------------------------------------------------------ H3

T3ID = "thread:delegated-task:command%3Amcp%3Aabc"
UUID = "0b6f3c2e-1111-4a2b-9c3d-123456789abc"


def make_t3(tmp_path, rows, table="orchestration_v2_projection_threads"):
    d = tmp_path / "t3" / "userdata"
    d.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(d / "statev2.sqlite"))
    con.execute(f"CREATE TABLE {table} (thread_id TEXT PRIMARY KEY, title TEXT)")
    con.executemany(f"INSERT INTO {table} VALUES (?, ?)", rows)
    con.commit()
    con.close()


def stop(text="Done.", **extra):
    return dict({"hook_event_name": "Stop", "session_id": "sess-1", "last_assistant_message": text}, **extra)


def test_identity_from_env_thread_and_t3_title(sp, tmp_path, monkeypatch):
    make_t3(tmp_path, [(UUID, "Fix the\nrelay   flake")])
    monkeypatch.setenv("T3CODE_THREAD_ID", UUID)
    sp.on_stop(stop())
    (_, j), = jobs(sp)
    assert (j["session"], j["title"], j["nick"], j["source"]) == (UUID, "Fix the relay flake", "", "claude")


def test_identity_payload_fields_win(sp, tmp_path, monkeypatch):
    make_t3(tmp_path, [(UUID, "local title")])
    monkeypatch.setenv("T3CODE_THREAD_ID", UUID)
    sp.on_stop(stop(_thread="hub-thread", _title="Server title", _nick="Scout"))
    (_, j), = jobs(sp)
    assert (j["session"], j["title"], j["nick"]) == ("hub-thread", "Server title", "Scout")


def test_local_speaker_keeps_source_title_after_hub_round_trip(sp, tmp_path, monkeypatch):
    make_t3(tmp_path, [(UUID, "Set Up Hub Voice Relay")])
    db = tmp_path / "t3/userdata/statev2.sqlite"
    with sqlite3.connect(db) as con:
        con.execute("CREATE TABLE orchestration_v2_projection_provider_threads(thread_id TEXT, payload_json TEXT)")
        con.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?)",
                    (UUID, json.dumps({"nativeThreadRef": {"nativeId": "shared-app-session"}})))
    monkeypatch.setattr(sp, "FORWARD_HOST", "fixture")
    monkeypatch.setattr(sp.routing, "settings", {})
    clock = types.SimpleNamespace(now=10.)
    monkeypatch.setattr(sp.db_budget, "time", types.SimpleNamespace(perf_counter=lambda: clock.now))
    def reserve(cmd, **kwargs):
        _, payload, _ = kwargs["input"].splitlines()
        assert json.loads(payload)["_title"] == "Set Up Hub Voice Relay"
        clock.now += 1.  # The speaker selection outlasts the hook's 50 ms read budget.
        return types.SimpleNamespace(returncode=0, stdout=":local-offer", stderr="")
    monkeypatch.setattr(sp.subprocess, "run", reserve)
    event = stop(session_id="shared-app-session",
                 cwd=str(tmp_path / "t3/scratch/2026-01-01-tidy-the-budget-app-56789abc"))
    with sp.db_budget.event(lambda _: None):
        assert sp.forward_if_owned_elsewhere(event, source="codex") is False
        sp._speak_final(event, "codex")
    (_, job), = jobs(sp)
    assert (job["session"], job["title"]) == (UUID, "Set Up Hub Voice Relay")
    # A later utterance sees a rename immediately.
    with sqlite3.connect(db) as con:
        con.execute("UPDATE orchestration_v2_projection_threads SET title = 'Renamed thread'")
    with sp.db_budget.event(lambda _: None):
        assert sp.ident(event, "codex")["title"] == "Renamed thread"


def test_scratch_label_is_display_only_and_respects_explicit_names(sp, tmp_path, monkeypatch):
    leaf = "2026-01-01-tidy-the-budget-app-56789abc"
    scratch = tmp_path / "t3/scratch"
    event = stop(session_id="standalone", cwd=str(scratch / leaf))
    assert sp._thread_key(event) == ("standalone", False)
    assert sp.ident(event)["title"] == "Tidy the budget app"
    monkeypatch.setattr(sp, "_nick_for", lambda _: "Scout")
    assert sp.ident(event)["title"] == "Scout"
    assert sp.ident(dict(event, _thread="remote", _title=leaf))["title"] == leaf
    assert sp.ident(dict(event, cwd=str(tmp_path / "other" / leaf)))["title"] == leaf
    assert sp.ident(dict(event, cwd=str(scratch / "normal-project")))["title"] == "normal-project"


def test_identity_falls_back_to_session_id_without_lookup(sp, tmp_path):
    make_t3(tmp_path, [("sess-1", "should not be used")])
    sp.on_stop(stop())
    (_, j), = jobs(sp)
    assert (j["session"], j["title"]) == ("sess-1", "")


def test_identity_omits_session_when_none(sp):
    sp.on_notification({"notification_type": "permission_prompt"})
    (_, j), = jobs(sp)
    assert "session" not in j and j["title"] == "" and j["nick"] == ""


def test_legacy_permission_word_is_spoken_but_not_captionable(sp):
    sp.on_notification({"message": "Documentation about file permission changed."})
    (_, job), = jobs(sp)
    assert job["text"] == sp.NOTIFY["permission"]
    assert "_policy_priority" not in job


@pytest.mark.parametrize("priority", ["question", "permission"])
def test_relayed_alert_mark_precedes_notification_word_heuristics(sp, monkeypatch, priority):
    monkeypatch.setenv("HEARWIRE_FROM_RELAY", "1")
    text = "Waiting for permission. Which file should I use?"
    sp.on_notification({"message": text, "_policy_priority": priority})
    (_, job), = jobs(sp)
    assert (job["text"], job["_policy_priority"]) == (text, priority)


def test_structured_notification_priorities_control_captions(sp):
    sp.on_notification({"notification_type": "permission_prompt"})
    sp.on_notification({"notification_type": "question", "message": "Which permission is needed?"})
    assert [job["_policy_priority"] for _, job in jobs(sp)] == ["permission", "question"]


def test_title_capped_to_one_line_of_120(sp, tmp_path, monkeypatch):
    make_t3(tmp_path, [(UUID, "word " * 60)])
    monkeypatch.setenv("T3CODE_THREAD_ID", UUID)
    sp.on_stop(stop())
    assert len(jobs(sp)[0][1]["title"]) == 120


@pytest.mark.parametrize("setup", ["miss", "nofile", "schema", "corrupt"])
def test_title_lookup_failures_give_empty(sp, tmp_path, monkeypatch, setup):
    monkeypatch.setenv("T3CODE_THREAD_ID", UUID)
    if setup == "miss":
        make_t3(tmp_path, [("other", "x")])
    elif setup == "schema":
        make_t3(tmp_path, [(UUID, "x")], table="some_other_table")
    elif setup == "corrupt":
        d = tmp_path / "t3" / "userdata"
        d.mkdir(parents=True)
        (d / "statev2.sqlite").write_bytes(b"this is not a database at all" * 100)
    assert sp._t3_title(UUID) == ""
    sp.on_stop(stop())
    assert jobs(sp)[0][1]["title"] == ""


def test_nick_file_key_is_filename_safe(sp, monkeypatch):
    monkeypatch.setenv("T3CODE_THREAD_ID", T3ID)
    assert ":" not in sp._key_file(T3ID) and "%" not in sp._key_file(T3ID)
    os.makedirs(sp.NAMES_DIR)
    with open(os.path.join(sp.NAMES_DIR, sp._key_file(T3ID)), "w", encoding="utf-8") as f:
        f.write("Builder\n")
    sp.on_stop(stop())
    assert jobs(sp)[0][1]["nick"] == "Builder"


def prompt(sp, text, capsys):
    sp.on_user_prompt({"hook_event_name": "UserPromptSubmit", "session_id": "sess-1", "prompt": text})
    return capsys.readouterr().out


def test_name_command_sets_and_clears(sp, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("T3CODE_THREAD_ID", T3ID)
    make_t3(tmp_path, [(T3ID, "Owner's thread")])
    db = tmp_path / "t3" / "userdata" / "statev2.sqlite"
    with sqlite3.connect(db) as con:
        con.execute("CREATE TABLE orchestration_v2_projection_runs (run_id TEXT, thread_id TEXT, ordinal INTEGER)")
        con.execute("INSERT INTO orchestration_v2_projection_runs VALUES (?, ?, ?)", ("run", T3ID, 1))
        con.execute("CREATE TABLE orchestration_v2_projection_messages "
                    "(thread_id TEXT, run_id TEXT, role TEXT, created_at TEXT, payload_json TEXT)")

    def owner_prompt(text):
        with sqlite3.connect(db) as con:
            con.execute("DELETE FROM orchestration_v2_projection_messages")
            con.execute("INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, 'user', 'now', ?)",
                        (T3ID, "run", json.dumps(dict(createdBy="user", text=text))))
        return prompt(sp, text, capsys)

    out = owner_prompt("Voice name  Dr. Who.")
    assert out.strip() == ('[voice hook] This thread\'s spoken name is now "Dr. Who". '
                           "Acknowledge in one short sentence; do nothing else.")
    assert sp._nick_for(T3ID) == "Dr. Who"
    for clear in ("voice name", "voice name off", "VOICE NAME clear.", "voice name auto"):
        owner_prompt("voice name X")
        out = owner_prompt(clear)
        assert "cleared" in out and sp._nick_for(T3ID) == ""


def test_name_command_keys_on_session_without_t3(sp, capsys):
    prompt(sp, "voice name Scout", capsys)
    assert os.path.exists(os.path.join(sp.NAMES_DIR, "sess-1"))


def test_name_command_strips_controls_and_rejects_long_text(sp, capsys):
    prompt(sp, "voice name A\x07B", capsys)
    assert sp._nick_for("sess-1") == "A B"
    out = prompt(sp, "voice name " + "is wrong in the config file please go and fix it now", capsys)
    assert out == "" and sp._nick_for("sess-1") == "A B"


def test_mute_command_unaffected_by_name_command(sp, capsys):
    out = prompt(sp, "voice off.", capsys)
    assert "Voice is now off" in out and os.path.exists(os.path.join(sp.MUTE_DIR, "sess-1"))
    out = prompt(sp, "Voice ON", capsys)
    assert "Voice is now on" in out and not os.path.exists(os.path.join(sp.MUTE_DIR, "sess-1"))
    assert not os.path.exists(sp.NAMES_DIR)
    assert sp.NAME_RE.match("voice off") is None and sp.MUTE_RE.match("voice name off") is None


def test_forwarded_payload_carries_identity(sp, tmp_path, monkeypatch):
    make_t3(tmp_path, [(UUID, "Laptop thread")])
    monkeypatch.setenv("T3CODE_THREAD_ID", UUID)
    monkeypatch.delenv("HEARWIRE_FROM_RELAY", raising=False)
    os.makedirs(sp.NAMES_DIR)
    with open(os.path.join(sp.NAMES_DIR, UUID), "w", encoding="utf-8") as f:
        f.write("Scout")
    monkeypatch.setattr(sp, "FORWARD_HOST", "example")
    sent = []

    def run(cmd, input=None, **k):
        sent.append([json.loads(x) for x in input.splitlines()])
        return types.SimpleNamespace(returncode=0, stdout="mac\n", stderr="")
    monkeypatch.setattr(sp.subprocess, "run", run)
    assert sp.forward_if_owned_elsewhere(stop()) is True
    session, event, offer = sent[0]
    assert (event["_thread"], event["_title"], event["_nick"]) == (UUID, "Laptop thread", "Scout")
    assert (session["thread"], session["t3"], session["title"], session["nick"]) == (UUID, True, "Laptop thread", "Scout")
    assert offer["_thread"] == UUID and offer["_reply_line"] == event["_reply_line"]
    assert "last_assistant_message" not in offer and "last" not in session


def test_summarizer_payload_carries_identity_to_the_tail(sp, tmp_path, monkeypatch):
    monkeypatch.setattr(sp.time, "time_ns", Clock())
    sp.on_stop(stop(LONG, _thread="t-1", _title="The title", _nick="Nick"))
    payload = sp.spawned[0][0][0][-1]
    monkeypatch.setattr(sp.subprocess, "run", fake_run("Summary."))
    sp.summarize(payload)
    tail = jobs(sp)[1][1]
    assert (tail["part"], tail["session"], tail["title"], tail["nick"], tail["source"]) == \
        ("tail", "t-1", "The title", "Nick", "claude")


@pytest.fixture
def cx(sp, monkeypatch):
    monkeypatch.setitem(sys.modules, "speak", sp)
    return _load("codex_under_test", os.path.join(HOOK_DIR, "codex.py"))


def test_codex_passes_identity_and_marks_source(cx, sp, monkeypatch):
    monkeypatch.setenv("HEARWIRE_FROM_RELAY", "1")
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO(json.dumps(
        {"hook_event_name": "Stop", "session_id": "cdx-1", "turn_id": "t9", "last_assistant_message": "All set.",
         "_thread": "thread:provider:x", "_title": "Codex chat", "_nick": ""})))
    cx.main()
    (_, j), = jobs(sp)
    assert (j["session"], j["title"], j["source"], j["part"]) == ("thread:provider:x", "Codex chat", "codex", "head")


def test_codex_session_id_kept_without_t3(cx, sp, monkeypatch):
    monkeypatch.setenv("HEARWIRE_FROM_RELAY", "1")
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO(json.dumps(
        {"hook_event_name": "PermissionRequest", "session_id": "cdx-1"})))
    cx.main()
    (_, j), = jobs(sp)
    assert (j["kind"], j["session"], j["source"]) == ("notify", "cdx-1", "codex")


def test_codex_stop_refreshes_older_native_thread_mapping(cx, sp, monkeypatch):
    event = stop()
    sid = event["session_id"]
    thread = "thread-one"
    sp.quiet.remember_thread(sid, thread)
    marker = sp.quiet._projection_metadata("tts-native-threads", sid)
    old = time.time() - 2 * 86400
    os.utime(marker, (old, old))
    monkeypatch.setattr(sp, "read_event", lambda: event)
    monkeypatch.setattr(sp, "_t3_thread_for", lambda _: thread)
    monkeypatch.setattr(sp, "defer", lambda *args: False)
    monkeypatch.setattr(sp, "forward_if_owned_elsewhere", lambda *args, **kwargs: False)
    cx.main()
    (_, job), = jobs(sp)
    assert (job["source"], job["session"], job["text"]) == ("codex", thread, "Done.")
    assert marker.stat().st_mtime > old + 86400


@pytest.mark.parametrize("kind", ["PermissionRequest", "Notification", "Stop"])
def test_session_mute_keeps_permission_alerts(sp, monkeypatch, capsys, kind):
    prompt(sp, "voice off", capsys)
    assert sp._muted("sess-1")
    monkeypatch.setattr(sp, "read_event", lambda: stop(hook_event_name=kind, notification_type="permission_prompt"))
    monkeypatch.setattr(sp, "defer", lambda *_: False)
    monkeypatch.setattr(sp, "forward_if_owned_elsewhere", lambda *_: False)
    sp.main()
    assert [job["text"] for _, job in jobs(sp)] == ([] if kind == "Stop" else ["Claude needs permission."])
    assert capsys.readouterr().out == ""


def test_codex_session_mute_keeps_permission_request(cx, sp, monkeypatch, capsys):
    prompt(sp, "voice off", capsys)
    monkeypatch.setattr(sp, "defer", lambda *_: False)
    monkeypatch.setattr(sp, "forward_if_owned_elsewhere", lambda *a, **kw: False)
    for kind in ("Stop", "PermissionRequest"):
        monkeypatch.setattr(sp, "read_event", lambda: stop(hook_event_name=kind))
        cx.main()
    assert [job["text"] for _, job in jobs(sp)] == ["Codex needs permission."]


def permission_hook(sp, module, monkeypatch, **event):
    payload = dict(session_id="native-session", cwd="fixture/project", hook_event_name="PermissionRequest",
                   **event)
    monkeypatch.setattr(sp, "read_event", lambda: payload)
    module.main()


def permission_worker(sp):
    workers = [args[0][-2:] for args, _ in sp.spawned if "--permission-check" in args[0]]
    return workers


@pytest.mark.parametrize("mode,listen,spoken,worker", [
    ("after_grace", False, False, True), ("never", False, False, False),
    ("now", False, True, False), ("after_grace", True, True, False), ("never", True, True, False),
])
def test_child_permission_modes_keep_inbox_immediate(sp, monkeypatch, mode, listen, spoken, worker):
    monkeypatch.setattr(sp.routing, "settings", {"speak_child_permissions": mode})
    if listen:
        sp.quiet.set_listen("native-session", True)
    permission_hook(sp, sp, monkeypatch, agent_id="native-child", request_id="r1")
    assert bool(jobs(sp)) is spoken
    assert bool(permission_worker(sp)) is worker
    [record] = sp.inbox_hook.records(Path(sp.STATE))
    assert (record["thread"], record["parent"], record["phase"]) == ("native-child", "native-session", "needs")


@pytest.mark.parametrize("resolved", [None, "PostToolUse", "SubagentStop", "PermissionDenied", "sleep"])
def test_native_child_grace_checks_matching_resolution_and_never_repeats(sp, monkeypatch, resolved):
    monkeypatch.setattr(sp.routing, "settings", {"child_permission_grace_s": 12})
    requested = time.time()
    monkeypatch.setattr(time, "time", lambda: requested)
    permission_hook(sp, sp, monkeypatch, agent_id="native-child", tool_use_id="call-one")
    permission_hook(sp, sp, monkeypatch, agent_id="native-child", tool_use_id="call-one")
    assert jobs(sp) == []
    [worker] = permission_worker(sp)
    with monkeypatch.context() as context:
        context.setattr(sp, "read_event", lambda: dict(hook_event_name="PostToolUse", session_id="native-session",
                                                     agent_id="other-child", tool_use_id="call-one"))
        sp.main()
    clock = [requested + 1]
    sleeps = []

    def wait(delay):
        sleeps.append(delay)
        if resolved and resolved != "sleep":
            monkeypatch.setattr(sp, "read_event", lambda: dict(hook_event_name=resolved, session_id="native-session",
                                                             agent_id="native-child", tool_use_id="call-one"))
            sp.main()
        clock[0] += delay + (60 if resolved == "sleep" else .001)

    sp.permission_speech.check(sp, *worker, clock=lambda: clock[0], sleep=wait)
    assert len(sleeps) == 1 and 10 < sleeps[0] < 12
    assert [job["text"] for _, job in jobs(sp)] == (
        ["Claude is still waiting for permission in project."] if resolved is None else [])
    permission_hook(sp, sp, monkeypatch, agent_id="native-child", tool_use_id="call-one")
    sp.permission_speech.check(sp, *worker, clock=lambda: clock[0], sleep=wait)
    assert len(permission_worker(sp)) == 1
    assert len(jobs(sp)) == (1 if resolved is None else 0)


def test_main_permissions_coalesce_until_resolution_and_cooldown(cx, sp, monkeypatch):
    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    permission_hook(sp, cx, monkeypatch, request_id="main-1")
    assert [job["text"] for _, job in jobs(sp)] == ["Codex needs permission."]
    clock[0] += 31
    permission_hook(sp, cx, monkeypatch, tool_name="Bash", tool_input={"command": "fixture without id"})
    assert len(jobs(sp)) == 1
    monkeypatch.setattr(sp, "read_event", lambda: dict(hook_event_name="PostToolUse", session_id="native-session",
                                                     request_id="main-1"))
    cx.main()
    permission_hook(sp, cx, monkeypatch, request_id="main-3")
    assert len(jobs(sp)) == 2
    monkeypatch.setattr(sp, "read_event", lambda: dict(hook_event_name="PostToolUse", session_id="native-session",
                                                     request_id="main-3"))
    cx.main()
    permission_hook(sp, cx, monkeypatch, request_id="main-4")
    assert len(jobs(sp)) == 3  # A distinct request can speak after known completion.
    clock[0] += 31
    permission_hook(sp, cx, monkeypatch, request_id="main-5")
    assert len(jobs(sp)) == 4
    assert permission_worker(sp) == []


def test_distinct_owner_id_can_speak_after_cooldown_even_without_lifecycle_hooks(cx, sp, monkeypatch):
    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    permission_hook(sp, cx, monkeypatch, request_id="one", turn_id="turn")
    clock[0] += 31
    permission_hook(sp, cx, monkeypatch, request_id="one", turn_id="turn")
    assert len(jobs(sp)) == 1
    permission_hook(sp, cx, monkeypatch, request_id="two", turn_id="turn")
    assert len(jobs(sp)) == 2


def test_owner_without_request_id_recovers_after_sixty_seconds(cx, sp, monkeypatch):
    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    for elapsed, command, count in [(0, "one", 1), (31, "two", 1), (30, "three", 2)]:
        clock[0] += elapsed
        permission_hook(sp, cx, monkeypatch, tool_name="Bash", tool_input={"command": command}, turn_id="turn")
        assert len(jobs(sp)) == count


@pytest.mark.parametrize("resolved", [True, False])
def test_new_owner_request_waits_out_cooldown_and_checks_its_own_resolution(sp, monkeypatch, resolved):
    now = [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])
    permission_hook(sp, sp, monkeypatch, tool_use_id="call-a")
    now[0] += 10
    permission_hook(sp, sp, monkeypatch, tool_use_id="call-b")
    [worker] = permission_worker(sp)
    assert [job["text"] for _, job in jobs(sp)] == ["Claude needs permission."]
    sleeps = []

    def wait(delay):
        sleeps.append(delay)
        if resolved:
            monkeypatch.setattr(sp, "read_event", lambda: dict(hook_event_name="PostToolUse",
                                                             session_id="native-session", tool_use_id="call-b"))
            sp.main()
        now[0] += delay

    sp.permission_speech.check(sp, *worker, clock=lambda: now[0], sleep=wait)
    permission_hook(sp, sp, monkeypatch, tool_use_id="call-b")
    assert sleeps == [20]
    assert [job["text"] for _, job in jobs(sp)] == (
        ["Claude needs permission."] +
        ([] if resolved else ["Claude is still waiting for permission in project."]))


def test_owner_cooldown_falls_back_immediately_when_checker_cannot_start(sp, monkeypatch):
    now = [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])
    permission_hook(sp, sp, monkeypatch, tool_use_id="call-a")
    now[0] += 10
    monkeypatch.setattr(sp.permission_speech, "_launch_checker", lambda *_: False)
    permission_hook(sp, sp, monkeypatch, tool_use_id="call-b")
    permission_hook(sp, sp, monkeypatch, tool_use_id="call-b")
    assert [job["text"] for _, job in jobs(sp)] == ["Claude needs permission."] * 2


@pytest.mark.parametrize("contended,answered", [(False, False), (False, True), (True, False)])
def test_owner_cooldown_announces_pending_requests_in_one_reminder(cx, sp, monkeypatch, contended, answered):
    from contextlib import nullcontext
    from settings_lock import settings_lock

    monkeypatch.setattr(sp.routing, "settings", {})
    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    permission_hook(sp, cx, monkeypatch, request_id="first")
    for i in range(1, 10):
        clock[0] += 1
        permission_hook(sp, cx, monkeypatch, request_id=f"waiting-{i}")
    if answered:
        event = dict(hook_event_name="PostToolUse", session_id="native-session", request_id="waiting-1")
        monkeypatch.setattr(sp, "read_event", lambda: event)
        cx.main()
    [(key, worker)] = permission_worker(sp)
    assert [job["text"] for _, job in jobs(sp)] == ["Codex needs permission."]

    clock[0] += 21
    path = Path(sp.STATE) / "permission-speech" / key
    with settings_lock(path) if contended else nullcontext():
        def wait(delay):
            assert contended and delay == sp.permission_speech.LOCK_RETRY_S
            clock[0] += delay

        sp.permission_speech.check(sp, key, worker, clock=lambda: clock[0], sleep=wait)
    for i in range(1, 10):
        permission_hook(sp, cx, monkeypatch, request_id=f"waiting-{i}")
    clock[0] += 30
    sp.permission_speech.check(sp, key, worker, clock=lambda: clock[0], sleep=wait)
    phrase = "may still need" if contended else "are waiting for"
    assert [job["text"] for _, job in jobs(sp)] == [
        "Codex needs permission.", f"{8 if answered else 9} requests {phrase} permission in project."]
    assert len(permission_worker(sp)) == 1


def test_owner_batch_counts_only_distinct_projected_requests_on_the_relay(cx, sp, monkeypatch):
    from relay_writes import hook

    monkeypatch.setattr(sp.routing, "settings", {})
    clock = [time.time()]
    first = clock[0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setattr(sp, "_thread_key", lambda _: ("t3-owner", True))
    monkeypatch.setattr(sp.quiet, "thread_background", lambda _: False)
    monkeypatch.setattr(sp, "FORWARD_ME", "mac")
    monkeypatch.setattr(sp, "FORWARD_HOST", "example.invalid")
    monkeypatch.setattr(sp, "defer", lambda *_: False)
    out = []
    monkeypatch.setattr(sp, "forward_if_owned_elsewhere", lambda payload, source: out.append(payload) or True)
    pending = [(first, "approval-a", "turn", "turn", "codex", "native-a", "native-a")]
    monkeypatch.setattr(sp.permission_speech, "_pending", lambda *_: pending)
    permission_hook(sp, cx, monkeypatch, request_id="native-a", turn_id="turn")
    clock[0] += 10
    for request in ("native-b", "tool-b", "native-c", "native-resolved"):
        permission_hook(sp, cx, monkeypatch, request_id=request, turn_id="turn")
    pending += [(clock[0], "approval-b", "turn", "turn", "codex", "native-b", "tool-b"),
                (clock[0], "approval-c", "turn", "turn", "codex", "native-c", "tool-c")]
    [worker] = permission_worker(sp)
    clock[0] += 20
    sp.permission_speech.check(sp, *worker, clock=lambda: clock[0])
    assert len(out) == 2
    payload = dict(out[-1], _origin="mac", _source="codex")
    assert hook(payload)
    assert payload["notification_message"] == "2 requests are waiting for permission in project on mac."
    monkeypatch.setenv("HEARWIRE_FROM_RELAY", "1")
    monkeypatch.setattr(sp, "FORWARD_ME", "laptop")
    monkeypatch.setattr(sp, "forward_if_owned_elsewhere", lambda payload, source: False)
    monkeypatch.setattr(sp, "read_event", lambda: payload)
    cx.main()
    assert [job["text"] for _, job in jobs(sp)] == [payload["notification_message"]]


def test_id_less_batch_reassigns_an_ambiguous_match_to_fit_both_waiting_requests(sp):
    item = dict(native="", source="codex", scope=["native-session", "", "turn"])
    first = dict(item, key="first", at=100.0)
    second = dict(item, key="second", at=101.0)
    early = (98.5, "early", "turn", "turn", "codex", None, None)
    late = (100.1, "late", "turn", "turn", "codex", None, None)
    assert sp.permission_speech._match_pending([first, second], [early, late]) == {"first": early, "second": late}


@pytest.mark.parametrize("still_pending", [True, False])
def test_owner_cooldown_rechecks_the_distinct_t3_request(sp, monkeypatch, still_pending):
    now = [time.time()]
    first = now[0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    monkeypatch.setattr(sp, "_thread_key", lambda _: ("t3-owner", True))
    monkeypatch.setattr(sp.quiet, "thread_background", lambda _: False)
    pending = [(first, "approval-a", "turn", "turn", "claudeAgent", "call-a", "call-a")]
    monkeypatch.setattr(sp.permission_speech, "_pending", lambda *_: pending)
    permission_hook(sp, sp, monkeypatch, tool_use_id="call-a", turn_id="turn")
    now[0] += 10
    permission_hook(sp, sp, monkeypatch, tool_use_id="call-b", turn_id="turn")
    [worker] = permission_worker(sp)
    assert len(jobs(sp)) == 1
    if still_pending:
        pending.append((now[0], "approval-b", "turn", "turn", "claudeAgent", "call-b", "call-b"))
    now[0] += 20
    sp.permission_speech.check(sp, *worker, clock=lambda: now[0])
    assert len(jobs(sp)) == (2 if still_pending else 1)


def test_contended_checker_retries_then_announces_once(sp, monkeypatch):
    from settings_lock import settings_lock

    if os.name == "nt":
        # Exercise a fallback receipt past MAX_PATH even with a short pytest base.
        folder = Path(sp.STATE) / "permission-speech"
        receipt = folder / ("a" * 64 + ".fallback-" + "b" * 32)
        if len(str(receipt)) < 260:
            monkeypatch.setattr(sp, "STATE", str(Path(sp.STATE) / ("s" * (260 - len(str(receipt))))))

    started = time.time()
    monkeypatch.setattr(time, "time", lambda: started)
    permission_hook(sp, sp, monkeypatch, agent_id="child", tool_use_id="call-one")
    [(key, worker)] = permission_worker(sp)
    sleeps = []
    path = Path(sp.STATE) / "permission-speech" / key
    with settings_lock(path):
        sp.permission_speech.check(sp, key, worker, clock=lambda: started + 21, sleep=sleeps.append)
    assert sleeps == [sp.permission_speech.LOCK_RETRY_S]
    assert [job["text"] for _, job in jobs(sp)] == ["Claude may still need permission in project."]
    permission_hook(sp, sp, monkeypatch, agent_id="child", tool_use_id="call-one")
    sp.permission_speech.check(sp, key, worker, clock=lambda: started + 21)
    assert len(jobs(sp)) == 1
    assert not list(path.parent.glob("*.fallback-*"))


def test_permission_record_prune_retires_sidecar_only_when_unlocked(sp):
    from settings_lock import settings_lock

    speech = sp.permission_speech
    fresh, held, expired = ("1" * 64, "2" * 64, "3" * 64)
    for key in (fresh, held, expired):
        with speech._record(sp, key):
            pass
    folder = Path(sp.STATE) / "permission-speech"
    for key in (held, expired):
        os.utime(folder / key, (1, 1))
    with settings_lock(folder / held):
        speech._prune(sp, folder, time.time())
    assert (folder / fresh).is_file() and (folder / (fresh + ".hearwire.lock")).is_file()
    assert (folder / held).is_file() and (folder / (held + ".hearwire.lock")).is_file()
    assert not (folder / expired).exists() and not (folder / (expired + ".hearwire.lock")).exists()
    with speech._record(sp, expired) as restored:
        assert not restored["requests"]


@pytest.mark.parametrize("approval_id", [{}, {"request_id": "provider-request"}])
def test_codex_permission_and_post_tool_use_can_match_without_shared_id(cx, sp, monkeypatch, approval_id):
    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    permission_hook(sp, cx, monkeypatch, tool_name="Bash", tool_input={"command": "example", "description": "short"},
                    turn_id="turn", **approval_id)
    clock[0] += 31
    monkeypatch.setattr(sp, "read_event", lambda: dict(
        hook_event_name="PostToolUse", session_id="native-session", tool_use_id="tool-execution", turn_id="turn",
        tool_name="Bash", tool_input={"command": "example"}))
    cx.main()
    permission_hook(sp, cx, monkeypatch, tool_name="Bash", tool_input={"command": "different"}, turn_id="turn")
    assert len(jobs(sp)) == 2


def test_checker_cap_announces_overflow_and_reclaims_a_dead_checker(sp, monkeypatch):
    next_pid = iter(range(100, 300))
    live = set()
    limit = sp.permission_speech.MAX_CHECKERS

    def spawn(*args, **kwargs):
        assert kwargs == {"breakaway": True}
        pid = next(next_pid)
        live.add(pid)
        return types.SimpleNamespace(pid=pid)

    monkeypatch.setattr(sp, "detach", spawn)
    monkeypatch.setattr(sp, "forward_if_owned_elsewhere", lambda *_: False)
    monkeypatch.setattr(sp.permission_speech, "_alive", live.__contains__)
    for i in range(limit + 5):
        event = dict(hook_event_name="PermissionRequest", session_id=f"session-{i}", agent_id="child")
        assert sp.permission_speech.intercept(sp, event, "claude", sp.__file__)
    assert len(live) == limit
    assert [job["text"] for _, job in jobs(sp)] == ["Claude needs permission."] * 5
    live.remove(100)
    assert sp.permission_speech.intercept(sp, dict(session_id="fresh", agent_id="child"), "claude", sp.__file__)
    assert len(live) == limit and len(jobs(sp)) == 5
    assert sp.permission_speech.intercept(sp, dict(session_id="overflow-again", agent_id="child"), "claude", sp.__file__)
    assert Path(sp.LOG).read_text(encoding="utf-8").count("permission checker: overflow") == 2


def test_notice_does_not_repeat_when_metadata_sweep_fails(sp, monkeypatch):
    def failed_sweep(*args):
        raise OSError("fixture")

    monkeypatch.setattr(sp.permission_speech, "_prune", failed_sweep)
    permission_hook(sp, sp, monkeypatch, request_id="one")
    assert [job["text"] for _, job in jobs(sp)] == ["Claude needs permission."]


@pytest.fixture
def permission_projection(sp):
    path = Path(sp.quiet._db())
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT PRIMARY KEY, title TEXT, payload_json TEXT);
            CREATE TABLE orchestration_v2_projection_runtime_requests (
                thread_id TEXT, created_at TEXT, runtime_request_id TEXT, provider_turn_id TEXT, node_id TEXT,
                status TEXT, kind TEXT, payload_json TEXT);
            CREATE TABLE orchestration_v2_projection_provider_turns (provider_turn_id TEXT, payload_json TEXT);
            CREATE TABLE orchestration_v2_projection_nodes (node_id TEXT, payload_json TEXT);
            INSERT INTO orchestration_v2_projection_provider_turns
                VALUES ('projected-turn', '{"nativeTurnRef":{"nativeId":"t9"}}');
        """)
        yield db


@pytest.mark.parametrize("by,source,parent,child", [
    ("agent", "mcp", None, True), ("agent", "web", None, True), ("system", "server", None, True),
    ("user", "web", "parent", True), ("user", "web", None, False),
])
def test_t3_permission_classification_on_origin(cx, sp, monkeypatch, permission_projection, by, source, parent, child):
    thread = "t3-thread"
    monkeypatch.setenv("T3CODE_THREAD_ID", thread)
    permission_projection.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?)",
                                  (thread, "Fixture thread", json.dumps(dict(createdBy=by, creationSource=source,
                                                                           lineage=dict(parentThreadId=parent)))))
    permission_projection.commit()
    permission_hook(sp, cx, monkeypatch)
    assert bool(permission_worker(sp)) is child
    assert bool(jobs(sp)) is not child


@pytest.mark.parametrize("status,kind,turn,should_speak", [
    ("pending", "command", "projected-turn", True),
    ("resolved", "command", "projected-turn", False),
    ("pending", "user_input", "projected-turn", False),
    ("pending", "command", "other-turn", False),
    (None, None, None, False),
])
def test_t3_grace_relays_only_a_current_pending_permission(cx, sp, monkeypatch, permission_projection,
                                                         status, kind, turn, should_speak):
    thread = "t3-child"
    monkeypatch.setenv("T3CODE_THREAD_ID", thread)
    monkeypatch.setattr(sp, "FORWARD_ME", "mac")
    monkeypatch.setattr(sp, "FORWARD_HOST", "example.invalid")
    requested = time.time()
    monkeypatch.setattr(time, "time", lambda: requested)
    permission_projection.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?)",
                                  (thread, "Fixture thread", '{"createdBy":"agent","creationSource":"mcp"}'))
    permission_projection.commit()
    out = []
    monkeypatch.setattr(sp, "forward_if_owned_elsewhere", lambda payload, source: out.append((payload, source)) or True)
    permission_hook(sp, cx, monkeypatch, turn_id="t9", tool_name="Bash", tool_input={"command": "private example"})
    permission_hook(sp, cx, monkeypatch, turn_id="t9", tool_name="Bash", tool_input={"command": "second example"})
    assert out == [] and jobs(sp) == []
    [worker] = permission_worker(sp)
    if status:
        permission_projection.execute("INSERT INTO orchestration_v2_projection_runtime_requests VALUES (?,?,?,?,?,?,?,?)",
                                      (thread, sp.permission_speech._utc(requested), "approval-1", turn, None, status,
                                       kind, '{"nativeRequestRef":{"driver":"codex"}}'))
        permission_projection.commit()
    sp.permission_speech.check(sp, *worker, clock=lambda: requested + 21)
    assert bool(out) is should_speak
    if out:
        [(payload, source)] = out
        assert source == "codex"
        from relay_writes import hook

        assert hook(dict(payload, _source=source, _origin="mac"))
        assert payload["notification_message"] == "Codex is still waiting for permission in Fixture thread on mac."
        assert "private example" not in json.dumps(payload)
        monkeypatch.setenv("HEARWIRE_FROM_RELAY", "1")
        monkeypatch.setattr(sp, "FORWARD_ME", "laptop")
        payload.update(_origin="mac")
        monkeypatch.setattr(sp, "read_event", lambda: payload)
        monkeypatch.setattr(sp, "forward_if_owned_elsewhere", lambda *args, **kw: False)
        cx.main()
        assert [job["text"] for _, job in jobs(sp)] == [payload["notification_message"]]


def test_unknown_t3_permission_speaks_and_recent_child_classification_is_reused(sp, monkeypatch,
                                                                                permission_projection):
    permission_projection.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?)",
                                  ("known-child", "Child", '{"createdBy":"agent","creationSource":"mcp"}'))
    permission_projection.commit()
    assert sp.quiet.thread_background("known-child") is True
    permission_projection.execute("BEGIN EXCLUSIVE")
    monkeypatch.setenv("T3CODE_THREAD_ID", "known-child")
    permission_hook(sp, sp, monkeypatch)
    assert len(jobs(sp)) == 0 and len(permission_worker(sp)) == 1
    monkeypatch.setenv("T3CODE_THREAD_ID", "unknown")
    permission_hook(sp, sp, monkeypatch)
    assert len(jobs(sp)) == 1 and len(permission_worker(sp)) == 1
    permission_projection.rollback()


def test_phone_approval_notice_bypasses_child_grace(cx, sp, monkeypatch):
    import approval_hook

    calls = []
    monkeypatch.setattr(approval_hook, "handle", lambda _, event, source: calls.append((event, source)) or False)
    monkeypatch.setattr(sp.routing, "settings", {"phone_approvals": True, "speak_child_permissions": "never"})
    permission_hook(sp, cx, monkeypatch, agent_id="native-child", request_id="r1")
    assert len(calls) == 1 and calls[0][1] == "codex"
    assert [job["text"] for _, job in jobs(sp)] == ["Codex needs permission."]
    assert permission_worker(sp) == []


def test_codex_speech_resolution_hook_does_not_publish_an_inbox_transition(cx, sp, monkeypatch):
    requested = time.time()
    monkeypatch.setattr(time, "time", lambda: requested)
    permission_hook(sp, cx, monkeypatch, agent_id="native-child", request_id="r1")
    assert [row["phase"] for row in sp.inbox_hook.records(Path(sp.STATE))] == ["needs"]
    monkeypatch.setattr(sp, "read_event", lambda: dict(hook_event_name="SubagentStop", session_id="native-session",
                                                     agent_id="native-child"))
    cx.main()
    [worker] = permission_worker(sp)
    sp.permission_speech.check(sp, *worker, clock=lambda: requested + 21)
    assert jobs(sp) == []
    assert [row["phase"] for row in sp.inbox_hook.records(Path(sp.STATE))] == ["needs"]


@pytest.mark.parametrize("restricted", [False, True])
def test_delayed_notice_is_dropped_when_the_origin_cannot_reach_its_hub(sp, monkeypatch, restricted):
    monkeypatch.setattr(sp, "FORWARD_HOST", "example.invalid")
    monkeypatch.setattr(sp.routing, "host", "example.invalid")
    monkeypatch.setattr(sp.routing, "settings", {"hub_locked_down": restricted, "offline_speech": "always"})
    attempts = []

    def offline(*args, **kwargs):
        attempts.append(args)
        raise subprocess.TimeoutExpired("fixture", 6)

    monkeypatch.setattr(sp.subprocess, "run", offline)
    requested = time.time()
    monkeypatch.setattr(time, "time", lambda: requested)
    permission_hook(sp, sp, monkeypatch, agent_id="native-child", request_id="r1")
    [worker] = permission_worker(sp)
    assert attempts == [] and jobs(sp) == []
    sp.permission_speech.check(sp, *worker, clock=lambda: requested + 21)
    assert len(attempts) == 1 and jobs(sp) == []


def test_detached_permission_check_entrypoint_uses_origin_state(sp, tmp_path, monkeypatch):
    # Run the actual CLI entrypoint after the hook's call has returned. Phone
    # render mode writes only the test job and never starts a local speaker.
    monkeypatch.setattr(sp, "STATE", str(tmp_path / ".hearwire" / "tts-state"))
    monkeypatch.setattr(sp.routing, "settings", {"child_permission_grace_s": 1})
    payload = dict(hook_event_name="PermissionRequest", session_id="test", agent_id="child", cwd="test/project")
    at = time.time()
    assert sp.permission_speech.intercept(sp, payload, "claude", sp.__file__, now=at - 2)
    [worker] = permission_worker(sp)
    launch = ("import json, os, runpy, sys, time; from pathlib import Path; "
              "sys.argv.pop(0); at = float(sys.argv.pop(0)); "
              "Path(sys.argv.pop(0)).write_text(json.dumps([[os.getpid(), sys.argv[-1]]])); "
              "time.time = lambda: at; runpy.run_path(sys.argv[0], run_name='__main__')")
    registry = Path(sp.STATE) / "permission-speech" / "checkers.json"
    with monkeypatch.context() as context:
        context.setattr(subprocess, "Popen", REAL_POPEN)
        result = subprocess.run([sys.executable, "-c", launch, str(at), str(registry),
                                 sp.__file__, "--permission-check", *worker],
                                env=dict(os.environ, USERPROFILE=str(tmp_path), HOME=str(tmp_path),
                                         HEARWIRE_DIR=str(tmp_path), HEARWIRE_PHONE_LINE="test-fixture"),
                                capture_output=True, timeout=20)
    assert (result.returncode, result.stdout, result.stderr) == (0, b"", b"")
    assert [job["text"] for _, job in jobs(sp)] == ["Claude is still waiting for permission in project."]


@pytest.mark.parametrize("mode, status, age, silent", [
    (None, "1 0 1", 0, True), (None, "0 1 1", 0, True), (None, "1 1 0", 0, True),
    (None, "0 0 1", 600, False), (None, "0 0 1", 601, True), (None, "0 0 1", -1, True),
    (None, "0 0 0", 0, True), (None, "0 0 -", 0, True), (None, None, 0, True),
    ("recent", "0 0 1", 0, False), ("invalid", None, 0, True),
    ("always", "0 0 1", 601, False), ("always", "0 0 -", 601, False), ("always", None, 0, False),
    ("always", "0 0 0", 601, True), ("always", "1 0 1", 601, True),
    ("always", "0 1 1", 601, True), ("never", "0 0 1", 0, True),
])
def test_legacy_forward_fallback_uses_cached_hub_state(sp, tmp_path, monkeypatch, mode, status, age, silent):
    hub = tmp_path / "hub"
    hub.mkdir()
    # A legacy client never uses this file to decide offline playback.
    (hub / "speech-policy.json").write_text("{}", encoding="utf-8")
    monkeypatch.delenv("HEARWIRE_FROM_RELAY", raising=False)
    monkeypatch.setattr(sp, "FORWARD_HOST", "example")
    monkeypatch.setattr(sp, "FORWARD_ME", "desk")
    monkeypatch.setattr(sp.routing, "settings", {} if mode is None else {"offline_speech": mode})
    monkeypatch.setattr(sp.routing, "directory", str(hub))
    now = time.time()
    if status is not None:
        monkeypatch.setattr(sp.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(
            [], 0, stdout="phone", stderr=f"hearwire-state {status}\n"))
        assert sp.forward_if_owned_elsewhere(stop())
        state = json.loads((Path(sp.STATE) / "legacy-forward-state.json").read_text(encoding="utf-8"))
        assert (state["muted"], state["policy"], state["selected"]) == tuple(
            None if c == "-" else c == "1" for c in status.split())
        assert state["at"] >= now
        now = state["at"]
    monkeypatch.setattr(sp.time, "time", lambda: now + age)

    def unavailable(*args, **kwargs):
        raise FileNotFoundError("mock missing ssh")

    monkeypatch.setattr(sp.subprocess, "run", unavailable)
    assert sp.forward_if_owned_elsewhere(stop()) is silent

    def lost_response(*args, **kwargs):
        raise subprocess.TimeoutExpired("mock ssh", 6)

    monkeypatch.setattr(sp.subprocess, "run", lost_response)
    assert sp.forward_if_owned_elsewhere(stop()) is True
    monkeypatch.setattr(sp.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(
        [], 255, stdout="", stderr="connection lost"))
    assert sp.forward_if_owned_elsewhere(stop()) is True
    # ssh exit 255 before any session existed: never admitted, so offline_speech decides. "always"
    # speaks unless the hub was last seen muted or under a policy, whatever device it last selected.
    monkeypatch.setattr(sp.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(
        [], 255, stdout="", stderr="ssh: connect to host example port 22: Connection refused"))
    unreached = status is not None and "1" in status.split()[:2] if mode == "always" else silent
    assert sp.forward_if_owned_elsewhere(stop()) is unreached
    # A session that dropped, before or after the hub printed its state, may still have delivered the reply.
    for stderr in ("Connection to example closed by remote host.\n", "client_loop: send disconnect: Broken pipe\n",
                   "Read from remote host example: Connection timed out\n", "hearwire-state 0 0 0\nconnection lost"):
        monkeypatch.setattr(sp.subprocess, "run", lambda *a, err=stderr, **kw: subprocess.CompletedProcess(
            [], 255, stdout="", stderr=err))
        assert sp.forward_if_owned_elsewhere(stop()) is True


@pytest.mark.parametrize("mode", ["recent", "always", "never"])
@pytest.mark.parametrize("locked_down", [False, True])
def test_permission_alerts_stay_local_when_hub_unreachable(sp, monkeypatch, mode, locked_down):
    monkeypatch.delenv("HEARWIRE_FROM_RELAY", raising=False)
    monkeypatch.setattr(sp, "FORWARD_HOST", "example")
    monkeypatch.setattr(sp.routing, "host", "example")
    monkeypatch.setattr(sp.routing, "settings", {"offline_speech": mode, "hub_locked_down": locked_down})
    monkeypatch.setattr(sp, "defer", lambda *_: False)

    def timeout(*a, **kw):
        raise subprocess.TimeoutExpired("mock ssh", 6)

    monkeypatch.setattr(sp.subprocess, "run", timeout)
    for event in (stop(hook_event_name="PermissionRequest", session_id="session-one"),
                  stop(hook_event_name="Notification", session_id="session-two", notification_type="permission_prompt")):
        monkeypatch.setattr(sp, "read_event", lambda: event)
        sp.main()
    assert [job["text"] for _, job in jobs(sp)] == ["Claude needs permission."] * 2


def test_offline_mode_does_not_apply_without_a_hub(sp, monkeypatch):
    monkeypatch.setattr(sp, "FORWARD_HOST", "")
    monkeypatch.setattr(sp.routing, "settings", {"offline_speech": "never"})
    monkeypatch.setattr(sp, "register_session", lambda *args, **kwargs: None)
    assert not sp.forward_if_owned_elsewhere(stop())


def test_legacy_selected_speaker_can_play_online_in_never_mode(sp, monkeypatch):
    monkeypatch.setattr(sp, "FORWARD_HOST", "example")
    monkeypatch.setattr(sp.routing, "settings", {"offline_speech": "never"})
    monkeypatch.setattr(sp.subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(
        [], 3, stdout="", stderr="hearwire-state 0 0 1\n"))
    assert not sp.forward_if_owned_elsewhere(stop(hook_event_name="MessageDisplay"))


def test_metadata_sweep_prunes_old_t3_listen_markers(sp):
    os.makedirs(sp.STATE)
    sp.quiet.set_listen("expired", True)
    sp.quiet.set_listen("fresh", True)
    old = time.time() - sp.hook_storage.METADATA_AGE - 1
    os.utime(sp.quiet.listen_path("expired"), (old, old))
    sp._prune_marks()
    assert not os.path.exists(sp.quiet.listen_path("expired"))
    assert os.path.exists(sp.quiet.listen_path("fresh"))


# ------------------------------------------------------------------ H6

def test_log_lines_carry_the_date(sp):
    sp.log("hello")
    line = open(sp.LOG, encoding="utf-8").read()
    assert __import__("re").match(r"\d\d-\d\d \d\d:\d\d:\d\d hello\n$", line)


def test_log_trimmed_to_newest_half_megabyte_past_one_megabyte(sp, monkeypatch):
    with open(sp.LOG, "w", encoding="utf-8") as f:
        for i in range(30_000):
            f.write(f"old line {i:06d} " + "x" * 20 + "\n")
    assert os.path.getsize(sp.LOG) > 1_000_000
    sp.log("newest")
    data = open(sp.LOG, encoding="utf-8").read()
    assert 400_000 < len(data) <= 500_000
    assert data.startswith("old line ") and data.rstrip().endswith("newest")


def test_prune_drops_day_old_message_and_summary_state(sp):
    os.makedirs(sp.STATE)
    names = ["msg-a.json", "sum-b.json", "last-enqueue-c", "msg-new.json", "spawn.lock"]
    for n in names:
        open(os.path.join(sp.STATE, n), "w").close()
    old = __import__("time").time() - 2 * 86400
    for n in ("msg-a.json", "sum-b.json", "last-enqueue-c", "spawn.lock"):
        os.utime(os.path.join(sp.STATE, n), (old, old))
    sp._prune_marks()
    assert sorted(os.listdir(sp.STATE)) == ["msg-new.json", "spawn.lock"]


# ---------------------------------------------------- regression checks

def test_command_parsing_cannot_stall_the_prompt(sp, capsys):
    """The first name pattern took 16 s on "voice name" + 600 blanks + a second line; this hook
    blocks the prompt, so only one short line is ever handed to a command regex."""
    for text in ("voice name " + " " * 2000 + "A\nB", "voice off" + " " * 50000 + "x",
                 "voice name " + "a " * 5000, "x" * 200000):
        assert sp._command_line({"prompt": text}) == ""
        out = prompt(sp, text, capsys)
        assert out == ""                                   # none of these is a command
    assert not os.path.exists(sp.NAMES_DIR) or os.listdir(sp.NAMES_DIR) == []
    assert not os.path.exists(sp.MUTE_DIR) or os.listdir(sp.MUTE_DIR) == []


def test_commands_still_work_with_padding_and_a_final_period(sp, capsys):
    assert "spoken name is now \"Scout\"" in prompt(sp, "   voice   name   Scout.  ", capsys)
    assert "spoken name is now \"v1.2\"" in prompt(sp, "voice name v1.2.", capsys)
    assert "cleared" in prompt(sp, "voice name.", capsys)
    assert "Voice is now off" in prompt(sp, "  voice off!  ", capsys)
    assert prompt(sp, "voice name two\nlines", capsys) == ""        # a command is one line


def test_log_trim_uses_unique_temp_files(sp, monkeypatch):
    seen = []
    real = os.replace
    monkeypatch.setattr(sp.os, "replace", lambda a, b: (seen.append(a), real(a, b))[1])
    monkeypatch.setattr(sp, "LOG_MAX", 2000)
    monkeypatch.setattr(sp, "LOG_KEEP", 1000)
    for i in range(80):
        sp.log("line %03d " % i + "x" * 40)
    assert len(seen) > 1 and len(set(seen)) == len(seen)
    assert all(not os.path.exists(path) for path in seen)


# ------------------------------------------------------------ audit regressions

@pytest.mark.parametrize("mid", ["../victim", "..\\victim", "a/../../victim", "C:/victim"])
def test_message_id_cannot_leave_the_state_directory(sp, tmp_path, mid):
    """Ids arrive from the agent and, through the relay, from the hub queue. A final display
    removes its state file: with a raw id that was any .json file the user owns."""
    victim = tmp_path / "victim.json"
    victim.write_text("{}")
    os.makedirs(sp.STATE)
    for prefix in ("msg", "sum"):
        path = sp._state_path(mid, prefix)
        assert os.path.dirname(path) == sp.STATE and os.path.basename(path).startswith(prefix + "-")
    sp.on_message_display({"message_id": mid, "delta": "Hello there.", "index": 0, "final": True})
    assert victim.read_text() == "{}"


def test_long_reply_payload_stays_in_the_state_directory(sp, tmp_path):
    sp.on_message_display({"message_id": "../../escape", "delta": LONG, "index": 0, "final": True})
    payload = sp.spawned[0][0][0][-1]
    assert os.path.dirname(payload) == sp.STATE
    assert not (tmp_path.parent / "escape.json").exists()


def test_event_is_read_as_utf8_bytes(sp):
    """A Windows pipe decodes text as the ANSI code page: read the bytes, or quotes become mojibake."""
    raw = json.dumps({"last_assistant_message": "It\u2019s \u201cdone\u201d \u2014 ok"}, ensure_ascii=False).encode("utf-8")
    stdin = types.SimpleNamespace(buffer=__import__("io").BytesIO(raw))
    assert sp.read_event(["speak.py"], stdin)["last_assistant_message"] == "It\u2019s \u201cdone\u201d \u2014 ok"


def test_hub_round_trip_is_deferred_to_a_detached_child(sp, monkeypatch):
    """With a hub the hook must return at once: no ssh in the process the agent waits for."""
    monkeypatch.delenv("HEARWIRE_FROM_RELAY", raising=False)
    monkeypatch.delenv(sp.DEFER_ENV, raising=False)
    monkeypatch.setattr(sp, "FORWARD_HOST", "example")
    ran = []
    monkeypatch.setattr(sp.subprocess, "run", lambda *a, **k: ran.append(a))
    event = stop("All done.")
    monkeypatch.setattr(sys, "argv", ["speak.py"])
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO(json.dumps(event)))
    sp.main()
    assert ran == [] and jobs(sp) == []
    (args, kwargs), = sp.spawned
    argv = args[0]
    assert argv[-2] == "--event" and kwargs["env"][sp.DEFER_ENV] == "1"
    assert kwargs["stdout"] == kwargs["stderr"] == kwargs["stdin"] == sp.subprocess.DEVNULL
    # the child reads the same event back, removes the file, and does not defer again
    assert sp.read_event(["speak.py", "--event", argv[-1]]) == event
    assert not os.path.exists(argv[-1])
    monkeypatch.setenv(sp.DEFER_ENV, "1")
    assert sp.defer(event, "speak.py") is False


def test_no_hub_means_no_deferral(sp, monkeypatch):
    monkeypatch.setattr(sp, "FORWARD_HOST", "")
    assert sp.defer(stop("x"), "speak.py") is False and sp.spawned == []


def test_codex_hook_defers_the_hub_round_trip(cx, sp, monkeypatch):
    monkeypatch.delenv("HEARWIRE_FROM_RELAY", raising=False)
    monkeypatch.delenv(sp.DEFER_ENV, raising=False)
    monkeypatch.setattr(sp, "FORWARD_HOST", "example")
    ran = []
    monkeypatch.setattr(sp.subprocess, "run", lambda *a, **k: ran.append(a))
    monkeypatch.setattr(sys, "argv", ["codex.py"])
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO(json.dumps(
        {"hook_event_name": "Stop", "session_id": "cdx-1", "last_assistant_message": "All set."})))
    cx.main()
    assert ran == [] and len(sp.spawned) == 1 and sp.spawned[0][0][0][-2] == "--event"
    assert sp.spawned[0][0][0][-3].endswith("codex.py")


@pytest.mark.parametrize("payload", ["[1, 2]", '"text"', "null", "{broken"])
def test_hooks_ignore_payloads_that_are_not_objects(sp, cx, monkeypatch, payload):
    for module in (sp, cx):
        monkeypatch.setattr(sys, "argv", ["hook.py"])
        monkeypatch.setattr(sys, "stdin", __import__("io").StringIO(payload))
        module.main()                     # must not raise: the agent would show a hook error
    assert jobs(sp) == []


def test_machine_without_a_speaker_drops_instead_of_filling_the_spool(sp, monkeypatch):
    monkeypatch.setattr(sp.routing, "settings", {"local_speaker": False})
    assert sp.enqueue("Nobody would play this.") is None
    assert jobs(sp) == []


def test_detached_helpers_get_no_console_and_no_pipes(sp):
    sp.detach(["x"], EXTRA="1")
    (args, kwargs), = sp.spawned
    assert kwargs["env"]["EXTRA"] == "1" and kwargs["stdout"] == sp.subprocess.DEVNULL
    if sys.platform == "win32":
        assert kwargs["creationflags"] & sp.subprocess.CREATE_NO_WINDOW
    else:
        assert kwargs["start_new_session"] is True


def test_off_skips_summary_worker(sp, tmp_path, monkeypatch):
    monkeypatch.setattr(sp.routing, "settings", {"summary": "off"})
    sp._spawn_summarizer("reply", "Opening", "remainder " * 100)
    sp.summarize(write_payload(sp, tmp_path))
    assert not sp.spawned and not jobs(sp)


def test_local_summary_request(sp, tmp_path, monkeypatch):
    import io
    monkeypatch.setattr(sp.routing, "settings", dict(summary="local", summary_model="local-test",
                                                     summary_url="http://localhost:8080/v1/"))
    def endpoint(url, *, timeout, data):
        assert url == "http://127.0.0.1:8080/v1/chat/completions"
        body = json.loads(data)
        assert body["model"] == "local-test" and body["messages"][0]["role"] == "system"
        return io.BytesIO(b'{"choices":[{"message":{"content":"Local result."}}]}')
    monkeypatch.setattr(sp.summary_backend, "local_request", endpoint)
    sp.summarize(write_payload(sp, tmp_path))
    assert jobs(sp)[0][1]["text"] == "Local result."


def test_summarizer_sends_utf8_whatever_the_code_page(sp, tmp_path, monkeypatch):
    """cp1252 cannot encode an arrow: 6 of 15 laptop summaries fell back to the extract (2026-11-19)."""
    calls = []
    monkeypatch.setattr(sp.subprocess, "run", fake_run("Summary.", calls=calls))
    sp.summarize(write_payload(sp, tmp_path, rest="moved main 9273bcb → 3c6a614 🎉 " * 40))
    assert calls and calls[0][1]["encoding"] == "utf-8"


def test_codex_session_inside_t3_maps_to_its_thread(sp, tmp_path, monkeypatch):
    """T3 runs Codex as one shared app-server, so its hooks get no T3CODE_THREAD_ID (otherwise
    a voice reply with no name could reach an unroutable duplicate session)."""
    monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)
    make_t3(tmp_path, [("mcp:abc", "Budget app")])
    con = sqlite3.connect(str(tmp_path / "t3" / "userdata" / "statev2.sqlite"))
    con.execute("CREATE TABLE orchestration_v2_projection_provider_threads (thread_id TEXT, payload_json TEXT)")
    con.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?)",
                ("mcp:abc", json.dumps({"nativeThreadRef": {"driver": "codex", "nativeId": "codex-sess-9"}})))
    con.commit()
    con.close()
    assert sp._thread_key({"session_id": "codex-sess-9"}) == ("mcp:abc", True)
    assert sp.ident({"session_id": "codex-sess-9"}, "codex")["title"] == "Budget app"
    assert sp._thread_key({"session_id": "other"}) == ("other", False)


@pytest.mark.parametrize("stream", [False, True])
def test_cjk_summary_keeps_language_of_clean_reply(sp, monkeypatch, stream):
    # Code and markdown targets are Japanese. The spoken reply is Mandarin.
    prose = "已完成检查。请查看结果！" * 55
    reply = f"```\nこれはコードです\n```\n[结果](https://example.org/テスト)。{prose}"
    d = {"session_id": "ab", "message_id": "ab"}
    if stream:
        sp.on_message_display(dict(d, delta=reply))
        sp.on_message_display(dict(d, final=True))
    else:
        sp._speak_final(dict(d, last_assistant_message=reply))
    (_, head), = jobs(sp)
    assert head["language"] == "zh"
    assert head["text"].endswith(("。", "！"))
    assert len(head["text"]) <= sp.language_budget(sp.BUDGET + 80, "zh")
    payload = sp.spawned[0][0][0][-1]
    with open(payload, encoding="utf-8") as f:
        assert json.load(f)["language"] == "zh"
    calls = []
    monkeypatch.setattr(sp.subprocess, "run", fake_run("OK", calls=calls))
    sp.summarize(payload)
    assert jobs(sp)[1][1]["language"] == "zh"
    assert "Mandarin Chinese" in calls[0][1]["input"]


def test_spool_language_uses_config_for_ambiguous_text(sp, monkeypatch):
    monkeypatch.setitem(sp.routing.settings, "language", "es")
    sp.enqueue("123")
    assert jobs(sp)[0][1]["language"] == "es"


def test_stream_can_resolve_language_after_identifier_only_opener(sp):
    event = {"session_id": "ab", "message_id": "ab"}
    sp.on_message_display(dict(event, delta="API "))
    sp.on_message_display(dict(event, delta="准备好了。", final=True))
    assert [job["language"] for _, job in jobs(sp)] == ["en", "zh"]
