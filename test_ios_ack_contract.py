"""Hub wire contracts used by the apps."""

import hashlib
import json
from queue import Empty
import re
import time

import pytest

import hub
import hub_store as store
import speech_policy
import t3_controls
import test_desktop_scope
import test_hub
from test_hub import json_reply
from test_inbox import refresh_now, row, snapshot


api = test_hub.api
legacy_hub = test_hub.legacy_hub
tray = test_desktop_scope.tray
language_pack_files = test_desktop_scope.language_pack_files


def refusal(response, status, code):
    result = json_reply(response, status)
    assert result["code"] == code and isinstance(result["error"], str) and result["error"]
    return result


def state(response):
    result = json_reply(response)
    assert isinstance(result["speaker"], str) and type(result["muted"]) is bool
    assert isinstance(result["devices"], list) and result["devices"]
    assert all(isinstance(row[key], str) for row in result["devices"] for key in ("id", "name"))
    assert isinstance(result["recent"], list)
    return result


def test_speaker_mute_and_rename_return_the_current_state(api):
    assert state(api("POST", "/v1/speaker", {"id": "mac"}))["speaker"] == "mac"
    for muted in (True, False):
        assert state(api("POST", "/v1/mute", {"muted": muted}))["muted"] is muted
    result = state(api("POST", "/v1/devices/mac", {"name": "Studio Mac"}))
    assert any(row["id"] == "mac" and row["name"] == "Studio Mac" for row in result["devices"])
    for path, data in (("/v1/speaker", {"id": "absent"}), ("/v1/mute", {"muted": 1}),
                       ("/v1/devices/mac", {"name": ""})):
        assert set(json_reply(api("POST", path, data), 400)) == {"error"}
    refusal(api("POST", "/v1/devices/no/such/device", {"name": "New name"}), 404, "not_found")


@pytest.mark.parametrize("path,body", [
    ("/v1/skip", {}), ("/v1/test", {}), ("/v1/activity", {}),
])
def test_small_control_acknowledgements(api, path, body):
    result = json_reply(api("POST", path, body))
    assert result.keys() == {"ok"} and result["ok"] is True
    assert json_reply(api("POST", path, body, token="wrong"), 401) == {"error": "unauthorized"}


@pytest.mark.parametrize("selected", ["phone", "tablet", "laptop"])
def test_skip_reaches_only_the_selected_app_speaker(tray, api, tmp_path, selected):
    tokens = tmp_path / "tokens.json"
    with store.locked(tmp_path):
        store.register(tmp_path, "tablet", "Tablet", "ios", "tablet", "app")
        entries = store.token_registry(tokens)
        entries[hashlib.sha256(b"tablet-token").hexdigest()] = {"device": "tablet", "form": "tablet"}
        store.write(tokens, json.dumps(entries), private=True)
        store.write(tmp_path / "speaker", selected)
    spool = tmp_path / "events.jsonl"
    offset = spool.stat().st_size

    def event(stream):
        for line in stream:
            if line.startswith(b"event: "):
                data = json.loads(next(stream).removeprefix(b"data: "))
                assert next(stream) == f"id: {data['sequence']}\n".encode()
                assert next(stream) == b"\n"
                return line[7:].decode().strip(), data
        pytest.fail("event stream closed")

    with (api("GET", "/v1/events") as phone,
          api("GET", "/v1/events", token="tablet-token") as tablet,
          tray("GET", "/v1/events") as desktop):
        streams = {"phone": phone, "tablet": tablet, "laptop": desktop}
        for device, stream in streams.items():
            assert stream.status == 200 and stream.getheader("Content-Type") == "text/event-stream"
            kind, data = event(stream)
            assert kind == "state" and data["you"] == device and data["speaker"] == selected

        started = time.time()
        assert json_reply(tray("POST", "/v1/skip", {})) == {"ok": True}
        finished = time.time()
        # A marker after the POST proves absence without waiting for a socket timeout.
        api.hub.emit("skip", {"at": started - 3}, to="phone")
        api.hub.emit("test.marker", {})
        for device, stream in streams.items():
            skips = []
            while True:
                kind, data = event(stream)
                if kind == "test.marker":
                    break
                if kind == "skip":
                    skips.append(data)
            if device == selected and device != "laptop":
                assert len(skips) == 1 and skips[0].keys() == {"at", "sequence"}
                assert type(skips[0]["at"]) in (int, float) and started <= skips[0]["at"] <= finished
            else:
                assert not skips

    records = [json.loads(line) for line in spool.read_bytes()[offset:].splitlines()]
    if selected == "laptop":
        record, = records
        assert started <= record.pop("_spooled_at") <= finished
        assert record == {"hook_event_name": "Control", "control": "skip", "to": selected}
    else:
        assert not records


