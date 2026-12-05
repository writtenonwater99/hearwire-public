"""Session-bound MCP tool implementations. Paths and credentials stay on this machine."""
from contextlib import ExitStack
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path, PureWindowsPath
import re
import secrets
import stat
import threading
import time
from urllib.parse import urlencode
import uuid

from mcp_server import MANAGED_CARD_TOOLS, ToolError
from mcp_transport import Transport


IMAGE_MAX = 10 * 1024 * 1024
SESSION_ID = re.compile(r"mcp:[a-f0-9]{32}")
ASK_WAIT = 300


@dataclass(frozen=True)
class Binding:
    thread: str
    title: str
    agent: str
    artifacts: Path
    expires: float
    allow_external: bool = False
    external_hosts: tuple = ()
    preview_ports: tuple = ()
    project: str = ""
    conversation_only: bool = False
    managed: bool = False
    enrollment: str = ""


def _regular(info):
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def _private_json(path, *, credentials=True):
    if not path.is_absolute() or path.is_symlink() or path.is_junction():
        raise ValueError("invalid local configuration path")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not _regular(info) or info.st_size > 16384:
            raise ValueError("invalid local configuration file")
        if os.name == "posix" and (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077):
            raise ValueError("local configuration must be owner-only")
        if os.name == "nt":
            from windows_acl import check_open_file

            _verify_windows_handle(stream, path.resolve(strict=True))
            if not check_open_file(path, stream):
                kind = "credentials" if credentials else "binding"
                raise ValueError(f"local {kind} ACL must be owner-only")
        data = json.loads(stream.read(16385))
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    return data


def _verify_windows_handle(stream, expected, exact=True):
    import ctypes
    from ctypes import wintypes
    import msvcrt

    get_path = ctypes.WinDLL("kernel32", use_last_error=True).GetFinalPathNameByHandleW
    get_path.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    get_path.restype = wintypes.DWORD
    out = ctypes.create_unicode_buffer(32768)
    length = get_path(msvcrt.get_osfhandle(stream.fileno()), out, len(out), 0)
    if not 0 < length < len(out) or not out.value.startswith("\\\\?\\"):
        raise ValueError("cannot verify opened path")
    path = Path(out.value[4:])
    if not path.is_absolute() or (path != expected if exact else not path.is_relative_to(expected)):
        raise ValueError("opened path is outside its allowed location")


def _checked_root(path):
    if not path.is_absolute() or (os.name == "nt" and not re.fullmatch(r"[a-zA-Z]:", path.drive)):
        raise ValueError("artifacts must be a local absolute directory")
    if any(parent.is_symlink() or parent.is_junction() for parent in (path, *path.parents)):
        raise ValueError("linked artifact roots are unsupported")
    root = path.resolve(strict=True)
    if not root.is_dir() or root == root.parent:
        raise ValueError("expected an enrolled artifacts directory")
    return root


def _read_image(root, relative):
    if not isinstance(relative, str) or not relative or len(relative) > 1024:
        raise ValueError("expected an image path relative to artifacts")
    parts = relative.replace("\\", "/").split("/")
    if any(not p or p in (".", "..") or p.endswith((".", " ")) or ":" in p
           or PureWindowsPath(p).is_reserved() or any(ord(c) < 32 for c in p) for p in parts):
        raise ValueError("expected an image path relative to artifacts")
    root = _checked_root(root)
    with ExitStack() as stack:
        if os.name == "nt":
            path = root
            for item in parts:
                path = path / item
                info = path.lstat()
                if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise ValueError("linked image paths are unsupported")
            if not _regular(info):
                raise ValueError("expected a regular image file")
            stream = stack.enter_context(path.open("rb"))
            _verify_windows_handle(stream, path)
        else:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            parent = os.open(root.anchor, flags)
            stack.callback(os.close, parent)
            for item in (*root.parts[1:], *parts[:-1]):
                parent = os.open(item, flags, dir_fd=parent)
                stack.callback(os.close, parent)
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            stream = stack.enter_context(os.fdopen(fd, "rb"))
        info = os.fstat(stream.fileno())
        if not _regular(info) or not 0 < info.st_size <= IMAGE_MAX:
            raise ValueError("expected an image of at most 10 MiB")
        data = stream.read(IMAGE_MAX + 1)
    if not 0 < len(data) <= IMAGE_MAX:
        raise ValueError("expected an image of at most 10 MiB")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return data, "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return data, "image/jpeg"
    raise ValueError("expected a PNG or JPEG image")


