"""Tests for remote relay decisions and the legacy shell command, without SSH.

    python -m pytest hook/test_relay.py -q
"""
import importlib.util
import json
import os
from pathlib import Path
from shlex import quote
import shutil
import subprocess
import sys

import pytest

HOOK_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hook")


@pytest.fixture
def rl(tmp_path, monkeypatch):
    monkeypatch.delenv("HEARWIRE_MODE", raising=False)
    monkeypatch.syspath_prepend(HOOK_DIR)
    monkeypatch.setattr(__import__("routing"), "device", "laptop")
    monkeypatch.setattr(__import__("routing"), "directory", tmp_path.as_posix())
    spec = importlib.util.spec_from_file_location("relay_under_test", os.path.join(HOOK_DIR, "remote_relay.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    monkeypatch.setattr(m, "LOG", str(tmp_path / "relay.log"))
    return m


NOW = 1_800_000_000.0


def line(owner="laptop", age=1, **d):
    d.setdefault("hook_event_name", "Stop")
    return owner + " " + json.dumps(dict(d, _spooled_at=NOW - age))


def test_stop_line_goes_to_speak_without_spool_stamp(rl):
    script, d = rl.decide(line(session_id="s"), NOW)
    assert script == rl.SPEAK and "_spooled_at" not in d and d["session_id"] == "s"


def test_codex_line_goes_to_codex(rl):
    script, d = rl.decide(line(_source="codex"), NOW)
    assert script == rl.CODEX and "_source" not in d


@pytest.mark.parametrize("raw,reason", [
    (line(owner="mac"), "owner"),
    ("laptop {not json", "bad"),
    ("laptop [1, 2]", "bad"),
    (line(age=91), "stale"),
    (line(hook_event_name="MessageDisplay"), "display"),
    # a queue writer must not reach this machine's prompt commands (mute, rename)
    (line(hook_event_name="UserPromptSubmit", prompt="voice off", session_id="s"), "event"),
    (line(hook_event_name=None), "event"),
])
def test_drops(rl, raw, reason):
    assert rl.decide(raw, NOW) == (None, reason)


def test_message_display_kept_in_stream_mode(rl):
    script, d = rl.decide(line(hook_event_name="MessageDisplay"), NOW, mode="stream")
    assert script == rl.SPEAK


def test_counters_logged_at_most_once_a_minute_and_only_on_change(rl):
    counts, state = {}, {}
    rl.count_drop(counts, "display", state, NOW)
    rl.count_drop(counts, "display", state, NOW + 10)       # within the minute: not logged
    rl.count_drop(counts, "stale", state, NOW + 61)
    logged = open(rl.LOG, encoding="utf-8").read().splitlines()
    assert [l.split(" ", 2)[2] for l in logged] == ["dropped display=1", "dropped display=2 stale=1"]


def test_inbox_delivers_only_this_machines_messages_once(rl, monkeypatch):
    import io
    import time
    import types
    mine = dict(id="a" * 32, at=time.time(), to="laptop", thread="t-1", t3=True, text="hi", target="x")
    theirs = dict(mine, id="b" * 32, to="mac")
    feed = "".join(json.dumps(r) + "\n" for r in (mine, theirs, mine)) + "not json\n"

    class Tail:
        stdout = io.StringIO(feed)
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def wait(self): return 0
    monkeypatch.setattr(rl.subprocess, "Popen", lambda *a, **k: Tail())
    delivered, reports = [], []
    monkeypatch.setattr(rl.talkback, "deliver",
                        lambda record: delivered.append(record["id"]) or rl.talkback.DeliveryResult("delivered"))
    monkeypatch.setattr(rl.subprocess, "run", lambda argv, **k: reports.append(argv[-1]) or types.SimpleNamespace(returncode=0))
    assert rl.inbox_once(rl.deque(maxlen=10)) == 0
    assert delivered == ["a" * 32]
    assert len(reports) == 1 and "result" in reports[0] and "delivered" in reports[0]


def test_only_one_relay_runs(rl, tmp_path):
    first = rl.single_instance(str(tmp_path / "relay.lock"))
    assert first is not None
    assert rl.single_instance(str(tmp_path / "relay.lock")) is None
    first.close()
    assert rl.single_instance(str(tmp_path / "relay.lock")) is not None


def test_inbox_thread_reads_go_back_on_stdin(rl, monkeypatch):
    import io
    import time
    import types
    read = dict(id="e" * 32, at=time.time(), to="laptop", thread="t-1", t3=True, kind="read", limit=5)

    class Tail:
        stdout = io.StringIO(json.dumps(read) + "\n")
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def wait(self): return 0
    monkeypatch.setattr(rl.subprocess, "Popen", lambda *a, **k: Tail())
    monkeypatch.setattr(rl.talkback, "read_thread", lambda record: (True, {"messages": [{"role": "user", "text": "x" * 200000}]}))
    sent = []
    monkeypatch.setattr(rl.subprocess, "run", lambda argv, input=None, **k: sent.append((argv[-1], input)) or types.SimpleNamespace(returncode=0))
    rl.inbox_once(rl.deque(maxlen=10))
    command, body = sent[0]
    assert command.endswith(f"replies/{'e' * 32}.json") and json.loads(body)["status"] == "ok"


def test_controls_reach_every_machine_and_write_the_hold_file(rl, tmp_path, monkeypatch):
    import time
    monkeypatch.setattr(rl, "HOLD", str(tmp_path / "hold"))
    monkeypatch.setattr(rl, "SKIP", str(tmp_path / "skip"))
    now = time.time()
    on = dict(hook_event_name="Control", control="hold", on=True, ttl=65, _spooled_at=now)
    script, d = rl.decide("mac " + json.dumps(on), now)            # owner is another machine
    assert script == "control"
    rl.control(d, now)
    held = json.loads((tmp_path / "hold").read_text())
    assert held["on"] is True and 64 < held["until"] - now <= 65
    off = dict(on, on=False, skip="t-1")
    rl.control(off, now)
    assert json.loads((tmp_path / "hold").read_text()) == dict(on=False, until=now + 65, skip="t-1")
    skip = dict(hook_event_name="Control", control="skip", _spooled_at=now)
    assert rl.decide("mac " + json.dumps(skip), now + 31) == (None, "stale")
    assert rl.decide("mac " + json.dumps(skip), now - 31) == (None, "stale")
    assert not (tmp_path / "skip").exists()
    assert rl.decide("mac " + json.dumps(skip), now + 2.5) == ("control", skip)
    rl.control(skip, now + 2.5)
    assert json.loads((tmp_path / "skip").read_text()) == [now + 2.5, now + 2.5]
    assert rl.decide("mac " + json.dumps(dict(on, _spooled_at=now - 120)), now) == (None, "stale")


def test_addressed_skip_follows_its_recipient_after_speaker_switch(rl):
    now = 100.0
    skip = dict(hook_event_name="Control", control="skip", to="old-speaker", _spooled_at=now)
    wire = "new-speaker " + json.dumps(skip)
    assert rl.decide(wire, now, me="old-speaker") == ("control", skip)
    assert rl.decide(wire, now, me="new-speaker") == (None, "owner")

    scoped = dict(skip, control="skip-line", line="a" * 32)
    wire = "new-speaker " + json.dumps(scoped)
    assert rl.decide(wire, now, me="old-speaker", local=True) == ("control", scoped)
    assert rl.decide(wire, now, me="old-speaker") == (None, "owner")
    assert rl.decide(wire, now, me="new-speaker", local=True) == (None, "owner")
    del scoped["to"]
    assert rl.decide("new-speaker " + json.dumps(scoped), now, me="new-speaker", local=True) == (None, "bad")


@pytest.mark.parametrize("age,exit_code", [(1.75, 0), (2, 1)])
def test_legacy_tail_checks_expiry_on_the_hub(rl, monkeypatch, age, exit_code):
    import io
    import time

    monkeypatch.setattr(time, "time", lambda: 100)
    event = dict(hook_event_name="Control", control="skip", _spooled_at=100 - age)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    with pytest.raises(SystemExit) as result:
        exec(rl.LEGACY_SKIP_CHECK, {})
    assert result.value.code == exit_code


@pytest.mark.parametrize("shell_name", ["dash", "bash"])
def test_legacy_tail_preserves_records_and_runs_the_check_only_for_markers(rl, tmp_path, shell_name):
    if os.name == "nt":
        # Use Git for Windows shells. The WindowsApps bash alias can start WSL.
        shell = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Git/usr/bin" / f"{shell_name}.exe"
        if not shell.is_file():
            pytest.skip(f"Git for Windows {shell_name} is unavailable")
    else:
        shell = shutil.which(shell_name)
        if not shell:
            pytest.skip(f"{shell_name} is unavailable")

    def record(**fields):
        return json.dumps(fields, ensure_ascii=False).encode("utf-8")

    fresh = record(hook_event_name="Control", control="skip", _spooled_at=99)
    stale = b'{"hook_event_name":"Control","control":"skip","_spooled_at":98}'
    malformed = b'{ invalid "control": "skip" $(touch SHOULD_NOT_RUN)'
    rows = [
        record(hook_event_name="Stop", last_assistant_message="Ready."),
        record(hook_event_name="Control", control="mute", on=True),
        record(hook_event_name="Control", control="hold", on=True),
        record(hook_event_name="Control", control="hold", on=False, skip="thread"),
        fresh,
        stale,
        record(hook_event_name="Stop", last_assistant_message='Bella said "control": "skip". $(touch SHOULD_NOT_RUN)'),
        record(hook_event_name="Stop", metadata={"control": "skip"}),
        b"  not JSON \\ %s  ",
        malformed,
        record(hook_event_name="Stop", last_assistant_message="x" * 200_000 + "café"),
    ]
    (tmp_path / "speaker").write_bytes(b"laptop\n")
    trace = tmp_path / "checks.log"
    # The real tail command still runs its full pipeline. A finite tail feeds records
    # on stdin, and the Python shim records the exact -c argument before executing it.
    setup = 'tail() { [ "$*" = "-n 0 -F events.jsonl" ] && cat; }; sleep() { exec sleep "$@"; }; '
    python = quote(Path(sys.executable).as_posix())
    clock = quote("import sys, time; time.time = lambda: 100; exec(sys.argv[1])")
    trace_arg = f'printf "%s\\n" "$2" >> {quote(trace.as_posix())}; '
    env = dict(os.environ, HOME=tmp_path.as_posix())
    if os.name == "nt":
        env["PATH"] = str(shell.parent) + os.pathsep + env["PATH"]

    for mode, interpreter in (
        ("normal", f'python3() {{ {trace_arg}{python} -c {clock} "$2"; }}; '),
        ("missing", "command() { return 1; }; "),
        ("failed", f'python3() {{ {trace_arg}printf "check failed\\n" >&2; return 2; }}; '),
    ):
        trace.unlink(missing_ok=True)
        result = subprocess.run([shell, "-c", setup + interpreter + rl.TAIL],
                                input=b"\n".join(rows) + b"\n", capture_output=True, timeout=20, env=env)
        assert result.returncode == 0, (mode, result.stderr)
        expected = [row for row in rows if mode != "normal" or row != stale]
        assert result.stdout == b"".join(b"laptop " + row + b"\n" for row in expected), mode
        assert set(result.stderr.splitlines()) <= {rl.RELAY_BEAT.encode()}, (mode, result.stderr)
        recorded = trace.read_bytes().splitlines() if trace.exists() else []
        assert recorded == [rl.LEGACY_SKIP_CHECK.encode()] * (0 if mode == "missing" else 4), mode
        assert not (tmp_path / "SHOULD_NOT_RUN").exists()

    # A real Python traceback uses exit 2 and was suppressed by the pipeline above.
    error = subprocess.run([sys.executable, "-c", rl.LEGACY_SKIP_CHECK], input=malformed + b"\n",
                           capture_output=True, timeout=10)
    assert error.returncode == 2 and b"Traceback" in error.stderr
