"""Permission speech on the originating machine. Native decisions and inbox state are separate."""

from contextlib import ExitStack, contextmanager, nullcontext
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
import uuid

from hub_store import make_directory
import hook_storage
import quiet
from hook import db_budget
from settings_lock import settings_lock
from t3_text import clean

COOLDOWN = 30
OWNER_OPEN_S = 60
LOCK_WAIT_S = .2
LOCK_RETRY_S = .1
PROJECTION_RETRY_S = 1
MAX_CHECKERS = 16
LATE = 5
HISTORY = 86400
MAX_REQUESTS = 32
RESOLUTION = frozenset(("PostToolUse", "PostToolUseFailure", "PermissionDenied",
                        "SubagentStop", "Stop", "Interrupt", "SessionEnd", "UserPromptSubmit"))
NOTICE = "hearwire_permission"
FOLLOWUP = "hearwire_permission_waiting"
UNCERTAIN = "hearwire_permission_uncertain"
REMINDERS = (FOLLOWUP, UNCERTAIN)
KEY = re.compile(r"[0-9a-f]{64}")


def settings(config):
    mode = config.get("speak_child_permissions")
    delay = config.get("child_permission_grace_s")
    return (mode if mode in ("now", "after_grace", "never") else "after_grace",
            delay if type(delay) in (int, float) and 1 <= delay <= 120 else 20)


def _digest(*values):
    raw = json.dumps(values, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("ascii")).hexdigest()


def _id(event, *names):
    for name in names:
        value = event.get(name)
        if isinstance(value, str) and 0 < len(value) <= 256:
            return value
    return ""


def _tool(event):
    name, args = event.get("tool_name"), event.get("tool_input")
    if isinstance(name, str) and isinstance(args, dict):
        # Descriptions are display text and can differ between Codex hook stages.
        return _digest(name, {k: v for k, v in args.items() if k != "description"})
    return ""


def _scope(event):
    return [_id(event, "session_id"), _id(event, "agent_id"), _id(event, "turn_id")]


def _folder(speak):
    return Path(speak.STATE) / "permission-speech"


@contextmanager
def _lock(path, timeout, *, guard=None):
    deadline = time.monotonic() + timeout
    with ExitStack() as stack:
        while True:
            try:
                with settings_lock(guard) if guard is not None else nullcontext():
                    stack.enter_context(settings_lock(path))
                break
            except FileExistsError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(.01, remaining))
        yield


@contextmanager
def _record(speak, key, *, create=True):
    folder = _folder(speak)
    if create:
        make_directory(folder, parents=True)
    path = folder / key
    with _lock(path, LOCK_WAIT_S, guard=folder / "record-locks"):
        try:
            raw = path.read_text(encoding="utf-8")
            record = json.loads(raw)
        except FileNotFoundError:
            if not create:
                raise
            raw = ""
            record = dict(requests=[], spoken=None, worker=None, until=0)
        fallback = _fold_fallback(path, record)
        yield record
        updated = json.dumps(record, separators=(",", ":"))
        if updated != raw:
            with hook_storage.atomic_writer(path) as stream:
                stream.write(updated)
        if fallback is not None:
            try:
                fallback.unlink(missing_ok=True)
            except OSError:
                pass


def _receipt_io_path(path):
    # The record key and worker token can put this receipt beyond Windows MAX_PATH.
    if os.name != "nt":
        return path
    name = os.path.abspath(path)
    if name.startswith(("\\\\?\\", "\\\\.\\")):
        return Path(name)
    if name.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + name[2:])
    return Path("\\\\?\\" + name)


def _fallback_path(path, worker):
    return _receipt_io_path(path.with_name(path.name + ".fallback-" + worker))


