"""HTTP adapter for the hub thread inbox."""

from urllib.parse import parse_qs, urlsplit

import hub_store as store
import device_scope
from inbox import identifier, timestamp
import talkback


PREFIX = "/v1/inbox"
STATUSES = ("working", "needs", "new_reply", "done")
FLAGS = ("pinned", "settled", "snoozed", "needs_you")
DETAILS = ("needs_approval", "needs_input", "waiting", "working", "limited", "failed", "stopped", "done", "ready")


def error(handler, status, message, code):
    return handler.reply(dict(error=message, code=code), status)


def filters_for(query):
    filters = {}
    for key, value in query.items():
        if key in FLAGS and value in ("true", "false"):
            filters[key] = value == "true"
        elif key == "status" and value in STATUSES:
            filters[key] = value
        elif key == "status_detail" and value in DETAILS:
            filters[key] = value
        elif key == "origin" and identifier(value, store.ID):
            filters[key] = value
        elif key == "project" and len(value) <= 160:
            filters[key] = value
        else:
            raise ValueError("invalid inbox filter")
    return filters


def target_for(inbox, obj):
    origin, thread = obj.get("origin"), obj.get("thread")
    if not identifier(origin, store.ID) or not identifier(thread, store.THREAD):
        raise ValueError("expected origin and thread")
    return inbox.find(origin, thread)


def handle(handler, method):
    url = urlsplit(handler.path)
    try:
        if method == "GET":
            values = parse_qs(url.query, keep_blank_values=True, max_num_fields=8)
            if any(len(v) != 1 for v in values.values()):
                raise ValueError("duplicate inbox parameter")
            return get(handler, url.path, {key: value[0] for key, value in values.items()})
        return post(handler, url.path, handler.body(4096))
    except (ValueError, TypeError, RecursionError):
        return error(handler, 400, "invalid inbox request", "invalid_input")
    except OSError:
        return error(handler, 503, "thread inbox unavailable", "inbox_unavailable")


def get(handler, path, query):
    inbox = handler.hub.inbox
    if path == PREFIX:
        filters = filters_for(query)
        own = device_scope.limit(handler)
        if own is not None:
            if filters.get("origin", own) != own:
                return error(handler, 403, "forbidden", "forbidden")
            filters["origin"] = own
        listing = inbox.listing(handler.device, filters)
        if own is not None:
            listing["issues"] = [issue for issue in listing["issues"] if issue.get("origin") == own]
        return handler.reply(listing)
    if path not in (PREFIX + "/reply", PREFIX + "/lines"):
        return error(handler, 404, "unknown inbox endpoint", "not_found")
    target = target_for(inbox, query)
    if not target:
        return error(handler, 404, "unknown thread", "not_found")
    origin, thread = target["origin"], target["thread"]
    if not device_scope.permits(handler, origin):
        return error(handler, 403, "forbidden", "forbidden")
    if target["t3"]:
        from t3_controls import may_read
        if not may_read(handler, origin):
            return error(handler, 403, "forbidden", "forbidden")
    if path.endswith("/lines"):
        return handler.reply(dict(lines=inbox.thread_clips(origin, thread)))
    want = query.get("revision")
    if want and want != target["revision"]:
        return error(handler, 409, "thread has a newer revision", "revision_changed")
    fields = dict(thread=thread, t3=target["t3"], transcript=target.get("transcript", ""), limit=talkback.READ_MAX,
                  private=True, copy_reply=True, agent=target["agent"])
    answer = handler.hub.command(origin, "read", fields)
    if answer.get("status") != "ok":
        return machine_error(handler, answer)
    data = answer.get("data") or {}
    message = next((m for m in reversed(data.get("messages") or [])
                    if m.get("role") == "assistant" and m.get("text")), None)
    if not message:
        return error(handler, 404, "no assistant reply is available", "reply_unavailable")
    latest = inbox.find(origin, thread)
    if not latest or latest["revision"] != target["revision"]:
        return error(handler, 409, "thread has a newer revision", "revision_changed")
    return handler.reply(dict(origin=origin, thread=thread, revision=target["revision"], text=message["text"]))


def machine_error(handler, answer):
    if answer.get("status") in ("queued", "expired"):
        return error(handler, 504, "the owning machine did not answer in time", "machine_timeout")
    return error(handler, 502, "the owning machine could not complete the request", "machine_failed")


