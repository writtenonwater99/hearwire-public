import argparse
import json
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from desktop.windows.delivery import valid_upload
from desktop.windows.talk import Talk
from hook import remote_relay
import hub_store as store
import policy_commands as commands
import relay_broker
import speech_policy
from test_hub import api, legacy_hub
from test_inbox import refresh_now, row, snapshot
from test_policy_hub import envelopes, service


def test_key_updates_owner_cli_follows_one_origin_without_changing_other_rules(service, monkeypatch, capsys):
    monkeypatch.setattr(commands.Path, "home", lambda: service.root.parent)
    router = SimpleNamespace(host="", error=None, directory=service.root.name)
    parser = argparse.ArgumentParser()
    commands.arguments(parser.add_subparsers(dest="cmd", required=True))
    snapshot(service.root, "desk", row("same", time.time(), title="Checkout", agent="Codex"))
    snapshot(service.root, "mac", row("same", time.time(), title="Checkout", agent="Claude"))

    def cli(*args):
        assert commands.cli(parser.parse_args(("key-updates", *args)), router) == 0
        return json.loads(capsys.readouterr().out)

    speech_policy.update(service.root, {"digest": True})
    policy_before = (service.root / speech_policy.FILE).read_bytes()
    assert cli("status")["following"] is None
    assert cli("follow", "desk", "same") == {"following": {"origin": "desk", "thread": "same"}}
    status = cli("status")
    assert status["following"] == {"origin": "desk", "thread": "same"}
    assert {(r["origin"], r["thread"]) for r in status["recent_threads"]} == {("desk", "same"), ("mac", "same")}
    with pytest.raises(ValueError):
        cli("follow", "../desk", "same")
    assert cli("status")["following"] == status["following"]
    assert cli("off") == {"following": None}
    assert (service.root / speech_policy.FILE).read_bytes() == policy_before


def test_team_activity_scopes_sources_honors_quiet_and_preserves_reply_target(service, monkeypatch):
    now = time.time()
    snapshot(service.root, "mac", row("t", now - 600, "needs", title="Build", agent="claude", t3=True))
    snapshot(service.root, "desk",
             row("one", now, "working", agent="codex", title="Checkout"),
             row("old", now - 600, "working", title="Stale terminal"),
             row("snooze", now, "needs", title="Snoozed"),
             row("hidden", now, "working", parent="one", title="Hidden helper"),
             row("retired", now, "finished", settled=True, title="Settled"))
    service.inbox.annotate(("desk", "snooze"), snoozed_until=now + 300)
    refresh_now(service)
    monkeypatch.setattr(service.cards, "sessions", lambda unused: [
        dict(managed_claimed=True, managed_until=now + 25, origin="desk", thread="host", at=now,
             title="Phone test", agent="codex"),
        dict(managed_claimed=True, managed_until=now - 1, origin="desk", thread="expired", at=now,
             title="Expired grant", agent="codex")])
    service.reply_windows.window = ("existing", {"thread": "original"})
    text = "What's everyone working on?"
    assert commands.local_command(service, text) is None
    assert commands.local_command(service, "Tell Codex what's everyone working on?", global_talk=True) is None
    assert commands.local_command(service, text, allow=False, global_talk=True)["status"] == "confirmation_required"
    assert not envelopes(service)
    result = commands.local_command(service, text, global_talk=True)
    assert result["statusText"].startswith("Claude on Mac is waiting for input in Build.")
    assert "Checkout" in result["statusText"] and "Phone test" in result["statusText"]
    for hidden in ("Settled", "Stale terminal", "Hidden helper", "Snoozed", "Expired grant"):
        assert hidden not in result["statusText"]
    item = json.loads((service.root / "events.jsonl").read_text())
    assert item["_origin"] is None and item["_policy_internal"] is True
    assert not service.policy.deliveries and service.reply_windows.window[1] == {"thread": "original"}

    store.change(service.root, "mute")
    result = commands.local_command(service, "Hearwire, what are my agents doing?", origin="desk", global_talk=True)
    assert result["status"] == "unavailable" and "Build" not in result["statusText"]
    assert "Checkout" in result["statusText"] and json.loads((service.root / "events.jsonl").read_text()) == item


