"""Read-only discovery of T3 inbox metadata. Keep a Reader across polls for data_version."""
import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from threading import Lock
import time

import hub_store as store
from inbox import delegated_reference, revision_key
from t3watch import OPEN, t3_db
from t3_text import clean

LIMIT = 200
AGE = 30 * 86400
# Seconds a fresh prompt waits for real commentary or thinking before the prompt confirmation speaks.
# Was 4.5 (12-01); 2.5 since 12-07. Override: env HEARWIRE_PROMPT_FALLBACK_DELAY_S or the
# config.local.json key prompt_fallback_delay_s.
PROMPT_FALLBACK_DELAY_S = 2.5
PROMPT_FALLBACK_DELAY_ENV = "HEARWIRE_PROMPT_FALLBACK_DELAY_S"
PROMPT_FALLBACK_WINDOW_S = 25.0
IDENTITY_BUDGET_S = .1
IDENTITY_STEPS = 1000   # SQLite VM steps between budget checks
IDENTITY_TRIES = 2


def prompt_fallback_delay(settings=None, env=None):
    """The prompt-confirmation grace in seconds: env, then config, then PROMPT_FALLBACK_DELAY_S.

    Reads the config only through a routing module some caller already loaded (hooks and the relay
    always have), so this core module never loads config.local.json itself. Out-of-range or unreadable
    values fall back to the default."""
    env = os.environ if env is None else env
    candidates = [env.get(PROMPT_FALLBACK_DELAY_ENV)]
    if settings is None:
        loaded = sys.modules.get("routing") or sys.modules.get("hook.routing")
        settings = getattr(loaded, "settings", None)
    if isinstance(settings, dict):
        candidates.append(settings.get("prompt_fallback_delay_s"))
    for raw in candidates:
        if raw is None or raw == "" or isinstance(raw, bool):
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if 0 <= value <= 15:
            return value
    return PROMPT_FALLBACK_DELAY_S
RUN_STATUSES = ("queued", "preparing", "starting", "running", "waiting", "completed", "failed",
                "interrupted", "cancelled", "rolled_back")
LINEAGES = ("subagent", "side_chat", "workflow_step", "delegated")
HIDDEN_LINEAGES = ("subagent", "side_chat", "workflow_step")
ERROR_CLASS = re.compile(r"[a-z][a-z0-9_]{0,39}")
# Literal statuses match T3's partial recovery index predicate.
_OPEN = ", ".join(repr(status) for status in OPEN)
# Subagents, side chats and workflow steps live inside their parent's view, never in thread
# lists (T3 isListedThreadLineage, orchestrationV2.ts).
_PARENT = """COALESCE(
           CASE WHEN json_extract(t.payload_json, '$.lineage.relationshipToParent') = 'subagent'
                  OR json_extract(t.payload_json, '$.lineage.sideChat') = 1
                  OR json_extract(t.payload_json, '$.lineage.workflowStep') = 1
                THEN json_extract(t.payload_json, '$.lineage.parentThreadId') END,
           json_extract(t.payload_json, '$.delegatedFrom.threadId'),
           json_extract(t.payload_json, '$.workflowRun.runId'))"""
_AGENT_CREATED = """(
           json_extract(t.payload_json, '$.createdBy') = 'agent'
           OR json_extract(t.payload_json, '$.creationSource') IN ('mcp', 'provider', 'server')
           OR json_extract(t.payload_json, '$.lineage.relationshipToParent') = 'subagent'
           OR json_extract(t.payload_json, '$.lineage.sideChat') = 1
           OR json_extract(t.payload_json, '$.lineage.workflowStep') = 1
           OR json_type(t.payload_json, '$.delegatedFrom') = 'object'
           OR json_type(t.payload_json, '$.workflowRun') = 'object')"""
_LINEAGE = """CASE
           WHEN json_extract(t.payload_json, '$.lineage.relationshipToParent') = 'subagent' THEN 'subagent'
           WHEN json_extract(t.payload_json, '$.lineage.sideChat') = 1 THEN 'side_chat'
           WHEN json_extract(t.payload_json, '$.lineage.workflowStep') = 1 THEN 'workflow_step'
           WHEN json_type(t.payload_json, '$.delegatedFrom') = 'object' THEN 'delegated' END"""
# T3 ProjectionStore pendingRuntimeRequestSummary: a request answered by a later message
# (responseCapability "message") does not block the run. auth_refresh is never the user's.
_BLOCKING = """(CASE WHEN json_valid({q}.payload_json)
            THEN coalesce(json_extract({q}.payload_json, '$.responseCapability.type'), '') != 'message'
            ELSE 1 END)"""
# blockedOnThreadWait (orchestrationV2PendingBackgroundWork.ts): the running run's only live
# execution items are waits on other threads.
_WAIT_ITEM = """(i.type = 'dynamic_tool' AND (
            json_extract(i.payload_json, '$.toolName') GLOB '*t3_thread_wait'
            OR (json_extract(i.payload_json, '$.toolName') GLOB '*delegate_task'
                AND json_extract(i.payload_json, '$.input.mode') = 'wait')))"""
_BLOCKED = f"""CASE WHEN r.status = 'running' THEN (
       EXISTS (SELECT 1 FROM orchestration_v2_projection_turn_items i
               WHERE i.run_id = r.run_id AND i.status IN ('running', 'waiting') AND {_WAIT_ITEM})
       AND NOT EXISTS (SELECT 1 FROM orchestration_v2_projection_turn_items i
               WHERE i.run_id = r.run_id AND i.status IN ('running', 'waiting')
                 AND i.type IN ('command_execution', 'dynamic_tool', 'subagent', 'file_change',
                                'file_search', 'web_search', 'compaction')
                 AND NOT COALESCE(i.type = 'subagent' AND json_extract(i.payload_json, '$.origin') = 'app_owned', 0)
                 AND NOT COALESCE({_WAIT_ITEM}, 0))) END"""
