"""Device health reflects whether the selected speaker can take replies (bound relays, switch, doctor)."""
import json
import os
from pathlib import Path
import time

import pytest

import hearwire
import diagnostics
import hub_store as store

OUTDATED = "online, relay out of date or disconnected (can't receive replies)"
SWITCH_WARNING = ("MacBook's relay is out of date or disconnected; replies from other machines can't reach it "
                  "until it reconnects.")
RELAY_FIX = "Restart or update the Hearwire relay on mac, or run 'hearwire switch laptop'."


def age(path, seconds):
    at = time.time() - seconds
    os.utime(path, (at, at))


def real_hub(root, mac=0.0, followers=True):
    """The live registry shape: two laptops and a phone. `mac` is the age of its marker, None for missing."""
    store.initialize(root)
    with store.locked(root):
        store.register(root, "laptop", "Windows laptop", "windows", "laptop", "ssh")
        store.register(root, "mac", "MacBook", "macos", "laptop", "ssh")
        store.register(root, "phone", "iPhone", "ios", "phone", "app")
        for key, aliases in (("laptop", ("laptop", "windows", "pc")), ("mac", ("mac", "macbook"))):
            for alias in aliases:
                store.edit(root, "alias", key, alias)
    if followers:
        (root / "bound-followers-v1").mkdir()
        (root / "bound-followers-v1" / "laptop").touch()
        if mac is not None:
            (root / "bound-followers-v1" / "mac").touch()
            age(root / "bound-followers-v1" / "mac", mac)
    return root


def bound(root):
    return {d["id"]: d["bound"] for d in store.inspect(root)["devices"]}


def voice_lines(root):
    return (root / "events.jsonl").read_text(encoding="utf8").count("Voice is here.")


@pytest.mark.parametrize("mac,expected", [(0.0, True), (55.0, True), (61.0, False), (600.0, False), (None, False)])
def test_inspect_reports_bound_for_ssh_relays(tmp_path, mac, expected):
    root = real_hub(tmp_path, mac)
    assert bound(root) == dict(laptop=True, mac=expected, phone=None)
    assert {d["id"]: d["bound"] for d in store.state(root)["devices"]} == bound(root)
    # online keeps its meaning: the mac's seen marker is fresh whatever its follower marker says.
    assert [d["online"] for d in store.inspect(root)["devices"]] == [True, True, False]


def test_inspect_bound_is_unknown_on_an_older_hub_and_for_other_transports(tmp_path):
    root = real_hub(tmp_path, followers=False)
    assert bound(root) == dict(laptop=None, mac=None, phone=None)
    (root / "bound-followers-v1").mkdir()
    (root / "bound-followers-v1" / "phone").touch()
    (root / "bound-followers-v1" / "mac").mkdir()          # not a marker file
    assert bound(root) == dict(laptop=False, mac=False, phone=None)


def test_devices_lists_an_outdated_relay_and_warns_on_the_speaker_line(tmp_path, capsys):
    root = real_hub(tmp_path, mac=120)
    store.write(root / "speaker", "mac\n")
    assert store.control(root, "devices", "") == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "Speaker: mac (unmuted) (warning: relay out of date or disconnected, can't receive replies)"
    assert lines[1] == "laptop Windows laptop online laptop, windows, pc"
    assert lines[2] == f"mac MacBook {OUTDATED} mac, macbook"
    assert lines[3].startswith("phone iPhone offline")
    store.write(root / "speaker", "laptop\n")
    assert store.control(root, "devices", "", {"devices_speaker": "Altavoz:"}) == 0
    assert capsys.readouterr().out.splitlines()[0] == "Altavoz: laptop (unmuted)"


def test_devices_keeps_offline_for_a_sleeping_unbound_relay(tmp_path, capsys):
    root = real_hub(tmp_path, mac=600)
    age(root / "seen" / "mac", 600)
    assert store.control(root, "devices", "") == 0
    assert "mac MacBook offline mac, macbook" in capsys.readouterr().out.splitlines()


