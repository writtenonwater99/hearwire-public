"""Installer checks use disposable homes, checkouts, NTFS objects and service records."""
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
from xml.etree import ElementTree as ET

import pytest

from suite_support import WAIT_TIMEOUT


@pytest.mark.parametrize("elevated,owner,accepted", [
    (False, "LA", True), (True, "LA", True), (True, "BA", True),
    (False, "BA", False), (True, "SY", False), (True, "S-1-5-21-1-2-3-1001", False),
])
def test_windows_private_owner_policy(monkeypatch, tmp_path, elevated, owner, accepted):
    import windows_acl as acl

    monkeypatch.setattr(acl, "user_sid", lambda: "S-1-5-21-1-2-3-500")
    monkeypatch.setattr(acl, "_user_sddl", lambda: "LA")
    monkeypatch.setattr(acl, "_administrator_enabled", lambda: elevated)
    descriptor = f"O:{owner}D:P(A;;FA;;;LA)(A;;FA;;;SY)(A;;0x1f01ff;;;BA)"
    if accepted:
        assert acl.private(tmp_path / "file", descriptor, directory=False)
        for sid in ("AU", "BU", "WD", "AC", "S-1-5-21-1-2-3-1001"):
            assert not acl.private(tmp_path / "file", descriptor + f"(A;;FA;;;{sid})", directory=False)
    else:
        with pytest.raises(ValueError, match="Unexpected owner"):
            acl.private(tmp_path / "file", descriptor, directory=False)
    assert acl.private(tmp_path / "key", "O:LAD:P(A;;FA;;;LA)", directory=False, owner_only=True)
    assert acl.private(tmp_path / "key", "O:LAD:P(A;;FA;;;LA)", directory=False)
    with pytest.raises(ValueError, match="Unexpected owner"):
        acl.private(tmp_path / "key", "O:BAD:P(A;;FA;;;LA)", directory=False, owner_only=True)


@pytest.mark.parametrize("unsafe_dacl", [False, True])
def test_windows_repair_replaces_administrators_owner(tmp_path, monkeypatch, unsafe_dacl):
    from contextlib import nullcontext
    import windows_acl as acl

    path = tmp_path / "checkout"
    path.mkdir()
    sid = "S-1-5-21-1-2-3-500"
    owner_only_dacl = "(A;OICI;FA;;;LA)"
    current = "O:BAD:P" + owner_only_dacl + ("(A;OICI;FA;;;WD)" if unsafe_dacl else "")
    monkeypatch.setattr(acl, "user_sid", lambda: sid)
    monkeypatch.setattr(acl, "_user_sddl", lambda: "LA")
    monkeypatch.setattr(acl, "_administrator_enabled", lambda: True)
    monkeypatch.setattr(acl, "descriptor", lambda item: current)
    monkeypatch.setattr(acl, "private_descriptor", lambda item: nullcontext("explicit descriptor"))
    repairs = []

    def set_private(item, security, *, change_owner, change_dacl):
        nonlocal current
        repairs.append((item, security, change_owner, change_dacl))
        current = current.replace("O:BA", "O:LA", 1)
        if change_dacl:
            current = current.replace("(A;OICI;FA;;;WD)", "")

    monkeypatch.setattr(acl, "set_private", set_private)
    acl.harden_path(path)
    assert repairs == [(path, "explicit descriptor", True, unsafe_dacl)]

import install_user as install
import windows_acl


@pytest.mark.skipif(os.name != "nt", reason="NTFS")
def test_repair_existing_tree_and_new_children(tmp_path):
    root = tmp_path / "checkout"
    root.mkdir()
    child = root / "config.local.json"
    child.touch()
    windows_acl.harden_path(root)
    for path in (root, child):
        assert windows_acl.check_path(path)
    new = root / "new.log"
    new.touch()
    owner, _, entries = windows_acl.parse_descriptor(windows_acl.descriptor(new))
    assert owner in {windows_acl.user_sid(), windows_acl.ADMINISTRATORS}
    assert len(entries) == 3
    assert all(flags in {"", "ID"} for _, _, flags in entries)
    assert {(sid, rights) for sid, rights, _ in entries} == {(sid, "FA") for sid in (
        windows_acl.user_sid(), windows_acl.SYSTEM, windows_acl.ADMINISTRATORS)}
    assert windows_acl.check_path(new, inherited_ok=True)
    assert not windows_acl.check_path(new)


