"""Bounded thread snapshots and durable inbox preferences on the hub."""

from collections import Counter, OrderedDict, defaultdict
from datetime import datetime
import hashlib
import json
import os
import re
import threading
import time
from weakref import WeakValueDictionary

import hub_store as store


RETENTION = 30 * 86400
AUTO_SETTLE_AFTER_S = 7 * 86400
SNAPSHOT_BYTES = 2 * 1024 * 1024
THREADS_PER_MACHINE = 400
PREFERENCES_MAX = 4096
READERS_MAX = 16
PHASES = ("working", "needs", "finished", "idle")
ISSUE = re.compile(r"[a-z][a-z0-9_-]{0,79}")
ERROR_CLASS = re.compile(r"[a-z][a-z0-9_]{0,39}")
T3_ENVIRONMENT = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
REQUEST_KINDS = ("approval", "user_input")
RUN_STATUSES = ("queued", "preparing", "starting", "running", "waiting", "completed", "failed",
                "interrupted", "cancelled", "rolled_back")
OPEN_RUNS = ("queued", "preparing", "starting", "running", "waiting")
LINEAGES = ("subagent", "side_chat", "workflow_step", "delegated")
# Registry fields an origin adds for the confirmation core. Older brokers reject them, so the
# relay strips exactly these on a downgrade; the hub derives the public fields from them.
CONFIRMATION_FIELDS = ("pending_request", "run_status", "failed_at", "error_class", "limit_reset_at",
                       "snoozed_at", "lineage", "native_subagent", "blocked_on_wait", "delegated_from")
# T3 threadStatus.ts ladder, highest first.
STATUS_LADDER = ("needs_approval", "needs_input", "waiting", "working", "limited", "failed", "stopped",
                 "done", "ready")
STATUS_TEXT = dict(needs_approval="Needs approval", needs_input="Needs your input", waiting="Waiting on helpers",
                   working="Working", limited="Limited", failed="Failed", stopped="Stopped", done="Done",
                   ready="Ready")


def timestamp(value):
    return type(value) in (int, float) and 0 < value < 253402300799


def identifier(value, pattern):
    return isinstance(value, str) and bool(pattern.fullmatch(value))


def delegated_reference(raw):
    for field in ("delegated_from", "delegatedFrom"):
        ref = raw.get(field)
        if isinstance(ref, dict):
            origin = ref.get("origin", ref.get("environmentId"))
            thread = ref.get("thread", ref.get("threadId"))
            if identifier(origin, store.ID) and identifier(thread, store.THREAD):
                return dict(origin=origin, thread=thread)


def parent_keys(records, environments):
    """Resolve local parent ids and T3 environment ids to visible hub thread keys."""
    origins = defaultdict(list)
    for origin, environment in environments.items():
        origins[environment].append(origin)
    parents = {}
    for key, row in records.items():
        parent = key[0], row.get("parent")
        ref = row.get("delegated_from")
        if ref and not parent[1]:
            origin, thread = ref["origin"], ref["thread"]
            parent = origin, thread
            if parent not in records and len(origins[origin]) == 1:
                parent = origins[origin][0], thread
        if parent != key and parent in records:
            parents[key] = parent
    return parents


def revision_key(revision):
    # Runtime requests can exceed the inbox revision limit. The native request ID
    # remains on the typed question, while this key only tracks changes and reads.
    if isinstance(revision, str) and 200 < len(revision) <= 1024 and revision.startswith(("request:", "run:", "working:")):
        return "sha256:" + hashlib.sha256(revision.encode()).hexdigest()
    return revision


def clean_thread(raw, origin):
    if not isinstance(raw, dict) or not identifier(raw.get("thread"), store.THREAD):
        return None
    phase, at, revision = (raw.get(key) for key in ("phase", "at", "revision"))
    if raw.get("t3") is True:
        revision = revision_key(revision)
    if phase not in PHASES or not timestamp(at) or not isinstance(revision, str) or not 0 < len(revision) <= 200:
        return None
    result = dict(origin=origin, thread=raw["thread"], phase=phase, at=at, revision=revision,
                  t3=raw.get("t3") is True, settled=raw.get("settled") is True)
    if type(raw.get("pinned")) is bool:
        result["pinned"] = raw["pinned"]
    if raw.get("progress_eligible") is True:
        result["progress_eligible"] = True
    if result["t3"] and "phase_at" in raw and phase in ("working", "needs"):
        # Missing lifecycle timestamps from a new projection must never rejuvenate
        # an old request via an unrelated thread activity (e.g. a rename).
        result["phase_at"] = raw["phase_at"] if timestamp(raw["phase_at"]) and raw["phase_at"] <= at else 0
    for field in ("title", "project", "agent", "model"):
        value = raw.get(field)
        result[field] = " ".join(value.split())[:160] if isinstance(value, str) else ""
    parent = raw.get("parent")
    result["parent"] = parent if identifier(parent, store.THREAD) and parent != result["thread"] else None
    if ref := delegated_reference(raw):
        result["delegated_from"] = ref
        # Older T3 projections copied the remote thread id into the local parent field.
        if result["parent"] == ref["thread"]:
            result["parent"] = None
    if raw.get("subagent") is True:
        result["subagent"] = True
    until = raw.get("snoozed_until")
    result["snoozed_until"] = until if timestamp(until) else None
    transcript = raw.get("transcript")
    if not result["t3"] and isinstance(transcript, str) and 0 < len(transcript) <= 500 and "\0" not in transcript:
        result["transcript"] = transcript
    clean_confirmation(raw, result)
    for field in ("milestone", "opening"):
        note = raw.get(field)
        if phase == "working" and isinstance(note, dict) and note.get("revision") == revision:
            from hook.inbox_hook import valid_milestone_text
            if timestamp(note.get("at")) and valid_milestone_text(note.get("text")):
                result[field] = dict(at=note["at"], text=note["text"], revision=revision)
    return result


