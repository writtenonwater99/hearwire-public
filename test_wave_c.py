from collections import deque
import json
import time

import pytest

import hub
import inbox
import inbox_relay
import relay_writes
import test_desktop_scope
import test_hub
import test_inbox
import test_inbox_t3


api = test_hub.api
legacy_hub = test_hub.legacy_hub
tray = test_desktop_scope.tray
database = test_inbox_t3.database
row = test_inbox.row
snapshot = test_inbox.snapshot
reply = test_hub.json_reply


@pytest.fixture(autouse=True)
def no_background_housekeeping(monkeypatch):
    monkeypatch.setattr(hub.Hub, "run", lambda service: service.stop.wait())


def event(stream):
    assert stream.status == 200
    for line in stream:
        if line.startswith(b"event: "):
            data = json.loads(next(stream).removeprefix(b"data: "))
            assert type(data["sequence"]) is int
            assert next(stream) == f"id: {data['sequence']}\n".encode()
            assert next(stream) == b"\n"
            return line[7:].decode().strip(), data
    pytest.fail("event stream closed")


def listings(response):
    def walk(rows):
        for item in rows:
            yield (item["origin"], item["thread"]), item
            yield from walk(item["children"])

    return {key: item for project in reply(response)["projects"] for key, item in walk(project["threads"])}


def test_snapshot_cursor_and_legacy_stream_follow_live(api):
    api.hub.emit("before", {})
    baseline = reply(api("GET", "/v1/state"))["event_sequence"]
    with api("GET", "/v1/events") as stream:
        kind, data = event(stream)
        assert kind == "state"
        assert data["sequence"] == data["event_sequence"] == baseline
        api.hub.emit("first", {"sequence": -7})
        api.hub.emit("second", {})
        assert event(stream) == ("first", {"sequence": baseline + 1})
        assert event(stream) == ("second", {"sequence": baseline + 2})
    assert reply(api("GET", "/v1/state"))["event_sequence"] == baseline + 2


@pytest.mark.parametrize("source", ["query", "header", "both"])
def test_resume_replays_only_missed_events_in_order_then_follows_live(api, source):
    api.hub.emit("already-seen", {})
    cursor = reply(api("GET", "/v1/state"))["event_sequence"]
    message = {"nested": ["original"]}
    api.hub.emit("missed", message)
    message["nested"].append("mutated")
    api.hub.emit("also-missed", {})
    path = "/v1/events" + (f"?resumeFrom={cursor}" if source != "header" else "")
    headers = {"Last-Event-ID": str(cursor) if source == "header" else "invalid"} if source != "query" else {}
    with api("GET", path, extra_headers=headers) as stream:
        # This races subscription setup. It must arrive once whether it lands in replay or live.
        api.hub.emit("live", {})
        assert event(stream) == ("missed", {"sequence": cursor + 1, "nested": ["original"]})
        assert event(stream) == ("also-missed", {"sequence": cursor + 2})
        assert event(stream) == ("live", {"sequence": cursor + 3})


def test_resume_from_latest_waits_for_new_event(api):
    api.hub.emit("already-seen", {})
    cursor = reply(api("GET", "/v1/state"))["event_sequence"]
    with api("GET", f"/v1/events?resumeFrom={cursor}") as stream:
        api.hub.emit("live", {})
        assert event(stream) == ("live", {"sequence": cursor + 1})


@pytest.mark.parametrize(("query", "headers"), [
    ("?resumeFrom=xyz", {}), ("?resumeFrom=", {"Last-Event-ID": "0"}), ("?resumeFrom=-1", {}),
    ("?resumeFrom=1&resumeFrom=1", {}), ("", {"Last-Event-ID": str(2**53)}),
    ("", {"Last-Event-ID": "invalid"}),
])
def test_invalid_or_future_cursor_requires_one_snapshot(api, query, headers):
    api.hub.emit("already-seen", {})
    latest = reply(api("GET", "/v1/state"))["event_sequence"]
    with api("GET", "/v1/events" + query, extra_headers=headers) as stream:
        assert event(stream) == ("snapshot_required", dict(type="snapshot_required", reason="gap", sequence=latest))
        api.hub.emit("live", {})
        assert event(stream) == ("live", {"sequence": latest + 1})


