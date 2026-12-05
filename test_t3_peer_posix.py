"""POSIX T3 socket identity checks using synthetic kernel data on Windows."""

from pathlib import Path
from types import SimpleNamespace

import pytest

import t3_peer as peer


@pytest.mark.parametrize("owner,socket_target,expected", [
    ("42 42 42 42", "socket:[391]", True),
    ("42 17 42 17", "socket:[391]", False),
    ("42 42 42 42", "socket:[392]", False),
])
def test_linux_binds_established_ipv4_tuple_to_owned_pid(tmp_path, monkeypatch, owner, socket_target, expected):
    proc = tmp_path / "proc"
    pid = proc / "11"
    (pid / "net").mkdir(parents=True)
    (pid / "fd").mkdir()
    (pid / "fd/3").touch()
    (pid / "status").write_text(f"Name:\tt3\nUid:\t{owner}\n")
    (pid / "net/tcp").write_text("header\n  3: 0100007F:1515 0100007F:A303 01 0 0 0 42 0 391\n")
    monkeypatch.setattr(peer, "PROC", proc)
    monkeypatch.setattr(peer.os, "getuid", lambda: 42, raising=False)
    monkeypatch.setattr(peer.os, "readlink", lambda path: socket_target if Path(path).name == "3" else "/opt/t3")
    image = peer.linux_image(11, ("127.0.0.1", 0x1515), ("127.0.0.1", 0xA303))
    assert image == ("/opt/t3" if expected else None)
    assert peer.linux_image(11, ("127.0.0.1", 0x1515), ("127.0.0.1", 0xA304)) is None


def test_linux_only_accepts_the_managed_native_binary_or_node_with_managed_entry(tmp_path, monkeypatch):
    home = tmp_path / "home"
    version = home / "runtime/versions/0.1.11"
    entry = version / "node_modules/t3/dist/bin.mjs"
    entry.parent.mkdir(parents=True)
    entry.touch()
    node = version / "node"
    node.touch()
    outside = tmp_path / "other/node"
    monkeypatch.setattr(peer.t3_adapter, "t3_home", lambda: home)
    monkeypatch.setattr(peer, "protected_path", lambda path: path.is_file())
    monkeypatch.setattr(peer, "PROC", tmp_path)
    (tmp_path / "10").mkdir()
    cmdline = tmp_path / "10/cmdline"

    def argv(script, verb):
        cmdline.write_bytes(f"{node}\0{script}\0{verb}\0".encode())

    argv(entry, "serve")
    assert peer.linux_allowed(node, 10)
    assert not peer.linux_allowed(outside, 10)
    argv(tmp_path / "other.mjs", "serve")
    assert not peer.linux_allowed(node, 10)
    argv(entry, "update")
    assert not peer.linux_allowed(node, 10)
    cli = version / "t3"
    cli.touch()
    assert peer.linux_allowed(cli, 10)


@pytest.mark.parametrize("rows,expected", [
    ("p11\nu42\nn127.0.0.1:1515->127.0.0.1:4242\n", True),
    ("p12\nu42\nn127.0.0.1:1515->127.0.0.1:4242\n", False),
    ("p11\nu17\nn127.0.0.1:1515->127.0.0.1:4242\n", False),
    ("p11\nu42\nn127.0.0.1:1515->127.0.0.1:4243\n", False),
])
def test_mac_checks_machine_readable_lsof_identity_before_libproc(monkeypatch, rows, expected):
    image = b"/Applications/T3 Code.app/Contents/MacOS/T3 Code"
    monkeypatch.setattr(peer.os, "getuid", lambda: 42, raising=False)

    def lsof(args, **kwargs):
        assert args[0] == "/usr/sbin/lsof" and "-sTCP:ESTABLISHED" in args
        return SimpleNamespace(stdout=rows.encode())

    def proc_pidpath(pid, buffer, size):
        assert expected and pid == 11
        buffer.value = image
        return len(image)

    monkeypatch.setattr(peer.subprocess, "run", lsof)
    monkeypatch.setattr(peer.ctypes, "CDLL", lambda _: SimpleNamespace(proc_pidpath=proc_pidpath))
    assert peer.mac_image(11, ("127.0.0.1", 1515), ("127.0.0.1", 4242)) == (image.decode() if expected else None)


def test_mac_only_accepts_recognized_bundle_locations(tmp_path, monkeypatch):
    image = tmp_path / "Applications/T3 Code.app/Contents/MacOS/T3 Code"
    image.parent.mkdir(parents=True)
    image.touch()
    outside = tmp_path / "T3 Code"
    outside.touch()
    monkeypatch.setattr(peer.sys, "platform", "darwin")
    monkeypatch.setattr(peer.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(peer.t3_adapter, "command", lambda: None)
    monkeypatch.setattr(peer, "protected_path", lambda _: True)
    assert peer.executable_allowed(str(image))
    assert not peer.executable_allowed(str(outside))
