"""Agent hooks return when their local SQLite stores are busy."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

import pytest

from hook import db_budget
from hook.inbox_hook import records

from suite_support import WAIT_TIMEOUT


@pytest.mark.parametrize("locked", ["t3", "inbox"])
def test_stop_spools_while_database_is_locked(tmp_path, locked):
    home = tmp_path / "home"
    config = tmp_path / "settings.json"
    config.write_text("{}", encoding="utf8")
    env = {key: val for key, val in os.environ.items()
           if not key.startswith(("HEARWIRE_", "T3CODE_"))}
    env.update(HOME=str(home), USERPROFILE=str(home), HEARWIRE_DIR=str(tmp_path),
               HEARWIRE_CONFIG=str(config), T3CODE_HOME=str(home / "t3"))
    heartbeat = tmp_path / "heartbeat"
    heartbeat.touch()
    os.utime(heartbeat, (time.time() + WAIT_TIMEOUT,) * 2)
    state = home / ".hearwire/tts-state"
    state.mkdir(parents=True)
    (home / ".hearwire/.sessions-sweep").touch()
    db_path = (Path(env["T3CODE_HOME"]) / "userdata/statev2.sqlite" if locked == "t3"
               else state / "inbox-terminal.sqlite")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    script = Path(__file__).resolve().parents[1] / "hook/codex.py"
    event = dict(hook_event_name="Stop", session_id="perf-session",
                 last_assistant_message="All \x1b[31mchecks\u202e passed.\x1b[0m",
                 model="co\u202edex\x1b[0m")
    with closing(sqlite3.connect(db_path)) as holder:
        holder.execute("BEGIN EXCLUSIVE")
        proc = subprocess.run([sys.executable, "-B", str(script)], env=env,
                              input=json.dumps(event).encode(), capture_output=True, timeout=WAIT_TIMEOUT)
        assert (proc.returncode, proc.stdout, proc.stderr) == (0, b"", b"")
        job, = (tmp_path / "spool").glob("*.json")
        assert json.loads(job.read_text())["text"] == "All checks passed."
        if locked == "t3":
            assert (tmp_path / "hearwire-hook.log").read_text().count("database busy") == 1
    row, = records(state)
    assert (row["phase"], row["model"]) == ("finished", "codex")


def test_database_budget_retries_busy_and_interrupts_at_shared_deadline(tmp_path, monkeypatch):
    from types import SimpleNamespace

    path = tmp_path / "locked.sqlite"
    uri = path.as_uri() + "?mode=ro"
    clock = SimpleNamespace(now=10.0)
    def advance(seconds):
        clock.now += seconds
    timing = SimpleNamespace(perf_counter=lambda: clock.now, sleep=advance)
    monkeypatch.setattr(db_budget, "time", timing)
    messages = []
    with closing(sqlite3.connect(path)) as holder:
        holder.execute("CREATE TABLE rows (value INTEGER)")
        holder.execute("INSERT INTO rows VALUES (42)")
        holder.commit()
        holder.execute("BEGIN EXCLUSIVE")
        with db_budget.event(messages.append), closing(db_budget.connect(uri)) as reader:
            def unlock(seconds):
                advance(seconds)
                holder.rollback()
            timing.sleep = unlock
            assert reader.execute("SELECT * FROM rows").fetchall() == [(42,)]
            assert clock.now > 10 and not db_budget.blocked()
        timing.sleep = advance
        holder.execute("BEGIN EXCLUSIVE")
        start = clock.now
        with db_budget.event(messages.append), closing(db_budget.connect(uri)) as reader:
            with pytest.raises(sqlite3.OperationalError):
                reader.execute("SELECT * FROM rows").fetchall()
            assert 0 < clock.now - start <= .05
            assert db_budget.blocked()
        holder.rollback()
    with db_budget.event(messages.append), closing(db_budget.connect(uri)) as reader:
        def expire_during_query():
            timing.perf_counter = lambda: clock.now + .051
            return clock.now
        timing.perf_counter = expire_during_query
        with pytest.raises(sqlite3.OperationalError) as error:
            reader.execute("WITH RECURSIVE n(x) AS (VALUES(0) UNION ALL SELECT x+1 FROM n WHERE x<1000) "
                           "SELECT sum(x) FROM n").fetchall()
        assert error.value.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT
        with pytest.raises(sqlite3.OperationalError, match="budget exceeded"):
            db_budget.connect(uri)
    assert messages == ["hook database busy or time budget exceeded"] * 2