def test_switch_to_an_unbound_relay_warns_and_skips_the_test_phrase(tmp_path, capsys):
    root = real_hub(tmp_path, mac=120)
    before = voice_lines(root)
    assert store.control(root, "switch", "macbook") == 0
    out = capsys.readouterr().out
    assert SWITCH_WARNING in out.splitlines()
    assert store.state(root)["speaker"] == "mac"
    assert voice_lines(root) == before          # no misleading "Voice is here." for a refused speaker
    assert store.control(root, "switch", "windows") == 0
    assert "relay is out of date" not in capsys.readouterr().out
    assert voice_lines(root) == before + 1


@pytest.mark.parametrize("target,followers,expected", [
    ("mac", True, False), ("laptop", True, True), ("phone", True, None), ("mac", False, None)])
def test_change_returns_bound_and_plays_the_test_phrase_unless_unbound(tmp_path, target, followers, expected):
    root = real_hub(tmp_path, mac=None, followers=followers)
    before = voice_lines(root)
    assert store.change(root, "switch", target) is expected
    assert voice_lines(root) == before + (expected is not False)
    store.change(root, "mute")
    assert store.change(root, "switch", "laptop") is (True if followers else None)
    assert voice_lines(root) == before + (expected is not False)    # muted switches stay silent


def test_switch_prefers_a_direct_name_over_the_device_form(tmp_path):
    root = real_hub(tmp_path)
    store.write(root / "speaker", "phone\n")
    for words, expected in [("laptop", "laptop"), ("my laptop", "laptop"), ("mac", "mac"), ("the MacBook", "mac"),
                            ("pc", "laptop"), ("windows", "laptop"), ("phone", "phone")]:
        assert store.control(root, "switch", words) == 0, words
        assert store.state(root)["speaker"] == expected, words
    assert store.control(root, "switch", "laptop mac") == 2
    with store.locked(root):
        store.register(root, "studio", "Studio", "linux", "desktop", "ssh")
    assert store.control(root, "switch", "desktop") == 0           # a form word still works on its own
    assert store.state(root)["speaker"] == "studio"


