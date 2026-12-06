from datetime import datetime
import hashlib
import json
import os
import time
from types import SimpleNamespace

import pytest

import hub
import hub_store as store
from hook import remote_relay, speak
import policy_commands as commands
import policy_hub
import speech_policy as policy
from test_hub import api, legacy_hub


@pytest.fixture
def service(tmp_path):
    result = hub.Hub(tmp_path)
    with store.locked(tmp_path):
        store.register(tmp_path, "desk", "Desk", "windows", "desktop", "ssh")
        store.register(tmp_path, "mac", "Mac", "macos", "laptop", "ssh")
        store.register(tmp_path, "phone", "Phone", "ios", "phone", "app")
    return result


def event(text, *, thread="a", title="Build", **kwargs):
    return dict(hook_event_name="Stop", last_assistant_message=text, _thread=thread,
                _title=title, _origin="desk", **kwargs)


def envelopes(service):
    return [item for line in (service.root / "events.jsonl").read_text().splitlines()
            if (item := json.loads(line))["hook_event_name"] == "PolicySpeech"]


def test_defaults_keep_legacy_relay_and_hub_output(service):
    item = event("Done.", _spooled_at=time.time())
    with service.subscribe() as client:
        client.get_nowait()
        service.accept(item)
        service.tick()
        kind, line = client.get_nowait()
    assert kind == "line"
    assert set(line) == {"id", "at", "device", "project", "agent", "text", "audio", "language"}
    assert (line["device"], line["text"], line["audio"]) == ("desk", "Done.", None)
    assert envelopes(service) == [] and not service.pending
    assert not (service.root / "policy-active").exists() and not (service.root / policy.FILE).exists()
    assert remote_relay.decide("desk " + json.dumps(item), time.time(), me="desk")[0] == remote_relay.SPEAK


def test_daily_quiet_holds_replies_then_delivers_one_digest(service, monkeypatch):
    now = [datetime(2026, 11, 20, 22).timestamp()]
    monkeypatch.setattr(policy_hub, "time", SimpleNamespace(time=lambda: now[0], monotonic=time.monotonic))
    monkeypatch.setattr(service.policy, "summary_settings", lambda: {"summary": "off"})
    policy.update(service.root, dict(quiet_hours=dict(start="21:00", end="06:00", allow=[]), digest=True))
    service.accept(event("Done."))
    service.accept(event("Finished.", thread="b", title="Refactor"))
    service.accept(event("Which branch should I use?", thread="c"))
    assert [item["priority"] for item in envelopes(service)] == ["question"]
    assert len(service.policy.held) == 2
    now[0] += 9 * 3600
    service.tick()
    service.tick()
    assert len(envelopes(service)) == 2
    assert envelopes(service)[-1]["speech"]["text"] == "2 agents finished while you were away: Build, Refactor."
    assert not service.policy.held


def test_mute_and_offline_return(service, monkeypatch):
    monkeypatch.setattr(service.policy, "summary_settings", lambda: {"summary": "off"})
    policy.update(service.root, dict(digest=True))
    store.change(service.root, "mute")
    service.accept(event("Done."))
    service.accept(event("What should I do?", thread="q"))
    service.tick()
    assert envelopes(service) == []
    store.change(service.root, "unmute")
    service.tick()
    assert [item["priority"] for item in envelopes(service)] == ["question", "reply"]
    then = time.time() - 120
    os.utime(service.root / "seen/desk", (then, then))
    service.accept(event("Done.", title="Checks"))
    assert len(envelopes(service)) == 2
    (service.root / "seen/desk").touch()
    service.tick()
    assert envelopes(service)[-1]["speech"]["text"] == "1 agent finished while you were away: Checks."


def test_phone_only_permission_routes_even_with_desk_selected(service):
    policy.update(service.root, dict(
        quiet_hours=dict(start="01:00", end="23:00", allow=[]),
        rules=[dict(id="ask", match=dict(priority="permission"), action=dict(speakers=["phone"]))]))
    item = dict(hook_event_name="PermissionRequest", _source="codex", _origin="desk")
    with service.subscribe("phone") as phone, service.subscribe("other") as other:
        phone.get_nowait()
        other.get_nowait()
        service.accept(item)
        assert envelopes(service) == []
        path, line, _ = service.pending[0]
        assert json.loads(path.read_text())["policy"] is True
        assert (line["device"], line["priority"]) == ("phone", "permission")
        store.write(path.with_suffix(".p0"), json.dumps(dict(text="Codex needs permission.", final=True)))
        service.tick()
        delivered = [data for kind, data in list(phone.queue) if kind == "line"]
        ignored = [data for kind, data in list(other.queue) if kind == "line"]
        assert len(delivered) == len(ignored) == 1
        assert delivered[0]["audio"].endswith("-p0.m4a")
        assert ignored[0]["audio"] is None


def test_multi_room_follow_and_headphones(service, monkeypatch):
    when = [time.time()]
    monkeypatch.setattr(policy_hub, "time", SimpleNamespace(time=lambda: when[0], monotonic=time.monotonic))
    policy.update(service.root, dict(follow_me=True, follow_grace_seconds=15))
    state = service.snapshot(False)
    service.policy.signal("mac", state, activity=when[0])
    service.accept(event("First"))
    when[0] += 1
    service.policy.signal("desk", state, activity=when[0])
    service.accept(event("Second"))
    when[0] += 16
    service.accept(event("Third"))
    assert [item["targets"] for item in envelopes(service)] == [["mac"], ["mac"], ["desk"]]
    policy.update(service.root, dict(speakers=["desk", "mac"], headphones_only=True))
    service.policy.signal("mac", state, headphones=True)
    service.accept(event("Fourth"))
    assert envelopes(service)[-1]["targets"] == ["mac"]
    service.policy.signal("desk", state, headphones=True)
    service.accept(event("Fifth"))
    assert envelopes(service)[-1]["targets"] == ["desk", "mac"]


