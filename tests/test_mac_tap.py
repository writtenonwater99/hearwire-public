"""Tap liveness and build status, with no audio devices or launchd service."""

import json
import os
from pathlib import Path
import platform
import plistlib
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

import diagnostics


TAP = Path(__file__).resolve().parents[1] / "tools/mac-tap"
MACOS_TAP = pytest.mark.skipif(
    sys.platform != "darwin" or tuple(map(int, (platform.mac_ver()[0] or "0").split(".")[:2])) < (14, 2),
    reason="requires Swift and the macOS 14.2+ SDK",
)
REVISION = "a" * 40


@pytest.mark.parametrize("payload,success,stale,expected", [
    ({"state": "stale", "permission": "denied", "detail": "not responding (stale heartbeat)",
      "build_revision": REVISION}, False, False, ("fail", "skip")),
    ({"state": "idle", "permission": "denied", "detail": "running, idle",
      "build_revision": REVISION}, False, False, ("ok", "fail")),
    ({"state": "idle", "permission": "pending", "build_revision": REVISION}, False, False, ("ok", "skip")),
    ({"state": "live", "permission": "granted", "build_revision": REVISION}, True, False, ("ok", "ok")),
    ("hearwire-tap: not running\noutput: fixture", False, True, ("fail", "skip")),
    ("hearwire-tap: running, idle (bgfx=true, permission denied)  pid=12", False, False, ("ok", "fail")),
    ("hearwire-tap: not running", False, False, ("fail", "skip")),
    ("could not run status: permission denied", False, False, ("fail", "skip")),
])
def test_doctor_identifies_stalls_separately_from_permission(tmp_path, monkeypatch, payload, success, stale, expected):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(diagnostics.routing, "machine_platform", lambda: "macos")
    monkeypatch.setattr(diagnostics.routing, "settings", {"bgfx": True, "no_hooks": True})
    monkeypatch.setattr(diagnostics.routing, "host", "")
    monkeypatch.setattr(diagnostics, "wake_report", lambda _: {})
    monkeypatch.setattr(os, "getuid", lambda: 501, raising=False)
    device = {"name": "fixture"}
    monkeypatch.setitem(sys.modules, "sounddevice", SimpleNamespace(
        query_devices=lambda **kwargs: device if kwargs else [device]))
    tap = tmp_path / ".local/bin/hearwire-tap"
    tap.parent.mkdir(parents=True)
    tap.touch()
    if stale:
        (tmp_path / "tap-heartbeat").write_text(json.dumps({"ts": time.time() - 9, "permission": "granted"}),
                                               encoding="utf-8")

    def probe(argv, **kwargs):
        if argv[0] != str(tap):
            return False, ""
        assert argv[1:] == ["status", "--json"] and kwargs["env"]["HEARWIRE_DIR"] == str(tmp_path)
        return success, json.dumps(payload) if isinstance(payload, dict) else payload

    monkeypatch.setattr(diagnostics, "probe", probe)
    report = diagnostics.report(tmp_path, lambda: True, str(tmp_path / "off"))
    checks = {row["id"]: row for row in report["checks"]}
    health, permission = checks["mac.tap.liveness"], checks["mac.tap.permission"]
    assert (health["status"], permission["status"]) == expected
    if expected[0] == "fail":
        assert health["fix"]["commands"] == ['launchctl kickstart -k "gui/$(id -u)/hearwire-tap"']
        assert "not responding" in health["summary"]
    if stale or isinstance(payload, dict) and payload["state"] == "stale":
        assert "stale heartbeat" in health["summary"]
    if isinstance(payload, dict):
        assert REVISION in health["detail"]
    guidance = permission["fix"]
    assert ("System Settings" in guidance["explain"]) is (expected[1] == "fail")
    assert ("user_click" in guidance["needs"]) is (expected[1] == "fail")


@pytest.mark.parametrize("state", ["stale", "stopped", "unavailable", "off", "idle"])
def test_human_doctor_shows_restart_for_unresponsive_tap(tmp_path, monkeypatch, capsys, state):
    import hearwire
    import t3_remote

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(hearwire, "ROOT", tmp_path)
    monkeypatch.setattr(hearwire, "_privacy_roots", lambda: [tmp_path])
    monkeypatch.setattr(hearwire.sys, "platform", "darwin")
    monkeypatch.setattr(hearwire.routing, "settings", {"local_speaker": False})
    monkeypatch.setattr(hearwire.routing, "host", "")
    monkeypatch.setattr(diagnostics, "wake_report", lambda _: {})
    monkeypatch.setattr(t3_remote, "start_diagnostic", lambda: ("skip", "", ""))
    monkeypatch.setattr(diagnostics, "mac_tap_status", lambda *_, **__: (state, "unknown", state))
    hearwire.doctor()
    out = capsys.readouterr().out
    restart = state in ("stale", "stopped", "unavailable")
    assert ("INFO Restart tap" in out) is restart
    assert ("launchctl kickstart -k" in out) is restart
    assert "System Settings" not in out


