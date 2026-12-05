"""Write side of the authenticated relay protocol. The transport supplies origin."""
import hashlib
import json
import math
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import time

import hub_store as store
from language import normalize_language
import speech_policy
from t3_relay_schema import subagent_schema, t3_reply, text as t3_text_field
from t3_media import valid_uuid
from t3_text import clean as t3_clean, event_text as t3_event_text
from hook.inbox_hook import valid_milestone_text


class InvalidRelayBody(ValueError):
    pass


def require(ok, message="invalid relay body"):
    if not ok:
        raise ValueError(message)


def string(limit):
    return lambda value: type(value) is str and len(value) <= limit and "\0" not in value


def choices(*options):
    return lambda value: type(value) is str and value in options


def matches(pattern):
    return lambda value: type(value) is str and pattern.fullmatch(value) is not None


def optional(check):
    return lambda value: value is None or check(value)


def array(limit, check):
    return lambda value: type(value) is list and len(value) <= limit and all(check(item) for item in value)


def fields(required="", /, **schema):
    """Exact field allowlist, independently specifying which fields must be present."""
    keys = set(required.split())
    return lambda obj: (type(obj) is dict and keys <= obj.keys() <= schema.keys()
                        and all(schema[key](value) for key, value in obj.items()))


def number(value):
    return type(value) in (int, float) and 0 <= value <= 2**63 and math.isfinite(value)


def integer(value):
    return type(value) is int and 0 <= value < 2**63


def boolean(value):
    return type(value) is bool


def device(value):
    return (matches(store.ID)(value) and value.lower() not in ("muted", "unassigned", "policy")
            and not value.endswith(".") and not PureWindowsPath(value).is_reserved())


thread = matches(store.THREAD)
# Display-only T3 references can include percent-encoded components. Routable session
# records and request targets still use the hub's stricter THREAD grammar.
display_thread = matches(re.compile(r"[A-Za-z0-9][A-Za-z0-9:%_.-]{0,511}"))
group = matches(store.GROUP_ID)
label = string(256)
speech = string(16384)
slug = matches(re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,119}"))
stamps = dict(_origin=device, _spooled_at=number)
session = fields("thread", origin=device, thread=thread, at=number, t3=boolean, title=label,
                 nick=label, agent=label, project=label, last=string(200), finished=boolean, transcript=string(500),
                 tmux=matches(store.PANE))
v1 = fields("version text", version=lambda v: type(v) is int and v == 1,
            text=lambda v: speech(v) and bool(v.strip()), agent=string(120), project=string(120),
            language=lambda v: string(32)(v) and normalize_language(v, None) is not None,
            kind=choices("speak", "notify"), _playback_id=group, **stamps)
hook = fields("hook_event_name", hook_event_name=choices("SessionStart", "Stop", "MessageDisplay", "Notification", "PermissionRequest"),
              message_id=thread, turn_id=thread, session_id=thread, delta=speech, final=boolean,
              index=integer, last_assistant_message=speech, _spoken_script=speech, notification_type=label,
              notification_message=speech, message=speech, _source=label, _thread=display_thread,
              _nick=label, _title=label, _reply_line=group, _playback_id=group, language=string(32), **stamps)
forward = fields("session event", session=optional(session), event=lambda e: hook(e) or v1(e))
name = lambda v: string(120)(v) and bool(v.strip())
platform = choices("linux", "windows", "macos")
form = choices("laptop", "desktop", "server", "tablet", "phone")
registration = fields("name platform form", name=name, platform=platform, form=form)
adapter = fields("id name state abilities", id=slug, name=label, state=label, detail=string(2048),
                 trust=label, abilities=fields("hear tell start", **{k: optional(label) for k in ("hear", "tell", "start")}),
                 setup=optional(fields("revision changes", revision=label, changes=array(32, string(4096)))))
model = fields("id", id=slug, name=label, execution=choices("local", "cloud"), recent=boolean,
               size=optional(integer), accelerator=optional(label))
t3_mode = choices("approval-required", "auto-accept-edits", "auto", "full-access")
t3_option = fields("id values", id=slug, values=array(32, lambda v: slug(v) or boolean(v)))
t3_model = fields("instance id options runtimeModes", instance=slug, id=slug, options=array(16, t3_option),
                  runtimeModes=array(4, t3_mode))