def test_ring_boundary_and_slow_backlog(api):
    initial = api.hub.event_sequence
    for index in range(hub.EVENT_HISTORY_SIZE + 1):
        api.hub.emit("history", {"index": index})
    latest = api.hub.event_sequence
    assert len(api.hub.event_history) == hub.EVENT_HISTORY_SIZE
    with api("GET", f"/v1/events?resumeFrom={initial}") as stream:
        assert event(stream) == ("snapshot_required", dict(type="snapshot_required", reason="gap", sequence=latest))
    with api("GET", f"/v1/events?resumeFrom={initial + 1}") as stream:
        for index in range(1, hub.EVENT_HISTORY_SIZE + 1):
            assert event(stream) == ("history", {"index": index, "sequence": initial + index + 1})
        api.hub.emit("live", {})
        assert event(stream) == ("live", {"sequence": latest + 1})


def test_replay_uses_current_device_scope_and_targeting(api, tray, monkeypatch):
    monkeypatch.setattr(hub.approval_api, "desktop_allowed", lambda device: device == "laptop")
    tray.settings["desktop_cross_machine"] = ["laptop"]
    cursor = api.hub.event_sequence
    api.hub.emit("line", dict(id="mac-line", _scope_origin="mac", text="remote line"))
    api.hub.emit("approval", dict(id="mac-review", _scope_origin="mac", device="phone", state="pending"))
    api.hub.emit("needs", dict(origin="laptop", _cross_origin=True, child_request={"child_origin": "mac"}))
    api.hub.emit("window", dict(origin="laptop", device="phone"))
    api.hub.emit("state", {"recent": [{"origin": "laptop"}, {"origin": "mac"}]})
    api.hub.emit("line", dict(id="laptop-line", _scope_origin="laptop", text="local line"))
    api.hub.emit("approval", dict(id="laptop-review", _scope_origin="laptop", device="phone", state="pending"))
    tray.settings.clear()
    with tray("GET", f"/v1/events?resumeFrom={cursor}") as stream:
        kind, state = event(stream)
        assert kind == "state" and state["recent"] == [{"origin": "laptop"}]
        assert state["you"] == "laptop" and state["device_form"] == "laptop"
        assert event(stream) == ("line", dict(id="laptop-line", origin="laptop", text="local line", sequence=cursor + 6))
        assert event(stream) == ("approval", dict(id="laptop-review", state="pending", sequence=cursor + 7))
        api.hub.emit("marker", {})
        assert event(stream) == ("marker", {"sequence": cursor + 8})


def test_expired_skip_and_live_only_voice_opening_are_not_replayed(api, monkeypatch):
    monkeypatch.setattr(api.hub.key_updates, "phone_current", lambda line: True)
    cursor = api.hub.event_sequence
    api.hub.emit("skip", {"at": time.time() - 60}, to="phone")
    api.hub.emit("line", dict(id="opening", audio="/audio", device="phone", prompt_start_expires_at=time.time() + 30))
    api.hub.emit("marker", {})
    with api("GET", f"/v1/events?resumeFrom={cursor}") as stream:
        assert event(stream) == ("marker", {"sequence": cursor + 3})


def test_sequence_on_desktop_count_changes(tray, monkeypatch):
    get = hub.Subscriber.get
    monkeypatch.setattr(hub.Subscriber, "get", lambda self, block=True, timeout=None: get(self, block, .01))
    counts = dict(pending_approvals=0, pending_secret_requests=0)
    monkeypatch.setattr(hub.Handler, "desktop_counts", lambda _self: dict(counts))
    with tray("GET", "/v1/events") as stream:
        kind, state = event(stream)
        assert kind == "state"
        counts["pending_approvals"] += 1
        assert event(stream) == ("desktop.counts", dict(counts, sequence=state["sequence"] + 1))


def test_purged_replay_cursor_requires_snapshot(api):
    cursor = api.hub.event_sequence
    api.hub.emit("line", dict(id="purged", text="purged"))
    api.hub.clear_event_history()
    api.hub.emit("marker", {})
    with api("GET", f"/v1/events?resumeFrom={cursor}") as stream:
        assert event(stream) == ("snapshot_required", dict(type="snapshot_required", reason="gap", sequence=cursor + 2))


def test_cursor_from_a_prior_hub_instance_cannot_replay_new_history(tmp_path, monkeypatch):
    seeds = iter((100, 10))
    monkeypatch.setattr(hub.secrets, "randbits", lambda _bits: next(seeds))
    old = hub.Hub(tmp_path)
    old.emit("old", {})
    restarted = hub.Hub(tmp_path)
    restarted.emit("new", {})
    with restarted.subscribe(sse=True, resume_from=old.event_sequence) as subscriber:
        assert subscriber.replay == ((11, "snapshot_required", dict(type="snapshot_required", reason="gap"), None),)


