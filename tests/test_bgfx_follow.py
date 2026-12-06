import io
import os
import sys
from types import SimpleNamespace

import pytest

import bgfx
from test_ducker import FakeVolume


class Endpoints(bgfx.Endpoints):
    def __init__(self):
        self.names = {"headset": "USB Headset", "studio": "Studio Interface", "c": "CABLE Input",
                      "v": "CABLE In 16ch", "tv": "Television"}
        self.cur = "headset"
        self.defaults = []

    def default_id(self):
        return self.cur

    def set_default(self, i):
        self.cur = i
        self.defaults.append(i)

    def refresh(self):
        pass

    def volume(self, i):
        return SimpleNamespace(SetMute=lambda *args: None, SetMasterVolumeLevelScalar=lambda *args: None)


@pytest.fixture
def ep(tmp_path, monkeypatch):
    monkeypatch.setattr(bgfx.audio_route, "ROOT", tmp_path)
    for key in ("READY", "STOP", "HEART", "LOG"):
        monkeypatch.setattr(bgfx, key, str(tmp_path / key))
    return Endpoints()


@pytest.mark.parametrize("failures", [False, True])
def test_worker_restores_inherited_python_volume_on_its_output(ep, monkeypatch, failures):
    from contextlib import nullcontext

    bella = FakeVolume(1)
    unrelated = FakeVolume(.25)
    inherited = []
    worker_pid = os.getpid()
    bella_pid = worker_pid + 1
    ticks = 0
    logs = []
    monkeypatch.setattr(bgfx, "log", logs.append)

    def sessions(endpoint, pid):
        if endpoint != "headset":
            pytest.fail("changed the wrong output endpoint")
        if failures and pid == worker_pid and ticks in (0, 1, 3, 4):
            raise OSError("endpoint disappeared")
        return {worker_pid: inherited, bella_pid: [bella], worker_pid + 2: [unrelated]}[pid]

    monkeypatch.setattr(ep, "sessions", sessions)
    monkeypatch.setattr(bgfx, "speaker_pid", lambda: bella_pid)
    bgfx.set_bella(ep, "headset", .083)

    def output(**_):
        # Simulate WASAPI carrying the Python application's saved gain into the new process.
        inherited.append(FakeVolume(bella.level))
        return nullcontext()

    devices = [{"name": bgfx.CABLE_CAPTURE, "hostapi": 0, "max_input_channels": 2, "max_output_channels": 0},
               {"name": "USB Headset", "hostapi": 0, "max_output_channels": 2}]
    monkeypatch.setitem(sys.modules, "sounddevice", SimpleNamespace(
        query_hostapis=lambda: [{"name": "WASAPI"}], query_devices=lambda i=None: devices if i is None else devices[i],
        WasapiSettings=lambda **_: None, InputStream=lambda **_: nullcontext(), OutputStream=output))
    monkeypatch.setattr(bgfx, "Endpoints", lambda: ep)
    monkeypatch.setattr(ep, "volume", lambda _: SimpleNamespace(GetMute=lambda: False,
                        GetMasterVolumeLevel=lambda: -21.6))
    monkeypatch.setattr(bgfx, "cfg", lambda: dict(bgfx.DEFAULTS))
    def sleep(_):
        nonlocal ticks
        ticks += 1
        if failures:
            if ticks == 5:
                bgfx._touch(bgfx.STOP)
            return
        if ticks == 1:
            assert inherited[0].level == 1.0
            inherited[0].level = .083
        else:
            bgfx._touch(bgfx.STOP)

    monkeypatch.setattr(bgfx, "time", SimpleNamespace(time=lambda: ticks + 100, sleep=sleep, strftime=lambda _: ""))
    bgfx.worker("USB Headset")
    if failures:
        assert sum("output session gain restore failed" in line for line in logs) == 2
        assert inherited[0].sets == [1.0]
    else:
        assert inherited[0].sets == [1.0, 1.0]
    assert bella.level == .083
    assert not unrelated.sets


def test_bella_stream_applies_cable_gain_before_first_write(ep, monkeypatch, tmp_path):
    from test_speaker_fakes import load_speaker, make_speaker

    bella, worker = FakeVolume(1.0), FakeVolume(1.0)
    monkeypatch.setattr(ep, "sessions", lambda endpoint, pid: [bella] if
                        (endpoint, pid) == ("headset", os.getpid()) else [worker])
    monkeypatch.setattr(ep, "volume", lambda _: SimpleNamespace(GetMute=lambda: False,
                        GetMasterVolumeLevel=lambda: -20))
    ep.cur = "c"
    monkeypatch.setattr(bgfx, "Endpoints", lambda: ep)
    bgfx._touch(bgfx.READY)
    bgfx._touch(bgfx.HEART)
    player = make_speaker(load_speaker(tmp_path, monkeypatch))
    monkeypatch.setattr(player, "_pinned_out", lambda: 0)
    monkeypatch.setattr(player.sd, "query_devices", lambda *_a, **_kw: {"name": "USB Headset", "hostapi": 0})
    player._open()
    assert bella.level == pytest.approx(0.1)
    player._write(player.np.zeros(4, dtype=player.np.float32))
    assert not worker.sets


def test_debounce_virtual_and_restart(ep):
    target = bgfx.FollowTarget(ep)
    for t, cur in [(0, "studio"), (0.75, "v"), (2, "v"), (3, "studio"), (3.75, "studio")]:
        target.observe(ep, cur, t)
        assert target.active == "headset"
    target.observe(ep, "studio", 4)
    assert target.active == "studio"
    ep.cur = "c"
    assert bgfx.FollowTarget(ep).active == "studio"
    assert bgfx.audio_route.read_target()["name"] == "Studio Interface"
    ep.names["studio-new-id"] = ep.names.pop("studio")
    assert bgfx.FollowTarget(ep).preferred == "studio-new-id"


