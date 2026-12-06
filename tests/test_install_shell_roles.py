"""The POSIX bootstrap must describe the requested role before Python is available."""
import os
from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.fixture
def bootstrap(tmp_path):
    if os.name == "nt":
        git = shutil.which("git")
        shell = Path(git).parents[1] / "bin/sh.exe" if git else None
    else:
        shell = shutil.which("sh")
    if not shell or not Path(shell).is_file():
        pytest.skip("Requires a POSIX sh (Git for Windows supplies one)")

    shutil.copyfile((Path(__file__).resolve().parents[1] / "install.sh"), tmp_path / "install.sh")
    planner_path = tmp_path / "probe_python"
    planner_path.write_text('''#!/bin/sh
if [ "$1" = -c ]; then exit 0; fi
echo "planner called: $*" >&2
exit 23
''', encoding="utf-8")
    planner_path.chmod(0o700)
    (tmp_path / "empty").mkdir()
    # Keep the host's Python, installed agents, WSL tools and package manager out
    # of these platform-independent bootstrap cases. uv records any invocation.
    setup = """
dirname() { case "$1" in /) echo /;; /*/*) echo "${1%/*}";; /*) echo /;; *) echo .;; esac; }
uname() { case "$1" in -m) echo "$fixture_arch";; *) echo "$fixture_os";; esac; }
getconf() { echo 'glibc 2.35'; }
grep() { return 1; }
sysctl() { echo 1; }
sw_vers() { echo "$fixture_release"; }
readlink() {
  case "$1" in /tmp|/var) [ -L "$1" ] && printf 'private%s\n' "$1";; *) return 1;; esac
}
uv() {
  printf '%s\n' "$*" >> uv-invocations
  if [ "$fixture_find" = 1 ] && [ "$*" = 'python find --offline --system 3.12' ]; then
    echo ./probe_python
    return 0
  fi
  echo "unexpected uv invocation: $*" >&2
  return 37
}
PATH="$PWD/empty"; export PATH
. ./install.sh
"""

    def run(*args, config=None, planner=False, kernel="Linux", arch=None, release="14.0", find_python=False, source=None):
        if config is not None:
            (tmp_path / "config.local.json").write_text(config, encoding="utf-8")
        if source is not None:
            shutil.copyfile(source, tmp_path / "install.sh")
        arch = arch or ("arm64" if kernel == "Darwin" else "x86_64")
        probe = f"fixture_os={kernel}\nfixture_arch={arch}\nfixture_release={release}\nfixture_find={int(find_python)}\n"
        python3 = tmp_path / "empty/python3"
        if planner:
            shutil.copyfile(planner_path, python3)
            python3.chmod(0o700)
        else:
            python3.unlink(missing_ok=True)
        return subprocess.run([str(shell), "-c", probe + setup, "install.sh", *args],
                              cwd=tmp_path, capture_output=True, text=True, timeout=20)

    return run


@pytest.mark.parametrize(("args", "reason"), [
    (["--no-speaker"], "--hub HOST"),
    (["--hub-serve", "--hub", "other"], "local Linux hub"),
    (["--hub-speaker"], "--hub-serve on Linux"),
    (["--hub-url", "https://example.test"], "--hub-serve"),
    (["--unknown"], "Unknown installer argument"),
    (["--hub"], "needs a value"),
    (["--hub", "--no-hooks"], "needs a value"),
    (["--hub=-bad"], "SSH alias"),
    (["--voices-from"], "needs a value"),
    (["--voices-from", "--no-hooks"], "needs a value"),
    (["--voices-from="], "needs the folder"),
])
def test_invalid_options_stop_before_uv(bootstrap, args, reason):
    for prefix in ([], ["--dry-run"]):
        result = bootstrap(*prefix, *args)
        assert result.returncode != 0
        assert reason in result.stderr
        assert "unexpected uv invocation" not in result.stderr


def test_agent_only_plan_without_python(bootstrap):
    result = bootstrap("--dry-run", "--hub=fixture", "--no-speaker", "--no-hooks")
    assert result.returncode == 0, result.stderr
    assert "no local voice models or playback service" in result.stdout
    assert "Send events to: fixture" in result.stdout
    assert "Hooks: none" in result.stdout


