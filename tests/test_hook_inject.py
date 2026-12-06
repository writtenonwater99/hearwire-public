"""Unit tests for inject.py: codex-pane detection, stale-pin clearing, and
the inbox/undelivered file cap. Style copied from test_speakability.py: plain
pytest functions, stdlib + pytest only, module loaded by absolute path --

    python3 -m pytest hook/test_inject.py -q

inject.py is stdlib-only, so unlike listener.py it needs no interpreter with
numpy/soundfile; the real system python3 is enough. All tmux calls go through
the module's `_tmux`, which every test here replaces with a fake so nothing
touches a real tmux server.
"""
import importlib.util
import os
import time
import types

import pytest

INJECT_PATH = os.environ.get("INJECT_PATH") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hook", "inject.py")

_LOADED = []


def inj():
    if not _LOADED:
        spec = importlib.util.spec_from_file_location("inject_under_test", INJECT_PATH)
        if spec is None or spec.loader is None:
            raise ModuleNotFoundError(INJECT_PATH)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        _LOADED.append(m)
    return _LOADED[0]


def test_auto_submit_requires_opt_in(tmp_path, monkeypatch):
    config = tmp_path / "config.json"
    module = inj()
    monkeypatch.setattr(module, "CONFIG", str(config))
    assert module.cfg()["inject_auto_submit"] is False
    config.write_text('{"inject_auto_submit": true}', encoding="utf-8")
    assert module.cfg()["inject_auto_submit"] is True


def fake_result(stdout, returncode=0):
    return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")


def panes_stdout(rows):
    """rows: list of (pane_id, cmd, window, active, activity)."""
    return "\n".join("\t".join(str(x) for x in row) for row in rows) + "\n"


def recorder():
    calls = []
    def rec(msg):
        calls.append(msg)
    return rec, calls


@pytest.mark.parametrize("text,submit,literal,enters", [
    ("Run the tests", True, "Run the tests", True),
    ("Go ahead now", True, "Go ahead now", False),
    ("Show\r\nstatus", False, "Show  status", False),
    ("Show\x1fstatus", True, "Showstatus", False),
])
def test_send_types_drafts_without_submitting_risky_or_control_text(monkeypatch, text, submit, literal, enters):
    m = inj()
    calls = []
    monkeypatch.setattr(m, "_tmux", lambda *args: calls.append(args) or fake_result(""))
    monkeypatch.setattr(m, "foreground_agent", lambda pane: True)
    monkeypatch.setattr(m.time, "sleep", lambda _: None)
    assert m.send("%1", text, submit)
    assert calls == [("send-keys", "-t", "%1", "-l", "--", literal)] + (
        [("send-keys", "-t", "%1", "Enter")] if enters else [])


# --------------------------------------------------------------- codex pane

def test_codex_pane_is_treated_as_an_agent_pane(monkeypatch):
    m = inj()
    monkeypatch.setattr(m, "_tmux", lambda *a, **k: fake_result(
        panes_stdout([("%1", "codex", "agent", "1", "100")])))
    ps = m.panes()
    assert len(ps) == 1
    assert ps[0]["cmd"] == "codex"
    assert ps[0]["claude"] is True


def test_plain_claude_pane_still_detected(monkeypatch):
    m = inj()
    monkeypatch.setattr(m, "_tmux", lambda *a, **k: fake_result(
        panes_stdout([("%2", "claude", "agent", "1", "50")])))
    ps = m.panes()
    assert ps[0]["claude"] is True


def test_bash_pane_is_not_an_agent_pane(monkeypatch):
    m = inj()
    monkeypatch.setattr(m, "_tmux", lambda *a, **k: fake_result(
        panes_stdout([("%3", "bash", "shell", "1", "10")])))
    ps = m.panes()
    assert ps[0]["claude"] is False


# --------------------------------------------------------------- stale pin

def test_stale_pin_falls_back_and_clears_the_pin_file(tmp_path, monkeypatch):
    m = inj()
    pin_file = tmp_path / "voice-target"
    pin_file.write_text("%9")                      # a pane that no longer exists
    monkeypatch.setattr(m, "PIN", str(pin_file))
    monkeypatch.setattr(m, "_tmux", lambda *a, **k: fake_result(
        panes_stdout([("%1", "claude", "agent", "1", "100")])))
    log_fn, calls = recorder()
    monkeypatch.setattr(m, "log", log_fn)

    result = m.target({"inject_target": None})

    assert result == "%1"                           # fell back to the live claude pane
    assert not pin_file.exists()                     # the stale pin was cleared
    assert any("is gone" in c for c in calls)


