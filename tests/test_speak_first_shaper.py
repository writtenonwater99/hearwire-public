"""Tier 0 wave 1: speak first + shape behind, the shaper race, the hook diet, SSH connection
sharing for forwards, and the prompt-confirmation grace. Nothing here starts a real agent CLI,
ssh, a speaker or the network; the only real processes are short-lived Python sleepers that the
race must kill."""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

import inbox_t3
import pytest
import spoken_script
import ssh_spool
from test_hook_speak import jobs, sp  # noqa: F401  (sp is a fixture: a fresh speak.py under tmp_path)

EXPLANATION = """Here is how the voice pipeline works under the hood and why you heard both problems at once:

### 1. Why routine replies say too much
Every reply previously read its first 480 characters verbatim, and when the remainder was under 350 characters it never summarized at all. Because routine status updates sit around 120 to 150 words, the engine read every bullet, commit hash, file path, and test count word for word instead of giving a quick human takeaway.

### 2. Why important explanations get cut short
Anything past character 480 was handed to a tail summarizer constrained to at most 45 words in one or two short sentences. That crushed architectural explanations, trade-off comparisons, and multi-step plans into a tiny stub after spending the opening reading preamble.

### 3. Trade-offs in the new architecture
First, shaping once on the origin inside the detached child keeps agent hooks fast while giving every device the exact same clean spoken script. Second, keeping the full message intact means thread history and say more retain every unabridged detail."""

TAIL = ("Second, explanations were crushed into a forty five word stub, so trade-offs and plans got lost. "
        "The new design shapes once on the origin and keeps the full text for say more, so nothing important "
        "is cut and every device hears the same script.")
SETTINGS = {"voice_shaper": "adaptive", "summary": "claude"}


def sleeper(seconds=30):
    return [sys.executable, "-c", f"import time; time.sleep({seconds})"]


def alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:   # a killed child we have not reaped yet is a zombie, not alive
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split(")")[-1].split()[0] != "Z"
    except OSError:
        return True


# ---------------------------------------------------------------- flags

def test_flags_default_off_and_env_wins():
    assert spoken_script.speak_first_enabled({}, env={}) is False
    assert spoken_script.parallel_race_enabled({}, env={}) is False
    assert spoken_script.speak_first_enabled({"speak_first_shape_behind": True}, env={}) is True
    assert spoken_script.speak_first_enabled({"speak_first_shape_behind": "yes"}, env={}) is False  # JSON true only
    assert spoken_script.speak_first_enabled({"speak_first_shape_behind": True},
                                             env={"HEARWIRE_SPEAK_FIRST_SHAPE_BEHIND": "0"}) is False
    assert spoken_script.speak_first_enabled({}, env={"HEARWIRE_SPEAK_FIRST_SHAPE_BEHIND": "1"}) is True
    assert spoken_script.parallel_race_enabled({}, env={"HEARWIRE_SHAPER_PARALLEL_RACE": "true"}) is True


def test_deadline_default_override_and_clamp():
    assert spoken_script.shaper_deadline({}, env={}) == 2.5
    assert spoken_script.shaper_deadline({"shaper_deadline_s": 4}, env={}) == 4.0
    assert spoken_script.shaper_deadline({"shaper_deadline_s": 4}, env={"HEARWIRE_SHAPER_DEADLINE_S": "1.5"}) == 1.5
    assert spoken_script.shaper_deadline({"shaper_deadline_s": 999}, env={}) == 30.0
    assert spoken_script.shaper_deadline({"shaper_deadline_s": 0}, env={}) == 0.2
    assert spoken_script.shaper_deadline({"shaper_deadline_s": "soon"}, env={}) == 2.5
    assert spoken_script.shaper_deadline({"shaper_deadline_s": True}, env={}) == 2.5


# ---------------------------------------------------------------- race

def test_race_first_valid_wins_and_rejected_output_does_not():
    gate = threading.Event()

    def bad(cancel):
        return "x"

    def good(cancel):
        return "The build is live and every test passed."

    def slow(cancel):
        gate.wait(5)
        return "too late"

    logs = []
    name, text = spoken_script.race_candidates(
        [("bad", bad), ("slow", slow), ("good", good)], deadline_s=3,
        accept=lambda out: out if len(out.split()) >= 4 else "", log=logs.append)
    gate.set()
    assert (name, text) == ("good", "The build is live and every test passed.")
    assert any("bad output rejected" in line for line in logs)


