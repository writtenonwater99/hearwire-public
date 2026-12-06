import json
import os
import plistlib
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
from suite_support import WAIT_TIMEOUT

import hearwire
import install_user
from hook import remote_relay

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("use_stdin", [True, False])
def test_public_cli_creates_one_job(tmp_path, use_stdin):
    # A fresh heartbeat simulates the service without starting audio.
    (tmp_path / "heartbeat").touch()
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path),
               HEARWIRE_DIR=str(tmp_path), HEARWIRE_RELAY_HOST="")
    args = [sys.executable, str(ROOT / "hearwire.py"), "say", "--kind", "notify",
            "--agent", "cli", "--project", "Example"]
    if not use_stdin:
        args.append("Ready")
    subprocess.run(args, input="Ready", text=True, env=env, check=True)
    job, = (tmp_path / "spool").glob("*.json")
    data = json.loads(job.read_bytes())
    assert [data[k] for k in ("kind", "text", "source", "title")] == ["notify", "Ready", "cli", "Example"]


@pytest.mark.parametrize("event", [{}, [], {"version": 1, "text": " "},
                                   {"version": 1, "text": "ok", "kind": "unknown"}])
def test_invalid_event(event):
    with pytest.raises(ValueError):
        hearwire.deliver(event)


def test_generic_hub_line():
    event = dict(version=1, text="Ready", project="Example")
    script, payload = remote_relay.decide("desk " + json.dumps(event), 100, me="desk")
    assert Path(script) == ROOT / "hearwire.py"
    assert payload == event


def test_source_only_cli_fails_for_missing_route(tmp_path):
    config = tmp_path / "config.local.json"
    config.write_text('{"local_speaker":false}', encoding="utf-8")
    run = subprocess.run([sys.executable, str(ROOT / "hearwire.py"), "say", "--agent", "local"],
                         input="A real CLI caller needs a useful exit code.", text=True, capture_output=True,
                         env=_env(tmp_path, HEARWIRE_CONFIG=str(config)))
    assert run.returncode == 1 and "hub" in run.stderr.lower()
    assert not _spool(tmp_path)


@pytest.mark.parametrize("agent", install_user.AGENTS)
def test_hook_merge_backup_repeat_and_remove(tmp_path, agent, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    name, _, events = install_user.AGENTS[agent]
    path = tmp_path / ("." + agent) / name
    path.parent.mkdir()
    original = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "original"}]}]}, "extra": 1}
    path.write_text(json.dumps(original))
    install_user.wire(tmp_path)
    first = path.read_bytes()
    instructions = path.parent / ('CLAUDE.md' if agent == 'claude' else 'AGENTS.md')
    installed = instructions.read_bytes()
    assert installed == install_user.INSTRUCTION.encode() + b"\n"
    backup, = install_user.backups_for(path)
    assert json.loads(backup.read_bytes()) == original
    assert list(path.parent.glob("*.bak")) == []
    assert set(json.loads(first)["hooks"]) == set(events)
    install_user.wire(tmp_path)
    assert path.read_bytes() == first
    assert len(install_user.backups_for(path)) == 1
    install_user.wire(tmp_path, uninstall=True)
    assert json.loads(path.read_bytes()) == original
    assert instructions.read_bytes() == b''
    backup, = install_user.backups_for(instructions)
    assert backup.read_bytes() == installed


def test_installer_dry_run(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    env = dict(os.environ, HOME=str(home), USERPROFILE=str(home))
    args = ([sys.executable, str(ROOT / "install_user.py")]
            if os.name == "nt" else ["sh", str(ROOT / "install.sh")])
    result = subprocess.run(args + ["--dry-run", "--hub", "example"], env=env, text=True, capture_output=True, check=True)
    assert "Dry run" in result.stdout
    assert list(home.iterdir()) == []


@pytest.mark.parametrize("cwd", ["/work/Example", r"C:\projects\Example"])
def test_hook_project_from_working_directory(cwd, monkeypatch):
    monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)
    assert hearwire.speak.ident(dict(session_id="test", cwd=cwd))["title"] == "Example"


# ------------------------------------------------------------ audit regressions

def _env(tmp_path, **extra):
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path), HEARWIRE_DIR=str(tmp_path),
               HEARWIRE_RELAY_HOST="", **extra)
    for name in ("T3CODE_THREAD_ID", "HEARWIRE_SUMMARIZER", "HEARWIRE_FROM_RELAY", "HEARWIRE_DEFERRED", "PYTHONUTF8"):
        env.pop(name, None)
    return env


def _spool(tmp_path):
    return [json.loads(p.read_bytes()) for p in sorted((tmp_path / "spool").glob("*.json"))]


CURLY = "It\u2019s \u201cdone\u201d \u2014 na\u00efve caf\u00e9"


def test_hook_reads_utf8_from_the_agent(tmp_path):
    """Agents write UTF-8 JSON; on Windows the pipe decoded it as cp1252 and spoke mojibake."""
    (tmp_path / "heartbeat").touch()
    event = {"hook_event_name": "Stop", "session_id": "abc", "cwd": "/work/Demo", "last_assistant_message": CURLY}
    result = subprocess.run([sys.executable, str(ROOT / "hook" / "speak.py")], env=_env(tmp_path),
                            input=json.dumps(event, ensure_ascii=False).encode("utf-8"), capture_output=True)
    assert (result.returncode, result.stdout, result.stderr) == (0, b"", b"")
    job, = _spool(tmp_path)
    assert job["text"] == CURLY and job["title"] == "Demo"


@pytest.mark.parametrize("command", ["say", "event"])
def test_cli_reads_utf8_from_a_pipe(tmp_path, command):
    (tmp_path / "heartbeat").touch()
    data = CURLY if command == "say" else json.dumps({"version": 1, "text": CURLY}, ensure_ascii=False)
    subprocess.run([sys.executable, str(ROOT / "hearwire.py"), command], env=_env(tmp_path),
                   input=data.encode("utf-8"), check=True)
    assert _spool(tmp_path)[0]["text"] == CURLY


@pytest.mark.parametrize("text", ["$(touch pwned); `touch pwned` | touch pwned & ; ' \" \\ %COMSPEC% !x!",
                                  "--not-an-option", "line one\nline two"])
