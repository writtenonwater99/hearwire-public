"""Phone wake follows the shared, server-owned ticket gate."""
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

import hub
import hub_store as store
import phone_wake
import wake_remote
from test_hub import api, json_reply, legacy_hub


PROFILE = "1" * 64
SAFE = "Check the tests."
UPLOAD = "/v1/utterance?trigger=wake"


@pytest.fixture
def phone(api, monkeypatch):
    facts = SimpleNamespace(enabled=True, busy=False, profile=PROFILE, verdict="pass", decoded=0,
                            phrase=f"Tell Build to {SAFE}", sent=[], uncertain=False)
    monkeypatch.setattr(phone_wake, "enabled", lambda _: facts.enabled)
    monkeypatch.setattr(wake_remote, "playback_status",
                        lambda *_: dict(speaking=facts.busy, muted=False))

    def decode(_):
        facts.decoded += 1
        return object()

    def verify(_, *, profile_sha256=None):
        if profile_sha256 is not None:
            assert profile_sha256 == facts.profile
        return facts.verdict

    monkeypatch.setattr(hub, "_decode", decode)
    api.hub.verification = SimpleNamespace(profile_digest=lambda: facts.profile, verify_pcm=verify)
    monkeypatch.setattr(api.hub.stt, "transcribe_pcm", lambda *_: (facts.phrase, "en"))
    # Wake uploads use the review recognizer so its uncertainty reaches the wake ticket.
    monkeypatch.setattr(api.hub.stt, "transcribe_for_review", lambda *_: (facts.phrase, "en", facts.uncertain))
    monkeypatch.setattr(api.hub, "live_sessions", lambda: [
        dict(thread=thread, origin=origin, title=title, tmux="%1", at=time.time())
        for thread, origin, title in [("build", "laptop", "Build"), ("elsewhere", "mac", "Other")]])
    monkeypatch.setattr(api.hub, "command", lambda _, kind, fields, **kw: dict(
        status="ok", data=dict(thread=fields["thread"], connector="tmux", state="ready")))
    real_talk = store.talk

    def talk(root, op, payload):
        if op == "send":
            facts.sent.append(json.loads(payload))
            return {"status": "delivered"}
        return real_talk(root, op, payload)

    monkeypatch.setattr(store, "talk", talk)
    api.hub.auto_send_voice = True
    return api, facts


def audio(api, url=UPLOAD):
    return api("POST", url, b"isolated fixture", content_type="audio/wav")


def payload(result):
    return dict(trigger="wake", wake_ticket=result["wake_ticket"], origin="laptop",
                thread="build", text=result["message"], confirmed=False)


def refused(response, code, status=409):
    result = json_reply(response, status)
    assert result["code"] == code and isinstance(result["error"], str)


