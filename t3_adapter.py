"""T3 runtime adapter for catalog, local watching and inbox commands."""
from contextlib import closing
import hashlib
import json
import t3_media
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
from threading import Lock
import time

from delivery_result import DeliveryResult
import hub_store as store
from t3_text import clean

RECENT_DAYS = 30
BUILT_IN = {"claudeAgent": "claude", "codex": "codex"}    # T3 enables these by default; offer when installed
NAMES = {"claudeAgent": "Claude", "codex": "Codex", "opencode": "OpenCode", "cursor": "Cursor", "grok": "Grok",
         "antigravity": "Antigravity", "kiro": "Kiro", "pi": "Pi"}
SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,119}")      # provider instance, model or project id
NATIVE_ID = store.NATIVE_THREAD                              # native T3 identity (message/run/thread ids)
SEND_JSON_RETRY_S = 600
_send_json_cache = {}
_send_json_lock = Lock()


def t3_home():
    return Path(os.environ.get("T3CODE_HOME") or Path.home() / ".t3")


def _db():
    path = t3_home() / "userdata" / "statev2.sqlite"
    if not path.is_file():
        return None
    uri = "file:" + str(path).replace("\\", "/").replace("%", "%25").replace("?", "%3f").replace("#", "%23")
    con = sqlite3.connect(uri + "?mode=ro", uri=True, timeout=0.1)
    con.execute("PRAGMA query_only = 1")
    return con


def catalog(issues, *, installed, pretty):
    """(projects, agents) from T3, or ([], []) with an issue when T3 is absent or unreadable."""
    try:
        con = _db()
    except sqlite3.Error as exc:
        issues.append(dict(source="t3", code="unreadable", detail=str(exc)[:120]))
        return [], []
    if con is None:
        return [], []
    try:
        projects = [dict(id=pid, name=clean(title, 80).strip() or "Project",
                         hint=clean(re.split(r"[\\/]", str(root or "").rstrip("/\\"))[-1], 60), runtime="t3")
                    for pid, title, root in con.execute(
                        "SELECT project_id, title, workspace_root FROM projection_projects "
                        "WHERE deleted_at IS NULL AND archived_at IS NULL ORDER BY updated_at DESC LIMIT 200")
                    if isinstance(pid, str) and SLUG.fullmatch(pid)]
        since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - RECENT_DAYS * 86400))
        used = {}
        for instance, model, at in con.execute(
                "SELECT provider_instance_id, json_extract(payload_json, '$.modelSelection.model'), max(updated_at) "
                "FROM orchestration_v2_projection_threads WHERE deleted_at IS NULL AND updated_at >= ? "
                "GROUP BY 1, 2 ORDER BY 3 DESC", (since,)):
            if isinstance(instance, str) and isinstance(model, str) and SLUG.fullmatch(instance) and SLUG.fullmatch(model):
                used.setdefault(instance, []).append(model)
    except sqlite3.Error as exc:
        issues.append(dict(source="t3", code="schema", detail=str(exc)[:120]))
        return [], []
    finally:
        con.close()
    manifest = {}
    try:
        data = json.loads((t3_home() / "userdata" / "model-manifest.json").read_text(encoding="utf-8"))
        for driver, entry in ((data.get("manifest") or data).get("providers") or {}).items():
            manifest[driver] = [m["slug"] for m in entry.get("models", []) if isinstance(m, dict)
                                and isinstance(m.get("slug"), str) and SLUG.fullmatch(m["slug"])]
    except (OSError, ValueError, AttributeError):
        issues.append(dict(source="t3", code="no_manifest", detail="model list unavailable; showing models in use"))
    # Instances the owner set up in T3 (settings.json providerInstances, enabled) show at once,
    # before their first thread. Built-in Claude and Codex are not listed there until changed.
    drivers, off = {}, set()
    try:
        configured = json.loads((t3_home() / "userdata" / "settings.json").read_text(encoding="utf-8"))
        for instance, entry in (configured.get("providerInstances") or {}).items():
            if not (isinstance(entry, dict) and isinstance(instance, str) and SLUG.fullmatch(instance)):
                continue
            if entry.get("enabled") is False:
                used.pop(instance, None)               # switched off in T3: never offer it
                off.add(instance)
            else:
                drivers[instance] = entry.get("driver") if isinstance(entry.get("driver"), str) else instance
                used.setdefault(instance, [])
    except (OSError, ValueError, AttributeError):
        pass
    for instance, command in BUILT_IN.items():
        if instance not in off and instance not in used and installed(command):
            used[instance] = []
    agents = []
    # Only instances that ran a thread recently: the manifest lists disabled drivers too, and T3
    # exposes no reliable "enabled" flag (spec: never offer what may not run).
    for instance, recent in used.items():
        models, seen = [], set()
        for model in recent + manifest.get(instance, []) + manifest.get(drivers.get(instance), []):
            if model not in seen:
                seen.add(model)
                models.append(dict(id=model, name=pretty(model), execution="cloud", recent=model in recent))
        if not models:
            continue                                   # nothing we could start it with
        agents.append(dict(runtime="t3", instance=instance, name=NAMES.get(instance, instance), models=models[:40]))
    return projects, agents


