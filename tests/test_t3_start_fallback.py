"""Phone Start fallback and local T3 credential enrollment."""

import sys
from types import SimpleNamespace

import pytest

import catalog
import relay_writes
import t3_adapter
import t3_controls as controls
import t3_credentials as credentials
import t3_remote as remote
from test_t3_remote import THREAD, MCP, t3_home


AGENTS = [{"instance": "codex", "models": [{"id": "gpt-5.4"}]}]
RECORD = dict(id="a" * 32, project="project", instance="codex", model="gpt-5.4", message="Check totals")


@pytest.fixture
def configured(monkeypatch, tmp_path):
    local = {"t3_phone_runtime_mode": "full-access"}
    monkeypatch.setattr(remote, "local_settings", lambda: local)
    monkeypatch.setattr(credentials, "path", lambda: tmp_path / ".hearwire/t3-mcp.json")
    monkeypatch.delenv(credentials.PORT, raising=False)
    monkeypatch.delenv(credentials.TOKEN, raising=False)
    monkeypatch.setattr(t3_adapter, "command", lambda: ["t3"])
    monkeypatch.setattr(t3_adapter, "catalog", lambda *args, **kwargs: ([{"id": "project"}], AGENTS))
    return local


def test_cli_start_requires_confirmation_and_gives_full_access_disclosure(configured, t3_home, monkeypatch):
    calls = []

    def start(*args):
        calls.append(args)
        return True, {"thread": THREAD}

    monkeypatch.setattr(t3_adapter, "start", start)
    catalog = {"t3Remote": remote.discover(AGENTS)}
    caps = catalog["t3Remote"]
    assert "start" in caps["features"]
    assert caps["startVia"] == "cli" and caps["startRuntimeMode"] == "full-access"
    assert relay_writes.t3_catalog(caps)
    assert remote.start_diagnostic() == ("warn", "CLI", "Phone-started T3 threads run with full access.")
    handler = SimpleNamespace(device="phone", hub=SimpleNamespace(borderline_hold=lambda _: False))
    risky = dict(RECORD, message="Delete the files")
    assert controls.start_fields(handler, {}, catalog, risky) == "confirmation_required"
    assert remote.start(risky) == (False, "confirmation_required")
    assert not calls
    fields = dict(RECORD)
    assert controls.start_fields(handler, {}, catalog, fields) is None
    assert remote.start(fields) == (True, {"thread": THREAD})
    assert calls == [("project", "codex", "gpt-5.4", "Check totals")]
    assert not remote.start(dict(fields, runtimeMode="auto"))[0]
    assert not remote.start(dict(fields, workspace={"type": "worktree", "baseRef": "main"}))[0]
    assert not remote.start(dict(fields, startVia="mcp"))[0]
    assert len(calls) == 1


@pytest.mark.parametrize("mode", [None, "approval-required", "auto-accept-edits", "auto", "FULL-ACCESS"])
def test_narrower_default_and_invalid_modes_keep_cli_off(configured, t3_home, monkeypatch, mode):
    configured.clear()
    if mode:
        configured["t3_phone_runtime_mode"] = mode
    monkeypatch.setattr(t3_adapter, "start", lambda *args: pytest.fail("unexpected CLI launch"))
    caps = remote.discover(AGENTS)
    assert "start" not in caps["features"] and "startVia" not in caps
    assert remote.start_diagnostic()[1] == "Unavailable"
    assert remote.start(dict(RECORD, confirmed=True, startVia="cli", runtimeMode="full-access")) == (
        False, "t3_start_unsupported")


def test_configured_or_broken_grant_never_downgrades_to_cli(configured, t3_home, monkeypatch):
    monkeypatch.setattr(t3_adapter, "start", lambda *args: pytest.fail("unexpected CLI launch"))
    monkeypatch.setenv(credentials.TOKEN, "invalid")
    assert remote.client() is None
    assert "start" not in remote.discover(AGENTS)["features"]
    assert not remote.start(dict(RECORD, confirmed=True))[0]
    client = MCP()
    monkeypatch.setattr(remote, "client", lambda: client)
    configured["t3_phone_mcp_write"] = True
    assert remote.discover(AGENTS)["startVia"] == "mcp"
    assert remote.start_diagnostic() == ("ok", "MCP (approval-required default)", "")
    assert not remote.start(dict(RECORD, confirmed=True, startVia="cli"))[0]


