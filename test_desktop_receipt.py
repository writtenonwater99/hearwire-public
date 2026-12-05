"""Offline tests for receipts produced by the real desktop hook and playback paths."""
import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import desktop_receipt
from hook.test_speak import Clock, fake_run, jobs, sp
from test_speaker_fakes import FakeEngine, FakeStream, load_speaker, make_speaker


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    speaker = load_speaker(tmp_path, monkeypatch)
    player = make_speaker(speaker, config={"switch_cue": False, "switch_name": False})
    sent = []
    monkeypatch.setattr(desktop_receipt, "publish", lambda job, _: sent.append(job))
    return speaker, player, sent


def job(**fields):
    return dict(dict(kind="speak", text="All set.", reply_origin="mac", session="thread:real",
                     reply_line="a" * 32, reply_stage="final"), **fields)


def test_after_drain_only(desktop, monkeypatch):
    _, player, sent = desktop
    drains = []
    monkeypatch.setattr(FakeStream, "stop", lambda stream: drains.append((stream.sd.n_writes, len(sent))))
    player.speak(job(reply_stage="head"))
    assert len(drains) == 1 and not sent
    player.speak(job(reply_stage="tail"))
    assert len(drains) == 2 and all(writes and count == 0 for writes, count in drains)
    assert [{k: v for k, v in j.items() if k != "language"} for j in sent] == [job(reply_stage="tail")]


@pytest.mark.parametrize("case", ["skip", "hold-drop", "flush", "barge", "drain-error", "synth-error",
                                  "empty", "no-head", "notify", "legacy", "renderer", "retried"])
def test_drops_without_receipt(case, desktop, monkeypatch):
    module, player, sent = desktop
    item = job()
    if case in ("skip", "flush", "barge"):
        player.sd.on_write = lambda *_: Path(getattr(module, case.upper())).touch()
    elif case == "hold-drop":
        monkeypatch.setattr(module, "_holding", lambda: True)
        monkeypatch.setattr(player, "_hold", lambda *_: False)
    elif case == "drain-error":
        def fail(_):
            raise RuntimeError("output lost")
        monkeypatch.setattr(FakeStream, "stop", fail)
    elif case == "synth-error":
        def partial(_):
            yield player.np.ones(4)
            raise RuntimeError("engine stopped")
        player._synth_stream = partial
    elif case == "empty":
        player._synth_stream = FakeEngine(chunks=0).stream
    elif case == "no-head":
        item["reply_stage"] = "tail"
    elif case == "notify":
        item["kind"] = "notify"
    elif case == "legacy":
        del item["reply_origin"]
    elif case == "renderer":
        item["line_id"] = "phone"
    elif case == "retried":
        item["playback_failed"] = True
    player.speak(item)
    assert not sent


def test_legacy_skip_with_coarse_mtime_drops_without_receipt(desktop, monkeypatch):
    module, player, sent = desktop
    monkeypatch.setattr(time, "time", lambda: 100.004)

    def on_write(*_):
        if player.sd.n_writes == 0:
            Path(module.SKIP).touch()
            # Linux file timestamps can lag the wall clock by a kernel tick.
            os.utime(module.SKIP, (100.0, 100.0))

    player.sd.on_write = on_write
    player.speak(job())
    assert player.sd.n_writes == 1 and not sent
    assert not Path(module.SKIP).exists()


def test_summary_keeps_receipt_on_actual_tail(sp, tmp_path, monkeypatch):
    monkeypatch.setattr(sp, "FORWARD_HOST", "example")
    monkeypatch.setenv("HEARWIRE_FROM_RELAY", "1")
    monkeypatch.setitem(sp.routing.settings, "summary", "claude")
    monkeypatch.setattr(sp.subprocess, "run", fake_run())
    event = dict(last_assistant_message="Sentence with enough words. " * 140, session_id="native",
                 _thread="mcp:real", _origin="mac", _reply_line="a" * 32)
    sp._speak_final(event, "codex")
    payload, = (tmp_path / "state").glob("sum-*.json")
    sp.summarize(str(payload))
    (_, head), (_, tail) = jobs(sp)
    assert head["reply_stage"] == "head" and tail["reply_stage"] == "tail"
    assert re.fullmatch("[0-9a-f]{32}", head["reply_line"])
    assert head["reply_line"] == tail["reply_line"]
    assert (tail["session"], tail["reply_origin"], tail["index"]) == ("mcp:real", "mac", "summary")


