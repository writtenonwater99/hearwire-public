"""Auto-quiet: threads that another agent started stay silent. stdlib only.

When an agent starts helpers (T3 threads it launches or delegates to), their replies are written
for that agent, not for the owner's ear. So a thread that an agent created is "background":

  * its replies are not spoken while the turn was asked for by an agent;
  * a turn the owner asked for (they typed or spoke into that thread) is spoken as usual;
  * permission announcements have a separate grace policy in permission_speech.py;
  * `voice on` typed by the owner in the thread makes it speak from then on; `voice off` undoes it.

Threads the owner created always speak, whoever sent the latest message. Subagents were already
silent. Setting in config.local.json:  "quiet_agent_threads": true | false   (default true)

Read-only on T3's database, like t3watch. Explicit Listen settings live in Hearwire's state.
On contention a recent automatic quiet judgment can carry over. Voice commands that change
lasting preferences still require confirmed authorship.
"""
import os
import hashlib
import json
import re
import sqlite3
import time
from pathlib import Path
from hub_store import make_directory
import hook_storage
from hook import db_budget
from t3_text import clean

LISTEN_DIR = os.path.expanduser("~/.hearwire/tts-listen")    # one empty file per thread set to speak
AGENT_SOURCES = ("mcp", "provider", "server")                # how T3 marks what an agent made
QUEUED = ("queued", "preparing")
DIGEST_AGE = 86400
DIGEST_LIMIT = 50
DIGEST_SWEEP = 3600
QUIET_CACHE_S = 120


def _metadata(folder, key, state_root=None):
    root = Path(LISTEN_DIR).parent if state_root is None else Path(state_root)
    return root / folder / hashlib.sha256(key.encode("utf-8")).hexdigest()


def _save(path, value, *, at=None):
    make_directory(path.parent, parents=True)
    with hook_storage.atomic_writer(path, mtime=at) as out:
        json.dump(value, out, ensure_ascii=True)
    if at is None:
        hook_storage.prune_metadata(path.parent)


def listen_mode(thread, *, state_root=None, strict=False):
    path = _metadata("tts-listen-remote", thread, state_root)
    try:
        # Progress is discretionary: an unreadable preference must silence it.
        present = (time.time() - path.stat().st_mtime <= hook_storage.METADATA_AGE
                   if strict else hook_storage.active_metadata(path))
        if present:
            value = json.loads(path.read_text(encoding="utf-8"))
            if value in ("on", "off"):
                return value
            if strict:
                return "off"
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        if strict:
            return "off"
    return "auto"


def set_listen_mode(thread, mode):
    path = _metadata("tts-listen-remote", thread)
    if mode == "auto":
        path.unlink(missing_ok=True)
    elif mode in ("on", "off"):
        _save(path, mode)
        if mode == "off":
            _remember_native_sessions(thread)
    else:
        raise ValueError("invalid Listen mode")


def _projection_metadata(folder, key, db=None):
    database = os.path.normcase(os.path.abspath(db or _db()))
    return _metadata(folder, database + "\0" + key)


def remembered_thread(session):
    if not isinstance(session, str) or not session:
        return None
    path = _projection_metadata("tts-native-threads", session)
    try:
        if hook_storage.active_metadata(path):
            thread = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(thread, str) and thread:
                return thread
    except (OSError, ValueError):
        pass
    return None


def remember_thread(session, thread):
    try:
        if remembered_thread(session) != thread:
            _save(_projection_metadata("tts-native-threads", session), thread)
    except (OSError, ValueError):
        pass


def _remember_native_sessions(thread):
    """Prime identity when Listen off is set, even before the first provider hook."""
    try:
        with db_budget.event(lambda _: None):
            con = _connect()
            if con is None:
                return
            try:
                sessions = con.execute(
                    "SELECT json_extract(payload_json, '$.nativeThreadRef.nativeId') "
                    "FROM orchestration_v2_projection_provider_threads WHERE thread_id = ? LIMIT 100",
                    (thread,)).fetchall()
            finally:
                con.close()
        for (session,) in sessions:
            if isinstance(session, str) and session:
                remember_thread(session, thread)
    except (OSError, sqlite3.Error, ValueError):
        pass


def _recent_quiet(path):
    try:
        age = time.time() - path.stat().st_mtime
        return 0 <= age < QUIET_CACHE_S
    except OSError:
        return False


def _cache_quiet(path, result):
    try:
        if result:
            _save(path, True, at=time.time())
            hook_storage.maintain_metadata(path.parent.parent, (path.parent,),
                                           marker_name="quiet-cache-sweep", interval=60,
                                           age=QUIET_CACHE_S)
        else:
            path.unlink(missing_ok=True)
    except OSError:
        pass


