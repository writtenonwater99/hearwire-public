"""Shared on-disk hub state. Also runs on a POSIX SSH hub via python3 stdin."""
if __name__ == "__main__":  # run by path from core/: hook/ and desktop/ live at the checkout root
    import sys as _sys
    from os.path import abspath as _abspath, dirname as _dirname
    if _dirname(_dirname(_abspath(__file__))) not in _sys.path:
        _sys.path.insert(1, _dirname(_dirname(_abspath(__file__))))
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import sys
import tempfile
import threading
import time
import uuid

ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,119}")
GROUP_ID = re.compile(r"[0-9a-f]{32}")
LINE_ID = re.compile(GROUP_ID.pattern + r"(?:-p(?:0|[1-9][0-9]{0,8}))?")
THREAD = re.compile(r"[A-Za-z0-9][A-Za-z0-9:_.-]{0,199}")   # a T3 thread or an agent session id
# Native T3 thread IDs are opaque and may carry percent-encoded components (for example
# ``thread:delegated-task:command%3Amcp%3A…``). They are read-only references — never filesystem
# paths, session records or delivery targets — so the wider grammar is scoped to native identity
# rather than loosening THREAD, which continues to govern sessions, delivery and writes.
NATIVE_THREAD = re.compile(r"[A-Za-z0-9][A-Za-z0-9:._%/-]{0,255}")
PANE = re.compile(r"%[0-9]{1,6}")                            # a tmux pane id
LOCK = threading.RLock()
SESSIONS_MAX = 128 * 1024     # retained bytes per origin, independent of other origins
INBOX_MAX = 256 * 1024        # inbox.jsonl restarts empty past this (receivers dedupe by id)
TALK_LOG_MAX = 1024 * 1024    # talkback.jsonl (audit) keeps its newer half past this
SEND_WAIT_S = 20
READ_WAIT_S = 15
START_WAIT_S = 60
START_RETRY_HOLD_S = 300
START_UNCERTAIN = "T3 Start outcome is unknown. Check the inbox before retrying."
SESSION_TTL_S = 12 * 3600
STANDALONE_SWEEP_S = 600
AUDIO_TTL_S = 300
TOKEN_REGISTRY_MAX = 65536
# The inventory cursor binds (updated_at, thread_id) as JSON and base64url-encodes it. The
# timestamp field is bounded to CURSOR_TS_MAX and the thread to NATIVE_THREAD's 256 characters,
# so the payload is at most 335 bytes ({"u":"…","t":"…"}), which encodes to 447 characters.
# Producers and consumers share this bound so a full-width ID never overflows the token.
CURSOR_TS_MAX = 64
CURSOR_MAX = 448
SKIP_TTL_S = 2
DESKTOP_TRANSPORTS = ("ssh", "local")
LOCAL_SPEAKER_FRESH_S = 8
BOUND_FRESH_S = 60            # ssh_spool admits DesktopReply only while this marker is fresh


def skip_fresh(at, now):
    # Both times are from the same machine. Allow small wall-clock corrections.
    return type(at) in (int, float) and now - SKIP_TTL_S < at <= now + 1


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def write(path, value, *, before_replace=None, private=False):
    if os.name == "nt" and (private or path.name in ("tokens.json", "rich-relays.json")):
        from windows_acl import create_private_file
        tmp = path.with_name(f".{path.stem}-{uuid.uuid4().hex}.tmp")
        stream = create_private_file(tmp)
        payload = value.encode("utf8")
    else:
        fd, tmp = tempfile.mkstemp(dir=path.parent)
        # SSH readers use the speaker and saved mute markers as line-oriented device IDs.
        newline = "\n" if path.name in ("speaker", "muted") else None
        stream = os.fdopen(fd, "w", encoding="utf8", newline=newline)
        payload = value
    try:
        with stream:
            stream.write(payload)
        if before_replace is not None:
            before_replace()
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                break
            except PermissionError as exc:
                if os.name != "nt" or getattr(exc, "winerror", None) not in (5, 32) or attempt == 4:
                    raise
                time.sleep(.02)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def native_windows_hub_path(path):
    if os.name != "nt":
        return False
    from hook import routing

    if routing.host or routing.error or not routing.hub_speaker(routing.settings):
        return False
    return Path(os.path.abspath(path)).is_relative_to(Path.home() / routing.directory)


def private_windows_directory(path, *, parents=False):
    from windows_acl import check_path, create_private_directory, harden_path

    if parents and not path.parent.is_dir():
        private_windows_directory(path.parent, parents=True)
    try:
        create_private_directory(path)
    except FileExistsError:
        if not path.is_dir():
            raise
        if not check_path(path, inherited_ok=True):
            harden_path(path)


def make_directory(path, *, parents=False):
    if native_windows_hub_path(path):
        private_windows_directory(path, parents=parents)
    else:
        path.mkdir(mode=0o700, parents=parents, exist_ok=True)


@contextmanager
def temporary_directory(path, *, prefix=None):
    with tempfile.TemporaryDirectory(dir=path, prefix=prefix) as directory:
        if native_windows_hub_path(path):
            from windows_acl import harden_path

            harden_path(directory)
        yield directory


@contextmanager
def locked(root):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)

    def private_open(path, flags):
        return os.open(path, flags, 0o600)

    with LOCK, open(root / ".lock", "a+b", opener=private_open) as lock:
        if os.name == "posix":
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield
        elif os.name == "nt":
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            yield


def remote_command(directory, action, words="", messages=None):
    interpreter = ('umask 077; if command -v python3 >/dev/null; then py=python3; '
                   'else py="$HOME/hearwire/.venv/bin/python"; fi; exec "$py" ')
    args = ["-", directory, action, words]
    if messages:
        args.append(json.dumps(messages))
    return interpreter + shlex.join(args)


def records(root, filename="devices.json", default=None):
    path = root / filename
    if path.exists():
        return json.loads(path.read_text(encoding="utf8"))
    return [] if default is None else default


def _private_token_file(info):
    return (stat.S_ISREG(info.st_mode)
            and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            and (os.name != "posix" or (info.st_uid == os.getuid() and not info.st_mode & 0o077)))


def read_private(path, limit, *, what="private file"):
    """Return the bytes of an owner-private regular file, or None if it does not exist.

    Refuses links and reparse points, a file replaced between inspection and open,
    other owners, POSIX group or world access, and on Windows any DACL wider than the
    user, SYSTEM and Administrators (checked on the handle that supplies the bytes).
    """
    try:
        initial = path.lstat()
    except FileNotFoundError:
        return None
    if not _private_token_file(initial):
        raise ValueError(f"unsafe {what}")
    flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
             | getattr(os, "O_BINARY", 0))
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not _private_token_file(info) or not os.path.samestat(initial, info):
            raise ValueError(f"unsafe {what}")
        if os.name == "nt":
            from windows_acl import check_open_file
            if not check_open_file(path, stream):
                raise ValueError(f"unsafe {what} ACL")
        payload = stream.read(limit + 1)
    if len(payload) > limit:
        raise ValueError(f"{what} exceeds size limit")
    return payload


def token_registry(path):
    """Read a bounded, owner-private token registry, including during legacy migration."""
    payload = read_private(path, TOKEN_REGISTRY_MAX, what="bearer-token registry")
    if payload is None:
        return {}
    entries = json.loads(payload)
    if not isinstance(entries, dict) or any(
        not re.fullmatch(r"[0-9a-f]{64}", key) or not isinstance(value, dict)
        for key, value in entries.items()
    ):
        raise ValueError("invalid bearer-token registry")
    return entries


def save(root, registry):
    write(root / "devices.json", json.dumps(registry))


def device_id(key):
    if not ID.fullmatch(key) or key in ("muted", "unassigned"):
        raise ValueError("invalid device id")
    return key


def register(root, key, name, platform, form, transport, *, local_checkout=None):
    """Caller holds the store lock."""
    device_id(key)
    if not isinstance(name, str) or not name.strip() or form not in ("laptop", "desktop", "server", "phone", "tablet"):
        raise ValueError("invalid device name or form")
    registry = records(root)
    item = next((d for d in registry if d["id"] == key), None)
    if item is None:
        item = dict(id=key, aliases=[], created=iso(time.time()), last_seen=None)
        registry.append(item)
    elif item["transport"] != transport:
        raise ValueError("device id already in use")
    item.update(platform=platform, form=form, transport=transport)
    if local_checkout is not None:
        item["local_checkout"] = local_checkout
    if not item.get("renamed"):
        item["name"] = name
    if transport == "ssh":
        (root / "seen" / key).touch()
        item["last_seen"] = iso(time.time())
    save(root, registry)
    pointer = root / ("muted" if (root / "muted").exists() else "speaker")
    if not pointer.exists() or pointer.read_text().strip() == "unassigned":
        write(pointer, key)


