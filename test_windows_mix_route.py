"""Settings > Sound mix preview routing: Bella's physical output, never the cable, and an early stop
with a sentence for speech, route changes and lost devices. A fake PortAudio; no device is opened."""
from itertools import count
import json
from threading import Event
from types import SimpleNamespace

import pytest

from desktop.windows import mix_route
from desktop.windows.mix_route import PreviewStopped

CABLE = {"name": "CABLE Input (VB-Audio Virtual Cable)", "hostapi": 0, "max_output_channels": 2}
HEADSET = {"name": "Headphones (USB Headset)", "hostapi": 0, "max_output_channels": 2}
SPEAKERS = {"name": "Speakers (Realtek(R) Audio)", "hostapi": 0, "max_output_channels": 2}
MIC = {"name": "Microphone (USB Headset)", "hostapi": 0, "max_output_channels": 0}
MME_HEADSET = {"name": "Headphones (USB Headset)", "hostapi": 1, "max_output_channels": 2}


@pytest.fixture(autouse=True)
def mock_endpoint_ids(monkeypatch):
    def lookup(sd, indices):
        return {i: "{headset}" for i in indices if sd.devices[i] == HEADSET}

    monkeypatch.setattr(mix_route.core_audio, "wasapi_endpoint_ids", lookup)


class Stream:
    def __init__(self, sd, options):
        self.sd, self.options = sd, options
        self.frames, self.events, self.data = 0, [], bytearray()

    def start(self):
        if self.sd.open_fails:
            raise OSError("exclusive")
        self.events.append("start")

    def write(self, data):
        self.frames += len(data) // 4
        self.data += data
        self.sd.writes += 1
        if self.sd.on_write:
            self.sd.on_write(self.sd.writes)

    def stop(self):
        self.events.append("stop")

    def abort(self):
        self.events.append("abort")

    def close(self):
        self.events.append("close")


class SD:
    def __init__(self, devices, default):
        self.devices, self.streams = devices, []
        self.hosts = [{"name": "Windows WASAPI", "default_output_device": default},
                      {"name": "MME", "default_output_device": default}]
        self.default = SimpleNamespace(hostapi=0)
        self.refreshes = self.writes = 0
        self.open_fails = False
        self.on_write = None

    def query_hostapis(self):
        return self.hosts

    def query_devices(self, index=None):
        return self.devices if index is None else self.devices[index]

    def WasapiSettings(self, auto_convert):
        return ("wasapi", auto_convert)

    def RawOutputStream(self, **options):
        stream = Stream(self, options)
        self.streams.append(stream)
        return stream

    def _terminate(self):
        self.refreshes += 1

    def _initialize(self):
        pass


def _root(tmp_path, config=None, live=False, target=None):
    (tmp_path / "config.json").write_text(json.dumps(config or {}), encoding="utf-8")
    if live:
        (tmp_path / "bgfx-ready").write_text("1", encoding="utf-8")
        (tmp_path / "bgfx-heartbeat").write_text("1", encoding="utf-8")
    if target:
        (tmp_path / "bgfx-target").write_text(json.dumps({"id": "{headset}", "name": target}), encoding="utf-8")
    return tmp_path


def _play(root, sd, seconds=1.0, stop=None, **options):
    shown, levels = [], []
    options.setdefault("default_id", lambda: "{cable}")

    def level(root, name):
        levels.append(name)
        return 1.0

    options.setdefault("level", level)
    mix_route.play([0.1] * int(24000 * seconds), 24000, root, stop or Event(), sd=sd,
                   on_route=shown.append, clock=count(0, 1).__next__, com=_no_com, **options)
    return shown, levels


class _no_com:
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def test_plays_on_the_headphones_bgfx_feeds_not_the_cable_default(tmp_path):
    root = _root(tmp_path, {"bgfx": True}, live=True, target="Headphones (USB Headset)")
    sd = SD([CABLE, MIC, SPEAKERS, MME_HEADSET, HEADSET], default=0)       # Windows default: the cable
    shown, slider = _play(root, sd)
    stream, = sd.streams
    assert stream.options["device"] == 4 and stream.options["dtype"] == "float32"
    assert stream.options["extra_settings"] == ("wasapi", True)      # WASAPI shared, like the speaker
    assert stream.frames == 24000 and stream.events == ["start", "stop", "close"]
    assert shown[0].honored and shown[0].describe() == "Plays on Headphones (USB Headset), where Bella speaks."
    assert set(slider) == {"Headphones (USB Headset)"}                # at the cable slider's level, as Bella


