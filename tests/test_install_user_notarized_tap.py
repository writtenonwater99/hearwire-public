"""Notarized HearwireTap reuse, failure containment and launchd bootstrap, plus the root wake shim."""

import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
from types import SimpleNamespace

import pytest

import install_user
import verified_download

CHECKOUT = Path(__file__).resolve().parents[1]


@pytest.fixture
def mac(tmp_path, monkeypatch):
    root, home = tmp_path / "checkout", tmp_path / "home"
    root.mkdir()
    home.mkdir()
    monkeypatch.setattr(install_user, "ROOT", root)
    monkeypatch.setattr(install_user.platform, "mac_ver", lambda: ("15.2", ("", "", ""), "arm64"))
    monkeypatch.setattr(os, "getuid", lambda: 501, raising=False)
    monkeypatch.setattr(install_user.time, "sleep", lambda _s: None)
    monkeypatch.delenv("HEARWIRE_TAP_SIGN", raising=False)
    monkeypatch.delenv("HEARWIRE_NO_TAP", raising=False)
    said = []
    monkeypatch.setattr(install_user, "say", said.append)
    return SimpleNamespace(root=root, home=home, said=said,
                           app=home / "Library/Application Support/Hearwire/HearwireTap.app",
                           plist=home / "Library/LaunchAgents/hearwire-tap.plist")


def make_app(app, version="1.0"):
    binary = app / "Contents/MacOS/hearwire-tap"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"tap-bin")
    (app / "Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleShortVersionString": version}))


def fake_subprocess(monkeypatch, *, reject=(), bootstrap_rcs=(0,)):
    """reject: (tool, path) pairs for which codesign/spctl fail."""
    calls, downloads, bootstraps = [], [], list(bootstrap_rcs)

    def run(argv, **kwargs):
        calls.append(argv)
        rc = 0
        if argv[0] == "ditto":
            make_app(Path(argv[4]) / "HearwireTap.app")
        elif argv[0] in ("codesign", "spctl"):
            rc = 3 if (argv[0], argv[-1]) in reject else 0
        elif argv[:2] == ["launchctl", "bootstrap"]:
            rc = bootstraps.pop(0) if bootstraps else 0
        if rc and kwargs.get("check"):
            raise subprocess.CalledProcessError(rc, argv)
        return SimpleNamespace(returncode=rc, stdout=b"", stderr=b"")

    def download(url, dest, **kwargs):
        downloads.append(url)
        dest.write_bytes(b"zip")

    monkeypatch.setattr(install_user.subprocess, "run", run)
    monkeypatch.setattr(verified_download, "download", download)
    return calls, downloads


def write_owned_plist(mac):
    mac.plist.parent.mkdir(parents=True)
    mac.plist.write_bytes(plistlib.dumps({"EnvironmentVariables": {"HEARWIRE_DIR": str(mac.root)}}))


def test_reuses_existing_tap_only_with_pinned_developer_id_gatekeeper_and_version(mac, monkeypatch):
    write_owned_plist(mac)
    make_app(mac.app)
    calls, downloads = fake_subprocess(monkeypatch)
    assert install_user.mac_tap(mac.home, prefer_notarized=True) is True
    assert downloads == []
    codesign = next(argv for argv in calls if argv[0] == "codesign")
    assert codesign[codesign.index("--test-requirement") + 1] == "=" + install_user.MAC_TAP_REQUIREMENT
    assert 'certificate leaf[subject.OU] = "525J38588C"' in install_user.MAC_TAP_REQUIREMENT
    assert 'identifier "com.hearwire.tap"' in install_user.MAC_TAP_REQUIREMENT
    assert any(argv[:3] == ["spctl", "--assess", "--type"] for argv in calls)


@pytest.mark.parametrize("version,reject_tool", [
    ("0.9", None),        # older release
    ("1.0", "codesign"),  # ad-hoc / Apple Development / other team: fails the pinned requirement
    ("1.0", "spctl"),     # not notarized: Gatekeeper rejects it
])
def test_replaces_dev_adhoc_or_old_tap_with_the_notarized_download(mac, monkeypatch, version, reject_tool):
    write_owned_plist(mac)
    make_app(mac.app, version=version)
    reject = {(reject_tool, str(mac.app))} if reject_tool else set()
    calls, downloads = fake_subprocess(monkeypatch, reject=reject)
    assert install_user.mac_tap(mac.home, prefer_notarized=True) is True
    assert downloads == [install_user.MAC_TAP_RELEASE["url"]]
    info = plistlib.loads((mac.app / "Contents/Info.plist").read_bytes())
    assert info["CFBundleShortVersionString"] == "1.0"
    staged = [argv for argv in calls if argv[0] == "codesign" and argv[-1] != str(mac.app)]
    assert staged and all("=" + install_user.MAC_TAP_REQUIREMENT in argv for argv in staged)


