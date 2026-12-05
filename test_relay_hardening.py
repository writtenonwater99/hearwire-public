"""Relay hardening checks with disposable files and a simulated SSH transport."""
from collections import deque
from contextlib import nullcontext
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

import bgfx
import diagnostics
import hub_store as store
import install_user
import language_packs
import mcp_backend
import pairing_url
import relay_writes
import windows_acl
from hook import remote_relay, speak
from hook.auxiliary_log import LOG_CAP

from suite_support import WAIT_TIMEOUT


def test_restricted_origin_has_bounded_uncompacted_session_writes(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "SESSIONS_MAX", 4096)
    spool = tmp_path / "sessions.jsonl"
    for origin, count in (("laptop", 10), ("desktop", 10), ("peer", 140)):
        for index in range(count):
            thread = f"thread-{index}"
            relay_writes.dispatch(tmp_path, origin, "forward", dict(
                session=dict(origin=origin, thread=thread, at=time.time(), title="x" * 120),
                event=dict(hook_event_name="SessionStart")))
            if origin == "peer":
                peer_bytes = sum(len(line) for line in spool.read_bytes().splitlines(keepends=True)
                                 if json.loads(line)["origin"] == origin)
                assert peer_bytes <= 2 * store.SESSIONS_MAX
    live = store.compact_sessions(tmp_path)
    assert all((origin, f"thread-{index}") in live for origin in ("laptop", "desktop") for index in range(10))
    assert ("peer", "thread-139") in live and ("peer", "thread-0") not in live


@pytest.mark.parametrize("restricted", [False, True], ids=["legacy", "restricted"])
@pytest.mark.parametrize("decision", ["accept", "reject", "timeout"])
def test_remote_summary_publishes_cloud_only_after_ack(tmp_path, monkeypatch, restricted, decision):
    store.initialize(tmp_path)
    (tmp_path / "replies").mkdir()
    config = tmp_path / "config.local.json"
    config.write_text('{"summary":"off","device":"desk"}', encoding="utf-8")
    request = dict(id="e" * 32, kind="summary", to="desk", at=time.time(), mode="claude")
    queued = json.dumps(request)
    if decision != "reject":
        (tmp_path / "inbox.jsonl").write_text(queued + "\n", encoding="utf-8")
    monkeypatch.setattr(remote_relay.talkback, "CONFIG", config)
    monkeypatch.setattr(remote_relay, "ME", "desk")
    monkeypatch.setattr(remote_relay, "HOST", "offline-fixture")
    monkeypatch.setattr(remote_relay, "log", lambda _: None)
    monkeypatch.setattr(remote_relay.routing, "settings", dict(hub_locked_down=restricted))
    monkeypatch.setattr(remote_relay, "tail", lambda *args: nullcontext(
        SimpleNamespace(stdout=io.StringIO(queued), wait=lambda: 0)))
    sends = []

    def send(result):
        sends.append(result)
        assert json.loads(config.read_text(encoding="utf-8"))["summary"] == "off"
        if decision == "timeout":
            raise subprocess.TimeoutExpired("mock ssh", 1)
        if restricted:
            return relay_writes.dispatch(tmp_path, "desk", "reply", result)
        store.legacy_summary_reply(tmp_path, "desk", result)

    if restricted:
        monkeypatch.setattr(remote_relay.relay_client, "request", lambda argv, verb, result, **options: send(result))
    else:
        monkeypatch.setattr(remote_relay, "remote_command", lambda directory, action, words: words)

        def legacy_send(argv, *, check, **options):
            assert check
            origin, result = json.loads(argv[-1])
            assert origin == "desk"
            send(result)

        monkeypatch.setattr(remote_relay.subprocess, "run", legacy_send)

    assert remote_relay.inbox_once(deque()) == 0
    assert len(sends) == 1
    final = json.loads(config.read_text(encoding="utf-8"))
    assert final == dict(summary="cloud" if decision == "accept" else "off", device="desk")
    replies = list((tmp_path / "replies").iterdir())
    if decision == "accept":
        assert json.loads(replies[0].read_text(encoding="utf-8"))["data"] == dict(mode="cloud", model=None)
    else:
        assert replies == []


