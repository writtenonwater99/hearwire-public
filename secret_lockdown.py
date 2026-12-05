"""Check the restricted broker allow-list used by the local hub account."""
import os
from pathlib import Path
import re
import stat
import time

import hub_store as store
from relay_lockdown import authorized_line, is_ssh, recently_upgraded

KEY = re.compile(r' (ssh-ed25519 [A-Za-z0-9+/]+={0,2}) hearwire-relay-([a-z0-9_-]+)$')


def restricted_lines(root, raw, peers):
    found = {}
    for line in raw.decode("utf8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = KEY.search(line)
        if not match:
            return False
        key, origin = match.groups()
        if origin in found or key in found.values() or line != authorized_line(root, origin, key):
            return False
        found[origin] = key
    return found.keys() == peers


def verified(root, machine, *, recent=False, path=None):
    # Windows OpenSSH can use a different administrator key store. Fail closed
    # until this checker supports its effective configuration.
    if os.name != "posix" or not store.ID.fullmatch(machine or ""):
        return False
    path = path if path is not None else Path.home() / ".ssh" / "authorized_keys"
    try:
        for folder in (root, path.parent, path.parent.parent):
            info = folder.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
                return False
        # Older OpenSSH server defaults also consult authorized_keys2.
        if (path.parent / "authorized_keys2").exists() or (path.parent / "authorized_keys2").is_symlink():
            return False
        peers = {store.device_id(record["id"]) for record in store.records(root) if is_ssh(record)}
        peers.update(store.device_id(record["origin"]) for record in
                     store.token_registry(root / "rich-relays.json").values())
        peers.discard(machine)
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
            info = os.fstat(handle.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                    or info.st_mode & 0o077):
                return False
            raw = handle.read(65537)
        return (len(raw) <= 65536 and restricted_lines(root, raw, peers)
                and (not recent or all(recently_upgraded(root, origin, time.time()) for origin in peers)))
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False
