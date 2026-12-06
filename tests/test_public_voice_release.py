"""Public voice delivery and playback routing with synthetic bytes and loopback HTTP."""
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import threading
from types import SimpleNamespace

import pytest

import diagnostics
import install_user
import pocket_english
import speaker
import verified_download
import voice_commands
import voices
from desktop.windows.voice_settings import VoiceRecovery, VoiceSettings
from test_hub import api, json_reply, legacy_hub  # noqa: F401


@pytest.fixture
def release(tmp_path, monkeypatch):
    directory = tmp_path / "voices"
    directory.mkdir()
    rows = json.loads((Path(voices.__file__).resolve().parents[1] / "voices/catalog.json").read_text())["voices"]
    assert [row["id"] for row in rows] == ["bella", "diana", "sarah", "heart"]
    assert rows[1]["source"] == rows[1]["license"] == "Hearwire"
    for row in rows:
        data = row["id"].encode()
        row.update(sha256=hashlib.sha256(data).hexdigest(), size=len(data))
    (directory / "catalog.json").write_text(json.dumps({"voices": rows}), encoding="utf-8")
    monkeypatch.setattr(voices.Path, "home", lambda: tmp_path / "home")
    monkeypatch.setattr(install_user, "ROOT", tmp_path)
    monkeypatch.setattr(voices, "_reported_retired", set())
    return voices.VoiceLibrary(tmp_path, checkout=tmp_path), rows


def test_downloads_verify_bytes_and_stay_on_release_origin(release, tmp_path, monkeypatch, capsys):
    library, rows = release
    payloads = {f"/downloads/voices/{row['sha256']}.safetensors": row["id"].encode() for row in rows}
    requests = []

    class Fixture(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.path, self.headers.get("Authorization"), self.headers.get("User-Agent")))
            data = payloads.get(self.path)
            if data == b"diana":
                self.send_response(401)
            elif data in (b"bella", b"sarah"):
                self.send_response(302)
                location = "/bella.bin" if data == b"bella" else f"http://localhost:{self.server.server_port}/off-origin"
                self.send_header("Location", location)
            else:
                self.send_response(200)
                data = b"xxxxxx" if data == b"heart" else b"bella"
                self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if data is not None and self.path in ("/bella.bin", next(reversed(payloads))):
                self.wfile.write(data)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        monkeypatch.setattr(voices, "VOICE_DOWNLOAD_BASE",
                            f"http://127.0.0.1:{server.server_port}/downloads/voices/")
        model_checks = []
        monkeypatch.setattr(pocket_english, "install_assets", model_checks.append)
        try:
            install_user.install_voice_assets(None)
        finally:
            server.shutdown()
            worker.join()

    assert [path for path, _, _ in requests] == [next(iter(payloads)), "/bella.bin", *list(payloads)[1:]]
    assert all(auth is None for _, auth, _ in requests)
    assert {agent for _, _, agent in requests} == {"Hearwire-voice-download"}
    assert "Tuned voice files not installed: Diana, Sarah, Heart." in capsys.readouterr().out
    assert list(library.cache.rglob("*.safetensors")) == [library.state_path("bella")]
    assert library.state_path("bella").read_bytes() == b"bella"
    assert model_checks == [tmp_path]


def test_local_files_and_model_repair(release, tmp_path, monkeypatch):
    library, rows = release
    local = tmp_path / "local voices"
    local.mkdir()
    for row in rows:
        (local / row["filename"]).write_bytes(row["id"].encode())
    heart = local / rows[-1]["filename"]
    heart.write_bytes(b"wrong")
    monkeypatch.setattr(voices, "_open_release_state", lambda *_: pytest.fail("voice network used"))
    assert set(library.install_public_states(local)) == {"heart"}
    with pytest.raises(OSError):
        library.state_path("heart")
    heart.write_bytes(b"heart")
    assert library.install_public_states(local) == {}
    assert all(library.state_path(row["id"]).read_bytes() == row["id"].encode() for row in rows)
    assert library.prepare(library.resolve()) == "pocket"
    engine = object.__new__(speaker.Speaker)
    engine.c = speaker.DEFAULTS
    engine.preview_only = False
    engine.voice_library = library
    monkeypatch.setattr(speaker, "HERE", str(tmp_path))
    monkeypatch.setattr(engine, "_load_pocket_model",
                        lambda: SimpleNamespace(get_state_for_audio_prompt=Path.read_bytes))
    engine._load_pocket()
    assert engine.engine == "pocket" and engine.pocket_state == b"bella"

    model = {"model.safetensors": b"model", "tokenizer.json": b"tokenizer"}
    monkeypatch.setattr(pocket_english, "ASSETS", {
        name: ("pinned", len(data), hashlib.sha256(data).hexdigest()) for name, data in model.items()
    })
    downloads = []

    def download(url, target, *, sha256, size, max_bytes):
        assert url == pocket_english.PLAYBACK_BASE + "pinned/languages/english/" + target.name
        downloads.append(target.name)
        with (tmp_path / target.name).open("rb") as stream:
            verified_download.publish(stream, target, sha256=sha256, size=size, max_bytes=max_bytes)

    for name, data in model.items():
        (tmp_path / name).write_bytes(data)
    monkeypatch.setattr(verified_download, "download", download)
    pocket_english.install_assets(tmp_path)
    assert downloads == list(model)
    installed = pocket_english.verified_assets(tmp_path)
    Path(installed["tokenizer.json"]).write_bytes(b"broken!")
    pocket_english.install_assets(tmp_path)
    assert downloads == [*model, "tokenizer.json"]
    assert diagnostics.bella_playback(tmp_path, {}) == ("ok", "Tuned Bella playback files are verified.")


