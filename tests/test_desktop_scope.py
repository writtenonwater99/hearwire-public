"""Desktop scope on the real authenticated hub request paths."""

import hashlib
import json
import os
from pathlib import Path
from queue import Empty
import shutil
import time
from types import SimpleNamespace

import pytest

import device_scope
import hub
import hub_routes
import hub_store as store
import policy_hub
import t3_remote
import test_hub
from test_hub import json_reply, live_sessions


api = test_hub.api
legacy_hub = test_hub.legacy_hub


@pytest.fixture
def tray(api, tmp_path, monkeypatch):
    cfg = {}
    monkeypatch.setattr(device_scope, "settings", lambda: cfg)
    entries = store.token_registry(tmp_path / "tokens.json")
    entries[hashlib.sha256(b"tray").hexdigest()] = {"name": "Windows tray", "device": "laptop", "form": "laptop"}
    store.write(tmp_path / "tokens.json", json.dumps(entries), private=True)
    live_sessions(tmp_path)

    def request(method, path, data=None, **kwargs):
        return api(method, path, data, token="tray", **kwargs)

    request.hub = api.hub
    request.settings = cfg
    return request


def test_every_registered_route_has_a_desktop_policy(monkeypatch):
    policy = hub_routes
    alias = hub.Handler.dispatch_request
    methods = {name[3:]: method for name, method in vars(hub.Handler).items() if name.startswith("do_")}
    assert methods == dict.fromkeys(("GET", "POST", "PUT", "DELETE"), alias)
    paths = set()
    cfg = {}
    monkeypatch.setattr(device_scope, "settings", lambda: cfg)
    samples = {policy.MACHINE: "laptop", store.LINE_ID.pattern: "1" * 32, policy.IDENT: "2" * 32,
               "[a-f0-9]{32}": "3" * 32, "[a-z][a-z0-9_-]{0,63}": "voice",
               "(?:answer|deny)": "answer", "(?:claim|cancel)": "claim", r"\.": "."}
    for route in policy.ROUTES:
        path = route.path
        for pattern, sample in samples.items():
            path = path.replace(pattern, sample)
        assert (route.method, path) not in paths
        paths.add((route.method, path))
        found, match = policy.find(route.method, path)
        assert found is route
        assert route.method in methods
        gated = {policy.VOICE_SETTINGS, *filter(None, (getattr(policy, "PHONE_PAIRING", None),))}
        assert route.desktop in {policy.ALLOW, policy.SCOPED, policy.OWN, policy.REFUSE, *gated}
        if route.desktop in (policy.SCOPED, policy.OWN):
            assert route.origin in policy.ORIGIN_CHECKS
        else:
            assert not route.origin
        assert route.body_limit > 0 if route.origin == "body" else route.body_limit == 0
        if route.endpoint not in ("cards", "inbox", "t3", "approval", "secrets", "privacy"):
            assert callable(getattr(hub.Handler, route.endpoint))
        handler = SimpleNamespace(control_only=True, device="laptop", body=lambda _: {"origin": "laptop"})
        if route.desktop in gated - {policy.VOICE_SETTINGS}:
            # decided per device by its own module (phone pairing); only the type is fixed here
            assert isinstance(policy.permits(handler, route, match, "origin=laptop"), bool)
        else:
            assert policy.permits(handler, route, match, "origin=laptop") == (
                route.desktop not in {policy.REFUSE, policy.VOICE_SETTINGS})
        if route.desktop == policy.VOICE_SETTINGS:
            cfg["desktop_voice_settings"] = ["laptop"]
            assert policy.permits(handler, route, match, "origin=laptop")
            cfg.clear()
        if route.origin in ("path", "query", "body"):
            handler.body = lambda _: {"origin": "mac"}
            for opted_in in (False, True):
                cfg["desktop_cross_machine"] = ["laptop"] if opted_in else []
                actual = policy.permits(handler, route, {"origin": "mac"}, "origin=mac")
                assert actual == (opted_in and route.desktop == policy.SCOPED)
            cfg.clear()


