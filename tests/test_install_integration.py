"""Installer-facing regressions using only temporary state and mocked services."""
import hashlib
import io
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from urllib.error import URLError

import pytest

import diagnostics
import hearwire
import hearwire_update
import hub
import install_user
import language_cli
import talkback
import verified_download
from hook.auxiliary_log import append_log


@pytest.mark.parametrize("via_adapter", [False, True])
def test_claude_permission_matcher_upgrade_preserves_other_tools_hooks(tmp_path, via_adapter):
    import agent_adapters
    import re

    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir()
    agent = agent_adapters.ADAPTERS["claude"]
    old = dict(type="command", command=agent_adapters._command("claude", agent.SCRIPT), timeout=10,
               **{"async": True})
    if install_user.WINDOWS:
        old["shell"] = "bash"
    other = dict(type="command", command="custom-check")
    settings.write_text(json.dumps({"hooks": {"PostToolUse": [{"hooks": [old, other]}]}}), encoding="utf-8")
    if via_adapter:
        result = agent_adapters._json_hooks("claude", agent, settings.read_bytes())
    else:
        assert not install_user.wire(tmp_path, no_instructions=True)
        result = settings.read_bytes()
        assert not install_user.wire(tmp_path, no_instructions=True)
        assert settings.read_bytes() == result
    [original, narrowed] = json.loads(result)["hooks"]["PostToolUse"]
    assert original == {"hooks": [other]}
    assert narrowed["hooks"] == [old]
    matcher = re.compile(narrowed["matcher"])
    assert all(matcher.fullmatch(tool) for tool in ("Bash", "PowerShell", "NotebookEdit", "mcp__fs__write"))
    assert not any(matcher.fullmatch(tool) for tool in ("Read", "Grep", "Glob"))


def test_doctor_can_run_before_hub_dependencies_are_installed(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "hub", None)
    monkeypatch.setitem(sys.modules, "approvals", None)
    monkeypatch.setattr(diagnostics, "report", lambda *args: {"next": "python.venv"})
    monkeypatch.setattr(hearwire, "_privacy_roots", lambda: [])
    monkeypatch.setattr(sys, "argv", ["hearwire", "doctor", "--json"])
    assert hearwire.main() == 1
    assert json.loads(capsys.readouterr().out)["next"] == "python.venv"


def pair(tmp_path, monkeypatch, url):
    monkeypatch.setattr(hub.Path, "home", lambda: tmp_path)
    args = SimpleNamespace(cmd="hub", action="pair", name="test phone", form="phone", device=None)
    routing = SimpleNamespace(error="", directory="state", settings={"hub_url": url})
    return hub.cli(args, routing)


@pytest.mark.parametrize("url", ["http://example.invalid:3790", "ftp://example.invalid"])
def test_pair_requires_remote_https_before_creating_token(tmp_path, monkeypatch, url):
    with pytest.raises(ValueError, match="HTTPS"):
        pair(tmp_path, monkeypatch, url)
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize("url", [None, "http://[::1]:3790", "https://localhost:8443"])
def test_pair_warns_phone_cannot_reach_loopback(tmp_path, monkeypatch, capsys, url):
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert pair(tmp_path, monkeypatch, url) == 0
    assert "cannot reach this hub" in capsys.readouterr().err


