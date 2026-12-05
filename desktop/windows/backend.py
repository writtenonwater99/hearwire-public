"""Windows tray settings, current-user token storage and hub transports."""
import base64
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from concurrent.futures import Future, TimeoutError
import http.client
import ipaddress
import json
from math import isfinite
import os
from pathlib import Path
import re
import socket
from threading import Event, Lock, Thread, Timer
import time
from urllib.parse import urlencode, urlsplit

import hub_store as store

from .delivery import receipt_result, started_destination


class BackendError(RuntimeError):
    """An error suitable for displaying in the tray."""


class ScopeError(BackendError):
    """The hub refused a desktop request."""


class StartRefused(BackendError):
    """The hub definitively refused to start a thread, with a structured reason."""

    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


class HistoryUnavailable(BackendError):
    """The hub has no full-history route (or the origin is missing), so only Recents."""


class HistoryOffline(HistoryUnavailable):
    """The origin's machine timed out or failed while reading full history."""


class HistoryUnsupported(HistoryUnavailable):
    """The hub refused a full-history request as unsupported."""


class SettingError(BackendError):
    def __init__(self, status, code="", *, message=None):
        self.status, self.code = status, code
        super().__init__(message or f"The hub did not apply the setting (HTTP {status}).")


PAIRING_REJECTED = "The hub requires a valid pairing. Pair this PC again."
RECEIPT_SECONDS = 3
THREAD_HISTORY_LIMIT = 30


class PairingRejected(SettingError):
    def __init__(self):
        super().__init__(401, message=PAIRING_REJECTED)


class DeliveryReply(dict):
    def __init__(self, data, http_status):
        super().__init__(data)
        self.http_status = http_status


def valid_output_state(state):
    return (isinstance(state, dict) and isinstance(state.get("speaker"), str)
            and type(state.get("muted")) is bool and isinstance(state.get("devices"), list)
            and all(isinstance(row, dict) and isinstance(row.get("id"), str)
                    and isinstance(row.get("name"), str) for row in state["devices"]))


def valid_voice_catalogue(catalogue):
    if not isinstance(catalogue, dict):
        return False
    default, assignments, voices = (catalogue.get(field) for field in ("default", "by_agent", "voices"))
    return (isinstance(default, str) and isinstance(assignments, dict) and isinstance(voices, list)
            and all(isinstance(agent, str) and isinstance(voice, str) for agent, voice in assignments.items())
            and all(isinstance(voice, dict)
                    and all(isinstance(voice.get(field), str)
                            for field in ("id", "name", "accent", "source", "license", "status"))
                    and type(voice.get("installed")) is bool
                    and all(field not in voice or isinstance(voice[field], str)
                            for field in ("preview", "attribution")) for voice in voices))


def validated_reply_line(line, origin, thread):
    """Keep one inbox line that names the reviewed thread and a valid clip id.

    The audio path is rebuilt from the id, so the hub cannot redirect replay to a
    different clip. Returns the kept line (with a fixed ``audio`` path) or None
    when the line is malformed or names another origin or thread."""
    if not isinstance(line, dict):
        return None
    key = line.get("id")
    if not store.LINE_ID.fullmatch(key):
        return None
    if line.get("origin") != origin or line.get("thread") != thread:
        return None
    clip = {name: line[name] for name in ("id", "at", "origin", "thread", "group", "part")
            if name in line}
    clip["audio"] = f"/v1/audio/{key}.m4a"
    return clip


class CancelledRequest(BackendError):
    pass


class RequestCancellation:
    """Cancellation and permission to begin writing share one boundary."""

    def __init__(self, ready=lambda: True):
        self._lock = Lock()
        self._socket = None
        self._ready = ready
        self.release = None
        self.cancelled = self.started = False

    def begin(self, stream=None):
        with self._lock:
            if self.cancelled or not self._ready():
                raise CancelledRequest()
            self._socket = stream
            self.started = True

    def cancel(self, release=None):
        with self._lock:
            if self.cancelled:
                return
            if release is not None:
                self.release = release()
            self.cancelled = True
            if self._socket is not None:
                interrupt_socket(self._socket, close=True)

    def clear_socket(self):
        with self._lock:
            self._socket = None


def interrupt_socket(stream, *, close=False):
    try:
        # SSLSocket.shutdown clears its TLS object before shutting down the raw socket.
        # A concurrent send must keep the TLS wrapper until shutdown completes.
        socket.socket.shutdown(stream, socket.SHUT_RDWR)
    except OSError:
        pass
    if close and stream.fileno() != -1:
        # The HTTP reader can retain the socket after shutdown on Windows.
        try:
            socket.close(stream.detach())
        except OSError:
            pass


def json_body(obj):
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def tell_payload(target, message, language, confirmed):
    obj = dict(origin=target["origin"], thread=target["thread"], text=message, via=target.get("via", "text"))
    if language:
        obj["language"] = language
    if confirmed:
        obj["confirmed"] = True
    return obj


SETTINGS_MAX = 256 * 1024
ENVELOPE_MAX = 64 * 1024
TOKEN_V2 = "tray-v2\n"


class UnsafeProfile(BackendError):
    """A tray profile file is a link, or another account could have written it."""

    def __init__(self, path):
        self.path = Path(path)
        super().__init__(f"Hearwire Tray did not read {self.path.name} because it is a link or another account "
                         "can change it. Run “hearwire doctor” for the permissions repair, then reopen the tray.")


class LegacyPairing(BackendError):
    """An earlier tray saved this pairing token without the hub address it was paired with.

    The token stays protected on disk and is never returned until the owner reviews the
    hub address and `confirm_legacy_pairing` binds the token to it.
    """

    def __init__(self, url):
        self.url = url
        super().__init__("Review the hub address of this PC’s earlier pairing before Hearwire Tray uses it.")


def _read_profile(path, limit):
    path = Path(path)
    try:
        if os.name == "nt":
            from windows_acl import regular

            # The profile folder itself must not redirect the files through a link.
            regular(path.parent)
        return store.read_private(path, limit, what=path.name)
    except FileNotFoundError:
        return None
    except ValueError:
        # The shared checks report links, replaced files, owners and DACLs as ValueError.
        # Other OSErrors stay I/O failures, and every caller already fails closed on them.
        raise UnsafeProfile(path) from None


def valid_panel_size(size):
    return (isinstance(size, (list, tuple)) and len(size) == 2
            and all(type(value) is int or type(value) is float and isfinite(value) for value in size))


def load_settings(path):
    payload = _read_profile(path, SETTINGS_MAX)
    if payload is None:
        return {}
    try:
        settings = json.loads(payload.decode("utf-8"))
    except ValueError:
        raise BackendError("Hearwire Tray could not read its saved preferences.") from None
    if not isinstance(settings, dict):
        raise BackendError("Expected a desktop settings object.")
    settings.pop("token", None)
    if not valid_panel_size(settings.get("tray_window_size")):
        settings.pop("tray_window_size", None)
    return settings


def save_settings(path, settings):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    public = dict(settings)
    public.pop("token", None)
    # Written with the owner-private DACL that `load_settings` requires.
    store.write(path, json.dumps(public, indent=2) + "\n", private=True)


class _Blob(ctypes.Structure):
    _fields_ = [("length", wintypes.DWORD), ("data", ctypes.c_void_p)]


def _dpapi(data, encrypt):
    # No machine-wide flag or UI. DPAPI binds the blob to the signed-in user.
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    transform = crypt.CryptProtectData if encrypt else crypt.CryptUnprotectData
    transform.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.POINTER(_Blob),
                          ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob)]
    transform.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    buffer = ctypes.create_string_buffer(data)
    source = _Blob(len(data), ctypes.cast(buffer, ctypes.c_void_p))
    output = _Blob()
    if not transform(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output)):
        raise BackendError("Windows could not access the protected pairing token.")
    try:
        return ctypes.string_at(output.data, output.length)
    finally:
        kernel.LocalFree(output.data)


def _token_path(path):
    path = Path(path)
    return path.with_name(path.name + ".dpapi")


def _saved_url(settings):
    # The address `make_backend` would connect to with these preferences.
    return settings.get("url") or settings.get("hub_url")


