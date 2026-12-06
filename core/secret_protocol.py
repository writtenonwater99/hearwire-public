"""Wire limits and validation shared by the hub and requesting machine."""
import base64
from hashlib import sha256
import re
import unicodedata

WAIT = 90
MAX_VALUE = 4096
ID = re.compile(r"[a-f0-9]{32}")
THREAD = re.compile(r"mcp:[a-f0-9]{32}")
PROOF = re.compile(r"[a-f0-9]{64}")
MACHINE_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,119}")
DISPLAY_LIMITS = dict(title=120, project=120, agent=80, label=120, reason=500)
CARD_FIELDS = ("id", "machine", "thread", "title", "project", "agent", "label",
               "reason", "publicKey", "expiresAt")
CARD_KEYS = set(CARD_FIELDS) | {"identityKey", "identitySignature"}
ANSWER_DOMAIN = "hearwire-secret-answer-v1"


def matches(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def display_text(value, limit):
    if not isinstance(value, str) or not 0 < len(value) <= limit or not value.strip():
        return False
    # Block controls, format characters, private/unassigned characters, line
    # separators and invisible characters that are classified as letters/marks.
    if value != normalized(value):
        return False
    previous_mark = False
    for c in value:
        kind = unicodedata.category(c)
        mark = kind.startswith("M")
        if (kind.startswith("C") or (c.isspace() and c != " ") or kind == "Me"
                or (mark and previous_mark)
                or c in "\u034f\u115f\u1160\u17b4\u17b5\u3164\uffa0"
                or 0x0334 <= ord(c) <= 0x0338 or 0x180B <= ord(c) <= 0x180F
                or 0xFE00 <= ord(c) <= 0xFE0F or 0xE0100 <= ord(c) <= 0xE01EF):
            return False
        previous_mark = mark
    return True


def normalized(value):
    return re.sub(r" +", " ", value.strip(" "))


def encode(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def decode(value, minimum, maximum):
    if (not isinstance(value, str) or not 0 < len(value) <= (maximum * 4 + 2) // 3
            or not re.fullmatch(r"[A-Za-z0-9_-]+", value) or len(value) % 4 == 1):
        raise ValueError("invalid secret envelope")
    raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    if not minimum <= len(raw) <= maximum or encode(raw) != value:
        raise ValueError("invalid secret envelope")
    return raw


def envelope_bytes(obj):
    if not isinstance(obj, dict) or obj.keys() != {"enc", "ciphertext"}:
        raise ValueError("invalid secret envelope")
    return decode(obj["enc"], 32, 32) + decode(obj["ciphertext"], 17, MAX_VALUE + 16)


def field_bytes(*fields):
    message = []
    for field in fields:
        encoded = str(field).encode("utf8")
        message.extend((len(encoded).to_bytes(4, "big"), encoded))
    return b"".join(message)


def signed(domain, *fields):
    return domain.encode("ascii") + b"\0" + field_bytes(*fields)


def request_message(card):
    return signed("hearwire-secret-request-v1", *(card[field] for field in CARD_FIELDS))


def answer_payload(card, envelope):
    ciphertext = decode(envelope["ciphertext"], 17, MAX_VALUE + 16)
    return field_bytes(card["id"], card["machine"], card["thread"], envelope["enc"],
                       sha256(ciphertext).hexdigest())


def answer_message(card, envelope):
    return ANSWER_DOMAIN.encode("ascii") + b"\0" + answer_payload(card, envelope)


def info(card):
    return b"hearwire-secret-hpke-v2\0" + sha256(request_message(card)).digest()


def verify_card(card, pinned_key):
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    try:
        if (card["identityKey"] != pinned_key or not matches(card["id"], ID)
                or not matches(card["machine"], MACHINE_ID)
                or not matches(card["thread"], THREAD) or type(card["expiresAt"]) is not int
                or not all(display_text(card[field], limit) for field, limit in DISPLAY_LIMITS.items())):
            return False
        decode(card["publicKey"], 32, 32)
        public = Ed25519PublicKey.from_public_bytes(decode(pinned_key, 32, 32))
        public.verify(decode(card["identitySignature"], 64, 64), request_message(card))
        return True
    except (InvalidSignature, KeyError, TypeError, ValueError):
        return False