def edit(root, action, key, value=""):
    """Caller holds the store lock."""
    registry = records(root)
    item = next((d for d in registry if d["id"] == key), None)
    if not item:
        raise ValueError("unknown device")
    if action == "forget":
        entries = token_registry(root / "tokens.json")
        write(root / "tokens.json", json.dumps({k: v for k, v in entries.items() if v.get("device") != key}))
        registry.remove(item)
        pointer = root / ("muted" if (root / "muted").exists() else "speaker")
        if pointer.read_text().strip() == key:
            write(pointer, registry[0]["id"] if registry else "unassigned")
        for directory in ("seen", "clients"):
            (root / directory / device_id(key)).unlink(missing_ok=True)
        (root / "catalogs" / (device_id(key) + ".json")).unlink(missing_ok=True)
    elif not isinstance(value, str) or not value.strip():
        raise ValueError("expected nonempty device name or alias")
    elif action == "rename":
        item.update(name=value.strip(), renamed=True)
    elif value.startswith("-"):
        item["aliases"] = [a for a in item["aliases"] if a != value[1:]]
    elif value not in item["aliases"]:
        item["aliases"].append(value)
    save(root, registry)


def require_private_windows_root(root):
    from windows_acl import check_tree

    if problem := check_tree(root):
        raise ValueError(f"Windows hub directory is not private: {problem}")


