"""A stable sidecar inode lets both installers lock the same settings across replacements."""
from contextlib import ExitStack, contextmanager
import errno
import os
from install_paths import Problem, lock_file


@contextmanager
def settings_lock(path):
    sidecar = path.with_name(path.name + ".hearwire.lock")
    with ExitStack() as stack:
        try:
            fd = stack.enter_context(lock_file(sidecar))
        except Problem as exc:
            raise OSError(errno.EINVAL, str(exc)) from exc
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise FileExistsError("Another Hearwire settings edit is in progress.") from exc
            raise
        yield
