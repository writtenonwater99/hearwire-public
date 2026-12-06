"""Ducker tests use fake CoreAudio sessions; pycaw need not be installed."""
import importlib.util
import json
import os
from types import SimpleNamespace

import pytest

SPEAKER_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "core", "speaker.py")


def load_speaker():
    spec = importlib.util.spec_from_file_location("speaker_under_test", SPEAKER_PATH)
    if spec is None or spec.loader is None:
        raise ModuleNotFoundError(SPEAKER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeProcess:
    def __init__(self, pid, name):
        self.pid = pid
        self._name = name

    def name(self):
        return self._name


class FakeVolume:
    def __init__(self, level, mute=False):
        self.level = level
        self.mute = mute
        self.sets = []

    def GetMasterVolume(self):
        return self.level

    def SetMasterVolume(self, level, _context):
        self.level = float(level)
        self.sets.append(float(level))

    def GetMute(self):
        return self.mute


class FakeSession:
    def __init__(self, pid, exe, level, instance, endpoint="default"):
        self.ProcessId = pid
        self.Process = FakeProcess(pid, exe) if exe is not None else None
        self.SimpleAudioVolume = FakeVolume(level)
        self.InstanceIdentifier = instance
        self.Identifier = instance.split("#", 1)[0]
        self.DisplayName = "System Sounds" if exe is None else ""
        self._duck_endpoint_id = endpoint


@pytest.fixture
def rig(tmp_path, monkeypatch):
    module = load_speaker()
    default = []
    all_devices = []
    monkeypatch.setattr(module, "LEDGER", str(tmp_path / "duck_ledger.json"))
    monkeypatch.setattr(module, "NORMALS", str(tmp_path / "duck_normals.json"))
    monkeypatch.setattr(module, "LOG", str(tmp_path / "hearwire-speaker.log"))
    monkeypatch.setattr(module.Ducker, "_audio_available", lambda self: True)
    monkeypatch.setattr(module.Ducker, "_sessions", lambda self: list(default))
    def enumerate_sessions(self):
        self._enumerated_endpoints = {"default", *(session._duck_endpoint_id for session in all_devices)}
        return list(all_devices)

    monkeypatch.setattr(module.Ducker, "_all_sessions", enumerate_sessions)
    return module, default, all_devices, tmp_path


def test_repeated_hold_cannot_ratchet_after_missed_release(rig):
    module, default, _all_devices, tmp_path = rig
    session = FakeSession(10, "Brave.EXE", 1.0, "brave#1")
    default.append(session)
    ducker = module.Ducker(0.4, repair=False)

    ducker.hold()
    assert session.SimpleAudioVolume.level == pytest.approx(0.4)

    # Simulate losing in-memory/ledger hold state while Windows keeps 0.4.
    ducker.held = {}
    os.remove(tmp_path / "duck_ledger.json")
    ducker.hold()
    assert session.SimpleAudioVolume.level == pytest.approx(0.4)
    ledger = json.loads((tmp_path / "duck_ledger.json").read_text())
    assert ledger["apps"]["brave.exe"]["normal"] == pytest.approx(1.0)

    ducker.release()
    assert session.SimpleAudioVolume.level == pytest.approx(1.0)


def test_multiple_sessions_for_one_pid_are_all_restored(rig):
    module, default, _all_devices, tmp_path = rig
    first = FakeSession(20, "player.exe", 1.0, "player#1")
    second = FakeSession(20, "player.exe", 0.8, "player#2")
    default.extend((first, second))
    ducker = module.Ducker(0.4, repair=False)

    ducker.hold()
    assert first.SimpleAudioVolume.level == pytest.approx(0.4)
    assert second.SimpleAudioVolume.level == pytest.approx(0.32)
    assert len(ducker.held["player.exe"]["sessions"]) == 2
    ledger = json.loads((tmp_path / "duck_ledger.json").read_text())
    assert len(ledger["apps"]["player.exe"]["sessions"]) == 2

    ducker.release()
    assert first.SimpleAudioVolume.level == pytest.approx(1.0)
    assert second.SimpleAudioVolume.level == pytest.approx(0.8)


def test_release_restores_session_created_during_hold(rig):
    module, default, _all_devices, _tmp_path = rig
    old = FakeSession(30, "browser.exe", 0.9, "browser#old")
    default.append(old)
    ducker = module.Ducker(0.4, repair=False)
    ducker.hold()

    new = FakeSession(30, "browser.exe", 0.36, "browser#new")
    default[:] = [new]
    ducker.release()
    assert new.SimpleAudioVolume.level == pytest.approx(0.9)


def test_ledger_repair_matches_exe_after_pid_change(rig):
    module, default, all_devices, tmp_path = rig
    before = FakeSession(40, "Brave.EXE", 1.0, "brave#old", "speakers-2")
    default.append(before)
    module.Ducker(0.4, repair=False).hold()
    assert before.SimpleAudioVolume.level == pytest.approx(0.4)

    after = FakeSession(940, "brave.exe", 0.4, "brave#new", "speakers-2")
    all_devices.append(after)
    module.Ducker(0.4, repair=True)
    assert after.SimpleAudioVolume.level == pytest.approx(1.0)
    assert not (tmp_path / "duck_ledger.json").exists()


def test_hold_repairs_late_session_outside_default_endpoint(rig):
    module, default, all_devices, tmp_path = rig
    before = FakeSession(40, "Brave.EXE", 1.0, "brave#old", "cable")
    default.append(before)
    module.Ducker(0.4, repair=False).hold()
    default.clear()
    restarted = module.Ducker(0.4)
    assert (tmp_path / "duck_ledger.json").exists()
    late = FakeSession(41, "brave.exe", 0.4, "brave#new", "cable")
    unrelated = FakeSession(42, "other.exe", 0.25, "other#new", "cable")
    all_devices.extend((late, unrelated))
    restarted.hold()
    assert late.SimpleAudioVolume.level == 1.0
    assert not unrelated.SimpleAudioVolume.sets
    assert not (tmp_path / "duck_ledger.json").exists()


def test_idle_retry_repairs_late_session_and_respects_live_hold(rig, monkeypatch):
    module, default, all_devices, tmp_path = rig
    clock = [0]
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock[0], time=module.time.time,
                                                       strftime=module.time.strftime))
    before = FakeSession(40, "brave.exe", 1.0, "brave#old")
    default.append(before)
    module.Ducker(0.4, repair=False).hold()
    default.clear()
    restarted = module.Ducker(0.4)
    late = FakeSession(41, "brave.exe", 0.4, "brave#new")
    default.append(late)
    all_devices.append(late)
    restarted.retry_repair()
    assert late.SimpleAudioVolume.level == 0.4
    clock[0] += restarted.REPAIR_EVERY_S
    restarted.retry_repair()
    assert late.SimpleAudioVolume.level == 1.0
    assert not (tmp_path / "duck_ledger.json").exists()
    restarted.hold()
    clock[0] += restarted.REPAIR_EVERY_S
    restarted.retry_repair()
    assert late.SimpleAudioVolume.level == 0.4