def initialize(root):
    if root.is_symlink():
        raise ValueError("hub directory must not be a symlink")
    with locked(root):
        created = ("seen", "clients", "audio", "render")
        for sub in created:
            path = root / sub
            if path.is_symlink():
                raise ValueError("hub storage directory must not be a symlink")
            make_directory(path)
        if os.name == "posix":
            def private(path):
                if stat.S_IMODE(path.stat().st_mode) != 0o700:
                    path.chmod(0o700)

            private(root)
            for sub in (*created, "catalogs", "replies", "thread-registry", "rich", "relay-ready",
                        "relay-completions"):
                path = root / sub
                if path.is_symlink():
                    raise ValueError("hub storage directory must not be a symlink")
                for directory, _, _ in os.walk(path):
                    private(Path(directory))
        registry = records(root)
        original = json.dumps(registry)
        try:
            entries = token_registry(root / "tokens.json")
        except (OSError, ValueError, RecursionError):
            entries = {}
        migrated = False
        for entry in entries.values():
            if "device" not in entry:
                entry["device"] = "phone"
                migrated = True
            key = entry["device"]
            if (isinstance(key, str) and ID.fullmatch(key) and (key == "phone" or "form" in entry)
                    and not any(d["id"] == key for d in registry)):
                registry.append(dict(id=device_id(key), name=entry.get("name") or key, platform="ios",
                                     form=entry.get("form", "phone"), created=entry.get("created", iso(time.time()))))
        for d in registry:
            app = d.get("platform") in ("ios", "android")
            d.setdefault("form", "phone" if app else "laptop" if d["id"] in ("mac", "laptop") else "desktop")
            d.setdefault("transport", "app" if app else "ssh")
            d.setdefault("aliases", [])
            d.setdefault("created", iso(time.time()))
            d.setdefault("last_seen", None)
        if original != json.dumps(registry) or not (root / "devices.json").exists():
            save(root, registry)
        if migrated:
            updated = json.dumps(entries)
            if len(updated.encode()) <= TOKEN_REGISTRY_MAX:
                write(root / "tokens.json", updated)
        if not (root / "speaker").exists():
            owner = registry[0]["id"] if registry else "unassigned"
            write(root / "speaker", "muted" if (root / "muted").exists() else owner)
        os.close(os.open(root / "events.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600))


def client_poll(root, device):
    if ID.fullmatch(device):
        with locked(root):
            registry = records(root)
            item = next((d for d in registry if d["id"] == device), None)
            if item:
                stamp = root / "clients" / device
                if not stamp.exists() or time.time() - stamp.stat().st_mtime >= 1:
                    stamp.touch()
                    item["last_seen"] = iso(stamp.stat().st_mtime)
                    save(root, registry)


def state(root, connected=()):
    with locked(root):
        registry = records(root)
        current = inspect(root, connected, registry)
        dirty = False
        for entry, visible in zip(registry, current["devices"]):
            if entry.get("last_seen") != visible["last_seen"]:
                entry["last_seen"] = visible["last_seen"]
                dirty = True
        if dirty:
            save(root, registry)
        return current


def follower_bound(root, device):
    """Whether an ssh device's relay can take replies: None for other transports or an older hub."""
    followers = root / "bound-followers-v1"
    if device.get("transport") != "ssh" or not followers.is_dir():
        return None
    try:
        info = (followers / device_id(device["id"])).stat()
    except (OSError, ValueError):
        return False
    return stat.S_ISREG(info.st_mode) and -1 <= time.time() - info.st_mtime < BOUND_FRESH_S


def inspect(root, connected=(), registry=None):
    muted = (root / "muted").exists()
    speaker = (root / ("muted" if muted else "speaker")).read_text().strip()
    devices = []
    for device in records(root) if registry is None else registry:
        key = device["id"]
        if not ID.fullmatch(key):
            raise ValueError("invalid registered device")
        # The headless renderer or an older relay may refresh seen/phone on the hub.
        local = device["transport"] == "local"
        sources = ("local-seen",) if local else ("clients",) if device["transport"] == "app" else ("clients", "seen")
        seen = None
        for source in sources:
            try:
                path = root / source / key
                info = path.lstat() if local else path.stat()
                if not local or stat.S_ISREG(info.st_mode):
                    seen = max(seen or info.st_mtime, info.st_mtime)
            except FileNotFoundError:
                pass
        online = time.time() - seen < 90 if seen else None
        if local:
            online = seen is not None and -1 <= time.time() - seen < LOCAL_SPEAKER_FRESH_S
        elif key in connected:
            online = True
        elif device["transport"] == "app":
            online = bool(online)
        devices.append(dict(id=key, name=device["name"], platform=device["platform"],
                            form=device["form"], transport=device["transport"], online=online, last_seen=iso(seen) if seen else None,
                            bound=follower_bound(root, device)))
    return dict(speaker=speaker, muted=muted, devices=devices)



@contextmanager
def open_event_append(path):
    with open(path, "a+b", buffering=0, opener=lambda name, flags: os.open(name, flags, 0o600)) as stream:
        if native_windows_hub_path(path):
            from windows_acl import check_open_file

            if not check_open_file(path, stream):
                raise PermissionError("Unsafe Windows event spool ACL")
        yield stream


def write_event_record(stream, record):
    """Append one LF-terminated JSON record while its caller holds the spool lock."""
    if not record.endswith(b"\n"):
        raise ValueError("Event record requires a final LF")
    if stream.seek(0, os.SEEK_END):
        stream.seek(-1, os.SEEK_END)
        if stream.read(1) != b"\n":
            # Invalidate the old fragment before ending its line. A follower
            # may already hold valid JSON that was missing only its LF.
            record = b"!\n" + record
    if stream.write(record) != len(record):
        raise OSError("Incomplete event append")


def append_event(root, event, *, already_locked=False):
    record = (json.dumps(dict(event, _spooled_at=time.time())) + "\n").encode()
    if already_locked:
        append_event_record(root, record)
    else:
        with locked(root):
            append_event_record(root, record)


def append_event_record(root, record):
    """Append a serialized record while the caller holds the spool lock."""
    with open_event_append(root / "events.jsonl") as stream:
        write_event_record(stream, record)


def test_event(root, *, already_locked=False):
    append_event(root, dict(hook_event_name="Stop", last_assistant_message="Voice is here.",
                            session_id="hearwire-" + uuid.uuid4().hex, _title=""), already_locked=already_locked)


def invalidate_pending_voice(root):
    if (root / "rich" / "cards.sqlite").exists():
        write(root / ".voice-generation", uuid.uuid4().hex)


def change(root, action, value=None):
    """A switch returns the new speaker's bound flag (see inspect)."""
    with locked(root):
        saved, speaker = root / "muted", root / "speaker"
        if action == "switch":
            devices = json.loads((root / "devices.json").read_text(encoding="utf8"))
            if value not in [d["id"] for d in devices] or not ID.fullmatch(value):
                raise ValueError("unknown speaker")
            write(saved if saved.exists() else speaker, value + "\n")
            bound = follower_bound(root, next(d for d in devices if d["id"] == value))
            # An old relay still plays this raw line while real replies are refused.
            if not saved.exists() and bound is not False:
                test_event(root, already_locked=True)
            return bound
        elif action == "mute":
            if not saved.exists():
                invalidate_pending_voice(root)
                write(saved, speaker.read_text())
            write(speaker, "muted\n")
        elif action == "unmute" and saved.exists():
            write(speaker, saved.read_text())
            saved.unlink()


def _session(raw):
    """One sessions.jsonl line, cleaned, or None."""
    try:
        return _clean_session(json.loads(raw))
    except (ValueError, RecursionError):
        return None


def _clean_session(s):
    if not (isinstance(s, dict) and isinstance(s.get("origin"), str) and ID.fullmatch(s["origin"])
            and isinstance(s.get("thread"), str) and THREAD.fullmatch(s["thread"])
            and type(s.get("at")) in (int, float) and 0 < s["at"] < 253402300799):
        return None
    clean = dict(origin=s["origin"], thread=s["thread"], at=float(s["at"]),
                 t3=s.get("t3") is True and not s["thread"].startswith("local:"))
    for key in ("agent", "title", "nick", "project"):
        if isinstance(s.get(key), str):
            clean[key] = s[key][:120]
    if isinstance(s.get("transcript"), str) and 0 < len(s["transcript"]) <= 500:
        clean["transcript"] = s["transcript"]       # a path on the session's own machine (thread reads)
    if s.get("finished") is True or isinstance(s.get("last"), str) and s["last"]:
        clean["finished"] = True
    if isinstance(s.get("tmux"), str) and PANE.fullmatch(s["tmux"]):
        clean["tmux"] = s["tmux"]
    if s.get("subagent") is True:
        clean["subagent"] = True
    for pkey in ("parent_thread", "parentThreadId"):
        if isinstance(s.get(pkey), str) and THREAD.fullmatch(s[pkey]):
            clean[pkey] = s[pkey]
    return clean


def _session_rows(path, now, written=None):
    """Deduplicate the live sessions, including a quiet thread early in a busy log."""
    latest = {}
    dirty = False
    try:
        f = path.open("rb")
    except FileNotFoundError:
        return latest, False
    with f:
        while raw := f.readline(64 * 1024):
            if not raw.endswith(b"\n") and len(raw) == 64 * 1024:
                while raw and not raw.endswith(b"\n"):
                    raw = f.readline(64 * 1024)
                dirty = True
                continue
            try:
                original = json.loads(raw)
            except (ValueError, RecursionError):
                dirty = True
                continue
            row = _clean_session(original)
            if row is not None and written is not None:
                origin = row["origin"]
                written[origin] = written.get(origin, 0) + len(raw)
            if row is None or not now - SESSION_TTL_S <= row["at"] <= now + 300:
                dirty = True
                continue
            key = row["origin"], row["thread"]
            dirty |= key in latest or row != original
            if key not in latest or latest[key]["at"] <= row["at"]:
                latest[key] = row
    return latest, dirty


def compact_sessions(root):
    with locked(root):
        return _compact_sessions(root / "sessions.jsonl", root / "sessions.compacting", time.time())


def _compact_sessions(path, batch, now, *, origin=None, incoming=0):
    # Caller holds the spool lock. Legacy writers still append to sessions.jsonl
    # while we process the detached batch.
    if batch.exists():
        _restore_sessions(path, batch, now)
    written = {}
    latest, dirty = _session_rows(path, now, written)
    if origin is None:
        trim = dirty or any(size > SESSIONS_MAX for size in written.values())
    else:
        trim = written.get(origin, 0) + incoming > 2 * SESSIONS_MAX
    if trim:
        try:
            path.rename(batch)
        except PermissionError:
            if origin is None:
                return latest  # a Windows legacy writer may still hold the file
            raise
        _restore_sessions(path, batch, now)
        latest, _ = _session_rows(path, now)
    return latest


def append_relay_session(path, batch, row):
    """Caller holds the spool lock. Bound each peer's writes between compactions."""
    line = _session_line(row)
    if len(line) > SESSIONS_MAX:
        return
    if batch.exists() or path.exists() and path.stat().st_size + len(line) > 2 * SESSIONS_MAX:
        _compact_sessions(path, batch, row["at"], origin=row["origin"], incoming=len(line))
    with open_event_append(path) as out:
        write_event_record(out, line)


def schedule_session_compaction(root, spawn):
    """Standalone hooks schedule maintenance without waiting for the spool lock."""
    root = Path(root)
    stamp = root / ".sessions-sweep"
    try:
        age = time.time() - stamp.stat().st_mtime
    except FileNotFoundError:
        age = STANDALONE_SWEEP_S
    if -30 <= age < STANDALONE_SWEEP_S:
        if age < 10 or (root / "sessions.jsonl").stat().st_size <= SESSIONS_MAX:
            return
    stamp.touch(mode=0o600)
    spawn([sys.executable, __file__, str(root), "compact-sessions"])


def _session_line(row):
    return (json.dumps(row) + "\n").encode()


def _restore_sessions(path, batch, now):
    rows, _ = _session_rows(batch, now)
    retained = {}
    with open_event_append(path) as out:
        for row in sorted(rows.values(), key=lambda row: -row["at"]):
            line = _session_line(row)
            origin = row["origin"]
            total = retained.get(origin, 0) + len(line)
            if total <= SESSIONS_MAX:
                write_event_record(out, line)
                retained[origin] = total
    batch.unlink()


def sessions(root):
    """Latest live record per (machine, thread), newest first."""
    latest = compact_sessions(root)
    registry = {d["id"]: d for d in records(root)}
    present = {d["id"]: d for d in inspect(root, (), list(registry.values()))["devices"]}
    return [dict(s, origin_name=registry.get(s["origin"], {}).get("name") or s["origin"],
                 aliases=registry.get(s["origin"], {}).get("aliases", []),
                 online=present.get(s["origin"], {}).get("online"))
            for s in sorted(latest.values(), key=lambda s: -s["at"])]


def _append(path, value, cap, *, before_append=None):
    try:
        if path.stat().st_size > cap:
            keep = path.read_bytes()[-(cap // 2):] if path.name == "talkback.jsonl" else b""
            write(path, keep[keep.find(b"\n") + 1:].decode("utf8", "replace") if keep else "")
    except FileNotFoundError:
        pass
    with open_event_append(path) as stream:
        encoded = (json.dumps(value, ensure_ascii=False) + "\n").encode("utf8")
        if before_append is not None:
            before_append()
        write_event_record(stream, encoded)


COMMANDS = ("read", "summary", "start", "t3_start", "agent_setup", "inbox_manage", "t3_remote", "privacy_purge",
            "thread_access", "thread_text")
TELL_FAILURES = ("tell_unconfirmed", "access_unavailable", "thread_runtime", "write_refused")


def summary_mode(mode):
    return "cloud" if mode == "claude" else mode


def legacy_summary_reply(root, origin, reply):
    """Acknowledge a pending summary request over legacy SSH before enabling it."""
    key = reply["id"]
    if not ID.fullmatch(origin) or not GROUP_ID.fullmatch(key):
        raise ValueError("invalid summary reply")
    with locked(root):
        with (root / "inbox.jsonl").open(encoding="utf8") as stream:
            request = next((entry for line in stream if line.strip()
                            if (entry := json.loads(line)).get("id") == key), None)
        now = time.time()
        if (not request or request.get("to") != origin or request.get("kind") != "summary"
                or not 0 <= now - request["at"] < READ_WAIT_S
                or request.get("expires_at", now + 1) <= now):
            raise ValueError("summary request is no longer pending")
        data = reply["data"]
        mode = summary_mode(request.get("mode"))
        if data != dict(mode=mode, model=request.get("model") if mode == "local" else None):
            raise ValueError("summary reply does not match the request")
        destination = root / "replies" / (key + ".json")
        if destination.exists():
            raise ValueError("duplicate summary reply")
        write(destination, json.dumps(reply))


def read(root, record, wait=None, kind="read"):
    """Send one command to a machine (read a thread, set its summary, start a thread) and wait
    for its reply file."""
    if kind == "start" and record.get("instance") != "local":
        # Old receivers must never fall back to CLI Start, which launches with full access.
        if record.get("t3_capable") is not True:
            return dict(status="failed", detail="t3_start_unsupported")
        kind = "t3_start"
    if kind not in COMMANDS or not (isinstance(record.get("to"), str) and ID.fullmatch(record["to"])
                                    and GROUP_ID.fullmatch(str(record.get("id", "")))):
        raise ValueError("invalid machine command")
    if kind == "read" and not (isinstance(record.get("thread"), str)
                               and (NATIVE_THREAD.fullmatch(record["thread"]) if record.get("t3") is True
                                    else THREAD.fullmatch(record["thread"]))
                               and isinstance(record.get("transcript", ""), str)
                               and len(record.get("transcript", "")) <= 500):
        raise ValueError("invalid thread read")
    start_key = None
    if kind == "t3_start":
        intent = [record.get(key) for key in ("to", "project", "instance", "model", "message",
                                              "runtimeMode", "options", "workspace")]
        start_key = hashlib.sha256(json.dumps(intent, sort_keys=True).encode()).hexdigest()
        if wait is None:
            wait = START_WAIT_S
        window = min(START_WAIT_S, wait) if wait > 0 else START_WAIT_S
        # The intent hash only guards unresolved starts during the retry hold.
        # Receipt-backed launches carry their attempt ID. Legacy launches use
        # the relay record ID as before.
        record = dict(record, expires_at=record["at"] + window)
    replies = root / "replies"
    make_directory(replies)
    for old in replies.iterdir():
        try:
            if old.stat().st_mtime < time.time() - 300:
                old.unlink()
        except FileNotFoundError:
            pass
    ledger = root / "t3-start-attempts.json"
    with locked(root):
        if start_key:
            now = time.time()
            attempts = {k: v for k, v in records(root, ledger.name, {}).items() if v > now}
            if start_key in attempts or len(attempts) >= 2048:
                return dict(status="failed", detail="t3_start_pending")
            attempts[start_key] = now + START_RETRY_HOLD_S
            write(ledger, json.dumps(attempts))
        _append(root / "inbox.jsonl", dict(record, kind=kind), INBOX_MAX)
    answer = replies / (record["id"] + ".json")
    deadline = (record["expires_at"] if start_key and wait > 0
                else time.time() + (READ_WAIT_S if wait is None else wait))
    while wait != 0:
        try:
            data = json.loads(answer.read_text(encoding="utf8"))
        except (FileNotFoundError, ValueError):
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            time.sleep(min(.15, remaining))
            continue
        answer.unlink(missing_ok=True)
        if start_key and (data.get("status") in ("ok", "expired")
                          or data.get("status") == "failed" and data.get("detail") != START_UNCERTAIN):
            with locked(root):
                attempts = records(root, ledger.name, {})
                attempts.pop(start_key, None)
                write(ledger, json.dumps(attempts))
        return data
    return dict(id=record["id"], kind="reply", status="queued", detail="")


def talk(root, action, payload="", *, before_append=None):
    """Talk-back primitives on the main: sessions, send (inbox + wait for the receiver's result),
    result (a receiver's report) and log (a delivery that never needed the inbox)."""
    if action == "sessions":
        return sessions(root)
    record = json.loads(payload)
    if not isinstance(record, dict) or not GROUP_ID.fullmatch(str(record.get("id", ""))):
        raise ValueError("invalid talk-back record")
    audit = root / "talkback.jsonl"
    if action in ("result", "log"):
        for key in ("detail", "text"):
            if isinstance(record.get(key), str):
                record[key] = record[key][:4000]
        with locked(root):
            _append(audit, dict(record, kind=action, logged=time.time()), TALK_LOG_MAX,
                    before_append=before_append)
        return {"ok": True}
    if action == "read":
        return read(root, record)
    if action != "send":
        raise ValueError("unknown talk-back action")
    if not (isinstance(record.get("to"), str) and ID.fullmatch(record["to"])
            and isinstance(record.get("thread"), str) and THREAD.fullmatch(record["thread"])
            and isinstance(record.get("text"), str) and 0 < len(record["text"]) <= 4000
            and (not record.get("tmux") or PANE.fullmatch(str(record["tmux"])))):
        raise ValueError("invalid talk-back message")
    with locked(root):
        _append(audit, dict(record, kind="sent", logged=time.time()), TALK_LOG_MAX)
        start = audit.stat().st_size
        _append(root / "inbox.jsonl", record, INBOX_MAX)
    deadline = time.time() + SEND_WAIT_S
    while time.time() < deadline:
        time.sleep(.25)
        try:
            with audit.open("rb") as f:
                f.seek(start if audit.stat().st_size >= start else 0)
                lines = f.read().splitlines()
        except FileNotFoundError:
            continue
        for raw in lines:
            try:
                item = json.loads(raw)
            except ValueError:
                continue
            if isinstance(item, dict) and item.get("kind") == "result" and item.get("id") == record["id"]:
                result = dict(id=record["id"], status=item.get("status"), detail=item.get("detail", ""))
                if (record.get("deliveryFacts") is True and record.get("t3") is True
                        and result["status"] == "failed" and item.get("code") in TELL_FAILURES):
                    result["code"] = item["code"]
                return result
    # Only the hub inbox write is known here. Keep the legacy status on the wire
    # and let unanswered signal an unknown outcome, even if an older broker dropped the result.
    return dict(id=record["id"], status="queued", detail="", unanswered=True)


def control(root, action, words, messages=None):
    display = (messages or {}).get
    initialize(root)
    if action in ("sessions", "send", "result", "log", "read"):
        print(json.dumps(talk(root, action, words)))
        return 0
    registry = json.loads((root / "devices.json").read_text(encoding="utf8"))
    if action == "retire":
        with locked(root):
            if any(d["id"] == words and d["transport"] == "ssh" for d in records(root)):
                edit(root, "forget", words)
        return 0
    if action in ("rename", "alias", "forget", "register"):
        with locked(root):
            if action == "register":
                register(root, *json.loads(words), "ssh")
            else:
                edit(root, action, *json.loads(words))
        return 0
    if action in ("switch", "here"):
        query = " ".join(w for w in words.casefold().split() if w not in ("my", "the"))

        def matches(device):
            if action == "here":
                return device["id"] == words
            terms = [device["id"], device["name"], *device.get("aliases", [])]
            return bool(query) and any(query in term.casefold() or
                                       all(w in query.split() for w in term.casefold().split())
                                       for term in terms)

        # A form word ("laptop") only picks a device when no id, name or alias matches.
        choices = [device for device in registry if matches(device)]
        if not choices and action == "switch":
            choices = [device for device in registry if device["form"] == query]
        if len(choices) != 1:
            print(display("devices_choose", "Choose an available speaker:") + " " + ", ".join(
                d["name"] + " (" + d["id"] + ")" for d in registry))
            return 2
        if change(root, "switch", choices[0]["id"]) is False:
            print(display("devices_switch_unbound", "{name}'s relay is out of date or disconnected; replies from "
                          "other machines can't reach it until it reconnects.").replace("{name}", choices[0]["name"]))
    elif action in ("mute", "unmute"):
        change(root, action)
    current = state(root)
    muted = display("devices_muted", "muted") if current["muted"] else display("devices_unmuted", "unmuted")
    line = [display("devices_speaker", "Speaker:"), current["speaker"], f"({muted})"]
    if any(d["id"] == current["speaker"] and d["bound"] is False for d in current["devices"]):
        line.append(display("devices_speaker_unbound",
                            "(warning: relay out of date or disconnected, can't receive replies)"))
    print(*line)
    by_id = {d["id"]: d for d in registry}
    for d in current["devices"]:
        entry = by_id.get(d["id"], {})
        status = {True: "online", False: "offline", None: "unknown"}[d["online"]]
        label = display("devices_" + status, status)
        if d["online"] and d["bound"] is False:
            label = display("devices_relay_outdated", "online, relay out of date or disconnected (can't receive replies)")
        print(d["id"], d["name"], label, ", ".join(entry.get("aliases", [])))
    return 0


if __name__ == "__main__":
    if hasattr(os, "umask"):
        os.umask(0o077)
    root = Path.home() / sys.argv[1]
    if sys.argv[2] == "inspect":
        print(json.dumps(inspect(root)))
    elif sys.argv[2] == "compact-sessions":
        compact_sessions(root)
    elif sys.argv[2] == "relay-summary":
        legacy_summary_reply(root, *json.loads(sys.argv[3]))
    else:
        sys.exit(control(root, sys.argv[2], sys.argv[3], json.loads(sys.argv[4]) if len(sys.argv) > 4 else None))