def test_say_text_is_data_never_a_command(tmp_path, text):
    (tmp_path / "heartbeat").touch()
    subprocess.run([sys.executable, str(ROOT / "hearwire.py"), "say", "--project", "a;b $(c)", "--", text],
                   env=_env(tmp_path), cwd=tmp_path, check=True)
    job, = _spool(tmp_path)
    assert job["text"] == text and job["title"] == "a;b $(c)"
    assert not (tmp_path / "pwned").exists()


@pytest.mark.parametrize("script", ["hook/speak.py", "hook/codex.py"])
@pytest.mark.parametrize("payload", [b"", b"not json", b"[]", b"\xff\xfe\x00", b'{"hook_event_name": "Stop"}',
                                     b'{"hook_event_name": "UserPromptSubmit", "prompt": 5}'])
def test_hooks_exit_zero_and_stay_silent_on_any_input(tmp_path, script, payload):
    """A hook that fails or prints is shown to the user or fed to the model by the host agent."""
    (tmp_path / "heartbeat").touch()
    result = subprocess.run([sys.executable, str(ROOT / script)], env=_env(tmp_path), input=payload,
                            capture_output=True, timeout=WAIT_TIMEOUT)
    assert (result.returncode, result.stdout, result.stderr) == (0, b"", b"")


def test_kill_switch_silences_the_cli(tmp_path):
    (tmp_path / "heartbeat").touch()
    (tmp_path / ".hearwire").mkdir()
    (tmp_path / ".hearwire" / "tts-off").touch()
    subprocess.run([sys.executable, str(ROOT / "hearwire.py"), "say", "Quiet"], env=_env(tmp_path), check=True)
    assert _spool(tmp_path) == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_spool_and_state_are_private_to_the_user(tmp_path):
    (tmp_path / "heartbeat").touch()
    subprocess.run([sys.executable, str(ROOT / "hearwire.py"), "say", "Private"], env=_env(tmp_path), check=True)
    job, = (tmp_path / "spool").glob("*.json")
    assert (tmp_path / "spool").stat().st_mode & 0o077 == 0
    assert job.stat().st_mode & 0o077 == 0
    assert (tmp_path / ".hearwire").stat().st_mode & 0o077 == 0


# -- hub configuration ends up inside an SSH command line

BAD_HOSTS = ["-oProxyCommand=calc", "host; rm -rf ~", "host$(id)", "a b", "host`id`", "host|id", "h\nx", "caf\u00e9"]


@pytest.mark.parametrize("host", BAD_HOSTS)
def test_unsafe_hub_host_disables_the_hub_without_raising(tmp_path, host):
    """routing is imported by every hook: it used to raise at import, which broke each hook with a traceback."""
    path = tmp_path / "config.local.json"
    path.write_text(json.dumps({"hub": host}), encoding="utf-8")
    _, got, device, directory, error = hearwire.routing.load(path, env={})
    assert got == "" and error and hearwire.routing.check(device=device) == ""
    assert hearwire.routing.load(path, env={"HEARWIRE_RELAY_HOST": host})[1] == ""


@pytest.mark.parametrize("settings", [{"hub": "hub", "device": "my laptop"}, {"hub": "hub", "device": "x;id"},
                                      {"hub": "hub", "hub_directory": "-rf"}, {"hub": "hub", "hub_directory": "a; id"},
                                      {"hub": "hub", "hub_directory": "$(id)"}, {"hub": 5}, ["hub"], "hub"])
def test_unsafe_hub_settings_disable_the_hub(tmp_path, settings):
    path = tmp_path / "config.local.json"
    path.write_text(json.dumps(settings), encoding="utf-8")
    _, host, device, directory, error = hearwire.routing.load(path, env={})
    assert host == "" and error
    assert hearwire.routing.check("", device, directory) == ""


def test_broken_local_config_is_reported_not_raised(tmp_path):
    path = tmp_path / "config.local.json"
    path.write_text("{not json", encoding="utf-8")
    settings, host, _, _, error = hearwire.routing.load(path, env={})
    assert (settings, host) == ({}, "") and "unreadable" in error


def test_valid_hub_settings_are_kept(tmp_path):
    path = tmp_path / "config.local.json"
    path.write_text(json.dumps({"hub": "me@hub.example", "device": "desk-1", "hub_directory": "/srv/hw.d"}))
    assert hearwire.routing.load(path, env={})[1:] == ("me@hub.example", "desk-1", "/srv/hw.d", "")
    assert hearwire.routing.load(tmp_path / "absent.json", env={})[1] == ""


def test_default_device_name_is_shell_safe(monkeypatch):
    monkeypatch.setattr(hearwire.routing.socket, "gethostname", lambda: "Ann's Mac Book (2).local")
    assert hearwire.routing.check(device=hearwire.routing.default_device()) == ""


def test_installer_rejects_an_unsafe_hub(tmp_path):
    result = subprocess.run([sys.executable, str(ROOT / "install_user.py"), "--dry-run", "--hub", "x; rm -rf ~"],
                            env=_env(tmp_path), text=True, capture_output=True)
    assert result.returncode != 0 and "--hub" in result.stderr and "Traceback" not in result.stderr


# -- hook wiring

def _wired(tmp_path, agent, monkeypatch, content=None):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    path = tmp_path / ("." + agent) / install_user.AGENTS[agent][0]
    path.parent.mkdir(exist_ok=True)
    if content is not None:
        path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
    return path


def test_windows_hook_command_survives_git_bash(monkeypatch):
    """Claude Code runs hooks through Git Bash on Windows: an unquoted backslash path loses its
    separators there and the hook never runs."""
    import shlex
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(install_user, "WINDOWS", True)
    monkeypatch.setattr(install_user, "PY", r"C:\Users\Some One\hearwire\.venv\Scripts\python.exe")
    command = install_user.hook_command("speak.py")
    python, script = shlex.split(command)             # how a POSIX shell reads it
    assert python == "C:/Users/Some One/hearwire/.venv/Scripts/python.exe"
    assert script == (ROOT / "hook" / "speak.py").as_posix() and "\\" not in command
    monkeypatch.setattr(install_user, "PY", r"C:\Users\a$b\python.exe")
    assert shlex.split(install_user.hook_command("speak.py"))[0] == "C:/Users/a$b/python.exe"


