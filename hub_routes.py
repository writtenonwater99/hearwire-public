"""Registered HTTP routes and their desktop-token policy.

The dispatcher consults this registry before calling app or relay adapters.
Scoped collection and indirect-resource routes apply their bound-origin checks
when resolving results, cards, windows, or audio IDs.
"""

from dataclasses import dataclass
import re
from urllib.parse import parse_qs

import device_scope
import hub_store as store

ALLOW, SCOPED, OWN, REFUSE = "allowed", "scoped", "own-origin", "refused"
VOICE_SETTINGS = "voice-settings"
PHONE_PAIRING = "phone-pairing"
ORIGIN_CHECKS = {"path", "query", "body", "selection", "resource"}


@dataclass(frozen=True)
class Route:
    method: str
    path: str
    endpoint: str
    desktop: str
    origin: str = ""
    body_limit: int = 0

    def match(self, path):
        return re.fullmatch(self.path, path)


IDENT = r"[^/]+"
MACHINE = rf"(?P<origin>{store.ID.pattern})"
R = Route
ROUTES = (
    R("GET", "/v1/state", "get_app", SCOPED, "selection"),
    R("GET", "/v1/events", "get_app", SCOPED, "selection"),
    R("GET", r"/v1/delivery-receipts/[a-f0-9]{32}", "delivery_receipt", SCOPED, "resource"),
    R("GET", "/v1/machines", "get_app", SCOPED, "selection"),
    R("GET", rf"/v1/machines/{MACHINE}/catalog", "get_app", SCOPED, "selection"),
    R("PUT", rf"/v1/machines/{MACHINE}/summary", "put_app", OWN, "path"),
    R("POST", "/v1/agents/setup", "post_app", OWN, "body", 4096),
    R("GET", "/v1/sessions", "get_app", SCOPED, "selection"),
    R("GET", "/v1/stt-hints", "get_app", SCOPED, "selection"),
    R("GET", "/v1/thread", "get_app", SCOPED, "query"),
    R("GET", "/v1/threads", "threads", SCOPED, "query"),
    R("GET", "/v1/thread/message", "selected_text", SCOPED, "query"),
    R("POST", "/v1/thread/message", "thread_message", SCOPED, "body", 16384),
    R("POST", "/v1/thread/dictate", "thread_dictate", SCOPED, "query"),
    R("GET", "/v1/thread/access", "thread_access", SCOPED, "query"),
    R("GET", rf"/v1/audio/{store.LINE_ID.pattern}\.m4a", "get_app", SCOPED, "resource"),
    R("GET", "/v1/voices", "get_app", ALLOW),
    R("GET", r"/v1/voices/[a-z][a-z0-9_-]{0,63}/preview\.m4a", "get_app", ALLOW),
    R("POST", "/v1/voices", "post_app", VOICE_SETTINGS),
    R("PUT", "/v1/settings/language", "put_app", VOICE_SETTINGS),
    R("GET", "/v1/voiceprint", "get_app", REFUSE),
    R("POST", "/v1/voiceprint", "post_app", REFUSE),
    R("PUT", "/v1/voiceprint", "put_app", REFUSE),
    R("DELETE", "/v1/voiceprint", "delete_app", REFUSE),
    R("GET", "/v1/settings/reply-window", "get_app", ALLOW),
    R("POST", "/v1/settings/reply-window", "post_app", ALLOW),
    R("POST", "/v1/reply-window/claim", "post_app", SCOPED, "resource"),
    R("POST", "/v1/reply-window/cancel", "post_app", SCOPED, "resource"),
    R("POST", "/v1/playback", "post_app", SCOPED, "resource"),
    R("POST", "/v1/utterance", "post_app", SCOPED, "selection"),
    R("POST", "/v1/route", "post_app", SCOPED, "selection"),
    R("POST", "/v1/wake", "post_app", SCOPED, "selection"),
    R("POST", "/v1/tell", "post_app", SCOPED, "body", 16384),
    R("POST", "/v1/listening", "post_app", ALLOW),
    R("POST", "/v1/skip", "post_app", ALLOW),
    R("POST", "/v1/speaker", "post_app", ALLOW),
    R("POST", "/v1/mute", "post_app", ALLOW),
    R("POST", "/v1/test", "post_app", REFUSE),
    R("GET", "/v1/devices/pair-phone", "get_app", ALLOW),
    R("POST", "/v1/devices/pair-phone", "post_app", PHONE_PAIRING),
    R("POST", rf"/v1/devices/{MACHINE}", "post_app", REFUSE),
    R("POST", "/v1/threads", "post_app", SCOPED, "body", 20000),
    R("POST", "/v1/threads/help", "post_app", SCOPED, "body", 20000),
    R("POST", "/v1/threads/handoff", "post_app", SCOPED, "body", 20000),
    R("GET", "/v1/settings/speech-policy", "get_app", REFUSE),
    R("PUT", "/v1/settings/speech-policy", "put_app", REFUSE),
    R("GET", "/v1/rules", "get_app", REFUSE),
    R("POST", "/v1/rules", "post_app", REFUSE),
    R("POST", "/v1/rules/test", "post_app", REFUSE),
    R("POST", "/v1/activity", "post_app", REFUSE),
    R("GET", "/v1/privacy/purge", "privacy", REFUSE),
    R("POST", "/v1/privacy/purge/preview", "privacy", REFUSE),
    R("POST", "/v1/privacy/purge", "privacy", REFUSE),
    R("GET", "/v1/inbox", "inbox", SCOPED, "selection"),
    *(R("GET", f"/v1/inbox/{path}", "inbox", SCOPED, "query") for path in ("reply", "lines")),
    *(R("POST", f"/v1/inbox/{path}", "inbox", SCOPED, "body", 4096)
      for path in ("seen", "pin", "settle", "snooze")),
    R("POST", "/v1/inbox/replay", "inbox", SCOPED, "resource"),
    *(R("GET", f"/v1/t3/{path}", "t3", SCOPED, "query")
      for path in ("access", "attachment", "detail", "questions", "search", "listen", "digest")),
    R("POST", "/v1/t3/action", "t3", SCOPED, "body", 16384),
    *(R("POST", f"/v1/t3/{path}", "t3", OWN, "body", 16384)
      for path in ("listen", "digest")),
    R("POST", "/v1/t3/photo", "t3", SCOPED, "body", 110000),
    R("GET", "/v1/cards", "cards", SCOPED, "query"),
    R("POST", "/v1/cards/photo", "cards", SCOPED, "body", 110000),
    R("DELETE", "/v1/cards", "cards", OWN, "query"),
    R("GET", rf"/v1/cards/{IDENT}", "cards", SCOPED, "resource"),
    R("POST", rf"/v1/cards/{IDENT}/answer", "cards", SCOPED, "resource"),
    R("GET", rf"/v1/assets/{IDENT}", "cards", SCOPED, "resource"),
    R("GET", "/v1/approvals", "approval", SCOPED, "selection"),
    R("GET", r"/v1/approvals/[a-f0-9]{32}", "approval", SCOPED, "resource"),
    R("POST", r"/v1/approvals/[a-f0-9]{32}/answer", "approval", SCOPED, "resource"),
    R("POST", r"/v1/approvals/[a-f0-9]{32}/voice", "approval", REFUSE),
    R("POST", "/v1/approvals/settings", "approval", REFUSE),
    R("GET", "/v1/secret-requests", "secrets", REFUSE),
    R("POST", r"/v1/secret-requests/[a-f0-9]{32}/(?:answer|deny)", "secrets", REFUSE),
    R("GET", "/v1/settings/secret-requests", "secrets", REFUSE),
    R("POST", "/v1/settings/secret-requests", "secrets", REFUSE),
    *(R("POST", f"/v1/relay/{path}", "cards", REFUSE)
      for path in ("previews", "session", "speak", "cards", "assets", "photo-inbox", "managed")),
    R("POST", rf"/v1/relay/cards/{IDENT}/cancel", "cards", REFUSE),
    R("GET", rf"/v1/relay/cards/{IDENT}", "cards", REFUSE),
    R("GET", "/v1/relay/inbox", "cards", REFUSE),
    R("POST", "/v1/relay/approvals", "approval", REFUSE),
    R("POST", r"/v1/relay/approvals/[a-f0-9]{32}/take", "approval", REFUSE),
    R("POST", "/v1/relay/secret-requests", "secrets", REFUSE),
    R("POST", "/v1/relay/secret-requests/challenge", "secrets", REFUSE),
    R("POST", r"/v1/relay/secret-requests/[a-f0-9]{32}/(?:claim|cancel)", "secrets", REFUSE),
)


def find(method, path):
    for route in ROUTES:
        if route.method == method and (match := route.match(path)):
            return route, match
    return None, None


def permits(handler, route, match, query):
    if not handler.control_only:
        return True
    if route is None or route.desktop == REFUSE:
        return False
    if route.desktop == ALLOW:
        return True
    if route.desktop == PHONE_PAIRING:
        from phone_pair import may_pair

        return may_pair(handler.device)
    if route.desktop == VOICE_SETTINGS:
        return device_scope.voice_settings(handler.device)
    if route.desktop not in (SCOPED, OWN) or route.origin not in ORIGIN_CHECKS:
        return False
    if route.origin in ("selection", "resource"):
        return True
    own = handler.device if route.desktop == OWN else device_scope.limit(handler)
    if own is None:
        return True
    if route.origin == "path":
        return match["origin"] == own
    if route.origin == "query":
        return parse_qs(query, keep_blank_values=True).get("origin") == [own]
    if route.origin == "body":
        return handler.body(route.body_limit).get("origin") == own
    return False
