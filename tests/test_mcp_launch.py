import json
import os
from pathlib import Path
import subprocess
import sys
import tomllib
import uuid

import pytest

import mcp_backend
import mcp_cli
from mcp_server import ToolError


@pytest.mark.parametrize("provider", ["codex", "claude"])
@pytest.mark.parametrize("resume", [None, str(uuid.uuid4())])
def test_launch_scopes_server_to_provider_and_discards_binding(tmp_path, monkeypatch, provider, resume):
    binding = tmp_path / "shared images & drafts" / ("session-" + "a" * 32 + ".json")
    binding.parent.mkdir()
    monkeypatch.setenv("HEARWIRE_MCP_BINDING", "different client's binding")
    monkeypatch.setattr(mcp_cli.shutil, "which", lambda _: str(tmp_path / (provider + ".exe")))
    def bind(title, agent, artifacts, credentials_path, *, conversation_only):
        assert (title, agent, artifacts, conversation_only) == ("Budget", provider, binding.parent, True)
        binding.write_text("{}")
        return binding
    monkeypatch.setattr(mcp_backend, "create_binding", bind)
    def run(argv, *, env):
        assert "HEARWIRE_MCP_BINDING" not in env
        assert binding.exists()
        assert env.get("CODEX_HOME") == os.environ.get("CODEX_HOME")
        assert env.get("CLAUDE_CONFIG_DIR") == os.environ.get("CLAUDE_CONFIG_DIR")
        if provider == "claude":
            assert argv[1] == "--mcp-config"
            config = json.loads(argv[2])["mcpServers"]
            assert argv[3:] == (["--resume", resume] if resume else [])
        else:
            assert argv[1:3] == ["--no-daemon", "-c"] and argv[4] == "-c"
            config = tomllib.loads(argv[3] + "\n" + argv[5])["mcp_servers"]
            assert argv[6:] == (["resume", resume] if resume else [])
        assert list(config) == ["hearwire_" + "a" * 12]
        server = next(iter(config.values()))
        assert server["command"] == sys.executable
        assert server["args"] == [str(Path(mcp_cli.__file__).resolve().parents[1] / "hearwire.py"),
                                  "mcp", "serve", "--binding", str(binding)]
        return subprocess.CompletedProcess(argv, 12)
    monkeypatch.setattr(mcp_cli.subprocess, "run", run)
    argv = ["launch", provider, "--artifacts", str(binding.parent), "--title", "Budget"]
    assert mcp_cli.cli(argv + (["--resume", resume] if resume else [])) == 12
    assert not binding.exists() and "HEARWIRE_MCP_BINDING" in os.environ


def test_launch_refuses_ambiguous_resume_before_binding():
    with pytest.raises(SystemExit) as exc:
        mcp_cli.cli(["launch", "codex", "--title", "Budget", "--artifacts", ".", "--resume", "last"])
    assert exc.value.code == 2


@pytest.mark.parametrize("failure", [KeyboardInterrupt, OSError])
def test_launch_removes_binding_on_interrupt_or_failed_start(tmp_path, monkeypatch, failure):
    path = tmp_path / "session-000000000000.json"
    path.write_text("{}")
    monkeypatch.setattr(mcp_backend, "create_binding", lambda *a, **kw: path)
    monkeypatch.setattr(mcp_cli.shutil, "which", lambda _: "provider")
    def stopped(*a, **kw):
        raise failure()
    monkeypatch.setattr(mcp_cli.subprocess, "run", stopped)
    with pytest.raises(KeyboardInterrupt if failure is KeyboardInterrupt else SystemExit):
        mcp_cli.cli(["launch", "codex", "--artifacts", str(tmp_path), "--title", "Budget"])
    assert not path.exists()


def test_launched_backend_connects_without_acquiring_photo_lease_or_secret_authority(tmp_path, monkeypatch):
    from test_mcp_backend import Stub
    import time

    monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)
    obj = dict(thread="mcp:" + "b"*32, title="Budget", agent="claude", artifacts=str(tmp_path),
               expires=time.time() + 120)
    normal = mcp_backend.Backend(mcp_backend._binding(obj), Stub())
    normal.client_connected()
    assert normal.secret_tool_available and normal.transport.calls == []
    obj["conversation_only"] = True
    b = mcp_backend.Backend(mcp_backend._binding(obj), Stub())
    b.client_connected()
    b.client_connected()
    assert b.transport.calls == [("POST", "session", {"thread": b.binding.thread, "title": "Budget", "agent": "claude"},
                                    {"conversation": True})]
    assert not b.secret_tool_available
    with pytest.raises(ToolError) as exc:
        b.request_secret("Key", "Test")
    assert exc.value.code == "unsupported_runtime"


def test_thread_card_consent_applies_to_three_tools_on_the_one_bound_server(tmp_path):
    from mcp_cli import _provider_command
    from uuid import uuid4

    binding = tmp_path / f"session-{uuid4().hex}.json"
    name = "hearwire_" + binding.stem[-12:]
    tools = ("ask", "share_preview", "show_image")
    codex = _provider_command("codex", "codex", binding, None, thread_cards=True)
    assert [entry for entry in codex if entry.endswith('approval_mode="approve"')] == [
        f'mcp_servers.{name}.tools.{tool}.approval_mode="approve"' for tool in tools]
    claude = _provider_command("claude", "claude", binding, None, thread_cards=True)
    assert claude[claude.index("--allowedTools") + 1].split(",") == [f"mcp__{name}__{tool}" for tool in tools]
    assert "--allowedTools" not in _provider_command("claude", "claude", binding, None)
    assert not any("approval_mode=" in arg for arg in _provider_command("codex", "codex", binding, None))
def test_managed_server_offers_only_the_three_bound_card_operations(tmp_path):
    import io
    import time
    import mcp_server

    binding = mcp_backend.Binding("mcp:" + "c" * 32, "Managed", "codex", tmp_path,
                                  time.time() + 120, conversation_only=True, managed=True)
    lines = [
        dict(method="initialize", id=1, params={"protocolVersion": mcp_server.VERSIONS[0]}),
        dict(method="notifications/initialized"),
        dict(method="tools/list", id=2),
        dict(method="tools/call", id=3, params={"name":"share_link","arguments":{"url":"https://example.com"}}),
    ]
    wire = b"".join(json.dumps(dict(jsonrpc="2.0", **r)).encode() + b"\n" for r in lines)
    out = io.BytesIO()
    mcp_server.serve(mcp_backend.Backend(binding), io.BytesIO(wire), out)
    results = {r["id"]: r["result"] for r in map(json.loads, out.getvalue().splitlines())}
    assert {t["name"] for t in results[2]["tools"]} == {"ask", "share_preview", "show_image"}
    assert results[3]["isError"] and results[3]["structuredContent"] == {"code": "unsupported_runtime"}
