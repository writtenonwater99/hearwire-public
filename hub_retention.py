"""Retention for the hub daemon's live delivery and rendering files."""
from functools import lru_cache
import os
import re
import shutil
import sqlite3
import stat
import time
import uuid

import hub_store as store


EVENT_MAX_BYTES = 256 * 1024
EVENT_GRACE_S = 10
TEMP_TTL_S = 120
RENDER_JOB = re.compile(r"[0-9]+-[a-f0-9]{32}\.(?:json|done|p[0-9]+)")


def open_tail(path):
    """Keep following a retired inode while the producer replaces its name."""
    if os.name != "nt":
        return path.open("rb")
    import _winapi
    import msvcrt
    share_read_write_delete = 7
    handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, share_read_write_delete,
                                0, _winapi.OPEN_EXISTING, 0, 0)
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except Exception:
        _winapi.CloseHandle(handle)
        raise
    return os.fdopen(fd, "rb")


@lru_cache(maxsize=64)
def first_observed(path, inode):
    return time.monotonic()


def prune_events(root, now):
    import managed_voice
    path = root / "events.jsonl"
    with managed_voice.rotation_guard(root) as db, store.locked(root):
        for retired in root.glob(".events-retired-*"):
            retired.unlink(missing_ok=True)
        info = path.stat()
        if not info.st_size:
            return
        if (info.st_size <= EVENT_MAX_BYTES and now - info.st_mtime < EVENT_GRACE_S
                and time.monotonic() - first_observed(path, info.st_ino) < EVENT_GRACE_S):
            return
        try:
            managed_voice.before_rotation(db, path, now)
        except (OSError, sqlite3.Error):
            pass  # Preserve retention. A lost inode never causes an uncertain append to replay.
        rotate_events(path)


def rotate_events(path):
    if os.name != "nt":
        store.write(path, "")
        return
    # Windows MoveFileEx cannot replace an opened destination even with
    # FILE_SHARE_DELETE. Rename it away, then create only if no legacy
    # appender has already created the successor during the handoff.
    retired = path.with_name(".events-retired-" + uuid.uuid4().hex)
    path.rename(retired)
    try:
        with path.open("ab"):
            pass
    finally:
        retired.unlink(missing_ok=True)


def linked(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0)
                                             & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def prune_files(directory, now, ttl, startup):
    if not directory.exists() or linked(directory.lstat()):
        return
    for path in directory.iterdir():
        try:
            info = path.lstat()
            if not startup and now - info.st_mtime < ttl:
                continue
            if linked(info):
                continue
            name = path.name
            if stat.S_ISDIR(info.st_mode):
                if directory.name == "render" and name.startswith("phone-"):
                    shutil.rmtree(path)
            elif stat.S_ISREG(info.st_mode):
                if (directory.name == "render" and (name.startswith("utterance-") or RENDER_JOB.fullmatch(name)
                                                     or name.startswith("tmp"))
                        or directory.name == "replies" and (name.endswith(".json") or name.startswith("tmp"))
                        or directory.name == "audio" and name.endswith(".m4a")):
                    path.unlink()
        except (FileNotFoundError, PermissionError):
            # A concurrent renderer/reader finished, or Windows still holds it open.
            continue


def sweep(root, startup=False):
    now = time.time()
    try:
        prune_events(root, now)
    except PermissionError:
        # Older Windows clients may temporarily open the spool without share-delete.
        pass
    try:
        store.compact_sessions(root)
    except PermissionError:
        pass
    prune_files(root / "render", now, TEMP_TTL_S, startup)
    prune_files(root / "replies", now, TEMP_TTL_S, startup)
    prune_files(root / "audio", now, store.AUDIO_TTL_S, False)
