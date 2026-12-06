"""Tests for the unified full-stack Hearwire installer helpers and clean-install fixes."""
import hashlib
import json
import os
import plistlib
import shutil
import subprocess
import sys
import zipfile

import pytest

import desktop_install
import install_user
import mac_caption_channel


def test_mac_caption_channel_imports_cleanly_on_any_platform():
    frame = mac_caption_channel.frame(123, 1, 0, "Hello Hearwire")
    snap = mac_caption_channel.snapshot(frame[:mac_caption_channel.HEADER.size], frame[mac_caption_channel.HEADER.size:])
    assert snap is not None and snap.text == "Hello Hearwire"
    if sys.platform != "darwin":
        with pytest.raises(OSError, match="unavailable"):
            mac_caption_channel.user_directory()


def test_ensure_windows_cli_wrappers_replaces_unsigned_exe_stubs(tmp_path, monkeypatch):
    monkeypatch.setattr(desktop_install.sys, "platform", "win32")
    scripts = tmp_path / ".venv" / "Scripts"
    scripts.mkdir(parents=True)
    (scripts / "python.exe").write_bytes(b"MZ")
    (scripts / "hearwire.exe").write_bytes(b"unsigned-stub")
    (scripts / "hearwire-tray.exe").write_bytes(b"unsigned-tray-stub")

    desktop_install.ensure_windows_cli_wrappers(tmp_path)

    assert not (scripts / "hearwire.exe").exists()
    assert not (scripts / "hearwire-tray.exe").exists()
    wrapper = (scripts / "hearwire.cmd").read_text(encoding="ascii")
    assert '"%~dp0python.exe" -B "%~dp0..\\..\\hearwire.py" %*' in wrapper


def test_apply_modern_defaults_preserves_existing_values_and_skips_agent_only(tmp_path):
    cfg = tmp_path / "config.local.json"
    cfg.write_text(json.dumps({"hub": "remote", "local_speaker": False}), encoding="utf-8")
    desktop_install.apply_modern_defaults(tmp_path)
    assert json.loads(cfg.read_text(encoding="utf-8")) == {"hub": "remote", "local_speaker": False}

    cfg.write_text(json.dumps({"device": "laptop", "voice_cooldown_seconds": 2.0}), encoding="utf-8")
    desktop_install.apply_modern_defaults(tmp_path)
    updated = json.loads(cfg.read_text(encoding="utf-8"))
    assert updated["spoken_openings"] == "auto"
    assert updated["voice_shaper"] == "adaptive"
    assert updated["voice_router"] == "smart"
    assert updated["voice_cooldown_seconds"] == 2.0


def test_install_english_stt_respects_offline_and_calls_pack_online(monkeypatch):
    import language_packs

    calls = []
    monkeypatch.setattr(language_packs, "english_stt_path",
                        lambda: (_ for _ in ()).throw(FileNotFoundError("missing")))
    monkeypatch.setenv("UV_OFFLINE", "1")
    assert desktop_install.install_english_stt(say=calls.append) is False
    assert any("offline" in msg for msg in calls)

    calls.clear()
    monkeypatch.delenv("UV_OFFLINE", raising=False)
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    installed = []
    monkeypatch.setattr(language_packs, "install_pack", lambda code: installed.append(code))
    assert desktop_install.install_english_stt(say=calls.append) is True
    assert installed == ["en"]


