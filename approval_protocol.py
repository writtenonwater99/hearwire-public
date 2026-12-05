"""Shared canonicalization for native permission hooks and the hub."""
import hashlib
import hmac
import json
import re


TTL = 30
BODY_MAX = 96 * 1024
INPUT_MAX = 64 * 1024
KEY = re.compile(r"[a-f0-9]{32}")
DIGEST = re.compile(r"[a-f0-9]{64}")
TOOL = re.compile(r"[A-Za-z0-9_:. -]{1,120}")


def unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate JSON key")
        value[key] = item
    return value


def invalid_constant(_):
    raise ValueError("non-finite JSON")


def decode(raw):
    return json.loads(raw, object_pairs_hook=unique, parse_constant=invalid_constant)


def canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode("ascii")).hexdigest()


def label(value):
    return json.dumps(value, ensure_ascii=True)[1:-1]


def covered(agent, tool, data):
    """Only native payloads with the command or complete file change can decide."""
    if agent == "claude":
        required = {
            "Bash": ("command",),
            "Read": ("file_path",),
            "Edit": ("file_path", "old_string", "new_string"),
            "Write": ("file_path", "content"),
        }.get(tool)
    else:
        # Codex 0.171.0 can decide, but an attached environment can be
        # omitted from the hook input even when the action runs remotely.
        required = None
    return (required is not None and all(isinstance(data.get(key), str) for key in required)
            and bool(data[required[0]].strip()))


def signing_message(request, action):
    review_hash = hashlib.sha256(request["input_text"].encode("utf8")).hexdigest()
    return "\n".join(map(str, (
        "hearwire-approval-v2", request["id"], request["digest"], review_hash, request["device"],
        request["origin"], request["project"], request["tool"], request["agent"],
        request["session"], request["thread"],
        request["expires_at"], action,
    ))).encode("ascii")


def decision_seal(relay_key, request_digest, answer):
    """Authenticate the backend and bind the terminal answer to one hook invocation."""
    data = {key: answer[key] for key in ("id", "origin", "digest", "expires_at", "state")}
    message = f"hearwire-approval-relay-v1\n{request_digest}\n{canonical(data)}"
    return hmac.digest(bytes.fromhex(relay_key), message.encode("ascii"), "sha256").hex()
