"""Speech policy for the hub. Routing is pure and can be repeated when a hold expires."""
from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
import re
from uuid import uuid4

import hub_store as store


DEFAULTS = dict(quiet_hours=None, digest=False, replay=False, rules=[], follow_me=False,
                follow_grace_seconds=15, speakers=[], headphones_only=False)
PRIORITIES = ("permission", "question", "reply", "routine")
CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
FORMS = ("desktop", "laptop", "server", "phone", "tablet")
FILE = "speech-policy.json"
FOCUS_FILE = "key-updates.json"


def _focus(value):
    if value is not None:
        _fields(value, ("origin", "thread"), ("origin", "thread"))
        if not isinstance(value["origin"], str) or not isinstance(value["thread"], str):
            raise ValueError("expected origin and thread IDs")
        store.device_id(value["origin"])
        if not store.THREAD.fullmatch(value["thread"]):
            raise ValueError("invalid thread ID")
    return value


def load_key_updates(root):
    try:
        data = (Path(root) / FOCUS_FILE).read_text(encoding="utf8")
    except FileNotFoundError:
        return None
    return _focus(json.loads(data))


def set_key_updates(root, focus):
    root = Path(root)
    focus = _focus(focus)
    with store.locked(root):
        if focus is None:
            (root / FOCUS_FILE).unlink(missing_ok=True)
        else:
            store.write(root / FOCUS_FILE, json.dumps(focus), private=True)
    return focus


def event_text(event):
    for key in ("_spoken_script", "last_assistant_message", "notification_message", "message", "text", "delta"):
        value = event.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def classify(event):
    kind = event.get("hook_event_name")
    subtype = event.get("notification_type")
    if kind == "PermissionRequest" or (kind == "Notification" and subtype in
                                       ("permission_prompt", "permission_request", "permission")):
        return "permission"
    if kind == "Notification":
        message = event_text(event).casefold()
        if "needs permission" in message or "permission request" in message:
            return "permission"
        if subtype in ("question", "elicitation_dialog"):
            return "question"
        if subtype in ("idle_prompt", "auth_success"):
            return "routine"
    if event.get("priority") in PRIORITIES:
        return event["priority"]
    message = event_text(event)
    if message.rstrip("`*_'\")]}”’").endswith(("?", "？", "؟")):
        return "question"
    if re.fullmatch(r"(done|finished|complete[d]?|all tests passed|build (passed|complete|succeeded))[.!]?",
                    message, re.I):
        return "routine"
    return "reply"


def _fields(value, allowed, required=()):
    if (not isinstance(value, dict) or value.keys() - set(allowed)
            or set(required) - value.keys()):
        raise ValueError("invalid fields, expected " + ", ".join(sorted(allowed)))


def _label(value):
    if not isinstance(value, str) or not 0 < len(value) <= 120 or not value.strip() or not value.isprintable():
        raise ValueError("expected a nonempty label of at most 120 characters")


def _speakers(values):
    if not isinstance(values, list) or len(values) > 64:
        raise ValueError("speakers must be an array of at most 64 device IDs")
    for key in values:
        if not isinstance(key, str):
            raise ValueError("invalid device ID")
        store.device_id(key)
    if len(set(values)) != len(values):
        raise ValueError("duplicate speaker")


def _window(value, quiet=False):
    _fields(value, ("start", "end", "allow") if quiet else ("start", "end"), ("start", "end"))
    for key in ("start", "end"):
        if not isinstance(value[key], str) or not CLOCK.fullmatch(value[key]):
            raise ValueError("expected a 24-hour HH:MM time")
    allow = value.get("allow", [])
    if not isinstance(allow, list) or len(allow) > 4 or any(p not in PRIORITIES for p in allow):
        raise ValueError("invalid quiet hours allow list")


def _rule(rule):
    fields = ("id", "match", "action")
    _fields(rule, fields, fields)
    _label(rule["id"])
    match = rule["match"]
    _fields(match, ("origin", "agent", "source_form", "priority", "time"))
    for key in ("origin", "agent"):
        if key in match:
            _label(match[key])
    if "source_form" in match and match["source_form"] not in FORMS:
        raise ValueError("invalid source form")
    if "priority" in match and match["priority"] not in PRIORITIES:
        raise ValueError("invalid priority")
    if "time" in match:
        _window(match["time"])
    action = rule["action"]
    if isinstance(action, dict) and action.keys() == {"speakers"} and action["speakers"]:
        _speakers(action["speakers"])
    elif not (isinstance(action, dict) and action.keys() == {"hold"} and action["hold"] is True):
        raise ValueError("expected speakers or hold:true")


