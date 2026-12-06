"""Sanitize T3 text at the display, speech and relay boundaries."""

import re
import unicodedata
from urllib.parse import urlsplit

ANSI = re.compile(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|(?:\x1b\]|\x9d)[^\r\n\x07\x1b\x9c\x9d]*(?:\x07|\x1b\\|\x9c|$)")
EVENT_LINE = ("_title", "_nick", "_source", "agent", "project", "notification_type")
EVENT_MULTILINE = ("last_assistant_message", "delta", "notification_message", "message", "text")


def clean(value, limit, *, multiline=False):
    if not isinstance(value, str):
        return ""
    from router_language import strip_controls

    text = ANSI.sub("", value[:limit])
    text = "".join(char for char in text if unicodedata.category(char) != "Cf")
    if multiline:
        return "\n".join(strip_controls(line) for line in text.replace("\r\n", "\n").split("\n"))
    result = []
    previous_mark = False
    for char in strip_controls(text):
        mark = unicodedata.category(char).startswith("M")
        if not (mark and previous_mark) and not "\u0334" <= char <= "\u0338":
            result.append(char)
        previous_mark = mark
    return "".join(result)


def https_url(value):
    if not isinstance(value, str) or not value or clean(value, 512) != value:
        return ""
    if "\\" in value or any(char.isspace() for char in value):
        return ""
    try:
        parsed = urlsplit(value)
        if parsed.scheme == "https" and parsed.hostname and parsed.username is None:
            return value
    except ValueError:
        pass
    return ""


def event_text(event):
    return dict(event, **{key: clean(event[key], 256) for key in EVENT_LINE if key in event},
                **{key: clean(event[key], 16384, multiline=True) for key in EVENT_MULTILINE if key in event})
