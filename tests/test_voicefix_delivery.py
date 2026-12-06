"""A reply the hub did not take is spoken here or recorded, never dropped without a trace.

Every SSH and relay call ends in a fake; nothing here reaches a network, a speaker or a device."""
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import types

import pytest

import relay_client
import talkback

HOOK_DIR = Path(__file__).resolve().parents[1] / "hook"
REFUSED = "upgrade or reconnect the selected desktop relay"
CONSUMER = "upgrade or start the hub reply consumer"
REPLY = "The build is green and the tests pass."


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def sp(tmp_path, monkeypatch):
    """A fresh speak module with every path under tmp_path and a hub at "example"."""
    monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)
    monkeypatch.delenv("HEARWIRE_FROM_RELAY", raising=False)
    monkeypatch.delenv("HEARWIRE_REPORT_OUTCOME", raising=False)
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path / "t3"))
    module = _load("speak_voicefix", HOOK_DIR / "speak.py")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    for attr, sub in (("SPOOL", "spool"), ("STATE", "state"), ("LOG", "hook.log"), ("OFF", "tts-off"),
                      ("MUTE_DIR", "mute"), ("NAMES_DIR", "names"), ("HEARTBEAT", "heartbeat")):
        monkeypatch.setattr(module, attr, str(tmp_path / sub))
    monkeypatch.setattr(module, "_ensure_speaker", lambda: None)
    monkeypatch.setattr(module.routing, "directory", str(tmp_path / "hub"))
    monkeypatch.setattr(module.routing, "host", "example")
    monkeypatch.setattr(module.quiet, "LISTEN_DIR", str(tmp_path / "listen"))
    monkeypatch.setattr(module.routing, "settings", {})
    monkeypatch.setattr(module, "FORWARD_HOST", "example")
    monkeypatch.setattr(module, "FORWARD_ME", "laptop")
    monkeypatch.setattr(module.subprocess, "Popen", lambda *a, **k: types.SimpleNamespace(pid=os.getpid()))
    monkeypatch.setenv(module.DEFER_ENV, "1")       # the hub round trip runs inline, as in the deferred child
    monkeypatch.setattr(sys, "argv", ["speak.py"])
    return module


def stop(text=REPLY, **extra):
    return dict(dict(hook_event_name="Stop", session_id="sess-1", last_assistant_message=text), **extra)


def answer(monkeypatch, sp, rc, stdout="", stderr=""):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, rc, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(sp.subprocess, "run", run)
    return calls


def jobs(sp):
    if not os.path.isdir(sp.SPOOL):
        return []
    return [json.loads(Path(sp.SPOOL, name).read_text(encoding="utf-8"))
            for name in sorted(os.listdir(sp.SPOOL)) if name.endswith(".json")]


def ledger(sp):
    path = Path(sp.STATE) / "undelivered.jsonl"
    if not path.exists():
        return []
    raw = path.read_text(encoding="utf-8")
    assert REPLY not in raw and "green" not in raw      # never any reply text
    return [json.loads(line) for line in raw.splitlines()]


def hook_log(sp):
    try:
        return Path(sp.LOG).read_text(encoding="utf-8")
    except OSError:
        return ""


def run_hook(sp, monkeypatch, event, module=None):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    (module or sp).main()


# ------------------------------------------------------------------ rc 4: refused before the append

@pytest.mark.parametrize("refusal, reason", [(REFUSED, "relay-outdated"), (CONSUMER, "hub-consumer-down"),
                                             ("invalid spool speaker", "hub-incompatible")])
def test_refused_reply_plays_here_after_a_notice(sp, monkeypatch, refusal, reason):
    answer(monkeypatch, sp, 4, refusal, "hearwire-state 0 0 0\n")
    run_hook(sp, monkeypatch, stop())
    notice, reply = jobs(sp)
    assert notice["text"] == sp.NOTICES[reason] and notice["language"] == "en" and "session" not in notice
    assert reply["text"] == REPLY and reply["session"] == "sess-1" and "reply_line" not in reply
    [row] = ledger(sp)
    assert {k: row[k] for k in ("event", "source", "reason", "action", "to")} == dict(
        event="Stop", source="claude", reason=reason, action="local", to=None)
    assert isinstance(row["at"], float)
    assert f"forward: Stop not admitted ({reason}); speaking locally" in hook_log(sp)


