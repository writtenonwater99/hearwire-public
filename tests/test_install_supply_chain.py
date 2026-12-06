"""Offline supply-chain checks with synthetic payloads and committed release metadata."""
import hashlib
import io
from pathlib import Path
import re
import tomllib
from urllib.request import Request

import pytest

import language_packs
import verified_download

ROOT = Path(__file__).resolve().parents[1]
DIGEST = hashlib.sha256(b"data").hexdigest()


@pytest.mark.parametrize("payload", [b"dat", b"more", b"12345"])
def test_failed_download_preserves_destination(tmp_path, monkeypatch, payload):
    target = tmp_path / "asset"
    target.write_bytes(b"original")
    monkeypatch.setattr(verified_download, "urlopen", lambda *a, **kw: io.BytesIO(payload))
    with pytest.raises(ValueError):
        verified_download.download("https://example.invalid", target, size=4, max_bytes=4, sha256=DIGEST)
    assert list(tmp_path.iterdir()) == [target]
    assert target.read_bytes() == b"original"


def test_stream_stops_after_one_byte_past_cap(tmp_path):
    source = io.BytesIO(b"0" * 64)
    with pytest.raises(ValueError, match="limit"):
        verified_download.publish(source, tmp_path / "asset", max_bytes=4, sha256=DIGEST)
    assert source.tell() == 5
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("url", ["http://example.invalid", "file:///demo", "ftp://example.invalid"])
def test_non_https_initial_and_redirect_rejected(tmp_path, url):
    with pytest.raises(ValueError, match="HTTPS"):
        verified_download.download(url, tmp_path / "asset", max_bytes=4, sha256=DIGEST)
    with pytest.raises(ValueError, match="HTTPS"):
        verified_download._HTTPSRedirect().redirect_request(
            Request("https://example.invalid"), None, 302, "", {}, url)
    assert not list(tmp_path.iterdir())


def test_lock_hashes_indexes_and_linux_torch():
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    for package in lock["package"]:
        if package["name"] == "hearwire":
            continue
        assert package["source"]["registry"] in {"https://pypi.org/simple", "https://download.pytorch.org/whl/cpu"}
        artifacts = list(package.get("wheels", []))
        if "sdist" in package:
            artifacts.append(package["sdist"])
        assert artifacts
        assert all(re.fullmatch(r"sha256:[0-9a-f]{64}", artifact["hash"]) for artifact in artifacts)
    project = next(p for p in lock["package"] if p["name"] == "hearwire")
    linux = next(d for d in project["dependencies"] if d["name"] == "torch" and "== 'linux'" in d["marker"])
    assert linux["version"].endswith("+cpu")
    assert linux["source"]["registry"] == "https://download.pytorch.org/whl/cpu"


@pytest.mark.parametrize("code", ["ja", "zh"])
def test_explicit_pack_install_uses_hashed_closure(tmp_path, monkeypatch, code):
    calls = []
    monkeypatch.setattr(language_packs, "ROOT", tmp_path)
    monkeypatch.setattr(language_packs, "STT", ())
    monkeypatch.setitem(language_packs.FILES, code, ())
    monkeypatch.setattr(language_packs, "pack_dependencies_ready", lambda c: False)
    monkeypatch.setattr(language_packs.subprocess, "run", lambda cmd, check: calls.append(cmd))
    language_packs.install_pack(code)
    assert [Path(call[-1]).name for call in calls] == ["install.lock", f"{code}.lock"]
    for call in calls:
        assert "--require-hashes" in call and "--no-build-isolation" in call
        lock = Path(call[-1]).read_text()
        for record in lock.replace("\\\n", "").splitlines():
            if record and record[0].isalnum():
                assert "==" in record and "--hash=sha256:" in record
