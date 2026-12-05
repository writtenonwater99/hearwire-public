import io
import sys
import wave
from types import SimpleNamespace

import pytest

from desktop.windows import capture


QUIET = bytes(capture.FRAME_BYTES)
VOICE = b"\x00\x40" * capture.FRAME_SAMPLES


def test_hotkey_polls_only_current_chord(monkeypatch):
    keys = {0x11: -32768, 0x12: -32768, 0x20: 1}
    user32 = SimpleNamespace(GetAsyncKeyState=keys.__getitem__)
    monkeypatch.setattr(capture.ctypes, "windll", SimpleNamespace(user32=user32), raising=False)
    hotkey = capture.Hotkey()
    assert not hotkey.held()
    keys[0x20] = -32767
    assert hotkey.held()
    keys[0x12] = 0
    assert not hotkey.held()


@pytest.fixture
def stream(monkeypatch):
    events = []
    def create(**kwargs):
        assert (kwargs["samplerate"], kwargs["channels"], kwargs["dtype"], kwargs["blocksize"]) == (
            16000, 1, "int16", 512)
        stream.callback = kwargs["callback"]
        return SimpleNamespace(start=lambda: events.append("start"), abort=lambda: events.append("abort"),
                               close=lambda: events.append("close"))
    stream = SimpleNamespace(RawInputStream=create, events=events)
    monkeypatch.setitem(sys.modules, "sounddevice", stream)
    return stream


def test_microphone_drains_copies_and_discards_on_close(stream):
    mic = capture.Microphone()
    buf = bytearray(VOICE)
    stream.callback(buf, 512, None, False)
    buf[:] = QUIET
    stream.callback(buf, 512, None, False)
    assert mic.drain() == [VOICE, QUIET]
    assert mic.drain() == []
    stream.callback(buf, 512, None, False)
    mic.close()
    stream.callback(buf, 512, None, False)
    mic.close()
    assert mic.drain() == []
    assert stream.events == ["start", "abort", "close"]


@pytest.mark.parametrize("status", [True, False])
def test_discontinuous_capture_fails_closed(stream, monkeypatch, status):
    monkeypatch.setattr(capture, "MAX_FRAMES", 1)
    mic = capture.Microphone()
    stream.callback(VOICE, 512, None, False)
    if status:
        mic.drain()
    stream.callback(VOICE, 512, None, status)
    with pytest.raises(OSError):
        mic.drain()
    mic.close()


def test_pcm_wav_header_content_and_limit(monkeypatch):
    monkeypatch.setattr(capture, "MAX_FRAMES", 2)
    with wave.open(io.BytesIO(capture.pcm_wav([VOICE, QUIET]))) as wav:
        assert (wav.getframerate(), wav.getsampwidth(), wav.getnchannels()) == (16000, 2, 1)
        assert wav.readframes(1024) == VOICE + QUIET
    for invalid in ([VOICE] * 3, [b"x"]):
        with pytest.raises(ValueError):
            capture.pcm_wav(invalid)


@pytest.fixture
def vad(monkeypatch):
    import listener
    detector = SimpleNamespace(prob=lambda samples: float(samples[0]))
    monkeypatch.setattr(listener, "Vad", lambda threshold: detector)
    return capture.ReplyVAD()


def test_reply_onset_preroll_and_end_silence(vad):
    for frame in [QUIET] * 50 + [VOICE, QUIET, VOICE, VOICE]:
        vad.feed(frame)
    assert not vad.started and vad.frames == []
    vad.feed(VOICE)
    assert vad.started and vad.frames == [QUIET] * 7 + [VOICE, QUIET] + [VOICE] * 3
    for frame in [QUIET] * 21 + [VOICE] + [QUIET] * 21:
        vad.feed(frame)
    assert not vad.finished
    vad.feed(QUIET)
    assert vad.finished
    count = len(vad.frames)
    vad.feed(VOICE)
    assert len(vad.frames) == count


def test_reply_duration_cap(vad, monkeypatch):
    monkeypatch.setattr(capture, "MAX_FRAMES", 20)
    for _ in range(25):
        vad.feed(VOICE)
    assert vad.finished and len(vad.frames) == 20


def test_open_close_tones(monkeypatch):
    calls = []
    monkeypatch.setitem(sys.modules, "winsound", SimpleNamespace(Beep=lambda *args: calls.append(args)))
    capture.cue(True)
    capture.cue(False)
    assert calls == [(880, 80), (440, 80)]