def test_route_matches_the_speakers_own_choice(tmp_path):
    import audio_route

    for config, live, target in (({"bgfx": True}, True, "Headphones (USB Headset)"),
                                 ({"output_device": "realtek"}, False, None),
                                 ({}, False, None), ({"bgfx": True}, False, None)):
        root = _root(tmp_path, config, live=live, target=target)
        sd = SD([CABLE, SPEAKERS, HEADSET], default=0)
        _play(root, sd, seconds=.1)
        assert sd.streams[0].options["device"] == audio_route.resolve_output(sd, config, root=root)
        assert not sd.query_devices(sd.streams[0].options["device"])["name"].startswith("CABLE")
        for name in ("bgfx-ready", "bgfx-heartbeat", "bgfx-target"):
            (root / name).unlink(missing_ok=True)


@pytest.mark.parametrize("can_refresh", [False, True])
def test_a_missing_pinned_device_stops_the_preview(tmp_path, can_refresh):
    root = _root(tmp_path, {"output_device": "USB Headset"})
    sd = SD([CABLE, SPEAKERS], default=1)
    with pytest.raises(PreviewStopped, match="usb headset.*unavailable"):
        _play(root, sd, seconds=.1, may_refresh=lambda: can_refresh)
    assert not sd.streams
    assert sd.refreshes == int(can_refresh)


def test_only_the_cable_is_left_and_open_failures_explain(tmp_path):
    root = _root(tmp_path)
    with pytest.raises(PreviewStopped, match="No headphones or speakers"):
        _play(root, SD([CABLE], default=0))
    sd = SD([SPEAKERS], default=0)
    sd.open_fails = True
    with pytest.raises(PreviewStopped, match="could not open Speakers"):
        _play(root, sd)


def test_yields_to_real_speech_before_and_during(tmp_path):
    root = _root(tmp_path)
    (root / "speaking").write_text("", encoding="utf-8")
    sd = SD([SPEAKERS], default=0)
    with pytest.raises(PreviewStopped, match="Bella is speaking") as stopped:
        _play(root, sd)
    assert stopped.value.quiet and sd.streams == []
    (root / "speaking").unlink()
    sd.on_write = lambda n: n == 3 and (root / "speaking").write_text("", encoding="utf-8")
    with pytest.raises(PreviewStopped, match="hear Bella") as stopped:
        _play(root, sd)
    stream, = sd.streams
    assert stopped.value.quiet and stream.events[-2:] == ["abort", "close"]   # silenced at once
    assert stream.frames == 3 * 1200


def test_route_change_stops_but_a_pinned_device_ignores_the_default(tmp_path):
    root = _root(tmp_path)
    sd = SD([SPEAKERS, HEADSET], default=0)
    default = ["{speakers}"]
    sd.on_write = lambda n: n == 2 and default.__setitem__(0, "{headset}")
    with pytest.raises(PreviewStopped, match="listening output changed") as stopped:
        _play(root, sd, default_id=lambda: default[0])
    assert not stopped.value.quiet and sd.streams[0].events[-2:] == ["abort", "close"]

    root = _root(tmp_path, {"output_device": "USB Headset"})
    sd = SD([SPEAKERS, HEADSET], default=0)
    default = ["{speakers}"]
    sd.on_write = lambda n: n == 2 and default.__setitem__(0, "{headset}")
    _play(root, sd, default_id=lambda: default[0])                    # Bella would not move either
    assert sd.streams[0].events == ["start", "stop", "close"]

    sd = SD([SPEAKERS, HEADSET], default=0)
    config = root / "config.json"
    sd.on_write = lambda n: n == 2 and config.write_text(json.dumps({"output_device": "realtek"}), encoding="utf-8")
    with pytest.raises(PreviewStopped, match="listening output changed"):
        _play(root, sd)                                               # `hearwire switch` moved her


def test_bgfx_moving_its_target_or_stopping_ends_the_preview(tmp_path):
    root = _root(tmp_path, {"bgfx": True}, live=True, target="Headphones (USB Headset)")
    sd = SD([CABLE, SPEAKERS, HEADSET], default=0)
    sd.on_write = lambda n: n == 2 and (root / "bgfx-ready").unlink()
    with pytest.raises(PreviewStopped, match="listening output changed"):
        _play(root, sd)