def test_downloaded_tap_from_another_signer_is_not_installed(mac, monkeypatch):
    calls, downloads = fake_subprocess(monkeypatch)
    real = install_user.subprocess.run

    def run(argv, **kwargs):
        if argv[0] == "codesign" and argv[-1] != str(mac.app):
            calls.append(argv)
            raise subprocess.CalledProcessError(3, argv)
        return real(argv, **kwargs)
    monkeypatch.setattr(install_user.subprocess, "run", run)
    assert install_user.mac_tap(mac.home, prefer_notarized=True) is False
    assert not mac.app.exists()


@pytest.mark.parametrize("setup", ["leftover_app", "moved_checkout"])
def test_leftover_tap_or_moved_checkout_warns_instead_of_aborting(mac, monkeypatch, setup):
    if setup == "leftover_app":
        make_app(mac.app)            # app present but no plist: tap_paths refuses to replace it
    else:
        mac.plist.parent.mkdir(parents=True)
        mac.plist.write_bytes(plistlib.dumps({"EnvironmentVariables": {"HEARWIRE_DIR": "/old/checkout"}}))
    fake_subprocess(monkeypatch)
    assert install_user.mac_tap(mac.home, prefer_notarized=True) is False
    assert any("Continuing without background muffle" in line for line in mac.said)


def test_reinstall_retries_bootstrap_after_asynchronous_bootout(mac, monkeypatch):
    write_owned_plist(mac)
    make_app(mac.app)
    calls, _ = fake_subprocess(monkeypatch, bootstrap_rcs=(5, 5, 0))
    assert install_user.mac_tap(mac.home, prefer_notarized=True) is True
    order = [argv[:2] for argv in calls if argv[0] == "launchctl"]
    assert order == [["launchctl", "bootout"]] + [["launchctl", "bootstrap"]] * 3


def test_bootstrap_that_never_succeeds_is_a_warning(mac, monkeypatch):
    write_owned_plist(mac)
    make_app(mac.app)
    fake_subprocess(monkeypatch, bootstrap_rcs=(5,) * 5)
    assert install_user.mac_tap(mac.home, prefer_notarized=True) is False
    assert any("Continuing without background muffle" in line for line in mac.said)


def test_prefer_notarized_wins_over_a_signing_identity(mac, monkeypatch):
    monkeypatch.setenv("HEARWIRE_TAP_SIGN", "Developer ID Application: Someone")
    calls, downloads = fake_subprocess(monkeypatch)
    assert install_user.mac_tap(mac.home, prefer_notarized=True) is True
    assert downloads == [install_user.MAC_TAP_RELEASE["url"]]
    assert not any(argv[0] in ("xcrun", "bash") for argv in calls)


def test_local_build_still_runs_without_prefer_notarized(mac, monkeypatch):
    monkeypatch.setenv("HEARWIRE_TAP_SIGN", "-")
    calls, downloads = fake_subprocess(monkeypatch)
    assert install_user.mac_tap(mac.home) is True
    assert downloads == []
    assert any(argv[0] == "bash" and argv[1].endswith("tools/mac-tap/build.sh") for argv in calls)


def test_root_wake_remote_shim_runs_the_legacy_ssh_relay(tmp_path):
    shim = CHECKOUT / "wake_remote.py"
    assert shim.is_file()
    env = dict(os.environ, HOME=str(tmp_path), PYTHONPATH="")
    result = subprocess.run([sys.executable, "-B", str(shim), ".hearwire", "laptop"], cwd=tmp_path, env=env, input=b"{}",
                            capture_output=True, timeout=60)
    reply = json.loads(result.stdout)
    assert result.returncode == 0
    assert reply["ok"] is False and reply["error"]     # legacy_main ran; there is no ~/.hearwire here


def test_install_ps1_wrapper_snippet_adds_core_to_sys_path():
    text = (CHECKOUT / "install.ps1").read_text(encoding="utf-8")
    line = next(line for line in text.splitlines() if "ensure_windows_cli_wrappers" in line)
    assert "sys.path.insert(0, 'core')" in line
    assert line.index("sys.path.insert(0, 'core')") < line.index("import desktop_install")