def test_legacy_summary_label_is_canonical_in_broker_reply(tmp_path):
    key = "d" * 32
    request = dict(id=key, at=time.time(), to="desk", kind="summary", mode="cloud")
    (tmp_path / "inbox.jsonl").write_text(json.dumps(request) + "\n", encoding="utf-8")
    relay_writes.dispatch(tmp_path, "desk", "reply", dict(
        id=key, kind="reply", status="ok", data=dict(mode="claude", model=None)))
    assert json.loads((tmp_path / "replies" / f"{key}.json").read_bytes())["data"]["mode"] == "cloud"


def test_legacy_forward_records_policy_before_falling_back(tmp_path, ssh_python):
    shell = shutil.which("sh")
    if not shell and os.name == "nt":
        shell = str(Path(os.environ["ProgramFiles"]) / "Git/usr/bin/sh.exe")
    if not shell or not Path(shell).is_file():
        pytest.skip("POSIX shell unavailable")
    hub = tmp_path / "hub"
    hub.mkdir()
    (hub / "speaker").write_text("desk", encoding="ascii")
    (hub / "speech-policy.json").write_text('{"headphones_only":true}', encoding="ascii")
    command = speak.ssh_spool.command('hub', 'forward', 'desk')
    result = subprocess.run([shell, "-c", command], cwd=tmp_path, input=b"\n{}\n", capture_output=True,
                            env=dict(os.environ, PATH=str(Path(shell).parent) + os.pathsep + os.environ["PATH"]),
                            timeout=WAIT_TIMEOUT, check=True)
    assert result.stdout == b"policy"
    assert b"hearwire-state 0 1 1" in result.stderr
    assert not (hub / "events.jsonl").exists()


@pytest.mark.parametrize("child", [
    "speaker.py", "config.json", "hook/opencode.js", ".hearwire/nested/tokens.json",
    "desktop/windows/app.py", "agent_adapters/nested/adapter.py", "scripts/worker.py",
    "appdata/Hearwire/tray.json.dpapi",
])
def test_doctor_checks_windows_scripts_config_and_nested_state(tmp_path, monkeypatch, child):
    root, home = tmp_path / "checkout", tmp_path / "home"
    root.mkdir()
    home.mkdir()
    item = (home if child.startswith((".", "appdata/")) else root) / child
    item.parent.mkdir(parents=True, exist_ok=True)
    item.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("LOCALAPPDATA", str(home / "appdata"))
    monkeypatch.setattr(diagnostics.routing, "machine_platform", lambda: "windows")
    monkeypatch.setattr(diagnostics.routing, "host", "")
    monkeypatch.setattr(diagnostics.routing, "settings", {"local_speaker": False, "no_hooks": True})
    monkeypatch.setattr(diagnostics.installer, "targets", lambda _: [])
    monkeypatch.setattr(windows_acl, "check_path", lambda path, inherited_ok: path != item)
    report = diagnostics.report(root, lambda: False, root / "off")
    failures = [check for check in report["checks"] if check["id"].startswith("windows.acl.")
                and check["status"] == "fail"]
    assert [check["detail"] for check in failures] == [str(item)]


def grant_authenticated_read(path):
    subprocess.run(["icacls.exe", str(path), "/grant", "*S-1-5-11:R"],
                   capture_output=True, check=True, timeout=WAIT_TIMEOUT)


@pytest.mark.skipif(os.name != "nt", reason="Windows NTFS")
def test_runtime_requires_private_acl_for_tokens_and_mcp_credentials(tmp_path):
    tokens = tmp_path / "tokens.json"
    entries = {hashlib.sha256(b"test").hexdigest(): {"device": "phone"}}
    store.write(tokens, json.dumps(entries))
    assert store.token_registry(tokens) == entries
    creds = tmp_path / "mcp-relay.json"
    with windows_acl.create_private_file(creds) as stream:
        stream.write(b'{"test":"private"}')
    assert mcp_backend._private_json(creds) == {"test": "private"}
    for path in (tokens, creds):
        grant_authenticated_read(path)
    with pytest.raises(ValueError, match="ACL"):
        store.token_registry(tokens)
    with pytest.raises(ValueError, match="ACL"):
        mcp_backend._private_json(creds)


