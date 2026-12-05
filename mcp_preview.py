"""Offline link admission and a same-machine, plain-text preview lease.

A trusted adapter must allocate one distinct paired-peer-only TLS listener per
lease, verify the TLS origin, and close the lease on disconnect/revocation.
There is no installed listener or remote tunnel. Keep browser previews disabled.
"""

import hashlib
import hmac
import http.client
import ipaddress
import json
import re
import secrets
import socket
import threading
import time
from urllib.parse import urlsplit

_MAX_BODY = 64 * 1024
_V6_UNICAST = ipaddress.IPv6Network("2000::/3")
_NAME = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}\Z")
_PATH = re.compile(r"/[A-Za-z0-9._~/-]*\Z")
_RESERVED = {2375, 2376, 3790, 5432, 5900, 6379, 6443, 8001, 8443, 9222, 11434, 27017}


class PreviewError(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _split(url):
    if (not isinstance(url, str) or len(url) > 2048 or not url.isascii()
            or any(ord(c) <= 32 or ord(c) == 127 for c in url)
            or any(c in url for c in "\\@?#%")):
        raise PreviewError("invalid_url")
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        raise PreviewError("invalid_url") from None
    if not host:
        raise PreviewError("invalid_url")
    authority = f"[{host}]" if ":" in host else host
    if port is not None:
        authority += f":{port}"
    if authority != parts.netloc.lower():
        raise PreviewError("invalid_url")
    path = parts.path or "/"
    if (not _PATH.fullmatch(path) or "//" in path or
            any(s in (".", "..", ".hearwire") for s in path.lower().split("/"))):
        raise PreviewError("invalid_url")
    return parts, host, port, path


def classify_url(url, *, approved_ports=(), allow_external=False, external_hosts=()):
    """Policies are owner inputs. No DNS lookups. External cards are display-only.

    DNS names require exact owner approval as well as the external switch.
    This bounded subset accepts paths only (no queries, fragments or escapes).
    """
    parts, host, port, path = _split(url)
    if parts.scheme == "http" and host in ("localhost", "127.0.0.1", "::1"):
        if (port is None or port < 1024 or port in _RESERVED or
                not any(type(p) is int and p == port for p in approved_ports)):
            raise PreviewError("port_not_approved")
        return {"kind": "local", "host": "::1" if host == "::1" else "127.0.0.1",
                "port": port, "path": path}
    if parts.scheme != "https" or port not in (None, 443):
        raise PreviewError("invalid_url")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if (not _NAME.fullmatch(host) or len(host) > 253 or
                host.endswith((".localhost", ".local", ".internal", ".lan", ".home",
                               ".onion", ".test", ".invalid", ".arpa", ".ts.net")) or
                isinstance(external_hosts, str) or host not in external_hosts):
            raise PreviewError("external_host_not_approved")
    else:
        if (not ip.is_global or ip.is_multicast or ip.is_reserved or
                (ip.version == 6 and (ip not in _V6_UNICAST or ip.sixtofour or ip.teredo))):
            raise PreviewError("invalid_url")
    if allow_external is not True:
        raise PreviewError("external_disabled")
    return {"kind": "external", "url": url}


def _read_text(host, port, path):
    """Connect directly to the pinned literal, without proxies or redirects."""
    conn = http.client.HTTPConnection(host, port, timeout=3)
    timer = None
    try:
        conn.connect()
        sock = conn.sock

        def interrupt():
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        timer = threading.Timer(4, interrupt)
        timer.start()
        conn.request("GET", path, headers={"Accept": "text/plain", "Connection": "close"})
        with conn.getresponse() as response:
            if (response.status != 200 or response.getheader("Location") is not None or
                    response.getheader("Content-Encoding") is not None or
                    response.headers.get_content_type() != "text/plain" or
                    len(response.headers.get_all("Content-Type", [])) != 1):
                raise PreviewError("unsupported_content")
            # Require explicit framing so timeout/early EOF cannot truncate silently.
            length = response.getheader("Content-Length", "")
            if (not re.fullmatch(r"[0-9]{1,5}", length) or int(length) > _MAX_BODY or
                    response.getheader("Transfer-Encoding") is not None):
                raise PreviewError("unsupported_content")
            body = response.read(int(length))
            if len(body) != int(length):
                raise PreviewError("upstream_unavailable")
            return body.decode("utf-8")
    except (OSError, http.client.HTTPException, UnicodeError):
        raise PreviewError("upstream_unavailable") from None
    finally:
        if timer is not None:
            timer.cancel()
        conn.close()


def _digest(token):
    return hashlib.sha256(token.encode("ascii")).digest()


class TextPreviewLease:
    """Single lease in a broker-owned local process. Only native text is supported.

    The control adapter authenticates the paired caller and must pass its
    authorized (machine, thread) tuple to open(). The TLS adapter supplies the
    verified listener origin, never an Origin or forwarded-host request header.
    """

    def __init__(self, url, *, approved_ports, origin, control_origin, binding,
                 clock=time.monotonic):
        target = classify_url(url, approved_ports=approved_ports)
        parts, host, port, _ = _split(origin)
        control, control_host, control_port, _ = _split(control_origin)
        if (target["kind"] != "local" or parts.scheme != "https" or
                not _NAME.fullmatch(host) or not host.endswith(".ts.net") or
                not port or port < 1024 or parts.path or host == control_host or
                control.scheme not in ("http", "https") or target["port"] == control_port or
                not isinstance(binding, tuple) or len(binding) != 2 or
                not all(isinstance(v, str) and v for v in binding)):
            raise PreviewError("unsupported_runtime")
        self._origin = origin
        self._binding = binding
        self._target = target
        self._clock = clock
        self._created = self._active = clock()
        self._ticket = self._cookie = None
        self._closed = self._busy = False
        self._lock = threading.Lock()

    def _live(self):
        now = self._clock()
        if self._closed or now - self._created >= 3600 or now - self._active >= 600:
            self._closed = True
            self._ticket = self._cookie = None
            raise PreviewError("gone")
        return now

    def open(self, binding):
        with self._lock:
            now = self._live()
            if self._binding != binding:
                raise PreviewError("forbidden")
            ticket = secrets.token_urlsafe(32)
            self._ticket = _digest(ticket)
            self._ticket_until = now + 20
            self._active = now
            self._cookie = None
            return {"origin": self._origin, "ticket": ticket,
                    "path": self._target["path"], "expiresIn": 20}

    def exchange(self, listener_origin, ticket):
        """Native POST /.hearwire/open only. Return the complete Set-Cookie value."""
        with self._lock:
            now = self._live()
            if (listener_origin != self._origin or not self._ticket or
                    now >= self._ticket_until or not self._matches(ticket, self._ticket)):
                raise PreviewError("forbidden")
            self._ticket = None
            cookie = secrets.token_urlsafe(32)
            self._cookie = _digest(cookie)
            return f"__Host-hw={cookie}; Secure; HttpOnly; SameSite=Strict; Path=/"

    @staticmethod
    def _matches(token, digest):
        return (isinstance(token, str) and re.fullmatch(r"[A-Za-z0-9_-]{43}", token)
                and hmac.compare_digest(_digest(token), digest))

    def read(self, listener_origin, cookie, method, path):
        """Return decoded text for native rendering; no caller headers go upstream."""
        with self._lock:
            now = self._live()
            if (listener_origin != self._origin or not self._cookie or
                    not self._matches(cookie, self._cookie)):
                raise PreviewError("forbidden")
            if method != "GET" or path != self._target["path"]:
                raise PreviewError("unsupported_request")
            if self._busy:
                raise PreviewError("busy")
            self._active = now
            self._busy = True
        try:
            body = _read_text(self._target["host"], self._target["port"], path)
            with self._lock:
                self._live()
                if not self._cookie or not self._matches(cookie, self._cookie):
                    raise PreviewError("forbidden")
                return body
        finally:
            with self._lock:
                self._busy = False

    def close(self):
        with self._lock:
            self._closed = True
            self._ticket = self._cookie = None

    def handle(self, listener_origin, method, path, headers, body=b""):
        """TLS adapter entry point. Supply raw header pairs and exact request target.

        Adapter enforces header/body limits before buffering, paired-peer ACL,
        trusted TLS and one listener per lease. Never mount on the hub router.
        Errors are PreviewError codes, with gone mapped to HTTP 410.
        """

        if listener_origin != self._origin or body:
            raise PreviewError("forbidden")
        fields = {}
        for name, value in headers:
            key = name.lower()
            if key in fields or "\r" in value or "\n" in value:
                raise PreviewError("unsupported_request")
            fields[key] = value
        if (fields.get("host") != urlsplit(self._origin).netloc or
                fields.get("origin", self._origin) != self._origin or
                fields.get("content-length", "0") != "0" or
                {"upgrade", "transfer-encoding", "service-worker"} & fields.keys()):
            raise PreviewError("forbidden")
        out = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
               "Content-Security-Policy": "default-src 'none'; sandbox",
               "Referrer-Policy": "no-referrer"}
        if path == "/.hearwire/open":
            auth = fields.get("authorization", "")
            if method != "POST" or not auth.startswith("Preview "):
                raise PreviewError("forbidden")
            out["Set-Cookie"] = self.exchange(listener_origin, auth[8:])
            return 204, out, b""
        cookie = fields.get("cookie", "")
        if not cookie.startswith("__Host-hw=") or "authorization" in fields:
            raise PreviewError("forbidden")
        content = self.read(listener_origin, cookie[10:], method, path)
        out["Content-Type"] = "application/json"
        return 200, out, json.dumps({"text": content}).encode("ascii")
