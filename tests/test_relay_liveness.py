"""Relay liveness (T0-2) and relayed dispatch (T0-3): watchdog, backoff, zero orphans, Control first."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

import desktop_control
from desktop_control import RELAY_BEAT, BeatWatchdog, _stale_seconds
from hook import remote_relay as relay

ROOT = Path(__file__).resolve().parents[1]
POSIX = os.name != "nt" and shutil.which("sh") and shutil.which("ps") and shutil.which("tail")


def wait_until(check, timeout=5.0, step=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(step)
    return check()


# ------------------------------------------------------------------ client watchdog

def test_watchdog_fires_once_when_beats_stop():
    fired = []
    dog = BeatWatchdog(fired.append, 0.3, grace_s=0, poll_s=0.02)
    with dog:
        for _ in range(10):          # beating keeps it quiet
            dog.beat()
            time.sleep(0.05)
        assert not fired
        assert wait_until(lambda: fired, 2)
        time.sleep(0.1)
    assert len(fired) == 1 and fired[0] > 0.3 and dog.fired and dog.beats == 10


def test_watchdog_allows_the_handshake_before_the_first_beat():
    fired = []
    with BeatWatchdog(fired.append, 0.2, grace_s=0.4, poll_s=0.02):
        time.sleep(0.3)
        assert not fired             # 0.3 s > stale, but still inside grace + stale
        assert wait_until(lambda: fired, 2)


def test_watchdog_stop_is_quiet():
    fired = []
    with BeatWatchdog(fired.append, 0.1, grace_s=0, poll_s=0.02):
        pass
    time.sleep(0.2)
    assert not fired


@pytest.mark.parametrize("raw, expected", [(None, 12.0), ("", 12.0), ("20", 20.0), (7.5, 7.5),
                                           ("1", 12.0), ("nan", 12.0), ("1e9", 12.0), ("x", 12.0)])
def test_stale_bound_is_validated(raw, expected):
    assert _stale_seconds(raw) == expected


def test_relay_stale_setting_overrides_the_default():
    assert relay.relay_stale_s({"relay_stale_s": 20}) == 20
    assert relay.relay_stale_s({"relay_stale_s": "bogus"}) == desktop_control.RELAY_STALE_S
    assert desktop_control.RELAY_STALE_S == 12.0 or "HEARWIRE_RELAY_STALE_S" in os.environ


def test_reconnect_backoff_starts_at_a_quarter_second_with_jitter():
    delay, backoff = relay.reconnect_delay(relay.RECONNECT_MAX_S, lived_s=3600)
    assert 0.25 <= delay <= 0.3125 and backoff == 0.5
    delays = []
    backoff = relay.RECONNECT_FIRST_S
    for _ in range(12):
        delay, backoff = relay.reconnect_delay(backoff, lived_s=1)
        delays.append(delay)
    assert delays[0] <= 0.3125 and delays[1] >= 0.5
    assert max(delays) <= relay.RECONNECT_MAX_S * 1.25 and backoff == relay.RECONNECT_MAX_S


def test_stderr_beats_feed_the_watchdog(monkeypatch):
    monkeypatch.setattr(relay.desktop_policy, "report_ticks", lambda *a, **k: None)
    beats = []
    p = SimpleNamespace(stderr=iter([RELAY_BEAT + "\n", "hearwire-policy-tick activity\n",
                                     desktop_control.RELAY_PLAYBACK + "\n", "noise\n"]))
    lines = list(relay.stderr_lines(p, [], lambda: beats.append(1)))
    assert len(lines) == 4 and len(beats) == 2


class HungSsh:
    """An SSH child whose stdout never ends and whose stderr never beats, until it is killed."""

    def __init__(self):
        self.killed = threading.Event()
        self.stdin = None

    @property
    def stdout(self):
        while not self.killed.wait(0.01):
            pass
        return iter(())

    @property
    def stderr(self):
        return self._stderr()

    def _stderr(self):
        self.killed.wait(5)
        return
        yield

    def kill(self):
        self.killed.set()

    def wait(self, timeout=None):
        return -9 if self.killed.is_set() else 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_half_dead_connection_is_killed_and_relay_once_returns(monkeypatch, tmp_path):
    ssh = HungSsh()
    logs = []
    monkeypatch.setattr(relay, "HOST", "test-hub")
    monkeypatch.setattr(relay, "log", logs.append)
    monkeypatch.setattr(relay.routing, "settings", dict(device_name="Desk"))
    monkeypatch.setattr(relay.subprocess, "run", lambda *a, **k: None)          # register
    monkeypatch.setattr(relay.subprocess, "Popen", lambda argv, **kw: ssh)
    monkeypatch.setattr(relay, "relay_stale_s", lambda settings=None: 0.2)
    monkeypatch.setattr(relay, "FIRST_BEAT_GRACE_S", 0)
    monkeypatch.setattr(relay, "relay_presence", lambda *a, **k: __import__("contextlib").nullcontext())
    started = time.monotonic()
    assert relay.relay_once() == -9
    assert ssh.killed.is_set() and time.monotonic() - started < 3
    assert any("no heartbeat" in line for line in logs)


# ------------------------------------------------------------------ Control before queued speech

def stop_line(text, **extra):
    event = dict(hook_event_name="Stop", session_id="s", last_assistant_message=text,
                 _origin="laptop", _spooled_at=time.time(), **extra)
    return f"{relay.ME} {json.dumps(event)}\n"


def skip_line():
    return f"{relay.ME} {json.dumps(dict(hook_event_name='Control', control='skip', _spooled_at=time.time()))}\n"


def test_remote_records_keep_voice_lines_with_their_event():
    from voices import HUB_VOICES_LINE

    voice = f"{HUB_VOICES_LINE} " + json.dumps({"default": "george"})
    records = list(relay.remote_records(iter([voice + "\n", stop_line("a"), voice + "\n", skip_line(), "\n"])))
    assert [(control, bool(v)) for control, v, _ in records] == [(False, True), (True, True)]


def test_skip_is_handled_while_a_speech_child_is_still_running(monkeypatch, tmp_path):
    skip = tmp_path / "skip"
    monkeypatch.setattr(relay, "SKIP", str(skip))
    monkeypatch.setenv("HEARWIRE_DIR", str(tmp_path))
    monkeypatch.setattr(relay, "log", lambda message: None)
    playing, release, spoken = threading.Event(), threading.Event(), []

    def speech_child(argv, *, input, **kw):
        spoken.append(json.loads(input)["last_assistant_message"])
        playing.set()
        assert release.wait(10)

    monkeypatch.setattr(relay.subprocess, "run", speech_child)
    feed = [stop_line("first"), stop_line("second")]
    gate = threading.Event()

    def stream():
        yield from feed
        assert playing.wait(5)
        yield skip_line()            # arrives while "first" is still speaking
        gate.set()

    counts, state = {}, {}
    lines = relay.playback_lines(relay.remote_records(stream()), threading.Event(), counts, state,
                                 priority=relay.priority_controls(counts, state))
    consumer = threading.Thread(target=relay.play_events, args=(lines, counts, state), daemon=True)
    consumer.start()
    try:
        assert gate.wait(5)
        assert wait_until(skip.exists, 5), "Skip waited behind the speech child"
        assert spoken == ["first"]
    finally:
        release.set()
        consumer.join(10)
    assert spoken == ["first", "second"]


def test_without_priority_controls_still_flow_in_order():
    out = []
    source = (item for item in [(False, None, "speech"), (True, None, "control")])
    with __import__("contextlib").closing(relay.playback_lines(source, threading.Event(), {}, {})) as lines:
        out.extend(lines)
    assert out == ["speech", "control"]


def test_stale_priority_control_is_counted_not_queued(monkeypatch):
    monkeypatch.setattr(relay, "log", lambda message: None)
    counts, state = {}, {}
    handle = relay.priority_controls(counts, state)
    old = json.dumps(dict(hook_event_name="Control", control="skip", _spooled_at=time.time() - 600))
    assert handle(f"{relay.ME} {old}") is True and counts == {"stale": 1}
    assert handle(stop_line("speech")) is False


# ------------------------------------------------------------------ in-process dispatch (T0-3)

class FakeSpeak:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail
        self._OUTCOME, self._LOCAL_JOBS, self._REPORT, self._DIRECT_HUB_VOICES = "x", 3, True, {"a": 1}
        self.read_event = self.original = lambda *a, **k: pytest.fail("stdin read")

    def main(self):
        from voices import HUB_VOICES_ENV
        self.calls.append((self.read_event(), os.environ.get("HEARWIRE_FROM_RELAY"),
                           os.environ.get(HUB_VOICES_ENV), self._OUTCOME, self._LOCAL_JOBS))
        if self.fail:
            raise RuntimeError("boom")


@pytest.fixture
def in_process(monkeypatch, tmp_path):
    fake = FakeSpeak()
    monkeypatch.setattr(relay, "_speak_module", lambda: fake)
    monkeypatch.setattr(relay.routing, "settings", dict(relay_in_process_dispatch=True))
    monkeypatch.setattr(relay, "log", lambda message: None)
    monkeypatch.delenv("HEARWIRE_FROM_RELAY", raising=False)
    return fake


def notification():
    return dict(hook_event_name="Notification", notification_type="idle_prompt", session_id="s")


def test_in_process_runs_speak_main_with_the_relay_environment(in_process):
    from voices import HUB_VOICES_ENV

    choice = '{"default":"george"}'
    assert relay._dispatch_in_process(relay.SPEAK, notification(), choice) is True
    [(event, from_relay, voices, outcome, jobs)] = in_process.calls
    assert event == notification() and from_relay == "1" and voices == choice
    assert outcome is None and jobs == 0
    assert "HEARWIRE_FROM_RELAY" not in os.environ and HUB_VOICES_ENV not in os.environ
    assert in_process.read_event is in_process.original


@pytest.mark.parametrize("case", ["flag-off", "codex", "event-v1", "message-display", "adaptive-stop"])
def test_in_process_declines_before_speaking(in_process, monkeypatch, case):
    script, event = relay.SPEAK, notification()
    if case == "flag-off":
        monkeypatch.setattr(relay.routing, "settings", {})
    elif case == "codex":
        script = relay.CODEX
    elif case == "event-v1":
        event = dict(version=1, text="hi")
    elif case == "message-display":
        event = dict(hook_event_name="MessageDisplay")
    elif case == "adaptive-stop":
        monkeypatch.setattr(relay.routing, "settings", dict(relay_in_process_dispatch=True, voice_shaper="adaptive"))
        event = dict(hook_event_name="Stop", last_assistant_message="Long reply.")
    assert relay._dispatch_in_process(script, event, None) is False
    assert not in_process.calls


def test_in_process_stop_with_a_shaped_script_stays_in_process(in_process, monkeypatch):
    monkeypatch.setattr(relay.routing, "settings", dict(relay_in_process_dispatch=True, voice_shaper="adaptive"))
    event = dict(hook_event_name="Stop", last_assistant_message="x", _spoken_script="Done.")
    assert relay._dispatch_in_process(relay.SPEAK, event, None) is True


def test_in_process_error_is_logged_once_and_not_retried(in_process, monkeypatch):
    in_process.fail = True
    children = []
    monkeypatch.setattr(relay.subprocess, "run", lambda *a, **k: children.append(a))
    monkeypatch.setattr(relay, "_REAL_SUBPROCESS_RUN", relay.subprocess.run)
    monkeypatch.setenv("HEARWIRE_DIR", str(Path(os.environ.get("TMPDIR", "/tmp"))))
    line = f"{relay.ME} " + json.dumps(dict(notification(), _spooled_at=time.time()))
    relay.play_events([line])
    assert len(in_process.calls) == 1 and children == []
    assert "HEARWIRE_FROM_RELAY" not in os.environ


def test_import_failure_falls_back_to_the_child(monkeypatch, tmp_path):
    def broken():
        raise ImportError("no speak")

    children = []
    monkeypatch.setattr(relay, "_speak_module", broken)
    monkeypatch.setattr(relay.routing, "settings", dict(relay_in_process_dispatch=True))
    monkeypatch.setattr(relay, "log", lambda message: None)
    monkeypatch.setattr(relay.subprocess, "run", lambda argv, **k: children.append(argv))
    monkeypatch.setattr(relay, "_REAL_SUBPROCESS_RUN", relay.subprocess.run)
    monkeypatch.setenv("HEARWIRE_DIR", str(tmp_path))
    relay.play_events([f"{relay.ME} " + json.dumps(dict(notification(), _spooled_at=time.time()))])
    assert len(children) == 1 and children[0][1] == relay.SPEAK


def test_flag_defaults_off():
    assert relay.in_process_dispatch_enabled({}) is False
    assert relay.in_process_dispatch_enabled({"relay_in_process_dispatch": "yes"}) is False
    assert relay.in_process_dispatch_enabled({"relay_in_process_dispatch": True}) is True


# ------------------------------------------------------------------ hub shell: zero orphans

def _chaos():
    spec = importlib.util.spec_from_file_location("relay_chaos", ROOT / "tools" / "perf" / "relay_chaos.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.skipif(not POSIX, reason="needs a POSIX sh, ps and tail")
@pytest.mark.parametrize("no_tail_pid", [False, True], ids=["gnu-tail-pid", "parent-check"])
@pytest.mark.parametrize("name", ["kill-client", "kill-shell", "kill-beat", "freeze-beat", "stall-sshd"])
def test_chaos_leaves_no_orphans_and_reconnects_fast(tmp_path, name, no_tail_pid):
    chaos = _chaos()
    scale = 0.2                                   # 1 s beats, 0.4 s dog rounds, 2.4 s stale bound
    result = chaos.scenario(name, str(tmp_path), shutil.which("sh"), scale, 12.0 * scale, no_tail_pid)
    assert result["orphans"] == 0 and result["orphan_tails"] == 0, result
    if name != "kill-client":
        assert result["detected_s"] is not None and result["detected_s"] <= 12.0 * scale + 0.5, result
        assert result["reconnect_s"] is not None and result["reconnect_s"] <= 1.0, result
        assert result["live_connections"] == 1, result
    assert result["ok"], result


def _shell_env(tmp_path, **extra):
    return dict(os.environ, HOME=str(tmp_path), **extra)


@pytest.mark.skipif(not POSIX, reason="needs a POSIX sh")
def test_finite_tail_exits_cleanly_and_releases_its_lease(tmp_path, monkeypatch):
    monkeypatch.setattr(relay.routing, "directory", (tmp_path / "hub").as_posix())
    spec = importlib.util.spec_from_file_location("relay_tail_liveness", ROOT / "hook" / "remote_relay.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    setup = 'tail() { [ "$*" = "-n 0 -F events.jsonl" ] && cat; }; '
    record = json.dumps(dict(hook_event_name="Stop", last_assistant_message="Done."))
    result = subprocess.run([shutil.which("sh"), "-c", setup + module.TAIL], input=(record + "\n").encode(),
                            capture_output=True, timeout=20, env=_shell_env(tmp_path))
    assert result.returncode == 0, result.stderr
    assert result.stdout.decode().splitlines() == ["unassigned " + record]
    assert set(result.stderr.splitlines()) <= {RELAY_BEAT.encode()}
    assert list((tmp_path / "hub" / relay._LIVE).iterdir()) == []


@pytest.mark.skipif(not POSIX, reason="needs a POSIX sh, ps and tail")
@pytest.mark.parametrize("posix", [False, True], ids=["gnu-tail-pid", "parent-check"])
def test_inbox_tail_exits_with_its_parent(tmp_path, monkeypatch, posix):
    monkeypatch.setattr(relay.routing, "directory", (tmp_path / "hub").as_posix())
    spec = importlib.util.spec_from_file_location("relay_inbox_liveness", ROOT / "hook" / "remote_relay.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    env = _shell_env(tmp_path, **({"POSIXLY_CORRECT": "1"} if posix else {}))
    # A stand-in sshd: starts the shell in its own session, reaps it, and dies without signalling it.
    holder = subprocess.Popen([sys.executable, "-c", (
        "import subprocess, sys, threading; "
        "p = subprocess.Popen([sys.argv[1], '-c', sys.argv[2]], stdout=subprocess.DEVNULL, start_new_session=True); "
        "print(p.pid, flush=True); threading.Thread(target=p.wait, daemon=True).start(); sys.stdin.read()"),
        shutil.which("sh"), module.INBOX_TAIL], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)
    leader = int(holder.stdout.readline())

    def members():
        out = subprocess.run(["ps", "-A", "-o", "pgid=,stat=,args="], capture_output=True, text=True).stdout
        return [line for line in out.splitlines()
                if line.split()[0] == str(leader) and not line.split()[1].startswith("Z")]

    try:
        # Wait for tail itself: the shell's own command line also contains the word.
        assert wait_until(lambda: any(line.split()[2:3] == ["tail"] for line in members()), 5)
        holder.kill()
        holder.wait()
        assert wait_until(lambda: not members(), 8), members()
    finally:
        try:
            os.killpg(leader, signal.SIGKILL)
        except OSError:
            pass