def test_second_poll_after_stale_pin_does_not_relog(tmp_path, monkeypatch):
    """The whole point of clearing the pin: once it's gone, the next poll
    takes the plain auto-detect path and does not repeat the 'is gone' line."""
    m = inj()
    pin_file = tmp_path / "voice-target"
    pin_file.write_text("%9")
    monkeypatch.setattr(m, "PIN", str(pin_file))
    monkeypatch.setattr(m, "_tmux", lambda *a, **k: fake_result(
        panes_stdout([("%1", "claude", "agent", "1", "100")])))
    log_fn, calls = recorder()
    monkeypatch.setattr(m, "log", log_fn)

    c = {"inject_target": None}
    first = m.target(c)
    second = m.target(c)

    assert first == second == "%1"
    gone_lines = [c for c in calls if "is gone" in c]
    assert len(gone_lines) == 1, gone_lines


def test_live_pin_is_kept(tmp_path, monkeypatch):
    m = inj()
    pin_file = tmp_path / "voice-target"
    pin_file.write_text("%1")
    monkeypatch.setattr(m, "PIN", str(pin_file))
    monkeypatch.setattr(m, "_tmux", lambda *a, **k: fake_result(
        panes_stdout([("%1", "claude", "agent", "1", "100"),
                      ("%2", "bash", "shell", "0", "5")])))
    log_fn, calls = recorder()
    monkeypatch.setattr(m, "log", log_fn)

    assert m.target({"inject_target": None}) == "%1"
    assert pin_file.exists()
    assert not calls


def test_stale_config_target_is_not_a_file_and_is_not_touched(monkeypatch):
    """inject_target comes from config.json, not a pin file -- there is
    nothing to clear, so this path may log every poll; that's unchanged."""
    m = inj()
    monkeypatch.setattr(m, "PIN", "/nonexistent/no-pin-here")
    monkeypatch.setattr(m, "_tmux", lambda *a, **k: fake_result(
        panes_stdout([("%1", "claude", "agent", "1", "100")])))
    log_fn, calls = recorder()
    monkeypatch.setattr(m, "log", log_fn)

    assert m.target({"inject_target": "%9"}) == "%1"
    assert any("is gone" in c for c in calls)


# --------------------------------------------------------------- undelivered cap

def test_cap_undelivered_keeps_only_the_newest(tmp_path, monkeypatch):
    m = inj()
    monkeypatch.setattr(m, "UNDELIVERED", str(tmp_path))
    monkeypatch.setattr(m, "UNDELIVERED_MAX", 3)
    now = time.time()
    paths = []
    for i in range(5):
        p = tmp_path / f"{i}.json"
        p.write_text("{}")
        os.utime(p, (now - (5 - i) * 60, now - (5 - i) * 60))   # 0 is oldest, 4 is newest
        paths.append(p)

    m.cap_undelivered()

    remaining = sorted(f.name for f in tmp_path.iterdir())
    assert remaining == ["2.json", "3.json", "4.json"]


def test_cap_undelivered_missing_dir_is_a_noop(tmp_path):
    m = inj()
    import types as _t
    m2 = m  # module already loaded; just call with a dir that doesn't exist
    orig = m2.UNDELIVERED
    try:
        m2.UNDELIVERED = str(tmp_path / "nope")
        m2.cap_undelivered()   # must not raise
    finally:
        m2.UNDELIVERED = orig


@pytest.mark.parametrize("command", ["bash", "node", ""])
def test_send_checks_foreground_before_typing(monkeypatch, command):
    module = inj()
    calls = []
    monkeypatch.setattr(module, "_tmux", lambda *args: calls.append(args) or fake_result(command))
    assert not module.send("%1", "hello", True)
    assert [args[0] for args in calls] == ["display-message"]


def test_submit_rechecks_the_foreground_after_typing(monkeypatch):
    module = inj()
    responses = iter(["codex", "", "bash"])
    commands = []
    monkeypatch.setattr(module, "_tmux", lambda *args: commands.append(args[0]) or fake_result(next(responses)))
    assert not module.send("%1", "hello", True)
    assert commands == ["display-message", "send-keys", "display-message"]