def clean_confirmation(raw, result):
    """Copy the validated request, run and lineage facts an origin reported (all optional)."""
    request = raw.get("pending_request")
    if (isinstance(request, dict) and request.get("kind") in REQUEST_KINDS
            and type(request.get("blocking")) is bool and type(request.get("user_only")) is bool):
        at = request.get("at")
        result["pending_request"] = dict(kind=request["kind"], blocking=request["blocking"],
                                         user_only=request["user_only"], at=at if timestamp(at) else None)
    status = raw.get("run_status")
    if status in RUN_STATUSES:
        result["run_status"] = status
        if status == "failed":
            result["failed_at"] = raw["failed_at"] if timestamp(raw.get("failed_at")) else None
            if identifier(raw.get("error_class"), ERROR_CLASS):
                result["error_class"] = raw["error_class"]
                reset = raw.get("limit_reset_at")
                if raw["error_class"] == "usage_limit" and timestamp(reset):
                    result["limit_reset_at"] = reset
    if timestamp(raw.get("snoozed_at")):
        result["snoozed_at"] = raw["snoozed_at"]
    if raw.get("lineage") in LINEAGES:
        result["lineage"] = raw["lineage"]
        if raw.get("native_subagent") is True and raw["lineage"] == "subagent":
            result["native_subagent"] = True
    if raw.get("blocked_on_wait") is True and result["phase"] == "working":
        result["blocked_on_wait"] = True


def own_request(record):
    """The thread's own request that needs the user, or None. Non-blocking requests never count."""
    request = record.get("pending_request")
    if record["phase"] != "needs" or (request is not None and not request["blocking"]):
        return None
    # Rows from hooks predate typed requests: a terminal "needs" waits for the user's input.
    return request or dict(kind="user_input", blocking=True, user_only=False, at=record.get("phase_at") or None)


def _child_live(child):
    status = child.get("run_status")
    return status in OPEN_RUNS if status is not None else child["phase"] in ("working", "needs")


def rolled_up_requests(records, parents=None):
    """T3 pendingSubagentRequestsByThread (threadShell.ts) over one hub's records.

    A live subagent's approval or user-only card is flagged on every ancestor up its subagent
    or side-chat chain. A plain subagent question is answered by the coordinator, so it never
    rolls up. A side chat asks its user directly, so its questions flag its parent as well.
    Provider-native subagents ask on their parent and are skipped. Returns
    {parent key: dict(kind, child_id, child_title, revision, count, user_only, at)}."""
    if parents is None:
        parents = parent_keys(records, {})
    found = {}

    def flag(key, kind, child, user_only, cross_origin=False):
        current = found.get(key)
        entry = dict(kind=kind, child_id=child["thread"], child_title=child["title"] or child["project"],
                     revision=child["revision"], user_only=user_only, at=child["pending_request"]["at"] or child["at"])
        if cross_origin:
            entry["cross_origin"] = True
        if child["origin"] != key[0]:
            entry["child_origin"] = child["origin"]
        if current is None:
            found[key] = dict(entry, count=1)
            return
        if current["kind"] != "approval" and kind == "approval":
            found[key] = dict(entry, count=current["count"] + 1)
        else:
            current["count"] += 1

    for key, child in sorted(records.items(), key=lambda item: (-item[1]["at"], item[0])):
        request, lineage = child.get("pending_request"), child.get("lineage")
        parent = parents.get(key)
        if parent is None or not request or not request["blocking"] or child["phase"] != "needs":
            continue
        if lineage == "side_chat" and parent[0] == key[0]:
            flag(parent, request["kind"], child, False)
            continue
        if ((lineage != "subagent" and not child.get("delegated_from"))
                or child.get("native_subagent") or not _child_live(child)):
            continue
        if request["kind"] == "user_input" and not request["user_only"]:
            continue  # The coordinator answers child questions; approvals and user-only cards need the user.
        seen = {key}
        cross_origin = False
        while parent is not None and parent not in seen:
            seen.add(parent)
            cross_origin = cross_origin or parent[0] != key[0]
            flag(parent, request["kind"], child, request["kind"] == "user_input", cross_origin)
            above = records[parent]
            parent = (parents.get(parent) if above.get("lineage") in ("subagent", "side_chat")
                      or above.get("delegated_from") else None)
    return found


def public_child_request(entry):
    if not entry:
        return None
    return {name: entry[name] for name in ("kind", "child_id", "child_title", "count", "child_origin") if name in entry}


