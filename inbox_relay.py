"""Publish bounded per-origin lifecycle metadata to the hub's thread registry."""
import json
import os
from pathlib import Path
import re
from shlex import quote
import sqlite3
import subprocess
import tempfile
import threading
import time

from hook import inbox_hook, quiet, routing
import hook_storage
from hub_store import make_directory
from inbox_actions import NATIVE_ACTIONS
import relay_client
import voice_timing


def _marked(path, now, *, expiring=False):
    try:
        info = path.lstat()
        return not expiring or now - info.st_mtime <= hook_storage.METADATA_AGE
    except FileNotFoundError:
        return False


def _progress_fields(reader, records, state, observed=None, timing=None):
    root = Path(state).parent
    now = time.time()
    candidates = {}
    edits = routing.settings.get("report_tool_milestones")
    edit_threads = {tid for tid in edits if isinstance(tid, str)} if isinstance(edits, list) else set()
    opening_mode, follows = routing.spoken_openings_config(routing.settings)
    inspect_edits = set()
    early = {}
    for row in records:
        row.pop("_prompt_start", None)
        row.pop("progress_eligible", None)
        tid = row["thread"]
        t3 = row.get("t3") is True
        opening_allowed = (opening_mode == "auto") or (opening_mode == "list" and tid in follows)
        if opening_mode == "list" and tid in follows:
            row.pop("milestone", None)
        if t3 or not opening_allowed:
            row.pop("opening", None)
        snooze = row.get("snoozed_until") or 0
        if (row.get("phase") not in ("working", "needs") or row.get("parent") or row.get("settled")
                or type(snooze) not in (float, int) or snooze > now):
            continue
        started = row.get("phase_at", row.get("at"))
        if (opening_allowed and row["phase"] == "working" and type(started) in (float, int)
                and 0 <= now - started < 35):
            early[tid, t3] = row
        else:
            row.pop("opening", None)
        if (t3 and row["phase"] == "working" and not (opening_mode == "list" and tid in follows)
                and (edits is True or tid in edit_threads)):
            inspect_edits.add(tid)
        stamp = row.get("milestone", {}).get("at", started)
        if ((type(stamp) in (float, int) and 0 <= now - stamp < inbox_hook.MILESTONE_SECONDS)
                or (t3 and tid in inspect_edits)):
            candidates[tid, t3] = row
    try:
        if not candidates or _marked(root / "tts-off", now):
            return
        ids = [tid for tid, t3 in candidates if t3]
        terminal_ids = [tid for tid, t3 in candidates if not t3]
        identities, standalone = reader.progress_identities(ids, terminal_ids)
        for (tid, t3), row in candidates.items():
            mode = quiet.listen_mode(tid, state_root=root, strict=True)
            if mode == "off":
                continue
            if t3:
                if tid not in identities:
                    continue
                human, native = identities[tid]
                if not human and mode != "on":
                    continue
            else:
                if tid not in standalone:
                    continue
                native = [tid]
            if not native or any(not isinstance(sid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", sid)
                                 or _marked(root / "tts-mute" / sid, now, expiring=True) for sid in native):
                continue
            row["progress_eligible"] = True
        eligible = [tid for tid in inspect_edits if candidates[tid, True].get("progress_eligible")]
        if eligible:
            for tid, note in reader.file_edit_milestones(eligible, now).items():
                row = candidates[tid, True]
                if row["revision"] == note["revision"] and 0 < row.get("phase_at", 0) <= note["at"]:
                    row["milestone"] = note
        eligible_t3 = [tid for (tid, t3), row in early.items() if t3 and row.get("progress_eligible")]
        if eligible_t3 and hasattr(reader, "public_openings"):
            for tid, note in reader.public_openings(eligible_t3, now).items():
                row = early[tid, True]
                # Local diagnostics only: the hub validates notes strictly and never sees these.
                stamps = getattr(reader, "opening_timing", {}).get(tid)
                if row["revision"] == note["revision"] and 0 < row.get("phase_at", 0) <= note["at"]:
                    row["opening"] = note
                    if isinstance(stamps, dict):
                        row["_opening_timing"] = (stamps, "t3" if "source_complete" in stamps else "t3-no-complete")
        for (_, t3), row in early.items():
            if not t3 and row.get("progress_eligible") and "opening" not in row:
                note = None
                if row.get("agent") == "codex":
                    note = inbox_hook.codex_opening(state, row, now)
                elif row.get("agent") == "claude":
                    note = inbox_hook.claude_opening(state, row, now)
                if note:
                    row["opening"] = note
                    row["_opening_timing"] = (dict(source_started=note.get("at")), "terminal")
    except (OSError, sqlite3.Error, ValueError):
        pass  # Inaccessible preferences or projections can never opt a thread in.
    finally:
        for row in records:
            stamps = row.pop("_opening_timing", None)
            if row.get("progress_eligible") is not True:
                row.pop("milestone", None)
                row.pop("opening", None)
            elif timing is not None and stamps and row.get("opening") and (row["thread"], row["revision"]) not in (observed or ()):
                # The first poll that sees this opening. The source finished up to one poll earlier.
                stages, source = stamps
                timing[row["thread"], row["revision"]] = dict(
                    stages=dict(stages, registry_observed=now), source=source,
                    turn=voice_timing.turn_key(row["thread"], row.get("phase_at") if row.get("t3") else row.get("at")),
                    attempts=0)  # the hub's turn start for this row, as key_updates derives it
    if observed is not None:
        turns = {(tid, row["revision"]) for (tid, _), row in early.items() if row.get("progress_eligible")}
        observed.intersection_update(turns)
        observed.update((tid, row["revision"]) for (tid, _), row in early.items() if row.get("opening"))
        return bool(turns - observed)


def _snapshot(reader, state, observed, timing=None):
    issues = []
    try:
        terminal = inbox_hook.records(state)
    except (OSError, ValueError, sqlite3.Error):
        terminal = []
        issues.append("terminal_unavailable")
    try:
        threads, problems = reader.poll()
    except Exception:
        threads, problems = [], ["t3_unavailable"]
    issues.extend(p for p in problems if isinstance(p, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", p))
    from inbox import CONFIRMATION_FIELDS, delegated_reference
    from inbox_t3 import environment_id

    for record in terminal:
        ref = delegated_reference(record)
        record.pop("delegatedFrom", None)
        record.pop("delegated_from", None)
        if ref:
            record["delegated_from"] = ref
    fields = ("thread", "title", "project", "agent", "model", "parent", "at", "phase", "phase_at",
              "revision", "pinned", "settled", "snoozed_until", *CONFIRMATION_FIELDS)
    for item in threads[:inbox_hook.LIMIT]:
        if not isinstance(item.get("thread"), str) or not inbox_hook.ID.fullmatch(item["thread"]):
            continue
        record = {k: item[k] for k in fields if k in item}
        for key, value in record.items():
            if isinstance(value, str):
                record[key] = value[:256]
        record["t3"] = True
        terminal.append(record)
    awaiting = _progress_fields(reader, terminal, state, observed, timing)
    snapshot = dict(threads=terminal, issues=sorted(set(issues))[:20], native_actions=NATIVE_ACTIONS)
    if identity := environment_id(getattr(reader, "db", None)):
        snapshot["environment_id"] = identity
    body = json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return body, awaiting


def snapshot(reader, state):
    return _snapshot(reader, state, None)[0]


def write_local(root, origin, body):
    if routing.check(device=origin):
        raise ValueError("invalid registry origin")
    if relay_client.enabled():
        from relay_writes import dispatch
        dispatch(Path(root), origin, "registry", json.loads(body))
        return
    directory = Path(root) / "thread-registry"
    make_directory(directory, parents=True)
    if os.name == "posix":
        fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fchmod(fd, 0o700)
        finally:
            os.close(fd)
    f = tempfile.NamedTemporaryFile(dir=directory, delete=False)
    try:
        with f:
            f.write(body)
        os.replace(f.name, directory / (origin + ".json"))
    finally:
        Path(f.name).unlink(missing_ok=True)


AWAITING_POLL_S = .6
IDLE_POLL_S = 3
WATCH_DEBOUNCE_S = .1


def _watch_dirs(reader, state):
    dirs = []
    db = getattr(reader, "db", None)
    if isinstance(db, Path) and db.parent.is_dir():
        dirs.append(db.parent)
    pending = Path(state) / "terminal-pending"
    if pending.is_dir():
        dirs.append(pending)
    return tuple(dict.fromkeys(dirs))


def _wait_for_poll(stop, waited, watch_wait):
    """Sleep up to waited seconds, waking early on OS file-watch changes with debounce."""
    if stop.is_set():
        return
    if watch_wait is None:
        stop.wait(waited)
        return
    deadline = time.monotonic() + waited
    while not stop.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        chunk = min(remaining, 0.5)
        before = time.monotonic()
        try:
            watch_wait(chunk)
        except OSError:
            stop.wait(max(0.0, deadline - time.monotonic()))
            return
        elapsed = time.monotonic() - before
        if elapsed < chunk * 0.85:
            # Woken by a real filesystem write; debounce briefly so SQLite/JSONL finishes flushing.
            stop.wait(min(WATCH_DEBOUNCE_S, max(0.0, deadline - time.monotonic())))
            return


def _published(timing, root, attempted, ok):
    """Record openings whose snapshot reached the hub; count failed attempts for the rest."""
    now = time.time()
    for key in list(timing):
        entry = timing[key]
        if key not in attempted:
            continue
        entry["attempts"] += 1
        if ok:
            voice_timing.record(root, "opening", dict(entry["stages"], registry_published=now), turn=entry["turn"],
                                source=entry["source"], poll_s=entry.get("poll_s"), publish_attempts=entry["attempts"])
            del timing[key]
        elif entry["attempts"] >= 20:
            del timing[key]  # A long outage: the opening has expired anyway.


def run(stop, publish):
    from contextlib import ExitStack
    from hook.file_wake import open_watch
    from inbox_t3 import Reader

    timing_root = getattr(publish, "timing_root", None)  # set where openings are timed
    reader = Reader()
    state = Path.home() / ".hearwire" / "tts-state"
    previous, refreshed = None, 0
    observed = set()
    timing = {}
    waited = None  # the wait before this poll bounds how late an opening is observed
    with ExitStack() as lifetime:
        dirs = _watch_dirs(reader, state)
        watch_wait = open_watch(dirs, lifetime) if dirs else None
        while not stop.is_set():
            awaiting = False
            attempted = set()
            try:
                body, awaiting = _snapshot(reader, state, observed, timing if timing_root else None)
                for entry in timing.values():
                    entry.setdefault("poll_s", waited)
                now = time.monotonic()
                if body != previous or now - refreshed >= 60:
                    attempted = set(timing)
                    publish(body)
                    previous, refreshed = body, now
                    _published(timing, timing_root, attempted, True)
            except (OSError, ValueError, subprocess.SubprocessError):
                # The next poll retries, including when the hub comes back online.
                _published(timing, timing_root, attempted, False)
            waited = AWAITING_POLL_S if awaiting else IDLE_POLL_S
            _wait_for_poll(stop, waited, watch_wait)
    reader.close()


def start(publish, stop):
    thread = threading.Thread(target=run, args=(stop, publish), name="thread-registry", daemon=True)
    thread.start()
    return thread


def start_local(root, origin, stop):
    if routing.check(device=origin):
        return None
    return start(lambda body: write_local(root, origin, body), stop)


def _downgrade_registry(data, level):
    """Drop delegation metadata first so Wave A hubs keep their confirmation fields."""
    from inbox import CONFIRMATION_FIELDS

    if level == 1:
        fields = {"delegated_from"}
        changed = data.pop("environment_id", None) is not None
    else:
        fields = {"milestone", "opening", "progress_eligible", "phase_at", *CONFIRMATION_FIELDS} - {"delegated_from"}
        changed = False
    for row in data["threads"]:
        for field in fields.intersection(row):
            del row[field]
            changed = True
    return changed


def start_remote(ssh, host, directory, origin):
    if not host or routing.check(host, origin, directory):
        raise ValueError("invalid registry routing")
    registry = quote(f"{directory}/thread-registry")
    command = (f"umask 077; mkdir -p {registry} && test ! -L {registry} && cd {registry} && chmod 700 . && "
               f'tmp=$(mktemp .{origin}.XXXXXXXX) && trap \'rm -f "$tmp"\' 0 && '
               f'cat > "$tmp" && mv -f "$tmp" {origin}.json')
    legacy_level, legacy_until = 0, 0.

    def publish(body):
        nonlocal legacy_level, legacy_until
        if relay_client.enabled():
            data = json.loads(body)
            minimum_level = legacy_level if time.monotonic() < legacy_until else 0
            rejection = None
            for level in range(3):
                changed = level == 0 or _downgrade_registry(data, level)
                if level < minimum_level or (level > minimum_level and not changed):
                    continue
                try:
                    relay_client.request([*ssh, host], "registry", data, timeout=30)
                except relay_client.RegistryRejected as exc:
                    rejection = exc
                else:
                    if level > minimum_level:
                        legacy_level, legacy_until = level, time.monotonic() + 300
                    return
            raise rejection
        subprocess.run([*ssh, host, command], input=body, capture_output=True, timeout=30, check=True)
    publish.timing_root = _timing_root()
    return start(publish, threading.Event())


def _timing_root():
    """Openings are timed on a speaking origin, beside the speaker's own logs."""
    if routing.settings.get("local_speaker") is False:
        return None
    return routing.ROOT
