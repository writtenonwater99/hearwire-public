"""Local terminal lifecycle state. Only explicitly selected metadata crosses this boundary."""
import json
import os
from pathlib import Path, PureWindowsPath
import re
import sqlite3
import stat
import time
import uuid
from contextlib import ExitStack, closing
from datetime import datetime
from hub_store import make_directory
import hook_storage
from t3_text import clean

ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9:_.-]{0,199}")
DB_NAME = "inbox-terminal.sqlite"
LIMIT = 200
MILESTONE_SECONDS = 30
START_CONFIRMATION = "Your request has started."
MARKUP = re.compile(r"[<>`\[\]*]|(?:[a-z][a-z0-9+.\-]*://|\bwww\.)", re.I)


def valid_milestone_text(text):
    from speakability import sentences

    return (isinstance(text, str) and 0 < len(text) <= 180 and text == text.strip()
            and text.isprintable() and any(char.isalnum() for char in text)
            and not MARKUP.search(text) and len(sentences(text)) == 1)


def label(value):
    return " ".join(value.split())[:120] if isinstance(value, str) else ""


def transcript_path(raw, source, sid):
    if (not isinstance(raw, str) or not raw or len(raw) > 500
            or raw.replace("\\", "/").startswith("//") or "\x00" in raw
            or not isinstance(sid, str) or not ID.fullmatch(sid)):
        return None
    path = Path(raw)
    if not path.is_absolute() or path.suffix != ".jsonl" or ".." in path.parts:
        return None
    if os.name == "nt" and not re.fullmatch(r"[A-Za-z]:", path.drive):
        return None
    if os.name == "nt" and any(
        ":" in part or part.endswith((" ", ".")) or PureWindowsPath(part).is_reserved()
        for part in path.parts[1:]
    ):
        return None
    if source == "claude" and path.stem in (sid, "agent-" + sid):
        root = Path(os.getenv("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
    elif source == "codex" and (path.stem == sid or
                                (path.stem.startswith("rollout-") and path.stem.endswith("-" + sid))):
        root = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex") / "sessions"
    else:
        return None
    if not path.is_relative_to(root):
        return None
    try:
        for component in (*reversed(path.parents), path):
            info = component.lstat()
            if (stat.S_ISLNK(info.st_mode) or
                    getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                return None
        return str(path) if stat.S_ISREG(info.st_mode) else None
    except (ValueError, OSError):
        return None


def transcript_tail(raw, agent, thread, *, tail_bytes=4_000_000):
    """Read only a bounded tail of the verified session file on its owning machine."""
    accepted = transcript_path(raw, agent, thread)
    if not accepted:
        return None
    path = Path(accepted)
    try:
        with ExitStack() as stack:
            if os.name == "nt":
                from mcp_backend import _verify_windows_handle

                stream = stack.enter_context(path.open("rb"))
                _verify_windows_handle(stream, path)
            else:
                flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                parent = os.open(path.anchor, flags)
                stack.callback(os.close, parent)
                for component in path.parts[1:-1]:
                    parent = os.open(component, flags, dir_fd=parent)
                    stack.callback(os.close, parent)
                fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                stream = stack.enter_context(os.fdopen(fd, "rb"))
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return None
            stream.seek(max(0, info.st_size - tail_bytes))
            return stream.read(tail_bytes)
    except (ValueError, OSError):
        return None


def phase_for(event):
    kind = event.get("hook_event_name")
    if kind == "Notification":
        return "needs" if event.get("notification_type") in ("permission_prompt", "elicitation_dialog") else None
    return {"SessionStart": "idle", "UserPromptSubmit": "working", "PermissionRequest": "needs",
            "Elicitation": "needs", "Stop": "finished", "Interrupt": "finished", "SubagentStart": "working",
            "SubagentStop": "finished"}.get(kind)


def tool_milestone(event, source):
    """Only provider-confirmed outcomes of native edit tools. Never retain inputs or output."""
    kind, tool = event.get("hook_event_name"), event.get("tool_name")
    if source == "claude" and tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
        if kind == "PostToolUseFailure":
            return "The file edit did not complete."
        if kind == "PostToolUse":
            return "The file edit is complete."
    if source == "codex" and kind == "PostToolUse" and tool == "apply_patch":
        # Codex also calls PostToolUse on failure. Only use an explicit exit status.
        result = event.get("tool_response")
        meta = result.get("metadata") if isinstance(result, dict) else None
        code = meta.get("exit_code") if isinstance(meta, dict) else None
        if type(code) is int:
            return "The file edit is complete." if code == 0 else "The file edit did not complete."
    return None


def capture(event, source, state, thread_key, *, milestone=None):
    try:
        phase = phase_for(event)
        if (not phase and not milestone) or event.get("version") == 1 or any(os.getenv(k) for k in
                ("HEARWIRE_FROM_RELAY", "HEARWIRE_DEFERRED", "T3CODE_THREAD_ID")):
            return
        sid = event.get("session_id")
        if not isinstance(sid, str) or not ID.fullmatch(sid) or thread_key(event)[1]:
            return
        parent = event.get("parent_session_id")
        child = event.get("agent_id")
        if event.get("hook_event_name") in ("SubagentStart", "SubagentStop") and not child:
            return
        if child:
            if not isinstance(child, str) or not ID.fullmatch(child):
                return
            parent, sid = sid, child
        at = time.time()
        # Claude's prompt_id is shared by prompt and tool events; turn_id is
        # available on some events only. Codex provides turn_id.
        turn = (event.get("prompt_id") if source == "claude" else None) or event.get("turn_id")
        turn = turn if isinstance(turn, str) and ID.fullmatch(turn) else None
        if milestone:
            if not turn or child or parent:
                return
            item = dict(sid=sid, at=at, source=source, turn=turn, milestone=milestone)
        else:
            cwd = event.get("cwd")
            project = label(clean(re.split(r"[\\/]", cwd.rstrip("/\\"))[-1], 256)) if isinstance(cwd, str) else ""
            model = event.get("model")
            model = label(clean(model.get("id") if isinstance(model, dict) else model, 256))
            path = transcript_path(event.get("agent_transcript_path") if child else event.get("transcript_path"), source, sid)
            parent = parent if isinstance(parent, str) and ID.fullmatch(parent) and sid != parent else None
            item = dict(sid=sid, source=source, at=at, phase=phase, project=project, model=model,
                        parent=parent, path=path, turn=turn)
            if (event.get("hook_event_name") == "UserPromptSubmit" and turn and not child and not parent
                    and isinstance(event.get("prompt"), str) and event["prompt"].strip()):
                from hook import quiet

                if quiet.trivial_prompt(event["prompt"]):
                    item["trivial_prompt"] = True
                else:
                    item["prompt_start"] = True
                    from thinking_opening import shape_prompt_confirmation

                    shaped = shape_prompt_confirmation(event["prompt"], thread_title=project)
                    if shaped:
                        item["prompt_opening"] = shaped
            if phase == "working" and os.getenv("HEARWIRE_MODE", "final") != "final":
                item["streaming"] = True
        directory = Path(state) / "terminal-pending"
        make_directory(directory, parents=True)
        name = hook_storage.queue_name(time.time_ns()) + ".json"
        with hook_storage.atomic_writer(directory / name) as out:
            json.dump(item, out)
        hook_storage.maintain_metadata(state, (directory,), marker_name="terminal-pending-sweep",
                                       interval=60, age=86400, limit=2000)
    except (OSError, RuntimeError, ValueError, TypeError):
        pass  # Hooks must remain silent even if local state is unavailable.


def _set_milestone(db, record, text, at):
    previous = record.get("milestone")
    if previous and (previous["at"] >= at or previous["text"] == text):
        return
    record["milestone"] = dict(text=text, at=at, revision=record["revision"])
    db.execute("UPDATE threads SET record=? WHERE id=?", (json.dumps(record), record["thread"]))


def _set_opening(db, record, text, at):
    """One public opening per observed prompt. An identical retry keeps its timestamp."""
    previous = record.get("opening")
    if previous:
        if previous["text"] != text:
            raise ValueError("this turn already has an opening")
        return previous
    if (record.get("_streaming") or not record.get("_turn")
            or not 0 <= at - record["at"] <= MILESTONE_SECONDS
            or not 0 <= time.time() - at <= MILESTONE_SECONDS):
        raise ValueError("this turn no longer accepts an opening")
    opening = record["opening"] = dict(text=text, at=at, revision=record["revision"])
    db.execute("UPDATE threads SET record=? WHERE id=?", (json.dumps(record), record["thread"]))
    return opening


def _apply(db, item, filename):
    sid, at = item["sid"], item["at"]
    row = db.execute("SELECT record FROM threads WHERE id=?", (sid,)).fetchone()
    prev = json.loads(row[0]) if row else {}
    if "milestone" in item:
        if (prev.get("phase") == "working" and prev["agent"] == item["source"]
                and prev.get("_turn") == item["turn"] and prev["at"] <= at and not prev.get("parent")
                and valid_milestone_text(item["milestone"])):
            _set_milestone(db, prev, item["milestone"], at)
        return
    phase = item["phase"]
    if prev and (phase == "idle" or prev["at"] > at or prev.get("_pending") == filename):
        return
    turn = item["turn"]
    if (item["source"] == "codex" and phase == "finished" and prev.get("phase") == "working" and turn
            and prev.get("_turn") and prev["_turn"] != turn):
        return  # A delayed Stop or Interrupt from the preceding prompt.
    changed = phase != prev.get("phase") or (turn and turn != prev.get("_turn"))
    if phase == "working" and not turn:
        changed = True
    record = dict(thread=sid, title=item["project"] or prev.get("title") or item["source"],
                  project=item["project"] or prev.get("project", ""), agent=item["source"],
                  model=item["model"] or prev.get("model", ""), parent=item["parent"] or prev.get("parent"),
                  at=at, phase=phase, t3=False, _pending=filename,
                  _turn=turn if phase == "working" else turn or prev.get("_turn"),
                  revision=uuid.uuid4().hex if changed else prev["revision"])
    if phase == "working":
        if not changed:
            # Replayed prompt hooks must not move the turn's start or reopen its window.
            record["at"] = prev["at"]
            for key in ("opening", "milestone", "_streaming", "_prompt_start", "_trivial_prompt", "_prompt_opening"):
                if key in prev:
                    record[key] = prev[key]
        if item.get("prompt_start"):
            record["_prompt_start"] = True
        if isinstance(item.get("prompt_opening"), str) and valid_milestone_text(item["prompt_opening"]):
            record["_prompt_opening"] = item["prompt_opening"]
        if item.get("trivial_prompt"):
            record["_trivial_prompt"] = True
        if item.get("streaming"):
            record["_streaming"] = True
    if transcript := item["path"] or prev.get("transcript"):
        record["transcript"] = transcript
    db.execute("INSERT OR REPLACE INTO threads VALUES (?,?,?)", (sid, at, json.dumps(record)))


def _drain(state, path):
    pending = sorted((Path(state) / "terminal-pending").glob("*.json"))
    if not pending:
        return
    with closing(sqlite3.connect(path, timeout=.25)) as db:
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS threads (id TEXT PRIMARY KEY, at REAL, record TEXT)")
            db.execute("BEGIN IMMEDIATE")
            for entry in pending:
                try:
                    item = json.loads(entry.read_text(encoding="utf8"))
                    _apply(db, item, entry.name)
                except (OSError, ValueError, TypeError, KeyError):
                    continue
            db.execute("DELETE FROM threads WHERE id IN (SELECT id FROM threads ORDER BY at DESC LIMIT -1 OFFSET ?)",
                       (LIMIT,))
        for entry in pending:
            entry.unlink(missing_ok=True)


def records(state):
    path = Path(state) / DB_NAME
    _drain(state, path)
    if not path.exists():
        return []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.25)) as db:
        result = [json.loads(row[0]) for row in db.execute("SELECT record FROM threads ORDER BY at DESC LIMIT 200")]
    for record in result:
        record.pop("_turn", None)
        record.pop("_pending", None)
        record.pop("_prompt_opening", None)
        if record.pop("_trivial_prompt", False):
            record.pop("opening", None)
            record.pop("_prompt_start", None)
        if record.pop("_streaming", False):
            record.pop("opening", None)
            record.pop("_prompt_start", None)
        for key in ("opening", "milestone"):
            note = record.get(key)
            if note and not 0 <= time.time() - note["at"] <= MILESTONE_SECONDS:
                record.pop(key)
    return result


def progress(state, thread, *, revision=None, text=None, opening=False):
    """Read the working revision or attach a caller-supplied public milestone to that revision."""
    if not isinstance(thread, str) or not ID.fullmatch(thread):
        raise ValueError("expected a local terminal session ID")
    if (revision is None) != (text is None) or (opening and text is None):
        raise ValueError("publishing requires --turn REVISION and public text")
    if text is not None and not valid_milestone_text(text):
        raise ValueError("use one plain sentence of up to 180 characters, without markup or URLs")
    path = Path(state) / DB_NAME
    _drain(state, path)
    if not path.exists():
        raise ValueError("no matching working terminal thread on this machine")
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=.25)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT record FROM threads WHERE id=?", (thread,)).fetchone()
        record = json.loads(row[0]) if row else {}
        if record.get("phase") != "working" or record.get("parent"):
            raise ValueError("no matching working terminal thread on this machine")
        if revision is None:
            return record["revision"]
        if revision != record["revision"]:
            raise ValueError("the specified turn is no longer working")
        if opening:
            _set_opening(db, record, text, time.time())
        else:
            _set_milestone(db, record, text, time.time())


