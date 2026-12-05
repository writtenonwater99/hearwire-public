import hashlib
import json
from queue import Empty
import time

import pytest

from hub import Hub
import hub_store as store
import inbox
import test_hub

api = test_hub.api
legacy_hub = test_hub.legacy_hub


def row(thread, now, phase="finished", revision="one", **fields):
    return dict(thread=thread, at=now, phase=phase, revision=revision, **fields)


def snapshot(root, origin, *threads, issues=()):
    directory = root / "thread-registry"
    directory.mkdir(mode=0o700, exist_ok=True)
    store.write(directory / f"{origin}.json", json.dumps(dict(threads=threads, issues=issues)))


def load_response(response, status=200):
    assert response.status == status
    return json.loads(response.read())


def refresh_now(hub):
    with hub.inbox.lock:
        hub.inbox.next_scan = 0
    hub.inbox.tick(hub.emit, hub.snapshot(False)["devices"])


def test_inbox_api_per_device_status_and_groups(api, tmp_path, capsys):
    now = time.time()
    snapshot(tmp_path, "laptop",
             row("root", now, project="My private project", t3=True),
             row("child", now - 1, "working", parent="root", t3=True),
             row("terminal", now - 2, "idle", project="Other", transcript="/private/path.jsonl", agent="claude"))
    snapshot(tmp_path, "mac", row("root", now, "needs", project="Other"))
    refresh_now(api.hub)
    path = "/v1/inbox"
    load_response(api("GET", path, token="wrong"), 401)
    projects = load_response(api("GET", path + "?project=My%20private%20project"))["projects"]
    root, = projects[0]["threads"]
    assert (root["origin"], root["status"], root["children"][0]["status"]) == ("laptop", "new_reply", "working")
    terminal, = load_response(api("GET", path + "?origin=laptop&status=done"))["projects"][0]["threads"]
    assert terminal["readable"] and "transcript" not in terminal
    load_response(api("GET", path + "?pinned=yes"), 400)
    load_response(api("POST", path + "/seen", dict(origin="laptop", thread="root", revision="stale")), 409)
    load_response(api("POST", path + "/seen", dict(origin="laptop", thread="root", revision="one")))
    load_response(api("POST", path + "/pin", dict(origin="laptop", thread="root", pinned=True)))
    pinned, = load_response(api("GET", path + "?pinned=true"))["projects"][0]["threads"]
    assert pinned["status"] == "done"

    token_file = store.records(tmp_path, "tokens.json", {})
    token_file[hashlib.sha256(b"second").hexdigest()] = dict(name="other", device="tablet")
    store.write(tmp_path / "tokens.json", json.dumps(token_file))
    pinned, = load_response(api("GET", path + "?pinned=true", token="second"))["projects"][0]["threads"]
    assert pinned["status"] == "new_reply"
    assert "My%20private%20project" not in capsys.readouterr().err
    restarted = Hub(tmp_path)
    refresh_now(restarted)
    assert restarted.inbox.listing("phone", {"pinned": True})["projects"][0]["threads"][0]["status"] == "done"


def test_inbox_transitions_on_existing_sse_bus(tmp_path):
    service = Hub(tmp_path, machine="laptop")
    at = time.time()
    snapshot(tmp_path, "laptop", row("t", at, t3=True), row("snoozed", at, "working"))
    with service.subscribe() as client:
        assert client.get_nowait()[0] == "state"
        refresh_now(service)
        with pytest.raises(Empty):
            client.get_nowait()
        service.inbox.annotate(("laptop", "snoozed"), snoozed_until=at + 60)
        snapshot(tmp_path, "laptop", row("t", at + 1, "needs", "two", t3=True),
                 row("snoozed", at + 1, "needs", "two"))
        refresh_now(service)
        event, payload = client.get_nowait()
        assert event == "needs" and payload["revision"] == "two" and payload["origin"] == "laptop"
        snapshot(tmp_path, "laptop", row("snoozed", at + 1, "needs"), issues=["schema"])
        refresh_now(service)
        assert service.inbox.find("laptop", "t")["phase"] == "needs"
        with pytest.raises(Empty):
            client.get_nowait()

        snapshot(tmp_path, "laptop", row("t", at + 2, "finished", "three", t3=True))
        refresh_now(service)
        event, payload = client.get_nowait()
        assert event == "finished" and payload["revision"] == "three"
        snapshot(tmp_path, "laptop", row("t", at + 3, "finished", "three", t3=True, title="Changed title"))
        refresh_now(service)
        with pytest.raises(Empty):
            client.get_nowait()