def test_legacy_and_phone_keep_playing_without_receipt(sp, monkeypatch):
    monkeypatch.setattr(sp, "FORWARD_HOST", "example")
    monkeypatch.setenv("HEARWIRE_FROM_RELAY", "1")
    event = dict(last_assistant_message="Ready.", session_id="native")
    sp._speak_final(event)
    monkeypatch.setenv("HEARWIRE_PHONE_LINE", "phone-line")
    sp._speak_final(dict(event, _thread="native", _origin="hub"))
    assert all("reply_line" not in entry for _, entry in jobs(sp))


def test_remote_envelope_timed_at_drain(monkeypatch):
    work, calls = [], []
    monkeypatch.setattr(desktop_receipt.threading, "Thread", lambda target, **_: SimpleNamespace(
        start=lambda: work.append(target)))
    monkeypatch.setattr(desktop_receipt.routing, "settings", {})
    monkeypatch.setattr(desktop_receipt.routing, "host", "example")
    monkeypatch.setattr(desktop_receipt.routing, "device", "laptop")

    def run(cmd, **opts):
        calls.append((cmd, opts))
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(desktop_receipt.time, "time", lambda: 101.25)
    desktop_receipt.publish(job(), pytest.fail)
    assert not calls
    monkeypatch.setattr(desktop_receipt.time, "time", lambda: 110.0)
    append, = work
    append()
    (cmd, opts), = calls
    assert "events.jsonl" in cmd[-1]
    assert json.loads(opts["input"]) == dict(hook_event_name="PlaybackComplete", device="laptop",
        line="a"*32, thread="thread:real", origin="mac", _spooled_at=101.25)


def test_local_spool_and_final_only_modes(sp, tmp_path, monkeypatch):
    monkeypatch.setattr(sp.time, "time_ns", Clock())
    monkeypatch.setitem(sp.routing.settings, "hub_serve", True)
    monkeypatch.setitem(sp.routing.settings, "summary", "off")
    monkeypatch.setattr(sp, "FORWARD_ME", "main")
    monkeypatch.delenv("HEARWIRE_FROM_RELAY", raising=False)
    long_reply = dict(last_assistant_message="Finished. " * 400, session_id="native", _reply_line="a" * 32)
    sp._speak_final(long_reply)
    sp._speak_final(dict(long_reply, _thread="mcp:thread", _reply_line="b" * 32))
    (_, native), (_, t3) = jobs(sp)
    assert native["reply_line"] != t3["reply_line"]
    assert native["session"] == "native" and t3["session"] == "mcp:thread"
    assert native["reply_stage"] == t3["reply_stage"] == "final"
    monkeypatch.setattr(desktop_receipt.routing, "settings", {"hub_serve": True})
    monkeypatch.setattr(desktop_receipt.routing, "directory", str(tmp_path))
    monkeypatch.setattr(desktop_receipt.threading, "Thread", lambda target, **_: SimpleNamespace(start=target))
    desktop_receipt.publish(native, pytest.fail)
    event = json.loads((tmp_path / "events.jsonl").read_bytes())
    assert (event["origin"], event["thread"], event["line"]) == ("main", "native", native["reply_line"])


def test_remote_hub_can_offer_locally_spoken_line_without_persisting_text(sp, monkeypatch):
    import desktop_policy
    monkeypatch.setattr(sp, "FORWARD_HOST", "example")
    monkeypatch.setattr(sp, "FORWARD_ME", "desk")
    monkeypatch.delenv("HEARWIRE_FROM_RELAY", raising=False)
    forwarded = []

    def mock_forward(argv, *, input, **options):
        assert desktop_policy.progress_obsolete(sp.SPOOL, progress)
        forwarded.extend(json.loads(row) for row in input.splitlines())
        return SimpleNamespace(returncode=0, stdout=":local-offer")

    monkeypatch.setattr(sp.subprocess, "run", mock_forward)
    event = dict(hook_event_name="Stop", session_id="native", last_assistant_message="Only spoken here.")
    now = time.time()
    progress = dict(_origin="desk", _thread="native", _progress_key="e"*32, _progress_turn_at=now-6, _progress_until=now+6)
    with desktop_policy.progress_connection(sp.SPOOL) as stamp:
        stamp(progress)
        assert not desktop_policy.progress_obsolete(sp.SPOOL, progress)
        assert sp.forward_if_owned_elsewhere(event, source="codex") is False
    session, remote_event, offer = forwarded
    assert session["agent"] == "codex" and "last" not in session
    assert offer == dict(hook_event_name="PlaybackOffer", _origin="desk", _thread="native",
                         _reply_line=event["_reply_line"], _spooled_at=remote_event["_spooled_at"])
    sp._speak_final(event, "codex")
    (_, spoken), = jobs(sp)
    assert spoken["reply_line"] == offer["_reply_line"]