def _fold_fallback(path, record):
    worker = record["worker"]
    if not worker:
        return None
    fallback = _fallback_path(path, worker)
    try:
        notice = json.loads(fallback.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    keys = notice.get("keys") or [notice["key"]]
    items = [row for row in record["requests"] if row["key"] in keys]
    if items:
        _mark_spoken(record, items, notice["at"], keep_worker=notice["resume"])
    return fallback


def _prune(speak, folder, now):
    marker = Path(speak.STATE) / "permission-speech-sweep"
    try:
        if now - marker.stat().st_mtime < 3600:
            return
    except FileNotFoundError:
        pass
    for path in folder.iterdir():
        if KEY.fullmatch(path.name):
            try:
                if now - path.stat().st_mtime > HISTORY:
                    # Guard opens during retirement so no contender can acquire an
                    # unlinked inode. Windows needs the key handle closed to unlink.
                    with settings_lock(folder / "record-locks"):
                        with settings_lock(path):
                            if now - path.stat().st_mtime <= HISTORY:
                                continue
                            path.unlink()
                        path.with_name(path.name + ".hearwire.lock").unlink(missing_ok=True)
                continue
            except (OSError, ValueError):
                pass
        if re.fullmatch(r"[0-9a-f]{64}\.fallback-[0-9a-f]{32}", path.name):
            path = _receipt_io_path(path)
            try:
                if now - path.stat().st_mtime > HISTORY:
                    path.unlink(missing_ok=True)
            except OSError:
                pass
    marker.touch()


def _alive(pid):
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenProcess(0x100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER: no such PID
        try:
            return kernel.WaitForSingleObject(handle, 0) != 0
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _checkers(path):
    try:
        entries = json.loads(path.read_text(encoding="ascii"))
    except FileNotFoundError:
        return []
    if (not isinstance(entries, list) or len(entries) > MAX_CHECKERS
            or any(not isinstance(row, list) or len(row) != 2
                   or type(row[0]) is not int or not 0 < row[0] < 2**31 or not isinstance(row[1], str)
                   for row in entries)):
        raise ValueError("Invalid permission checker list")
    return entries


def _launch_checker(speak, key, worker):
    path = _folder(speak) / "checkers.json"
    try:
        # Serialize only the start and publication of a PID. Sleeping checkers
        # hold no lock, and a slow or suspended process still occupies its slot.
        with _lock(path, LOCK_WAIT_S):
            active = [entry for entry in _checkers(path) if _alive(entry[0])]
            overflow = path.with_name("checker-overflow")
            if len(active) >= MAX_CHECKERS:
                if not overflow.exists():
                    overflow.touch()
                    speak.log("permission checker: overflow")
                return False
            overflow.unlink(missing_ok=True)
            script = Path(speak.__file__).resolve()
            process = speak.detach([sys.executable, str(script), "--permission-check", key, worker],
                                   breakaway=True)
            try:
                with hook_storage.atomic_writer(path) as out:
                    json.dump(active + [[process.pid, worker]], out)
            except (OSError, ValueError):
                try:
                    process.terminate()
                except OSError:
                    pass
                raise
        return True
    except (OSError, ValueError) as exc:
        speak.log(f"permission checker: {type(exc).__name__}")
        return False


def _utc(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _seconds(stamp):
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def _pending(thread, since):
    """Only the origin's live projection can say a T3 permission still needs an answer."""
    try:
        with db_budget.event(lambda _: None):
            con = quiet._connect()
            if con is None:
                return None
            try:
                rows = con.execute(
                    "SELECT q.created_at, q.runtime_request_id, q.provider_turn_id, "
                    "json_extract(t.payload_json, '$.nativeTurnRef.nativeId'), "
                    "json_extract(q.payload_json, '$.nativeRequestRef.driver'), "
                    "json_extract(q.payload_json, '$.nativeRequestRef.nativeId'), "
                    "json_extract(n.payload_json, '$.nativeItemRef.nativeId') "
                    "FROM orchestration_v2_projection_runtime_requests q "
                    "LEFT JOIN orchestration_v2_projection_provider_turns t ON t.provider_turn_id = q.provider_turn_id "
                    "LEFT JOIN orchestration_v2_projection_nodes n ON n.node_id = q.node_id "
                    "WHERE q.thread_id = ? AND q.status = 'pending' AND q.created_at >= ? "
                    "AND q.kind NOT IN ('user_input', 'elicitation', 'question') "
                    "ORDER BY q.created_at, q.runtime_request_id LIMIT 64", (thread, _utc(since))).fetchall()
            finally:
                con.close()
        return [(_seconds(at), key, turn, native_turn, driver, native, tool)
                for at, key, turn, native_turn, driver, native, tool in rows]
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
        return None


def _candidates(item, pending):
    turn = item["scope"][2]
    driver = "claudeAgent" if item["source"] == "claude" else item["source"]
    for row in pending:
        at, request, projected_turn, native_turn, provider, native, tool = row
        if at < item["at"] - 2 or (provider and provider != driver):
            continue
        if turn and turn not in (projected_turn, native_turn):
            continue
        if item["native"] and item["native"] not in (request, native, tool):
            continue
        yield row


def _match_pending(items, pending):
    """Reserve explicit matches, then give each ID-less hook its own nearest row."""
    by_runtime = {row[1]: row for row in pending}
    matches, claimed = {}, set()
    unidentified = []
    for item in items:
        if item["native"]:
            runtime = item.get("runtime")
            row = by_runtime.get(runtime) if runtime else next(_candidates(item, pending), None)
            if row is not None:
                # Native tool and request IDs can explicitly identify the same projection row.
                matches[item["key"]] = row
                claimed.add(row[1])
        else:
            unidentified.append(item)

    options, order = {}, []
    for item in unidentified:
        runtime = item.get("runtime")
        if not runtime:
            order.append(item)
        elif runtime in by_runtime and runtime not in claimed:
            matches[item["key"]] = by_runtime[runtime]
            claimed.add(runtime)

    for item in order:
        available = [row for row in _candidates(item, pending) if row[1] not in claimed]
        if available:
            options[item["key"]] = sorted(available, key=lambda row: (abs(row[0] - item["at"]), row[1]))
    assigned = {}

    def assign(key, seen):
        for row in options[key]:
            runtime = row[1]
            if runtime in seen:
                continue
            seen.add(runtime)
            other = assigned.get(runtime)
            if other is None or assign(other, seen):
                assigned[runtime] = key
                matches[key] = row
                return True
        return False

    # Prefer the closest times. Reassign only when that allows another hook to match.
    order = [item for item in order if item["key"] in options]
    order.sort(key=lambda item: abs(options[item["key"]][0][0] - item["at"]))
    for item in order:
        assign(item["key"], set())
    return matches


def observe(speak, event, source):
    """Clear only the matching local tool, subagent or ended turn."""
    if (event.get("hook_event_name") not in RESOLUTION or os.environ.get("T3CODE_THREAD_ID")
            or os.environ.get("HEARWIRE_FROM_RELAY") or os.environ.get(speak.DEFER_ENV)):
        return
    kind, scope = event["hook_event_name"], _scope(event)
    if not scope[0]:
        return
    # Native records are keyed by session ID. T3 rows are resolved from their
    # projection, so tool hooks do not need a T3 database lookup.
    key = _digest(scope[0])
    if not (_folder(speak) / key).is_file():
        return
    try:
        with _record(speak, key, create=False) as record:
            for item in record["requests"]:
                if (not item["t3"] and item["source"] == source and item["state"] != "done"
                        and _settles(kind, scope, event, item)):
                    item["state"] = "done"
    except (OSError, ValueError, TypeError):
        pass


def _settles(kind, scope, event, item):
    sid, agent, turn = item["scope"]
    if sid != scope[0]:
        return False
    if kind == "SessionEnd":
        return True
    if kind in ("Stop", "Interrupt") and not scope[1]:
        return not turn or not scope[2] or turn == scope[2]
    if agent != scope[1]:
        return False
    if kind in ("SubagentStop", "UserPromptSubmit"):
        return True
    if turn and scope[2] and turn != scope[2]:
        return False
    if item["native"] and item["native"] == _id(event, "tool_use_id", "tool_call_id", "request_id"):
        return True
    if item["native"] and not (item.get("codex_request_id") and item["tool"]):
        return False
    return not item["tool"] or item["tool"] == _tool(event)


def _notice(speak, event, source, item, script, followup=False):
    title = item["title"]
    flavor = (UNCERTAIN if item.get("uncertain") else FOLLOWUP) if followup else NOTICE
    base = _wording(source, flavor, item.get("count", 1))
    place = f" in {title}" if title else ""
    machine = clean(speak.FORWARD_ME, 120)
    message = base + place + (f" on {machine}." if machine else ".")
    # Reuse the registered PermissionRequest envelope. No input, request ID or
    # deferred marker is sent to a peer. Old peers can still play the generic cue.
    payload = dict(hook_event_name="PermissionRequest", session_id=item["scope"][0], _title=title, _nick=item["nick"],
                   notification_type=flavor,
                   notification_message=message)
    if item["t3"]:
        payload["_thread"] = item["thread"]
    for key in ("cwd", "transcript_path"):
        if isinstance(event.get(key), str):
            payload[key] = event[key]
    if not followup and speak.defer(payload, script):
        return
    forwarded = (speak.forward_if_owned_elsewhere(payload, source) if source == "codex"
                 else speak.forward_if_owned_elsewhere(payload))
    if not forwarded:
        render(speak, payload, source)


def _wording(source, flavor, count=1):
    if count > 1 and flavor in REMINDERS:
        verb = "are waiting for" if flavor == FOLLOWUP else "may still need"
        return f"{count} requests {verb} permission"
    base = "Codex" if source == "codex" else "Claude"
    if flavor == FOLLOWUP:
        return base + " is still waiting for permission"
    if flavor == UNCERTAIN:
        return base + " may still need permission"
    return base + " needs permission"


def render(speak, event, source):
    flavor = event.get("notification_type")
    # Read the count from our fixed wording so the relay envelope is unchanged.
    message = event.get("notification_message")
    count = 1
    if flavor in REMINDERS and isinstance(message, str):
        match = re.match(r"([1-9][0-9]?) requests ", message)
        if match:
            candidate = int(match[1])
            if 2 <= candidate <= MAX_REQUESTS and message.startswith(_wording(source, flavor, candidate)):
                count = candidate
    base = _wording(source, flavor, count)
    title = clean(event.get("_title"), 120)
    if flavor in REMINDERS and title:
        base += " in " + title
    origin = event.get("_origin")
    if (flavor in (NOTICE, *REMINDERS) and os.environ.get("HEARWIRE_FROM_RELAY") and isinstance(origin, str)
            and origin and (origin != speak.FORWARD_ME or os.environ.get("HEARWIRE_PHONE_LINE"))):
        if title and flavor == NOTICE:
            base += " in " + title
        base += " on " + clean(origin, 120)
    session = None if source == "codex" else event.get("session_id")
    speak.enqueue(base + ".", kind="notify", session=session, who=speak.ident(event, source),
                  _policy_priority="permission")


def _mark_spoken(record, items, now, *, keep_worker=True):
    for item in items:
        item["state"] = "spoken"
    next_due = []
    for row in record["requests"]:
        if row["state"] != "waiting":
            continue
        if row.get("owner") and keep_worker:
            row["due"] = max(row["due"], now + COOLDOWN)
            next_due.append(row["due"])
        else:
            row["state"] = "done"
    record["spoken"] = now
    if next_due and record["worker"]:
        deadline = min(next_due)
        record["until"] = deadline + LATE
        return deadline - now
    record["worker"] = None
    return None


def intercept(speak, event, source, script, *, now=None):
    if os.environ.get("HEARWIRE_FROM_RELAY") or os.environ.get(speak.DEFER_ENV):
        return False
    thread, t3 = speak._thread_key(event)
    if not thread:
        return False
    mode, grace = settings(speak.routing.settings)
    now = time.time() if now is None else now
    child = bool(event.get("agent_id")) or (t3 and quiet.thread_background(thread) is True)
    if quiet.listening(thread):
        child = False
    if child and mode == "never":
        return True
    defer = child and mode == "after_grace"
    scope = _scope(event)
    call = _id(event, "tool_use_id", "tool_call_id")
    native = call or _id(event, "request_id")
    tool = _tool(event)
    request = _digest(source, scope, native or tool)
    key = _digest(thread)
    who = speak.ident(event, source)
    item = dict(key=request, thread=thread, t3=t3, source=source, scope=scope, native=native, tool=tool,
                codex_request_id=bool(source == "codex" and native and not call), owner=not child,
                title=who["title"], nick=who["nick"], at=now, grace=grace, due=now + grace, state="waiting")
    immediate = None
    try:
        with _record(speak, key) as record:
            rows = [row for row in record["requests"] if now - row["at"] < HISTORY]
            last = record["spoken"]
            cooling = last is not None and now < last + COOLDOWN
            spoken = [row for row in rows if row["state"] == "spoken"]
            for row in spoken:
                if row.get("owner") and now - row["at"] >= OWNER_OPEN_S:
                    row["state"] = "done"
            spoken = [row for row in spoken if row["state"] == "spoken"]
            if t3 and spoken and (item["owner"] or not cooling):
                relevant = spoken + [row for row in rows if row["t3"] and row["state"] == "waiting"]
                pending = _pending(thread, min(row["at"] for row in relevant) - 2)
                if pending is not None:
                    matches = _match_pending(relevant, pending)
                    for row in spoken:
                        if row["key"] not in matches:
                            row["state"] = "done"
            if any(row["key"] == request and (native or row["state"] != "done" or now - row["at"] < COOLDOWN)
                   for row in rows):
                record["requests"] = rows
                return True
            if item["owner"] and native and not cooling:
                for row in spoken:
                    if row.get("owner") and row["native"] and native != row["native"]:
                        row["state"] = "done"
            open_notice = any(row["state"] == "spoken" for row in rows)
            owner_waits = item["owner"] and cooling and open_notice
            if owner_waits:
                item.update(due=last + COOLDOWN, grace=0)
                defer = True
            if not owner_waits and (open_notice or (cooling and not item["owner"])):
                item["state"] = "done"
            else:
                if defer and (not record["worker"] or now > record["until"]):
                    worker = uuid.uuid4().hex
                    defer = _launch_checker(speak, key, worker)
                    if defer:
                        record.update(worker=worker, until=item["due"] + LATE)
                    else:
                        record["worker"] = None
                if not defer:
                    immediate = item
                    record["requests"] = rows
                    _mark_spoken(record, [item], now)
            # Keep active entries ahead of old duplicate receipts.
            rows.append(item)
            record["requests"] = sorted(rows, key=lambda row: ("done", "waiting", "spoken").index(row["state"]))[
                -MAX_REQUESTS:]
    except (OSError, ValueError, TypeError):
        return False  # A request we could not record must keep the immediate path.
    try:
        if immediate:
            _notice(speak, event, source, immediate, script)
        _prune(speak, _folder(speak), now)
    except (OSError, ValueError, TypeError) as exc:
        speak.log(f"permission speech: {type(exc).__name__}")
    return True


def _ready(speak, record, now, *, contended=False):
    """Collect the pending owner requests due together, or one eligible child request."""
    waiting = [row for row in record["requests"] if row["state"] == "waiting"]
    ready, deadlines = [], []
    queried, matches = False, None
    off = os.path.exists(speak.OFF)
    for item in sorted(waiting, key=lambda row: row["due"]):
        deadline = item["due"]
        if now < item["at"] or now > deadline + LATE or off:
            item["state"] = "done"
            continue
        if now < deadline:
            deadlines.append(deadline)
            continue
        if ready and not item["owner"]:
            continue
        if item["t3"]:
            if not queried:
                relevant = [row for row in record["requests"] if row["t3"]
                            and (row["state"] == "spoken" or
                                 row["state"] == "waiting" and row["at"] <= now <= row["due"] + LATE)]
                pending = _pending(item["thread"], min(row["at"] for row in relevant) - 2)
                matches = _match_pending(relevant, pending) if pending is not None else None
                queried = True
            if matches is None:
                if not contended and not item.get("rechecked"):
                    item.update(rechecked=True, due=now + PROJECTION_RETRY_S)
                    deadlines.append(item["due"])
                    continue
                item["uncertain"] = True
            else:
                match = matches.get(item["key"])
                if match is None:
                    item["state"] = "done"
                    continue
                at, runtime, *_ = match
                item["runtime"] = runtime
                if now < at + item["grace"]:
                    item["due"] = at + item["grace"]
                    deadlines.append(item["due"])
                    continue
        ready.append(item)
        if not item["owner"]:
            break
    return ready, deadlines


def _reminder(items, *, uncertain=False):
    requests = set()
    for item in items:
        # Only native IDs prove that two different hook keys represent one request.
        runtime = item.get("runtime") if item["native"] else None
        requests.add(("runtime", runtime) if runtime else ("hook", item["key"]))
    return dict(items[0], count=len(requests), uncertain=uncertain or any(item.get("uncertain") for item in items))


def _step(speak, key, worker, now, *, require_registered=False):
    """Return (seconds to next check, notice). Caller sleeps only outside the lock."""
    with _record(speak, key, create=False) as record:
        if record["worker"] != worker:
            return None, None
        if require_registered:
            registry = _folder(speak) / "checkers.json"
            with _lock(registry, LOCK_WAIT_S):
                if not any(token == worker for _, token in _checkers(registry)):
                    return None, None  # Parent was killed before publishing the checker.
        ready, deadlines = _ready(speak, record, now)
        if ready:
            return _mark_spoken(record, ready, now), _reminder(ready)
        if deadlines:
            deadline = min(deadlines)
            record["until"] = deadline + LATE
            return deadline - now, None
        record["worker"] = None
        return None, None


def _contended_notice(speak, key, worker, clock, sleep, require_registered):
    """Fail toward an uncertain notice when we cannot claim the record under its lock."""
    path = _folder(speak) / key
    fallback = _fallback_path(path, worker)
    if fallback.exists():
        return
    if require_registered and not any(token == worker for _, token in _checkers(path.with_name("checkers.json"))):
        return
    while not os.path.exists(speak.OFF):
        now = clock()
        record = json.loads(path.read_text(encoding="utf-8"))
        if record["worker"] != worker:
            return
        ready, deadlines = _ready(speak, record, now, contended=True)
        if not ready:
            if not deadlines:
                return
            sleep(min(deadlines) - now)
            continue
        # The next record holder folds in the receipt for every included request.
        resume = _mark_spoken(record, ready, now) is not None
        with hook_storage.atomic_writer(fallback) as stream:
            json.dump(dict(keys=[item["key"] for item in ready], at=now, resume=resume), stream)
        item = _reminder(ready, uncertain=True)
        _notice(speak, {}, item["source"], item, None, followup=True)
        return resume


def check(speak, key, worker, *, clock=time.time, sleep=time.sleep, require_registered=False):
    if not KEY.fullmatch(key) or not re.fullmatch(r"[0-9a-f]{32}", worker):
        return
    try:
        while True:
            try:
                wait, item = _step(speak, key, worker, clock(), require_registered=require_registered)
            except FileExistsError:
                sleep(LOCK_RETRY_S)
                try:
                    wait, item = _step(speak, key, worker, clock(), require_registered=require_registered)
                except FileExistsError:
                    if not _contended_notice(speak, key, worker, clock, sleep, require_registered):
                        return
                    require_registered = False
                    sleep(COOLDOWN)
                    continue
            require_registered = False
            if item:
                _notice(speak, {}, item["source"], item, None, followup=True)
            if wait is None:
                return
            sleep(wait)
    except (OSError, ValueError, TypeError):
        pass