def pending(kind="approval", *, user_only=False, blocking=True):
    return dict(kind=kind, user_only=user_only, blocking=blocking)


def test_non_t3_auto_settles_at_seven_days_and_respects_exclusions(api, tmp_path, monkeypatch):
    now = [time.time()]
    monkeypatch.setattr(api.hub.inbox, "clock", lambda: now[0])
    at = now[0] - 7 * 86400
    snapshot(tmp_path, "laptop",
             row("claude", at, agent="claude"), row("codex", at, "idle", agent="codex"),
             row("antigravity", at, agent="antigravity"), row("terminal", at, "idle", agent="terminal"),
             row("less-than-a-week", at + 1), row("pin", at, pinned=True), row("user-pin", at),
             row("working", at, "working"), row("needs", at, "needs"), row("native-t3", at, t3=True),
             row("has-pending", at, pending_request=pending(blocking=False)), row("parent", at),
             row("helper", at, "needs", pending_request=pending(), lineage="subagent", parent="parent"))
    test_inbox.refresh_now(api.hub)
    api.hub.inbox.annotate(("laptop", "user-pin"), pinned=True)
    rows = listings(api("GET", "/v1/inbox"))
    assert {key[1] for key, item in rows.items() if item["settled"]} == {"claude", "codex", "antigravity", "terminal"}
    assert rows[("laptop", "parent")]["child_request"]["kind"] == "approval"
    now[0] += 1
    assert listings(api("GET", "/v1/inbox"))[("laptop", "less-than-a-week")]["settled"]


def test_manual_unsettle_starts_a_fresh_window_and_new_activity_restarts_it(api, tmp_path, monkeypatch):
    now = [time.time()]
    monkeypatch.setattr(api.hub.inbox, "clock", lambda: now[0])
    snapshot(tmp_path, "laptop", row("terminal", now[0] - inbox.AUTO_SETTLE_AFTER_S, "idle"))
    test_inbox.refresh_now(api.hub)
    key = "laptop", "terminal"

    def settled():
        return listings(api("GET", "/v1/inbox"))[key]["settled"]

    assert settled()
    assert reply(api("POST", "/v1/inbox/settle", dict(origin=key[0], thread=key[1], settled=False)))["ok"]
    assert api.hub.inbox.preferences_by_thread()[key]["unsettled_at"] == now[0]
    now[0] += inbox.AUTO_SETTLE_AFTER_S - 1
    assert not settled()
    now[0] += 1
    assert settled()
    snapshot(tmp_path, "laptop", row("terminal", now[0], "idle", "new-activity"))
    test_inbox.refresh_now(api.hub)
    assert not settled()


def test_auto_settle_kwarg_and_legacy_unset_preferences(tmp_path, monkeypatch):
    now = [time.time()]
    service = hub.Hub(tmp_path, machine="laptop", auto_settle_after_s=5)
    monkeypatch.setattr(service.inbox, "clock", lambda: now[0])
    snapshot(tmp_path, "laptop", row("terminal", now[0] - 8, "idle"))
    test_inbox.refresh_now(service)
    service.inbox.annotate(("laptop", "terminal"), settled=False)

    def settled():
        return service.inbox.listing("phone", {})["projects"][0]["threads"][0]["settled"]

    now[0] += 4
    assert not settled()
    now[0] += 1
    assert settled()


PARENT_ENVIRONMENT = "2f1e5f9f-ccbb-4a6e-a86f-435e45ed4f95"


def test_t3_projection_and_relay_publish_parent_identity(database, tmp_path):
    writer, reader = database
    now = time.time()
    test_inbox_t3.thread(writer, "delegate", now, {
        "delegatedFrom": dict(environmentId=PARENT_ENVIRONMENT, threadId="parent", title="Parent"),
    })
    writer.commit()
    local_id = "32c93698-b0d7-4c3d-8877-5ef269f3aa01"
    reader.db.with_name("environment-id").write_text(local_id + "\n", encoding="ascii")
    body = json.loads(inbox_relay.snapshot(reader, tmp_path / "hooks"))
    assert body["environment_id"] == local_id
    item, = body["threads"]
    assert item["delegated_from"] == dict(origin=PARENT_ENVIRONMENT, thread="parent")
    relay_writes.dispatch(tmp_path, "mac", "registry", body)
    rows, _, _, environment = inbox.read_snapshot(tmp_path / "thread-registry" / "mac.json", "mac")
    assert environment == local_id and rows[("mac", "delegate")]["delegated_from"] == item["delegated_from"]
    assert rows[("mac", "delegate")]["parent"] is None
    assert not relay_writes.registry(dict(threads=[dict(item, delegated_from=dict(origin="../escape", thread="parent"))]))