t3_features = ("start", "detail", "queue", "steer", "restart", "interrupt", "questions", "answer",
               "organize", "rename", "search", "listen", "digest", "photo", "access", "photo_group", "list")
t3_catalog = fields("features runtimeModes models", features=array(len(t3_features), choices(*t3_features)),
                    runtimeModes=array(4, t3_mode), models=array(256, t3_model),
                    startVia=choices("mcp", "cli"), startRuntimeMode=t3_mode)
catalog = fields("projects agents", origin=device, name=name, platform=platform, form=form, wake_word=boolean,
                 rev=label, observed=number, t3=boolean, t3Remote=t3_catalog, found=array(64, adapter),
                 projects=array(200, fields("id name", id=slug, name=label, hint=label, runtime=label)),
                 agents=array(128, fields("instance models", instance=slug, runtime=label, name=label,
                                          models=array(256, model))), local=array(256, model),
                 summary=fields("mode", mode=label, model=optional(slug), local_models=array(256, slug)),
                 issues=array(64, fields("source code", source=label, code=label, detail=string(2048))))
spoken_note = fields("revision at text", revision=label, at=number, text=valid_milestone_text)
row = fields("thread at phase revision", thread=thread, at=number, phase=choices("working", "needs", "finished", "idle"),
             revision=label, title=label, project=label, agent=label, model=label, parent=optional(thread),
             pinned=boolean, settled=boolean, t3=boolean, subagent=boolean, snoozed_until=optional(number),
             transcript=string(500), milestone=spoken_note, opening=spoken_note, progress_eligible=boolean, phase_at=number,
             pending_request=fields("kind blocking user_only", kind=choices("approval", "user_input"), blocking=boolean,
                                    user_only=boolean, at=optional(number)),
             run_status=choices("queued", "preparing", "starting", "running", "waiting", "completed", "failed",
                                "interrupted", "cancelled", "rolled_back"),
             failed_at=optional(number), error_class=matches(re.compile(r"[a-z][a-z0-9_]{0,39}")),
             limit_reset_at=optional(number), snoozed_at=number,
             lineage=choices("subagent", "side_chat", "workflow_step", "delegated"),
             native_subagent=boolean, blocked_on_wait=boolean,
             delegated_from=fields("origin thread", origin=device, thread=thread))
registry = fields("threads", threads=array(400, row),
                  issues=array(20, matches(re.compile(r"[A-Za-z0-9_.-]{1,64}"))),
                  native_actions=array(2, choices("settle", "snooze")), environment_id=valid_uuid)
playback = fields("hook_event_name line origin thread", hook_event_name=choices("PlaybackComplete"),
                  line=group, origin=device, thread=thread, device=device, _mcp_card=group, **stamps)
played = fields("hook_event_name line text", hook_event_name=choices("PolicyPlayed"), line=group,
                text=speech, device=device, **stamps)
signal = fields("hook_event_name", hook_event_name=choices("PolicyDevice"), activity=number,
                headphones=boolean, device=device, **stamps)
result = fields("id status", id=group, kind=choices("result"), status=choices("delivered", "queued", "expired", "failed"),
                detail=string(4000), code=choices(*store.TELL_FAILURES))
reply = fields("id status kind", id=group, kind=choices("reply"), status=choices("ok", "failed", "expired"),
               detail=string(4000), data=lambda v: type(v) is dict)
SCHEMAS = {
    "forward": (96 * 1024, forward), "register": (2048, registration),
    "registry": (2 * 1024**2, registry), "catalog": (1024**2, catalog),
    "receipt": (80 * 1024, lambda e: playback(e) or played(e)),
    "policy": (2048, lambda e: signal(e) and bool(e.keys() & {"activity", "headphones"})),
    "result": (24 * 1024, result), "reply": (1_000_000, reply),
}