def test_inbox_actions_use_owning_machine_and_existing_clip(api, tmp_path, monkeypatch):
    now = time.time()
    snapshot(tmp_path, "mac", row("t3id", now, t3=True))
    snapshot(tmp_path, "laptop", row("term", now, project="Terminal", transcript="/server/only", agent="claude"))
    refresh_now(api.hub)
    calls = []

    def command(origin, kind, fields):
        calls.append((origin, kind, fields))
        data = {"applied": False} if kind == "inbox_manage" else {"messages": [{"role": "assistant", "text": "reply"}]}
        return dict(status="ok", data=data)

    monkeypatch.setattr(api.hub, "command", command)
    prefix = "/v1/inbox/"
    ids = dict(origin="mac", thread="t3id")
    assert load_response(api("POST", prefix + "settle", ids))["backend"] == "hearwire"
    assert load_response(api("POST", prefix + "snooze", dict(ids, until=now + 60)))["backend"] == "hearwire"
    result = load_response(api("GET", prefix + "reply?origin=laptop&thread=term&transcript=/unsafe"))
    assert result["text"] == "reply"
    assert [(origin, kind) for origin, kind, fields in calls] == [
        ("mac", "inbox_manage"), ("mac", "inbox_manage"), ("laptop", "read")]
    assert calls[-1][2]["transcript"] == "/server/only"
    assert api.hub.inbox.listing("phone", {"settled": True, "snoozed": True})["projects"]

    key = "a" * 32 + "-p0"
    clip_url = f"/v1/audio/{key}.m4a"
    load_response(api("POST", prefix + "replay", {"id": key}), 404)
    (tmp_path / "audio" / (key + ".m4a")).write_bytes(b"original rendered audio")
    api.hub.emit("line", dict(id=key, at=store.iso(now), audio=clip_url, group=key[:32], part=0, **ids))
    assert load_response(api("GET", prefix + "lines?origin=mac&thread=t3id"))["lines"][0]["id"] == key
    assert load_response(api("POST", prefix + "replay", {"id": key}))["audio"] == clip_url
    assert api("GET", clip_url).read() == b"original rendered audio"
    assert api("POST", prefix + "replay", {"id": "../speaker"}).status == 400


def test_pending_child_visible_when_legacy_sessions_fill_machine_limit(api, tmp_path, monkeypatch):
    now = time.time()
    monkeypatch.setattr(inbox, "THREADS_PER_MACHINE", 2)
    snapshot(tmp_path, "laptop", row("child", now - 100, "needs", t3=True, parent="parent"),
             row("parent", now - 99, "working", t3=True))
    store.write(tmp_path / "sessions.jsonl", json.dumps(dict(origin="laptop", thread="recent", at=now, last="Done")) + "\n")
    refresh_now(api.hub)
    projects = load_response(api("GET", "/v1/inbox?origin=laptop"))["projects"]
    parent, = projects[0]["threads"]
    child, = parent["children"]
    assert (parent["thread"], child["thread"], child["status"]) == ("parent", "child", "needs")


def test_legacy_sessions_and_registry_expiry(tmp_path):
    service = Hub(tmp_path, machine="laptop")
    now = time.time()
    store.write(tmp_path / "sessions.jsonl", json.dumps(dict(origin="laptop", thread="legacy", at=now, last="old reply")) + "\n")
    snapshot(tmp_path, "laptop",
             row("old", now - inbox.RETENTION - 1),
             row("working", now - inbox.RETENTION - 1, "working", t3=True))
    refresh_now(service)
    assert service.inbox.find("laptop", "legacy")["phase"] == "finished"
    assert service.inbox.find("laptop", "old") is None
    assert service.inbox.find("laptop", "working")["phase"] == "working"