def ledger(path, *entries):
    path.write_text("".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf8")
    return path


def entry(reason, action="local", at=None, **extra):
    return dict(at=time.time() if at is None else at, event="Stop", source="claude", reason=reason, action=action,
                to="mac", **extra)


def test_undelivered_counts_recent_problems_by_reason(tmp_path):
    path = ledger(tmp_path / "undelivered.jsonl",
                  entry("relay-outdated"), entry("relay-outdated", "silent"), entry("hub-unreachable", "local"),
                  entry("uncertain", "silent"), entry("uncertain", "local"), entry("policy-unadmitted", "local"),
                  entry("hub-consumer-down", at=time.time() - 3700))
    assert diagnostics.undelivered_counts(path) == ({"relay-outdated": 2, "hub-unreachable": 1, "uncertain": 1}, 2)
    assert diagnostics.undelivered_counts(tmp_path / "missing.jsonl") is None


@pytest.mark.parametrize("content", [b"", b"\x00\xff garbage\n{\n", b'[1]\n"x"\n{"at": "soon", "action": "silent"}\n',
                                     b'{"at": 1e400, "reason": "relay-outdated"}\n{"reason": "relay-outdated"}\n'])
def test_undelivered_counts_tolerate_a_corrupt_ledger(tmp_path, content):
    path = tmp_path / "undelivered.jsonl"
    path.write_bytes(content)
    assert diagnostics.undelivered_counts(path) == ({}, 0)
    assert diagnostics.speaker_replies(None, ({}, 0))[0] == "skip"      # a clean ledger alone proves nothing


def hub_state(mac):
    return dict(speaker="mac", muted=False, devices=[
        dict(id="laptop", name="Windows laptop", transport="ssh", online=True, bound=True),
        dict(id="mac", name="MacBook", transport="ssh", online=True, bound=mac),
        dict(id="phone", name="iPhone", transport="app", online=False, bound=None)])


def test_speaker_replies_reads_the_bound_flag_and_the_ledger():
    status, detail, explain, commands = diagnostics.speaker_replies(hub_state(False), None)
    assert (status, explain) == ("warn", RELAY_FIX)
    assert detail == "MacBook's relay is out of date or disconnected"
    assert commands == ["hearwire devices", "hearwire switch laptop"]
    assert diagnostics.speaker_replies(hub_state(True), None)[:2] == ("ok", "MacBook's relay is connected")
    for unknown in (hub_state(None), dict(hub_state(True), speaker="phone"), None, {"devices": [{}]}, [], "x"):
        assert diagnostics.speaker_replies(unknown, None) == ("skip", "", diagnostics.speaker_replies(None, None)[2], [])
    recent = ({"relay-outdated": 2, "hub-unreachable": 1}, 1)
    status, detail, explain, commands = diagnostics.speaker_replies(hub_state(None), recent)
    assert status == "warn" and commands == []
    assert detail == "Undelivered replies in the last hour: hub-unreachable 1, relay-outdated 2 (1 not played on this machine)"
    assert explain == ("Check the hub address, network and service. "
                       "Restart or update the Hearwire relay on the selected speaker.")
    status, detail, explain, _ = diagnostics.speaker_replies(hub_state(False), recent)
    assert explain == RELAY_FIX + " Check the hub address, network and service."
    assert detail.startswith("MacBook's relay is out of date or disconnected; Undelivered replies")
    alone = dict(hub_state(False), devices=hub_state(False)["devices"][1:])
    assert diagnostics.speaker_replies(alone, None)[2] == ("Restart or update the Hearwire relay on mac, "
                                                           "or run 'hearwire switch <other device>'.")
    assert diagnostics.speaker_replies(hub_state(True), ({}, 0))[:2] == (
        "ok", "MacBook's relay is connected; No undelivered replies in the last hour")
    assert diagnostics.speaker_replies(None, ({"uncertain": 1}, 1))[2] == "Read hearwire-hook.log on this machine."


def test_undelivered_counts_skip_policy_answers_and_count_hub_refusals(tmp_path):
    # An active speech policy saves the reply and still answers "policy", so that row is not a lost reply.
    path = ledger(tmp_path / "undelivered.jsonl", entry("policy-unadmitted", "silent"), entry("mystery", "silent"))
    assert diagnostics.undelivered_counts(path) == ({}, 0)
    assert diagnostics.speaker_replies(hub_state(True), diagnostics.undelivered_counts(path))[0] == "ok"
    # A hub-wide refusal counts even when the reply played here instead.
    ledger(path, *[entry("hub-incompatible")] * 5)
    status, detail, explain, _ = diagnostics.speaker_replies(hub_state(True), diagnostics.undelivered_counts(path))
    assert (status, explain) == ("warn", "Update Hearwire on the hub and make sure python3 is available there.")
    assert detail == "MacBook's relay is connected; Undelivered replies in the last hour: hub-incompatible 5"
    ledger(path, entry("hub-outdated", "silent"), entry("invalid", "silent"), entry("unknown-rc", "silent"),
           entry("config-error", "silent"), entry("invalid", "local"), entry("hub-outdated", "local"))
    recent = diagnostics.undelivered_counts(path)
    assert recent == ({"hub-outdated": 2, "invalid": 1, "unknown-rc": 1, "config-error": 1}, 4)
    assert diagnostics.speaker_replies(hub_state(True), recent)[2] == (
        "Read hearwire-hook.log on this machine. Update Hearwire on the hub.")


def test_a_connected_speaker_outranks_older_relay_outdated_rows():
    # The rows name no device: after 'hearwire switch laptop' the live flag is the better witness.
    recent = ({"relay-outdated": 1}, 0)
    switched = dict(hub_state(False), speaker="laptop")
    assert diagnostics.speaker_replies(switched, recent) == (
        "ok", "Windows laptop's relay is connected; Undelivered replies in the last hour: relay-outdated 1",
        diagnostics.speaker_replies(None, None)[2], [])
    status, _, explain, _ = diagnostics.speaker_replies(switched, ({"relay-outdated": 1, "hub-unreachable": 1}, 0))
    assert (status, explain) == ("warn", "Check the hub address, network and service.")
    # A phone app is never refused that way, so the rows are about an earlier speaker.
    assert diagnostics.speaker_replies(dict(hub_state(False), speaker="phone"), recent)[:2] == (
        "skip", "Undelivered replies in the last hour: relay-outdated 1")
    local = dict(id="hub", name="Hub", transport="local", online=True, bound=None)
    on_hub = dict(hub_state(False), speaker="hub", devices=[*hub_state(False)["devices"], local])
    assert diagnostics.speaker_replies(on_hub, recent)[0] == "warn"     # the hub's own speaker has a relay marker too
    assert diagnostics.speaker_replies(hub_state(None), recent)[0] == "warn"     # no live flag: the rows decide


def test_relay_fix_suggests_a_bound_relay_or_local_speaker_before_a_phone_app():
    phone, mac = dict(hub_state(False)["devices"][2], online=True), hub_state(False)["devices"][1]
    hub = dict(id="hub", name="Hub", transport="local", online=True, bound=None)
    state = dict(hub_state(False), devices=[phone, *hub_state(False)["devices"][:2]])
    assert diagnostics.speaker_replies(state, None)[2:] == (RELAY_FIX, ["hearwire devices", "hearwire switch laptop"])
    assert diagnostics.speaker_replies(dict(state, devices=[phone, hub, mac]), None)[3][-1] == "hearwire switch hub"
    assert diagnostics.speaker_replies(dict(state, devices=[phone, mac]), None)[2] == (
        "Restart or update the Hearwire relay on mac, or run 'hearwire switch phone'.")


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    import t3_remote

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(diagnostics.routing, "directory", "hub")
    monkeypatch.setattr(diagnostics.routing, "error", "")
    monkeypatch.setattr(diagnostics, "wake_report", lambda _: {})
    monkeypatch.setattr(diagnostics, "t3_send_json_status", lambda: None)
    monkeypatch.setattr(t3_remote, "start_diagnostic", lambda: ("skip", "", ""))
    monkeypatch.setattr(diagnostics, "undelivered_path", lambda: tmp_path / "undelivered.jsonl")
    return tmp_path


@pytest.mark.parametrize("mac,status", [(120, "warn"), (0, "ok"), (None, "skip")])
def test_json_doctor_checks_the_local_hubs_selected_speaker(isolated, monkeypatch, mac, status):
    monkeypatch.setattr(diagnostics.routing, "machine_platform", lambda: "linux")
    monkeypatch.setattr(diagnostics.routing, "settings", {"hub_serve": True, "local_speaker": False, "no_hooks": True})
    monkeypatch.setattr(diagnostics.routing, "host", "")
    monkeypatch.setattr(diagnostics, "probe", lambda argv, **kwargs: (False, "inactive"))
    monkeypatch.setattr(diagnostics, "hub_port_occupied", lambda: False)
    root = real_hub(isolated / "hub", 0 if mac is None else mac, followers=mac is not None)
    store.change(root, "switch", "mac")
    result = diagnostics.report(isolated, lambda: False, isolated / "off")
    found = [c for c in result["checks"] if c["id"] == "speaker.accepts_replies"]
    if status == "skip":
        assert found == []          # nothing known: the report stays as it was before this check
    else:
        check, = found
        assert (check["status"], check["summary"]) == (status, "Selected speaker accepts replies")
        assert check["fix"]["kind"] == "ask_user" and check["detail_is_data"] is True
    if status == "warn":
        assert check["fix"]["explain"] == RELAY_FIX
        assert check["fix"]["commands"] == ["hearwire devices", "hearwire switch laptop"]
        assert check["detail"] == "MacBook's relay is out of date or disconnected"
    ledger(isolated / "undelivered.jsonl", entry("hub-consumer-down", "silent"))
    check, = (c for c in diagnostics.report(isolated, lambda: False, isolated / "off")["checks"]
              if c["id"] == "speaker.accepts_replies")
    assert check["status"] == "warn" and "hub-consumer-down 1 (1 not played on this machine)" in check["detail"]
    assert "Restart or update the Hearwire hub service on the hub." in check["fix"]["explain"]


def plain_doctor(isolated, monkeypatch, state):
    monkeypatch.setattr(hearwire.sys, "platform", "linux")
    monkeypatch.setattr(hearwire, "ROOT", isolated)
    monkeypatch.setattr(hearwire, "_privacy_roots", lambda: [isolated])
    monkeypatch.setattr(hearwire.speak, "OFF", str(isolated / "tts-off"))
    monkeypatch.setattr(hearwire.routing, "settings", {"local_speaker": False, "no_hooks": True})
    monkeypatch.setattr(hearwire.routing, "host", "hub")
    (isolated / "core").mkdir(exist_ok=True)
    (isolated / "core" / "hub_store.py").write_bytes(Path(store.__file__).read_bytes())
    calls = []

    def probe(argv, **kwargs):
        calls.append(argv[-1])
        if argv[-1] == "true":
            return True, ""
        assert "inspect" in argv[-1]
        return state is not None, state if isinstance(state, str) else json.dumps(state)

    monkeypatch.setattr(diagnostics, "probe", probe)
    outcome = {}
    hearwire.doctor(outcome)
    assert len(calls) == 2                     # the same SSH probe and inspect as before, nothing new
    return outcome


def test_plain_doctor_warns_when_the_remote_speaker_cannot_take_replies(isolated, monkeypatch, capsys):
    outcome = plain_doctor(isolated, monkeypatch, hub_state(False))
    out = capsys.readouterr().out
    assert f"CHECK Selected speaker accepts replies: {RELAY_FIX}" in out.splitlines()
    assert 'Selected speaker accepts replies (diagnostic data): "MacBook\'s relay is out of date' in out
    assert "Selected speaker accepts replies" in outcome["warnings"]
    assert all(passed for _, passed in outcome["checks"])     # a warning, not a failed install check


@pytest.mark.parametrize("state,ledger_bytes,line", [
    (hub_state(True), None, "INFO Selected speaker accepts replies."),
    (None, None, None),
    ("not json", b"\x00corrupt\n", None),
    ("not json", None, None),
    (hub_state(None), json.dumps(entry("relay-outdated")).encode() + b"\n",
     "CHECK Selected speaker accepts replies: Restart or update the Hearwire relay on the selected speaker."),
    (hub_state(True), json.dumps(entry("policy-unadmitted", "silent")).encode() + b"\n",
     "INFO Selected speaker accepts replies."),
    (hub_state(True), json.dumps(entry("hub-incompatible")).encode() + b"\n",
     "CHECK Selected speaker accepts replies: Update Hearwire on the hub and make sure python3 is available there."),
])
def test_plain_doctor_tolerates_missing_and_corrupt_sources(isolated, monkeypatch, capsys, state, ledger_bytes, line):
    if ledger_bytes is not None:
        (isolated / "undelivered.jsonl").write_bytes(ledger_bytes)
    outcome = plain_doctor(isolated, monkeypatch, state)
    rows = [row for row in capsys.readouterr().out.splitlines()
            if row.startswith(("INFO Selected speaker", "CHECK Selected speaker")) and "(diagnostic data)" not in row]
    assert rows == ([line] if line else [])
    assert ("Selected speaker accepts replies" in outcome["warnings"]) == bool(line and line.startswith("CHECK"))