def test_install_mac_app_verifies_archive_and_gatekeeper(tmp_path, monkeypatch):
    monkeypatch.setattr(desktop_install.sys, "platform", "darwin")
    monkeypatch.setattr(desktop_install.Path, "home", classmethod(lambda cls: tmp_path / "home"))
    monkeypatch.setenv("HEARWIRE_NO_LAUNCH_APP", "1")

    # Build a synthetic Hearwire.app zip archive
    app_src = tmp_path / "src" / "Hearwire.app" / "Contents"
    app_src.mkdir(parents=True)
    (app_src / "Info.plist").write_bytes(plistlib.dumps({
        "CFBundleIdentifier": "com.hearwire.mac.example",
        "CFBundleExecutable": "HearwireMac",
        "CFBundleShortVersionString": "1.0",
        "CFBundleVersion": "34",
    }))
    archive = tmp_path / "HearwireMac-1.0-34.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.write(app_src / "Info.plist", "Hearwire.app/Contents/Info.plist")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    size = archive.stat().st_size

    checkout = tmp_path / "checkout"
    (checkout / "voices").mkdir(parents=True)
    (checkout / "config.local.json").write_text(json.dumps({"hub": "hub-alias", "device": "studio"}))
    monkeypatch.setenv("HEARWIRE_DISCOVERY_HOME", str(tmp_path / "home"))
    (checkout / "voices" / "mac-app.json").write_text(json.dumps({
        "filename": "HearwireMac-1.0-34.zip",
        "url": "https://hearwire.com/downloads/HearwireMac-1.0-34.zip",
        "version": "1.0",
        "build": 34,
        "size": size,
        "sha256": digest,
    }), encoding="utf-8")

    seen_dvv = False

    def fake_run(argv, **kwargs):
        nonlocal seen_dvv
        cmd = argv[0]
        if cmd == "ssh":
            return subprocess.CompletedProcess(argv, 0, b'{"url":"https://hub.example","token":"fixture-bearer"}')
        if cmd == "/usr/bin/ditto":
            if argv[1:3] == ["-x", "-k"]:
                with zipfile.ZipFile(argv[3]) as zf:
                    zf.extractall(argv[4])
            else:
                shutil.copytree(argv[1], argv[2])
            return subprocess.CompletedProcess(argv, 0, "", "")
        if cmd == "/usr/bin/codesign":
            if "-dvv" in argv:
                seen_dvv = True
                return subprocess.CompletedProcess(argv, 0, "", "Authority=Developer ID Application: Example\n")
            if "-dv" in argv:
                return subprocess.CompletedProcess(argv, 0, "", "Identifier=com.hearwire.mac.example\n")
            return subprocess.CompletedProcess(argv, 0, "", "")
        if cmd == "/usr/sbin/spctl":
            return subprocess.CompletedProcess(argv, 0, "", "accepted\n")
        if cmd == "/usr/bin/killall":
            raise AssertionError("killall must not run when HEARWIRE_NO_LAUNCH_APP=1 or sandboxed")
        return subprocess.CompletedProcess(argv, 0, "", "")

    # Even if a writable fake sys_app exists outside sandbox home, sandbox home must never touch it unless passed explicitly
    decoy_sys = tmp_path / "FakeSystemApps" / "Hearwire.app"
    decoy_sys.mkdir(parents=True)
    (decoy_sys / "sentinel.txt").write_text("keep", encoding="utf-8")

    monkeypatch.setattr(desktop_install.subprocess, "run", fake_run)
    messages = []
    assert desktop_install.install_mac_app(checkout, app_from=archive, say=messages.append) is True
    assert seen_dvv is True
    assert (decoy_sys / "sentinel.txt").is_file()
    installed_plist = tmp_path / "home" / "Applications" / "Hearwire.app" / "Contents" / "Info.plist"
    assert installed_plist.is_file()
    assert any("Installed Hearwire Mac menu-bar app" in m for m in messages)
    bootstrap = tmp_path / "home/.hearwire/desktop-bootstrap.json"
    assert json.loads(bootstrap.read_bytes())["url"] == "https://hub.example"
    bootstrap.unlink()
    assert desktop_install.install_mac_app(checkout, say=messages.append) is True
    assert bootstrap.is_file()


def test_optional_desktop_failure_never_fails_main(tmp_path, monkeypatch):
    monkeypatch.delenv("HW_MATRIX_CHECKOUT", raising=False)
    monkeypatch.setattr(desktop_install, "ROOT", tmp_path)
    monkeypatch.setattr(desktop_install.sys, "platform", "win32")
    monkeypatch.setattr(desktop_install, "ensure_windows_cli_wrappers", lambda *a, **kw: None)
    monkeypatch.setattr(desktop_install, "apply_modern_defaults", lambda *a, **kw: None)
    monkeypatch.setattr(desktop_install, "install_english_stt", lambda **kw: (_ for _ in ()).throw(RuntimeError("stt boom")))

    def sac_boom(*args, **kwargs):
        err = OSError("Application Control policy has blocked this file")
        err.winerror = 4551
        raise err

    monkeypatch.setattr(desktop_install, "install_windows_tray", sac_boom)
    notes = []
    assert desktop_install.main(["--post-install"], say=notes.append) == 0
    assert any("Application Control blocked" in n for n in notes)


