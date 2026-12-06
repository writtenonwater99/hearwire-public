"""Privacy regressions for the local speech engines."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import types

import pytest

import language_tts
import pocket_english
from test_speaker_fakes import load_speaker


def stage_assets(cache, manifest, payloads):
    for name, (revision, _, _) in manifest.items():
        dest = cache / pocket_english.REPO / "snapshots" / revision / "languages/english" / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        payload = payloads[name]
        if isinstance(payload, bytes):
            dest.write_bytes(payload)
        else:
            shutil.copyfile(payload, dest)


def test_english_loader_pins_assets_and_uses_only_local_paths(tmp_path, monkeypatch):
    import yaml
    from importlib.metadata import distribution

    payloads = {name: name.encode() for name in pocket_english.ASSETS}
    manifest = {name: ("test-revision", len(data), hashlib.sha256(data).hexdigest())
                for name, data in payloads.items()}
    monkeypatch.setattr(pocket_english, "ASSETS", manifest)
    # Exercise the cache path even in a checkout that ships models/pocket-english.
    monkeypatch.setattr(pocket_english, "__file__", str(tmp_path / "checkout" / "core" / "pocket_english.py"))
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    monkeypatch.setenv("HF_HUB_OFFLINE", "0")
    monkeypatch.setenv("HF_HUB_DISABLE_TELEMETRY", "0")
    stage_assets(tmp_path, manifest, payloads)
    wheel = distribution("pocket-tts").locate_file("pocket_tts")
    monkeypatch.setattr(pocket_english, "files", lambda _: wheel)
    calls = []

    def load(*, config, temp):
        data = yaml.safe_load(config.read_text(encoding="utf8"))
        assert "hf://" not in str(data)
        assert Path(data["weights_path"]).read_bytes() == payloads["model.safetensors"]
        tokenizer = Path(data["flow_lm"]["lookup_table"]["tokenizer_path"])
        assert tokenizer.read_bytes() == payloads["tokenizer.json"]
        assert os.environ["HF_HUB_OFFLINE"] == "1"
        calls.append(temp)
        return types.SimpleNamespace()

    mock = types.SimpleNamespace(TTSModel=types.SimpleNamespace(load_model=load))
    monkeypatch.setitem(sys.modules, "pocket_tts", mock)
    assert not pocket_english.load_english_model(temp=0.85).has_voice_cloning
    for asset in pocket_english.verified_assets().values():
        path = Path(asset)
        original = path.read_bytes()
        path.write_bytes(b"x" * len(original))
        with pytest.raises(OSError, match="checksum"):
            pocket_english.load_english_model()
        path.write_bytes(original)
    assert calls == [0.85]


@pytest.mark.skipif(not os.environ.get("HEARWIRE_TEST_POCKET_CACHE"),
                    reason="optional pinned model fixture")
def test_cached_pocket_load_without_sockets(tmp_path):
    source = Path(os.environ["HEARWIRE_TEST_POCKET_CACHE"])
    manifest = pocket_english.ASSETS
    stage_assets(tmp_path / "hub", manifest, {
        name: source / pocket_english.REPO / "snapshots" / rev / "languages/english" / name
        for name, (rev, _, _) in manifest.items()
    })
    script = """
import sys
attempts = []
def trap(event, args):
    if event in ('socket.connect', 'socket.getaddrinfo', 'socket.sendto'):
        attempts.append(event)
        raise RuntimeError(event)
