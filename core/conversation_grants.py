"""Issue and install private credentials for the conversation relay API."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import uuid

import hub_store as store
from mcp_backend import _private_json, enrollment_fingerprint
from mcp_transport import Transport


REGISTRY = "conversation-relays.json"
LOCAL = "mcp-conversation.json"
GRANT = re.compile(r"[0-9a-f]{32}")
TOKEN = re.compile(r"hwc1_[A-Za-z0-9_-]{43}")


def session_id(path, token):
    candidate = uuid.uuid4().hex
    if path.name == LOCAL:
        if not TOKEN.fullmatch(token):
            raise ValueError("Expected a conversation-only credential.")
        return hashlib.sha256(token.encode()).hexdigest()[:12] + candidate[12:]
    return candidate


def check_thread(db, authority, origin, thread, *, create=False):
    from rich_cards import SYNTHETIC, require
    if not authority:
        return
    grant, prefix = authority
    require(isinstance(thread, str) and SYNTHETIC.fullmatch(thread)
            and thread.startswith("mcp:" + prefix), 403, "forbidden")
    row = db.execute("SELECT grant_id FROM conversation_owners WHERE origin=? AND thread=?", (origin, thread)).fetchone()
    if row:
        require(row[0] == grant, 403, "forbidden")
    else:
        require(create and not db.execute("SELECT 1 FROM sessions WHERE origin=? AND thread=?",
                                          (origin, thread)).fetchone(), 403, "forbidden")
        db.execute("INSERT INTO conversation_owners VALUES(?,?,?)", (origin, thread, grant))


def selected(legacy, fingerprint=None):
    """Only the enrollment originally used may reopen a bound conversation."""
    limited = legacy.with_name(LOCAL)
    if fingerprint:
        for path in (limited, legacy):
            if path.exists() and secrets.compare_digest(enrollment_fingerprint(_private_json(path)), fingerprint):
                return path
        raise ValueError("The original conversation enrollment is unavailable.")
    return limited if os.path.lexists(limited) else legacy


def write_new(path, payload):
    if not path.is_absolute():
        raise ValueError("Use an absolute destination.")
    if os.name == "nt":
        from windows_acl import create_private_file
        stream = create_private_file(path, owner_only=True)
    else:
        stream = os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb")
    try:
        with stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def issue(root, origin, url, output):
    origin = store.device_id(origin)
    token = "hwc1_" + secrets.token_urlsafe(32)
    Transport(url, token)  # Enforce the same loopback or tailnet-TLS rules as the receiver.
    grant = uuid.uuid4().hex
    digest = hashlib.sha256(token.encode()).hexdigest()
    if not root.is_dir() or output.resolve().is_relative_to(root.resolve()):
        raise ValueError("Choose the existing hub spool and a new transfer file outside it.")
    payload = json.dumps(dict(url=url, token=token)).encode()
    with store.locked(root):
        registry = store.token_registry(root / REGISTRY)
        if any(v.get("grant") == grant or k[:12] == digest[:12] for k, v in registry.items()):
            raise ValueError("Grant ID already exists.")
        registry[digest] = dict(origin=origin, grant=grant)
        data = json.dumps(registry)
        if len(data.encode()) > store.TOKEN_REGISTRY_MAX:
            raise ValueError("Revoke unused grants before issuing another.")
        write_new(output, payload)
        try:
            store.write(root / REGISTRY, data, private=True)
        except BaseException:
            output.unlink(missing_ok=True)
            raise
    return grant


def revoke(root, grant):
    if not GRANT.fullmatch(grant) or not root.is_dir():
        raise ValueError("Unknown conversation grant.")
    with store.locked(root):
        entries = store.token_registry(root / REGISTRY)
        keep = {k: v for k, v in entries.items() if v.get("grant") != grant}
        if len(keep) == len(entries):
            raise ValueError("Unknown conversation grant.")
        store.write(root / REGISTRY, json.dumps(keep), private=True)


def cli(argv):
    p = argparse.ArgumentParser(prog="hearwire mcp enrollment",
        description="Manage an origin credential for its own phone conversations, photos, questions, previews and speech.")
    commands = p.add_subparsers(dest="op", required=True)
    add = commands.add_parser("issue", help="On the hub, write a new owner-only transfer file")
    add.add_argument("--hub-spool", required=True, type=Path)
    add.add_argument("--hub-url", required=True)
    add.add_argument("--origin", required=True)
    add.add_argument("--output", required=True, type=Path)
    take = commands.add_parser("install", help="On the origin, install an owner-only transfer file")
    take.add_argument("--file", required=True, type=Path)
    remove = commands.add_parser("revoke", help="On the hub, revoke a grant by its non-secret ID")
    remove.add_argument("--hub-spool", required=True, type=Path)
    remove.add_argument("--id", required=True)
    args = p.parse_args(argv)
    try:
        if args.op == "issue":
            grant = issue(args.hub_spool, args.origin, args.hub_url, args.output)
            print(f"Created conversation grant {grant} for {args.origin}. Transfer its private file to that machine.")
        elif args.op == "install":
            config = _private_json(args.file)
            if set(config) != {"url", "token"} or not TOKEN.fullmatch(config["token"]):
                raise ValueError("Unexpected enrollment format")
            Transport(config["url"], config["token"])
            dest = Path.home() / ".hearwire" / LOCAL
            dest.parent.mkdir(mode=0o700, exist_ok=True)
            write_new(dest, json.dumps(config).encode())
            print("Installed the private conversation enrollment. Run hearwire mcp host --help to start a conversation.")
        else:
            revoke(args.hub_spool, args.id)
            print("Conversation grant revoked.")
    except (OSError, KeyError, TypeError, ValueError):
        p.exit(1, "Enrollment failed. Check the hub spool, origin, URL, private input file and new destination.\n")
    return 0
