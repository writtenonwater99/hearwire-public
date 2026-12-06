"""Checked filesystem paths for per-user installation changes."""
from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import stat
import sys
import uuid


class Problem(ValueError):
    """An installation step that needs the user's attention."""


def absolute(path):
    path = Path(os.path.abspath(path))
    # macOS exposes these system-managed aliases, including in TMPDIR.
    if sys.platform == "darwin" and path.parts[1:2] in (("var",), ("tmp",)):
        alias = Path("/") / path.parts[1]
        if alias.is_symlink() and alias.resolve() == Path("/private") / alias.name:
            path = Path("/private") / path.relative_to("/")
    return path


def _info(path, kind, *, dir_fd=None):
    try:
        info = path.lstat() if dir_fd is None else os.stat(path.name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    linked = stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if kind == "link" and stat.S_ISLNK(info.st_mode):
        return info
    if linked:
        raise Problem(f"Inspect the linked path before rerunning Hearwire: {path}")
    if kind == "dir" and stat.S_ISDIR(info.st_mode):
        return info
    if kind == "file" and stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
        return info
    raise Problem(f"Unexpected file type or hard link at {path}. Inspect it before rerunning Hearwire.")


def inspect(path, kind="file"):
    path = absolute(path)
    for parent in reversed(path.parents):
        if _info(parent, "dir") is None:
            return None
    return _info(path, kind)


@contextmanager
def _directory(path, create=False, mode=0o700):
    """Hold a directory descriptor on POSIX, walking each component without following links."""
    path = absolute(path)
    if os.name == "nt":
        from windows_acl import hold_install_directory

        with ExitStack() as stack:
            for folder in (*reversed(path.parents), path):
                if _info(folder, "dir") is None:
                    if not create:
                        raise FileNotFoundError(folder)
                    folder.mkdir(mode=mode, exist_ok=True)
                stack.enter_context(hold_install_directory(folder))
            yield None
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        folder = Path(path.anchor)
        for component in path.parts[1:]:
            folder /= component
            if _info(folder, "dir", dir_fd=fd) is None and create:
                try:
                    os.mkdir(component, mode=mode, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def make_directory(path, *, mode=0o700):
    with _directory(path, create=True, mode=mode):
        pass


def _open(path, flags, parent):
    if os.name == "nt":
        from windows_acl import open_install_file

        return open_install_file(path, flags)
    return os.open(path.name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=parent)


@contextmanager
def read(path):
    path = absolute(path)
    with _directory(path.parent) as parent:
        info = _info(path, "file", dir_fd=parent)
        if info is None:
            raise FileNotFoundError(path)
        fd = _open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0), parent)
        with os.fdopen(fd, "rb") as stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                raise Problem(f"{path} changed while opening it. Inspect it before rerunning Hearwire.")
            yield stream


def read_bytes(path, default=None):
    try:
        with read(path) as stream:
            return stream.read()
    except FileNotFoundError:
        if default is None:
            raise
        return default


@contextmanager
def lock_file(path):
    """Open a checked sidecar read/write, creating it exclusively if absent."""
    path = absolute(path)
    with _directory(path.parent) as parent:
        flags = os.O_RDWR | getattr(os, "O_BINARY", 0)
        while True:
            info = _info(path, "file", dir_fd=parent)
            try:
                fd = _open(path, flags | (0 if info else os.O_CREAT | os.O_EXCL), parent)
                break
            except FileExistsError:
                if info:
                    raise
        with os.fdopen(fd, "r+b") as stream:
            if info and not os.path.samestat(info, os.fstat(fd)):
                raise Problem(f"{path} changed while opening it. Inspect it before rerunning Hearwire.")
            yield fd


def unlink(path, *, kind="file"):
    path = absolute(path)
    try:
        with _directory(path.parent) as parent:
            if _info(path, kind, dir_fd=parent) is not None:
                os.unlink(path if parent is None else path.name, dir_fd=parent)
    except FileNotFoundError:
        pass


@contextmanager
def staged_file(path, *, preserve_mode=True, replace=True):
    """Publish an exclusively created sibling with an atomic rename or exclusive link."""
    path = absolute(path)
    with _directory(path.parent, create=True) as parent:
        before = _info(path, "file", dir_fd=parent)
        if before and not replace:
            raise FileExistsError(path)
        temp = path.with_name(".hearwire-" + uuid.uuid4().hex)
        src, dst = (temp, path) if parent is None else (temp.name, path.name)
        fd = _open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), parent)
        try:
            with os.fdopen(fd, "wb") as output:
                staged = os.fstat(output.fileno())
                yield output
                if before and preserve_mode and parent is not None:
                    os.fchmod(output.fileno(), stat.S_IMODE(before.st_mode))
            # On Windows, recheck parents as well as the destination before renaming.
            after = inspect(path) if parent is None else _info(path, "file", dir_fd=parent)
            if (before is None) != (after is None) or (before and not os.path.samestat(before, after)):
                raise Problem(f"{path} changed during installation. Inspect it before rerunning Hearwire.")
            current = _info(temp, "file", dir_fd=parent)
            if current is None or not os.path.samestat(staged, current):
                raise Problem(f"The temporary file for {path} changed during installation.")
            if before is not None:
                os.replace(src, dst, src_dir_fd=parent, dst_dir_fd=parent)
            else:
                os.link(src, dst, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            try:
                os.unlink(src, dir_fd=parent)
            except FileNotFoundError:
                pass


def atomic(path, data):
    with staged_file(path) as output:
        output.write(data)
