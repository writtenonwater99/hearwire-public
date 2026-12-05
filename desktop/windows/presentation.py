"""Pairing input and plain-text presentation shared by tray windows."""
import ipaddress
import re
import unicodedata
from urllib.parse import parse_qs, urlsplit

from .backend import BackendError, _endpoint
from .backend import resolves_to_tailnet as hub_resolves_to_tailnet

TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
PRIVATE = tuple(ipaddress.ip_network(block) for block in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
    "100.64.0.0/10", "fd7a:115c:a1e0::/48",
))
DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def canonical_origin(address):
    scheme, host, port = _endpoint(address, False)
    # Display exactly the network origin the transport will use.
    host = f"[{host}]" if ":" in host else host.encode("idna").decode("ascii")
    return f"{scheme}://{host}" + (f":{port}" if port else "")


def pairing_details(paste, address):
    paste = paste.strip()
    address = address.strip()
    if len(paste) > 4096 or len(address) > 2048:
        raise BackendError("The pairing link or hub address is too long.")
    if paste.startswith("hearwire://"):
        try:
            if any(c.isspace() or not c.isprintable() for c in paste):
                raise ValueError
            link = urlsplit(paste)
            if link.netloc != "pair" or link.path or link.fragment:
                raise ValueError
            values = parse_qs(link.query, strict_parsing=True, max_num_fields=2)
            if values.keys() != {"url", "token"} or any(len(items) != 1 for items in values.values()):
                raise ValueError
            address, paste = values["url"][0], values["token"][0]
        except ValueError:
            raise BackendError("Paste the complete Hearwire pairing link.") from None
    if not TOKEN.fullmatch(paste):
        raise BackendError("Paste a Hearwire pairing link or its 43-character code.")
    return canonical_origin(address), paste


def classify_host(origin):
    """Classify the reviewed spelling without querying DNS."""
    host = urlsplit(origin).hostname
    if host in ("localhost", "localhost."):
        return "Loopback", None
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        labels = host.removesuffix(".").split(".")
        if labels[-2:] == ["ts", "net"] and len(labels) >= 3 and all(
                DNS_LABEL.fullmatch(label) for label in labels):
            tailnet = ".".join(labels[-3:]) if len(labels) >= 4 else None
            return "Tailnet DNS name", tailnet
    else:
        if address.is_loopback:
            return "Loopback", None
        if any(address in block for block in PRIVATE):
            return "Private or tailnet address", None
    return "Public or unverified host", None


def resolves_to_tailnet(origin):
    """True when the origin's host resolves, within a bounded wait, only to tailnet addresses.

    This queries DNS: the tray runs it on a worker thread and passes the answer to pairing_prompts."""
    parts = urlsplit(origin)
    try:
        return hub_resolves_to_tailnet(parts.hostname, parts.port or 443)
    except ValueError:
        return False


def needs_lookup(origin):
    """True when pairing_prompts needs a DNS answer for this origin (a *.ts.net spelling)."""
    return classify_host(origin)[0] == "Tailnet DNS name"


def pairing_prompts(origin, previous=None, *, configured_hub=None, resolve=None):
    """Yield (title, message) confirmations. `resolve(origin)` says whether a *.ts.net name resolves
    only to tailnet addresses; when it does not, the name is reviewed as a public host."""
    category, tailnet = classify_host(origin)
    unresolved = category == "Tailnet DNS name" and not (resolve or resolves_to_tailnet)(origin)
    if unresolved:
        # A *.ts.net name can be a public Funnel address. Trust its spelling only after DNS agrees.
        category, tailnet = "Public or unverified host", None
    review = f"Hub address: {origin}\nAddress type: {category}."
    if unresolved:
        review += ("\nThis name did not resolve only to tailnet addresses from this PC, "
                   "so the tray treats it as a public host.")
    old_tailnet = None
    if previous is not None:
        review += f"\n\nThis replaces {previous}."
        if previous.startswith(("http://", "https://")):
            _, old_tailnet = classify_host(previous)
            if tailnet and old_tailnet and tailnet != old_tailnet:
                review += f"\nThe tailnet changes from {old_tailnet} to {tailnet}."
            elif urlsplit(origin).hostname != urlsplit(previous).hostname and not (tailnet and old_tailnet):
                review += "\nThe addresses do not establish whether both hubs use the same tailnet."
    configured_tailnet = None
    if configured_hub:
        try:
            _, configured_tailnet = classify_host(canonical_origin(configured_hub))
        except (BackendError, ValueError):
            pass
    unfamiliar_tailnet = category == "Tailnet DNS name" and (
        tailnet is None or tailnet not in (old_tailnet, configured_tailnet))
    if unfamiliar_tailnet:
        warning = "This name is on a tailnet this PC has not seen before."
        review += f"\n\n{warning}"
    elif category == "Public or unverified host":
        review += ("\n\nThis address is outside the recognized local and tailnet ranges. "
                   "Verify that you own or trust the destination.")
    yield "Review hub address", review + "\n\nVerify this is your hub before continuing. Continue?"
    if unfamiliar_tailnet or category == "Public or unverified host":
        title = "Confirm unfamiliar tailnet" if unfamiliar_tailnet else "Confirm public or unverified host"
        detail = f"{warning}\n\n" if unfamiliar_tailnet else ""
        yield (title, f"Pair with {origin}?\n\n{detail}This server will receive the pairing code and any "
               "push-to-talk audio you send. It also supplies the replies and drafts the tray displays. "
               "Confirm only if you verified this address independently.")


def confirm_pairing(ask, origin, previous=None, *, configured_hub=None):
    return all(ask(title, text) for title, text in pairing_prompts(
        origin, previous, configured_hub=configured_hub))


def plain(value, limit=500, *, multiline=False):
    if not isinstance(value, str):
        return ""
    return "".join(
        ch if not unicodedata.category(ch).startswith("C") or (multiline and ch == "\n") else " "
        for ch in value[:limit]
    )


DEFAULT_VOICE_NAME = "Bella"
WAKE_PHRASE = "Hey Bella"


def voice_display_name(value):
    return plain(value, 40).strip()


def objects(value):
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []
