"""Exercise the relay write boundary entirely in a temporary hub."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import subprocess
import time

import pytest

from relay_writes import dispatch, local_forward


def send(root, verb, body, origin="desk"):
    return dispatch(root, origin, verb, body)


def lines(path):
    return [json.loads(line) for line in path.read_bytes().splitlines()]


SAY = dict(version=1, kind="speak", text="hello", agent="gemini", project="work")
FORWARD = dict(session=None, event=SAY)


@pytest.mark.parametrize("origin", ["../peer", "muted", "unassigned", "policy", "", None, "CON"])
def test_origin(tmp_path, origin):
    with pytest.raises(ValueError):
        send(tmp_path, "forward", FORWARD, origin)
    assert not list(tmp_path.iterdir())


def test_owner_policy_and_local(tmp_path):
    (tmp_path / '.bound-hub-v1').touch()
    assert send(tmp_path, "forward", FORWARD)["handled"]
    (tmp_path / "speaker").write_text("desk")
    body = dict(session=dict(thread="own", origin="desk", at=1), event=SAY)
    assert send(tmp_path, "forward", body) == {"ok": True, "handled": False}
    assert lines(tmp_path / "sessions.jsonl")[0]["at"] > 1
    assert local_forward(tmp_path, "desk", FORWARD)["handled"]
    marker = tmp_path / "policy-active"
    marker.touch()
    assert send(tmp_path, "forward", body)["handled"]
    marker.unlink()
    for content in ('{"follow_me":true}', 'unreadable'):
        (tmp_path / "speech-policy.json").write_text(content)
        with pytest.raises(ValueError):
            send(tmp_path, "forward", FORWARD)
    caption, local, policy = lines(tmp_path / 'events.jsonl')
    assert (caption['to'], local['_origin'], policy['to']) == ('unassigned', 'desk', 'policy')
    assert caption['speech']['_origin'] == policy['speech']['_origin'] == 'desk'
    assert all(row['_spooled_at'] > 1 for row in (caption, local, policy))


def test_terminal_wrapper_start_is_session_only(tmp_path):
    body = dict(session=dict(thread="tw-123", agent="opencode"), event=dict(
        hook_event_name="SessionStart", session_id="tw-123", _source="opencode", _title="project"))
    assert send(tmp_path, "forward", body)["handled"]
    assert lines(tmp_path / "sessions.jsonl")[0]["origin"] == "desk"
    assert not (tmp_path / "events.jsonl").exists()


def test_t3_forward_cleans_stored_metadata_and_text_before_speech(tmp_path):
    (tmp_path / '.bound-hub-v1').touch()
    title = "Build\x1b[31m\u202e\u200b\nTask\ta\u0301\u0301"
    message = "First\x1b[2J\u202e\nSecond\tline"
    body = dict(session=dict(thread="mcp:one", t3=True, title=title), event=dict(
        hook_event_name="Stop", _thread="mcp:one", _title=title, last_assistant_message=message))
    assert send(tmp_path, "forward", body)["handled"]
    session, = lines(tmp_path / "sessions.jsonl")
    record, = lines(tmp_path / "events.jsonl")
    assert record["hook_event_name"] == "CaptionReply"
    event = record["speech"]
    assert session["title"] == event["_title"] == "Build Task a\u0301"
    assert event["last_assistant_message"] == "First\nSecond line"


@pytest.mark.parametrize("body", [
    dict(session=dict(thread="t", origin="peer"), event=SAY),
    dict(session=None, event=dict(SAY, _origin="peer")),
    dict(session=None, event=dict(SAY, hook_event_name="PolicySpeech")),
    dict(session=None, event=dict(hook_event_name="AppReply", to="phone", speech=SAY)),
    dict(session=None, event=dict(hook_event_name="CaptionReply", to="muted", speech=SAY)),
    dict(session=None, event=dict(hook_event_name="PolicyReply", to="policy", speech=SAY)),
    dict(session=None, event=dict(SAY, to="phone")),
    dict(session=None, event=SAY, to="phone"),
    dict(session=None, event=dict(SAY, _mcp=True)),
    dict(session=None, event=dict(SAY, text="a" * 16385)),
    dict(session=None, event=dict(SAY, version=True)),
    dict(session=None, event=dict(hook_event_name="Stop", _spooled_at=float("nan"))),
])
def test_rejected_forward_writes_no_payload(tmp_path, body):
    with pytest.raises(ValueError):
        send(tmp_path, "forward", body)
    assert not (tmp_path / "sessions.jsonl").exists()
    assert not (tmp_path / "events.jsonl").exists()


def test_registration_and_snapshots(tmp_path):
    pointer = tmp_path / "speaker"
    pointer.write_text("unassigned")
    send(tmp_path, "register", dict(name="Computer", platform="macos", form="desktop"))
    assert pointer.read_text() == "unassigned"
    assert json.loads((tmp_path / "devices.json").read_bytes())[0]["id"] == "desk"
    send(tmp_path, "catalog", dict(projects=[], agents=[], observed=0))
    assert json.loads((tmp_path / "catalogs/desk.json").read_bytes())["observed"] > 0
    send(tmp_path, "registry", dict(threads=[], issues=[], native_actions=[]))
    assert (tmp_path / "thread-registry/desk.json").is_file()
    with pytest.raises(ValueError):
        send(tmp_path, "catalog", dict(projects=[dict(id="p", name="p", secret="x")], agents=[]))


def test_catalog_transport_metadata_is_bound_to_the_relay(tmp_path):
    body = dict(projects=[], agents=[], name="Demo desk", platform="linux", form="desktop", origin="peer")
    with pytest.raises(ValueError):
        send(tmp_path, "catalog", body)
    assert not (tmp_path / "catalogs").exists()
    send(tmp_path, "catalog", dict(body, origin="desk"))
    stored = json.loads((tmp_path / "catalogs/desk.json").read_bytes())
    assert stored["origin"] == "desk" and stored["name"] == "Demo desk"


ADAPTER = dict(id="codex", name="Codex", state="needs setup", trust="review",
               abilities=dict(hear="hook", tell=None, start=None), detail="Review hooks",
               setup=dict(revision="a"*64, changes=["Add Stop hook"]))


def test_adapter_catalog_and_terminal_registry(tmp_path):
    model = dict(id="qwen3:8b", name="Qwen3", execution="local", size=123, accelerator=None)
    send(tmp_path, "catalog", dict(
        projects=[dict(id="chat", name="Chat", hint="chat")], found=[ADAPTER], local=[model],
        summary=dict(mode="local", model=model["id"], local_models=[model["id"]]),
        agents=[dict(runtime="local", instance="local", name="Local chat",
                     models=[dict(id=model["id"], recent=False, execution="local")])],
        issues=[dict(source="t3", code="schema", detail="unavailable")], t3=False))
    row = dict(thread="session", title="Title", project="Project", agent="codex", model="gpt",
               parent=None, at=time.time(), phase="finished", revision="r", t3=False,
               transcript="/origin/session.jsonl")
    send(tmp_path, "registry", dict(threads=[row], issues=["t3_unavailable"], native_actions=[]))
    assert json.loads((tmp_path / "thread-registry/desk.json").read_bytes())["threads"] == [row]


@pytest.mark.parametrize("kind,request_fields,data", [
    ("start", {}, {"thread": "mcp:launch:123"}),
    ("summary", {"mode": "local", "model": "qwen3:8b"}, {"mode": "local", "model": "qwen3:8b"}),
    ("agent_setup", {"agent": "codex"}, ADAPTER),
    ("inbox_manage", {"action": "settle"}, {"applied": False}),
])
def test_command_reply_schema(tmp_path, kind, request_fields, data):
    key = "b"*32
    req = dict(id=key, at=time.time(), to="desk", kind=kind, **request_fields)
    (tmp_path / "inbox.jsonl").write_text(json.dumps(req))
    reply = dict(id=key, kind="reply", status="ok", data=data)
    with pytest.raises(ValueError):
        send(tmp_path, "reply", dict(reply, data=dict(data, extra=True)))
    assert send(tmp_path, "reply", reply) == {"ok": True}


def test_receipts_bind_reporter_and_keep_speaking_origin(tmp_path):
    event = dict(hook_event_name="PlaybackComplete", device="desk", origin="peer",
                 thread="t", line="a"*32, _spooled_at=1)
    send(tmp_path, "receipt", event)
    stored, = lines(tmp_path / "events.jsonl")
    assert stored["device"] == stored["_origin"] == "desk"
    assert stored["origin"] == "peer" and stored["_spooled_at"] > 1
    for changes in (dict(device="peer"), dict(_origin="peer"), dict(origin="../peer"),
                    dict(hook_event_name="Control"), dict(line="a"*32+"-p0")):
        with pytest.raises(ValueError):
            send(tmp_path, "receipt", dict(event, **changes))
    report = dict(hook_event_name="PolicyDevice", headphones=False, activity=time.time())
    with pytest.raises(ValueError):
        send(tmp_path, "policy", report)
    (tmp_path / "policy-active").touch()
    send(tmp_path, "policy", report)
    assert lines(tmp_path / "events.jsonl")[-1]["device"] == "desk"


@pytest.mark.parametrize("verb", ["result", "reply"])
def test_answers_are_bound_to_live_request(tmp_path, verb):
    key = "a" * 32
    req = dict(id=key, at=time.time(), to="desk", thread="t")
    response = dict(id=key)
    if verb == "reply":
        req["kind"] = "read"
        response.update(kind="reply", status="ok", data=dict(messages=[]))
    else:
        req["text"] = "hello"
        response.update(status="delivered")
    inbox = tmp_path / "inbox.jsonl"
    for record in (dict(req, to="peer"), dict(req, at=1), dict(req, expires_at=req["at"]),
                   dict(req, kind="invalid")):
        inbox.write_text(json.dumps(record))
        with pytest.raises(ValueError):
            send(tmp_path, verb, response)
    inbox.write_text(json.dumps(req))
    def attempt(_):
        try:
            return send(tmp_path, verb, response)["ok"]
        except ValueError:
            return False
    with ThreadPoolExecutor(4) as pool:
        assert sum(pool.map(attempt, range(4))) == 1
    if verb == "result":
        item, = lines(tmp_path / "talkback.jsonl")
    else:
        destination = tmp_path / "replies" / (key + ".json")
        item = json.loads(destination.read_bytes())
        destination.unlink()
    assert (item["origin"], item["thread"]) == ("desk", "t")
    with pytest.raises(ValueError):
        send(tmp_path, verb, response)


def test_link_destination(tmp_path):
    (tmp_path / '.bound-hub-v1').touch()
    outside = tmp_path / "untouched"
    outside.write_text("old")
    try:
        (tmp_path / "events.jsonl").symlink_to(outside)
    except OSError:
        pytest.skip("symlink unavailable")
    with pytest.raises(ValueError):
        send(tmp_path, "forward", FORWARD)
    assert outside.read_text() == "old"


def test_linked_snapshot_directory(tmp_path):
    root = tmp_path / "hub"
    outside = tmp_path / "target"
    root.mkdir()
    outside.mkdir()
    link = root / "catalogs"
    if os.name == "nt":
        # Junctions exercise the reparse-point check without elevated symlink privileges.
        subprocess.run(["cmd", "/d", "/c", "mklink", "/j", str(link), str(outside)], check=True,
                       capture_output=True)
    else:
        link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        send(root, "catalog", dict(projects=[], agents=[]))
    assert not list(outside.iterdir())