def test_a_republished_registry_is_read_on_the_next_tick_not_the_next_scan(tmp_path):
    now = time.time()
    clock = [now]
    box = inbox.Inbox(tmp_path, "laptop", clock=lambda: clock[0])
    snapshot(tmp_path, "laptop", row("root", now, "working", t3=True))
    box.refresh([])
    assert box.records[("laptop", "root")]["phase"] == "working"

    clock[0] += 0.1                                      # inside the early-scan spacing
    snapshot(tmp_path, "laptop", row("root", now, "finished", revision="two", t3=True))
    box.refresh([])
    assert box.records[("laptop", "root")]["phase"] == "working"

    clock[0] += 0.2                                      # past the spacing, still before the one-second scan
    box.refresh([])
    assert box.records[("laptop", "root")]["phase"] == "finished"
    assert box.read_at["laptop"][1] == clock[0]


def test_an_unchanged_or_unreadable_registry_keeps_the_one_second_scan(tmp_path, monkeypatch):
    now = time.time()
    clock = [now]
    box = inbox.Inbox(tmp_path, "laptop", clock=lambda: clock[0])
    snapshot(tmp_path, "laptop", row("root", now, t3=True))
    reads = []
    real = inbox.read_snapshot

    def counted(path, origin):
        reads.append(clock[0])
        return real(path, origin)

    monkeypatch.setattr(inbox, "read_snapshot", counted)
    box.refresh([])
    for _ in range(3):                                   # idle ticks: no change, no read
        clock[0] += 0.3
        box.refresh([])
    assert reads == [now]

    def broken(path, origin):
        reads.append(clock[0])
        raise ValueError("torn snapshot")

    monkeypatch.setattr(inbox, "read_snapshot", broken)
    clock[0] = now + 1.0
    snapshot(tmp_path, "laptop", row("root", now, revision="two", t3=True))
    box.refresh([])                                      # the normal scan finds it unreadable
    for _ in range(3):
        clock[0] += 0.3
        box.refresh([])                                  # no early retry of the same signature
    assert reads == [now, now + 1.0]
    clock[0] = now + 2.0
    box.refresh([])
    assert len(reads) == 3                               # retried at the normal pace


def test_busy_origin_does_not_force_retries_of_another_origins_broken_file(tmp_path, monkeypatch):
    now = time.time()
    clock = [now]
    box = inbox.Inbox(tmp_path, "laptop", clock=lambda: clock[0])
    devices = [{"id": "mac", "transport": "ssh"}]
    snapshot(tmp_path, "mac", row("root", now, t3=True))
    snapshot(tmp_path, "laptop", row("root", now, t3=True))
    box.refresh(devices)
    mac_file = tmp_path / "thread-registry" / "mac.json"
    mac_file.write_text("{", encoding="utf-8")
    attempts = []
    real_read = inbox.read_snapshot

    def counted(path, origin):
        if origin == "mac":
            attempts.append(clock[0])
        return real_read(path, origin)

    monkeypatch.setattr(inbox, "read_snapshot", counted)
    for turn in range(5):
        clock[0] = now + 0.3 * (turn + 1)
        snapshot(tmp_path, "laptop", row("root", now, revision=str(turn), t3=True))
        box.refresh(devices)
        assert box.records[("laptop", "root")]["revision"] == str(turn)
        assert box.records[("mac", "root")]["revision"] == "one"
        assert {"origin": "mac", "code": "snapshot_unavailable"} in box.issues
    assert attempts == [now + 0.3, now + 1.5]

    clock[0] += 0.3
    snapshot(tmp_path, "mac", row("root", now, revision="recovered", t3=True))
    box.refresh(devices)
    assert box.records[("mac", "root")]["revision"] == "recovered"
    assert box.issues == []