def test_posix_hook_command_is_shell_quoted(monkeypatch):
    import shlex
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(install_user, "WINDOWS", False)
    monkeypatch.setattr(install_user, "PY", "/home/some one/.venv/bin/python")
    assert shlex.split(install_user.hook_command("codex.py"))[0] == "/home/some one/.venv/bin/python"


def test_claude_hooks_never_make_the_agent_wait(tmp_path, monkeypatch):
    path = _wired(tmp_path, "claude", monkeypatch)
    assert install_user.wire(tmp_path) == []
    hooks = json.loads(path.read_bytes())["hooks"]
    entry = lambda event: hooks[event][0]["hooks"][0]
    assert entry("Stop")["async"] is True and entry("Notification")["async"] is True
    for event in ("PostToolUse", "PostToolUseFailure", "PermissionDenied", "SessionEnd"):
        assert entry(event)["async"] is True and entry(event)["timeout"] == 10
    assert "async" not in entry("UserPromptSubmit")       # its output is context for the model
    assert all(entry(e)["timeout"] == 10 for e in hooks)
    assert hooks["Notification"][0]["matcher"] == "permission_prompt|idle_prompt|elicitation_dialog"


def test_codex_permission_hook_has_a_matcher(tmp_path, monkeypatch):
    path = _wired(tmp_path, "codex", monkeypatch)
    install_user.wire(tmp_path)
    assert json.loads(path.read_bytes())["hooks"]["PermissionRequest"][0]["matcher"] == "*"


@pytest.mark.parametrize("phone_approvals", [False, True])
def test_codex_lifecycle_hook_timeouts_and_interrupt_upgrade(tmp_path, monkeypatch, phone_approvals):
    path = _wired(tmp_path, "codex", monkeypatch)
    assert install_user.wire(tmp_path, phone_approvals=phone_approvals) == []
    data = json.loads(path.read_bytes())
    hooks = data["hooks"]
    for event, timeout in (("Interrupt", 3), ("PostToolUse", 10), ("SubagentStop", 10)):
        [group] = hooks[event]
        [entry] = group["hooks"]
        assert "timeout" not in group
        assert entry["async"] is True and entry["timeout"] == timeout
    assert hooks["PermissionRequest"][0]["hooks"][0]["timeout"] == (35 if phone_approvals else 10)

    displaced = {"type": "command", "command": "other-tool", "timeout": 1}
    interrupt = hooks["Interrupt"][0]["hooks"]
    original = dict(interrupt[0])
    interrupt[0]["timeout"] = 10
    interrupt.append(displaced)
    path.write_text(json.dumps(data), encoding="utf-8")
    assert install_user.wire(tmp_path, phone_approvals=phone_approvals) == []
    groups = json.loads(path.read_bytes())["hooks"]["Interrupt"]
    assert groups == [{"hooks": [original, displaced]}]


@pytest.mark.parametrize("agent", install_user.AGENTS)
def test_earlier_hook_form_is_upgraded_in_place_and_removed(tmp_path, agent, monkeypatch):
    """The first release wrote an unquoted backslash command without async. A rerun must replace
    it rather than add a second hook (two voices), and uninstall must still find it."""
    _, script, events = install_user.AGENTS[agent]
    legacy = {"type": "command", "command": f"{sys.executable} {ROOT / 'hook' / script}", "timeout": 10}
    other = {"type": "command", "command": "other-tool"}
    original = {"hooks": {"Stop": [{"hooks": [dict(legacy), other]}], "Other": [{"hooks": [other]}]}}
    path = _wired(tmp_path, agent, monkeypatch, original)
    install_user.wire(tmp_path)
    hooks = json.loads(path.read_bytes())["hooks"]
    ours = [h for g in hooks["Stop"] for h in g["hooks"] if h != other]
    assert len(ours) == 1 and ours[0]["command"] == install_user.hook_command(script)
    assert hooks["Stop"][0]["hooks"][1] == other and hooks["Other"] == [{"hooks": [other]}]
    install_user.wire(tmp_path, uninstall=True)
    assert json.loads(path.read_bytes()) == {"hooks": {"Stop": [{"hooks": [other]}], "Other": [{"hooks": [other]}]}}


@pytest.mark.parametrize("content", ["{broken", "[]", '{"hooks": []}', '{"hooks": {"Stop": {}}}'])
def test_unparseable_settings_are_reported_and_left_untouched(tmp_path, monkeypatch, content):
    path = _wired(tmp_path, "claude", monkeypatch, content)
    codex = _wired(tmp_path, "codex", monkeypatch)
    problems = install_user.wire(tmp_path)
    assert len(problems) == 1 and str(path) in problems[0]
    assert path.read_text(encoding="utf-8") == content and install_user.backups_for(path) == []
    assert "hooks" in json.loads(codex.read_bytes())          # the other agent is still wired


def test_settings_keep_non_ascii_text_and_user_groups(tmp_path, monkeypatch):
    original = {"note": "caf\u00e9 \u2014 \u65e5\u672c", "hooks": {"Stop": [{"hooks": []}]}}
    path = _wired(tmp_path, "claude", monkeypatch, json.dumps(original, ensure_ascii=False))
    install_user.wire(tmp_path)
    assert "caf\u00e9 \u2014 \u65e5\u672c" in path.read_text(encoding="utf-8")
    install_user.wire(tmp_path, uninstall=True)
    assert json.loads(path.read_text(encoding="utf-8")) == original


def test_symlinked_settings_are_written_through(tmp_path, monkeypatch):
    """Settings kept in a dotfiles repository are symlinks: replacing the link would detach them."""
    real = tmp_path / "dotfiles" / "settings.json"
    real.parent.mkdir()
    real.write_text("{}")
    link = _wired(tmp_path, "claude", monkeypatch)
    try:
        link.symlink_to(real)
    except OSError:
        pytest.skip("symlinks need a privilege on this Windows account")
    install_user.wire(tmp_path)
    assert link.is_symlink() and "hooks" in json.loads(real.read_text())


