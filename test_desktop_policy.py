import json
from types import SimpleNamespace

import pytest

import desktop_policy as policy
import desktop_receipt
import policy_job
from hook import remote_relay as relay
from test_speaker_fakes import load_speaker, make_speaker, spoken_pieces

from suite_support import WAIT_TIMEOUT


LINE = "e" * 32
NOW = 1_800_000_000


def envelope(**kwargs):
    return dict(dict(hook_event_name="PolicySpeech", targets=["desk", "mac"], line=LINE,
                     speech=dict(hook_event_name="Stop", _source="codex"),
                     _spooled_at=NOW, headphones_only=True), **kwargs)


def decide(owner, item, me="desk"):
    return relay.decide(f"{owner} {json.dumps(item)}", NOW, me=me)


def test_raw_control_and_policy_owner_collision():
    speech = dict(hook_event_name="Stop", _spooled_at=NOW)
    assert decide("policy", speech, me="policy") == (None, "owner")
    assert decide(":policy", speech, me="policy")[0] == relay.SPEAK
    assert decide("policy", dict(speech, hook_event_name="Control", control="skip"))[0] == "control"


def progress(key=LINE, **kwargs):
    speech = dict(version=1, kind="speak", text="Checking tests.", _progress_key=key,
                  _progress_until=NOW + 12, _thread="thread-1", _title="Checks")
    speech.update(kwargs)
    return envelope(hook_event_name="PolicyProgress", speech=speech, priority="routine", replay=False)


def test_only_valid_addressed_progress_on_live_policy_reaches_speaker():
    script, payload = decide("policy", progress())
    assert script.endswith("hearwire.py") and payload["_progress_key"] == LINE
    assert payload["_policy_replay"] is False and payload["_policy_priority"] == "routine"
    assert decide("desk", progress())[0] == script
    assert decide("mac", progress())[0] is None
    assert decide(":policy", dict(progress(), targets=["policy"]), me="policy")[0] == script
    assert decide("policy", progress(), me="other")[0] is None
    for fields in (dict(_progress_until=NOW), dict(_progress_until=NOW+200),
                   dict(_progress_key="../x"), dict(_reply_line=LINE), dict(_mcp=True), dict(kind="notify")):
        assert decide("policy", progress(**fields))[0] is None
    assert "_progress_key" not in decide("desk", progress()["speech"])[1]
    assert "_progress_key" not in decide("policy", dict(progress(), hook_event_name="PolicySpeech"))[1]


def test_revocation_is_scoped_and_delivers_after_policy_disabled():
    end = dict(hook_event_name="PolicyProgressEnd", targets=["desk"], progress_key=LINE, _spooled_at=NOW)
    assert decide("muted", end) == ("progress_end", end)
    assert decide("policy", end, me="other")[0] is None
    assert decide("policy", dict(end, progress_key="../../victim"))[0] is None
    assert decide("policy", dict(end, _spooled_at=NOW-100))[0] is None


@pytest.fixture
def stamp_progress(tmp_path):
    with policy.progress_connection(tmp_path/"spool") as stamp:
        yield stamp


def test_speaker_drops_expired_or_revoked_progress_and_preserves_other_reply(tmp_path, monkeypatch, stamp_progress):
    import time
    mod = load_speaker(tmp_path, monkeypatch)
    player = make_speaker(mod, config=dict(switch_cue=False, switch_name=False))
    now = time.time()
    job = dict(text="Looking at the queue.", session="original", _progress_key=LINE,
               _progress_until=now + 12, _policy_line="2"*32, _policy_replay=False)
    stamp_progress(job)
    monkeypatch.setattr(desktop_receipt, "_publish", lambda *_: pytest.fail("progress changed reply target"))
    policy.end_progress(mod.SPOOL, LINE)
    assert player.speak(job)
    assert player.speak(dict(job, _progress_key="1"*32, _progress_until=now-1))
    assert player.last_session is None and player.sd.n_writes == 0
    assert player.speak(dict(job, _progress_key="3"*32, session="another-project"))
    assert player.last_session == "another-project" and player.sd.n_writes > 0
    writes = player.sd.n_writes
    assert player.speak(dict(text="Final result.", session="original"))
    assert player.last_session == "original" and player.sd.n_writes > writes


