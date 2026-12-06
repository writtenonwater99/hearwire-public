"""In-memory, origin-scoped decisions for native permission requests."""
import base64
from collections import deque
from dataclasses import dataclass, field
import hashlib
import json
import ntpath
from pathlib import Path, PurePosixPath, PureWindowsPath
import posixpath
import re
import secrets
import sys
import threading
import time
import unicodedata

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

import approval_protocol as wire
import hub_store as store
from hook import routing
from mcp_backend import _private_json
import relay_lockdown
from relay_writes import checked
import secret_lockdown


MAX_PENDING = 24
PER_ORIGIN = 3
BURST = 6
GLOBAL_BURST = 48
DENY_GRACE = 1
ACTIVE = ("pending", "approve_pending", "answer_on_machine")
WORDS = ("amber anchor apple atlas basil birch cabin cactus cedar copper coral delta "
         "eagle ember fern flint grape harbor hazel ivory juniper kite lake lemon "
         "maple melon olive otter pearl pine raven willow").split()
PATH_SPEECH = str.maketrans({"/": " slash ", "\\": " backslash ", ".": " dot ",
                             ":": " colon ", "_": " underscore ", "-": " hyphen "})


class Refusal(Exception):
    def __init__(self, status, code):
        self.status, self.code = status, code


def require(condition, status=400, code="invalid_input"):
    if not condition:
        raise Refusal(status, code)


POLICY = "approvals.json"
ENROLLMENT = "approval-device.json"


def policy(root):
    try:
        return _private_json((root / POLICY).absolute())
    except FileNotFoundError:
        return {}


def public_key(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9+/]{87}=", value):
        raise ValueError("Expected a base64 uncompressed X9.63 P-256 public key.")
    raw = base64.b64decode(value, validate=True)
    if raw[0] != 4 or base64.b64encode(raw).decode("ascii") != value:
        raise ValueError("Expected a base64 uncompressed X9.63 P-256 public key.")
    return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw)


def enrollment(root):
    try:
        pin = _private_json((root / ENROLLMENT).absolute())
        if set(pin) != {"device", "public_key"} or not valid(store.ID, pin["device"]):
            raise ValueError("Invalid approval key enrollment.")
        return pin, public_key(pin["public_key"])
    except (OSError, ValueError) as exc:
        raise Refusal(503, "unavailable") from exc


def hub_lockdown_verified(root, keys):
    cfg, host, device, _, error = routing.load(env={})
    if error or host or cfg.get("hub_locked_down") is not True:
        return False
    machine = cfg.get("machine") or routing.default_device()
    try:
        if not valid(store.ID, machine) or not secret_lockdown.verified(root, machine, recent=True):
            return False
        local = {device, machine}
        origins = set(keys) | {entry["id"] for entry in store.records(root) if relay_lockdown.is_ssh(entry)}
        folder = checked(root / "relay-ready", directory=True)
        for origin in origins - local:
            if not valid(store.ID, origin):
                return False
            checked(folder / (origin + ".json"))
            if not relay_lockdown.recently_upgraded(root, origin, time.time()):
                return False
        return True
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        return False


def settings(root):
    config = policy(root)
    if config.get("phone_approvals") is True or config.get("desktop_approvals") is True:
        return validate_policy(root, config)
    return {}


def validate_policy(root, config):
    validate_rules(config)
    phone = config.get("phone_approvals") is True
    desktop = config.get("desktop_approvals") is True
    if not phone and not desktop:
        return {}
    require(config.get("decision_transport") in ("locked_down", "isolated"),
            503, "unavailable")
    require(valid(wire.KEY, config.get("activation")), 503, "unavailable")
    require("public_key" not in config and "device" not in config, 503, "unavailable")
    keys = config.get("relay_keys", {})
    require(isinstance(keys, dict) and all(valid(store.ID, origin) and valid(wire.DIGEST, key)
            for origin, key in keys.items()) and len(set(keys.values())) == len(keys), 503, "unavailable")
    require(config["decision_transport"] != "locked_down" or hub_lockdown_verified(root, keys),
            503, "unavailable")
    if phone:
        pin, key = enrollment(root)
        return {**config, **pin, "_verification_key": key}
    return {**config, "device": None, "public_key": None, "_verification_key": None}


