"""Private atomic writes and bounded per-session preferences for the speech hook."""
from contextlib import contextmanager
from itertools import count
import os
from pathlib import Path
import stat
import tempfile
import time
import uuid

METADATA_LIMIT = 2048
METADATA_AGE = 180 * 86400
APPROVAL_NOTICES = "approval-notices"
NOTICE_MAX_AGE = 120
NOTICE_SWEEP_INTERVAL = 30
_queue_sequence = count()


def queue_name(stamp):
    """Preserve timestamp ordering and keep same-process ties in enqueue order."""
    return f"{stamp}-{os.getpid()}-{next(_queue_sequence):020d}-{uuid.uuid4().hex}"


@contextmanager
def atomic_writer(path, mode="w", *, mtime=None):
    options = {} if "b" in mode else {"encoding": "utf-8"}
    out = tempfile.NamedTemporaryFile(mode, suffix=".tmp", dir=os.path.dirname(path),
                                      delete=False, **options)
    tmp = Path(out.name)
    try:
        with out:
            yield out
        if mtime is not None:
            os.utime(tmp, (mtime, mtime))
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def active_metadata(path):
    """Refresh entries still in use, allowing inactive sessions to expire."""
    try:
        age = time.time() - os.stat(path, follow_symlinks=False).st_mtime
        if age > METADATA_AGE:
            os.unlink(path)
            return False
        if age > 86400:
            if os.name == "nt" and os.utime not in os.supports_follow_symlinks:
                from windows_acl import touch_nofollow
                touch_nofollow(path)
            else:
                os.utime(path, follow_symlinks=False)
        return True
    except OSError:
        return False


def maintain_metadata(state, directories, *, marker_name="metadata-sweep", interval=86400,
                      age=None, limit=None):
    marker = Path(state) / marker_name
    try:
        if marker.exists() and time.time() - marker.stat().st_mtime < interval:
            return
        for directory in directories:
            if os.path.isdir(directory):
                prune_metadata(directory, age=age, limit=limit)
        if any(os.path.isdir(directory) for directory in directories):
            marker.touch()
    except OSError:
        pass


def sweep_approval_notices():
    # POSIX notice workers receive an unnamed file, so a crash leaves no path.
    if os.name != "nt":
        return
    state = Path.home() / ".hearwire"
    directory = state / APPROVAL_NOTICES
    marker = directory / ".sweep"
    now = time.time()
    try:
        for path in (directory, state):
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return
        try:
            info = marker.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
                    info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                return
            if now - info.st_mtime < NOTICE_SWEEP_INTERVAL:
                return
        except FileNotFoundError:
            pass
        from windows_acl import check_path

        if not check_path(directory):
            return
        with os.scandir(directory) as entries:
            for entry in entries:
                if len(entry.name) != 32 or any(c not in "0123456789abcdef" for c in entry.name):
                    continue
                try:
                    # Windows DirEntry.stat does not fill in the link count.
                    info = os.lstat(entry.path)
                    if (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and
                            not info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT and
                            now - info.st_mtime >= NOTICE_MAX_AGE):
                        os.unlink(entry.path)
                except OSError:
                    continue  # A worker may already have removed it or still hold it open.
        with atomic_writer(marker, "wb"):
            pass
    except OSError:
        pass


def prune_metadata(directory, *, age=None, limit=None, now=None):
    cutoff = (time.time() if now is None else now) - (METADATA_AGE if age is None else age)
    limit = METADATA_LIMIT if limit is None else limit
    rows = []
    with os.scandir(directory) as entries:
        for entry in entries:
            try:
                if entry.is_file(follow_symlinks=False):
                    rows.append((entry.stat(follow_symlinks=False).st_mtime, entry.path))
            except FileNotFoundError:
                continue
    for index, (when, path) in enumerate(sorted(rows, reverse=True)):
        if index >= limit or when < cutoff:
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