def _settings(patch):
    _fields(patch, DEFAULTS)
    value = {**DEFAULTS, **patch}
    for key in ("follow_me", "headphones_only", "digest", "replay"):
        if type(value[key]) is not bool:
            raise ValueError(key + " must be a boolean")
    grace = value["follow_grace_seconds"]
    if type(grace) is not int or not 0 <= grace <= 3600:
        raise ValueError("follow_grace_seconds must be an integer from 0 to 3600")
    if value["quiet_hours"] is not None:
        _window(value["quiet_hours"], quiet=True)
    _speakers(value["speakers"])
    rules = value["rules"]
    if not isinstance(rules, list) or len(rules) > 128:
        raise ValueError("expected an array of at most 128 rules")
    for rule in rules:
        _rule(rule)
    if len({r["id"] for r in rules}) != len(rules):
        raise ValueError("duplicate rule ID")
    return deepcopy(value)


def active(settings):
    return any(settings.get(key) for key in DEFAULTS if key != "follow_grace_seconds")


def _read(root):
    return _settings(store.records(root, FILE, {}))


def _activate(root, settings=None):
    marker = root / "policy-active"
    fields = ["1"]
    if settings and settings["follow_me"]:
        fields.append("activity")
    if settings and settings["headphones_only"]:
        fields.append("headphones")
    value = " ".join(fields) + "\n"
    if not marker.exists() or marker.read_text(encoding="utf8") != value:
        store.write(marker, value)


def load(root):
    root = Path(root)
    with store.locked(root):
        settings = _read(root)
        if active(settings):
            _activate(root, settings)
        else:
            (root / "policy-active").unlink(missing_ok=True)
        return settings


def _save(root, settings):
    settings = _settings(settings)
    payload = json.dumps(settings, ensure_ascii=False)
    marker = root / "policy-active"
    enabled = active(settings)
    created_marker = enabled and not marker.exists()
    if created_marker:
        _activate(root)  # Relays must yield before policy settings become visible.
    try:
        store.write(root / FILE, payload)
    except OSError:
        if created_marker and not active(_read(root)):
            marker.unlink(missing_ok=True)
        raise
    if enabled:
        _activate(root, settings)
    else:
        marker.unlink(missing_ok=True)
    return settings


def update(root, patch):
    _fields(patch, DEFAULTS)
    root = Path(root)
    with store.locked(root):
        return _save(root, {**_read(root), **patch})


def edit_rules(root, action, value=None):
    root = Path(root)
    with store.locked(root):
        settings = _read(root)
        rules = settings["rules"]
        if action == "add" and isinstance(value, dict):
            rules.append({"id": uuid4().hex, **value})
        elif action == "remove" and any(rule["id"] == value for rule in rules):
            settings["rules"] = [rule for rule in rules if rule["id"] != value]
        else:
            raise ValueError("expected a rule to add or an existing rule ID to remove")
        return _save(root, settings)


def _inside(window, minute):
    start, end = window["start"], window["end"]
    if start > end:
        return minute >= start or minute < end
    return start <= minute < end


def route(settings, state, event, *, now=None, follow=None, headphones=()):
    """First matching rule, explicit speakers, follow, then manual speaker in that order."""
    priority = classify(event)
    result = dict(priority=priority, targets=[], reason=None)
    if state.get("muted") or state.get("speaker") == "muted":
        return dict(result, reason="muted")
    if not isinstance(now, datetime):
        now = datetime.now() if now is None else datetime.fromtimestamp(now)
    minute = now.astimezone().strftime("%H:%M") if now.tzinfo else now.strftime("%H:%M")
    urgent = priority in ("permission", "question")
    quiet = settings["quiet_hours"]
    if quiet and not urgent and priority not in quiet.get("allow", []) and _inside(quiet, minute):
        return dict(result, reason="quiet_hours")
    devices = {d["id"]: d for d in state["devices"]}
    origin = event.get("_origin") or event.get("origin")
    if not isinstance(origin, str):
        origin = None
    attrs = dict(priority=priority, origin=origin, agent=event.get("_source") or event.get("agent", "claude"),
                 source_form=devices.get(origin, {}).get("form") or event.get("source_form"))
    action = {}
    for rule in settings["rules"]:
        match = rule["match"]
        if all(_inside(v, minute) if k == "time" else attrs[k] == v for k, v in match.items()):
            action = rule["action"]
            break
    if action.get("hold") and not urgent:
        return dict(result, reason="rule_hold")
    targets = action.get("speakers") or settings["speakers"]
    if not targets:
        targets = [follow if settings["follow_me"] and follow else state["speaker"]]
    missing_headphones = False
    for key in targets:
        device = devices.get(key)
        if not device:
            continue
        ssh = device["transport"] == "ssh"
        online = device.get("online")
        if online is not True and not (ssh and online is None):
            continue
        if device["transport"] in store.DESKTOP_TRANSPORTS and settings["headphones_only"] and key not in headphones:
            missing_headphones = True
            continue
        result["targets"].append(key)
    if not result["targets"]:
        result["reason"] = "headphones" if missing_headphones else "offline"
    return result
