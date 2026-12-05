import json
import sqlite3

import t3watch

NOW = 1_800_000_000.0


def iso(t):
    import datetime
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).isoformat().replace("+00:00", "Z")


class T3:
    """A miniature T3 state DB with just the columns the watcher reads."""

    def __init__(self, path):
        self.path = path
        con = self.con = sqlite3.connect(str(path))
        con.execute("CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT PRIMARY KEY, title TEXT, payload_json TEXT)")
        con.execute("CREATE TABLE orchestration_v2_projection_runs (run_id TEXT PRIMARY KEY, thread_id TEXT, ordinal INTEGER, "
                    "provider TEXT, provider_instance_id TEXT, status TEXT, completed_at TEXT)")
        con.execute("CREATE TABLE orchestration_v2_projection_messages (message_id TEXT PRIMARY KEY, thread_id TEXT, run_id TEXT, "
                    "role TEXT, streaming INTEGER, created_at TEXT, payload_json TEXT)")
        con.commit()

    def thread(self, tid, title="Fix the build", parent=None):
        lineage = {"parentThreadId": parent} if parent else {}
        self.con.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?)",
                         (tid, title, json.dumps({"lineage": lineage})))
        self.con.commit()

    def run(self, tid, n, instance="opencode", status="completed", at=NOW, text="Done.", streaming=0):
        rid = f"run:{tid}:{n}"
        self.con.execute("INSERT OR REPLACE INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,?,?)",
                         (rid, tid, n, instance, instance, status, iso(at) if status == "completed" else None))
        if text is not None:
            for i, part in enumerate(["Looking at it now.", text]):
                self.con.execute("INSERT OR REPLACE INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?,?)",
                                 (f"{rid}:m{i}", tid, rid, "assistant", streaming if i else 0, iso(at - 5 + i),
                                  json.dumps({"text": part})))
        self.con.commit()
        return rid


def watcher(tmp_path, spoken, clock=lambda: NOW):
    return t3watch.Watcher(spoken.append, db=tmp_path / "state.sqlite", state=tmp_path / "w.json", clock=clock)


def cycle(w):
    if w.con is None:
        w.connect()
    w.version = None       # data_version only moves for commits by other connections; force a look
    return w.poll()


def test_history_is_silent_then_each_new_reply_is_spoken_once(tmp_path):
    db, spoken = T3(tmp_path / "state.sqlite"), []
    db.thread("t1")
    db.run("t1", 1, text="Old news.")
    w = watcher(tmp_path, spoken)
    cycle(w)                                     # first look seeds; history stays silent
    cycle(w)
    assert spoken == []
    db.run("t1", 2, status="running", text=None)
    assert cycle(w) is True                      # a run under way: poll fast
    db.run("t1", 2, text="The build is green.")
    cycle(w)
    cycle(w)
    assert spoken == [dict(thread="t1", title="Fix the build", text="The build is green.", source="opencode")]
    again = watcher(tmp_path, spoken)            # a restart does not speak it twice
    cycle(again)
    assert len(spoken) == 1


def test_hooked_agents_and_child_threads_are_left_to_their_hooks(tmp_path):
    db, spoken = T3(tmp_path / "state.sqlite"), []
    db.thread("t1")
    db.thread("kid", parent="t1")
    w = watcher(tmp_path, spoken)
    cycle(w)
    db.run("t1", 1, instance="claudeAgent")
    db.run("t1", 2, instance="codex")
    db.run("kid", 1, instance="grok")
    db.run("t1", 3, status="failed")
    db.run("t1", 4, instance="grok", text="Grok here.")
    cycle(w)
    assert [s["text"] for s in spoken] == ["Grok here."]


def test_a_final_message_still_streaming_waits_then_is_spoken(tmp_path):
    db, spoken = T3(tmp_path / "state.sqlite"), []
    db.thread("t1")
    now = [NOW]
    w = watcher(tmp_path, spoken, clock=lambda: now[0])
    cycle(w)
    db.run("t1", 1, text="Half", streaming=1)
    assert cycle(w) is True and spoken == []
    db.run("t1", 1, text="Whole answer.")
    cycle(w)
    assert [s["text"] for s in spoken] == ["Whole answer."]


def test_a_reply_whose_text_never_lands_is_given_up_after_a_while(tmp_path):
    db, spoken = T3(tmp_path / "state.sqlite"), []
    db.thread("t1")
    now = [NOW]
    w = watcher(tmp_path, spoken, clock=lambda: now[0])
    cycle(w)
    db.run("t1", 1, text=None)
    assert cycle(w) is True
    now[0] += t3watch.SETTLE_S + 1
    assert cycle(w) is False and spoken == []
    db.run("t1", 2, text="Next one.", at=now[0])
    cycle(w)
    assert [s["text"] for s in spoken] == ["Next one."]


def test_after_downtime_only_the_last_minute_is_caught_up(tmp_path):
    db, spoken = T3(tmp_path / "state.sqlite"), []
    db.thread("t1")
    cycle(watcher(tmp_path, spoken))                         # seeded earlier, then the watcher stopped
    db.run("t1", 1, at=NOW - 3600, text="An hour ago.")
    db.run("t1", 2, at=NOW - 20, text="Just now.")
    cycle(watcher(tmp_path, spoken))
    assert [s["text"] for s in spoken] == ["Just now."]


def test_a_run_already_under_way_at_first_start_is_still_spoken(tmp_path):
    db, spoken = T3(tmp_path / "state.sqlite"), []
    db.thread("t1")
    db.run("t1", 1, text="Old.")
    db.run("t1", 2, status="running", text=None)
    w = watcher(tmp_path, spoken)
    cycle(w)
    db.run("t1", 2, text="Finished while we watched.")
    cycle(w)
    assert [s["text"] for s in spoken] == ["Finished while we watched."]


def test_off_switch_and_missing_t3(tmp_path, monkeypatch):
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path / "none"))
    assert t3watch.start({}, print) is None
    T3(tmp_path / "userdata.sqlite")
    assert t3watch.start({"t3_watch": "off"}, print) is None


def test_log_names_the_real_outcome_instead_of_spoke(tmp_path):
    db, lines = T3(tmp_path / "state.sqlite"), []
    db.thread("t1")
    results = iter(["silent:relay-outdated", "local", False, None])
    w = t3watch.Watcher(lambda reply: next(results), db=tmp_path / "state.sqlite", state=tmp_path / "w.json",
                        clock=lambda: NOW, log=lines.append)
    cycle(w)
    for n, text in enumerate(["Refused here.", "Played here.", "Never ran.", "Old callback."], start=1):
        db.run("t1", n, text=text)
        cycle(w)
    spoken = [line for line in lines if " run " in line]
    assert spoken == ["t3watch: silent:relay-outdated opencode t1 run 1 (13 chars)",
                      "t3watch: local opencode t1 run 2 (12 chars)",
                      "t3watch: failed opencode t1 run 3 (10 chars)",
                      "t3watch: unknown opencode t1 run 4 (13 chars)"]
    assert not any("spoke" in line for line in lines)
