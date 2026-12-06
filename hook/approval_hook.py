"""Native PermissionRequest adapter and its time-limited relay worker."""
import json
import hmac
import os
from pathlib import Path
import secrets
import stat
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parent.parent
for _path in (str(ROOT), str(ROOT / "core")):   # the checkout's Python modules live in core/
    if _path not in sys.path:
        sys.path.insert(0, _path)
import approval_protocol as wire
from hook_storage import APPROVAL_NOTICES


def payload(speak, event, agent):
    session = event.get("session_id")
    if not isinstance(session, str) or not session:
        return None
    thread, is_t3 = speak._thread_key(event)
    tool, data = event.get("tool_name"), event.get("tool_input")
    native = event.get("hook_event_name") == "PermissionRequest"
    if not isinstance(data, dict) or not isinstance(tool, str):
        tool = "Permission prompt"
        notice = event.get("message") or event.get("notification_message")
        data = {"notice": notice if isinstance(notice, str) else "Details available in the native prompt."}
        native = False
    project = event.get("cwd")
    if not isinstance(project, str) or not project:
        project = "Unknown project"
        native = False
    if is_t3:
        agent = "t3"
    return dict(agent=agent, session=session, thread=thread or session, project=project, tool=tool, input=data,
                actionable=native and wire.covered(agent, tool, data))


def _notice_state():
    state = Path.home() / ".hearwire"
    state.mkdir(mode=0o700, exist_ok=True)
    if state.is_symlink() or state.is_junction():
        raise ValueError("invalid Hearwire approval state directory")
    return state


def _notice_directory():
    from windows_acl import check_path, create_private_directory

    path = _notice_state() / APPROVAL_NOTICES
    try:
        create_private_directory(path, owner_only=True)
    except FileExistsError:
        pass
    if not path.is_dir() or not check_path(path):
        raise ValueError("invalid private approval notice directory")
    return path


def _detach_notice(speak, command, raw):
    if os.name != "nt":
        # TemporaryFile is unnamed before any payload is written.
        with tempfile.TemporaryFile(dir=_notice_state()) as stream:
            stream.write(raw)
            stream.seek(0)
            speak.detach([*command, "--notice"], stdin=stream)
        return
    from windows_acl import create_private_file

    key = secrets.token_hex(16)
    path = _notice_directory() / key
    stream = create_private_file(path, owner_only=True)
    try:
        with stream:
            stream.write(raw)
        speak.detach([*command, "--notice", key])
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def _read_notice_file(key):
    from mcp_backend import _verify_windows_handle
    from windows_acl import check_open_file

    if os.name != "nt" or not wire.KEY.fullmatch(key):
        raise ValueError("invalid approval notice identifier")
    path = _notice_directory() / key
    if path.is_symlink() or path.is_junction():
        raise ValueError("invalid approval notice path")
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("invalid approval notice file")
        _verify_windows_handle(stream, path)
        if not check_open_file(path, stream, owner_only=True):
            raise ValueError("approval notice file must be owner-only")
        raw = stream.read(wire.BODY_MAX + 1)
    path.unlink()
    return raw