def checked(path, directory=False):
    """Fixed paths under the trusted hub root. Reject links, junctions and special files."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    require(not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            and (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode), "unsafe spool path")
    return path


def child(root, folder, name):
    parent = checked(root / folder, True)
    store.make_directory(parent)
    if os.name == "posix" and stat.S_IMODE(parent.stat().st_mode) != 0o700:
        parent.chmod(0o700)
    return checked(parent / name)


def read(path, limit, missing=None):
    try:
        with checked(path).open("rb") as stream:
            data = stream.read(limit + 1)
    except FileNotFoundError:
        return missing
    require(len(data) <= limit, "hub file exceeds limit")
    return data.decode("utf8")


def authenticated(obj, origin, *keys):
    require(all(obj.get(k, origin) == origin for k in keys), "origin mismatch")


APP_REPLY = "AppReply"
CAPTION_REPLY = "CaptionReply"
POLICY_REPLY = "PolicyReply"
REPLY_EVENTS = ("Stop", "MessageDisplay")
FOLLOW_REPLY = "FollowReply"
REPLY_ROUTES_FILE = "reply-routes.json"
REPLY_ROUTE_TTL_S = 15 * 60


def ordinary_selection(root):
    """Read the speaker for ordinary routing while holding the spool lock."""
    if checked(root / "policy-active").exists():
        return None
    # Desktop followers use the marker to decide whether they may play raw spool events.
    # Without it, an unreadable or active policy makes even a raw spool append unsafe.
    settings = json.loads(read(root / speech_policy.FILE, 1024**2, "{}"))
    require(not speech_policy.active(speech_policy._settings(settings)), "missing active policy marker")
    return read(root / "speaker", 256, "").strip()


def reply_route_key(origin, thread_id):
    return hashlib.sha256(f"{origin}\0{thread_id}".encode()).hexdigest()


def defer_reply_to_hub(root, origin, selected, event):
    """A restricted writer can defer a known follow-origin reply before a speaker sees it."""
    from ssh_spool import consumer_ready, ordinary_reply

    if selected in (None, "muted") or (root / "muted").exists() or not ordinary_reply(event):
        return False
    thread_id = event.get("_thread") or event.get("session_id")
    if not isinstance(thread_id, str) or not store.THREAD.fullmatch(thread_id):
        return False
    try:
        routes = json.loads(read(root / REPLY_ROUTES_FILE, 64 * 1024, "{}"))
    except (OSError, ValueError, RecursionError):
        return False
    route = routes.get(reply_route_key(origin, thread_id)) if isinstance(routes, dict) else None
    return (isinstance(route, list) and len(route) == 2 and route[0] != selected and number(route[1])
            and -5 <= time.time() - route[1] <= REPLY_ROUTE_TTL_S and consumer_ready(root))


def queued_local_reply(root, selected, event):
    """Bind an ordinary reply to its queued speaker using the locked selection."""
    from ssh_spool import bound_reply, ordinary_reply, require_consumer

    if not ordinary_reply(event):
        return event

    muted = checked(root / "muted").exists() or selected == "muted"
    transport = None
    if selected and not muted and selected != "unassigned" and store.ID.fullmatch(selected):
        transport = next((d["transport"] for d in store.records(root) if d["id"] == selected), None)
    record = bound_reply(event, selected, muted, transport)
    require_consumer(root, record)
    return record


def hub_voices(root):
    """The hub's own voice picker choice in its shared shape, or None.

    Only the hub's file is read. A missing, unsafe or invalid file means no choice."""
    from voices import MAX_SHARED_BYTES, shared_preferences

    try:
        folder = checked(root / "voice-preferences", directory=True)
        return shared_preferences(read(folder / "settings.json", MAX_SHARED_BYTES))
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def private_append(path):
    return store.open_event_append(checked(path))


def append_event(root, event):
    with private_append(root / "events.jsonl") as stream:
        record = (json.dumps(dict(event, _spooled_at=time.time()), ensure_ascii=False) + "\n").encode("utf8")
        store.write_event_record(stream, record)


