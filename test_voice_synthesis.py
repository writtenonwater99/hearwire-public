from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace
import sys
import wave

import numpy as np
import pytest

import phone
from test_speaker_fakes import load_speaker, make_speaker


class Library:
    def configured_state_path(self, path):
        return path

    def resolve(self, job, *, announcement, announce_agent):
        if announcement and not announce_agent:
            return "bella"
        return job.get("agent", job.get("source", "bella"))

    def state_path(self, name, *, download):
        assert download is False
        if name == "missing":
            raise FileNotFoundError(name)
        return Path(name + ".safetensors")

    def entry(self, name):
        return {"gain_db": -6}


class Pocket:
    def __init__(self):
        self.loads = []
        self.calls = []

    def get_state_for_audio_prompt(self, path):
        self.loads.append(path.stem)
        return path.stem

    def generate_audio_stream(self, state, text):
        self.calls.append((state, text))
        if state == "bad":
            raise ValueError("incompatible state")
        yield np.ones(200, np.float32)


@pytest.fixture
def engine(tmp_path, monkeypatch):
    mod = load_speaker(tmp_path, monkeypatch)
    sp = make_speaker(mod)
    del sp._synth_stream
    sp.engine = "pocket"
    sp.pocket = Pocket()
    sp.pocket_gain = 1
    sp.pocket_state = "legacy"
    sp.voice_library = Library()
    sp._states = OrderedDict()
    return sp


def test_speaker_job_and_name_switch(engine):
    for session, voice in [("1", "heart"), ("2", "emma")]:
        engine.speak(dict(session=session, agent=voice, source="codex", title="Search", text="Hello"))
    engine.c["switch_name_agent_voice"] = False
    engine.speak(dict(session="3", source="heart", title="Search", text="Again"))
    assert engine.pocket.calls == [("heart", "Search."), ("heart", "Hello"),
                                   ("emma", "Search."), ("emma", "Hello"),
                                   ("legacy", "Search."), ("heart", "Again")]


def test_state_lru_and_gain(engine):
    for name in "a b c d a e b".split():
        [audio] = engine._synth_piece("hi", voice=name)
        assert np.allclose(audio, 10 ** (-6 / 20))
    assert engine.pocket.loads == ["a", "b", "c", "d", "e", "b"]
    assert list(engine._states) == ["d", "a", "e", "b"]


def test_hot_replaced_voice_uses_new_state_and_gain(engine, monkeypatch):
    row = {"sha256": "initial", "gain_db": 0}
    monkeypatch.setattr(engine.voice_library, "entry", lambda name: dict(row))
    monkeypatch.setattr(engine.voice_library, "state_path", lambda name, download: Path(row["sha256"]))
    [first] = engine._synth_piece("hi", voice="diana")
    row.update(sha256="replacement", gain_db=-6)
    [second] = engine._synth_piece("hi", voice="diana")
    assert engine.pocket.loads == ["initial", "replacement"]
    assert np.allclose(first, 1) and np.allclose(second, 10 ** (-6 / 20))


def test_selected_voice_loads_when_bella_uses_kokoro(engine, monkeypatch):
    pocket = engine.pocket
    del engine.pocket
    engine.engine = "kokoro"
    engine.c["engine"] = "pocket"
    monkeypatch.setattr(engine, "_load_pocket_model", lambda: pocket)
    voice = engine._job_voice({"source": "emma"})
    assert voice == "emma"
    assert len(list(engine._synth_piece("hi", voice=voice))) == 1
    assert pocket.calls == [("emma", "hi")]


@pytest.mark.parametrize("voice", ["missing", "bad"])
def test_missing_or_bad_state_fallback_is_only_for_normal_jobs(engine, voice):
    list(engine._synth_piece("normal", voice=voice))
    assert engine.pocket.calls[-1] == ("legacy", "normal")
    with pytest.raises((FileNotFoundError, ValueError)):
        list(engine._synth_piece("preview", voice=voice, strict=True))
    assert ("legacy", "preview") not in engine.pocket.calls


def test_custom_bella_path_and_checkpoint(engine, tmp_path, monkeypatch):
    path = tmp_path / "my-voice.safetensors"
    path.touch()
    engine.c["pocket_voice"] = str(path)
    engine.preview_only = False
    model = engine.pocket
    calls = []
    def load(**options):
        calls.append(options)
        return model
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(set_num_threads=lambda _: None))
    monkeypatch.setattr("pocket_english.load_english_model", load)
    engine._load_pocket()
    assert calls == [dict(temp=engine.c["pocket_temperature"])]
    assert engine.pocket_state == "my-voice"


def test_preview_reuses_engine_and_renders_explicit_voice(engine, tmp_path, monkeypatch):
    created = []
    def create(**kwargs):
        created.append(kwargs)
        return engine
    monkeypatch.setattr(phone.speaker, "Speaker", create)
    monkeypatch.setattr(phone, "_preview_engine", None)
    def ffmpeg(args, **kwargs):
        if "-c:a" in args:
            assert args[args.index("-c:a") + 1] == "aac"
            assert "loudnorm" in args[args.index("-af") + 1]
            Path(args[-1]).write_bytes(b"clip")
        return SimpleNamespace(stderr=b'{"input_i":"-20","input_tp":"-6"}')
    monkeypatch.setattr(phone.subprocess, "run", ffmpeg)
    destination = tmp_path / "preview.m4a"
    for voice in ("one", "two"):
        phone.render_voice_preview(engine.voice_library, voice, destination)
    assert destination.read_bytes() == b"clip"
    assert engine.last_session is None
    assert [v for v, _ in engine.pocket.calls] == ["one", "two"]
    assert created == [dict(headless=True, voice_library=engine.voice_library, preview_only=True)]
    with pytest.raises(FileNotFoundError):
        phone.render_voice_preview(engine.voice_library, "missing", destination)
    assert destination.read_bytes() == b"clip"

    phone.render(engine, dict(source="three", text="Normal job"), destination, None)
    assert engine.pocket.calls[-1] == ("three", "Normal job")


def test_local_wav_preview_needs_no_ffmpeg(engine, tmp_path, monkeypatch):
    monkeypatch.setattr(phone.speaker, "Speaker", lambda **kwargs: engine)
    monkeypatch.setattr(phone, "_preview_engine", None)
    def unexpected():
        pytest.fail("WAV previews do not use FFmpeg")
    monkeypatch.setattr(phone, "ffmpeg_path", unexpected)

    destination = tmp_path / "preview.wav"
    phone.render_voice_preview(engine.voice_library, "emma", destination)
    with wave.open(str(destination), "rb") as clip:
        assert (clip.getnchannels(), clip.getsampwidth(), clip.getframerate()) == (1, 2, 24000)
        assert clip.getnframes() >= 200
