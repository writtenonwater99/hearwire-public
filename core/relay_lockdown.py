"""Plan the owner-applied SSH cutover and check a restricted connection."""
import base64
import binascii
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import time

import hub_store
import relay_client


REFUSED = {"ok": False, "error": "request rejected"}
READY_FOR = 900


def arguments(hub):
    sub = hub.add_parser("lock-down", help="plan or verify restricted relay SSH")
    sub.add_argument("--key", nargs=2, metavar=("ORIGIN", "PUBLIC_KEY"), action="append", default=[])
    mode = sub.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="require fresh broker proof for each relay")
    mode.add_argument("--verify", action="store_true", help="verify from this remote relay")


def public_key(path):
    with Path(path).open("rb") as stream:
        raw = stream.read(4097)
    if len(raw) > 4096 or len(raw.splitlines()) != 1:
        raise ValueError("expected one OpenSSH Ed25519 public key")
    fields = raw.split()
    if len(fields) >= 2 and fields[0] == b"ssh-ed25519":
        try:
            blob = base64.b64decode(fields[1], validate=True)
            if blob.startswith(b"\0\0\0\x0bssh-ed25519\0\0\0\x20") and len(blob) == 51:
                return "ssh-ed25519 " + base64.b64encode(blob).decode("ascii")
        except binascii.Error:
            pass
    raise ValueError("expected one OpenSSH Ed25519 public key")


def authorized_line(root, origin, key):
    hub_store.device_id(origin)
    script = Path(__file__).absolute().parents[1] / "relay_broker.py"   # stable root entry point
    words = [sys.executable, "-I", "-S", str(script), "--root", str(root.absolute()), "--origin", origin]
    if not all(word.isprintable() for word in words):
        raise ValueError("broker paths must be printable")
    command = shlex.join(words).replace("\\", "\\\\").replace('"', '\\"')
    return f'restrict,command="{command}" {key} hearwire-relay-{origin}'


def is_ssh(record):
    default = "app" if record.get("platform") in ("ios", "android") else "ssh"
    return record.get("transport", default) == "ssh"


def recently_upgraded(root, origin, now):
    path = root / "relay-ready" / (origin + ".json")
    try:
        with path.open("rb") as stream:
            raw = stream.read(1025)
        if len(raw) > 1024:
            return False
        proof = json.loads(raw)
        stamp = proof.get("at")
        return (proof.get("origin") == origin and type(proof.get("protocol")) is int
                and proof["protocol"] == 1 and type(stamp) in (int, float)
                and -30 <= now - stamp <= READY_FOR)
    except (OSError, ValueError, AttributeError):
        return False


def verify(routing, *, record=False):
    argv = [*relay_client.SSH, routing.host]
    info = relay_client.request(argv, "inspect", timeout=8)
    if type(info.get("protocol")) is not int or info["protocol"] != 1 or info.get("origin") != routing.device:
        raise ValueError("SSH relay identity or protocol does not match this machine")
    old = subprocess.run([*argv[:-1], *relay_client.ISOLATION, argv[-1], "true"],
                         input=b"", capture_output=True, timeout=8)
    if old.returncode != 1:
        raise ValueError("old-style SSH command was not refused by the broker")
    try:
        denied = json.loads(old.stderr)
    except ValueError:
        denied = None
    if denied != REFUSED or old.stdout:
        raise ValueError("could not verify the broker's refusal of old-style SSH")
    if record:
        proof = relay_client.request(argv, "ping", timeout=8)
        if proof.get("protocol") != 1 or proof.get("origin") != routing.device:
            raise ValueError("broker readiness proof did not match this machine")
    health = info.get("health", {})
    if not isinstance(health, dict):
        raise ValueError("invalid broker health response")
    return health


def directory_private(root):
    if os.name != "posix":
        return None
    if root.is_symlink() or not root.is_dir():
        return False
    try:
        for folder, children, _ in os.walk(root):
            if (stat.S_IMODE(Path(folder).stat().st_mode) & 0o077
                    or any((Path(folder) / child).is_symlink() for child in children)):
                return False
        return True
    except OSError:
        return False


def cli(args, routing, root):
    if args.verify:
        if args.key or not routing.host or not relay_client.enabled(routing.settings):
            raise ValueError("--verify requires a remote relay with hub_locked_down enabled")
        verify(routing, record=True)
        print(f"Verified protocol 1 for {routing.device}. The broker refused the old SSH command.")
        return 0
    if routing.host or not routing.settings.get("hub_serve") or not root.is_dir():
        raise ValueError("run the lock-down plan on the hub with its existing hub directory")
    local = {routing.device, routing.settings.get("machine") or routing.default_device()}
    records = hub_store.records(root)
    peers = {hub_store.device_id(record["id"]) for record in records if is_ssh(record)} - local
    excluded = local | {record["id"] for record in records if not is_ssh(record)}
    keys = {}
    from relay_writes import device

    for origin, filename in args.key:
        origin = hub_store.device_id(origin)
        if origin in excluded or not device(origin):
            raise ValueError(f"{origin} is unavailable for a remote relay key")
        if origin in keys:
            raise ValueError(f"duplicate key for {origin}")
        key = public_key(filename)
        if key in keys.values():
            raise ValueError("each relay must have its own SSH key")
        keys[origin] = key
    origins = sorted(peers | keys.keys())  # explicitly include headless or formerly unregistered clients
    if not args.check:
        if set(keys) != set(origins):
            missing = ", ".join(sorted(set(origins) - keys.keys()))
            raise ValueError(f"supply --key ORIGIN PUBLIC_KEY for: {missing}")
        print("Stage these lines in the hub account's authorized_keys.")
        for origin in origins:
            print(authorized_line(root, origin, keys[origin]))
        print("\nUse a dedicated SSH alias on each remote machine with IdentitiesOnly yes, "
              "its own IdentityFile and pinned host keys. Set hub to that alias and "
              "hub_locked_down to true in config.local.json.")
        for origin in origins:
            print(f"{origin}: run hearwire hub lock-down --verify, then restart its relay.")
        print("Keep the hub's own machine local. Enable hub_locked_down there too. "
              "Run this plan again with --check before revoking each old unrestricted login.")
    now = time.time()
    pending = [origin for origin in origins if not recently_upgraded(root, origin, now)]
    if pending:
        print("Waiting for restricted protocol 1 from " + ", ".join(pending))
        return int(args.check)
    print("All listed remote relays have recent restricted protocol 1 evidence.")
    return 0
