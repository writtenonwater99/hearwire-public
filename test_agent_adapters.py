import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

import agent_adapters as adapters
from hook import agent_voice

from suite_support import WAIT_TIMEOUT


@pytest.fixture
def found(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARWIRE_DISCOVERY_HOME", str(tmp_path))
    monkeypatch.setattr(adapters.shutil, "which", lambda name: name if name in adapters.ADAPTERS else None)
    return tmp_path


def entry(agent):
    return next(e for e in adapters.discover() if e["id"] == agent)


@pytest.mark.parametrize(("agent", "component", "message"), [
    ("aider", "a%TEMP%b", "Windows Command Prompt"),
    ("gemini", "a$GEMINI_CWDb", "Gemini CLI expands hook placeholders"),
])
def test_discovery_explains_when_a_hook_path_cannot_be_used(found, monkeypatch, agent, component, message):
    monkeypatch.setattr(adapters.install_user, "WINDOWS", agent == "aider")
    monkeypatch.setattr(adapters.install_user, "ROOT", found / component)
    result = entry(agent)
    assert result["setup"] is None and message in result["detail"]
    assert not list(found.iterdir())


@pytest.mark.parametrize("agent", adapters.ADAPTERS)
def test_read_only_discovery_then_single_approved_write(found, agent):
    e = entry(agent)
    assert e["state"] == "needs setup"
    assert not list(found.iterdir())
    revision = e["setup"]["revision"]
    with pytest.raises(ValueError):
        adapters.setup(agent, "stale")
    assert not list(found.iterdir())
    result = adapters.setup(agent, revision)
    assert result == entry(agent)
    assert result["setup"] is None
    if agent == "codex":
        assert "/hooks" in result["detail"]
        assert not (found / ".codex/config.toml").exists()
    else:
        assert result["state"] == "ready"
    with pytest.raises(ValueError):
        adapters.setup(agent, revision)
    check = next(c for c in adapters.health() if c["id"] == "agent." + agent)
    assert check["status"] == ("warn" if agent == "codex" else "ok")


def test_merge_and_backup_preserve_unrelated_user_settings(found):
    path = found / ".gemini/settings.json"
    path.parent.mkdir()
    unrelated = {"hooks": {"BeforeTool": [{"hooks": [{"type": "command", "command": "echo LOCAL"}]}]},
                 "theme": "Dark"}
    path.write_bytes(json.dumps(unrelated).encode())
    revision = entry("gemini")["setup"]["revision"]
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError):
        adapters.setup("gemini", revision)
    before = path.read_bytes()
    adapters.setup("gemini", entry("gemini")["setup"]["revision"])
    data = json.loads(path.read_bytes())
    assert data["theme"] == "Dark" and data["hooks"]["BeforeTool"] == unrelated["hooks"]["BeforeTool"]
    assert data["hooks"]["AfterAgent"][0]["hooks"][0]["timeout"] == 10000
    assert adapters.install_user.backups_for(path)[0].read_bytes() == before


def test_codex_health_reports_saved_trust_and_detects_shifted_hook_keys(found):
    hooks = found / ".codex/hooks.json"
    adapters.setup("codex", entry("codex")["setup"]["revision"])
    events = json.loads(hooks.read_bytes())["hooks"]
    config = hooks.with_name("config.toml")
    trusted = []
    for event, key in (("Stop", "stop"), ("PermissionRequest", "permission_request")):
        identity = dict(event_name=key, hooks=[dict(events[event][0]["hooks"][0], **{"async": False})])
        if event == "PermissionRequest":
            identity["matcher"] = "*"
        expected = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":"),
                                             ensure_ascii=False).encode()).hexdigest()
        trusted.append('[hooks.state.' + json.dumps(f"{hooks}:{key}:0:0") + ']\n'
                       + f'trusted_hash = "sha256:{expected}"\n')
    config.write_text("\n".join(trusted), encoding="utf8")
    assert entry("codex")["trust"] == "trusted"
    assert entry("codex")["state"] == "ready"
    events["Stop"].insert(0, {"hooks": [{"type": "command", "command": "another hook"}]})
    hooks.write_text(json.dumps({"hooks": events}), encoding="utf8")
    assert entry("codex")["trust"] == "review"
    check = next(check for check in adapters.health() if check["id"] == "agent.codex")
    assert check["status"] == "warn"
    assert "/hooks" in check["fix"]["explain"] and check["fix"]["commands"] == []
    assert config.read_text(encoding="utf8") == "\n".join(trusted)


