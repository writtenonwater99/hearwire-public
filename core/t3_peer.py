"""Authenticate the owner process on the connected T3 loopback socket."""

import ctypes
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
import time

import t3_adapter

HOST = "127.0.0.1"
PROC = Path("/proc")
MAC_BUNDLES = ("T3 Code", "T3 Code (Beta)")
VERSION = re.compile(r"[0-9][A-Za-z0-9.+_-]{0,79}")


def protected_path(path):
    """The canonical file and its ancestors must not be writable by another user."""
    uid = os.getuid()
    for item in (path, *path.parents):
        info = item.stat()
        if info.st_uid not in (0, uid):
            return False
        if stat.S_ISDIR(info.st_mode) and info.st_mode & stat.S_ISVTX:
            continue
        # On macOS /Applications is commonly writable by the administrator group.
        admin_directory = (sys.platform == "darwin" and item == Path("/Applications")
                           and info.st_uid == 0 and info.st_gid == 80)
        if info.st_mode & (0o002 if admin_directory else 0o022):
            return False
    return path.is_file()


def managed_version(image):
    home = t3_adapter.t3_home().resolve()
    try:
        parts = image.relative_to(home).parts
    except ValueError:
        return None
    if parts[:1] == ("bin",):
        parts = parts[1:]
        home /= "bin"
    if len(parts) >= 4 and parts[:2] == ("runtime", "versions") and VERSION.fullmatch(parts[2]):
        return home.joinpath(*parts[:3])
    return None


def linux_allowed(image, pid):
    version = managed_version(image)
    if version is None or not protected_path(image):
        return False
    if image == version / "t3":
        return True
    if image not in (version / "node", version / "bin/node"):
        return False
    with (PROC / str(pid) / "cmdline").open("rb") as stream:
        argv = stream.read(16385)
    if len(argv) > 16384:
        return False
    argv = argv.split(b"\0")
    if len(argv) < 4 or not argv[-1] == b"" or argv[2] != b"serve":
        return False
    entry = Path(os.fsdecode(argv[1]))
    return (entry in (version / "node_modules/t3/dist/bin.mjs", version / "apps/server/dist/bin.mjs")
            and entry.resolve(strict=True) == entry and protected_path(entry))


def runtime(port):
    target = t3_adapter.t3_home() / "userdata/server-runtime.json"
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(target, flags), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or (os.name != "nt" and info.st_uid != os.getuid()):
                return None
            raw = stream.read(16385)
        data = json.loads(raw) if len(raw) <= 16384 else None
        if (isinstance(data, dict) and type(data.get("pid")) is int and 0 < data["pid"] < 2**31
                and data.get("port") == port and isinstance(data.get("startedAt"), str)):
            return data["pid"], data["startedAt"]
    except (OSError, ValueError, RecursionError):
        pass
    return None


def executable_allowed(image):
    candidates = []
    cli = t3_adapter.command()
    if cli:
        candidates.append(Path(cli[0]))
    if sys.platform == "win32" and (base := os.environ.get("LOCALAPPDATA")):
        folder = Path(base) / "Programs/t3code"
        candidates.extend(folder / name for name in ("T3 Code.exe", "T3 Code (Beta).exe"))
    if sys.platform == "darwin":
        candidates.extend(root / (bundle + ".app") / "Contents/MacOS" / name
                          for root in (Path("/Applications"), Path.home() / "Applications")
                          for bundle in MAC_BUNDLES for name in MAC_BUNDLES)
    resolved = Path(image).resolve()
    if os.name == "posix" and not protected_path(resolved):
        return False
    return any(resolved == path.resolve() and path.is_file() for path in candidates)


def linux_image(pid, server=None, client=None):
    process = PROC / str(pid)
    uid = os.getuid()
    with (process / "status").open() as status:
        uids = next((line.split()[1:] for line in status if line.startswith("Uid:")), [])
    if uids != [str(uid)] * 4:
        return None
    if server is not None:
        # /proc's IPv4 addresses are stored as little-endian hex.
        def endpoint(address):
            host, port = address
            return ipaddress.IPv4Address(host).packed[::-1].hex().upper() + f":{port:04X}"

        pair = (endpoint(server), endpoint(client), "01")
        inodes = set()
        with (process / "net/tcp").open() as stream:
            next(stream)
            for line in stream:
                row = line.split()
                if len(row) >= 10 and tuple(row[1:4]) == pair and row[7] == str(uid):
                    inodes.add(f"socket:[{row[9]}]")
        inodes.discard("socket:[0]")
        if not inodes:
            return None
        for fd in (process / "fd").iterdir():
            try:
                if os.readlink(fd) in inodes:
                    break
            except FileNotFoundError:
                continue
        else:
            return None
    return os.readlink(process / "exe")


