"""Private voice overlay: registration, reload and API visibility."""
import getpass
import hashlib
import json
import os
from pathlib import Path
import sys

import pytest

import hearwire
import voice_commands
import voices
from test_hub import api, json_reply, legacy_hub  # noqa: F401  (fixtures)
from test_voice_commands import catalog_factory

STATE = b"synthetic private pocket state"
DIGEST = hashlib.sha256(STATE).hexdigest()
IVY = dict(voice_id="ivy", name="Ivy", gender="female", accent="US English", sha256=DIGEST, size=len(STATE))


@pytest.fixture
def checkout(tmp_path):
    directory = tmp_path / "checkout" / "voices"
    directory.mkdir(parents=True)
    rows = [dict(id=name, name=name.title(), gender="female", accent="US English", source="Kokoro",
                 license="Apache-2.0", sha256=hashlib.sha256(name.encode()).hexdigest(), size=len(name),
                 pocket_model=voices.POCKET_MODEL) for name in ("bella", "emma")]
    (directory / "catalog.json").write_text(json.dumps({"voices": rows}), encoding="utf8")
    (directory / "bella.safetensors").write_bytes(b"bella")
    state = tmp_path / "incoming" / "ivy.safetensors"
    state.parent.mkdir()
    state.write_bytes(STATE)
    return tmp_path


def library(tmp):
    return voices.VoiceLibrary(tmp / "spool", checkout=tmp / "checkout", cache=tmp / "cache")


def install(tmp, **changes):
    return library(tmp).import_private(tmp / "incoming" / "ivy.safetensors", **dict(IVY, **changes))


def test_private_voice_is_listed_selected_and_resolved_without_touching_the_catalog(checkout):
    public = (checkout / "checkout/voices/catalog.json").read_bytes()
    lib = library(checkout)
    assert lib.entry("bella") and "ivy" not in [row["id"] for row in lib.snapshot()["voices"]]
    assert install(checkout) == "installed"
    row = next(row for row in lib.snapshot()["voices"] if row["id"] == "ivy")
    assert row["private"] is True and row["installed"] is True and row["status"] == "installed"
    assert row["license"] == voices.PRIVATE_LICENSE and row["source"] == voices.PRIVATE_SOURCE
    assert "url" not in row and "gain_db" not in row  # playback keeps its usual Pocket gain
    assert lib.state_path("Ivy") == checkout / "cache/private/ivy.safetensors"
    assert lib.select("ivy", agent="codex")["agents"] == {"codex": "ivy"}
    assert lib.resolve({"agent": "codex"}) == "ivy"
    assert lib.configured_state_path(lib.state_path("ivy")) == lib.state_path("ivy")
    assert (checkout / "checkout/voices/catalog.json").read_bytes() == public
    assert sorted(path.name for path in (checkout / "checkout/voices").iterdir()) == ["bella.safetensors",
                                                                                     "catalog.json"]


def test_hub_choice_of_an_installed_private_voice_is_spoken_here(checkout):
    lib = library(checkout)
    choice = {"default": "ivy", "agents": {"codex": "emma"}}
    # Not installed yet: the speaker keeps local preferences and never downloads.
    assert not lib.available("ivy") and lib.resolve({"source": "claude", "hub_voices": choice}) == "bella"
    install(checkout)
    assert lib.available("ivy")
    assert lib.resolve({"source": "claude", "hub_voices": choice}) == "ivy"
    # A public state with the private file name elsewhere does not count as the private voice.
    lib.remove_private("ivy")
    (checkout / "cache").mkdir(exist_ok=True)
    (checkout / "cache/ivy.safetensors").write_bytes(STATE)
    assert not lib.available("ivy") and lib.resolve({"source": "claude", "hub_voices": choice}) == "bella"


def test_reimport_is_idempotent_and_different_contents_need_replace(checkout):
    assert install(checkout) == "installed"
    manifest = checkout / "cache/private/manifest.json"
    before = manifest.read_bytes()
    assert install(checkout) == "unchanged"
    assert manifest.read_bytes() == before
    other = b"a newer copy of the same voice"
    (checkout / "incoming/ivy.safetensors").write_bytes(other)
    changed = dict(sha256=hashlib.sha256(other).hexdigest(), size=len(other))
    with pytest.raises(FileExistsError):
        install(checkout, **changed)
    assert library(checkout).state_path("ivy").read_bytes() == STATE
    assert install(checkout, replace=True, **changed) == "replaced"
    assert library(checkout).state_path("ivy").read_bytes() == other
    assert install(checkout, replace=True, gain_db=-3, **changed) == "replaced"
    assert library(checkout).entry("ivy")["gain_db"] == -3
    # A damaged installed copy is repaired by re-importing the same verified state.
    library(checkout).state_path("ivy").write_bytes(b"damaged")
    with pytest.raises(OSError, match="checksum"):
        library(checkout).state_path("ivy")
    assert install(checkout, gain_db=-3, **changed) == "replaced"
    assert library(checkout).state_path("ivy").read_bytes() == other