def _binding(obj):
    if set(obj) - {"thread", "title", "agent", "artifacts", "expires", "external_hosts", "preview_ports", "project", "conversation_only", "managed", "enrollment"}:
        raise ValueError("unknown binding field")
    thread, title, agent = (obj[k] for k in ("thread", "title", "agent"))
    if not isinstance(thread, str) or not SESSION_ID.fullmatch(thread):
        raise ValueError("invalid session ID")
    if any(not isinstance(s, str) or not 0 < len(s.strip()) <= limit or any(ord(c) < 32 for c in s)
           for s, limit in ((title, 120), (agent, 80))):
        raise ValueError("invalid session name")
    expires = obj["expires"]
    now = time.time()
    if type(expires) not in (int, float) or not now < expires <= now + 86400:
        raise ValueError("binding has expired or exceeds 24 hours")
    hosts, ports = obj.get("external_hosts", []), obj.get("preview_ports", [])
    if (not isinstance(hosts, list) or len(hosts) > 32 or
            any(not isinstance(h, str) or not 0 < len(h) <= 253 for h in hosts)):
        raise ValueError("invalid external hosts")
    if (not isinstance(ports, list) or len(ports) > 32 or
            any(type(p) is not int or not 1 <= p <= 65535 for p in ports)):
        raise ValueError("invalid preview ports")
    project = obj.get("project", "")
    if "project" in obj:
        from secret_protocol import display_text

        if not display_text(project, 120):
            raise ValueError("invalid project name")
    conversation_only = obj.get("conversation_only", False)
    managed = obj.get("managed", False)
    if type(conversation_only) is not bool or type(managed) is not bool or (managed and not conversation_only):
        raise ValueError("invalid binding scope")
    enrollment = obj.get("enrollment", "")
    if not isinstance(enrollment, str) or (managed and not re.fullmatch("[a-f0-9]{64}", enrollment)):
        raise ValueError("invalid conversation enrollment")
    return Binding(thread, title.strip(), agent.strip(), _checked_root(Path(obj["artifacts"])), expires,
                   bool(hosts), tuple(hosts), tuple(ports), project, conversation_only, managed, enrollment)


class Backend:
    def __init__(self, binding=None, transport=None, identity_path=None):
        self.binding = binding
        self.transport = transport
        self.identity_path = identity_path
        self.photo_proof = secrets.token_urlsafe(32)
        self.registered_until = 0
        self.lock = threading.Lock()

    @property
    def bound(self):
        return self.binding is not None and self.binding.expires > time.time()

    def _session(self):
        if not self.bound:
            raise ToolError("unbound_session", "Pair a dedicated MCP process with this session first.")
        if self.binding.managed:
            return self.binding.thread  # The supervisor owns registration, leases, inputs and the final reply.
        with self.lock:
            if self.registered_until < time.monotonic():
                b = self.binding
                options = {"conversation": True} if b.conversation_only else {}
                self.transport.request("POST", "session", dict(thread=b.thread, title=b.title, agent=b.agent), **options)
                self.registered_until = time.monotonic() + 30
        return self.binding.thread

    def _card_id(self, invocation_id):
        if invocation_id is None:
            return uuid.uuid4().hex
        return sha256(f"{self.binding.thread}\0{invocation_id}".encode("utf8")).hexdigest()[:32]

    def client_connected(self):
        """List a launched conversation when its actual provider connects to MCP."""
        if self.bound and self.binding.conversation_only and not self.binding.managed:
            try:
                self._session()
            except ToolError:
                pass  # Normal tool calls re-register when the hub comes back.

    def speak(self, text):
        thread = self._session()
        reply = self.transport.request("POST", "speak", dict(thread=thread, text=text))
        return {"queued": reply.get("queued") is True}

    def inbox(self):
        thread = self._session()
        return self.transport.request("GET", "inbox?" + urlencode(dict(thread=thread)))

    def offers(self, tool):
        return not (self.binding and self.binding.managed) or tool in MANAGED_CARD_TOOLS

    @property
    def secret_tool_available(self):
        return not os.environ.get("T3CODE_THREAD_ID") and not (self.binding and self.binding.conversation_only)

    def request_secret(self, label, reason, *, cancel=None):
        from mcp_secrets import request

        if not self.secret_tool_available:
            raise ToolError("unsupported_runtime", "Secret requests are unavailable in this session.")
        return request(self, label, reason, cancel)

    def show_image(self, path, *, invocation_id=None):
        from rich_cards import CardError, DECODER_SLOT, sanitize

        thread = self._session()
        if not DECODER_SLOT.acquire(blocking=False):
            raise ToolError("busy", "Another image is being prepared.")
        try:
            data, mime = _read_image(self.binding.artifacts, path)
            # Remove metadata on this machine before bytes reach the hub.
            data, _, _ = sanitize(data, mime)
        except CardError as exc:
            raise ToolError(exc.code, "The image could not be prepared.") from None
        except (OSError, ValueError):
            raise ToolError("invalid_input", "Choose a PNG or JPEG file inside the approved artifacts directory.") from None
        finally:
            DECODER_SLOT.release()
        asset = self.transport.request("POST", "assets", data, media=mime, thread=thread)
        key = self._card_id(invocation_id)
        self.transport.request("POST", "cards", dict(id=key, thread=thread, content=dict(
            type="image", asset=asset["asset"],
        )))
        return {"card": key, "state": "shown"}

    def receive_photo(self):
        thread = self._session()
        return self.transport.request("POST", "photo-inbox", dict(thread=thread, proof=self.photo_proof,
                                                                 until=min(self.binding.expires, time.time() + 600)))

    def share_preview(self, html, *, invocation_id=None):
        thread = self._session()
        key = self._card_id(invocation_id)
        self.transport.request("POST", "cards", dict(id=key, thread=thread, content=dict(type="html", html=html)))
        return {"card": key, "state": "shown"}

    def share_link(self, url, *, invocation_id=None):
        from mcp_preview import classify_url, PreviewError

        thread = self._session()
        binding = self.binding
        try:
            link = classify_url(url, approved_ports=binding.preview_ports, allow_external=binding.allow_external,
                                external_hosts=binding.external_hosts)
        except PreviewError as e:
            code = "invalid_input" if e.code == "invalid_url" else "forbidden"
            raise ToolError(code, "The link is outside the approved destinations.") from None
        key = self._card_id(invocation_id)
        if link["kind"] == "local":
            return self.transport.request("POST", "previews", dict(thread=thread, url=url, id=key))
        self.transport.request("POST", "cards", dict(id=key, thread=thread, content=dict(
            type="link", kind="external", url=link["url"], label="External link",
        )))
        return {"card": key, "state": "ready"}

    def ask(self, question, options, *, cancel=None, invocation_id=None, progress=None):
        cancel = cancel or threading.Event()
        thread = self._session()
        key = self._card_id(invocation_id)
        if cancel.is_set():
            raise ToolError("cancelled", "The question was cancelled.")
        result = self.transport.request("POST", "cards", dict(id=key, thread=thread, content=dict(
            type="ask", question=question, options=options,
        )))
        endpoint = f"cards/{key}"
        deadline = time.monotonic() + ASK_WAIT
        try:
            if result.get("state") == "pending" and not cancel.is_set():
                try:
                    self.transport.request("POST", "speak", dict(
                        thread=thread, card=key, text=question + " " +
                        " ".join(f"{i}. {option}." for i, option in enumerate(options, 1)),
                    ))
                except ToolError:
                    pass  # The phone card can still be answered explicitly.
            if progress is not None:
                progress(0)
            while True:
                state, index = result.get("state"), result.get("index")
                if state == "answered" and type(index) is int and 0 <= index < len(options):
                    return {"card": key, "answer": options[index], "index": index}
                if state != "pending":
                    raise ToolError("expired", "This question is no longer pending.")
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not self.bound or cancel.wait(min(remaining, 0.75)):
                    break
                result = self.transport.request("GET", endpoint)
        finally:
            if result.get("state") == "pending":
                try:
                    self.transport.request("POST", endpoint + "/cancel", {})
                except ToolError:
                    pass
        raise ToolError("expired", "The question expired or was cancelled.")