def handle(speak, event, agent):
    # Relayed/deferred playback is never a live native hook invocation.
    if (speak.routing.settings.get("phone_approvals") is not True or
            os.environ.get("HEARWIRE_FROM_RELAY") or os.environ.get(speak.DEFER_ENV)):
        return False
    kind = event.get("hook_event_name")
    if kind != "PermissionRequest" and not (kind == "Notification" and
                                             event.get("notification_type") == "permission_prompt"):
        return False
    try:
        request = payload(speak, event, agent)
        if not request:
            return False
        raw = wire.canonical({"request": request, "origin": speak.FORWARD_ME}).encode("ascii")
        if len(raw) > wire.BODY_MAX:
            return False
        command = [sys.executable, "-I", "-B", str(Path(__file__).resolve())]
        if not request["actionable"]:
            _detach_notice(speak, command, raw)
            return False
        result = subprocess.run(
            command,
            input=raw, capture_output=True, cwd=ROOT,
            timeout=wire.TTL, check=False,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if (request["actionable"] and result.returncode == 0
                and result.stdout in (b"approved", b"denied")):
            behavior = "allow" if result.stdout == b"approved" else "deny"
            print(json.dumps({"hookSpecificOutput": {
                "hookEventName": "PermissionRequest", "decision": {"behavior": behavior},
            }}))
            return True
    except (OSError, TypeError, ValueError, RecursionError, subprocess.SubprocessError):
        pass
    return False


def exchange(transport, request, origin, *, deadline, relay_key=None):
    if request["actionable"]:
        if relay_key is None:
            request = dict(request, actionable=False)
        else:
            request = dict(request, nonce=secrets.token_hex(16))
    request_digest = wire.digest(request)
    expected = wire.digest(request["input"])
    item = transport.request("POST", "approvals", request)
    key, expires = item.get("id"), item.get("expires_at")
    if (not request["actionable"] or item.get("state") != "pending"
            or not isinstance(key, str) or not wire.KEY.fullmatch(key)
            or type(expires) is not int or item.get("digest") != expected or item.get("origin") != origin):
        return
    binding = dict(session=request["session"], digest=expected)
    while time.monotonic() < deadline and time.time() < expires:
        result = transport.request("POST", f"approvals/{key}/take", binding)
        if (result.get("id"), result.get("digest"), result.get("origin"), result.get("expires_at")) != (
                key, expected, origin, expires):
            return
        if time.monotonic() >= deadline or time.time() >= expires:
            return
        if result.get("state") in ("approved", "denied"):
            seal = result.get("seal")
            if isinstance(seal, str) and wire.DIGEST.fullmatch(seal):
                expected_seal = wire.decision_seal(relay_key, request_digest, result)
                if hmac.compare_digest(seal, expected_seal):
                    return result["state"]
            return
        if result.get("state") not in ("pending", "approve_pending"):
            return
        time.sleep(.4)


def worker(*, notice=False, raw=None):
    from mcp_backend import _private_json
    from mcp_server import ToolError
    from mcp_transport import Transport

    try:
        if raw is None:
            raw = sys.stdin.buffer.read(wire.BODY_MAX + 1)
        command = wire.decode(raw)
        if notice and command["request"]["actionable"]:
            return
        config = _private_json(Path.home() / ".hearwire" / "mcp-relay.json")
        if set(config) != {"url", "token"}:
            return
        transport = Transport(config["url"], config["token"])
        # A process that takes over a stopped hub's loopback port cannot
        # be allowed to read commands or impersonate an approval server.
        if not transport.tls:
            return
        relay_key = None
        if command["request"]["actionable"]:
            try:
                proof = _private_json(Path.home() / ".hearwire" / "approvals-relay.json")
                key = proof.get("key")
                if isinstance(key, str) and wire.DIGEST.fullmatch(key):
                    relay_key = key
            except FileNotFoundError:
                pass
        result = exchange(transport, command["request"], command["origin"],
                          deadline=time.monotonic() + wire.TTL, relay_key=relay_key)
        if result:
            sys.stdout.write(result)
    except (OSError, ValueError, KeyError, TypeError, RecursionError, ToolError):
        return


def _notice_worker(key):
    from threading import Timer

    try:
        raw = _read_notice_file(key) if key is not None else sys.stdin.buffer.read(wire.BODY_MAX + 1)
    except (OSError, ValueError):
        return
    timeout = Timer(3, lambda: os._exit(0))
    timeout.daemon = True
    timeout.start()
    try:
        worker(notice=True, raw=raw)
    finally:
        timeout.cancel()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--notice"] and len(sys.argv) in (2, 3):
        _notice_worker(sys.argv[2] if len(sys.argv) == 3 else None)
    else:
        worker()
