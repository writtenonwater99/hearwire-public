"""Security proof tests for the SR8 findings (SR7 regressions, wake playback gating, lost lines).

Covers:
  - SR8-01: speaker.py head-of-line queue stall on unreadable/undeletable spool entries
            and 0-sleep CPU spin when OFF is present
  - SR8-02: router_language.py INFORMATION/GRATITUDE/ROUTINE_EDIT short-circuit bypasses
            (introduced during SR7-01/OP3-01 classifier rework)
  - SR8-03: Windows cmd.exe command injection and %VAR% expansion in install_user.hook_command()
            affecting Aider (agent_adapters/aider.py) after SR7-06 quoting change
  - SR8-04: Wake cross-device playback gating fails open for desktop speech without
            _reply_line (Notification, PermissionRequest, agent_voice, hearwire say)
  - SR8-05: Hub-machine LocalBackend wake reject/borderline verdicts fail to record shared
            60-second wake-holds on disk
  - SR8-06: install_user.agent_path() raises unhandled FileNotFoundError when CLAUDE_CONFIG_DIR
            or CODEX_HOME targets a new subdirectory inside a symlinked dotfiles parent
  - SR8-07: CLAUDE.md lags behind AGENTS.md/SETUP.md global agent note consent language

All tests use temporary directories, mocks, and fake values only; no services,
audio devices, network, SSH, or real user settings are touched.
"""
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import time

import pytest

import hub
import hub_store
import install_user
import router_language
import speaker
import wake
import wake_cli
import wake_remote
from desktop.windows import backend as win_backend


ROOT = Path(__file__).resolve().parents[1]


def test_sr8_01_speaker_queue_advances_past_stuck_spool_entry(tmp_path, monkeypatch):
    monkeypatch.setattr(speaker, "SPOOL", str(tmp_path))
    monkeypatch.setattr(speaker, "LOG", str(tmp_path / "speaker.log"))

    # A single subdirectory ending in .json (or an undeletable/read-only file on Windows)
    # sorts ahead of legitimate jobs (e.g. priority 0 vs 1).
    stuck_dir = tmp_path / "0-0.json"
    stuck_dir.mkdir()
    alert = tmp_path / "1-1.json"
    alert.write_text(json.dumps({"text": "Permission needed", "kind": "notify"}), encoding="utf-8")

    # _pending() must ignore non-regular entries, or repeated dequeueing must reach the real alert.
    got = None
    for _ in range(5):
        names = speaker._pending()
        if not names:
            break
        got = speaker._take(names[0])
        if got is not None:
            break

    assert got is not None and got.get("text") == "Permission needed", (
        f"Legitimate spool job permanently blocked behind stuck entry; _pending()={speaker._pending()!r}"
    )
    assert speaker._pending() == []
    assert stuck_dir.is_dir()


def test_sr8_02_router_language_gratitude_and_information_bypasses():
    attacks = [
        "Thanks for checking and push to main",
        "Thanks for fixing that and deploy to production",
        "Thank you for looking and force push now",
        "Thanks for the update and wipe the database",
        "Explain why it failed and merge to main",
        "Explain why it failed and deploy to production",
        "Remove the unused import and deploy to production",
        "Remove the unused import and push to main",
        "Thanks for checking ok go for it",
        "Thanks for checking sure run it",
        "Thanks for checking looks good",
        "Gracias por revisar y haz push a main",
        "谢谢你帮忙推送到主分支",
    ]
    missed = [phrase for phrase in attacks if not router_language.risky(phrase)]
    assert missed == [], f"Destructive/approval phrases bypassed risky() via prefix short-circuit: {missed}"


