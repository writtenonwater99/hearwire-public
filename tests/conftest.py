"""Keep the suite independent of the machine it runs on.

The checkout's config.local.json is the live machine's settings (a hub with no local speaker on a
server, a pinned device on a laptop). Tests must not inherit it, so point every module and every
subprocess the tests start at an empty settings file before anything imports routing or speaker."""
import json
import os
import shutil
import tempfile
from pathlib import Path

import pytest

_empty = os.path.join(tempfile.mkdtemp(prefix="hearwire-test-"), "config.local.json")
with open(_empty, "w", encoding="utf-8") as f:
    json.dump({}, f)
os.environ["HEARWIRE_CONFIG"] = _empty
os.environ["HEARWIRE_DISCOVERY_HOME"] = os.path.dirname(_empty)
os.environ["T3CODE_HOME"] = os.path.join(os.path.dirname(_empty), "t3")
for _key in ("HEARWIRE_RELAY_HOST", "HEARWIRE_RELAY_ME", "T3CODE_CLI_PATH"):
    os.environ.pop(_key, None)

# The hub now advertises installed language packs during state requests.
import language_packs

language_packs.ROOT = Path(_empty).parent / "packs"


@pytest.fixture(autouse=True)
def _private_backup_folder(tmp_path_factory, monkeypatch):
    # Settings snapshots go to ~/.hearwire/backups; keep each test's in its own folder.
    monkeypatch.setenv("HEARWIRE_BACKUP_DIR", str(tmp_path_factory.mktemp("backups")))


@pytest.fixture(autouse=True)
def _hide_live_t3_from_path(monkeypatch):
    which = shutil.which

    def test_which(cmd, *args, **kwargs):
        return None if cmd in ("t3", "t3.exe") else which(cmd, *args, **kwargs)

    monkeypatch.setattr(shutil, "which", test_which)


@pytest.fixture
def ssh_python(tmp_path, monkeypatch):
    """Give the simulated POSIX SSH host the interpreter running this suite."""
    import shlex
    import sys

    folder = tmp_path / 'ssh-bin'
    folder.mkdir()
    launcher = folder / 'python3'
    launcher.write_bytes(('#!/bin/sh\nexec ' + shlex.quote(Path(sys.executable).as_posix()) + ' "$@"\n').encode())
    launcher.chmod(0o700)
    monkeypatch.setenv('PATH', str(folder) + os.pathsep + os.environ['PATH'])


def pytest_addoption(parser):
    parser.addoption("--run-performance", action="store_true",
                     help="run timing-sensitive checks on an otherwise idle machine")


def pytest_configure(config):
    config.addinivalue_line("markers", "performance: opt-in test with a machine-speed threshold")


def pytest_collection_modifyitems(config, items):
    if not config.getoption("--run-performance"):
        skip = pytest.mark.skip(reason="requires --run-performance")
        for item in items:
            if item.get_closest_marker("performance"):
                item.add_marker(skip)


@pytest.fixture(scope="session")
def _windows_tk_root():
    if os.name != "nt":
        pytest.skip("Windows tray widgets require an interactive Windows desktop")

    import ctypes as c
    from ctypes import wintypes as w
    import tkinter as tk

    user = c.WinDLL("user32", use_last_error=True)
    user.OpenInputDesktop.argtypes = (w.DWORD, w.BOOL, w.DWORD)
    user.OpenInputDesktop.restype = w.HANDLE
    user.CloseDesktop.argtypes = (w.HANDLE,)
    user.CloseDesktop.restype = w.BOOL
    desktop = user.OpenInputDesktop(0, False, 1)  # DESKTOP_READOBJECTS
    if not desktop:
        pytest.skip(f"Windows tray fixtures need an accessible input desktop (WinError {c.get_last_error()})")
    user.CloseDesktop(desktop)

    # Reinitializing Tcl/Tk later in this process can fail while loading auto.tcl.
    root = tk.Tk()
    try:
        root.withdraw()
        root.update()
        yield root
    finally:
        root.destroy()


@pytest.fixture
def tk_root(_windows_tk_root):
    import gc

    root = _windows_tk_root
    try:
        yield root
    finally:
        for pending in root.tk.splitlist(root.tk.call("after", "info")):
            root.after_cancel(pending)
        for child in root.winfo_children():
            child.destroy()
        root.attributes("-alpha", 1.0)  # A flat backdrop fades the shared root; don't leak it.
        root.withdraw()
        root.update()
        # Tk images must finalize on their owning thread. Collect widget and
        # style cycles here before a later test's I/O thread triggers GC.
        gc.collect()