def test_relay_broker_drains_rotated_inode_before_reopening(tmp_path):
    import os, relay_broker

    old_events = tmp_path / "events-old.jsonl"
    old_events.write_bytes(b"")
    os.chmod(old_events, 0o600)
    follower = relay_broker.Follower(old_events)
    with old_events.open("ab") as fh:
        fh.write(b'{"seq":1}\n')

    new_events = tmp_path / "events.jsonl"
    new_events.write_bytes(b'{"seq":2}\n')
    os.chmod(new_events, 0o600)
    follower.path = new_events

    first_batch = follower.read()
    second_batch = follower.read()
    follower.close()
    assert first_batch == [b'{"seq":1}']
    assert second_batch == [b'{"seq":2}']


def test_ssh_spool_consumer_ready_tolerates_subsecond_future_mtime(tmp_path):
    import os, ssh_spool, time

    marker = tmp_path / ".bound-hub-v1"
    marker.touch()
    future = time.time() + 1.5
    os.utime(marker, (future, future))
    assert ssh_spool.consumer_ready(tmp_path) is True


def test_smart_router_excludes_subagent_sessions_from_unaddressed_autosend():
    import hub_store, smart_router, time

    now = time.time()
    raw_child = {
        "origin": "laptop",
        "thread": "child-thread-1234",
        "title": "Subagent helper",
        "agent": "claude",
        "t3": True,
        "subagent": True,
        "parentThreadId": "parent-thread-0001",
        "at": now,
    }
    cleaned = hub_store._clean_session(raw_child)
    assert cleaned is not None and cleaned.get("subagent") is True
    assert cleaned.get("parentThreadId") == "parent-thread-0001"
    res = smart_router.suggest("run the tests", [cleaned], now=now, allow_llm=False)
    assert res["verdict"] != "send"


def test_dry_run_accepts_no_app_and_no_stt(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["install_user.py", "--dry-run", "--no-app", "--no-stt", "--no-hooks"])
    install_user.main()
    out = capsys.readouterr().out
    assert "Speech recognition: skipped (--no-stt)." in out
    if sys.platform in ("win32", "darwin"):
        assert "Desktop app: skipped (--no-app)." in out


def test_stt_ffmpeg_path_discovers_user_local_bin_on_posix(tmp_path, monkeypatch):
    import os
    from pathlib import Path
    import stt

    stt._ffmpeg_path.cache_clear()
    try:
        fake_home = tmp_path / "home"
        local_bin = fake_home / ".local" / "bin"
        local_bin.mkdir(parents=True)
        ffmpeg_bin = local_bin / "ffmpeg"
        ffmpeg_bin.write_bytes(b"#!/bin/sh\nexit 0\n")
        os.chmod(ffmpeg_bin, 0o755)

        monkeypatch.setattr(stt.sys, "platform", "linux")
        monkeypatch.setattr(stt.Path, "home", staticmethod(lambda: fake_home))
        monkeypatch.setattr(stt.os, "get_exec_path", lambda: [str(tmp_path / "empty-bin")])
        monkeypatch.setattr(stt.os, "access", lambda p, _m: Path(p).is_file())
        orig_is_file = Path.is_file
        monkeypatch.setattr(
            Path,
            "is_file",
            lambda self: False if str(self).replace("\\", "/") == "/usr/bin/ffmpeg" else orig_is_file(self),
        )
        found = stt._ffmpeg_path(None)
        assert Path(found).name == "ffmpeg"
        assert Path(found).resolve() == ffmpeg_bin.resolve()
    finally:
        stt._ffmpeg_path.cache_clear()


def test_install_mac_whisper_model_verifies_existing_and_offline(tmp_path, monkeypatch):
    import desktop_install

    models_dir = tmp_path / "models"
    models_dir.mkdir()
    monkeypatch.setattr(desktop_install.sys, "platform", "darwin")
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    assert desktop_install.install_mac_whisper_model(models_dir=models_dir, say=lambda _m: None) is False

    # Pre-populated file of exact expected size returns True immediately even offline.
    dest = models_dir / desktop_install.MAC_GGML_MODEL_FILENAME
    with dest.open("wb") as f:
        f.truncate(desktop_install.MAC_GGML_MODEL_SIZE)
    assert desktop_install.install_mac_whisper_model(models_dir=models_dir, say=lambda _m: None) is True