@pytest.mark.parametrize("policy_enabled", (False, True))
def test_team_status_reaches_restricted_speaker_and_preserves_replay(service, policy_enabled):
    if policy_enabled:
        speech_policy.update(service.root, {"replay": True})
    now = time.time()
    snapshot(service.root, "mac", row("other", now, "needs", title="Foreign question", t3=True))
    snapshot(service.root, "desk", row("self", now, "working", title="Checked build", t3=True))
    refresh_now(service)
    result = commands.local_command(service, "What's everyone working on?", global_talk=True, origin="desk")
    assert result["status"] == "ok"
    item = json.loads((service.root / "events.jsonl").read_text())
    if policy_enabled:
        assert item["hook_event_name"] == "PolicySpeech" and item["replay"] is False
    else:
        # This is the v1 event consumed by pre-Key-updates relays as well.
        assert item["version"] == 1 and "hook_event_name" not in item
        service.accept(item)
    assert relay_broker.event_line(service.root, "mac", item) is None
    line = relay_broker.event_line(service.root, "desk", item)
    assert line and "Foreign question" not in line
    script, payload = remote_relay.decide(line, time.time(), me="desk")
    assert script.endswith("hearwire.py") and payload["text"] == result["statusText"]
    assert "Checked build" in payload["text"] and "_thread" not in payload
    assert not service.policy.deliveries and service.reply_windows.window is None
    store.change(service.root, "mute")
    assert relay_broker.event_line(service.root, "desk", item) is None


def test_status_over_owner_ssh_needs_no_hearwire_package_on_remote(service, monkeypatch):
    # Execute the exact stdin program in a bare interpreter. The SSH command itself is intercepted.
    now = time.time()
    snapshot(service.root, "desk", row("turn", now, "working", title="Checkout",
             milestone=dict(at=now, text="I found one failure.", revision="one")))
    run = subprocess.run
    def intercept(argv, *, input, timeout):
        assert argv[-2] == "fixture" and argv[0] == "ssh"
        proc = run([sys.executable, "-I", "-S", "-", str(service.root), "speech-policy",
                    '["key-updates-status",null]'], input=input, timeout=timeout, capture_output=True)
        assert proc.returncode == 0, proc.stderr
        assert json.loads(proc.stdout)["recent_threads"][0]["thread"] == "turn"
        return proc
    monkeypatch.setattr(commands.subprocess, "run", intercept)
    args = SimpleNamespace(cmd="key-updates", action="status")
    assert commands.cli(args, SimpleNamespace(host="fixture", directory="state", error=None)) == 0


def test_team_status_ignores_cached_after_reader_failure_and_offline_sources(service):
    now = time.time()
    snapshot(service.root, "desk", row("t", now, "working", title="Provider", t3=True))
    snapshot(service.root, "mac", row("second", now, "needs", title="Old snapshot", t3=True))
    path = service.root / "thread-registry/mac.json"
    os.utime(path, (now - 300, now - 300))
    refresh_now(service)
    assert "Provider" in commands.team_status(service, None)
    assert "Old snapshot" not in commands.team_status(service, None)
    snapshot(service.root, "desk", row("tty", now, "working", title="Shell"), issues=["schema"])
    refresh_now(service)
    summary = commands.team_status(service, None)
    assert "Shell" in summary and "Provider" not in summary
    os.utime(service.root / "seen/desk", (now - 300, now - 300))
    refresh_now(service)
    assert commands.team_status(service, None) == "I have no recent thread activity to report."


def test_team_question_consumed_only_in_global_talk(api, monkeypatch):
    result = json.load(api("POST", "/v1/route", {"text": "What's everyone working on?"}))
    assert result["command"] == "team_status" and not result["message"]
    assert "statusText" in result
    assert valid_upload(dict(result, verification="pass"))
    assert not valid_upload(dict(result, verification="pass", statusText="bad\x00text"))
    notices = []
    fake_talk = SimpleNamespace(notice=notices.append)
    Talk._suggest(fake_talk, dict(result, verification="pass"), None, 0, 0)
    assert notices == [result["statusText"]]
    monkeypatch.setattr(api.hub, "live_sessions", lambda: [dict(origin="laptop", thread="a", t3=True)])
    sent = []
    talk = store.talk
    def deliver(root, action, payload):
        if action == "send":
            record = json.loads(payload)
            sent.append((record["to"], record["thread"], record["text"]))
            return dict(id=record["id"], status="queued")
        return talk(root, action, payload)
    monkeypatch.setattr(store, "talk", deliver)
    target = {"origin": "laptop", "thread": "a", "text": "What's everyone working on?", "via": "text",
              "confirmed": True}
    for endpoint in ("/v1/thread/message", "/v1/tell"):
        response = json.load(api("POST", endpoint, target))
        assert response["status"] == "queued"
    assert sent == [("laptop", "a", target["text"])] * 2
