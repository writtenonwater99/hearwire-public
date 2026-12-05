"""Account-private, in-memory caption channel for the Mac panel (protocol version 2).

The macOS speaker publishes the piece it is sounding; the Hearwire menu bar app, running as the same user, shows it.
The transport is a Unix stream socket in the user's private temporary directory (DARWIN_USER_TEMP_DIR, mode 0700).

Protocol 2 (socket `hwcap2-<key>.sock`; a version 1 client or server fails on the name and the magic):

- The server never pushes text. On every change it sends a text-free notice, `HWN2` + a 32-bit revision.
- A client asks for the current snapshot with one byte, `?`. The reply, `<4sIQII` (`HWC2`, pid, utterance, piece,
  byte count) + bounded UTF-8 text, is built at that moment from the current state only, while the state lock is held,
  so once `publish` or `clear` has returned no earlier text is sent to anyone. There is no queue of past pieces.
- A zero utterance means nothing is sounding. A nonzero utterance with no text is a textless transition.
- A copy a reader has already been sent cannot be revoked: a reply it requested and has not read yet stays readable
  in its own socket buffer, even after a clear or the speaker's exit. Replies are rate-limited per
  client, and each client's send buffer holds about one reply; a reader that does not take it is dropped.

Access: the directory is resolved and must be a 0700 directory of this user; the socket is chmod 0600 right after
bind (no process-wide umask change; the private directory already shuts out other users); both ends check the
peer's user ID. A per-installation lock file in the same directory, held for the serving lifetime, serialises stale
cleanup, bind and serving, so a second speaker never replaces a live one.

Bounds: at most MAX_CLIENTS readers; a reader that sends anything but `?`, more than MAX_REQUESTS requests a second,
or no request for IDLE_SECONDS is dropped (the app re-asks every 30 s as a keepalive); a reader that cannot take a notice or a reply at
once is dropped; accept failures back off. `publish` and `clear` only take a short lock and write one wake byte:
they never wait on a reader.

This transport creates no caption file or log: the text lives only in this process's memory and in the reply a reader
asked for, and the socket and lock nodes carry no data. The operating system may page, hibernate or dump memory, and
the optional spoken log can record the same words independently.
"""
import contextlib
from dataclasses import dataclass, field
try:
    import fcntl
except ImportError:
    fcntl = None
from hashlib import sha256
import os
import selectors
import socket
import stat
import struct
import sys
import threading
import time

MAGIC = b"HWC2"
NOTICE = b"HWN2"
REQUEST = b"?"
HEADER = struct.Struct("<4sIQII")
NOTE = struct.Struct("<4sI")
SIZE = 4096
LIMIT = SIZE - HEADER.size
MAX_CLIENTS = 4
IDLE_SECONDS = 90.0
SEND_BUFFER = 8192
ACCEPT_BACKOFF = 1.0
MAX_REQUESTS = 8  # per reader per second
_CS_DARWIN_USER_TEMP_DIR = 65537  # <unistd.h>; Python does not name it
_SOL_LOCAL = 0
_LOCAL_PEERCRED = 0x001
_XUCRED = struct.Struct("<IIh2x16I")


@dataclass(frozen=True)
class Caption:
    pid: int
    utterance: int
    piece: int
    text: str = field(repr=False)


def payload(text):
    """Bounded UTF-8, cut on a character boundary."""
    data = text.encode("utf-8", "replace")[:LIMIT]
    return data.decode("utf-8", "ignore").encode("utf-8")


def frame(pid, utterance, piece, text):
    data = payload(text) if utterance else b""
    return HEADER.pack(MAGIC, pid, utterance if utterance else 0, piece if utterance else 0, len(data)) + data


def snapshot(header, data):
    """A snapshot's Caption, or None when nothing is sounding. Raises ValueError on a malformed frame."""
    magic, pid, utterance, piece, count = HEADER.unpack(header)
    if magic != MAGIC or count > LIMIT or len(data) != count:
        raise ValueError("malformed caption frame")
    if not pid or not utterance:
        return None
    return Caption(pid, utterance, piece, data.decode("utf-8", "ignore"))


def user_directory():
    """The user's private temporary directory, the same one the app resolves with confstr."""
    if sys.platform != "darwin":
        raise OSError("macOS caption channel unavailable")
    try:
        path = os.confstr(_CS_DARWIN_USER_TEMP_DIR)
    except (ValueError, OSError):
        path = None
    if not path:
        raise OSError("no private temporary directory")
    return path


def private_directory(path):
    """The directory, resolved (no trailing separator, no symlink), if it is this user's own 0700 directory."""
    if not path or not os.path.isabs(path):
        raise OSError("caption directory must be absolute")
    resolved = os.path.realpath(path)
    info = os.lstat(resolved)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise OSError("caption directory is not private to this user")
    return resolved