def test_apply_modern_defaults_grants_local_desktop_scopes_only_on_hub_speaker(tmp_path):
    import desktop_install

    standalone = tmp_path / "standalone"
    standalone.mkdir()
    (standalone / "config.local.json").write_text(json.dumps({"device": "pc"}), encoding="utf-8")
    desktop_install.apply_modern_defaults(standalone)
    s_cfg = json.loads((standalone / "config.local.json").read_text(encoding="utf-8"))
    assert "desktop_voice_settings" not in s_cfg
    assert "t3_desktop_devices" not in s_cfg

    combined = tmp_path / "combined"
    combined.mkdir()
    (combined / "config.local.json").write_text(
        json.dumps({"device": "solo-pc", "hub_serve": True, "hub_local_speaker": True}),
        encoding="utf-8",
    )
    desktop_install.apply_modern_defaults(combined)
    c_cfg = json.loads((combined / "config.local.json").read_text(encoding="utf-8"))
    assert c_cfg["desktop_voice_settings"] == ["solo-pc"]
    assert c_cfg["t3_desktop_devices"] == ["solo-pc"]


def test_provision_local_desktop_pairing_macos_and_desktop_binding(tmp_path):
    from argparse import Namespace
    import desktop_install
    import desktop_pair
    import hub
    import hub_store

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    hub_root = tmp_path / ".hearwire"
    hub_store.initialize(hub_root)
    with hub_store.locked(hub_root):
        hub_store.register(hub_root, "solo-mac", "MacBook", "macos", "laptop", "local", local_checkout=str(checkout))

    # desktop_pair.desktop_binding accepts transport == "local"
    assert desktop_pair.desktop_binding(Namespace(form="laptop", device="solo-mac"), hub_root) == "solo-mac"

    (checkout / "config.local.json").write_text(
        json.dumps({
            "device": "solo-mac",
            "device_form": "laptop",
            "hub_serve": True,
            "hub_local_speaker": True,
        }),
        encoding="utf-8",
    )

    first = desktop_install.provision_local_desktop_pairing(
        checkout, hub_root=hub_root, platform_override="darwin", say=lambda _m: None
    )
    assert first is not None and first["reused"] is False
    bootstrap = hub_root / desktop_install.LOCAL_DESKTOP_BOOTSTRAP
    assert bootstrap.is_file()
    payload = json.loads(bootstrap.read_text(encoding="utf-8"))
    assert payload["url"] == "http://127.0.0.1:3790"
    auth = hub.authorized(hub_root, "Bearer " + payload["token"])
    assert auth and auth["device"] == "solo-mac"

    # Simulate Hearwire.app ingesting the bootstrap into Keychain and unlinking the file.
    bootstrap.unlink()
    second = desktop_install.provision_local_desktop_pairing(
        checkout, hub_root=hub_root, platform_override="darwin", say=lambda _m: None
    )
    assert second is not None and second["reused"] is True
    assert not bootstrap.exists()
    # Original token in Keychain remains valid!
    assert hub.authorized(hub_root, "Bearer " + payload["token"])["device"] == "solo-mac"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI tray pairing test")
