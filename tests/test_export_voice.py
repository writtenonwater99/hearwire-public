import hashlib
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

import pocket_english
from export_voice import export_voice, render_kokoro_prompt


@pytest.fixture
def export_model(monkeypatch):
    def write_state(state, destination):
        Path(destination).write_bytes(state)

    monkeypatch.setitem(sys.modules, "pocket_tts", SimpleNamespace(export_model_state=write_state))
    return SimpleNamespace(has_voice_cloning=True, get_state_for_audio_prompt=lambda path: path.read_bytes())


def test_export_does_not_replace_existing_voice(tmp_path, export_model):
    sample = tmp_path / "prompt.wav"
    sample.write_bytes(b"first")
    destination = tmp_path / "voices" / "candidate.safetensors"

    assert export_voice(export_model, sample, destination) == destination
    sample.write_bytes(b"second")
    with pytest.raises(FileExistsError):
        export_voice(export_model, sample, destination)
    assert destination.read_bytes() == b"first"


def test_unreadable_state_is_not_published(tmp_path, export_model):
    sample = tmp_path / "prompt.wav"
    sample.write_bytes(b"audio")
    destination = tmp_path / "candidate.safetensors"

    def load(path):
        if path != sample:
            raise ValueError("cannot reload state")
        return sample.read_bytes()

    export_model.get_state_for_audio_prompt = load
    with pytest.raises(ValueError, match="cannot reload"):
        export_voice(export_model, sample, destination)
    assert list(tmp_path.iterdir()) == [sample]


def test_kokoro_prompt_uses_per_voice_speed():
    def create(text, *, voice, speed, lang):
        return text, voice, speed, lang

    model = SimpleNamespace(get_voice_style={"one": 10, "two": 20}.__getitem__, create=create)
    assert render_kokoro_prompt(model, "Hello.", {"one": .75, "two": .25}, "en-gb",
                                {"prompt_speed": 1.3}) == ("Hello.", 12.5, 1.3, "en-gb")


# Authoring-only cloning loader


@pytest.fixture
def fake_pocket(tmp_path, monkeypatch):
    import yaml

    weights = tmp_path / "cloning.safetensors"
    weights.write_bytes(b"cloning weights")
    monkeypatch.setattr(pocket_english, "CLONING_WEIGHTS",
                        ("db04f0e653473e5c7333c69686ac92b7460b0c1d", len(b"cloning weights"),
                         hashlib.sha256(b"cloning weights").hexdigest()))
    config = yaml.safe_dump({"weights_path": "hf://kyutai/pocket-tts/x@db04f0e6",
                             "weights_path_without_voice_cloning": "hf://kyutai/other/x",
                             "flow_lm": {"lookup_table": {"tokenizer_path": "hf://tok"}}}).encode()
    monkeypatch.setattr(pocket_english, "CONFIG_SHA256", hashlib.sha256(config).hexdigest())
    monkeypatch.setattr(pocket_english, "files", lambda package: SimpleNamespace(
        joinpath=lambda name: SimpleNamespace(read_bytes=lambda: config)))
    monkeypatch.setattr(pocket_english, "verified_assets",
                        lambda *a, **k: {"model.safetensors": "playback.safetensors", "tokenizer.json": "tok.json"})
    loaded = []

    class TTSModel:
        @staticmethod
        def load_model(config, temp):
            loaded.append(yaml.safe_load(Path(config).read_text()))
            model = SimpleNamespace(has_voice_cloning=state["cloning"])
            return model

    state = {"cloning": True}
    monkeypatch.setitem(sys.modules, "pocket_tts", SimpleNamespace(TTSModel=TTSModel))
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    return SimpleNamespace(weights=weights, loaded=loaded, state=state)


def test_cloning_loader_needs_explicit_pinned_weights(fake_pocket, tmp_path):
    with pytest.raises(RuntimeError, match="--cloning-weights"):
        pocket_english.load_english_model(require_cloning=True)
    with pytest.raises(ValueError, match="only used for voice export"):
        pocket_english.load_english_model(cloning_weights=fake_pocket.weights)
    wrong = tmp_path / "wrong.safetensors"
    wrong.write_bytes(b"cloning weightz")
    with pytest.raises(OSError, match="do not match"):
        pocket_english.load_english_model(require_cloning=True, cloning_weights=wrong)
    with pytest.raises(FileNotFoundError):
        pocket_english.load_english_model(require_cloning=True, cloning_weights=tmp_path / "missing")
    with pytest.raises(ValueError, match="local file"):
        pocket_english.load_english_model(require_cloning=True, cloning_weights="hf://kyutai/pocket-tts/x")
    assert fake_pocket.loaded == []

    model = pocket_english.load_english_model(require_cloning=True, cloning_weights=fake_pocket.weights)
    config = fake_pocket.loaded[-1]
    assert model.has_voice_cloning is True and os.environ["HF_HUB_OFFLINE"] == "1"
    assert config["weights_path"] == str(fake_pocket.weights.absolute())
    assert "weights_path_without_voice_cloning" not in config
    assert config["flow_lm"]["lookup_table"]["tokenizer_path"] == "tok.json"
    fake_pocket.state["cloning"] = False
    with pytest.raises(RuntimeError, match="did not enable voice cloning"):
        pocket_english.load_english_model(require_cloning=True, cloning_weights=fake_pocket.weights)


def test_default_playback_never_uses_cloning_weights(fake_pocket):
    model = pocket_english.load_english_model()
    assert model.has_voice_cloning is False
    assert fake_pocket.loaded[-1]["weights_path"] == "playback.safetensors"


def test_cloning_pin_is_the_official_file():
    assert pocket_english.CLONING_WEIGHTS == (
        "db04f0e653473e5c7333c69686ac92b7460b0c1d", 219029196,
        "bc96b82436c5ec00d3118ef3b01bc3358423e1766ecae3dca0aeea84789e7d74")


def test_export_cli_requires_cloning_weights(monkeypatch, capsys):
    import export_voice

    monkeypatch.setattr(sys, "argv", ["export_voice.py", "prompt.wav", "--output", "x.safetensors"])
    with pytest.raises(SystemExit) as exc:
        export_voice.main()
    assert exc.value.code == 2 and "--cloning-weights" in capsys.readouterr().err
