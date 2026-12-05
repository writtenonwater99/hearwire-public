# Known limits
# A follower reply can be lost if it is admitted while the follower is down, its queue fills behind
# a blocked reply, or two event-file rotations happen between reads. There is no saved cursor or durable queue.
# With speech rules active, own replies need the hub to be running and the default follower
# plays only the final reply. Switching speakers during delivery can still lose or repeat a reply.
# Failed setup restores configuration, devices, selection, units and agent files. Downloaded
# models, the cleared transient event file and lock files may remain as they were after the attempt.
# The desktop speaker and the phone renderer each hold their own voice models.

import json
import os
import queue
import subprocess
import sys
import threading
import time
from argparse import Namespace
from contextlib import closing, contextmanager
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest

import desktop_receipt
import hub
import hub_retention
import hub_store as store
import install_user
import phone
import relay_writes
import remote_relay as relay
from hook.test_speak import jobs, sp  # noqa: F401
import relay_broker
from relay_broker import event_line
from test_product import installer  # noqa: F401


HUB = "main-computer"
OTHER = "other-computer"
APP = "phone"
TEXT = "The build passed."
REAL_SERVICES = install_user.services


def register(root, device, transport):
    (root / '.bound-hub-v1').touch()
    if transport in ('local', 'ssh'):
        (root / 'bound-followers-v1').mkdir(exist_ok=True)
        (root / 'bound-followers-v1' / device).touch()
    if transport == "local":
        store.make_directory(root / "local-seen")
    with store.locked(root):
        store.register(root, device, device, "ios" if transport == "app" else "linux",
                       "phone" if transport == "app" else "desktop", transport)


def configure_hooks(sp, role, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    config = tmp_path / "routing.json"
    config.write_text(json.dumps(dict(role, hub_directory="hub")))
    settings, host, device, directory, error = relay.routing.load(config, env={})
    for routing in (sp.routing, relay.routing, desktop_receipt.routing):
        values = dict(settings=settings, host=host, device=device, directory=directory, error=error)
        for key, value in values.items():
            monkeypatch.setattr(routing, key, value)
    monkeypatch.setattr(sp, "FORWARD_HOST", host)
    monkeypatch.setattr(sp, "FORWARD_ME", relay.routing.local_identity(settings, device)[0])
    monkeypatch.setattr(relay, "ME", device)
    decide = relay.decide
    monkeypatch.setattr(relay, "decide", lambda raw, now, *, me=device, **kw: decide(raw, now, me=me, **kw))
    monkeypatch.setattr(relay, "LOG", str(tmp_path / "relay.log"))
    monkeypatch.setattr(relay.routing, "ROOT", tmp_path)
    monkeypatch.setenv("HEARWIRE_DIR", str(tmp_path))
    monkeypatch.delenv("HEARWIRE_FROM_RELAY", raising=False)
    monkeypatch.setattr(sp.inbox_hook, "capture", lambda *args: None)
    monkeypatch.setattr(store, "schedule_session_compaction", lambda *args: None)
    root = tmp_path / directory
    if store.native_windows_hub_path(root):
        store.private_windows_directory(root)
    event = dict(hook_event_name="Stop", session_id="fixture", _thread="local:fixture",
                 last_assistant_message=TEXT)
    monkeypatch.setattr(sp, "read_event", lambda: dict(event))
    return event


def select(root, device):
    if device == "muted":
        store.change(root, "mute")
    else:
        store.change(root, "switch", device)


@pytest.mark.parametrize("muted", [False, True])
def test_standalone_speaker_plays_its_agent_locally(sp, tmp_path, monkeypatch, muted):
    root = tmp_path / "hub"
    store.initialize(root)
    register(root, HUB, "ssh")
    if muted:
        select(root, "muted")
    configure_hooks(sp, dict(device=HUB), tmp_path, monkeypatch)
    sp.main()
    assert len(jobs(sp)) == int(not muted)
    assert (root / "events.jsonl").read_bytes() == b""


@pytest.mark.parametrize("local,phone_render", [(False, False), (False, True), (True, False), (True, True)])
@pytest.mark.parametrize("selected", [HUB, OTHER, APP, "muted"])
@pytest.mark.parametrize("restricted", [False, True])
def test_hub_routes_own_reply_without_a_follower(sp, tmp_path, monkeypatch, local, phone_render, selected, restricted):
    root = tmp_path / "hub"
    role = dict(hub_serve=True, local_speaker=local, phone_render=phone_render, device=HUB if local else APP,
                machine=HUB, hub_locked_down=restricted, hub_local_speaker=local)
    configure_hooks(sp, role, tmp_path, monkeypatch)
    service = hub.Hub(root, machine=sp.FORWARD_ME, render_phone=phone_render)
    register(root, OTHER, "ssh")
    register(root, APP, "app")
    if local:
        register(root, HUB, "local")
    if selected == HUB and not local:
        assert hub.cli(Namespace(cmd="switch", here=False, words=[HUB]), relay.routing) == 2
        store.write(root / "speaker", "unassigned")
    else:
        select(root, selected)
        if os.name == "nt" and not local:
            # The headless hub fixture represents a Linux spool.
            pointer = root / "speaker"
            pointer.write_bytes(pointer.read_text(encoding="ascii").encode("ascii"))

    monkeypatch.setattr(sp.subprocess, "run", lambda *a, **kw: pytest.fail("used a subprocess for local forwarding"))
    path = root / "events.jsonl"
    offset = path.stat().st_size
    sp.main()
    [raw] = path.read_bytes()[offset:].splitlines()
    event = json.loads(raw)
    direct = local and selected == HUB
    bound = local and selected == APP
    expected_kind = {APP: 'AppReply', 'muted': 'CaptionReply', OTHER: 'DesktopReply'}.get(selected, 'Stop') if local else 'Stop'
    assert event["hook_event_name"] == ("PlaybackOffer" if direct else expected_kind)
    speech = event.get("speech", event)
    assert speech["_origin"] == HUB == service.machine
    if bound:
        assert event["to"] == APP and speech["hook_event_name"] == "Stop"
    assert (event_line(root, OTHER, event) is not None) == (selected == OTHER)
    assert len(jobs(sp)) == int(direct)
    service.accept(event)
    renders = list((root / "render").glob("*.json"))
    assert len(renders) == int(phone_render and selected == APP)
    if renders:
        request = json.loads(renders[0].read_bytes())
        assert request["device"] == APP and request["event"]["_origin"] == HUB
    assert (HUB in {d["id"] for d in service.snapshot()["devices"]}) == local
    if direct:
        (_, job), = jobs(sp)
        assert (job["reply_origin"], job["reply_line"]) == (HUB, event["_reply_line"])
        with monkeypatch.context() as playback:
            playback.setattr(desktop_receipt.threading, "Thread", lambda target, **kw: SimpleNamespace(start=target))
            desktop_receipt.publish(job, pytest.fail)
        receipt = json.loads(path.read_bytes().splitlines()[-1])
        assert (receipt["origin"], receipt["device"]) == (HUB, HUB)
        with service.subscribe() as stream:
            stream.get_nowait()
            service.accept(receipt)
            kind, spoken = stream.get_nowait()
        assert kind == "spoken" and (spoken["device"], spoken["origin"]) == (HUB, HUB)


@pytest.mark.parametrize("restricted", [False, True])
@pytest.mark.parametrize("before,after", [(APP, HUB), (HUB, APP), (APP, OTHER), (APP, "tablet"),
                                          (APP, "muted"), (APP, "enable-policy")])
def test_own_reply_keeps_admission_owner(sp, tmp_path, monkeypatch, restricted, before, after):
    root = tmp_path / "hub"
    configure_hooks(sp, dict(hub_serve=True, hub_local_speaker=True, device=HUB,
                             hub_locked_down=restricted), tmp_path, monkeypatch)
    service = hub.Hub(root, machine=HUB)
    for name, transport in ((HUB, "local"), (APP, "app"), ("tablet", "app"), (OTHER, "ssh")):
        register(root, name, transport)
    select(root, before)
    path = root / "events.jsonl"
    offset = path.stat().st_size
    sp.main()
    [raw] = path.read_bytes()[offset:].splitlines()
    record = json.loads(raw)
    if after == "enable-policy":
        hub.speech_policy.update(root, dict(speakers=[HUB, APP]))
    else:
        select(root, after)

    assert record["hook_event_name"] == ("PlaybackOffer" if before == HUB else "AppReply")
    queued = jobs(sp)
    assert len(queued) == int(before == HUB)
    if queued:
        [(_, job)] = queued
        assert (job["text"], job["reply_line"]) == (TEXT, record["_reply_line"])

    # The ordinary broker and the legacy shell prefix can only expose top-level speech.
    for desktop in (HUB, OTHER):
        assert event_line(root, desktop, record) is None
        assert relay.decide(f"{desktop} {raw.decode('utf8')}", time.time(), me=desktop)[0] is None
    if after in (HUB, OTHER):
        control = dict(hook_event_name="Stop", last_assistant_message=TEXT, _spooled_at=time.time())
        assert relay.decide(event_line(root, after, control), time.time(), me=after)[0] is not None

    lines = []
    monkeypatch.setattr(service, "emit", lambda kind, line: lines.append(line) if kind == "line" else None)
    service.accept(record)
    assert not service.pending
    assert not list((root / "render").glob("*.json"))
    assert [(line["device"], line["audio"]) for line in lines] == ([(APP, None)] if before == APP else [])


@pytest.mark.parametrize("restricted", [False, True])
@pytest.mark.parametrize("after", [OTHER, APP, HUB, "second-desktop", "muted", "enable-policy"])
def test_own_ssh_reply_never_moves_to_another_speaker(sp, tmp_path, monkeypatch, restricted, after):
    root = tmp_path / "hub"
    configure_hooks(sp, dict(hub_serve=True, hub_local_speaker=True, device=HUB,
                             hub_locked_down=restricted), tmp_path, monkeypatch)
    service = hub.Hub(root, machine=HUB)
    for name, transport in ((HUB, "local"), (APP, "app"), (OTHER, "ssh"), ("second-desktop", "ssh")):
        register(root, name, transport)
    select(root, OTHER)
    path = root / "events.jsonl"
    offset = path.stat().st_size
    sp.main()
    [raw] = path.read_bytes()[offset:].splitlines()
    record = json.loads(raw)
    assert (record['hook_event_name'], record['to']) == ('DesktopReply', OTHER)
    assert (record['speech']['hook_event_name'], record['speech']['_origin']) == ('Stop', HUB)
    assert not jobs(sp)

    # The broker and legacy reader can both play while the original desktop is selected.
    assert relay.decide(event_line(root, OTHER, record), time.time(), me=OTHER)[0] is not None
    assert relay.decide(f"{OTHER} {raw.decode('utf8')}", time.time(), me=OTHER)[0] is not None
    if after == "enable-policy":
        hub.speech_policy.update(root, dict(speakers=[HUB, APP]))
    else:
        select(root, after)
    if after != OTHER:
        assert event_line(root, OTHER, record) is None
    for desktop in (HUB, "second-desktop"):
        assert event_line(root, desktop, record) is None
        assert relay.decide(f"{desktop} {raw.decode('utf8')}", time.time(), me=desktop) == (None, "owner")

    lines = []
    monkeypatch.setattr(service, "emit", lambda kind, line: lines.append(line) if kind == "line" else None)
    service.accept(record)
    assert not service.pending
    assert not list((root / "render").glob("*.json"))
    assert [(line["device"], line["audio"]) for line in lines] == [(OTHER, None)]


@pytest.mark.parametrize("selected,replacement", [(APP, HUB), (OTHER, APP), (HUB, OTHER)])
@pytest.mark.parametrize("switch", [False, True])
def test_restricted_remote_reply_keeps_admitted_speaker(sp, tmp_path, monkeypatch, selected, replacement, switch):
    root = tmp_path / "hub"
    configure_hooks(sp, dict(hub_serve=True, hub_local_speaker=True, device=HUB, hub_locked_down=True),
                    tmp_path, monkeypatch)
    service = hub.Hub(root, machine=HUB)
    origin = "origin-computer"
    for name, transport in ((HUB, "local"), (APP, "app"), (OTHER, "ssh"), (origin, "ssh")):
        register(root, name, transport)
    select(root, selected)
    events = root / "events.jsonl"
    offset = events.stat().st_size
    event = dict(hook_event_name="Stop", _thread="remote-build", last_assistant_message=TEXT)
    body = dict(session=dict(thread=event["_thread"]), event=event)
    assert relay_writes.dispatch(root, origin, "forward", body) == {"ok": True, "handled": True}
    [raw] = events.read_bytes()[offset:].splitlines()
    record = json.loads(raw)
    assert record["to"] == selected
    assert record.get("speech", record)["_origin"] == origin
    assert bool(event_line(root, selected, record)) == (selected != APP)

    if switch:
        select(root, replacement)
        assert event_line(root, selected, record) is None
    assert event_line(root, replacement, record) is None
    assert event_line(root, origin, record) is None
    renders = []
    monkeypatch.setattr(service, "render", lambda event, line: renders.append((event["_origin"], line["device"])))
    service.accept(record)
    assert renders == ([(origin, selected)] if selected == APP and not switch else [])


@pytest.mark.parametrize('producer', ['restricted', 'combined-local', 'restricted-combined-local'])
@pytest.mark.parametrize('kind', ['speak', None, 'notify'])
def test_v1_routing_across_desktop_switch(sp, tmp_path, monkeypatch, producer, kind):
    root = tmp_path / 'hub'
    configure_hooks(sp, dict(hub_serve=True, hub_local_speaker=True, device=HUB,
                             hub_locked_down=producer != 'combined-local'), tmp_path, monkeypatch)
    store.initialize(root)
    register(root, HUB, 'local')
    for desktop in (OTHER, 'second-desktop'):
        register(root, desktop, 'ssh')
    select(root, OTHER)
    path = root / 'events.jsonl'
    offset = path.stat().st_size
    event = dict(version=1, text=TEXT)
    if kind is not None:
        event['kind'] = kind
    if producer == 'restricted':
        assert relay_writes.dispatch(root, 'source', 'forward', dict(event=event, session=None))['handled']
    else:
        assert sp.forward_if_owned_elsewhere(event)
    [raw] = path.read_bytes()[offset:].splitlines()
    record = json.loads(raw)
    if kind == 'notify':
        assert record['kind'] == 'notify' and 'to' not in record
    else:
        assert (record['hook_event_name'], record['to']) == ('DesktopReply', OTHER)
        assert record['speech']['text'] == TEXT
    assert relay.decide(event_line(root, OTHER, record), time.time(), me=OTHER)[0]
    select(root, 'second-desktop')
    assert event_line(root, OTHER, record) is None
    assert bool(event_line(root, 'second-desktop', record)) == (kind == 'notify')
    script, _ = relay.decide('second-desktop ' + raw.decode(), time.time(), me='second-desktop')
    assert bool(script) == (kind == 'notify')


@pytest.mark.parametrize("admitted", ["muted", "unassigned"])
@pytest.mark.parametrize("replacement", [APP, OTHER])
def test_restricted_remote_reply_without_speaker_stays_caption_only(sp, tmp_path, monkeypatch, admitted, replacement):
    root = tmp_path / "hub"
    configure_hooks(sp, dict(hub_serve=True, hub_local_speaker=True, device=HUB, hub_locked_down=True),
                    tmp_path, monkeypatch)
    service = hub.Hub(root, machine=HUB)
    origin = "origin-computer"
    for name, transport in ((APP, "app"), (OTHER, "ssh"), (origin, "ssh")):
        register(root, name, transport)
    if admitted == "muted":
        select(root, OTHER)
        select(root, admitted)
    else:
        store.write(root / "speaker", admitted)
    events = root / "events.jsonl"
    offset = events.stat().st_size
    event = dict(hook_event_name="Stop", last_assistant_message=TEXT)
    assert relay_writes.dispatch(root, origin, "forward", dict(session=None, event=event)) == {
        "ok": True, "handled": True}
    [raw] = events.read_bytes()[offset:].splitlines()
    record = json.loads(raw)
    assert (record["hook_event_name"], record["to"]) == (relay_writes.CAPTION_REPLY, admitted)

    select(root, replacement)
    assert event_line(root, replacement, record) is None
    assert relay.decide(f"{replacement} {raw.decode('utf8')}", time.time(), me=replacement)[0] is None
    service.accept(record)
    assert not service.pending
    [line] = service.recent_lines(origin)
    assert (line["device"], line["text"], line["audio"]) == (admitted, TEXT, None)


@pytest.mark.parametrize("receipt", ["legacy", "progressive", "completion"])
@pytest.mark.parametrize("enable_policy", [False, True])
def test_bound_phone_render_rechecks_policy_before_publication(tmp_path, receipt, enable_policy):
    service = hub.Hub(tmp_path, machine=HUB)
    register(tmp_path, APP, "app")
    register(tmp_path, OTHER, "ssh")
    select(tmp_path, APP)
    event = dict(hook_event_name="Stop", _thread="remote-build", last_assistant_message=TEXT)
    events = tmp_path / "events.jsonl"
    offset = events.stat().st_size
    relay_writes.dispatch(tmp_path, OTHER, "forward", dict(session=None, event=event))
    [raw] = events.read_bytes()[offset:].splitlines()
    service.accept(json.loads(raw))
    [(path, _, _)] = service.pending
    if receipt == "completion":
        store.write(path.with_suffix(".p0"), json.dumps(dict(text=TEXT, final=False)))
        service.tick()
        [first] = service.recent_lines(OTHER)
        assert first["audio"]
    if enable_policy:
        hub.speech_policy.update(tmp_path, dict(speakers=[APP, OTHER]))
    if receipt == "legacy":
        store.write(path.with_suffix(".done"), json.dumps(TEXT))
    elif receipt == "completion":
        store.write(path.with_suffix(".p1"), json.dumps(dict(text="", final=True, complete=True)))
    else:
        store.write(path.with_suffix(".p0"), json.dumps(dict(text=TEXT, final=True)))
    service.tick()
    assert not service.pending
    [line] = service.recent_lines(OTHER)
    assert (line["text"], line["device"]) == (TEXT, APP)
    assert bool(line["audio"]) == (not enable_policy and receipt != "completion")
    assert bool(line.get("playback_ack")) == (not enable_policy and receipt != "legacy")


@pytest.mark.parametrize("disable_policy", [False, True])
def test_restricted_remote_reply_admitted_under_policy_cannot_use_ordinary_playback(
        sp, tmp_path, monkeypatch, disable_policy):
    root = tmp_path / "hub"
    configure_hooks(sp, dict(hub_serve=True, hub_local_speaker=True, device=HUB, hub_locked_down=True),
                    tmp_path, monkeypatch)
    service = hub.Hub(root, machine=HUB)
    origin = "origin-computer"
    register(root, OTHER, "ssh")
    register(root, origin, "ssh")
    select(root, OTHER)
    (root / "seen" / OTHER).touch()
    hub.speech_policy.update(root, dict(digest=True))
    path = root / "events.jsonl"
    offset = path.stat().st_size
    event = dict(hook_event_name="Stop", last_assistant_message=TEXT)
    assert relay_writes.dispatch(root, origin, "forward", dict(session=None, event=event)) == {
        "ok": True, "handled": True}
    [raw] = path.read_bytes()[offset:].splitlines()
    record = json.loads(raw)
    assert record["hook_event_name"] == relay_writes.POLICY_REPLY
    assert record["speech"]["_origin"] == origin

    if disable_policy:
        hub.speech_policy.update(root, dict(digest=False))
    assert event_line(root, OTHER, record) is None
    assert relay.decide(f"{OTHER} {raw.decode('utf8')}", time.time(), me=OTHER)[0] is None
    end = path.stat().st_size
    service.accept(record)
    [line] = service.recent_lines(origin)
    assert (line["device"], line["text"], line["audio"]) == (
        "unassigned" if disable_policy else OTHER, TEXT, None)
    routed = [json.loads(item) for item in path.read_bytes()[end:].splitlines()]
    if disable_policy:
        assert not routed
    else:
        [speech] = routed
        assert speech["hook_event_name"] == "PolicySpeech"
        assert event_line(root, OTHER, speech) is not None


def test_native_windows_follower_accepts_crlf_selection(tmp_path, monkeypatch):
    pointer = tmp_path / "speaker"
    pointer.write_bytes((OTHER + "\r\n").encode("ascii"))
    monkeypatch.setattr(store, "native_windows_hub_path", lambda path: path == pointer)
    event = dict(hook_event_name="Stop", last_assistant_message=TEXT)
    assert event_line(tmp_path, OTHER, event) == OTHER + " " + json.dumps(event)


@pytest.mark.parametrize("restricted", [False, True])
def test_selected_hub_uses_the_agents_stream_mode(sp, tmp_path, monkeypatch, restricted):
    root = tmp_path / "hub"
    configure_hooks(sp, dict(hub_serve=True, hub_local_speaker=True, device=HUB,
                             hub_locked_down=restricted), tmp_path, monkeypatch)
    store.initialize(root)
    register(root, HUB, "local")
    event = dict(hook_event_name="MessageDisplay", message_id="stream", session_id="fixture",
                 _thread="local:fixture", delta=TEXT, index=0, final=True)
    monkeypatch.setattr(sp, "SPEAK_MODE", "stream")
    monkeypatch.setattr(sp, "read_event", lambda: dict(event))
    sp.main()
    [(_, job)] = jobs(sp)
    assert job["text"] == TEXT
    assert (root / "events.jsonl").read_bytes() == b""


@pytest.mark.parametrize("restricted", [False, True])
def test_local_hub_hook_does_not_report_a_raised_append_as_handled(sp, tmp_path, monkeypatch, restricted):
    root = tmp_path / "hub"
    event = configure_hooks(sp, dict(hub_serve=True, hub_local_speaker=True, device=HUB,
                                     hub_locked_down=restricted), tmp_path, monkeypatch)
    store.initialize(root)
    register(root, OTHER, "ssh")
    register(root, HUB, "local")
    store.append_event(root, {"text": "previous record"})
    path = root / "events.jsonl"
    original = path.read_bytes()

    def refused(file):
        assert file == path
        raise PermissionError("refused event append")

    monkeypatch.setattr(relay_writes, "private_append", refused)
    with pytest.raises(PermissionError, match="refused event append"):
        sp.forward_if_owned_elsewhere(event)
    assert path.read_bytes() == original and not jobs(sp)


@pytest.mark.parametrize("command", relay_broker.COMMANDS)
def test_broker_refuses_a_local_speaker_origin_for_every_verb(tmp_path, monkeypatch, capsys, command):
    import wake_remote

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "config.local.json").write_text(json.dumps(dict(hub_serve=True, hub_local_speaker=True, device=HUB)))
    monkeypatch.setattr(relay_broker, "CHECKOUT", checkout)
    root = tmp_path / "hub"
    store.initialize(root)
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", command)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=BytesIO(b"{}")))
    for name in ("tail", "dispatch", "ready"):
        monkeypatch.setattr(relay_broker, name, lambda *a: pytest.fail("local ID reached a remote handler"))
    monkeypatch.setattr(wake_remote, "ssh_dispatch", lambda *a: pytest.fail("local ID reached wake"))
    for registered in (True, False):
        if registered:
            register(root, HUB, "local")
        else:
            with store.locked(root):
                store.edit(root, "forget", HUB)
        assert relay_broker.main(["--root", str(root), "--origin", HUB]) == 1
        assert json.loads(capsys.readouterr().err)["error"] == "request rejected"


@pytest.mark.parametrize("verb", ["inspect", "ping", "forward", "tail-events", "tail-inbox"])
def test_headless_broker_does_not_read_a_large_device_registry(tmp_path, monkeypatch, capsys, verb):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "config.local.json").write_text('{"hub_serve":true,"device":"phone"}')
    monkeypatch.setattr(relay_broker, "CHECKOUT", checkout)
    root = tmp_path / "hub"
    store.initialize(root)
    (root / '.bound-hub-v1').touch()
    store.save(root, [dict(id=f"device-{i}", name=f"Desktop {i}", platform="linux", form="desktop", transport="ssh",
                           aliases=[], created="2024-01-01T00:00:00+00:00", last_seen=None) for i in range(15000)])
    assert (root / "devices.json").stat().st_size > 2 * 1024 * 1024
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "hearwire-relay-v1 " + verb)
    body = dict(session=None, event=dict(version=1, text=TEXT))
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=BytesIO(json.dumps(body).encode())))
    calls = []
    monkeypatch.setattr(relay_broker, "tail", lambda *args: calls.append(args))
    assert relay_broker.main(["--root", str(root), "--origin", OTHER]) == 0
    out, err = capsys.readouterr()
    assert not err
    # The base dispatches these verbs without reading the picker roster.
    expected = dict(ok=True, protocol=1, origin=OTHER)
    if verb.startswith("tail-"):
        assert calls == [(root, OTHER, verb)] and not out
        return
    if verb == "inspect":
        expected["health"] = dict(events=True, inbox=False, online=False)
    if verb == "forward":
        expected = dict(ok=True, handled=True)
        record = json.loads((root / 'events.jsonl').read_bytes())
        assert (record['hook_event_name'], record['to'], record['speech']['text']) == ('CaptionReply', 'unassigned', TEXT)
    assert json.loads(out) == expected


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("restricted", [False, True])
def test_headless_hub_acknowledges_only_a_complete_append(sp, tmp_path, monkeypatch, restricted, short):
    root = tmp_path / "hub"
    store.initialize(root)
    register(root, OTHER, "ssh")
    event = configure_hooks(sp, dict(hub_serve=True, local_speaker=False, device=APP, machine=HUB,
                                     hub_locked_down=restricted), tmp_path, monkeypatch)
    store.append_event(root, {"text": "previous record"})
    path = root / "events.jsonl"
    previous = path.read_bytes()
    private_append = relay_writes.private_append
    locked = store.locked
    operations = []

    @contextmanager
    def observe_lock(root):
        assert not operations, "nested spool lock"
        operations.append("lock")
        with locked(root):
            yield

    @contextmanager
    def append(file):
        with private_append(file) as stream:
            operations.append("append")
            yield SimpleNamespace(seek=stream.seek, read=stream.read,
                                  write=lambda data: stream.write(data[:8] if short else data))

    monkeypatch.setattr(relay_writes, "private_append", append)
    monkeypatch.setattr(store, "locked", observe_lock)
    if short:
        with pytest.raises(OSError, match="Incomplete event append"):
            sp.forward_if_owned_elsewhere(event)
    else:
        assert sp.forward_if_owned_elsewhere(event) is True
    assert operations == ["lock", "append"]
    output = path.read_bytes()
    assert output.startswith(previous)
    suffix = output[len(previous):]
    if short:
        assert suffix == b'{"hook_e'
    else:
        assert suffix.endswith(b"\n")
        record = json.loads(suffix)
        assert (record["hook_event_name"], record["_origin"], record["last_assistant_message"]) == ("Stop", HUB, TEXT)