def test_provision_local_desktop_pairing_windows_dpapi_and_remote_guard(tmp_path):
    import desktop_install
    from desktop.windows.backend import load_settings, load_token, save_pairing
    import hub
    import hub_store
    from windows_acl import harden_path

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    hub_root = tmp_path / "hub-root"
    hub_store.initialize(hub_root)
    harden_path(hub_root)
    with hub_store.locked(hub_root):
        hub_store.register(hub_root, "solo-pc", "Desktop PC", "windows", "desktop", "local", local_checkout=str(checkout))

    (checkout / "config.local.json").write_text(
        json.dumps({
            "device": "solo-pc",
            "device_form": "desktop",
            "hub_serve": True,
            "hub_local_speaker": True,
        }),
        encoding="utf-8",
    )

    profile = tmp_path / "profile"
    profile.mkdir()
    harden_path(profile)
    tray_cfg = profile / "tray.json"

    res = desktop_install.provision_local_desktop_pairing(
        checkout, hub_root=hub_root, tray_config=tray_cfg, platform_override="win32", say=lambda _m: None
    )
    assert res is not None and res["reused"] is False
    saved = load_settings(tray_cfg)
    assert saved["mode"] == "local" and saved["url"] == "http://127.0.0.1:3790" and saved["device"] == "solo-pc"
    tok = load_token(tray_cfg)
    assert tok
    assert hub.authorized(hub_root, "Bearer " + tok)["device"] == "solo-pc"

    # Idempotent rerun reuses the exact same token.
    res2 = desktop_install.provision_local_desktop_pairing(
        checkout, hub_root=hub_root, tray_config=tray_cfg, platform_override="win32", say=lambda _m: None
    )
    assert res2 is not None and res2["reused"] is True
    assert load_token(tray_cfg) == tok

    # Never overwrite an explicit remote pairing.
    remote_profile = tmp_path / "remote-profile"
    remote_profile.mkdir()
    harden_path(remote_profile)
    remote_cfg = remote_profile / "tray.json"
    save_pairing(remote_cfg, {"mode": "remote", "url": "https://hub.example.ts.net:8443", "device": "laptop"}, "remote-secret")
    assert desktop_install.provision_local_desktop_pairing(
        checkout, hub_root=hub_root, tray_config=remote_cfg, platform_override="win32", say=lambda _m: None
    ) is None
    assert load_token(remote_cfg) == "remote-secret"


@pytest.fixture
def remote_client(tmp_path, monkeypatch):
    home = tmp_path / "client"
    home.mkdir()
    monkeypatch.setenv("HEARWIRE_DISCOVERY_HOME", str(home))
    (home / "config.local.json").write_text(json.dumps({
        "hub": "owner@hub-alias", "device": "studio", "device_form": "laptop",
    }))
    return home


@pytest.fixture
def pairing_ssh(monkeypatch):
    from unittest.mock import Mock

    response = json.dumps({"url": "https://hub.example:8443", "token": "fixture-bearer"}).encode()
    ssh = Mock(return_value=subprocess.CompletedProcess([], 0, response))
    monkeypatch.setattr(desktop_install.subprocess, "run", ssh)
    return ssh


def test_remote_mac_private_bootstrap(remote_client, pairing_ssh):
    bootstrap = remote_client / ".hearwire/desktop-bootstrap.json"
    bootstrap.parent.mkdir()
    bootstrap.touch(mode=0o644)
    messages = []
    result = desktop_install.provision_remote_desktop_pairing(remote_client, platform_override="darwin", say=messages.append)
    assert result == {"url": "https://hub.example:8443", "device": "studio", "reused": False}
    assert json.loads(bootstrap.read_bytes()) == json.loads(pairing_ssh.return_value.stdout)
    assert bootstrap.read_bytes().endswith(b"\n")
    if os.name == "posix":
        assert bootstrap.stat().st_mode & 0o777 == 0o600
    assert result["url"] in " ".join(messages) and "fixture-bearer" not in " ".join(messages)
    argv, = pairing_ssh.call_args.args
    assert argv[0] == "ssh" and argv[-2] == "owner@hub-alias"
    assert {"BatchMode=yes", "ConnectTimeout=10", "StrictHostKeyChecking=yes"}.issubset(argv)
    assert pairing_ssh.call_args.kwargs["check"] and pairing_ssh.call_args.kwargs["timeout"] > 0


def test_remote_windows_pairing_preserves_preferences_and_reuses_token(remote_client, pairing_ssh, monkeypatch):
    from desktop.windows import backend

    if os.name != "nt":
        # Exercise the real envelope, URL binding and preferences format on POSIX.
        monkeypatch.setattr(backend, "_dpapi", lambda data, encrypt: data)
    else:
        from windows_acl import harden_path
        harden_path(remote_client)
    tray = remote_client / "tray.json"
    backend.save_settings(tray, {"mode": "remote", "hub_url": "https://old.example", "volume": 65})
    messages = []
    kwargs = dict(platform_override="win32", tray_config=tray, say=messages.append)
    first = desktop_install.provision_remote_desktop_pairing(remote_client, **kwargs)
    assert first and not first["reused"]
    assert backend.load_settings(tray) == dict(url=first["url"], mode="remote", device="studio", volume=65)
    assert backend.load_token(tray) == "fixture-bearer"
    assert "fixture-bearer" not in tray.read_text() + " ".join(messages)
    second = desktop_install.provision_remote_desktop_pairing(remote_client, **kwargs)
    assert second == dict(first, reused=True)
    assert pairing_ssh.call_count == 1