_FAILURE = """CASE WHEN r.status = 'failed' THEN (
       SELECT json_extract(i.payload_json, '$.failure.{field}') FROM orchestration_v2_projection_turn_items i
       WHERE i.run_id = r.run_id AND i.type = 'error' AND json_valid(i.payload_json)
       ORDER BY i.ordinal DESC LIMIT 1) END"""
_QUERY = f"""
WITH active(thread_id, priority) AS (
    SELECT DISTINCT thread_id, 2 FROM orchestration_v2_projection_runs WHERE status IN ({_OPEN})
    UNION ALL
    SELECT DISTINCT thread_id, 3 FROM orchestration_v2_projection_runtime_requests WHERE status = 'pending'{{req_filter}}
), recent AS (
    SELECT thread_id, updated_at FROM orchestration_v2_projection_threads
    WHERE deleted_at IS NULL AND archived_at IS NULL AND updated_at >= :since
    ORDER BY updated_at DESC, thread_id DESC LIMIT {LIMIT}
), recent_user AS (
    SELECT thread_id, updated_at FROM orchestration_v2_projection_threads
    WHERE deleted_at IS NULL AND archived_at IS NULL AND updated_at >= :since
      AND json_valid(payload_json) AND json_extract(payload_json, '$.createdBy') = 'user'
    ORDER BY updated_at DESC, thread_id DESC LIMIT 100
), eligible(thread_id, updated_at, priority) AS (
    SELECT thread_id, updated_at, 0 FROM recent
    UNION ALL
    SELECT thread_id, updated_at, 1 FROM recent_user
    UNION ALL
    SELECT t.thread_id, t.updated_at, a.priority FROM active a
    JOIN orchestration_v2_projection_threads t ON t.thread_id = a.thread_id
    WHERE t.deleted_at IS NULL AND t.archived_at IS NULL
), candidates AS (
    SELECT thread_id FROM eligible GROUP BY thread_id, updated_at
    ORDER BY max(priority) DESC, updated_at DESC, thread_id DESC LIMIT {LIMIT}
)
SELECT t.thread_id, t.title, p.title, t.provider_instance_id, t.default_provider,
       t.updated_at, r.run_id, r.status, {{phase_start}}, r.completed_at,
       q.runtime_request_id, q.created_at,
       CASE WHEN json_valid(t.payload_json) THEN json_extract(t.payload_json, '$.modelSelection.model') END,
       CASE WHEN json_valid(t.payload_json) THEN {_PARENT} END,
       CASE WHEN json_valid(t.payload_json) THEN json_extract(t.payload_json, '$.settledOverride') END,
       CASE WHEN json_valid(t.payload_json) THEN json_extract(t.payload_json, '$.snoozedUntil') END,
       CASE WHEN json_valid(t.payload_json) THEN json_extract(t.payload_json, '$.pinnedAt') END,
       CASE WHEN json_valid(t.payload_json) THEN {_AGENT_CREATED} ELSE 0 END,
       {{req_kind}}, {{req_blocking}}, {{req_user_only}},
       CASE WHEN json_valid(t.payload_json) THEN json_extract(t.payload_json, '$.snoozedAt') END,
       CASE WHEN json_valid(t.payload_json) THEN {_LINEAGE} END,
       CASE WHEN json_valid(t.payload_json) THEN json_extract(t.payload_json, '$.creationSource') END,
       {{error_class}}, {{reset_at}}, {{blocked}},
       CASE WHEN json_valid(t.payload_json) THEN json_extract(t.payload_json, '$.delegatedFrom.environmentId') END,
       CASE WHEN json_valid(t.payload_json) THEN json_extract(t.payload_json, '$.delegatedFrom.threadId') END
FROM candidates c JOIN orchestration_v2_projection_threads t ON c.thread_id = t.thread_id
LEFT JOIN projection_projects p ON t.project_id = p.project_id
LEFT JOIN orchestration_v2_projection_runs r ON r.run_id = coalesce(
    (SELECT run_id FROM orchestration_v2_projection_runs
     WHERE thread_id = t.thread_id AND status IN ({_OPEN})
     ORDER BY (status IN ('running','waiting')) DESC, ordinal DESC LIMIT 1),
    (SELECT run_id FROM orchestration_v2_projection_runs
     WHERE thread_id = t.thread_id{{run_skip}} ORDER BY ordinal DESC LIMIT 1))
LEFT JOIN orchestration_v2_projection_runtime_requests q ON q.runtime_request_id = (
    SELECT runtime_request_id FROM orchestration_v2_projection_runtime_requests rq
    WHERE thread_id = t.thread_id AND status = 'pending'{{req_filter}}
    ORDER BY {{req_rank}} DESC, created_at DESC, runtime_request_id DESC LIMIT 1)
"""

# Look only at the latest items on the foreground run. Provider-turn and attempt
# identity exclude nested work and retries. All selected columns are metadata.
_EDIT = """
WITH recent AS (
    SELECT provider_turn_id, provider_thread_id, thread_id, parent_item_id, type, status, updated_at
    FROM orchestration_v2_projection_turn_items WHERE run_id = :run
    ORDER BY ordinal DESC LIMIT 64
), attempt AS (
    SELECT attempt_id, provider_thread_id FROM orchestration_v2_projection_run_attempts
    WHERE run_id = :run AND thread_id = :tid ORDER BY attempt_ordinal DESC LIMIT 1
), current_turn AS (
    SELECT p.provider_turn_id, p.provider_thread_id FROM orchestration_v2_projection_provider_turns p
    JOIN attempt a ON p.run_attempt_id = a.attempt_id AND p.provider_thread_id = a.provider_thread_id
    JOIN orchestration_v2_projection_provider_threads origin
      ON origin.provider_thread_id = p.provider_thread_id AND origin.thread_id = p.thread_id
    WHERE p.thread_id = :tid AND origin.driver IN ('codex','claudeAgent')
    ORDER BY p.ordinal DESC LIMIT 1
)
SELECT i.status, i.updated_at FROM recent i JOIN current_turn t
  ON i.provider_turn_id = t.provider_turn_id AND i.provider_thread_id = t.provider_thread_id
WHERE i.thread_id = :tid AND i.parent_item_id IS NULL AND i.type = 'file_change'
  AND i.status IN ('completed','failed')
ORDER BY i.updated_at DESC LIMIT 1
"""