def test_clean_speaker_shutdown_releases_duck(rig, monkeypatch):
    module, default, all_devices, tmp_path = rig
    monkeypatch.setattr(module, "PIDFILE", str(tmp_path / "speaker.pid"))
    monkeypatch.setattr(module, "SPEAKING", str(tmp_path / "speaking"))
    (tmp_path / "speaker.pid").touch()
    (tmp_path / "speaking").touch()
    player = FakeSession(41, "brave.exe", 1.0, "brave", "cable")
    default.append(player)
    duck = module.Ducker(0.4, repair=False)
    duck.hold()
    other_endpoint = FakeSession(41, "brave.exe", 0.25, "brave", "headphones")
    default[:] = [other_endpoint]
    all_devices[:] = [player, other_endpoint]
    module.Speaker.shutdown(SimpleNamespace(duck=duck, _close=lambda: None))
    assert player.SimpleAudioVolume.level == 1.0
    assert not other_endpoint.SimpleAudioVolume.sets
    assert not (tmp_path / "duck_ledger.json").exists()
    assert not (tmp_path / "speaker.pid").exists()


def test_repair_remembers_restored_session_when_sibling_write_fails(rig, monkeypatch):
    module, default, all_devices, tmp_path = rig
    first = FakeSession(41, "brave.exe", 1.0, "brave#first")
    second = FakeSession(41, "brave.exe", 1.0, "brave#second")
    default.extend((first, second))
    module.Ducker(0.4, repair=False).hold()
    all_devices.extend((first, second))
    original = second.SimpleAudioVolume.SetMasterVolume

    def denied(*_):
        raise OSError("session unavailable")

    monkeypatch.setattr(second.SimpleAudioVolume, "SetMasterVolume", denied)
    module.Ducker(0.4)
    assert first.SimpleAudioVolume.level == 1.0
    assert second.SimpleAudioVolume.level == 0.4
    first.SimpleAudioVolume.SetMasterVolume(0.4, None)
    monkeypatch.setattr(second.SimpleAudioVolume, "SetMasterVolume", original)
    module.Ducker(0.4)
    assert first.SimpleAudioVolume.level == 0.4
    assert second.SimpleAudioVolume.level == 1.0
    assert not (tmp_path / "duck_ledger.json").exists()