def direct_offer(root, origin, event):
    if line := event.get("_reply_line"):
        append_event(root, dict(hook_event_name="PlaybackOffer", _origin=origin,
                                _thread=event["_thread"], _reply_line=line))
    elif event.get("version") == 1 or event.get("hook_event_name") in ("Stop", "Notification", "PermissionRequest", "MessageDisplay"):
        try:
            if (root / "wake-monitor").exists():
                from wake_remote import monitoring

                if monitoring(root):
                    offer = dict(hook_event_name="PlaybackOffer", _origin=origin,
                                 _playback_chars=len(speech_policy.event_text(event)))
                    if event.get("_playback_id"):
                        offer["_playback_id"] = event["_playback_id"]
                    append_event(root, offer)
        except (OSError, ValueError):
            pass  # The direct speaker still owns this event.
    from voices import wire_preferences

    shared = hub_voices(root)
    return {"ok": True, "handled": False, **({"voices": wire_preferences(shared)} if shared is not None else {})}


def _forward(root, origin, body, local, bind_reply):
    rec = body["session"]
    event = body["event"]
    authenticated(event, origin, "_origin")
    start = event.get("hook_event_name") == "SessionStart"
    require(not start or rec is not None, "missing wrapper session")
    line = event.get("_reply_line")
    if line:
        require(event.get("hook_event_name") == "Stop" and rec is not None
                and rec["thread"] == event.get("_thread"), "invalid playback offer")
    selected = None if start else ordinary_selection(root)
    deferred = not start and defer_reply_to_hub(root, origin, selected, event)
    direct = not deferred and selected == origin and not checked(root / "muted").exists() and (not local or any(
        d["id"] == origin and d["transport"] == "local" for d in store.records(root)))
    if rec is not None:
        authenticated(rec, origin, "origin")
        rec = dict(rec)
        if rec.get("t3"):
            rec = dict(rec, **{key: t3_clean(rec[key], 120) for key in ("agent", "title", "nick", "project")
                              if key in rec})
            rec.pop("transcript", None)
            event = t3_event_text(event)
        if rec.pop("last", None):
            rec["finished"] = True
        store.append_relay_session(checked(root / "sessions.jsonl"), checked(root / "sessions.compacting"),
                                   store._clean_session(dict(rec, origin=origin, at=time.time())))
    if start:
        return {"ok": True, "handled": True}
    if direct:
        return direct_offer(root, origin, event)
    event = dict(event, _origin=origin)
    if deferred:
        record = dict(hook_event_name=FOLLOW_REPLY, speech=event)
    else:
        record = queued_local_reply(root, selected, event) if bind_reply else event
    append_event(root, record)
    return {"ok": True, "handled": True}


def _register(root, origin, body):
    registry = json.loads(read(root / "devices.json", 2 * 1024**2, "[]"))
    entry = next((d for d in registry if d["id"] == origin), None)
    now = store.iso(time.time())
    if entry is None:
        entry = dict(id=origin, aliases=[], created=now, transport="ssh")
        registry.append(entry)
    require(entry["transport"] == "ssh", "device id already paired")
    entry.update(platform=body["platform"], form=body["form"], last_seen=now)
    if not entry.get("renamed"):
        entry["name"] = body["name"]
    child(root, "seen", origin).touch(mode=0o600)
    store.save(root, registry)


def _request(root, origin, verb, key, now):
    limit = store.INBOX_MAX + 128 * 1024
    try:
        with checked(root / "inbox.jsonl").open("rb") as stream:
            raw = stream.read(limit + 1)
    except FileNotFoundError:
        raw = b""
    require(len(raw) <= limit, "hub file exceeds limit")
    for line in reversed(raw.split(b"\n")):
        if not line:
            continue
        try:
            rec = json.loads(line.decode("utf8"))
        except (ValueError, RecursionError):
            continue
        if not isinstance(rec, dict) or rec.get("id") != key:
            continue
        kind = rec.get("kind")
        require(rec.get("to") == origin, "wrong request recipient")
        if verb == "result":
            require(kind is None and thread(rec.get("thread")) and string(4000)(rec.get("text"))
                    and rec["text"].strip(), "expected delivery request")
            wait = store.SEND_WAIT_S
        else:
            require(kind in store.COMMANDS, "expected machine command")
            wait = store.START_WAIT_S if kind in ("start", "t3_start") else store.READ_WAIT_S
        require(number(rec.get("at")), "invalid request timestamp")
        deadline = rec.get("expires_at", rec["at"] + wait)
        require(number(deadline), "invalid request deadline")
        expires = min(rec["at"] + wait, deadline)
        require(rec["at"] <= now < expires, "expired request")
        return rec, expires
    raise ValueError("unknown request")


