"""Keep one previous segment of a best-effort runtime log."""
import os
from pathlib import Path

LOG_CAP = 512 * 1024


def append_log(path, line, cap=LOG_CAP):
    path = Path(path)
    data = (line + "\n").encode("utf-8", errors="replace")
    if len(data) > cap:
        data = data[:cap - 1].decode("utf-8", errors="ignore").encode("utf-8") + b"\n"
    try:
        if path.is_symlink():
            return
        previous = path.with_name(path.name + ".old")
        if not previous.is_symlink() and previous.exists() and previous.stat().st_size > cap:
            previous.unlink()
        if path.exists():
            size = path.stat().st_size
            if size > cap:
                path.unlink()
            elif size + len(data) > cap:
                path.replace(previous)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "ab") as stream:
            stream.write(data)
    except OSError:
        pass
