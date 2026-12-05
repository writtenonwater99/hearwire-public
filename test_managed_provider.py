import base64
import json
import os
from pathlib import Path
import uuid

import pytest

import managed_provider as provider


def events(*items):
    return b"\n".join(json.dumps(item).encode() for item in items)


@pytest.mark.parametrize("name", ["codex", "claude"])
@pytest.mark.parametrize("first", [True, False])
def test_exact_native_turn_with_two_photos(tmp_path, monkeypatch, name, first):
    native = str(uuid.uuid4())
    photos = [b"\xff\xd8\xff" + bytes([index]) + b"\xff\xd9" for index in (1, 2)]
    paths = []
    text = "--resume unrelated; A caption\nwith \"quotes\""

    def run(command, stdin, cwd, timeout):
        assert cwd == tmp_path and text not in command
        if name == "codex":
            if os.name == "nt":
                disabled = [command[i + 1] for i, arg in enumerate(command) if arg == "--disable"]
                assert {"shell_tool", "unified_exec", "view_image", "computer_use"} <= set(disabled)
                assert command[command.index("-s") + 1] == "read-only"
            else:
                assert 'default_permissions="hearwire-managed"' in command
                assert 'permissions.hearwire-managed.filesystem={":minimal"="read",":workspace_roots"="read"}' in command
                assert "permissions.hearwire-managed.network.enabled=false" in command
            assert ("resume" in command) == (not first)
            if not first:
                assert command[command.index("resume") + 1] == native
            paths.extend(Path(command[i + 1]) for i, arg in enumerate(command) if arg == "--image")
            assert [path.read_bytes() for path in paths] == photos
            assert stdin.decode() == text
            return 0, events({"type": "thread.started", "thread_id": native},
                             {"type": "item.completed", "item": {"type": "agent_message", "text": "reply"}},
                             {"type": "turn.completed"})
        assert command[command.index("--session-id" if first else "--resume") + 1] == native
        assert "--restricted" in command and "--strict-mcp-config" in command
        content = json.loads(stdin)["message"]["content"]
        assert [base64.b64decode(block["source"]["data"]) for block in content[:-1]] == photos
        assert content[-1] == {"type": "text", "text": text}
        return 0, events({"type": "result", "subtype": "success", "session_id": native, "result": "reply"})

    monkeypatch.setattr(provider, "_run", run)
    assert provider.run_turn(name, session_id=None if name == "codex" and first else native,
                             cwd=tmp_path, text=text, images=photos, first=first,
                             mcp_command=[name]) == (native, "reply")
    assert all(not path.exists() for path in paths)


@pytest.mark.parametrize("name", ["codex", "claude"])
def test_resume_never_accepts_another_native_thread(tmp_path, monkeypatch, name):
    expected, other = str(uuid.uuid4()), str(uuid.uuid4())
    raw = (events({"type": "thread.started", "thread_id": other},
                  {"type": "item.completed", "item": {"type": "agent_message", "text": "wrong thread"}},
                  {"type": "turn.completed"}) if name == "codex" else
           events({"type": "result", "subtype": "success", "session_id": other, "result": "wrong thread"}))
    monkeypatch.setattr(provider, "_run", lambda *args: (0, raw))
    with pytest.raises(provider.TurnError, match="different thread"):
        provider.run_turn(name, session_id=expected, cwd=tmp_path, text="hello", images=[],
                          first=False, mcp_command=[name])


def test_no_final_reply_without_a_completed_turn():
    partial = events({"type": "thread.started", "thread_id": str(uuid.uuid4())},
                     {"type": "item.completed", "item": {"type": "agent_message", "text": "working"}})
    with pytest.raises(provider.TurnError):
        provider._codex_result(partial, None)


@pytest.mark.skipif(os.name != "nt", reason="Windows native tool routing")
@pytest.mark.parametrize("allow_cards", [False, True])
def test_windows_card_router_is_scoped_to_the_host(tmp_path, monkeypatch, allow_cards):
    native = str(uuid.uuid4())

    def run(command, *args):
        disabled = {command[i + 1] for i, arg in enumerate(command) if arg == "--disable"}
        assert ("code_mode_host" in disabled) == (not allow_cards)
        assert {"shell_tool", "unified_exec", "apps", "plugins", "computer_use", "browser_use"} <= disabled
        return 0, events({"type": "thread.started", "thread_id": native},
                         {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}},
                         {"type": "turn.completed"})

    command = ["codex"]
    if allow_cards:
        command += ["-c", 'mcp_servers.hearwire_test.tools.ask.approval_mode="approve"']
    monkeypatch.setattr(provider, "_run", run)
    assert provider.run_turn("codex", session_id=None, cwd=tmp_path, text="hello", images=[],
                             first=True, mcp_command=command) == (native, "ok")


def test_usage_limit_cannot_be_returned_as_an_agent_message(tmp_path, monkeypatch):
    native = str(uuid.uuid4())
    raw = events({"type": "result", "session_id": native, "subtype": "success", "is_error": True,
                  "api_error_status": 429, "result": "usage exhausted"})
    monkeypatch.setattr(provider, "_run", lambda *args: (1, raw))
    with pytest.raises(provider.TurnError, match="usage limit"):
        provider.run_turn("claude", session_id=native, cwd=tmp_path, text="hello", images=[], first=True,
                          mcp_command=["claude"])
