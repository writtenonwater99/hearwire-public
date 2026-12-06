"""The single-instance guard: a refused attempt must not keep the other instance's mutex alive."""
import ctypes
import importlib.util
import os
import sys

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(name):
    spec = importlib.util.spec_from_file_location(name + "_under_test", os.path.join(HERE, name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.skipif(sys.platform != "win32", reason="Windows named mutex")
@pytest.mark.parametrize("name", ["speaker", "listener"])
def test_a_refused_start_does_not_keep_the_name_alive(name, monkeypatch):
    """2026-11-13: `start` right after `stop` met the old instance still exiting, was refused once,
    and then could never get the mutex, because its own leftover handle kept the name in existence."""
    mod = _load(name)
    monkeypatch.setattr(mod, "MUTEX_NAME", "Local\\HearwireTest-%s-%d" % (name, os.getpid()))
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    first = mod._single_instance()
    assert first not in (None, True)                 # the "old instance" owns the name
    assert mod._single_instance() is None            # a starting instance is refused...
    assert mod._single_instance() is None            # ...again and again while the old one lives
    k32.CloseHandle(first)                           # the old instance is gone
    second = mod._single_instance()
    assert second not in (None, True)                # and now the name is free
    k32.CloseHandle(second)