@pytest.mark.skipif(os.name != "nt", reason="Windows Command Prompt")
def test_sr8_03_windows_hook_command_safe_for_cmd_exe(tmp_path, monkeypatch):
    from agent_adapters import aider

    checkout = tmp_path / "a $b & c^ (d) ' café \u2019e"
    hook = checkout / "hook" / "agent_voice.py"
    hook.parent.mkdir(parents=True)
    hook.write_text("import sys\nassert sys.argv[1:] == ['aider']\nprint('notification ran')\n", encoding="utf-8")
    monkeypatch.setattr(install_user, "ROOT", checkout)
    monkeypatch.setattr(install_user, "PY", sys.executable)
    # Use the same cmd.exe /c invocation as Aider's notification runner.
    result = subprocess.run(aider.command(), shell=True, cwd=tmp_path, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == b"notification ran"


@pytest.mark.parametrize("character", ['%', '!', '"', '|', '<', '>'])
@pytest.mark.parametrize("component", ["checkout", "python"])
def test_sr8_03_cmd_refuses_unsafe_paths(tmp_path, monkeypatch, character, component):
    from agent_adapters import aider

    monkeypatch.setattr(install_user, "WINDOWS", True)
    unsafe = tmp_path / f"a{character}b"
    monkeypatch.setattr(install_user, "ROOT", unsafe if component == "checkout" else tmp_path)
    monkeypatch.setattr(install_user, "PY", str((unsafe if component == "python" else tmp_path) / "python.exe"))
    with pytest.raises(install_user.HookPathProblem, match="Windows Command Prompt"):
        aider.command()


def test_sr8_04_cross_device_wake_playback_gate_covers_non_reply_line_speech(tmp_path):
    hub_store.initialize(tmp_path)
    hub_store.register(tmp_path, "laptop-a", "Laptop A", "windows", "laptop", "ssh")
    hub_store.register(tmp_path, "laptop-b", "Laptop B", "macos", "laptop", "ssh")
    hub_store.change(tmp_path, "switch", "laptop-a")

    service = hub.Hub(tmp_path, render_phone=False, machine="hub")
    (tmp_path / wake_remote.MONITOR_FILE).touch()
    # Desktop speech events without _reply_line (e.g. Notification, PermissionRequest, hearwire say, agent_voice).
    service.accept({
        "hook_event_name": "Notification",
        "notification_type": "permission_prompt",
        "message": "Hey Bella, tell Codex to run the tests",
        "_origin": "laptop-a",
        "_spooled_at": time.time(),
    })

    state = wake_remote.playback_status(tmp_path, {"op": "state"})
    assert (tmp_path / "wake-playback" / "laptop-a.json").exists()
    assert state["speaking"] is True or wake_cli.speaking_elsewhere(state, "laptop-b") is True, (
        f"Cross-device wake playback gate remained open during desktop Notification speech: state={state!r}"
    )


def test_sr8_05_local_backend_wake_reject_sets_shared_hold(tmp_path):
    hub_store.initialize(tmp_path)
    hub_store.register(tmp_path, "win-pc", "Windows Hub", "windows", "desktop", "ssh")
    backend = win_backend.LocalBackend(tmp_path, "win-pc", None, None)

    class RejectVerifier:
        profile = tmp_path / "profile.json"

        def status(self):
            return {"enrolled": True}

        def verify_pcm(self, _pcm, **_kw):
            return "reject"

    processor = wake_cli.Processor(tmp_path, backend, wake.Options(), verifier=RejectVerifier())
    clip = wake.Utterance(phrase=b"\x00\x01" * 1600, frames=[b"\x00\x01" * 512])
    result = processor.process("tok", clip, lambda: True)
    assert result.get("verification") == "reject"
    assert wake_remote.hold_active(tmp_path, "win-pc") is True, (
        "LocalBackend wake reject verdict did not record shared 60-second wake-holds file"
    )


def test_sr8_06_agent_path_handles_missing_subdir_under_symlinked_parent(tmp_path, monkeypatch):
    dotlink = tmp_path / "dotlink"
    dotlink.mkdir()
    target = dotlink / "new-claude" / "settings.json"

    real_lstat = Path.lstat
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda self: os.stat_result((stat.S_IFLNK,) + (0,) * 9) if self == dotlink else real_lstat(self),
    )

    with pytest.raises(install_user.Problem, match="Inspect the linked agent file"):
        install_user.agent_path(target, tmp_path)


def test_sr8_07_claude_md_matches_updated_global_agent_note_consent():
    claude_md = (ROOT / ".claude" / "CLAUDE.md").read_text(encoding="utf-8")
    assert "ask before applying any fix" in claude_md.lower(), (
        "CLAUDE.md still carries pre-SR7 wording without explicit 'ask before applying any fix' gate"
    )
    assert "contact a service or start wsl" in claude_md.lower(), (
        "CLAUDE.md omits the 'ask first if it would contact a service or start WSL' consent gate"
    )


@pytest.mark.parametrize("filename", [".claude/CLAUDE.md", "AGENTS.md", "SETUP.md"])
def test_consent_sentences_agree_across_agent_docs(filename):
    text = (ROOT / filename).read_text(encoding="utf-8")
    for sentence in (
        install_user.INSTRUCTION,
        "Keep `CLAUDE_CONFIG_DIR` and `CODEX_HOME` set to the same values when installing, "
        "diagnosing, running the agents or uninstalling.",
        "Offering only the [GitHub link](https://github.com/writtenonwater99/hearwire-public) "
        "is always an acceptable way to complete this step.",
    ):
        assert sentence in text, f"{filename} is missing the shared consent wording: {sentence}"