def test_replay_uses_completed_playback_and_omitted_text(service):
    policy.update(service.root, dict(replay=True))
    state = service.snapshot(False)
    original = "The deployment succeeded. " * 38 + "The canary check was green."
    service.accept(event(original, title="Deploy"))
    first, = envelopes(service)
    assert commands.local_command(service, "Repeat that.")["status"] == "empty"
    service.accept(dict(hook_event_name="PolicyPlayed", _spooled_at=time.time(), device="mac",
                        line=first["line"], text="Wrong device."))
    assert service.policy.last is None
    service.accept(dict(hook_event_name="PolicyPlayed", _spooled_at=time.time(), device="desk",
                        line=first["line"], text="I heard the opener and a short summary."))
    service.accept(event("This hasn't played.", thread="b", title="Other"))
    result = commands.local_command(service, "Hey Hearwire, repeat that!")
    assert result["status"] == "ok" and result["verdict"] == "speech_command" and result["message"] == ""
    replay = envelopes(service)[-1]["speech"]
    assert replay["text"] == "I heard the opener and a short summary." and replay["project"] == "Deploy"
    assert service.policy.replay("more", state) == "ok"
    more = envelopes(service)[-1]["speech"]["text"]
    assert more.endswith("The canary check was green.") and len(more) < len(original)
    assert commands.local_command(service, "say more", allow=False)["status"] == "confirmation_required"


def test_api_settings_rules_activity_and_local_commands(api):
    assert api("GET", commands.SETTINGS, token="bad").status == 401
    assert json.load(api("GET", commands.SETTINGS)) == policy.DEFAULTS
    assert api("PUT", commands.SETTINGS, {"invalid": True}).status == 400
    assert api("POST", commands.ACTIVITY, {"device": "desk"}).status == 400
    assert not (api.hub.root / "clients" / "phone").exists()
    prefs = json.load(api("PUT", commands.SETTINGS, {"replay": True, "follow_me": True}))
    assert prefs["replay"] and prefs["follow_me"] and not prefs["digest"]
    assert api("POST", commands.ACTIVITY, {}).status == 200
    assert (api.hub.root / "clients" / "phone").is_file()
    assert list(api.hub.policy.activity) == ["phone"]
    assert json.load(api("GET", commands.RULES)) == []
    rule = {"id": "phone-asks", "match": {"priority": "permission"}, "action": {"speakers": ["phone"]}}
    assert json.load(api("POST", commands.RULES, {"add": rule}))["rules"] == [rule]
    result = json.load(api("POST", commands.TEST, {"hook_event_name": "PermissionRequest"}))
    assert result == {"priority": "permission", "targets": ["phone"], "reason": None}
    assert json.load(api("POST", commands.RULES, {"remove": "phone-asks"}))["rules"] == []
    for path in ("/v1/route", "/v1/tell"):
        result = json.load(api("POST", path, {"text": "say more", "via": "text"}))
        assert result["verdict"] == "speech_command" and result["message"] == ""


def test_activity_checks_app_transport_before_recording_presence(api):
    root = api.hub.root
    entries = store.token_registry(root / "tokens.json")
    entries[hashlib.sha256(b"wrong-form").hexdigest()] = {"device": "laptop", "form": "phone"}
    store.write(root / "tokens.json", json.dumps(entries), private=True)

    assert api("POST", commands.ACTIVITY, {}, token="wrong-form").status == 400
    assert not (root / "clients" / "laptop").exists()
    assert next(d for d in store.inspect(root)["devices"] if d["id"] == "laptop")["online"] is None


def test_phone_playback_ack_enables_repeat_off_the_manual_speaker(api):
    assert api("POST", commands.ACTIVITY, {}).status == 200
    assert api("PUT", commands.SETTINGS, {"speakers": ["phone"], "replay": True}).status == 200
    service = api.hub
    with service.lock:
        service.accept(event("This is the result."))
        path, line, _ = service.pending[0]
        store.write(path.with_suffix(".p0"), json.dumps(dict(text="The spoken result.", final=True)))
        service.tick()
    line_id = line["id"] + "-p0"
    assert service.last_owner == ("laptop", False)
    assert api("POST", "/v1/playback", {"line": line_id}).status == 200
    assert api("POST", "/v1/playback", {"line": line_id}).status == 409
    assert json.load(api("POST", "/v1/route", {"text": "repeat that"}))["status"] == "ok"
    request = json.loads(service.pending[0][0].read_text())
    assert request["device"] == "phone" and request["event"]["text"] == "The spoken result."


@pytest.mark.parametrize("mode", ["claude", "local"])
def test_digest_uses_explicit_existing_summary_backend(monkeypatch, mode):
    captured = []
    monkeypatch.setattr(speak, "request_summary",
                        lambda prompt, backend, config, **kw: captured.append((prompt, backend, config)) or "Build passed.")
    options = {"summary": mode, "summary_model": "example"}
    output = policy_hub.digest_text([event("Ran verification.")], options)
    assert captured and captured[0][1:] == (mode, options)
    assert "Ran verification." in captured[0][0]
    assert output == "1 agent finished while you were away: Build passed."


def test_rule_cli_operations_use_same_config(service):
    rule = {"id": "pause", "match": {"origin": "desk"}, "action": {"hold": True}}
    assert commands.execute(service.root, "add", rule) == commands.execute(service.root, "list") == [rule]
    assert commands.execute(service.root, "test", event("Build ready."))["reason"] == "rule_hold"
    assert commands.execute(service.root, "remove", "pause") == []