def test_remote_windows_pairing_replaces_a_legacy_loopback_pairing(remote_client, pairing_ssh, monkeypatch):
    import base64

    import hub_store
    from desktop.windows import backend

    if os.name == "nt":
        pytest.skip("POSIX envelope fixture")
    monkeypatch.setattr(backend, "_dpapi", lambda data, encrypt: data)
    tray = remote_client / "tray.json"
    backend.save_settings(tray, {"mode": "local", "url": "http://127.0.0.1:8765", "volume": 40})
    envelope = backend._token_path(tray)
    envelope.parent.mkdir(parents=True, exist_ok=True)
    hub_store.write(envelope, base64.b64encode(b"legacy-unbound-token").decode("ascii"), private=True)
    with pytest.raises(backend.LegacyPairing):
        backend.load_token(tray)
    messages = []
    result = desktop_install.provision_remote_desktop_pairing(
        remote_client, platform_override="win32", tray_config=tray, say=messages.append)
    assert result == {"url": "https://hub.example:8443", "device": "studio", "reused": False}
    assert backend.load_token(tray) == "fixture-bearer"
    assert backend.load_settings(tray) == dict(url=result["url"], mode="remote", device="studio", volume=40)
    assert not any("hearwire hub pair" in message for message in messages)
    pairing_ssh.assert_called_once()


@pytest.mark.parametrize("override", [
    {"hub_locked_down": True}, {"hub_locked_down": "yes"}, {"device": "not a device"},
    {"hub": ""}, {"hub": None}, {"hub": "-Fbad-config"}, {"hub": "bad alias"},
])
def test_remote_pairing_checks_eligibility_before_ssh(remote_client, pairing_ssh, override):
    config = remote_client / "config.local.json"
    config.write_text(json.dumps(dict(json.loads(config.read_text()), **override)))
    assert desktop_install.provision_remote_desktop_pairing(remote_client, platform_override="darwin") is None
    pairing_ssh.assert_not_called()
    assert not (remote_client / ".hearwire").exists()


def test_remote_mac_preserves_existing_pairing(remote_client, pairing_ssh):
    pairing = remote_client / "Library/Application Support/Hearwire/pairing.json"
    pairing.parent.mkdir(parents=True)
    pairing.write_bytes(b"existing pairing")
    assert desktop_install.provision_remote_desktop_pairing(remote_client, platform_override="darwin")["reused"]
    pairing_ssh.assert_not_called()
    assert pairing.read_bytes() == b"existing pairing"


@pytest.mark.skipif(os.name != "posix", reason="POSIX symlink")
def test_remote_mac_refuses_link_before_ssh(remote_client, pairing_ssh):
    destination = remote_client / "unrelated"
    destination.mkdir()
    (remote_client / ".hearwire").symlink_to(destination, target_is_directory=True)
    messages = []
    assert desktop_install.provision_remote_desktop_pairing(remote_client, platform_override="darwin",
                                                           say=messages.append) is None
    assert any("hearwire hub pair" in message for message in messages)
    pairing_ssh.assert_not_called()
    assert not list(destination.iterdir())


@pytest.mark.parametrize("response", [
    OSError("fixture-bearer"), subprocess.TimeoutExpired("ssh", 25),
    subprocess.CalledProcessError(255, "ssh", stderr=b"fixture-bearer"),
    b"invalid response", b'{"token":"fixture-bearer"}',
    b'{"url":"http://hub.example","token":"fixture-bearer"}',
    b'{"url":"https://hub.example","token":""}',
])
def test_remote_pairing_failure_is_optional_and_private(remote_client, pairing_ssh, response):
    if isinstance(response, Exception):
        pairing_ssh.side_effect = response
    else:
        pairing_ssh.return_value.stdout = response
    messages = []
    assert desktop_install.provision_remote_desktop_pairing(remote_client, platform_override="darwin",
                                                           say=messages.append) is None
    assert "hearwire hub pair" in " ".join(messages)
    assert "fixture-bearer" not in " ".join(messages)
    assert not (remote_client / ".hearwire/desktop-bootstrap.json").exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX hub shell")