@pytest.mark.parametrize("missing_only_lf", [False, True])
def test_buffered_fragment_cannot_play_or_swallow_recovery(tmp_path, monkeypatch, missing_only_lf):
    from hook import file_wake

    store.initialize(tmp_path)
    register(tmp_path, OTHER, 'ssh')
    # This follower reads a POSIX SSH spool, including on the Windows test host.
    (tmp_path / 'speaker').write_bytes(OTHER.encode('ascii') + b'\n')
    path = tmp_path / "events.jsonl"
    monkeypatch.setattr(file_wake, "open_watch", lambda *a, **kw: None)
    open_append = store.open_event_append

    @contextmanager
    def short_append(path):
        with open_append(path) as stream:
            yield SimpleNamespace(seek=stream.seek, read=stream.read,
                                  write=lambda data: stream.write(data[:-1] if missing_only_lf else data[:8]))

    offset = path.stat().st_size
    with closing(hub.follow(path, threading.Event())) as local, closing(relay_broker.Follower(path)) as broker:
        assert next(local) is None
        with monkeypatch.context() as fault:
            fault.setattr(store, "open_event_append", short_append)
            with pytest.raises(OSError, match="Incomplete event append"):
                store.append_event(tmp_path, dict(version=1, text="Unfinished"))
        assert next(local) is None
        assert broker.read() == []
        assert broker.pending == path.read_bytes()[offset:]
        if missing_only_lf:
            assert json.loads(broker.pending)["text"] == "Unfinished"

        body = dict(session=None, event=dict(version=1, text="Recovered"))
        assert relay_writes.dispatch(tmp_path, "sender", "forward", body) == {"ok": True, "handled": True}
        discarded, recovered = broker.read()
        with pytest.raises(ValueError):
            relay_broker.document(discarded)
        record = relay_broker.document(recovered)
        assert relay_broker.event_line(tmp_path, OTHER, record)
        assert (record['to'], record['speech']['text']) == (OTHER, 'Recovered')
        with pytest.raises(ValueError):
            json.loads(next(local))
        assert json.loads(next(local)) == record
        assert next(local) is None and broker.read() == []


@pytest.mark.parametrize("failure", ["short-write", "response-pipe", "older-broker-rejection"])
def test_broker_append_failure_does_not_resend(tmp_path, monkeypatch, capsys, failure):
    import relay_client

    root = tmp_path / "hub"
    store.initialize(root)
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    monkeypatch.setattr(relay_broker, "CHECKOUT", checkout)
    (root / '.bound-hub-v1').touch()
    # main sets its process umask. This test invokes it in-process.
    monkeypatch.setattr(relay_broker.os, "umask", lambda mode: None)
    private_append = relay_writes.private_append
    calls = []

    @contextmanager
    def short_append(path):
        with private_append(path) as stream:
            yield SimpleNamespace(seek=stream.seek, read=stream.read, write=lambda data: stream.write(data[:-1]))

    def broken_response(value, **kwargs):
        if "file" not in kwargs:
            raise BrokenPipeError("response lost")
        print(value, **kwargs)

    if failure == "short-write":
        monkeypatch.setattr(relay_writes, "private_append", short_append)
    else:
        monkeypatch.setattr(relay_broker, "print", broken_response, raising=False)

    def run(argv, *, input, **kwargs):
        calls.append(json.loads(input)["event"])
        monkeypatch.setenv('SSH_ORIGINAL_COMMAND', argv[-1])
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=BytesIO(input)))
        status = relay_broker.main(["--root", str(root), "--origin", OTHER])
        stdout, stderr = capsys.readouterr()
        assert status == 1 and not stdout
        assert json.loads(stderr) == {"ok": False, "error": "forward failed"}
        if failure == "older-broker-rejection":
            stderr = '{"ok":false,"error":"request rejected"}'
        return subprocess.CompletedProcess(argv, status, stdout.encode(), stderr.encode())

    monkeypatch.setattr(relay_client.subprocess, "run", run)
    event = dict(version=1, text=TEXT, _playback_id="a" * 32)
    errors = []
    relay_client.reserve_speech(SimpleNamespace(host="mock.hub", settings={}), OTHER, event, "", errors.append)
    assert calls == [event] and "_playback_id" in event
    assert len(errors) == 1 and 'forward-bound' in errors[0]
    written = (root / "events.jsonl").read_bytes()
    record = json.loads(written)
    assert (record['hook_event_name'], record['to'], record['speech']['text']) == ('CaptionReply', 'unassigned', TEXT)
    assert written.count(b"\n") == int(failure != "short-write")