@pytest.mark.parametrize("event_kind", ["Notification", "PermissionRequest", "say"])
@pytest.mark.parametrize("restricted", [False, True])
def test_non_reply_offer_key_reaches_the_desktop_job(sp, tmp_path, monkeypatch, event_kind, restricted):
    import hub_store
    import relay_broker
    import relay_writes

    monkeypatch.setattr(sp, "FORWARD_HOST", "example")
    monkeypatch.setattr(sp, "FORWARD_ME", "desk")
    monkeypatch.setitem(sp.routing.settings, "hub_locked_down", restricted)
    monkeypatch.setattr("desktop_control.supports_playback_id", lambda *args: True)
    monkeypatch.delenv("HEARWIRE_FROM_RELAY", raising=False)
    hub_root = tmp_path / "hub"
    hub_store.initialize(hub_root)
    (hub_root / "speaker").write_text("desk", encoding="utf8")
    (hub_root / "wake-monitor").touch()
    offered = []

    def legacy_forward(argv, *, input, **options):
        offered.append(json.loads(input.splitlines()[-1]))
        return SimpleNamespace(returncode=0, stdout=":local-offer")

    def restricted_forward(argv, verb, body, **options):
        assert verb == ("forward-bound" if event_kind == "say" else "forward")
        operation = relay_broker.COMMANDS[desktop_receipt.relay_client.command(verb)]
        result = relay_writes.dispatch(hub_root, "desk", operation, body)
        offered[:] = [json.loads(line) for line in (hub_root / "events.jsonl").read_text(encoding="utf8").splitlines()]
        return result

    monkeypatch.setattr(sp.subprocess, "run", legacy_forward)
    monkeypatch.setattr(desktop_receipt.relay_client, "request", restricted_forward)
    event = (dict(version=1, text="All done.") if event_kind == "say" else
             dict(hook_event_name=event_kind, notification_type="permission_prompt"))
    if event_kind == "say":
        import hearwire

        monkeypatch.setattr(hearwire, "speak", sp)
        monkeypatch.setattr(sp, "defer", lambda *_: False)
        hearwire.deliver(event)
    else:
        assert not sp.forward_if_owned_elsewhere(event)
        sp.on_notification(event)
    offer, = offered
    (_, spoken), = jobs(sp)
    assert offer["hook_event_name"] == "PlaybackOffer" and "_reply_line" not in offer
    assert offer["_origin"] == "desk"
    assert spoken["playback_id"] == offer["_playback_id"]


def test_tracked_cue_is_reported_only_after_the_normal_drain(desktop, monkeypatch, tmp_path):
    import wake_remote

    _, player, reply_receipts = desktop
    monkeypatch.setattr(desktop_receipt, "DRAINED", desktop_receipt.deque(maxlen=64))
    line = "a" * 32
    wake_remote.playback(tmp_path, "desk", line, seconds=30)
    (tmp_path / "wake-monitor").touch()
    player.speak({"kind": "notify", "text": "Permission is needed.", "playback_id": line})
    assert player.stream is not None and player.sd.n_writes > 0
    assert not desktop_receipt.DRAINED
    assert player._close()
    now = desktop_receipt.time.time()
    sample = json.loads(desktop_receipt.heartbeat(now))
    assert line in sample["done"]
    wake_remote.desktop_sample(tmp_path, "desk", dict(op="playback", speaking=False, **sample), local=True)
    assert 0 < wake_remote.playback_deadline(tmp_path) - now <= wake_remote.PLAYBACK_TAIL_S + .1
    assert not reply_receipts