def test_failed_manifest_replace_keeps_previous_audio(checkout, monkeypatch):
    import hub_store
    install(checkout)
    lib = library(checkout)
    previous = lib.state_path("ivy")
    replacement = b"updated voice"
    (checkout / "incoming/ivy.safetensors").write_bytes(replacement)

    def fail_write(*args, **kwargs):
        raise OSError("manifest unavailable")

    monkeypatch.setattr(hub_store, "write", fail_write)
    with pytest.raises(OSError, match="manifest unavailable"):
        install(checkout, replace=True, sha256=hashlib.sha256(replacement).hexdigest(), size=len(replacement))
    assert lib.state_path("ivy") == previous and previous.read_bytes() == STATE
    assert list(previous.parent.glob("*.safetensors")) == [previous]


@pytest.mark.parametrize("changes", [dict(sha256="0" * 64), dict(size=len(STATE) + 1), dict(size=len(STATE) - 1)])
def test_mismatched_runtime_digest_registers_nothing(checkout, changes):
    with pytest.raises(OSError, match="checksum"):
        install(checkout, **changes)
    assert sorted(p.name for p in (checkout / "cache/private").iterdir()) == [".lock"]
    assert "ivy" not in [row["id"] for row in library(checkout).snapshot()["voices"]]


@pytest.mark.parametrize("changes", [dict(voice_id="bella"), dict(voice_id="emma"), dict(voice_id="default"),
                                     dict(voice_id="../ivy"), dict(voice_id="Ivy"), dict(name="C:\\Users\\x"),
                                     dict(name="a/b"), dict(accent=""), dict(gain_db=float("nan")),
                                     dict(sha256="xyz"), dict(size=True)])
def test_import_rejects_public_ids_and_unsafe_metadata(checkout, changes):
    with pytest.raises(ValueError):
        install(checkout, **changes)
    assert not (checkout / "cache/private/manifest.json").exists()


def write_manifest(tmp, rows, **extra):
    path = tmp / "cache/private/manifest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    voices.hub_store.write(path, json.dumps(dict({"version": 1, "voices": rows}, **extra)), private=True)


@pytest.mark.parametrize("mutate", [
    lambda row: row.update(id="bella"),
    lambda row: row.update(url="https://example.invalid/ivy.safetensors"),
    lambda row: row.update(license="CC0-1.0"),
    lambda row: row.update(filename="../escape.safetensors"),
    lambda row: row.update(pocket_model="english"),
])
def test_bad_overlay_is_dropped_whole_and_public_voices_stay(checkout, mutate):
    install(checkout)
    row = json.loads((checkout / "cache/private/manifest.json").read_text())["voices"][0]
    mutate(row)
    write_manifest(checkout, [row])
    lib = library(checkout)
    assert lib.private_error
    ids = [row["id"] for row in lib.snapshot()["voices"]]
    assert ids == ["bella", "emma"]
    assert lib.entry("bella")["license"] == "Apache-2.0"
    with pytest.raises(ValueError):
        install(checkout)  # never overwrite an overlay that cannot be read


def test_overlay_cap_and_size_limit(checkout, monkeypatch):
    monkeypatch.setattr(voices, "MAX_PRIVATE_VOICES", 1)
    install(checkout)
    with pytest.raises(ValueError, match="at most 1"):
        install(checkout, voice_id="ivy-two")
    rows = json.loads((checkout / "cache/private/manifest.json").read_text())["voices"]
    write_manifest(checkout, rows + [dict(rows[0], id="other", filename="other.safetensors")])
    assert library(checkout).private_error
    write_manifest(checkout, rows, padding="x" * voices.MAX_PRIVATE_MANIFEST_BYTES)
    assert "size limit" in library(checkout).private_error


