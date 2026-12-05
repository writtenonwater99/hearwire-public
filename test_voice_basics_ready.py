import numpy as np

import listener
from desktop.windows.capture import FRAME_SAMPLES, READY_HZ, SAMPLE_RATE, ReplyVAD
from test_windows_talk import FakeDesk


def test_reply_waits_for_input_and_keeps_first_words_at_the_cue():
    desk = FakeDesk(consent=True)
    desk.tick(0)
    desk.window()
    first_word = b"\0\x10" * FRAME_SAMPLES
    frames = []
    original_beep = desk.talk.beep

    def beep(opening):
        original_beep(opening)
        if opening:
            frames.append(first_word)

    def drain():
        pending = frames[:]
        frames.clear()
        return pending

    desk.drain = drain
    desk.talk.beep = beep
    desk.tick(.1)
    desk.tick(.5)
    assert desk.log == [("open",)]
    frames.append(bytes(len(first_word)))
    capture = desk.talk.capture
    desk.tick(.6)
    assert desk.log[:3] == [("open",), ("cue", True), ("icon", True)]
    vad = capture.vad          # a finished capture lets go of its detector; keep what it heard
    desk.tick(.7)
    assert first_word in vad.frames
    assert ("utterance", "thread", "window") in desk.log


def test_failed_open_never_signals_ready():
    desk = FakeDesk(consent=True)

    def unavailable():
        raise OSError("unavailable")

    desk.talk.mic = unavailable
    desk.tick(0)
    desk.window()
    desk.tick(.1)
    desk.tick(.5)
    assert not desk.talk.capture
    assert ("icon", True) not in desk.log
    assert ("cue", True) not in desk.log
    assert any(row[0] == "notice" and "Microphone unavailable" in row[1] for row in desk.log)


def test_ready_tone_with_harmonics_cannot_open_a_reply(monkeypatch):
    class Detector:
        def prob(self, samples):
            return float(np.sqrt(np.mean(samples ** 2)) > .12)

    monkeypatch.setattr(listener, "Vad", lambda threshold: Detector())
    vad = ReplyVAD()
    vad.suppress_cue(buffered_frames=0)
    t = np.arange(12 * FRAME_SAMPLES) / SAMPLE_RATE
    tone = sum(.25 * np.sin(2 * np.pi * READY_HZ * harmonic * t) for harmonic in (1, 2, 3))
    tone[t >= .20] = 0
    for frame in np.split((tone * 32767).astype("<i2"), 12):
        vad.feed(frame.tobytes())
    assert not vad.started and not vad.frames


def test_voice_on_cue_is_preserved_when_speech_continues_afterward(monkeypatch):
    scored = []

    def prob(samples):
        scored.append(samples.copy())
        return 1.0

    from types import SimpleNamespace

    monkeypatch.setattr(listener, "Vad", lambda threshold: SimpleNamespace(prob=prob))
    vad = ReplyVAD()
    vad.suppress_cue(buffered_frames=1)
    frames = [bytes((i, 0)) * FRAME_SAMPLES for i in range(11)]
    for frame in frames[:-3]:
        vad.feed(frame)
    assert not scored and not vad.started
    for frame in frames[-3:]:
        vad.feed(frame)
    assert vad.started and vad.frames == frames
    assert [int(samples[0] * 32768) for samples in scored] == [8, 9, 10]
