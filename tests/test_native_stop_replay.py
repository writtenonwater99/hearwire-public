"""Native Stop hook replays and Hearwire's one-shot terminal fallback."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest


ROOT = Path(__file__).resolve().parents[1]
BASE = dict(hook_event_name="Stop", session_id="fixture-session", turn_id="fixture-turn",
            last_assistant_message="The lamp is blue.")


@pytest.fixture
def isolated(tmp_path):
    config = tmp_path / "config.json"
    config.write_text('{"summary":"off", "t3_watch":"off"}', encoding="utf-8")
    (tmp_path / "heartbeat").touch()
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path), HEARWIRE_DIR=str(tmp_path),
               HEARWIRE_CONFIG=str(config), HEARWIRE_RELAY_HOST="", T3CODE_HOME=str(tmp_path / "t3"))
    for key in ("T3CODE_THREAD_ID", "HEARWIRE_WRAPPED_SESSION", "HEARWIRE_FROM_RELAY", "HEARWIRE_PHONE_LINE",
                "HEARWIRE_DEFERRED", "HEARWIRE_SUMMARIZER"):
        env.pop(key, None)
    return env


def run_hook(env, payload, script="codex.py"):
    subprocess.run([sys.executable, "-B", str(ROOT / "hook" / script)], input=json.dumps(payload).encode(),
                   env=env, check=True, timeout=20)


def jobs(tmp_path):
    return [json.loads(p.read_bytes()) for p in (tmp_path / "spool").glob("*.json")]


@pytest.mark.parametrize("script", ["codex.py", "speak.py"])
def test_no_turn_id_preserves_repeated_answers(isolated, tmp_path, script):
    event = {key: value for key, value in BASE.items() if key != "turn_id"}
    for _ in range(2):
        run_hook(isolated, event, script)
    assert len(jobs(tmp_path)) == 2


def test_busy_mailbox_does_not_stall_native_hook(tmp_path, monkeypatch):
    import terminal_wrapper

    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path))
    session = "pty-" + "1" * 32
    with terminal_wrapper._mailbox(session) as mailbox:
        mailbox.execute("BEGIN EXCLUSIVE")
        start = time.monotonic()
        terminal_wrapper.mark_native_output(session, final=True)
        assert time.monotonic() - start < .5


def test_native_hook_marks_final_when_mailbox_lock_clears(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import terminal_wrapper

    monkeypatch.setattr(terminal_wrapper, "_path", lambda _: tmp_path / "terminal.db")
    session = "pty-" + "1" * 32
    with terminal_wrapper._mailbox(session) as mailbox:
        mailbox.execute("BEGIN EXCLUSIVE")
        waits = []

        def release_lock(seconds):
            assert not waits
            waits.append(seconds)
            mailbox.rollback()

        clock = SimpleNamespace(monotonic=lambda: sum(waits), sleep=release_lock)
        monkeypatch.setattr(terminal_wrapper, "time", clock)
        terminal_wrapper.mark_native_output(session, final=True)
        assert waits and 0 < waits[0] < terminal_wrapper.MARK_WAIT
        assert mailbox.execute("SELECT native_output FROM mailbox").fetchone() == (2,)


@pytest.mark.parametrize("script", ["codex.py", "speak.py"])
def test_native_hook_and_wrapped_child_queue_one_final(isolated, tmp_path, script):
    child = ("import json,subprocess,sys; "
             "subprocess.run([sys.executable,'-B',sys.argv[1]],input=sys.argv[2].encode(),check=True); "
             "print(json.loads(sys.argv[2])['last_assistant_message'])")
    result = subprocess.run([sys.executable, "-B", str(ROOT / "hearwire.py"), "run", sys.executable, "-c", child,
                             str(ROOT / "hook" / script), json.dumps(BASE)], env=isolated,
                            input=b"", capture_output=True, timeout=25)
    assert result.returncode == 0, result.stderr + result.stdout
    job, = jobs(tmp_path)
    assert job["session"] == BASE["session_id"]
    assert job["text"] == BASE["last_assistant_message"]


@pytest.mark.parametrize(("arrival", "expected", "elapsed"), [
    (.15, True, .15),
    (None, False, 1),
    (1.2, False, 1),
])
def test_async_final_window_uses_actual_mailbox_and_bounded_time(tmp_path, monkeypatch, arrival, expected, elapsed):
    from types import SimpleNamespace
    import terminal_wrapper
    from hook import speak

    session = "pty-" + "2" * 32
    monkeypatch.setenv("HEARWIRE_WRAPPED_SESSION", session)
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path))
    clock = 0.0

    def advance(seconds):
        nonlocal clock
        clock = round(clock + seconds, 3)
        if clock == arrival:
            # Same routine called by the real provider hook at the top of Stop.
            speak.mark_wrapped_provider(BASE)

    with terminal_wrapper._mailbox(session) as mailbox:
        speak.mark_wrapped_provider({"hook_event_name": "SessionStart"})
        monkeypatch.setattr(terminal_wrapper, "time",
                            SimpleNamespace(monotonic=lambda: clock, sleep=advance))
        assert terminal_wrapper._has_native_final(mailbox, "aliased-agent") is expected
        assert clock == elapsed