def test_a_lost_device_and_cancel(tmp_path):
    root = _root(tmp_path)
    sd = SD([HEADSET], default=0)

    def unplug(n):
        if n == 2:
            raise OSError("paUnanticipatedHostError")

    sd.on_write = unplug
    with pytest.raises(PreviewStopped, match="USB Headset\\) stopped playing"):
        _play(root, sd)
    assert sd.streams[0].events[-2:] == ["abort", "close"]

    stop = Event()
    sd = SD([HEADSET], default=0)
    sd.on_write = lambda n: n == 2 and stop.set()
    _play(root, sd, stop=stop)                                        # Stop, Cancel, closing Settings
    assert sd.writes == 2 and sd.streams[0].events == ["start", "abort", "close"]
    stop = Event()
    stop.set()
    sd = SD([HEADSET], default=0)
    _play(root, sd, stop=stop)
    assert sd.streams == []


def test_fingerprint_reads_the_speaker_folder_not_this_checkout(tmp_path):
    root = _root(tmp_path, {"bgfx": True}, live=True, target="Headphones (USB Headset)")
    print_ = mix_route.fingerprint(root, lambda: "{cable}")
    assert print_ == ("", True, True, "{headset}", "Headphones (USB Headset)", "{cable}")
    pinned = _root(tmp_path, {"output_device": "headset"})
    assert mix_route.fingerprint(pinned, lambda: 1 / 0)[-1] is None    # never asked for a pinned device


def test_com_stays_off_the_audition_worker(tmp_path):
    """bgfx.Endpoints never undoes CoInitialize; the voice catalog's MFPlay needs this thread clean."""
    import threading

    root = _root(tmp_path)
    seen = []

    class Com:
        def __enter__(self):
            seen.append(threading.current_thread())

        def __exit__(self, *_):
            return False

    mix_route.play([0.0] * 2400, 24000, root, Event(), sd=SD([SPEAKERS], default=0), com=Com,
                   default_id=lambda: "{speakers}", level=lambda *_: 1.0)
    assert seen and seen[0] is not threading.current_thread()
    with pytest.raises(PreviewStopped, match="No headphones"):    # failures still reach the caller
        mix_route.play([0.0] * 2400, 24000, root, Event(), sd=SD([CABLE], default=0), com=Com,
                       default_id=lambda: "{cable}")


def _endpoint(name, db=-12.0, muted=False):
    from desktop.windows.core_audio import Endpoint
    return Endpoint("{id}", name, db, muted)


def test_cable_level_is_the_cable_slider_only_while_bgfx_is_live(tmp_path):
    headset, cable = "Headphones (USB Headset)", "CABLE Input (VB-Audio Virtual Cable)"
    root = _root(tmp_path, {"bgfx": True}, live=True, target=headset)
    level = mix_route.cable_level
    assert level(root, headset, lambda: _endpoint(cable)) == pytest.approx(10 ** (-12 / 20))
    assert level(root, headset, lambda: _endpoint(cable, 0.0)) == 1.0
    assert level(root, headset, lambda: _endpoint(cable, muted=True)) == 0.0             # muted with it
    assert level(root, headset, lambda: _endpoint(headset)) == 1.0      # bgfx gave the default back
    assert level(root, headset, lambda: None) == 1.0                 # every output unplugged
    assert level(root, cable, lambda: 1 / 0) == 1.0               # never asked for the cable itself
    (root / "bgfx-ready").unlink()
    assert level(root, headset, lambda: 1 / 0) == 1.0                # bgfx not live: Windows asked nothing


def test_the_preview_follows_the_cable_slider_in_its_samples(tmp_path):
    """No per-app volume is written: Windows would keep it for the tray's Python afterwards."""
    import array

    root = _root(tmp_path, {"bgfx": True}, live=True, target="Headphones (USB Headset)")
    sd = SD([CABLE, SPEAKERS, HEADSET], default=0)
    gains = iter([0.5, 0.5, 0.25] + [0.25] * 100)
    _play(root, sd, seconds=.2, level=lambda root, name: next(gains))
    pcm = array.array("f", bytes(sd.streams[0].data))
    assert len(pcm) == 4800
    assert pcm[0] == pytest.approx(0.05) and pcm[-1] == pytest.approx(0.025)    # moved while it played
    sd = SD([CABLE, SPEAKERS, HEADSET], default=0)
    _play(root, sd, seconds=.1, level=lambda root, name: 1 / 0)                  # unreadable: full level
    assert array.array("f", bytes(sd.streams[0].data))[0] == pytest.approx(0.1)