@pytest.mark.parametrize("restricted", [False, True])
def test_follower_plays_mcp_speech_for_a_local_session_and_skips_the_hooks_offer(sp, tmp_path, monkeypatch, restricted):
    import hearwire
    import mcp_inbox

    root = tmp_path / "hub"
    event = configure_hooks(sp, dict(hub_serve=True, hub_local_speaker=True, device=HUB,
                                     hub_locked_down=restricted), tmp_path, monkeypatch)
    service = hub.Hub(root, machine=HUB, render_phone=False)
    register(root, HUB, "local")
    sp.main()
    path = root / "events.jsonl"
    [offer] = map(json.loads, path.read_bytes().splitlines())
    assert offer["hook_event_name"] == "PlaybackOffer"
    assert [job["text"] for _, job in jobs(sp)] == [TEXT]
    mcp_text = "Your preview is ready."
    assert mcp_inbox.speak(service, HUB, dict(thread=event["_thread"], text=mcp_text)) == {"queued": True}
    _, speech = map(json.loads, path.read_bytes().splitlines())
    assert speech["_origin"] == HUB and speech["_mcp"] is True

    def speak_child(args, *, input, env, **kwargs):
        assert args[1:] == [str(tmp_path / "hearwire.py"), "event"]
        with monkeypatch.context() as child:
            child.setenv("HEARWIRE_FROM_RELAY", env["HEARWIRE_FROM_RELAY"])
            child.setattr(hearwire, "speak", sp)
            hearwire.deliver(json.loads(input))

    monkeypatch.setattr(hub, "follow", lambda path, stop: (line for line in path.read_bytes().splitlines()))
    monkeypatch.setattr(relay.subprocess, "run", speak_child)
    lines = relay.local_events(root, queue.Queue(), threading.Event())
    relay.play_events(line for _, _, line in lines)
    assert [job["text"] for _, job in jobs(sp)] == [TEXT, mcp_text]


def test_follower_delivers_other_computers_and_shared_controls(sp, tmp_path, monkeypatch, capsys):
    root = tmp_path / "hub"
    configure_hooks(sp, dict(hub_serve=True, hub_local_speaker=True, device=HUB),
                    tmp_path, monkeypatch)
    service = hub.Hub(root, machine=HUB, render_phone=False)
    register(root, OTHER, "ssh")
    register(root, HUB, "local")
    assert hub.cli(Namespace(cmd="devices"), relay.routing) == 0
    assert HUB in capsys.readouterr().out
    assert hub.cli(Namespace(cmd="switch", here=False, words=[HUB]), relay.routing) == 0
    assert hub.cli(Namespace(cmd="switch", here=False, words=[OTHER]), relay.routing) == 0
    assert hub.cli(Namespace(cmd="switch", here=True, words=[]), relay.routing) == 0
    monkeypatch.setattr(relay, "SKIP", str(tmp_path / "skip"))
    old = hub.follow

    def follow(path, stop):
        with closing(old(path, stop)) as records:
            yield next(records)
            store.append_event(root, dict(hook_event_name="Stop", session_id="forwarded", _origin=OTHER,
                                          last_assistant_message=TEXT))
            # Compatibility with ordinary controls queued by older senders.
            store.append_event(root, dict(hook_event_name="Control", control="skip"))
            yield from records

    monkeypatch.setattr(hub, "follow", follow)
    stop = threading.Event()
    delivered = queue.Queue()

    def receive():
        with closing(relay.local_events(root, queue.Queue(), stop)) as lines:
            for _, _, line in lines:
                delivered.put(line)

    follower = threading.Thread(target=receive, daemon=True)
    follower.start()
    try:
        first, second = (delivered.get(timeout=5) for _ in range(2))
    finally:
        stop.set()
        follower.join(5)
    assert not follower.is_alive()
    assert json.loads(first.partition(" ")[2])["_origin"] == OTHER
    assert second.partition(" ")[0] == HUB
    def speak_child(args, *, input, env, **kwargs):
        assert args[1:] == [relay.SPEAK] and env["HEARWIRE_FROM_RELAY"] == "1"
        with monkeypatch.context() as child:
            child.setenv("HEARWIRE_FROM_RELAY", "1")
            child.setattr(sp, "read_event", lambda: json.loads(input))
            sp.main()

    monkeypatch.setattr(relay.subprocess, "run", speak_child)
    relay.play_events([first, second])
    assert [job["text"] for _, job in jobs(sp)] == [TEXT]
    assert (tmp_path / "skip").exists()
    stale = dict(hook_event_name="Control", control="skip", _spooled_at=time.time() - 3)
    assert event_line(root, HUB, stale) is None


@pytest.mark.parametrize("delay", [0, store.SKIP_TTL_S])
def test_local_relay_dispatches_only_fresh_addressed_skip_after_switch(sp, tmp_path, monkeypatch, delay):
    root = tmp_path / "hub"
    configure_hooks(sp, dict(hub_serve=True, hub_local_speaker=True, device=HUB), tmp_path, monkeypatch)
    store.initialize(root)
    register(root, HUB, "local")
    register(root, OTHER, "ssh")
    skip_path = tmp_path / "skip"
    monkeypatch.setattr(relay, "SKIP", str(skip_path))
    monkeypatch.setattr(relay.subprocess, "run", lambda *a, **kw: pytest.fail("Skip spawned a speech hook"))
    store.change(root, "switch", HUB)
    playback_line = "a" * 32
    now = [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])
    stamped_at = now[0]
    store.append_event(root, dict(hook_event_name="Control", control="skip-line", to=HUB, line=playback_line))
    store.change(root, "switch", OTHER)

    def follow(path, stop):
        yield from path.read_bytes().splitlines()

    monkeypatch.setattr(hub, "follow", follow)
    lines = relay.local_events(root, queue.Queue(), threading.Event())
    def delayed():
        for is_control, _, line in lines:
            if is_control:
                now[0] += delay
                yield line

    with closing(lines):
        relay.play_events(delayed(), local=True)
    scoped_flag = skip_path.with_suffix(".line")
    assert not skip_path.exists()
    if delay:
        assert not scoped_flag.exists()
    else:
        assert json.loads(scoped_flag.read_bytes()) == [stamped_at, playback_line]


def test_follower_reads_two_rotations_during_one_blocked_child(sp, tmp_path, monkeypatch):
    root = tmp_path / "hub"
    configure_hooks(sp, dict(hub_serve=True, hub_local_speaker=True, device=HUB), tmp_path, monkeypatch)
    store.initialize(root)
    register(root, HUB, "local")
    ready, playing, release, stop = (threading.Event() for _ in range(4))
    admitted, spoken = queue.Queue(), queue.Queue()
    tail, filter_event = hub.follow, relay_broker.event_line

    def follow(path, stop):
        with closing(tail(path, stop)) as records:
            for record in records:
                ready.set()
                yield record

    def observe(root, origin, record):
        result = filter_event(root, origin, record)
        if result:
            admitted.put(record["last_assistant_message"])
        return result

    def speak_child(args, *, input, **kw):
        text = json.loads(input)["last_assistant_message"]
        if text == "first":
            playing.set()
            assert release.wait(10)
        spoken.put(text)

    monkeypatch.setattr(hub, "follow", follow)
    monkeypatch.setattr(relay_broker, "event_line", observe)
    monkeypatch.setattr(relay.subprocess, "run", speak_child)
    events = relay.playback_lines(relay.local_events(root, queue.Queue(), stop), stop, {}, {})
    consumer = threading.Thread(target=relay.play_events, args=(events,), daemon=True)
    consumer.start()
    try:
        assert ready.wait(5)
        for index, text in enumerate(("first", "middle", "last")):
            with store.locked(root):
                if index:
                    hub_retention.rotate_events(root / "events.jsonl")
                store.append_event(root, dict(hook_event_name="Stop", _origin=OTHER, last_assistant_message=text),
                                   already_locked=True)
            assert admitted.get(timeout=5) == text
            assert playing.wait(5)
        assert spoken.empty()
        release.set()
        assert [spoken.get(timeout=5) for _ in range(3)] == ["first", "middle", "last"]
    finally:
        stop.set()
        release.set()
        consumer.join(5)
    assert not consumer.is_alive()