def test_remote_command_rotates_only_scoped_token(tmp_path, remote_client, monkeypatch):
    import hub_store

    run = subprocess.run
    remote_home = tmp_path / "hub-home"
    checkout = remote_home / "hearwire"
    checkout.mkdir(parents=True)
    for module in ("hub_store.py", "pairing_url.py"):
        (checkout / "core").mkdir(exist_ok=True)
        shutil.copy(desktop_install.ROOT / "core" / module, checkout / "core")
    # The remote command prefers the checkout's venv; point it at this interpreter, not a bare python3.
    (checkout / ".venv/bin").mkdir(parents=True)
    (checkout / ".venv/bin/python").symlink_to(sys.executable)
    config = checkout / "config.local.json"
    root = remote_home / ".voice-spool"
    root.mkdir()
    path = root / "tokens.json"
    keep = {
        "a" * 64: {"device": "other", "name": "studio Desktop App"},
        "b" * 64: {"device": "studio", "name": "Manually paired"},
    }
    hub_store.write(path, json.dumps(keep), private=True)

    def local_ssh(argv, **kwargs):
        assert argv[-2] == "owner@hub-alias"
        return run(["sh", "-c", argv[-1]], env=dict(os.environ, HOME=str(remote_home)), **kwargs)

    monkeypatch.setattr(desktop_install.subprocess, "run", local_ssh)

    def install():
        return desktop_install.provision_remote_desktop_pairing(remote_client, platform_override="darwin")

    for bad_url in (None, "http://hub.example", "https://localhost"):
        config.write_text(json.dumps({"hub_url": bad_url, "hub_directory": ".voice-spool"}))
        assert install() is None
        assert hub_store.token_registry(path) == keep

    config.write_text(json.dumps({"hub_url": "https://hub.example", "hub_directory": ".voice-spool"}))
    bootstrap = remote_client / ".hearwire/desktop-bootstrap.json"
    digests = []
    for _ in range(2):
        assert install()["reused"] is False
        token = json.loads(bootstrap.read_bytes())["token"]
        digest = hashlib.sha256(token.encode()).hexdigest()
        entries = hub_store.token_registry(path)
        scoped = entries.pop(digest)
        assert scoped["device"] == "studio" and scoped["form"] == "laptop" and scoped["name"] == "studio Desktop App"
        assert entries == keep and token not in path.read_text()
        digests.append(digest)
    assert digests[0] != digests[1]
    assert path.stat().st_mode & 0o777 == 0o600


@pytest.fixture
def win_tray(tmp_path, monkeypatch):
    """Drive install_windows_tray on any host with every Windows side effect stubbed."""
    import types

    local, roaming = tmp_path / "Local", tmp_path / "Roaming"
    local.mkdir()
    roaming.mkdir()
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setenv("APPDATA", str(roaming))
    monkeypatch.delenv("UV_OFFLINE", raising=False)
    monkeypatch.setattr(desktop_install.sys, "platform", "win32")
    monkeypatch.setattr(desktop_install, "_stop_windows_tray", lambda checkout: None)
    monkeypatch.setitem(sys.modules, "windows_acl", types.SimpleNamespace(harden_path=lambda p: None))
    monkeypatch.setitem(sys.modules, "verified_download",
                        types.SimpleNamespace(download=lambda url, dest, **kw: dest.write_bytes(b"msi")))
    runtime = local / "Programs" / "Hearwire Tray" / f"Python-{desktop_install.PSF_PYTHON_VERSION}"
    state = types.SimpleNamespace(runtime=runtime, calls=[], verified=[], on_run=None, runtime_signed=False)

    def verify(*targets):
        state.verified.append(targets)
        if len(targets) == 1:
            return True                           # the downloaded installer itself
        return state.runtime_signed and all(t.is_file() for t in targets)

    def run(cmd, **kwargs):
        state.calls.append([str(c) for c in cmd])
        return state.on_run([str(c) for c in cmd])

    monkeypatch.setattr(desktop_install, "verify_psf_authenticode", verify)
    monkeypatch.setattr(desktop_install.subprocess, "run", run)
    return state