# Take the first foreground assistant item before filtering on phase. A later
# status message is never a substitute for an unclassified or missing opening.
# Get its words only from the matching public assistant message projection.
_OPENING = """
WITH attempt AS (
    SELECT attempt_id, provider_thread_id FROM orchestration_v2_projection_run_attempts
    WHERE run_id = :run AND thread_id = :tid ORDER BY attempt_ordinal DESC LIMIT 1
), current_turn AS (
    SELECT p.provider_turn_id, p.provider_thread_id FROM orchestration_v2_projection_provider_turns p
    JOIN attempt a ON p.run_attempt_id = a.attempt_id AND p.provider_thread_id = a.provider_thread_id
    JOIN orchestration_v2_projection_provider_threads origin
      ON origin.provider_thread_id = p.provider_thread_id AND origin.thread_id = p.thread_id
    WHERE p.thread_id = :tid ORDER BY p.ordinal DESC LIMIT 1
), first_reply AS (
    SELECT i.thread_id, i.run_id, i.node_id, i.status,
           json_extract(i.payload_json,'$.phase') AS phase,
           json_extract(i.payload_json,'$.streaming') AS streaming,
           json_extract(i.payload_json,'$.messageId') AS message_id
    FROM orchestration_v2_projection_turn_items i JOIN current_turn t
      ON i.provider_turn_id = t.provider_turn_id AND i.provider_thread_id = t.provider_thread_id
    WHERE i.run_id = :run AND i.thread_id = :tid AND i.parent_item_id IS NULL AND i.type = 'assistant_message'
    ORDER BY i.ordinal LIMIT 1
)
SELECT m.created_at, m.streaming, substr(json_extract(m.payload_json,'$.text'),1,513), {completed}
FROM first_reply f JOIN orchestration_v2_projection_messages m ON m.message_id = f.message_id
 AND m.thread_id = f.thread_id AND m.run_id = f.run_id AND m.node_id = f.node_id
WHERE f.phase = 'commentary' AND m.role = 'assistant' AND m.streaming = f.streaming
  AND ((f.status = 'completed' AND m.streaming = 0) OR (f.status = 'running' AND m.streaming = 1))
  AND json_extract(m.payload_json,'$.createdBy') = 'agent'
  AND json_extract(m.payload_json,'$.creationSource') = 'provider'
  AND json_type(m.payload_json,'$.text') = 'text'
"""
# Older projections have no message update stamp; the opening still works without it.
_OPENING_TIMED = _OPENING.format(completed="m.updated_at")
_OPENING = _OPENING.format(completed="NULL")

# Live foreground reasoning block on the current attempt/turn (running or completed).
# Only a short prefix is read in-memory on origin and shaped locally into <=110 chars.
_REASONING = """
WITH attempt AS (
    SELECT attempt_id, provider_thread_id FROM orchestration_v2_projection_run_attempts
    WHERE run_id = :run AND thread_id = :tid ORDER BY attempt_ordinal DESC LIMIT 1
), current_turn AS (
    SELECT p.provider_turn_id, p.provider_thread_id FROM orchestration_v2_projection_provider_turns p
    JOIN attempt a ON p.run_attempt_id = a.attempt_id AND p.provider_thread_id = a.provider_thread_id
    JOIN orchestration_v2_projection_provider_threads origin
      ON origin.provider_thread_id = p.provider_thread_id AND origin.thread_id = p.thread_id
    WHERE p.thread_id = :tid ORDER BY p.ordinal DESC LIMIT 1
)
SELECT coalesce(json_extract(i.payload_json,'$.startedAt'), {updated}),
       i.status,
       json_extract(i.payload_json,'$.streaming'),
       substr(json_extract(i.payload_json,'$.text'), 1, 600),
       {updated}
FROM orchestration_v2_projection_turn_items i JOIN current_turn t
  ON i.provider_turn_id = t.provider_turn_id AND i.provider_thread_id = t.provider_thread_id
WHERE i.run_id = :run AND i.thread_id = :tid AND i.parent_item_id IS NULL
  AND i.type = 'reasoning' AND i.status IN ('running', 'completed')
  AND json_type(i.payload_json,'$.text') = 'text'
ORDER BY i.ordinal LIMIT 1
"""
_REASONING_TIMED = _REASONING.format(updated="i.updated_at")
_REASONING = _REASONING.format(updated="NULL")