def test_notice_is_spoken_once_per_ten_minutes_per_reason(sp, monkeypatch):
    answer(monkeypatch, sp, 4, REFUSED, "hearwire-state 0 0 0\n")
    for _ in range(3):
        assert sp.forward_if_owned_elsewhere(stop()) is False
    answer(monkeypatch, sp, 4, CONSUMER, "hearwire-state 0 0 0\n")
    assert sp.forward_if_owned_elsewhere(stop()) is False
    assert [job["text"] for job in jobs(sp)] == [sp.NOTICES["relay-outdated"], sp.NOTICES["hub-consumer-down"]]
    marker = Path(sp.STATE) / "notice-relay-outdated"
    old = time.time() - sp.NOTICE_EVERY_S - 1
    os.utime(marker, (old, old))
    answer(monkeypatch, sp, 4, REFUSED, "hearwire-state 0 0 0\n")
    assert sp.forward_if_owned_elsewhere(stop()) is False
    assert [job["text"] for job in jobs(sp)][-1] == sp.NOTICES["relay-outdated"]
    assert len(jobs(sp)) == 3 and len(ledger(sp)) == 5


def test_no_notice_for_a_reply_with_nothing_to_say(sp, monkeypatch):
    answer(monkeypatch, sp, 4, REFUSED, "hearwire-state 0 0 0\n")
    assert sp.forward_if_owned_elsewhere(stop("```\ncode only\n```")) is False
    assert jobs(sp) == []


@pytest.mark.parametrize("settings, stderr, refusal", [
    ({"offline_speech": "never"}, "hearwire-state 0 0 0\n", REFUSED),
    ({}, "hearwire-state 1 0 -\n", CONSUMER),       # the hub itself is muted
    ({}, "hearwire-state 0 1 -\n", CONSUMER),       # a speech policy decides
])
def test_refused_reply_stays_silent_when_rules_say_so(sp, monkeypatch, settings, stderr, refusal):
    monkeypatch.setattr(sp.routing, "settings", settings)
    answer(monkeypatch, sp, 4, refusal, stderr)
    assert sp.forward_if_owned_elsewhere(stop()) is True
    assert jobs(sp) == []
    [row] = ledger(sp)
    assert row["action"] == "silent" and row["reason"] in ("relay-outdated", "hub-consumer-down")


def test_refused_reply_on_a_source_only_machine_is_recorded_as_silent(sp, monkeypatch):
    # The caller still gets False, so "hearwire say" can report that nothing here can play it.
    monkeypatch.setattr(sp.routing, "settings", {"local_speaker": False})
    answer(monkeypatch, sp, 4, REFUSED, "hearwire-state 0 0 0\n")
    assert sp.forward_if_owned_elsewhere(stop()) is False
    assert jobs(sp) == [] and [(r["reason"], r["action"]) for r in ledger(sp)] == [("relay-outdated", "silent")]
    assert "(relay-outdated: no local speaker); staying silent" in hook_log(sp)


@pytest.mark.parametrize("refusal", ["spool needs Python or POSIX flock",
                                     "shell spool needs a POSIX flock-compatible host",
                                     "Python required to verify inactive speech policy"])
def test_refusal_before_the_hub_state_stays_silent(sp, monkeypatch, refusal):
    # These refusals come before the state line, so the hub may be muted or under a policy.
    cache_other_speaker(sp)
    monkeypatch.setattr(sp.routing, "settings", {"offline_speech": "always"})
    answer(monkeypatch, sp, 4, refusal)
    assert sp.forward_if_owned_elsewhere(stop()) is True
    assert jobs(sp) == [] and [(r["reason"], r["action"]) for r in ledger(sp)] == [("hub-incompatible", "silent")]
    assert "(hub-incompatible: hub state unknown); staying silent" in hook_log(sp)
    # A permission alert keeps its offline rule and plays here.
    assert sp.forward_if_owned_elsewhere(dict(hook_event_name="PermissionRequest", session_id="sess-1")) is False
    assert ledger(sp)[-1]["action"] == "local"


def test_refused_permission_prompt_plays_without_a_notice(sp, monkeypatch):
    answer(monkeypatch, sp, 4, REFUSED, "hearwire-state 0 0 0\n")
    event = dict(hook_event_name="PermissionRequest", session_id="sess-1")
    assert sp.forward_if_owned_elsewhere(event) is False
    assert jobs(sp) == [] and ledger(sp)[0]["action"] == "local"