def test_race_deadline_returns_empty_quickly():
    gate = threading.Event()
    t0 = time.monotonic()
    out = spoken_script.race_candidates([("slow", lambda cancel: gate.wait(5) and "late")],
                                        deadline_s=0.3, accept=lambda out: out)
    gate.set()
    assert out == (None, "")
    assert time.monotonic() - t0 < 1.5
    assert spoken_script.race_candidates([], deadline_s=1, accept=lambda out: out) == (None, "")


@pytest.mark.skipif(sys.platform == "win32", reason="process-group kill is checked on POSIX")
def test_race_kills_losing_and_late_processes():
    pids = []

    def loser(cancel):
        proc_holder = []
        orig_register = cancel.register

        def register(proc):
            pids.append(proc.pid)
            proc_holder.append(proc)
            orig_register(proc)

        cancel.register = register
        res = spoken_script._run_proc(sleeper(), input="", timeout=30, env=dict(os.environ), cancel=cancel)
        return res.stdout

    t0 = time.monotonic()
    name, _text = spoken_script.race_candidates(
        [("loser", loser), ("winner", lambda cancel: (time.sleep(0.3), "We shipped it to everyone today.")[1])],
        deadline_s=5, accept=lambda out: out)
    assert name == "winner" and time.monotonic() - t0 < 3
    deadline = time.monotonic() + 3
    while pids and alive(pids[0]) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert pids and not alive(pids[0])

    # A candidate still running at the deadline is killed too.
    pids.clear()
    t0 = time.monotonic()
    assert spoken_script.race_candidates([("loser", loser)], deadline_s=0.5, accept=lambda out: out) == (None, "")
    assert time.monotonic() - t0 < 2.5
    deadline = time.monotonic() + 3
    while pids and alive(pids[0]) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert pids and not alive(pids[0])


def test_run_proc_without_cancel_is_plain_subprocess_run(monkeypatch):
    seen = {}

    def fake_run(argv, **kwargs):
        seen.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, "ok", "")

    monkeypatch.setattr(spoken_script.subprocess, "run", fake_run)
    assert spoken_script._run_proc(["x"], input="hi", timeout=3, env={"A": "1"}).stdout == "ok"
    assert seen["input"] == "hi" and seen["capture_output"] is True and seen["timeout"] == 3
    assert "start_new_session" not in seen


def test_cancelled_codex_returns_empty(monkeypatch):
    monkeypatch.setattr(spoken_script, "_find_cli", lambda name: sys.executable)
    cancel = spoken_script.RaceCancel()
    cancel.set()
    logs = []
    assert spoken_script._run_codex("sys", "user", timeout=5, log=logs.append, cancel=cancel) == ""
    assert logs == ["voice_shaper: codex stopped (race over)"]


def test_shape_reply_race_takes_fastest_valid_candidate(monkeypatch):
    gate = threading.Event()
    calls = []

    def slow_codex(*a, cancel=None, **kw):
        calls.append(("codex", cancel is not None))
        gate.wait(5)
        return "late"

    def fast_claude(*a, cancel=None, **kw):
        calls.append(("claude", cancel is not None))
        return "I reworked the voice pipeline so routine updates stay brief and explanations play in full. " * 5

    monkeypatch.setattr(spoken_script, "_run_codex", slow_codex)
    monkeypatch.setattr(spoken_script, "_run_claude", fast_claude)
    t0 = time.monotonic()
    out = spoken_script.shape_reply(EXPLANATION, settings=dict(SETTINGS, shaper_parallel_race=True))
    gate.set()
    assert out.startswith("I reworked the voice pipeline")
    assert time.monotonic() - t0 < 2.0
    assert sorted(calls) == [("claude", True), ("codex", True)]


def test_shape_reply_race_falls_back_to_deterministic_at_deadline(monkeypatch):
    gate = threading.Event()
    monkeypatch.setattr(spoken_script, "_run_codex", lambda *a, **kw: gate.wait(5) and "late")
    monkeypatch.setattr(spoken_script, "_run_claude", lambda *a, **kw: gate.wait(5) and "late")
    t0 = time.monotonic()
    out = spoken_script.shape_reply(EXPLANATION, settings=dict(SETTINGS, shaper_parallel_race=True,
                                                               shaper_deadline_s=0.3))
    gate.set()
    assert time.monotonic() - t0 < 1.5
    profile = spoken_script.classify_turn(EXPLANATION)
    assert out == spoken_script.deterministic_script(EXPLANATION, profile, "en")


