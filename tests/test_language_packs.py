"""Pack installation and playback routing without models, devices or network."""
import hashlib
import io
import os

import pytest

import language_packs as packs
import language_tts as tts


def asset(name, data):
    return ("https://example.invalid/" + name, name, len(data), hashlib.sha256(data).hexdigest())


def test_valid_rehashes_same_size_asset_with_unchanged_metadata(tmp_path, monkeypatch):
    ref = asset("model.bin", b"original")
    path = tmp_path / ref[1]
    path.write_bytes(b"original")
    path_type = type(path)
    original_stat = path_type.stat
    first_stat = path.stat()
    monkeypatch.setattr(path_type, "stat",
                        lambda current, *a, **kw: first_stat if current == path else original_stat(current, *a, **kw))
    assert packs._valid(path, ref)
    path.write_bytes(b"modified")
    assert not packs._valid(path, ref)


def test_partial_download_can_be_retried(tmp_path, monkeypatch):
    shared = asset("model.bin", b"shared")
    voice = asset("voice.bin", b"voice")
    monkeypatch.setattr(packs, "ROOT", tmp_path)
    monkeypatch.setattr(packs, "STT", (shared,))
    monkeypatch.setitem(packs.FILES, "es", (voice,))
    calls = []

    def get(url, timeout):
        calls.append(url)
        if url == shared[0]:
            return io.BytesIO(b"shared")
        return io.BytesIO(b"other" if len(calls) == 2 else b"voice")

    monkeypatch.setattr(packs.verified_download, "urlopen", get)
    with pytest.raises(FileNotFoundError, match="hearwire lang add"):
        packs.stt_model_path()
    with pytest.raises(ValueError, match="SHA-256"):
        packs.install_pack("es")
    assert not packs.pack_installed("es")
    assert not list((tmp_path / "es").iterdir())
    packs.install_pack("es")
    packs.install_pack("es")
    assert packs.pack_installed("es")
    assert calls == [shared[0], voice[0], voice[0]]
    assert (packs.stt_model_path() / "model.bin").read_bytes() == b"shared"


def test_reuses_verified_local_asset(tmp_path, monkeypatch):
    ref = asset("voice.bin", b"hello")
    (tmp_path / ref[1]).write_bytes(b"hello")
    monkeypatch.setattr(packs.verified_download, "urlopen", lambda *a, **kw: pytest.fail("network"))
    packs._ensure(tmp_path / "ja", ref, tmp_path)
    assert (tmp_path / "ja" / ref[1]).read_bytes() == b"hello"


def test_english_installs_only_small_en(tmp_path, monkeypatch):
    english = asset("model.bin", b"english")
    monkeypatch.setattr(packs, "ROOT", tmp_path)
    monkeypatch.setattr(packs, "SMALL_EN", (english,))
    monkeypatch.setattr(packs.verified_download, "urlopen", lambda url, timeout: io.BytesIO(b"english"))
    packs.install_pack("en")
    assert packs.english_stt_path() == tmp_path / "small.en"
    assert not (tmp_path / "large-v3-turbo").exists()


def test_installed_choices_reuses_scan_and_notices_manual_pack_changes(tmp_path, monkeypatch):
    voice = asset("voice.bin", b"voice")
    shared = asset("model.bin", b"shared")
    monkeypatch.setattr(packs, "ROOT", tmp_path)
    monkeypatch.setattr(packs, "FILES", {"en": (), "es": (voice,)})
    monkeypatch.setattr(packs, "STT", (shared,))
    now = [0]
    monkeypatch.setattr(packs, "monotonic", lambda: now[0])
    checked = []
    monkeypatch.setattr(packs, "pack_dependencies_ready", lambda code: checked.append(code) or True)
    folder = tmp_path / "es"
    folder.mkdir()
    speech_model = tmp_path / "large-v3-turbo"
    speech_model.mkdir()
    (speech_model / "model.bin").write_bytes(b"shared")
    voice_file = folder / "voice.bin"
    voice_file.write_bytes(b"voice")
    os.utime(folder, (2, 2))

    choices = packs.installed_choices()
    assert choices == ["en", "es"]
    choices.clear()
    assert packs.installed_choices() == ["en", "es"]
    assert checked == ["es"]

    voice_file.unlink()
    os.utime(folder, (4, 4))
    assert packs.installed_choices() == ["en"]
    voice_file.write_bytes(b"voice")
    os.utime(folder, (6, 6))
    assert packs.installed_choices() == ["en", "es"]
    assert checked == ["es", "es"]

    voice_file.write_bytes(b"truncated")
    os.utime(folder, (6, 6))  # An in-place edit may leave the folder stamp unchanged.
    assert packs.installed_choices() == ["en", "es"]
    now[0] += packs.PICKER_REFRESH_S
    assert packs.installed_choices() == ["en"]


def test_install_signals_repaired_dependencies_even_when_pack_files_are_unchanged(tmp_path, monkeypatch):
    voice = asset("voice.bin", b"voice")
    monkeypatch.setattr(packs, "ROOT", tmp_path)
    monkeypatch.setattr(packs, "FILES", {"en": (), "ja": (voice,)})
    monkeypatch.setattr(packs, "STT", ())
    monkeypatch.setattr(packs, "monotonic", lambda: 0)
    installed = set()
    monkeypatch.setattr(packs, "pack_dependencies_ready", installed.__contains__)
    monkeypatch.setattr(packs.subprocess, "run", lambda *args, **kwargs: installed.add("ja"))
    folder = tmp_path / "ja"
    folder.mkdir()
    (folder / "voice.bin").write_bytes(b"voice")
    os.utime(tmp_path, (2, 2))
    before = tmp_path.stat().st_mtime_ns
    assert packs.installed_choices() == ["en"]

    packs.install_pack("ja")

    assert tmp_path.stat().st_mtime_ns != before
    assert packs.installed_choices() == ["en", "ja"]


def test_code_identifier_uses_local_misaki_phones(monkeypatch):
    lexicon = {"parse": "p", "config": "c", "A": "a", "P": "p", "I": "i", "two": "2"}
    monkeypatch.setattr(tts, "_lexicon", lambda: lexicon)
    assert tts._identifier("parseConfig_API2") == "p c a p i 2"


def test_playback_language_precedence():
    assert tts.job_language({"language": "zh-Hans", "text": "API"}, {}) == "zh"
    assert tts.job_language({"text": "更新"}, {"language": "ja"}) == "ja"
