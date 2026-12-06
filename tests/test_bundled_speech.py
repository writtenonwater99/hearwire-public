import hashlib
import json
from pathlib import Path

import pytest

import install_user
import pocket_english
from tools.scripts import bundle_speech


def test_release_speech_assets_work_with_an_empty_cache(tmp_path, monkeypatch, capsys):
    source = tmp_path / "source"
    release = tmp_path / "private release"
    cache = tmp_path / "build cache"
    monkeypatch.setenv("HF_HUB_CACHE", str(cache))
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    model = {"model.safetensors": b"pocket weights", "tokenizer.json": b"tokenizer"}
    assets = {}
    for name, data in model.items():
        assets[name] = ("locked", len(data), hashlib.sha256(data).hexdigest())
        path = pocket_english.cached_asset(name, "locked")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    monkeypatch.setattr(pocket_english, "ASSETS", assets)
    monkeypatch.setattr(bundle_speech, "ASSETS", assets)
    fallback = b"kokoro"
    fallback_manifest = {"fallback.bin": (hashlib.sha256(fallback).hexdigest(), len(fallback))}
    monkeypatch.setattr(bundle_speech, "MODELS", fallback_manifest)
    monkeypatch.setattr(install_user, "MODELS", fallback_manifest)
    monkeypatch.setattr(install_user, "ROOT", release)
    (source / "models").mkdir(parents=True)
    (source / "models/fallback.bin").write_bytes(fallback)
    (source / "voices").mkdir()
    bella = b"bella state"
    (source / "voices/bella.safetensors").write_bytes(bella)
    catalog = {"voices": [dict(id="bella", name="Bella", gender="female", accent="US English",
                               source="fixture", license="Apache-2.0", pocket_model="english_2026-10",
                               sha256=hashlib.sha256(bella).hexdigest(), size=len(bella))]}
    heart = b"second voice"
    (source / "voices/heart-state.safetensors").write_bytes(heart)
    catalog["voices"].append(dict(catalog["voices"][0], id="heart", name="Heart", filename="heart-state.safetensors",
                                  sha256=hashlib.sha256(heart).hexdigest(), size=len(heart)))
    for root in (source, release):
        (root / "voices").mkdir(parents=True, exist_ok=True)
        (root / "voices/catalog.json").write_text(json.dumps(catalog), encoding="utf8")
    bundle_speech.bundle(source, release)
    assert (release / "voices/heart-state.safetensors").read_bytes() == heart
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "empty cache"))
    import verified_download
    monkeypatch.setattr(verified_download, "urlopen", lambda *a, **kw: pytest.fail("network used"))
    install_user.models()
    assert {name: Path(path).read_bytes() for name, path in pocket_english.verified_assets(release).items()} == model

    # A damaged Pocket pack cannot be used, even if a valid older copy is in the user's cache.
    # Kokoro setup remains available.
    monkeypatch.setenv("HF_HUB_CACHE", str(cache))
    (release / "models/pocket-english/model.safetensors").write_bytes(b"damaged")
    install_user.models()
    with pytest.raises(OSError, match="Pocket English checksum mismatch"):
        pocket_english.install_assets(release)
    install_user.install_voice_assets(None)
    assert "Speech will use standard Kokoro Bella. Re-extract the package" in capsys.readouterr().out
