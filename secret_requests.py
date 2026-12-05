"""Transient, device-bound secret requests for the hub; ciphertext only."""
from collections import deque
from dataclasses import dataclass
from hashlib import sha256
from hmac import compare_digest, digest as hmac_digest
import json
import os
import re
import secrets
import threading
import time
from urllib.parse import urlsplit
import uuid

import hub_auth
import hub_audit
import hub_store as store
from hub_http import BodyError, read_bounded
from secret_protocol import (
    ANSWER_DOMAIN, CARD_KEYS, DISPLAY_LIMITS, ID, MACHINE_ID, PROOF, THREAD, WAIT, answer_payload, decode,
    display_text, encode, envelope_bytes, matches, signed, verify_card,
)
from secret_lockdown import verified

APP = "/v1/secret-requests"
SETTINGS = "/v1/settings/secret-requests"
RELAY = "/v1/relay/secret-requests"
EVENT = "secret_requests.changed"
BODY_LIMIT = 8192
WINDOW_LIMIT = 64
ACTIVE_LIMIT = 32
ANSWER_TTL = 10
CHANGEABLE = {"secret_requests", "file_lifetime", "allow_machines", "allow_projects"}
DEFAULTS = dict(secret_requests=False, file_lifetime=30, allow_machines=[], allow_projects=[], answer_device=None)