def command():
    """The t3 CLI as an argv prefix, or None. A headless T3 server (`t3 serve`, e.g. on a Linux
    main) has no launcher in bin/, only runtime/versions/<v>/t3."""
    windows = sys.platform == "win32"
    name = "t3.exe" if windows else "t3"
    home = t3_home()
    override = os.environ.get("T3CODE_CLI_PATH")
    # T3 agent shells point to its batch shim. Resolve the native launcher instead.
    desktop_override = windows and override and Path(override).suffix.lower() == ".cmd"
    candidates = [override, shutil.which(name), home / "bin" / name]
    runtime = [path for root in (home, home / "bin") for path in root.glob("runtime/versions/*/" + name)]
    candidates.extend(sorted(runtime, key=lambda path: [
        (1, int(part)) if part.isdigit() else (0, part) for part in re.split(r"[.-]", path.parent.name)
    ], reverse=True))
    if windows:
        candidates = [p for p in candidates if p and Path(p).suffix.lower() == ".exe"]
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return [str(candidate)]
    if (windows and (desktop_override or (not override and (home / "bin/t3.cmd").is_file()))
            and os.environ.get("LOCALAPPDATA")):
        desktop = Path(os.environ["LOCALAPPDATA"]) / "Programs/t3code"
        entry = desktop / "resources/server.asar"
        for name in ("T3 Code (Beta).exe", "T3 Code.exe"):
            if (desktop / name).is_file() and entry.is_file():
                return [str(desktop / name), str(entry / "apps/server/dist/bin.mjs")]
    return None


def run_cli(argv, args, **kwargs):
    if len(argv) == 2:
        kwargs["env"] = dict(os.environ, ELECTRON_RUN_AS_NODE="1", T3CODE_DESKTOP_CLI_LAUNCHER="1")
    return subprocess.run([*argv, *args], capture_output=True,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **kwargs)


def cli_send_supports_json(argv):
    argv = tuple(argv)
    with _send_json_lock:
        cached = _send_json_cache.get(argv)
        if cached is not None:
            supported, expires = cached
            if supported or time.monotonic() < expires:
                return supported
        try:
            result = run_cli(argv, ["thread", "send", "--help"], stdin=subprocess.DEVNULL, timeout=3)
            supported = result.returncode == 0 and re.search(
                rb"(?<![\w-])--json(?![\w-])", result.stdout + b"\n" + result.stderr) is not None
        except (OSError, subprocess.SubprocessError):
            supported = False
        _send_json_cache[argv] = (supported, time.monotonic() + SEND_JSON_RETRY_S)
        return supported


def send_outcome(delivery) -> DeliveryResult:
    if delivery in ("started", "steered", "restarted"):
        return DeliveryResult("delivered", "Sent.")
    return DeliveryResult("queued", "Queued.")