def test_linked_settings_backups_stay_out_of_the_dotfiles_folder(tmp_path, monkeypatch, capsys):
    real = tmp_path / "dotfiles" / "settings.json"
    real.parent.mkdir()
    real.write_text('{"theme": "dark"}')
    older = real.parent / "settings.json.hearwire-5.bak"
    older.write_text("{}")
    link = _wired(tmp_path, "claude", monkeypatch)
    try:
        link.symlink_to(real)
    except OSError:
        pytest.skip("symlinks need a privilege on this Windows account")
    install_user.wire(tmp_path)
    out = capsys.readouterr().out
    backup, = install_user.backups_for(real)
    assert json.loads(backup.read_text()) == {"theme": "dark"}
    assert backup.parent == install_user.backup_location() != real.parent
    assert sorted(p.name for p in real.parent.iterdir()) == ["settings.json", "settings.json.hearwire-5.bak"]
    assert f"private backups are stored in {install_user.backup_location()}" in out
    old_line, = [line for line in out.splitlines() if line.startswith("Older Hearwire backups")]
    assert old_line == (f"Older Hearwire backups of settings.json remain in {real.parent} and can contain "
                        f"credentials: settings.json.hearwire-5.bak. New backups go to "
                        f"{install_user.backup_location()}. Delete the old ones when you no longer need them.")
    if os.name != "nt":
        assert backup.stat().st_mode & 0o777 == 0o600
        assert backup.parent.stat().st_mode & 0o777 == 0o700


# -- installer flow (no services, models or audio: those calls are replaced)