def test_local_handoff_drops_oldest_speech_and_keeps_controls_and_voice_choices(tmp_path, monkeypatch):
    resume, finished = threading.Event(), threading.Event()
    counts = {}
    monkeypatch.setattr(relay, "LOG", str(tmp_path / "log"))

    def source():
        yield False, None, "in flight"
        assert resume.wait(5)
        yield False, "first voice", "old speech"
        yield True, None, "skip"
        yield False, "new voice", "new speech"
        finished.set()

    with closing(relay.playback_lines(source(), threading.Event(), counts, {}, limit=2)) as lines:
        assert next(lines) == "in flight"
        resume.set()
        assert finished.wait(5)
        assert list(lines) == ["skip", "new voice", "new speech"]
    assert counts == {"local_backlog": 1}


def test_hub_policy_routes_own_raw_speech_through_addressed_policy(sp, tmp_path, monkeypatch):
    root = tmp_path / "hub"
    configure_hooks(sp, dict(hub_serve=True, hub_local_speaker=True, device=HUB),
                    tmp_path, monkeypatch)
    service = hub.Hub(root, machine=HUB, render_phone=False)
    register(root, HUB, "local")
    (root / "local-seen" / HUB).touch()
    store.write(root / "policy-active", "1")
    store.write(root / "speech-policy.json", json.dumps(dict(speakers=[HUB], replay=True)))

    def records(path, stop):
        yield None
        sp.main()
        [raw] = path.read_bytes().splitlines()
        assert not jobs(sp)
        service.accept(json.loads(raw))
        yield raw
        yield path.read_bytes().splitlines()[-1]

    monkeypatch.setattr(hub, "follow", records)
    with closing(relay.local_events(root, queue.Queue(), threading.Event())) as lines:
        [(_, _, line)] = list(lines)
    assert relay.decide(line, time.time(), me=HUB)[1]["_policy_line"]


def test_local_presence_depends_on_the_speaker_heartbeat(sp, tmp_path, monkeypatch):
    import speaker
    from hook import routing

    root = tmp_path / "hub"
    configure_hooks(sp, dict(hub_serve=True, hub_local_speaker=True, device=HUB), tmp_path, monkeypatch)
    store.initialize(root)
    register(root, HUB, "local")
    entry = lambda: store.inspect(root, connected=[HUB])["devices"][0]
    stamp = root / "local-seen" / HUB
    assert not stamp.exists() and entry()["online"] is False
    (root / "clients" / HUB).touch()
    (root / "seen" / HUB).touch()
    assert entry()["online"] is False

    class BeatDone(Exception):
        pass

    def sleep(_):
        raise BeatDone

    monkeypatch.setattr(speaker, "HEARTBEAT", str(tmp_path / "heartbeat"))
    monkeypatch.setattr(speaker, "time", SimpleNamespace(time=time.time, monotonic=time.monotonic, sleep=sleep))
    monkeypatch.setattr(speaker.threading, "Thread", lambda target, **kw: SimpleNamespace(start=target))
    assert routing.device == HUB
    with pytest.raises(BeatDone):
        speaker.start_heartbeat()
    assert stamp.exists() and entry()["online"] is True
    stale = time.time() - store.LOCAL_SPEAKER_FRESH_S - 1
    os.utime(stamp, (stale, stale))
    assert entry()["online"] is False
    with pytest.raises(BeatDone):
        speaker.start_heartbeat()
    assert entry()["online"] is True
    future = time.time() + 30
    os.utime(stamp, (future, future))
    assert entry()["online"] is False