def query(sql, arg):
    """One string from T3's state DB, read-only; any failure (T3 is alpha) is None."""
    db = t3_home() / "userdata" / "statev2.sqlite"
    if not arg or not db.is_file():
        return None
    try:
        uri = "file:" + str(db).replace("\\", "/").replace("%", "%25").replace("?", "%3f").replace("#", "%23")
        con = sqlite3.connect(uri + "?mode=ro", uri=True, timeout=0.2)
        try:
            row = con.execute(sql, (arg,)).fetchone()
        finally:
            con.close()
        return row[0] if row and isinstance(row[0], str) else None
    except Exception:
        return None


def tell(thread, text, *, track_owner=False) -> DeliveryResult:
    if not isinstance(thread, str) or not store.THREAD.fullmatch(thread):
        return DeliveryResult("failed", "invalid T3 thread id")
    if not isinstance(text, str) or not text.strip() or len(text) > 16384:
        return DeliveryResult("failed", "the message is empty or too long")
    argv = command()
    if not argv:
        return DeliveryResult("failed", "the t3 command was not found on this machine")
    args = ["thread", "send", thread, "-"]
    structured = cli_send_supports_json(argv)
    if structured:
        args.append("--json")
    r = run_cli(argv, args, input=text.encode("utf-8"), timeout=45)
    detail = (r.stderr or r.stdout).decode("utf-8", "replace").strip()
    if r.returncode != 0:
        return DeliveryResult("failed", clean(detail[-300:], 300))
    try:
        sent = json.loads(r.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
    except (ValueError, IndexError):
        sent = None
    if structured and (not isinstance(sent, dict) or sent.get("threadId") != thread
                       or sent.get("delivery") not in ("queued", "started", "steered", "restarted")):
        return DeliveryResult("failed", "Delivery is unconfirmed. Check this thread for your message.", "tell_unconfirmed")
    if not isinstance(sent, dict) or sent.get("threadId") != thread:
        return send_outcome(None)
    if track_owner:
        message = sent.get("messageId")
        if isinstance(message, str) and NATIVE_ID.fullmatch(message):
            from hook import quiet

            quiet.mark_phone_message(message)
    return send_outcome(sent.get("delivery"))


REASONING_TAG = re.compile(r"<(/?)(?:think|thinking|reasoning)\s*>", re.I)


def visible_text(value):
    """Keep text outside reasoning blocks, including nested or truncated blocks."""
    if not isinstance(value, str):
        return ""
    parts, depth, start = [], 0, 0
    for tag in REASONING_TAG.finditer(value):
        if tag[1]:
            if depth:
                depth -= 1
            else:
                parts.clear()  # transcript started inside a reasoning block
        else:
            if depth == 0:
                parts.append(value[start:tag.start()])
            depth += 1
        start = tag.end()
    if not depth:
        parts.append(value[start:])
    return "".join(parts).strip()


TEXT_REVISION = re.compile(r"[a-f0-9]{64}")
EXPANDED_TEXT_MAX = 64000


def text_revision(origin, thread, mid, role, text):
    return hashlib.sha256(json.dumps([origin, thread, mid, role, text]).encode()).hexdigest()


def projected_text(origin, thread, ids):
    """Resolve only public message items. Neither caller input nor attachments name a file to read."""
    if not ids:
        return {}
    try:
        con = _db()
        if con is None:
            return None
        with closing(con):
            placeholders = ','.join('?' for _ in ids)
            rows = con.execute(f"""
                SELECT m.message_id, m.role,
                       CASE WHEN length(CAST(m.payload_json AS BLOB)) <= 1048576
                            AND json_type(m.payload_json,'$.text') = 'text'
                            THEN json_extract(m.payload_json,'$.text') END,
                       CASE WHEN length(CAST(m.payload_json AS BLOB)) <= 1048576
                            THEN json_extract(m.payload_json,'$.attachments') END
                FROM orchestration_v2_projection_messages m
                WHERE m.thread_id=? AND m.message_id IN ({placeholders}) AND m.role IN ('assistant','user')
                  AND EXISTS (SELECT 1 FROM orchestration_v2_projection_threads th
                      WHERE th.thread_id=m.thread_id AND th.deleted_at IS NULL)
                  AND EXISTS (SELECT 1 FROM orchestration_v2_projection_turn_items t
                      WHERE t.thread_id=m.thread_id AND t.type=(m.role || '_message')
                        AND coalesce(json_extract(t.payload_json,'$.sourceThreadId'),t.thread_id)=m.thread_id
                        AND json_extract(t.payload_json,'$.messageId')=m.message_id)
            """, (thread, *ids))
            result = {}
            for mid, role, raw, attachments in rows:
                if mid in result or raw is None:
                    result[mid] = None
                    continue
                text = visible_text(clean(visible_text(raw), len(raw), multiline=True))
                refs = json.loads(attachments or '[]')
                blocks = [dict(type='image', name=clean(a.get('name'), 255)) for a in refs[:6]
                          if isinstance(a, dict) and a.get('type') == 'image']
                text = t3_media.attachment_caption(text, blocks).strip()
                result[mid] = (role, text, text_revision(origin, thread, mid, role, text))
            return result
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return None


def mark_expandable(origin, thread, messages):
    ids = {m['id'] for m in messages if isinstance(m.get('id'), str) and NATIVE_ID.fullmatch(m['id'])}
    projection = projected_text(origin, thread, ids) or {}
    for message in messages:
        match = projection.get(message.get('id'))
        preview = message['text']
        if match and match[0] == message['role'] and preview:
            _, text, revision = match
            prefix = preview.removesuffix('…')
            if prefix and len(text) > len(preview) and text.startswith(prefix):
                message.update(hasMore=True, textRevision=revision)


def valid_text_request(record):
    return (record.keys() <= {'id', 'kind', 'at', 'to', 'private', 'thread', 'message', 'revision'}
            and record.get('private') is True
            and isinstance(record.get('to'), str) and store.ID.fullmatch(record['to'])
            and isinstance(record.get('thread'), str) and store.THREAD.fullmatch(record['thread'])
            and isinstance(record.get('message'), str) and NATIVE_ID.fullmatch(record['message'])
            and isinstance(record.get('revision'), str) and TEXT_REVISION.fullmatch(record['revision']))


def read_selected(record):
    if not valid_text_request(record):
        return False, 'invalid selected message request'
    origin, thread, mid = record['to'], record['thread'], record['message']
    rows = projected_text(origin, thread, [mid])
    if rows is None or (mid in rows and rows[mid] is None):
        return True, dict(code='unsupported')
    if mid not in rows:
        return True, dict(code='not_found')
    role, text, revision = rows[mid]
    if revision != record['revision']:
        return True, dict(code='message_changed')
    return True, dict(origin=origin, thread=thread, id=mid, textRevision=revision, role=role,
                      text=text[:EXPANDED_TEXT_MAX], truncated=len(text) > EXPANDED_TEXT_MAX)


def cli_snapshot(argv, thread, limit, timeout):
    response = run_cli(argv, ["thread", "show", thread, "--json", "--messages", str(limit)], timeout=timeout)
    if response.returncode:
        return None, response.stderr.decode("utf-8", "replace").strip()[-300:]
    try:
        shown = json.loads(response.stdout)
    except ValueError:
        # Some CLI versions print a multi-line migration warning before the JSON record.
        try:
            shown = json.loads(response.stdout.rstrip().rsplit(b"\n", 1)[-1])
        except ValueError:
            return None, "T3 returned an invalid thread"
    return (shown, "") if isinstance(shown, dict) else (None, "T3 returned an invalid thread")


def history_identity(item, thread, *, turns, message_identity):
    if item.get("sourceThreadId", thread) != thread or item.get("threadId", thread) != thread:
        return {}
    fields = {}
    if turns:
        run = item.get("runId")
        if isinstance(run, str) and NATIVE_ID.fullmatch(run):
            fields["run"] = run
    if message_identity:
        ident = item.get("messageId") or item.get("id") or item.get("itemId")
        if isinstance(ident, str) and NATIVE_ID.fullmatch(ident):
            fields["id"] = ident
        stamp = item.get("createdAt")
        if isinstance(stamp, str) and 0 < len(stamp) <= 64 and clean(stamp, 64) == stamp:
            fields["createdAt"] = stamp
    return fields


def read(thread, limit, clip, *, copy_reply=False, media=False, turns=False, message_identity=False):
    if not isinstance(thread, str) or not store.NATIVE_THREAD.fullmatch(thread):
        return False, "invalid T3 thread id"
    if type(limit) is not int or not 1 <= limit <= 40:
        return False, "invalid message limit"
    argv = command()
    if not argv:
        from t3_controls import read_messages
        return read_messages(thread, limit, clip, copy_reply=copy_reply, media=media, turns=turns,
                             message_identity=message_identity)
    shown, error = cli_snapshot(argv, thread, limit, 30)
    if shown is None:
        return False, error
    info = shown.get("thread", {})
    rows = shown.get("messages")
    if not isinstance(info, dict) or (rows is not None and not isinstance(rows, list)):
        return False, "T3 returned an invalid thread"
    if info.get("threadId", thread) != thread:
        return False, "T3 returned another thread"
    roles = ("assistant",) if copy_reply else ("user", "assistant")
    messages = []
    for m in rows or []:
        if isinstance(m, dict) and m.get("role") in roles:
            text = visible_text(m.get("text"))
            text = clean(text, len(text), multiline=True)
            if text:
                message = dict(role=m["role"], text=clip(text))
                if not copy_reply and info.get("threadId") == thread:
                    message.update(history_identity(m, thread, turns=turns,
                                   message_identity=media or (turns and message_identity)))
                messages.append(message)
    result = dict(status=clean(info.get("status"), 256) or None, title=clean(visible_text(info.get("title")), 2048) or None,
                  messages=messages[-(1 if copy_reply else limit):])
    return True, t3_media.augment_read(result, info, thread, limit, clip, turns=turns) if media and not copy_reply else result


def start(project, instance, model, message):
    if not all(isinstance(v, str) and SLUG.fullmatch(v) for v in (project, instance, model)):
        return False, "invalid project, agent or model"
    if not isinstance(message, str) or not message.strip() or len(message) > 16384:
        return False, "the first message is empty or too long"
    argv = command()
    if not argv:
        return False, "the t3 command was not found on this machine"
    try:
        r = run_cli(argv, ["thread", "start", project, "-", "--provider", instance, "--model", model, "--json"],
                    input=message.encode("utf-8"), timeout=60)
    except subprocess.TimeoutExpired:
        return False, store.START_UNCERTAIN
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)[-200:]
    if r.returncode:
        return False, (r.stderr or r.stdout).decode("utf-8", "replace").strip()[-300:] or f"t3 exited {r.returncode}"
    try:
        thread = json.loads(r.stdout.decode("utf-8", "replace").strip().splitlines()[-1]).get("threadId")
    except (ValueError, IndexError, AttributeError):
        thread = None
    if not (isinstance(thread, str) and store.THREAD.fullmatch(thread)):
        return False, store.START_UNCERTAIN
    return True, dict(thread=thread)


def discover(settings, has_catalog=None):
    from t3watch import t3_db

    db = t3_db().is_file()
    cli = command()
    if not (db or cli or has_catalog):
        return None
    hear = "watcher" if db and settings.get("t3_watch", "auto") != "off" else None
    tell = "t3" if cli else None
    launch = "t3" if cli and (db if has_catalog is None else has_catalog) else None
    return dict(id="t3", name="T3 Code", abilities=dict(hear=hear, tell=tell, start=launch),
                state="ready" if any((hear, tell, launch)) else "unsupported", setup=None)


def watch(settings, speak, log):
    from t3watch import start as start_watcher

    return start_watcher(settings, speak, log)