def test_notice_leaves_the_stop_fallback_marker_alone(sp, monkeypatch):
    # Stream mode: a Stop without a usable session id must not be silenced by its own notice.
    monkeypatch.setattr(sp, "SPEAK_MODE", "stream")
    answer(monkeypatch, sp, 4, REFUSED, "hearwire-state 0 0 0\n")
    run_hook(sp, monkeypatch, dict(hook_event_name="Stop", last_assistant_message=REPLY))
    assert [job["text"] for job in jobs(sp)] == [sp.NOTICES["relay-outdated"], REPLY]


def test_unknown_exit_4_is_recorded_and_silent(sp, monkeypatch):
    answer(monkeypatch, sp, 4, "something else")
    assert sp.forward_if_owned_elsewhere(stop()) is True
    assert jobs(sp) == [] and ledger(sp)[0]["reason"] == "unknown-rc"


def test_codex_reply_gets_the_same_fallback(sp, monkeypatch):
    monkeypatch.setitem(sys.modules, "speak", sp)
    codex = _load("codex_voicefix", HOOK_DIR / "codex.py")
    answer(monkeypatch, sp, 4, REFUSED, "hearwire-state 0 0 0\n")
    monkeypatch.setattr(sys, "argv", ["codex.py"])
    run_hook(sp, monkeypatch, stop(session_id="cdx-1"), codex)
    notice, reply = jobs(sp)
    assert notice["text"] == sp.NOTICES["relay-outdated"]
    assert (reply["text"], reply["source"]) == (REPLY, "codex")
    assert ledger(sp)[0]["source"] == "codex"


# ------------------------------------------------------------------ rc 255: ssh never reached the hub

def cache_other_speaker(sp, muted=False, policy=False):
    """The hub last said another device is selected (what a laptop sees while the Mac is the speaker)."""
    Path(sp.STATE).mkdir(parents=True, exist_ok=True)
    state = dict(hub=[sp.FORWARD_HOST, sp.routing.directory, sp.FORWARD_ME], at=time.time() - 3600,
                 muted=muted, policy=policy, selected=False)
    (Path(sp.STATE) / "legacy-forward-state.json").write_text(json.dumps(state), encoding="utf-8")


UNREACHED = ["ssh: connect to host example port 22: Connection timed out\n",
             "ssh: connect to host example port 22: Connection refused\r\n",
             "ssh: Could not resolve hostname example: No such host is known. \n",
             "kex_exchange_identification: read: Connection reset by peer\n",
             "Warning: something first\nuser@example: Permission denied (publickey,keyboard-interactive).\n",
             "Host key verification failed.\n"]


@pytest.mark.parametrize("mode, muted, policy, silent", [
    ("always", False, False, False), ("always", True, False, True), ("always", False, True, True),
    ("recent", False, False, True), (None, False, False, True), ("never", False, False, True),
])
def test_unreachable_hub_follows_offline_speech(sp, monkeypatch, mode, muted, policy, silent):
    monkeypatch.setattr(sp.routing, "settings", {} if mode is None else {"offline_speech": mode})
    cache_other_speaker(sp, muted, policy)
    answer(monkeypatch, sp, 255, "", UNREACHED[0])
    run_hook(sp, monkeypatch, stop())
    [row] = ledger(sp)
    assert (row["reason"], row["action"]) == ("hub-unreachable", "silent" if silent else "local")
    if silent:
        assert jobs(sp) == []
    else:
        assert [job["text"] for job in jobs(sp)] == [sp.NOTICES["hub-unreachable"], REPLY]


@pytest.mark.parametrize("stderr", UNREACHED)
def test_each_pre_session_ssh_failure_counts_as_unreachable(sp, monkeypatch, stderr):
    monkeypatch.setattr(sp.routing, "settings", {"offline_speech": "always"})
    answer(monkeypatch, sp, 255, "", stderr)
    assert sp.forward_if_owned_elsewhere(stop()) is False
    assert [(r["reason"], r["action"]) for r in ledger(sp)] == [("hub-unreachable", "local")]