def valid(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def request_input(obj):
    require(set(obj) - {"nonce"} == {"agent", "session", "thread", "project", "tool", "input", "actionable"})
    require("nonce" not in obj or valid(wire.KEY, obj["nonce"]))
    require(obj["agent"] in ("claude", "codex", "t3") and type(obj["actionable"]) is bool)
    require(all(valid(store.THREAD, obj[key]) for key in ("session", "thread"))
            and valid(wire.TOOL, obj["tool"]))
    require(isinstance(obj["project"], str) and 0 < len(obj["project"]) <= 1024)
    require(isinstance(obj["input"], dict))
    raw = wire.canonical(obj["input"])
    display = json.dumps(obj["input"], ensure_ascii=True, indent=2, sort_keys=True, allow_nan=False)
    require(max(len(raw), len(display)) <= wire.INPUT_MAX, 413, "body_too_large")
    return wire.digest(obj["input"]), display


def project_identity(value):
    if (not isinstance(value, str) or not 0 < len(value) <= 1024 or not value.isprintable()):
        return None
    # A forward-slash UNC spelling can also be a POSIX absolute path.
    if value.startswith("//") and not value.startswith("///"):
        return None
    win = bool(re.match(r"[A-Za-z]:|\\\\", value))
    if win:
        path = PureWindowsPath(value)
        if (not path.is_absolute() or path.drive.startswith(("\\\\?\\", "\\\\.\\"))
                or any(p not in (".", "..") and (p.endswith((".", " ")) or ":" in p)
                       for p in path.parts[1:])):
            return None
        return PureWindowsPath(ntpath.normpath(path).casefold())
    path = PurePosixPath(value)
    return PurePosixPath(posixpath.normpath(value)) if path.is_absolute() else None


def validate_rules(config):
    rules = config.get("rules", [])
    require(config.get("default", "always_ask") in ("always_ask", "never_offer") and isinstance(rules, list),
            503, "invalid_approval_rules")
    for rule in rules:
        valid_rule = (
            isinstance(rule, dict) and rule.keys() <= {"mode", "tool", "origin", "project", "digest", "voice"}
            and rule.get("mode") in ("always_ask", "never_offer", "allow") and valid(wire.TOOL, rule.get("tool"))
            and ("origin" not in rule or valid(store.ID, rule["origin"]))
            and ("project" not in rule or project_identity(rule["project"]) is not None)
            and ("digest" not in rule or valid(wire.DIGEST, rule["digest"]))
            and ("voice" not in rule or rule["mode"] == "allow" and type(rule["voice"]) is bool)
            and (rule["mode"] != "allow" or {"project", "digest"} <= rule.keys())
        )
        require(valid_rule, 503, "invalid_approval_rules")
    return rules


def rule_for(config, obj, digest):
    rules = validate_rules(config)
    project = project_identity(obj["project"])
    action = config.get("default", "always_ask")
    voice = False
    for rule in rules:
        mode = rule["mode"]
        if (rule["tool"] != obj["tool"]
                or "origin" in rule and rule["origin"] != obj["origin"]
                or "digest" in rule and rule["digest"] != digest):
            continue
        if "project" in rule:
            target = project_identity(rule["project"])
            if mode == "never_offer":
                if project is not None and not blocked_project(project, target):
                    continue
            elif project != target:
                continue
        if mode == "never_offer":
            return False, False
        action = "always_ask"
        voice |= mode == "allow" and rule.get("voice") is True
    return action == "always_ask", voice and config.get("voice_approvals") is True


def blocked_project(project, target):
    if type(project) is not type(target):
        return False
    if isinstance(project, PurePosixPath):
        # The hub cannot know the remote filesystem's case rules. Fold
        # only deny rules so permissive matches do not widen.
        project = PurePosixPath(unicodedata.normalize("NFC", str(project).casefold()))
        target = PurePosixPath(unicodedata.normalize("NFC", str(target).casefold()))
    return project.is_relative_to(target)


def voice_challenge(obj, origin):
    path = obj["input"].get("file_path")
    # Read-only, single-file requests can be echoed without omitting a
    # command, interpreting its punctuation or hiding other arguments.
    if (obj["tool"] != "Read" or set(obj["input"]) != {"file_path"}
            or not isinstance(path, str) or not re.fullmatch(r"[a-zA-Z0-9/\\:_.-]{1,128}", path)):
        return None
    return {"echo": f'Read file {path.translate(PATH_SPEECH)} on {origin.translate(PATH_SPEECH)}.',
            "phrase": "approve " + " ".join(secrets.choice(WORDS) for _ in range(4))}


def verify_signature(config, signature, message):
    if not isinstance(signature, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", signature):
        return False
    try:
        sig = base64.b64decode(signature + "=" * (-len(signature) % 4), altchars=b"-_", validate=True)
        if base64.urlsafe_b64encode(sig).rstrip(b"=").decode("ascii") != signature:
            return False
        key = config.get("_verification_key") or public_key(config.get("public_key"))
        key.verify(sig, message, ec.ECDSA(hashes.SHA256()))
    except (ValueError, InvalidSignature):
        return False
    return True


def verify_enrolled_signature(root, device, domain, payload, signature, *, separator=b"\n"):
    if (not valid(re.compile(r"[a-z0-9-]{1,64}"), domain) or domain.startswith("hearwire-approval-")
            or not isinstance(payload, bytes) or separator not in (b"\n", b"\0")):
        return False
    try:
        pin, key = enrollment(root)
    except Refusal:
        return False
    return pin["device"] == device and verify_signature(
        {"_verification_key": key}, signature, domain.encode("ascii") + separator + payload
    )


def security_context(config):
    return config.get("public_key"), config["decision_transport"], config.get("activation")


def audit_entry(stage, *, device=None, key=None, origin=None, reason=None):
    return dict(id=key or secrets.token_hex(16), verdict="approval_" + stage,
                origin=origin, mic=device, reason=reason)


def audit_local_change(root, stage, device):
    # Called under the spool lock by the CLI and the disable-only endpoint.
    entry = audit_entry(stage, device=device)
    store._append(root / "talkback.jsonl", dict(entry, kind="log", logged=time.time()), store.TALK_LOG_MAX)


def set_enabled(root, enabled, *, device=None):
    with store.locked(root):
        config = policy(root)
        if device is not None:
            require(not enabled, 403, "local_only")
            pin, _ = enrollment(root)
            require(pin["device"] == device, 404, "not_found")
        config["phone_approvals"] = enabled
        if enabled:
            config["activation"] = secrets.token_hex(16)
            device = validate_policy(root, config)["device"]
        elif config.get("desktop_approvals") is True:
            config["activation"] = secrets.token_hex(16)
        else:
            config.pop("activation", None)
        audit_local_change(root, "enabled" if enabled else "disabled", device)
        store.write(root / POLICY, json.dumps(config), private=True)
    return {"phone_approvals": enabled}


def enroll(root, device, value):
    public_key(value)
    with store.locked(root):
        require(policy(root).get("phone_approvals") is not True, 409, "disable_before_enrollment")
        tokens = store.token_registry(root / "tokens.json")
        require(valid(store.ID, device) and any(
            entry.get("device") == device and entry.get("form") == "phone" for entry in tokens.values()
        ), 404, "phone_not_paired")
        audit_local_change(root, "device_enrolled", device)
        store.write(root / ENROLLMENT, json.dumps({"device": device, "public_key": value}), private=True)


def doctor_status(root):
    try:
        config = policy(root)
        result = validate_policy(root, config)
        return True, "Enabled and validated" if result else "Disabled"
    except Refusal as exc:
        if exc.code == "invalid_approval_rules":
            return False, "Invalid approval rules. Remote decisions are blocked."
    except (OSError, ValueError, KeyError):
        pass
    return False, "Approval policy, local key enrollment or hub lock-down evidence is unavailable."


def arguments(commands):
    local = commands.add_parser("approvals", help="manage phone approvals on the hub")
    sub = local.add_subparsers(dest="approval_action", required=True)
    key = sub.add_parser("enroll", help="pin a paired phone's Secure Enclave key")
    key.add_argument("--device", required=True)
    key.add_argument("--public-key-file", required=True, type=Path)
    sub.add_parser("enable", help="enable phone approvals after validating local settings")
    sub.add_parser("disable", help="disable phone approvals")


def cli(args, routing):
    root = Path.home() / routing.directory
    if (routing.error or routing.host or not root.is_dir()
            or not sys.stdin.isatty() or not sys.stdout.isatty()):
        raise ValueError("Run approvals management in a private interactive terminal on the hub.")
    try:
        if args.approval_action == "enroll":
            with args.public_key_file.open("rb") as stream:
                raw = stream.read(92)
            if len(raw) > 90:
                raise ValueError("Expected one base64 X9.63 P-256 key.")
            enroll(root, args.device, raw.decode("ascii").rstrip("\r\n"))
            print("Approval device key enrolled.")
        else:
            enabled = set_enabled(root, args.approval_action == "enable")["phone_approvals"]
            print("Phone approvals enabled." if enabled else "Phone approvals disabled.")
    except Refusal as exc:
        raise ValueError("Approval management refused: " + exc.code) from None
    return 0


@dataclass
class Request:
    review: dict
    project: str
    deadline: float
    security: tuple
    state: str = "pending"
    ready: float = 0
    consumed: bool = False
    voice_used: bool = False
    via_voice: bool = False
    via_desktop: bool = False
    voice_profile: str | None = field(default=None, repr=False)
    relay_key: str | None = field(default=None, repr=False)
    request_digest: str | None = field(default=None, repr=False)

    def relay(self):
        return {name: self.review[name] for name in ("id", "digest", "origin", "expires_at")} | {"state": self.state}

    def detail(self):
        return dict(self.review, state=self.state)


class Approvals:
    def __init__(self, root, emit):
        self.root, self.emit = root, emit
        self.lock = threading.RLock()
        self.voice_slot = threading.BoundedSemaphore(1)
        self.requests = {}
        self.admissions = deque()

    def audit(self, stage, *, key=None, origin=None, device=None, reason=None, before_append=None):
        # Omit all user/agent strings and the digest, which can disclose a guessable secret.
        entry = audit_entry(stage, key=key, origin=origin, device=device, reason=reason)
        store.talk(self.root, "log", json.dumps(entry), before_append=before_append)

    def publish(self, request, state):
        request.state = state
        self.emit("approval", dict(id=request.review["id"], state=state, device=request.review["device"],
                                   _scope_origin=request.review["origin"]))

    def sweep(self):
        with self.lock:
            now = time.monotonic()
            for key, record in list(self.requests.items()):
                if now >= record.deadline + wire.TTL:
                    del self.requests[key]
                if not record.consumed and record.state != "expired" and now >= record.deadline:
                    if record.state != "denied":
                        self.publish(record, "expired")
                    record.consumed = True
                    self.audit("expiry", key=key, origin=record.review["origin"], device=record.review["device"])
            while self.admissions and now - self.admissions[0][0] >= wire.TTL:
                self.admissions.popleft()

    def create(self, origin, obj, config):
        require(config, 403, "disabled")
        digest, display = request_input(obj)
        info = dict(obj, origin=origin)
        offer, voice = rule_for(config, info, digest)
        require(offer, 403, "tool_disabled")
        with self.lock:
            self.sweep()
            now = time.monotonic()
            active = [r for r in self.requests.values() if r.state in ACTIVE]
            require(len(active) < MAX_PENDING and len(self.admissions) < GLOBAL_BURST
                    and sum(r.review["origin"] == origin for r in active) < PER_ORIGIN
                    and sum(peer == origin for _, peer in self.admissions) < BURST, 429, "rate_limited")
            self.admissions.append((now, origin))
            wall = time.time()
            expires = int(wall) + wire.TTL
            key = secrets.token_hex(16)
            profile = config.get("voice_profile_sha256")
            relay_key = config.get("relay_keys", {}).get(origin)
            actionable = (obj["actionable"] and "nonce" in obj and relay_key is not None
                          and project_identity(obj["project"]) is not None
                          and wire.covered(obj["agent"], obj["tool"], obj["input"]))
            echo = None
            if actionable and voice and valid(wire.DIGEST, profile):
                echo = voice_challenge(obj, origin)
            review = {field: info[field] for field in ("agent", "origin", "session", "thread", "tool")}
            review.update(id=key, project=wire.label(obj["project"]), input_text=display, digest=digest,
                          device=config["device"], expires_at=expires, voice=echo)
            record = Request(review, obj["project"], now + expires - wall,
                             security_context(config), voice_profile=profile if echo else None,
                             relay_key=relay_key if actionable else None,
                             request_digest=wire.digest(obj) if actionable else None)
            self.audit("request", key=key, origin=origin, device=config["device"])
            self.requests[key] = record
            self.publish(record, "pending" if actionable else "answer_on_machine")
            return record.relay()

    def get(self, key, config, *, device=None, origin=None, desktop=False, permits=None):
        self.sweep()
        require(config, 403, "disabled")
        record = self.requests.get(key)
        if desktop:
            require(record, 404, "not_found")
            require(permits is not None and permits(record.review["origin"]), 403, "forbidden")
        else:
            require(record and (device is None or record.review["device"] == device)
                    and (origin is None or record.review["origin"] == origin), 404, "not_found")
        require(self.matches_policy(record, config), 409, "closed")
        return record

    def matches_policy(self, record, config):
        if config.get("device") != record.review["device"] or security_context(config) != record.security:
            return False
        if record.relay_key is not None:
            if config.get("relay_keys", {}).get(record.review["origin"]) != record.relay_key:
                return False
        offer, voice = rule_for(config, dict(record.review, project=record.project), record.review["digest"])
        return (offer
                and (not record.via_voice or voice and record.voice_profile == config.get("voice_profile_sha256"))
                and (not record.via_desktop or config.get("desktop_approvals") is True))

    def list(self, config, device, *, desktop=False, permits=None):
        with self.lock:
            self.sweep()
            visible = []
            if desktop:
                if config:
                    for record in list(self.requests.values()):
                        if record.state in ACTIVE:
                            try:
                                visible.append(self.get(record.review["id"], config,
                                                        desktop=True, permits=permits).detail())
                            except Refusal:
                                continue
                return {"enabled": bool(config),
                        "desktop_approve": bool(config and config.get("desktop_approvals") is True),
                        "requests": visible}
            phone_enabled = bool(config and config.get("phone_approvals") is True)
            if phone_enabled and config.get("device") == device:
                for record in list(self.requests.values()):
                    if record.state in ACTIVE:
                        try:
                            visible.append(self.get(record.review["id"], config, device=device).detail())
                        except Refusal:
                            continue
            return {"enabled": phone_enabled, "requests": visible}

    def detail(self, key, config, device, *, desktop=False, permits=None):
        with self.lock:
            return self.get(key, config, device=device, desktop=desktop, permits=permits).detail()

    def open_for_answer(self, key, config, device, *, desktop=False, permits=None):
        record = self.get(key, config, device=device, desktop=desktop, permits=permits)
        require(not record.consumed and record.state in ("pending", "approve_pending"), 409, "closed")
        return record

    def answer(self, key, config, device, obj, *, desktop=False, permits=None):
        if desktop:
            require(set(obj) <= {"decision", "confirmed"})
            decision = obj.get("decision")
            require(decision in ("approve", "deny"))
            if decision == "approve":
                with self.lock:
                    record = self.open_for_answer(key, config, device, desktop=True, permits=permits)
                    require(record.state == "pending", 409, "closed")
                require(config.get("desktop_approvals") is True and obj.get("confirmed") is True,
                        403, "device_auth_required")
            return self.finish_answer(key, device, decision, desktop=True, permits=permits)
        require(set(obj) <= {"decision", "confirmed", "device_auth"})
        decision = obj.get("decision")
        require(decision in ("approve", "deny"))
        if decision == "approve":
            with self.lock:
                record = self.open_for_answer(key, config, device)
                require(record.state == "pending", 409, "closed")
                message = wire.signing_message(record.review, "approve")
            require(obj.get("confirmed") is True
                    and verify_signature(config, obj.get("device_auth"), message), 403, "device_auth_required")
        return self.finish_answer(key, device, decision)

    def begin_voice(self, key, config, device, body, signature):
        with self.lock:
            record = self.check_voice(key, config, device)
            message = wire.signing_message(record.review, "voice:" + hashlib.sha256(body).hexdigest())
        require(verify_signature(config, signature, message), 403, "device_auth_required")
        with self.lock:
            record = self.check_voice(key, settings(self.root), device)
            record.voice_used = True
            return record.voice_profile, record.review["voice"]["phrase"]

    def check_voice(self, key, config, device):
        with self.lock:
            record = self.open_for_answer(key, config, device)
            _, voice = rule_for(config, dict(record.review, project=record.project), record.review["digest"])
            require(voice and record.voice_profile and record.voice_profile == config.get("voice_profile_sha256")
                    and not record.voice_used, 403, "voice_refused")
            require(record.state == "pending", 409, "closed")
            return record

    def finish_answer(self, key, device, decision, *, voice_profile=None, desktop=False, permits=None):
        with self.lock:
            # Re-read owner settings after signature verification or speech recognition.
            config = settings(self.root)
            record = self.open_for_answer(key, config, device, desktop=desktop, permits=permits)
            if voice_profile is not None:
                _, voice = rule_for(config, dict(record.review, project=record.project), record.review["digest"])
                require(voice and voice_profile == config.get("voice_profile_sha256"), 403, "voice_refused")
            if decision == "approve":
                if desktop:
                    require(config.get("desktop_approvals") is True, 403, "device_auth_required")
                require(record.state == "pending", 409, "closed")
            state = "approve_pending" if decision == "approve" else "denied"
            self.audit("answer", key=key, origin=record.review["origin"], device=device, reason=state)
            record.ready = time.monotonic() + DENY_GRACE
            record.via_voice = voice_profile is not None
            record.via_desktop = desktop and decision == "approve"
            self.publish(record, state)
            return {"id": key, "state": state}

    def take(self, key, origin, config, obj, *, refresh=None):
        require(set(obj) == {"session", "digest"} and valid(wire.DIGEST, obj["digest"])
                and valid(store.THREAD, obj["session"]))
        with self.lock:
            record = self.get(key, config, origin=origin)
            require(all(obj[field] == record.review[field] for field in ("session", "digest")))
            require(not record.consumed and record.state in ("pending", "approve_pending", "denied"), 409, "closed")
            approved = record.state == "approve_pending" and time.monotonic() >= record.ready
            if approved or record.state == "denied":
                def still_open():
                    if refresh is not None:
                        current = refresh()
                        require(current and self.matches_policy(record, current), 409, "closed")
                    require(time.monotonic() < record.deadline, 409, "closed")

                try:
                    self.audit("consumed", key=key, origin=origin, device=record.review["device"],
                               reason="approved" if approved else "denied", before_append=still_open)
                except Refusal:
                    self.sweep()
                    raise
                record.consumed = True
                if approved:
                    self.publish(record, "approved")
                answer = record.relay()
                answer["seal"] = wire.decision_seal(record.relay_key, record.request_digest, answer)
                return answer
            return record.relay()