def test_serial_path_still_calls_runners_without_cancel(monkeypatch):
    seen = []
    monkeypatch.setattr(spoken_script, "_run_codex", lambda *a, **kw: seen.append(kw) or "")
    monkeypatch.setattr(spoken_script, "_run_claude", lambda *a, **kw: seen.append(kw) or "")
    spoken_script.shape_reply(EXPLANATION, settings=SETTINGS)
    assert len(seen) == 2 and all("cancel" not in kw for kw in seen)


# ---------------------------------------------------------------- speak first plan

def test_speak_first_plan_splits_lead_from_rest():
    plan = spoken_script.speak_first_plan(EXPLANATION, settings=SETTINGS)
    assert plan is not None and plan.lang == "en" and plan.profile.kind == "explanation_or_plan"
    script = spoken_script.deterministic_script(EXPLANATION, plan.profile, "en")
    assert script.startswith(plan.lead) and plan.rest and plan.lead not in plan.rest
    assert len(plan.lead) <= spoken_script.LEAD_MAX_CHARS + 20


def test_speak_first_plan_skips_turns_with_nothing_to_hide():
    assert spoken_script.speak_first_plan("Got it, switched back to the MacBook.", settings=SETTINGS) is None
    assert spoken_script.speak_first_plan("   ", settings=SETTINGS) is None
    assert spoken_script.speak_first_plan(EXPLANATION, settings=dict(SETTINGS, summary="off")) is None
    assert spoken_script.speak_first_plan(EXPLANATION, settings=dict(SETTINGS, voice_shaper_backend="deterministic")) is None


def test_shape_remainder_prompt_says_lead_was_heard_and_drops_a_repeat(monkeypatch):
    plan = spoken_script.speak_first_plan(EXPLANATION, settings=SETTINGS)
    prompts = []

    def codex(system, user, **kw):
        prompts.append(user)
        return plan.lead + " " + TAIL

    monkeypatch.setattr(spoken_script, "_run_codex", codex)
    monkeypatch.setattr(spoken_script, "_run_claude", lambda *a, **kw: "")
    tail = spoken_script.shape_remainder(plan, settings=SETTINGS)
    assert tail.startswith("Second, explanations") and plan.lead not in tail
    assert "<already_heard>" in prompts[0] and plan.lead in prompts[0] and "Do not repeat" in prompts[0]


def test_shape_remainder_falls_back_to_deterministic_rest(monkeypatch):
    plan = spoken_script.speak_first_plan(EXPLANATION, settings=SETTINGS)
    monkeypatch.setattr(spoken_script, "_run_codex", lambda *a, **kw: plan.lead)   # only a repeat
    monkeypatch.setattr(spoken_script, "_run_claude", lambda *a, **kw: "")
    assert spoken_script.shape_remainder(plan, settings=SETTINGS) == plan.rest


# ---------------------------------------------------------------- speak.py: speak first, shape behind

def stop_event(**extra):
    return {"hook_event_name": "Stop", "session_id": "sess-1", "last_assistant_message": EXPLANATION, **extra}


def test_final_speaks_lead_before_shaping_and_tail_follows_it(sp, monkeypatch):
    monkeypatch.setattr(sp.routing, "settings", dict(SETTINGS, speak_first_shape_behind=True))
    monkeypatch.setattr(sp, "FORWARD_HOST", None)
    seen_at_shape = []

    def codex(*a, **kw):
        seen_at_shape.append([job["text"] for _, job in jobs(sp)])
        return TAIL

    monkeypatch.setattr(spoken_script, "_run_codex", codex)
    monkeypatch.setattr(spoken_script, "_run_claude", lambda *a, **kw: "")
    sp._speak_final(stop_event(), "claude")
    plan = spoken_script.speak_first_plan(EXPLANATION, settings=SETTINGS)
    assert seen_at_shape == [[plan.lead]]          # the lead was already queued when the model ran
    queued = jobs(sp)
    assert [job["text"] for _, job in queued] == [plan.lead, TAIL]
    (head_name, head), (tail_name, tail) = queued
    assert (head["part"], tail["part"]) == ("head", "tail")
    assert head["message_id"] == tail["message_id"]
    assert int(tail_name.split("-")[1].split(".")[0]) == int(head_name.split("-")[1].split(".")[0]) + 1


