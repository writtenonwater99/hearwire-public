"""Inspect and repair Windows DACLs without following reparse points or needing a venv."""
if __name__ == "__main__":  # run by path from core/: hook/ and desktop/ live at the checkout root
    import sys as _sys
    from os.path import abspath as _abspath, dirname as _dirname
    if _dirname(_dirname(_abspath(__file__))) not in _sys.path:
        _sys.path.insert(1, _dirname(_dirname(_abspath(__file__))))
import argparse
import ctypes
from contextlib import contextmanager
from ctypes import wintypes as w
from functools import lru_cache
import os
from pathlib import Path
import re
import stat
import sys

ADMINISTRATORS = "S-1-5-32-544"
SYSTEM = "S-1-5-18"
OWNER_SECURITY = 1
DACL_SECURITY = 4


if os.name == "nt":
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)


def checked(result):
    if not result:
        raise ctypes.WinError(ctypes.get_last_error())
    return result


@lru_cache(maxsize=1)
def user_sid():
    token = w.HANDLE()
    checked(adv.OpenProcessToken(w.HANDLE(-1), 8, ctypes.byref(token)))
    try:
        size = w.DWORD()
        adv.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
        buf = ctypes.create_string_buffer(size.value)
        checked(adv.GetTokenInformation(token, 1, buf, size, ctypes.byref(size)))
        sid = ctypes.c_void_p.from_buffer(buf)
        out = w.LPWSTR()
        checked(adv.ConvertSidToStringSidW(sid, ctypes.byref(out)))
        try:
            return out.value
        finally:
            kernel.LocalFree(out)
    finally:
        kernel.CloseHandle(token)


def _handle_attributes(handle):
    info = (w.DWORD * 2)()  # FILE_ATTRIBUTE_TAG_INFO
    checked(kernel.GetFileInformationByHandleEx(handle, 9, ctypes.byref(info), ctypes.sizeof(info)))
    if info[0] & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("Reparse point requires separate inspection")
    return info[0]


def _sddl(security, flags):
    out = w.LPWSTR()
    checked(adv.ConvertSecurityDescriptorToStringSecurityDescriptorW(
        security, 1, flags, ctypes.byref(out), None))
    try:
        return out.value
    finally:
        kernel.LocalFree(out)


def _handle_descriptor(handle):
    size = w.DWORD()
    flags = OWNER_SECURITY | DACL_SECURITY
    adv.GetKernelObjectSecurity(handle, flags, None, 0, ctypes.byref(size))
    if not size.value:
        raise ctypes.WinError(ctypes.get_last_error())
    buf = ctypes.create_string_buffer(size.value)
    checked(adv.GetKernelObjectSecurity(handle, flags, buf, size, ctypes.byref(size)))
    return _sddl(buf, flags)


def descriptor(path):
    kernel.CreateFileW.restype = w.HANDLE
    # READ_CONTROL, share read/write/delete, OPEN_EXISTING, BACKUP_SEMANTICS | OPEN_REPARSE_POINT.
    handle = kernel.CreateFileW(str(path), 0x20000, 7, None, 3, 0x02200000, None)
    if handle == w.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        handle = w.HANDLE(handle)
        _handle_attributes(handle)
        return _handle_descriptor(handle)
    finally:
        kernel.CloseHandle(handle)


def check_open_file(path, stream, *, owner_only=False):
    """Check the exact Windows file handle that will supply the contents."""
    import msvcrt

    handle = w.HANDLE(msvcrt.get_osfhandle(stream.fileno()))
    _handle_attributes(handle)
    return private(path, _handle_descriptor(handle), inherited_ok=not owner_only,
                   directory=False, owner_only=owner_only)


def touch_nofollow(path):
    """Update access and modification time on the named entry itself."""
    kernel.CreateFileW.restype = w.HANDLE
    # FILE_WRITE_ATTRIBUTES, share read/write/delete, OPEN_EXISTING, OPEN_REPARSE_POINT.
    handle = kernel.CreateFileW(str(path), 0x100, 7, None, 3, 0x00200000, None)
    if handle == w.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    handle = w.HANDLE(handle)
    try:
        now = w.FILETIME()
        kernel.GetSystemTimeAsFileTime(ctypes.byref(now))
        checked(kernel.SetFileTime(handle, None, ctypes.byref(now), ctypes.byref(now)))
    finally:
        kernel.CloseHandle(handle)


def open_install_file(path, flags):
    """Open a data file without following a reparse point at the final component."""
    import msvcrt

    access = 0xC0000000 if flags & os.O_RDWR else 0x40000000 if flags & os.O_WRONLY else 0x80000000
    kernel.CreateFileW.restype = w.HANDLE
    # SHARE_READ | SHARE_WRITE, CREATE_NEW or OPEN_EXISTING, OPEN_REPARSE_POINT.
    handle = kernel.CreateFileW(str(path), access, 3, None, 1 if flags & os.O_EXCL else 3, 0x00200000, None)
    if handle == w.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        _handle_attributes(w.HANDLE(handle))
        return msvcrt.open_osfhandle(handle, flags & (os.O_RDWR | os.O_WRONLY | os.O_BINARY))
    except BaseException:
        kernel.CloseHandle(w.HANDLE(handle))
        raise