def test_codex_agent_setup_uses_interrupt_limit_and_upgrades_previous_handler(found):
    path = found / ".codex/hooks.json"
    adapters.setup("codex", entry("codex")["setup"]["revision"])
    data = json.loads(path.read_bytes())
    hooks = data["hooks"]
    for event, timeout in (("Interrupt", 3), ("PostToolUse", 10), ("SubagentStop", 10)):
        [group] = hooks[event]
        [handler] = group["hooks"]
        assert "timeout" not in group
        assert handler["async"] is True and handler["timeout"] == timeout

    [group] = hooks["Interrupt"]
    original = dict(group["hooks"][0])
    other = {"type": "command", "command": "other-tool", "timeout": 1}
    group["hooks"] = [dict(original, timeout=10), other]
    path.write_text(json.dumps(data), encoding="utf-8")
    updated = adapters.setup("codex", entry("codex")["setup"]["revision"])
    assert updated["setup"] is None and updated["trust"] == "review"
    assert json.loads(path.read_bytes())["hooks"]["Interrupt"] == [{"hooks": [original, other]}]


def test_discovery_finds_a_cli_in_a_usual_folder_without_path(found, monkeypatch):
    monkeypatch.setattr(adapters.shutil, "which", lambda _: None)
    command = found / ".local/bin" / ("gemini.exe" if os.name == "nt" else "gemini")
    command.parent.mkdir(parents=True)
    command.write_bytes(b"")
    command.chmod(0o700)
    assert entry("gemini")["abilities"]["start"] == "hearwire run gemini"


@pytest.mark.parametrize("existing", [b"not json", b'{"x":1,"x":2}', b'{"hooks": []}', b'{"disableAllHooks":true}'])
def test_preserve_unmergeable_settings(found, existing):
    path = found / ".claude/settings.json"
    path.parent.mkdir()
    path.write_bytes(existing)
    assert entry("claude")["setup"] is None
    assert path.read_bytes() == existing


def test_foreign_plugins_and_user_aider_config(found):
    for agent in ("opencode", "aider"):
        path = adapters._path(agent, found, {})
        path.parent.mkdir(parents=True, exist_ok=True)
        original = b"notifications: false" if agent == "aider" else b"# mine"
        path.write_bytes(original)
        assert entry(agent)["setup"] is None
        assert path.read_bytes() == original


def test_opencode_upgrades_previous_generated_plugin(found):
    from agent_adapters import opencode

    path = adapters._path("opencode", found, {})
    path.parent.mkdir(parents=True)
    expected = opencode.contents(adapters.ROOT, None)
    previous = expected.replace(opencode.SHUTDOWN_COMMENT, b"        child.unref();\n")
    assert previous != expected
    path.write_bytes(previous + b"// User customization\n")
    assert entry("opencode")["setup"] is None
    path.write_bytes(previous)
    result = adapters.setup("opencode", entry("opencode")["setup"]["revision"])
    assert result["state"] == "ready"
    assert path.read_bytes() == expected
    assert adapters.install_user.backups_for(path)[0].read_bytes() == previous


def test_existing_aider_settings_keep_exact_prefix(found):
    path = found / ".aider.conf.yml"
    original = b"# User comment\r\nmodel: ollama/example"
    path.write_bytes(original)
    result = adapters.setup("aider", entry("aider")["setup"]["revision"])
    assert result["state"] == "ready"
    assert path.read_bytes().startswith(original + b"\nnotifications: true")
    assert adapters.install_user.backups_for(path)[0].read_bytes() == original


def test_desktop_apps(found):
    for folder in (".cursor", "AppData/Roaming/Claude"):
        (found / folder).mkdir(parents=True)
    for agent in ("cursor", "claude-desktop"):
        e = entry(agent)
        assert e["state"] == "unsupported" and e["setup"] is None
        assert not any(e["abilities"].values())
    assert "mcp install cursor" in entry("cursor")["detail"]
    assert "Code tab" in entry("claude-desktop")["detail"]


def test_public_payload_only():
    event = agent_voice.payload("gemini", {"hook_event_name": "AfterAgent", "prompt_response": "こんにちは",
                                            "prompt": "private", "cwd": "/work/tool"})
    assert event == dict(version=1, kind="speak", text="こんにちは", project="tool", agent="gemini")
    assert agent_voice.payload("gemini", {"hook_event_name": "BeforeTool"}) is None
    assert agent_voice.payload("opencode", {"text": "a" * 20000})["text"] == "a" * 16384
    assert agent_voice.payload("aider", {"text": "ignored"})["text"] == "Aider is ready."