@pytest.mark.parametrize("stderr", [
    "Connection to example closed by remote host.\n", "client_loop: send disconnect: Broken pipe\n",
    "Read from remote host example: Connection reset by peer\n", "Read from remote host example: Connection timed out\n",
    "", "hearwire-state 0 0 0\nConnection to example closed by remote host.\n",
])
def test_dropped_session_may_have_delivered_so_stays_silent(sp, monkeypatch, stderr):
    # The hub appends right after printing its state, so a drop mid-session must not double the reply.
    monkeypatch.setattr(sp.routing, "settings", {"offline_speech": "always"})
    answer(monkeypatch, sp, 255, "", stderr)
    assert sp.forward_if_owned_elsewhere(stop()) is True
    assert jobs(sp) == [] and [(r["reason"], r["action"]) for r in ledger(sp)] == [("uncertain", "silent")]


def test_unreachable_hub_without_a_speaker_here_is_recorded(sp, monkeypatch):
    monkeypatch.setattr(sp.routing, "settings", {"offline_speech": "always", "local_speaker": False})
    answer(monkeypatch, sp, 255, "", UNREACHED[1])
    assert sp.forward_if_owned_elsewhere(stop()) is False
    assert jobs(sp) == [] and ledger(sp)[0]["action"] == "silent"
    assert "no local speaker" in hook_log(sp)


# ------------------------------------------------------------------ uncertain, invalid, policy, unknown

def test_timeout_stays_silent_but_is_recorded(sp, monkeypatch):
    monkeypatch.setattr(sp.routing, "settings", {"offline_speech": "always"})

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("ssh", 6)

    monkeypatch.setattr(sp.subprocess, "run", timeout)
    assert sp.forward_if_owned_elsewhere(stop()) is True
    assert jobs(sp) == []
    assert [(r["reason"], r["action"]) for r in ledger(sp)] == [("uncertain", "silent")]
    assert "forward: Stop not confirmed (uncertain: TimeoutExpired); staying silent" in hook_log(sp)


def test_invalid_answer_is_recorded(sp, monkeypatch):
    calls = answer(monkeypatch, sp, 1, ":invalid")
    assert sp.forward_if_owned_elsewhere(stop()) is True
    assert len(calls) == 1 and jobs(sp) == []
    assert [(r["reason"], r["action"]) for r in ledger(sp)] == [("invalid", "silent")]
    assert "forward: Stop not admitted (invalid" in hook_log(sp)


def test_invalid_retry_that_times_out_is_recorded(sp, monkeypatch):
    import desktop_control

    monkeypatch.setattr(desktop_control, "supports_playback_id", lambda *args: True)
    sent = []

    def run(argv, **kwargs):
        sent.append(json.loads(kwargs["input"].splitlines()[1]))
        if len(sent) == 1:
            return subprocess.CompletedProcess(argv, 1, stdout=":invalid", stderr="")
        raise subprocess.TimeoutExpired("ssh", 1)

    monkeypatch.setattr(sp.subprocess, "run", run)
    assert sp.forward_if_owned_elsewhere(dict(version=1, text=REPLY, agent="generic")) is True
    assert "_playback_id" in sent[0] and "_playback_id" not in sent[1]
    assert [(r["event"], r["source"], r["reason"], r["action"]) for r in ledger(sp)] == [
        ("say", "generic", "uncertain", "silent")]
    assert "(uncertain: retry TimeoutExpired)" in hook_log(sp)


@pytest.mark.parametrize("answered", ["policy", "muted", "unassigned", "mac"])
def test_hub_answer_is_handled_and_not_recorded(sp, monkeypatch, answered):
    # An active speech policy appends and answers "policy", the same as an inactive one that did not:
    # without a distinct hub answer this side keeps treating "policy" as taken.
    answer(monkeypatch, sp, 0, answered, "hearwire-state 0 1 1\n" if answered == "policy" else "hearwire-state 0 0 0\n")
    assert sp.forward_if_owned_elsewhere(stop()) is True
    assert ledger(sp) == [] and f"forward: Stop -> {answered} via example" in hook_log(sp)


@pytest.mark.parametrize("rc, stdout, stderr", [(1, "", "Traceback"), (3, "", ""), (0, "", "")])
def test_unexpected_answers_are_recorded(sp, monkeypatch, rc, stdout, stderr):
    answer(monkeypatch, sp, rc, stdout, stderr)
    assert sp.forward_if_owned_elsewhere(stop()) is True
    assert [(r["reason"], r["action"]) for r in ledger(sp)] == [("unknown-rc", "silent")]
    assert f"(unknown-rc: rc {rc})" in hook_log(sp)