@contextmanager
def hold_install_directory(path):
    """Keep a checked Windows path component from being renamed while it is in use."""
    kernel.CreateFileW.restype = w.HANDLE
    # FILE_READ_ATTRIBUTES, SHARE_READ | SHARE_WRITE, OPEN_EXISTING,
    # BACKUP_SEMANTICS | OPEN_REPARSE_POINT. Omitting SHARE_DELETE pins the name.
    handle = kernel.CreateFileW(str(path), 0x80, 3, None, 3, 0x02200000, None)
    if handle == w.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not _handle_attributes(w.HANDLE(handle)) & stat.FILE_ATTRIBUTE_DIRECTORY:
            raise NotADirectoryError(path)
        yield
    finally:
        kernel.CloseHandle(w.HANDLE(handle))


def regular(path):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"Reparse point requires separate inspection: {path}")
    return info


def expected(path, directory=None, *, owner_only=False):
    flags = "OICI" if (path.is_dir() if directory is None else directory) else ""
    principals = (user_sid(),) if owner_only else (user_sid(), SYSTEM, ADMINISTRATORS)
    return {(sid, "FA", flags) for sid in principals}


@contextmanager
def _security_descriptor(sddl):
    security = ctypes.c_void_p()
    checked(adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, 1, ctypes.byref(security), None))
    try:
        yield security
    finally:
        kernel.LocalFree(security)


@lru_cache(maxsize=1)
def _user_sddl():
    # Windows may render the built-in local administrator as LA instead of its SID.
    with _security_descriptor("O:" + user_sid()) as security:
        return _sddl(security, OWNER_SECURITY)[2:]


@lru_cache(maxsize=1)
def _administrator_enabled():
    sid = ctypes.c_void_p()
    checked(adv.ConvertStringSidToSidW(ADMINISTRATORS, ctypes.byref(sid)))
    try:
        member = w.BOOL()
        checked(adv.CheckTokenMembership(None, sid, ctypes.byref(member)))
        return bool(member.value)
    finally:
        kernel.LocalFree(sid)


def _normalize_sid(value):
    if re.fullmatch(r"S-\d+(?:-\d+)+", value):
        return value
    if value == _user_sddl():
        return user_sid()
    known = {"BA": ADMINISTRATORS, "SY": SYSTEM}
    if value in known or os.name != "nt":
        return known.get(value, value)
    return _expand_alias(value)


@lru_cache(maxsize=128)
def _expand_alias(value):
    # Resolve other well-known or domain-relative aliases using Windows' SDDL
    # decoder. A principal outside the allowlist still fails the ACL policy.
    if not re.fullmatch(r"[A-Z]{2}", value):
        raise ValueError("Invalid Windows SID alias")
    with _security_descriptor("O:" + value) as security:
        sid, defaulted = ctypes.c_void_p(), w.BOOL()
        checked(adv.GetSecurityDescriptorOwner(security, ctypes.byref(sid), ctypes.byref(defaulted)))
        out = w.LPWSTR()
        checked(adv.ConvertSidToStringSidW(sid, ctypes.byref(out)))
        try:
            return out.value
        finally:
            kernel.LocalFree(out)


def _owner(current):
    return _normalize_sid(current.partition("D:")[0].removeprefix("O:"))


def parse_descriptor(current):
    """Return the owner SID, DACL flags and (SID, rights, ACE flags) grants."""
    _, separator, acl = current.partition("D:")
    if not separator:
        raise ValueError("Missing Windows DACL")
    flags = acl.partition("(")[0]
    ace_text = acl[len(flags):]
    grants = re.findall(r"\(A;([^;]*);([^;]+);;;([^;()]+)\)", ace_text)
    if "".join(f"(A;{ace_flags};{rights};;;{sid})" for ace_flags, rights, sid in grants) != ace_text:
        raise ValueError("Unsupported Windows ACL entry")
    return _owner(current), flags, {
        (_normalize_sid(sid), "FA" if rights.lower() == "0x1f01ff" else rights, ace_flags)
        for ace_flags, rights, sid in grants
    }


def private(path, current, inherited_ok=False, *, directory=None, owner_only=False):
    owner = _owner(current)
    if owner != user_sid() and (
        owner_only or owner != ADMINISTRATORS or not _administrator_enabled()
    ):
        raise ValueError(f"Unexpected owner on {path}; inspect ownership before repair.")
    try:
        _, flags, actual = parse_descriptor(current)
    except (OSError, ValueError):
        return False
    if inherited_ok:
        actual = {(sid, rights, ace_flags.replace("ID", "")) for sid, rights, ace_flags in actual}
    required = expected(path, directory, owner_only=True)
    allowed = expected(path, directory, owner_only=owner_only)
    return ("P" in flags or inherited_ok) and required <= actual <= allowed


def check_path(path, *, inherited_ok=False):
    """Check this file or directory itself, without changing anything."""
    if os.name != "nt":
        return False
    try:
        path = Path(path)
        regular(path)
        return private(path, descriptor(path), inherited_ok)
    except (OSError, ValueError):
        return False


