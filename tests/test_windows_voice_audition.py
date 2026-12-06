"""Settings > Voice: Play reaches Bella's listening output, never the Windows default, and never saves.

A real AAC-in-MP4 preview is encoded here with Windows' own Media Foundation encoder, served by the
loopback fixture hub, fetched by the real RemoteBackend, decoded by clip_decode and handed to
mix_route with a file-backed PortAudio stand-in, so the test hears exactly what the listener would.
Windows' default is the virtual cable and Bella's output is a USB headset, a typical desk PC setup.
Nothing opens a real device, microphone or hub.
"""
import array
import ctypes as c
from ctypes import wintypes as w
import json
import math
import os
from pathlib import Path
from threading import Event, Thread
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows Media Foundation")

TONES = {"bella": 330.0, "heart": 550.0, "clara": 770.0, "diana": 990.0}
RATE = 48000


@pytest.fixture(autouse=True)
def no_real_playback(monkeypatch):
    """MFPlay would play on the real Windows default endpoint: no test here may reach it."""
    from desktop.windows import preview

    monkeypatch.setattr(preview, "play_clip", Mock(side_effect=AssertionError("real MFPlay playback")))


# A real playable payload ------------------------------------------------------------------------

def encode_m4a(path, hz, seconds=0.6, rate=RATE, channels=2):
    """Write a sine at hz as AAC in MP4 with the Windows Media Foundation encoder."""
    from desktop.windows.accessibility import Guid, method
    from desktop.windows.tray import _bind

    g = Guid.parse
    major, sub = g("48eba18e-f8c9-4687-bf11-0a74c9f96a8f"), g("f7e34c9a-42e8-4714-b74b-cb29d72c35e5")
    audio = g("73647561-0000-0010-8000-00aa00389b71")
    aac, pcm = g("00001610-0000-0010-8000-00aa00389b71"), g("00000001-0000-0010-8000-00aa00389b71")
    bits, srate = g("f2deb57f-40fa-4764-aa33-ed4f2d1ff669"), g("5faeeae7-0290-4c31-9e8a-c534f68d9dba")
    chans, avg = g("37e48bf5-645e-4c5b-89de-ada9e29b696a"), g("1aab75c8-cfef-451c-ab95-ac034b8e1731")
    align = g("322de230-9eeb-43bd-ab7a-ff412251541d")
    plat, rw = c.WinDLL("mfplat"), c.WinDLL("mfreadwrite")
    ole = c.WinDLL("ole32")
    _bind(ole, "CoInitializeEx", c.c_long, c.c_void_p, w.DWORD)(None, 0)
    assert _bind(plat, "MFStartup", c.c_long, w.ULONG, w.DWORD)(0x00020070, 0) >= 0
    make_type = _bind(plat, "MFCreateMediaType", c.c_long, c.POINTER(c.c_void_p))
    release = lambda p: p and method(p, 2, w.ULONG)(p)  # noqa: E731

    def media(subtype, values):
        kind = c.c_void_p()
        assert make_type(c.byref(kind)) >= 0
        set_guid = method(kind, 24, c.c_long, c.POINTER(Guid), c.POINTER(Guid))
        set_u32 = method(kind, 21, c.c_long, c.POINTER(Guid), c.c_uint32)
        assert set_guid(kind, c.byref(major), c.byref(audio)) >= 0
        assert set_guid(kind, c.byref(sub), c.byref(subtype)) >= 0
        for key, value in values:
            assert set_u32(kind, c.byref(key), value) >= 0
        return kind

    writer, stream = c.c_void_p(), w.DWORD()
    assert _bind(rw, "MFCreateSinkWriterFromURL", c.c_long, w.LPCWSTR, c.c_void_p, c.c_void_p,
                 c.POINTER(c.c_void_p))(str(path), None, None, c.byref(writer)) >= 0
    out = media(aac, [(bits, 16), (srate, rate), (chans, channels), (avg, 16000)])
    into = media(pcm, [(bits, 16), (srate, rate), (chans, channels), (align, 2 * channels),
                       (avg, rate * 2 * channels)])
    try:
        assert method(writer, 3, c.c_long, c.c_void_p, c.POINTER(w.DWORD))(writer, out, c.byref(stream)) >= 0
        assert method(writer, 4, c.c_long, w.DWORD, c.c_void_p, c.c_void_p)(writer, stream, into, None) >= 0
        assert method(writer, 5, c.c_long)(writer) >= 0
        frames = int(seconds * rate)
        samples = array.array("h", (int(12000 * math.sin(2 * math.pi * hz * (i // channels) / rate))
                                    for i in range(frames * channels)))
        raw = samples.tobytes()
        buffer, sample = c.c_void_p(), c.c_void_p()
        assert _bind(plat, "MFCreateMemoryBuffer", c.c_long, w.DWORD, c.POINTER(c.c_void_p))(
            len(raw), c.byref(buffer)) >= 0
        data = c.POINTER(c.c_ubyte)()
        method(buffer, 3, c.c_long, c.POINTER(c.POINTER(c.c_ubyte)), c.c_void_p, c.c_void_p)(
            buffer, c.byref(data), None, None)
        c.memmove(data, raw, len(raw))
        method(buffer, 4, c.c_long)(buffer)
        method(buffer, 6, c.c_long, w.DWORD)(buffer, len(raw))
        assert _bind(plat, "MFCreateSample", c.c_long, c.POINTER(c.c_void_p))(c.byref(sample)) >= 0
        method(sample, 42, c.c_long, c.c_void_p)(sample, buffer)
        method(sample, 36, c.c_long, c.c_longlong)(sample, 0)
        method(sample, 38, c.c_long, c.c_longlong)(sample, int(seconds * 10_000_000))
        assert method(writer, 6, c.c_long, w.DWORD, c.c_void_p)(writer, stream, sample) >= 0
        assert method(writer, 11, c.c_long)(writer) >= 0
        release(sample)
        release(buffer)
    finally:
        release(out)
        release(into)
        release(writer)
    return Path(path).read_bytes()


def dominant_hz(samples, rate):
    """The tone's pitch, from zero crossings over the steady middle of the clip."""
    middle = samples[len(samples) // 4: 3 * len(samples) // 4]
    crossings = sum(1 for a, b in zip(middle, middle[1:]) if (a < 0) != (b < 0))
    return crossings * rate / (2 * len(middle))


@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    folder = tmp_path_factory.mktemp("clips")
    return {name: encode_m4a(folder / f"{name}.m4a", hz) for name, hz in TONES.items()}


# A file-backed PortAudio and the laptop's devices ----------------------------------------------

class Sink:
    """sounddevice stand-in: Windows default is CABLE Input, Bella plays on USB Headset."""

    DEVICES = [
        {"name": "CABLE Input (VB-Audio Virtual Cable)", "hostapi": 0, "max_output_channels": 2},
        {"name": "Headphones (USB Headset)", "hostapi": 0, "max_output_channels": 2},
        {"name": "Speakers (Realtek(R) Audio)", "hostapi": 0, "max_output_channels": 2},
    ]
    default = SimpleNamespace(device=(None, 0), hostapi=0)

    def __init__(self, folder):
        self.folder, self.streams, self.wrote = Path(folder), [], Event()
        self.realtime = False        # True: each write takes as long as it would on a real device

    def query_devices(self, index=None, kind=None):
        if kind == "output":
            return dict(self.DEVICES[0], index=0)
        return self.DEVICES if index is None else self.DEVICES[index]

    def _terminate(self):          # PortAudio rescan: allowed only while no tray mic is open
        self.rescans = getattr(self, "rescans", 0) + 1

    def _initialize(self):
        pass

    def query_hostapis(self, index=None):
        apis = [{"name": "Windows WASAPI", "devices": [0, 1, 2], "default_output_device": 0}]
        return apis if index is None else apis[index]

    def WasapiSettings(self, **options):
        return options

    def RawOutputStream(self, *, samplerate, channels, dtype, device, **extra):
        sink = self

        class Stream:
            def __init__(self):
                self.device, self.rate, self.extra = device, samplerate, extra
                self.name = sink.DEVICES[device]["name"]      # the endpoint it opened, as named then
                self.pcm, self.ended = array.array("f"), None
                self.file = sink.folder / f"stream-{len(sink.streams)}-{device}.f32"
                sink.streams.append(self)

            def start(self):
                pass

            def write(self, data):
                if sink.realtime:
                    time.sleep(len(data) / 4 / self.rate)
                self.pcm.frombytes(bytes(data))
                with open(self.file, "ab") as out:
                    out.write(bytes(data))
                sink.wrote.set()

            def stop(self):
                self.ended = "stop"

            def abort(self):
                self.ended = "abort"

            def close(self):
                pass

        return Stream()


@pytest.fixture
def rig(tmp_path, monkeypatch):
    """A local speaker folder configured as the laptop: output USB Headset, bgfx live on the cable."""
    import audio_route
    from desktop.windows import mix_route

    root = tmp_path / "speaker"
    root.mkdir()
    (root / "speaker.py").write_text("")
    # config.json: conftest points HEARWIRE_CONFIG (the local override) at an empty file.
    (root / "config.json").write_text(json.dumps({"output_device": "USB Headset", "bgfx": True}))
    sink = Sink(tmp_path)
    monkeypatch.setattr(audio_route, "live", lambda _root: True)
    monkeypatch.setattr(audio_route, "read_target", lambda _root: {"id": "headset", "name": "Headphones (USB Headset)"})
    monkeypatch.setattr(mix_route, "default_render_id", lambda: "cable")
    cable = SimpleNamespace(id="cable", name="CABLE Input (VB-Audio Virtual Cable)", gain=1.0)
    monkeypatch.setattr(mix_route.core_audio, "default_render", lambda details=True: cable)
    return SimpleNamespace(root=root, sink=sink)


# Decoder ----------------------------------------------------------------------------------------

def test_decoder_turns_each_real_preview_into_its_own_line(clips):
    from desktop.windows.clip_decode import decode

    for name, hz in TONES.items():
        samples, rate = decode(clips[name])
        assert rate == RATE and 0.5 * RATE < len(samples) < 0.8 * RATE, name
        assert abs(dominant_hz(samples, rate) - hz) < 15, name
        assert 0.2 < max(abs(v) for v in samples) < 0.5, name   # 12000/32768 ≈ 0.37, stereo averaged


def test_decoder_refuses_a_broken_clip_and_honors_stop(clips):
    from desktop.windows.clip_decode import DecodeError, decode

    with pytest.raises(DecodeError):
        decode(b"\0\0\0\x18ftypM4A " + b"\0" * 64)
    stop = Event()
    stop.set()
    assert decode(clips["bella"], stop) == (None, 0)


# The real route: backend -> decoder -> mix_route -> USB Headset ----------------------------------

def make_app(backend, root, sink, monkeypatch):
    """The App's audition plumbing only (no Tk): preview_voice, stop_preview and the shared worker."""
    from desktop.windows import app as module, mix_route

    real_play = mix_route._play
    monkeypatch.setattr(mix_route, "_play", lambda *args, **kwargs: real_play(*args, sd=sink, **kwargs))
    app = module.App.__new__(module.App)
    app.preview, app.preview_id, app.windows, app.relay = None, None, {}, False
    app.backend = module.LocalBackend.__new__(module.LocalBackend)
    app.backend.speaker_root = root
    app.root = SimpleNamespace(call_soon=lambda callback: callback())
    app.talk = SimpleNamespace(capture=None)
    app.mic_active, app.wake = False, None
    return app


class Settings:
    def __init__(self, backend):
        self.backend, self.failures, self.changes, self.routes = backend, [], 0, []

    def alive(self):
        return True

    def preview_changed(self):
        self.changes += 1

    def preview_failed(self, voice, exc):
        self.failures.append((voice.id, exc))

    def route_shown(self, voice, route):
        self.routes.append((voice.id, route))


def finish(app, seconds=10):
    deadline = time.monotonic() + seconds
    while app.preview_id is not None and time.monotonic() < deadline:
        time.sleep(0.02)
    assert app.preview_id is None


@pytest.fixture
def served(clips):
    """The loopback fixture hub, serving real m4a previews for every installed voice."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from desktop.windows.backend import RemoteBackend

    hub = SimpleNamespace(reads=[], writes=[], missing=set(), unavailable=set(), slow=Event())
    hub.slow.set()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def reply(self, body, status=200, kind="application/json"):
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            hub.reads.append(self.path)
            parts = self.path.split("/")
            if len(parts) == 5 and parts[:3] == ["", "v1", "voices"] and parts[4] == "preview.m4a":
                hub.slow.wait(5)
                name = parts[3]
                if name in hub.unavailable:
                    return self.reply(b'{"code": "voice_unavailable"}', 503)
                if name in clips and name not in hub.missing:
                    return self.reply(clips[name], kind="audio/mp4")
                return self.reply(b'{"code": "not_found"}', 404)
            self.reply(b"{}", 404)

        def do_POST(self):
            hub.writes.append(self.path)
            self.reply(b"{}", 500)

        do_PUT = do_POST

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        thread.start()
        hub.backend = RemoteBackend(f"http://127.0.0.1:{server.server_port}", "fixture", local=True)
        try:
            yield hub
        finally:
            hub.slow.set()
            server.shutdown()
            thread.join()


def voice(name):
    from desktop.windows.voice_settings import Voice

    return Voice(name, name.title(), "", True, f"/v1/voices/{name}/preview.m4a")


def test_play_steps_through_voices_on_usb_headset_not_the_cable_and_never_writes(rig, served, monkeypatch):
    app = make_app(served.backend, rig.root, rig.sink, monkeypatch)
    settings = Settings(served.backend)
    for name in ("bella", "heart", "diana", "clara"):
        before = len(rig.sink.streams)
        app.preview_voice(settings, voice(name))
        assert app.preview_id == name
        finish(app)
        assert not settings.failures, settings.failures
        stream = rig.sink.streams[before]
        assert len(rig.sink.streams) == before + 1
        assert Sink.DEVICES[stream.device]["name"] == "Headphones (USB Headset)", name
        assert stream.ended == "stop", name               # played out, not cut
        heard = array.array("f", stream.file.read_bytes())
        assert heard == stream.pcm and abs(dominant_hz(heard, stream.rate) - TONES[name]) < 15, name
        assert settings.routes[-1][0] == name and settings.routes[-1][1].honored
        assert settings.routes[-1][1].wanted == "USB Headset"
    assert not settings.failures
    assert not served.writes                                # Play never selects or saves a voice
    assert served.reads == [f"/v1/voices/{name}/preview.m4a" for name in ("bella", "heart", "diana", "clara")]
    assert all(Sink.DEVICES[s.device]["name"] != Sink.DEVICES[0]["name"] for s in rig.sink.streams)


def test_stop_and_switch_mid_play_silence_the_first_voice(rig, served, monkeypatch):
    from desktop.windows import mix_route

    monkeypatch.setattr(mix_route, "BLOCK_S", 0.005)
    real_write = Sink.RawOutputStream

    def paced(self, **kwargs):
        stream = real_write(self, **kwargs)
        write = stream.write
        stream.write = lambda data: (time.sleep(0.004), write(data))
        return stream

    monkeypatch.setattr(Sink, "RawOutputStream", paced)
    app = make_app(served.backend, rig.root, rig.sink, monkeypatch)
    settings = Settings(served.backend)
    app.preview_voice(settings, voice("bella"))
    assert rig.sink.wrote.wait(5)
    app.preview_voice(settings, voice("heart"))            # switching stops Bella, then plays Heart
    assert app.preview_id == "heart"
    finish(app)
    first, second = rig.sink.streams
    assert first.ended == "abort" and len(first.pcm) < 0.5 * RATE
    assert second.ended == "stop" and abs(dominant_hz(second.pcm, second.rate) - TONES["heart"]) < 15
    rig.sink.wrote.clear()
    app.preview_voice(settings, voice("clara"))
    assert rig.sink.wrote.wait(5)
    app.preview_voice(settings, voice("clara"))            # the same row's Stop
    assert app.preview_id is None
    deadline = time.monotonic() + 5
    while rig.sink.streams[-1].ended is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert rig.sink.streams[-1].ended == "abort"
    assert not settings.failures and not served.writes


def test_stop_during_download_never_plays_the_late_clip(rig, served, monkeypatch):
    app = make_app(served.backend, rig.root, rig.sink, monkeypatch)
    settings = Settings(served.backend)
    served.slow.clear()
    app.preview_voice(settings, voice("bella"))
    deadline = time.monotonic() + 5
    while not served.reads and time.monotonic() < deadline:
        time.sleep(0.01)
    app.stop_preview()
    served.slow.set()
    app.preview.executor.submit(lambda: None).result(5)    # the worker has drained
    assert not rig.sink.streams and not settings.failures


def test_misreported_and_failing_voices_say_why(rig, served, monkeypatch):
    from desktop.windows import mix_route
    from desktop.windows.backend import SettingError

    app = make_app(served.backend, rig.root, rig.sink, monkeypatch)
    settings = Settings(served.backend)
    served.missing.add("heart")          # listed as installed, but the hub no longer has it
    served.unavailable.add("clara")
    for name in ("heart", "clara"):
        app.preview_voice(settings, voice(name))
        finish(app)
    (_, gone), (_, broken) = settings.failures
    assert isinstance(gone, SettingError) and gone.status == 404
    assert isinstance(broken, SettingError) and broken.code == "voice_unavailable"
    (rig.root / "speaking").write_text("")
    app.preview_voice(settings, voice("bella"))             # Bella is talking: no preview over her
    finish(app)
    assert isinstance(settings.failures[-1][1], mix_route.PreviewStopped)
    assert settings.failures[-1][1].quiet
    assert not rig.sink.streams and not served.writes


def test_without_a_local_speaker_play_keeps_the_windows_default(served, monkeypatch, tmp_path, clips):
    from desktop.windows import preview as module

    played = []
    monkeypatch.setattr(module, "play_clip", lambda clip, stop, suffix=".m4a": played.append(clip[4:8]))
    app = make_app(served.backend, tmp_path / "nowhere", Sink(tmp_path), monkeypatch)
    app.backend = Mock(spec=[])                            # a remote hub: no speaker on this PC
    settings = Settings(served.backend)
    app.preview_voice(settings, voice("bella"))
    finish(app)
    assert played == [b"ftyp"] and not settings.failures



def test_headphones_gone_stops_voice_preview(rig, served, monkeypatch):
    import audio_route

    monkeypatch.setattr(rig.sink, "DEVICES", [Sink.DEVICES[0], Sink.DEVICES[2]])   # USB Headset unplugged
    monkeypatch.setattr(audio_route, "read_target", lambda _root: {"id": "spk", "name": Sink.DEVICES[2]["name"]})
    app = make_app(served.backend, rig.root, rig.sink, monkeypatch)
    settings = Settings(served.backend)
    app.preview_voice(settings, voice("heart"))
    finish(app)
    (_, failure), = settings.failures
    assert "usb headset" in str(failure) and "unavailable" in str(failure)
    assert rig.sink.rescans == 1
    assert not rig.sink.streams and not settings.routes and not served.writes


def test_without_portaudio_play_falls_back_to_the_windows_default(rig, served, monkeypatch):
    from desktop.windows import mix_route, preview as module

    played = []
    monkeypatch.setattr(module, "play_clip", lambda clip, stop, suffix=".m4a": played.append(clip[4:8]))
    app = make_app(served.backend, rig.root, rig.sink, monkeypatch)

    def no_portaudio(*_args, **_kwargs):
        raise ImportError("sounddevice")

    monkeypatch.setattr(mix_route, "_play", no_portaudio)
    settings = Settings(served.backend)
    app.preview_voice(settings, voice("clara"))
    finish(app)
    assert played == [b"ftyp"] and not settings.failures and not served.writes