def test_install_uses_kokoro_when_state_server_is_unavailable(release, monkeypatch, capsys):
    library, _ = release
    models = library.checkout / "models"
    models.mkdir()
    for name in voices.BUILTIN_FILES:
        (models / name).touch()

    def offline(_entry):
        raise OSError("network unavailable")

    monkeypatch.setattr(voices, "_open_release_state", offline)
    monkeypatch.setattr(pocket_english, "install_assets", lambda _: pytest.fail("unused Pocket model download"))
    install_user.install_voice_assets(None)
    output = capsys.readouterr().out
    assert "Tuned voice files not installed: Bella, Diana, Sarah, Heart." in output
    assert "--voices-from" in output
    assert "standard Kokoro" in output
    assert library.prepare(library.resolve()) == "kokoro"


def test_removed_choices_use_bella_for_preferences_jobs_and_app_requests(release, monkeypatch, caplog, api):
    library, rows = release
    models = library.checkout / "models"
    models.mkdir()
    for name in voices.BUILTIN_FILES:
        (models / name).touch()
    monkeypatch.setattr(voice_commands, "VoiceLibrary", lambda _root: library)
    library.settings.parent.mkdir()
    library.settings.write_text(json.dumps({"default": "sarah", "agents": {"codex": "george"}}))
    assert library.prepare("bella") == "kokoro"
    assert library.resolve({"source": "codex"}) == "bella"
    assert library.resolve({"source": "claude"}) == "sarah"
    shared = {"default": "hugh", "agents": {"codex": "clive"}}
    for source in ("claude", "codex", "codex"):
        assert library.resolve({"source": source, voices.HUB_VOICES_FIELD: shared}) == "bella"
    initial = json_reply(api("GET", "/v1/voices"))
    assert initial["default"] == "sarah" and initial["by_agent"] == {"codex": "bella"}
    response = json_reply(api("POST", "/v1/voices", {"voice": "michael"}))
    assert response["default"] == "bella" and response["by_agent"] == {"codex": "bella"}
    assert set(response) == {"default", "by_agent", "voices"}
    assert [item["id"] for item in response["voices"]] == [row["id"] for row in rows]
    for item in response["voices"]:
        assert all(isinstance(item[key], str) for key in ("id", "name", "accent", "source", "license", "status"))
        assert type(item["installed"]) is bool
    assert VoiceSettings.reported_choice(("voice", None), response) == "bella"
    assert VoiceSettings.reported_choice(("voice", "codex"), response) == "bella"
    monkeypatch.setattr(voice_commands, "render_preview",
                        lambda lib, name, path, engine: path.write_bytes(f"{name}:{engine}".encode()))
    with api("GET", "/v1/voices/george/preview.m4a") as response:
        assert response.status == 200 and response.read() == b"bella:kokoro"
    for name in voices.RETIRED_VOICES:
        assert caplog.messages.count(f"Voice '{name}' is no longer in the catalog. Using Bella.") == 1