@contextmanager
def private_descriptor(path, *, directory=None, owner_only=False):
    grants = expected(path, directory, owner_only=owner_only)
    sddl = "O:" + user_sid() + "D:P" + "".join(f"(A;{flags};{rights};;;{sid})"
                                             for sid, rights, flags in sorted(grants))
    with _security_descriptor(sddl) as security:
        yield security


class SecurityAttributes(ctypes.Structure):
    _fields_ = [("length", w.DWORD), ("descriptor", ctypes.c_void_p), ("inherit", w.BOOL)]


def create_private_directory(path, *, owner_only=False):
    """Create a directory with a private DACL that its children can inherit."""
    with private_descriptor(path, directory=True, owner_only=owner_only) as security:
        attrs = SecurityAttributes(ctypes.sizeof(SecurityAttributes), security, False)
        checked(kernel.CreateDirectoryW(str(path), ctypes.byref(attrs)))


def create_private_file(path, *, owner_only=False):
    """Open a new binary file exclusively; the private DACL exists from creation."""
    import msvcrt

    with private_descriptor(path, directory=False, owner_only=owner_only) as security:
        attrs = SecurityAttributes(ctypes.sizeof(SecurityAttributes), security, False)
        kernel.CreateFileW.restype = w.HANDLE
        handle = kernel.CreateFileW(str(path), 0x40000000, 0, ctypes.byref(attrs), 1, 0x80, None)
        if handle == w.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
        except BaseException:
            kernel.CloseHandle(w.HANDLE(handle))
            raise
    return os.fdopen(fd, "wb")


def set_private(item, security, *, change_owner=False, change_dacl=True):
    # Change this object only. Named security APIs may propagate to linked
    # children before their ownership and link count have been inspected.
    kernel.CreateFileW.restype = w.HANDLE
    access = (0x40000 if change_dacl else 0) | (0x80000 if change_owner else 0)
    handle = kernel.CreateFileW(str(item), access, 3, None, 3, 0x02200000, None)
    if handle == w.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        _handle_attributes(w.HANDLE(handle))
        flags = (0x80000000 | DACL_SECURITY if change_dacl else 0) | (OWNER_SECURITY if change_owner else 0)
        checked(adv.SetKernelObjectSecurity(w.HANDLE(handle), flags, security))
    finally:
        kernel.CloseHandle(w.HANDLE(handle))


def harden_path(path, *, validate_only=False):
    """Replace each DACL, explicitly including existing children with custom permissions."""
    path = Path(path).absolute()
    if ".." in path.parts or path == Path(path.anchor) or path in (Path.home(), *Path.home().parents):
        raise ValueError(f"Refusing to change the ACL of {path}")
    for parent in reversed(path.parents):
        regular(parent)
    pending = [path]
    while pending:
        item = pending.pop()
        info = regular(item)
        current = descriptor(item)
        already_private = private(item, current)
        change_owner = _owner(current) != user_sid()
        if not already_private or change_owner:
            if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
                raise ValueError(f"Shared hard link: {item}. Use a private copy before repair.")
            if not validate_only:
                with private_descriptor(item) as security:
                    # Preserve narrower grants, including owner-only secret DACLs.
                    set_private(item, security, change_owner=change_owner, change_dacl=not already_private)
                repaired = descriptor(item)
                if _owner(repaired) != user_sid() or not private(item, repaired):
                    raise ValueError(f"Could not verify private ACL on {item}")
        if stat.S_ISDIR(info.st_mode):
            pending.extend(item.iterdir())


def check_tree(path):
    """Check a path and its parents without changing anything; return a problem or None."""
    path = Path(path).absolute()
    try:
        for parent in reversed(path.parents):
            regular(parent)
        regular(path)
    except FileNotFoundError:
        return f"{path} does not exist"
    except (OSError, ValueError) as exc:
        return str(exc)
    # Inherited grants are accepted only when they are the same private grants.
    if not check_path(path, inherited_ok=True):
        return f"Other accounts can access or change {path}, or its owner is unexpected"
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--repair", nargs="+", type=Path)
    action.add_argument("--check", nargs="+", type=Path,
                        help="exit with an error naming the first linked or non-private path; change nothing")
    args = parser.parse_args()
    if args.check:
        for path in args.check:
            if problem := check_tree(path):
                raise SystemExit(f"ACL check stopped at {path}: {problem}")
        return
    for path in args.repair:
        try:
            if path.absolute() == Path.home() / ".hearwire":
                for parent in reversed(path.absolute().parents):
                    regular(parent)
                path.mkdir(mode=0o700, exist_ok=True)
            harden_path(path)
        except (OSError, ValueError) as exc:
            quoted = "'" + str(path.absolute()).replace("'", "''") + "'"
            raise SystemExit(
                f"ACL repair stopped at {path}: {exc}\n"
                f"Inspect ownership and permissions in PowerShell: icacls.exe {quoted}\n"
                "Resolve the reported path issue as the installing user, then rerun the same repair command."
            ) from exc


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError) as error:
        sys.exit(str(error))
