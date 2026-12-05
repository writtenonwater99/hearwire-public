"""Transport compatibility tests. All SSH calls terminate in process doubles."""
from contextlib import nullcontext
import io
import json
import os
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

import desktop_policy
import desktop_receipt
from hook import remote_relay as relay
import inbox_relay

from suite_support import WAIT_TIMEOUT, wait_until


@pytest.fixture
def configured(tmp_path, monkeypatch):
    settings = {"hub_locked_down": True, "device_name": "Writer's Desk", "device_form": "desktop"}
    for routing in (relay.routing, desktop_receipt.routing):
        monkeypatch.setattr(routing, "ROOT", tmp_path)
        monkeypatch.setattr(routing, "settings", settings)
        monkeypatch.setattr(routing, "host", "restricted")
        monkeypatch.setattr(routing, "device", "desk")
    monkeypatch.setattr(relay, "HOST", "restricted")
    monkeypatch.setattr(relay, "ME", "desk")
    monkeypatch.setattr(relay, "LOG", str(tmp_path / "relay.log"))
    return settings


def capture(monkeypatch):
    calls, sent = [], threading.Event()

    def run(argv, **opts):
        calls.append((argv, json.loads(opts["input"])))
        sent.set()
        return SimpleNamespace(returncode=0, stdout=b'{"ok":true}')

    monkeypatch.setattr(subprocess, "run", run)
    return calls, sent


def fake_tail(monkeypatch, lines):
    args, opts = [], {}
    stdin = io.StringIO()
    def wait(timeout=None):
        assert stdin.closed
        return 0
    def open_tail(argv, **kwargs):
        args.extend(argv)
        opts.update(kwargs)
        return nullcontext(SimpleNamespace(stdout=lines, stdin=stdin, stderr=[], wait=wait))
    monkeypatch.setattr(subprocess, "Popen", open_tail)
    return args, opts, stdin


def test_register_and_event_tail(configured, monkeypatch):
    calls, _ = capture(monkeypatch)
    args, opts, _ = fake_tail(monkeypatch, [])
    assert relay.relay_once() == 0
    (argv, body), = calls
    assert argv[-2:] == ["restricted", "hearwire-relay-v1 register"]
    assert body == dict(name="Writer's Desk", platform=relay.routing.machine_platform(), form="desktop")
    assert args[-2:] == ["restricted", "hearwire-relay-v1 tail-events"]
    assert "ControlPath=none" in args and opts["stdin"] == subprocess.PIPE


def test_inbox_reports_results_and_replies(configured, monkeypatch):
    calls, _ = capture(monkeypatch)
    records = [dict(id="a"*32, to="desk", text="expired"), dict(id="b"*32, to="desk", kind="read")]
    args, opts, _ = fake_tail(monkeypatch, map(json.dumps, records))
    assert relay.inbox_once([]) == 0
    assert args[-2:] == ["restricted", "hearwire-relay-v1 tail-inbox"] and opts["stdin"] == subprocess.PIPE
    assert [argv[-1] for argv, _ in calls] == ["hearwire-relay-v1 result", "hearwire-relay-v1 reply"]
    assert [(body["id"], body["status"]) for _, body in calls] == [("a"*32, "expired"), ("b"*32, "expired")]


def test_broken_stream_signals_eof(configured, monkeypatch):
    def interrupted():
        yield ""
        raise OSError("disconnected")
    _, _, stdin = fake_tail(monkeypatch, interrupted())
    with pytest.raises(OSError, match="disconnected"):
        relay.inbox_once([])
    assert stdin.closed


@pytest.mark.parametrize("restricted", [True, False])
def test_receipt_and_policy_transport(configured, monkeypatch, restricted):
    configured["hub_locked_down"] = restricted
    calls, sent = capture(monkeypatch)
    desktop_receipt.publish(dict(reply_line="a"*32, session="thread", reply_origin="other"), pytest.fail)
    assert sent.wait(WAIT_TIMEOUT)
    argv, body = calls.pop()
    assert body["device"] == "desk" and body["origin"] == "other"
    assert argv[-1] == "hearwire-relay-v1 receipt" if restricted else argv[-1].startswith("umask 077;")
    sent.clear()
    monkeypatch.setattr(desktop_policy, "activity", lambda now: now)
    desktop_policy.report_ticks(["hearwire-policy-tick activity"], ["ssh", "restricted"], ".spool", "desk", pytest.fail)
    assert sent.wait(WAIT_TIMEOUT)
    argv, body = calls.pop()
    assert body["device"] == "desk" and body["activity"] == body["_spooled_at"]
    assert argv[-1] == "hearwire-relay-v1 policy" if restricted else argv[-1].startswith("umask 077;")


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory modes")
def test_existing_local_registry_permissions(configured, tmp_path):
    configured["hub_locked_down"] = False
    directory = tmp_path / "thread-registry"
    directory.mkdir()
    directory.chmod(0o755)
    inbox_relay.write_local(tmp_path, "desk", b"{}")
    assert directory.stat().st_mode & 0o777 == 0o700


