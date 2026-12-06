"""Hub-local origin permissions for paired desktop controllers."""

import hub_store as store

DESKTOP = ("desktop", "laptop")
ORIGIN_EVENTS = {"line", "spoken", "window", "needs", "finished", "thread.changed", "approval"}


def settings():
    from t3_remote import local_settings
    return local_settings()


def cross_machine(device, cfg):
    allowed = cfg.get("desktop_cross_machine")
    return isinstance(allowed, list) and device in allowed


def voice_settings(device):
    allowed = settings().get("desktop_voice_settings")
    return isinstance(allowed, list) and device in allowed


def origin_limit(device, desktop, cfg=None):
    if desktop and not cross_machine(device, settings() if cfg is None else cfg):
        return device
    return None


def limit(handler):
    desktop = getattr(handler, "device_form", None) in DESKTOP or getattr(handler, "control_only", False)
    return origin_limit(handler.device, desktop)


def permits(handler, origin):
    own = limit(handler)
    return own is None or origin == own


def sessions(handler):
    own = limit(handler)
    return [row for row in handler.hub.live_sessions() if own is None or row.get("origin") == own]


def event_allowed(event, data, own):
    return (own is None or not data.get("_cross_origin") and (
        source(data) == own or (event not in ORIGIN_EVENTS and "origin" not in data and "_scope_origin" not in data)))


def source(data):
    return data.get("_scope_origin", data.get("origin"))


def public(data):
    private = {"_scope_origin", "_cross_origin"}
    return {key: value for key, value in data.items() if key not in private} if private.intersection(data) else data


def state(data, own):
    if "recent" not in data:
        return data
    return dict(data, recent=[public(line) for line in data["recent"] if own is None or source(line) == own])


def diagnostics(root):
    try:
        entries = store.token_registry(root / "tokens.json")
    except (OSError, ValueError, RecursionError):
        return []
    devices = {entry["device"] for entry in entries.values()
               if entry.get("form") in DESKTOP and isinstance(entry.get("device"), str)
               and store.ID.fullmatch(entry["device"])}
    cfg = settings()
    return [(device, cross_machine(device, cfg)) for device in sorted(devices)]