def test_skip_without_a_speaker_file_keeps_the_control_acknowledgement(request, tmp_path, monkeypatch):
    # Isolate the HTTP handler from regular housekeeping, which expects the selector to exist.
    monkeypatch.setattr(hub.Hub, "run", lambda service: service.stop.wait())
    api = request.getfixturevalue("api")
    (tmp_path / "speaker").unlink()

    assert json_reply(api("POST", "/v1/skip", {})) == {"ok": True}
    record = json.loads((tmp_path / "events.jsonl").read_bytes())
    assert record["hook_event_name"] == "Control" and record["control"] == "skip"


def test_skip_rate_limit_is_per_pairing_and_does_not_emit_a_control(tray, api, tmp_path, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(hub, "monotonic", lambda: clock[0])
    tokens = tmp_path / "tokens.json"
    second_token = hashlib.sha256(b"another-tray").hexdigest()
    with store.locked(tmp_path):
        entries = store.token_registry(tokens)
        entries[second_token] = {"device": "laptop", "form": "laptop"}
        store.write(tokens, json.dumps(entries), private=True)
        store.write(tmp_path / "speaker", "phone")
    api.hub.changed()

    with api.hub.subscribe("phone") as events:
        assert events.get_nowait()[0] == "state"
        for _ in range(5):
            assert json_reply(tray("POST", "/v1/skip", {})) == {"ok": True}
        assert json_reply(tray("POST", "/v1/skip", {}), 429) == {"error": "rate_limited", "code": "rate_limited"}
        assert json_reply(api("POST", "/v1/skip", {}, token="another-tray")) == {"ok": True}
        clock[0] += 1
        assert json_reply(tray("POST", "/v1/skip", {})) == {"ok": True}
        assert [events.get_nowait()[0] for _ in range(7)] == ["skip"] * 7
        with pytest.raises(Empty):
            events.get_nowait()

        for _ in range(events.maxsize - 1):
            events.put_nowait(("state", {}))
        assert json_reply(tray("POST", "/v1/skip", {})) == {"ok": True}
        assert events.qsize() == events.maxsize - 1
        api.hub.emit("test.marker", {})
        assert events in api.hub.clients and events.full()


def test_small_control_refusals(api):
    assert json_reply(api("POST", "/v1/listening", {"on": 1}), 400) == {"error": "expected boolean on"}
    assert set(json_reply(api("POST", "/v1/skip", b"[]"), 400)) == {"error"}
    refusal(api("POST", "/v1/activity", {"unexpected": True}), 400, "invalid_input")


@pytest.mark.parametrize("form", ["phone", "desktop"])
def test_voice_picker_contract_includes_required_fields_on_read_and_write(form, api, tray, tmp_path, monkeypatch):
    from test_voice_commands import catalog_factory

    catalog_factory(tmp_path, monkeypatch)
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "bella.safetensors").write_bytes((tmp_path / "checkout" / "voices" / "state.release").read_bytes())
    request = api if form == "phone" else tray
    path = "/v1/voices"
    before = json_reply(request("GET", path))
    tray.settings["desktop_voice_settings"] = ["laptop"]
    after = json_reply(request("POST", path, {"agent": "codex", "voice": "bella"}))

    for result, assignments in ((before, {}), (after, {"codex": "bella"})):
        assert result["default"] == "bella"
        assert result["by_agent"] == assignments
        assert isinstance(result["voices"], list) and len(result["voices"]) == 2
        for voice in result["voices"]:
            for field in ("id", "name", "accent", "source", "license", "status"):
                assert isinstance(voice[field], str), field
            assert type(voice["installed"]) is bool
        assert {voice["id"]: voice["installed"] for voice in result["voices"]} == {"bella": True, "clara": False}


