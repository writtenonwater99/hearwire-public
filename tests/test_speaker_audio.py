"""S2: an audio error does not lose the line; S3: follow the Windows default output."""
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from test_speaker_fakes import FakeEngine, load_speaker, make_speaker, spoken_pieces

from suite_support import WAIT_TIMEOUT, wait_until


@pytest.fixture
def mod(tmp_path, monkeypatch):
    m = load_speaker(tmp_path, monkeypatch)
    monkeypatch.setattr(m, "BACKOFF_S", (0.0, 0.0, 0.0, 0.0, 0.0), raising=False)
    return m


def _log(mod):
    try:
        with open(mod.LOG, encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return ""


def _spool(mod):
    return sorted(n for n in os.listdir(mod.SPOOL) if n.endswith(".json"))


def test_pickup_retries_job_with_a_temporarily_denied_read(mod, monkeypatch):
    name = mod.enqueue("keep this line")
    now = 0.0
    reader = mod.SpoolReader(clock=lambda: now)
    with monkeypatch.context() as patch:
        def blocked(*args, **kwargs):
            raise PermissionError("publisher still holds the file")

        patch.setattr(mod, "open", blocked, raising=False)
        assert reader.take(name) is None
        assert _spool(mod) == [name]
    now += reader.RETRY_DELAYS[0]
    assert reader.take(name)["text"] == "keep this line"
    assert not _spool(mod)


def test_pickup_returns_a_job_only_after_removing_it(mod, monkeypatch):
    name = mod.enqueue("play this line once")
    now = 0.0
    reader = mod.SpoolReader(clock=lambda: now)
    with monkeypatch.context() as patch:
        def blocked(path):
            raise PermissionError("another process still holds the file")

        patch.setattr(mod.os, "remove", blocked)
        assert reader.take(name) is None
        assert _spool(mod) == [name]
    now += reader.RETRY_DELAYS[0]
    assert reader.take(name)["text"] == "play this line once"
    assert reader.take(name) is None


@pytest.mark.parametrize("problem", ["undeletable", "malformed"])
def test_bad_spool_entries_are_preserved_and_later_jobs_play(mod, monkeypatch, problem):
    path = Path(mod.SPOOL) / "1-0-bad.json"
    original = b"{" if problem == "malformed" else b'{"text":"preserve me"}'
    path.write_bytes(original)
    if problem == "undeletable":
        remove = mod.os.remove

        def guarded(name):
            if Path(name) == path:
                raise PermissionError("denied removal")
            return remove(name)

        monkeypatch.setattr(mod.os, "remove", guarded)
    later = mod.enqueue("later")
    now = 0.0
    reader = mod.SpoolReader(clock=lambda: now)
    assert reader.take_next(mod._pending())[0] == later
    assert reader.retry_delay([path.name]) == reader.RETRY_DELAYS[0]
    for delay in reader.RETRY_DELAYS:
        now += delay
        assert reader.take_next(mod._pending()) == (None, None)
    assert not path.exists()
    saved, = path.parent.glob(f"quarantine/job-*/{path.name}")
    assert saved.read_bytes() == original
    assert _log(mod).count(f"quarantined {path.name!r}") == 1
    assert mod.spool_quarantine.problem(mod.SPOOL)


def test_pending_ignores_a_spool_directory_and_logs_it_once(mod):
    folder = Path(mod.SPOOL) / "0-0-directory.json"
    folder.mkdir()
    (folder / "contents").write_bytes(b"preserve me")
    later = mod.enqueue("later")
    assert mod._pending(prio_only=0) == []
    assert mod._pending() == [later]
    assert mod._pending() == [later]
    assert _log(mod).count(f"ignored non-regular entry {folder.name!r}") == 1
    assert (folder / "contents").read_bytes() == b"preserve me"
    assert mod.spool_quarantine.problem(mod.SPOOL)


@pytest.mark.skipif(os.name != "nt", reason="Windows read-only attribute blocks removal")
def test_read_only_file_never_reaches_playback_or_blocks_later_jobs(mod):
    stuck = Path(mod.SPOOL) / "1-0-readonly.json"
    stuck.write_bytes(b'{"text":"held"}')
    later = mod.enqueue("later")
    stuck.chmod(stat.S_IREAD)
    try:
        now = 0.0
        reader = mod.SpoolReader(clock=lambda: now)
        assert reader.take_next(mod._pending())[0] == later
        assert stuck.exists()
        now += reader.MAX_RETRY_AGE
        assert reader.take_next(mod._pending()) == (None, None)
        retained = [stuck] if stuck.exists() else list(stuck.parent.glob("quarantine/job-*/" + stuck.name))
        saved, = retained
        assert saved.read_bytes() == b'{"text":"held"}'
        assert reader.take_next(mod._pending()) == (None, None)
    finally:
        for path in (stuck, *stuck.parent.glob("quarantine/job-*/" + stuck.name)):
            if path.exists():
                path.chmod(stat.S_IWRITE)


@pytest.mark.skipif(os.name != "nt", reason="Windows exclusive handle")
def test_open_exclusive_spool_file_is_skipped_for_this_run(mod, tmp_path):
    stuck = Path(mod.SPOOL) / "1-0-held.json"
    ready = tmp_path / "ready"
    child_code = """
from pathlib import Path
import sys
from windows_acl import create_private_file
with create_private_file(Path(sys.argv[1]), owner_only=True) as stream:
    stream.write(b'{"text":"held"}')
    stream.flush()
    Path(sys.argv[2]).touch()
    sys.stdin.buffer.read(1)
"""
    with subprocess.Popen([sys.executable, "-B", "-c", child_code, str(stuck), str(ready)],
                          cwd=Path(mod.__file__).resolve().parents[1], stdin=subprocess.PIPE) as holder:
        try:
            wait_until(lambda: ready.exists() or holder.poll() is not None)
            assert holder.poll() is None
            later = mod.enqueue("later")
            now = 0.0
            reader = mod.SpoolReader(clock=lambda: now)
            assert reader.take_next(mod._pending())[0] == later
            now += reader.MAX_RETRY_AGE
            assert reader.take_next(mod._pending()) == (None, None)
            assert mod._pending() == [stuck.name]
            assert mod.spool_quarantine.problem(mod.SPOOL)
        finally:
            try:
                holder.communicate(b"x", timeout=WAIT_TIMEOUT)
            except subprocess.TimeoutExpired:
                holder.kill()
                holder.communicate()
                raise
    assert holder.returncode == 0
    assert reader.take(stuck.name) is None
    assert _log(mod).count(f"skipped for this run {stuck.name!r}") == 1
    assert mod.SpoolReader().take(stuck.name)["text"] == "held"
    assert not stuck.exists()


def test_doctor_surfaces_skipped_spool_job_when_quarantine_cannot_be_created(mod, tmp_path, monkeypatch, capsys):
    import diagnostics
    import hearwire

    for key in ("HOME", "USERPROFILE", "LOCALAPPDATA"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setitem(sys.modules, "sounddevice", None)
    monkeypatch.setattr(diagnostics.routing, "settings", {"no_hooks": True})
    monkeypatch.setattr(diagnostics.routing, "host", "")
    monkeypatch.setattr(diagnostics.installer, "targets", lambda _: [])
    monkeypatch.setattr(diagnostics.installer, "systemd_session", lambda: False)
    monkeypatch.setattr(diagnostics, "probe", lambda *a, **kw: (False, ""))
    monkeypatch.setattr(hearwire.subprocess, "run", lambda *a, **kw: SimpleNamespace(
        stdout="", stderr="", returncode=1))
    monkeypatch.setattr(hearwire, "ROOT", tmp_path)
    monkeypatch.setattr(hearwire, "_privacy_roots", lambda: (tmp_path,))
    monkeypatch.setattr(hearwire, "_heartbeat_fresh", lambda: False)
    log = Path(mod.LOG)
    log.write_text("2026-01-01 00:00:00 run: pid=1\n"
                   "2026-01-01 00:00:01 spool: skipped for this run 'bad.json' (PermissionError)\n",
                   encoding="utf8")
    result = diagnostics.report(tmp_path, lambda: False, mod.OFF)
    check, = (row for row in result["checks"] if row["id"] == "speaker.spool")
    assert check["status"] == "warn" and check["detail_is_data"] is True
    hearwire.doctor()
    assert "WARN Spool jobs need attention." in capsys.readouterr().out


# ------------------------------------------------------------------ S2 in speak()

def test_write_failing_once_mid_job_restarts_that_piece_only(mod):
    sp = make_speaker(mod, FakeEngine(chunks=2))
    # writes: a0 a1 pause b0 [b1 fails]
    sp.sd.write_fails_at = 4
    assert sp.speak({"kind": "speak", "text": "a | b | c", "ts": time.time()}) is True
    assert spoken_pieces(sp) == [("a", 0), ("a", 1), ("b", 0),          # b cut after b0
                                 ("b", 0), ("b", 1), ("c", 0), ("c", 1)]  # b from its start
    assert sp.sd.reinits == 1 and sp.sd.opens == 2
    log = _log(mod)
    assert "audio: write failed" in log and "recovering (attempt 1)" in log
    assert "audio: recovered on Fake Speakers after" in log
    assert "spoke speak pieces=3 " in log


def test_failed_pause_write_restarts_the_piece(mod):
    sp = make_speaker(mod, FakeEngine(chunks=2))
    sp.sd.write_fails_at = 2                     # a0 a1 [pause fails]
    assert sp.speak({"kind": "speak", "text": "a | b", "ts": time.time()}) is True
    assert spoken_pieces(sp) == [("a", 0), ("a", 1), ("a", 0), ("a", 1), ("b", 0), ("b", 1)]


def test_open_failing_at_job_start_recovers(mod):
    sp = make_speaker(mod, FakeEngine(chunks=1))
    sp.sd.open_fails = 2
    assert sp.speak({"kind": "speak", "text": "a | b", "ts": time.time()}) is True
    assert spoken_pieces(sp) == [("a", 0), ("b", 0)]


def test_device_staying_down_requeues_remainder_under_same_name(mod):
    sp = make_speaker(mod, FakeEngine(chunks=1), config={"switch_cue": False, "switch_name": False})
    first = mod.enqueue("a | b | c", meta={"session": "s-1", "part": "head"})
    later = mod.enqueue("next job")
    name = _spool(mod)[0]
    assert name == first
    job = mod._take(name)
    sp.sd.write_fails_at = 2                     # a0 pause [b0 fails], and no reopen after
    sp.sd.on_write = lambda _s, _a: setattr(sp.sd, "open_fails", 99) if sp.sd.n_writes == 2 else None
    assert sp.speak(job, name) is False
    assert _spool(mod) == sorted([first, later])     # same name, following job untouched
    with open(os.path.join(mod.SPOOL, first), encoding="utf-8") as f:
        back = json.load(f)
    assert back["ts"] == job["ts"] and back["session"] == "s-1" and back["part"] == "head"
    assert back["kind"] == "speak" and back["pieces"] == ["b", "c"]
    assert "audio: still down, requeued 2 chars" in _log(mod)
    assert sp.stream is None


def test_requeued_remainder_plays_its_pieces_without_recleaning(mod):
    sp = make_speaker(mod, FakeEngine(chunks=1))
    sp.spk.speakable = lambda t, budget=None: "SHOULD NOT BE USED"
    sp.speak({"kind": "speak", "text": "b c", "pieces": ["b", "c"], "ts": time.time()})
    assert spoken_pieces(sp) == [("b", 0), ("c", 0)]


def test_at_most_three_recoveries_per_job(mod):
    sp = make_speaker(mod, FakeEngine(chunks=1))

    def boom(_s, _a):
        raise RuntimeError("no driver")
    sp.sd.on_write = boom
    mod.enqueue("a | b")
    name = _spool(mod)[0]
    job = mod._take(name)
    assert sp.speak(job, name) is False
    assert _log(mod).count("recovering (attempt") == 3
    assert "recovering (attempt 3)" in _log(mod)
    assert _spool(mod) == [name]


def test_flag_during_backoff_abandons_without_requeue(mod, monkeypatch):
    monkeypatch.setattr(mod, "BACKOFF_S", (0.2, 0.2))
    sp = make_speaker(mod, FakeEngine(chunks=1))
    sp.sd.write_fails_at = 0
    sp.sd.open_fails = 99
    with open(mod.FLUSH, "w") as f:
        f.write("1")
    mod.enqueue("a")
    name = _spool(mod)[0]
    job = mod._take(name)
    monkeypatch.setattr(mod.time, "sleep", lambda _: pytest.fail("backoff ran despite the flush flag"))
    assert sp.speak(job, name) is True
    assert _spool(mod) == []


def test_inline_notify_cut_by_audio_error_goes_back_to_the_spool(mod):
    sp = make_speaker(mod, FakeEngine(chunks=1))
    note = mod.enqueue("note", kind="notify")
    sp.sd.write_fails_at = 2                     # a0 pause [note0 fails], and no reopen after
    sp.sd.on_write = lambda _s, _a: setattr(sp.sd, "open_fails", 99) if sp.sd.n_writes == 2 else None
    mod.enqueue("a | b")
    names = _spool(mod)
    main = names[1]
    job = mod._take(main)
    assert sp.speak(job, main) is False
    assert sorted(_spool(mod)) == sorted([note, main])
    with open(os.path.join(mod.SPOOL, main), encoding="utf-8") as f:
        assert json.load(f)["pieces"] == ["b"]


# ------------------------------------------------------------------ S2 in run()

class Stop(Exception):
    pass


@pytest.fixture
def runner(mod, monkeypatch):
    monkeypatch.setattr(mod.os, "_exit", lambda code=0: (_ for _ in ()).throw(Stop()))
    monkeypatch.setattr(mod.atexit, "register", lambda *a, **k: None)
    monkeypatch.setattr(mod, "DOWN_PAUSE_S", 1.0, raising=False)

    def start(sp):
        t = threading.Thread(target=lambda: _swallow(sp.run), daemon=True)
        t.start()
        return t
    return start


def _swallow(fn):
    try:
        fn()
    except Stop:
        pass


def _wait(cond, timeout=WAIT_TIMEOUT):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


def _stop(mod, t):
    with open(mod.STOPFLAG, "w") as f:
        f.write("1")
    t.join(WAIT_TIMEOUT)
    assert not t.is_alive()


def _scripted(sp, results):
    calls = []

    def speak(job, name=None):
        calls.append((time.time(), name, job.get("text")))
        ok = results.pop(0) if results else True
        if ok is False:
            mod_put = dict(job)
            sp._test_put_back(name, mod_put)
        return ok
    sp.speak = speak
    return calls


def _rig(mod, **config):
    sp = make_speaker(mod, config=dict(dict(max_job_age_s=0, duck_release_ms=50, poll_ms=10), **config))
    sp._test_put_back = mod._put_back
    return sp


def test_run_picks_up_permission_cue_during_ordinary_job_backoff(mod, monkeypatch):
    sp = _rig(mod)
    sp.spool_reader = mod.SpoolReader(clock=lambda: 0.0)
    calls = _scripted(sp, [])
    stuck = mod.enqueue("stuck")
    real_open = open
    attempts = []

    def blocked(path, *args, **kwargs):
        if Path(path).name == stuck:
            attempts.append(path)
            raise PermissionError("denied")
        return real_open(path, *args, **kwargs)

    def wait(delay):
        if calls:
            raise Stop()
        assert delay == sp.spool_reader.RETRY_DELAYS[0]
        mod.enqueue("ordinary")
        mod.enqueue("permission", "notify")

    monkeypatch.setattr(mod, "open", blocked, raising=False)
    monkeypatch.setattr(mod.atexit, "register", lambda *_: None)
    monkeypatch.setattr(mod.signal, "signal", lambda *_: None)
    with pytest.raises(Stop):
        sp._run(wait)
    assert [call[2] for call in calls] == ["permission", "ordinary"]
    assert len(attempts) == 1


@pytest.mark.parametrize("flag_name", ["OFF", "FLUSH"])
def test_discard_waits_and_stops_retrying_a_permanently_locked_entry(mod, monkeypatch, flag_name):
    sp = _rig(mod)
    path = Path(mod.SPOOL) / mod.enqueue("blocked")
    removed = Path(mod.SPOOL) / mod.enqueue("discard this")
    flag = Path(getattr(mod, flag_name))
    flag.touch()
    sp._abort = lambda: None
    calls = _scripted(sp, [])
    now = 0.0
    sp.spool_reader = mod.SpoolReader(clock=lambda: now)
    real_remove = mod.os.remove
    attempts = []
    delays = []

    def remove(candidate):
        if Path(candidate) == path:
            attempts.append(candidate)
            assert len(attempts) <= len(sp.spool_reader.RETRY_DELAYS) + 1
            raise PermissionError("spool entry is locked")
        if Path(candidate) == flag:
            raise PermissionError("flag is locked")
        return real_remove(candidate)

    def wait(delay):
        nonlocal now
        assert delay > 0
        delays.append(delay)
        now += delay
        if len(delays) == len(sp.spool_reader.RETRY_DELAYS) + 3:
            raise Stop()

    monkeypatch.setattr(mod.os, "remove", remove)
    monkeypatch.setattr(mod.spool_quarantine, "move", lambda *_: False)
    monkeypatch.setattr(mod.atexit, "register", lambda *_: None)
    monkeypatch.setattr(mod.signal, "signal", lambda *_: None)
    with pytest.raises(Stop):
        sp._run(wait)
    assert calls == []
    assert len(attempts) == len(sp.spool_reader.RETRY_DELAYS) + 1
    assert delays[-2:] == [.75, .75]
    assert not removed.exists() and path.exists()
    assert _log(mod).count(f"skipped for this run {path.name!r}") == 1


def test_temporarily_locked_discard_is_not_played_after_local_off_clears(mod, monkeypatch):
    name = mod.enqueue("blocked")
    now = 0.0
    reader = mod.SpoolReader(clock=lambda: now)
    with monkeypatch.context() as patch:
        def blocked(_):
            raise PermissionError("spool entry is locked")

        patch.setattr(mod.os, "remove", blocked)
        assert reader.discard([name]) == 0
        assert mod._pending() == [name]
    now += reader.RETRY_DELAYS[0]
    assert reader.take_next(mod._pending()) == (None, None)
    assert not mod._pending()


def test_run_pauses_after_device_down_and_does_not_burn_the_queue(mod, runner):
    sp = _rig(mod)
    calls = _scripted(sp, [False, True, True])
    a = mod.enqueue("a")
    b = mod.enqueue("b")
    t = runner(sp)
    assert _wait(lambda: len(calls) >= 3), (calls, _log(mod))
    _stop(mod, t)
    assert [c[1] for c in calls[:3]] == [a, a, b]        # the requeued job first, same name
    assert calls[1][0] - calls[0][0] >= 0.95             # nothing taken during the pause
    # ducking and the speaking flag were released on their normal timer, inside the pause
    assert sp.duck.releases and sp.duck.releases[0] <= calls[1][0]


def test_flush_is_honoured_during_the_pause(mod, runner, monkeypatch):
    monkeypatch.setattr(mod, "DOWN_PAUSE_S", 2 * WAIT_TIMEOUT)
    sp = _rig(mod)
    calls = _scripted(sp, [False])
    mod.enqueue("a")
    mod.enqueue("b")
    t = runner(sp)
    assert _wait(lambda: len(calls) == 1)
    with open(mod.FLUSH, "w") as f:
        f.write("1")
    assert _wait(lambda: not os.path.exists(mod.FLUSH))
    assert _spool(mod) == []
    _stop(mod, t)
    assert len(calls) == 1


def test_off_is_honoured_during_the_pause(mod, runner, monkeypatch):
    monkeypatch.setattr(mod, "DOWN_PAUSE_S", 2 * WAIT_TIMEOUT)
    sp = _rig(mod)
    calls = _scripted(sp, [False])
    mod.enqueue("a")
    t = runner(sp)
    assert _wait(lambda: len(calls) == 1)
    with open(mod.OFF, "w") as f:
        f.write("1")
    assert _wait(lambda: _spool(mod) == [])  # drained while reopen is still paused
    _stop(mod, t)
    assert len(calls) == 1


def test_stop_is_honoured_during_the_pause(mod, runner, monkeypatch):
    monkeypatch.setattr(mod, "DOWN_PAUSE_S", 2 * WAIT_TIMEOUT)
    sp = _rig(mod)
    calls = _scripted(sp, [False])
    mod.enqueue("a")
    t = runner(sp)
    assert _wait(lambda: len(calls) == 1)
    _stop(mod, t)
    assert not os.path.exists(mod.SPEAKING)


# ------------------------------------------------------------------ S3

def _ids(sp, *values):
    seq = list(values)

    def read():
        v = seq.pop(0) if seq else values[-1]
        if isinstance(v, Exception):
            raise v
        return v
    sp._default_out_id = read


def test_changed_default_output_reinitialises_once_before_open(mod):
    sp = make_speaker(mod, FakeEngine(chunks=1))
    sp._out_id = "{dev-A}"
    _ids(sp, "{dev-B}")
    sp.speak({"kind": "speak", "text": "a", "ts": time.time()})
    assert sp.sd.reinits == 1
    assert sp.sd.events.index(("initialize",)) < sp.sd.events.index(("open",))
    assert "audio: default output changed, reinitialising" in _log(mod)
    assert sp._out_id == "{dev-B}"
    sp._close()
    sp.speak({"kind": "speak", "text": "b", "ts": time.time()})   # still B: no second re-init
    assert sp.sd.reinits == 1


def test_unchanged_default_output_does_not_reinitialise(mod):
    sp = make_speaker(mod, FakeEngine(chunks=1))
    sp._out_id = "{dev-A}"
    _ids(sp, "{dev-A}")
    sp.speak({"kind": "speak", "text": "a", "ts": time.time()})
    assert sp.sd.reinits == 0 and sp.sd.opens == 1


def test_failing_id_read_does_not_reinitialise_or_block(mod):
    sp = make_speaker(mod, FakeEngine(chunks=1))
    sp._out_id = "{dev-A}"
    _ids(sp, RuntimeError("COM gone"))
    sp.speak({"kind": "speak", "text": "a", "ts": time.time()})
    assert sp.sd.reinits == 0 and spoken_pieces(sp) == [("a", 0)]
    assert sp._out_id == "{dev-A}"


def test_real_id_reader_swallows_pycaw_errors(mod, monkeypatch):
    import sys
    import types

    class Utils:
        @staticmethod
        def GetSpeakers():
            raise OSError("no endpoint")
    pkg = types.ModuleType("pycaw")
    sub = types.ModuleType("pycaw.pycaw")
    sub.AudioUtilities = Utils
    pkg.pycaw = sub
    monkeypatch.setitem(sys.modules, "pycaw", pkg)
    monkeypatch.setitem(sys.modules, "pycaw.pycaw", sub)
    sp = make_speaker(mod)
    assert mod.Speaker._default_out_id(sp) is None


def test_unknown_previous_id_does_not_reinitialise(mod):
    sp = make_speaker(mod, FakeEngine(chunks=1))
    sp._out_id = None
    _ids(sp, "{dev-B}")
    sp.speak({"kind": "speak", "text": "a", "ts": time.time()})
    assert sp.sd.reinits == 0 and sp._out_id == "{dev-B}"


def test_real_id_reader_asks_the_enumerator_directly(mod, monkeypatch):
    """pycaw's GetSpeakers() wrapper took 55-280 ms per call on the real machine;
    the enumerator itself answers in about 1 ms, so it is asked first."""
    import sys
    import types
    asked = []

    class Endpoint:
        def GetId(self):
            return "{dev-X}"

    class Enum:
        def GetDefaultAudioEndpoint(self, flow, role):
            asked.append((flow, role))
            return Endpoint()

    class Utils:
        @staticmethod
        def GetSpeakers():
            raise AssertionError("the slow wrapper must not be used when the enumerator answers")
    com = types.ModuleType("comtypes")
    com.CLSCTX_INPROC_SERVER = 1
    com.CoCreateInstance = lambda clsid, iface, ctx: Enum()
    pkg = types.ModuleType("pycaw")
    sub = types.ModuleType("pycaw.pycaw")
    sub.AudioUtilities = Utils
    sub.IMMDeviceEnumerator = object
    const = types.ModuleType("pycaw.constants")
    const.CLSID_MMDeviceEnumerator = "clsid"
    pkg.pycaw, pkg.constants = sub, const
    for name, m in (("comtypes", com), ("pycaw", pkg), ("pycaw.pycaw", sub), ("pycaw.constants", const)):
        monkeypatch.setitem(sys.modules, name, m)
    sp = make_speaker(mod)
    assert mod.Speaker._default_out_id(sp) == "{dev-X}"
    assert asked == [(0, 1)]                    # eRender, eMultimedia: the device PortAudio opens by default
