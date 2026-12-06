import argparse
from types import SimpleNamespace

import pytest

import agent_adapters
import agent_cli
import hearwire_update


def test_cli_displays_plan_before_accepting_consent(monkeypatch, capsys):
    entry = dict(id="gemini", name="Gemini CLI", state="needs setup",
                 setup=dict(revision="revision", changes=["Add AfterAgent to settings.json"]))
    monkeypatch.setattr(agent_cli.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    calls = []
    monkeypatch.setattr(agent_adapters, "setup", lambda *args: calls.append(args) or
                        dict(id="gemini", name="Gemini CLI", state="ready"))

    def answer(prompt):
        assert "Add AfterAgent to settings.json" in capsys.readouterr().out
        return next(answers)

    answers = iter(["", "yes"])
    monkeypatch.setattr("builtins.input", answer)
    assert agent_cli._setup([entry], "gemini") == 0
    assert not calls
    assert agent_cli._setup([entry], "Gemini") == 0
    assert calls == [("gemini", "revision")]


def test_run_preserves_agent_arguments(monkeypatch, tmp_path):
    import terminal_wrapper

    parser = argparse.ArgumentParser()
    agent_cli.arguments(parser.add_subparsers(dest="cmd"))
    args = parser.parse_args(["run", "aider", "--message", "check totals & refund"])
    monkeypatch.setattr(terminal_wrapper, "run", lambda command: 23 if command ==
                        ["aider", "--message", "check totals & refund"] else 1)
    assert agent_cli.cli(args, tmp_path, None) == 23


@pytest.mark.parametrize("scenario,tap_off", [
    ("fast-forward", False), ("fast-forward", True), ("diverged", False), ("ahead", False), ("fetch failure", False),
])
def test_update_merges_only_fast_forwards_and_never_restarts(tmp_path, monkeypatch, capsys, scenario, tap_off):
    head = "a" * 40
    upstream = "b" * 40
    calls = []
    config, stop = tmp_path / "config.local.json", tmp_path / "tap-stop"
    config.write_bytes(b'{"bgfx": true}\n')
    settings = {"bgfx": True}
    if tap_off:
        stop.write_bytes(b"saved off")

    def git(root, *args, allowed=(0,), fetching=False):
        assert root == tmp_path
        calls.append(args)
        code = 0
        out = ""
        if args[0] == "symbolic-ref":
            out = "main\n"
        elif args[0] == "config":
            if args[1] == "--get":
                out = "origin\n" if args[2].endswith(".remote") else "refs/heads/main\n"
        elif args[0] == "rev-parse":
            out = head if args[-1] == "HEAD" else upstream
        elif args[0] == "remote":
            out = "https://example.invalid/hearwire\n"
        elif args[0] == "fetch":
            assert fetching and args[1:4] == ("--no-tags", "--no-recurse-submodules", "--no-write-fetch-head")
            assert args[-2] == "https://example.invalid/hearwire"
            if scenario == "fetch failure":
                raise ValueError("git fetch failed")
        elif args[0] == "merge-base":
            code = int(scenario == "diverged" or scenario == "ahead" and args[-2] == head)
            assert code in allowed
        elif args[0] == "log":
            out = "bbbbbbb Add agent hooks\n"
        return SimpleNamespace(stdout=out, returncode=code)

    monkeypatch.setattr(hearwire_update, "_git", git)
    if scenario in ("diverged", "fetch failure"):
        expected = "diverged" if scenario == "diverged" else "git fetch -- origin refs/heads/main"
        with pytest.raises(ValueError, match=expected):
            hearwire_update.update(tmp_path, settings)
    else:
        assert hearwire_update.update(tmp_path, settings, remote_hub=True) == 0
    merges = [call for call in calls if "merge" in call]
    assert calls[-1][:2] == ("update-ref", "-d")
    if scenario == "fast-forward":
        assert merges[0][-4:] == ("--ff-only", "--no-edit", "--", upstream)
        assert config.read_bytes() == b'{"bgfx": true}\n'
        assert (stop.read_bytes() if stop.exists() else None) == (b"saved off" if tap_off else None)
        output = capsys.readouterr().out
        assert "Add agent hooks" in output and "relay" in output and "speaker" in output
    else:
        assert not merges