class SecretError(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status = status
        self.code = code


def require(ok, status=400, code="invalid_input"):
    if not ok:
        raise SecretError(status, code)


def validate_settings(obj):
    require(type(obj["secret_requests"]) is bool)
    require(type(obj["file_lifetime"]) is int and 5 <= obj["file_lifetime"] <= 120)
    for key, valid in (("allow_machines", lambda value: matches(value, store.ID)),
                       ("allow_projects", lambda value: display_text(value, 120))):
        items = obj[key]
        require(isinstance(items, list) and len(items) <= 64 and all(map(valid, items)))
        require(len(set(items)) == len(items))
    if obj["answer_device"] is not None:
        require(matches(obj["answer_device"], store.ID))
    require(not obj["secret_requests"] or obj["answer_device"] is not None)


@dataclass(repr=False)
class Request:
    card: dict
    device: str
    device_digest: str
    claim_digest: str
    started: float
    deadline: float
    state: str = "pending"
    envelope: dict | None = None
    signature: str | None = None

    @property
    def active(self):
        return self.state in ("pending", "answered")


class SecretRequests:
    def __init__(self, root, emit, *, machine=None, clock=time.monotonic, wall_clock=time.time, timers=True):
        self.root = root
        self.emit = emit
        self.machine = machine
        self.challenge_key = secrets.token_bytes(32)
        self.clock = clock
        self.wall_clock = wall_clock
        self.timers = timers
        self.timer = None
        self.timer_deadline = None
        self.lock = threading.Lock()
        self.settings_file = root / "secret-requests-settings.json"
        self.requests = {}
        self.rate = deque()
        self.recent = deque(maxlen=64)

    def _settings(self):
        try:
            initial = self.settings_file.lstat()
            if not store._private_token_file(initial):
                raise ValueError
            flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                     | getattr(os, "O_BINARY", 0))
            with os.fdopen(os.open(self.settings_file, flags), "rb") as stream:
                current = os.fstat(stream.fileno())
                if not store._private_token_file(current) or not os.path.samestat(initial, current):
                    raise ValueError
                if os.name == "nt":
                    from windows_acl import check_open_file

                    if not check_open_file(self.settings_file, stream):
                        raise ValueError
                raw = stream.read(65537)
            if len(raw) > 65536:
                raise ValueError
            obj = json.loads(raw)
            if isinstance(obj, dict) and obj.pop("schema", None) != 2:
                obj["secret_requests"] = False
            if not isinstance(obj, dict) or obj.keys() != DEFAULTS.keys():
                raise ValueError
            validate_settings(obj)
            return obj
        except FileNotFoundError:
            return dict(DEFAULTS)
        except (ValueError, SecretError, RecursionError):
            raise SecretError(503, "unavailable") from None

    def settings(self):
        with self.lock:
            return self._settings()

    def _selected_digest(self, settings):
        target = settings["answer_device"]
        if target is None:
            return None
        entries = store.token_registry(self.root / "tokens.json")
        found = [key for key, entry in entries.items() if entry.get("device") == target
                 and entry.get("form", "phone") in ("phone", "tablet")]
        return found[0] if len(found) == 1 else None

    def _allowed(self, settings, machine, project):
        return ((not settings["allow_machines"] or machine in settings["allow_machines"])
                and (not settings["allow_projects"] or project in settings["allow_projects"]))

    def lockdown(self, *, recent=False):
        return verified(self.root, self.machine, recent=recent)

    def _enabled(self, settings):
        require(settings["secret_requests"], 403, "not_enabled")
        require(self.lockdown(), 503, "lockdown_required")

    def _device_key(self, device):
        from approvals import Refusal, enrollment

        try:
            pin, _ = enrollment(self.root)
        except Refusal:
            raise SecretError(503, "no_answer_device") from None
        require(pin["device"] == device, 503, "no_answer_device")

    def audit(self, stage, *, key=None, origin=None, device=None, reason=None, locked=False):
        record = dict(id=key or uuid.uuid4().hex, verdict="secret_" + stage,
                      origin=origin, mic=device, reason=reason)
        if locked:
            store._append(self.root / "talkback.jsonl", dict(record, kind="log", logged=time.time()),
                          store.TALK_LOG_MAX)
        else:
            store.talk(self.root, "log", json.dumps(record))

    def _notify(self, device):
        if device and self._settings()["answer_device"] == device:
            self.emit(EVENT, {"device": device})

    def update_local(self, obj):
        try:
            return self._update(obj)
        except SecretError as exc:
            self.audit("refused", reason=exc.code)
            raise

    def update(self, obj, device, digest):
        return self._update(obj, device, digest)

    def _update(self, obj, device=None, digest=None):
        fields = CHANGEABLE | {"answer_device"} if device is None else CHANGEABLE
        require(obj.keys() <= fields, 403, "forbidden")
        with self.lock, store.locked(self.root):
            old = self._settings()
            settings = dict(old, **obj)
            if device is not None:
                require(obj.get("secret_requests") is not True, 403, "forbidden")
            validate_settings(settings)
            if device is not None:
                require(old["answer_device"] == device and self._selected_digest(old) == digest,
                        403, "forbidden")
                require(settings["file_lifetime"] <= old["file_lifetime"], 403, "forbidden")
                for field in ("allow_machines", "allow_projects"):
                    require(not old[field] or (settings[field] and set(settings[field]) <= set(old[field])),
                            403, "forbidden")
            elif settings["secret_requests"]:
                require(self.lockdown(recent=True), 503, "lockdown_required")
                require(self._selected_digest(settings), 503, "no_answer_device")
                self._device_key(settings["answer_device"])
            self.audit("settings_changed", device=device, locked=True)
            store.write(self.settings_file, json.dumps(dict(schema=2, **settings), ensure_ascii=False), private=True)
            selected = self._selected_digest(settings) if settings["secret_requests"] else None
            for request in self.requests.values():
                if request.active and (selected != request.device_digest or not self._allowed(
                        settings, request.card["machine"], request.card["project"])):
                    self._finish(request, "cancelled")
        self._notify(settings["answer_device"])
        return settings

    def _finish(self, request, outcome):
        request.envelope = None
        request.signature = None
        request.state = outcome
        card = request.card
        self.recent.appendleft(dict(label=card["label"], machine=card["machine"],
                                    at=card["expiresAt"] - WAIT, outcome=outcome))
        request.card = {key: card[key] for key in ("machine", "thread")}

    def _prune(self, now):
        changed = set()
        for key, request in list(self.requests.items()):
            if request.active and now >= request.deadline:
                self._finish(request, "expired")
                changed.add(request.device)
            if now >= request.started + 2 * WAIT:
                del self.requests[key]
        while self.rate and self.rate[0][0] <= now - WAIT:
            self.rate.popleft()
        return changed

    def _schedule(self):
        deadline = min((r.deadline for r in self.requests.values() if r.active), default=None)
        if not self.timers or deadline == self.timer_deadline:
            return
        if self.timer is not None:
            self.timer.cancel()
        self.timer_deadline = deadline
        if deadline is None:
            self.timer = None
            return
        self.timer = threading.Timer(max(0, deadline - self.clock()), self._expire)
        self.timer.daemon = True
        self.timer.start()

    def _expire(self):
        with self.lock:
            if self.timer is not threading.current_thread():
                return
            self.timer = self.timer_deadline = None
            changed = self._prune(self.clock())
            self._schedule()
        for device in changed:
            try:
                self._notify(device)
            except (SecretError, OSError):
                pass

    def _challenge(self, card, token):
        message = signed("hearwire-secret-challenge-v1", card["id"], card["machine"],
                         card["thread"], card["expiresAt"], token)
        return hmac_digest(self.challenge_key, message, "sha256")

    def _enrolled_origins(self):
        return {entry["origin"] for entry in store.token_registry(self.root / "rich-relays.json").values()
                if matches(entry.get("origin"), MACHINE_ID)}

    def _require_relay(self, origin):
        require(matches(origin, MACHINE_ID) and origin in self._enrolled_origins(), 403, "forbidden")

    def challenge(self, origin, obj):
        require(obj.keys() == {"thread", "claimToken"})
        require(matches(obj["thread"], THREAD) and matches(obj["claimToken"], PROOF))
        with self.lock:
            settings = self._settings()
            self._enabled(settings)
            self._require_relay(origin)
            require(not settings["allow_machines"] or origin in settings["allow_machines"], 403, "forbidden")
            card = dict(id=uuid.uuid4().hex, machine=origin, expiresAt=int(self.wall_clock() + WAIT))
            return dict(card, challenge=encode(self._challenge(dict(card, thread=obj["thread"]), obj["claimToken"])))

    def create(self, origin, obj):
        with self.lock:
            settings = self._settings()
            self._enabled(settings)
            self._require_relay(origin)
            require(obj.keys() == CARD_KEYS | {"claimToken", "challenge"})
            require(matches(obj["thread"], THREAD) and matches(obj["claimToken"], PROOF))
            require(matches(obj["id"], ID) and obj["machine"] == origin and type(obj["expiresAt"]) is int)
            remaining = obj["expiresAt"] - self.wall_clock()
            require(0 < remaining <= WAIT, 410, "expired")
            require(compare_digest(decode(obj["challenge"], 32, 32), self._challenge(obj, obj["claimToken"])),
                    409, "authentication_required")
            require(all(display_text(obj[key], limit) for key, limit in DISPLAY_LIMITS.items()))
            decode(obj["publicKey"], 32, 32)
            require(verify_card(obj, obj["identityKey"]), 409, "authentication_required")
            require(self._allowed(settings, origin, obj["project"]), 403, "forbidden")
            digest = self._selected_digest(settings)
            require(digest, 503, "no_answer_device")
            now = self.clock()
            self._prune(now)
            proof = sha256(obj["claimToken"].encode()).hexdigest()
            key = obj["id"]
            require(key not in self.requests and not any(r.card["machine"] == origin and compare_digest(r.claim_digest, proof)
                            for r in self.requests.values()), 409, "already_resolved")
            session = (origin, obj["thread"])
            require(len(self.rate) < WINDOW_LIMIT
                    and sum(machine == origin for _, (machine, _) in self.rate) < 8
                    and sum(key == session for _, key in self.rate) < 2, 429, "rate_limited")
            active = [r for r in self.requests.values() if r.active]
            require(not any((r.card["machine"], r.card["thread"]) == session for r in active),
                    429, "rate_limited")
            require(len(active) < ACTIVE_LIMIT, 503, "busy")
            card = {field: obj[field] for field in CARD_KEYS}
            device = settings["answer_device"]
            self.requests[key] = Request(card, device, digest, proof, now, now + remaining)
            self.rate.append((now, session))
            self._schedule()
        self._notify(device)
        return dict(id=key, state="pending", machine=origin)

    def cards(self, digest):
        with self.lock:
            self._prune(self.clock())
            settings = self._settings()
            if self._selected_digest(settings) != digest:
                return dict(pending=[], recent=[])
            enrolled = self._enrolled_origins() if settings["secret_requests"] else set()
            return dict(pending=[r.card for r in self.requests.values()
                                 if r.card["machine"] in enrolled and r.state == "pending" and r.device_digest == digest
                                 and self._allowed(settings, r.card["machine"], r.card["project"])],
                        recent=list(self.recent))

    def resolve(self, key, digest, action, obj):
        with self.lock:
            self._prune(self.clock())
            request = self.requests.get(key)
            require(request and compare_digest(request.device_digest, digest), 404, "not_found")
            require(request.state != "expired", 410, "expired")
            require(request.state == "pending", 409, "already_resolved")
            settings = self._settings()
            self._enabled(settings)
            require(self._selected_digest(settings) == digest and
                    self._allowed(settings, request.card["machine"], request.card["project"]), 403, "forbidden")
            if action == "answer":
                from approvals import verify_enrolled_signature

                require(obj.keys() <= {"deviceAuthenticated", "signature", "envelope"} and "envelope" in obj)
                require("signature" in obj, 409, "authentication_required")
                envelope_bytes(obj["envelope"])
                authenticated = verify_enrolled_signature(
                    self.root, request.device, ANSWER_DOMAIN, answer_payload(request.card, obj["envelope"]),
                    obj["signature"], separator=b"\0",
                )
                require(authenticated, 409, "authentication_required")
                self.audit("answered", key=key, origin=request.card["machine"], device=request.device)
                request.envelope = obj["envelope"]
                request.signature = obj["signature"]
                request.deadline = min(request.deadline, self.clock() + ANSWER_TTL)
                request.state = "answered"
                self._schedule()
            else:
                require(not obj)
                self.audit("denied", key=key, origin=request.card["machine"], device=request.device)
                self._finish(request, "denied")
            result = dict(id=key, state=request.state)
        self._notify(request.device)
        return result

    def claim(self, key, origin, action, obj):
        require(obj.keys() == {"thread", "claimToken"})
        require(matches(obj["thread"], THREAD) and matches(obj["claimToken"], PROOF))
        with self.lock:
            self._prune(self.clock())
            request = self.requests.get(key)
            digest = sha256(obj["claimToken"].encode()).hexdigest()
            require(request and request.card["machine"] == origin and request.card["thread"] == obj["thread"]
                    and compare_digest(request.claim_digest, digest), 404, "not_found")
            require(request.state != "delivered", 409, "already_resolved")
            if not request.active:
                return dict(id=key, state=request.state)
            settings = self._settings()
            if (action == "cancel" or not settings["secret_requests"] or not self.lockdown()
                    or not self._allowed(settings, origin, request.card["project"])
                    or self._selected_digest(settings) != request.device_digest):
                self._finish(request, "cancelled")
                result = dict(id=key, state="cancelled")
            elif request.state == "answered":
                result = dict(id=key, state="delivered", envelope=request.envelope, signature=request.signature,
                              fileLifetime=settings["file_lifetime"])
                self._finish(request, "delivered")
            else:
                return dict(id=key, state="pending")
        self._notify(request.device)
        return result