@pytest.mark.skipif(os.name != "nt", reason="NTFS")
def test_repair_leaves_shared_cache_file_alone(tmp_path):
    root = tmp_path / "checkout"
    root.mkdir()
    shared = tmp_path / "cached-wheel"
    shared.touch()
    os.link(shared, root / "wheel")
    before = windows_acl.descriptor(shared)
    with pytest.raises(ValueError, match="hard link"):
        windows_acl.harden_path(root)
    assert windows_acl.descriptor(shared) == before


def test_backups_private_and_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(install.time, "time_ns", lambda: 100)
    path = tmp_path / "settings.json"
    unrelated = tmp_path / "settings.json.hearwire-manual.bak"
    unrelated.touch()
    for value in range(6):
        path.write_text(str(value))
        install.backup_settings(path)
    retained = install.backups_for(path)[::-1]
    assert [p.read_text() for p in retained] == ["3", "4", "5"]
    assert list(tmp_path.glob("*.bak")) == [unrelated]
    folder = install.backup_location()
    assert all(p.parent == folder for p in retained)
    if os.name != "nt":
        assert folder.stat().st_mode & 0o777 == 0o700
    for p in retained:
        if os.name == "nt":
            assert windows_acl.check_path(p)
        else:
            assert p.stat().st_mode & 0o777 == 0o600


def test_an_existing_backup_override_folder_keeps_its_permissions(tmp_path, monkeypatch):
    # HEARWIRE_BACKUP_DIR=$HOME by mistake must not make the home folder private: Hearwire only
    # changes the hearwire-backups folder it creates inside the named folder.
    parent = tmp_path / "shared"
    parent.mkdir()
    hardened = []
    if os.name == "nt":
        import windows_acl

        harden = windows_acl.harden_path
        monkeypatch.setattr(windows_acl, "harden_path", lambda path: hardened.append(Path(path)) or harden(path))
    else:
        parent.chmod(0o755)
    monkeypatch.setenv("HEARWIRE_BACKUP_DIR", str(parent))
    path = tmp_path / "settings.json"
    path.write_text("1")
    backup = install.backup_settings(path)
    folder = install.backup_location()
    assert folder == install.paths.absolute(parent / "hearwire-backups") and backup.parent == folder
    assert sorted(p.name for p in parent.iterdir()) == ["hearwire-backups"]
    if os.name == "nt":
        assert install.paths.absolute(parent) not in hardened and folder in hardened
    else:
        assert parent.stat().st_mode & 0o777 == 0o755
        assert folder.stat().st_mode & 0o777 == 0o700


def test_default_backups_live_in_the_hearwire_state_folder(tmp_path, monkeypatch):
    monkeypatch.delenv("HEARWIRE_BACKUP_DIR")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert install.backup_location() == install.paths.absolute(tmp_path / ".hearwire" / "backups")


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_foreign_service_is_preserved(tmp_path, monkeypatch, platform):
    monkeypatch.setattr(install, "WINDOWS", False)
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(os, "getuid", lambda: 123, raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("service was changed"))
    foreign = ["/other/.venv/bin/python", "/other/speaker.py", "run"]
    if platform == "darwin":
        path = tmp_path / "Library/LaunchAgents/hearwire-speaker.plist"
        original = plistlib.dumps(dict(ProgramArguments=foreign))
    else:
        path = tmp_path / ".config/systemd/user/hearwire-speaker.service"
        original = ("ExecStart=" + " ".join(map(json.dumps, foreign))).encode()
    path.parent.mkdir(parents=True)
    path.write_bytes(original)
    install.services("speaker", "speaker.py", True)
    with pytest.raises(install.Problem, match="another installation"):
        install.services("speaker", "speaker.py", False)
    assert path.read_bytes() == original


@pytest.mark.parametrize("owned", [False, True])
def test_windows_bgfx_only_restores_owned_task(tmp_path, monkeypatch, owned):
    monkeypatch.setattr(install, "WINDOWS", True)
    monkeypatch.setattr(install, "ROOT", tmp_path)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    owner = tmp_path if owned else tmp_path / "another"
    root = ET.fromstring("<Task><Actions><Exec/></Actions></Task>")
    exe = root.find(".//Exec")
    ET.SubElement(exe, "Command").text = str(owner / ".venv/Scripts/python.exe")
    ET.SubElement(exe, "Arguments").text = subprocess.list2cmdline([str(owner / "bgfx.py"), "run"])
    calls = []

    def run(argv, **kwargs):
        calls.append(tuple(argv))
        return subprocess.CompletedProcess(argv, 0, stdout=ET.tostring(root))

    monkeypatch.setattr(subprocess, "run", run)
    install.services("background fx", "bgfx.py", True)
    assert calls[0][:2] == ("schtasks", "/Query")
    if owned:
        assert calls[1][-1] == "off"
        assert calls[-1][1] == "/Delete"
    else:
        assert len(calls) == 1