def test_desktop_admin_and_unknown_routes_refused_before_handler_with_cross_machine_opt_in(tray, api, monkeypatch):
    tray.settings["desktop_cross_machine"] = ["laptop"]
    tray.settings["desktop_voice_settings"] = ["laptop"]

    def phone_only(handler, *args, **kwargs):
        assert handler.device == "phone", "the handler ran before desktop authorization"
        return handler.reply({"dispatched": True})

    for name in ("get_app", "post_app", "put_app", "delete_app"):
        monkeypatch.setattr(hub.Handler, name, phone_only)
    for adapter in (hub.approval_api, hub.secret_requests, hub.rich_cards, hub.privacy_api):
        monkeypatch.setattr(adapter, "dispatch", phone_only)
    monkeypatch.setattr(hub.t3_controls, "handle", phone_only)
    refused = [(route.method, route.path) for route in hub_routes.ROUTES
               if route.desktop == hub_routes.REFUSE and route.path.isascii() and
               not any(char in route.path for char in "[{(")]
    for method, path in refused + [("GET", "/v1/future-feature"), ("POST", "/v1/devices/laptop"),
                                    ("PUT", "/v1/machines/mac/summary"), ("POST", "/v1/agents/setup")]:
        body = {"origin": "mac"} if path.endswith("/setup") else None
        response = tray(method, path, body)
        assert response.status == 403
        assert json.load(response)["code"] == "forbidden"
    for method, path in refused + [("POST", "/v1/devices/laptop"), ("PUT", "/v1/machines/mac/summary")]:
        assert json.load(api(method, path)) == {"dispatched": True}


def test_desktop_voice_and_language_grant_and_global_events(tray, api, tmp_path, monkeypatch):
    from hook import routing
    from test_voice_commands import catalog_factory

    catalog_factory(tmp_path, monkeypatch)
    monkeypatch.setattr("language_packs.installed_choices", lambda: ["en", "es"])
    monkeypatch.setattr("language_packs.pack_installed", lambda code: code in ("en", "es"))
    monkeypatch.setattr("language_packs.pack_stamp", lambda code: (code, True) if code == "es" else None)
    monkeypatch.setattr("language_packs.install_pack", lambda *_: pytest.fail("pack installer called"))
    config_path = tmp_path / "config.local.json"
    monkeypatch.setattr(routing, "local", config_path)
    config_path.write_text('{"auto_send_voice": false}', encoding="utf8")
    voice, language = "/v1/voices", "/v1/settings/language"
    assert tray("GET", voice).status == 200
    assert "desktop_voice_settings" not in json.load(tray("GET", "/v1/state"))
    assert json_reply(tray("POST", voice, {"voice": "clara"}), 403) == {"error": "forbidden", "code": "forbidden"}
    assert tray("PUT", language, {"language": "es"}).status == 403
    for name in ("clara", "bella"):
        assert api("POST", voice, {"voice": name}).status == 200
    assert api("PUT", language, {"language": "es"}).status == 200
    tray.settings["desktop_voice_settings"] = ["laptop"]
    state = json.load(tray("GET", "/v1/state"))
    assert state["desktop_voice_settings"] is True
    assert state["installed_languages"] == ["en", "es"]

    token_path = tmp_path / "tokens.json"
    entries = store.token_registry(token_path)
    entries[hashlib.sha256(b"mac-tray").hexdigest()] = {"name": "Mac tray", "device": "mac", "form": "desktop"}
    store.write(token_path, json.dumps(entries), private=True)

    def receive(stream, kind, **fields):
        for line in stream:
            if not line.startswith(b"event: "):
                continue
            data = json.loads(next(stream).removeprefix(b"data: "))
            if line.decode().strip() == f"event: {kind}" and all(data.get(key) == value for key, value in fields.items()):
                assert next(stream) == f"id: {data.pop('sequence')}\n".encode()
                return data
        pytest.fail(f"the stream closed before delivering {kind}")

    with (api("GET", "/v1/events", token="mac-tray") as other,
          api("GET", "/v1/events") as phone,
          tray("GET", "/v1/events") as granted):
        other_state = receive(other, "state")
        assert other_state["device_form"] == "desktop"
        assert "desktop_voice_settings" not in other_state
        assert receive(granted, "state")["desktop_voice_settings"] is True
        receive(phone, "state")
        selected = json_reply(tray("POST", voice, {"voice": "clara"}))
        assert selected.keys() == {"default", "by_agent", "voices"} and selected["default"] == "clara"
        for stream in (other, phone):
            assert receive(stream, "voices") == {"default": "clara", "by_agent": {}}
        assert json.load(api("POST", voice, {"voice": "bella"}))["default"] == "bella"
        for stream in (other, granted):
            assert receive(stream, "voices", default="bella") == {"default": "bella", "by_agent": {}}
        assert json.load(tray("PUT", language, {"language": "en"})) == {"language": "en"}
        for stream in (other, phone):
            receive(stream, "state", language="en")
    assert json.load(tray("POST", voice, {"voice": "bella", "agent": "codex"}))["by_agent"] == {"codex": "bella"}
    assert json.load(tray("POST", voice, {"voice": "default", "agent": "codex"}))["by_agent"] == {}
    assert json.loads(config_path.read_text()) == {"auto_send_voice": False, "language": "en"}
    for request in (tray, api):
        for body in ({"voice": []}, {"voice": "missing"}, {"voice": "bella", "agent": "made-up"},
                     {"voice": "bella", "origin": "mac"}):
            assert request("POST", voice, body).status == 400
        assert request("PUT", language, {"language": "ja"}).status == 409
        assert request("PUT", language, {"language": "es", "install": True}).status == 400
        assert request("PUT", language, {"language": []}).status == 400
    tray.settings["desktop_voice_settings"] = []
    assert "desktop_voice_settings" not in json.load(tray("GET", "/v1/state"))
    assert tray("POST", voice, {"voice": "bella"}).status == 403
    assert tray("PUT", language, {"language": "es"}).status == 403