def test_final_speak_first_off_by_default_keeps_one_whole_script(sp, monkeypatch):
    monkeypatch.setattr(sp.routing, "settings", dict(SETTINGS))
    monkeypatch.setattr(sp, "FORWARD_HOST", None)
    monkeypatch.setattr(spoken_script, "_run_codex", lambda *a, **kw: TAIL)
    sp._speak_final(stop_event(), "claude")
    assert [job["text"] for _, job in jobs(sp)] == [TAIL]


def test_speak_first_receipt_stages_head_then_tail(sp, monkeypatch):
    monkeypatch.setattr(sp.routing, "settings", dict(SETTINGS, speak_first_shape_behind=True))
    monkeypatch.setattr(sp, "_receipt_fields", lambda d, who: {"reply_line": "a" * 32, "reply_origin": "laptop"})
    monkeypatch.setattr(spoken_script, "_run_codex", lambda *a, **kw: TAIL)
    sp._speak_final(stop_event(), "claude")
    stages = [job.get("reply_stage") for _, job in jobs(sp)]
    assert stages == ["head", "tail"]


def test_origin_skips_whole_shaping_only_when_it_speaks_locally(sp, monkeypatch):
    monkeypatch.setattr(sp.routing, "settings", dict(SETTINGS, speak_first_shape_behind=True))
    monkeypatch.delenv("HEARWIRE_FROM_RELAY", raising=False)
    calls = []
    monkeypatch.setattr(spoken_script, "shape_reply", lambda raw, **kw: calls.append(raw) or "Whole script here.")
    monkeypatch.setattr(sp, "FORWARD_HOST", None)
    local = stop_event()
    assert sp.shape_event_if_enabled(local) is True and "_spoken_script" not in local and not calls
    monkeypatch.setattr(sp, "FORWARD_HOST", "hub.example")
    forwarded = stop_event()
    assert sp.shape_event_if_enabled(forwarded) is True and forwarded["_spoken_script"] == "Whole script here."


# ---------------------------------------------------------------- speak.py: in-process relay helper

def test_event_to_jobs_runs_a_relayed_event_in_process_and_restores_state(sp, monkeypatch):
    monkeypatch.delenv("HEARWIRE_FROM_RELAY", raising=False)
    monkeypatch.setenv("HEARWIRE_HUB_VOICES", "keep-me")
    monkeypatch.setattr(sp, "_quiet", lambda *a, **kw: False)
    event = stop_event(_spoken_script="The pipeline now keeps explanations whole.", _thread="t-1",
                       _title="Voice", _nick="")
    numbers = sp.event_to_jobs(event)
    assert len(numbers) == 1
    assert [job["text"] for _, job in jobs(sp)] == ["The pipeline now keeps explanations whole."]
    assert "HEARWIRE_FROM_RELAY" not in os.environ
    assert os.environ["HEARWIRE_HUB_VOICES"] == "keep-me"
    assert sp._JOB_SINK is None and sp._LOCAL_JOBS == 0 and sp._REPORT is False
    assert sp.event_to_jobs("not an event") == []


# ---------------------------------------------------------------- speak.py: hook diet

def test_defer_does_not_prune_in_the_foreground(sp, monkeypatch, tmp_path):
    monkeypatch.setattr(sp, "FORWARD_HOST", "hub.example")
    monkeypatch.delenv("HEARWIRE_FROM_RELAY", raising=False)
    monkeypatch.delenv(sp.DEFER_ENV, raising=False)
    monkeypatch.setattr(sp, "_prune_marks", lambda: pytest.fail("foreground pruned"))
    assert sp.defer(stop_event(), str(tmp_path / "speak.py")) is True
    assert len(sp.spawned) == 1


def test_deferred_child_prunes_when_it_reads_its_event(sp, monkeypatch, tmp_path):
    pruned = []
    monkeypatch.setattr(sp, "_prune_marks", lambda: pruned.append(1))
    path = tmp_path / "evt.json"
    path.write_text(json.dumps({"hook_event_name": "Stop"}))
    assert sp.read_event(["speak.py", "--event", str(path)]) == {"hook_event_name": "Stop"}
    assert pruned == [1] and not path.exists() and sp._MAINTAINED is True
    monkeypatch.setattr(sp, "_prune_marks", lambda: pytest.fail("on_stop pruned twice"))
    monkeypatch.setattr(sp, "_speak_final", lambda d, source="claude": None)
    sp.on_stop({"hook_event_name": "Stop"})
    # A stdin read (the agent-blocking hook) never prunes.
    import io
    sp.read_event(["speak.py"], io.BytesIO(b'{"a": 1}'))