@pytest.fixture
def installer(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(install_user, "WINDOWS", False)
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    root = tmp_path / "checkout"
    root.mkdir()
    calls = []
    monkeypatch.setattr(install_user, "ROOT", root)
    monkeypatch.setattr(install_user.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(install_user, "services", lambda name, script, uninstall: calls.append((name, uninstall)))
    monkeypatch.setattr(install_user, "systemd_session", lambda: True)
    monkeypatch.setattr(install_user, "models", lambda: calls.append("models"))
    # The tmp checkout has no voices/ catalogue: record the tuned-voice step instead of downloading.
    monkeypatch.setattr(install_user, "install_voice_assets", lambda source: calls.append("voices"))
    monkeypatch.setattr(install_user, "preflight", lambda: calls.append("preflight"))
    monkeypatch.setattr(install_user.subprocess, "run",
                        lambda argv, **k: calls.append(argv[-1]) or subprocess.CompletedProcess(argv, 0))

    def run(*argv):
        monkeypatch.setattr(sys, "argv", ["install_user.py", *argv])
        install_user.main()
        return calls
    run.home, run.root, run.calls = home, root, calls
    return run


def test_install_checks_audio_before_changing_anything_and_ends_with_the_played_test(installer):
    assert installer() == ["preflight", "models", "voices", ("speaker", False), "test"]
    assert "hooks" in json.loads((installer.home / ".claude" / "settings.json").read_bytes())
    assert json.loads((installer.root / "config.local.json").read_bytes())["device_form"] in ("desktop", "laptop")


def test_install_fails_when_the_test_line_did_not_play(installer, monkeypatch):
    monkeypatch.setattr(install_user.subprocess, "run", lambda argv, **k: subprocess.CompletedProcess(argv, 1))
    with pytest.raises(install_user.Problem, match="did not play"):
        installer()


def test_hub_install_adds_the_relay(installer):
    assert installer("--hub", "hub.example", "--no-hooks") == ["preflight", "models", "voices", ("speaker", False),
                                                               ("relay", False), "test"]
    assert json.loads((installer.root / "config.local.json").read_bytes())["hub"] == "hub.example"
    assert not (installer.home / ".claude" / "settings.json").exists()


@pytest.mark.parametrize("phase", [(), ("--dry-run",), ("--check-options",)])
def test_agent_only_install_rejects_missing_hub_in_every_phase(installer, phase):
    with pytest.raises(install_user.Problem, match="--hub"):
        installer("--no-speaker", *phase)
    assert installer.calls == [] and not (installer.home / ".claude" / "settings.json").exists()


def test_no_speaker_install_needs_a_hub_and_touches_no_audio(installer):
    assert installer("--no-speaker", "--hub", "hub.example") == []        # no models, services or test
    assert json.loads((installer.root / "config.local.json").read_bytes()) == {"hub": "hub.example",
                                                                               "local_speaker": False}
    assert "hooks" in json.loads((installer.home / ".claude" / "settings.json").read_bytes())
    installer("--hub", "hub.example")                                     # later given a speaker
    assert "local_speaker" not in json.loads((installer.root / "config.local.json").read_bytes())


def test_uninstall_removes_hooks_even_when_a_service_cannot_be_removed(installer, monkeypatch):
    installer("--no-speaker", "--hub", "hub.example")
    settings = installer.home / ".claude" / "settings.json"

    def broken(name, script, uninstall):
        raise subprocess.CalledProcessError(1, ["systemctl"])
    monkeypatch.setattr(install_user, "services", broken)
    with pytest.raises(install_user.Problem, match="speaker service"):
        installer("--uninstall")
    assert "hooks" not in json.loads(settings.read_bytes())


@pytest.mark.parametrize("owned", [True, False])
def test_hub_uninstall_takes_only_owned_receipt_artifacts(installer, monkeypatch, capsys, owned):
    from contextlib import nullcontext

    import delivery_receipts
    from delivery_receipts import Ledger

    (installer.root / "config.local.json").write_text('{"hub_serve":true,"hub_directory":"custom-spool"}', encoding="utf8")
    spool = installer.home / "custom-spool"
    spool.mkdir()
    retained = spool / "events.jsonl"
    retained.write_bytes(b"existing spool")
    ledger = Ledger(spool)
    assert ledger.ensure_private(create=True)
    ledger.path.write_bytes(b"old corrupt ledger")
    os.utime(ledger.path, (1, 1))
    assert ledger.reserve(b"pair", b"key", b"body", "tell", {})[0] == "reserved"
    [(_, archive)] = ledger.quarantines()
    journal = ledger.path.with_name(ledger.path.name + "-journal")
    journal.write_bytes(b"abandoned journal")
    installer("--uninstall", "--dry-run", "--no-hooks")
    assert "Would also remove the hub delivery receipt ledger" in capsys.readouterr().out
    assert ledger.path.is_file() and journal.is_file()

    def remove_service(name, script, uninstall):
        assert uninstall
        if name == "hub" and not owned:
            return install_user.service_conflict("foreign hub", True)

    monkeypatch.setattr(install_user, "services", remove_service)
    monkeypatch.setattr(delivery_receipts, "idle_hub", lambda _: nullcontext())
    installer("--uninstall", "--no-hooks")
    assert ledger.path.exists() is not owned and journal.exists() is not owned
    assert archive.exists() is not owned
    assert retained.read_bytes() == b"existing spool"


@pytest.mark.parametrize("activity", ["older_default_port", "instance_lock"])
def test_uninstall_keeps_ledger_for_a_hub_started_by_hand(installer, monkeypatch, capsys, activity):
    from contextlib import nullcontext
    import socket

    import delivery_receipts as receipts

    (installer.root / "config.local.json").write_text('{"hub_serve":true}', encoding="utf8")
    spool = installer.home / ".hearwire"
    spool.mkdir()
    ledger = receipts.Ledger(spool)
    assert ledger.reserve(b"pair", b"key", b"body", "tell", {})[0] == "reserved"
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        monkeypatch.setattr(receipts, "HUB_PORT", listener.getsockname()[1])
        if activity == "older_default_port":
            listener.listen()
        else:
            listener.close()
        with receipts.hub_instance(spool) if activity == "instance_lock" else nullcontext():
            installer("--uninstall", "--no-hooks")
            assert "Kept the hub delivery receipt ledger" in capsys.readouterr().out
    assert ledger.path.is_file() and ledger.storage()["count"] == 1


def test_broken_local_config_stops_the_installer_before_any_change(installer):
    (installer.root / "config.local.json").write_text("{oops")
    with pytest.raises(install_user.Problem, match="config.local.json"):
        installer()
    assert installer.calls == []


def test_windows_service_runs_without_a_console_window(tmp_path, monkeypatch):
    """python.exe started directly by an interactive task shows a console window at every logon."""
    (tmp_path / "System32").mkdir()
    (tmp_path / "System32" / "conhost.exe").touch()
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    exe, arguments = install_user.windows_action([r"C:\a b\python.exe", r"C:\a b\speaker.py", "run"])
    assert exe.endswith("conhost.exe")
    assert arguments == '--headless "C:\\a b\\python.exe" "C:\\a b\\speaker.py" run'
    monkeypatch.setenv("SystemRoot", str(tmp_path / "absent"))
    assert install_user.windows_action(["python.exe", "speaker.py", "run"]) == ("python.exe", "speaker.py run")


# -- the self-test must prove playback, not queueing

@pytest.fixture
def played(tmp_path, monkeypatch):
    """hearwire.self_test against a stand-in speaker: `lines` is what speaker.py would log."""
    log = tmp_path / "hearwire-speaker.log"
    log.write_text("2026-01-01 00:00:00 ready: kokoro loaded in 1.00s warmup 0.50s voice=af_bella out='Desk Speakers'\n"
                   f"2026-01-01 00:00:01 spoke speak pieces=2 chars={len(hearwire.TEST_TEXT)} underruns=0\n")
    monkeypatch.setattr(hearwire.speak, "VOICE_DIR", str(tmp_path))
    monkeypatch.setattr(hearwire.speak, "OFF", str(tmp_path / "tts-off"))
    monkeypatch.setattr(hearwire.speak, "HEARTBEAT", str(tmp_path / "heartbeat"))
    monkeypatch.setattr(hearwire.routing, "settings", {})

    (tmp_path / "heartbeat").touch()

    def run(*lines, timeout=0.3):
        from types import SimpleNamespace

        now = 0.0
        def tick(seconds):
            nonlocal now
            now += seconds

        monkeypatch.setattr(hearwire, "time", SimpleNamespace(
            monotonic=lambda: now, time=lambda: (tmp_path / "heartbeat").stat().st_mtime, sleep=tick))
        def enqueue(text, *a, **k):
            with log.open("a") as f:
                f.writelines(line.format(n=len(text)) + "\n" for line in lines)
        monkeypatch.setattr(hearwire.speak, "enqueue", enqueue)
        return hearwire.self_test(timeout=timeout, poll=0.01)
    return run


def test_self_test_passes_only_on_the_speakers_own_report(played, capsys):
    assert played("2026-01-01 00:01:00 spoke speak pieces=2 first-audio=0.40s enqueue-to-first=0.50s chars={n} underruns=0") == 0
    out = capsys.readouterr().out
    assert "'Desk Speakers'" in out and "Ask the user" in out


@pytest.mark.parametrize("lines", [
    (),                                                              # queued, never played: the old "success"
    ("2026-01-01 00:01:00 spoke speak pieces=2 chars=7 underruns=0",),  # some other job
    ("2026-01-01 00:01:00 spoke speak pieces=0 chars={n} underruns=0",),  # nothing was synthesized
    ("2026-01-01 00:01:00 run: FATAL OSError('PortAudio library not found')",),
    ("2026-01-01 00:01:00 audio: still down, requeued 57 chars",),
    ("2026-01-01 00:01:00 stale: dropped speak aged 300s chars={n}",),
])
def test_self_test_fails_when_nothing_was_played(played, capsys, lines):
    assert played(*lines) == 1
    assert "CHECK" in capsys.readouterr().out


def test_self_test_reports_a_kill_switch_and_a_speakerless_machine(played, tmp_path, monkeypatch, capsys):
    (tmp_path / "off").touch()
    assert played("spoke speak pieces=1 chars={n} underruns=0") == 1 and "kill switch" in capsys.readouterr().out
    (tmp_path / "off").unlink()
    monkeypatch.setattr(hearwire.routing, "settings", {"local_speaker": False})
    assert played() == 2


def test_doctor_reports_a_disabled_hub(monkeypatch, capsys, tmp_path):
    import diagnostics

    monkeypatch.setattr(diagnostics, "undelivered_path", lambda: tmp_path / "undelivered.jsonl")
    monkeypatch.setattr(hearwire.routing, "error", "hub must be an SSH alias; hub disabled")
    monkeypatch.setattr(hearwire.routing, "settings", {"local_speaker": False})
    monkeypatch.setattr(hearwire.routing, "host", "")
    monkeypatch.setattr(hearwire.speak, "OFF", str(tmp_path / "tts-off"))
    outcome = {}
    assert hearwire.doctor(outcome) == 1
    out = capsys.readouterr().out
    assert ("Hub settings", False) in outcome["checks"] and outcome["warnings"] == []
    assert "CHECK Hub settings: Check config.local.json." in out and "INFO Device name:" in out
    assert 'Hub configuration (diagnostic data): "hub must be an SSH alias' in out


@pytest.mark.parametrize("offer", [True, False, None])
def test_doctor_reports_local_t3_cli_json_capability(monkeypatch, capsys, tmp_path, offer):
    from types import SimpleNamespace

    import diagnostics
    import t3_adapter
    import t3_remote

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(hearwire, "ROOT", tmp_path)
    monkeypatch.setattr(hearwire, "_privacy_roots", lambda: [tmp_path])
    monkeypatch.setattr(hearwire, "subprocess", SimpleNamespace(run=lambda *a, **k: SimpleNamespace(
        stdout="fixture", stderr="", returncode=0)))
    monkeypatch.setattr(hearwire.routing, "settings", {"local_speaker": False, "no_hooks": True})
    monkeypatch.setattr(hearwire.routing, "host", "")
    monkeypatch.setattr(diagnostics, "wake_report", lambda _: {})
    monkeypatch.setattr(t3_remote, "start_diagnostic", lambda: ("skip", "", ""))
    launcher = [str(tmp_path / "t3")]
    monkeypatch.setattr(t3_adapter, "command", lambda: launcher if offer is not None else None)
    calls = []

    def run(argv, args, **kwargs):
        assert list(argv) == launcher
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout=b"--json" if offer else b"Usage: thread send", stderr=b"")

    monkeypatch.setattr(t3_adapter, "run_cli", run)
    report = diagnostics.report(tmp_path, lambda: False, str(tmp_path / "off"))
    rows = [row for row in report["checks"] if row["id"] == "t3.cli_send_json"]
    hearwire.doctor()
    lines = [line for line in capsys.readouterr().out.splitlines() if "T3 CLI thread send --json" in line]
    if offer is None:
        assert rows == lines == calls == []
    else:
        [row] = rows
        detail = "available" if offer else "not detected"
        assert (row["status"], row["detail"]) == ("ok" if offer else "skip", detail)
        assert lines == [f"INFO T3 CLI thread send --json is {detail}."]
        assert calls == [["thread", "send", "--help"]]


def test_setup_prompt_and_repository_are_the_same_everywhere():
    import re
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    match = re.search(r"```text\n(Set up Hearwire[\s\S]*?)\n```", readme)
    assert match is not None, "README.md should contain the copyable ```text setup prompt"
    prompt = " ".join(match.group(1).split())
    assert all(term in prompt for term in ("github.com/writtenonwater99/hearwire-public", "SETUP.md", "dry run",
                                           "where I want to listen", "each agent"))
    setup = (ROOT / "SETUP.md").read_text(encoding="utf-8")
    assert "-ExecutionPolicy Bypass -File .\\install.ps1" in setup and "libportaudio2" in setup
    for name in ("AGENTS.md", ".claude/CLAUDE.md"):
        assert "SETUP.md" in (ROOT / name).read_text(encoding="utf-8")


def test_the_star_request_has_one_source_and_agents_only_pass_it_on():
    assert hearwire.STAR_LINE == ("If Hearwire is useful, a star helps: "
                                  "https://github.com/writtenonwater99/hearwire-public")
    for name in ("SETUP.md", "AGENTS.md", ".claude/CLAUDE.md"):
        text = (ROOT / name).read_text(encoding="utf-8")
        # No sentence of their own: the agent runs doctor once and passes its line on.
        assert "a star helps" not in text, name
        assert "After the first agent reply has played and the user confirms hearing it" in text, name
        assert "run `hearwire doctor` once and pass on its star line if it prints one" in text, name
        assert "Star only on an explicit yes" in text and "Never star automatically" in text, name
        assert "ask again" in text, name


def test_shipped_wording_carries_no_development_labels():
    import re

    for name in ("README.md", "SETUP.md"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert "test laptop" not in text, name
    assert "a test Windows PC" in (ROOT / "README.md").read_text(encoding="utf-8")
    labels = re.compile(r"pre-publication|second security review|\bround \d|\bwave \d|# OP\d+ findings|"
                        r"Security review \d|\d{4}-\d{2}-\d{2} prototype|\(\d{4}-\d{2}-\d{2}\)", re.I)
    for path in [*(ROOT / "tests").glob("test_security_review*.py"), ROOT / "core" / "bgfx.py", ROOT / "tools" / "interop" / "generate_wave5_vectors.py"]:
        found = labels.search(path.read_text(encoding="utf-8"))
        assert found is None, (path.name, found and found.group())


def test_doctor_prints_the_star_line_once_and_only_when_healthy(monkeypatch, capsys, tmp_path):
    import diagnostics

    found = {"checks": [("Voice model", True), ("Hub settings", False)], "warnings": []}
    probes = []

    def forbidden(name):
        def call(*args, **kwargs):
            probes.append(name)
            raise AssertionError(f"the star decision called {name}")
        return call

    def plain_doctor(outcome):
        # Plain doctor's own work happens here; anything that probes after it returns is the star decision's.
        outcome.update(checks=list(found["checks"]), warnings=list(found["warnings"]))
        for name in ("report", "probe"):
            monkeypatch.setattr(diagnostics, name, forbidden("diagnostics." + name))
        for name in ("run", "Popen", "check_output", "call"):
            monkeypatch.setattr(subprocess, name, forbidden("subprocess." + name))
        return int(not all(passed for _, passed in outcome["checks"]))

    def main():
        try:
            return hearwire.main()
        finally:
            for name in ("run", "Popen", "check_output", "call"):
                monkeypatch.setattr(subprocess, name, real[name])

    real = {name: getattr(subprocess, name) for name in ("run", "Popen", "check_output", "call")}
    monkeypatch.setattr(hearwire, "STAR_MARKER", tmp_path / ".github-star-shown")
    monkeypatch.setattr(hearwire, "doctor", plain_doctor)
    monkeypatch.setattr(hearwire.routing, "settings", {})
    monkeypatch.setattr(sys, "argv", ["hearwire", "doctor"])

    assert main() == 1 and capsys.readouterr().out == ""                 # a failed check
    found["checks"][1] = ("Hub settings", True)
    found["warnings"] = ["Speaker spool"]
    assert main() == 0 and capsys.readouterr().out == ""                 # a printed warning is not healthy
    found["warnings"] = []
    found["checks"] = []
    assert main() == 0 and capsys.readouterr().out == ""                 # no checks: no clear answer
    assert not hearwire.STAR_MARKER.exists()
    found["checks"] = [("Voice model", True), ("Hub settings", True)]
    monkeypatch.setattr(hearwire.routing, "settings", {"github_star_prompt": False})
    assert main() == 0 and capsys.readouterr().out == ""                 # turned off
    monkeypatch.setattr(hearwire.routing, "settings", {})
    assert main() == 0 and capsys.readouterr().out == hearwire.STAR_LINE + "\n"
    assert hearwire.STAR_MARKER.exists()
    assert main() == 0 and capsys.readouterr().out == ""                 # never twice
    assert probes == []                  # the decision read plain doctor's results and ran no check of its own
    monkeypatch.setattr(sys, "argv", ["hearwire", "doctor", "--json"])
    hearwire.STAR_MARKER.unlink()
    monkeypatch.setattr(diagnostics, "report", lambda *args: {"checks": [], "next": None})
    monkeypatch.setattr(hearwire.privacy, "storage_report", lambda files: {})
    hearwire.main()
    assert hearwire.STAR_LINE not in capsys.readouterr().out             # JSON output stays JSON


def test_deferred_cli_event_is_delivered_by_the_child(tmp_path):
    (tmp_path / "heartbeat").touch()
    event = tmp_path / "evt.json"
    event.write_text(json.dumps({"version": 1, "text": CURLY, "project": "Demo"}), encoding="utf-8")
    subprocess.run([sys.executable, str(ROOT / "hearwire.py"), "--event", str(event)], env=_env(tmp_path), check=True)
    job, = _spool(tmp_path)
    assert (job["text"], job["title"]) == (CURLY, "Demo") and not event.exists()


def test_speaker_logs_why_it_could_not_start(tmp_path, monkeypatch):
    """A detached service has no console: an unlogged start failure left nothing to diagnose."""
    from test_speaker_fakes import load_speaker
    module = load_speaker(tmp_path, monkeypatch)
    monkeypatch.setattr(module, "_single_instance", lambda: True)
    monkeypatch.setattr(module, "start_heartbeat", lambda: None)
    monkeypatch.setattr(module.os, "umask", lambda mask: 0)

    def broken():
        raise OSError("PortAudio library not found")
    monkeypatch.setattr(module, "Speaker", broken)
    with pytest.raises(OSError):
        module.main(["speaker.py", "run"])
    assert "run: FATAL OSError('PortAudio library not found')" in open(module.LOG, encoding="utf-8").read()


def test_bgfx_task_install_and_removal(installer, monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(install_user, "WINDOWS", True)
    (installer.root / "config.local.json").write_text('{"bgfx": true}')
    assert ("background fx", False) in installer("--no-hooks")
    assert ("background fx", True) in installer("--uninstall", "--no-hooks")


def test_bgfx_registers_headless_run(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(install_user, "WINDOWS", True)
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    (tmp_path / "System32").mkdir()
    (tmp_path / "System32/conhost.exe").touch()
    monkeypatch.setattr(install_user.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], 1))
    calls = []
    monkeypatch.setattr(install_user, "powershell", lambda command, **kw: calls.append(kw))
    install_user.services("background fx", "bgfx.py", False)
    registration = calls[-1]
    assert registration["HW_TASK"] == "Hearwire background fx"
    assert registration["HW_EXE"].endswith("conhost.exe")
    assert registration["HW_ARGS"] == "--headless " + subprocess.list2cmdline(
        [install_user.PY, str(install_user.ROOT / "bgfx.py"), "run"])


def test_hub_install_headless(installer):
    assert installer("--hub-serve", "--no-hooks") == ["models", "voices", ("hub", False), ("phone", False)]
    settings = json.loads((installer.root / "config.local.json").read_bytes())
    assert settings["hub_directory"] == ".voice-spool" and settings["device"] == "phone"


def test_say_here_skips_remote_routing(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["hearwire", "say", "--here", "local"])
    monkeypatch.setattr(hearwire.speak, "OFF", "absent-test-kill-switch")
    monkeypatch.setattr(hearwire.routing, "settings", {})
    monkeypatch.setattr(hearwire.speak, "defer", lambda *args: pytest.fail("used hub"))
    jobs = []
    monkeypatch.setattr(hearwire.speak, "enqueue", lambda text, *a, **kw: jobs.append(text))
    assert hearwire.main() == 0
    assert jobs == ["local"]


def test_tap_installer_and_uninstaller(tmp_path, monkeypatch):
    calls = []
    root = tmp_path / "checkout"
    root.mkdir()
    monkeypatch.setattr(install_user, "ROOT", root)
    monkeypatch.setattr(subprocess, "run", lambda argv, **kwargs: calls.append((argv, kwargs)))
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **k: "")
    monkeypatch.delenv("HEARWIRE_TAP_SIGN", raising=False)
    install_user.mac_tap(tmp_path)
    assert len(calls) == 1 and calls[0][0] == ["xcrun", "--find", "swiftc"]
    monkeypatch.setenv("HEARWIRE_TAP_SIGN", "test identity")
    install_user.mac_tap(tmp_path)
    assert calls[-1][0] == ["bash", str(root / "tools/mac-tap/build.sh"), "install"]
    assert calls[-1][1]["env"]["HEARWIRE_DIR"] == str(root)
    plist = tmp_path / "Library/LaunchAgents/hearwire-tap.plist"
    plist.parent.mkdir(parents=True)
    plist.write_bytes(plistlib.dumps({"EnvironmentVariables": {"HEARWIRE_DIR": str(root)}}))
    app = tmp_path / "Library/Application Support/Hearwire/HearwireTap.app"
    app.mkdir(parents=True)
    stop = root / "tap-stop"
    stop.touch()
    monkeypatch.setattr(os, "getuid", lambda: 501, raising=False)
    install_user.mac_tap(tmp_path, uninstall=True)
    assert calls[-1][0] == ["launchctl", "bootout", "gui/501/hearwire-tap"]
    assert not plist.exists() and not app.exists() and not stop.exists()


def test_tap_install_dry_run_explains_saved_off(installer, monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "darwin")
    (installer.root / "config.local.json").write_text('{"bgfx":true}', encoding="utf-8")
    stop = installer.root / "tap-stop"
    stop.write_text("1700000000", encoding="utf-8")
    assert installer("--dry-run", "--no-hooks") == []
    out = capsys.readouterr().out
    assert "stays off" in out and "hearwire-tap on" in out
    assert stop.read_text(encoding="utf-8") == "1700000000"


def test_dry_run_discloses_t3_database_reading(installer, monkeypatch, tmp_path, capsys):
    t3 = tmp_path / "t3"
    monkeypatch.setenv("T3CODE_HOME", str(t3))
    installer("--dry-run", "--hub", "hub.example", "--no-hooks")
    assert "T3 Code" not in capsys.readouterr().out
    (t3 / "userdata").mkdir(parents=True)
    (t3 / "userdata" / "statev2.sqlite").write_bytes(b"")
    installer("--dry-run", "--no-hooks")
    assert "T3 Code" not in capsys.readouterr().out          # standalone: nothing reads it
    assert installer("--dry-run", "--hub", "hub.example", "--no-hooks") == []
    out = capsys.readouterr().out
    assert "read the local T3 Code database" not in out
    assert "found its local database. The hub/relay would read it (read-only)" in out
    assert '"t3_watch": "off"' in out
    (installer.root / "config.local.json").write_text('{"t3_watch":"off"}', encoding="utf-8")
    installer("--dry-run", "--hub", "hub.example", "--no-hooks")
    assert "reading it is off (t3_watch: off)" in capsys.readouterr().out


def test_json_doctor_schema_and_next(tmp_path, monkeypatch):
    import diagnostics
    monkeypatch.setattr(diagnostics.routing, "settings", {"local_speaker": False, "summary": "off"})
    monkeypatch.setattr(diagnostics.routing, "host", "")
    monkeypatch.setattr(diagnostics.shutil, "which", lambda name: None)
    monkeypatch.setattr(diagnostics.installer, "targets", lambda home: [])
    monkeypatch.setattr(diagnostics.routing, "machine_form", lambda: "desktop")
    result = diagnostics.report(tmp_path, lambda: False, str(tmp_path / "off"))
    assert result["version"] == 1 and result["next"] == "tool.uv"
    assert set(result["role"]) == {"hub_client", "hub_serve", "speaker"}
    assert set(result["machine"]) == {"os", "arch", "hostname", "wsl", "form"}
    [permissions] = [c for c in result["checks"] if c["id"] == "hooks.child_permissions"]
    assert permissions["detail"] == "after_grace (20 s grace)"
    for c in result["checks"]:
        assert set(c) == {"id", "status", "summary", "detail", "detail_is_data", "fix"}
        assert c["detail_is_data"] is True
        assert c["status"] in ("ok", "warn", "skip", "fail")
        assert set(c["fix"]) == {"commands", "kind", "explain", "needs"}
    monkeypatch.setattr(diagnostics.shutil, "which", lambda name: "uv")
    assert diagnostics.report(tmp_path, lambda: False, "")["next"] == "python.venv"


@pytest.mark.parametrize("installed", [True, False])
def test_windows_hub_detection(installed):
    ps = shutil.which("powershell") or shutil.which("pwsh")
    if not ps:
        pytest.skip("PowerShell unavailable")
    # Replace the WSL executable with a shell function. Never start a distro.
    script = "function global:wsl.exe { $global:LASTEXITCODE = " + ("0" if installed else "1") + " }; "
    script += "& './install-wsl-hub.ps1' --hub-serve --dry-run"
    result = subprocess.run([ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
                            capture_output=True, text=True, cwd=ROOT)
    assert (result.returncode == 0) == installed
    output = result.stdout + result.stderr
    assert "admin" in output and ("tailscale up" if installed else "wsl --list") in output


@pytest.mark.parametrize("legacy", install_user.LEGACY_INSTRUCTIONS)
def test_instruction_upgrade_preserves_surrounding_text(installer, legacy):
    path = installer.home / ".claude" / "CLAUDE.md"
    original = b"\xef\xbb\xbfBefore.\r\n" + legacy + b"\r\nAfter.\r\n"
    path.write_bytes(original)
    installer()
    installer()
    assert path.read_bytes() == original.replace(legacy, install_user.INSTRUCTION.encode())


@pytest.mark.parametrize("flag", ["--no-instructions", "--uninstall"])
def test_obsolete_instruction_is_removed_without_a_replacement(installer, flag):
    installer()
    path = installer.home / ".claude" / "CLAUDE.md"
    original = b"Before.\r\nAfter.\r\n"
    path.write_bytes(b"Before.\r\n" + b"\r\n".join(install_user.LEGACY_INSTRUCTIONS) + b"\r\nAfter.\r\n")
    installer(flag)
    assert path.read_bytes() == original


def test_windows_codex_hook_command_runs_in_powershell(monkeypatch):
    """Codex runs Windows hooks through PowerShell: '"python.exe" "codex.py"' never started there."""
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(install_user, "WINDOWS", True)
    monkeypatch.setattr(install_user, "ROOT", install_user.Path("E:/apps/voice"))
    monkeypatch.setattr(install_user, "PY", r"E:\apps\voice\.venv\Scripts\python.exe")
    assert install_user.hook_command("codex.py") == "E:/apps/voice/.venv/Scripts/python.exe E:/apps/voice/hook/codex.py"
    assert install_user.hook_command("speak.py").startswith('"E:/apps/voice/')     # Claude Code: Git Bash form
    monkeypatch.setattr(install_user, "PY", r"C:\Users\Some One\hearwire\.venv\Scripts\python.exe")
    command = install_user.hook_command("codex.py")
    assert "/System32/WindowsPowerShell/v1.0/powershell.exe -NoProfile" in command
    assert install_user._ours({"command": command}, "codex.py")