@pytest.mark.parametrize("flow", ["edit", "choose"])
def test_targeted_wake_preview_response_vector(phone, monkeypatch, flow):
    api, facts = phone
    now = 1_800_000_000
    age = 0 if flow == "edit" else 180
    monkeypatch.setattr(hub.talkback, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(wake_remote, "uuid", SimpleNamespace(
        uuid4=lambda: SimpleNamespace(hex=("a" if flow == "edit" else "b") * 32)))
    monkeypatch.setattr(api.hub, "live_sessions", lambda: [
        dict(thread="build", origin="laptop", title="Build", agent="codex", tmux="%1", at=now - age),
        dict(thread="elsewhere", origin="mac", title="Other", agent="codex", tmux="%2", at=now - age)])
    if flow == "edit":
        original = json.load(audio(api))
        assert original["verdict"] == "send"
        target = original["candidates"][0]
        text = "  Repeat  the build checks.  "
    else:
        facts.phrase = SAFE
        original = json.load(audio(api))
        assert original["verdict"] == "ask"
        assert len(original["candidates"]) == 2
        assert "wake_ticket" not in original
        target = original["candidates"][1]
        text = original["message"]
    response = api("POST", "/v1/route", dict(trigger="wake", origin=target["origin"], thread=target["thread"],
                                           text=text))
    laptop = {"origin": "laptop", "thread": "build", "label": "Build (Codex on laptop)",
              "name": "Build", "agent": "Codex", "machine": "laptop", "ago": age,
              "route": "tmux", "online": None, "readable": False, "last": None}
    mac = {"origin": "mac", "thread": "elsewhere", "label": "Other (Codex on mac)",
           "name": "Other", "agent": "Codex", "machine": "mac", "ago": age,
           "route": "tmux", "online": None, "readable": False, "last": None}
    if flow == "edit":
        message, candidate = "Repeat  the build checks.", laptop
        ticket = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    else:
        message, candidate = "Check the tests.", mac
        ticket = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    assert json_reply(response) == {
        "transcript": message, "address": "", "message": message, "verdict": "send", "risky": True,
        "candidates": [candidate], "sessions": [laptop, mac], "echo": f"To {candidate['label']}: {message}",
        "verification": "off", "owner_enrolled": True, "auto_send_voice": True, "language": "en",
        "tripwire_risky": True, "wake_auto_send": False, "wake_ticket": ticket, "uncertain": False,
    }
    assert not facts.sent


def test_phone_wake_uses_server_facts_and_consumes_one_ticket(phone):
    api, facts = phone
    assert json.load(api("GET", "/v1/state"))["phone_wake_tickets"] is True
    result = json.load(audio(api, UPLOAD + "&verification=reject&owner_enrolled=false&language=invalid"))
    assert result["wake_auto_send"] is True
    assert result["language"] == "en"
    body = payload(result)
    refused(api("POST", "/v1/tell", dict(body, wake_ticket=None, confirmed=True)), "wake_ticket_required")
    refused(api("POST", "/v1/tell", dict(body, text=SAFE + " changed", confirmed=True)), "wake_ticket_mismatch")
    refused(api("POST", "/v1/tell", dict(body, origin="mac", thread="elsewhere", confirmed=True)),
            "wake_ticket_mismatch")
    facts.profile = "2" * 64
    refused(api("POST", "/v1/tell", dict(body, confirmed=True)), "wake_ticket_mismatch")
    facts.profile = PROFILE
    assert not facts.sent
    assert api("POST", "/v1/tell", body).status == 200
    refused(api("POST", "/v1/tell", body), "wake_ticket_reused")
    assert [record["text"] for record in facts.sent] == [result["message"]]


def test_expired_ticket_and_edited_preview_need_fresh_confirmation(phone, tmp_path, monkeypatch):
    api, facts = phone
    original = payload(json.load(audio(api)))
    path = wake_remote.state_path(tmp_path, "phone", "wake-drafts")
    record = json.loads(path.read_text(encoding="utf8"))
    # Expire using the record rather than sleeping or depending on scheduler timing.
    store.write(path, json.dumps(dict(record, expires=0)), private=True)
    refused(api("POST", "/v1/tell", dict(original, confirmed=True)), "wake_ticket_expired")
    monkeypatch.setattr(hub.policy_commands, "local_command", lambda *_args, **_kwargs: pytest.fail("spoken command"))
    edited = dict(original, text="  Skip  ", verification="pass", owner_enrolled=True, risky=False)
    preview = json.load(api("POST", "/v1/route", edited))
    assert preview["message"] == "Skip" and preview["wake_auto_send"] is False
    send = payload(preview)
    refused(api("POST", "/v1/tell", send), "wake_confirmation_required")
    assert api("POST", "/v1/tell", dict(send, confirmed=True)).status == 200
    assert facts.sent[0]["text"] == "Skip"


@pytest.mark.parametrize("mode", ["off", "borderline", "hold", "auto_off", "tripwire"])
def test_wake_auto_send_is_refused_until_confirmed(phone, mode):
    api, facts = phone
    if mode == "off":
        facts.profile, facts.verdict = None, "off"
    elif mode == "borderline":
        facts.verdict = "borderline"
    result = json.load(audio(api))
    if mode == "hold":
        api.hub.borderline_hold("phone", start=True)
    elif mode == "auto_off":
        api.hub.auto_send_voice = False
    body = payload(result)
    if mode == "tripwire":
        # A change to the current server policy still requires confirmation.
        original = hub.talkback.risky
        try:
            hub.talkback.risky = lambda *_: True
            refused(api("POST", "/v1/tell", body), "wake_confirmation_required")
        finally:
            hub.talkback.risky = original
    else:
        refused(api("POST", "/v1/tell", dict(body, via="text", verification="pass", owner_enrolled=True)),
                "wake_confirmation_required")
    assert not facts.sent
    assert api("POST", "/v1/tell", dict(body, confirmed=True)).status == 200


def test_reject_and_playback_block_without_delivery(phone):
    api, facts = phone
    facts.busy = True
    refused(audio(api), "wake_playback_active")
    assert facts.decoded == 0
    facts.busy, facts.verdict = False, "reject"
    result = json_reply(audio(api))
    assert result["verdict"] == "rejected_speaker"
    assert result["verification"] == "reject" and "wake_ticket" not in result
    assert result["message"] == result["transcript"] == "" and result["candidates"] == []
    assert wake_remote.hold_active(api.hub.root, "phone")
    facts.verdict = "pass"
    body = payload(json.load(audio(api)))
    facts.busy = True
    refused(api("POST", "/v1/tell", dict(body, confirmed=True)), "wake_playback_active")
    facts.busy = False
    assert api("POST", "/v1/tell", dict(body, confirmed=True)).status == 200


def test_server_claim_marks_reply_window_and_binds_its_target(phone):
    api, facts = phone
    facts.phrase = SAFE
    with api.hub.lock:
        api.hub.changed()
        api.hub.reply_windows.settings["enabled"] = True
        target = api.hub.live_sessions()[0]
        _, window = api.hub.reply_windows.complete("a" * 32, "phone", target, "Build", True)
    assert api("POST", "/v1/reply-window/claim", dict(window_id=window["id"], trigger="wake")).status == 200
    bound = f"/v1/utterance?window_id={window['id']}&reply_to=build"
    facts.busy = True
    refused(audio(api, bound), "wake_playback_active")
    facts.busy = False
    response = audio(api, bound)
    assert response.status == 200
    result = json.load(response)
    body = payload(result)
    refused(api("POST", "/v1/tell", dict(body, origin="mac", thread="elsewhere")), "wake_ticket_mismatch")
    assert api("POST", "/v1/tell", body).status == 200
    assert facts.sent[0]["thread"] == "build"


def test_unmarked_keeps_the_legacy_protocol_and_wake_off_rejects_wake_markers(phone):
    api, facts = phone
    standard = audio(api, "/v1/utterance").read()
    facts.enabled, facts.busy = False, True
    assert "phone_wake_tickets" not in json.load(api("GET", "/v1/state"))
    assert audio(api, "/v1/utterance").read() == standard
    # Wake markers need a valid wake ticket: with wake off they are refused, never an ordinary Tell or draft.
    refused(audio(api), "not_enabled", 403)
    refused(audio(api, "/v1/utterance?trigger=anything"), "not_enabled", 403)
    for fields in ({"trigger": "wake"}, {"wake_ticket": "absent"}, {"trigger": "wake", "wake_ticket": "absent"}):
        for path in ("/v1/tell", "/v1/route"):
            refused(api("POST", path, dict(origin="laptop", thread="build", text=SAFE, confirmed=True, **fields)),
                    "not_enabled", 403)
    assert not facts.sent
    assert api("POST", "/v1/tell", dict(origin="laptop", thread="build", text=SAFE, confirmed=True)).status == 200
    assert len(facts.sent) == 1


def test_uncertain_wake_dictation_cannot_auto_send(phone):
    api, facts = phone
    sure = json.load(audio(api))
    assert sure["uncertain"] is False and sure["wake_auto_send"] is True
    facts.uncertain = True
    result = json.load(audio(api))
    assert result["uncertain"] is True
    assert result["risky"] is True and result["wake_auto_send"] is False
    # The ticket carries the uncertainty: an unconfirmed send is refused.
    refused(api("POST", "/v1/tell", payload(result)), "wake_confirmation_required")
    assert not facts.sent


def test_concurrent_phone_tells_spend_one_ticket(phone):
    api, facts = phone
    body = payload(json.load(audio(api)))

    def send(_):
        response = api("POST", "/v1/tell", body)
        return response.status, json.load(response)

    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = dict(pool.map(send, range(2)))
    assert replies[200]["status"] == "delivered"
    assert replies[409]["code"] == "wake_ticket_reused"
    assert len(facts.sent) == 1


def test_capability_follows_the_local_owner_grant(tmp_path, monkeypatch):
    import wake
    from hook import routing

    monkeypatch.setattr(routing, "ROOT", tmp_path)
    service = SimpleNamespace(machine="hub")
    assert phone_wake.enabled(service) is False
    wake.save_grant(tmp_path, True)
    assert phone_wake.enabled(service) is True
    wake.save_grant(tmp_path, False)
    assert phone_wake.enabled(service) is False


def test_phone_state_playback_shape_and_missing_monitor(phone):
    api, _ = phone
    state = json.load(api("GET", "/v1/state"))
    speaking = state["speaking"]
    assert set(speaking) == {"active", "until", "reason"}
    assert speaking["active"] is True
    assert speaking["reason"] == "monitor_unavailable"
    assert type(speaking["until"]) in (int, float)
    assert speaking["until"] > time.time()


def test_phone_playback_reason_is_omitted_byte_for_byte_with_wake_off(phone, monkeypatch):
    api, facts = phone
    deadline = time.time() + 3600
    issue = {}
    monkeypatch.setattr(wake_remote, "playback_gate", lambda *_: (deadline, 0, issue))
    facts.enabled = False
    baseline = api("GET", "/v1/state").read()
    issue.update(reason="no_playback_report", device="mac")
    assert api("GET", "/v1/state").read() == baseline
    facts.enabled = True
    assert json.load(api("GET", "/v1/state"))["speaking"] == {
        "active": True, "until": deadline, "reason": "no_playback_report", "device": "mac",
    }


def test_owner_grant_alone_monitors_queued_long_and_stale_desktop_playback(tmp_path, monkeypatch):
    import wake
    from hook import routing

    root, desk = tmp_path / "hub", tmp_path / "desk"
    desk.mkdir()
    (desk / "spool").mkdir()
    monkeypatch.setattr(routing, "ROOT", tmp_path)
    monkeypatch.setitem(routing.settings, "local_speaker", False)
    service = hub.Hub(root, machine="main", render_phone=False)
    with store.locked(root):
        store.register(root, "laptop", "Laptop", "windows", "laptop", "ssh")
    clock = [time.time()]
    virtual = SimpleNamespace(time=lambda: clock[0], time_ns=lambda: int(clock[0] * 1e9))
    monkeypatch.setattr(wake_remote, "time", virtual)
    monkeypatch.setattr(hub, "time", virtual)
    service.sample_wake_playback()
    assert not (root / wake_remote.MONITOR_FILE).exists()
    assert service.snapshot()["speaking"] == {"active": False, "until": 0}
    wake.save_grant(tmp_path, True)
    marker = root / wake_remote.MONITOR_FILE
    assert service.snapshot()["speaking"]["active"] is True

    write = store.write

    def write_at_clock(path, *args, **kwargs):
        write(path, *args, **kwargs)
        if path == marker:
            os.utime(marker, (clock[0], clock[0]))

    monkeypatch.setattr(store, "write", write_at_clock)

    def refresh():
        service.sample_wake_playback()

    def sample():
        refresh()
        (desk / "heartbeat").write_text(str(clock[0]), encoding="utf8")
        state = wake_remote.local_sample(desk, True, clock[0])
        wake_remote.desktop_sample(root, "laptop", dict(op="playback", **state))

    refresh()
    assert wake_remote.monitoring(root) and not list((root / "catalogs").glob("*.json"))
    assert service.snapshot()["speaking"]["active"] is True  # no first report
    queued = desk / "spool" / "1-pending.json"
    queued.touch()
    sample()
    assert service.snapshot()["speaking"]["active"] is True
    clock[0] += 130
    (desk / "speaking").touch()
    queued.unlink()
    sample()
    assert service.snapshot()["speaking"]["active"] is True
    clock[0] += wake_remote.PLAYBACK_FRESH_S + 1
    refresh()
    assert service.snapshot()["speaking"]["active"] is True  # selected laptop unreachable
    (desk / "speaking").unlink()
    sample()
    expected = clock[0] + wake_remote.PLAYBACK_TAIL_S
    assert service.snapshot()["speaking"] == {"active": True, "until": expected}
    clock[0] = expected + 1
    assert service.snapshot()["speaking"] == {"active": False, "until": expected}
    sample_path = wake_remote.state_path(root, "laptop", "wake-samples")
    store.write(sample_path, json.dumps(dict(at=clock[0], speaking=False, tail=float("inf"))), private=True)
    assert service.snapshot()["speaking"] == {"active": True, "until": clock[0] + wake_remote.PLAYBACK_TAIL_S,
                                             "reason": "no_playback_report", "device": "laptop"}


def test_hub_doctor_names_connected_mac_without_playback_reports(tmp_path, monkeypatch):
    import diagnostics
    import wake_cli

    root = tmp_path / "hub"
    service = hub.Hub(root, render_phone=False)
    with store.locked(root):
        store.register(root, "mac", "Mac", "macos", "laptop", "ssh")
    store.write(root / "speaker", "unassigned")
    (root / wake_remote.MONITOR_FILE).touch()
    monkeypatch.setattr(phone_wake, "enabled", lambda _: True)
    state = service.snapshot()["speaking"]
    assert state["active"] is True
    assert (state["reason"], state["device"]) == ("no_playback_report", "mac")
    monkeypatch.setattr(diagnostics.routing, "directory", root)
    monkeypatch.setitem(diagnostics.routing.settings, "hub_serve", True)
    report = dict(enabled=True, detail="Wake on")
    monkeypatch.setattr(wake_cli, "status", lambda _: dict(report))
    expected = "Waiting for a playback report from mac. Update or restart Hearwire on that machine."
    assert expected in diagnostics.wake_report(tmp_path)["detail"]
    report["enabled"] = False
    assert diagnostics.wake_report(tmp_path)["detail"] == "Wake on"