@pytest.mark.parametrize("bgfx,owner_off,installed", [(True, True, True), (True, True, False),
                                                      (False, True, True), (False, False, True)])
def test_doctor_reports_intentional_mac_tap_off_instead_of_stall(tmp_path, monkeypatch, capsys,
                                                                bgfx, owner_off, installed):
    import hearwire
    import t3_remote

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(hearwire, "ROOT", tmp_path)
    monkeypatch.setattr(hearwire, "_privacy_roots", lambda: [tmp_path])
    monkeypatch.setattr(hearwire.sys, "platform", "darwin")
    monkeypatch.setattr(os, "getuid", lambda: 501, raising=False)
    monkeypatch.setattr(hearwire.routing, "machine_platform", lambda: "macos")
    monkeypatch.setattr(hearwire.routing, "settings", {"bgfx": bgfx, "no_hooks": True})
    monkeypatch.setattr(hearwire.routing, "host", "")
    monkeypatch.setattr(hearwire, "_heartbeat_fresh", lambda: False)
    device = {"name": "fixture"}
    monkeypatch.setitem(sys.modules, "sounddevice", SimpleNamespace(
        query_devices=lambda **kwargs: device if kwargs else [device]))
    monkeypatch.setattr(diagnostics, "wake_report", lambda _: {})
    monkeypatch.setattr(t3_remote, "start_diagnostic", lambda: ("skip", "", ""))
    tap = tmp_path / ".local/bin/hearwire-tap"
    if installed:
        tap.parent.mkdir(parents=True)
        tap.touch()
    if owner_off:
        (tmp_path / "tap-stop").write_text("1700000000", encoding="utf-8")

    def probe(argv, **_):
        if argv[0] != str(tap):
            return False, ""
        assert installed
        return False, json.dumps({"state": "stale", "permission": "denied", "build_revision": REVISION})

    monkeypatch.setattr(diagnostics, "probe", probe)
    report = diagnostics.report(tmp_path, lambda: False, str(tmp_path / "tts-off"))
    checks = {row["id"]: row for row in report["checks"]}
    hearwire.doctor()
    out = capsys.readouterr().out
    if bgfx and not installed:
        assert checks["mac.tap"]["status"] == "fail" and "Reinstall" in checks["mac.tap"]["fix"]["explain"]
        assert "mac.tap.liveness" not in checks
        assert "CHECK Hearwire Tap executable: Reinstall" in out and "hearwire-tap on" not in out
        return

    health = checks["mac.tap.liveness"]
    expected = "off since 2023-11-14T22:13:20Z" if owner_off else "off (bgfx is disabled"
    assert health["status"] == "ok" and checks["mac.tap.permission"]["status"] == "skip"
    assert checks["mac.tap"]["status"] == ("ok" if bgfx else "skip")
    assert health["summary"] == "Hearwire Tap is off" and health["detail"].startswith(expected)
    assert "hearwire-tap on" in health["detail"] and "by you" not in health["detail"]
    assert ("overrides configured bgfx=true" in health["detail"]) is (owner_off and bgfx)
    assert "stale" not in health["detail"] and not health["fix"]["commands"]
    assert expected in out and "Restart tap" not in out and "System Settings" not in out


def test_backdated_empty_stop_marker_uses_its_file_date(tmp_path):
    stop = tmp_path / "tap-stop"
    stop.touch()
    os.utime(stop, (1700000000, 1700000000))
    assert diagnostics.tap_off_detail(stop) == (
        "off since 2023-11-14T22:13:20Z. Run `hearwire-tap on` to turn it back on.")


def checked(args, **kwargs):
    result = subprocess.run(args, capture_output=True, text=True, timeout=90, **kwargs)
    assert result.returncode == 0, (result.stdout, result.stderr)
    return result


@MACOS_TAP
def test_native_tap_control_loop_rebinds_during_a_stalled_scan(tmp_path):
    target = platform.machine() + "-apple-macos14.2"
    clock = tmp_path / "progress.o"
    executable = tmp_path / "liveness"
    checked(["xcrun", "clang", "-std=c11", "-target", target, "-c", str(TAP / "progress.c"), "-o", str(clock)])
    checked(["xcrun", "swiftc", "-swift-version", "5", "-target", target,
             "-import-objc-header", str(TAP / "progress.h"), str(TAP / "TapControl.swift"),
             str(TAP / "liveness_fixture.swift"), str(clock), "-o", str(executable)])
    checked([str(executable), str(tmp_path)])
    stop = tmp_path / "tap-stop"
    for extra, expected in (([], 1), (["--quit"], 0), ([], 0)):
        if not extra and expected == 0:
            stop.touch()
        stalled = subprocess.run([str(executable), "--stall", str(stop), *extra], capture_output=True, timeout=8)
        assert stalled.returncode == expected, stalled.stderr.decode("utf-8", errors="replace")