@pytest.mark.parametrize("choose_tv", [True, False])
def test_unplug_return_respects_latest_choice(ep, choose_tv):
    target = bgfx.FollowTarget(ep)
    del ep.names["headset"]
    target.observe(ep, "c", 0)
    assert target.active == "studio"
    if choose_tv:
        target.observe(ep, "tv", 1)
        target.observe(ep, "tv", 2)
    ep.names["headset"] = "USB Headset"
    target.observe(ep, "c", 3)
    assert target.active == ("tv" if choose_tv else "headset")


def test_supervisor_moves_worker_and_hands_back_both_sliders(ep, monkeypatch):
    workers, transfers = [], []
    ticks = 0

    def advance(delay):
        nonlocal ticks
        ticks += 1
        if ticks == 4:
            ep.cur = "studio"
        if ticks >= 14:
            bgfx._touch(bgfx.STOP)

    def start(args, **kwargs):
        workers.append(args[-1])
        bgfx._touch(bgfx.READY)
        bgfx._touch(bgfx.HEART)
        assert kwargs["stderr"] == bgfx.subprocess.PIPE
        return SimpleNamespace(poll=lambda: None, kill=lambda: None, wait=lambda timeout: None, stderr=io.BytesIO())

    monkeypatch.setattr(bgfx, "time", SimpleNamespace(time=lambda: 100 + ticks / 4,
                        monotonic=lambda: ticks / 4, sleep=advance, strftime=lambda _: ""))
    monkeypatch.setattr(bgfx, "cfg", lambda: dict(bgfx=True, bgfx_out="auto"))
    monkeypatch.setattr(bgfx, "Endpoints", lambda: ep)
    monkeypatch.setattr(bgfx.subprocess, "Popen", start)
    monkeypatch.setattr(bgfx, "hand_volume", lambda _, src, dst, why: transfers.append((src, dst)))
    monkeypatch.setattr(bgfx, "set_bella", lambda *args: None)
    monkeypatch.setattr(bgfx, "follow_slider", lambda *args: None)
    bgfx.supervise()
    assert workers == ["USB Headset", "Studio Interface"]
    assert ep.defaults == ["c", "c", "studio"]
    assert transfers == [("headset", "c"), ("c", "headset"), ("studio", "c"), ("c", "studio")]


def test_selecting_live_standin_makes_it_the_preference(ep):
    target = bgfx.FollowTarget(ep)
    del ep.names["headset"]
    target.observe(ep, "studio", 0, parked="headset")
    assert target.preferred == "headset"
    target.observe(ep, "studio", 1, parked="studio")
    target.observe(ep, "studio", 2, parked="studio")
    ep.names["headset"] = "USB Headset"
    target.observe(ep, "c", 3)
    assert target.active == target.preferred == "studio"


class _Value:
    def __init__(self, value):
        self.value, self.cleared = value, False

    def GetValue(self):
        return self.value

    def clear(self):
        self.cleared = True


class _Store:
    def __init__(self, properties, reads):
        self.properties, self.reads = properties, reads

    def GetValue(self, key):
        pid = key._obj.pid
        self.reads.append(pid)
        return _Value(self.properties.get(pid))


def _enumerator(devices, reads, asked):
    def endpoints(flow, state):
        asked.append((flow, state))
        rows = [SimpleNamespace(GetId=lambda i=i: i, OpenPropertyStore=lambda mode, p=p: _Store(p, reads))
                for i, p in devices.items()]
        return SimpleNamespace(GetCount=lambda: len(rows), Item=lambda index: rows[index])
    return SimpleNamespace(EnumAudioEndpoints=endpoints)


@pytest.mark.skipif(sys.platform != "win32", reason="reads Windows endpoint properties")
def test_refresh_reads_only_the_name_of_each_active_render_endpoint(monkeypatch):
    reads, asked = [], []
    devices = {"headset": {14: "Headphones (USB Headset)", 2: "Headphones"}, "c": {14: "CABLE Input"},
               "plain": {14: "", 2: "Speakers"}, "bare": {}}
    ep = bgfx.Endpoints.__new__(bgfx.Endpoints)
    monkeypatch.setattr(ep, "_enum", lambda: _enumerator(devices, reads, asked))
    monkeypatch.setattr(ep, "_friendly_names_pycaw", lambda: pytest.fail("the whole property store was loaded"))
    ep.refresh()
    assert ep.names == {"headset": "Headphones (USB Headset)", "c": "CABLE Input", "plain": "Speakers", "bare": ""}
    assert asked == [(0, 1)]                        # eRender, DEVICE_STATE_ACTIVE
    assert reads == [14, 14, 14, 2, 14, 2]          # the description only where the name is empty


def test_refresh_falls_back_to_pycaw_when_the_direct_read_fails(monkeypatch):
    ep = bgfx.Endpoints.__new__(bgfx.Endpoints)
    ep.names = {"old": "stale"}

    def broken():
        raise OSError("enumerator unavailable")

    monkeypatch.setattr(ep, "_friendly_names", broken)
    monkeypatch.setattr(ep, "_friendly_names_pycaw", lambda: {"headset": "USB Headset"})
    ep.refresh()
    assert ep.names == {"headset": "USB Headset"}