def test_hub_no_hooks_skips_t3_watcher(tmp_path, monkeypatch):
    import t3_adapter

    monkeypatch.setattr(hub.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(hub, "serve", lambda *args: None)
    monkeypatch.setattr(t3_adapter, "watch", lambda *args: pytest.fail("T3 watcher started"))
    args = SimpleNamespace(cmd="hub", action="serve", port=3790)
    routing = SimpleNamespace(error="", directory="state", host="", settings={"no_hooks": True},
                              default_device=lambda: "test")
    assert hub.cli(args, routing) == 0


def test_core_model_download_preserves_destination_on_bad_payload(tmp_path, monkeypatch):
    payload = b"verified model"
    monkeypatch.setattr(install_user, "ROOT", tmp_path)
    monkeypatch.setattr(install_user, "MODELS",
                        {"model.bin": (hashlib.sha256(payload).hexdigest(), len(payload))})
    dest = tmp_path / "models" / "model.bin"
    dest.parent.mkdir()
    dest.write_bytes(b"old model")
    monkeypatch.setattr(verified_download, "urlopen", lambda url, timeout: io.BytesIO(payload + b"extra"))
    with pytest.raises(install_user.Problem, match="size limit"):
        install_user.models()
    assert dest.read_bytes() == b"old model"
    assert list(dest.parent.iterdir()) == [dest]
    monkeypatch.setattr(verified_download, "urlopen", lambda url, timeout: io.BytesIO(payload))
    install_user.models()
    assert dest.read_bytes() == payload


def test_doctor_explains_blocked_download_until_verified_retry(tmp_path, monkeypatch):
    payload = b"verified model"
    monkeypatch.setattr(install_user, "ROOT", tmp_path)
    monkeypatch.setattr(install_user, "MODELS",
                        {"model.bin": (hashlib.sha256(payload).hexdigest(), len(payload))})
    monkeypatch.setattr(diagnostics.routing, "machine_platform", lambda: "linux")
    monkeypatch.setattr(diagnostics.routing, "settings", {"no_hooks": True, "summary": "off"})
    monkeypatch.setattr(diagnostics.routing, "host", "")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(diagnostics.installer, "systemd_session", lambda: False)
    monkeypatch.setattr(diagnostics, "probe", lambda argv, **kwargs: (False, ""))

    def blocked(*args, **kwargs):
        raise URLError("test proxy requires authentication")

    monkeypatch.setattr(verified_download, "urlopen", blocked)
    with pytest.raises(install_user.Problem, match="blocked or unreachable"):
        install_user.models()
    notice = tmp_path / "models" / install_user.MODEL_NETWORK_FAILURE
    assert notice.read_text() == "model.bin"
    report = diagnostics.report(tmp_path, lambda: False, tmp_path / "off")
    model = next(check for check in report["checks"] if check["id"] == "speaker.models")
    assert model["status"] == "fail"
    assert "blocked or unreachable" in model["summary"]
    assert model["fix"]["commands"] == ["sh install.sh --no-hooks"]

    monkeypatch.setattr(verified_download, "urlopen", lambda url, timeout: io.BytesIO(payload))
    install_user.models()
    assert not notice.exists()


def test_doctor_names_occupied_port_for_inactive_linux_hub(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(diagnostics.routing, "machine_platform", lambda: "linux")
    monkeypatch.setattr(diagnostics.routing, "settings", {"hub_serve": True, "local_speaker": False, "no_hooks": True})
    monkeypatch.setattr(diagnostics.routing, "host", "")
    monkeypatch.setattr(diagnostics, "probe", lambda argv, **kwargs: (False, "inactive"))
    monkeypatch.setattr(diagnostics, "hub_port_occupied", lambda: True)
    result = diagnostics.report(tmp_path, lambda: False, tmp_path / "off")
    port = next(check for check in result["checks"] if check["id"] == "hub.port")
    assert port["status"] == "fail"
    assert port["fix"]["commands"] == ["ss -ltnp 'sport = :3790'"]


def test_custom_agent_directories_and_instruction_opt_out(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    home.mkdir()
    folders = {"claude": tmp_path / "Claude custom", "codex": tmp_path / "Codex custom"}
    env = {"CLAUDE_CONFIG_DIR": str(folders["claude"]), "CODEX_HOME": str(folders["codex"])}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    for agent, folder in folders.items():
        folder.mkdir()
        (folder / install_user.AGENT_NOTES[agent]).write_bytes(b"# existing\r\n")

    assert install_user.wire(home, env=env, no_instructions=True) == []
    for agent, folder in folders.items():
        assert (folder / install_user.AGENT_NOTES[agent]).read_bytes() == b"# existing\r\n"
    assert "Adding the Hearwire repair instruction" not in capsys.readouterr().out
    assert install_user.wire(home, env=env) == []
    assert capsys.readouterr().out.count("Adding the Hearwire repair instruction") == 2
    paths = dict(install_user.targets(home))
    for agent, folder in folders.items():
        assert paths[agent].parent == folder
        assert install_user.INSTRUCTION.encode() in (folder / install_user.AGENT_NOTES[agent]).read_bytes()
    assert install_user.wire(home, uninstall=True, env=env) == []
    for agent, folder in folders.items():
        assert (folder / install_user.AGENT_NOTES[agent]).read_bytes() == b"# existing\r\n"
    assert not list(home.iterdir())


def test_doctor_reports_each_unsafe_windows_acl(tmp_path, monkeypatch):
    import windows_acl

    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    config = tmp_path / "config.local.json"
    config.touch()
    (Path.home() / ".hearwire").mkdir(parents=True)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    (tmp_path / "local" / "Hearwire").mkdir(parents=True)
    monkeypatch.setattr(diagnostics.routing, "machine_platform", lambda: "windows")
    monkeypatch.setattr(diagnostics.routing, "settings", {"local_speaker": False, "summary": "off", "no_hooks": True})
    monkeypatch.setattr(diagnostics.routing, "host", "")
    monkeypatch.setattr(diagnostics.installer, "targets", lambda home: [])
    monkeypatch.setattr(windows_acl, "check_path", lambda path, **kwargs: False)
    result = diagnostics.report(tmp_path, lambda: False, tmp_path / "off")
    checks = [check for check in result["checks"] if check["id"].startswith("windows.acl.")]
    assert [check["id"] for check in checks] == [
        "windows.acl.checkout", "windows.acl.config", "windows.acl.state", "windows.acl.tray",
    ]
    for check in checks:
        assert check["status"] == "fail"
        assert "--repair '" + check["detail"] + "'" in check["fix"]["commands"][0]


def test_config_switches_keep_private_prior_settings(tmp_path, monkeypatch):
    config = tmp_path / "config.local.json"
    config.write_text('{"language":"en","summary":"claude"}', encoding="utf-8")
    language_cli.save_language(config, "ja")
    monkeypatch.setattr(talkback, "CONFIG", config)
    assert talkback.apply_summary({"mode": "off"})[0]
    backups = install_user.backups_for(config)[::-1]
    assert [json.loads(path.read_bytes()) for path in backups] == [
        {"language": "en", "summary": "claude"}, {"language": "ja", "summary": "claude"},
    ]
    assert json.loads(config.read_bytes()) == {"language": "ja", "summary": "off"}


def test_auxiliary_logs_keep_one_capped_previous_segment(tmp_path):
    log = tmp_path / "runtime.log"
    log.write_bytes(b"x" * 100)
    for _ in range(4):
        append_log(log, "abcdef", cap=8)
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == {
        "runtime.log": b"abcdef\n", "runtime.log.old": b"abcdef\n",
    }


def test_update_git_process_disables_hooks_fsmonitor_and_configured_ssh(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setenv("GIT_SSH_COMMAND", "custom-client")
    monkeypatch.setattr(hearwire_update.subprocess, "run",
                        lambda args, **kwargs: calls.append((args, kwargs)) or SimpleNamespace(returncode=0))
    hearwire_update._git(tmp_path, "status")
    hearwire_update._git(tmp_path, "fetch", fetching=True)
    for args, kwargs in calls:
        assert args[1:5] == ["-c", f"core.hooksPath={hearwire_update.os.devnull}", "-c", "core.fsmonitor=false"]
        assert kwargs["env"]["GIT_ALLOW_PROTOCOL"] == "file:https:ssh"
        assert kwargs["env"]["GIT_NO_LAZY_FETCH"] == "1"
        assert kwargs["env"]["GIT_SSH_COMMAND"] == "ssh -oBatchMode=yes -oStrictHostKeyChecking=yes"


def test_update_refuses_checkout_scoped_git_command_settings(monkeypatch, tmp_path):
    def git(root, *args, **kwargs):
        assert args[:3] == ("config", "--local", "--includes")
        return SimpleNamespace(stdout="credential.helper\n")

    monkeypatch.setattr(hearwire_update, "_git", git)
    with pytest.raises(ValueError, match="run Git directly"):
        hearwire_update.update(tmp_path, {})