def reply_data(request, data):
    kind = request["kind"]
    if kind == 'thread_text':
        from t3_adapter import EXPANDED_TEXT_MAX, REASONING_TAG, text_revision, valid_text_request
        if not valid_text_request(request):
            return False
        if fields('code', code=choices('not_found', 'message_changed', 'unsupported'))(data):
            return True
        return (fields('origin thread id textRevision role text truncated', origin=choices(request['to']),
                       thread=choices(request['thread']), id=choices(request['message']),
                       textRevision=choices(request['revision']), role=choices('user', 'assistant'),
                       text=t3_text_field(EXPANDED_TEXT_MAX, multiline=True), truncated=boolean)(data)
                and not REASONING_TAG.search(data['text'])
                and (len(data['text']) == EXPANDED_TEXT_MAX if data['truncated'] else
                     text_revision(data['origin'], data['thread'], data['id'], data['role'], data['text']) == request['revision']))
    if kind == "thread_access":
        return (fields("thread connector state", thread=thread, connector=choices("local", "pty", "tmux"),
                       state=choices("ready", "unsupported", "unknown"))(data)
                and data["thread"] == request.get("thread") and data["connector"] == request.get("connector"))
    if kind == "read":
        is_t3 = request.get("t3") is True
        message = t3_text_field(64000, multiline=True) if is_t3 else string(64000)
        metadata = t3_text_field if is_t3 else string
        block = fields("type", type=choices("html", "image"), name=t3_text_field(255), ref=string(256), size=integer, bytes=matches(re.compile(r"[A-Za-z0-9+/]{1,436907}={0,2}")))
        media = is_t3 and request.get("media") is True
        extra = dict(id=string(512), createdAt=string(64), content=array(6, block)) if media else {}
        if is_t3 and request.get("turns") is True and not request.get("copy_reply"):
            from t3_adapter import NATIVE_ID
            extra["run"] = matches(NATIVE_ID)
            if request.get("message_identity") is True and not media:
                extra.update(id=matches(NATIVE_ID), createdAt=t3_text_field(64))
        if is_t3 and request.get('private') is True and request.get('expandable') is True and not request.get('copy_reply'):
            from t3_adapter import NATIVE_ID, TEXT_REVISION
            extra.update(hasMore=lambda v: v is True, textRevision=matches(TEXT_REVISION))
        shape = fields("role text", role=choices("assistant", "user"), text=message, **extra)

        def msg(row):
            return (shape(row) and ('hasMore' in row) == ('textRevision' in row)
                    and ('hasMore' not in row or matches(NATIVE_ID)(row.get('id'))))
        history = {"environmentId": matches(re.compile(r"[a-f0-9-]{36}"))} if media else {}
        if (is_t3 and request.get("private") is True and request.get("turns") is True
                and request.get("historySubagents") is True and not request.get("copy_reply")):
            history["subagents"] = array(20, subagent_schema(remote_children=True))
        if not fields("messages", messages=array(40, msg), title=optional(metadata(2048)),
                      status=optional(metadata(256)), **history)(data):
            return False
        runs = {m["run"] for m in data["messages"] if "run" in m}
        return all(child.get("run") in runs for child in data.get("subagents", []))
    if kind in ("start", "t3_start"):
        return fields("thread", thread=thread)(data)
    if kind == "t3_remote":
        return t3_reply(request, data)
    if kind == "privacy_purge":
        from privacy_api import valid_report
        return valid_report(data, request["categories"], request["remove"])
    if kind == "agent_setup":
        return adapter(data) and data["id"] == request.get("agent")
    if kind == "summary":
        return (fields("mode model", mode=choices("local", "off", "cloud", "claude"), model=optional(slug))(data)
                and store.summary_mode(data["mode"]) == store.summary_mode(request.get("mode"))
                and data["model"] == (request.get("model") if data["mode"] == "local" else None))
    return kind == "inbox_manage" and fields("applied", applied=boolean)(data)