@pytest.fixture
def language_pack_files(tray, tmp_path, monkeypatch):
    from hook import routing
    import language_packs as packs
    from test_language_packs import asset

    tray.settings["desktop_voice_settings"] = ["laptop"]
    config = tmp_path / "config.local.json"
    config.write_text("{}", encoding="utf8")
    monkeypatch.setattr(routing, "local", config)
    root = tmp_path / "packs"
    payloads = {"es": b"spanish", "ja": b"japanese", "large-v3-turbo": b"whisper"}
    for folder, data in payloads.items():
        (root / folder).mkdir(parents=True)
        (root / folder / "model.bin").write_bytes(data)
    monkeypatch.setattr(packs, "ROOT", root)
    monkeypatch.setattr(packs, "FILES", {"en": (), **{code: (asset("model.bin", payloads[code]),)
                                                     for code in ("es", "ja")}})
    monkeypatch.setattr(packs, "STT", (asset("model.bin", payloads["large-v3-turbo"]),))
    monkeypatch.setattr(packs, "pack_dependencies_ready", lambda _: True)
    return root


def test_language_verification_cache_and_rate_are_keyed_independently(tray, api, language_pack_files, monkeypatch):
    import language_packs as packs

    clock = [100]
    monkeypatch.setattr(hub, "monotonic", lambda: clock[0])
    hashes = []
    valid = packs._valid

    def record(path, asset):
        hashes.append(path.parent.name)
        return valid(path, asset)

    monkeypatch.setattr(packs, "_valid", record)
    route = "/v1/settings/language"

    def select(request, code, status=200, error=None):
        response = request("PUT", route, {"language": code})
        assert response.status == status
        data = json.load(response)
        if error:
            assert data["code"] == error
        else:
            assert data == {"language": code}

    select(api, "es")
    assert hashes == ["es", "large-v3-turbo"]
    select(api, "es")
    clock[0] += hub.LANGUAGE_CHANGE_INTERVAL_S
    select(api, "ja", 409, "settings_busy")
    assert hashes == ["es", "large-v3-turbo"]
    select(tray, "ja")  # A separate paired device can verify an uncached pack.
    clock[0] += hub.LANGUAGE_CHANGE_INTERVAL_S
    select(tray, "es")  # A cached pack can be selected inside the same window.
    select(api, "ja")  # The verification is reusable across devices.
    assert hashes == ["es", "large-v3-turbo", "ja", "large-v3-turbo"]

    shared = language_pack_files / "large-v3-turbo" / "model.bin"
    before = shared.stat()
    shared.write_bytes(b"corrupt")  # Same length as the original.
    os.utime(shared, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert shared.stat().st_mtime_ns == before.st_mtime_ns
    select(api, "ja")  # An unchanged request acknowledges the current setting.
    clock[0] += hub.LANGUAGE_CHANGE_INTERVAL_S
    select(api, "en")  # The English baseline needs no verification.
    clock[0] += hub.LANGUAGE_CHANGE_INTERVAL_S
    select(api, "ja", 409, "settings_busy")
    clock[0] = 100 + hub.LANGUAGE_VERIFY_INTERVAL_S
    select(api, "ja", 409, "language_not_installed")
    select(api, "es", 409, "settings_busy")  # A failed full check also takes a slot.
    assert hashes == ["es", "large-v3-turbo", "ja", "large-v3-turbo", "ja", "large-v3-turbo"]
    assert tray.hub.language == "en"

    shared.write_bytes(b"whisper")
    os.utime(shared, (6, 6))
    clock[0] += hub.LANGUAGE_VERIFY_INTERVAL_S
    select(api, "ja")
    assert hashes[-2:] == ["ja", "large-v3-turbo"] and len(hashes) == 8


def test_language_changes_are_spaced_per_device_and_share_a_backup_window(tray, api, language_pack_files, monkeypatch):
    import install_user

    clock = [100]
    wall = 1_700_000_000
    monkeypatch.setattr(hub, "monotonic", lambda: clock[0])
    monkeypatch.setattr(install_user.time, "time_ns", lambda: (wall + clock[0]) * 1_000_000_000)
    config = language_pack_files.parent / "config.local.json"
    manual = install_user.backup_settings(config)
    clock[0] += hub.LANGUAGE_CHANGE_INTERVAL_S
    route = "/v1/settings/language"
    assert api("PUT", route, {"language": "es"}).status == 200
    assert tray("PUT", route, {"language": "ja"}).status == 200
    assert tray("PUT", route, {"language": "ja"}).status == 200

    def backups():
        return {path: path.read_bytes() for path in install_user.backups_for(config)}

    saved = backups()
    assert len(saved) == 2 and manual in saved
    clock[0] += 1
    busy = api("PUT", route, {"language": "en"})
    assert busy.status == 409 and json.load(busy)["code"] == "settings_busy"
    assert backups() == saved
    assert json.loads(config.read_bytes())["language"] == "ja"

    clock[0] += 1
    assert api("PUT", route, {"language": "en"}).status == 200
    current = backups()
    assert saved.items() <= current.items() and len(current) == 3
    [new] = current.keys() - saved.keys()
    assert json.loads(current[new])["language"] == "ja"


def test_language_selection_for_a_known_code_without_a_pack(tray, api, monkeypatch):
    from language import LANGUAGES

    monkeypatch.setitem(LANGUAGES, "fr", "French")
    tray.settings["desktop_voice_settings"] = ["laptop"]
    for request in (api, tray):
        response = request("PUT", "/v1/settings/language", {"language": "fr"})
        assert response.status == 409
        assert json.load(response)["code"] == "language_not_installed"


def test_language_does_not_cache_a_pack_without_reliable_change_times(tray, api, language_pack_files, monkeypatch):
    import language_packs as packs

    clock = [100]
    monkeypatch.setattr(hub, "monotonic", lambda: clock[0])
    monkeypatch.setattr(packs, "pack_stamp", lambda _: ("signature", False))
    route = "/v1/settings/language"
    assert api("PUT", route, {"language": "es"}).status == 200
    assert tray("PUT", route, {"language": "en"}).status == 200
    clock[0] += hub.LANGUAGE_CHANGE_INTERVAL_S
    busy = api("PUT", route, {"language": "es"})
    assert busy.status == 409 and json.load(busy)["code"] == "settings_busy"

    pack = language_pack_files / "es" / "model.bin"
    pack.write_bytes(b"corrupt")
    clock[0] = 100 + hub.LANGUAGE_VERIFY_INTERVAL_S
    refused = api("PUT", route, {"language": "es"})
    assert refused.status == 409 and json.load(refused)["code"] == "language_not_installed"


def test_language_settings_backup_and_write_leave_state_readable(tray, api, language_pack_files, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    import language_cli
    from suite_support import WAIT_TIMEOUT

    started = Event()
    finished = Event()
    save = language_cli.save_language

    def delay(*args, **kwargs):
        started.set()
        assert finished.wait(WAIT_TIMEOUT)
        save(*args, **kwargs)

    monkeypatch.setattr(language_cli, "save_language", delay)
    with ThreadPoolExecutor(max_workers=1) as worker:
        update = worker.submit(api, "PUT", "/v1/settings/language", {"language": "es"})
        try:
            assert started.wait(WAIT_TIMEOUT)
            assert json.load(tray("GET", "/v1/state"))["language"] == "en"
        finally:
            finished.set()
        assert json.load(update.result(timeout=WAIT_TIMEOUT)) == {"language": "es"}
    assert json.load(tray("GET", "/v1/state"))["language"] == "es"


def test_language_verification_serializes_checks_without_blocking_state(tray, api, language_pack_files, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    import language_packs as packs
    from suite_support import WAIT_TIMEOUT

    hashed = Event()
    finish = Event()
    valid = packs._valid

    def pause_after_hash(path, asset):
        result = valid(path, asset)
        if path.parent.name == "large-v3-turbo":
            hashed.set()
            assert finish.wait(WAIT_TIMEOUT)
        return result

    monkeypatch.setattr(packs, "_valid", pause_after_hash)
    route = "/v1/settings/language"
    with ThreadPoolExecutor(max_workers=1) as worker:
        first = worker.submit(api, "PUT", route, {"language": "es"})
        try:
            assert hashed.wait(WAIT_TIMEOUT)
            assert json.load(api("GET", "/v1/state"))["language"] == "en"
            assert json.load(tray("PUT", route, {"language": "en"})) == {"language": "en"}
            busy = tray("PUT", route, {"language": "ja"})
            assert busy.status == 409 and json.load(busy)["code"] == "settings_busy"
            os.utime(language_pack_files / "es", (8, 8))
        finally:
            finish.set()
        result = first.result(timeout=WAIT_TIMEOUT)
    assert result.status == 409 and json.load(result)["code"] == "settings_busy"
    assert tray.hub.language == "en"


def test_granted_desktop_uses_phone_voice_asset_verification(tray, api, tmp_path, monkeypatch):
    from test_voice_commands import catalog_factory

    catalog_factory(tmp_path, monkeypatch)
    tray.settings["desktop_voice_settings"] = ["laptop"]
    assert api("POST", "/v1/voices", {"voice": "clara"}).status == 200
    asset = tmp_path / "checkout" / "voices" / "state.release"
    corrupted = b"x" * asset.stat().st_size
    asset.write_bytes(corrupted)
    cached = tmp_path / "cache" / "clara.safetensors"
    cached.write_bytes(corrupted)
    for request in (tray, api):
        response = request("POST", "/v1/voices", {"voice": "clara"})
        assert response.status == 503
        assert json.load(response)["code"] == "voice_unavailable"
    assert cached.read_bytes() == corrupted


@pytest.mark.parametrize("form", ["phone", "desktop"])
def test_voice_overrides_accept_agent_ids_from_hub_listings(form, tray, api, tmp_path, monkeypatch):
    import t3_adapter
    import voice_commands
    from agent_adapters import ADAPTERS
    from test_voice_commands import catalog_factory

    catalog_factory(tmp_path, monkeypatch)
    library = voice_commands.VoiceLibrary(tmp_path)
    library.select("bella", "previously-saved")
    tray.settings["desktop_voice_settings"] = ["laptop"]
    request = api if form == "phone" else tray
    service = tray.hub
    picker = "/v1/voices"
    (tmp_path / "sessions.jsonl").write_text("")
    # The fixture seeds sessions in both the legacy log and the thread registry; start empty.
    registry = tmp_path / "thread-registry"
    if registry.is_dir():
        shutil.rmtree(registry)
    with service.inbox.lock:
        service.inbox.records.clear()             # the hub already imported them from the registry
        service.inbox.next_scan = 0
    assert json.load(request("GET", "/v1/sessions"))["sessions"] == []

    def machine(prefix):
        return dict(observed=time.time(), found=[{"id": f"{prefix}-adapter", "name": "Agent display name"}],
                    agents=[{"instance": f"{prefix}-instance", "models": [{"id": "model-only"}]}],
                    t3Remote={"features": ["start"], "models": [{"instance": f"{prefix}-remote", "id": "mcp-model"}]})

    folder = tmp_path / "catalogs"
    folder.mkdir()
    for origin in ("laptop", "mac"):
        store.write(folder / (origin + ".json"), json.dumps(machine(origin)))
    service.machine = "main"
    monkeypatch.setattr(hub.catalog, "build", lambda _: machine("main"))

    inbox_folder = tmp_path / "thread-registry"
    inbox_folder.mkdir(exist_ok=True)
    with service.inbox.lock:
        for origin in ("laptop", "mac"):
            store.write(inbox_folder / (origin + ".json"), json.dumps({"threads": [
                dict(thread="inactive", phase="idle", at=time.time(), revision="r1", agent=f"{origin}-inactive")]}))
        service.inbox.next_scan = 0
        service.inbox.refresh([{"id": owner, "transport": "ssh"} for owner in ("laptop", "mac")])
    for origin in ("laptop", "mac"):
        service.emit("line", {"id": f"{origin}-line", "origin": origin, "agent": f"{origin}-spoken"})

    offered = set(json.load(request("GET", picker))["by_agent"])
    assert offered == {"previously-saved"}
    for row in json.load(request("GET", "/v1/machines"))["machines"]:
        data = json.load(request("GET", "/v1/machines/" + row["origin"] + "/catalog"))
        offered.update(agent["id"] for agent in data["found"])
        offered.update(agent["instance"] for agent in data["agents"])
        offered.update(model["instance"] for model in data["t3Remote"]["models"])
    offered.update(thread["agent"] for project in json.load(request("GET", "/v1/inbox"))["projects"]
                   for thread in project["threads"])
    offered.update(line["agent"] for line in json.load(request("GET", "/v1/state"))["recent"])
    assert {"laptop-adapter", "laptop-instance", "laptop-remote", "laptop-inactive", "laptop-spoken"} <= offered
    assert ("main-instance" in offered) == ("mac-instance" in offered) == (form == "phone")
    offered.update({*ADAPTERS, *t3_adapter.NAMES, *t3_adapter.BUILT_IN, *t3_adapter.BUILT_IN.values(),
                    "generic", "t3", "local"})
    assert "antigravity" in offered
    for agent in sorted(offered):
        response = request("POST", picker, {"agent": agent, "voice": "bella"})
        assert response.status == 200, agent
        assert json.load(response)["by_agent"][agent] == "bella"

    refused = ["made-up", "model-only", "mcp-model", " antigravity "]
    if form == "desktop":
        refused += ["mac-adapter", "mac-instance", "mac-remote", "mac-inactive", "mac-spoken", "main-instance"]
    for agent in refused:
        response = request("POST", picker, {"agent": agent, "voice": "bella"})
        assert response.status == 400, agent
        assert json.load(response)["code"] == "invalid_input"

    (tmp_path / "sessions.jsonl").write_text(json.dumps(dict(origin="laptop", thread="new-thread", at=time.time(),
                                                             agent="live-only")) + "\n")
    [live] = json.load(request("GET", "/v1/sessions"))["sessions"]
    assert live["agent"] == "live-only"
    response = request("POST", picker, {"agent": live["agent"], "voice": "bella"})
    assert response.status == 200
    assert json.load(response)["by_agent"][live["agent"]] == "bella"


def test_desktop_cannot_fetch_catalog_voice_to_select_or_preview(tray, api, tmp_path, monkeypatch):
    import phone
    import voices
    from test_voice_commands import catalog_factory

    catalog_factory(tmp_path, monkeypatch)
    open_asset = voices._open_asset
    fetches = []

    def open_and_record(url, directory):
        fetches.append(url)
        return open_asset(url, directory)

    monkeypatch.setattr(voices, "_open_asset", open_and_record)
    monkeypatch.setattr(phone, "render_voice_preview", lambda library, name, path: path.write_bytes(b"AAC"))
    picker = "/v1/voices"
    preview = picker + "/clara/preview.m4a"
    for grants in ([], ["laptop"]):
        tray.settings["desktop_voice_settings"] = grants
        assert all("preview" not in row for row in json.load(tray("GET", picker))["voices"])
        response = tray("GET", preview)
        assert response.status == 503
        assert json.load(response)["code"] == "voice_unavailable"
        response = tray("POST", picker, {"voice": "clara"})
        assert response.status == (503 if grants else 403)
        assert json.load(response)["code"] == ("voice_unavailable" if grants else "forbidden")
    assert fetches == []
    assert not (tmp_path / "cache").exists()

    assert api("GET", preview).read() == b"AAC"
    assert api("POST", picker, {"voice": "bella"}).status == 200
    assert len(fetches) == 2
    assert tray("GET", preview).read() == b"AAC"
    assert json.load(tray("POST", picker, {"voice": "clara"}))["default"] == "clara"
    assert len(fetches) == 2


def test_doctor_reports_desktop_voice_grant(tray, tmp_path, monkeypatch):
    import diagnostics

    monkeypatch.setattr(Path, "home", lambda: tmp_path.parent)
    monkeypatch.setattr(diagnostics.routing, "directory", tmp_path.name)
    monkeypatch.setattr(diagnostics.routing, "host", "")
    monkeypatch.setattr(diagnostics.routing, "settings", {"hub_serve": True, "local_speaker": False, "no_hooks": True})
    monkeypatch.setattr(diagnostics, "probe", lambda *args, **kwargs: (True, ""))
    monkeypatch.setattr(t3_remote, "start_diagnostic", lambda: ("skip", "", ""))

    def explanation():
        result = diagnostics.report(tmp_path, lambda: False, tmp_path / "off")
        return next(check["fix"]["explain"] for check in result["checks"]
                    if check["id"] == "desktop.voice_settings.laptop")

    assert "read-only" in explanation()
    tray.settings["desktop_voice_settings"] = ["laptop"]
    assert "can change the hub voice and installed speech language" in explanation()


def test_desktop_cross_machine_reads_leave_foreign_summary_settings_hidden(tray, tmp_path, monkeypatch):
    entries = {origin: dict(observed=time.time(), summary={"mode": "cloud"}, issues=[{"code": "test"}])
               for origin in ("mac", "laptop")}
    (tmp_path / "catalogs").mkdir()
    for origin, catalog in entries.items():
        store.write(tmp_path / "catalogs" / (origin + ".json"), json.dumps(catalog))
    monkeypatch.setattr(tray.hub, "catalog", entries.get)
    for opted_in in ([], ["laptop"]):
        tray.settings["desktop_cross_machine"] = opted_in
        for origin in entries:
            catalog = json.load(tray("GET", f"/v1/machines/{origin}/catalog"))
            assert catalog["summary"] == (entries[origin]["summary"] if origin == "laptop" else None)
            assert catalog["issues"] == (entries[origin]["issues"] if origin == "laptop" else [])
        machines = {entry["origin"]: entry for entry in json.load(tray("GET", "/v1/machines"))["machines"]}
        assert machines["mac"]["summary"] is None and machines["laptop"]["summary"] == {"mode": "cloud"}


def test_desktop_can_change_summary_and_set_up_agent_on_its_own_origin(tray, monkeypatch):
    adapter = dict(id="gemini", state="needs setup", setup={"revision": "r1"})
    monkeypatch.setattr(tray.hub, "catalog", lambda origin: dict(observed=time.time(), found=[adapter]))
    calls = []

    def command(origin, kind, fields):
        calls.append((origin, kind))
        result = dict(mode=fields["mode"], model=fields.get("model")) if kind == "summary" else adapter
        return dict(status="ok", data=result)

    monkeypatch.setattr(tray.hub, "command", command)
    monkeypatch.setattr(tray.hub, "patch_catalog", lambda *args: None)
    assert tray("PUT", "/v1/machines/laptop/summary", {"mode": "off"}).status == 200
    body = dict(origin="laptop", agent="gemini", revision="r1", approved=True)
    assert tray("POST", "/v1/agents/setup", body).status == 200
    assert calls == [("laptop", "summary"), ("laptop", "agent_setup")]


def test_desktop_utterance_scopes_hints_and_routing(tray, monkeypatch):
    monkeypatch.setattr(hub, "_decode", lambda path: object())
    monkeypatch.setattr(tray.hub.verification, "verify_pcm", lambda _: "off")
    hints = []

    def transcribe(self, audio, names, language):
        hints.extend(names)
        return "Tell Hearwire site to check the links", "en", False

    monkeypatch.setattr(hub.SpeechToText, "transcribe_for_review", transcribe)
    result = json.load(tray("POST", "/v1/utterance", b"fake", content_type="audio/mp4"))
    assert hints == ["budget-app"]
    assert not any(card["origin"] == "mac" for card in result["sessions"] + result["candidates"])


def test_desktop_utterance_refuses_a_foreign_bound_reply(tray, monkeypatch):
    monkeypatch.setattr(tray.hub.reply_windows, "take_claim", lambda *args: "mac")
    monkeypatch.setattr(hub, "_decode", lambda path: pytest.fail("foreign reply reached speech decoding"))
    response = tray("POST", "/v1/utterance?reply_to=t-2&window_id=" + "a" * 32,
                    b"fake", content_type="audio/mp4")
    assert response.status == 403


def test_desktop_route_suggests_only_own_origin(tray):
    result = json.load(tray("POST", "/v1/route", {"text": "Check the status"}))
    assert [card["origin"] for card in result["sessions"]] == ["laptop"]
    assert [card["origin"] for card in result["candidates"]] == ["laptop"]
    tray.settings["desktop_cross_machine"] = ["laptop"]
    result = json.load(tray("POST", "/v1/route", {"text": "Tell Hearwire site to check the links"}))
    assert result["candidates"][0]["origin"] == "mac"


def test_desktop_tell_refuses_remote_and_audits_opt_in(tray, tmp_path, monkeypatch):
    monkeypatch.setattr(store, "SEND_WAIT_S", .1)
    request = {"origin": "mac", "thread": "t-2", "text": "Check the status", "confirmed": True}
    assert tray("POST", "/v1/tell", request).status == 403
    assert not (tmp_path / "inbox.jsonl").exists()
    assert tray("POST", "/v1/tell", dict(request, origin="laptop", thread="t-1")).status == 200
    tray.settings["desktop_cross_machine"] = ["laptop"]
    assert tray("POST", "/v1/tell", request).status == 200
    sent = [json.loads(line) for line in (tmp_path / "talkback.jsonl").read_text().splitlines()]
    assert any(item.get("mic") == "laptop" and item.get("to") == "mac" for item in sent)


def test_desktop_start_options_and_cross_machine_opt_in(tray, tmp_path, monkeypatch):
    card = dict(instance="codex", id="m", options=[], runtimeModes=["approval-required"])
    info = dict(rev="r1", observed=time.time(), projects=[{"id": "p"}],
                agents=[{"instance": "codex", "models": [{"id": "m"}]}],
                t3Remote={"features": ["start"], "models": [card], "startVia": "mcp"})
    monkeypatch.setattr(tray.hub, "catalog", lambda _: info)
    issued = []
    monkeypatch.setattr(tray.hub, "command", lambda origin, kind, fields, **kw:
                        issued.append((origin, kind, fields)) or {"status": "ok", "data": {"thread": "mcp:started"}})
    req = dict(origin="mac", catalogRev="r1", project="p", instance="codex", model="m", message="Check the status",
               runtimeMode="approval-required", workspace={"type": "root"})
    assert tray("POST", "/v1/threads", req).status == 403
    assert not issued and json.load(tray("GET", "/v1/machines/mac/catalog"))["agents"] == []
    assert tray("POST", "/v1/threads", dict(req, origin="laptop")).status == 201
    tray.settings["desktop_cross_machine"] = ["laptop"]
    assert tray("POST", "/v1/threads", dict(req, runtimeMode="full-access")).status == 409
    assert tray("POST", "/v1/threads", req).status == 201
    assert issued[-1][0] == "mac" and issued[-1][2]["runtimeMode"] == "approval-required"
    records = [json.loads(line) for line in (tmp_path / "talkback.jsonl").read_text().splitlines()]
    assert any(r.get("mic") == "laptop" and r.get("origin") == "mac" and r.get("via") == "desktop:start"
               for r in records)
    assert device_scope.diagnostics(tmp_path) == [("laptop", True)]


def test_desktop_replies_and_audio_are_origin_scoped(tray, tmp_path):
    assert [row["origin"] for row in json.load(tray("GET", "/v1/sessions"))["sessions"]] == ["laptop"]
    assert tray("GET", "/v1/thread?origin=mac&thread=t-2").status == 403
    assert tray("GET", "/v1/inbox?origin=mac").status == 403
    assert tray("GET", "/v1/inbox/reply?origin=mac&thread=t-2").status in (403, 404)
    ids = {"laptop": "1" * 32, "mac": "2" * 32}
    with tray.hub.subscribe("laptop", control_only=True) as sub:
        sub.get_nowait()
        for origin, key in ids.items():
            path = f"/v1/audio/{key}.m4a"
            (tmp_path / "audio" / (key + ".m4a")).write_bytes(origin.encode())
            tray.hub.emit("line", dict(id=key, origin=origin, thread="t-1", text=origin, audio=path))
        assert sub.get_nowait()[1]["origin"] == "laptop"
        with pytest.raises(Empty):
            sub.get_nowait()
    assert [item["origin"] for item in json.load(tray("GET", "/v1/state"))["recent"]] == ["laptop"]
    assert tray("GET", f"/v1/audio/{ids['mac']}.m4a").status == 403
    assert tray("GET", f"/v1/audio/{ids['laptop']}.m4a").read() == b"laptop"
    assert tray("POST", "/v1/inbox/replay", {"id": ids["mac"]}).status == 403


def test_combined_speech_and_replays_keep_origin_boundaries(tray):
    combined = tray.hub.policy.digest_event("Digest from two machines", [{"_origin": "laptop"}, {"_origin": "mac"}])
    assert combined["_origin"] is None
    line = tray.hub.line(combined, "laptop")
    assert not device_scope.event_allowed("line", line, "laptop")
    repeat = policy_hub.say("Repeat", {"_origin": "mac"}, exact=True)
    assert device_scope.source(tray.hub.line(repeat, "laptop")) == "mac"


@pytest.mark.parametrize("connected", [False, True])
def test_launch_transport_failure_only_uncertain_after_connect(monkeypatch, connected):
    class Connection:
        def request(self, *args):
            raise OSError("connection lost")

        def close(self):
            pass

    def verify(*args):
        if not connected:
            raise OSError("connection refused")

    monkeypatch.setattr(t3_remote.http.client, "HTTPConnection", lambda *args, **kwargs: Connection())
    monkeypatch.setattr(t3_remote.t3_peer, "connect_verified", verify)
    client = t3_remote.Client(3773, "test-only")
    with pytest.raises(t3_remote.RemoteError) as exc:
        client.call("t3_thread_launch")
    assert str(exc.value) == (store.START_UNCERTAIN if connected else "T3 MCP request failed")

def test_desktop_state_only_has_own_pending_counts(tray, api):
    service = tray.hub
    for origin in ("laptop", "mac"):
        service.approvals.requests[origin] = SimpleNamespace(
            review={"origin": origin}, deadline=time.monotonic() + 30, consumed=False, state="pending")
        service.secret_requests.requests[origin] = SimpleNamespace(
            card={"machine": origin}, deadline=service.secret_requests.clock() + 30, state="pending", active=True)
    try:
        tray.settings["desktop_cross_machine"] = ["laptop"]
        state = json.load(tray("GET", "/v1/state"))
        assert state["device_form"] == "laptop" and state["you"] == "laptop"
        assert (state["pending_approvals"], state["pending_secret_requests"]) == (1, 1)
        assert "pending_secret_requests" not in json.load(api("GET", "/v1/state"))
    finally:
        service.approvals.requests.clear()
        service.secret_requests.requests.clear()
