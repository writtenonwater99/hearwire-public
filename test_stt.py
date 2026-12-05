import io
import sys
import threading
import wave
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

import stt

from suite_support import WAIT_TIMEOUT


def write_pcm(path, rate=16000, channels=1):
    with wave.open(str(path), "wb") as wav:
        wav.setparams((channels, 2, rate, 0, "NONE", ""))
        wav.writeframes(np.array([-32768, 32767, 0, 16384], dtype="<i2").tobytes())


def test_direct_pcm(tmp_path):
    path = tmp_path / "input.wav"
    write_pcm(path)
    signal = stt._decode(path)
    assert signal.dtype == np.float32
    np.testing.assert_array_equal(signal, [-1, 32767 / 32768, 0, 0.5])


@pytest.mark.parametrize(("rate", "channels", "frames"), [(16000, 2, 2), (44100, 1, 2)])
def test_direct_wav_downmix_and_resample(tmp_path, monkeypatch, rate, channels, frames):
    path = tmp_path / "input.wav"
    write_pcm(path, rate=rate, channels=channels)
    monkeypatch.setattr(stt.subprocess, "Popen", lambda *_a, **_kw: pytest.fail("WAV should decode directly"))
    samples = stt._decode(path)
    assert samples.shape == (frames,) and samples.dtype == np.float32
    if channels == 2:
        np.testing.assert_array_equal(samples, [-1 / 65536, 0.25])


@pytest.mark.parametrize("kind", ["other", "short"])
def test_legacy_decoder(tmp_path, monkeypatch, kind):
    path = tmp_path / "legacy.wav"
    write_pcm(path)
    if kind == "other":
        path.write_bytes(b"unknown container")
    if kind == "short":
        path.write_bytes(path.read_bytes()[:-2])

    process = MagicMock()
    process.stdout = io.BytesIO(np.array([0.75], dtype="<f4").tobytes())
    process.wait.return_value = 0
    popen = MagicMock()
    popen.return_value.__enter__.return_value = process
    monkeypatch.setattr(stt.subprocess, "Popen", popen)
    np.testing.assert_array_equal(stt._decode(path), [0.75])
    args = popen.call_args.args[0]
    assert args[args.index("-map"):] == ["-map", "0:a:0", "-t", "121", "-ac", "1", "-ar",
                                         "16000", "-f", "f32le", "pipe:1"]


def test_decoder_bounds_pipe_read_and_terminates_on_overflow(tmp_path, monkeypatch):
    path = tmp_path / "sample.m4a"
    path.touch()
    process = MagicMock()
    process.stdout.read.return_value = bytes(9)
    process.poll.return_value = None
    popen = MagicMock()
    popen.return_value.__enter__.return_value = process
    monkeypatch.setattr(stt.subprocess, "Popen", popen)
    monkeypatch.setattr(stt, "MAX_PCM_BYTES", 8)
    with pytest.raises(ValueError, match="duration"):
        stt._decode(path)
    process.stdout.read.assert_called_once_with(9)
    process.kill.assert_called_once()
    args = popen.call_args.args[0]
    assert args[args.index("-enable_drefs") + 1] == "0"
    assert args[args.index("-protocol_whitelist") + 1] == "file"


def test_prewarm_and_request_share_model(monkeypatch, tmp_path):
    loading = threading.Event()
    release = threading.Event()
    loads = []
    calls = []
    path = tmp_path / "sample.wav"
    write_pcm(path)

    def transcribe(signal, **options):
        calls.append(options)
        return iter([SimpleNamespace(text=" first "), SimpleNamespace(text="second ")]), None

    def load(name, **options):
        loads.append((name, options))
        loading.set()
        assert release.wait(WAIT_TIMEOUT)
        return SimpleNamespace(transcribe=transcribe)

    def resolve(name, local_files_only):
        assert name == "small.en" and local_files_only
        return str(tmp_path)

    (tmp_path / "tokenizer.json").touch()
    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=load))
    monkeypatch.setitem(sys.modules, "faster_whisper.utils", SimpleNamespace(download_model=resolve))
    service = stt.SpeechToText(device="cpu")
    with ThreadPoolExecutor(2) as pool:
        warm = pool.submit(service.prewarm)
        assert loading.wait(WAIT_TIMEOUT)
        request = pool.submit(service.transcribe, path, ["Build", "Review"])
        release.set()
        warm.result()
        assert request.result() == ("first second", "en")

    service.transcribe(path)
    assert loads == [(str(tmp_path), dict(device="cpu", compute_type="int8", local_files_only=True))]
    assert calls == [dict(language="en", beam_size=1, best_of=1, vad_filter=True, temperature=0.0,
                          condition_on_previous_text=False, initial_prompt=hint)
                     for hint in ["Agents: Claude, Codex. Sessions: Build, Review.", None]]


def test_incomplete_custom_model_can_be_repaired(monkeypatch, tmp_path):
    loads = []
    module = SimpleNamespace(WhisperModel=lambda model, **kwargs: loads.append(model) or object(),
                             download_model=None)
    monkeypatch.setitem(sys.modules, "faster_whisper", module)
    service = stt.SpeechToText(str(tmp_path), device="cpu")
    with pytest.raises(stt.ModelUnavailable, match="tokenizer"):
        service.prewarm()
    (tmp_path / "tokenizer.json").touch()
    service.prewarm()
    service.prewarm()
    assert loads == [str(tmp_path)]
