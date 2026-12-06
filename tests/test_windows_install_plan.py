"""Exercise the published PowerShell entry point on a cold per-user checkout."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from suite_support import WAIT_TIMEOUT


pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows installer entry point")
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def fresh(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "core").mkdir()
    for name in ("install.ps1", "core/install-paths.ps1", "core/install-wsl-hub.ps1"):
        shutil.copy(ROOT / name, checkout / name)
    home = tmp_path / "home"
    roaming = home / "AppData/Roaming"
    roaming.mkdir(parents=True)
    # Powershell is invoked by absolute path. No Store alias, Python, uv or agents
    # from the test machine can influence discovery or run a setup action.
    env = dict(os.environ, HOME=str(home), USERPROFILE=str(home), APPDATA=str(roaming),
               LOCALAPPDATA=str(home / "AppData/Local"), PATH=str(tmp_path / "empty-bin"),
               CLAUDE_CONFIG_DIR=str(home / "claude"), CODEX_HOME=str(home / "codex"))
    return checkout, env


def run(fresh, *args, script=None):
    checkout, env = fresh
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    invocation = ["-Command", script] if script is not None else ["-File", str(checkout / "install.ps1"), *args]
    return subprocess.run([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", *invocation],
                          cwd=checkout, env=env, capture_output=True, text=True, timeout=WAIT_TIMEOUT)


@pytest.mark.parametrize("args, includes, excludes", [
    ([], ["standalone", "local audio", "claude", "codex", "one test line"], ["hub relay task"]),
    (["--no-hooks"], ["local audio", "Hooks: none"], ["merge", "Agent notes:"]),
    (["--no-speaker", "--hub=owner@machine"], ["owner@machine", "No local models", "codex"], ["one test line"]),
    (["--hub", "machine", "--no-instructions"], ["hub relay task", "obsolete Hearwire"], ["add the Hearwire note"]),
    (["--voices-from", "C:\\voice-files"], ["local audio", "Tuned voices", "one test line"], []),
    (["--voices-from=C:\\voice-files"], ["local audio", "Tuned voices", "one test line"], []),
])
def test_native_cold_plan_matches_role(fresh, args, includes, excludes):
    checkout, env = fresh
    claude = Path(env["CLAUDE_CONFIG_DIR"])
    codex = Path(env["CODEX_HOME"])
    claude.mkdir()
    codex.mkdir()
    first = run(fresh, "--dry-run", *args)
    assert first.returncode == 0, first.stderr
    assert all(text in first.stdout for text in includes), first.stdout
    assert not any(text in first.stdout for text in excludes), first.stdout
    assert not list(claude.iterdir()) and not list(codex.iterdir())
    assert sorted(p.name for p in checkout.iterdir()) == ["install-paths.ps1", "install-wsl-hub.ps1", "install.ps1"]


@pytest.mark.parametrize("arguments, reason", [
    ("--no-spekaer", "Unknown installer option"),
    ("--hub --dry-run", "--hub needs a value"),
    ("--voices-from --dry-run", "--voices-from needs a value"),
    ("--hub='a:b'", "--hub needs an SSH alias"),
    ("--no-speaker", "--no-speaker needs"),
    ("--hub-serve --hub=other", "Choose --hub HOST"),
    ("--hub-speaker", "--hub-speaker requires --hub-serve"),
    ("--hub-url=https://private.test", "--hub-url sets"),
    ("--hub-serve --hub-url=http://public.test", "HTTPS origin"),
    ("--hub-serve --hub-url=http://loopback", "explicit loopback address"),
    ("--hub-serve --hub-url=http://127.1", "explicit loopback address"),
])
def test_invalid_real_install_stops_before_bootstrap_or_wsl(fresh, arguments, reason):
    # A failure from a probe indicates validation happened too late.
    guard = "function global:uv { throw 'CALLED-UV' }; function global:wsl.exe { throw 'CALLED-WSL' }; "
    result = run(fresh, script=guard + "& ./install.ps1 " + arguments)
    assert result.returncode != 0
    assert reason in result.stderr, result.stderr
    assert "CALLED-" not in result.stderr
    assert not (fresh[0] / ".venv").exists()


def test_agent_only_saved_route_and_uninstall(fresh):
    checkout, _ = fresh
    saved = checkout / "config.local.json"
    saved.write_text(json.dumps({"hub": "saved", "local_speaker": False}), encoding="utf-8")
    planned = run(fresh, "--dry-run", "--no-speaker")
    assert planned.returncode == 0 and "Hub: saved" in planned.stdout, planned.stderr
    saved.unlink()
    planned = run(fresh, "--dry-run", "--uninstall", "--no-speaker", "--no-hooks")
    assert planned.returncode == 0 and "would remove" in planned.stdout, planned.stderr
    assert "uv" not in planned.stdout and "Hooks: none" in planned.stdout


def test_cold_plan_uses_existing_python_without_bootstrapping(fresh):
    checkout, env = fresh
    shutil.copy(ROOT / "install_user.py", checkout)
    for name in ("install_user.py", "install_paths.py", "privacy.py", "verified_download.py", "windows_acl.py"):
        shutil.copy(ROOT / "core" / name, checkout / "core")
    shutil.copy(ROOT / "config.json", checkout)
    (checkout / "hook").mkdir()
    shutil.copy(ROOT / "hook/routing.py", checkout / "hook")
    env["PATH"] = str(Path(sys.executable).parent)
    result = run(fresh, "--dry-run", "--no-speaker", "--hub", "test-hub")
    assert result.returncode == 0, result.stderr
    assert str(checkout) in result.stdout and "test-hub" in result.stdout
    assert not (checkout / ".venv").exists()


def test_real_install_checks_python_options_before_changes(fresh):
    checkout, env = fresh
    env["AUDIT_PYTHON"] = sys.executable
    (checkout / "core" / "install_user.py").write_text(
        "import sys\n"
        "assert sys.argv[1:] == ['--check-options', '--no-speaker', '--hub', 'fixture']\n"
        "print('Refused at the shared preflight')\n"
        "sys.exit(2)\n", encoding="utf-8")
    guard = """function global:uv {
        if ("$args" -ne 'python find --system 3.12') { throw "unexpected uv request $args" }
        Write-Output $env:AUDIT_PYTHON
        $global:LASTEXITCODE = 0
    }; """
    result = run(fresh, script=guard + "& ./install.ps1 --no-speaker --hub=fixture; exit $LASTEXITCODE")
    assert result.returncode == 2 and "Refused at the shared preflight" in result.stdout, result.stderr
    assert not (checkout / ".venv").exists()


def test_native_hub_checks_options_before_bootstrap(fresh):
    checkout, env = fresh
    env['AUDIT_PYTHON'] = sys.executable
    (checkout / 'core' / 'install_user.py').write_text(
        '''import sys
flags = ['--hub-serve', '--hub-speaker', '--no-speaker']
assert sys.argv[1:] in (flags + ['--dry-run'], ['--check-options'] + flags), sys.argv
print('Native hub Python entry point')
sys.exit(0 if '--dry-run' in sys.argv else 2)
''', encoding='utf-8')
    guard = '''function global:uv {
        if ($args.Count -ne 5 -or "$args" -cne 'python find --offline --system 3.12') { throw 'Unexpected uv operation' }
        Write-Output $env:AUDIT_PYTHON
        $global:LASTEXITCODE = 0
    }
    function global:wsl.exe { throw 'Unexpected WSL operation' }
    function global:Get-ItemProperty { [pscustomobject]@{LongPathsEnabled=1} }
    '''
    for mode, code in (('', 2), (' --dry-run', 0)):
        result = run(fresh, script=guard + '& ./install.ps1 --hub-serve --hub-speaker --no-speaker' + mode +
                     '; exit $LASTEXITCODE')
        assert result.returncode == code and 'Native hub Python entry point' in result.stdout, result.stderr
        assert not (checkout / '.venv').exists()


def test_native_task_commands_parse_in_windows_powershell(fresh):
    import install_user
    import windows_hub_tasks as tasks

    _, env = fresh
    for command in (install_user.WINDOWS_REGISTER, tasks.READ, tasks.STOP, tasks.PROCESS_RUNNING, tasks.RESTORE, tasks.RESTART):
        env['AUDIT_TASK_SCRIPT'] = command
        result = run(fresh, script='[scriptblock]::Create($env:AUDIT_TASK_SCRIPT) | Out-Null')
        assert result.returncode == 0, result.stderr


def test_wsl_cold_plan_uses_list_only(fresh):
    guard = """function global:wsl.exe {
        if ("$args" -ne '--list --verbose') { throw "unexpected WSL request $args" }
        $global:LASTEXITCODE = 0
    }; """
    result = run(fresh, script=guard + "& ./install.ps1 --hub-serve --no-speaker --no-hooks --hub-url=https://hub.test --dry-run")
    assert result.returncode == 0, result.stderr
    assert "Renderer: API only. No local speech models or phone rendering service." in result.stdout.splitlines()
    assert "Dry run: no distro started." in result.stdout.splitlines()
    assert "Hooks: none" in result.stdout


@pytest.mark.parametrize("long_paths, flags, should_pass", [
    (0, "--dry-run", False), (0, "", False), (1, "--dry-run", True),
    (0, "--uninstall --dry-run", True),
])
def test_long_checkout_rejected_before_bootstrap_under_legacy_policy(fresh, long_paths, flags, should_pass):
    checkout, env = fresh
    # The longest locked Windows wheel member uses 150 UTF-16 units relative to
    # the checkout. 108 for the root + 1 separator + 150 = 259 usable units.
    long_checkout = checkout.parent / ("x" * max(1, 109 - len(str(checkout.parent)) - 1))
    shutil.copytree(checkout, long_checkout)
    guard = """function global:Get-ItemProperty { [pscustomobject]@{LongPathsEnabled=VALUE} }
        function global:uv { throw 'CALLED-UV' }
    """.replace("VALUE", str(long_paths))
    result = run((long_checkout, env), script=guard + "& ./install.ps1 " + flags)
    if should_pass:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0 and "maximum 108" in result.stderr
        assert "CALLED-UV" not in result.stderr and "user-writable" in result.stderr
    assert not (long_checkout / ".venv").exists()