def _entry_timestamp(entry):
    try:
        raw = entry.get("timestamp")
        if not isinstance(raw, str):
            return None
        stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return stamp.timestamp() if stamp.tzinfo is not None else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _extract_codex_text(obj):
    if isinstance(obj, str):
        return obj
    if isinstance(obj, dict):
        for key in ("message", "text"):
            if isinstance(obj.get(key), str) and obj[key].strip():
                return obj[key]
        content = obj.get("content")
        if isinstance(content, list):
            parts = []
            for block in content:
                if isinstance(block, dict) and isinstance(block.get("text"), str):
                    parts.append(block["text"])
                elif isinstance(block, str):
                    parts.append(block)
            if parts:
                return "\n".join(parts)
    return None


def _extract_codex_reasoning(obj):
    if not isinstance(obj, dict):
        return None
    summary = obj.get("summary")
    if isinstance(summary, list):
        parts = []
        for item in summary:
            if isinstance(item, str) and item.strip():
                parts.append(item.strip())
            elif isinstance(item, dict) and isinstance(item.get("text"), str) and item["text"].strip():
                parts.append(item["text"].strip())
        if parts:
            return "\n".join(parts)
    if isinstance(obj.get("text"), str) and obj["text"].strip():
        return obj["text"].strip()
    return None