def mark_phone_thread(thread):
    _mark_phone("tts-phone-threads", thread)


def is_phone_thread(thread, *, state_root=None):
    return isinstance(thread, str) and hook_storage.active_metadata(_metadata("tts-phone-threads", thread, state_root))


def mark_phone_message(message):
    _mark_phone("tts-phone-messages", message)


def _mark_phone(folder, key):
    try:
        _save(_metadata(folder, key), True)
    except OSError:
        pass  # T3 already accepted the write; do not invite a duplicate retry.


def _phone_message(message):
    return isinstance(message, str) and hook_storage.active_metadata(_metadata("tts-phone-messages", message))


def record_quiet(thread, title, *, now=None):
    current = time.time()
    at = current if now is None else min(current, now)
    try:
        _save(_metadata("tts-quiet-digest", thread),
              dict(thread=thread, title=clean(title, 160), at=at), at=at)
        prune_digest()
    except (OSError, ValueError):
        pass


def prune_digest(*, now=None):
    root = Path(LISTEN_DIR).parent / "tts-quiet-digest"
    try:
        hook_storage.prune_metadata(root, age=DIGEST_AGE, limit=DIGEST_LIMIT, now=now)
    except OSError:
        pass


def maintain_digest(state):
    root = Path(LISTEN_DIR).parent / "tts-quiet-digest"
    hook_storage.maintain_metadata(state, (root,), marker_name="quiet-digest-sweep", interval=DIGEST_SWEEP,
                                   age=DIGEST_AGE, limit=DIGEST_LIMIT)


def quiet_digest(*, now=None):
    now = time.time() if now is None else now
    prune_digest(now=now)
    root = Path(LISTEN_DIR).parent / "tts-quiet-digest"
    entries = []
    try:
        for path in root.iterdir():
            try:
                if path.is_symlink() or not path.is_file() or path.stat().st_size > 2048:
                    continue
                row = json.loads(path.read_text(encoding="utf-8"))
                if (isinstance(row, dict) and isinstance(row.get("thread"), str)
                        and isinstance(row.get("title"), str) and type(row.get("at")) in (int, float)
                        and 0 <= now - row["at"] <= DIGEST_AGE):
                    entries.append(dict(row, title=clean(row["title"], 160)))
            except (OSError, ValueError):
                continue
    except OSError:
        pass
    return sorted(entries, key=lambda row: (row["at"], row["thread"]), reverse=True)[:DIGEST_LIMIT]


def _db():
    return os.path.join(os.environ.get("T3CODE_HOME") or os.path.expanduser("~/.t3"),
                        "userdata", "statev2.sqlite")


def _connect(db=None):
    db = db or _db()
    if not os.path.isfile(db):
        return None
    uri = "file:" + db.replace("\\", "/").replace("%", "%25").replace("?", "%3f").replace("#", "%23")
    con = db_budget.connect(uri + "?mode=ro")
    try:
        con.execute("PRAGMA query_only = 1")
    except sqlite3.Error:
        con.close()
        raise
    return con


def _by_agent(created_by, source):
    return created_by == "agent" and source in AGENT_SOURCES


def listen_path(thread):
    return os.path.join(LISTEN_DIR, re.sub(r"[^A-Za-z0-9_-]", "_", thread)[:200])


def _background(con, thread):
    row = con.execute(
        "SELECT json_extract(payload_json, '$.createdBy'), json_extract(payload_json, '$.creationSource'), "
        "json_extract(payload_json, '$.lineage.parentThreadId') "
        "FROM orchestration_v2_projection_threads WHERE thread_id = ?", (thread,)).fetchone()
    if hook_storage.active_metadata(_metadata("tts-phone-threads", thread)):
        return False
    if row:
        return row[0] == "agent" or row[1] in AGENT_SOURCES or bool(row[2])
    return None


def background(con, thread):
    """True when an agent created this thread, or it has a parent thread."""
    return bool(_background(con, thread))


def listening(thread):
    mode = listen_mode(thread)
    return mode == "on" or (mode == "auto" and hook_storage.active_metadata(listen_path(thread)))


