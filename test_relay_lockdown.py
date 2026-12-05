import argparse
import base64
import json
import os
from pathlib import Path
import shlex
import subprocess
import time
from types import SimpleNamespace

import pytest

from hook import speak
import hub_store
import relay_client
import relay_lockdown

from suite_support import WAIT_TIMEOUT


def keyfile(path, fill=40):
    raw = b"\0\0\0\x0bssh-ed25519\0\0\0\x20" + bytes([fill]) * 32
    path.write_bytes(b"ssh-ed25519 " + base64.b64encode(raw) + b" fixture comment\n")
    return path


def test_plan_lines_run_isolated_broker_with_bound_origin(tmp_path):
    root = tmp_path / "hub folder"
    root.mkdir()
    key = relay_lockdown.public_key(keyfile(tmp_path / "desk.pub"))
    option, _, suffix = relay_lockdown.authorized_line(root, "desk", key).partition('" ')
    assert option.startswith('restrict,command="')
    assert suffix == f"{key} hearwire-relay-desk"
    command = shlex.split(option.removeprefix('restrict,command="').replace("\\\\", "\\"))
    proc = subprocess.run(command, env=dict(os.environ, SSH_ORIGINAL_COMMAND="hearwire-relay-v1 inspect"),
                          capture_output=True, timeout=WAIT_TIMEOUT, check=True)
    assert json.loads(proc.stdout)["origin"] == "desk"
    assert command[-3:] == [str(root), "--origin", "desk"]


def test_lockdown_checks_every_registered_remote_relay(tmp_path, capsys):
    settings = SimpleNamespace(host="", device="phone", settings={"hub_serve": True, "machine": "hub"},
                               default_device=lambda: "hub")
    hub_store.initialize(tmp_path)
    with hub_store.locked(tmp_path):
        for key in ("laptop", "mac", "hub"):
            hub_store.register(tmp_path, key, key, "linux", "desktop", "ssh")
        hub_store.register(tmp_path, "tablet", "tablet", "ios", "tablet", "app")
    laptop = keyfile(tmp_path / "laptop.pub")
    args = argparse.Namespace(key=[("laptop", laptop)], verify=False, check=False)
    with pytest.raises(ValueError, match="PUBLIC_KEY for: mac"):
        relay_lockdown.cli(args, settings, tmp_path)
    args.key.append(("mac", laptop))
    with pytest.raises(ValueError, match="each relay"):
        relay_lockdown.cli(args, settings, tmp_path)
    args.key[-1] = ("mac", keyfile(tmp_path / "mac.pub", 17))
    assert relay_lockdown.cli(args, settings, tmp_path) == 0
    plan = capsys.readouterr().out
    assert plan.count('restrict,command="') == 2
    assert "Waiting for restricted protocol 1 from laptop, mac" in plan
    args.check = True
    assert relay_lockdown.cli(args, settings, tmp_path) == 1
    ready = tmp_path / "relay-ready"
    ready.mkdir()
    for origin in ("laptop", "mac"):
        (ready / (origin + ".json")).write_text(json.dumps(dict(protocol=1, origin=origin, at=time.time())))
    assert relay_lockdown.cli(args, settings, tmp_path) == 0


@pytest.mark.parametrize("exit_code", [0, 1, 255])
def test_verify_requires_a_broker_refusal(tmp_path, monkeypatch, exit_code):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if argv[-1] == "true":
            return subprocess.CompletedProcess(argv, exit_code, b"", json.dumps(relay_lockdown.REFUSED).encode())
        return subprocess.CompletedProcess(argv, 0, b'{"ok":true,"origin":"laptop","protocol":1}', b"")

    monkeypatch.setattr(subprocess, "run", run)
    routing = SimpleNamespace(host="restricted-alias", device="laptop")
    if exit_code == 1:
        relay_lockdown.verify(routing, record=True)
        assert [call[-1] for call in calls] == ["hearwire-relay-v1 inspect", "true", "hearwire-relay-v1 ping"]
    else:
        with pytest.raises(ValueError, match="was not refused"):
            relay_lockdown.verify(routing, record=True)
        assert len(calls) == 2
    assert all("ControlPath=none" in argv for argv in calls)


def test_local_speech_uses_the_configured_hub_origin_without_ssh(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(speak, "FORWARD_ME", "hub")
    monkeypatch.setattr(speak, "FORWARD_HOST", "")
    monkeypatch.setattr(speak.routing, "host", "")
    monkeypatch.setattr(speak.routing, "directory", "spool")
    monkeypatch.setattr(speak.routing, "settings", dict(hub_serve=True, hub_locked_down=True))
    monkeypatch.delenv("HEARWIRE_FROM_RELAY", raising=False)
    monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)
    monkeypatch.setattr(relay_client, "request", lambda *a, **kw: pytest.fail("unexpected SSH"))
    payload = dict(hook_event_name="Stop", session_id="example", last_assistant_message="hello", _origin="mac")
    assert speak.forward_if_owned_elsewhere(payload)
    assert json.loads((tmp_path / "spool/events.jsonl").read_bytes())["_origin"] == "hub"
    assert json.loads((tmp_path / "spool/sessions.jsonl").read_bytes())["origin"] == "hub"


def test_remote_speech_fails_closed_on_a_broker_error(monkeypatch):
    def request(*args, **kw):
        raise OSError("offline")

    monkeypatch.setattr(relay_client, "request", request)
    cfg = SimpleNamespace(host="restricted-alias", settings={}, directory="spool")
    assert relay_client.reserve_speech(cfg, "desk", {}, "", lambda msg: None)