@pytest.mark.parametrize("hub", ["off", "unreachable", "slow", "error"])
def test_permission_cue_writes_same_audio_independent_of_hub(desktop, monkeypatch, hub):
    import desktop_policy

    module, baseline, _ = desktop
    same = {"kind": "notify", "text": "Permission is needed.", "playback_id": "a" * 32}
    baseline.speak(dict(same))
    baseline._close()
    player = make_speaker(module, config={"switch_cue": False, "switch_name": False})
    called, release, done = threading.Event(), threading.Event(), threading.Event()
    errors = []

    def playback():
        called.set()
        if hub == "slow":
            release.wait(4)
        elif hub == "unreachable":
            raise subprocess.TimeoutExpired("fake hub", 6)
        elif hub == "error":
            raise ValueError("fake hub refused")

    def trace():
        yield "hearwire-relay-beat"
        if hub != "off":
            yield "hearwire-wake-tick"
        done.set()

    desktop_policy.report_ticks(trace(), [], ".spool", "desk", errors.append, playback=playback)
    try:
        if hub != "off":
            assert called.wait(2)
        player.speak(dict(same))
        player._close()
        if hub == "slow":
            assert not done.is_set()
        assert [a.tobytes() for a in player.sd.writes] == [a.tobytes() for a in baseline.sd.writes]
    finally:
        release.set()
    assert done.wait(2)
    assert called.is_set() is (hub != "off")


def test_missing_and_stale_heartbeat_fail_closed_through_long_playback(tmp_path, monkeypatch):
    import hub
    import hub_store
    import wake_remote

    service = hub.Hub(tmp_path, render_phone=False)
    with hub_store.locked(tmp_path):
        hub_store.register(tmp_path, "desk", "Desk", "windows", "laptop", "ssh")
    (tmp_path / "speaker").write_text("desk", encoding="utf8")
    now = [wake_remote.time.time()]
    monkeypatch.setattr(wake_remote.time, "time", lambda: now[0])
    line = "a" * 32
    (tmp_path / wake_remote.MONITOR_FILE).touch()
    service.accept(dict(hook_event_name="PlaybackOffer", _origin="desk", _playback_id=line,
                        _playback_chars=20, _spooled_at=now[0]))

    def monitor():
        marker = tmp_path / "wake-monitor"
        marker.touch()
        os.utime(marker, (now[0], now[0]))

    def report(speaking):
        monitor()
        wake_remote.ssh_dispatch(tmp_path, "desk", dict(op="playback", at=now[0], speaking=speaking, done={}))

    def speaking():
        return wake_remote.playback_status(tmp_path, {"op": "state"})["speaking"]

    now[0] += 130  # A line at the back of the queue starts after its offer expired.
    monitor()
    assert speaking()  # Missing heartbeat.
    for _ in range(35):
        report(True)
        now[0] += 5
        assert speaking()
    now[0] += 20
    monitor()
    assert speaking()  # A failed renewal cannot turn a stale active heartbeat into silence.
    report(False)
    now[0] += 7.5
    assert speaking()
    now[0] += 1
    assert not speaking()
    now[0] += 5
    assert speaking()  # Stale quiet is unknown too.


def test_catalog_refresh_turns_monitoring_on_and_off(tmp_path):
    import hub
    import hub_store
    import wake_remote

    hub_store.initialize(tmp_path)
    with hub_store.locked(tmp_path):
        hub_store.register(tmp_path, "desk", "Desk", "windows", "laptop", "ssh")
    target = tmp_path / "catalogs" / "desk.json"
    target.parent.mkdir(exist_ok=True)
    for enabled in (False, True, False):
        hub_store.write(target, json.dumps(dict(wake_word=enabled)))
        os.utime(target.parent)
        wake_remote.refresh_monitor(tmp_path, None)
        assert wake_remote.monitoring(tmp_path) is enabled
    service = hub.Hub(tmp_path, render_phone=False)
    service.wake_playback("desk", "a" * 32)
    assert not (tmp_path / "wake-playback").exists()


def test_queued_playback_is_reported_before_audio_starts(tmp_path):
    import wake_remote

    now = wake_remote.time.time()
    (tmp_path / "heartbeat").write_text(desktop_receipt.heartbeat(now), encoding="utf8")
    spool = tmp_path / "spool"
    spool.mkdir()
    assert wake_remote.local_sample(tmp_path, True, now)["speaking"] is False
    (spool / "1-pending.json").write_text("{}", encoding="utf8")
    assert wake_remote.local_sample(tmp_path, True, now)["speaking"] is True


