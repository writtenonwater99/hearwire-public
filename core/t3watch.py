"""T3 watcher: Bella speaks for T3 agents that have no Hearwire hook (OpenCode, Grok, Gemini...).

Claude and Codex threads already speak through their hooks, so by default the watcher leaves those
provider instances alone: one producer per turn, never double speech (spec: "reserve that provider
instance exclusively for hooks"). Settings in config.local.json:

    "t3_watch": "auto" | "off"                       (default auto)
    "t3_watch_skip": ["claudeAgent", "codex"]        (instances whose hooks speak for them)
    "t3watch_file_watch": true | false               (default true: wake on database file events)

Read-only on T3's database (an alpha app's private file): a query-only connection, short reads,
PRAGMA data_version to notice commits, and no triggers or writes. Commits are noticed by a change
event on the database folder (and its -wal file) where the platform supports it; the 30 s full look
stays as the safety net, and a filesystem without events falls back to the 0.5 s / 2 s poll. On first run it records where
every thread is and stays silent about history; after a restart it only catches up on replies that
finished in the last minute. Each run is claimed once (state file) before it is spoken.
"""
from contextlib import ExitStack
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hook"))
import quiet  # noqa: E402
from t3_text import clean  # noqa: E402

OPEN = ("queued", "preparing", "starting", "running", "waiting")
HOOKED = ("claudeAgent", "codex")
STATE = Path(os.environ.get("HEARWIRE_T3WATCH_STATE") or Path.home() / ".hearwire" / "t3watch.json")
CATCH_UP_S = 60          # after a restart, only replies this fresh are spoken
SETTLE_S = 30            # a completed run whose final text has not landed yet is rechecked this long
CLAIM_DAYS = 7
MAX_CHECKPOINTS = 4096
ACTIVE_S, IDLE_S, DOWN_S = 0.5, 2.0, 10.0
FULL_EVERY_S = 30        # a full look even when data_version says nothing changed
EVENT_GAP_S = 0.2        # streaming replies write constantly: at most one look per gap on events
STOP_SLICE_S = 1.0       # with a caller's stop event, idle waits are sliced so stop is noticed
PAGE = 50


def t3_db():
    return Path(quiet._db())


def _when(stamp):
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _outcome(result):
    """The speak callback's report for the log: speak.py's outcome word (talkback.speak_reply),
    "failed" when it could not run, "unknown" from a callback that reports nothing."""
    if isinstance(result, str) and 0 < len(result) <= 80 and not any(c.isspace() for c in result):
        return result
    return "failed" if result is False else "unknown"