def test_hub_local_registry_and_receipt_use_reporting_device(configured, monkeypatch, tmp_path):
    configured["hub_serve"] = True
    monkeypatch.setattr(desktop_receipt.routing, "directory", str(tmp_path))
    body = {"threads": [], "native_actions": []}
    inbox_relay.write_local(tmp_path, "hub", json.dumps(body).encode())
    assert json.loads((tmp_path / "thread-registry/hub.json").read_bytes()) == dict(body, origin="hub")
    with pytest.raises(ValueError):
        inbox_relay.write_local(tmp_path, "hub", b'{"unexpected":true}')
    errors = []
    desktop_receipt.publish(dict(reply_line="a"*32, session="thread", reply_origin="other"), errors.append)
    spool = tmp_path / "events.jsonl"
    wait_until(lambda: errors or (spool.exists() and spool.stat().st_size))
    assert not errors
    event = json.loads(spool.read_bytes())
    assert event["device"] == event["_origin"] == "desk"
    assert event["origin"] == "other"


@pytest.mark.parametrize("error, reason", [("upgrade or reconnect the selected desktop relay", "relay-outdated"),
                                           ("upgrade or start the hub reply consumer", "hub-consumer-down")])
def test_bound_refusal_is_not_admitted_and_left_to_the_caller(monkeypatch, error, reason):
    import relay_client

    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: SimpleNamespace(
        returncode=1, stdout=b"", stderr=json.dumps(dict(ok=False, error=error)).encode()))
    with pytest.raises(relay_client.NotAdmitted, match=error) as raised:
        relay_client.request(["ssh", "hub"], "forward-bound", {})
    assert isinstance(raised.value, OSError)
    config, logs = SimpleNamespace(host="hub", settings={}), []
    for online_only in (False, True):
        reply = {}
        event = dict(hook_event_name="Stop", last_assistant_message="Done.")
        assert relay_client.reserve_speech(config, "desk", event, "", logs.append, online_only=online_only,
                                           reply=reply) is online_only
        assert reply == {"not_admitted": reason}
    assert logs == [f"restricted forward: {error}"] * 2


@pytest.mark.parametrize("failure, reason", [
    (OSError("hub relay forward-bound failed (exit 255)"), "uncertain"),
    (OSError("bound forward rejected; verify the broker supports forward-bound"), "uncertain"),
    ("old-broker", "hub-outdated"),
    (subprocess.TimeoutExpired("ssh", 6), "uncertain"),
])
def test_unverified_restricted_forward_names_its_reason(monkeypatch, failure, reason):
    import relay_client

    if failure == "old-broker":
        failure = relay_client.BrokerOutdated("bound forward rejected; verify the broker supports forward-bound")

    def request(*args, **kwargs):
        raise failure

    monkeypatch.setattr(relay_client, "request", request)
    reply = {}
    event = dict(hook_event_name="Stop", last_assistant_message="Done.")
    assert relay_client.reserve_speech(SimpleNamespace(host="hub", settings={}), "desk", event, "",
                                       lambda _: None, reply=reply) is True
    assert reply == {"undelivered": reason}


def test_invalid_restricted_forward_names_its_reason(monkeypatch):
    import relay_client

    def request(*args, **kwargs):
        raise relay_client.InvalidForward("invalid relay body")

    monkeypatch.setattr(relay_client, "request", request)
    reply, logs = {}, []
    event = dict(version=1, text="Done.", _playback_id="a" * 32)
    assert relay_client.reserve_speech(SimpleNamespace(host="hub", settings={}), "desk", event, "",
                                       logs.append, reply=reply) is True
    assert reply == {"undelivered": "invalid"} and logs == ["restricted forward: invalid relay body after retry"]


def test_local_dispatch_incompatibility_is_not_a_refusal(monkeypatch):
    # Only the broker's explicit forward-bound refusal proves nothing was written.
    import relay_client
    import relay_writes
    from ssh_spool import IncompatibleSpool

    def dispatch(*args, **kwargs):
        raise IncompatibleSpool("upgrade or start the hub reply consumer")

    monkeypatch.setattr(relay_writes, "dispatch", dispatch)
    reply = {}
    event = dict(hook_event_name="Stop", last_assistant_message="Done.")
    assert relay_client.reserve_speech(SimpleNamespace(host=None, settings={"hub_serve": True}, directory="hub"),
                                       "desk", event, "", lambda _: None, reply=reply) is True
    assert reply == {"undelivered": "uncertain"}
