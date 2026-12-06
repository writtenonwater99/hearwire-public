"""Local enrollment and owner administration for secure secret entry."""
import argparse
from hashlib import sha256
from hmac import compare_digest
import json
import os
from pathlib import Path
import sys
import uuid

from secret_protocol import MACHINE_ID, decode, encode, matches
import hub_store as store

FILENAME = "secret-identity.json"
DEVICE_PIN = "secret-device-pin.json"


def _private_document(path):
    flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
             | getattr(os, "O_NONBLOCK", 0))
    initial = path.lstat()
    if not store._private_token_file(initial) or initial.st_nlink != 1:
        raise ValueError("unsafe secret enrollment file")
    with os.fdopen(os.open(path, flags), "rb") as stream:
        current = os.fstat(stream.fileno())
        if (not os.path.samestat(initial, current) or not store._private_token_file(current)
                or current.st_nlink != 1):
            raise ValueError("unsafe secret enrollment file")
        if os.name == "nt":
            from windows_acl import check_open_file
            if not check_open_file(path, stream, owner_only=True):
                raise ValueError("unsafe secret enrollment ACL")
        raw = stream.read(1025)
    if len(raw) > 1024:
        raise ValueError("oversized secret enrollment file")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("invalid secret enrollment file")
    return data


def load(path):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    data = _private_document(path)
    if data.keys() != {"machine", "key"} or not matches(data["machine"], MACHINE_ID):
        raise ValueError("invalid machine identity")
    return data["machine"], Ed25519PrivateKey.from_private_bytes(decode(data["key"], 32, 32))


def _write_new(path, data):
    if os.name == "nt":
        from windows_acl import create_private_file
        stream = create_private_file(path, owner_only=True)
    else:
        stream = os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")
    with stream:
        stream.write(json.dumps(data).encode("ascii"))


def enroll(path, machine):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    if not matches(machine, MACHINE_ID):
        raise ValueError("secret machine IDs use lowercase ASCII letters, digits and hyphens")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with store.locked(path.parent):
        try:
            enrolled, key = load(path)
            if enrolled != machine:
                raise ValueError("machine identity is enrolled under another name")
            return key
        except FileNotFoundError:
            pass
        key = Ed25519PrivateKey.generate()
        _write_new(path, dict(machine=machine, key=encode(key.private_bytes_raw())))
        return key


def fingerprint(public_key):
    digest = sha256(public_key).hexdigest()[:24]
    return "-".join(digest[i:i + 4] for i in range(0, 24, 4))


def device_fingerprint(value):
    from approvals import public_key
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    return fingerprint(public_key(value).public_bytes(Encoding.X962, PublicFormat.UncompressedPoint))


def load_device_pin(path):
    from approvals import public_key

    pin = _private_document(path)
    if pin.keys() != {"public_key"}:
        raise ValueError("invalid secret device pin")
    return public_key(pin["public_key"])


def pin_device(path, value, confirmed):
    actual = device_fingerprint(value)
    if not compare_digest(actual.encode("ascii"), confirmed.encode("utf8")):
        raise ValueError("phone fingerprint mismatch")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name("." + path.name + "-" + uuid.uuid4().hex)
    with store.locked(path.parent):
        try:
            _write_new(temporary, dict(public_key=value))
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def cli(argv, routing):
    from secret_requests import SecretError, SecretRequests

    parser = argparse.ArgumentParser(prog="hearwire secrets")
    actions = parser.add_subparsers(dest="action", required=True)
    fp = actions.add_parser("fingerprint")
    fp.add_argument("--machine", help="authenticated origin when it differs from the local device name")
    fp.add_argument("--qr", action="store_true", help="also show a scannable machine fingerprint")
    phone = actions.add_parser("device-fingerprint", help="display the fingerprint of a trusted phone key export")
    phone.add_argument("--public-key-file", required=True, type=Path)
    pin = actions.add_parser("pin-device", help="pin a phone key after an out-of-band fingerprint comparison")
    pin.add_argument("--public-key-file", required=True, type=Path)
    pin.add_argument("--fingerprint", required=True, help="fingerprint independently obtained from the owner")
    configure = actions.add_parser("configure")
    enabled = configure.add_mutually_exclusive_group()
    enabled.add_argument("--enable", dest="secret_requests", action="store_true", default=None)
    enabled.add_argument("--disable", dest="secret_requests", action="store_false")
    configure.add_argument("--device", dest="answer_device")
    configure.add_argument("--file-lifetime", type=int)
    for singular, plural in (("machine", "machines"), ("project", "projects")):
        choices = configure.add_mutually_exclusive_group()
        choices.add_argument("--allow-" + singular, dest="allow_" + plural, action="append")
        choices.add_argument("--allow-all-" + plural, dest="allow_" + plural, action="store_const", const=[])
    args = parser.parse_args(argv)
    machine = routing.device if routing.host else routing.settings.get("machine") or routing.default_device()
    identity_path = Path.home() / ".hearwire" / FILENAME
    try:
        if routing.error:
            raise ValueError("invalid local routing configuration")
        if args.action == "fingerprint":
            origin = args.machine or machine
            key = enroll(identity_path, origin)
            code = fingerprint(key.public_key().public_bytes_raw())
            print(code)
            if args.qr:
                import qrcode

                qr = qrcode.QRCode()
                qr.add_data(json.dumps(dict(type="hearwire-secret-fingerprint-v1", machine=origin, fingerprint=code),
                                       separators=(",", ":")))
                qr.print_ascii(tty=False)
            return 0
        if args.action in ("device-fingerprint", "pin-device"):
            with args.public_key_file.open("rb") as stream:
                raw = stream.read(91)
            if len(raw) > 90:
                raise ValueError("oversized phone key export")
            value = raw.decode("ascii").rstrip("\r\n")
            if args.action == "device-fingerprint":
                print(device_fingerprint(value))
            else:
                pin_device(identity_path.with_name(DEVICE_PIN), value, args.fingerprint)
                print("Secret answering device key pinned.")
            return 0
        if routing.host or not routing.settings.get("hub_serve"):
            raise ValueError("configure secret entry on the local hub machine")
        root = Path.home() / routing.directory
        if not root.is_dir():
            raise ValueError("the local hub directory is missing")
        service = SecretRequests(root, lambda *_: None, machine=machine)
        changes = {name: value for name, value in vars(args).items() if name != "action" and value is not None}
        settings = service.update_local(changes) if changes else service.settings()
        print(json.dumps(settings))
        return 0
    except SecretError as exc:
        print(f"Secret settings refused ({exc.code}).", file=sys.stderr)
        return 1
    except (OSError, ValueError, ImportError):
        print("Unable to configure secret entry or read the machine identity.", file=sys.stderr)
        return 1