def _make_runtime(runtime):
    (runtime / "DLLs").mkdir(parents=True, exist_ok=True)
    for rel in ("python.exe", "pythonw.exe", "DLLs/_tkinter.pyd"):
        (runtime / rel).write_bytes(b"x")


class _StopTray(Exception):
    pass


def test_windows_tray_repairs_registered_runtime_with_no_files(tmp_path, win_tray):
    def on_run(cmd):
        if "/repair" in cmd:
            _make_runtime(win_tray.runtime)       # repair rewrites the registered copy
            win_tray.runtime_signed = True
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if "/quiet" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "", "")   # exit 0, nothing written
        raise _StopTray()                         # the dependency probe: stop here

    win_tray.on_run = on_run
    notes = []
    with pytest.raises(_StopTray):
        desktop_install.install_windows_tray(tmp_path, say=notes.append)
    installer = [c for c in win_tray.calls if "/quiet" in c]
    assert "InstallAllUsers=0" in installer[0]
    assert installer[1][1:] == ["/quiet", "/repair"]
    assert any("repairing" in n for n in notes)
    assert len(win_tray.verified[-1]) == 3       # Authenticode only checked once files exist


def test_windows_tray_missing_runtime_after_repair_is_not_an_authenticode_error(tmp_path, win_tray):
    win_tray.on_run = lambda cmd: subprocess.CompletedProcess(cmd, 0, "", "")
    with pytest.raises(desktop_install.Problem) as err:
        desktop_install.install_windows_tray(tmp_path, say=lambda _m: None)
    message = str(err.value)
    assert "were not created" in message and str(win_tray.runtime) in message
    assert "python.exe" in message and "Authenticode" not in message
    assert [c[1:] for c in win_tray.calls if "/repair" in c] == [["/quiet", "/repair"]]
    assert all(len(targets) == 1 for targets in win_tray.verified[1:])   # no runtime signature check


def test_windows_tray_repair_blocked_by_sac_stops_quietly(tmp_path, win_tray):
    def on_run(cmd):
        if "/repair" in cmd:
            return subprocess.CompletedProcess(cmd, 4551, "", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    win_tray.on_run = on_run
    notes = []
    assert desktop_install.install_windows_tray(tmp_path, say=notes.append) is False
    assert any("Application Control" in n for n in notes)


def test_windows_tray_uv_install_copies_instead_of_hard_linking(tmp_path, win_tray, monkeypatch):
    _make_runtime(win_tray.runtime)
    win_tray.runtime_signed = True
    monkeypatch.setattr(desktop_install.shutil, "which", lambda name: "uv" if name == "uv" else None)

    def on_run(cmd):
        if cmd[:3] == ["uv", "pip", "install"]:
            raise _StopTray()
        return subprocess.CompletedProcess(cmd, 1, "", "No module named PIL")

    win_tray.on_run = on_run
    with pytest.raises(_StopTray):
        desktop_install.install_windows_tray(tmp_path, say=lambda _m: None)
    uv_cmd = win_tray.calls[-1]
    i = uv_cmd.index("--link-mode")
    assert uv_cmd[i + 1] == "copy"
    assert "--require-hashes" in uv_cmd and "--no-deps" in uv_cmd


def test_fresh_windows_speaker_keeps_driverless_muffle_not_cable_bgfx(tmp_path, monkeypatch):
    """bgfx=true means the VB-Cable path and switches the driverless WASAPI muffle off."""
    import sound_mix
    import win_tap

    config = tmp_path / "config.local.json"
    config.write_text(json.dumps({"device": "laptop", "device_form": "laptop"}), encoding="utf-8")
    desktop_install.apply_modern_defaults(tmp_path)
    fresh = json.loads(config.read_text(encoding="utf-8"))
    assert "bgfx" not in fresh

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "getwindowsversion", lambda: type("V", (), {"build": 22631})(), raising=False)
    assert sound_mix.win_tap_available(fresh) is True
    assert sound_mix.filter_available(tmp_path, fresh) is True
    assert sound_mix.load(tmp_path, fresh).muffle > 0
    assert sound_mix.win_tap_available(dict(fresh, bgfx=True)) is False
    assert win_tap.supported(dict(fresh, bgfx=True)) is False