def _key(root):
    return sha256(os.fsencode(os.path.realpath(root)) + b"\0" + str(os.getuid()).encode("ascii")).hexdigest()[:24]


def socket_path(root, directory=None):
    """One channel per speaker installation and user, like the Windows mapping name."""
    return os.path.join(private_directory(directory or user_directory()), f"hwcap2-{_key(root)}.sock")


def lock_path(root, directory=None):
    return os.path.join(private_directory(directory or user_directory()), f"hwcap2-{_key(root)}.lock")


def peer_uid(sock):
    cred = sock.getsockopt(_SOL_LOCAL, _LOCAL_PEERCRED, _XUCRED.size)
    return _XUCRED.unpack(cred[:_XUCRED.size])[1]


class _Client:
    __slots__ = ("sock", "seen", "requests")

    def __init__(self, sock, now):
        self.sock = sock
        self.seen = now          # last request (or accept)
        self.requests = []       # times of recent requests


class CaptionPublisher:
    """The speaker's end. `publish` and `clear` only replace the state under a short lock and write a wake byte."""

    def __init__(self, root, *, directory=None, idle=IDLE_SECONDS, max_clients=MAX_CLIENTS):
        if fcntl is None or sys.platform != "darwin":
            raise OSError("macOS caption channel unavailable")
        directory = private_directory(directory or user_directory())
        self.path = socket_path(root, directory)
        self._idle, self._max = idle, max_clients
        self._lock = threading.Lock()
        self._frame = frame(os.getpid(), 0, 0, "")
        self._revision = 0
        self._closed = False
        self._identity = None
        self._server = None
        self._wake_read = self._wake_write = None
        self._lockfd = os.open(lock_path(root, directory), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            try:
                fcntl.flock(self._lockfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise OSError("another speaker is publishing captions") from None
            info = os.fstat(self._lockfd)
            if info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode):
                raise OSError("caption lock is not ours")
            self._clear_stale()
            self._bind()
            # A thread that cannot start must not leave the socket, the wake pipe or the lock behind: the speaker
            # carries on with captions disabled.
            self._thread = threading.Thread(target=self._serve, name="mac-captions", daemon=True)
            self._thread.start()
        except BaseException:
            self._teardown()
            raise

    def _clear_stale(self):
        """Holding the lock, any socket at the path belongs to a writer that has gone: remove it, if it is ours."""
        try:
            info = os.lstat(self.path)
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
            raise OSError("caption path is taken")
        again = os.lstat(self.path)
        if (again.st_dev, again.st_ino, again.st_mode, again.st_uid) != (info.st_dev, info.st_ino, info.st_mode, info.st_uid):
            raise OSError("caption path changed during cleanup")
        os.unlink(self.path)

    def _bind(self):
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server = server
        server.bind(self.path)
        info = os.lstat(self.path)
        self._identity = info.st_dev, info.st_ino
        os.chmod(self.path, 0o600)  # the parent is private, so the moment before this is not reachable by others
        info = os.lstat(self.path)
        if (info.st_dev, info.st_ino) != self._identity or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise OSError("caption socket is not private")
        server.listen(self._max)
        server.setblocking(False)
        self._wake_read, self._wake_write = os.pipe()
        os.set_blocking(self._wake_read, False)
        os.set_blocking(self._wake_write, False)

    def publish(self, utterance, piece, text):
        self._replace(frame(os.getpid(), utterance, piece, text))

    def clear(self):
        self._replace(frame(os.getpid(), 0, 0, ""))

    def _replace(self, data):
        if self._closed:
            return
        # Replies are built and sent under this lock, so after this returns nothing older can go out.
        with self._lock:
            self._frame = data
            self._revision = (self._revision + 1) & 0xffffffff
        with contextlib.suppress(BlockingIOError, OSError):
            os.write(self._wake_write, b"!")

    def _serve(self):
        selector = selectors.DefaultSelector()
        clients = {}
        listening = True
        resume_at = 0.0
        selector.register(self._server, selectors.EVENT_READ, "accept")
        selector.register(self._wake_read, selectors.EVENT_READ, "wake")
        notified = -1

        def drop(sock):
            with contextlib.suppress(KeyError, ValueError, OSError):
                selector.unregister(sock)
            clients.pop(sock, None)
            sock.close()

        def put(sock, data):
            """One non-blocking send; a reader that cannot take it at once is dropped."""
            try:
                if sock.send(data) == len(data):
                    return True
            except OSError:
                pass
            drop(sock)
            return False

        def reply(client):
            with self._lock:
                if not self._closed:
                    put(client.sock, self._frame)

        try:
            while not self._closed:
                now = time.monotonic()
                if not listening and now >= resume_at:
                    selector.register(self._server, selectors.EVENT_READ, "accept")
                    listening = True
                timeout = min([c.seen + self._idle for c in clients.values()] + ([resume_at] if not listening else []),
                              default=None)
                events = selector.select(None if timeout is None else max(0.0, timeout - now))
                now = time.monotonic()
                for key, _ in events:
                    if key.data == "accept":
                        try:
                            sock, _ = self._server.accept()
                        except (BlockingIOError, InterruptedError):
                            continue
                        except OSError:
                            # Descriptors exhausted or similar: stop accepting for a while instead of spinning.
                            selector.unregister(self._server)
                            listening, resume_at = False, now + ACCEPT_BACKOFF
                            continue
                        try:
                            if len(clients) >= self._max or peer_uid(sock) != os.getuid():
                                sock.close()
                                continue
                            sock.setblocking(False)
                            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SEND_BUFFER)
                        except OSError:
                            sock.close()
                            continue
                        client = _Client(sock, now)
                        clients[sock] = client
                        selector.register(sock, selectors.EVENT_READ, "client")
                        put(sock, NOTE.pack(NOTICE, notified & 0xffffffff))
                    elif key.data == "wake":
                        with contextlib.suppress(BlockingIOError, OSError):
                            while os.read(self._wake_read, 64):
                                pass
                        with self._lock:
                            revision = self._revision
                        if revision != notified:
                            notified = revision
                            for sock in list(clients)[:self._max]:
                                put(sock, NOTE.pack(NOTICE, revision))
                    else:
                        client = clients.get(key.fileobj)
                        if client is None:
                            continue
                        try:
                            data = client.sock.recv(16)
                        except (BlockingIOError, InterruptedError):
                            continue
                        except OSError:
                            data = b""
                        client.requests = [t for t in client.requests if now - t < 1.0] + [now] * len(data)
                        if not data or data.strip(REQUEST) or len(data) > 2 or len(client.requests) > MAX_REQUESTS:
                            drop(client.sock)  # end of file, noise, or more requests than a reader makes
                            continue
                        client.seen = now
                        reply(client)  # coalesced requests get one reply
                for client in list(clients.values()):
                    if now - client.seen > self._idle:
                        drop(client.sock)
        finally:
            for sock in list(clients):
                drop(sock)
            selector.close()

    def _unlink(self):
        if self._identity is None:
            return
        with contextlib.suppress(OSError):
            info = os.lstat(self.path)
            if (info.st_dev, info.st_ino) == self._identity:
                os.unlink(self.path)

    def _teardown(self):
        if self._server is not None:
            self._server.close()
        self._unlink()
        for fd in (self._wake_read, self._wake_write):
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
        if self._lockfd is not None:
            with contextlib.suppress(OSError):
                os.close(self._lockfd)  # releases the lock; the empty lock file stays for the next speaker
            self._lockfd = None

    def close(self):
        if self._closed:
            return
        with self._lock:
            self._closed = True
            self._frame = b""
            self._revision += 1
        with contextlib.suppress(OSError):
            os.write(self._wake_write, b"!")
        self._thread.join(timeout=1)
        self._teardown()