@pytest.mark.parametrize("voices", [("--voices-from", "/x"), ("--voices-from=/x",)])
def test_voices_from_is_accepted_in_both_spellings(bootstrap, voices):
    # SETUP.md documents --voices-from DIR for either installer; the strict parser must keep it.
    result = bootstrap("--dry-run", *voices)
    assert result.returncode == 0, result.stderr
    assert "Tuned voices" in result.stdout
    assert "unexpected uv invocation" not in result.stderr


def test_existing_config_does_not_require_reentering_hub(bootstrap):
    result = bootstrap("--dry-run", "--no-speaker", config='{"hub":"existing"}')
    assert result.returncode == 0, result.stderr
    assert "hub in config.local.json" in result.stdout
    assert "check saved settings" in result.stdout


def test_headless_api_plan_without_python(bootstrap):
    result = bootstrap("--dry-run", "--hub-serve", "--no-speaker", "--no-hooks")
    assert result.returncode == 0, result.stderr
    assert "Linux hub API" in result.stdout
    assert "renderer" not in result.stdout


def test_hub_speaker_plan_without_python(bootstrap):
    result = bootstrap("--dry-run", "--hub-serve", "--hub-speaker", "--no-speaker", "--no-hooks")
    assert result.returncode != 0
    assert "Python is required to check" in result.stderr
    assert "would register" not in result.stdout


def test_uninstall_plan_without_python(bootstrap):
    result = bootstrap("--dry-run", "--uninstall", "--no-hooks")
    assert result.returncode == 0, result.stderr
    assert "remove owned services" in result.stdout
    assert "would be created" not in result.stdout
    assert "uv" not in result.stdout


def test_existing_hub_goes_to_python_validation_before_uv(bootstrap):
    result = bootstrap("--no-speaker", config='{"hub":"existing"}', planner=True)
    assert result.returncode == 23
    assert "planner called: -B core/install_user.py --check-options --no-speaker" in result.stderr
    assert "unexpected uv invocation" not in result.stderr


@pytest.mark.parametrize("finder", [False, True])
@pytest.mark.parametrize("dry_run", [False, True])
def test_mac_combined_role_validates_before_uv_sync(bootstrap, finder, dry_run):
    flags = ("--hub-serve", "--hub-speaker") + (("--dry-run",) if dry_run else ())
    result = bootstrap(*flags, kernel="Darwin", planner=not finder, find_python=finder)
    assert result.returncode == 23
    expected = "--dry-run" if dry_run else "--check-options"
    assert "planner called:" in result.stderr and expected in result.stderr
    assert "unexpected uv invocation" not in result.stderr


def test_mac_combined_role_without_python_stops_before_creating_venv(bootstrap, tmp_path):
    result = bootstrap("--hub-serve", "--hub-speaker", kernel="Darwin")
    assert result.returncode == 1
    assert "Python is required to check the saved hub speaker layout" in result.stderr
    assert (tmp_path / "uv-invocations").read_text().splitlines() == ["python find --offline --system 3.12"]
    assert not (tmp_path / ".venv").exists()


@pytest.mark.parametrize("arguments,arch,release,reason", [
    (("--hub-serve",), "arm64", "14.0", "requires a local Linux hub"),
    (("--hub-speaker",), "arm64", "14.0", "--hub-speaker needs --hub-serve."),
    (("--hub-serve", "--hub-speaker"), "x86_64", "14.0", "requires macOS 14"),
    (("--hub-serve", "--hub-speaker"), "arm64", "13.9", "requires macOS 14"),
    (("--hub-serve", "--hub-speaker", "--hub", "peer"), "arm64", "14.0", "requires a local Linux hub"),
])
def test_mac_shell_refuses_unsupported_hub_setup(bootstrap, arguments, arch, release, reason):
    result = bootstrap(*arguments, kernel="Darwin", arch=arch, release=release, planner=True)
    assert result.returncode == 1 and reason in result.stderr
    assert "planner called" not in result.stderr and "unexpected uv invocation" not in result.stderr