def _codex_commentary(tail, turn):
    """Read pre-tool commentary or structured reasoning summary in an exact, unfinished turn."""
    from speakability import opening_sentence
    from thinking_opening import shape_thinking_confirmation

    prompt = ""
    first = None
    reasoning_first = None
    for line in reversed(tail.splitlines()):
        # A truncated record might contain a transition. Never cross that boundary.
        try:
            entry = json.loads(line)
        except (ValueError, UnicodeError):
            return None
        if not isinstance(entry, dict):
            continue
        etype = entry.get("type")
        event = entry.get("payload")
        if etype == "response_item":
            if not isinstance(event, dict):
                continue
            rkind = event.get("type")
            if rkind in ("function_call", "custom_tool_call", "local_shell_call"):
                first = None
                reasoning_first = None
                continue
            if rkind == "message" and event.get("role") == "assistant":
                phase = event.get("phase")
                if phase in ("final_answer", "partial_answer"):
                    return None
                first = None
                if phase == "commentary" and event.get("moderation") is None and not event.get("questions"):
                    raw_text = _extract_codex_text(event)
                    stamp = _entry_timestamp(entry)
                    if raw_text and stamp is not None:
                        first = raw_text, stamp, True
            elif rkind == "reasoning":
                raw_reasoning = _extract_codex_reasoning(event)
                stamp = _entry_timestamp(entry)
                if raw_reasoning and stamp is not None:
                    shaped = shape_thinking_confirmation(raw_reasoning, streaming=False)
                    if shaped:
                        reasoning_first = raw_reasoning, stamp
            continue
        if etype != "event_msg":
            continue
        if not isinstance(event, dict):
            return None
        kind = event.get("type")
        if kind == "user_message" and event.get("turn_id") in (None, turn):
            message = event.get("message")
            if isinstance(message, str):
                prompt = message[:1600]
        if kind in ("task_started", "turn_started"):
            if event.get("turn_id") == turn and event.get("root_turn_id") in (None, turn):
                if first:
                    raw, stamp, clean_markup = first
                    text = opening_sentence(raw, clean_markup=clean_markup, prompt_text=prompt)
                    if text:
                        return text, stamp
                if reasoning_first:
                    raw, stamp = reasoning_first
                    text = shape_thinking_confirmation(raw, prompt_text=prompt)
                    if text:
                        return text, stamp
            return None
        if kind in ("task_complete", "turn_complete", "turn_aborted", "thread_rolled_back"):
            return None
        if kind in ("exec_command_begin", "mcp_tool_call_begin", "patch_apply_begin", "web_search_begin"):
            # An update written after the first tool is progress, not the opening.
            first = None
            reasoning_first = None
            continue
        if kind == "item_completed":
            item = event.get("item")
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if itype in ("CommandExecution", "McpToolCall", "WebSearch", "PatchApply"):
                first = None
                reasoning_first = None
            elif itype == "AgentMessage":
                phase = item.get("phase")
                if phase in ("final_answer", "partial_answer"):
                    return None
                first = None
                if phase == "commentary" and item.get("moderation") is None and not item.get("questions"):
                    raw_text = _extract_codex_text(item)
                    stamp = _entry_timestamp(entry)
                    if raw_text and stamp is not None:
                        first = raw_text, stamp, True
            elif itype == "Reasoning":
                raw_reasoning = _extract_codex_reasoning(item)
                stamp = _entry_timestamp(entry)
                if raw_reasoning and stamp is not None:
                    shaped = shape_thinking_confirmation(raw_reasoning, streaming=False)
                    if shaped:
                        reasoning_first = raw_reasoning, stamp
            continue
        if kind != "agent_message":
            continue
        if event.get("phase") in ("final_answer", "partial_answer"):
            return None
        first = None
        if (event.get("phase") != "commentary" or event.get("moderation") is not None
                or event.get("delivery") is not None or event.get("questions")):
            continue
        raw = event.get("message")
        if isinstance(raw, str) and raw:
            stamp = _entry_timestamp(entry)
            if stamp is not None:
                first = raw, stamp, False
    return None