sys.addaudithook(trap)
from speaker import Speaker
speaker = Speaker(headless=True, preview_only=True, voice_library=object())
assert speaker.engine == "pocket" and speaker.pocket.sample_rate == 24000
assert not attempts, attempts
"""
    env = dict(os.environ, HF_HOME=str(tmp_path), HF_HUB_CACHE=str(tmp_path / "hub"),
               TEMP=str(tmp_path), TMP=str(tmp_path), TMPDIR=str(tmp_path), HF_HUB_OFFLINE="0",
               USERPROFILE=str(tmp_path), HOME=str(tmp_path),
               HEARWIRE_CONFIG=str(tmp_path / "config.local.json"),
               PYTHONPATH=str(Path(__file__).resolve().parents[1]))
    subprocess.run([sys.executable, "-B", "-c", script], cwd=tmp_path, env=env,
                   check=True, timeout=120)


def test_chinese_frontend_skips_disk_cache_even_for_lazy_segmentation(tmp_path, monkeypatch):
    jieba = pytest.importorskip("jieba")
    import jieba.posseg
    for key in ("initialized", "FREQ", "total", "tmp_dir"):
        monkeypatch.setattr(jieba.dt, key, getattr(jieba.dt, key))
    jieba.dt.initialized = False
    jieba.dt.tmp_dir = str(tmp_path)
    (tmp_path / "jieba.cache").write_bytes(b"untrusted")
    monkeypatch.setattr(jieba.dt, "initialize", lambda: pytest.fail("consulted disk cache"))
    monkeypatch.setitem(sys.modules, "misaki.zh", types.SimpleNamespace(ZHG2P=lambda **kw: jieba.posseg.cut))
    frontend = language_tts._chinese_frontend()
    assert list(frontend("\u4f60\u597d"))
    assert (tmp_path / "jieba.cache").read_bytes() == b"untrusted"


def test_spoken_log_default_and_synth_errors(tmp_path, monkeypatch):
    mod = load_speaker(tmp_path, monkeypatch)
    secret = "private reply"
    assert mod.DEFAULTS["spoken_log"] is False
    mod.spoken_log({}, {}, [secret])
    assert not Path(mod.SPOKEN).exists()
    speaker = mod.Speaker.__new__(mod.Speaker)
    def fail(*args, **kwargs):
        raise RuntimeError(secret)
    speaker.kokoro = types.SimpleNamespace(create=fail)
    speaker.c = mod.DEFAULTS
    assert speaker._synth(secret) is None
    log = Path(mod.LOG).read_text()
    assert secret not in log and "RuntimeError" in log


def test_spool_replace_failure_cleans_up(tmp_path, monkeypatch):
    mod = load_speaker(tmp_path, monkeypatch)
    def fail(*args):
        raise OSError("disk full")
    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError):
        mod.enqueue("private")
    assert not list(Path(mod.SPOOL).iterdir())


def test_duck_normals_prunes_old_and_excess(tmp_path, monkeypatch):
    mod = load_speaker(tmp_path, monkeypatch)
    ducker = mod.Ducker.__new__(mod.Ducker)
    Path(mod.NORMALS).write_text(json.dumps({"apps": {"old": 0.5}, "seen": {"old": 0}}))
    assert ducker._load_normals() == {}
    recent = {str(i): 0.9 for i in range(260)}
    ducker._save_normals(recent, recent)
    assert len(ducker._load_normals()) == 256

def test_default_checkout_bella_is_verified_before_model_load(tmp_path, monkeypatch):
    from voices import VoiceLibrary

    mod = load_speaker(tmp_path, monkeypatch)
    monkeypatch.setattr(mod, "HERE", str(tmp_path))
    directory = tmp_path / "voices"
    directory.mkdir()
    entry = dict(id="bella", name="Bella", gender="female", accent="US", source="test",
                 license="CC0-1.0", pocket_model="english_2026-10", size=5,
                 sha256=hashlib.sha256(b"bella").hexdigest())
    (directory / "catalog.json").write_text(json.dumps({"voices": [entry]}))
    (directory / "bella.safetensors").write_bytes(b"wrong")
    engine = mod.Speaker.__new__(mod.Speaker)
    engine.preview_only = False
    engine.c = mod.DEFAULTS
    engine.voice_library = VoiceLibrary(tmp_path, checkout=tmp_path, cache=tmp_path / "cache")
    engine._load_pocket_model = lambda: pytest.fail("unchecked Bella reached the model")
    with pytest.raises(OSError, match="checksum"):
        engine._load_pocket()