def test_hub_foreground_skips_the_sweep_and_child_does_not(sp, monkeypatch):
    sweeps = []
    monkeypatch.setattr(sp.hook_storage, "sweep_approval_notices", lambda: sweeps.append(1))
    monkeypatch.setattr(sp, "read_event", lambda: {"hook_event_name": "SessionStart"})
    monkeypatch.delenv("HEARWIRE_FROM_RELAY", raising=False)
    monkeypatch.delenv(sp.DEFER_ENV, raising=False)
    monkeypatch.delenv(sp.GUARD_ENV, raising=False)
    monkeypatch.setattr(sp, "FORWARD_HOST", "hub.example")
    sp._main()
    assert sweeps == []
    monkeypatch.setenv(sp.DEFER_ENV, "1")
    sp._main()
    assert sweeps == [1]
    monkeypatch.delenv(sp.DEFER_ENV)
    monkeypatch.setattr(sp, "FORWARD_HOST", None)
    sp._main()
    assert sweeps == [1, 1]


def test_speak_module_does_not_import_language_or_speakability_eagerly():
    code = ("import sys; sys.path[:0] = ['hook', 'core', '.']; import speak; "
            "print('speakability' in sys.modules, 'language' in sys.modules)")
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, HEARWIRE_CONFIG=str(root / "does-not-exist.json"))
    out = subprocess.run([sys.executable, "-S", "-c", code], cwd=root, env=env, capture_output=True, text=True,
                         timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.split()[0] == "False"


# ---------------------------------------------------------------- ssh connection sharing

@pytest.fixture
def short_home():
    """Socket paths must stay short (sun_path is 104 bytes on macOS); pytest's tmp_path is not."""
    path = Path(tempfile.mkdtemp(prefix="hw", dir="/tmp" if os.path.isdir("/tmp") else None))
    yield path
    shutil.rmtree(path, ignore_errors=True)


def test_control_options_off_by_default_and_never_on_windows(tmp_path):
    assert ssh_spool.control_options({}, env={}, platform="linux", home=tmp_path) == []
    assert ssh_spool.control_options({"ssh_control_master": True}, env={}, platform="win32", home=tmp_path) == []
    assert ssh_spool.control_options({"ssh_control_master": True},
                                     env={"HEARWIRE_SSH_CONTROL_MASTER": "0"}, platform="linux", home=tmp_path) == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX socket directory")
def test_control_options_use_a_private_socket_directory(short_home, tmp_path):
    long_home = tmp_path / ("x" * 60)
    assert ssh_spool.control_options({"ssh_control_master": True}, env={}, platform="linux", home=long_home) == []
    tmp_path = short_home
    opts = ssh_spool.control_options({"ssh_control_master": True}, env={}, platform="linux", home=tmp_path)
    directory = tmp_path / ".hearwire" / "ssh-mux"
    assert opts == ["-o", "ControlMaster=no", "-o", f"ControlPath={directory / '%C'}"]
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    directory.chmod(0o755)
    ssh_spool.control_options({"ssh_control_master": True}, env={}, platform="linux", home=tmp_path)
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    # A link in place of the directory is refused, never followed.
    other = tmp_path / "other"
    other.mkdir()
    directory.rmdir()
    directory.symlink_to(other, target_is_directory=True)
    assert ssh_spool.control_options({"ssh_control_master": True}, env={}, platform="linux", home=tmp_path) == []


def test_control_rejected_only_for_pre_connect_option_errors():
    def r(rc, out="", err=""):
        return types.SimpleNamespace(returncode=rc, stdout=out, stderr=err)

    assert ssh_spool.control_rejected(r(255, err="command-line line 0: Bad configuration option: controlpersist"))
    assert ssh_spool.control_rejected(r(255, err="ControlPath too long ('/x/%C')"))
    assert not ssh_spool.control_rejected(r(255, err="ssh: connect to host x port 22: Connection refused"))
    assert not ssh_spool.control_rejected(r(255, err="mux_client_request_session: read from master failed"))
    assert not ssh_spool.control_rejected(r(255, out="mac", err="ControlPath"))
    assert not ssh_spool.control_rejected(r(0, err="ControlPath"))
    assert not ssh_spool.control_rejected(r(255, err="hearwire-state 0 0 1\nControlPath"))


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX socket directory")
def test_warm_master_is_detached_without_pipes_and_rate_limited(short_home):
    tmp_path = short_home
    started = []
    base = ["ssh", "-T", "-o", "BatchMode=yes"]
    settings = {"ssh_control_master": True}
    assert ssh_spool.warm_control_master(base, "hub", settings, lambda argv: started.append(argv),
                                         env={}, platform="linux", home=tmp_path) is True
    argv = started[0]
    assert argv[:4] == base and argv[-2:] == ["hub", "true"]
    assert "ControlMaster=auto" in argv and f"ControlPersist={ssh_spool.CONTROL_PERSIST_S}" in argv
    assert ssh_spool.warm_control_master(base, "hub", settings, lambda argv: started.append(argv),
                                         env={}, platform="linux", home=tmp_path) is False
    assert len(started) == 1
    assert ssh_spool.warm_control_master(base, "hub", {}, lambda argv: started.append(argv),
                                         env={}, platform="linux", home=tmp_path) is False


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX socket directory")
def test_forward_uses_sharing_and_retries_plainly_when_ssh_rejects_it(sp, monkeypatch, tmp_path):
    monkeypatch.setattr(sp, "FORWARD_HOST", "hub.example")
    monkeypatch.delenv("HEARWIRE_FROM_RELAY", raising=False)
    monkeypatch.setattr(sp.routing, "settings", dict(sp.routing.settings, ssh_control_master=True))
    monkeypatch.setattr(ssh_spool, "control_dir", lambda home=None: tmp_path / "mux")
    (tmp_path / "mux").mkdir(mode=0o700)
    warmed = []
    monkeypatch.setattr(ssh_spool, "warm_control_master", lambda *a, **kw: warmed.append(a[1]))
    calls = []

    def run(cmd, input=None, **kw):
        calls.append(cmd)
        if len(calls) == 1:
            return types.SimpleNamespace(returncode=255, stdout="",
                                         stderr="command-line line 0: Bad configuration option: controlpath")
        return types.SimpleNamespace(returncode=0, stdout="mac\n", stderr="")

    monkeypatch.setattr(sp.subprocess, "run", run)
    assert sp.forward_if_owned_elsewhere(stop_event()) is True
    assert any(a.startswith("ControlPath=") for a in calls[0])
    assert not any(a.startswith("ControlPath=") for a in calls[1])
    assert warmed == []          # sharing was refused, so no master is started

    calls.clear()
    monkeypatch.setattr(sp.subprocess, "run", lambda cmd, input=None, **kw: calls.append(cmd) or
                        types.SimpleNamespace(returncode=0, stdout="mac\n", stderr=""))
    assert sp.forward_if_owned_elsewhere(stop_event()) is True
    assert len(calls) == 1 and "ControlMaster=no" in calls[0] and warmed == ["hub.example"]


def test_forward_without_the_flag_is_unchanged(sp, monkeypatch):
    monkeypatch.setattr(sp, "FORWARD_HOST", "hub.example")
    monkeypatch.delenv("HEARWIRE_FROM_RELAY", raising=False)
    monkeypatch.delenv("HEARWIRE_SSH_CONTROL_MASTER", raising=False)
    calls = []
    monkeypatch.setattr(sp.subprocess, "run", lambda cmd, input=None, **kw: calls.append(cmd) or
                        types.SimpleNamespace(returncode=0, stdout="mac\n", stderr=""))
    assert sp.forward_if_owned_elsewhere(stop_event()) is True
    assert calls[0][:9] == ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                            "-o", "ConnectTimeout=3", "hub.example"]


# ---------------------------------------------------------------- prompt-confirmation grace

def test_prompt_fallback_delay_default_env_and_config():
    assert inbox_t3.PROMPT_FALLBACK_DELAY_S == 2.5
    assert inbox_t3.prompt_fallback_delay({}, env={}) == 2.5
    assert inbox_t3.prompt_fallback_delay({"prompt_fallback_delay_s": 4.5}, env={}) == 4.5
    assert inbox_t3.prompt_fallback_delay({"prompt_fallback_delay_s": 4.5},
                                          env={"HEARWIRE_PROMPT_FALLBACK_DELAY_S": "1"}) == 1.0
    assert inbox_t3.prompt_fallback_delay({"prompt_fallback_delay_s": -3}, env={}) == 2.5
    assert inbox_t3.prompt_fallback_delay({"prompt_fallback_delay_s": "x"},
                                          env={"HEARWIRE_PROMPT_FALLBACK_DELAY_S": "999"}) == 2.5