def auto_settlement_at(record, prefs, pinned, child, quiet_seconds):
    """The end of a quiet non-T3 thread's settlement window, if eligible."""
    if (record["t3"] or pinned or record["phase"] not in ("finished", "idle")
            or record.get("pending_request") or child):
        return None
    unsettled_at = prefs.get("unsettled_at")
    if not timestamp(unsettled_at) and prefs.get("settled") is False:
        unsettled_at = prefs.get("updated")  # pre-Wave-C manual unsets had only an update time
    return max(record["at"], unsettled_at if timestamp(unsettled_at) else 0) + quiet_seconds


def status_detail(record, child=None):
    """Canonical status (T3 threadStatus.ts): approval > input > waiting > working > limited >
    failed > stopped > done > ready. A raised child hand outranks the parent's own work."""
    own = own_request(record)
    if (own and own["kind"] == "approval") or (child and child["kind"] == "approval"):
        return "needs_approval"
    if own or child:
        return "needs_input"
    if record["phase"] == "working":
        return "waiting" if record.get("blocked_on_wait") else "working"
    run = record.get("run_status")
    if run == "failed":
        return "limited" if record.get("error_class") == "usage_limit" else "failed"
    if run in ("interrupted", "cancelled"):
        return "stopped"
    if record["phase"] == "finished":
        return "done"
    return "ready"


def clock_text(at, now):
    moment = datetime.fromtimestamp(at)
    hour = moment.hour % 12 or 12
    text = f"{hour}:{moment.minute:02d} {'AM' if moment.hour < 12 else 'PM'}"
    if moment.date() != datetime.fromtimestamp(now).date():
        text = f"{moment.strftime('%a')} {text}"
    return text


def status_text(detail, record, now):
    if detail == "limited" and timestamp(record.get("limit_reset_at")):
        return "Limited until " + clock_text(record["limit_reset_at"], now)
    return STATUS_TEXT[detail]


def spoken_status(record, detail, child, now):
    """The words for a transition: a helper raising its hand speaks on its parent."""
    name = record.get("title") or record.get("project") or "A thread"
    if child and detail in ("needs_approval", "needs_input") and not own_request(record):
        need = "needs approval" if child["kind"] == "approval" else "needs your input"
        return f"{name} — a helper {need}"
    return f"{name} — {status_text(detail, record, now)}"


def raised_hand_at(record, child, snoozed_at):
    """T3 threadRaisedHandWhileSnoozed + threadWokeAt (threadSettled.ts): when a snoozed thread
    raised its hand, or None. Only a request for the user or a fresh failure ends a snooze early;
    a completed run never does. Snoozing an existing question means "ask me later"."""
    request = record.get("pending_request")
    own = own_request(record) if request else None
    if own and own["kind"] != "user_input":
        return own["at"] or snoozed_at or record["at"]
    if own and (snoozed_at is None or own["at"] is None or own["at"] > snoozed_at):
        return own["at"] or record["at"]
    if child:
        return child.get("at") or record["at"]
    if record.get("run_status") == "failed":
        failed = record.get("failed_at")
        if snoozed_at is None or (failed is not None and failed > snoozed_at):
            return failed or record["at"]
    return None


def _run_id(revision):
    for prefix in ("working:", "run:"):
        if revision.startswith(prefix):
            return revision[len(prefix):].split(":", 1)[0] or None
    return None


def activity_snapshot(record, detail):
    """One thread's activity for thread_announcement.next_thread_announcement."""
    status = {"needs_approval": "approval", "needs_input": "input"}.get(
        detail, "working" if record["phase"] == "working" else "idle")
    run_status = record.get("run_status") or {"working": "running", "finished": "completed"}.get(record["phase"])
    return dict(status=status, request_id=record["revision"] if status in ("approval", "input") else None,
                run_id=_run_id(record["revision"]), run_status=run_status)


def thread_key(record):
    return record["origin"], record["thread"]


def read_snapshot(path, origin, *, include_milestones=True):
    with path.open("rb") as file:
        data = file.read(SNAPSHOT_BYTES + 1)
    if len(data) > SNAPSHOT_BYTES:
        raise ValueError("thread snapshot exceeds limit")
    data = json.loads(data)
    if not isinstance(data, dict) or not isinstance(data.get("threads"), list):
        raise ValueError("invalid thread snapshot")
    issues = data.get("issues")
    issues = [code for code in issues[:16] if identifier(code, ISSUE)] if isinstance(issues, list) else []
    records = {}
    for raw in data["threads"][:THREADS_PER_MACHINE]:
        if not include_milestones and isinstance(raw, dict):
            raw.pop("milestone", None)
            raw.pop("opening", None)
        if record := clean_thread(raw, origin):
            records[thread_key(record)] = record
    native_actions = data.get("native_actions")
    actions = tuple(action for action in ("settle", "snooze") if action in native_actions) if isinstance(native_actions, list) else None
    environment = data.get("environment_id")
    return records, issues, actions, environment if identifier(environment, T3_ENVIRONMENT) else None


def signature(path):
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_ino, stat.st_mtime_ns, stat.st_size


def read_legacy(path):
    """Preserve sessions recorded by older hooks during rollout."""
    with path.open("rb") as file:
        end = file.seek(0, os.SEEK_END)
        if end > store.SESSIONS_MAX:
            file.seek(end - store.SESSIONS_MAX)
            file.readline(store.SESSIONS_MAX)
        else:
            file.seek(0)
        lines = file.read(store.SESSIONS_MAX).splitlines()
    rows = {}
    for line in lines:
        session = store._session(line)
        if not session or not timestamp(session["at"]):
            continue
        key = thread_key(session)
        if key in rows and session["at"] < rows[key]["at"]:
            continue
        phase = "finished" if session.get("finished") else "idle"
        if record := clean_thread(dict(session, phase=phase, revision=str(session["at"])), session["origin"]):
            rows[key] = record
    return rows