def enrollment_fingerprint(config):
    return sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()


def origin_transport(credentials_path, enrollment=""):
    config = _private_json(credentials_path)
    if set(config) != {"url", "token"}:
        raise ValueError("invalid relay configuration")
    if enrollment and not secrets.compare_digest(enrollment, enrollment_fingerprint(config)):
        raise ValueError("origin enrollment has changed")
    return Transport(config["url"], config["token"])


def create_binding(title, agent, artifacts, credentials_path, *, conversation_only=False):
    # This local owner command accepts no credentials, existing thread IDs or local web services.
    from conversation_grants import session_id
    config = _private_json(credentials_path)
    if set(config) != {"url", "token"}:
        raise ValueError("invalid relay configuration")
    Transport(config["url"], config["token"])
    ident = session_id(credentials_path, config["token"])
    obj = dict(thread="mcp:" + ident, title=title, agent=agent, artifacts=str(artifacts), expires=time.time()+8*3600)
    if conversation_only:
        obj["conversation_only"] = True
        obj["enrollment"] = enrollment_fingerprint(config)
    _binding(obj)
    path = credentials_path.with_name("session-" + ident + ".json")
    if os.name == "nt":
        from windows_acl import create_private_file
        stream = create_private_file(path, owner_only=True)
    else:
        stream = os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb")
    with stream:
        stream.write(json.dumps(obj).encode("utf8"))
    return path


def load(binding_path, credentials_path):
    if not binding_path:
        return Backend()
    try:
        binding = _binding(_private_json(Path(binding_path), credentials=False))
        from secret_identity import FILENAME

        if binding.conversation_only and binding.enrollment:
            from conversation_grants import selected
            credentials_path = selected(credentials_path, binding.enrollment)
        return Backend(binding, origin_transport(credentials_path, binding.enrollment), credentials_path.with_name(FILENAME))
    except (KeyError, TypeError, ValueError, OSError):
        return Backend()