def test_every_hub_reply_carries_the_private_response_headers(release, monkeypatch, api):
    library, _ = release
    models = library.checkout / "models"
    models.mkdir()
    for name in voices.BUILTIN_FILES:
        (models / name).touch()
    monkeypatch.setattr(voice_commands, "VoiceLibrary", lambda _root: library)
    monkeypatch.setattr(voice_commands, "render_preview",
                        lambda lib, name, path, engine: path.write_bytes(b"clip"))
    cases = [("/v1/voices", "secret", 200), ("/v1/voices/bella/preview.m4a", "secret", 200),
             ("/v1/machines", "secret", 200), ("/v1/voices", None, 401), ("/v1/voices", "wrong", 401),
             ("/v1/no-such-route", "secret", 404)]
    for path, token, status in cases:
        with api("GET", path, token=token) as response:
            response.read()
            assert response.status == status, path
            assert response.getheader("X-Content-Type-Options") == "nosniff", path
            assert response.getheader("Referrer-Policy") == "no-referrer", path
            assert response.getheader("Cache-Control") == "no-store", path
    with api("GET", "/v1/events") as stream:
        assert stream.status == 200 and stream.getheader("Content-Type") == "text/event-stream"
        assert stream.getheader("X-Content-Type-Options") == "nosniff"
        assert stream.getheader("Referrer-Policy") == "no-referrer"
        assert stream.getheader("Cache-Control") == "no-store"
    # An unknown method is refused by the standard library's send_error, not by Handler.reply.
    with api("BREW", "/v1/voices") as response:
        response.read()
        assert response.status == 501
        assert response.getheader("X-Content-Type-Options") == "nosniff"
        assert response.getheader("Referrer-Policy") == "no-referrer"
        assert response.headers.get_all("Cache-Control") == ["no-store"]
    with api("GET", "/v1/voices") as response:
        response.read()
        assert response.headers.get_all("Cache-Control") == ["no-store"]


def test_consistent_kokoro_fallback_after_model_load_failure(release, tmp_path, monkeypatch):
    library, _ = release
    stage = library.directory / "bella.safetensors"
    stage.write_bytes(b"bella")
    model_calls = []
    engine = object.__new__(speaker.Speaker)
    engine.c = speaker.DEFAULTS
    engine.preview_only = False
    engine.engine = "kokoro"
    engine.voice_library = library
    monkeypatch.setattr(speaker, "HERE", str(tmp_path))

    def unavailable():
        model_calls.append(1)
        raise ImportError("synthetic native module failure")

    monkeypatch.setattr(engine, "_load_pocket_model", unavailable)
    with pytest.raises(ImportError):
        engine._load_pocket()
    with pytest.raises(RuntimeError, match="Pocket model failed"):
        engine._load_pocket()
    assert model_calls == [1]
    monkeypatch.setattr(engine, "_synth", lambda _: "standard audio")
    assert list(engine._synth_stream("Hello")) == ["standard audio"]
    (tmp_path / "hearwire-speaker.log").write_text("2026-11-24 10:00:00 ready: kokoro loaded\n")
    assert diagnostics.bella_playback(tmp_path, {}) == (
        "warn", "Pocket playback unavailable at the last startup. Using standard Kokoro Bella.")

    models = tmp_path / "models"
    models.mkdir()
    for name in voices.BUILTIN_FILES:
        (models / name).touch()
    monkeypatch.setitem(sys.modules, "phone", SimpleNamespace(
        render_voice_preview=lambda *args: unavailable(),
        render_builtin_voice_preview=lambda lib, path: path.write_bytes(b"standard preview"),
    ))
    assert voice_commands.preview_clip(library, "bella") == b"standard preview"


def test_tray_accepts_and_reports_a_retired_voice_fallback():
    def row(name):
        return {"id": name, "name": name.title(), "accent": "US English",
                "source": "Kokoro", "license": "Apache-2.0", "status": "installed", "installed": True}

    outcome = {"default": "bella", "by_agent": {}, "voices": [row("bella")]}
    notices, published, saved = [], [], []
    page = object.__new__(VoiceSettings)
    page.pref = {"default": "george", "by_agent": {}, "voices": [row("george"), row("bella")]}
    page.changes = {("voice", None): "george"}
    page.denied = set()
    page.recovery = VoiceRecovery()
    page.voice_recovery = set()
    page.catalog_revision = 0
    page.backend = SimpleNamespace(select_voice=lambda voice, agent: outcome)
    page.app = SimpleNamespace(
        control=None, voice_catalogue_revision=0, notice=notices.append,
        submit=lambda _, write, done, fail: done(write()), publish_voice_catalogue=published.append,
    )
    page.alive = lambda: True
    page.can = lambda _: True
    page.accept_catalog = lambda result: setattr(page, "pref", result)
    page.unconfirmed, page.saved, page.conflicts = {}, [], set()
    page.save_next(lambda: saved.append(True))
    assert not page.changes
    assert saved == [True] and published == [outcome]
    assert notices == ["George is no longer in the catalog. Using Bella."]
