"""Bounded thread snapshots and durable inbox preferences on the hub."""

from collections import OrderedDict, defaultdict
import hashlib
import json
import os
import re
import threading
import time

import hub_store as store


RETENTION = 30 * 86400
SNAPSHOT_BYTES = 2 * 1024 * 1024
THREADS_PER_MACHINE = 400
PREFERENCES_MAX = 4096
READERS_MAX = 16
PHASES = ("working", "needs", "finished", "idle")
ISSUE = re.compile(r"[a-z][a-z0-9_-]{0,79}")


def timestamp(value):
    return type(value) in (int, float) and 0 < value < 253402300799


def identifier(value, pattern):
    return isinstance(value, str) and bool(pattern.fullmatch(value))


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
    if raw.get("subagent") is True:
        result["subagent"] = True
    until = raw.get("snoozed_until")
    result["snoozed_until"] = until if timestamp(until) else None
    transcript = raw.get("transcript")
    if not result["t3"] and isinstance(transcript, str) and 0 < len(transcript) <= 500 and "\0" not in transcript:
        result["transcript"] = transcript
    for field in ("milestone", "opening"):
        note = raw.get(field)
        if phase == "working" and isinstance(note, dict) and note.get("revision") == revision:
            from hook.inbox_hook import valid_milestone_text
            if timestamp(note.get("at")) and valid_milestone_text(note.get("text")):
                result[field] = dict(at=note["at"], text=note["text"], revision=revision)
    return result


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
    return records, issues, actions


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


def grouped(rows):
    """Group by project and connect visible children, even when their own project is absent."""
    rows = sorted(rows, key=lambda row: (not row["pinned"], -row["at"], *thread_key(row)))
    index = {thread_key(row): row for row in rows}
    parents = {}
    for key, row in index.items():
        candidate = key[0], row["parent"]
        while candidate in parents:
            candidate = parents[candidate]
        if candidate in index and candidate != key:
            parents[key] = key[0], row["parent"]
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
    def __init__(self, root, machine, clock=time.time):
        self.root, self.machine, self.clock = root, machine, clock
        self.lock = threading.RLock()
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
        self.preferences = root / "thread-inbox.json"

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
            physical = {}
            issues = []
            transitions = []
            for origin in sorted(origins):
                path = self.root / "thread-registry" / (origin + ".json")
                old_sig, old_rows, old_issues, old_actions = self.snapshots.get(origin, (None, {}, [], None))
                sig = None
                try:
                    sig = signature(path)
                    self.scanned[origin] = sig
                    failed_sig, retry_at = self.failed_reads.get(origin, (None, 0))
                    if sig and sig == failed_sig and now < retry_at:
                        rows, codes = old_rows, [*old_issues, "snapshot_unavailable"]
                    elif sig and sig != old_sig:
                        rows, codes, actions = read_snapshot(path, origin)
                        if codes:
                            missing_terminal = "terminal_unavailable" in codes
                            missing_t3 = any(code != "terminal_unavailable" for code in codes)
                            for key, old_row in old_rows.items():
                                if (old_row["t3"] and missing_t3) or (not old_row["t3"] and missing_terminal):
                                    rows.setdefault(key, old_row)
                        if origin in self.snapshots:
                            transitions.extend(self.transitions(rows, old_rows, now))
                        self.snapshots[origin] = sig, rows, codes, actions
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
            if transitions:
                prefs = self.preferences_by_thread()
                transitions = [(event, row) for event, row in transitions
                               if not self.snooze(physical[thread_key(row)], prefs.get(thread_key(row), {}), now)]
            kept = defaultdict(int)
            self.records = {}
            # Reserve space for unanswered and active threads before applying the per-machine cap.
            phase_priority = {"needs": 0, "working": 1}
            for row in sorted(combined.values(), key=lambda r: (phase_priority.get(r["phase"], 2), -r["at"])):
                key = thread_key(row)
                if active(row, now) and kept[key[0]] < THREADS_PER_MACHINE:
                    self.records[key] = row
                    kept[key[0]] += 1
            self.issues = issues
            return transitions

    def transitions(self, rows, old_rows, now):
        changes = []
        for key, row in rows.items():
            phase = row["phase"]
            before = old_rows.get(key)
            ended = phase == "idle" and before and before["phase"] in ("working", "needs")
            if (phase not in ("needs", "finished") and not ended) or not -30 <= now - row["at"] <= 120:
                continue
            if before and before["phase"] == phase and (phase == "needs" or before["revision"] == row["revision"]):
                continue
            changes.append(("finished" if ended else phase, {name: row[name] for name in
                            ("origin", "thread", "title", "project", "agent", "at", "revision", "phase")}))
        return changes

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
            for key, record in self.records.items():
                prefs = preferences.get(key, {})
                if prefs.get("archived") is True and record.get("t3"):
                    continue
                phase = record["phase"]
                seen = prefs.get("seen", {}).get(device) == record["revision"]
                status = ("done" if seen else "new_reply") if phase == "finished" else "done" if phase == "idle" else phase
                device_info = self.devices.get(key[0], {})
                row = {name: value for name, value in record.items()
                       if name not in ("transcript", "milestone", "opening", "progress_eligible", "phase_at")}
                if not row["project"] and row["parent"]:
                    parent = self.records.get((key[0], row["parent"]), {})
                    row["project"] = parent.get("project", "")
                snooze = self.snooze(record, prefs, now)
                row.update(status=status, pinned=self._bridged_pinned(record, prefs, now),
                           settled=self._bridged_settled(record, prefs, now),
                           snoozed_until=snooze,
                           machine=device_info.get("name") or key[0],
                           online=True if key[0] == self.machine else device_info.get("online"),
                           readable=bool(record["t3"] or record.get("transcript") or key[1].startswith("local:")))
                row["snoozed"] = row["snoozed_until"] is not None
                if all(row.get(field) == value for field, value in filters.items()):
                    rows.append(row)
            return dict(projects=grouped(rows), issues=self.issues)

    PENDING_NATIVE_S = 15.0

    @staticmethod
    def _bridged_settled(record, prefs, now):
        if record["settled"] or prefs.get("settled") is True:
            return True
        bridge = prefs.get("settled_bridge")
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

    @staticmethod
    def snooze(record, prefs, now):
        local = prefs.get("snoozed_until")
        bridge = prefs.get("snoozed_bridge")
        has_bridge = (isinstance(bridge, (list, tuple)) and len(bridge) == 2
                      and (bridge[0] is None or timestamp(bridge[0]))
                      and timestamp(bridge[1]) and now < bridge[1])
        if has_bridge and bridge[0] is None:
            return None
        bridged = bridge[0] if has_bridge and timestamp(bridge[0]) else 0
        until = max(record["snoozed_until"] or 0, local if timestamp(local) else 0, bridged)
        return until if until > now else None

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
        elif row.get("subagent") is True:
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
        if not row or row["parent"] or row.get("subagent") is True or row["settled"]:
            return None
        missing = bool(codes - {"terminal_unavailable"}) if row["t3"] else "terminal_unavailable" in codes
        if "snapshot_unavailable" in codes or missing:
            return None
        if preferences is None:
            preferences = self.preferences_by_thread()
        pref = preferences.get(key, {})
        if pref.get("archived") or self._bridged_settled(row, pref, now) or self.snooze(row, pref, now):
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
            current.update(changes, updated=self.clock())
            annotations[key] = current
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
