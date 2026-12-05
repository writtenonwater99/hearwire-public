import json
from pathlib import Path
import tomllib

import pytest
import mcp_install as install


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    return tmp_path


@pytest.mark.parametrize("agent", ["claude", "codex", "opencode", "cursor"])
def test_consent_round_trip(home, agent, capsys):
    exe = str(home / "a b" / "hearwire")
    argv = ["--agent", agent]
    path = install._path(agent)
    assert install.cli(argv, exe) == install.cli(argv + ["--yes", "--dry-run"], exe) == 0
    assert not path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    confidential = "untouched-mcp-config-sentinel"
    original = (f'# comment\n[existing]\nkey = "{confidential}"\n' if agent == "codex"
                else json.dumps({"existing": confidential}) + "\n")
    path.write_bytes(original.encode())
    assert install.cli(argv + ["--yes"], exe) == 0
    data = path.read_bytes()
    config = (tomllib.loads if agent == "codex" else json.loads)(data.decode())
    group = {"codex": "mcp_servers", "opencode": "mcp"}.get(agent, "mcpServers")
    assert config[group]["hearwire"]["command"] == ([exe, "mcp", "serve"] if agent == "opencode" else exe)
    assert install.cli(argv + ["--yes"], exe) == 0 and path.read_bytes() == data
    assert install.cli(argv + ["--uninstall", "--yes"], exe) == 0
    assert confidential in path.read_text()
    assert confidential not in capsys.readouterr().out


def test_jsonc_preserved(home):
    path = install._path("opencode").with_suffix(".jsonc")
    path.parent.mkdir(parents=True)
    path.write_text('{// settings\n"mcp":{"servers":{"other": {"type":"local"}, /* keep */}},}')
    argv = ["--agent", "opencode", "--yes"]
    exe = str(home / "hw")
    assert install.cli(argv, exe) == 0
    assert '"other": {"type":"local"}, /* keep */' in path.read_text()
    assert install.cli(argv + ["--uninstall"], exe) == 0
    assert "// settings" in path.read_text()


@pytest.mark.parametrize("raw", ['{"mcpServers":{"hearwire":{"different":true}}}',
                                 '{"mcpServers":[]}', '{"mcpServers":{},"mcpServers":{}}', '{'])
def test_conflict(home, raw):
    path = install._path("claude")
    path.write_bytes(raw.encode())
    assert install.cli(["--agent", "claude", "--yes"], home / "hw") == 1
    assert path.read_bytes() == raw.encode()


@pytest.mark.parametrize("reply,expected", [("yes", True), ("y", False), ("", False)])
def test_interactive_positional_client(home, monkeypatch, reply, expected):
    monkeypatch.setattr(install.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: reply)
    assert install.cli(["cursor"], home / "hw") == 0
    assert install._path("cursor").exists() == expected
