"""Check the distributed interop vectors against the actual signing code."""
import json

from cryptography.hazmat.primitives.asymmetric import x25519
from cryptography.hazmat.primitives.hpke import AEAD, KDF, KEM, Suite

from tools.interop import generate_wave5_vectors as generator
from secret_protocol import encode


def test_interop_vectors_regenerate():
    assert generator.PATH.read_text(encoding="ascii") == generator.render()


def test_interop_reverse_envelope_verifier(tmp_path, monkeypatch, capsys):
    fixture = generator.vectors()["hpke_v2"]
    recipient = x25519.X25519PrivateKey.from_private_bytes(bytes.fromhex(fixture["recipient"]["private_hex"]))
    suite = Suite(KEM.X25519, KDF.HKDF_SHA256, AEAD.CHACHA20_POLY1305)
    sealed = suite.encrypt(bytes.fromhex(fixture["plaintext_hex"]), recipient.public_key(),
                           info=bytes.fromhex(fixture["info_hex"]))
    exported = tmp_path / "fake-phone-envelope.json"
    exported.write_text(json.dumps(dict(enc=encode(sealed[:32]), ciphertext=encode(sealed[32:]))))
    monkeypatch.setattr("sys.argv", ["generate_wave5_vectors.py", "--verify-phone-envelope", str(exported)])
    generator.main()
    assert capsys.readouterr().out == "Phone envelope verified.\n"