def _temporarily_locked(exc):
    code = getattr(exc, "sqlite_errorcode", 0)
    return (code & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or str(exc).lower() in (
        "database is locked", "database table is locked", "database schema is locked", "database is busy")


def _owner_started(con, thread, run):
    """True unless the run was started by automation, a subagent, or a trivial slash command."""
    from hook import quiet

    try:
        return quiet.owner_initiated_turn(con, thread, run)
    except sqlite3.OperationalError as exc:
        if str(exc).lower().startswith(("no such column:", "no such table:", "no such function: json_extract")):
            return True  # an older projection: the opening works as before
        raise  # the caller retries on a later poll if the database could not be read


def _seconds(value):
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (AttributeError, TypeError, ValueError, OverflowError, OSError):
        return 0


def _label(value, fallback=""):
    return " ".join(clean(value, 160).split()) or fallback


def _is_subagent(tid, parent, agent_created, lineage=None):
    if parent or lineage in HIDDEN_LINEAGES:
        return True
    lowered = tid.lower() if isinstance(tid, str) else ""
    if lowered.startswith(("thread:subagent:", "thread:delegated-task:")) or "delegated-task" in lowered or "remote-delegate" in lowered:
        return True
    if not agent_created:
        return False
    from hook import quiet

    return not quiet.is_phone_thread(tid)


def _pending_request(request, kind, blocking, user_only, created):
    """The thread's own pending request, kind preserved (T3: anything but user_input is an approval)."""
    if not request:
        return None
    return dict(kind="user_input" if kind == "user_input" else "approval",
                blocking=blocking is None or bool(blocking), user_only=user_only in (1, True),
                at=_seconds(created) or None)


def _record(row):
    (tid, title, project, instance, provider, updated, run, status, requested, completed,
     request, created, model, parent, settled, snoozed, pinned, agent_created,
     kind, blocking, user_only, snoozed_at, lineage, source, error_class, reset_at, blocked,
     delegated_origin, delegated_thread) = row
    pending = _pending_request(request, kind, blocking, user_only, created)
    if pending and pending["blocking"]:
        # Only a blocking request needs the user; a request answered by a later message
        # (responseCapability "message") leaves the run's own status in charge.
        phase, revision = "needs", f"request:{request}"
    elif status in OPEN:
        phase, revision = "working", f"working:{run}"
    elif status == "completed":
        phase, revision = "finished", f"run:{run}"
    else:
        phase, revision = "idle", f"run:{run}" if run else f"activity:{updated}"
    clean_parent = parent if isinstance(parent, str) and parent != tid else None
    result = dict(thread=tid, title=_label(title), project=_label(project), agent=_label(instance or provider),
                  model=_label(model), parent=clean_parent,
                  at=max(map(_seconds, (updated, requested, completed, created))), phase=phase,
                  revision=revision_key(revision), settled=settled == "settled", snoozed_until=_seconds(snoozed) or None, t3=True)
    if ref := delegated_reference({"delegated_from": dict(origin=delegated_origin, thread=delegated_thread)}):
        result["delegated_from"] = ref
    if phase in ("needs", "working"):
        result["phase_at"] = _seconds(created if phase == "needs" else requested)
    if pinned:
        result["pinned"] = True
    if not clean_parent and _is_subagent(tid, None, agent_created, lineage):
        result["subagent"] = True
    if pending:
        result["pending_request"] = pending
    if isinstance(status, str) and status in RUN_STATUSES:
        result["run_status"] = status
        if status == "failed":
            result["failed_at"] = _seconds(completed) or _seconds(requested) or None
            if isinstance(error_class, str) and ERROR_CLASS.fullmatch(error_class):
                result["error_class"] = error_class
                if error_class == "usage_limit":
                    result["limit_reset_at"] = _seconds(reset_at) or None
    if _seconds(snoozed_at):
        result["snoozed_at"] = _seconds(snoozed_at)
    if lineage in LINEAGES:
        result["lineage"] = lineage
        # Provider-native children cannot receive messages; T3 delegate_task children can.
        if lineage == "subagent" and source == "provider":
            result["native_subagent"] = True
    if blocked and phase == "working":
        result["blocked_on_wait"] = True
    return result


def environment_id(db):
    """Read the local T3 identity that remote delegates carry in delegatedFrom."""
    from t3_media import valid_uuid

    if isinstance(db, Path):
        try:
            with db.with_name("environment-id").open(encoding="ascii") as file:
                identity = file.read(64).strip()
            if valid_uuid(identity):
                return identity
        except (OSError, UnicodeError):
            pass


def _latest_owner_prompt_in_run(con, thread, run_id):
    """Return (message_id, created_ts, prompt_text) for the newest owner prompt on run_id, or None."""
    from hook import quiet

    try:
        if not quiet.owner_initiated_turn(con, thread, run_id, require_evidence=True):
            return None
        run_meta = quiet._run_payload(con, thread, run_id)
        run_delegated = run_meta.get("delegatedCompletion") is not None
        rows = con.execute(
            "SELECT message_id, created_at, substr(json_extract(payload_json,'$.text'), 1, 1600), payload_json "
            "FROM orchestration_v2_projection_messages "
            "WHERE run_id = ? AND thread_id = ? AND role = 'user' "
            "ORDER BY created_at DESC",
            (run_id, thread),
        ).fetchall()
    except sqlite3.OperationalError as exc:
        if str(exc).lower().startswith(("no such column:", "no such table:", "no such function: json_extract")):
            return None
        raise
    for msg_id, created_at, short_text, raw_json in rows:
        msg = quiet._json_obj(raw_json)
        if quiet._message_auto(msg):
            continue
        by, src = msg.get("createdBy"), msg.get("creationSource")
        if by == "user" and src == "server" and run_delegated:
            continue
        txt = short_text if isinstance(short_text, str) else str(msg.get("text") or "")[:1600]
        voice_prefixed = (
            by == "agent"
            and src == "mcp"
            and txt.lstrip().lower().startswith(("[voice] ", "[hearwire] "))
        )
        if by == "user" or quiet._phone_message(msg_id) or voice_prefixed:
            if not quiet.trivial_prompt(txt):
                at = _seconds(created_at)
                if at > 0:
                    return msg_id, at, txt
    return None


def _query_parts(runs, requests, items, known):
    """SQL fragments for the columns this projection has. Older schemas keep working."""
    started = ("started_at" if "started_at" in runs
               else "json_extract(payload_json, '$.startedAt')" if "payload_json" in runs else None)
    has_kind = "kind" in requests
    has_payload = "payload_json" in requests
    has_items = {"run_id", "type", "status", "payload_json", "ordinal"} <= items
    return dict(
        # A queued message cancelled before it ran is not the thread's latest run
        # (T3 announcedRun / latestExecutedRun).
        run_skip=f" AND NOT (status = 'cancelled' AND {started} IS NULL)" if started else "",
        req_filter=" AND kind IS NOT 'auth_refresh'" if has_kind else "",
        req_rank=_BLOCKING.format(q="rq") if has_payload else "1",
        req_kind="q.kind" if has_kind else "NULL",
        req_blocking=_BLOCKING.format(q="q") if has_payload else "NULL",
        req_user_only=("CASE WHEN json_valid(q.payload_json) THEN json_extract(q.payload_json, '$.userOnly') END"
                       if has_payload else "NULL"),
        error_class=_FAILURE.format(field="class") if has_items else "NULL",
        reset_at=_FAILURE.format(field="resetAt") if has_items else "NULL",
        blocked=_BLOCKED if has_items else "NULL",
    )


class Reader:
    def __init__(self, db=None):
        self.db = Path(db or t3_db()).absolute()
        self._con = None
        self._identity = self._version = None
        self._records = []
        self._working_runs = {}
        self._working_prompts = {}
        self._prompt_runs = {}
        self._deferred_prompts = set()
        self._proven = {}
        self._message_updates = False
        self._item_updates = False
        self._phase_start = "r.requested_at"
        self._query_parts = _query_parts(set(), set(), set(), False)
        self.opening_timing = {}
        self._lock = Lock()

    def _reset(self):
        if self._con is not None:
            self._con.close()
        self._con = self._identity = self._version = None
        self._records = []
        self._working_runs = {}
        self._working_prompts = {}
        self._prompt_runs = {}
        self._deferred_prompts = set()
        self._proven = {}
        self._message_updates = False
        self._item_updates = False

    def close(self):
        with self._lock:
            self._reset()

    def _working_observations(self, threads, query, *, owner_check=None, deferred=None):
        """Read foreground observations and qualify their authorship in one lifecycle snapshot."""
        observations = {}
        with self._lock:
            if self._con is None:
                return observations
            try:
                self._con.execute("BEGIN")
                if self._con.execute("PRAGMA data_version").fetchone()[0] != self._version:
                    return observations
                deadline = time.monotonic() + .1
                self._con.set_progress_handler(lambda: time.monotonic() >= deadline, 1000)
                for tid in threads:
                    run = self._working_runs.get(tid)
                    if not run:
                        continue
                    try:
                        row = self._con.execute(query, {"run": run, "tid": tid}).fetchone()
                        owned = row and (owner_check is None or owner_check(self._con, tid, run))
                    except sqlite3.OperationalError as exc:
                        if not _temporarily_locked(exc):
                            raise
                        if deferred is not None:
                            deferred.add(tid)
                        continue
                    if owned:
                        revision = revision_key("working:" + run)
                        prompt = self._working_prompts.get(tid)
                        not_before = 0
                        if owner_check and prompt:
                            # Never compare one prompt against a different run's opening. A follow-up
                            # prompt on this run keeps its qualified revision, and only an opening that
                            # began after it can answer it.
                            if self._prompt_runs.get(tid) != run:
                                continue
                            if prompt[0] != revision:
                                revision, not_before = prompt[0], prompt[1]
                        prompt_text = prompt[2] if prompt and owner_check else ""
                        observations[tid] = (revision, row, prompt_text, not_before)
            except sqlite3.Error:
                return {}  # Older projections still provide lifecycle and ordinary speech.
            finally:
                self._con.set_progress_handler(None, 0)
                self._con.rollback()
        return observations

    def file_edit_milestones(self, threads, now):
        from hook.inbox_hook import MILESTONE_SECONDS

        notes = {}
        for tid, (revision, (status, stamp), _, _) in self._working_observations(threads, _EDIT).items():
            if 0 <= now - (at := _seconds(stamp)) < MILESTONE_SECONDS:
                text = "The file edit is complete." if status == "completed" else "The file edit did not complete."
                notes[tid] = dict(revision=revision, at=at, text=text)
        return notes

    def public_openings(self, threads, now, *, prompt_fallback_delay_s=None):
        """Prefer public commentary when available; else live reasoning; else delayed prompt confirmation."""
        from speakability import opening_sentence
        from spoken_script import ensure_prompt_llm_warm, shape_dynamic_prompt_plan
        from thinking_opening import shape_thinking_confirmation

        ensure_prompt_llm_warm()
        fallback_delay = prompt_fallback_delay() if prompt_fallback_delay_s is None else float(prompt_fallback_delay_s)

        notes = {}
        self.opening_timing = {}
        query = _OPENING_TIMED if self._message_updates else _OPENING
        deferred = self._deferred_prompts.copy()
        threads = [tid for tid in threads if tid not in deferred]
        observed = self._working_observations(threads, query, owner_check=_owner_started, deferred=deferred)
        for tid, (revision, (stamp, streaming, prefix, updated), prompt_text, not_before) in observed.items():
            at = _seconds(stamp)
            if at >= not_before and 0 <= now - at < 12:
                text = opening_sentence(prefix, complete=not streaming and len(prefix) < 513,
                                        clean_markup=True, prompt_text=prompt_text)
                if text:
                    timing = dict(source_started=at)
                    complete = _seconds(updated) if updated and not streaming else 0
                    if complete >= at:
                        timing["source_complete"] = complete
                    notes[tid] = dict(revision=revision, at=at, text=text)
                    self.opening_timing[tid] = timing

        # Priority 2: live foreground reasoning item on the current attempt/turn.
        missing = [tid for tid in threads if tid not in notes and tid not in deferred]
        if missing:
            r_query = _REASONING_TIMED if self._item_updates else _REASONING
            reasoning = self._working_observations(missing, r_query, owner_check=_owner_started, deferred=deferred)
            for tid, (revision, (stamp, status, streaming, prefix, updated), prompt_text, not_before) in reasoning.items():
                at = _seconds(stamp) or _seconds(updated)
                if not at or at < not_before or not 0 <= now - at < 15:
                    continue
                is_streaming = bool(streaming) if streaming is not None else (status == "running")
                elapsed = max(0.0, now - at)
                text = shape_thinking_confirmation(prefix, streaming=is_streaming, elapsed_s=elapsed,
                                                  prompt_text=prompt_text)
                if text:
                    timing = dict(source_started=at)
                    complete = _seconds(updated) if updated and not is_streaming else 0
                    if complete >= at:
                        timing["source_complete"] = complete
                    notes[tid] = dict(revision=revision, at=at, text=text)
                    self.opening_timing[tid] = timing

        # Priority 3: faithful prompt confirmation ONLY after giving real commentary/thinking
        # `fallback_delay` seconds to arrive first, so real model thinking is never pre-empted.
        still_missing = [tid for tid in threads if tid not in notes and tid not in deferred]
        if still_missing:
            with self._lock:
                same_snapshot = False
                if self._con is not None:
                    try:
                        self._con.execute("BEGIN")
                        same_snapshot = self._con.execute("PRAGMA data_version").fetchone()[0] == self._version
                    except sqlite3.Error:
                        same_snapshot = False
                    finally:
                        if self._con.in_transaction:
                            self._con.rollback()
                prompt_entries = (
                    {tid: self._working_prompts[tid] for tid in still_missing if tid in self._working_prompts}
                    if same_snapshot
                    else {}
                )
            for tid, (revision, prompt_at, prompt_text, title) in prompt_entries.items():
                age = now - prompt_at
                if not (fallback_delay <= age < PROMPT_FALLBACK_WINDOW_S):
                    continue
                text = shape_dynamic_prompt_plan(prompt_text, thread_title=title)
                if text:
                    note_at = min(now, prompt_at + max(0.0, fallback_delay))
                    notes[tid] = dict(revision=revision, at=note_at, text=text)
                    self.opening_timing[tid] = dict(source_started=prompt_at, source_complete=note_at)
        return notes

    def _identity_read(self, threads, terminal):
        """Lineage, native IDs and terminal aliases from one projection version, within the read budget.

        Native IDs and aliases are mutable bindings: T3 can attach another provider thread, or
        adopt a session that was standalone. So they always come from the projection as it is
        now, which is never older than the lifecycle snapshot they qualify."""
        query = f"""
            SELECT t.thread_id, json_extract(t.payload_json, '$.createdBy'),
                   json_extract(t.payload_json, '$.creationSource'),
                   COALESCE(json_extract(t.payload_json, '$.lineage.parentThreadId'),
                            json_extract(t.payload_json, '$.delegatedFrom.threadId'),
                            json_extract(t.payload_json, '$.workflowRun.runId')),
                   json_extract(n.payload_json, '$.nativeThreadRef.nativeId')
              FROM orchestration_v2_projection_threads t
              LEFT JOIN orchestration_v2_projection_provider_threads n ON n.thread_id = t.thread_id
             WHERE t.thread_id IN ({",".join("?" for _ in threads)}) LIMIT 1001"""
        native = "json_extract(payload_json, '$.nativeThreadRef.nativeId')"
        aliases = (f"SELECT DISTINCT {native} FROM orchestration_v2_projection_provider_threads "
                   f"WHERE {native} IN ({','.join('?' for _ in terminal)})")
        deadline = time.monotonic() + IDENTITY_BUDGET_S
        self._con.set_progress_handler(lambda: time.monotonic() >= deadline, IDENTITY_STEPS)
        try:
            self._con.execute("BEGIN")
            version = self._con.execute("PRAGMA data_version").fetchone()[0]
            rows = self._con.execute(query, tuple(threads)).fetchall() if threads else []
            owned = {row[0] for row in self._con.execute(aliases, tuple(terminal))} if terminal else set()
            return version, rows, owned
        finally:
            self._con.set_progress_handler(None, 0)
            if self._con.in_transaction:
                self._con.rollback()

    def progress_identities(self, threads, terminal):
        """Prove T3 lineage/mute keys and exclude T3 aliases from standalone progress."""
        unknown = {}, set()
        with self._lock:
            if self._con is None:
                try:
                    self.db.stat()
                except FileNotFoundError:
                    return {}, set(terminal)  # An origin with no T3 installation.
                except OSError:
                    pass
                return unknown
            key = frozenset(threads), frozenset(terminal)
            for attempt in range(IDENTITY_TRIES):
                try:
                    version, rows, owned = self._identity_read(threads, terminal)
                    break
                except sqlite3.OperationalError as exc:
                    # The read budget interrupts a slow read, as while a turn is busy writing. Try
                    # once more. After that, an earlier answer stands only for an unchanged file.
                    if "interrupt" not in str(exc):
                        return unknown
                except sqlite3.Error:
                    return unknown
            else:
                try:
                    self._con.execute("BEGIN")
                    version = self._con.execute("PRAGMA data_version").fetchone()[0]
                except sqlite3.Error:
                    return unknown
                finally:
                    if self._con.in_transaction:
                        self._con.rollback()
                proven = self._proven
                if proven.get("version") == version and proven.get("key") == key:
                    identities = {tid: (human, list(ids)) for tid, (human, ids) in proven["result"].items()}
                    return identities, set(proven["standalone"])
                return unknown
            if len(rows) > 1000:
                return unknown
            result = {}
            from hook import quiet
            for tid, creator, source, parent, native in rows:
                human = not parent and (
                    (creator == "user" and source not in quiet.AGENT_SOURCES)
                    or quiet.is_phone_thread(tid)
                )
                _, ids = result.setdefault(tid, (human, []))
                ids.append(native)
            standalone = set(terminal) - owned
            self._proven = dict(version=version, key=key, standalone=set(standalone),
                                result={tid: (human, list(ids)) for tid, (human, ids) in result.items()})
        return result, standalone

    def poll(self):
        """Return independent lists of records and privacy-safe issue codes."""
        with self._lock:
            try:
                stat = self.db.stat()
                identity = stat.st_dev, stat.st_ino
                if identity != self._identity:
                    self._reset()
                    self._con = sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True,
                                                timeout=0.1, isolation_level=None, check_same_thread=False)
                    self._con.execute("PRAGMA query_only = 1")
                    columns = self._con.execute("PRAGMA table_info(orchestration_v2_projection_messages)")
                    self._message_updates = any(row[1] == "updated_at" for row in columns)
                    columns = self._con.execute("PRAGMA table_info(orchestration_v2_projection_turn_items)")
                    self._item_updates = any(row[1] == "updated_at" for row in columns)
                    columns = {row[1] for row in self._con.execute("PRAGMA table_info(orchestration_v2_projection_runs)")}
                    if "started_at" in columns:
                        self._phase_start = "coalesce(r.started_at, r.requested_at)"
                    elif "payload_json" in columns:
                        self._phase_start = "coalesce(json_extract(r.payload_json, '$.startedAt'), r.requested_at)"
                    else:
                        self._phase_start = "r.requested_at"
                    requests = {row[1] for row in self._con.execute(
                        "PRAGMA table_info(orchestration_v2_projection_runtime_requests)")}
                    items = {row[1] for row in self._con.execute(
                        "PRAGMA table_info(orchestration_v2_projection_turn_items)")}
                    self._query_parts = _query_parts(columns, requests, items, True)
                    self._identity = identity
                version = self._con.execute("PRAGMA data_version").fetchone()[0]
                cutoff = time.time() - AGE
                if version != self._version or self._deferred_prompts:
                    since = datetime.fromtimestamp(cutoff, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
                    # Bound VM work even if an alpha schema loses one of its discovery indexes.
                    deadline = time.monotonic() + 1
                    self._con.set_progress_handler(lambda: time.monotonic() >= deadline, 10000)
                    try:
                        query = _QUERY.format(phase_start=self._phase_start, **self._query_parts)
                        rows = self._con.execute(query, {"since": since}).fetchall()
                        # A non-blocking request leaves its run working; only a blocking one replaces it.
                        self._working_runs = {r[0]: r[6] for r in rows
                                              if r[7] in OPEN and not (r[10] and (r[19] is None or r[19]))}
                        records = sorted(map(_record, rows),
                                         key=lambda r: (r["at"], r["thread"]), reverse=True)
                        working_prompts, prompt_runs = {}, {}
                        deferred_prompts = set()
                        for rec in records:
                            tid = rec["thread"]
                            run_id = self._working_runs.get(tid)
                            if rec["phase"] == "working" and run_id:
                                try:
                                    info = _latest_owner_prompt_in_run(self._con, tid, run_id)
                                except sqlite3.OperationalError as exc:
                                    if not _temporarily_locked(exc):
                                        raise
                                    deferred_prompts.add(tid)
                                    continue
                                if info is not None:
                                    msg_id, msg_at, msg_text = info
                                    base_phase_at = rec.get("phase_at") or 0
                                    if msg_at > base_phase_at + 1.0:
                                        rec["phase_at"] = msg_at
                                        rec["revision"] = revision_key(f"working:{run_id}:{msg_id}")
                                    prompt_stamp = max(base_phase_at, msg_at)
                                    working_prompts[tid] = (
                                        rec["revision"],
                                        prompt_stamp,
                                        msg_text,
                                        rec.get("title") or rec.get("project") or "",
                                    )
                                    prompt_runs[tid] = run_id
                        self._working_prompts = working_prompts
                        self._prompt_runs = prompt_runs
                        self._deferred_prompts = deferred_prompts
                        self._records = records
                    finally:
                        self._con.set_progress_handler(None, 0)
                    self._version = version
                return [r.copy() for r in self._records
                        if r["phase"] in ("working", "needs") or r["at"] >= cutoff], []
            except FileNotFoundError:
                issue = "missing"
            except (OSError, ValueError, OverflowError):
                issue = "unreadable"
            except sqlite3.Error as exc:
                issue = "schema" if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_ERROR else "unreadable"
            self._reset()
            return [], [issue]


# -- full thread inventory ------------------------------------------------------------
# The Inbox snapshot (200 / 30 days, archived excluded) cannot serve "every thread ever".
# This is a separate, on-demand keyset-paged read of the projection DB. It includes
# settled and archived threads, excludes deleted ones, and pages deterministically on
# (updated_at, thread_id) so a row that moves during traversal cannot duplicate a
# previously returned page. The cursor is opaque to the hub and the client: only this
# module encodes and decodes it.

INVENTORY_MAX = 100
INVENTORY_ARCHIVES = ("active", "archived", "all")
_OPEN_LITERAL = ", ".join(repr(status) for status in OPEN)
_INVENTORY_QUERY = """
SELECT t.thread_id, t.title, p.title, t.provider_instance_id, t.default_provider,
       t.updated_at, t.archived_at,
       CASE WHEN json_valid(t.payload_json) THEN json_extract(t.payload_json, '$.modelSelection.model') END,
       CASE WHEN json_valid(t.payload_json) THEN """ + _PARENT + """ END,
       CASE WHEN json_valid(t.payload_json) THEN json_extract(t.payload_json, '$.settledOverride') END,
       CASE WHEN json_valid(t.payload_json) THEN json_extract(t.payload_json, '$.snoozedUntil') END,
       CASE WHEN json_valid(t.payload_json) THEN json_extract(t.payload_json, '$.pinnedAt') END,
       (SELECT 1 FROM orchestration_v2_projection_runtime_requests q
        WHERE q.thread_id = t.thread_id AND q.status = 'pending'{req_filter} LIMIT 1),
       COALESCE(
           (SELECT r.status FROM orchestration_v2_projection_runs r
            WHERE r.thread_id = t.thread_id AND r.status IN (""" + _OPEN_LITERAL + """)
            ORDER BY (r.status IN ('running','waiting')) DESC, r.ordinal DESC LIMIT 1),
           (SELECT r.status FROM orchestration_v2_projection_runs r
            WHERE r.thread_id = t.thread_id ORDER BY r.ordinal DESC LIMIT 1)),
       CASE WHEN json_valid(t.payload_json) THEN """ + _AGENT_CREATED + """ ELSE 0 END,
       CASE WHEN json_valid(t.payload_json) THEN """ + _LINEAGE + """ END
FROM orchestration_v2_projection_threads t
LEFT JOIN projection_projects p ON t.project_id = p.project_id
"""


def encode_cursor(updated, thread):
    """An opaque, URL-safe cursor binding the exact (updated_at, thread_id) keyset edge."""
    payload = json.dumps({"u": updated, "t": thread}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(payload).decode().rstrip("=")


def decode_cursor(token):
    """Validate and decode a cursor this module produced. Raises ValueError otherwise."""
    if not isinstance(token, str) or not 1 <= len(token) <= store.CURSOR_MAX:
        raise ValueError("invalid cursor")
    try:
        pad = "=" * (-len(token) % 4)
        payload = base64.urlsafe_b64decode(token + pad).decode("utf-8")
        obj = json.loads(payload)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise ValueError("invalid cursor")
    if (not isinstance(obj, dict) or set(obj) != {"u", "t"} or not isinstance(obj["u"], str)
            or not 1 <= len(obj["u"]) <= store.CURSOR_TS_MAX or not isinstance(obj["t"], str)
            or not store.NATIVE_THREAD.fullmatch(obj["t"])):
        raise ValueError("invalid cursor")
    return obj


def _native_thread_id(value):
    """A projection thread_id this inventory can surface: a native T3 id, not a filesystem
    path or delivery target. Anything outside the grammar is skipped so an unsupported stored
    row never becomes a page boundary or a reply the relay rejects, leaving its neighbours
    reachable on either side."""
    return isinstance(value, str) and store.NATIVE_THREAD.fullmatch(value) is not None


def _inventory_record(row):
    (tid, title, project, instance, provider, updated, archived, model, parent,
     settled, snoozed, pinned, pending, run_status, agent_created, lineage) = row
    if pending:
        phase = "needs"
    elif run_status in OPEN:
        phase = "working"
    elif run_status == "completed":
        phase = "finished"
    else:
        phase = "idle"
    clean_parent = parent if _native_thread_id(parent) and parent != tid else None
    result = dict(thread=tid, title=_label(title), project=_label(project), agent=_label(instance or provider),
                  model=_label(model), at=_seconds(updated), phase=phase, archived=archived is not None,
                  settled=settled == "settled", pinned=bool(pinned), parent=clean_parent,
                  snoozed_until=_seconds(snoozed) or None)
    if _is_subagent(tid, clean_parent, agent_created, lineage):
        result["subagent"] = True
    elif agent_created and isinstance(tid, str) and tid.startswith(("mcp:", "thread:mcp:")):
        result["subagent"] = False
    return result


def inventory(db=None, *, cursor=None, limit=50, archived="active"):
    """One keyset page of the full T3 thread inventory, read-only, deleted excluded.

    Returns (rows, next_cursor, has_more). ``next_cursor`` is an opaque token or None.
    Raises FileNotFoundError when there is no projection DB, sqlite3.Error on a bad schema,
    and ValueError on an invalid archive filter or limit.
    """
    path = Path(db or t3_db())
    if not path.is_file():
        raise FileNotFoundError(path)
    if archived not in INVENTORY_ARCHIVES:
        raise ValueError("invalid archive filter")
    limit = max(1, min(int(limit), INVENTORY_MAX))
    where = ["t.deleted_at IS NULL", "t.updated_at IS NOT NULL", "native_thread(t.thread_id)"]
    params = []
    if archived == "active":
        where.append("t.archived_at IS NULL")
    elif archived == "archived":
        where.append("t.archived_at IS NOT NULL")
    if cursor is not None:
        edge = decode_cursor(cursor)
        where.append("(t.updated_at < ? OR (t.updated_at = ? AND t.thread_id < ?))")
        params.extend([edge["u"], edge["u"], edge["t"]])
    query = (_INVENTORY_QUERY + " WHERE " + " AND ".join(where)
             + " ORDER BY t.updated_at DESC, t.thread_id DESC LIMIT ?")
    params.append(limit + 1)
    con = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1, check_same_thread=False)
    try:
        con.execute("PRAGMA query_only = 1")
        con.create_function("native_thread", 1, _native_thread_id, deterministic=True)
        requests = {row[1] for row in con.execute("PRAGMA table_info(orchestration_v2_projection_runtime_requests)")}
        needs = (" AND q.kind IS NOT 'auth_refresh'" if "kind" in requests else "") + (
            " AND " + _BLOCKING.format(q="q") if "payload_json" in requests else "")
        rows = con.execute(query.format(req_filter=needs), params).fetchall()
    finally:
        con.close()
    has_more = len(rows) > limit
    page = rows[:limit]
    next_cursor = encode_cursor(page[-1][5], page[-1][0]) if has_more else None
    return [_inventory_record(row) for row in page], next_cursor, has_more