@pytest.mark.skipif(os.name != "nt", reason="PowerShell")
def test_powershell_dry_run_never_executes_guest():
    shell = shutil.which("powershell")
    script = """function global:wsl.exe {
        if ("$args" -ne "--list --verbose") { throw "unexpected guest invocation $args" }
        $global:LASTEXITCODE = 0
    }
    & ./install.ps1 --hub-serve --dry-run"""
    result = subprocess.run([shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script], cwd=install.ROOT,
                            text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    assert "no distro started" in result.stdout


@pytest.mark.skipif(os.name != "nt", reason="PowerShell")
def test_windows_uninstall_without_venv_uses_system_python(tmp_path):
    shutil.copy(install.ROOT / "install.ps1", tmp_path)
    shutil.copy(install.ROOT / "core" / "install-paths.ps1", tmp_path)
    script = """function global:py.exe {
        if ("$args" -ne "-3 -B core/install_user.py --uninstall") { throw "unexpected $args" }
        Write-Output "system python cleanup"
        $global:LASTEXITCODE = 0
    }
    & ./install.ps1 --uninstall"""
    result = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
                            cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "system python cleanup" in result.stdout


@pytest.mark.skipif(os.name != "nt", reason="PowerShell")
def test_windows_uninstall_finds_managed_python_offline(tmp_path):
    shutil.copy(install.ROOT / "install.ps1", tmp_path)
    shutil.copy(install.ROOT / "core" / "install-paths.ps1", tmp_path)
    script = """function global:Get-Command {
        param($Name, $ErrorAction)
        if ($Name -eq 'uv') { return $true }
    }
    function global:uv {
        if ("$args" -ne "python find --offline --system 3.12") { throw "unexpected $args" }
        Write-Output "managed-python"
        $global:LASTEXITCODE = 0
    }
    function global:managed-python {
        if ("$args" -ne "-B core/install_user.py --uninstall") { throw "unexpected $args" }
        Write-Output "managed python cleanup"
        $global:LASTEXITCODE = 0
    }
    & ./install.ps1 --uninstall"""
    result = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
                            cwd=tmp_path, capture_output=True, text=True, timeout=WAIT_TIMEOUT)
    assert result.returncode == 0, result.stderr
    assert "managed python cleanup" in result.stdout


@pytest.mark.parametrize("name,code,expected", [("Speakers", 0, 0), ("CABLE Input", 0, 1), ("", 1, 1)])
def test_bgfx_without_audio_packages_verifies_default(tmp_path, monkeypatch, name, code, expected):
    import bgfx
    from types import SimpleNamespace

    clock = iter((0, 0, 7))
    monkeypatch.setattr(bgfx, "STOP", str(tmp_path / "bgfx-stop"))
    monkeypatch.setattr(bgfx, "time", SimpleNamespace(time=lambda: next(clock, 7)))
    monkeypatch.setattr(sys, "argv", ["bgfx.py", "off"])

    def missing():
        raise ModuleNotFoundError("pycaw")

    monkeypatch.setattr(bgfx, "Endpoints", missing)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], code, stdout=name))
    assert bgfx.main() == expected


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_two_checkouts_keep_shared_instructions_and_foreign_hook(tmp_path, monkeypatch, agent):
    home = tmp_path / "home"
    directory = home / ("." + agent)
    directory.mkdir(parents=True)
    settings_name, script, _ = install.AGENTS[agent]
    monkeypatch.setattr(shutil, "which", lambda name: None)
    for name in ("first checkout", "second checkout"):
        monkeypatch.setattr(install, "ROOT", tmp_path / name)
        assert install.wire(home) == []
    assert install.wire(home, uninstall=True) == []
    settings = json.loads((directory / settings_name).read_bytes())
    entries = [entry for group in settings["hooks"]["Stop"] for entry in group["hooks"]]
    monkeypatch.setattr(install, "ROOT", tmp_path / "first checkout")
    assert len(entries) == 1 and install._ours(entries[0], script)
    assert install.INSTRUCTION in (directory / install.AGENT_NOTES[agent]).read_text()