def test_grantless_cli_reports_only_verified_text_access(configured, t3_home, monkeypatch):
    from types import SimpleNamespace
    import json
    calls = []
    info = dict(threadId=THREAD, runtimeMode="full-access")
    def run(argv, args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout=json.dumps(dict(thread=info)).encode())
    monkeypatch.setattr(t3_adapter, "run_cli", run)
    assert "access" in remote.discover(AGENTS)["features"]
    probe = dict(op="access", thread=THREAD, accessVersion=1)
    result = controls.receive(probe)[1]
    assert result["states"] == dict(text="ready", photo="unsupported", answer="unsupported")
    assert relay_writes.t3_reply(probe, result)
    info["threadId"] = "other"
    assert controls.receive(probe)[1] == {"code": "access_unavailable"}
    info.update(threadId=THREAD, archived=True)
    assert controls.receive(probe)[1]["states"]["text"] == "unsupported"
    configured["t3_phone_runtime_mode"] = "approval-required"
    assert controls.receive(probe)[1] == {"code": "unsupported"}
    assert calls == [["thread", "show", THREAD, "--json", "--messages", "1"]] * 3


def test_machine_catalog_advertises_cli_only_when_available(configured, t3_home, monkeypatch):
    import agent_adapters

    monkeypatch.setattr(agent_adapters, "discover", lambda: [])
    monkeypatch.setattr(t3_adapter, "catalog", lambda *args, **kwargs: (
        [{"id": "project"}], [dict(AGENTS[0], runtime="t3")]))
    settings = {"catalog_probe_ollama": False}
    assert catalog.build(settings)["t3Remote"]["startVia"] == "cli"
    monkeypatch.setattr(t3_adapter, "command", lambda: None)
    data = catalog.build(settings)
    assert "start" not in data["t3Remote"]["features"]
    assert data["found"][0]["abilities"]["start"] is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows desktop launcher")
@pytest.mark.parametrize("explicit_shim", [False, True])
def test_windows_desktop_launcher_uses_argv_and_stdin_without_cmd(tmp_path, monkeypatch, explicit_shim):
    home, appdata = tmp_path / "t3", tmp_path / "appdata"
    shim = home / "bin/t3.cmd"
    install = appdata / "Programs/t3code"
    exe, asar = install / "T3 Code (Beta).exe", install / "resources/server.asar"
    for path in (shim, exe, asar):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    monkeypatch.setenv("T3CODE_HOME", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(appdata))
    if explicit_shim:
        monkeypatch.setenv("T3CODE_CLI_PATH", str(shim))
    else:
        monkeypatch.delenv("T3CODE_CLI_PATH", raising=False)
    monkeypatch.setattr(t3_adapter.shutil, "which", lambda _: None)

    def run(argv, *, input, env, **kwargs):
        assert argv[:2] == [str(exe), str(asar / "apps/server/dist/bin.mjs")]
        assert env["ELECTRON_RUN_AS_NODE"] == env["T3CODE_DESKTOP_CLI_LAUNCHER"] == "1"
        assert input == b"Check totals & notes"
        return SimpleNamespace(returncode=0, stdout=b'{"threadId":"mcp:one"}', stderr=b"")

    monkeypatch.setattr(t3_adapter.subprocess, "run", run)
    assert t3_adapter.start("project", "codex", "gpt-5.4", "Check totals & notes") == (True, {"thread": THREAD})


@pytest.mark.skipif(sys.platform != "win32", reason="Windows CLI overrides")
@pytest.mark.parametrize("suffix", ["cmd", "exe"])
def test_windows_cli_override_without_desktop_launcher(tmp_path, monkeypatch, suffix):
    override = tmp_path / f"custom-t3.{suffix}"
    override.touch()
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path / "isolated-home"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "isolated-appdata"))
    monkeypatch.setenv("T3CODE_CLI_PATH", str(override))
    monkeypatch.setattr(t3_adapter.shutil, "which", lambda _: None)
    assert t3_adapter.command() == ([str(override)] if suffix == "exe" else None)


def test_enrollment_validates_oauth_redirect_and_stores_private_grant(configured, monkeypatch):
    calls = []

    def post(port, route, data, *, form=False):
        calls.append(route)
        assert port == 3773
        if route == "register":
            return {"client_id": "test-client"}
        if route == "decision":
            assert data["decision"]["code"] == "pairing-code"
            auth = data["authorization"]
            assert auth["code_challenge_method"] == "S256"
            return {"redirectTo": f"{auth['redirect_uri']}?code=authorization-code&state={auth['state']}"}
        assert form and data["code"] == "authorization-code"
        return {"access_token": "isolated-token-" * 4}

    monkeypatch.setattr(credentials, "post", post)
    assert credentials.configuration() is None
    credentials.enroll(3773, "approval-required", "pairing-code")
    assert calls == ["register", "decision", "token"]
    assert remote.client().port == 3773
    assert not remote.legacy_allowed(configured)
    credentials.path().unlink()
    assert credentials.configuration() is None