def thread_background(thread, con=None, db=None):
    """Cache lineage independently of who asked for the current turn."""
    if hook_storage.active_metadata(_metadata("tts-phone-threads", thread)):
        return False
    cache = _projection_metadata("tts-lineage-cache", thread, db)
    try:
        own = con is None
        con = con if con is not None else _connect(db)
        if con is not None:
            try:
                result = _background(con, thread)
            finally:
                if own:
                    con.close()
            if result is not None:
                try:
                    _save(cache, result, at=time.time())
                    hook_storage.maintain_metadata(cache.parent.parent, (cache.parent,),
                                                   marker_name="lineage-cache-sweep", interval=60,
                                                   age=QUIET_CACHE_S)
                except OSError:
                    pass
                return result
    except (OSError, sqlite3.Error, ValueError) as exc:
        db_budget.note_error(exc)
    try:
        if _recent_quiet(cache):
            result = json.loads(cache.read_text(encoding="utf-8"))
            if type(result) is bool:
                return result
    except (OSError, ValueError):
        pass
    return None


_AUTO_MESSAGE_FLAGS = (
    "idleCompaction",
    "scheduledTaskId",
    "delegatedCompletion",
    "notification",
    "workflowScript",
    "senderThreadId",
)
_WORK_SLASH = frozenset({"/plan", "/boost", "/teamwork", "/grill-me", "/goal"})
_VOICE_CMD_RE = re.compile(r"^(?:\[(?:voice|hearwire)\]\s*)?voice\s+(?:on|off)[.!?]*$", re.I)


def trivial_prompt(text):
    """True for meta/housekeeping slash commands and voice toggles that shouldn't speak openings."""
    if not isinstance(text, str):
        return False
    stripped = text.strip()
    if not stripped:
        return False
    if _VOICE_CMD_RE.match(stripped):
        return True
    body = re.sub(r"^\[(?:voice|hearwire)\]\s*", "", stripped, flags=re.I)
    if body.startswith("/"):
        cmd = body.split(None, 1)[0].lower()
        return cmd not in _WORK_SLASH
    return False


def _json_obj(raw):
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except ValueError:
        return {}


def _run_payload(con, thread, run_id):
    try:
        row = con.execute(
            "SELECT payload_json FROM orchestration_v2_projection_runs WHERE run_id = ? AND thread_id = ?",
            (run_id, thread)).fetchone()
    except sqlite3.OperationalError as exc:
        if str(exc).lower().startswith(("no such column:", "no such table:")):
            return {}
        raise
    return _json_obj(row[0]) if row else {}


def _message_auto(msg):
    return any(msg.get(key) is not None for key in _AUTO_MESSAGE_FLAGS)


def _latest_started_run(con, thread):
    marks = ",".join("?" * len(QUEUED))
    row = con.execute("SELECT run_id FROM orchestration_v2_projection_runs WHERE thread_id = ? "
                      f"AND status NOT IN ({marks}) ORDER BY ordinal DESC LIMIT 1",
                      (thread, *QUEUED)).fetchone()
    return row[0] if row else None


def owner_asked(con, thread, run_id=None, require_evidence=False):
    """True when the owner wrote a message in this run (the latest started run when none is named)."""
    if run_id is None:
        run_id = _latest_started_run(con, thread)
        if not run_id:
            return not require_evidence
    run_meta = _run_payload(con, thread, run_id)
    run_delegated = run_meta.get("delegatedCompletion") is not None
    rows = con.execute(
        "SELECT payload_json, message_id FROM orchestration_v2_projection_messages "
        "WHERE run_id = ? AND thread_id = ? AND role = 'user'",
        (run_id, thread)).fetchall()
    if require_evidence:
        for raw, message in rows:
            msg = _json_obj(raw)
            if _message_auto(msg):
                continue
            by, src = msg.get("createdBy"), msg.get("creationSource")
            txt = str(msg.get("text") or "").lstrip().lower()
            voice_prefixed = by == "agent" and src == "mcp" and txt.startswith(("[voice] ", "[hearwire] "))
            if by == "user" and (src != "server" or not run_delegated):
                return True
            if _phone_message(message) or voice_prefixed:
                return True
        return False
    if not rows:
        return True
    for raw, message in rows:
        msg = _json_obj(raw)
        if _message_auto(msg):
            continue
        by, src = msg.get("createdBy"), msg.get("creationSource")
        if by == "user" and src == "server" and run_delegated:
            continue
        if not _by_agent(by, src) or _phone_message(message):
            return True
    return False


def owner_initiated_turn(con, thread, run_id=None, *, require_evidence=False):
    """Strict authorship & non-trivial prompt check for arming spoken thinking confirmations."""
    if run_id is None:
        run_id = _latest_started_run(con, thread)
        if not run_id:
            return not require_evidence
    try:
        trow = con.execute(
            "SELECT json_extract(payload_json, '$.lineage.parentThreadId') "
            "FROM orchestration_v2_projection_threads WHERE thread_id = ?",
            (thread,)).fetchone()
        if trow and trow[0] is not None and listen_mode(thread, strict=True) != "on":
            return False
    except sqlite3.OperationalError as exc:
        if not str(exc).lower().startswith(("no such column:", "no such table:", "no such function: json_extract")):
            raise
    run_meta = _run_payload(con, thread, run_id)
    if (run_meta.get("delegatedTaskId") is not None
            or run_meta.get("restartContinuationOfRunId") is not None):
        return False
    if not (owner_asked(con, thread, run_id, True) if require_evidence else owner_asked(con, thread, run_id)):
        return False
    run_delegated = run_meta.get("delegatedCompletion") is not None
    rows = con.execute(
        "SELECT payload_json, message_id FROM orchestration_v2_projection_messages "
        "WHERE run_id = ? AND thread_id = ? AND role = 'user'",
        (run_id, thread)).fetchall()
    if not rows:
        return not require_evidence
    owner_texts = []
    for raw, message in rows:
        msg = _json_obj(raw)
        if _message_auto(msg):
            continue
        by, src = msg.get("createdBy"), msg.get("creationSource")
        if by == "user" and src == "server" and run_delegated:
            continue
        txt = str(msg.get("text") or "").lstrip().lower()
        voice_prefixed = by == "agent" and src == "mcp" and txt.startswith(("[voice] ", "[hearwire] "))
        is_owner = (
            (by == "user")
            or _phone_message(message)
            or voice_prefixed
            or (not require_evidence and not _by_agent(by, src))
        )
        if is_owner:
            owner_texts.append(msg.get("text"))
    if not owner_texts:
        return False
    # Reject runs whose only owner-authored prompts are trivial slash commands or voice toggles.
    if all(isinstance(t, str) and trivial_prompt(t) for t in owner_texts):
        return False
    return True


def owner_wrote_last(thread, db=None, *, prompt=None):
    """Require an owner-authored projection row, matching the prompt for a voice command."""
    try:
        con = _connect(db)
        if con is None:
            return False
        try:
            select = ("SELECT json_extract(payload_json, '$.createdBy'), json_extract(payload_json, '$.text'), "
                      "run_id, {} FROM orchestration_v2_projection_messages WHERE thread_id = ? AND role = 'user' "
                      "ORDER BY created_at DESC LIMIT 1")
            try:
                row = con.execute(select.format("message_id"), (thread,)).fetchone()
            except sqlite3.OperationalError as exc:
                if "no such column: message_id" not in str(exc):
                    raise
                row = con.execute(select.format("NULL"), (thread,)).fetchone()
            if not row or (row[0] != "user" and not _phone_message(row[3])):
                return False
            if prompt is None:
                return True
            if not isinstance(row[1], str) or row[1].strip() != prompt:
                return False
            run = con.execute(
                "SELECT run_id FROM orchestration_v2_projection_runs WHERE thread_id = ? "
                "ORDER BY ordinal DESC LIMIT 1", (thread,)).fetchone()
            return bool(run and run[0] == row[2])
        finally:
            con.close()
    except (OSError, sqlite3.Error, ValueError) as exc:
        db_budget.note_error(exc)
        return False


def silent(thread, enabled=True, con=None, run_id=None, db=None):
    """Honor Listen first, then use the last automatic judgement only on contention."""
    if not isinstance(thread, str) or not thread:
        return False
    cached = _projection_metadata("tts-quiet-cache", thread, db)
    try:
        mode = listen_mode(thread)
        if mode != "auto":
            return mode == "off"
        if not enabled:
            return False
        if hook_storage.active_metadata(_metadata("tts-phone-threads", thread)):
            return False
        if hook_storage.active_metadata(listen_path(thread)):
            return False
        own = con is None
        con = con if con is not None else _connect(db)
        if con is None:
            return False
        try:
            created = thread_background(thread, con, db)
            if created is None and db_budget.blocked():
                return _recent_quiet(cached)
            result = bool(created) and not owner_asked(con, thread, run_id)
        finally:
            if own:
                con.close()
        _cache_quiet(cached, result)
        return result
    except Exception as exc:
        db_budget.note_error(exc)
        return (db_budget.blocked() or db_budget.busy(exc)) and _recent_quiet(cached)


def set_listen(thread, on):
    """`voice on` / `voice off` for a background thread: speak from now on, or go back to quiet."""
    path = listen_path(thread)
    try:
        if on:
            make_directory(Path(LISTEN_DIR), parents=True)
            with open(path, "a", encoding="utf-8"):
                pass
            os.utime(path, None)
            hook_storage.prune_metadata(LISTEN_DIR)
        else:
            os.remove(path)
    except OSError:
        pass
