"""Validate the URL before issuing a pairing token."""
import ipaddress
import sys
from urllib.parse import urlsplit


def checked_url(value, form=None, *, require_remote=False):
    url = value or "http://127.0.0.1:3790"
    message = "Set hub_url to an HTTPS origin without a path. HTTP is allowed only on loopback."
    if not isinstance(url, str) or any(c.isspace() or ord(c) < 32 or c == "\\" for c in url):
        raise ValueError(message)
    try:
        parsed = urlsplit(url)
        host, port = parsed.hostname, parsed.port
    except ValueError:
        raise ValueError(message) from None
    if not host or parsed.username is not None or parsed.path or "?" in url or "#" in url or port == 0:
        raise ValueError(message)
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host == "localhost"
    if parsed.scheme != "https" and not (parsed.scheme == "http" and loopback):
        raise ValueError(message)
    if loopback and require_remote:
        raise ValueError("Set hub_url to the hub's reachable HTTPS address before pairing a phone or tablet.")
    if loopback and form is not None:
        device = "A phone or tablet" if form in ("phone", "tablet") else "Another machine"
        print(f"Warning: hub_url points to loopback. {device} cannot reach this hub. "
              "Set hub_url to the hub's HTTPS address before scanning the pairing code.", file=sys.stderr)
    return url