@pytest.mark.parametrize("restricted", [False, True])
@pytest.mark.parametrize("new_hub", [False, True])
@pytest.mark.parametrize("new_client", [False, True])
def test_forward_playback_id_version_matrix(sp, monkeypatch, restricted, new_hub, new_client):
    import relay_writes

    monkeypatch.setattr(sp, "FORWARD_HOST", "mock.hub")
    monkeypatch.setattr(sp, "FORWARD_ME", "desk")
    monkeypatch.setitem(sp.routing.settings, "hub_locked_down", restricted)
    monkeypatch.setattr("desktop_control.supports_playback_id", lambda *args: new_hub and new_client)
    calls = []

    def run(argv, *, input, **kwargs):
        if restricted:
            body = json.loads(input)
            assert relay_writes.forward(body)
            event = body["event"]
            stdout = b'{"ok":true,"handled":true}'
            stderr = b""
        else:
            event = json.loads(input.splitlines()[1])
            stdout, stderr = "other-speaker", ""
        calls.append(event)
        if not new_hub:
            assert "_playback_id" not in event
        return subprocess.CompletedProcess(argv, 0, stdout, stderr)

    monkeypatch.setattr(sp.subprocess, "run", run)
    assert sp.forward_if_owned_elsewhere(dict(version=1, text="All checks passed."))
    event, = calls
    assert ("_playback_id" in event) is (new_hub and new_client)


@pytest.mark.parametrize("restricted", [False, True])
@pytest.mark.parametrize("retry_accepted", [False, True])
def test_invalid_optional_field_retries_once_then_preserves_speech(sp, monkeypatch, restricted, retry_accepted):
    monkeypatch.setattr(sp, "FORWARD_HOST", "mock.hub")
    monkeypatch.setattr(sp, "FORWARD_ME", "desk")
    monkeypatch.setitem(sp.routing.settings, "hub_locked_down", restricted)
    monkeypatch.setattr("desktop_control.supports_playback_id", lambda *args: True)
    calls = []

    def run(argv, *, input, **kwargs):
        event = json.loads(input)["event"] if restricted else json.loads(input.splitlines()[1])
        calls.append(event)
        if len(calls) == 2 and retry_accepted:
            stdout = b'{"ok":true,"handled":true}' if restricted else "other-speaker"
            return subprocess.CompletedProcess(argv, 0, stdout, "")
        if restricted:
            return subprocess.CompletedProcess(argv, 1, b"", b'{"ok":false,"error":"invalid relay body"}')
        return subprocess.CompletedProcess(argv, 1, ":invalid", "")

    monkeypatch.setattr(sp.subprocess, "run", run)
    # A schema refusal establishes non-admission, but does not grant this sender playback.
    assert sp.forward_if_owned_elsewhere(dict(version=1, text="All checks passed.")) is True
    first, second = calls
    assert "_playback_id" in first
    assert {key: value for key, value in first.items() if key != "_playback_id"} == second


def test_selected_recent_and_outstanding_devices_each_require_a_report(tmp_path):
    import hub_store
    import wake_remote

    hub_store.initialize(tmp_path)
    for device in ("old", "desk"):
        hub_store.register(tmp_path, device, device, "windows", "desktop", "ssh")
    now = wake_remote.time.time()
    (tmp_path / wake_remote.MONITOR_FILE).touch()
    for device in ("old", "desk"):
        os.utime(tmp_path / "seen" / device, (now - 100, now - 100))

    def reason():
        return wake_remote.playback_status(tmp_path, {"op": "state"})["reason"]

    assert reason() == "Waiting for a playback report from old"
    (tmp_path / "speaker").write_text("unassigned", encoding="utf8")
    (tmp_path / "seen" / "desk").touch()
    assert reason() == "Waiting for a playback report from desk"
    os.utime(tmp_path / "seen" / "desk", (now - 100, now - 100))
    wake_remote.playback(tmp_path, "old", "a" * 32, seconds=20)
    assert reason() == "Waiting for a playback report from old"


@pytest.mark.parametrize("permission", [False, True])
@pytest.mark.parametrize("failure", [subprocess.TimeoutExpired("ssh", 2), OSError("response lost")])
def test_restricted_retry_lost_response_keeps_original_offline_rule(monkeypatch, permission, failure):
    from relay_client import InvalidForward, reserve_speech

    accepted = []
    clock = iter([100, 104])
    monkeypatch.setattr("relay_client.time", SimpleNamespace(monotonic=lambda: next(clock)))

    def request(argv, verb, body, *, timeout):
        if "_playback_id" in body["event"]:
            assert timeout == 6
            raise InvalidForward("invalid relay body")
        assert timeout == 2
        accepted.append(dict(body["event"]))
        raise failure

    config = SimpleNamespace(host="mock.hub", settings={})
    monkeypatch.setattr("relay_client.request", request)
    event = {"version": 1, "text": "All set.", "_playback_id": "a" * 32}
    assert reserve_speech(config, "desk", event, "", lambda _: None, permission=permission) is not permission
    assert accepted == [{"version": 1, "text": "All set."}]
