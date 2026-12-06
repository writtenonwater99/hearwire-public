"""Exercise the real Windows detach path under a kill-on-close job."""

import ctypes as c
from ctypes import wintypes as w
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from suite_support import WAIT_TIMEOUT, wait_until


class BasicLimits(c.Structure):
    _fields_ = [("process_time", c.c_longlong), ("job_time", c.c_longlong), ("flags", w.DWORD),
                ("min_working_set", c.c_size_t), ("max_working_set", c.c_size_t), ("active_limit", w.DWORD),
                ("affinity", c.c_size_t), ("priority", w.DWORD), ("scheduling_class", w.DWORD)]


class ExtendedLimits(c.Structure):
    _fields_ = [("basic", BasicLimits), ("io", c.c_ulonglong * 6),
                ("process_limit", c.c_size_t), ("job_limit", c.c_size_t),
                ("peak_process", c.c_size_t), ("peak_job", c.c_size_t)]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows job objects")
@pytest.mark.parametrize("breakaway", [False, True])
def test_permission_hook_survives_job_close_or_spools_immediately(tmp_path, breakaway):
    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = (c.c_void_p, w.LPCWSTR)
    kernel.CreateJobObjectW.restype = w.HANDLE
    kernel.SetInformationJobObject.argtypes = (w.HANDLE, c.c_int, c.c_void_p, w.DWORD)
    kernel.SetInformationJobObject.restype = w.BOOL
    kernel.AssignProcessToJobObject.argtypes = (w.HANDLE, w.HANDLE)
    kernel.AssignProcessToJobObject.restype = w.BOOL
    kernel.CloseHandle.argtypes = (w.HANDLE,)
    job = kernel.CreateJobObjectW(None, None)
    assert job, c.WinError(c.get_last_error())
    limits = ExtendedLimits()
    limits.basic.flags = 0x2000 | (0x800 if breakaway else 0)  # KILL_ON_JOB_CLOSE, BREAKAWAY_OK
    assert kernel.SetInformationJobObject(job, 9, c.byref(limits), c.sizeof(limits)), c.WinError(c.get_last_error())
    config = tmp_path / "config.json"
    config.write_text('{"child_permission_grace_s": 3}', encoding="ascii")
    env = dict(os.environ, USERPROFILE=str(tmp_path), HEARWIRE_CONFIG=str(config), HEARWIRE_DIR=str(tmp_path),
               T3CODE_HOME=str(tmp_path / "t3"), HEARWIRE_PHONE_LINE="fixture", HEARWIRE_RELAY_HOST="")
    for key in ("T3CODE_THREAD_ID", "HEARWIRE_FROM_RELAY", "HEARWIRE_DEFERRED"):
        env.pop(key, None)
    payload = dict(hook_event_name="PermissionRequest", session_id="session", agent_id="child", cwd="fixture/project")
    # Keep the hook behind a stdin barrier until this process has assigned it.
    start = ("import runpy, sys; sys.stdin.buffer.readline(); "
             "sys.argv.pop(0); runpy.run_path(sys.argv[0], run_name='__main__')")
    hook = (Path(__file__).resolve().parents[1] / "hook" / "speak.py")
    spool = tmp_path / "spool"
    files = lambda: list(spool.glob("*.json"))
    try:
        # Assign the real interpreter. A venv's launcher can start Python before
        # this process has a chance to assign the launcher's handle.
        with subprocess.Popen([sys._base_executable, "-c", start, str(hook)], env=env,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
            if not kernel.AssignProcessToJobObject(job, int(process._handle)):
                process.kill()
                raise c.WinError(c.get_last_error())
            out, err = process.communicate(input=b"start\n" + json.dumps(payload).encode("ascii"),
                                           timeout=WAIT_TIMEOUT)
            assert (process.returncode, out, err) == (0, b"", b"")
        registry = tmp_path / ".hearwire" / "tts-state" / "permission-speech" / "checkers.json"
        if breakaway:
            assert len(json.loads(registry.read_text(encoding="ascii"))) == 1
            assert not files()
        else:
            assert not registry.exists()
            assert len(files()) == 1
    finally:
        kernel.CloseHandle(job)

    [path] = wait_until(files)
    text = json.loads(path.read_text(encoding="utf-8"))["text"]
    assert text == ("Claude is still waiting for permission in project." if breakaway else "Claude needs permission.")