def test_progress_cancelled_while_first_piece_synthesizes_yields_floor(tmp_path, monkeypatch, stamp_progress):
    import time
    mod = load_speaker(tmp_path, monkeypatch)
    player = make_speaker(mod, config=dict(switch_cue=True, switch_name=True))
    synth = player._synth_stream
    def result_overtakes_progress(text):
        if text == "Checking.":
            policy.end_progress(mod.SPOOL, LINE)
        yield from synth(text)
    player._synth_stream = result_overtakes_progress
    job = dict(text="Checking.", session="thread", title="Widget", _progress_key=LINE, _progress_until=time.time()+12)
    stamp_progress(job)
    assert player.speak(job)
    assert player.sd.n_writes == 0 and player.last_session is None


@pytest.mark.parametrize("during_intro", [True, False])
def test_retired_intro_yields_but_started_sentence_finishes(tmp_path, monkeypatch, stamp_progress, during_intro):
    import time
    mod = load_speaker(tmp_path, monkeypatch)
    player = make_speaker(mod, config=dict(switch_cue=during_intro, switch_name=during_intro))
    player.last_session = "previous"
    job = dict(text="Checking.", session="thread", title="Widget", _progress_key=LINE, _progress_until=time.time()+12)
    stamp_progress(job)

    def finish_on_first_write(_stream, _frames):
        player.sd.on_write = None
        policy.end_progress(mod.SPOOL, LINE)

    player.sd.on_write = finish_on_first_write
    assert player.speak(job)
    if during_intro:
        # Only the part of the cue already handed to the audio device can be heard.
        assert [len(frames) for frames in player.sd.writes] == [mod.SR // 20]
        assert player.last_session == "previous" and player._tail is None
    else:
        assert spoken_pieces(player) == [("Checking.", i) for i in range(player.fake.chunks)]
        assert player.last_session == "thread"


def test_old_or_other_thread_finals_leave_current_progress_intact(tmp_path, stamp_progress):
    import time
    now = time.time()
    spool = tmp_path / "spool"
    job = dict(_origin="mac", _thread="photos", _progress_turn_at=now-4, _progress_key=LINE, _progress_until=now+8)
    stamp_progress(job)
    for origin, thread, at in (("mac", "photos", now-10), ("desk", "photos", now), ("mac", "other", now)):
        policy_job.retire_progress_for_final(spool, origin, thread, at)
        assert not policy.progress_obsolete(spool, job)
    policy_job.retire_progress_for_final(spool, "mac", "photos", now)
    assert policy.progress_obsolete(spool, job)


def test_pending_progress_expires_on_disconnect_and_cannot_revive_on_reconnect(tmp_path):
    import time
    spool = tmp_path / "spool"
    old = dict(_progress_key=LINE, _progress_until=time.time()+12)
    with policy.progress_connection(spool) as stamp:
        stamp(old)
        assert not policy.progress_obsolete(spool, old)
    assert policy.progress_obsolete(spool, old)
    # Recreate the marker left by a hard-killed relay. Its next connection cleans it.
    (spool / (policy.LINK_PREFIX + old["_progress_link"])).touch()
    with policy.progress_connection(spool) as stamp:
        new = dict(old, _progress_key="b"*32)
        stamp(new)
        assert policy.progress_obsolete(spool, old)
        assert not policy.progress_obsolete(spool, new)
    assert not list(spool.iterdir())


@pytest.mark.parametrize(("active_policy", "unavailable_lease"), [(False, False), (True, False), (False, True)])
def test_broker_to_speaker_revocation_on_result(tmp_path, monkeypatch, active_policy, unavailable_lease):
    from contextlib import nullcontext
    import relay_broker
    import time

    (tmp_path / "speaker").write_text("desk")
    if active_policy:
        (tmp_path / "policy-active").touch()
    now = time.time()
    opening = dict(progress(_origin="mac", _progress_until=now + 12), _spooled_at=now)
    end = dict(hook_event_name="PolicyProgressEnd", targets=["desk"], progress_key=LINE, _spooled_at=now)
    final = dict(hook_event_name="Stop", _origin="mac", _thread="thread-1", last_assistant_message="Test passed.", _spooled_at=now)
    answer = dict(envelope(speech=final), _spooled_at=now) if active_policy else final
    # Raw finals enter the spool before the hub reads them and appends its revocation.
    events = (opening, end, answer) if active_policy else (opening, answer, end)
    lines = [relay_broker.event_line(tmp_path, "desk", item) for item in events]
    assert all(lines)

    monkeypatch.setenv("HEARWIRE_DIR", str(tmp_path))
    monkeypatch.setattr(relay, "tail", lambda *_: nullcontext(SimpleNamespace(stdout=lines, stderr=None, wait=lambda: 0)))
    monkeypatch.setattr(relay, "log", lambda *_: None)
    monkeypatch.setattr(relay.relay_client, "enabled", lambda *_: True)
    monkeypatch.setattr(relay.relay_client, "request", lambda *_args, **_kw: {})
    monkeypatch.setattr(relay, "relay_presence", lambda *_args, **_kw: nullcontext())
    decide_line = relay.decide
    monkeypatch.setattr(relay, "decide", lambda raw, at, **kw: decide_line(raw, at, me="desk", **kw))
    spool = tmp_path / "spool"
    if unavailable_lease:
        spool.mkdir()
        (spool / policy_job.PROGRESS_ROUTES).write_text("not a directory")
    observed = []
    def deliver(_argv, *, input, **_kw):
        job = json.loads(input)
        if "_progress_key" in job:
            assert not policy.progress_obsolete(spool, job)
        elif not unavailable_lease:
            assert policy.progress_obsolete(spool, observed[0])
        observed.append(job)
    monkeypatch.setattr(relay.subprocess, "run", deliver)
    assert relay.relay_once() == 0
    if unavailable_lease:
        assert len(observed) == 1
    else:
        assert len(observed) == 2 and observed[0]["text"] == "Checking tests."
    assert observed[-1]["last_assistant_message"] == "Test passed."
    if not active_policy:
        assert observed[-1] == {key: value for key, value in final.items() if key != "_spooled_at"}


@pytest.mark.parametrize("owner", ["policy", "other", "desk"])
def test_addressed_on_any_prefix(owner):
    script, job = decide(owner, envelope())
    assert (script, job) == (relay.CODEX, dict(hook_event_name="Stop", _policy_line=LINE,
                                               _policy_headphones_only=True))
    script, job = decide(owner, envelope(speech=dict(version=1, text="hello", _policy_headphones_only=True),
                                         headphones_only=False))
    assert script.endswith("hearwire.py") and job["_policy_headphones_only"] is False
    assert decide(owner, envelope(priority="question"))[1]["_policy_priority"] == "question"


@pytest.mark.parametrize("changes", [
    dict(targets="desk"), dict(targets=["elsewhere"]), dict(targets=["desk", 1]), dict(line="../bad"),
    dict(_spooled_at=NOW-91), dict(_spooled_at=NOW+31), dict(_spooled_at=None), dict(_spooled_at=float("nan")),
    dict(speech=None), dict(speech={"hook_event_name": "UserPromptSubmit"}), dict(headphones_only="false"),
])
def test_drop_invalid(changes):
    assert decide("desk", envelope(**changes))[0] is None


@pytest.mark.parametrize("endpoint,expected", [("USB Headphones", True), ("Desk Speakers", False),
                                               ("Speakers / Headphones", False), ("Unknown USB", False)])
def test_final_output_and_receipt(tmp_path, monkeypatch, endpoint, expected):
    player = make_speaker(load_speaker(tmp_path, monkeypatch))
    player._open()  # a previous job's speaker stream is still open
    opens = player.sd.opens
    monkeypatch.setattr(player, "_pinned_out", lambda: 3)
    monkeypatch.setattr(player.sd, "query_hostapis", lambda: [{"name": "Core Audio"}])
    monkeypatch.setattr(player.sd, "query_devices", lambda i: dict(name=endpoint, hostapi=0, max_output_channels=2))
    sent = []
    monkeypatch.setattr(desktop_receipt, "_publish", lambda event, _: sent.append(event))
    player.speak(dict(text="Hello", kind="notify", _policy_line=LINE, _policy_headphones_only=True))
    assert bool(player.sd.n_writes) == bool(sent) == expected
    assert player.sd.opens == opens + int(expected)
    if expected:
        assert player.sd.kw["device"] == 3 and sent[0]["line"] == LINE
        assert sent[0]["hook_event_name"] == "PolicyPlayed" and player.stream is None


def test_no_speaker_fallback_on_disconnect(tmp_path, monkeypatch):
    player = make_speaker(load_speaker(tmp_path, monkeypatch))
    monkeypatch.setattr(policy, "private_output", lambda sd, dev: dev)
    player.sd.write_fails_at = 0
    monkeypatch.setattr(player, "_recover", lambda *_: pytest.fail("attempted speaker fallback"))
    monkeypatch.setattr(desktop_receipt, "_publish", lambda *_: pytest.fail("false completion"))
    player.speak(dict(text="Hello", _policy_line=LINE, _policy_headphones_only=True))


def test_activity_only_on_policy_tick(monkeypatch):
    records = []
    monkeypatch.setattr(policy.threading, "Thread", lambda target, **_: SimpleNamespace(start=target))
    monkeypatch.setattr(policy, "activity", lambda now: 123)
    def run(argv, **kwargs):
        if "input" in kwargs:
            assert argv[-1] == policy.ssh_spool.command('.spool', 'policy')
            records.append(json.loads(kwargs["input"]))
        return SimpleNamespace(returncode=1)
    monkeypatch.setattr(policy.subprocess, "run", run)
    policy.report_ticks(["", "ssh warning", "hearwire-policy-tick activity headphones"], ["ssh", "test"],
                        ".spool", "desk", print)
    assert len(records) == 1
    assert records[0] == dict(hook_event_name="PolicyDevice", device="desk", activity=123,
                              headphones=False, _spooled_at=records[0]["_spooled_at"])

def test_x11_idle_elapsed_and_unavailable(monkeypatch):
    monkeypatch.setattr(policy.sys, "platform", "linux")
    monkeypatch.setenv("DISPLAY", ":1")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr(policy.subprocess, "check_output", lambda argv, **kw: b"12345")
    assert policy.activity(NOW) == pytest.approx(NOW - 12.345, abs=0.001, rel=0)
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    assert policy.activity(NOW) is None


def test_split_line_receipt_only_after_tail(tmp_path, monkeypatch):
    player = make_speaker(load_speaker(tmp_path, monkeypatch))
    sent = []
    monkeypatch.setattr(desktop_receipt, "_publish", lambda event, _: sent.append(event))
    job = dict(kind="speak", session="thread", reply_origin="mac", reply_line="a"*32,
               text="hello", _policy_line=LINE)
    player.speak(dict(job, reply_stage="head"))
    assert not sent
    player.speak(dict(job, reply_stage="tail"))
    assert [event["hook_event_name"] for event in sent] == ["PlaybackComplete", "PolicyPlayed"]

@pytest.mark.parametrize("speech", [dict(version=1, text="Ready."),
                                    dict(hook_event_name="Stop", _source="codex", last_assistant_message="Ready.")])
def test_envelope_reaches_normal_offline_spool(tmp_path, speech):
    import os
    import subprocess
    import sys

    (tmp_path / "heartbeat").touch()
    script, payload = decide("policy", envelope(speech=speech, priority="question"))
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path), HEARWIRE_FROM_RELAY="1",
               HEARWIRE_CONFIG=str(tmp_path / "config.json"), HEARWIRE_DIR=str(tmp_path), HEARWIRE_RELAY_HOST="")
    argv = [sys.executable, script] + (["event"] if "version" in speech else [])
    subprocess.run(argv, input=json.dumps(payload), text=True, capture_output=True, env=env, check=True, timeout=WAIT_TIMEOUT)
    path, = (tmp_path / "spool").glob("*.json")
    job = json.loads(path.read_bytes())
    assert (job["_policy_line"], job["_policy_headphones_only"], job["_policy_priority"]) == (LINE, True, "question")
    assert path.name.startswith("0-")