def test_acknowledgement_routes_require_a_live_pairing(api):
    ident = "a" * 32
    posts = (
        "speaker", "mute", "skip", "listening", "playback", "devices/mac", "test",
        "reply-window/claim", "settings/reply-window", "voiceprint", "voices", "agents/setup", "tell",
        "utterance", f"cards/{ident}/answer", f"approvals/{ident}/answer", f"approvals/{ident}/voice",
        "approvals/settings", f"secret-requests/{ident}/answer", f"secret-requests/{ident}/deny",
        "settings/secret-requests", "t3/action", "t3/listen", "threads", "threads/help", "activity",
        "rules", "inbox/pin", "inbox/settle", "inbox/snooze", "inbox/seen", "inbox/replay",
        "privacy/purge", "route", "threads/handoff", "privacy/purge/preview",
    )
    writes = [("POST", path) for path in posts]
    writes += [("DELETE", "voiceprint"), ("PUT", "machines/mac/summary"), ("PUT", "settings/speech-policy"),
               ("PUT", "settings/language")]
    for method, path in writes:
        response = api(method, "/v1/" + path, {}, token="wrong")
        assert json_reply(response, 401) == {"error": "unauthorized"}, (method, path)


def test_language_write_acknowledgement(tray, api, language_pack_files, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(hub, "monotonic", lambda: clock[0])
    path = "/v1/settings/language"
    spanish, english = {"language": "es"}, {"language": "en"}
    tray.settings["desktop_voice_settings"] = []
    assert refusal(tray("PUT", path, spanish), 403, "forbidden") == {"error": "forbidden", "code": "forbidden"}
    tray.settings["desktop_voice_settings"] = ["laptop"]

    for request in (api, tray):
        refusal(request("PUT", path, {"language": "other"}), 400, "invalid_input")
        refusal(request("PUT", path, b" " * 4096 + b'{"language":"en"}'), 400, "invalid_input")
    assert json_reply(api("PUT", path, spanish)) == spanish
    assert json_reply(api("PUT", path, spanish)) == spanish  # No-op inside the change interval.
    refusal(api("PUT", path, english), 409, "settings_busy")
    assert json_reply(tray("PUT", path, english)) == english
    refusal(tray("PUT", path, spanish), 409, "settings_busy")
    clock[0] += hub.LANGUAGE_CHANGE_INTERVAL_S
    refusal(tray("PUT", path, {"language": "zh"}), 409, "language_not_installed")

    def unavailable(*_):
        raise OSError("synthetic pack error")

    monkeypatch.setattr(api.hub, "verify_language_pack", unavailable)
    refusal(api("PUT", path, spanish), 503, "language_unavailable")
    assert json_reply(api("GET", "/v1/state"))["language"] == "en"


def test_desktop_voice_grant_never_allows_voiceprint_deletion(tray):
    tray.settings["desktop_voice_settings"] = ["laptop"]
    response = tray("DELETE", "/v1/voiceprint", {"confirmed": True})
    assert refusal(response, 403, "forbidden") == {"error": "forbidden", "code": "forbidden"}


def test_tell_speech_command_can_return_unavailable(api):
    speech_policy.update(api.hub.root, {"replay": True})
    api.hub.policy.last = (time.time(), {"text": "Previously spoken"}, "Previously spoken")
    assert state(api("POST", "/v1/mute", {"muted": True}))["muted"] is True
    result = json_reply(api("POST", "/v1/tell", {"text": "repeat that", "via": "text"}))
    assert (result["verdict"], result["command"], result["status"]) == ("speech_command", "repeat", "unavailable")
    assert "id" not in result and result["message"] == ""


@pytest.mark.parametrize("transcript,verdict,address,message,candidates", [
    ("Tell Build to run the tests.", "send", "Build", "run the tests.", ["build"]),
    ("Tell Codex to run the tests.", "tie", "Codex", "run the tests.", ["build", "write"]),
    ("Tell Codex Pluto to check tests.", "none", "Codex Pluto", "check tests.", ["build", "write"]),
    ("Run the tests.", "ask", "", "Run the tests.", ["build", "write", "idle"]),
    ("Tell Idle to run tests.", "unroutable", "Idle", "run tests.", ["idle"]),
    ("", "empty", "", "", []),
    ("Skip.", "skip", "", "", []),
    ("Repeat that.", "speech_command", "", "", []),
])
def test_ordinary_utterance_verdict_contract(api, monkeypatch, transcript, verdict, address, message, candidates):
    now = time.time()
    sessions = [dict(origin="mac", thread=thread, title=title, agent=agent, tmux=pane, at=now - age)
                for thread, title, agent, pane, age in (
                    ("build", "Build", "codex", "%1", 180),
                    ("write", "Write", "codex", "%2", 181),
                    ("idle", "Idle", "claude", "", 182),
                )]
    monkeypatch.setattr(api.hub, "live_sessions", lambda: sessions)
    monkeypatch.setattr(hub, "_decode", lambda path: object())
    monkeypatch.setattr(api.hub.verification, "verify_pcm", lambda _: "off")
    monkeypatch.setattr(api.hub.stt, "transcribe_for_review", lambda *_: (transcript, "en", False))
    if verdict == "speech_command":
        speech_policy.update(api.hub.root, {"replay": True})
    body = json_reply(api("POST", "/v1/utterance", b"clip", content_type="audio/wav"))
    assert (body["verdict"], body["transcript"], body["address"], body["message"]) == (verdict, transcript, address, message)
    assert [row["thread"] for row in body["candidates"]] == candidates
    assert [row["thread"] for row in body["sessions"]] == ([] if verdict in ("skip", "speech_command") else ["build", "write", "idle"])
    assert body["verification"] == "off" and body["language"] == "en"
    assert body["auto_send_voice"] is False and body["tripwire_risky"] is False
    assert body["risky"] is bool(message)
    assert body["echo"] == ("To Build (Codex on mac): run the tests." if verdict == "send" else None)
    assert "card" not in body and "wake_ticket" not in body
    if verdict == "speech_command":
        assert (body["command"], body["status"]) == ("repeat", "empty")


def test_utterance_refusals_for_invalid_audio_input_and_unavailable_models(api, monkeypatch):
    route = "/v1/utterance"

    def upload(query=""):
        return api("POST", route + query, b"clip", content_type="audio/wav")

    refusal(upload("?reply_to=thread"), 400, "invalid_reply")
    refusal(upload("?reply_to=thread&window_id=" + "a" * 32), 409, "window_unavailable")
    assert set(json_reply(upload("?language=unknown"), 400)) == {"error"}
    assert json_reply(api("POST", route, b"clip", content_type="text/plain"), 400) == {
        "error": "send audio/mp4 or audio/wav, at most 4 MB"}

    def fail_with(error):
        def fail(_):
            raise error
        monkeypatch.setattr(hub, "_decode", fail)

    fail_with(hub.ModelUnavailable())
    refusal(upload(), 503, "stt_model_unavailable")
    fail_with(FileNotFoundError("synthetic missing dependency"))
    assert refusal(upload(), 503, "missing_dependency")["error"] == "synthetic missing dependency"
    fail_with(ValueError("invalid audio"))
    assert json_reply(upload(), 422) == {"error": "could not transcribe audio"}


def test_summary_echoes_mode_and_local_model(api, monkeypatch):
    service = api.hub
    monkeypatch.setattr(service, "catalog", lambda origin: {"origin": origin} if origin == "mac" else None)
    response = {"status": "ok", "data": {"mode": "local", "model": "model:8b", "local_models": ["model:8b"]}}
    monkeypatch.setattr(service, "command", lambda *_: response)
    route = "/v1/machines/mac/summary"
    assert json_reply(api("PUT", route, {"mode": "local", "model": "model:8b"})) == {
        "origin": "mac", **response["data"]}
    refusal(api("PUT", route, {"mode": "invalid"}), 400, "invalid_input")
    refusal(api("PUT", "/v1/machines/absent/summary", {"mode": "off"}), 404, "not_found")
    response["status"] = "queued"
    refusal(api("PUT", route, {"mode": "off"}), 504, "relay_timeout")
    response["status"] = "failed"
    refusal(api("PUT", route, {"mode": "off"}), 502, "adapter_failed")


def test_agent_setup_ready_and_native_trust_pending_are_distinct_2xx_results(api, monkeypatch):
    entry = {"id": "codex", "name": "Codex", "state": "needs setup", "setup": {"revision": "reviewed"}}
    catalog = {"found": [entry], "observed": time.time()}
    monkeypatch.setattr(api.hub, "catalog", lambda origin: catalog if origin == "mac" else None)
    result = {"id": "codex", "name": "Codex", "state": "needs setup", "trust": "review"}
    reply = {"status": "ok", "data": result}
    monkeypatch.setattr(api.hub, "command", lambda *_: reply)
    route = "/v1/agents/setup"
    body = dict(origin="mac", agent="codex", revision="reviewed", approved=True)
    assert json_reply(api("POST", route, body)) == {"origin": "mac", "agent": result}
    result.update(trust="disabled")
    assert json_reply(api("POST", route, body)) == {"origin": "mac", "agent": result}
    result.update(state="ready", trust="trusted")
    assert json_reply(api("POST", route, body)) == {"origin": "mac", "agent": result}
    refusal(api("POST", route, dict(body, approved=False)), 400, "invalid_input")
    refusal(api("POST", route, dict(body, revision="stale")), 409, "stale_setup")
    refusal(api("POST", route, dict(body, origin="absent")), 404, "not_found")
    reply["status"] = "queued"
    refusal(api("POST", route, body), 504, "relay_timeout")
    reply["status"] = "failed"
    refusal(api("POST", route, body), 502, "adapter_failed")
    catalog["observed"] = time.time() - 181
    refusal(api("POST", route, body), 409, "stale_catalog")


def test_policy_settings_and_rules_return_full_policy(api):
    route = "/v1/settings/speech-policy"
    updated = json_reply(api("PUT", route, {"replay": True}))
    assert updated == dict(speech_policy.DEFAULTS, replay=True) and updated["replay"] is True
    refusal(api("PUT", route, {"replay": 1}), 400, "invalid_input")
    rule = {"match": {"origin": "mac"}, "action": {"speakers": ["laptop"]}}
    added = json_reply(api("POST", "/v1/rules", {"add": rule}))
    [created] = added.pop("rules")
    assert re.fullmatch(r"[0-9a-f]{32}", created["id"])
    assert created == dict(rule, id=created["id"])
    assert added == {k: v for k, v in updated.items() if k != "rules"}
    assert json_reply(api("POST", "/v1/rules", {"remove": created["id"]})) == updated
    refusal(api("POST", "/v1/rules", {"remove": created["id"]}), 400, "invalid_input")


def test_policy_and_activity_refusals_on_unavailable_storage(api, monkeypatch):
    def offline(*args):
        raise OSError("synthetic storage failure")

    monkeypatch.setattr(speech_policy, "update", offline)
    monkeypatch.setattr(speech_policy, "edit_rules", offline)
    monkeypatch.setattr(store, "client_poll", offline)
    for method, route, body in (
        ("PUT", "/v1/settings/speech-policy", {"replay": True}),
        ("POST", "/v1/rules", {"add": {}}),
        ("POST", "/v1/rules", {"remove": "a" * 32}),
        ("POST", "/v1/activity", {}),
    ):
        refusal(api(method, route, body), 503, "policy_unavailable")


def test_t3_listen_acknowledges_the_applied_mode(api, tmp_path, monkeypatch):
    now = time.time()
    snapshot(tmp_path, "mac", row("target", now, t3=True))
    refresh_now(api.hub)
    features = ["listen"]
    monkeypatch.setattr(api.hub, "catalog", lambda _: {"t3Remote": {"features": features}})
    monkeypatch.setattr(t3_controls, "local_thread", lambda _: True)
    monkeypatch.setattr(t3_controls.quiet, "LISTEN_DIR", str(tmp_path / "listen"))

    def command(origin, kind, record):
        assert (origin, kind) == ("mac", "t3_remote")
        ok, data = t3_controls.receive(record)
        assert ok
        return {"status": "ok", "data": data}

    monkeypatch.setattr(api.hub, "command", command)
    route = "/v1/t3/listen"
    target = dict(origin="mac", thread="target", confirmed=True)
    for listen in ("on", "off", "auto"):
        result = json_reply(api("POST", route, dict(target, listen=listen)))
        assert result.keys() == {"ok", "listen"} and result["ok"] is True and result["listen"] == listen
    refusal(api("POST", route, dict(target, listen="invalid")), 400, "invalid_input")
    refusal(api("POST", route, dict(target, thread="absent", listen="on")), 404, "not_found")
    for status, code in ((502, "machine_failed"), (504, "machine_timeout")):
        monkeypatch.setattr(api.hub, "command", lambda *_: {"status": "queued" if status == 504 else "failed"})
        refusal(api("POST", route, dict(target, listen="on")), status, code)

    def unavailable(*args):
        raise OSError("synthetic machine failure")

    monkeypatch.setattr(api.hub, "command", unavailable)
    refusal(api("POST", route, dict(target, listen="on")), 503, "machine_unavailable")
    features.clear()
    refusal(api("POST", route, dict(target, listen="on")), 409, "unsupported")


def test_t3_action_refuses_invalid_requests_and_reports_native_failures(api, tmp_path, monkeypatch):
    snapshot(tmp_path, "mac", row("target", time.time(), t3=True))
    refresh_now(api.hub)
    remote = {"t3Remote": {"features": ["queue"]}}
    monkeypatch.setattr(api.hub, "catalog", lambda origin: remote if origin == "mac" else None)
    route = "/v1/t3/action"
    body = dict(origin="mac", thread="target", action="queue", text="Check tests.", confirmed=True)
    refusal(api("POST", route, dict(body, action="invalid")), 400, "invalid_input")
    refusal(api("POST", route, dict(body, thread="absent")), 404, "not_found")
    refusal(api("POST", route, dict(body, action="steer")), 409, "unsupported")
    refusal(api("POST", route, dict(body, confirmed=False, text="Restart the database.")), 409,
            "confirmation_required")
    for response, status, code in (
        ({"status": "failed"}, 502, "machine_failed"),
        ({"status": "queued"}, 504, "machine_timeout"),
        ({"status": "ok", "data": {"code": "not_found"}}, 404, "not_found"),
        ({"status": "ok", "data": {"code": "confirmation_required"}}, 409, "confirmation_required"),
    ):
        monkeypatch.setattr(api.hub, "command", lambda *_: response)
        refusal(api("POST", route, body), status, code)


def test_start_refusals_after_catalog_validation(api, monkeypatch):
    now = time.time()
    catalog = dict(rev="rev", observed=now, projects=[{"id": "project", "name": "Hearwire"}],
                   agents=[{"instance": "codex", "models": [{"id": "model"}]}])
    monkeypatch.setattr(api.hub, "catalog", lambda origin: catalog if origin == "mac" else None)
    route = "/v1/threads"
    body = dict(origin="mac", catalogRev="rev", project="project", instance="codex",
                model="model", message="Run tests.", confirmed=True)
    refusal(api("POST", route, dict(body, handoff={})), 400, "invalid_input")
    stale = dict(source={"origin": "mac", "thread": "old"}, snapshot="a" * 32, approvedText="Recap")
    refusal(api("POST", route, dict(body, handoff=stale)), 409, "snapshot_changed")
    refusal(api("POST", route, dict(body, message="Restart the database.", confirmed=False)), 409,
            "confirmation_required")
    refusal(api("POST", route, dict(body, runtimeMode="full-access")), 409, "unsupported")
    for result, status, code in (
        ({"status": "failed"}, 502, "adapter_failed"),
        ({"status": "queued"}, 504, "relay_timeout"),
        ({"status": "failed", "detail": "t3_start_pending"}, 409, "start_pending"),
        ({"status": "failed", "detail": store.START_UNCERTAIN}, 504, "start_uncertain"),
    ):
        monkeypatch.setattr(api.hub, "command", lambda *_args, **_kwargs: result)
        refusal(api("POST", route, body), status, code)
        refusal(api("POST", "/v1/threads/help", {"origin": "mac", "confirmed": True}), status, code)


def test_inbox_write_acknowledgements(api, tmp_path):
    now = time.time()
    snapshot(tmp_path, "mac", row("target", now, agent="claude"))
    refresh_now(api.hub)
    target = dict(origin="mac", thread="target")
    revision = api.hub.inbox.find("mac", "target")["revision"]
    for action, fields, backend in (("pin", {"pinned": True}, None), ("seen", {"revision": revision}, None),
                                    ("settle", {}, "hearwire"), ("snooze", {"until": now + 60}, "hearwire")):
        route = "/v1/inbox/" + action
        result = json_reply(api("POST", route, dict(target, **fields)))
        assert result["ok"] is True
        assert result == ({"ok": True, "backend": backend} if backend else {"ok": True})
        refusal(api("POST", route, dict(target, **fields, thread="absent")), 404, "not_found")
    refusal(api("POST", "/v1/inbox/seen", dict(target, revision="stale")), 409, "revision_changed")


def test_inbox_replay_supports_minimal_clip_after_metadata_is_gone(api, tmp_path):
    line = "a" * 32
    route = "/v1/inbox/replay"
    refusal(api("POST", route, {"id": line}), 404, "clip_unavailable")
    url = f"/v1/audio/{line}.m4a"
    (tmp_path / "audio" / (line + ".m4a")).write_bytes(b"fixture")
    assert json_reply(api("POST", route, {"id": line})) == {"id": line, "audio": url}
    clip = {"id": line, "audio": url, "at": store.iso(time.time()), "origin": "mac", "thread": "target"}
    api.hub.inbox.remember_clip(clip)
    assert json_reply(api("POST", route, {"id": line})) == clip
    refusal(api("POST", route, {"id": "invalid"}), 400, "invalid_input")