def _answer(root, origin, verb, body):
    now = time.time()
    key = body["id"]
    request, expires = _request(root, origin, verb, key, now)
    if verb == "result" and "code" in body:
        require(request.get("deliveryFacts") is True and request.get("t3") is True and body["status"] == "failed")
    if verb == "reply":
        require(("data" in body) == (body["status"] == "ok"))
        if "data" in body:
            require(reply_data(request, body["data"]))
        destination = child(root, "replies", key + ".json")
        require(not destination.exists(), "duplicate reply")
    else:
        destination = checked(root / "talkback.jsonl")
    # The consumer unlinks replies immediately. Keep a bounded spent-ID set beyond that unlink.
    ledger = child(root, "relay-completions", origin + ".json")
    spent = {k: v for k, v in json.loads(read(ledger, 128 * 1024, "{}")).items() if v >= now}
    require(key not in spent and len(spent) < 2048, "duplicate or excess completions")
    spent[key] = expires
    store.write(ledger, json.dumps(spent))
    answer = dict(body, kind=verb, origin=origin, to=origin)
    if (request.get("t3") or request.get("kind") in ("t3_remote", "t3_start")) and "detail" in body:
        answer["detail"] = t3_clean(body["detail"], 4000)
    if "thread" in request:
        answer["thread"] = request["thread"]
    if request.get("kind") == "summary" and "data" in answer:
        answer["data"] = dict(body["data"], mode=store.summary_mode(body["data"]["mode"]))
    try:
        if verb == "reply":
            store.write(destination, json.dumps(answer, ensure_ascii=False, separators=(",", ":")))
        else:
            destination.touch(mode=0o600, exist_ok=True)
            store._append(destination, dict(answer, logged=now), store.TALK_LOG_MAX)
    except OSError:
        del spent[key]
        store.write(ledger, json.dumps(spent))
        raise


def dispatch(root, origin, verb, body, *, local=False, bind_reply=False):
    require(device(origin), "invalid relay origin")
    require(type(verb) is str and verb in SCHEMAS, "unknown relay verb")
    limit, validate = SCHEMAS[verb]
    try:
        if not validate(body):
            raise InvalidRelayBody("invalid relay body")
        encoded = json.dumps(body, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        require(len(encoded.encode("utf8")) <= limit, "relay body too large")
    except (TypeError, RecursionError, OverflowError) as exc:
        raise InvalidRelayBody("invalid relay body") from exc
    root = checked(Path(root), True)
    checked(root / ".lock")
    with store.locked(root):
        if verb == "forward":
            return _forward(root, origin, body, local, bind_reply or not local)
        if verb == "register":
            _register(root, origin, body)
        elif verb in ("catalog", "registry"):
            now = time.time()
            if verb == "catalog":
                authenticated(body, origin, "origin")
                folder, data = "catalogs", dict(body, origin=origin, observed=round(now))
                data["projects"] = [dict(p, **{k: t3_clean(p[k], 256) for k in ("name", "hint") if k in p})
                                    if p.get("runtime") == "t3" else p for p in data["projects"]]
            else:
                folder, rows = "thread-registry", []
                for item in body["threads"]:
                    entry = dict(item, at=min(item["at"], now))
                    if entry.get("t3"):
                        entry.update({key: t3_clean(entry[key], 256) for key in ("title", "project", "agent", "model")
                                      if key in entry})
                        entry.pop("transcript", None)
                    rows.append(entry)
                data = dict(body, origin=origin, threads=rows)
            target = child(root, folder, origin + ".json")
            store.write(target, json.dumps(data, ensure_ascii=False, separators=(",", ":")))
            if verb == "catalog":
                os.utime(target.parent)
        elif verb in ("receipt", "policy"):
            authenticated(body, origin, "device", "_origin")
            if verb == "policy":
                require(checked(root / "policy-active").exists(), "inactive policy")
                require(body.get("activity", 0) <= time.time(), "future activity")
            append_event(root, dict(body, device=origin, _origin=origin))
        else:
            _answer(root, origin, verb, body)
    return {"ok": True}


def local_forward(root, origin, body, *, bind_reply=False):
    return dispatch(root, origin, "forward", body, local=True, bind_reply=bind_reply)
