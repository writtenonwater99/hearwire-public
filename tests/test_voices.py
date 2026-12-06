import concurrent.futures
import hashlib
import json
from pathlib import Path

import pytest

import voices


def library(tmp):
    return voices.VoiceLibrary(tmp / "spool", checkout=tmp, cache=tmp / "cache")


@pytest.fixture
def checkout(tmp_path):
    directory = tmp_path / "voices"
    directory.mkdir()
    shipped = json.loads((Path(voices.__file__).resolve().parents[1] / "voices/catalog.json").read_text())
    assert shipped["voices"][0]["id"] == "bella"
    rows = []
    for name in ("bella", "emma", "owen"):
        data = name.encode()
        asset = directory / (name + (".safetensors" if name == "bella" else ".release"))
        asset.write_bytes(data)
        rows.append(dict(shipped["voices"][0], id=name, name=name.title(), filename=name + ".safetensors",
                         sha256=hashlib.sha256(data).hexdigest(), size=len(data),
                         url=asset.as_uri() if name == "emma" else str(asset)))
    (directory / "catalog.json").write_text(json.dumps({"voices": rows}))
    return tmp_path


def test_legacy_read_and_explicit_download(checkout):
    lib = library(checkout)
    snapshot = lib.snapshot()
    assert snapshot["default"] == "bella" and snapshot["agents"] == {}
    assert [r["installed"] for r in snapshot["voices"]] == [True, False, False]
    assert lib.state_path("Bella") == checkout / "voices/bella.safetensors"
    with pytest.raises(FileNotFoundError):
        lib.state_path("emma")
    assert lib.select("Emma")["default"] == "emma"
    assert lib.state_path("emma").read_bytes() == b"emma"


def test_catalog_filename_keeps_same_named_legacy_state(checkout):
    manifest = checkout / "voices/catalog.json"
    data = json.loads(manifest.read_text())
    entry = data["voices"][1]
    entry.pop("url")
    entry["filename"] = "emma-tuned.safetensors"
    manifest.write_text(json.dumps(data))
    lib = library(checkout)
    lib.cache.mkdir()
    legacy = lib.cache / "emma.safetensors"
    legacy.write_bytes(b"other voice")
    with pytest.raises(FileNotFoundError, match="Emma is not installed"):
        lib.select("emma")
    assert lib.resolve() == "bella"
    tuned = lib.cache / entry["filename"]
    tuned.write_bytes(b"emma")
    assert lib.select("emma")["default"] == "emma"
    assert lib.state_path("emma") == tuned
    assert legacy.read_bytes() == b"other voice"


def test_precedence(checkout):
    lib = library(checkout)
    lib.select("owen", agent="codex")
    lib.select("emma", agent="thread")
    job = {"agent": "thread", "source": "codex"}
    assert lib.resolve(job) == "emma"
    assert lib.resolve(job, announcement=True) == "emma"
    assert lib.resolve(job, announcement=True, announce_agent=False) == "bella"
    lib.select("default", agent="thread")
    assert lib.resolve(job) == "owen"
    assert lib.resolve({"source": "Codex"}) == "bella"
    assert library(checkout).resolve() == "bella"


def test_tampering_and_failed_download_preserve_existing_state(checkout):
    lib = library(checkout)
    (lib.directory / "emma.release").write_bytes(b"oops")
    with pytest.raises(OSError, match="checksum"):
        lib.select("emma")
    assert lib.resolve() == "bella"
    assert list(lib.cache.iterdir()) == []
    lib.select("owen")
    path = lib.state_path("owen")
    path.write_bytes(b"nope")
    repaired = lib.state_path("owen", download=True)
    assert repaired == lib.state_path("owen")
    assert repaired.read_bytes() == b"owen"
    assert path.read_bytes() == b"nope"


@pytest.mark.parametrize(("key", "value"), [("pocket_model", "english"), ("size", True),
                                           ("sha256", "xyz"), ("id", "../escape"),
                                           ("prompt_speed", True), ("prompt_speed", 0),
                                           ("prompt_speed", float("nan")), ("filename", "../bella.safetensors")])
def test_catalog_rejects_incompatible_metadata(checkout, key, value):
    path = checkout / "voices/catalog.json"
    data = json.loads(path.read_text())
    data["voices"][1][key] = value
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        library(checkout)


def select_agent(tmp, agent):
    library(tmp).select("emma", agent=agent)


@pytest.mark.parametrize("executor", [concurrent.futures.ThreadPoolExecutor,
                                      concurrent.futures.ProcessPoolExecutor])
def test_concurrent_updates(checkout, executor):
    names = [f"agent-{i}" for i in range(6)]
    with executor(max_workers=3) as pool:
        tasks = [pool.submit(select_agent, checkout, name) for name in names]
        for task in tasks:
            task.result(timeout=30)
    assert library(checkout).snapshot()["agents"] == dict.fromkeys(names, "emma")


def test_preserves_malformed_preferences(checkout):
    lib = library(checkout)
    lib.select("bella")
    lib.settings.write_text("broken")
    with pytest.raises(ValueError):
        lib.select("emma", agent="codex")
    assert lib.settings.read_text() == "broken"


@pytest.mark.parametrize("url", ["http://example.invalid/a", "https:///no-host", "file:///etc/passwd"])
def test_catalog_download_redirects_need_https_with_a_host(url):
    from urllib.request import Request

    with pytest.raises(OSError, match="HTTPS URL with a host"):
        voices._HTTPSRedirect().redirect_request(Request("https://example.invalid/a"), None, 302, "", {}, url)


def test_catalog_assets_stay_on_https_hosts_or_inside_the_catalogue_folder(checkout, tmp_path):
    directory = checkout / "voices"
    with pytest.raises(OSError, match="HTTPS URL with a host"):
        voices._open_asset("https:///bella.safetensors", directory)
    outside = tmp_path / "outside.safetensors"
    outside.write_bytes(b"not a catalogue asset")
    for url in (str(outside), outside.as_uri(), "../outside.safetensors"):
        with pytest.raises(ValueError, match="inside the catalogue folder"):
            voices._open_asset(url, directory)
    with voices._open_asset((directory / "emma.release").as_uri(), directory) as stream:
        assert stream.read() == b"emma"
    with voices._open_asset("owen.release", directory) as stream:
        assert stream.read() == b"owen"