@MACOS_TAP
def test_built_tap_embeds_revision_and_distinguishes_stale_heartbeat(tmp_path, monkeypatch):
    from install_user import deploy_tap, tap_paths

    revision = checked(["git", "log", "-1", "--format=%H", "--", "."], cwd=TAP).stdout.strip()
    build = tmp_path / "build"
    env = dict(os.environ, HEARWIRE_TAP_SIGN="-", HEARWIRE_TAP_PYTHON=sys.executable, HEARWIRE_DIR=str(tmp_path),
               HEARWIRE_TAP_BUILD_DIR=str(build))
    checked(["bash", str(TAP / "build.sh")], cwd=TAP, env=env)
    bundle = build / "HearwireTap.app/Contents"
    stamp = plistlib.loads((bundle / "Info.plist").read_bytes())["HearwireGitRevision"]
    assert stamp in (revision, revision + "-dirty")
    binary = bundle / "MacOS/hearwire-tap"
    heartbeat = tmp_path / "tap-heartbeat"
    local = tmp_path / "config.local.json"
    local.write_text('{"bgfx":true}', encoding="utf-8")
    for age, live, perm, expected, code in (
        (9, True, "granted", "stale", 1), (0, False, "denied", "idle", 1), (0, True, "granted", "live", 0),
    ):
        heartbeat.write_text(json.dumps({"pid": os.getpid(), "ts": time.time() - age,
                                         "live": live, "permission": perm, "build_revision": stamp}),
                             encoding="utf-8")
        reply = subprocess.run([str(binary), "status", "--json"], env=env, capture_output=True, timeout=10)
        assert reply.returncode == code, reply.stderr
        data = json.loads(reply.stdout)
        assert data["state"] == expected and data["build_revision"] == stamp
        assert data["permission"] == ("unknown" if expected == "stale" else perm)
    human = checked([str(binary), "status"], env=env).stdout
    assert f"build: {stamp}" in human

    home = tmp_path / "isolated-home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    _, _, _, installed = tap_paths(home, tmp_path)
    deploy_tap(bundle.parent, tmp_path)
    deploy_tap(bundle.parent, tmp_path)
    heartbeat.write_text(json.dumps({"pid": os.getpid(), "ts": time.time(),
                                     "live": True, "permission": "granted", "build_revision": stamp}),
                         encoding="utf-8")
    assert json.loads(checked([str(installed), "status", "--json"], env=env).stdout)["bgfx"] is True
    stop = tmp_path / "tap-stop"
    os.utime(heartbeat, (1, 1))
    assert "off since " in checked([str(binary), "off"], env=env).stdout
    stop.write_text("1700000000", encoding="utf-8")
    saved = stop.read_bytes()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    launchctl = fake_bin / "launchctl"
    launchctl.write_text('#!/bin/sh\ncase "$1" in bootout|bootstrap) exit 0;; *) exit 1;; esac\n', encoding="utf-8")
    launchctl.chmod(0o700)
    isolated = dict(env, HOME=str(home), PATH=str(fake_bin) + os.pathsep + env["PATH"])
    result = checked(["bash", str(TAP / "build.sh"), "install"], cwd=TAP, env=isolated)
    assert "stays off" in result.stdout and "hearwire-tap on" in result.stdout
    stopped_heartbeat = heartbeat.read_bytes()
    checked([str(installed), "run"], env=env)
    assert stop.read_bytes() == saved and heartbeat.read_bytes() == stopped_heartbeat
    assert json.loads(local.read_bytes()) == {"bgfx": True}
    off = json.loads(checked([str(installed), "status", "--json"], env=env).stdout)
    assert (off["state"], off["bgfx"], off["configured_bgfx"], off["permission"]) == ("off", False, True, "unknown")
    assert off["detail"] == "off since 2023-11-14T22:13:20Z. Run `hearwire-tap on` to turn it back on."
    human = checked([str(installed), "status"], env=env).stdout
    assert off["detail"] in human and "config: bgfx=false" in human
    assert "Saved off overrides configured bgfx=true." in human
    local.write_text('{"bgfx":false}', encoding="utf-8")
    denied = subprocess.run([str(installed), "on"], env=env, capture_output=True, timeout=10)
    assert denied.returncode == 1 and b"bgfx is disabled" in denied.stderr and stop.read_bytes() == saved
    stop.unlink()
    config_off = json.loads(checked([str(installed), "status", "--json"], env=env).stdout)
    assert (config_off["state"], config_off["bgfx"], config_off["configured_bgfx"]) == ("off", False, False)