def test_invalid_payload_and_t3_hook_quiet(found):
    env = dict(os.environ, HOME=str(found), USERPROFILE=str(found), T3CODE_HOME=str(found),
               T3CODE_THREAD_ID="t3-handles-speech")
    for data in (b"bad json", b'{"hook_event_name":"AfterAgent","prompt_response":"ignored"}'):
        result = subprocess.run([sys.executable, str(Path(agent_voice.__file__))], env=env,
                                input=data, capture_output=True, timeout=WAIT_TIMEOUT)
        assert (result.returncode, result.stdout, result.stderr) == (0, b"", b"")
    assert not list(found.iterdir())


def test_opencode_plugin_filters_and_forwards_documented_event(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is needed for the plugin fixture")
    capture = tmp_path / "receive.py"
    capture.write_text("import sys, pathlib\npathlib.Path('received').write_bytes(sys.stdin.buffer.read())\n")
    source = (adapters.ROOT / "hook/opencode.js").read_text()
    (tmp_path / "plugin.mjs").write_text(source.replace("/* HEARWIRE_ARGV */ []", json.dumps([sys.executable, str(capture)])))
    (tmp_path / "fixture.mjs").write_text("""
import { existsSync } from 'node:fs';
import plugin from './plugin.mjs';
const location = {directory: '/project'};
const data = {sessionID: 'session', text: 'public answer', native: {unrelated: 'private'}};
let done;
const finished = new Promise(resolve => done = resolve);
const cleanup = plugin.setup({location, event: {async *subscribe({types}) {
    if (types.join() !== 'session.text.ended') throw new Error('unexpected filter');
    yield {type: 'session.text.ended', location, data};
    yield {type: 'session.reasoning.ended', location, data: {text: 'private'}};
    yield {type: 'session.text.ended', location: {directory: '/other'}, data: {text: 'other'}};
    done();
}}});
await finished;
cleanup();
if (!process.getActiveResourcesInfo().includes('ProcessWrap')) {
    throw new Error('Forwarding child does not keep graceful shutdown open');
}
process.once('beforeExit', () => {
    if (!existsSync('received')) throw new Error('Node exited before forwarding the reply');
});
""")
    subprocess.run([node, "fixture.mjs"], cwd=tmp_path, check=True, timeout=WAIT_TIMEOUT)
    assert json.loads((tmp_path / "received").read_bytes()) == dict(
        cwd="/project", text="public answer", session_id="session")


def test_t3_prefers_native_runtime_over_batch_launcher(tmp_path, monkeypatch):
    import t3_adapter as adapter

    launcher = tmp_path / "bin" / "t3.cmd"
    launcher.parent.mkdir()
    launcher.touch()
    native = tmp_path / "runtime/versions/1.2.3/t3.exe"
    native.parent.mkdir(parents=True)
    native.touch()
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "isolated-appdata"))
    monkeypatch.setenv("T3CODE_CLI_PATH", str(launcher))
    monkeypatch.setattr(adapter.sys, "platform", "win32")
    monkeypatch.setattr(adapter.shutil, "which", lambda name: None)
    assert adapter.command() == [str(native)]
    native.unlink()
    assert adapter.command() is None


def test_t3_start_validates_each_identifier_before_discovery(monkeypatch):
    import t3_adapter as adapter

    monkeypatch.setattr(adapter, "command", lambda: pytest.fail("unexpected command discovery"))
    for args in ((None, "agent", "model"), ("project", "-option", "model"), ("project", "agent", "two words")):
        assert not adapter.start(*args, "hello")[0]


def test_t3_read_strips_reasoning_before_clipping(monkeypatch):
    import t3_adapter as adapter

    messages = [dict(role="assistant", text="a<think>hidden</think>b"),
                dict(role="assistant", text="<think>unfinished")]
    shown = dict(thread=dict(title="<think>hidden</think>title"), messages=messages)
    monkeypatch.setattr(adapter, "command", lambda: ["t3"])
    monkeypatch.setattr(adapter.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(
        a, 0, stdout=json.dumps(shown).encode()))
    ok, data = adapter.read("thread", 2, lambda text: text[:2], copy_reply=True)
    assert ok and data["title"] == "title" and data["messages"] == [dict(role="assistant", text="ab")]