def test_no_owner_alert_plays_here_under_its_own_reason(sp, monkeypatch):
    answer(monkeypatch, sp, 3)
    assert sp.forward_if_owned_elsewhere(dict(hook_event_name="PermissionRequest", session_id="sess-1")) is False
    assert [(r["reason"], r["action"]) for r in ledger(sp)] == [("no-owner", "local")]
    assert "forward: PermissionRequest not delivered (no-owner: rc 3); speaking locally" in hook_log(sp)


def test_ledger_is_plain_jsonl(sp, monkeypatch):
    answer(monkeypatch, sp, 4, REFUSED, "hearwire-state 0 0 0\n")
    sp.forward_if_owned_elsewhere(stop())
    sp.forward_if_owned_elsewhere(stop())
    raw = (Path(sp.STATE) / "undelivered.jsonl").read_bytes()
    assert b"\r" not in raw and raw.count(b"\n") == 2


def test_locked_down_config_error_is_recorded(sp, monkeypatch):
    monkeypatch.setattr(sp.routing, "settings", {"hub_locked_down": True})
    monkeypatch.setattr(sp.routing, "error", "fixture config problem")
    assert sp.forward_if_owned_elsewhere(stop(), source="codex") is True
    assert sp.forward_if_owned_elsewhere(dict(version=1, text=REPLY, agent="generic")) is True
    assert [(r["reason"], r["action"], r["source"]) for r in ledger(sp)] == [
        ("config-error", "silent", "codex"), ("config-error", "silent", "generic")]


# ------------------------------------------------------------------ restricted relay (relay_client)

def test_restricted_relay_refusal_plays_here(sp, monkeypatch):
    monkeypatch.setattr(sp.routing, "settings", {"hub_locked_down": True})

    def request(argv, verb, body, *, timeout):
        assert verb == "forward-bound"
        raise relay_client.NotAdmitted(REFUSED)

    monkeypatch.setattr(relay_client, "request", request)
    assert sp.forward_if_owned_elsewhere(stop()) is False
    assert [job["text"] for job in jobs(sp)] == [sp.NOTICES["relay-outdated"]]
    assert [(r["reason"], r["action"]) for r in ledger(sp)] == [("relay-outdated", "local")]


def raising(exc):
    def request(*args, **kwargs):
        raise exc
    return request


def test_restricted_consumer_refusal_stays_silent(sp, monkeypatch):
    # The broker sends no hub state, and this refusal also covers a muted hub or an active policy.
    monkeypatch.setattr(sp.routing, "settings", {"hub_locked_down": True, "offline_speech": "always"})
    monkeypatch.setattr(relay_client, "request", raising(relay_client.NotAdmitted(CONSUMER)))
    assert sp.forward_if_owned_elsewhere(stop()) is True
    assert jobs(sp) == [] and [(r["reason"], r["action"]) for r in ledger(sp)] == [("hub-consumer-down", "silent")]
    assert "(hub-consumer-down: hub state unknown); staying silent" in hook_log(sp)


def test_restricted_refusal_respects_never(sp, monkeypatch):
    monkeypatch.setattr(sp.routing, "settings", {"hub_locked_down": True, "offline_speech": "never"})
    monkeypatch.setattr(relay_client, "request", raising(relay_client.NotAdmitted(REFUSED)))
    assert sp.forward_if_owned_elsewhere(stop()) is True
    assert jobs(sp) == [] and ledger(sp)[0]["action"] == "silent"


def test_restricted_broker_error_stays_silent_and_is_recorded(sp, monkeypatch):
    monkeypatch.setattr(sp.routing, "settings", {"hub_locked_down": True})
    monkeypatch.setattr(relay_client, "request", raising(OSError("hub relay forward-bound failed (exit 255)")))
    assert sp.forward_if_owned_elsewhere(stop()) is True
    assert jobs(sp) == [] and [(r["reason"], r["action"]) for r in ledger(sp)] == [("uncertain", "silent")]


# ------------------------------------------------------------------ outcome line