def test_key_update_waits_behind_results_in_real_hook_spool(tmp_path, monkeypatch):
    import hearwire
    import time
    monkeypatch.setenv("HEARWIRE_FROM_RELAY", "1")
    monkeypatch.setattr(hearwire.speak, "SPOOL", str(tmp_path / "spool"))
    monkeypatch.setattr(hearwire.speak, "STATE", str(tmp_path / "state"))
    monkeypatch.setattr(hearwire.speak, "_ensure_speaker", lambda: None)
    monkeypatch.setattr(hearwire.speak, "forward_if_owned_elsewhere", lambda *_: False)
    monkeypatch.setattr(hearwire.routing, "settings", dict(local_speaker=True, hub_serve=True))
    now = time.time()
    item = dict(progress(_progress_until=now+12), _spooled_at=now)
    _, payload = relay.decide("policy " + json.dumps(item), now, me="desk")
    hearwire.deliver(payload)
    hearwire.deliver(dict(version=1, text="Result."))
    hearwire.deliver(dict(version=1, kind="notify", text="Question?"))
    files = sorted((tmp_path/"spool").glob("*.json"))
    assert [path.name[0] for path in files] == ["0", "1", "2"]
    job = json.loads(files[-1].read_bytes())
    assert job["session"] == "thread-1" and job["title"] == "Checks" and job["_progress_key"] == LINE
    assert job["_policy_replay"] is False and "reply_line" not in job
