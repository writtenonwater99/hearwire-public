"""Run a single turn in a locally managed provider session, without a T3 server."""
import base64
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import uuid


class TurnError(RuntimeError):
    """A managed turn did not return a verified final reply. Never resend automatically."""


def _uuid(value):
    try:
        if isinstance(value, str) and str(uuid.UUID(value)) == value:
            return value
    except ValueError:
        pass
    raise TurnError("Invalid native session identity")


def _run(command, payload, cwd, timeout):
    """Bound the event stream. Neither prompts nor provider logs belong in the relay log."""
    limit = 4 * 1024 * 1024
    env = os.environ.copy()
    for inherited in ("HEARWIRE_MCP_BINDING", "T3CODE_THREAD_ID", "T3CODE_DESKTOP_HOST_SCOPE", "CODEX_THREAD_ID"):
        env.pop(inherited, None)
    env["HEARWIRE_SUMMARIZER"] = "1"  # The supervisor routes the confirmed reply to the chosen speaker.
    with subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, bufsize=0) as child:
        output = bytearray()

        def feed():
            try:
                view = memoryview(payload)
                while view:
                    written = child.stdin.write(view)
                    if not written:
                        break
                    view = view[written:]
            except OSError:
                pass
            finally:
                child.stdin.close()

        def collect():
            while len(output) <= limit:
                part = child.stdout.read(min(65536, limit + 1 - len(output)))
                if not part:
                    return
                output.extend(part)
            child.kill()

        writer = threading.Thread(target=feed, daemon=True)
        reader = threading.Thread(target=collect, daemon=True)
        reader.start()
        writer.start()
        try:
            child.wait(timeout=timeout)
        except BaseException:
            child.kill()
            child.wait()
            raise
        finally:
            reader.join(timeout=2)
            writer.join(timeout=2)
        if reader.is_alive() or writer.is_alive() or len(output) > limit:
            raise TurnError("Provider output could not be verified")
        return child.returncode, bytes(output)


def _events(raw):
    for line in raw.splitlines():
        if line.strip():
            event = json.loads(line)
            if not isinstance(event, dict):
                raise TurnError("Invalid provider response")
            yield event


def _codex_result(raw, expected):
    native = reply = None
    complete = False
    for event in _events(raw):
        kind = event.get("type")
        if kind == "thread.started":
            ident = _uuid(event.get("thread_id"))
            if (expected and ident != expected) or (native and native != ident):
                raise TurnError("Provider returned a different thread")
            native = ident
        elif kind == "item.completed":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message":
                reply = item.get("text")
        elif kind == "turn.completed":
            complete = True
        elif kind == "turn.failed":
            raise TurnError("Codex did not complete this turn")
    if not native or not complete or not isinstance(reply, str) or not reply.strip():
        raise TurnError("Codex did not confirm a final reply")
    return native, reply


def _claude_result(raw, expected):
    for event in _events(raw):
        if event.get("type") in ("assistant", "result"):
            if event.get("api_error_status") == 429 or event.get("error") == "rate_limit":
                raise TurnError("Claude reached its usage limit")
            if event.get("error") == "authentication_failed" or event.get("api_error_status") == 401:
                raise TurnError("Claude requires a local sign-in")
        if event.get("type") != "result":
            continue
        if _uuid(event.get("session_id")) != expected:
            raise TurnError("Provider returned a different thread")
        reply = event.get("result")
        if event.get("is_error") is True or event.get("subtype") != "success":
            raise TurnError("Claude did not complete this turn")
        if isinstance(reply, str) and reply.strip():
            return expected, reply
    raise TurnError("Claude did not confirm a final reply")


def run_turn(provider, *, session_id, cwd, text, images, first, mcp_command, timeout=300):
    """Use the host-selected binding and project. All phone input travels on stdin or as image data."""
    if provider not in ("codex", "claude") or not isinstance(text, str):
        raise TurnError("Invalid provider turn")
    if not isinstance(images, (list, tuple)) or len(images) > 4:
        raise TurnError("Invalid image group")
    if (not text.strip() and not images or len(text.encode("utf8")) > 16384
            or any(not isinstance(im, bytes) or not im.startswith(b"\xff\xd8\xff") or not im.endswith(b"\xff\xd9") for im in images)
            or sum(map(len, images)) > 144 * 1024):
        raise TurnError("Invalid turn content")
    if not (provider == "codex" and first and session_id is None):
        _uuid(session_id)
    if provider == "codex" and first and session_id is not None:
        raise TurnError("A new Codex thread receives its identity from Codex")
    command = list(mcp_command)
    try:
        with ExitStack() as files:
            if provider == "claude":
                command += ["--print", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
                            "--restricted", "--strict-mcp-config", "--tools", "Read,Glob,Grep",
                            "--permission-mode", "manual", "--permission-prompts", "none",
                            "--session-id" if first else "--resume", session_id]
                blocks = [dict(type="image", source=dict(type="base64", media_type="image/jpeg",
                          data=base64.b64encode(im).decode("ascii"))) for im in images]
                if text:
                    blocks.append(dict(type="text", text=text))
                message = dict(type="user", session_id=session_id, parent_tool_use_id=None,
                               message=dict(role="user", content=blocks))
                payload = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf8")
            else:
                # Restrict native tools to the owner-selected project and the runtime's
                # system files. The legacy read-only profile also allows unrelated home files.
                command += ["-a", "on-request"]
                if os.name == "nt":
                    # The unelevated Windows sandbox cannot enforce split read roots.
                    # Leave the file/command tools out of this conversation-only host.
                    for feature in ("shell_tool", "unified_exec", "view_image", "multi_agent", "multi_agent_v2",
                                    "apps", "plugins", "computer_use", "browser_use"):
                        command += ["--disable", feature]
                    # Codex uses the code-mode router to invoke an approved bound
                    # MCP card. Its tools above stay disabled inside that router.
                    if not any(arg.endswith('.tools.ask.approval_mode="approve"') for arg in mcp_command):
                        command += ["--disable", "code_mode_host"]
                    command += ["-s", "read-only"]
                else:
                    command += ["-c", 'default_permissions="hearwire-managed"',
                                "-c", 'permissions.hearwire-managed.filesystem={":minimal"="read",":workspace_roots"="read"}',
                                "-c", "permissions.hearwire-managed.network.enabled=false"]
                command += ["exec", "--ignore-user-config", "--json", "--skip-git-repo-check"]
                if not first:
                    command += ["resume", session_id]
                if images:
                    directory = Path(files.enter_context(tempfile.TemporaryDirectory(prefix="hearwire-turn-")))
                    for index, data in enumerate(images):
                        path = directory / f"photo-{index + 1}.jpg"
                        if os.name == "nt":
                            from windows_acl import create_private_file
                            stream = create_private_file(path, owner_only=True)
                        else:
                            stream = os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")
                        with stream:
                            stream.write(data)
                        command += ["--image", str(path)]
                command.append("-")
                payload = (text or "Attached images.").encode("utf8")
            status, raw = _run(command, payload, cwd, timeout)
            result = _claude_result(raw, session_id) if provider == "claude" else _codex_result(raw, session_id)
            if status:
                raise TurnError("Provider exited without confirming the turn")
            return result
    except (OSError, subprocess.TimeoutExpired, ValueError, RecursionError) as exc:
        raise TurnError("The provider turn could not be confirmed") from exc