def _unique_object(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj


def body(handler, limit=BODY_LIMIT):
    require(handler.headers.get("Content-Type", "").partition(";")[0].strip().lower() == "application/json",
            415, "unsupported_media")
    obj = json.loads(read_bounded(handler, limit).decode("utf8"), object_pairs_hook=_unique_object)
    require(isinstance(obj, dict))
    return obj


def bearer(handler):
    scheme, _, token = handler.headers.get("Authorization", "").partition(" ")
    require(scheme.lower() == "bearer" and token, 401, "unauthorized")
    return sha256(token.encode()).hexdigest()


def dispatch(handler):
    url = urlsplit(handler.path)
    path, method = url.path, handler.command
    relay = path == RELAY or path.startswith(RELAY + "/")
    if not relay and path not in (APP, SETTINGS) and not path.startswith(APP + "/"):
        return False
    handler.rich_response = True
    service = handler.hub.secret_requests
    origin = device = None
    try:
        digest = bearer(handler)
        root = handler.hub.root
        devices = store.token_registry(root / "tokens.json")
        app = hub_auth.match(devices, digest)
        if relay:
            entry = hub_auth.match(store.token_registry(root / "rich-relays.json"), digest)
            require(not app and entry and matches(entry.get("origin"), store.ID), 401, "unauthorized")
            handler.admit_authenticated()
            origin = entry["origin"]
            require(not url.query and not url.fragment)
            match = re.fullmatch(RELAY + r"/([a-f0-9]{32})/(claim|cancel)", path)
            if method == "POST" and (path in (RELAY, RELAY + "/challenge") or match):
                require(service.settings()["secret_requests"], 403, "not_enabled")
            if method == "POST" and path == RELAY + "/challenge":
                handler.reply(service.challenge(origin, body(handler)))
                return True
            if method == "POST" and path == RELAY:
                handler.reply(service.create(origin, body(handler)), 201)
                return True
            if method == "POST" and match:
                handler.reply(service.claim(match[1], origin, match[2], body(handler)))
                return True
        else:
            require(app and matches(app.get("device"), store.ID), 401, "unauthorized")
            handler.admit_authenticated()
            device = app["device"]
            require(app.get("form", "phone") in ("phone", "tablet"), 403, "forbidden")
            require(not url.query and not url.fragment)
            if path == SETTINGS and method in ("GET", "POST"):
                handler.reply(service.settings() if method == "GET" else
                              service.update(body(handler, 65536), app["device"], digest))
                return True
            if path == APP and method == "GET":
                handler.reply(service.cards(digest))
                return True
            match = re.fullmatch(APP + r"/([a-f0-9]{32})/(answer|deny)", path)
            if method == "POST" and match:
                require(service.settings()["secret_requests"], 403, "not_enabled")
                result = service.resolve(match[1], digest, match[2], body(handler))
                if getattr(handler, "_pending_receipt", None) is not None:
                    from delivery_receipts import note

                    with service.lock:
                        request = service.requests.get(match[1])
                        if request:
                            note(handler, origin=request.card["machine"], thread=request.card["thread"], request_id=match[1])
                handler.reply(result)
                return True
        raise SecretError(404, "not_found")
    except (SecretError, BodyError) as exc:
        status, code = exc.status, exc.code
    except (TypeError, ValueError, RecursionError):
        status, code = 400, "invalid_input"
    except OSError:
        status, code = 503, "unavailable"
    if status == 401:
        hub_audit.note_preauth_refusal(handler)
    elif (origin is not None or device is not None) and code != "not_enabled":
        try:
            service.audit("refused", origin=origin, device=device, reason=code)
        except OSError:
            status, code = 503, "unavailable"
    handler.reply(dict(error=code, code=code), status)
    return True