def _is_claude_human_user(entry):
    if entry.get("type") != "user" or entry.get("isMeta"):
        return False
    msg = entry.get("message")
    if not isinstance(msg, dict) or msg.get("role") != "user":
        return False
    content = msg.get("content")
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        return any(isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str) and b["text"].strip()
                   for b in content)
    return False


def _claude_thinking(tail, started_at):
    """Read the earliest thinking block in the current Claude turn from a bounded JSONL tail."""
    from thinking_opening import shape_thinking_confirmation

    first = None
    for line in reversed(tail.splitlines()):
        try:
            entry = json.loads(line)
        except (ValueError, UnicodeError):
            return None
        if not isinstance(entry, dict):
            continue
        if _is_claude_human_user(entry):
            stamp = _entry_timestamp(entry)
            if stamp is not None and stamp < started_at - 5:
                return None  # Crossed into an earlier turn before seeing this turn's prompt.
            if first:
                prompt = entry["message"]["content"]
                if isinstance(prompt, list):
                    prompt = " ".join(b["text"] for b in prompt if isinstance(b, dict)
                                      and b.get("type") == "text" and isinstance(b.get("text"), str))
                raw, at = first
                text = shape_thinking_confirmation(raw, prompt_text=prompt[:1600])
                if text:
                    return text, at
            return None
        if entry.get("type") != "assistant":
            continue
        msg = entry.get("message")
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        stamp = _entry_timestamp(entry)
        for block in content:
            if isinstance(block, dict) and block.get("type") == "thinking":
                raw = block.get("thinking")
                if isinstance(raw, str) and raw.strip():
                    shaped = shape_thinking_confirmation(raw, streaming=False)
                    if shaped and stamp is not None:
                        first = raw, stamp
                        break
    return None