def active(record, now):
    return (record["at"] >= now - RETENTION
            or record["t3"] and record["phase"] in ("working", "needs"))


def grouped(rows, candidates):
    """Group by project and connect visible children, even when their own project is absent."""
    rows = sorted(rows, key=lambda row: (not row["pinned"], -row["at"], *thread_key(row)))
    index = {thread_key(row): row for row in rows}
    parents = {}
    for key in index:
        candidate = candidates.get(key)
        direct_parent = candidate
        while candidate in parents:
            candidate = parents[candidate]
        if candidate in index and candidate != key:
            parents[key] = direct_parent
    projects = defaultdict(list)
    for row in rows:
        row["children"] = []
    for key, row in index.items():
        if key in parents:
            index[parents[key]]["children"].append(row)
        else:
            projects[row["project"]].append(row)
    return [dict(project=project, threads=threads) for project, threads in projects.items()]


class Inbox:
    def __init__(self, root, machine, clock=time.time, *, auto_settle_after_s=AUTO_SETTLE_AFTER_S):
        self.root, self.machine, self.clock = root, machine, clock
        self.auto_settle_after_s = (auto_settle_after_s if timestamp(auto_settle_after_s)
                                    or type(auto_settle_after_s) in (int, float) and auto_settle_after_s == 0
                                    else AUTO_SETTLE_AFTER_S)
        self.lock = threading.RLock()
        self.organization_locks = WeakValueDictionary()
        self.next_scan = 0
        self.last_probe = 0
        self.scanned = {}   # origin: registry signature the last scan saw, readable or not
        self.failed_reads = {}   # origin: (failed signature, earliest retry time)
        self.snapshots = {}
        self.read_at = {}   # origin: (registry file written, parsed here), hub clock, for voice timing
        self.legacy = (None, {})
        self.records = {}
        self.issues = []
        self.devices = {}
        self.lines = OrderedDict()
        self.rollups = {}   # parent key: rolled-up helper request (rolled_up_requests)
        self.local_rollups = {}
        self.parents = {}
        self.announced = {}   # key: thread_announcement memory; first sight is a silent baseline
        self.preferences = root / "thread-inbox.json"

    def organization_lock(self, key):
        with self.lock:
            lock = self.organization_locks.get(key)
            if lock is None:
                lock = self.organization_locks[key] = threading.Lock()
            return lock

    # A registry republished between full scans is read on the next hub tick (at most
    # 0.35 s idle) instead of waiting out the one-second scan: the live ledger measured
    # 0.25-1.03 s from registry write to read for a followed thread's opening.
    # Only origins already scanned are checked, one stat() each; early scans are spaced, and a
    # registry that stays unreadable is retried at the normal one-second pace.
    EARLY_SCAN_GAP_S = 0.25

    def _registry_changed(self, now):
        if now < self.last_probe + self.EARLY_SCAN_GAP_S:
            return False
        self.last_probe = now
        for origin, previous in self.scanned.items():
            try:
                sig = signature(self.root / "thread-registry" / (origin + ".json"))
            except OSError:
                continue
            if sig and sig != previous:
                return True
        return False

    def tick(self, emit, devices):
        for event, data in self.refresh(devices):
            emit(event, data)

    def refresh(self, devices):
        with self.lock:
            now = self.clock()
            if now < self.next_scan and not self._registry_changed(now):
                return []
            self.last_probe = now
            self.next_scan = now + 1
            self.devices = {d["id"]: d for d in devices
                            if d["transport"] in store.DESKTOP_TRANSPORTS and identifier(d.get("id"), store.ID)}
            origins = set(self.devices)
            if self.machine and identifier(self.machine, store.ID):
                origins.add(self.machine)
            self.snapshots = {key: value for key, value in self.snapshots.items() if key in origins}
            self.failed_reads = {key: value for key, value in self.failed_reads.items() if key in origins}
            self.scanned = {}
            baseline = set(self.snapshots)   # origins seen before: their changes are news
            physical = {}
            issues = []
            transitions = []
            for origin in sorted(origins):
                path = self.root / "thread-registry" / (origin + ".json")
                old_sig, old_rows, old_issues, _, _ = self.snapshots.get(origin, (None, {}, [], None, None))
                sig = None
                try:
                    sig = signature(path)
                    self.scanned[origin] = sig
                    failed_sig, retry_at = self.failed_reads.get(origin, (None, 0))
                    if sig and sig == failed_sig and now < retry_at:
                        rows, codes = old_rows, [*old_issues, "snapshot_unavailable"]
                    elif sig and sig != old_sig:
                        rows, codes, actions, environment = read_snapshot(path, origin)
                        if codes:
                            missing_terminal = "terminal_unavailable" in codes
                            missing_t3 = any(code != "terminal_unavailable" for code in codes)
                            for key, old_row in old_rows.items():
                                if (old_row["t3"] and missing_t3) or (not old_row["t3"] and missing_terminal):
                                    rows.setdefault(key, old_row)
                        if origin in self.snapshots:
                            transitions.extend(self.transitions(rows, old_rows, now))
                        self.snapshots[origin] = sig, rows, codes, actions, environment
                        self.read_at[origin] = sig[1] / 1e9, now
                        self.failed_reads.pop(origin, None)
                    elif not sig:
                        self.snapshots.pop(origin, None)
                        self.failed_reads.pop(origin, None)
                        rows, codes = {}, []
                    else:
                        rows, codes = old_rows, old_issues
                except (OSError, UnicodeError, ValueError):
                    if sig:
                        self.failed_reads[origin] = sig, now + 1
                    rows, codes = old_rows, [*old_issues, "snapshot_unavailable"]
                physical.update(rows)
                issues.extend(dict(origin=origin, code=code) for code in codes)
            path = self.root / "sessions.jsonl"
            try:
                sig = signature(path)
                if sig != self.legacy[0]:
                    self.legacy = sig, read_legacy(path) if sig else {}
            except (OSError, ValueError):
                pass
            combined = {key: row for key, row in self.legacy[1].items() if key[0] in origins}
            combined.update(physical)
            kept = defaultdict(int)
            previous_origins = {origin for origin, _ in self.records}
            self.records = {}
            # Reserve space for unanswered and active threads before applying the per-machine cap.
            phase_priority = {"needs": 0, "working": 1}
            for row in sorted(combined.values(), key=lambda r: (phase_priority.get(r["phase"], 2), -r["at"])):
                key = thread_key(row)
                if active(row, now) and kept[key[0]] < THREADS_PER_MACHINE:
                    self.records[key] = row
                    kept[key[0]] += 1
            prefs = self.preferences_by_thread()
            visible = {key: row for key, row in self.records.items()
                       if not (row["t3"] and prefs.get(key, {}).get("archived") is True)}
            environments = {origin: snapshot[4] for origin, snapshot in self.snapshots.items() if snapshot[4]}
            self.parents = parent_keys(visible, environments)
            local_parents = {key: parent for key, parent in self.parents.items() if parent[0] == key[0]}
            rollups = rolled_up_requests(visible, self.parents)
            local_rollups = (rollups if local_parents == self.parents else rolled_up_requests(visible, local_parents))
            transitions.extend(self.helper_transitions(local_rollups, self.local_rollups, visible, baseline, now))
            cross = {key: entry for key, entry in rollups.items() if entry.get("cross_origin")}
            cross_transitions = self.helper_transitions(cross, self.rollups, visible, baseline | previous_origins, now)
            self.rollups, self.local_rollups = rollups, local_rollups
            spoken = self.announce(physical, rollups, now)
            self.remember_wakes(combined, prefs, rollups, now)
            events = []
            for changes, requests, cross_only in ((transitions, local_rollups, False), (cross_transitions, rollups, True)):
                for event, data in changes:
                    key = thread_key(data)
                    record = combined[key]
                    if self.snooze(record, prefs.get(key, {}), now, requests.get(key)):
                        continue
                    event_spoken = spoken if cross_only or key not in cross else {}
                    payload = self.enrich(data, record, requests, event_spoken, now)
                    if cross_only:
                        payload["_cross_origin"] = True
                    events.append((event, payload))
            self.issues = issues
            return events

    def transitions(self, rows, old_rows, now):
        changes = []
        for key, row in rows.items():
            phase = row["phase"]
            before = old_rows.get(key)
            ended = phase == "idle" and before and before["phase"] in ("working", "needs")
            if (phase not in ("needs", "finished") and not ended) or not -30 <= now - row["at"] <= 120:
                continue
            if before and before["phase"] == phase and before["revision"] == row["revision"]:
                if phase != "needs" or self.request_kind(before) == self.request_kind(row):
                    continue
            changes.append(("finished" if ended else phase, {name: row[name] for name in
                            ("origin", "thread", "title", "project", "agent", "at", "revision", "phase")}))
        return changes

    @staticmethod
    def request_kind(record):
        request = own_request(record)
        return request["kind"] if request else None

    def helper_transitions(self, rollups, previous, rows, baseline, now):
        """A hidden helper raising its hand is news on its parent; first sight is a silent baseline."""
        changes = []
        for key, entry in rollups.items():
            parent = rows.get(key)
            before = previous.get(key)
            if not parent or key[0] not in baseline or own_request(parent):
                continue
            if before and all(before.get(field) == entry.get(field)
                              for field in ("kind", "child_id", "child_origin", "revision", "cross_origin")):
                continue
            if not -30 <= now - entry["at"] <= 120:
                continue
            data = {name: parent[name] for name in ("origin", "thread", "title", "project", "agent", "at", "revision")}
            changes.append(("needs", dict(data, phase="needs", at=max(parent["at"], entry["at"]))))
        return changes

    def announce(self, rows, rollups, now):
        """Port of T3 nextThreadAnnouncement: what a listener should hear for each thread now."""
        import thread_announcement   # lazy: owner-ssh status ships inbox.py on its own

        spoken = {}
        memory = {}
        for key, record in rows.items():
            child = rollups.get(key)
            snapshot = activity_snapshot(record, status_detail(record, child))
            if child and not own_request(record):
                snapshot["request_id"] = child["revision"]
            memory[key], text = thread_announcement.next_thread_announcement(self.announced.get(key), snapshot)
            if text:
                spoken[key] = text
        self.announced = memory
        return spoken

    @staticmethod
    def enrich(data, record, rollups, spoken, now):
        """Add the canonical status and the words to say to a transition event."""
        key = thread_key(record)
        child = rollups.get(key)
        detail = status_detail(record, child)
        request = own_request(record)
        data = dict(data, status_detail=detail, needs_you=detail in ("needs_approval", "needs_input"),
                    spoken=spoken_status(record, detail, child, now))
        if request:
            data["request_kind"] = request["kind"]
        if child:
            data["child_request"] = public_child_request(child)
        if key in spoken:
            data["announcement"] = spoken[key]
        return data

    def preferences_by_thread(self):
        try:
            entries = store.records(self.root, self.preferences.name, [])
        except (OSError, ValueError):
            return {}
        if not isinstance(entries, list):
            return {}
        cutoff = self.clock() - RETENTION
        return {thread_key(row): row for row in entries[-PREFERENCES_MAX:]
                if isinstance(row, dict) and identifier(row.get("origin"), store.ID)
                and identifier(row.get("thread"), store.THREAD) and timestamp(row.get("updated"))
                and row["updated"] >= cutoff and isinstance(row.get("seen"), dict)}

    def listing(self, device, filters):
        with self.lock:
            preferences = self.preferences_by_thread()
            rows = []
            now = self.clock()
            origin = filters.get("origin")
            candidates = {key: row for key, row in self.records.items() if origin is None or key[0] == origin}
            parents = {key: parent for key, parent in self.parents.items() if key in candidates and parent in candidates}
            helpers = Counter(parent for key, parent in parents.items()
                              if (candidates[key].get("lineage") in LINEAGES or candidates[key].get("delegated_from"))
                              and candidates[key]["phase"] in ("working", "needs"))
            rollups = self.rollups if origin is None else self.local_rollups
            for key, record in candidates.items():
                prefs = preferences.get(key, {})
                if prefs.get("archived") is True and record.get("t3"):
                    continue
                phase = record["phase"]
                seen = prefs.get("seen", {}).get(device) == record["revision"]
                # Interrupted and cancelled runs are idle, so they never leave an unseen completion.
                status = ("done" if seen else "new_reply") if phase == "finished" else "done" if phase == "idle" else phase
                child = rollups.get(key)
                detail = status_detail(record, child)
                if child and status != "needs":
                    status = "needs"   # a helper's approval outranks the parent's own work
                device_info = self.devices.get(key[0], {})
                row = {name: value for name, value in record.items()
                       if name not in ("transcript", "milestone", "opening", "progress_eligible", "phase_at",
                                       "run_status", "failed_at", "error_class", "lineage", "native_subagent",
                                       "blocked_on_wait")}
                parent = parents.get(key)
                if parent:
                    if not row["project"]:
                        row["project"] = candidates[parent]["project"]
                    if row.get("delegated_from"):
                        row["delegated_from"] = dict(origin=parent[0], thread=parent[1])
                elif origin is not None:
                    row.pop("delegated_from", None)
                state = self.snooze_state(record, prefs, now, child)
                pinned = self._bridged_pinned(record, prefs, now)
                due = auto_settlement_at(record, prefs, pinned, self.rollups.get(key), self.auto_settle_after_s)
                row.update(status=status, pinned=pinned,
                           settled=self._bridged_settled(record, prefs, now) or (due is not None and now >= due),
                           snoozed_until=state["snoozed_until"] if state["effective_snoozed"] else None,
                           snoozed_at=state["snoozed_at"], woke_at=state["woke_at"],
                           effective_snoozed=state["effective_snoozed"],
                           pending_request=record.get("pending_request"),
                           child_request=public_child_request(child),
                           status_detail=detail, status_text=status_text(detail, record, now),
                           needs_you=detail in ("needs_approval", "needs_input"),
                           limit_reset_at=record.get("limit_reset_at") if detail == "limited" else None,
                           blocked_on_wait=record.get("blocked_on_wait") is True,
                           helpers_count=helpers[key],
                           can_message=not record.get("native_subagent"),
                           machine=device_info.get("name") or key[0],
                           online=True if key[0] == self.machine else device_info.get("online"),
                           readable=bool(record["t3"] or record.get("transcript") or key[1].startswith("local:")))
                row["snoozed"] = row["snoozed_until"] is not None
                if all(row.get(field) == value for field, value in filters.items()):
                    rows.append(row)
            return dict(projects=grouped(rows, parents), issues=self.issues)

    PENDING_NATIVE_S = 15.0

    @staticmethod
    def _bridged_settled(record, prefs, now):
        bridge = prefs.get("settled_bridge")
        if (isinstance(bridge, (list, tuple)) and len(bridge) == 2
                and bridge[0] is False and timestamp(bridge[1]) and now < bridge[1]):
            return False
        if prefs.get("settled") is False:
            return False
        if record["settled"] or prefs.get("settled") is True:
            return True
        return (isinstance(bridge, (list, tuple)) and len(bridge) == 2
                and bridge[0] == record["revision"] and timestamp(bridge[1]) and now < bridge[1]
                and record["phase"] not in ("working", "needs"))

    @staticmethod
    def _bridged_pinned(record, prefs, now):
        pinned = prefs.get("pinned")
        if type(pinned) is bool:
            return pinned
        bridge = prefs.get("pinned_bridge")
        if (isinstance(bridge, (list, tuple)) and len(bridge) == 2
                and type(bridge[0]) is bool and timestamp(bridge[1]) and now < bridge[1]):
            return bridge[0]
        return record.get("pinned", False)

    def remember_wakes(self, records, prefs, rollups, now):
        changed = False
        for key, record in records.items():
            pref = prefs.get(key, {})
            state = self.snooze_state(record, pref, now, rollups.get(key))
            if state["woke_at"] is None:
                continue
            instance = [state["snoozed_until"], state["snoozed_at"]]
            if pref.get("woke_snooze") == instance and pref.get("woke_at") == state["woke_at"]:
                continue
            current = prefs.pop(key, dict(origin=key[0], thread=key[1], seen={}))
            current.update(woke_snooze=instance, woke_at=state["woke_at"], updated=now)
            prefs[key] = current
            changed = True
        if changed:
            self.write_preferences(prefs)

    @classmethod
    def snooze_state(cls, record, prefs, now, child=None):
        """T3 effectiveSnoozed: a snooze holds until its time unless the thread raised its hand."""
        until, snoozed_at = cls._snooze_instance(record, prefs, now)
        woke = None
        if until is not None:
            remembered = prefs.get("woke_at")
            instance = prefs.get("woke_snooze")
            if timestamp(remembered) and (instance == [until, snoozed_at]
                                          or cls._confirmed_snooze(instance, until, snoozed_at, prefs)):
                woke = remembered
            else:
                woke = raised_hand_at(record, child, snoozed_at)
        return dict(snoozed_until=until, snoozed_at=snoozed_at, effective_snoozed=until is not None and woke is None,
                    woke_at=woke)

    @staticmethod
    def _confirmed_snooze(instance, until, snoozed_at, prefs):
        # T3 applies the same deadline rounded to milliseconds and supplies its own start time.
        bridge = prefs.get("snoozed_bridge")
        start = prefs.get("snoozed_at")
        return (isinstance(bridge, list) and len(bridge) == 2 and timestamp(bridge[0])
                and timestamp(bridge[1]) and timestamp(start) and timestamp(snoozed_at)
                and instance == [bridge[0], start] and 0 <= bridge[0] - until < 0.001
                and start <= snoozed_at <= bridge[1])

    @classmethod
    def snooze(cls, record, prefs, now, child=None):
        """The effective snooze time, or None when not snoozed or woken early by a raised hand."""
        state = cls.snooze_state(record, prefs, now, child)
        return state["snoozed_until"] if state["effective_snoozed"] else None

    @staticmethod
    def _snooze_instance(record, prefs, now):
        local = prefs.get("snoozed_until")
        bridge = prefs.get("snoozed_bridge")
        has_bridge = (isinstance(bridge, (list, tuple)) and len(bridge) == 2
                      and (bridge[0] is None or timestamp(bridge[0]))
                      and timestamp(bridge[1]) and now < bridge[1])
        if has_bridge and bridge[0] is None:
            return None, None
        local_at = prefs.get("snoozed_at")
        native_at = record.get("snoozed_at")
        native = record["snoozed_until"] or 0
        local = max(local if timestamp(local) else 0, bridge[0] if has_bridge else 0)
        until = max(native, local)
        if until <= now:
            return None, None
        if native == local:
            return until, max((at for at in (native_at, local_at) if timestamp(at)), default=None)
        at = local_at if local > native else native_at
        return until, at if timestamp(at) else None

    def find(self, origin, thread):
        with self.lock:
            return self.records.get((origin, thread))

    def _to_t3_session(self, key, row):
        origin = key[0]
        device_info = self.devices.get(origin, {})
        session = dict(
            origin=origin,
            origin_name=device_info.get("name") or origin,
            thread=row["thread"],
            t3=True,
            title=row.get("title") or "",
            project=row.get("project") or "",
            agent=row.get("agent") or "t3",
            model=row.get("model") or "",
            at=row.get("at", 0),
            online=True if origin == self.machine else device_info.get("online"),
            last=row.get("phase") == "finished",
        )
        if row.get("parent"):
            session["parent_thread"] = row["parent"]
            session["subagent"] = True
        elif row.get("subagent") is True or row.get("delegated_from"):
            session["subagent"] = True
        return session

    def t3_session(self, origin, thread):
        """Return a routable T3 session dict from the inbox/registry snapshot if non-archived."""
        with self.lock:
            key = (origin, thread)
            row = self.records.get(key)
            if row is None:
                snap = self.snapshots.get(origin)
                if snap:
                    row = snap[1].get(key)
            if not row or row.get("t3") is not True:
                return None
            if self.preferences_by_thread().get(key, {}).get("archived") is True:
                return None
            return self._to_t3_session(key, row)

    def t3_sessions(self, *, max_age=None):
        """Return active non-archived T3 threads from inbox records as session dicts."""
        with self.lock:
            if not self.records:
                return []
            prefs = self.preferences_by_thread()
            now = self.clock()
            out = []
            for key, row in self.records.items():
                if row.get("t3") is not True or prefs.get(key, {}).get("archived") is True:
                    continue
                if max_age is not None and now - row.get("at", 0) > max_age:
                    continue
                out.append(self._to_t3_session(key, row))
            return out

    def snapshot_stamps(self, origin):
        """When the origin's current registry snapshot was written and parsed, or None."""
        with self.lock:
            return self.read_at.get(origin) if origin in self.snapshots else None

    def all_snapshot_stamps(self):
        """Current registry snapshot stamps across all tracked origins."""
        with self.lock:
            return {origin: self.read_at.get(origin) for origin in self.snapshots}

    def progress_row(self, origin, thread, now):
        """Only current observations from an online origin can trigger unsolicited speech."""
        with self.lock:
            codes = {issue["code"] for issue in self.issues if issue["origin"] == origin}
            return self._speech_row(origin, thread, now, codes)

    def progress_rows(self, now):
        """All currently eligible working/needs rows across online healthy origins."""
        with self.lock:
            prefs = self.preferences_by_thread()
            issues = defaultdict(set)
            for issue in self.issues:
                issues[issue["origin"]].add(issue["code"])
            result = []
            for origin, snapshot in self.snapshots.items():
                codes = issues[origin]
                for (host, thread), candidate in snapshot[1].items():
                    if candidate.get("progress_eligible") is not True or candidate["phase"] not in ("working", "needs"):
                        continue
                    row = self._speech_row(host, thread, now, codes, prefs)
                    if row:
                        result.append((host, thread, row))
            return result

    def _speech_row(self, origin, thread, now, codes, preferences=None):
        # Registries republish at least once a minute. Reader failures can retain
        # old rows in the inbox, which must stay silent until corroborated.
        snapshot = self.snapshots.get(origin)
        if (not snapshot or not -3 <= now - snapshot[0][1] / 1e9 <= 90
                or (origin != self.machine and self.devices.get(origin, {}).get("online") is not True)):
            return None
        key = origin, thread
        row = snapshot[1].get(key)
        if not row or row["parent"] or row.get("delegated_from") or row.get("subagent") is True or row["settled"]:
            return None
        missing = bool(codes - {"terminal_unavailable"}) if row["t3"] else "terminal_unavailable" in codes
        if "snapshot_unavailable" in codes or missing:
            return None
        if preferences is None:
            preferences = self.preferences_by_thread()
        pref = preferences.get(key, {})
        if (pref.get("archived") or self._bridged_settled(row, pref, now)
                or self.snooze(row, pref, now, self.rollups.get(key))):
            return None
        return row

    def recent_activity(self, origin=None):
        """Foreground rows safe to describe aloud from a recent, healthy registry."""
        with self.lock:
            now = self.clock()
            prefs = self.preferences_by_thread()
            issues = defaultdict(set)
            for issue in self.issues:
                issues[issue["origin"]].add(issue["code"])
            result = []
            for host, thread in self.records:
                if origin is not None and host != origin:
                    continue
                row = self._speech_row(host, thread, now, issues[host], prefs)
                if not row or row["phase"] == "idle":
                    continue
                since = now - row["at"]
                if since < -3 or (since > 120 and (not row["t3"] or row["phase"] == "finished")):
                    continue
                device = self.devices.get(host, {})
                result.append(dict(origin=host, machine=device.get("name") or host, thread=thread,
                                   agent=row["agent"], title=row["title"] or row["project"],
                                   phase=row["phase"], at=row["at"]))
            return result

    def agent_ids(self, origin=None):
        with self.lock:
            return {row["agent"] for (machine, _), row in self.records.items()
                    if (origin is None or machine == origin) and row.get("agent")}

    def should_delegate(self, origin, action):
        with self.lock:
            snapshot = self.snapshots.get(origin)
            actions = snapshot[3] if snapshot else None
            return actions is None or action in actions

    def annotate(self, key, **changes):
        with self.lock:
            annotations = self.preferences_by_thread()
            current = annotations.pop(key, dict(origin=key[0], thread=key[1], seen={}))
            seen = changes.pop("seen", None)
            if seen:
                device, revision = seen
                current["seen"].pop(device, None)
                current["seen"][device] = revision
                current["seen"] = dict(list(current["seen"].items())[-READERS_MAX:])
            if "snoozed_until" in changes or "snoozed_bridge" in changes:
                current.pop("woke_snooze", None)
                current.pop("woke_at", None)
            current.update(changes, updated=self.clock())
            annotations[key] = current
            self.write_preferences(annotations)

    def write_preferences(self, annotations):
        store.write(self.preferences, json.dumps(list(annotations.values())[-PREFERENCES_MAX:]))

    def remember_clip(self, line):
        if not line.get("audio"):
            return
        with self.lock:
            self.lines[line["id"]] = {key: line[key] for key in
                                      ("id", "at", "origin", "thread", "group", "part", "audio") if key in line}
            self.lines.move_to_end(line["id"])
            if len(self.lines) > 512:
                self.lines.popitem(last=False)

    def clip(self, key):
        if not identifier(key, store.LINE_ID):
            return None
        path = self.root / "audio" / (key + ".m4a")
        try:
            available = self.clock() - path.stat().st_mtime < store.AUDIO_TTL_S
        except FileNotFoundError:
            return None
        if available:
            with self.lock:
                return dict(self.lines.get(key, {}), id=key, audio=f"/v1/audio/{key}.m4a")

    def thread_clips(self, origin, thread):
        with self.lock:
            keys = [key for key, row in self.lines.items()
                    if row.get("origin") == origin and row.get("thread") == thread]
        return [line for key in keys if (line := self.clip(key))]