def mac_image(pid, server=None, client=None):
    args = ["/usr/sbin/lsof", "-nPl", "-a", "-p", str(pid)]
    if server is None:
        args += ["-d", "txt"]
    else:
        args += ["-iTCP", "-sTCP:ESTABLISHED"]
    reply = subprocess.run([*args, "-Fpun"], capture_output=True, timeout=2, check=True)
    rows = reply.stdout.decode("utf-8", "strict").splitlines()
    if [row for row in rows if row.startswith("p")] != [f"p{pid}"] or f"u{os.getuid()}" not in rows:
        return None
    if server is not None and f"n{server[0]}:{server[1]}->{client[0]}:{client[1]}" not in rows:
        return None
    buffer = ctypes.create_string_buffer(4096)
    lib = ctypes.CDLL("/usr/lib/libproc.dylib")
    if lib.proc_pidpath(pid, buffer, len(buffer)) <= 0:
        return None
    return os.fsdecode(buffer.value)


def windows_socket(pid, server, client):
    from ctypes import wintypes as w
    import struct

    table = ctypes.WinDLL("iphlpapi").GetExtendedTcpTable
    # AF_INET, TCP_TABLE_OWNER_PID_ALL. Check the server end of the established tuple.
    size = w.DWORD()
    if table(None, ctypes.byref(size), False, socket.AF_INET, 5, 0) != 122:
        return False
    if not 4 <= size.value <= 16 * 1024 * 1024:
        return False
    buffer = ctypes.create_string_buffer(size.value * 2)
    size.value = len(buffer)
    if table(buffer, ctypes.byref(size), False, socket.AF_INET, 5, 0) != 0:
        return False
    count, = struct.unpack_from("<I", buffer)
    if 4 + count * 24 > size.value:
        return False
    local_ip = int.from_bytes(socket.inet_aton(server[0]), "little")
    remote_ip = int.from_bytes(socket.inet_aton(client[0]), "little")
    expected = (5, local_ip, socket.htons(server[1]), remote_ip, socket.htons(client[1]), pid)
    return any(row == expected for row in struct.iter_unpack("<6I", buffer[4:4 + count * 24]))


def windows_image(pid, server=None, client=None):
    from ctypes import wintypes as w
    from windows_acl import adv, kernel, user_sid

    if server is not None and not windows_socket(pid, server, client):
        return None
    kernel.OpenProcess.restype = w.HANDLE
    process = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not process:
        return None
    process = w.HANDLE(process)
    token = w.HANDLE()
    try:
        if not adv.OpenProcessToken(process, 8, ctypes.byref(token)):  # TOKEN_QUERY
            return None
        size = w.DWORD()
        adv.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
        if not 0 < size.value <= 4096:
            return None
        info = ctypes.create_string_buffer(size.value)
        if not adv.GetTokenInformation(token, 1, info, size, ctypes.byref(size)):
            return None
        sid = w.LPWSTR()
        if not adv.ConvertSidToStringSidW(ctypes.c_void_p.from_buffer(info), ctypes.byref(sid)):
            return None
        try:
            if sid.value != user_sid():
                return None
        finally:
            kernel.LocalFree(sid)
        path = ctypes.create_unicode_buffer(32768)
        chars = w.DWORD(len(path))
        if kernel.QueryFullProcessImageNameW(process, 0, path, ctypes.byref(chars)):
            return path.value
        return None
    finally:
        if token:
            kernel.CloseHandle(token)
        kernel.CloseHandle(process)


def verified_process(pid, server=None, client=None):
    platform_probe = {"win32": windows_image, "darwin": mac_image, "linux": linux_image}.get(sys.platform)
    try:
        image = platform_probe(pid, server, client) if platform_probe else None
        if not image:
            return False
        if sys.platform == "linux":
            return linux_allowed(Path(image), pid)
        return executable_allowed(image)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return False


def connect_verified(connection, port):
    marker = runtime(port)
    if marker is None:
        raise OSError("T3 runtime identity unavailable")
    connection.connect()
    sock = connection.sock
    server, client = sock.getpeername(), sock.getsockname()
    if server != (HOST, port) or client[0] != HOST:
        raise OSError("T3 socket owner could not be verified")
    verified = verified_process(marker[0], server, client)
    if not verified and sys.platform in ("linux", "darwin"):
        # The TCP handshake can complete before the application accepts the socket.
        deadline = time.monotonic() + 0.25
        while not verified and time.monotonic() < deadline:
            time.sleep(0.025)
            verified = verified_process(marker[0], server, client)
    if not verified or runtime(port) != marker:
        raise OSError("T3 socket owner could not be verified")
    # HTTPConnection may otherwise reopen on demand after a socket closes.
    connection.auto_open = False