def codex_opening(state, row, now):
    """Called after the origin verifies this session's opt-in, authorship and voice settings."""
    if (row.get("progress_eligible") is not True or row.get("t3") or row.get("parent")
            or row.get("agent") != "codex" or row.get("phase") != "working"
            or not row.get("transcript") or not 0 <= now - row["at"] <= MILESTONE_SECONDS
            or os.getenv("HEARWIRE_MODE", "final") != "final"):
        return None
    path = Path(state) / DB_NAME
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=.25)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        result = db.execute("SELECT record FROM threads WHERE id=?", (row["thread"],)).fetchone()
        current = json.loads(result[0]) if result else {}
        if (current.get("revision") != row["revision"] or current.get("phase") != "working"
                or current.get("_streaming") or current.get("_trivial_prompt") or not current.get("_turn")):
            return None
        if current.get("opening"):
            return current["opening"]
        tail = transcript_tail(current.get("transcript"), "codex", row["thread"], tail_bytes=192_000)
        note = _codex_commentary(tail, current["_turn"]) if tail else None
        if note and current["at"] <= note[1] <= now:
            return _set_opening(db, current, *note)
        if now - current["at"] >= 4.5 and current.get("_prompt_opening"):
            return _set_opening(db, current, current["_prompt_opening"], min(now, current["at"] + 4.5))
    return None