def test_frequent_unchanged_refreshes_limit_registry_stats(tmp_path, monkeypatch):
    now = time.time()
    clock = [now]
    box = inbox.Inbox(tmp_path, "laptop", clock=lambda: clock[0])
    snapshot(tmp_path, "laptop", row("root", now, t3=True))
    box.refresh([])
    probes = []
    real_signature = inbox.signature

    def counted(path):
        if path.name == "laptop.json":
            probes.append(clock[0])
        return real_signature(path)

    monkeypatch.setattr(inbox, "signature", counted)
    for tick in range(1, 100):
        clock[0] = now + tick * 0.01
        box.refresh([])
    assert len(probes) == 3


def test_native_inbox_manage_bridges_immediate_refresh_until_registry_catches_up(api, tmp_path, monkeypatch):  # noqa: F811
    now = time.time()
    snapshot(tmp_path, "mac", row("t3id", now, "finished", revision="rev1", project="Proj", t3=True))
    refresh_now(api.hub)
    monkeypatch.setattr(api.hub, "catalog", lambda origin: {"t3Remote": {"features": ["organize"]}})
    monkeypatch.setattr(api.hub, "command", lambda origin, kind, fields: dict(status="ok", data={"applied": True}))

    ids = dict(origin="mac", thread="t3id")
    assert load_response(api("POST", "/v1/inbox/pin", dict(ids, pinned=True)))["backend"] == "t3"
    assert load_response(api("GET", "/v1/inbox?pinned=true"))["projects"][0]["threads"][0]["pinned"] is True

    assert load_response(api("POST", "/v1/inbox/snooze", dict(ids, until=now + 60)))["backend"] == "t3"
    assert load_response(api("GET", "/v1/inbox?snoozed=true"))["projects"][0]["threads"][0]["snoozed"] is True

    assert load_response(api("POST", "/v1/inbox/settle", ids))["backend"] == "t3"
    assert load_response(api("GET", "/v1/inbox?settled=false"))["projects"] == []
    assert load_response(api("GET", "/v1/inbox?settled=true"))["projects"][0]["threads"][0]["settled"] is True

    # Once the thread wakes up with a new revision, the bridge must not hold it settled.
    snapshot(tmp_path, "mac", row("t3id", now + 1, "working", revision="rev2", project="Proj", t3=True))
    refresh_now(api.hub)
    woke, = load_response(api("GET", "/v1/inbox?settled=false"))["projects"][0]["threads"]
    assert woke["settled"] is False and woke["status"] == "working"


def test_unsettle_uses_native_organize_and_bridges_stale_projection(api, tmp_path, monkeypatch):
    from types import SimpleNamespace

    import inbox_actions
    import t3_controls

    now = time.time()
    snapshot(tmp_path, "mac", row("t", now, t3=True, settled=True))
    refresh_now(api.hub)
    actions = []
    connection = SimpleNamespace(call=lambda tool, **fields: actions.append((tool, fields)))
    connection.connect = lambda: connection

    def command(origin, kind, fields):
        assert (origin, kind) == ("mac", "inbox_manage")
        ok, data = inbox_actions.manage(fields)
        return dict(status="ok", data=data) if ok else dict(status="failed")

    monkeypatch.setattr(api.hub, "catalog", lambda origin: {"t3Remote": {"features": ["organize"]}})
    monkeypatch.setattr(api.hub, "command", command)
    monkeypatch.setattr(t3_controls.remote, "may_write", lambda _: True)
    monkeypatch.setattr(t3_controls.remote, "client", lambda: connection)
    result = load_response(api("POST", "/v1/inbox/settle", dict(origin="mac", thread="t", settled=False)))
    assert result["backend"] == "t3"
    assert actions == [("t3_thread_organize", {"threadId": "t", "action": "unsettle"})]
    assert api.hub.inbox.listing("phone", {"settled": False})["projects"]