def _unprotect(path):
    """(binding, legacy token) from the DPAPI envelope; both None when nothing is saved."""
    envelope = _read_profile(_token_path(path), ENVELOPE_MAX)
    if envelope is None:
        return None, None
    try:
        clear = _dpapi(base64.b64decode(envelope, validate=True), False).decode("utf-8")
        if not clear.startswith(TOKEN_V2):
            # Saved by an older tray that stored the bare token. Those builds let the hub URL be edited
            # while keeping the token, so nothing on disk proves where it was paired.
            if not clear or not clear.isascii() or not clear.isprintable() or len(clear) > 4096:
                raise ValueError
            return None, clear
        binding = json.loads(clear.removeprefix(TOKEN_V2))
        if (not isinstance(binding, dict) or not isinstance(binding.get("token"), str)
                or not binding["token"] or not isinstance(binding.get("url"), str)):
            raise ValueError
        return binding, None
    except ValueError:
        raise BackendError("Invalid protected pairing token.") from None


def load_token(path):
    """The pairing token, only while the saved hub address is the one it was bound to."""
    binding, legacy = _unprotect(path)
    if legacy is not None:
        # Fail closed: no address may receive an unbound token until the owner reviews it.
        raise LegacyPairing(_saved_url(load_settings(path)))
    if binding is None:
        return ""
    if binding["url"] != load_settings(path).get("url"):
        raise BackendError("The saved hub address changed. Pair this PC again.")
    return binding["token"]


def confirm_legacy_pairing(path, reviewed_url):
    """Bind an earlier tray's token to the hub address its owner just reviewed.

    Nothing is sent over the network. The binding is refused if the saved address
    differs from the one shown for review, and a failed write keeps the old pairing.
    """
    settings = load_settings(path)
    if not reviewed_url or _saved_url(settings) != reviewed_url:
        raise BackendError("The saved hub address changed during review. Pair this PC again.")
    _endpoint(reviewed_url, False)  # Only an address the transport accepts can be bound.
    binding, legacy = _unprotect(path)
    if legacy is None:
        if binding is not None and binding["url"] == settings.get("url"):
            return binding["token"]  # Already confirmed.
        raise BackendError("The earlier pairing is no longer saved. Pair this PC again.")
    preferences = dict(settings, url=reviewed_url)
    preferences.pop("hub_url", None)
    save_pairing(path, preferences, legacy)
    return legacy


def save_token(path, token, *, url=None):
    path = _token_path(path)
    if not token:
        path.unlink(missing_ok=True)
        return
    if not url:
        # Every saved token names the reviewed hub address it may be sent to.
        raise BackendError("A pairing token must be saved with its hub address.")
    path.parent.mkdir(parents=True, exist_ok=True)
    clear = TOKEN_V2 + json.dumps({"url": url, "token": token})
    store.write(path, base64.b64encode(_dpapi(clear.encode(), True)).decode("ascii"), private=True)


def save_pairing(path, settings, token):
    envelope = _token_path(path)
    try:
        previous = _read_profile(envelope, ENVELOPE_MAX)
        previous = previous.decode("ascii") if previous is not None else None
    except (UnicodeError, UnsafeProfile):
        previous = None  # Never restore an envelope that failed inspection.
    # A new envelope with the old URL on disk cannot send a token to either
    # unreviewed origin. Restore the old pairing if the preferences write fails.
    save_token(path, token, url=settings["url"])
    try:
        save_settings(path, settings)
    except OSError:
        if previous is None:
            envelope.unlink(missing_ok=True)
        else:
            store.write(envelope, previous, private=True)
        raise


TAILNET = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))


def tailnet_name(host):
    return isinstance(host, str) and host.lower().rstrip(".").endswith(".ts.net")


LOOKUP_TIMEOUT = 5


