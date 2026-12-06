"""Generate the phone and hub interop wire fixtures. These keys are public test material."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import sys

sys.path[:0] = [str(Path(__file__).resolve().parents[2]), str(Path(__file__).resolve().parents[2] / "core")]

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, x25519
from cryptography.hazmat.primitives.hpke import AEAD, KDF, KEM, Suite

import approval_protocol as approval
from approvals import verify_signature
import secret_protocol as secret
from secret_identity import fingerprint


PATH = Path(__file__).with_name("wave5-vectors.json")
PLAINTEXT = b"FAKE-WAVE5-INTEROP-ONLY"
HPKE_CAPTURE = "25466c1b65ef76d672711ea1e2e4548a0742f0dae0b42c21087e1de284f26f781774a3c10fde6f99f752143153494c4baf64ac2a6d9286037d5e4466529dd8889fbee79164dd24"  # A fixed capture produced by Suite.encrypt, whose sender key is random.


def vectors(*, capture=False):
    device = ec.derive_private_key(1, ec.SECP256R1())
    other_device = ec.derive_private_key(2, ec.SECP256R1())
    identity = ed25519.Ed25519PrivateKey.from_private_bytes(b"\x11" * 32)
    other_identity = ed25519.Ed25519PrivateKey.from_private_bytes(b"\x22" * 32)
    recipient = x25519.X25519PrivateKey.from_private_bytes(b"\x33" * 32)
    other_recipient = x25519.X25519PrivateKey.from_private_bytes(b"\x44" * 32)
    suite = Suite(KEM.X25519, KDF.HKDF_SHA256, AEAD.CHACHA20_POLY1305)

    def p256(key):
        return dict(private_scalar_hex=key.private_numbers().private_value.to_bytes(32, "big").hex(),
                    public_x963_hex=key.public_key().public_bytes(
                        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint).hex())

    def raw(key):
        return dict(private_hex=key.private_bytes_raw().hex(),
                    public_base64url=secret.encode(key.public_key().public_bytes_raw()))

    def signature(message):
        return secret.encode(device.sign(message, ec.ECDSA(hashes.SHA256(), deterministic_signing=True)))

    def ecdsa_case(name, message, sig, *, valid=True, key="device", **inputs):
        selected = device if key == "device" else other_device
        assert verify_signature({"_verification_key": selected.public_key()}, sig, message) == valid
        return dict(name=name, **inputs, key=key, message_hex=message.hex(), signature_base64url=sig,
                    verifies=valid)

    request = dict(id="01" * 16, digest="ab" * 32, input_text="FAKE review café\n  second line ",
                   device="test-phone", origin="test-laptop", project="demo", tool="Bash", agent="claude",
                   session="session-01", thread="thread-01", expires_at=1900000000)
    clip = b"FAKE-WAVE5-VOICE-BYTES"
    tap = approval.signing_message(request, "approve")
    voice_action = "voice:" + sha256(clip).hexdigest()
    voice = approval.signing_message(request, voice_action)
    tap_sig = signature(tap)
    changed_request = dict(request, project="changed")
    approvals = [
        ecdsa_case("tap", tap, tap_sig, request=request, action="approve"),
        ecdsa_case("voice", voice, signature(voice), request=request, action=voice_action, clip_hex=clip.hex()),
        ecdsa_case("changed-project", approval.signing_message(changed_request, "approve"),
                   tap_sig, valid=False, request=changed_request, action="approve"),
        ecdsa_case("wrong-domain", tap.replace(b"hearwire-approval-v2", b"hearwire-approval-v1", 1),
                   tap_sig, valid=False, request=request, action="approve", domain_override="hearwire-approval-v1"),
        ecdsa_case("wrong-key", tap, tap_sig, valid=False, key="other_device", request=request, action="approve"),
    ]

    card = dict(id="02" * 16, machine="test-laptop", thread="mcp:" + "03" * 16, title="Café test",
                project="demo", agent="claude", label="FAKE key", reason="Interop check",
                publicKey=raw(recipient)["public_base64url"], expiresAt=1900000090,
                identityKey=raw(identity)["public_base64url"])
    card["identitySignature"] = secret.encode(identity.sign(secret.request_message(card)))

    def card_case(name, candidate, key=identity, valid=True):
        pin = raw(key)["public_base64url"]
        assert secret.verify_card(candidate, pin) == valid
        return dict(name=name, card=candidate, pinned_identity_key_base64url=pin,
                    message_hex=secret.request_message(candidate).hex(), verifies=valid)

    cards = [
        card_case("signed", card),
        card_case("changed-label", dict(card, label="Different label"), valid=False),
        card_case("changed-public-key", dict(card, publicKey=raw(other_recipient)["public_base64url"]), valid=False),
        card_case("wrong-identity-key", card, key=other_identity, valid=False),
    ]

    info = secret.info(card)
    sealed = (suite.encrypt(PLAINTEXT, recipient.public_key(), info=info) if capture
              else bytes.fromhex(HPKE_CAPTURE))
    envelope = dict(enc=secret.encode(sealed[:32]), ciphertext=secret.encode(sealed[32:]))
    assert suite.decrypt(secret.envelope_bytes(envelope), recipient, info=info) == PLAINTEXT
    hpke = dict(mode="base", kem_id=32, kdf_id=1, aead_id=3, card=card, recipient=raw(recipient),
                info_hex=info.hex(), aad_hex="", plaintext_hex=PLAINTEXT.hex(), envelope=envelope,
                reverse=dict(plaintext_hex=PLAINTEXT.hex(), output_fields=["enc", "ciphertext"],
                             verifier="python tools/interop/generate_wave5_vectors.py --verify-phone-envelope PATH"))

    answer = secret.answer_message(card, envelope)
    answer_sig = signature(answer)
    changed_card = dict(card, id="04" * 16)
    changed_ciphertext = dict(envelope, ciphertext=secret.encode(sealed[32:-1] + bytes([sealed[-1] ^ 1])))
    answers = [
        ecdsa_case("valid", answer, answer_sig, card=card, envelope=envelope),
        ecdsa_case("approval-domain-replay", answer, tap_sig, valid=False, card=card, envelope=envelope,
                   signature_source="approval_v2.tap"),
        ecdsa_case("wrong-request-id", secret.answer_message(changed_card, envelope),
                   answer_sig, valid=False, card=changed_card, envelope=envelope),
        ecdsa_case("changed-ciphertext", secret.answer_message(card, changed_ciphertext),
                   answer_sig, valid=False, card=card, envelope=changed_ciphertext),
    ]
    return dict(format="hearwire-wave5-interop-v1", warning="Public fake keys. Never use them outside tests.",
                keys=dict(device=p256(device), other_device=p256(other_device), identity=raw(identity),
                          other_identity=raw(other_identity), other_recipient=raw(other_recipient)),
                approval_v2=approvals, secret_request=dict(
                    fingerprint=fingerprint(identity.public_key().public_bytes_raw()), cases=cards),
                hpke_v2=hpke, secret_answer=answers)


def render():
    return json.dumps(vectors(), indent=2, ensure_ascii=True) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-phone-envelope", type=Path)
    parser.add_argument("--capture-hpke", action="store_true", help="print a fresh cryptography HPKE capture as hex")
    args = parser.parse_args()
    if args.capture_hpke:
        envelope = vectors(capture=True)["hpke_v2"]["envelope"]
        print(secret.envelope_bytes(envelope).hex())
    elif args.verify_phone_envelope:
        fixture = vectors()["hpke_v2"]
        envelope = json.loads(args.verify_phone_envelope.read_text(encoding="utf8"))
        recipient = x25519.X25519PrivateKey.from_private_bytes(bytes.fromhex(fixture["recipient"]["private_hex"]))
        suite = Suite(KEM.X25519, KDF.HKDF_SHA256, AEAD.CHACHA20_POLY1305)
        plaintext = suite.decrypt(secret.envelope_bytes(envelope), recipient, info=bytes.fromhex(fixture["info_hex"]))
        if plaintext.hex() != fixture["plaintext_hex"]:
            parser.error("plaintext did not match the fixture")
        print("Phone envelope verified.")
    else:
        PATH.write_bytes(render().encode("ascii"))


if __name__ == "__main__":
    main()