def claude_opening(state, row, now):
    """Read and shape a thinking confirmation from a verified standalone Claude JSONL tail."""
    if (row.get("progress_eligible") is not True or row.get("t3") or row.get("parent")
            or row.get("agent") != "claude" or row.get("phase") != "working"
            or not row.get("transcript") or not 0 <= now - row["at"] <= MILESTONE_SECONDS
            or os.getenv("HEARWIRE_MODE", "final") != "final"):
        return None
    path = Path(state) / DB_NAME
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=.25)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        result = db.execute("SELECT record FROM threads WHERE id=?", (row["thread"],)).fetchone()
        current = json.loads(result[0]) if result else {}
        if (current.get("revision") != row["revision"] or current.get("phase") != "working"
                or current.get("_streaming") or current.get("_trivial_prompt") or not current.get("_turn")):
            return None
        if current.get("opening"):
            return current["opening"]
        tail = transcript_tail(current.get("transcript"), "claude", row["thread"], tail_bytes=192_000)
        note = _claude_thinking(tail, current["at"]) if tail else None
        if note and current["at"] - 2 <= note[1] <= now + 1:
            at = max(current["at"], min(note[1], now))
            return _set_opening(db, current, note[0], at)
        if now - current["at"] >= 4.5 and current.get("_prompt_opening"):
            return _set_opening(db, current, current["_prompt_opening"], min(now, current["at"] + 4.5))
    return None