class Watcher:
    def __init__(self, speak, db=None, state=None, skip=HOOKED, clock=time.time, log=lambda m: None,
                 quiet_agents=True, file_watch=True):
        self.quiet_agents = quiet_agents
        self.file_watch = file_watch is True
        self.speak, self.db, self.path = speak, Path(db or t3_db()), Path(state or STATE)
        self.skip, self.clock, self.log = set(skip), clock, log
        self.started = clock()
        self.con, self.version, self.last_full = None, None, 0.0
        self.digest_swept = self.started - quiet.DIGEST_SWEEP
        self.pending = {}            # thread -> first time we saw it unsettled
        self.threads = {}            # thread -> (title, is_child)
        self.state = self._load()
        # Omitted checkpoints were current at the previous snapshot. Keep their old
        # history silent while rebuilding the in-memory ordinals after restart.
        self.overflow_cutoff = self.state.get("overflow_cutoff", 0)
        self.restored = set(self.state["done"])
        if max(len(self.state["done"]), len(self.state["claims"])) > MAX_CHECKPOINTS:
            self._save()

    # -- state -------------------------------------------------------------------------------
    def _load(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("done"), dict):
                data.setdefault("claims", {})
                return data
        except (OSError, ValueError):
            pass
        return dict(seeded=False, done={}, claims={})

    def _save(self):
        cutoff = self.clock() - CLAIM_DAYS * 86400
        recent = [(k, v) for k, v in self.state["claims"].items() if v >= cutoff]
        self.state["claims"] = dict(recent[-MAX_CHECKPOINTS:])
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        snapshot = self.state.copy()
        done = self.state["done"]
        if len(done) > MAX_CHECKPOINTS:
            snapshot["done"] = dict(list(done.items())[-MAX_CHECKPOINTS:])
            snapshot["overflow_cutoff"] = self.last_full or self.started
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent,
                                             prefix=self.path.name + ".", suffix=".tmp", delete=False) as f:
                tmp = Path(f.name)
                json.dump(snapshot, f)
            os.replace(tmp, self.path)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)

    # -- database ----------------------------------------------------------------------------
    def connect(self):
        uri = "file:" + str(self.db).replace("\\", "/").replace("%", "%25").replace("?", "%3f").replace("#", "%23")
        con = sqlite3.connect(uri + "?mode=ro", uri=True, timeout=0.1, check_same_thread=False)
        con.execute("PRAGMA query_only = 1")
        con.execute("SELECT 1 FROM orchestration_v2_projection_runs LIMIT 1")   # schema check
        con.execute("SELECT 1 FROM orchestration_v2_projection_messages LIMIT 1")
        self.con = con

    def _thread(self, tid):
        if tid not in self.threads:
            row = self.con.execute("SELECT title, payload_json FROM orchestration_v2_projection_threads "
                                   "WHERE thread_id = ?", (tid,)).fetchone()
            title, child = "", False
            if row:
                title = clean(row[0], 120)
                try:
                    lineage = (json.loads(row[1]) or {}).get("lineage") or {}
                    child = bool(lineage.get("parentThreadId"))
                except (ValueError, AttributeError):
                    pass
            self.threads[tid] = (title, child)
        return self.threads[tid]

    def final_text(self, run_id):
        """The run's last assistant message, or None while any part of it is still streaming."""
        rows = self.con.execute("SELECT streaming, payload_json FROM orchestration_v2_projection_messages "
                                "WHERE run_id = ? AND role = 'assistant' ORDER BY created_at, message_id",
                                (run_id,)).fetchall()
        if not rows or any(streaming for streaming, _ in rows):
            return None
        try:
            return clean(json.loads(rows[-1][1]).get("text"), 16384, multiline=True).strip() or None
        except (ValueError, AttributeError):
            return None

    # -- one cycle ---------------------------------------------------------------------------
    def seed(self):
        done = {tid: top for tid, top in self.con.execute(
            "SELECT thread_id, max(ordinal) FROM orchestration_v2_projection_runs GROUP BY thread_id")}
        for tid, first_open in self.con.execute(
                "SELECT thread_id, min(ordinal) FROM orchestration_v2_projection_runs "
                f"WHERE status IN ({','.join('?' * len(OPEN))}) GROUP BY thread_id", OPEN):
            done[tid] = first_open - 1          # a run already under way when we start is still spoken
        self.state.update(seeded=True, done=done)
        self._save()
        self.log(f"t3watch: seeded {len(done)} thread(s); history stays silent")

    def poll(self):
        """One look. True while some run is unsettled (poll fast)."""
        now = self.clock()
        version = self.con.execute("PRAGMA data_version").fetchone()[0]
        if version == self.version and not self.pending and now - self.last_full < FULL_EVERY_S:
            return False
        self.version, self.last_full = version, now
        if not self.state.get("seeded"):
            self.seed()
            return False
        done, changed = self.state["done"], False
        tops = self.con.execute("SELECT thread_id, max(ordinal) FROM orchestration_v2_projection_runs "
                                "GROUP BY thread_id").fetchall()
        for tid, top in tops:
            if top > done.get(tid, 0) or tid in self.pending:
                changed |= self.scan(tid, now)
        if changed:
            self._save()
        return bool(self.pending)

    def scan(self, tid, now):
        done = self.state["done"]
        runs = self.con.execute(
            "SELECT run_id, ordinal, status, coalesce(provider_instance_id, provider), completed_at "
            "FROM orchestration_v2_projection_runs WHERE thread_id = ? AND ordinal > ? ORDER BY ordinal LIMIT ?",
            (tid, done.get(tid, 0), PAGE)).fetchall()
        changed = False
        for run_id, ordinal, status, instance, completed in runs:
            if status in OPEN:
                if instance not in self.skip:     # a hooked agent's run needs no fast polling
                    self.pending.setdefault(tid, now)
                return changed
            if status == "completed" and run_id not in self.state["claims"]:
                title, child = self._thread(tid)
                stamp = _when(completed)
                quiet_run = quiet.silent(tid, self.quiet_agents, self.con, run_id)
                quiet_run |= child and quiet.listen_mode(tid) != "on"
                if (stamp >= self.started - CATCH_UP_S
                        and (tid in self.restored or stamp > self.overflow_cutoff)
                        and (instance not in self.skip or quiet_run)):
                    text = self.final_text(run_id)
                    if text is None and now - self.pending.setdefault(tid, now) < SETTLE_S:
                        return changed            # completion landed before its text: look again soon
                    if text and quiet_run:
                        quiet.record_quiet(tid, title, now=stamp)
                        self.log(f"t3watch: quiet {instance} {tid[:8]} run {ordinal}")
                    elif text:
                        self.state["claims"][run_id] = now
                        self._save()              # claimed before spoken: at most once, even on a crash
                        outcome = _outcome(self.speak(dict(thread=tid, title=title, text=text, source=instance)))
                        self.log(f"t3watch: {outcome} {instance} {tid[:8]} run {ordinal} ({len(text)} chars)")
            done.pop(tid, None)  # checkpoints for recently advanced threads persist first
            done[tid] = ordinal
            self.pending.pop(tid, None)
            changed = True
        if len(runs) == PAGE:
            self.pending.setdefault(tid, now)     # more pages: continue next cycle
        return changed

    # -- waiting ---------------------------------------------------------------------------------
    def _watch_paths(self):
        """The database folder (catches -wal creation and writes on inotify and Windows) plus the
        files themselves for kqueue, which reports a folder only when an entry is added or removed."""
        files = [self.db] + [p for p in (Path(str(self.db) + "-wal"),) if p.exists()]
        return tuple(files) if sys.platform == "win32" else (self.db.parent, *files)

    def _open_watch(self, lifetime):
        if not self.file_watch:
            return None, ()
        from file_wake import open_watch

        paths = self._watch_paths()
        try:
            wait = open_watch(paths, lifetime, files=True)
        except Exception:   # an odd path or platform must never stop the poll fallback
            wait = None
        return wait, paths

    def run(self, stop=None):
        caller_stop = stop is not None
        stop = stop or threading.Event()
        with ExitStack() as lifetime:
            watch, watched = self._open_watch(lifetime)
            if self.file_watch:
                self.log("t3watch: " + ("waking on database file events" if watch else "file events unavailable; polling"))
            last_look = 0.0
            while not stop.is_set():
                now = self.clock()
                if now - self.digest_swept >= quiet.DIGEST_SWEEP:
                    quiet.prune_digest(now=now)
                    self.digest_swept = now
                try:
                    if self.con is None:
                        self.connect()
                        self.version = None
                    wait = ACTIVE_S if self.poll() else IDLE_S
                except sqlite3.Error as exc:
                    self.log(f"t3watch: {exc}; retrying")
                    try:
                        self.con and self.con.close()
                    except sqlite3.Error:
                        pass
                    self.con, wait = None, DOWN_S
                last_look = time.monotonic()
                if watch is None or self.con is None:
                    stop.wait(wait)
                    continue
                if self._watch_paths() != watched:     # the -wal file came or went: watch the new set
                    lifetime.close()
                    watch, watched = self._open_watch(lifetime)
                    if watch is None:
                        continue
                # Unsettled runs keep the short wait (more pages, text not landed yet); otherwise sleep
                # until the database changes, with the 30 s full look as the safety net.
                timeout = wait if wait == ACTIVE_S else FULL_EVERY_S
                if caller_stop:
                    timeout = min(timeout, STOP_SLICE_S)
                try:
                    watch(timeout)
                except OSError:
                    watch = None
                    continue
                gap = EVENT_GAP_S - (time.monotonic() - last_look)
                if gap > 0:
                    stop.wait(gap)


def start(settings, speak, log=lambda m: None):
    """Run the watcher in a daemon thread when T3 is on this machine and it is not switched off."""
    if settings.get("t3_watch", "auto") == "off" or not t3_db().is_file():
        return None
    skip = settings.get("t3_watch_skip")
    watcher = Watcher(speak, skip=skip if isinstance(skip, list) else HOOKED, log=log,
                      quiet_agents=settings.get("quiet_agent_threads", True) is not False,
                      file_watch=settings.get("t3watch_file_watch", True) is not False)
    threading.Thread(target=watcher.run, name="t3watch", daemon=True).start()
    log(f"t3watch: watching T3 (hooks cover {', '.join(sorted(watcher.skip)) or 'nothing'})")
    return watcher
