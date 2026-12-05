"""Keep jobs the speaker cannot consume in private local storage."""
import os
from pathlib import Path
import stat
import tempfile


def directory(spool, *, create=False):
    path = Path(spool) / "quarantine"
    if os.name == "nt":
        from windows_acl import check_path, create_private_directory

        if create:
            try:
                create_private_directory(path, owner_only=True)
            except FileExistsError:
                pass
        info = path.lstat()
        private = check_path(path)
    else:
        if create:
            path.mkdir(mode=0o700, exist_ok=True)
        info = path.lstat()
        private = info.st_uid == os.getuid() and not info.st_mode & 0o077
    if (not stat.S_ISDIR(info.st_mode) or not private or
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("spool quarantine is not a private directory")
    return path


def move(spool, name):
    """Record the incident even when the source cannot be moved."""
    try:
        incident = Path(tempfile.mkdtemp(prefix="job-", dir=directory(spool, create=True)))
        os.rename(Path(spool) / name, incident / name)
        return True
    except (OSError, ValueError):
        return False


def problem(spool):
    spool = Path(spool)
    try:
        path = directory(spool)
        if any(item.name.startswith("job-") for item in path.iterdir()):
            return f"Review {path} and the speaker log for quarantined or skipped jobs."
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        return f"Check permissions on {spool / 'quarantine'} and read the speaker log."
    # A read-only spool can prevent even the incident directory from being created.
    log = spool.parent / "hearwire-speaker.log"
    try:
        info = log.lstat()
        if (stat.S_ISREG(info.st_mode) and
                not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            with log.open("rb") as stream:
                stream.seek(max(0, info.st_size - 65_536))
                current_run = stream.read(65_536).rsplit(b" run: pid=", 1)[-1]
            if b" spool: skipped for this run " in current_run:
                return "The speaker skipped a spool job it could not quarantine. Read the speaker log."
            if b" spool: ignored non-regular entry " in current_run:
                return "The speaker ignored a non-regular spool entry. Read the speaker log."
            if b" spool: ignored inaccessible entry " in current_run:
                return "The speaker could not inspect a spool entry. Read the speaker log."
    except OSError:
        pass
    return ""