def test_relay_downgrade_strips_delegation_metadata(monkeypatch):
    calls = deque()

    def request(host, verb, data, timeout):
        calls.append((host, verb, json.loads(json.dumps(data)), timeout))
        if "environment_id" in data:
            raise inbox_relay.relay_client.RegistryRejected("old registry schema")

    monkeypatch.setattr(inbox_relay.relay_client, "enabled", lambda: True)
    monkeypatch.setattr(inbox_relay.relay_client, "request", request)
    monkeypatch.setattr(inbox_relay, "start", lambda publish, _stop: publish)
    publish = inbox_relay.start_remote([], "hub", ".hearwire", "mac")
    child = row("child", time.time(), delegated_from=dict(origin="laptop", thread="parent"), pending_request=pending())
    body = json.dumps(dict(environment_id=PARENT_ENVIRONMENT, threads=[child])).encode()
    publish(body)
    publish(body)
    assert len(calls) == 3
    assert calls[0][2]["threads"] == [child]
    assert all(data == {"threads": [{key: value for key, value in child.items() if key != "delegated_from"}]}
               for _, _, data, _ in list(calls)[1:])


def test_cross_origin_approval_rolls_up_only_when_both_threads_are_visible(api, tray, tmp_path):
    now = time.time()
    parent = row("parent", now - inbox.AUTO_SETTLE_AFTER_S - 10, "idle")
    relay_writes.dispatch(tmp_path, "laptop", "registry", dict(environment_id=PARENT_ENVIRONMENT, threads=[parent]))
    ref = dict(environmentId=PARENT_ENVIRONMENT, threadId="parent")
    snapshot(tmp_path, "mac", row("delegate", now - 2, "working", delegatedFrom=ref, t3=True),
             row("parent", now - 2, "working"))
    test_inbox.refresh_now(api.hub)
    cursor = api.hub.event_sequence
    snapshot(tmp_path, "mac", row("delegate", now, "needs", "approval", delegatedFrom=ref,
                                  t3=True, pending_request=pending(), title="Remote delegate"),
             row("parent", now - 2, "working"),
             row("old-delegate", now, "needs", lineage="delegated", parent="parent", pending_request=pending()),
             row("ordinary-question", now, "needs", delegated_from=dict(origin="laptop", thread="parent"),
                 pending_request=pending("user_input")),
             row("side-chat-question", now, "needs", delegated_from=dict(origin="laptop", thread="parent"),
                 lineage="side_chat", pending_request=pending("user_input")),
             row("user-only-question", now, "needs", delegated_from=dict(origin="laptop", thread="parent"),
                 pending_request=pending("user_input", user_only=True)))
    test_inbox.refresh_now(api.hub)
    visible = listings(api("GET", "/v1/inbox"))
    parent, other_parent = visible[("laptop", "parent")], visible[("mac", "parent")]
    assert parent["child_request"] == dict(kind="approval", child_origin="mac", child_id="delegate",
                                           child_title="Remote delegate", count=2)
    assert parent["status_detail"] == "needs_approval" and not parent["settled"]
    assert other_parent["child_request"] is None
    assert visible[("mac", "delegate")]["delegated_from"] == dict(origin="laptop", thread="parent")
    assert listings(tray("GET", "/v1/inbox"))[("laptop", "parent")]["child_request"] is None
    with (tray("GET", f"/v1/events?resumeFrom={cursor}") as scoped,
          api("GET", f"/v1/events?resumeFrom={cursor}") as full):
        api.hub.emit("marker", {})
        assert event(scoped)[0] == "marker"
        parent_events = []
        while (item := event(full))[0] != "marker":
            if item[1]["origin"] == "laptop":
                parent_events.append(item)
        [(kind, status)] = parent_events
        assert kind == "needs" and status["child_request"] == parent["child_request"]
        assert "_cross_origin" not in status