@pytest.mark.skipif(os.name != "nt", reason="Windows NTFS")
def test_rich_relay_and_mcp_binding_can_open_with_private_acl(tmp_path):
    relays = tmp_path / "rich-relays.json"
    entries = {hashlib.sha256(b"test").hexdigest(): {"origin": "desk"}}
    store.write(relays, json.dumps(entries))
    assert store.token_registry(relays) == entries
    binding = tmp_path / "binding.json"
    with windows_acl.create_private_file(binding) as stream:
        stream.write(b'{"test":"private"}')
    assert mcp_backend._private_json(binding, credentials=False) == {"test": "private"}


@pytest.mark.skipif(os.name != "nt", reason="Windows NTFS")
def test_descriptor_opens_without_following_reparse_points(tmp_path, monkeypatch):
    original = windows_acl.kernel.CreateFileW
    flags_used = []

    def open_path(name, access, share, security, disposition, flags, template):
        flags_used.append(flags)
        original.restype = windows_acl.w.HANDLE
        return original(name, access, share, security, disposition, flags, template)

    monkeypatch.setattr(windows_acl.kernel, "CreateFileW", open_path)
    assert windows_acl.descriptor(tmp_path).startswith("O:")
    assert flags_used and all(flags & 0x00200000 for flags in flags_used)


@pytest.mark.skipif(os.name != "nt", reason="Windows NTFS")
def test_installer_hardens_existing_tray_files(tmp_path, monkeypatch):
    home = tmp_path / "home"
    appdata = home / "AppData" / "Local"
    tray = appdata / "Hearwire"
    tray.mkdir(parents=True)
    settings = tray / "tray.json.dpapi"
    settings.touch()
    grant_authenticated_read(settings)
    monkeypatch.setattr(install_user, "ROOT", tmp_path / "checkout")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("LOCALAPPDATA", str(appdata))
    install_user.harden_windows_install()
    assert windows_acl.check_path(tray)
    assert windows_acl.check_path(settings)


@pytest.mark.parametrize("url", ["http://hub.example.invalid:3790", "https://hub.example.invalid/path",
                                 "https://hub.example.invalid/"])
def test_installer_rejects_unsafe_hub_url_before_writes(tmp_path, monkeypatch, url):
    monkeypatch.setattr(install_user, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["install_user.py", "--hub-serve", "--hub-url", url])
    with pytest.raises(ValueError, match="HTTPS origin"):
        install_user.main()
    assert not list(tmp_path.iterdir())
    with pytest.raises(ValueError):
        pairing_url.checked_url(url, "phone")


def test_installer_tells_multi_machine_user_why_to_restrict_ssh(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(install_user, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["install_user.py", "--dry-run", "--no-hooks", "--hub", "hub"])
    install_user.main()
    output = capsys.readouterr().out
    assert "hearwire hub lock-down --verify" in output
    assert "shell access as the hub user" in output and "shared command and playback spool" in output


def test_bgfx_caps_regular_and_worker_logs(tmp_path, monkeypatch):
    log = tmp_path / "hearwire-bgfx.log"
    monkeypatch.setattr(bgfx, "LOG", str(log))
    monkeypatch.delenv("HEARWIRE_BGFX_WORKER_LOG", raising=False)
    assert LOG_CAP == 512 * 1024
    previous = log.with_name(log.name + ".old")
    previous.write_bytes(b"x" * (LOG_CAP + 1))
    bgfx.log("x" * (LOG_CAP + 1))
    assert log.stat().st_size == LOG_CAP
    assert not previous.exists()
    bgfx.log_worker_errors(io.BytesIO(b"y" * (3 * LOG_CAP)))
    assert {file.name for file in tmp_path.iterdir()} == {log.name, log.name + ".old"}
    assert all(0 < file.stat().st_size <= LOG_CAP for file in tmp_path.iterdir())


def test_language_pack_folders_request_private_mode(tmp_path, monkeypatch):
    parent = tmp_path / ".hearwire"
    folder = parent / "packs" / "ja"
    modes = {}
    mkdir = Path.mkdir

    def record(path, mode=0o777, **kwargs):
        modes[path] = mode
        mkdir(path, mode=mode, **kwargs)

    monkeypatch.setattr(Path, "mkdir", record)
    monkeypatch.setattr(language_packs.verified_download, "download", lambda *a, **kw: None)
    language_packs._ensure(folder, ("unused", "model.bin", 1, "unused"))
    assert modes == {parent: 0o700, folder.parent: 0o700, folder: 0o700}
    if os.name == "posix":
        assert all(stat.S_IMODE(path.stat().st_mode) == 0o700 for path in modes)
