"""Retired voice spellings: the current Diana voice answers to its old name wherever a voice name is read."""
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from types import SimpleNamespace

import pytest

import relay_broker
import relay_writes
import voice_commands
import voices
from hook import remote_relay as relay
from test_hub import api, legacy_hub  # noqa: F401 (fixtures)

ROOT = Path(voices.__file__).resolve().parents[1]


@pytest.fixture
def library(tmp_path, monkeypatch):
    directory = tmp_path / "voices"
    directory.mkdir()
    rows = json.loads((ROOT / "voices" / "catalog.json").read_text(encoding="utf-8"))["voices"]
    for row in rows:
        data = row["id"].encode()
        row.update(sha256=hashlib.sha256(data).hexdigest(), size=len(data))
    (directory / "catalog.json").write_text(json.dumps({"voices": rows}), encoding="utf-8")
    monkeypatch.setattr(voices.Path, "home", lambda: tmp_path / "home")
    monkeypatch.setattr(voices, "_reported_retired", set())
    monkeypatch.setattr(voices, "build_opener", lambda *_: pytest.fail("voice network used"))
    return voices.VoiceLibrary(tmp_path, checkout=tmp_path)


def place(path, data=b"diana"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_shipped_catalog_lists_diana_and_no_retired_entry():
    rows = {row["id"]: row for row in json.loads((ROOT / "voices/catalog.json").read_text(encoding="utf-8"))["voices"]}
    assert "biana" not in rows
    assert rows["diana"]["name"] == "Diana"
    assert rows["diana"]["filename"] == "diana.safetensors"
    assert rows["diana"]["sha256"] == "1e4a3350ea6ad5121150cfd487a5abe011c1d662688f5e1940119ca4cd1bb706"
    assert rows["diana"]["size"] == 5949240
    assert rows["diana"]["license"] == rows["diana"]["source"] == "Hearwire"


def test_retired_spelling_maps_to_current_id():
    assert voices.canonical_voice("biana") == "diana"
    assert voices.canonical_voice(" BIANA ") == "diana"
    assert voices.canonical_voice("diana") == "diana"
    assert voices.canonical_voice("heart") == "heart"
    assert voices.canonical_voice(None) is None


def test_saved_choices_resolve_to_diana_without_a_warning(library):
    messages = []
    library.warn = messages.append
    library.settings.parent.mkdir()
    library.settings.write_text(json.dumps({"default": "biana", "agents": {"codex": "biana"}}))
    assert library.resolve() == "diana"
    assert library.resolve({"source": "codex"}) == "diana"
    assert library.snapshot()["default"] == "diana"
    assert library.snapshot()["agents"] == {"codex": "diana"}
    assert messages == []


def test_compatible_selection_and_lookup_accept_the_retired_spelling(library):
    messages = []
    library.warn = messages.append
    assert library.compatible_selection("biana") == "diana"
    assert library.entry("Biana")["id"] == "diana"
    assert messages == []


def test_shared_hub_choice_with_retired_spelling_is_read_as_diana(library):
    shared = voices.shared_preferences('{"default":"biana","agents":{"codex":"biana"}}')
    assert shared == {"default": "diana", "agents": {"codex": "diana"}}
    place(library.cache / "diana.safetensors")
    job = {"agent": "codex", "hub_voices": {"default": "bella", "agents": {"codex": "biana"}}}
    assert library.resolve(job) == "diana"


def test_voice_commands_accept_either_spelling(library, monkeypatch, capsys):
    monkeypatch.setattr(voice_commands, "VoiceLibrary", lambda _root: library)
    routing = SimpleNamespace(directory=".hearwire", settings={})
    place(library.cache / "biana.safetensors")
    voice_commands.cli(SimpleNamespace(voice_action="use", name="biana", agent=None), routing)
    assert capsys.readouterr().out == "Default: diana\n"
    voice_commands.cli(SimpleNamespace(voice_action="list"), routing)
    output = capsys.readouterr().out
    assert output.startswith("Default: diana\n") and "diana  Diana" in output
    assert json.loads(library.settings.read_text(encoding="utf-8"))["default"] == "biana"
    assert (library.cache / "diana.safetensors").read_bytes() == b"diana"


def test_selecting_by_retired_name_stores_the_current_id(library):
    place(library.cache / "diana.safetensors")
    state = library.select("BIANA", "codex")
    assert state["agents"] == {"codex": "diana"}


def test_selecting_retired_name_still_verifies_the_state(library):
    with pytest.raises(FileNotFoundError):
        library.select("biana")
    assert not library.settings.exists()


def test_legacy_state_is_copied_to_the_current_name_without_download(library):
    legacy = place(library.cache / "biana.safetensors")
    path = library.state_path("diana", download=True)
    assert path == library.cache / "diana.safetensors"
    assert path.read_bytes() == b"diana"
    assert legacy.read_bytes() == b"diana"


def test_legacy_state_in_the_verified_store_is_adopted(library):
    sha = library.entry("diana")["sha256"]
    place(library.cache / "verified" / sha / "biana.safetensors")
    assert library.state_path("diana") == library.cache / "diana.safetensors"


def test_legacy_state_with_wrong_bytes_is_not_adopted(library):
    place(library.cache / "biana.safetensors", b"damaged bytes")
    with pytest.raises(FileNotFoundError):
        library.state_path("diana")
    assert not (library.cache / "diana.safetensors").exists()


def test_available_counts_a_legacy_state(library):
    place(library.cache / "biana.safetensors")
    assert library.available("diana") is True


def test_configured_legacy_file_name_resolves_to_the_current_state(library):
    legacy = place(library.cache / "biana.safetensors")
    assert library.configured_state_path(legacy) == library.cache / "diana.safetensors"


def test_private_voice_cannot_take_a_retired_id(library, tmp_path):
    state = place(tmp_path / "incoming.safetensors")
    with pytest.raises(ValueError):
        library.import_private(state, voice_id="biana", name="Ivy", gender="female", accent="US English",
                               sha256=hashlib.sha256(b"diana").hexdigest(), size=5)


def test_download_requests_diana_by_its_content_address(library, monkeypatch):
    rows = json.loads((library.directory / "catalog.json").read_text(encoding="utf-8"))["voices"]
    payload = {row["sha256"]: row["id"].encode() for row in rows}
    requested = []

    class Opener:
        def open(self, request, timeout=None):
            requested.append(request.full_url)
            return io.BytesIO(payload[request.full_url.rsplit("/", 1)[1].split(".")[0]])

    monkeypatch.setattr(voices, "build_opener", lambda *handlers: Opener())
    assert library.install_public_states() == {}
    assert voices.VOICE_DOWNLOAD_BASE + library.entry("diana")["sha256"] + ".safetensors" in requested
    assert library.state_path("diana").read_bytes() == b"diana"


def test_relayed_line_spells_diana_with_the_retired_id(library):
    place(library.cache / "diana.safetensors")
    library.select("diana")
    library.select("diana", "codex")
    line = relay_broker.voice_line(library.root)
    assert line == 'hearwire-voices {"default":"biana","agents":{"codex":"biana"}}'
    shared = json.loads(relay.hub_voice_choice(line))
    assert shared == {"default": "diana", "agents": {"codex": "diana"}}
    assert library.resolve({"source": "codex", "hub_voices": shared}) == "diana"


def test_wire_spelling_changes_only_the_retired_voice():
    assert voices.wire_preferences({"default": "bella", "agents": {"claude": "diana", "codex": "heart"}}) == {
        "default": "bella", "agents": {"claude": "biana", "codex": "heart"}}


def write_local_folder(library, folder, diana_name):
    folder.mkdir()
    for row in json.loads((library.directory / "catalog.json").read_text(encoding="utf-8"))["voices"]:
        name = diana_name if row["id"] == "diana" else row["filename"]
        (folder / name).write_bytes(row["id"].encode())
    return folder


def test_local_folder_accepts_the_retired_file_name(library, tmp_path):
    folder = write_local_folder(library, tmp_path / "local", "biana.safetensors")
    assert library.install_public_states(folder) == {}
    assert library.state_path("diana").read_bytes() == b"diana"


def test_local_folder_prefers_the_current_file_name(library, tmp_path):
    folder = write_local_folder(library, tmp_path / "local", "diana.safetensors")
    (folder / "biana.safetensors").write_bytes(b"other")
    assert library.install_public_states(folder) == {}
    assert library.state_path("diana").read_bytes() == b"diana"


def test_local_folder_with_a_wrong_retired_file_is_reported(library, tmp_path):
    folder = write_local_folder(library, tmp_path / "local", "biana.safetensors")
    (folder / "biana.safetensors").write_bytes(b"wrong")
    assert set(library.install_public_states(folder)) == {"diana"}


def test_voices_from_folder_with_retired_name_installs_without_missing_voices(library, tmp_path, monkeypatch, capsys):
    import install_user
    import pocket_english

    folder = write_local_folder(library, tmp_path / "local", "biana.safetensors")
    monkeypatch.setattr(install_user, "ROOT", library.checkout)
    monkeypatch.setattr(pocket_english, "install_assets", lambda _root: None)
    install_user.install_voice_assets(folder)
    assert "not installed" not in capsys.readouterr().out
    assert library.state_path("diana").read_bytes() == b"diana"


def private_row(voice_id, data, name="Ivy"):
    return dict(id=voice_id, name=name, gender="female", accent="US English", pocket_model=voices.POCKET_MODEL,
                sha256=hashlib.sha256(data).hexdigest(), size=len(data), filename=f"{voice_id}.safetensors")


def write_private_overlay(library, rows, states):
    """Write the overlay as an import leaves it: owner-only state files and manifest."""
    library.private_directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name, data in states.items():
        place(library.private_directory / name, data).chmod(0o600)
    voices.hub_store.write(library.private_manifest, json.dumps({"version": 1, "voices": rows}), private=True)
    library.reload()


def test_private_copy_under_the_retired_id_leaves_the_rest_of_the_overlay_usable(library):
    write_private_overlay(library, [private_row("biana", b"diana", "Biana"), private_row("ivy", b"ivy state")],
                          {"biana.safetensors": b"diana", "ivy.safetensors": b"ivy state"})
    assert [key for key, _row in library.private_entries()] == ["ivy"]
    assert library.private_error is None
    entry = library.entry("biana")
    assert entry["id"] == "diana" and not entry.get("private")
    assert library.state_path("ivy") == library.private_directory / "ivy.safetensors"


def test_private_row_under_the_retired_id_with_another_state_is_still_refused(library):
    write_private_overlay(library, [private_row("biana", b"someone else", "Biana"), private_row("ivy", b"ivy state")],
                          {"biana.safetensors": b"someone else", "ivy.safetensors": b"ivy state"})
    assert library.private_entries() == []
    assert "biana" in library.private_error
    assert library.entry("biana")["id"] == "diana"
    with pytest.raises(FileNotFoundError):
        library.state_path("diana")


# --- The stored preferences file and every relay path keep the retired spelling for older speakers.

@pytest.fixture
def old_speaker(tmp_path, monkeypatch):
    """A speaker on a build from before the rename: its catalog lists the same state as biana, it has that
    state as biana.safetensors, and it knows no aliases. resolve(root, payload, agent) runs its resolver."""
    checkout = tmp_path / "old-checkout"
    (checkout / "voices").mkdir(parents=True)
    rows = json.loads((ROOT / "voices" / "catalog.json").read_text(encoding="utf-8"))["voices"]
    for row in rows:
        data = row["id"].encode()
        row.update(sha256=hashlib.sha256(data).hexdigest(), size=len(data))
        if row["id"] == "diana":
            row.update(id="biana", name="Biana", filename="biana.safetensors")
    (checkout / "voices" / "catalog.json").write_text(json.dumps({"voices": rows}), encoding="utf-8")
    cache = tmp_path / "old-cache"
    place(cache / "biana.safetensors")

    def resolve(root, payload=None, agent="codex"):
        with monkeypatch.context() as patch:
            patch.setattr(voices, "VOICE_ALIASES", {})
            old = voices.VoiceLibrary(root, checkout=checkout, cache=cache)
            job = {"agent": agent} if payload is None else {"agent": agent, "hub_voices": payload}
            return old.resolve(job)

    return resolve


def choose_diana_for_codex(library):
    place(library.cache / "diana.safetensors")
    library.select("diana", "codex")
    (library.root / "speaker").write_bytes(b"desk\n")
    (library.root / "events.jsonl").touch()


def legacy_tail_voice_line(library, tmp_path, monkeypatch):
    """The voice line the legacy event tail prints, run in a POSIX shell from the hub's folder."""
    shell = shutil.which("sh")
    if os.name == "nt" or not shell:
        pytest.skip("POSIX sh is unavailable")
    monkeypatch.setattr(relay.routing, "directory", library.root.as_posix())
    monkeypatch.setattr(relay.routing, "device", "desk")
    spec = importlib.util.spec_from_file_location("relay_tail_rename", ROOT / "hook" / "remote_relay.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    setup = 'tail() { [ "$*" = "-n 0 -F events.jsonl" ] && cat; }; sleep() { exec sleep "$@"; }; '
    record = json.dumps({"hook_event_name": "Stop", "last_assistant_message": "Done.", "_origin": "desk"})
    result = subprocess.run([shell, "-c", setup + module.TAIL], input=(record + "\n").encode(), capture_output=True,
                            timeout=20, env=dict(os.environ, HOME=tmp_path.as_posix()))
    assert result.returncode == 0, result.stderr
    voice, event = result.stdout.decode().splitlines()
    assert event == "desk " + record
    return voice


def test_restricted_broker_line_selects_the_voice_on_a_pre_rename_speaker(library, old_speaker):
    choose_diana_for_codex(library)
    line = relay_broker.voice_line(library.root)
    assert old_speaker(library.root, line.split(" ", 1)[1]) == "biana"


def test_restricted_direct_owner_reply_selects_the_voice_on_a_pre_rename_speaker(library, old_speaker):
    choose_diana_for_codex(library)
    event = dict(version=1, text="Hello.", _origin="desk", _spooled_at=time.time())
    answer = relay_writes.dispatch(library.root, "desk", "forward", dict(event=event, session=None))
    assert answer["handled"] is False
    assert answer["voices"] == {"default": "bella", "agents": {"codex": "biana"}}
    assert old_speaker(library.root, answer["voices"]) == "biana"
    # A current speaker reads the same reply as Diana.
    assert voices.shared_preferences(answer["voices"])["agents"] == {"codex": "diana"}


def test_legacy_event_tail_selects_the_voice_on_a_pre_rename_speaker(library, old_speaker, tmp_path, monkeypatch):
    choose_diana_for_codex(library)
    voice = legacy_tail_voice_line(library, tmp_path, monkeypatch)
    assert voice.startswith("hearwire-voices ")
    assert old_speaker(library.root, voice.split(" ", 1)[1]) == "biana"
    assert json.loads(relay.hub_voice_choice(voice))["agents"] == {"codex": "diana"}


def test_legacy_direct_owner_forward_selects_the_voice_on_a_pre_rename_speaker(library, old_speaker):
    """The legacy direct-owner forwarder prints the file as `head -c 32768 | tr -d '\\r\\n'` reads it."""
    choose_diana_for_codex(library)
    payload = library.settings.read_bytes()[:32768].replace(b"\r", b"").replace(b"\n", b"").decode()
    assert old_speaker(library.root, payload) == "biana"


def test_stored_preferences_keep_the_retired_spelling_and_read_back_as_diana(library, old_speaker):
    place(library.cache / "diana.safetensors")
    place(library.cache / library.entry("heart")["filename"], b"heart")
    library.select("diana")
    library.select("Biana", "codex")
    library.select("heart", "claude")
    assert json.loads(library.settings.read_text(encoding="utf-8")) == {
        "default": "biana", "agents": {"codex": "biana", "claude": "heart"}}
    state = library.snapshot()
    assert (state["default"], state["agents"]) == ("diana", {"codex": "diana", "claude": "heart"})
    assert library.resolve({"agent": "codex"}) == "diana"
    # Another write keeps every stored choice in the same form.
    library.select("default", "claude")
    assert json.loads(library.settings.read_text(encoding="utf-8")) == {"default": "biana", "agents": {"codex": "biana"}}
    assert library.resolve() == "diana"
    # An older build reading the same file after a rollback still finds its voice.
    assert old_speaker(library.root, agent="codex") == old_speaker(library.root, agent="other") == "biana"


def test_http_accepts_the_retired_spelling_and_reports_diana(api, tmp_path, monkeypatch):
    from test_hub import json_reply

    monkeypatch.setattr(voices.VoiceLibrary, "state_path", lambda *args, **kwargs: None)
    assert json_reply(api("POST", "/v1/voices", {"voice": "biana"}))["default"] == "diana"
    assert json_reply(api("POST", "/v1/voices", {"voice": "Biana", "agent": "codex"}))["by_agent"] == {"codex": "diana"}
    with api("GET", "/v1/voices") as response:
        state = json.load(response)
    assert (state["default"], state["by_agent"]) == ("diana", {"codex": "diana"})
    assert "diana" in [row["id"] for row in state["voices"]]
    assert "biana" not in [row["id"] for row in state["voices"]]
    stored = json.loads((tmp_path / "voice-preferences" / "settings.json").read_text(encoding="utf-8"))
    assert (stored["default"], stored["agents"]) == ("biana", {"codex": "biana"})


# --- Private rows saved under the retired ID by an older import: tolerated, never a source.

DIANA_SHA = hashlib.sha256(b"diana").hexdigest()
DIGEST_NAME = f"biana.{DIANA_SHA}.safetensors"


def retired_row(**changes):
    return dict(private_row("biana", b"diana", "Biana"), **changes)


def forbid_retired_private_files(monkeypatch, library):
    """Fail the test if anything opens, stats or lists a retired-ID state in the private folder."""
    private = os.path.normpath(os.fspath(library.private_directory))

    def guarded(real, listing=False):
        def call(*args, **kwargs):
            target = args[0] if args else kwargs.get("path", kwargs.get("file", "."))
            if isinstance(target, int):
                return real(*args, **kwargs)
            name = os.path.normpath(os.fspath(target))
            if (listing and name == private) or (
                    os.path.dirname(name) == private and os.path.basename(name).startswith("biana")):
                pytest.fail(f"a retired private state was touched: {name}")
            return real(*args, **kwargs)
        return call

    for name in ("open", "stat", "lstat"):
        monkeypatch.setattr(os, name, guarded(getattr(os, name)))
    for name in ("scandir", "listdir"):
        monkeypatch.setattr(os, name, guarded(getattr(os, name), listing=True))
    monkeypatch.setattr(io, "open", guarded(io.open))


def test_retired_private_copy_is_never_opened_and_diana_stays_not_installed(library, monkeypatch):
    write_private_overlay(library, [retired_row(), private_row("ivy", b"ivy state")],
                          {"biana.safetensors": b"diana", DIGEST_NAME: b"diana", "ivy.safetensors": b"ivy state"})
    forbid_retired_private_files(monkeypatch, library)
    library.reload()
    assert library.private_error is None
    assert [key for key, _row in library.private_entries()] == ["ivy"]
    assert library.state_path("ivy") == library.private_directory / "ivy.safetensors"
    assert library.available("diana") is False
    with pytest.raises(FileNotFoundError):
        library.state_path("diana")
    with pytest.raises(FileNotFoundError):
        library.select("biana")
    diana = next(row for row in library.snapshot()["voices"] if row["id"] == "diana")
    assert diana["installed"] is False
    job = {"agent": "codex", "hub_voices": {"default": "bella", "agents": {"codex": "diana"}}}
    assert library.resolve(job) == "bella"
    for name in ("biana.safetensors", DIGEST_NAME):
        configured = library.private_directory / name
        assert library.configured_state_path(configured) == configured
    assert not (library.cache / "diana.safetensors").exists()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFOs")
def test_a_fifo_before_a_valid_copy_is_skipped_without_blocking(library):
    import threading

    place(library.directory / "biana.safetensors")
    fifo = library.cache / "biana.safetensors"
    fifo.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(fifo, 0o600)
    released = []

    def release():  # frees a reader that blocked on the FIFO, so a regression fails instead of hanging
        try:
            os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
            released.append(True)
        except OSError:
            pass

    timer = threading.Timer(5, release)
    timer.daemon = True
    timer.start()
    try:
        assert library.state_path("diana") == library.cache / "diana.safetensors"
    finally:
        timer.cancel()
    assert released == [] and (library.cache / "diana.safetensors").read_bytes() == b"diana"


def test_a_source_that_vanishes_after_opening_is_still_copied_from_its_open_handle(library, monkeypatch):
    first = place(library.cache / "biana.safetensors")
    real = voices._verify
    vanished = []

    def verify(entry, stream, output=None):
        if not vanished:
            first.unlink()
            vanished.append(True)
        return real(entry, stream, output)

    monkeypatch.setattr(voices, "_verify", verify)
    assert library.state_path("diana") == library.cache / "diana.safetensors"
    assert (library.cache / "diana.safetensors").read_bytes() == b"diana" and vanished


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="POSIX permissions as a normal account")
def test_read_only_cache_leaves_diana_not_installed_without_returning_the_source(library):
    place(library.directory / "biana.safetensors")
    library.cache.mkdir(parents=True)
    library.cache.chmod(0o500)
    try:
        with pytest.raises(FileNotFoundError):
            library.state_path("diana")
    finally:
        library.cache.chmod(0o700)
    assert os.listdir(library.cache) == []


def test_cache_without_hard_links_leaves_diana_not_installed_without_returning_the_source(library, monkeypatch):
    place(library.cache / "biana.safetensors")

    def no_links(*_args):
        raise OSError(1, "hard links are not supported")

    monkeypatch.setattr(voices.os, "link", no_links)
    with pytest.raises(FileNotFoundError):
        library.state_path("diana")
    assert os.listdir(library.cache) == ["biana.safetensors"]


def test_a_failed_temporary_cleanup_is_reported_and_the_search_goes_on(library, monkeypatch):
    messages = []
    library.warn = messages.append
    place(library.cache / "biana.safetensors", b"wrong")
    place(library.directory / "biana.safetensors")
    real = voices.Path.unlink
    failed = []

    def unlink(self, missing_ok=False):
        if self.parent == library.cache and self.name.startswith("tmp") and not failed:
            failed.append(self.name)
            raise PermissionError(13, "Permission denied", str(self))
        return real(self, missing_ok=missing_ok)

    monkeypatch.setattr(voices.Path, "unlink", unlink)
    assert library.state_path("diana") == library.cache / "diana.safetensors"
    assert (library.cache / "diana.safetensors").read_bytes() == b"diana"
    assert failed and len(messages) == 1 and failed[0] in messages[0]


@pytest.mark.parametrize("changes", [
    {"size": 5.0}, {"url": "https://example.invalid/biana"}, {"name": None}, {"pocket_model": "other"},
    {"filename": "biana.other.safetensors"}, {"filename": "../biana.safetensors"}, {"filename": "ivy.safetensors"},
], ids=["float-size", "extra-field", "no-name", "other-model", "other-suffix", "outside", "other-name"])
def test_malformed_retired_rows_are_rejected_and_never_adopted(library, changes):
    row = {key: value for key, value in retired_row(**changes).items() if value is not None}
    write_private_overlay(library, [row], {"biana.safetensors": b"diana"})
    assert library.private_error
    assert library.available("diana") is False
    with pytest.raises(FileNotFoundError):
        library.state_path("diana")


def test_digest_named_retired_row_is_tolerated(library):
    write_private_overlay(library, [retired_row(filename=DIGEST_NAME), private_row("ivy", b"ivy state")],
                          {"ivy.safetensors": b"ivy state"})
    assert library.private_error is None
    assert [key for key, _row in library.private_entries()] == ["ivy"]


def test_unrelated_overlay_rewrites_keep_the_retired_row(library, tmp_path):
    write_private_overlay(library, [retired_row()], {"biana.safetensors": b"diana"})
    state = place(tmp_path / "ivy.safetensors", b"ivy state")
    ivy = dict(voice_id="ivy", name="Ivy", gender="female", accent="US English",
               sha256=hashlib.sha256(b"ivy state").hexdigest(), size=9)
    assert library.import_private(state, **ivy) == "installed"
    assert library.import_private(state, **dict(ivy, name="Ivy Two"), replace=True) == "replaced"
    assert library.remove_private("ivy") is True
    stored = json.loads(library.private_manifest.read_text(encoding="utf-8"))["voices"]
    assert [row["id"] for row in stored] == ["biana"]
    assert library.private_error is None and library.private_entries() == []
    assert (library.private_directory / "biana.safetensors").read_bytes() == b"diana"


def test_retired_copies_count_toward_the_private_voice_limit(library, tmp_path, monkeypatch):
    monkeypatch.setattr(voices, "MAX_PRIVATE_VOICES", 1)
    write_private_overlay(library, [retired_row()], {"biana.safetensors": b"diana"})
    state = place(tmp_path / "ivy.safetensors", b"ivy state")
    with pytest.raises(ValueError, match="at most 1"):
        library.import_private(state, voice_id="ivy", name="Ivy", gender="female", accent="US English",
                               sha256=hashlib.sha256(b"ivy state").hexdigest(), size=9)


def test_remove_private_names_the_public_voice_for_a_retired_copy(library, monkeypatch, capsys):
    monkeypatch.setattr(voice_commands, "VoiceLibrary", lambda _root: library)
    write_private_overlay(library, [retired_row()], {"biana.safetensors": b"diana"})
    voice_commands.cli(SimpleNamespace(voice_action="remove-private", id="biana"), SimpleNamespace(
        directory=".hearwire", settings={}))
    assert capsys.readouterr().out == "biana: replaced by the public voice Diana; no private voice removed\n"
    assert (library.private_directory / "biana.safetensors").exists()


# --- Configured state paths.

def test_configured_private_path_without_a_row_is_returned_untouched(library, monkeypatch):
    place(library.cache / "diana.safetensors")
    write_private_overlay(library, [], {"custom.safetensors": b"diana"})
    forbid_retired_private_files(monkeypatch, library)
    for name in ("biana.safetensors", DIGEST_NAME, "custom.safetensors"):
        configured = library.private_directory / name
        assert library.configured_state_path(configured) == configured


def test_configured_retired_name_in_the_verified_store_resolves(library):
    sha = library.entry("diana")["sha256"]
    legacy = place(library.cache / "verified" / sha / "biana.safetensors")
    assert library.configured_state_path(legacy) == library.cache / "diana.safetensors"
    other = place(library.cache / "verified" / ("0" * 64) / "biana.safetensors")
    assert library.configured_state_path(other) == other


def test_configured_public_names_compare_as_the_platform_does(library, monkeypatch):
    import ntpath

    monkeypatch.setattr(voices, "_normcase", ntpath.normcase, raising=False)
    place(library.cache / "diana.safetensors")
    heart = library.entry("heart")["filename"]
    place(library.cache / heart, b"heart")
    assert library.configured_state_path(library.cache / "Diana.safetensors") == library.cache / "diana.safetensors"
    assert library.configured_state_path(library.cache / "BIANA.safetensors") == library.cache / "diana.safetensors"
    assert library.configured_state_path(library.directory / heart.upper()) == library.cache / heart