class CaptionReader:
    """A reader for tests and tools. Framing survives timeouts: partial messages are kept and completed later."""

    def __init__(self, root, *, directory=None, timeout=2.0):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(timeout)
        self.sock.connect(socket_path(root, directory))
        if peer_uid(self.sock) != os.getuid():
            self.sock.close()
            raise OSError("caption writer is another user")
        self._buffer = bytearray()

    def _message(self):
        """The next complete message, reading as needed. socket.timeout leaves the partial message buffered."""
        while True:
            if len(self._buffer) >= 4:
                magic = bytes(self._buffer[:4])
                if magic == NOTICE and len(self._buffer) >= NOTE.size:
                    _, revision = NOTE.unpack(self._buffer[:NOTE.size])
                    del self._buffer[:NOTE.size]
                    return "notice", revision
                if magic == MAGIC and len(self._buffer) >= HEADER.size:
                    count = HEADER.unpack(self._buffer[:HEADER.size])[4]
                    if count > LIMIT:
                        raise ValueError("malformed caption frame")
                    if len(self._buffer) >= HEADER.size + count:
                        message = snapshot(bytes(self._buffer[:HEADER.size]), bytes(self._buffer[HEADER.size:HEADER.size + count]))
                        del self._buffer[:HEADER.size + count]
                        return "snapshot", message
                elif magic not in (NOTICE, MAGIC):
                    raise ValueError("unknown caption message (another protocol version?)")
            part = self.sock.recv(4096)
            if not part:
                raise EOFError
            self._buffer += part

    def wait_change(self):
        """Blocks for the next change notice; returns its revision."""
        while True:
            kind, value = self._message()
            if kind == "notice":
                return value

    def snapshot(self, *, send=True):
        """Asks for the current snapshot and returns it (None when nothing is sounding). EOFError when gone."""
        if send:
            self.sock.sendall(REQUEST)
        while True:
            kind, value = self._message()
            if kind == "snapshot":
                return value

    def close(self):
        self.sock.close()
