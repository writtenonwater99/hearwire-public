"""Request a secret through the paired hub, then decrypt it only on this machine."""
import secrets
import threading
import time

from mcp_server import ToolError
from secret_file import deliver, discard
from secret_identity import DEVICE_PIN, load, load_device_pin
from secret_protocol import (
    DISPLAY_LIMITS, ID, MAX_VALUE, WAIT, answer_message, decode, display_text, encode,
    envelope_bytes, info, matches, normalized, request_message,
)


STATES = ("denied", "expired", "cancelled")


def _phone_pin(identity_path):
    try:
        return load_device_pin(identity_path.with_name(DEVICE_PIN))
    except (OSError, ValueError):
        raise ToolError("device_pin_required", "Compare and pin the phone key with hearwire secrets pin-device.") from None


def request(backend, label, reason, cancel=None):
    cancel = cancel or threading.Event()
    binding = backend.binding
    if not backend.bound:
        raise ToolError("unbound_session", "Pair a dedicated MCP process with this session first.")
    transport = backend.transport
    if not transport.tls:
        if (not getattr(transport, "_test_only_allow_plaintext_secrets", False)
                or transport.host not in ("127.0.0.1", "::1")):
            raise ToolError("tls_required", "Secret requests require an HTTPS hub.")
    display = dict(title=binding.title, project=binding.project or binding.artifacts.name,
                   agent=binding.agent, label=label, reason=reason)
    display = {field: normalized(value) if isinstance(value, str) else value for field, value in display.items()}
    if not all(display_text(display[field], limit) for field, limit in DISPLAY_LIMITS.items()):
        raise ToolError("invalid_input", "Use plain text for secret request fields.")
    if cancel.is_set():
        raise ToolError("cancelled", "The secret request was cancelled.")
    try:
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    except ImportError:
        raise ToolError("unsupported_runtime", "Secret delivery requires the Hearwire cryptography dependency.") from None

    private_key = X25519PrivateKey.generate()
    proof = dict(thread=binding.thread, claimToken=secrets.token_hex(32))
    deadline = time.monotonic() + WAIT
    challenge = transport.request("POST", "secret-requests/challenge", proof)
    try:
        if not getattr(backend, "identity_path", None):
            raise FileNotFoundError
        machine, identity = load(backend.identity_path)
    except (OSError, ValueError):
        raise ToolError("identity_required", "Run hearwire secrets fingerprint on this machine.") from None
    _phone_pin(backend.identity_path)
    key, expiry = challenge.get("id"), challenge.get("expiresAt")
    try:
        if (not matches(key, ID) or challenge.get("machine") != machine or type(expiry) is not int
                or not 0 < expiry - time.time() <= WAIT + 5):
            raise ValueError
        decode(challenge.get("challenge"), 32, 32)
    except ValueError:
        raise ToolError("unavailable", "The hub returned an invalid secret request challenge.") from None
    if cancel.is_set():
        raise ToolError("cancelled", "The secret request was cancelled.")
    card = dict(display, id=key, machine=machine, thread=binding.thread, expiresAt=expiry,
                publicKey=encode(private_key.public_key().public_bytes_raw()),
                identityKey=encode(identity.public_key().public_bytes_raw()))
    card["identitySignature"] = encode(identity.sign(request_message(card)))
    endpoint = "secret-requests/" + key
    active = True
    try:
        created = transport.request("POST", "secret-requests", dict(
            card, challenge=challenge["challenge"], claimToken=proof["claimToken"],
        ))
        if created.get("id") != key or created.get("machine") != machine or created.get("state") != "pending":
            raise ToolError("unavailable", "The hub returned an invalid secret request.")
        while backend.bound and not cancel.is_set() and time.monotonic() < deadline:
            try:
                result = backend.transport.request("POST", endpoint + "/claim", proof)
            except ToolError as exc:
                if exc.code == "not_found":
                    raise ToolError("expired", "The hub no longer has the secret request.") from None
                raise
            state = result.get("state")
            if state in STATES:
                active = False
                raise ToolError(state, f"The secret request was {state}.")
            if state == "delivered":
                active = False
                if cancel.is_set() or not backend.bound:
                    break
                return _receive(private_key, card, result, cancel, phone_key=_phone_pin(backend.identity_path))
            if state != "pending":
                raise ToolError("unavailable", "The hub returned an invalid secret status.")
            cancel.wait(min(0.5, max(0, deadline - time.monotonic())))
    finally:
        if active:
            try:
                backend.transport.request("POST", endpoint + "/cancel", proof)
            except ToolError:
                pass
    if cancel.is_set():
        raise ToolError("cancelled", "The secret request was cancelled.")
    raise ToolError("expired", "The secret request expired.")


def _receive(private_key, card, result, cancel, *, phone_key):
    from approvals import verify_signature
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.hpke import Suite, KEM, KDF, AEAD

    try:
        lifetime = result["fileLifetime"]
        if type(lifetime) is not int or not 5 <= lifetime <= 120 or result["id"] != card["id"]:
            raise ValueError
        envelope = result["envelope"]
        ciphertext = envelope_bytes(envelope)
        if not verify_signature({"_verification_key": phone_key}, result.get("signature"),
                                answer_message(card, envelope)):
            raise ToolError("authentication_required", "The pinned phone did not sign this secret answer.")
        context = info(card)
        suite = Suite(KEM.X25519, KDF.HKDF_SHA256, AEAD.CHACHA20_POLY1305)
        value = suite.decrypt(ciphertext, private_key, info=context)
        if not 0 < len(value) <= MAX_VALUE:
            raise ValueError
        value.decode("utf8")
        if cancel.is_set():
            raise ToolError("cancelled", "The secret request was cancelled.")
        path = deliver(value, lifetime)
        if cancel.is_set():
            discard(path)
            raise ToolError("cancelled", "The secret request was cancelled.")
    except (InvalidTag, KeyError, OSError, TypeError, ValueError):
        raise ToolError("unavailable", "The secret could not be delivered to a private file.") from None
    return dict(path=path, expiresIn=lifetime)
