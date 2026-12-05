"""Phone controls for T3 threads, executed on the machine that owns the thread."""

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
import sqlite3
import subprocess
import uuid
from urllib.parse import parse_qs, urlsplit

from hook import quiet
from delivery_result import DeliveryResult
import hub_audit
import delegated_activity
import device_scope
import hub_store as store
from router_language import has_controls, is_decline
import t3_media
import t3_adapter
import t3_remote as remote
from t3_text import https_url as pr_url

PREFIX = "/v1/t3"
KIND = "t3_remote"
MUTATIONS = ("queue", "steer", "interrupt", "restart", "answer", "archive", "unarchive", "rename")
OPS = ("access", "attachment", "photo", "detail", "questions", "search", "listen", "listen_state", "digest", "speak_digest", "list", *MUTATIONS)
TEXT_ACTIONS = ("queue", "steer", "restart", "rename")
ACTIVE = ("preparing", "queued", "starting", "running", "waiting")
REQUEST_ID = t3_adapter.NATIVE_ID

valid = remote.valid
clean = remote.clean
entries = remote.entries


def owns(path):
    return path.split("?", 1)[0].startswith(PREFIX + "/")


def feature(op):
    if op in ("archive", "unarchive"):
        return "organize"
    return "digest" if op == "speak_digest" else op


def machine_features(catalog):
    caps = catalog.get("t3Remote") if isinstance(catalog, dict) else None
    features = caps.get("features") if isinstance(caps, dict) else None
    return features if isinstance(features, list) else []


def device_form(handler):
    return getattr(handler, "device_form", "desktop" if getattr(handler, "control_only", False) else "phone")


def own_origin(handler, origin):
    return origin == handler.device


def may_read(handler, origin):
    form = device_form(handler)
    return form in ("phone", "tablet") or form in device_scope.DESKTOP and device_scope.permits(handler, origin)


def may_control(handler, origin):
    form = device_form(handler)
    if form in ("phone", "tablet"):
        return True
    allowed = remote.local_settings().get("t3_desktop_devices")
    return (form in ("desktop", "laptop") and device_scope.permits(handler, origin)
            and isinstance(allowed, list) and handler.device in allowed)


def speech_controls(handler, origin):
    if not may_control(handler, origin):
        return False
    if device_form(handler) in ("desktop", "laptop") and not own_origin(handler, origin):
        return False
    allowed = remote.local_settings().get("t3_listen_devices")
    return allowed is None or isinstance(allowed, list) and handler.device in allowed


def device_catalog(handler, origin, catalog):
    if device_form(handler) in device_scope.DESKTOP and origin != handler.device:
        catalog = dict(catalog, summary=None, issues=[])
    if not device_scope.permits(handler, origin):
        catalog = dict(catalog, projects=[], agents=[], local=[], found=[])
    if not isinstance(catalog.get("t3Remote"), dict):
        return catalog
    caps = dict(catalog["t3Remote"])
    features = machine_features(catalog)
    if not may_control(handler, origin):
        start = "start" in features and may_read(handler, origin)
        features = [name for name in remote.READ_FEATURES if name in features and may_read(handler, origin)]
        if start:
            features.append("start")
        else:
            caps.update(runtimeModes=[], models=[])
            caps.pop("startVia", None)
            caps.pop("startRuntimeMode", None)
    if not speech_controls(handler, origin):
        features = [name for name in features if name not in ("listen", "digest")]
    return dict(catalog, t3Remote=dict(caps, features=features))


def start_fields(handler, obj, catalog, fields):
    confirmed = obj.get("confirmed") is True
    if remote.requires_confirmation(fields["message"], "start", confirmed) or (
            not confirmed and handler.hub.borderline_hold(handler.device)):
        return "confirmation_required"
    advertised = catalog.get("t3Remote")
    if advertised is not None or obj.keys() & {"runtimeMode", "options", "workspace"}:
        if "start" not in machine_features(catalog):
            return "unsupported"
        via = advertised.get("startVia")
        model = next((item for item in entries(advertised.get("models"), 256)
                      if (item.get("instance"), item.get("id")) == (fields["instance"], fields["model"])), None)
        if model is None:
            return "unsupported"
        try:
            validated = remote.launch_arguments(obj, model, remote.MODES[-1])
        except (KeyError, TypeError, remote.RemoteError):
            return "unsupported"
        if via == "cli" and validated["workspaceStrategy"] != {"type": "root"}:
            return "unsupported"
        fields.update(runtimeMode=validated["runtimeMode"], options=validated["modelSelection"]["options"],
                      workspace=validated["workspaceStrategy"])
        if via:
            fields["startVia"] = via
    fields.update(confirmed=confirmed, private=True, t3_capable=advertised is not None)
    if isinstance(obj.get("title"), str):
        fields["title"] = clean(obj["title"], 160)
    return None


def local_thread(thread):
    con = quiet._connect()
    if con is None:
        return False
    with closing(con):
        return con.execute("SELECT 1 FROM orchestration_v2_projection_threads "
                           "WHERE thread_id = ? AND deleted_at IS NULL", (thread,)).fetchone() is not None


def thread_info(connection, thread, *, activity=False):
    result = connection.call("t3_thread_read", threadId=thread, view="activity" if activity else "messages",
                             limit=40 if activity else 1, maxCharsPerItem=2000 if activity else 100, runLimit=2)
    info = result.get("thread")
    if not isinstance(info, dict) or info.get("threadId") != thread:
        raise remote.RemoteError("T3 did not return the requested thread")
    return info, entries(result.get("items"), 40)


def read_messages(thread, limit, clip, *, copy_reply=False, media=False, turns=False, message_identity=False):
    """Keep the inbox reply and reviewed context-copy endpoints working with MCP-only T3."""
    connection = remote.client()
    if connection is None:
        return False, "T3 has no readable connection"
    try:
        payload = connection.connect().call("t3_thread_read", threadId=thread, view="messages", limit=limit,
                                            maxCharsPerItem=min(16000 if copy_reply else 4000, 45000 // limit))
        info = payload.get("thread")
        if not isinstance(info, dict) or info.get("threadId") != thread:
            raise remote.RemoteError("T3 did not return the requested thread")
    except remote.RemoteError:
        return False, "T3 could not read this thread"
    roles = {"assistant_message": "assistant"} if copy_reply else {
        "assistant_message": "assistant", "user_message": "user"}
    messages = []
    items = entries(payload.get("items"), limit)
    if all(type(item.get("position")) is int for item in items):
        items = sorted(items, key=lambda item: item["position"])
    else:
        items = reversed(items)  # Older responses document newest-first order.
    for item in items:
        role = roles.get(item.get("type")) if isinstance(item.get("type"), str) else None
        text = clean(t3_adapter.visible_text(item.get("text")), 16000, multiline=True)
        if role and text:
            message = dict(role=role, text=clip(text))
            if not copy_reply:
                message.update(t3_adapter.history_identity(item, thread, turns=turns,
                               message_identity=media or (turns and message_identity)))
            messages.append(message)
    result = dict(status=clean(info.get("status"), 64), title=clean(info.get("title"), 256),
                  messages=messages[-(1 if copy_reply else limit):])
    return True, t3_media.augment_read(result, info, thread, limit, clip, turns=turns) if media and not copy_reply else result


def allowed_actions(info, features, maximum):
    if info.get("deletedAt"):
        return []
    if info.get("archived") is True or info.get("archivedAt"):
        return ["unarchive"] if "organize" in features else []
    status = info.get("status")
    actions = []
    if runtime_allowed(info.get("runtimeMode"), maximum):
        actions.append("queue")
        if status == "running":
            actions.extend(("steer", "restart"))
        if info.get("pendingRequestCount"):
            actions.append("answer")
    if status in ACTIVE and info.get("relationshipToParent") != "subagent":
        actions.append("interrupt")
    if "organize" in features:
        actions.append("archive")
    actions.append("rename")
    return [op for op in actions if feature(op) in features]


def runtime_allowed(mode, maximum):
    return maximum in remote.MODES and mode in remote.MODES[:remote.MODES.index(maximum) + 1]


def access_snapshot(connection, settings, thread, info, maximum, *, states=False):
    tools = remote.tools_available(connection)
    mode = info.get("runtimeMode")
    controls_connection = remote.client()
    write = controls_connection is not None and remote.may_write(settings)
    legacy_text = controls_connection is None and remote.legacy_allowed(settings) and bool(t3_adapter.command())
    available = dict(text=write and remote.FEATURES["queue"] in tools or legacy_text,
                     photo=remote.PHOTO_TOOLS <= tools, answer=write and remote.FEATURES["answer"] in tools)
    results = {}
    for operation, offered in available.items():
        if not offered or info.get("archived") is True or info.get("archivedAt") or info.get("deletedAt"):
            state = "unsupported"
        elif operation == "text" and legacy_text:
            state = "ready"
        elif mode not in remote.MODES or maximum not in remote.MODES:
            state = "unknown"
        elif not runtime_allowed(mode, maximum):
            state = "forbidden"
        elif operation == "answer":
            try:
                state = "ready" if info.get("pendingRequestCount") and questions(connection, thread)["requests"] else "no_request"
            except remote.RemoteError:
                state = "unknown"
        else:
            state = "ready"
        results[operation] = state
    result = dict(thread=thread, runtimeMode=clean(mode, 64), maximum=maximum or "unavailable")
    result.update({op: state == "ready" for op, state in results.items()})
    if states:
        result["states"] = results
    return result


def cli_access(settings, thread, *, states=False):
    # Only an already permitted, grantless CLI Tell can be a text-only destination.
    argv = t3_adapter.command() if remote.legacy_allowed(settings) else None
    if not argv:
        return {"code": "unsupported"}
    try:
        shown, _ = t3_adapter.cli_snapshot(argv, thread, 1, 3)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"code": "access_unavailable"}
    info = shown.get("thread") if shown else None
    if not isinstance(info, dict) or info.get("threadId") != thread:
        return {"code": "access_unavailable"}
    mode = clean(info.get("runtimeMode"), 64)
    state = "ready" if runtime_allowed(mode, remote.MODES[-1]) else "unknown"
    if info.get("archivedAt") or info.get("deletedAt") or info.get("archived") is True:
        state = "unsupported"
    result = dict(thread=thread, runtimeMode=mode, maximum=remote.MODES[-1], text=state == "ready", photo=False, answer=False)
    if states:
        result["states"] = dict(text=state, photo="unsupported", answer="unsupported")
    return result


def detail(connection, thread, features, maximum, *, activity_details=False, remote_children=False):
    info, items = thread_info(connection, thread, activity=True)
    messages, activity = [], []
    for item in reversed(items):
        kind = item.get("type")
        record = dict(type=clean(kind, 64), status=clean(item.get("status"), 64),
                      at=clean(item.get("updatedAt"), 64), title=clean(item.get("title"), 200))
        if kind in ("user_message", "assistant_message"):
            text = t3_adapter.visible_text(item.get("text"))
            messages.append(dict(record, text=clean(text, 2000, multiline=True)))
        elif kind in ("command_execution", "file_change", "subagent"):
            # Tool stdout, diffs and reasoning may contain credentials or unrelated data.
            raw = item.get("text")
            lines = raw[:500].splitlines() if isinstance(raw, str) else []
            text = clean(next(iter(lines), ""), 500)
            activity.append(dict(record, text=text or record["title"]))
    pulls = [dict(number=pr["number"], url=pr_url(pr.get("url")), state=clean(pr.get("state"), 32))
             for pr in entries(info.get("pullRequests") or [info.get("linkedPullRequest")], 20)
             if type(pr.get("number")) is int and 0 < pr["number"] < 2**31]
    subagents = query_subagents(thread)
    actions = allowed_actions(info, features, maximum)
    if "answer" in actions and not request_ids(connection, thread):
        actions.remove("answer")
    result = dict(thread=thread, title=clean(info.get("title"), 160), status=clean(info.get("status"), 64),
                  provider=clean(info.get("providerInstanceId"), 120), model=clean(info.get("model"), 120),
                  runtimeMode=clean(info.get("runtimeMode"), 64), branch=clean(info.get("branch"), 200),
                  worktreePath=clean(info.get("worktreePath"), 1000), pullRequests=pulls,
                  messages=messages, activity=activity, actions=actions, listen=quiet.listen_mode(thread))
    if subagents is not None:
        if not activity_details:
            # Older hubs validate each child against these exact four fields.
            subagents = [{key: child[key] for key in ("thread", "title", "status", "provider")}
                         for child in subagents]
        elif not remote_children:
            for child in subagents:
                child.pop("remoteChild", None)
        result["subagents"] = subagents
    return result


def query_subagents(thread, *, runs=None):
    try:
        con = quiet._connect()
        if con is None:
            return None
        with closing(con):
            con.row_factory = sqlite3.Row
            return delegated_activity.read_children(con, thread, runs=runs)
    except (sqlite3.Error, OSError):
        return None


def question(connection, thread, key):
    result = connection.call("t3_pending_request", action="read", threadId=thread, requestId=key)
    if result.get("requestId") != key or result.get("threadId", thread) != thread:
        raise remote.RemoteError("T3 did not return the requested question")
    rows = result.get("questions")
    if (not isinstance(rows, list) or not 1 <= len(rows) <= 12 or
            any(not isinstance(row, dict) or row.get("isSecret") is True or not valid(REQUEST_ID, row.get("id")) for row in rows) or
            len({row["id"] for row in rows}) != len(rows)):
        raise remote.RemoteError("Unsupported question group")
    return rows


def request_ids(connection, thread):
    values = connection.call("t3_pending_request", action="list", threadId=thread).get("requestIds")
    return [key for key in values[:4] if valid(REQUEST_ID, key)] if isinstance(values, list) else []


def choice_options(row):
    choices = {}
    options = row.get("options", [])
    if not isinstance(options, list) or len(options) > 20 or not all(isinstance(item, dict) for item in options):
        return {}
    for option in options:
        label = option.get("label")
        value = option.get("value", label)
        if plain(label, 200) and plain(value, 400) and label not in choices:
            choices[label] = (value, option.get("description"))
        else:
            return {}
    return choices


def question_revision(rows):
    return hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def questions(connection, thread):
    out = []
    for key in request_ids(connection, thread):
        items = []
        try:
            rows = question(connection, thread, key)
        except remote.Refused as exc:
            if str(exc) in ("already_resolved", "not_found", "expired"):
                continue
            raise
        for row in rows:
            options = choice_options(row)
            custom = row.get("allowCustomAnswer") is not False
            if not valid(REQUEST_ID, row.get("id")) or (not options and (row.get("options") or not custom)):
                items.clear()
                break
            items.append(dict(id=row["id"], header=clean(row.get("header"), 200),
                              question=clean(row.get("question"), 800),
                              options=[dict(label=label, description=clean(description, 500))
                                       for label, (_, description) in options.items()],
                              allowCustomAnswer=custom, multiSelect=row.get("multiSelect") is True, required=row.get("required") is not False))
        if items:
            out.append(dict(requestId=key, questions=items, revision=question_revision(rows)))
    return {"requests": out}


def answer(connection, thread, key, selected, confirmed, attempt=None, revision=None):
    try:
        rows = question(connection, thread, key)
    except remote.Refused as exc:
        return {"code": "question_closed" if str(exc) in ("already_resolved", "not_found", "expired") else "write_refused"}
    if revision and question_revision(rows) != revision:
        return {"code": "question_changed"}
    items = {row["id"]: row for row in rows}
    if not selected.keys() <= items.keys():
        return {"code": "bad_answer"}
    resolved, review = {}, []
    for ident, row in items.items():
        values = selected.get(ident, [])
        options = choice_options(row)
        multi = row.get("multiSelect") is True
        custom = row.get("allowCustomAnswer") is not False
        if ((not options and (row.get("options") or not custom)) or (not values and row.get("required") is not False) or (len(values) > 1 and not multi)
                or len(set(values)) != len(values) or any(value not in options and not custom for value in values)):
            return {"code": "bad_answer"}
        if not values:
            continue
        chosen = [options[label][0] if label in options else label for label in values]
        resolved[ident] = chosen if multi else next(iter(chosen), "")
        for label in values:
            option = (label, *options.get(label, (label, label)))
            if not all(isinstance(text, str) and is_decline(text) for text in option):
                header = row.get("header")
                if isinstance(header, str) and header.casefold() not in ("question", "questions"):
                    review.append(header)
                review.extend((row.get("question"), *option))
    if any(remote.requires_confirmation(clean(text, len(text)), "answer", confirmed)
           for text in review if isinstance(text, str)):
        return {"code": "confirmation_required"}
    if attempt and not t3_media.claim("answer:" + json.dumps([thread, key], separators=(",", ":"))):
        return {"code": "answer_unconfirmed"}
    try:
        receipt = connection.call("t3_pending_request", action="respond", threadId=thread, requestId=key, answers=resolved)
        if type(receipt.get("sequence")) is not int or receipt["sequence"] < 0:
            return {"code": "answer_unconfirmed"}
    except remote.Refused as exc:
        if attempt:
            t3_media.release("answer:" + json.dumps([thread, key], separators=(",", ":")))
        return {"code": "question_closed" if str(exc) in ("request_not_found", "already_resolved", "expired", "not_found") else "write_refused"}
    except remote.RemoteError:
        return {"code": "answer_unconfirmed"}
    return {"ok": True}


def queue_message(connection, thread, message, mode, key):
    result = connection.call("t3_thread_send", threadId=thread, message=message, mode=mode, clientRequestId=key)
    if result.get("threadId") != thread:
        raise remote.RemoteError("T3 did not acknowledge the requested thread")
    message_id = result.get("messageId")
    if valid(REQUEST_ID, message_id):
        quiet.mark_phone_message(message_id)
    return result.get("delivery")


def owner_tell(thread, text, key, *, from_phone=False, track_owner=True) -> DeliveryResult:
    if not valid(store.THREAD, thread):
        return DeliveryResult("failed", "invalid T3 thread id")
    settings = remote.local_settings()
    maximum = remote.ceiling(settings)
    connection = remote.client()
    if connection is None:
        if not remote.legacy_allowed(settings):
            return DeliveryResult("failed", "T3 Tell needs a writable OAuth grant or local full-access mode with no grant",
                                  "write_refused")
        return t3_adapter.tell(thread, text, track_owner=track_owner or from_phone)
    if not remote.may_write(settings):
        return DeliveryResult("failed", "T3 Tell is disabled because this machine's OAuth grant is configured read-only",
                              "write_refused")
    try:
        connection.connect()
        info, _ = thread_info(connection, thread)
        if info.get("archived") is True or info.get("archivedAt") or info.get("deletedAt"):
            return DeliveryResult("failed", "This thread is archived.", "write_refused")
        mode = info.get("runtimeMode")
        if runtime_allowed(mode, maximum):
            maximum = remote.grant_ceiling(connection, maximum)
        if not runtime_allowed(mode, maximum):
            if mode == "full-access" and maximum == "approval-required":
                return DeliveryResult("failed", "This thread uses Full Access. Hearwire has Supervised access on this machine. Open this thread in T3 to continue.",
                                      "thread_runtime")
            return DeliveryResult("failed", "Hearwire does not have permission to send to this thread.", "thread_runtime")
    except remote.RemoteError:
        return DeliveryResult("failed", "Could not check access to this thread.", "access_unavailable")
    try:
        return t3_adapter.send_outcome(queue_message(connection, thread, text, "queue", key))
    except remote.Refused:
        return DeliveryResult("failed", "T3 refused this message.", "write_refused")
    except remote.RemoteError:
        return DeliveryResult("failed", "Delivery is unconfirmed. Check this thread for your message.", "tell_unconfirmed")


def mutate(connection, record, maximum):
    op, thread = record["op"], record["thread"]
    info, _ = thread_info(connection, thread)
    if op in ("answer", "queue", "steer", "restart") and op in allowed_actions(info, remote.FEATURES, maximum):
        maximum = remote.grant_ceiling(connection, maximum)
    if op == "answer" and not runtime_allowed(info.get("runtimeMode"), maximum):
        return {"code": "thread_runtime"}
    if op == "answer" and record["requestId"] not in request_ids(connection, thread):
        return {"code": "question_closed"}
    if op not in allowed_actions(info, remote.FEATURES, maximum):
        return {"code": "unsupported"}
    if op in ("queue", "steer", "restart"):
        queue_message(connection, thread, record["text"], op, record["id"])
    elif op == "interrupt":
        run = info.get("activeRunId")
        if not isinstance(run, str) or not run:
            return {"code": "unsupported"}
        result = connection.call("t3_thread_interrupt", threadId=thread, runId=run, clientRequestId=record["id"])
        if result.get("status") == "no_active_run":
            return {"code": "unsupported"}
    elif op == "answer":
        return answer(connection, thread, record["requestId"], record["answers"], record.get("confirmed"), record.get("attempt"), record.get("revision"))
    elif op == "rename":
        connection.call("t3_thread_update", threadId=thread, action="rename", title=record["text"])
    else:
        connection.call("t3_thread_organize", threadId=thread, action=op)
    return {"ok": True}


def plain(value, maximum):
    return (isinstance(value, str) and bool(value.strip()) and len(value) <= maximum
            and not has_controls(value) and clean(value, maximum) == value)


def request_fields(op, obj):
    if op not in OPS:
        raise ValueError("Unknown T3 operation")
    values = {"op": op}
    if op == "access" and "accessVersion" in obj:
        if type(obj["accessVersion"]) is not int or obj["accessVersion"] != 1:
            raise ValueError("Invalid access version")
        values["accessVersion"] = 1
    if op not in ("search", "digest", "speak_digest", "list"):
        tid = obj.get("thread")
        if not valid(store.THREAD, tid):
            raise ValueError("Invalid thread")
        values["thread"] = tid
    if op == "list":
        if "cursor" in obj:
            cursor = obj["cursor"]
            if not isinstance(cursor, str) or not 1 <= len(cursor) <= store.CURSOR_MAX:
                raise ValueError("Invalid cursor")
            values["cursor"] = cursor
        if "limit" in obj:
            if type(obj["limit"]) is not int or not 1 <= obj["limit"] <= 200:
                raise ValueError("Invalid limit")
            values["limit"] = obj["limit"]
        if "archived" in obj:
            if obj["archived"] not in ("active", "archived", "all"):
                raise ValueError("Invalid archive filter")
            values["archived"] = obj["archived"]
    if op == "attachment":
        ref, offset = obj.get("ref"), str(obj.get("offset"))
        if not valid(REQUEST_ID, ref) or not offset.isascii() or not offset.isdigit() or len(offset) > 8:
            raise ValueError("Invalid attachment reference")
        values.update(ref=ref, offset=int(offset))
    if op == "photo":
        t3_media.photo_batch(obj)
        caption = obj.get("text", "")
        if not t3_media.valid_uuid(obj.get("attempt")) or (caption != "" and not plain(caption, 4000)):
            raise ValueError("Invalid photo")
        values.update(attempt=obj["attempt"], text=caption)
        key = "images" if "images" in obj else "image"
        values[key] = obj[key]
    if op in TEXT_ACTIONS:
        maximum = 160 if op == "rename" else 4000
        if not plain(obj.get("text"), maximum):
            raise ValueError("Invalid text")
        values["text"] = obj["text"].strip()
    if op == "listen":
        if obj.get("listen") not in ("auto", "on", "off"):
            raise ValueError("Invalid Listen mode")
        values["listen"] = obj["listen"]
    if op == "search":
        if not plain(obj.get("q"), 200) or len(obj["q"].strip()) < 2:
            raise ValueError("Invalid search query")
        values["q"] = obj["q"].strip()
    if op == "answer":
        key, answers = obj.get("requestId"), obj.get("answers")
        if not valid(REQUEST_ID, key) or not isinstance(answers, dict) or not 1 <= len(answers) <= 12:
            raise ValueError("Invalid answer")
        if not all(valid(REQUEST_ID, k) and isinstance(a, list) and len(a) <= 20
                   and all(plain(x, 200) for x in a) for k, a in answers.items()):
            raise ValueError("Invalid answer choices")
        if "revision" in obj:
            revision = obj["revision"]
            if not isinstance(revision, str) or len(revision) != 64 or any(char not in "0123456789abcdef" for char in revision):
                raise ValueError("Invalid question revision")
            values["revision"] = revision
        if "attempt" in obj:
            if not t3_media.valid_uuid(obj["attempt"]):
                raise ValueError("Invalid answer attempt")
            values["attempt"] = obj["attempt"]
        values.update(requestId=key, answers=answers)
    if "confirmed" in obj:
        if type(obj["confirmed"]) is not bool:
            raise ValueError("Invalid confirmation")
        values["confirmed"] = obj["confirmed"]
    return values


def digest():
    rows = [dict(thread=row["thread"], title=clean(row["title"], 160), at=row["at"])
            for row in quiet.quiet_digest() if valid(store.THREAD, row["thread"])]
    return dict(count=len(rows), threads=rows)


def speak_digest():
    import hearwire

    if os.path.exists(hearwire.speak.OFF):
        return False
    rows = digest()["threads"]
    count = len(rows)
    title = "Quiet thread digest"
    text = f"{count} background {'thread' if count == 1 else 'threads'} finished."
    names = [" ".join(row["title"].split()) for row in rows[:5] if row["title"].strip()]
    if names:
        text += " " + ". ".join(names) + "."
    hearwire.deliver(dict(version=1, project=title, agent="hearwire", kind="speak", text=text))
    return True


def receive(record):
    try:
        fields = request_fields(record.get("op"), record)
        op = fields["op"]
        thread = fields.get("thread")
        text = fields.get("text", "")
        if remote.requires_confirmation(text, op, fields.get("confirmed")):
            return True, {"code": "confirmation_required"}
        if op in ("listen", "listen_state") and not local_thread(thread):
            return True, {"code": "not_found"}
        if op == "attachment":
            return True, t3_media.part(thread, fields["ref"], fields["offset"])
        if op == "listen_state":
            return True, {"listen": quiet.listen_mode(thread)}
        if op == "listen":
            quiet.set_listen_mode(thread, fields["listen"])
            return True, {"ok": True, "listen": fields["listen"]}
        if op == "digest":
            return True, digest()
        if op == "speak_digest":
            return (True, {"ok": True}) if speak_digest() else (False, "Speech unavailable")
        if op == "list":
            from inbox_t3 import inventory
            try:
                rows, next_cursor, has_more = inventory(
                    cursor=fields.get("cursor"), limit=fields.get("limit", 50),
                    archived=fields.get("archived", "active"))
            except FileNotFoundError:
                return True, {"code": "unsupported"}
            except ValueError:
                return False, "invalid cursor or archive filter"
            except (OSError, sqlite3.Error):
                return False, "T3 projection unavailable"
            return True, dict(threads=rows, nextCursor=next_cursor, hasMore=has_more)
        settings = remote.local_settings()
        if op in ("photo", "access"):
            connection, maximum = remote.photo_connection(settings)
            if connection is None:
                if op == "access":
                    return True, cli_access(settings, thread, states=fields.get("accessVersion") == 1)
                return True, {"code": "unsupported"}
            try:
                connection.connect()
                info, _ = thread_info(connection, thread)
                maximum = remote.grant_ceiling(connection, maximum)
                if op == "access":
                    return True, access_snapshot(connection, settings, thread, info, maximum,
                                                 states=fields.get("accessVersion") == 1)
                if not remote.PHOTO_TOOLS <= remote.tools_available(connection):
                    return True, {"code": "unsupported"}
            except remote.RemoteError:
                return True, {"code": "access_unavailable" if op == "access" else "photo_prepare_failed"}
            if "queue" not in allowed_actions(info, ("queue",), maximum):
                return True, {"code": "photo_runtime"}
            return True, t3_media.send_photo(connection, thread, fields)
        connection = remote.client()
        if not connection or (op in MUTATIONS and not remote.may_write(settings)):
            return True, {"code": "unsupported"}
        if op == "answer":
            try:
                connection.connect()
                return True, mutate(connection, dict(fields, id=record["id"]), remote.ceiling(settings))
            except remote.Refused:
                return True, {"code": "write_refused"}
            except remote.RemoteError:
                # Dispatch errors are handled inside answer(); this failure was on a preflight read.
                return True, {"code": "access_unavailable"}
        connection.connect()
        if op == "questions":
            return True, questions(connection, thread)
        if op == "detail":
            tools = remote.tools_available(connection)
            features = [key for key, tool in remote.FEATURES.items() if tool in tools and remote.may_write(settings)]
            maximum = remote.grant_ceiling(connection, remote.ceiling(settings))
            return True, detail(connection, thread, features, maximum,
                                activity_details=record.get("activityDetails") is True,
                                remote_children=record.get("remoteChildren") is True)
        if op == "search":
            data = connection.call("t3_thread_search", query=fields["q"], limit=30)
            return True, {"matches": [
                dict(thread=row["threadId"], title=clean(row.get("title"), 160),
                     snippet=clean(t3_adapter.visible_text(row.get("snippet")), 240))
                for row in entries(data.get("matches"), 30) if valid(store.THREAD, row.get("threadId"))]}
        return True, mutate(connection, dict(fields, id=record["id"]), remote.ceiling(settings))
    except (OSError, ValueError, sqlite3.Error, KeyError):
        return False, "T3 operation failed"


def inbox_organize(record):
    from datetime import timedelta

    if not remote.may_write(remote.local_settings()):
        return True, {"applied": False}
    connection = remote.client()
    if connection is None:
        return True, {"applied": False}
    op, thread = record["action"], record["thread"]
    args = dict(threadId=thread, action=op)
    if op == "snooze":
        until = record.get("until")
        now = datetime.now(timezone.utc)
        if type(until) not in (int, float) or not now.timestamp() < until <= (now + timedelta(days=30)).timestamp():
            return False, "Invalid snooze time"
        args["snoozedUntil"] = datetime.fromtimestamp(until, timezone.utc).isoformat(timespec="milliseconds")
    try:
        connection.connect().call("t3_thread_organize", **args)
        return True, {"applied": True}
    except remote.RemoteError:
        return False, "T3 organization request failed"


def error(handler, status, code):
    if code == "confirmation_required":
        return handler.reply(dict(error=code, code=code, risky=True), status)
    return handler.reply(dict(error=code, code=code), status)


def handle(handler, method):
    try:
        url = urlsplit(handler.path)
        route = url.path.removeprefix(PREFIX + "/")
        if method == "GET":
            if route not in ("access", "attachment", "detail", "questions", "search", "digest", "listen"):
                return error(handler, 404, "not_found")
            params = parse_qs(url.query, max_num_fields=4, keep_blank_values=True)
            if any(len(v) != 1 for v in params.values()):
                raise ValueError("Duplicate parameter")
            obj = {key: val[0] for key, val in params.items()}
            op = "detail" if route == "listen" else route
        else:
            if route not in ("action", "listen", "digest", "photo"):
                return error(handler, 404, "not_found")
            obj = handler.body(110_000 if route == "photo" else 16384)
            op = obj.get("action") if route == "action" else ("speak_digest" if route == "digest" else route)
            if route == "action" and op not in MUTATIONS:
                raise ValueError("Invalid action")
        origin = obj.get("origin")
        if not valid(store.ID, origin):
            raise ValueError("Invalid origin")
        if ((method == "POST" and not may_control(handler, origin))
                or (method == "GET" and not may_read(handler, origin))
                or (route in ("listen", "digest") and not speech_controls(handler, origin))):
            return error(handler, 403, "forbidden")
        if route == "photo" and not may_control(handler, origin):
            return error(handler, 403, "forbidden")
        fields = request_fields(op, obj)
        allowed = (fields.keys() - {"op"}) | {"origin"}
        if route == "action":
            allowed.add("action")
        if obj.keys() - allowed:
            raise ValueError("Unexpected request field")
        text = fields.get("text", "")
        confirmed = fields.get("confirmed")
        if method == "POST" and confirmed is not True and (
                handler.hub.borderline_hold(handler.device) or remote.requires_confirmation(text, op, confirmed)):
            return error(handler, 409, "confirmation_required")
        capabilities = handler.hub.catalog(origin)
        if not capabilities:
            return error(handler, 404, "not_found")
        active_features = machine_features(capabilities)
        if op == "photo" and "images" in fields and "photo_group" not in active_features:
            return error(handler, 409, "unsupported")
        if route == "listen" and method == "GET":
            fields["op"] = "listen_state"
            if "listen" not in active_features:
                return error(handler, 409, "unsupported")
        elif op != "attachment" and feature(op) not in active_features:
            return error(handler, 409, "unsupported")
        if "thread" in fields and op != "unarchive":
            thread = fields["thread"]
            # A same-named thread in another origin is never a valid target here.
            from inbox import Inbox
            target = handler.hub.inbox.find(origin, thread)
            if not target and isinstance(getattr(handler.hub, "inbox", None), Inbox):
                target = handler.hub.inbox.t3_session(origin, thread)
            if not target and op in ("access", "photo", "attachment", "detail", "questions", "answer"):
                target = next((s for s in handler.hub.live_sessions()
                               if (s["origin"], s["thread"]) == (origin, thread)), None)
            if not target or target.get("t3") is not True:
                return error(handler, 404, "not_found")
        if method == "POST":
            from delivery_receipts import note
            note(handler, origin=origin, thread=fields.get("thread"), request_id=fields.get("requestId"))
        if fields["op"] == "detail":
            fields.update(activityDetails=True, remoteChildren=True)
        result = handler.hub.command(origin, KIND, dict(fields, private=True))
        if result.get("status") != "ok":
            from inbox_api import machine_error
            return machine_error(handler, result)
        data = result["data"]
        if "code" in data:
            return error(handler, 404 if data["code"] == "not_found" else 409, data["code"])
        if op in ("access", "questions"):
            data = dict(data, origin=origin, thread=fields["thread"])
            if op == "access":
                data["photo"] = data["photo"] and may_control(handler, origin)
                if "text" in data:
                    data["text"] = data["text"] and device_scope.permits(handler, origin)
                data["answer"] = data["answer"] and may_control(handler, origin)
        if op == "detail" and route != "listen":
            data = dict(data, origin=origin)
            if not may_control(handler, origin):
                data["actions"] = []
            if not speech_controls(handler, origin):
                data.pop("listen", None)
        if method == "POST":
            from delivery_receipts import note

            note(handler, origin=origin, thread=fields.get("thread"), request_id=fields.get("requestId"))
            if op in ("archive", "unarchive", "settle", "unsettle", "pin", "unpin", "snooze", "unsnooze"):
                try:
                    box = handler.hub.inbox
                    pair = (origin, fields["thread"])
                    bridge_until = box.clock() + box.PENDING_NATIVE_S
                    if op in ("archive", "unarchive"):
                        box.annotate(pair, archived=op == "archive")
                    elif op == "settle":
                        cur = box.find(*pair)
                        if cur:
                            box.annotate(pair, settled=None, settled_bridge=[cur["revision"], bridge_until])
                    elif op == "unsettle":
                        box.annotate(pair, settled=None, settled_bridge=None)
                    elif op in ("pin", "unpin"):
                        box.annotate(pair, pinned=None, pinned_bridge=[op == "pin", bridge_until])
                    elif op == "unsnooze":
                        box.annotate(pair, snoozed_until=None, snoozed_bridge=[None, bridge_until])
                except OSError:
                    pass  # T3 has already applied the action.
            audit(handler, origin, fields.get("thread", "hearwire-quiet-digest"), op)
        return handler.reply(data)
    except (ValueError, TypeError, KeyError, RecursionError):
        return error(handler, 400, "invalid_input")
    except OSError:
        return error(handler, 503, "machine_unavailable")


def audit(handler, origin, thread, action):
    try:
        hub_audit.delivery(handler.hub.root, uuid.uuid4().hex, handler.device, dict(origin=origin, thread=thread),
                           "", via="t3:" + action, verdict="delivered")
    except OSError:
        pass  # The machine already performed the operation.