@pytest.fixture
def managed_install(installer, monkeypatch):
    enabled, active, operations = set(), set(), []
    fault = SimpleNamespace(step=None, no_change=False)
    monkeypatch.setattr(install_user, "services", REAL_SERVICES)
    monkeypatch.setattr(install_user, "PY", str(installer.root / ".venv/bin/python"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(installer.home / ".claude"))
    monkeypatch.setenv("CODEX_HOME", str(installer.home / ".codex"))

    def run(argv, **kwargs):
        if argv[-1] == "test":
            return subprocess.CompletedProcess(argv, 0)
        assert list(argv[:2]) == ["systemctl", "--user"]
        op, *words = argv[2:]
        name = words[-1] if words else ""
        if op == "is-active":
            return subprocess.CompletedProcess(argv, int(name not in active), stdout="active" if name in active else "inactive")
        if op == "is-enabled":
            exists = (installer.home / ".config/systemd/user" / name).exists()
            status = ("enabled" if name in enabled else "disabled") if exists else "not-found"
            return subprocess.CompletedProcess(argv, int(name not in enabled), stdout=status)
        operations.append((op, name, kwargs.get("check")))
        failed = fault.step in (len(operations), (op, name))
        if not (failed and fault.no_change):
            if op == "enable":
                enabled.add(name)
            if op == "disable":
                enabled.discard(name)
            if op in ("stop", "disable") and (op == "stop" or "--now" in words):
                active.discard(name)
            if op == "restart":
                active.add(name)
        if failed:
            fault.step = None
            if kwargs.get("check"):
                raise subprocess.CalledProcessError(17, argv)
        return subprocess.CompletedProcess(argv, 17 if failed else 0)

    monkeypatch.setattr(install_user.subprocess, "run", run)
    return SimpleNamespace(run=installer, home=installer.home, root=installer.root,
                           active=active, enabled=enabled, operations=operations, fault=fault)


OPT_IN = ("--hub-serve", "--hub-speaker")
AGENT_FILES = (".claude/settings.json", ".claude/CLAUDE.md", ".codex/hooks.json", ".codex/AGENTS.md")


def standalone(managed, *, spool="custom"):
    path = managed.root / "config.local.json"
    path.write_bytes(b'{"machine":"original-name", "device":"main-computer", "hub_directory":"' + spool.encode() + b'"}\n')
    managed.run("--no-hooks")
    unit = install_user.unit_path("speaker")
    unit.write_bytes(unit.read_bytes().replace(b"RestartSec=5", b"RestartSec=17"))
    (managed.home / ".codex").mkdir(exist_ok=True)
    for index, name in enumerate(AGENT_FILES):
        (managed.home / name).write_bytes(b'{ "hooks": {} }\n' if index % 2 == 0 else b"Keep this note.\r\n")
    return path, managed.home / spool


def layout(managed, config, root):
    units = managed.home / ".config/systemd/user"
    paths = [config, *(root / name for name in ("devices.json", "speaker", "muted")),
             *(managed.home / name for name in AGENT_FILES), *units.glob("*.service")]
    return {p: p.read_bytes() for p in paths if p.exists()}, managed.active.copy(), managed.enabled.copy()


@pytest.mark.parametrize("marker", [True, False])
def test_standalone_promotion_reuses_its_record_and_all_identity_names(managed_install, marker, monkeypatch, capsys):
    import approvals
    import secret_identity

    managed = managed_install
    config, root = standalone(managed)
    records = store.records(root)
    if marker:
        records[0]["local_checkout"] = str(managed.root.resolve())
    records[0]["aliases"] = ["desk"]
    store.save(root, records)
    before, host, device, *_ = relay.routing.load(config, env={})
    calls = []
    monkeypatch.setattr(approvals.secret_lockdown, "verified", lambda root, name, **kw: calls.append(name) or False)
    load = relay.routing.load
    monkeypatch.setattr(approvals.routing, "load", lambda **kw: load(config, env={}))
    install = json.loads(config.read_bytes())
    install["hub_locked_down"] = True
    config.write_text(json.dumps(install))
    approvals.hub_lockdown_verified(root, ())
    snapshot = layout(managed, config, root)
    managed.run(*OPT_IN, "--no-hooks", "--dry-run")
    assert "would register main-computer in custom" in capsys.readouterr().out
    assert layout(managed, config, root) == snapshot
    managed.run(*OPT_IN, "--no-hooks")
    after = json.loads(config.read_bytes())
    approvals.hub_lockdown_verified(root, ())
    assert calls == [before["machine"]] * 2
    assert after["hub_local_speaker"] is True and after["hub_directory"] == before["hub_directory"]
    assert {key: after[key] for key in ("device", "machine")} == {key: before[key] for key in ("device", "machine")}
    options = SimpleNamespace(error="", directory=str(root), host=host, device=device, settings=after)
    started = []
    monkeypatch.setattr(hub, "os", SimpleNamespace(name="posix"))
    monkeypatch.setattr(hub, "serve", lambda *args, **kw: started.append((args[4], kw["secret_machine"])))
    assert hub.cli(Namespace(cmd="hub", action="serve", port=3790), options) == 0
    assert started == [(device, before["machine"])]
    enrolled = []

    def record_identity(path, machine):
        enrolled.append(machine)
        raise ValueError("fixture stops before reading any key")

    monkeypatch.setattr(secret_identity, "enroll", record_identity)
    assert secret_identity.cli(["fingerprint"], options) == 1
    options.settings = before
    assert secret_identity.cli(["fingerprint"], options) == 1
    assert enrolled == [before["machine"]] * 2
    [record] = store.records(root)
    assert (record["id"], record["transport"], record["aliases"]) == (device, "local", ["desk"])
    assert store.inspect(root)["speaker"] == device


def test_fresh_opt_in_leaves_identity_keys_absent_and_is_remembered(managed_install):
    managed = managed_install
    managed.run(*OPT_IN, "--no-speaker", "--no-hooks")
    config = managed.root / "config.local.json"
    data = json.loads(config.read_bytes())
    assert "device" not in data and "machine" not in data
    assert data["hub_local_speaker"] is True and data["phone_render"] is False
    root = managed.home / ".hearwire"
    [record] = store.records(root)
    assert record["id"] == relay.routing.default_device()
    register(root, APP, "app")  # The starting-point checks apply only to enabling the role.
    managed.run("--hub-serve", "--no-speaker", "--no-hooks")
    assert json.loads(config.read_bytes()) == data


@pytest.mark.parametrize("barrier", ["headless", "remote", "other-device", "peer", "app", "rich", "conversation",
                                     "relay", "foreign-owner", "unmarked-other-id", "unmarked-platform",
                                     "unmarked-form", "approval-device", "approval-keys", "approval-legacy-device",
                                     "secret-device", "secret-answer",
                                     "secret-machine", "approval-relay", "mcp-relay", "mcp-conversation",
                                     "conversation-store", "reserved", "unit", "hooks"])
def test_dry_run_and_real_install_refuse_the_same_ineligible_layout(managed_install, barrier):
    managed = managed_install
    config, root = standalone(managed)
    state = json.loads(config.read_bytes())
    if barrier in ("headless", "remote", "reserved"):
        state.update({"headless": {"hub_serve": True}, "remote": {"hub": "peer"},
                      "reserved": {"device": "policy"}}[barrier])
        config.write_text(json.dumps(state))
    elif barrier == "other-device":
        register(root, OTHER, "ssh")
    elif barrier in ("peer", "app", "rich", "conversation"):
        name, field = {"peer": ("tokens.json", "device"), "app": ("tokens.json", "device"),
                       "rich": ("rich-relays.json", "origin"), "conversation": ("conversation-relays.json", "origin")}[barrier]
        store.write(root / name, json.dumps({"0" * 64: {field: OTHER}}), private=True)
    elif barrier == "relay":
        (root / "relay-ready").mkdir(exist_ok=True)
        (root / "relay-ready" / "peer.json").touch()
    elif barrier in ("foreign-owner", "unmarked-other-id", "unmarked-platform", "unmarked-form"):
        [entry] = store.records(root)
        entry.pop("local_checkout", None)
        field, value = {"foreign-owner": ("local_checkout", "another checkout"), "unmarked-other-id": ("id", OTHER),
                        "unmarked-platform": ("platform", "windows"), "unmarked-form": ("form", "server")}[barrier]
        entry[field] = value
        store.save(root, [entry])
    elif barrier in ("secret-answer", "secret-machine"):
        data = {"answer_device": APP} if barrier == "secret-answer" else {"allow_machines": [OTHER]}
        store.write(root / "secret-requests-settings.json", json.dumps(data), private=True)
    elif barrier in ("approval-keys", "approval-legacy-device"):
        data = {"relay_keys": {OTHER: "0" * 64}} if barrier == "approval-keys" else {"device": APP}
        store.write(root / "approvals.json", json.dumps(data), private=True)
    elif barrier in ("approval-device", "secret-device", "approval-relay", "mcp-relay", "mcp-conversation"):
        name = {"approval-device": "approval-device.json", "secret-device": "secret-device-pin.json",
                "approval-relay": "approvals-relay.json", "mcp-relay": "mcp-relay.json",
                "mcp-conversation": "mcp-conversation.json"}[barrier]
        store.write(root / name, json.dumps({"device": APP}), private=True)
    elif barrier == "conversation-store":
        (root / "rich").mkdir()
        (root / "rich/cards.sqlite").touch()
    elif barrier == "unit":
        install_user.unit_path("relay").write_text("[Service]\nExecStart=/another/installation\n")
    else:
        (managed.home / ".claude/settings.json").write_text('{"hooks": 1}')
    before = layout(managed, config, root)
    ops = managed.operations[:]
    errors = []
    for mode in (("--dry-run",), (), ("--check-options",)):
        with pytest.raises(install_user.Problem) as exc:
            managed.run(*OPT_IN, *mode)
        errors.append(str(exc.value))
        assert layout(managed, config, root) == before and managed.operations == ops
    assert len(set(errors)) == 1
    if barrier == "headless":
        assert "existing headless hub is unsupported" in errors[0]
    if barrier.startswith("unmarked-") or barrier == "foreign-owner":
        assert "cannot be shown to belong" in errors[0]


def test_combined_dry_run_and_uninstall_describe_what_they_keep(managed_install, capsys):
    managed = managed_install
    config, root = standalone(managed)
    capsys.readouterr()
    managed.run(*OPT_IN, "--dry-run")
    plan = capsys.readouterr().out
    assert "in-memory rollback copy only" in plan and "timestamped backup first" not in plan
    managed.run(*OPT_IN, "--no-hooks")
    capsys.readouterr()
    saved = config.read_bytes()
    guidance = "To change roles, uninstall, move aside config.local.json and the hub directory, then reinstall."
    for flags in (("--dry-run",), ()):
        managed.run("--uninstall", "--no-hooks", *flags)
        assert guidance in capsys.readouterr().out.splitlines()
        assert root.is_dir() and config.read_bytes() == saved


@pytest.mark.parametrize("step", range(1, 14))
def test_promotion_restores_every_touched_file_on_each_unit_failure(managed_install, step):
    managed = managed_install
    config, root = standalone(managed)
    select(root, "muted")
    before = layout(managed, config, root)
    managed.operations.clear()
    managed.fault.step = step
    with pytest.raises(install_user.Problem, match="returned non-zero exit status 17"):
        managed.run(*OPT_IN)
    assert layout(managed, config, root) == before


def test_failed_promotion_keeps_downloaded_models_cleared_events_and_lock_files(managed_install, monkeypatch):
    managed = managed_install
    config, root = standalone(managed)
    store.append_event(root, {"text": "An old standalone event."})
    events = root / "events.jsonl"
    assert events.read_bytes()
    old = time.time() - hub_retention.EVENT_GRACE_S - 1
    os.utime(events, (old, old))
    locks = [root / ".lock", config.with_name("config.local.json.hearwire.lock")]
    for lock in locks:
        lock.unlink(missing_ok=True)
    model = managed.root / "models" / "fixture-model"

    def download():
        model.parent.mkdir()
        model.write_bytes(b"downloaded model")

    def start(name, *args, **kwargs):
        REAL_SERVICES(name, *args, **kwargs)
        if name == "hub":
            hub_retention.sweep(root, startup=True)

    monkeypatch.setattr(install_user, "models", download)
    monkeypatch.setattr(install_user, "services", start)
    before = layout(managed, config, root)
    managed.operations.clear()
    managed.fault.step = 5  # Reloading the phone unit after the hub has already started.
    with pytest.raises(install_user.Problem, match="daemon-reload"):
        managed.run(*OPT_IN)
    assert layout(managed, config, root) == before
    assert model.read_bytes() == b"downloaded model" and events.read_bytes() == b""
    assert all(lock.is_file() for lock in locks)


@pytest.mark.parametrize("op", ["disable", "daemon-reload"])
def test_failed_phone_removal_restores_custom_unit_bytes_and_state(managed_install, op):
    managed = managed_install
    config, root = standalone(managed)
    managed.run(*OPT_IN)
    phone_unit = install_user.unit_path("phone")
    phone_unit.write_bytes(phone_unit.read_bytes().replace(b"RestartSec=5", b"RestartSec=17"))
    before = layout(managed, config, root)
    managed.operations.clear()
    managed.fault.step = ("disable", phone_unit.name) if op == "disable" else 9
    with pytest.raises(install_user.Problem, match=op):
        managed.run("--hub-serve", "--no-speaker")
    assert layout(managed, config, root) == before


@pytest.mark.parametrize("file", ["devices.json", "config.local.json", *AGENT_FILES, *install_user.HUB_UNITS])
def test_failed_file_publication_restores_every_touched_file(managed_install, monkeypatch, file):
    managed = managed_install
    config, root = standalone(managed)
    before = layout(managed, config, root)
    original = store.save if file == "devices.json" else install_user.atomic
    target = (root / file if file == "devices.json" else config if file == config.name
              else install_user.unit_path(file) if file in install_user.HUB_UNITS else managed.home / file)

    def fail_once(path, *args):
        original(path, *args)
        if path == target or file == "devices.json" and path == root:
            monkeypatch.setattr(store if file == "devices.json" else install_user,
                                "save" if file == "devices.json" else "atomic", original)
            raise OSError("failed after writing the fixture")

    monkeypatch.setattr(store if file == "devices.json" else install_user,
                        "save" if file == "devices.json" else "atomic", fail_once)
    with pytest.raises(install_user.Problem, match="failed after writing the fixture"):
        managed.run(*OPT_IN)
    assert layout(managed, config, root) == before


@pytest.mark.parametrize("step", ["preflight", "models", "install_voice_assets"])
def test_failed_preparation_changes_no_role_files(managed_install, monkeypatch, step):
    managed = managed_install
    config, root = standalone(managed)
    before = layout(managed, config, root)

    def fail(*args):
        raise OSError("fixture preparation failed")

    monkeypatch.setattr(install_user, step, fail)
    with pytest.raises(OSError, match="fixture preparation failed"):
        managed.run(*OPT_IN)
    assert layout(managed, config, root) == before


@pytest.mark.parametrize("role,unit", [("headless", "phone"), ("standalone", "speaker"), ("remote", "relay"),
                                      ("headless", "hub")])
def test_existing_roles_keep_base_disable_and_reload_outcomes(managed_install, role, unit):
    managed = managed_install
    install = {"headless": ["--hub-serve"], "standalone": [], "remote": ["--hub", "peer"]}[role]
    managed.run("--no-hooks", *install)
    path = install_user.unit_path(unit)
    previous = path.read_bytes()
    managed.operations.clear()
    managed.fault.step = ("disable", path.name)
    managed.fault.no_change = True
    # The base checks a failed disable for the hub only and otherwise unlinks and reloads.
    if unit == "hub":
        with pytest.raises(install_user.Problem, match="Could not remove the hub service"):
            managed.run("--uninstall", "--no-hooks")
        assert path.read_bytes() == previous
    else:
        action = ("--hub-serve", "--no-speaker") if unit == "phone" else ("--uninstall",)
        managed.run("--no-hooks", *action)
        assert not path.exists() and ("daemon-reload", "", False) in managed.operations
    assert ("disable", path.name, unit == "hub") in managed.operations


@pytest.mark.parametrize("local", [False, True])
def test_phone_service_constructs_its_engine_at_startup(tmp_path, monkeypatch, local):
    root = tmp_path / "hub"
    settings = dict(hub_serve=True, phone_render=True, hub_local_speaker=local)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for routing in (phone.routing, desktop_receipt.routing):
        monkeypatch.setattr(routing, "directory", "hub")
        monkeypatch.setattr(routing, "settings", settings)
        monkeypatch.setattr(routing, "host", "")
        monkeypatch.setattr(routing, "error", "")
    if store.native_windows_hub_path(root):
        store.private_windows_directory(root)
    monkeypatch.setattr(phone.sys, "argv", ["phone.py"])
    loads = []

    class Idle(Exception):
        pass

    def idle(_):
        raise Idle

    monkeypatch.setattr(phone.speaker, "Speaker", lambda **kwargs: loads.append(kwargs))
    monkeypatch.setattr(phone, "time", SimpleNamespace(sleep=idle))
    monkeypatch.setattr(phone.subprocess, "run", lambda *a, **kw: pytest.fail("started a second renderer process"))
    with pytest.raises(Idle):
        phone.main()
    [engine] = loads
    assert engine["headless"] is True
    assert not list((root / "render").glob("*.json"))


@pytest.mark.parametrize("local,phone_render", [(False, False), (False, True), (True, True)])
def test_doctor_checks_local_follower_and_phone_dependencies_only_for_the_combined_role(
        sp, tmp_path, monkeypatch, local, phone_render):
    import diagnostics

    root = tmp_path / "hub"
    configure_hooks(sp, dict(hub_serve=True, local_speaker=local, device=HUB if local else APP,
                            phone_render=phone_render, hub_local_speaker=local, no_hooks=True), tmp_path, monkeypatch)
    store.initialize(root)
    if local:
        register(root, HUB, "local")
        (root / "local-seen" / HUB).touch()
    monkeypatch.setattr(diagnostics.routing, "machine_platform", lambda: "linux")
    monkeypatch.setattr(diagnostics, "probe", lambda *a, **kw: (True, "127.0.0.1:3790"))
    monkeypatch.setattr(diagnostics.ctypes.util, "find_library", lambda name: "portaudio")
    monkeypatch.setattr(diagnostics, "wake_report", lambda root: {})
    audio = {"name": "Fixture output"}
    monkeypatch.setitem(sys.modules, "sounddevice", SimpleNamespace(query_devices=lambda **kw: audio if kw else [audio]))
    monkeypatch.setattr(phone, "ffmpeg_path", lambda: None)
    report = diagnostics.report(tmp_path, lambda: True, str(tmp_path / "off"))
    assert report["role"] == dict(speaker=local, hub_client=False, hub_serve=True)
    checks = {c["id"]: c for c in report["checks"]}
    assert checks["hub.service.phone"]["status"] == ("ok" if phone_render else "skip")
    assert ("hub.ffmpeg" in checks) == ("hub.local_follower" in checks) == local
    if local:
        assert checks["device.online"]["status"] == "ok"
        assert checks["hub.local_follower"]["status"] == checks["hub.ffmpeg"]["status"] == "fail"
        assert "--hub-speaker" in checks["device.registered"]["fix"]["commands"][0]
