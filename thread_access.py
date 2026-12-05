"""Read-only, destination-bound snapshot of the phone thread's available actions."""
import sqlite3
import time
from urllib.parse import parse_qs, urlsplit

import device_scope
import hub_store as store
import t3_controls
import t3_media
import talkback

PROBE_WAIT_S = 5


def handle(handler):
    try:
        query = parse_qs(urlsplit(handler.path).query, keep_blank_values=True, max_num_fields=2)
        if set(query) != {"origin", "thread"} or any(len(values) != 1 for values in query.values()):
            raise ValueError("Expected one origin and one thread")
        origin, thread = query["origin"][0], query["thread"][0]
        if not store.ID.fullmatch(origin) or not store.THREAD.fullmatch(thread):
            raise ValueError("Invalid thread identity")
    except ValueError:
        return t3_controls.error(handler, 400, "invalid_input")
    if not device_scope.permits(handler, origin):
        return t3_controls.error(handler, 403, "forbidden")
    try:
        target = next((s for s in handler.hub.live_sessions()
                       if (s["origin"], s["thread"]) == (origin, thread)), None)
        live = target is not None
        if not live:
            from inbox import Inbox
            box = getattr(handler.hub, "inbox", None)
            target = (box.find(origin, thread) or (box.t3_session(origin, thread) if isinstance(box, Inbox) else None)) if box else None
        if not target:
            return t3_controls.error(handler, 404, "not_found")
        connector = talkback.route_kind(target) or "transcript"
        snapshot = dict(version=1, origin=origin, thread=thread, connector=connector,
                        text={"state": "unsupported"}, photos={"state": "unsupported", "maxCount": 0, "maxTotalBytes": 0},
                        answer={"state": "unsupported"})
        if connector == "mcp" and live:
            # The bound agent pulls from the hub. Queuing is independent of the desktop voice relay.
            snapshot["text"].update(state="ready", delivery="queued")
            limit = target.get("photo_batch") or 1
            if ((target.get("photo_until") or 0) > time.time() and type(limit) is int
                    and 1 <= limit <= t3_media.MAX_PHOTOS):
                snapshot["photos"].update(state="ready", maxCount=limit, maxTotalBytes=t3_media.MAX_IMAGE)
            pending = handler.hub.cards.history(origin, thread, pending=True)
            snapshot["answer"]["state"] = "ready" if pending else "no_request"
            if target.get("managed") and (target.get("managed_until") or 0) <= time.time():
                snapshot.update(text={"state": "offline"}, photos=dict(state="offline", maxCount=0, maxTotalBytes=0))
        elif connector == "t3":
            t3_access(handler, target, live, snapshot)
        elif live and connector in ("local", "pty", "tmux"):
            state = native_state(handler.hub, target, connector)
            snapshot["text"]["state"] = state
            if state == "ready":
                snapshot["text"]["delivery"] = {"local": "queued", "pty": "staged", "tmux": "submitted"}[connector]
        if not t3_controls.may_control(handler, origin):
            snapshot["photos"] = dict(state="forbidden", maxCount=0, maxTotalBytes=0)
        return handler.reply(snapshot)
    except (OSError, sqlite3.Error):
        return t3_controls.error(handler, 503, "machine_unavailable")


def native_state(hub, target, connector):
    if target.get("online") is False:
        return "offline"
    fields = dict(connector=connector, thread=target["thread"], private=True)
    if connector == "tmux":
        fields["tmux"] = target["tmux"]
    response = hub.command(target["origin"], "thread_access", fields, wait=PROBE_WAIT_S)
    data = response.get("data")
    if (response.get("status") == "ok" and isinstance(data, dict)
            and data.get("thread") == target["thread"] and data.get("connector") == connector
            and data.get("state") in ("ready", "unsupported", "unknown")):
        return data["state"]
    return "unknown"


def t3_access(handler, target, live, snapshot):
    origin, thread = snapshot["origin"], snapshot["thread"]
    features = t3_controls.machine_features(handler.hub.catalog(origin))
    default = "offline" if target.get("online") is False else "unknown"
    for action in ("text", "photos", "answer"):
        snapshot[action]["state"] = default
    if default == "offline" or "access" not in features:
        return

    from t3_relay_schema import t3_reply
    request = dict(thread=thread, op="access", private=True, accessVersion=1)
    response = handler.hub.command(origin, t3_controls.KIND, request, wait=PROBE_WAIT_S)
    data = response.get("data")
    if response.get("status") != "ok" or not isinstance(data, dict) or not t3_reply(request, data):
        return
    if "code" in data:
        if data["code"] == "unsupported":
            for action in ("text", "photos", "answer"):
                snapshot[action]["state"] = "unsupported"
        return

    snapshot.update(runtimeMode=data["runtimeMode"], maximum=data["maximum"])
    for action, key in (("text", "text"), ("photos", "photo"), ("answer", "answer")):
        if key == "answer" and not t3_controls.may_control(handler, origin):
            state = "forbidden"
        elif key in ("photo", "answer") and key not in features:
            state = "unsupported"
        elif "states" in data:
            state = data["states"][key]
        else:
            state = legacy_state(data, key)
        snapshot[action]["state"] = state

    if snapshot["text"]["state"] == "ready":
        snapshot["text"]["delivery"] = "submitted"
    if snapshot["photos"]["state"] == "ready":
        snapshot["photos"].update(maxCount=t3_media.MAX_PHOTOS if "photo_group" in features else 1,
                                  maxTotalBytes=t3_media.MAX_IMAGE)


def legacy_state(data, key):
    mode, maximum = data["runtimeMode"], data["maximum"]
    if mode not in t3_controls.remote.MODES or maximum not in t3_controls.remote.MODES:
        return "unknown"
    if not t3_controls.runtime_allowed(mode, maximum):
        return "forbidden"
    if key not in data:
        return "unknown"
    if data[key]:
        return "ready"
    # Older origins cannot distinguish a missing ordinary question from a write restriction.
    return "unknown" if key == "answer" else "unsupported"


def probe(record):
    """Inspect the same local destination the origin will validate again when a user sends."""
    connector, thread = record.get("connector"), record.get("thread")
    if not isinstance(thread, str) or not store.THREAD.fullmatch(thread):
        return False, "invalid thread"
    if connector == "local":
        import localchat
        ready = localchat.ID.fullmatch(thread) and localchat.DB.is_file() and localchat.thread(thread) is not None
    elif connector == "pty":
        from terminal_wrapper import draft_available
        ready = draft_available(thread)
    elif connector == "tmux":
        from hook.inject import bound_foreground_agent
        pane = record.get("tmux")
        ready = isinstance(pane, str) and store.PANE.fullmatch(pane) and bound_foreground_agent(pane, thread)
        if not ready:
            return True, dict(thread=thread, connector=connector, state="unknown")
    else:
        return False, "unsupported connector"
    return True, dict(thread=thread, connector=connector, state="ready" if ready else "unsupported")