def test_hot_reload_and_removal_keep_selections_recoverable(checkout):
    running = library(checkout)
    running.snapshot()
    install(checkout)  # another process registers the voice
    assert "ivy" in [row["id"] for row in running.snapshot()["voices"]]
    running.select("ivy")
    assert library(checkout).remove_private("ivy") is True
    assert running.snapshot()["default"] == "bella"
    assert running.resolve() == "bella"
    assert json.loads(running.settings.read_text())["default"] == "ivy"
    assert not (checkout / "cache/private/ivy.safetensors").exists()
    install(checkout)
    assert running.resolve() == "ivy"
    assert running.reload() == ["ivy"]
    assert library(checkout).remove_private("nobody") is False


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_group_writable_manifest_is_refused(checkout):
    install(checkout)
    os.chmod(checkout / "cache/private/manifest.json", 0o666)
    assert "unsafe" in library(checkout).private_error


def test_picker_and_api_show_ivy_without_leaking_local_details(tmp_path, monkeypatch, api):
    catalog_factory(tmp_path, monkeypatch)
    lib = voice_commands.VoiceLibrary(tmp_path)
    state = tmp_path / "incoming.safetensors"
    state.write_bytes(STATE)
    assert lib.import_private(state, **IVY) == "installed"
    rendered = []

    def render(library, name, output, engine):
        rendered.append(library.state_path(name))
        output.write_bytes(b"AAC")

    monkeypatch.setattr(voice_commands, "render_preview", render)
    listing = json_reply(api("GET", "/v1/voices"))
    row = next(row for row in listing["voices"] if row["id"] == "ivy")
    assert row["preview"] == "/v1/voices/ivy/preview.m4a" and row["installed"] is True
    assert row["license"] == "private" and "url" not in row
    text = json.dumps(listing)
    for secret in (str(tmp_path), tmp_path.name, getpass.getuser(), "safetensors\\"):
        assert secret not in text
    assert json_reply(api("POST", "/v1/voices", {"voice": "ivy"}))["default"] == "ivy"
    with api("GET", "/v1/voices/ivy/preview.m4a") as response:
        assert response.status == 200 and response.read() == b"AAC"
    assert rendered == [tmp_path / "cache/private/ivy.safetensors"]
    # Removal is picked up by the running hub without a restart.
    lib.remove_private("ivy")
    listing = json_reply(api("GET", "/v1/voices"))
    assert listing["default"] == "bella" and "ivy" not in [row["id"] for row in listing["voices"]]
    assert api("GET", "/v1/voices/ivy/preview.m4a").status == 404


def test_cli_imports_a_private_bundle_repeatably(tmp_path, monkeypatch, capsys):
    catalog_factory(tmp_path, monkeypatch)
    monkeypatch.setattr(voice_commands.Path, "home", lambda: tmp_path)
    bundle = tmp_path / "voice-pack"
    bundle.mkdir()
    (bundle / "ivy.safetensors").write_bytes(STATE)
    (bundle / "voice.json").write_text(json.dumps(dict(id="ivy", name="Ivy", gender="female",
                                                       accent="US English")))

    def cli(*words, code=0):
        monkeypatch.setattr(sys, "argv", ["hearwire", "voice", *words])
        if code:
            with pytest.raises(SystemExit) as exc:
                hearwire.main()
            assert exc.value.code == code
        else:
            assert hearwire.main() == 0
        return capsys.readouterr()

    args = ("import-private", str(bundle), "--sha256", DIGEST.upper(), "--size", str(len(STATE)))
    assert "ivy: private voice installed" in cli(*args).out
    assert "ivy: private voice unchanged" in cli(*args).out
    assert "Ivy  US English  female  installed (private)" in cli("list").out
    assert "Default: ivy" in (cli("use", "ivy"), cli("list"))[1].out
    assert "--replace" in cli("import-private", str(bundle), "--sha256", "0" * 64, "--size", "1", code=2).err
    assert "checksum" in cli("import-private", str(bundle), "--sha256", "0" * 64, "--size", "1", "--replace",
                             code=2).err
    assert (tmp_path / "cache/private/ivy.safetensors").read_bytes() == STATE
    (bundle / "voice.json").write_text(json.dumps(dict(id="ivy", name="Ivy", gender="female",
                                                       accent="US English", sha256="1" * 64)))
    assert "does not match" in cli(*args, code=2).err
    assert "ivy: removed" in cli("remove-private", "ivy").out
    assert "Default: bella" in cli("list").out


def test_public_catalog_never_lists_private_voices():
    shipped = json.loads((Path(voices.__file__).resolve().parents[1] / "voices/catalog.json").read_text(encoding="utf8"))
    for row in shipped["voices"]:
        assert row["license"] in voices.LICENSES and not row.get("private")