def post(handler, path, obj):
    inbox = handler.hub.inbox
    if path == PREFIX + "/replay":
        key = obj.get("id")
        if not identifier(key, store.LINE_ID):
            raise ValueError("invalid line id")
        clip = inbox.clip(key)
        if clip and not device_scope.permits(handler, clip.get("origin")):
            return error(handler, 403, "forbidden", "forbidden")
        return handler.reply(clip) if clip else error(handler, 404, "audio clip unavailable", "clip_unavailable")
    action = path.removeprefix(PREFIX + "/")
    if action not in ("seen", "pin", "settle", "snooze"):
        return error(handler, 404, "unknown inbox endpoint", "not_found")
    target = target_for(inbox, obj)
    if not target:
        return error(handler, 404, "unknown thread", "not_found")
    origin, thread, revision = (target[key] for key in ("origin", "thread", "revision"))
    if not device_scope.permits(handler, origin):
        return error(handler, 403, "forbidden", "forbidden")
    pair = origin, thread
    if action == "seen":
        if obj.get("revision") != revision:
            return error(handler, 409, "thread has a newer revision", "revision_changed")
        inbox.annotate(pair, seen=(handler.device, revision))
        return handler.reply(dict(ok=True))
    with inbox.organization_lock(pair):
        target = inbox.find(*pair)
        if not target:
            return error(handler, 404, "unknown thread", "not_found")
        return organize(handler, action, obj, target, pair)


def organize(handler, action, obj, target, pair):
    inbox = handler.hub.inbox
    origin, thread = pair
    revision = target["revision"]
    native = False
    allowed = False
    if target["t3"]:
        from t3_controls import audit, machine_features, may_control
        allowed = may_control(handler, origin)
        native = allowed and "organize" in machine_features(handler.hub.catalog(origin))
        if native and handler.hub.borderline_hold(handler.device) and obj.get("confirmed") is not True:
            return handler.reply(dict(error="confirmation_required", code="confirmation_required", risky=True), 409)
    if action == "pin":
        if type(obj.get("pinned")) is not bool:
            raise ValueError("expected pinned boolean")
        if native:
            cmd = "pin" if obj["pinned"] else "unpin"
            answer = handler.hub.command(origin, "inbox_manage", dict(thread=thread, t3=True, action=cmd, private=True))
            if answer.get("status") != "ok":
                return machine_error(handler, answer)
            if (answer.get("data") or {}).get("applied") is True:
                inbox.annotate(pair, pinned=None,
                               pinned_bridge=[obj["pinned"], inbox.clock() + inbox.PENDING_NATIVE_S])
                audit(handler, origin, thread, cmd)
                return handler.reply(dict(ok=True, backend="t3"))
        inbox.annotate(pair, pinned=obj["pinned"], pinned_bridge=None)
        return handler.reply(dict(ok=True))
    settled_flag = True
    if action == "settle":
        settled_flag = obj.get("settled", True)
        if type(settled_flag) is not bool:
            raise ValueError("expected settled boolean")
        changes = dict(settled=settled_flag, settled_bridge=None)
    else:
        changes = {}
    if action == "snooze":
        until = obj.get("until")
        now = inbox.clock()
        if not timestamp(until) or not now < until <= now + 30 * 86400:
            raise ValueError("expected a snooze time within 30 days")
        changes["snoozed_until"] = until
        changes["snoozed_bridge"] = None
        changes["snoozed_at"] = now   # only a question asked after this wakes the thread early
    applied = False
    cmd = ("settle" if settled_flag else "unsettle") if action == "settle" else action
    if allowed and (inbox.should_delegate(origin, cmd) or native):
        fields = dict(thread=thread, t3=True, action=cmd, private=True)
        if action == "snooze":
            fields["until"] = until
        answer = handler.hub.command(origin, "inbox_manage", fields)
        if answer.get("status") != "ok":
            return machine_error(handler, answer)
        applied = (answer.get("data") or {}).get("applied") is True
    if applied:
        if native:
            audit(handler, origin, thread, cmd)
        bridge_until = inbox.clock() + inbox.PENDING_NATIVE_S
        changes.clear()
        if action == "settle":
            bridge_val = revision if settled_flag else False
            changes.update(settled=None, settled_bridge=[bridge_val, bridge_until])
        elif action == "snooze":
            changes.update(snoozed_until=None, snoozed_bridge=[until, bridge_until], snoozed_at=now)
    if action == "settle" and settled_flag and target["phase"] in ("idle", "finished"):
        changes["seen"] = handler.device, revision
    if action == "settle" and not settled_flag:
        changes["unsettled_at"] = inbox.clock()
    if changes:
        inbox.annotate(pair, **changes)
    return handler.reply(dict(ok=True, backend="t3" if applied else "hearwire"))