@pytest.mark.parametrize("identity", ["", "brave#first"])
def test_repair_does_not_reapply_to_a_new_wrapper_or_repeat_failure_log(rig, monkeypatch, identity):
    module, default, all_devices, tmp_path = rig
    first = FakeSession(41, "brave.exe", 1.0, identity)
    second = FakeSession(41, "brave.exe", 1.0, "brave#second")
    default.extend((first, second))
    module.Ducker(0.4, repair=False).hold()

    def denied(*_):
        raise OSError("session unavailable")

    monkeypatch.setattr(second.SimpleAudioVolume, "SetMasterVolume", denied)
    all_devices.extend((first, second))
    ducker = module.Ducker(0.4)
    assert first.SimpleAudioVolume.level == 1.0

    replacement = FakeSession(41, "brave.exe", 0.4, identity)
    all_devices[0] = replacement  # new Python wrapper for the same session; user chose 0.40
    ducker.repair(quiet=True)
    assert replacement.SimpleAudioVolume.level == 0.4
    assert (tmp_path / "hearwire-speaker.log").read_text().count("repair brave.exe failed") == 1


def test_unknown_user_lowered_volume_is_preserved(rig):
    module, default, _all_devices, _tmp_path = rig
    session = FakeSession(50, "music.exe", 0.2, "music#1")
    default.append(session)
    ducker = module.Ducker(0.4, repair=False)

    ducker.hold()
    assert session.SimpleAudioVolume.level == pytest.approx(0.08)
    ducker.release()
    assert session.SimpleAudioVolume.level == pytest.approx(0.2)


@pytest.mark.parametrize("chosen", [0.6, 0.4])
def test_stale_repair_on_named_endpoint_requires_ducked_level_and_runs_once(rig, chosen):
    module, default, all_devices, _ = rig
    default.append(FakeSession(45, "brave.exe", 1.0, "brave#old", "headset"))
    module.Ducker(0.4, repair=False).hold()
    restarted = FakeSession(46, "brave.exe", chosen, "brave#new", "headset")
    other = FakeSession(46, "brave.exe", 0.4, "brave#speakers", "speakers")
    all_devices.extend((restarted, other))
    ducker = module.Ducker(0.4)
    assert restarted.SimpleAudioVolume.level == (1.0 if chosen == 0.4 else chosen)
    assert not other.SimpleAudioVolume.sets
    restarted.SimpleAudioVolume.level = 0.4
    ducker.repair()
    assert restarted.SimpleAudioVolume.level == 0.4


