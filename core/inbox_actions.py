"""Handle inbox organization requests on the thread's owning machine."""

import math

from hub_store import THREAD


NATIVE_ACTIONS = ()


def manage(record):
    thread = record.get("thread")
    if record.get("t3") is not True or not isinstance(thread, str) or not THREAD.fullmatch(thread):
        return False, "invalid T3 inbox target"
    action = record.get("action")
    if action not in ("pin", "unpin", "settle", "unsettle", "snooze"):
        return False, "invalid inbox action"
    if "until" in record:
        until = record["until"]
        if (action != "snooze" or type(until) not in (int, float)
                or (isinstance(until, float) and not math.isfinite(until))):
            return False, "invalid snooze timestamp"

    from t3_controls import inbox_organize
    return inbox_organize(record)