@pytest.mark.parametrize("rc, stdout, stderr, outcome", [
    (4, REFUSED, "hearwire-state 0 0 0\n", "local"),
    (0, "mac", "hearwire-state 0 0 0\n", "delivered:mac"),
    (0, ":local-offer", "hearwire-state 0 0 1\n", "delivered:laptop"),
    (0, "policy", "hearwire-state 0 1 1\n", "delivered:policy"),
    (0, "muted", "hearwire-state 1 0 -\n", "silent:hub-muted"),
    (0, "unassigned", "hearwire-state 0 0 -\n", "silent:unassigned"),
    (255, "", UNREACHED[1], "silent:hub-unreachable"),
    (255, "", "Connection to example closed by remote host.\n", "silent:uncertain"),
])
@pytest.mark.parametrize("report", [False, True])
def test_outcome_line_only_when_asked(sp, monkeypatch, capsys, rc, stdout, stderr, outcome, report):
    if report:
        monkeypatch.setenv("HEARWIRE_REPORT_OUTCOME", "1")
    answer(monkeypatch, sp, rc, stdout, stderr)
    run_hook(sp, monkeypatch, stop())
    assert capsys.readouterr().out == (f"hearwire-outcome {outcome}\n" if report else "")


def test_outcome_for_early_returns(sp, monkeypatch, capsys):
    monkeypatch.setenv("HEARWIRE_REPORT_OUTCOME", "1")
    Path(sp.OFF).touch()
    run_hook(sp, monkeypatch, stop())
    assert capsys.readouterr().out == "hearwire-outcome silent:off\n"


def test_outcome_after_an_error_counts_jobs_already_queued(sp, monkeypatch, capsys):
    monkeypatch.setenv("HEARWIRE_REPORT_OUTCOME", "1")
    monkeypatch.setattr(sp, "FORWARD_HOST", None)          # no hub: the reply is this machine's to speak

    def fails_after_the_head(d):
        sp.enqueue(REPLY, session=d.get("session_id"))
        raise RuntimeError("fixture failure")

    monkeypatch.setattr(sp, "on_stop", fails_after_the_head)
    with pytest.raises(RuntimeError):
        run_hook(sp, monkeypatch, stop())
    assert capsys.readouterr().out == "hearwire-outcome local\n"


def test_helper_children_never_print_an_outcome(sp, monkeypatch, capsys):
    monkeypatch.setenv("HEARWIRE_REPORT_OUTCOME", "1")
    monkeypatch.setenv(sp.GUARD_ENV, "1")
    run_hook(sp, monkeypatch, stop())
    assert capsys.readouterr().out == ""


def _speak_py(tmp_path, monkeypatch, config):
    """Environment for running the real hook as a subprocess: no hub, no speaker, all under tmp_path."""
    home = tmp_path / "home"
    (home / ".hearwire").mkdir(parents=True)
    (home / ".hearwire" / ".sessions-sweep").touch()     # no session compaction child
    path = tmp_path / "config.local.json"
    path.write_text(json.dumps(dict(config, hub_directory=".hearwire")), encoding="utf-8")
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(home))
    monkeypatch.setenv("HEARWIRE_CONFIG", str(path))
    monkeypatch.setenv("HEARWIRE_DIR", str(tmp_path / "voice"))
    monkeypatch.delenv("HEARWIRE_DEFERRED", raising=False)
    return home


def test_talkback_reads_the_real_hook_outcome(tmp_path, monkeypatch):
    home = _speak_py(tmp_path, monkeypatch, {"local_speaker": False})
    reply = dict(thread="local:abc123abc123", title="Chat", text=REPLY, source="local")
    assert talkback.speak_reply(reply) == "silent:no-local-speaker"
    (home / ".hearwire" / "tts-off").touch()
    assert talkback.speak_reply(reply) == "silent:off"


def test_hook_stdout_is_unchanged_without_the_request(tmp_path, monkeypatch):
    home = _speak_py(tmp_path, monkeypatch, {"local_speaker": False})
    (home / ".hearwire" / "tts-off").touch()
    monkeypatch.delenv("HEARWIRE_REPORT_OUTCOME", raising=False)
    result = subprocess.run([sys.executable, str(HOOK_DIR / "speak.py")], input=json.dumps(stop()).encode(),
                            capture_output=True, timeout=60)
    assert (result.returncode, result.stdout) == (0, b"")