def test_stale_entry_expires_before_any_volume_write(rig):
    module, _, all_devices, tmp_path = rig
    session = FakeSession(45, "brave.exe", 0.4, "brave#old", "headset")
    all_devices.append(session)
    (tmp_path / "duck_ledger.json").write_text(json.dumps({"apps": {"brave.exe": {
        "normal": 1.0, "sessions": {"headset|brave#old": 1.0}, "at": module.time.time() - 4 * 86400,
    }}}))
    module.Ducker(0.4)
    assert session.SimpleAudioVolume.level == 0.4
    assert not (tmp_path / "duck_ledger.json").exists()


def test_unplugged_endpoint_remains_repairable_without_growing_receipts(rig, monkeypatch):
    module, default, all_devices, tmp_path = rig
    monkeypatch.setattr(module.Ducker, "MAX_REPAIR_RECEIPTS", 1)
    default.append(FakeSession(45, "brave.exe", 1.0, "brave#old", "headset"))
    module.Ducker(0.4, repair=False).hold()
    path = tmp_path / "duck_ledger.json"
    ledger = json.loads(path.read_text())
    ledger["apps"]["brave.exe"]["sessions"]["usb|brave#usb"] = 1.0
    path.write_text(json.dumps(ledger))

    def enumerate_sessions(self):
        self._present_endpoints = {"headset", "usb"}  # Windows still lists the unplugged endpoint.
        self._enumerated_endpoints = {"headset"}
        return all_devices

    monkeypatch.setattr(module.Ducker, "_all_sessions", enumerate_sessions)
    first = FakeSession(46, "brave.exe", 0.4, "brave#first", "headset")
    second = FakeSession(47, "brave.exe", 0.4, "brave#second", "headset")
    all_devices.extend((first, second))
    ducker = module.Ducker(0.4)
    assert first.SimpleAudioVolume.level == 1.0
    assert not second.SimpleAudioVolume.sets
    assert json.loads(path.read_text())["apps"]["brave.exe"]["repaired"] == ["headset|brave#first"]
    first.SimpleAudioVolume.level = 0.4
    ducker.repair()
    assert first.SimpleAudioVolume.level == 0.4


def test_unduck_restores_known_and_unknown_sessions_on_all_endpoints(rig):
    module, _default, all_devices, tmp_path = rig
    known = FakeSession(60, "known.exe", 0.28, "known#1", "speakers")
    unknown = FakeSession(0, None, 0.16, "system#1", "studio interface")
    all_devices.extend((known, unknown))
    (tmp_path / "duck_normals.json").write_text(json.dumps({
        "version": 1, "apps": {"known.exe": 0.7}
    }))
    (tmp_path / "duck_ledger.json").write_text(json.dumps({
        "version": 2,
        "apps": {"known.exe": {"normal": 0.7, "sessions": {}}}
    }))

    changed = module.Ducker(0.4, repair=False).repair(force=True)
    assert known.SimpleAudioVolume.level == pytest.approx(0.7)
    assert unknown.SimpleAudioVolume.level == pytest.approx(1.0)
    assert len(changed) == 2
    assert not (tmp_path / "duck_ledger.json").exists()


def test_default_sessions_fall_back_to_pycaw_when_direct_enumeration_fails(monkeypatch):
    module = load_speaker()
    logs = []
    monkeypatch.setattr(module, "log", logs.append)
    monkeypatch.setattr(module.Ducker, "_audio_available", lambda self: True)
    session = FakeSession(10, "Brave.EXE", 1.0, "brave#1")
    monkeypatch.setattr(module.Ducker, "_sessions_pycaw", lambda self: [session])

    class Broken:
        def __getattr__(self, name):
            raise OSError("no COM in this test")

    import sys
    monkeypatch.setitem(sys.modules, "comtypes", Broken())
    ducker = module.Ducker(0.4, repair=False)
    assert ducker._sessions() == [session]
    assert any("direct session enumeration failed" in line for line in logs)