@MACOS_TAP
def test_built_tap_status_ignores_a_linked_or_fifo_heartbeat(tmp_path):
    env = dict(os.environ, HEARWIRE_TAP_SIGN="-", HEARWIRE_TAP_PYTHON=sys.executable, HEARWIRE_DIR=str(tmp_path),
               HEARWIRE_TAP_BUILD_DIR=str(tmp_path / "build"))
    checked(["bash", str(TAP / "build.sh")], cwd=TAP, env=env)
    binary = tmp_path / "build/HearwireTap.app/Contents/MacOS/hearwire-tap"
    (tmp_path / "config.local.json").write_text('{"bgfx":true}', encoding="utf-8")
    heartbeat = tmp_path / "tap-heartbeat"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.write_text(json.dumps({"pid": os.getpid(), "ts": time.time(), "live": True,
                                     "permission": "granted"}), encoding="utf-8")
    heartbeat.symlink_to(elsewhere)
    linked = json.loads(subprocess.run([str(binary), "status", "--json"], env=env, capture_output=True,
                                       timeout=10).stdout)
    assert linked["state"] == "stopped"
    heartbeat.unlink()
    os.mkfifo(heartbeat, 0o600)
    fifo = subprocess.run([str(binary), "status", "--json"], env=env, capture_output=True, timeout=10)
    assert json.loads(fifo.stdout)["state"] == "stopped"


def test_notarized_mac_tap_download_verify_and_deploy(tmp_path, monkeypatch):
    import install_user
    import verified_download
    from types import SimpleNamespace

    root = tmp_path / "checkout"
    home = tmp_path / "home"
    root.mkdir()
    home.mkdir()
    monkeypatch.setattr(install_user, "ROOT", root)
    monkeypatch.setattr(install_user.platform, "mac_ver", lambda: ("15.2", ("", "", ""), "arm64"))
    monkeypatch.setattr(os, "getuid", lambda: 501, raising=False)
    monkeypatch.delenv("HEARWIRE_TAP_SIGN", raising=False)
    monkeypatch.delenv("HEARWIRE_NO_TAP", raising=False)

    downloaded = []

    def fake_download(url, dest, *, sha256, size, max_bytes, timeout):
        downloaded.append((url, sha256, size))
        dest.write_bytes(b"zip")

    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        if argv[0] == "ditto":
            stage = Path(argv[4])
            binary = stage / "HearwireTap.app/Contents/MacOS/hearwire-tap"
            binary.parent.mkdir(parents=True)
            binary.write_bytes(b"tap-bin")
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(verified_download, "download", fake_download)
    monkeypatch.setattr(install_user.subprocess, "run", fake_run)

    assert install_user.mac_tap(home, prefer_notarized=True) is True
    assert downloaded == [(install_user.MAC_TAP_RELEASE["url"],
                           install_user.MAC_TAP_RELEASE["sha256"],
                           install_user.MAC_TAP_RELEASE["size"])]
    assert any(argv[:2] == ["codesign", "--verify"] for argv in calls)
    assert any(argv[:2] == ["spctl", "--assess"] for argv in calls)
    assert any(argv[:2] == ["launchctl", "bootstrap"] for argv in calls)
    assert (home / "Library/Application Support/Hearwire/HearwireTap.app/Contents/MacOS/hearwire-tap").is_file()
    assert (home / ".local/bin/hearwire-tap").is_symlink()
    assert (home / "Library/LaunchAgents/hearwire-tap.plist").is_file()


def test_notarized_mac_tap_skips_when_disabled_or_old_macos_or_offline(tmp_path, monkeypatch):
    import install_user
    import verified_download
    from urllib.error import URLError

    root = tmp_path / "checkout"
    home = tmp_path / "home"
    root.mkdir()
    home.mkdir()
    monkeypatch.setattr(install_user, "ROOT", root)
    monkeypatch.delenv("HEARWIRE_TAP_SIGN", raising=False)

    monkeypatch.setenv("HEARWIRE_NO_TAP", "1")
    assert install_user.mac_tap(home, prefer_notarized=True) is False
    monkeypatch.delenv("HEARWIRE_NO_TAP", raising=False)

    monkeypatch.setattr(install_user.platform, "mac_ver", lambda: ("14.1", ("", "", ""), "arm64"))
    assert install_user.mac_tap(home, prefer_notarized=True) is False

    monkeypatch.setattr(install_user.platform, "mac_ver", lambda: ("15.2", ("", "", ""), "arm64"))
    monkeypatch.setattr(verified_download, "download", lambda *a, **k: (_ for _ in ()).throw(URLError("offline")))
    said = []
    monkeypatch.setattr(install_user, "say", said.append)
    assert install_user.mac_tap(home, prefer_notarized=True) is False
    assert any("Continuing without background muffle" in line for line in said)