def _lookup(host, port, timeout):
    """getaddrinfo with a deadline: a stuck resolver must not hold the caller longer than `timeout`."""
    found = {}

    def run():
        try:
            found["answers"] = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except Exception as exc:   # handed to the waiting caller below
            found["error"] = exc

    worker = Thread(target=run, name="Hearwire address lookup", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise socket.timeout(f"Looking up the hub address took longer than {timeout} seconds.")
    if "error" in found:
        raise found["error"]
    return found["answers"]


def hub_addresses(host, port, timeout=None):
    """(addresses, tailnet) for a hub name: every DNS answer in resolver order, and True when all of
    them are inside 100.64.0.0/10 or fd7a:115c:a1e0::/48. Raises OSError when the lookup fails."""
    addresses, tailnet = [], True
    for info in _lookup(host, port, LOOKUP_TIMEOUT if timeout is None else timeout):
        text = info[4][0]
        try:
            address = ipaddress.ip_address(text.split("%", 1)[0])
        except ValueError:
            raise OSError("The resolver returned an address that is not an IP address.") from None
        if text not in addresses:
            addresses.append(text)
            tailnet = tailnet and any(address in block for block in TAILNET)
    if not addresses:
        raise OSError("The hub name has no addresses.")
    return addresses, tailnet


def resolves_to_tailnet(host, port, timeout=None):
    """True only when the name resolves, within the timeout, and every answer is a tailnet address."""
    try:
        return hub_addresses(host, port, timeout)[1]
    except (OSError, UnicodeError, ValueError):
        return False


def _tailnet_connection(host):
    """Connect a *.ts.net hub to its DNS answers, each in turn (IPv6 and IPv4), as create_connection would.

    A name whose answers are all tailnet addresses is a private tailnet hub. Otherwise it is treated
    exactly like any other public HTTPS host, which pairing accepted only after the second
    confirmation for public hosts. TLS still checks the name either way."""
    def connect(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None):
        port = address[1]
        lookup = timeout if isinstance(timeout, (int, float)) and 0 < timeout < LOOKUP_TIMEOUT else LOOKUP_TIMEOUT
        try:
            candidates, _tailnet = hub_addresses(host, port, lookup)
        except (OSError, UnicodeError) as exc:
            raise BackendError("The hub's tailnet name could not be looked up from this PC. "
                               "Check that Tailscale is connected on this PC.") from exc
        deadline = time.monotonic() + lookup
        error = None
        for candidate in candidates:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out connecting to the hub.")
            try:
                return socket.create_connection((candidate, port), remaining, source_address)
            except OSError as exc:
                error = exc
        raise error
    return connect


def _connect_hub(address, timeout, source_address=None):
    """Bound public DNS and socket connection attempts."""
    host, port = address
    deadline = time.monotonic() + timeout
    error = OSError("No address for the hub.")
    for family, kind, protocol, _, target in _lookup(host, port, timeout):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Timed out connecting to the hub.")
        stream = socket.socket(family, kind, protocol)
        try:
            stream.settimeout(remaining)
            if source_address:
                stream.bind(source_address)
            stream.connect(target)
            return stream
        except OSError as exc:
            stream.close()
            error = exc
    raise error


def _endpoint(url, local):
    try:
        if not isinstance(url, str):
            raise ValueError
        parsed = urlsplit(url)
        host, port = parsed.hostname, parsed.port
        if (not host or port == 0 or parsed.username is not None or parsed.password is not None
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment
                or any(c.isspace() or not c.isprintable() or c == "\\" for c in url)
                or "?" in url or "#" in url):
            raise ValueError
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = host == "localhost"
        if local and not loopback:
            raise ValueError
        if parsed.scheme != "https" and not (parsed.scheme == "http" and loopback):
            raise ValueError
        return parsed.scheme, host, port
    except ValueError:
        raise BackendError("Use a loopback hub URL locally or an HTTPS URL for a remote hub.") from None


class RemoteBackend:
    def __init__(self, url, token, local=False, *, voice_settings=None):
        self._voice_settings = dict(voice_settings or {})
        self._local_voice = None
        self._local_voice_lock = Lock()
        self._local_voice_closed = False
        self.endpoint = _endpoint(url, local) if url else None
        self._token = token
        self._stream_gate = Lock()
        self._stream_socket = None
        self._shutdown = Event()
        self._active_sockets = set()
        self.pairing_rejected = False
        self.on_pairing_rejected = None

    @property
    def voice_enabled(self):
        return bool(self.endpoint and self._token)

    @property
    def push_enabled(self):
        return self.voice_enabled

    @contextmanager
    def _response(self, path, body=None, content_type="application/json", *, stop=None, method=None, setting=False,
                  receipt_key=None, delivery=False, acknowledgement=False, cancellation=None):
        if self.pairing_rejected:
            raise PairingRejected()
        if self._shutdown.is_set():
            raise CancelledRequest()
        if not self.endpoint or not self._token:
            raise BackendError("Configure a hub URL and pairing token for this operation.")
        scheme, host, port = self.endpoint
        # Direct connections use neither proxy settings nor automatic redirects.
        transport = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        if path.startswith(("/v1/utterance", "/v1/thread/dictate")):
            timeout = 35
        elif path == "/v1/threads":
            timeout = 65  # Starting a thread can wait on the remote machine twice.
        elif (path in ("/v1/events", "/v1/tell", "/v1/thread/message")
              or path == "/v1/wake" and receipt_key
              or path.startswith(("/v1/thread?", "/v1/thread/access?", "/v1/t3/", "/v1/audio/"))
              or path.startswith("/v1/voices/") and path.endswith("/preview.m4a")):
            timeout = 25
        else:
            timeout = 4
        deadline = time.monotonic() + timeout
        conn = transport(host, port, timeout=min(timeout, LOOKUP_TIMEOUT))
        conn._create_connection = _tailnet_connection(host) if tailnet_name(host) else _connect_hub
        stream = timer = None
        try:
            headers = {"Authorization": "Bearer " + self._token}
            if receipt_key is not None:
                if not re.fullmatch(r"[0-9a-f]{32}", receipt_key):
                    raise BackendError("Invalid delivery receipt key.")
                headers["Idempotency-Key"] = receipt_key
            if body is not None:
                headers["Content-Type"] = content_type
            if cancellation is not None and cancellation.cancelled:
                raise CancelledRequest()
            conn.connect()
            conn.auto_open = False
            stream = getattr(conn, "sock", None)
            with self._stream_gate:
                if self.pairing_rejected:
                    raise PairingRejected()
                if self._shutdown.is_set():
                    raise CancelledRequest()
                if stop is not None and stop.is_set():
                    yield None
                    return
                if stream is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("Timed out connecting to the hub.")
                    stream.settimeout(timeout)
                    self._active_sockets.add(stream)
                    if stop is None:
                        timer = Timer(remaining, self._expire_request, args=(stream,))
                        timer.daemon = True
                        timer.start()
                    else:
                        self._stream_socket = stream
                if cancellation is not None:
                    cancellation.begin(stream)
            conn.request(method or ("GET" if body is None else "POST"), path, body=body, headers=headers)
            if stop is not None:
                with self._stream_gate:
                    if stop.is_set() or self.pairing_rejected:
                        yield None
                        return
            with conn.getresponse() as response:
                if response.status == 401:
                    with self._stream_gate:
                        first = not self.pairing_rejected
                        self.pairing_rejected = True
                    if first:
                        self.interrupt_events()
                        if self.on_pairing_rejected is not None:
                            self.on_pairing_rejected()
                    raise PairingRejected()
                if not 200 <= response.status < 300 and not delivery:
                    if setting:
                        try:
                            code = self._object(response.read(4096)).get("code")
                        except (ValueError, TypeError, BackendError):
                            code = None
                        raise SettingError(response.status, code if code in (
                            "language_not_installed", "settings_busy", "voice_unavailable", "language_unavailable") else "")
                    if response.status == 403:
                        raise ScopeError("This PC is limited to its own machine.")
                    if path == "/v1/wake":
                        try:
                            problem = self._object(response.read(4096)).get("error")
                        except (ValueError, TypeError):
                            problem = None
                        if isinstance(problem, str) and problem:
                            safe = problem.replace(self._token, "[pairing code]")
                            raise BackendError("".join(c for c in safe[:300] if c.isprintable()))
                    raise BackendError(f"Hub request failed (HTTP {response.status}).")
                if delivery or acknowledgement:
                    media = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
                    if media != "application/json" or acknowledgement and response.status != 200:
                        raise BackendError("The hub returned an invalid acknowledgement.")
                if self.pairing_rejected:
                    raise PairingRejected()
                if self._shutdown.is_set():
                    raise CancelledRequest()
                yield response
        except (http.client.HTTPException, OSError, ValueError):
            raise BackendError("Hub connection failed or returned invalid data.") from None
        finally:
            if timer is not None:
                timer.cancel()
            if cancellation is not None:
                cancellation.clear_socket()
            with self._stream_gate:
                self._active_sockets.discard(stream)
                if self._stream_socket is stream:
                    self._stream_socket = None
            conn.close()

    def _expire_request(self, stream):
        with self._stream_gate:
            if stream in self._active_sockets:
                interrupt_socket(stream)

    def shutdown(self):
        with self._stream_gate:
            self._shutdown.set()
            for stream in self._active_sockets:
                interrupt_socket(stream)

    def interrupt_events(self):
        with self._stream_gate:
            if self._stream_socket is not None:
                interrupt_socket(self._stream_socket, close=self.pairing_rejected)

    def _json(self, path, obj=None, *, raw_delivery=False, **options):
        body = json_body(obj) if obj is not None else None
        if raw_delivery:
            options["delivery"] = True
        with self._response(path, body, **options) as response:
            limit = 4 * 1024 * 1024
            payload = response.read(limit + 1)
            if len(payload) > limit:
                raise BackendError("The hub response is too large.")
            data = self._object(payload)
            if self.pairing_rejected:
                raise PairingRejected()
            if self._shutdown.is_set():
                raise CancelledRequest()
            if raw_delivery:
                return DeliveryReply(data, response.status)
            return self._delivery_response(response.status, data) if options.get("delivery") else data

    @staticmethod
    def _delivery_response(status, data):
        if status in (200, 202):
            if ((status == 200 or data.get("status") == "queued" or data.get("replayed") is True)
                    and (data.get("status") != "refused" or "receipt" in data)):
                return DeliveryReply(data, status)
            return {"status": "unknown"}
        code = data.get("code")
        if status == 409 and code == "idempotency_conflict":
            return {"status": "refused", "code": "refused"}
        if status == 429 and code == "receipts_full":
            return {"status": "refused", "code": code}
        if "receipt" in data or "replayed" in data:
            receipt = data.get("receipt")
            if isinstance(receipt, dict) and receipt.get("outcome") in ("refused", "unknown"):
                if data.get("replayed") is True or receipt.get("outcome") == "unknown":
                    return data
                if isinstance(data.get("error"), str):
                    return dict(data, status="refused", code=receipt.get("code", "refused"))
            return {"status": "unknown"}
        if not isinstance(data.get("error"), str) or not data["error"] or (
                "code" in data and not isinstance(code, str)):
            return {"status": "unknown"}
        if (status in (400, 401, 403, 404, 410, 413, 422, 429)
                or status == 409
                or status == 503 and code == "receipts_unavailable"):
            defaults = {400: "invalid_input", 401: "authentication_required", 403: "forbidden",
                        404: "not_found", 410: "expired", 413: "body_too_large", 429: "rate_limited"}
            return {"status": "refused", "code": code or defaults.get(status)}
        return {"status": "unknown"}

    @staticmethod
    def _object(data):
        obj = json.loads(data)
        if not isinstance(obj, dict):
            raise BackendError("Expected an object from the hub.")
        return obj

    def state(self):
        return self._json("/v1/state", acknowledgement=True)

    def voice_state(self):
        return self._json("/v1/state", setting=True, acknowledgement=True)

    def check_pairing(self):
        state = self.state()
        device = state.get("you")
        if (not isinstance(device, str) or not store.ID.fullmatch(device)
                or state.get("device_form") not in ("laptop", "desktop")):
            raise BackendError("Use a desktop or laptop pairing code from an up-to-date Hearwire hub.")
        return state

    def sessions(self):
        cards = self._json("/v1/sessions").get("sessions")
        if not isinstance(cards, list) or not all(isinstance(card, dict) for card in cards):
            raise BackendError("Expected a session list from the hub.")
        return cards

    def attention_threads(self, *, snoozed=False):
        if snoozed:
            listing = self._json("/v1/inbox?snoozed=true")
        else:
            filters = {"snoozed": "false", "settled": "false"}
            try:
                listing = self._json("/v1/inbox?" + urlencode(dict(needs_you="true", **filters)), setting=True)
            except SettingError as exc:
                if exc.status == 403:
                    raise ScopeError("This PC is limited to its own machine.") from None
                if exc.status != 400:
                    raise
                listing = self._json("/v1/inbox?" + urlencode(dict(status="needs", **filters)))
        return self._inbox_rows(listing)

    def inbox_thread_state(self, origin, thread):
        if not store.ID.fullmatch(origin) or not store.THREAD.fullmatch(thread):
            raise BackendError("Invalid thread identity.")
        listing = self._json("/v1/inbox?" + urlencode({"origin": origin}))
        rows, _issues = self._inbox_rows(listing)
        return next((row for row in rows if (row["origin"], row["thread"]) == (origin, thread)), None)

    @staticmethod
    def _inbox_rows(listing):
        projects, issues = listing.get("projects"), listing.get("issues")
        invalid = "The hub returned an unreadable inbox listing."
        if not isinstance(projects, list) or not isinstance(issues, list):
            raise BackendError(invalid)
        rows = []
        for project in projects:
            if not isinstance(project, dict) or not isinstance(project.get("threads"), list):
                raise BackendError(invalid)
            pending = list(reversed(project["threads"]))
            while pending:
                row = pending.pop()
                if not isinstance(row, dict):
                    raise BackendError(invalid)
                origin, thread = row.get("origin"), row.get("thread")
                children = row.get("children", [])
                if (not isinstance(origin, str) or not store.ID.fullmatch(origin)
                        or not isinstance(thread, str) or not store.THREAD.fullmatch(thread)
                        or not isinstance(children, list)):
                    raise BackendError(invalid)
                rows.append(row)
                pending.extend(reversed(children))
        return rows, issues

    def thread(self, origin, thread, limit=THREAD_HISTORY_LIMIT):
        """The latest messages of one authorized thread, read on its owning machine.

        The hub's /v1/thread route reads an older or pre-relay T3 thread by its
        native identity (up to 256 ASCII characters, including percent-encoded
        components such as ``command%3Amcp%3A…``), so the thread id is validated
        against the wider ``store.NATIVE_THREAD`` grammar. The origin stays a
        ``store.ID`` machine id. Auxiliary read endpoints (access, detail, lines,
        cards) keep ``store.THREAD`` because their server contracts still require
        it.
        """
        if not store.ID.fullmatch(origin) or not store.NATIVE_THREAD.fullmatch(thread):
            raise BackendError("Invalid thread identity.")
        if not isinstance(limit, int) or not 1 <= limit <= 200:
            limit = THREAD_HISTORY_LIMIT
        query = urlencode({"origin": origin, "thread": thread, "limit": limit, "turns": 1})
        return self._json("/v1/thread?" + query)

    def thread_access(self, origin, thread):
        """Read-only, destination-bound snapshot of the actions this thread can take."""
        if not store.ID.fullmatch(origin) or not store.THREAD.fullmatch(thread):
            raise BackendError("Invalid thread identity.")
        return self._json("/v1/thread/access?" + urlencode({"origin": origin, "thread": thread}))

    def thread_lines(self, origin, thread):
        """The available spoken replies for one thread, each validated to that thread.

        A malformed line, or one naming another origin or thread, is dropped rather
        than offered for replay. The ``audio`` path on every kept line is rebuilt
        from its validated id, so replay downloads from a fixed same-hub address.
        """
        if not store.ID.fullmatch(origin) or not store.THREAD.fullmatch(thread):
            raise BackendError("Invalid thread identity.")
        data = self._json("/v1/inbox/lines?" + urlencode({"origin": origin, "thread": thread}))
        lines = data.get("lines")
        if not isinstance(lines, list):
            raise BackendError("The hub returned an unreadable reply list.")
        return [clip for clip in (validated_reply_line(line, origin, thread) for line in lines)
                if clip is not None]

    def replay(self, line_id, origin=None, thread=None):
        """Confirm one spoken reply is still available and names the reviewed thread.

        ``origin``/``thread``, when given, must match the reply the hub returns, so a
        same-titled sibling can never be replayed in place of the reviewed thread.
        """
        if not store.LINE_ID.fullmatch(line_id):
            raise BackendError("Invalid reply identity.")
        clip = self._json("/v1/inbox/replay", {"id": line_id})
        if (not isinstance(clip, dict) or clip.get("id") != line_id
                or origin is not None and clip.get("origin") != origin
                or thread is not None and clip.get("thread") != thread):
            raise BackendError("The hub returned a different reply.")
        return clip

    def replay_audio(self, line_id):
        """Download one spoken reply from a fixed same-hub path built from its id."""
        if not store.LINE_ID.fullmatch(line_id):
            raise BackendError("Invalid reply identity.")
        path = f"/v1/audio/{line_id}.m4a"
        limit = 4 * 1024 * 1024
        with self._response(path) as response:
            clip = response.read(limit + 1)
        if self.pairing_rejected:
            raise PairingRejected()
        if len(clip) > limit or clip[4:8] != b"ftyp":
            raise BackendError("The hub returned an invalid spoken reply.")
        return clip

    def voice_hints(self):
        if self._voice_settings.get("local_stt", "auto") != "auto" or not self.voice_enabled:
            return None
        try:
            hints = self._json("/v1/stt-hints")
        except PairingRejected:
            raise
        except (BackendError, OSError, http.client.HTTPException):
            return None
        if (hints.get("verification_enabled") is not False or hints.get("language") not in ("en", "es", "ja", "zh")
                or not isinstance(hints.get("names"), list)
                or not all(isinstance(name, str) for name in hints["names"])
                or not isinstance(hints.get("heard_as"), dict)
                or not all(isinstance(value, str) for value in hints["heard_as"].values())):
            return None
        return hints

    def _voice_decoder(self):
        from stt import SpeechToText, options

        with self._local_voice_lock:
            if self._local_voice_closed:
                return None
            if self._local_voice is None:
                try:
                    from listener import cfg
                    settings = {**cfg(), **self._voice_settings}
                except Exception:
                    settings = dict(self._voice_settings)
                self._local_voice = SpeechToText(settings.get("stt_model", "small.en"),
                                                 **options(settings))
            return self._local_voice

    def set_low_resource(self, enabled):
        with self._local_voice_lock:
            self._voice_settings["low_resource"] = enabled
            decoder = self._local_voice
        if decoder is not None:
            from stt import options
            decoder.set_idle_unload(options(self._voice_settings)["idle_unload_s"])

    def close_voice(self):
        with self._local_voice_lock:
            self._local_voice_closed = True
            decoder, self._local_voice = self._local_voice, None
        if decoder is not None:
            decoder.close_in_background()

    def _local_transcription(self, pcm, hints, *, partial=False):
        from stt import ModelUnavailable

        if not hints or self.pairing_rejected:
            return None
        try:
            import numpy

            decoder = self._voice_decoder()
            if decoder is None:
                return None
            audio = numpy.frombuffer(pcm, "<i2").astype(numpy.float32) / 32768
            args = (audio, hints["names"][:12], hints["language"])
            kwargs = {"corrections": hints["heard_as"]}
            if partial:
                return decoder.transcribe_partial_pcm(*args, **kwargs)
            return decoder.transcribe_for_review(*args, **kwargs, wait=False)
        except (ImportError, ModelUnavailable, OSError, RuntimeError, ValueError):
            return None

    def voice_partial(self, pcm, hints):
        return self._local_transcription(pcm, hints, partial=True)

    def recognize_voice(self, pcm, *, cancellation, dictation=None, hint_target=None, hints=None):
        """Use cached local weights when allowed. Return None to use the WAV endpoint."""
        import router_language
        import talkback

        if cancellation.cancelled:
            return None
        if hints is None:
            hints = self.voice_hints()
        decoded = self._local_transcription(pcm, hints)
        if not decoded or cancellation.cancelled:
            return None
        transcript, language, uncertain = decoded
        uncertain = uncertain or router_language.has_controls(transcript)
        transcript = router_language.strip_controls(transcript)
        if not transcript:
            return None  # Let the hub try its configured model.
        if dictation:
            risky = talkback.risky(transcript, language)
            return dict(origin=dictation[0], thread=dictation[1], transcript=transcript, language=language,
                        verification="off", uncertain=uncertain, risky=risky, tripwire_risky=risky,
                        auto_send_voice=hints.get("auto_send_voice"), cooldown_seconds=hints.get("cooldown_seconds"))
        obj = dict(text=transcript, language=language, via="voice", uncertain=uncertain)
        if (isinstance(hint_target, tuple) and len(hint_target) == 2
                and all(isinstance(part, str) and part for part in hint_target)):
            obj["hint_origin"], obj["hint_thread"] = hint_target
        try:
            result = self._json("/v1/route", obj, cancellation=cancellation, delivery=True)
        except CancelledRequest:
            return None
        if result.get("status") == "refused" and result.get("code") in ("verification_required", "not_found"):
            return None
        for field in ("candidates", "sessions"):
            for card in result.get(field, []):
                card["via"] = "voice"
        return result

    def dictate(self, wav, origin, thread, *, language=None, cancellation=None):
        """Transcribe one thread's draft verbatim, without routing the words.

        The hub's ``/v1/thread/dictate`` returns the transcript for exactly
        ``(origin, thread)`` and never suggests another recipient. The response
        identity is re-checked against the request so a same-titled sibling can
        never receive the draft, and a refusal (an unavailable thread, a rejected
        speaker) folds into the ordinary ``{"status", "code"}`` shape the caller
        already interprets.
        """
        if not store.ID.fullmatch(origin) or not store.THREAD.fullmatch(thread):
            raise BackendError("Invalid thread identity.")
        if not 0 < len(wav) <= 4 * 1024 * 1024:
            raise BackendError("WAV capture must be between 1 byte and 4 MiB.")
        query = urlencode({"origin": origin, "thread": thread})
        if language:
            query += "&" + urlencode({"language": language})
        options = {"cancellation": cancellation} if cancellation is not None else {}
        with self._response("/v1/thread/dictate?" + query, wav, "audio/wav", delivery=True,
                            **options) as response:
            limit = 256 * 1024
            payload = response.read(limit + 1)
            if len(payload) > limit:
                raise BackendError("The hub response is too large.")
            data = self._object(payload)
            if self.pairing_rejected:
                raise PairingRejected()
            if response.status != 200:
                return self._delivery_response(response.status, data)
        transcript = data.get("transcript")
        if (data.get("origin") != origin or data.get("thread") != thread
                or not isinstance(transcript, str)):
            raise BackendError("The hub returned a different thread.")
        return data

    def start_thread(self, fields, *, receipt_key=None):
        """Start one thread on a machine with a catalog-listed project, agent and model.

        `fields` carries the origin, catalog revision, project, agent instance, model
        and first message the hub's /v1/threads start path validates. With a
        `receipt_key` the start is idempotent: a repeated or lost attempt resolves to
        the already-created thread through the delivery receipt instead of creating a
        second one. The returned object names the new `origin` and `thread`.
        """
        if receipt_key is None:
            return self._json("/v1/threads", fields)
        body = json_body(fields)
        with self._response("/v1/threads", body, receipt_key=receipt_key, delivery=True) as response:
            limit = 4 * 1024 * 1024
            payload = response.read(limit + 1)
            if len(payload) > limit:
                raise BackendError("The hub response is too large.")
            data = self._object(payload)
            if self.pairing_rejected:
                raise PairingRejected()
            return self._start_response(response.status, data, receipt_key, fields["origin"])

    @staticmethod
    def _start_response(status, data, key, origin):
        """Interpret the /v1/threads contract: a fresh 201 names the thread, and a
        replayed reply resolves to the receipt's already-created thread. Refusals
        keep their structured reason."""
        if data.get("replayed") is True and status in (200, 201):
            destination = started_destination(data.get("receipt"), key, origin)
            if destination is None:
                raise BackendError("The hub did not confirm the new thread yet.")
            return dict(destination, replayed=True)
        if status in (200, 201):
            thread = data.get("thread")
            if data.get("origin") != origin or not isinstance(thread, str) or not store.THREAD.fullmatch(thread):
                raise BackendError("The hub did not confirm the new thread identity.")
            if "receipt" in data:
                destination = started_destination(data["receipt"], key, origin)
                if destination != {"origin": origin, "thread": thread}:
                    raise BackendError("The start receipt did not match the new thread.")
            return data
        if status >= 500:
            raise BackendError("The hub did not confirm the new thread yet.")
        if data.get("replayed") is True:
            result = receipt_result(data.get("receipt"), key, "start", {"origin": origin})
            if result.status != "refused":
                raise BackendError("The hub did not confirm the new thread yet.")
        code = data.get("code")
        if status == 409 and code == "stale_catalog":
            raise StartRefused(code, "The machine's catalog changed. Reopen New thread and try again.")
        if status == 404 and code == "not_found":
            raise StartRefused(code, "That machine is not available to start a thread.")
        problem = data.get("error")
        if isinstance(problem, str) and problem:
            raise StartRefused(code or "refused", "The hub refused the new thread.")
        raise StartRefused(code or "refused", "The hub did not confirm the new thread.")

    def supports_digest(self, origin):
        catalog = self.machine_catalog(origin)
        capabilities = catalog.get("t3Remote")
        features = capabilities.get("features") if isinstance(capabilities, dict) else None
        return isinstance(features, list) and "digest" in features

    def machine_catalog(self, origin):
        return self._json("/v1/machines/" + store.device_id(origin) + "/catalog")

    def machines(self):
        """The machines this desktop is permitted to see, already hub-scoped.

        The hub masks a non-permitted machine's agent/local counts to zero, so this
        list is exactly the set a machine picker should present for thread start."""
        data = self._json("/v1/machines")
        machines = data.get("machines")
        if not isinstance(machines, list) or not all(isinstance(m, dict) for m in machines):
            raise BackendError("Expected a machine list from the hub.")
        return machines

    def history(self, origin, *, cursor=None, archived="active", limit=50):
        """One page of full thread history for one origin (the hub worker's route).

        Contract: ``GET /v1/threads?origin=<id>&archived=active|archived|all&limit=50``
        plus an optional opaque ``cursor``, returning
        ``{origin, archived, threads:[...], nextCursor, hasMore}``. A 403 is a scope
        refusal; a 404 means the route is unavailable on this hub (or the origin is
        missing); a 409 is unsupported; 502/504 are the origin's machine failing.
        """
        if not store.ID.fullmatch(origin):
            raise BackendError("Invalid machine identity.")
        if archived not in ("active", "archived", "all"):
            raise BackendError("Invalid history filter.")
        query = {"origin": origin, "archived": archived, "limit": max(1, min(100, limit))}
        if cursor is not None:
            query["cursor"] = cursor
        try:
            return self._json("/v1/threads?" + urlencode(query))
        except ScopeError:
            raise
        except BackendError as exc:
            message = str(exc)
            if "HTTP 504" in message or "HTTP 502" in message or "HTTP 503" in message:
                raise HistoryOffline("That machine is offline or did not answer in time.") from exc
            if "HTTP 409" in message:
                raise HistoryUnsupported("This hub does not support that history view.") from exc
            message = "Full history is unavailable on this hub."
            if archived != "archived":
                message += " Showing recent threads."
            raise HistoryUnavailable(message) from exc

    def voice_catalog(self):
        return self._json("/v1/voices", setting=True, acknowledgement=True)

    def voice_preview(self, voice, path):
        if (not isinstance(voice, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", voice)
                or path != f"/v1/voices/{voice}/preview.m4a"):
            raise BackendError("Invalid voice preview address.")
        limit = 4 * 1024 * 1024
        with self._response(path, setting=True) as response:
            clip = response.read(limit + 1)
        if self.pairing_rejected:
            raise PairingRejected()
        if len(clip) > limit or clip[4:8] != b"ftyp":
            raise BackendError("The hub returned an invalid voice preview.")
        return clip

    def select_voice(self, voice, agent=None):
        body = {"voice": voice}
        if agent is not None:
            body["agent"] = agent
        return self._json("/v1/voices", body, setting=True, acknowledgement=True)

    def select_language(self, language):
        return self._json("/v1/settings/language", {"language": language}, method="PUT", setting=True,
                          acknowledgement=True)

    def select_summary(self, origin, mode, model=None):
        body = {"mode": mode}
        if model is not None:
            body["model"] = model
        return self._json("/v1/machines/" + store.device_id(origin) + "/summary", body, method="PUT",
                          setting=True, acknowledgement=True)

    def digest(self, origin, speak=False):
        if speak:
            answer = self._json("/v1/t3/digest", {"origin": origin, "confirmed": True}, acknowledgement=True)
            if answer.get("ok") is not True:
                raise BackendError("Couldn't confirm.")
            return answer
        return self._json("/v1/t3/digest?" + urlencode({"origin": origin}))

    def t3_detail(self, origin, thread):
        """Read-only delegated activity and metadata for one authorized T3 thread.

        The hub's ``/v1/t3/detail`` path runs on the machine that owns the thread
        and returns the already-shaped ``subagents`` list (plus messages, activity
        and actions). This is navigation only: no send, playback or mutation.
        """
        if not store.ID.fullmatch(origin) or not store.THREAD.fullmatch(thread):
            raise BackendError("Invalid thread identity.")
        return self._json("/v1/t3/detail?" + urlencode({"origin": origin, "thread": thread}))

    def t3_questions(self, origin, thread):
        """Pending native T3 structured questions for one authorized thread."""
        if not store.ID.fullmatch(origin) or not store.THREAD.fullmatch(thread):
            raise BackendError("Invalid thread identity.")
        data = self._json("/v1/t3/questions?" + urlencode({"origin": origin, "thread": thread}))
        requests = data.get("requests")
        if not isinstance(requests, list):
            raise BackendError("Couldn't read the T3 questions for this thread.")
        return [row for row in requests if isinstance(row, dict)]

    def t3_action(self, origin, thread, action, *, confirmed=True, **fields):
        """Execute a native T3 thread mutation (interrupt, queue, steer, restart, rename, archive, unarchive, answer)."""
        if not store.ID.fullmatch(origin) or not store.THREAD.fullmatch(thread):
            raise BackendError("Invalid thread identity.")
        if action not in ("queue", "steer", "interrupt", "restart", "answer", "archive", "unarchive", "rename"):
            raise BackendError("Unsupported thread action.")
        payload = dict(origin=origin, thread=thread, action=action, confirmed=bool(confirmed), **fields)
        return self._json("/v1/t3/action", payload, acknowledgement=True)

    def t3_photo(self, origin, thread, encoded_jpegs, *, caption="", attempt=None, confirmed=True):
        """Send 1 to 4 compressed JPEG photos (<=72 KB total raw) to a T3 thread."""
        if not store.ID.fullmatch(origin) or not store.THREAD.fullmatch(thread):
            raise BackendError("Invalid thread identity.")
        if not isinstance(encoded_jpegs, (list, tuple)) or not 1 <= len(encoded_jpegs) <= 4:
            raise BackendError("Choose between 1 and 4 photos.")
        import uuid

        attempt_id = attempt if isinstance(attempt, str) and attempt else str(uuid.uuid4())
        payload = dict(origin=origin, thread=thread, attempt=attempt_id, text=caption or "", confirmed=bool(confirmed))
        if len(encoded_jpegs) == 1:
            payload["image"] = encoded_jpegs[0]
        else:
            payload["images"] = list(encoded_jpegs)
        reply = self._json("/v1/t3/photo", payload, raw_delivery=True)
        status = reply.http_status
        if status == 200 and reply.get("ok") is True:
            return reply
        reason = reply.get("error") or reply.get("code")
        if isinstance(reason, str) and reason:
            reason = "".join(char for char in reason.replace(self._token, "[pairing code]")[:300] if char.isprintable())
            message = {
                "photo_unconfirmed": "The hub couldn’t confirm photo delivery. Check the thread before retrying.",
                "photo_prepare_failed": "The thread’s machine couldn’t upload the photos.",
                "photo_runtime": "The thread’s machine can’t send photos in its current mode.",
                "write_refused": "The thread refused the photo send.",
                "unsupported": "This thread or hub doesn’t support this photo send.",
                "forbidden": "This PC is not allowed to send photos to this thread.",
                "not_found": "The requested thread is unavailable.",
            }.get(reason, reason)
            if message:
                raise BackendError(message)
        if status != 200:
            raise BackendError(f"The hub didn’t confirm the photo send (HTTP {status}).")
        raise BackendError("The hub didn’t confirm the photo send.")

    def t3_attachment(self, origin, thread, ref, *, max_bytes=8 * 1024 * 1024):
        """Fetch full attachment bytes across bounded 192 KiB /v1/t3/attachment chunks."""
        if not store.ID.fullmatch(origin) or not store.THREAD.fullmatch(thread):
            raise BackendError("Invalid thread identity.")
        if not isinstance(ref, str) or not ref or len(ref) > 320:
            raise BackendError("Invalid attachment reference.")
        out = bytearray()
        offset = 0
        chunk_max = 192 * 1024
        for _ in range(64):
            query = urlencode({"origin": origin, "thread": thread, "ref": ref, "offset": offset})
            part = self._json("/v1/t3/attachment?" + query)
            encoded = part.get("data")
            if not isinstance(encoded, str) or not encoded:
                break
            raw = base64.b64decode(encoded, validate=True)
            if not raw:
                break
            out.extend(raw)
            if len(out) > max_bytes:
                raise BackendError("Attachment exceeds display limit.")
            offset += len(raw)
            if len(raw) < chunk_max:
                break
        if not out:
            raise BackendError("Attachment is unavailable.")
        return bytes(out)

    def inbox_pin(self, origin, thread, pinned):
        if not store.ID.fullmatch(origin) or not store.THREAD.fullmatch(thread):
            raise BackendError("Invalid thread identity.")
        return self._json("/v1/inbox/pin", {"origin": origin, "thread": thread, "pinned": bool(pinned), "confirmed": True},
                          acknowledgement=True)

    def inbox_settle(self, origin, thread, settled=True):
        if not store.ID.fullmatch(origin) or not store.THREAD.fullmatch(thread):
            raise BackendError("Invalid thread identity.")
        return self._json("/v1/inbox/settle", {"origin": origin, "thread": thread, "settled": bool(settled), "confirmed": True},
                          acknowledgement=True)

    def inbox_snooze(self, origin, thread, until_timestamp):
        if not store.ID.fullmatch(origin) or not store.THREAD.fullmatch(thread):
            raise BackendError("Invalid thread identity.")
        return self._json("/v1/inbox/snooze", {"origin": origin, "thread": thread, "until": float(until_timestamp), "confirmed": True},
                          acknowledgement=True)

    def inbox_seen(self, origin, thread, revision):
        if not store.ID.fullmatch(origin) or not store.THREAD.fullmatch(thread) or not isinstance(revision, str):
            raise BackendError("Invalid thread identity.")
        return self._json("/v1/inbox/seen", {"origin": origin, "thread": thread, "revision": revision},
                          acknowledgement=True)

    def approvals(self):
        """Read pending tool-permission approvals scoped to this desktop."""
        data = self._json("/v1/approvals")
        if not isinstance(data, dict) or not isinstance(data.get("requests"), list):
            raise BackendError("Couldn't read pending approvals.")
        return data

    def answer_approval(self, approval_id, decision):
        """Approve or deny one pending tool-permission request."""
        if not isinstance(approval_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", approval_id):
            raise BackendError("Invalid approval request.")
        if decision not in ("approve", "deny"):
            raise BackendError("Invalid approval decision.")
        return self._json(f"/v1/approvals/{approval_id}/answer",
                          {"decision": decision, "confirmed": True}, acknowledgement=True)

    def speaker(self, id):
        return self._json("/v1/speaker", {"id": id}, acknowledgement=True)

    def pair_phone_status(self):
        data = self._json("/v1/devices/pair-phone", acknowledgement=True)
        if not isinstance(data, dict) or type(data.get("ready")) is not bool:
            raise BackendError("Couldn't check iPhone pairing status.")
        return data

    def pair_phone(self, *, action="mint", replace=True, name="iPhone"):
        body = {"action": action, "replace": bool(replace), "name": name}
        data = self._json("/v1/devices/pair-phone", body, acknowledgement=True)
        if not isinstance(data, dict) or type(data.get("ready")) is not bool:
            raise BackendError("Couldn't generate an iPhone pairing code.")
        return data

    def mute(self, muted):
        return self._json("/v1/mute", {"muted": muted}, acknowledgement=True)

    def skip(self):
        response = self._json("/v1/skip", {}, acknowledgement=True)
        if len(response) != 1 or response.get("ok") is not True:
            raise BackendError("Couldn't confirm the skip")
        return response

    def listening(self, on):
        data = self._json("/v1/listening", {"on": on}, acknowledgement=True)
        if data.get("ok") is not True or "holding" in data and data["holding"] is not on:
            raise BackendError("The hub did not confirm the listening setting.")
        return data

    def claim(self, window_id):
        return self._json("/v1/reply-window/claim", {"window_id": window_id}, acknowledgement=True)

    def question_detail(self, card, target):
        path = "/v1/cards/" + store.device_id(card)
        answer = self._json(path, acknowledgement=True)
        if (answer.get("id") != card or answer.get("origin") != target["origin"]
                or answer.get("thread") != target["thread"]
                or answer.get("state") not in ("pending", "answered", "expired", "cancelled")):
            raise BackendError("Couldn't check the question.")
        return answer

    def question_status(self, card, target):
        return self.question_detail(card, target)["state"]

    def thread_questions(self, origin, thread):
        if not store.ID.fullmatch(origin) or not store.THREAD.fullmatch(thread):
            raise BackendError("Invalid thread identity.")
        data = self._json("/v1/cards?" + urlencode({"origin": origin, "thread": thread}))
        cards = data.get("cards")
        if not isinstance(cards, list):
            raise BackendError("Couldn't read the questions for this thread.")
        questions = []
        for message in cards:
            if not isinstance(message, dict) or not isinstance(message.get("content"), list):
                raise BackendError("Unreadable card in this thread.")
            for block in message["content"]:
                if not isinstance(block, dict) or block.get("type") != "ask":
                    continue
                card = message.get("id")
                options = block.get("options")
                if (not isinstance(card, str) or not store.ID.fullmatch(card)
                        or not isinstance(options, list) or not 2 <= len(options) <= 8
                        or not all(isinstance(option, str) and option for option in options)
                        or not isinstance(block.get("question"), str)
                        or block.get("state") not in ("pending", "answered", "expired", "cancelled")):
                    raise BackendError("Unreadable question in this thread.")
                questions.append(dict(block, id=card, origin=origin, thread=thread))
        return questions

    def answer_question(self, question, index, request_id):
        card = question["id"]
        detail = self.question_detail(card, question)
        if detail["state"] != "pending":
            return detail["state"]
        message = detail.get("message")
        if not isinstance(message, dict) or message.get("id") != card:
            raise BackendError("Couldn't verify the question.")
        blocks = message.get("content")
        if not isinstance(blocks, list) or not any(
                isinstance(block, dict) and block.get("type") == "ask"
                and block.get("question") == question["question"] and block.get("options") == question["options"]
                for block in blocks):
            raise BackendError("The question changed. Review its choices again.")
        body = dict(origin=question["origin"], thread=question["thread"], index=index,
                    requestId=request_id, confirmed=True)
        result = self._json("/v1/cards/" + store.device_id(card) + "/answer", body, acknowledgement=True)
        if result.get("id") != card or result.get("state") != "answered" or result.get("index") != index:
            raise BackendError("Couldn't confirm the answer. Refresh to see the current state.")
        return result["state"]

    def cancel_claim(self, window_id):
        result = self._json("/v1/reply-window/cancel", {"window_id": window_id}, acknowledgement=True)
        if result.get("ok") is not True:
            raise BackendError("Could not close the reply window.")

    def reply_windows(self, enabled, seconds):
        return self._json("/v1/settings/reply-window", {"enabled": enabled, "window_s": seconds})

    def utterance(self, wav, reply_to=None, window_id=None, *, receipt_key=None, cancellation=None, hint_target=None):
        if not 0 < len(wav) <= 4 * 1024 * 1024:
            raise BackendError("WAV capture must be between 1 byte and 4 MiB.")
        path = "/v1/utterance"
        if reply_to is not None or window_id is not None:
            if not reply_to or not window_id:
                raise BackendError("A window reply needs both thread and window IDs.")
            path += "?" + urlencode({"reply_to": reply_to, "window_id": window_id})
        elif hint_target:
            path += "?" + urlencode(dict(zip(("hint_origin", "hint_thread"), hint_target)))
        with self._response(path, wav, "audio/wav", receipt_key=receipt_key, delivery=True,
                            cancellation=cancellation) as response:
            if response.status == 202:
                raise BackendError("The hub returned an invalid transcription response.")
            suggestion = self._delivery_response(response.status, self._object(response.read(256 * 1024)))
            if self.pairing_rejected:
                raise PairingRejected()
            # A confirmed suggestion must retain voice attribution even if the
            # user picks a different card from the suggestion's session list.
            for field in ("candidates", "sessions"):
                cards = suggestion.get(field)
                if isinstance(cards, list):
                    for card in cards:
                        if isinstance(card, dict):
                            card["via"] = "voice"
            return suggestion

    def tell(self, target, message, language=None, *, confirmed=False, receipt_key=None, cancellation=None):
        options = {"cancellation": cancellation} if cancellation is not None else {}
        return self._json("/v1/tell", tell_payload(target, message, language, confirmed),
                          receipt_key=receipt_key, delivery=True, **options)

    def send_dictation(self, target, message, language, *, confirmed=False, uncertain=False,
                       receipt_key=None, cancellation=None):
        payload = tell_payload(dict(target, via="voice"), message, language, confirmed)
        if uncertain and not confirmed:
            payload["uncertain"] = True
        return self._json("/v1/thread/message", payload, receipt_key=receipt_key,
                          delivery=True, cancellation=cancellation)

    def delivery_receipt(self, key):
        if not re.fullmatch(r"[0-9a-f]{32}", key):
            raise BackendError("Invalid delivery receipt key.")
        deadline = time.monotonic() + RECEIPT_SECONDS
        cancellation = RequestCancellation(lambda: time.monotonic() < deadline)
        result = Future()

        def read():
            try:
                answer = self._json("/v1/delivery-receipts/" + key, acknowledgement=True, cancellation=cancellation)
            except Exception as exc:
                result.set_exception(exc)
            else:
                result.set_result(answer)

        # An inactivity timeout cannot bound a slowly arriving reply or DNS resolution.
        Thread(target=read, name="Hearwire receipt read", daemon=True).start()
        try:
            answer = result.result(timeout=max(0, deadline - time.monotonic()))
            if time.monotonic() < deadline:
                return answer
        except TimeoutError:
            pass
        cancellation.cancel()
        raise BackendError("The hub did not confirm the request in time.")

    def events(self, stop):
        if stop.is_set():
            return
        with self._response("/v1/events", stop=stop) as response:
            kind, data = "message", []
            size = 0
            while not stop.is_set() and not self.pairing_rejected:
                line = response.readline(1024 * 1024 + 1)
                if not line or stop.is_set() or self.pairing_rejected:
                    return
                size += len(line)
                if size > 4 * 1024 * 1024 or len(line) > 1024 * 1024:
                    raise BackendError("The hub sent an oversized event.")
                line = line.decode("utf-8").rstrip("\r\n")
                if not line:
                    if data:
                        yield kind, self._object("\n".join(data))
                    kind, data = "message", []
                    size = 0
                else:
                    field, _, value = line.partition(":")
                    if field == "event":
                        kind = value.removeprefix(" ")
                    elif field == "data":
                        data.append(value.removeprefix(" "))


class LocalBackend(RemoteBackend):
    def __init__(self, root, device, url, token, *, voice_settings=None):
        super().__init__(url, token, local=True, voice_settings=voice_settings)
        self.root, self.device = Path(root), device
        self.speaker_root = None
        self._voice_lock = Lock()
        self._voice_closed = False
        self._recognizer = self._verifier = None

    def close_voice(self):
        super().close_voice()
        with self._voice_lock:
            self._voice_closed = True
            recognizer = self._recognizer
            self._recognizer = self._verifier = None
        if recognizer:
            recognizer[1].close_in_background()

    def set_low_resource(self, enabled):
        super().set_low_resource(enabled)
        with self._voice_lock:
            recognizer = self._recognizer
        if recognizer is not None:
            from stt import options
            recognizer[1].set_idle_unload(options(self._voice_settings)["idle_unload_s"])

    @property
    def push_enabled(self):
        from importlib.util import find_spec

        return self.voice_enabled or (self.speaker_root is not None and all(
            find_spec(name) is not None for name in ("faster_whisper", "sounddevice", "numpy")))

    def utterance(self, wav, reply_to=None, window_id=None, *, receipt_key=None, cancellation=None, hint_target=None):
        if self.voice_enabled or not self.push_enabled or reply_to is not None or window_id is not None:
            options = {"receipt_key": receipt_key} if receipt_key else {}
            if cancellation is not None:
                options["cancellation"] = cancellation
            if hint_target:
                options["hint_target"] = hint_target
            return super().utterance(wav, reply_to, window_id, **options)

        if cancellation is not None:
            cancellation.begin()
        import io
        import wave

        import numpy as np

        from listener import cfg
        import router_language
        from speech_input import session_names
        from speaker_verification import SpeakerVerification, VerificationUnavailable
        from stt import ModelUnavailable, SpeechToText, options
        import talkback
        from wake_cli import profile_root
        from wake_remote import hold_active, set_hold

        if not 0 < len(wav) <= 4 * 1024 * 1024:
            raise BackendError("Invalid voice capture.")
        with wave.open(io.BytesIO(wav), "rb") as source:
            if (source.getframerate(), source.getsampwidth(), source.getnchannels()) != (16000, 2, 1):
                raise BackendError("Invalid voice capture format.")
            count = source.getnframes()
            data = source.readframes(count)
            if not 0 < count <= 30 * 16000 or len(data) != count * 2:
                raise BackendError("Invalid voice capture length.")
            pcm = np.frombuffer(data, "<i2").astype(np.float32) / 32768
        try:
            root = profile_root()
            with self._voice_lock:
                if self._voice_closed:
                    raise BackendError("Local voice capture has closed.")
                if self._verifier is None or self._verifier[0] != root:
                    self._verifier = root, SpeakerVerification(root)
                verifier = self._verifier[1]
            verification = verifier.verify_pcm(pcm)
        except VerificationUnavailable:
            raise BackendError("Local speaker verification is unavailable.") from None
        if verification in ("reject", "borderline"):
            set_hold(self.root, self.device)
        if verification == "reject":
            return dict(talkback.suggest("", []), verification="reject")
        sessions = self._live()
        names = session_names(sessions, hint_target)
        try:
            with self._voice_lock:
                if self._voice_closed:
                    raise BackendError("Local voice capture has closed.")
                settings = {**cfg(), **self._voice_settings}
                recognition = options(settings)
                model = (settings.get("stt_model", "small.en"), settings.get("language", "en"),
                         settings.get("stt_language_detection") is True)
                key = model, recognition
                if self._recognizer is None or self._recognizer[0] != key:
                    if self._recognizer is not None:
                        self._recognizer[1].unload()
                    self._recognizer = key, SpeechToText(*model, **recognition)
                decoder = self._recognizer[1]
            text, language, uncertain = decoder.transcribe_for_review(pcm, names)
        except (ImportError, ModelUnavailable):
            raise BackendError("Install the local dictation model to use push-to-talk.") from None
        cleaned = router_language.strip_controls(text)
        uncertain_input = uncertain or router_language.has_controls(text) or verification == "borderline"
        held = hold_active(self.root, self.device)
        if not uncertain_input and not held and talkback.is_skip(cleaned):
            self.skip()
            result = talkback.skip_result(cleaned)
        else:
            result = talkback.suggest(cleaned, sessions)
        risky = result["risky"] or uncertain_input or held
        for field in ("candidates", "sessions"):
            for card in result[field]:
                card["via"] = "voice"
        return dict(result, verification=verification, language=language, auto_send_voice=False,
                    tripwire_risky=risky, risky=risky, uncertain=uncertain)

    def state(self):
        if self.voice_enabled:
            return super().state()
        state = dict(store.inspect(self.root), you=self.device, recent=[])
        until = self.local_playback_until(state, time.time())
        if until:
            state["speaking"] = {"active": True, "until": until}
            for device in state["devices"]:
                if device["id"] == self.device:
                    device["online"] = True
        return state

    def local_playback_until(self, state, now):
        if self.voice_enabled or self.speaker_root is None or state.get("speaker") != self.device or (
                state.get("muted") is True):
            return 0
        try:
            heartbeat = (self.speaker_root / "heartbeat").stat().st_mtime
            if 0 <= now - heartbeat < 6 and (self.speaker_root / "speaking").is_file():
                return heartbeat + 6
        except OSError:
            pass
        return 0

    def _live(self):
        import talkback

        now = time.time()
        return [s for s in store.sessions(self.root)
                if s["origin"] == self.device and now - s["at"] <= talkback.LIVE_S]

    def _has_cross_machine_access(self):
        import device_scope

        return self.voice_enabled and device_scope.origin_limit(self.device, desktop=True) is None

    def _require_cross_machine_access(self):
        if not self._has_cross_machine_access():
            raise BackendError("Other machines require hub permission and a paired desktop token.")

    def sessions(self):
        import talkback

        if self._has_cross_machine_access():
            return super().sessions()
        return [talkback.card(s) for s in self._live()]

    def _target(self, origin, thread):
        if origin != self.device:
            raise BackendError("Foreign sessions must be accessed through the hub.")
        for s in self._live():
            if (s["origin"], s["thread"]) == (origin, thread):
                return s
        raise BackendError("That session is no longer live.")

    def speaker(self, id):
        if self.voice_enabled:
            return super().speaker(id)
        store.change(self.root, "switch", id)
        return self.state()

    def pair_phone_status(self):
        if self.voice_enabled:
            return super().pair_phone_status()
        import phone_pair

        return phone_pair.phone_pairing_status(local_owner=True)

    def pair_phone(self, *, action="mint", replace=True, name="iPhone"):
        if self.voice_enabled:
            return super().pair_phone(action=action, replace=replace, name=name)
        import phone_pair

        if action == "enable_https":
            try:
                phone_pair.enable_tailscale_https()
            except ValueError as exc:
                raise BackendError(str(exc)) from None
        status = phone_pair.phone_pairing_status(local_owner=True)
        if not status.get("ready"):
            return status
        try:
            return phone_pair.mint_phone_pairing(
                self.root, hub_url=status["hub_url"], name=name, form="phone", replace=bool(replace)
            )
        except ValueError as exc:
            raise BackendError(str(exc)) from None

    def mute(self, muted):
        if self.voice_enabled:
            return super().mute(muted)
        store.change(self.root, "mute" if muted else "unmute")
        return self.state()

    def _control(self, **fields):
        store.append_event(self.root, dict(hook_event_name="Control", **fields))
        return {"ok": True}

    def skip(self):
        if self.voice_enabled:
            return super().skip()
        from desktop_control import route_skip

        route_skip(self.root, self.device, self.speaker_root, direct=True)
        return {"ok": True}

    def listening(self, on):
        from desktop_control import speaker_hold

        if self.speaker_root:
            speaker_hold(self.speaker_root / "hold", {"on": on})
        return self._control(control="hold", on=on, ttl=65)

    def tell(self, target, message, language=None, *, confirmed=False, wake_draft=None, receipt_key=None,
             cancellation=None):
        import router_language
        import talkback
        from language import detect_language
        from speech_input import request_language
        from wake_remote import auto_send_enabled, can_auto_send, hold_active

        if router_language.has_controls(message):
            raise BackendError("Voice and typed messages must be a single line.")
        via = "typed" if target.get("via", "text") == "text" else "voice"
        if confirmed is not True and (
                talkback.risky(message, language) or hold_active(self.root, self.device)
                or (wake_draft is not None and not can_auto_send(wake_draft, auto_send_voice=auto_send_enabled()))
                or (wake_draft is None and via == "voice" and not auto_send_enabled())):
            raise BackendError("Confirm this message before sending.")
        if target["origin"] != self.device:
            self._require_cross_machine_access()
            if wake_draft is not None:
                raise BackendError("Foreign wake drafts require the hub's wake handoff.")
        if receipt_key is not None or target["origin"] != self.device:
            options = {"receipt_key": receipt_key} if receipt_key is not None else {}
            if cancellation is not None:
                options["cancellation"] = cancellation
            return super().tell(target, message, language, confirmed=confirmed, **options)
        session = self._target(target["origin"], target["thread"])
        if not talkback.route_kind(session):
            raise BackendError("That session cannot receive messages.")
        record = talkback.record_for(session, message.strip(), via)
        record.update(mic=self.device, language=request_language(language) or detect_language(message, "en"))
        if cancellation is not None:
            cancellation.begin()
        result = store.talk(self.root, "send", json.dumps(record))
        return dict(result, target=record["target"], language=record["language"])


def make_backend(settings, token, device, local_root):
    url = settings.get("url") or settings.get("hub_url")
    mode = settings.get("mode", "local")
    if mode == "local":
        return LocalBackend(local_root, device, url, token, voice_settings=settings)
    if mode == "remote":
        return RemoteBackend(url, token, voice_settings=settings)
    raise BackendError("Unknown hub connection mode.")
