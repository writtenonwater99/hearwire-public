"""A bounded, origin-pinned connection to the owner's hub."""
import http.client
import ipaddress
import json
import re
import socket
import ssl
from urllib.parse import urlsplit

from mcp_server import ToolError


_TAILNET = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
_TOKEN = re.compile(r"[A-Za-z0-9_-]{32,256}")
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.){2,}ts\.net", re.ASCII)
MAX_REPLY = 256 * 1024
SECRET_ERRORS = {"not_enabled", "rate_limited", "no_answer_device", "not_found", "already_resolved",
                 "lockdown_required", "authentication_required"}


def _address(host):
    try:
        if "%" not in host:
            return ipaddress.ip_address(host)
    except ValueError:
        pass
    return None


def _tailnet(addr):
    return addr is not None and any(addr in network for network in _TAILNET)


class Transport:
    def __init__(self, url, token):
        if not isinstance(url, str) or any(ord(c) <= 32 or ord(c) >= 127 for c in url):
            raise ValueError("invalid hub address")
        parsed = urlsplit(url)
        self.host = parsed.hostname or ""
        addr = _address(self.host)
        loopback = addr is not None and addr.is_loopback
        if (parsed.path not in ("", "/") or parsed.query or parsed.fragment or parsed.username is not None
                or parsed.scheme not in ("http", "https")
                or (not loopback and not _tailnet(addr) and not _HOST.fullmatch(self.host))
                or (parsed.scheme != "https" and not loopback)):
            raise ValueError("hub must use numerical loopback or tailnet HTTPS")
        self.tls = parsed.scheme == "https"
        self.port = parsed.port or (443 if self.tls else 80)
        if parsed.port == 0 or not isinstance(token, str) or not _TOKEN.fullmatch(token):
            raise ValueError("invalid relay credentials")
        self.token = token
        self.context = ssl.create_default_context() if self.tls else None

    def _connect(self, _address_pair, timeout, source_address):
        # Pin the socket to a validated answer while retaining the TLS hostname.
        addr = _address(self.host)
        if addr is None:
            answers = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
            addresses = [_address(info[4][0]) for info in answers]
            if not addresses or not all(map(_tailnet, addresses)):
                raise OSError("hub DNS did not resolve exclusively to tailnet addresses")
            addr = addresses[0]
        return socket.create_connection((str(addr), self.port), timeout, source_address)

    def request(self, method, path, body=None, *, media=None, thread=None, conversation=False):
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}
        if conversation and path == "session":
            headers["X-Hearwire-Conversation"] = "1"
        if isinstance(body, dict):
            body = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf8")
            media = "application/json"
        if path == "photo-inbox":
            headers["X-Hearwire-Photo-Group"] = "1"
        if media:
            headers["Content-Type"] = media
        if thread:
            headers["X-Hearwire-Thread"] = thread
        if self.tls:
            conn = http.client.HTTPSConnection(self.host, self.port, timeout=4, context=self.context)
        else:
            conn = http.client.HTTPConnection(self.host, self.port, timeout=4)
        conn._create_connection = self._connect
        try:
            conn.request(method, "/v1/relay/" + path, body=body, headers=headers)
            with conn.getresponse() as response:
                raw = response.read(MAX_REPLY + 1)
                if len(raw) > MAX_REPLY:
                    raise ValueError("large relay response")
                result = json.loads(raw)
                if not isinstance(result, dict):
                    raise ValueError("invalid relay response")
                if response.status not in (200, 201, 202):
                    code = result.get("code")
                    if path == "managed" and response.status in (400, 404, 409, 422):
                        raise ToolError("managed_refused", "The hub could not accept this managed conversation operation.")
                    secret_error = (path.split("/", 1)[0] == "secret-requests"
                                    and isinstance(code, str) and code in SECRET_ERRORS)
                    missing_decoder = path == "photo-inbox" and code == "image_decoder_unavailable"
                    if not secret_error and not missing_decoder and code not in ("invalid_input", "forbidden", "expired", "unsupported_runtime", "busy"):
                        code = {401: "forbidden", 403: "forbidden", 410: "expired"}.get(response.status, "unavailable")
                    raise ToolError(code, "The paired hub could not complete that request.")
                return result
        except (OSError, ValueError, http.client.HTTPException) as exc:
            if isinstance(exc, ToolError):
                raise
            raise ToolError("unavailable", "The paired hub is unavailable.") from None
        finally:
            conn.close()
