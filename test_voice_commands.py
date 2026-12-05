import hashlib
import json
import sys

import hearwire
import pytest
import voice_commands
from test_hub import api, json_reply, legacy_hub
from voices import VoiceLibrary


def catalog_factory(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    directory = checkout / "voices"
    directory.mkdir(parents=True)
    payload = b"test voice state"
    asset = directory / "state.release"
    asset.write_bytes(payload)
    entries = [dict(id=name, name=name.title(), source="Kokoro", gender="female", accent="US",
                    license="Apache-2.0", sha256=hashlib.sha256(payload).hexdigest(), size=len(payload),
                    pocket_model="english_2026-10", url=asset.as_uri()) for name in ("bella", "clara")]
    (directory / "catalog.json").write_text(json.dumps({"voices": entries}), encoding="utf8")
    monkeypatch.setattr(voice_commands, "VoiceLibrary", lambda root: VoiceLibrary(
        root, checkout=checkout, cache=tmp_path / "cache"))


def test_cli_voice_selection_and_preview(tmp_path, monkeypatch, capsys):
    phone = pytest.importorskip("phone", exc_type=ImportError)
    catalog_factory(tmp_path, monkeypatch)
    monkeypatch.setattr(voice_commands.Path, "home", lambda: tmp_path)

    def cli(*words):
        monkeypatch.setattr(sys, "argv", ["hearwire", "voice", *words])
        assert hearwire.main() == 0
        return capsys.readouterr().out

    initial = cli("list")
    assert "Default: bella" in initial
    assert "clara  Clara  US  female  available to download" in initial
    assert "hearwire lang list" in initial
    assert "Agent-1: clara" in cli("use", "Clara", "--agent", "Agent-1")
    assert "Agent-1: clara" in cli("list")
    assert "Agent-1: bella" in cli("use", "default", "--agent", "Agent-1")

    def render(library, name, output):
        assert library.state_path(name).is_file()
        output.write_bytes(b"AAC")

    monkeypatch.setattr(phone, "render_voice_preview", render)
    monkeypatch.setattr(phone, "ffmpeg_path", lambda: "ffmpeg")
    preview = tmp_path / "preview.m4a"
    assert str(preview) in cli("preview", "Bella", "--output", str(preview))
    assert preview.read_bytes() == b"AAC"
    auto_dir = tmp_path / ".hearwire" / "cache"
    monkeypatch.setattr(phone, "ffmpeg_path", lambda: None)
    assert str(auto_dir / "preview.wav") in cli("preview", "Bella")


def test_fresh_bella_selects_and_previews_without_a_pocket_state(tmp_path, monkeypatch, capsys):
    phone = pytest.importorskip("phone", exc_type=ImportError)
    catalog_factory(tmp_path, monkeypatch)
    checkout = tmp_path / "checkout"
    path = checkout / "voices/catalog.json"
    data = json.loads(path.read_text())
    for entry in data["voices"]:
        entry.pop("url")
    path.write_text(json.dumps(data))
    models = checkout / "models"
    models.mkdir()
    for name in ("kokoro-v1.0.onnx", "voices-v1.0.bin"):
        (models / name).touch()
    monkeypatch.setattr(voice_commands.Path, "home", lambda: tmp_path)

    def render(library, output):
        assert library.prepare("bella") == "kokoro"
        output.write_bytes(b"WAV")

    monkeypatch.setattr(phone, "render_builtin_voice_preview", render)
    monkeypatch.setattr(sys, "argv", ["hearwire", "voice", "list"])
    assert hearwire.main() == 0
    listing = capsys.readouterr().out
    assert "Bella  US  female  installed (built-in Kokoro)" in listing
    assert "Clara  US  female  run the installer" in listing
    monkeypatch.setattr(sys, "argv", ["hearwire", "voice", "use", "Bella", "--agent", "codex"])
    assert hearwire.main() == 0
    output = tmp_path / "preview.wav"
    monkeypatch.setattr(sys, "argv", ["hearwire", "voice", "preview", "Bella", "--output", str(output)])
    assert hearwire.main() == 0
    assert output.read_bytes() == b"WAV"
    library = voice_commands.VoiceLibrary(tmp_path)
    rows = voice_commands.picker_state(library.snapshot())["voices"]
    assert "preview" in rows[0] and "preview" not in rows[1]


def test_picker_list_hides_local_urls(tmp_path, monkeypatch):
    catalog_factory(tmp_path, monkeypatch)
    library = voice_commands.VoiceLibrary(tmp_path)
    result = voice_commands.picker_state(library.snapshot())
    assert (result["default"], result["by_agent"]) == ("bella", {})
    assert result["voices"][0]["preview"] == "/v1/voices/bella/preview.m4a"
    assert "url" not in result["voices"][0]


def test_picker_select_clear_and_preview(api, monkeypatch):
    assert api("GET", "/v1/voices", token=None).status == 401
    assert api("POST", "/v1/voices", {"voice": "bella"}, token=None).status == 401
    for body in ({"voice": "bella", "agent": []}, {"voice": "bella", "agent": "made-up"}, {"voice": "other"}):
        assert json_reply(api("POST", "/v1/voices", body), 400)["code"] == "invalid_input"
    oversized = b" " * 4096 + b'{"agent":"codex","voice":"default"}'
    assert json_reply(api("POST", "/v1/voices", oversized), 400)["code"] == "invalid_input"
    assert api("GET", "/v1/voices/other/preview.m4a").status == 404
    assert api("GET", "/v1/voices/bella/../preview.m4a").status == 404
    monkeypatch.setattr(VoiceLibrary, "state_path", lambda *args, **kwargs: None)
    for body, assignments in [
        ({"voice": "bella"}, {}),
        ({"voice": "bella", "agent": "codex"}, {"codex": "bella"}),
        ({"voice": "default", "agent": "codex"}, {}),
    ]:
        result = json_reply(api("POST", "/v1/voices", body))
        assert result.keys() == {"default", "by_agent", "voices"}
        assert result["default"] == "bella"
        assert result["by_agent"] == assignments
        assert isinstance(result["voices"], list) and result["voices"]
        for entry in result["voices"]:
            for field in ("id", "name", "accent", "source", "license"):
                assert isinstance(entry[field], str)
            assert type(entry["installed"]) is bool
            assert entry["status"] == "installed"
            for field in ("preview", "attribution"):
                assert field not in entry or isinstance(entry[field], str)
    with api("GET", "/v1/voices") as response:
        assert json.load(response)["default"] == "bella"

    def render(library, name, output, engine):
        assert name == "bella"
        output.write_bytes(b"AAC")

    monkeypatch.setattr(voice_commands, "render_preview", render)
    with api("GET", "/v1/voices/bella/preview.m4a") as response:
        assert response.status == 200
        assert response.getheader("Content-Type") == "audio/mp4"
        assert response.read() == b"AAC"

    def unavailable(*args, **kwargs):
        raise OSError("synthetic voice failure")

    monkeypatch.setattr(VoiceLibrary, "select", unavailable)
    assert json_reply(api("POST", "/v1/voices", {"voice": "bella"}), 503) == {
        "error": "voice unavailable", "code": "voice_unavailable"}
