"""Local credential storage and OAuth enrollment for Hearwire's T3 connection."""

if __name__ == "__main__":  # run by path from core/: hook/ and desktop/ live at the checkout root
    import sys as _sys
    from os.path import abspath as _abspath, dirname as _dirname
    if _dirname(_dirname(_abspath(__file__))) not in _sys.path:
        _sys.path.insert(1, _dirname(_dirname(_abspath(__file__))))
import argparse
import base64
from contextlib import closing
from getpass import GetPassWarning, getpass
import hashlib
import http.client
import json
import os
from pathlib import Path
import secrets
import stat
from urllib.parse import parse_qs, urlencode, urlsplit
import warnings

PORT = "HEARWIRE_T3_MCP_PORT"
TOKEN = "HEARWIRE_T3_MCP_TOKEN"
MAX_BYTES = 16384


def path():
    return Path.home() / ".hearwire" / "t3-mcp.json"


def configuration(*, photo_only=False):
    """None means no grant. Invalid or inaccessible settings suppress CLI fallback."""
    if not photo_only and (PORT in os.environ or TOKEN in os.environ):
        return {key: os.environ.get(key, "") for key in (PORT, TOKEN)}
    target = path().with_name("t3-photos.json") if photo_only else path()
    try:
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(target, flags), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                return {}
            if os.name == "nt":
                from windows_acl import check_open_file
                if not check_open_file(target, stream):
                    return {}
            elif info.st_uid != os.getuid() or info.st_mode & 0o077:
                return {}
            raw = stream.read(MAX_BYTES + 1)
            data = json.loads(raw) if len(raw) <= MAX_BYTES else None
            if isinstance(data, dict) and all(isinstance(data.get(key), str) for key in (PORT, TOKEN)):
                return data
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def save(port, token, *, photo_only=False):
    target = path().with_name("t3-photos.json") if photo_only else path()
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = target.with_name("." + secrets.token_hex(16))
    if os.name == "nt":
        from windows_acl import create_private_file
        stream = create_private_file(temporary)
    else:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        stream = os.fdopen(fd, "wb")
    try:
        with stream:
            stream.write(json.dumps({PORT: str(port), TOKEN: token}).encode("utf-8"))
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def post(port, route, data, *, form=False):
    body = (urlencode(data) if form else json.dumps(data)).encode()
    media = "application/x-www-form-urlencoded" if form else "application/json"
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        from t3_peer import connect_verified

        connect_verified(connection, port)
        connection.request("POST", "/oauth/mcp/" + route, body, {"Content-Type": media})
        with connection.getresponse() as response:
            if response.status not in (200, 201):
                raise ValueError("OAuth request refused")
            raw = response.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise ValueError("OAuth response exceeded limit")
            return json.loads(raw)
    finally:
        connection.close()


def enroll(port, access, code, *, photo_only=False):
    if photo_only and access != "approval-required":
        raise ValueError("Photo enrollment requires Supervised access")
    origin = f"http://127.0.0.1:{port}"
    redirect = "http://127.0.0.1:52119/callback"
    registered = post(port, "register", dict(client_name="Hearwire thread photos" if photo_only else "Hearwire phone controls", redirect_uris=[redirect],
                                             token_endpoint_auth_method="none"))
    verifier = secrets.token_urlsafe(40)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    state = secrets.token_urlsafe(16)
    auth = dict(response_type="code", client_id=registered["client_id"], redirect_uri=redirect,
                code_challenge=challenge, code_challenge_method="S256", resource=origin + "/mcp", state=state)
    approved = post(port, "decision", dict(authorization=auth,
                                          decision=dict(_tag="pairing-code", access=access, code=code)))
    location = urlsplit(approved["redirectTo"])
    query = parse_qs(location.query, max_num_fields=8)
    if location._replace(query="").geturl() != redirect or query.get("state") != [state] or len(query.get("code", [])) != 1:
        raise ValueError("Invalid OAuth redirect")
    result = post(port, "token", dict(grant_type="authorization_code", code=query["code"][0], redirect_uri=redirect,
                                     client_id=auth["client_id"], code_verifier=verifier, resource=auth["resource"]),
                  form=True)
    token = result.get("access_token")
    if not isinstance(token, str) or not 24 <= len(token) <= 4096 or any(not 33 <= ord(c) <= 126 for c in token):
        raise ValueError("Invalid OAuth token")
    save(port, token, photo_only=photo_only)


def main():
    parser = argparse.ArgumentParser(description="Store a local T3 OAuth grant for Hearwire.")
    parser.add_argument("--port", type=int)
    parser.add_argument("--photos", action="store_true", help="Enroll only the phone photo route using Supervised access.")
    parser.add_argument("--access", choices=("read-only", "approval-required", "auto-accept-edits", "auto",
                                            "full-access"), default="approval-required")
    args = parser.parse_args()
    if args.photos and args.access != "approval-required":
        parser.error("--photos requires --access approval-required")
    if args.photos and not args.port:
        from t3_adapter import t3_home
        try:
            args.port = json.loads((t3_home() / "userdata/server-runtime.json").read_text())["port"]
        except (ValueError, OSError, KeyError, TypeError):
            parser.error("Start T3 on this machine or specify its local port")
    if type(args.port) is not int or not 0 < args.port <= 65535:
        parser.error("port must be between 1 and 65535")
    try:
        if args.photos:
            from t3_peer import connect_verified
            with closing(http.client.HTTPConnection("127.0.0.1", args.port, timeout=5)) as peer:
                connect_verified(peer, args.port)
            print("Use a Supervised sign-in code from this machine’s T3 app. Only the Hearwire photo route uses this grant.")
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            code = getpass("T3 one-time sign-in code: ").strip()
        if not code:
            raise ValueError("Missing code")
        enroll(args.port, args.access, code, photo_only=args.photos)
    except (OSError, ValueError, KeyError, TypeError, GetPassWarning, EOFError, http.client.HTTPException):
        parser.exit(1, "T3 enrollment failed. Check the local port, sign-in code, access level and file permissions.\n")
    print("Stored the local T3 OAuth grant for Hearwire.")


if __name__ == "__main__":
    main()
