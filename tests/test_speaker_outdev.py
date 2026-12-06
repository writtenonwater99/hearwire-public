"""config output_device: speak on a named device instead of the Windows default (bgfx.py needs Bella
to bypass the virtual cable it makes the default). Plus bgfx's filter math. No audio hardware."""
import os

import numpy as np
import pytest

from test_speaker_fakes import FakeEngine, FakeSD, load_speaker, make_speaker


class DevSD(FakeSD):
    """FakeSD with a device list: (name, hostapi, outputs)."""

    def __init__(self, devices, appear_after_reinit=None, hostapis=("MME", "Windows WASAPI")):
        super().__init__()
        self.devices = list(devices)
        self.appear = appear_after_reinit
        self.hostapis = hostapis
        self.default = type("D", (), {"hostapi": 0})()

    def query_hostapis(self):
        return [{"name": n, "default_output_device": next((k for k, (_, h, outputs)
                in enumerate(self.devices) if h == i and outputs), -1)}
                for i, n in enumerate(self.hostapis)]

    def WasapiSettings(self, auto_convert=False):
        return ("wasapi", auto_convert)

    def _initialize(self):
        super()._initialize()
        if self.appear:
            self.devices.append(self.appear)
            self.appear = None

    def query_devices(self, device=None, kind=None):
        if kind == "output":
            return {"name": "Fake Default"}
        rows = [{"name": n, "hostapi": h, "max_output_channels": o} for n, h, o in self.devices]
        return rows if device is None else rows[device]


DEVICES = [("Microphone (Fake)", 0, 0), ("Headphones (USB Audio)", 1, 2),
           ("CABLE Input (VB-Audio Virtual C", 0, 8), ("Headphones (USB Audio)", 0, 8)]


@pytest.fixture
def mod(tmp_path, monkeypatch):
    return load_speaker(tmp_path, monkeypatch)


def _speaker(mod, sd, out=None):
    sp = make_speaker(mod, FakeEngine())
    sp.sd = sd
    if out is not None:
        sp.c["output_device"] = out
    return sp


def test_no_setting_opens_the_default(mod):
    sp = _speaker(mod, DevSD(DEVICES))
    sp._open()
    assert sp.sd.kw["device"] == 1


def test_named_device_prefers_wasapi(mod):
    sp = _speaker(mod, DevSD(DEVICES), out="headphones (usb")
    sp._open()
    # index 1 is the WASAPI endpoint: MME numbers devices by position, and that order changes
    # with the Windows default, so an MME index from a stale list can name another device
    assert sp.sd.kw["device"] == 1
    assert sp.sd.kw["extra_settings"] == ("wasapi", True)      # shared mode resamples for us
    assert sp._out_name() == "Headphones (USB Audio)"


def test_named_device_without_wasapi_uses_the_default_host_api(mod):
    sp = _speaker(mod, DevSD(DEVICES, hostapis=("MME", "DirectSound")), out="headphones (usb")
    sp._open()
    assert sp.sd.kw["device"] == 3 and "extra_settings" not in sp.sd.kw


def test_device_plugged_in_later_is_found_after_one_refresh(mod):
    sp = _speaker(mod, DevSD([DEVICES[0], DEVICES[2]], appear_after_reinit=("Headphones (USB Audio)", 1, 2)),
                  out="USB Audio")
    sp._open()
    assert sp.sd.reinits == 1 and sp.sd.kw["device"] == 2


def test_missing_device_leaves_stream_closed_after_refresh(mod):
    sp = _speaker(mod, DevSD(DEVICES[:3]), out="Nonexistent")
    with pytest.raises(mod.audio_route.OutputSelectionError, match="unavailable"):
        sp._open()
    assert sp.sd.opens == 0 and sp.sd.reinits == 1


def test_bgfx_lowpass_passes_low_and_cuts_high():
    import importlib.util, os
    spec = importlib.util.spec_from_file_location("bgfx_under_test",
                                                  os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "core", "bgfx.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)

    def gain(fc, f):
        b, a = m._lowpass(fc, 0.8)
        z = np.exp(-2j * np.pi * f / m.SR * np.arange(3))
        return abs((b @ z) / (a @ z)) ** 2       # two cascaded sections, as the worker runs them

    assert gain(600, 0) == pytest.approx(1.0)
    assert gain(600, 100) > 0.9
    assert gain(600, 5000) < 0.001               # muffled: highs down more than 30 dB
    assert gain(m.OPEN_HZ, 8000) > 0.95          # open: effectively transparent


def test_follow_resolves_each_open_from_live_target_then_default_then_real(mod, monkeypatch, tmp_path):
    route = mod.audio_route
    monkeypatch.setattr(route, "ROOT", tmp_path)
    devices = [("Studio Interface", 1, 2), ("USB Headset", 1, 2), ("CABLE Input", 1, 2)]
    sp = _speaker(mod, DevSD(devices))
    sp.c["bgfx"] = True
    monkeypatch.setattr(route, "_endpoint_ids", lambda sd, indices: {i: sd.devices[i][0] for i in indices})
    route.write_target("USB Headset", "Previous device name", "USB Headset")
    (tmp_path / "bgfx-ready").touch()
    beat = tmp_path / "bgfx-heartbeat"
    beat.touch()
    sp._open()
    assert sp.sd.kw["device"] == 1
    sp._close()
    os.utime(beat, (1, 1))
    sp._open()
    assert sp.sd.kw["device"] == 0
    sp._close()
    sp.sd.devices.reverse()  # cable is now the WASAPI default
    sp._open()
    assert sp.sd.kw["device"] == 1


@pytest.mark.parametrize("pin", ["Nonexistent", "CABLE"])
def test_unsafe_default_with_pin(mod, pin):
    sp = _speaker(mod, DevSD([("CABLE Input", 1, 2), ("Studio Interface", 1, 2)]), out=pin)
    with pytest.raises(mod.audio_route.OutputSelectionError, match="unavailable"):
        sp._open()
    assert sp.sd.opens == 0


def test_only_virtual_outputs_leave_stream_closed(mod):
    sp = _speaker(mod, DevSD([("CABLE In 16ch", 1, 2)]), out="auto")
    with pytest.raises(RuntimeError, match="no real playback"):
        sp._open()
    assert sp.sd.opens == 0
