import contextlib
import os
import sys
import time
from suite_support import WAIT_TIMEOUT, wait_until

import pytest

import terminal_wrapper as wrapper


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(tmp_path))
    events = []
    monkeypatch.setattr(wrapper, "_event", lambda *args: events.append(args))
    monkeypatch.setattr(wrapper, "_keyboard", lambda: contextlib.nullcontext(lambda: b""))
    return events


@pytest.mark.parametrize("code, expected", [(0, True), (9, False)])
def test_real_pty_one_shot(isolated, code, expected, capsysbinary):
    command = [sys.executable, "-c", "import os,sys; assert os.isatty(1); "
               f"print('Task finished.'); sys.exit({code})"]
    assert wrapper.run(command) == code
    output = capsysbinary.readouterr().out
    assert b"Task finished." in output
    assert len(isolated) == (2 if expected else 1), output
    session = isolated[0][0]
    if expected:
        assert isolated[-1] == (session, isolated[0][1], "Task finished.")
    assert not wrapper.deliver(session, "too late")[0]


def test_mailbox(isolated):
    session = "pty-" + "a" * 32
    with wrapper._mailbox(session) as db:
        assert wrapper.deliver(session, "日本語")[0]
        assert not wrapper.deliver(session, "second")[0]
        assert db.execute("select draft from mailbox").fetchone()[0] == "日本語"
        with db:
            db.execute("update mailbox set draft=null, heartbeat=0")
        assert not wrapper.deliver(session, "stale")[0]
    assert not wrapper.deliver(session, "ended")[0]


@pytest.mark.parametrize("text", ["", "   ", "enter\r", "go\nnow", "\x1b[2J", "abc\u202edef", "a"*4001])
def test_invalid_draft(isolated, text):
    with wrapper._mailbox("pty-" + "a"*32):
        assert not wrapper.deliver("pty-" + "a"*32, text)[0]
    assert not wrapper.deliver("../bad", "hello")[0]


def test_conservative_output():
    assert wrapper._last_line(b'\x1b]0;title\x07\x1b[32mOK\x1b[m\r\n') == "OK"
    for raw in (b'\x1b]52;clipboard\nsecret', b'stale\rrewrite', b'\x1b[?1049hTUI', b'\xff'):
        assert not wrapper._last_line(raw)


def test_draft_never_answers_raw_prompt(isolated, monkeypatch, tmp_path):
    ready, checked = tmp_path / "raw-ready", tmp_path / "finish-check"
    code = """import os,sys,time
from pathlib import Path
if os.name != 'nt':
    import tty
    tty.setraw(0)
Path(sys.argv[1]).touch()
deadline = time.monotonic() + int(sys.argv[3])
while not Path(sys.argv[2]).exists():
    if time.monotonic() >= deadline:
        sys.exit(43)
    time.sleep(.01)
if os.name == 'nt':
    import msvcrt
    sys.exit(42 if msvcrt.kbhit() else 0)
import select
sys.exit(42 if select.select([0], [], [], 0)[0] else 0)
"""
    def event(session, agent, text=""):
        if not text:
            wait_until(ready.exists)
            assert wrapper.deliver(session, "y")[0]

    attempted = False
    def key():
        nonlocal attempted
        if not attempted:
            attempted = True
            return wrapper.PASTE_KEY
        checked.touch()
        return b""

    monkeypatch.setattr(wrapper, "_event", event)
    monkeypatch.setattr(wrapper, "_keyboard", lambda: contextlib.nullcontext(key))
    assert wrapper.run([sys.executable, "-c", code, str(ready), str(checked), str(WAIT_TIMEOUT)]) == 0

def test_real_pty_keyboard_and_arguments(isolated, monkeypatch, capsysbinary):
    import queue

    keys = queue.Queue()
    keys.put(b"hi\r")
    def key():
        try:
            return keys.get_nowait()
        except queue.Empty:
            return b""
    monkeypatch.setattr(wrapper, "_keyboard", lambda: contextlib.nullcontext(key))
    code = (f"import os,sys,threading; t=threading.Timer({WAIT_TIMEOUT}, os._exit, args=(43,)); "
            "t.daemon=True; t.start(); assert sys.argv[1] == 'two words & %PATH%'; "
            "print('The reply was ' + input() + '.', flush=True)")
    assert wrapper.run([sys.executable, "-c", code, "two words & %PATH%"]) == 0
    assert b"The reply was hi." in capsysbinary.readouterr().out
    assert len(isolated) == 1


@pytest.mark.skipif(os.name == "nt", reason="Canonical line discipline is POSIX-only")
def test_operator_can_insert_then_submit(isolated, monkeypatch, tmp_path):
    ready, check, checked = (tmp_path / name for name in ("ready", "check", "checked"))
    sent = 0
    def key():
        nonlocal sent
        if sent == 0:
            sent += 1
            return wrapper.PASTE_KEY
        if sent == 1:
            check.touch()
            wait_until(checked.exists)
            sent += 1
            return b"\r"
        return b""
    def stage(session, agent, text=""):
        wait_until(ready.exists)
        assert wrapper.deliver(session, "hello")[0]
    monkeypatch.setattr(wrapper, "_keyboard", lambda: contextlib.nullcontext(key))
    monkeypatch.setattr(wrapper, "_event", stage)
    code = """
import select, sys, time
from pathlib import Path
Path(sys.argv[1]).touch()
deadline = time.monotonic() + int(sys.argv[4])
while not Path(sys.argv[2]).exists():
    assert time.monotonic() < deadline
    time.sleep(.01)
assert not select.select([0], [], [], 0)[0]
Path(sys.argv[3]).touch()
assert select.select([0], [], [], int(sys.argv[4]))[0]
assert input() == 'hello'
"""
    assert wrapper.run([sys.executable, "-c", code, str(ready), str(check),
                        str(checked), str(WAIT_TIMEOUT)]) == 0

def test_real_hook_registers_and_spools_offline(tmp_path, monkeypatch):
    import json

    for key in ("HOME", "USERPROFILE", "T3CODE_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setenv("HEARWIRE_DIR", str(tmp_path))
    for key in ("HEARWIRE_RELAY_HOST", "HEARWIRE_SUMMARIZER", "HEARWIRE_FROM_RELAY"):
        monkeypatch.delenv(key, raising=False)
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"hub_serve": True, "hub_directory": "test-spool",
                                  "device": "test", "local_speaker": False, "summary": "off"}))
    monkeypatch.setenv("HEARWIRE_CONFIG", str(config))
    session = "pty-" + "b"*32
    wrapper._event(session, "toy")
    wrapper._event(session, "toy", "Complete.")
    root = tmp_path / "test-spool"
    records = [json.loads(line) for line in (root / "sessions.jsonl").read_bytes().splitlines()]
    assert len(records) == 2
    assert all(r["thread"] == session and r["agent"] == "toy" and not r["t3"] for r in records)
    events = [json.loads(line) for line in (root / "events.jsonl").read_bytes().splitlines()]
    assert events[-1]["last_assistant_message"] == "Complete."
    config.write_text(json.dumps({"device": "test", "local_speaker": False, "summary": "off"}))
    # This fixture route enqueues a job without ever starting a speaker.
    monkeypatch.setenv("HEARWIRE_PHONE_LINE", "test-only")
    wrapper._event(session, "toy", "Done.")
    jobs = list((tmp_path / "spool").glob("*.json"))
    assert len(jobs) == 1
    job = json.loads(jobs[0].read_bytes())
    assert (job["source"], job["session"], job["text"]) == ("toy", session, "Done.")
