"""Wake layout, scope, and fixture-driven audio regression tests."""
import json
import os
from pathlib import Path
import subprocess
import time
from types import SimpleNamespace as NS

import pytest

import hub_store as store
import talkback
import wake
import wake_cli
import wake_remote
from desktop.windows.backend import LocalBackend
from test_desktop_scope import tray
from test_hub import api, legacy_hub
from test_wake import COMMAND, BEFORE, KEYWORD, Detector, Inline, Mic, Vad


def settings(*, host="", local_hub=False, restricted=False):
    return NS(device="laptop", host=host, directory=".hearwire", error="",
              settings=dict(hub_locked_down=restricted, hub_serve=local_hub))


def session(origin, thread, title):
    return dict(origin=origin, thread=thread, title=title, agent="codex", t3=True, at=time.time())


def upload(text="Tell Build to check the tests.", *, profile=None, verification="off", uncertain=False):
    return dict(op="route", text=text, profile=profile, verification=verification, uncertain=uncertain, language="en")


def send(target, result, confirmed):
    return dict(op="send", origin=target["origin"], thread=target["thread"], ticket=target["wake_ticket"],
                text=result["message"], confirmed=confirmed)


def test_standalone_uses_own_registered_agents_and_direct_local_delivery(tmp_path, monkeypatch):
    worker = wake_cli.backend_for(settings(), home=tmp_path)
    worker.root.mkdir()
    people = (session("laptop", "one", "Build"), session("hub", "two", "Other"))
    (worker.root / "sessions.jsonl").write_text("".join(json.dumps(row) + "\n" for row in people), encoding="utf8")
    assert [row["thread"] for row in worker._live()] == ["one"]
    monkeypatch.setattr(talkback, "handle", lambda record, origin: dict(status="delivered", message=record["text"]))
    with pytest.raises(ValueError, match="Confirm"):
        worker.tell({"origin": "laptop", "thread": "one"}, "Check the tests.")
    assert worker.tell({"origin": "laptop", "thread": "one"}, "Check the tests.", confirmed=True)["status"] == "delivered"
    with pytest.raises(ValueError, match="no longer live"):
        worker.tell({"origin": "hub", "thread": "two"}, "Check the tests.", confirmed=True)
    assert not (worker.root / "speaker").exists()


def test_hub_layout_uses_main_machine_from_settings(tmp_path):
    configured = settings(local_hub=True)
    configured.settings["machine"] = "hub-owner"
    worker = wake_cli.backend_for(configured, home=tmp_path)
    assert isinstance(worker, LocalBackend) and worker.device == "hub-owner"


def test_allowlisted_local_desktop_uses_hub_api_for_foreign_sessions(tmp_path, monkeypatch):
    import device_scope
    from desktop.windows.backend import BackendError, RemoteBackend

    cfg = {}
    monkeypatch.setattr(device_scope, "settings", lambda: cfg)
    monkeypatch.setattr(store, "sessions", lambda _: [session("laptop", "own", "Local"),
                                                     session("mac", "other", "Foreign")])
    monkeypatch.setattr(store, "talk", lambda *a: pytest.fail("Foreign send reached the spool"))
    calls = []
    monkeypatch.setattr(RemoteBackend, "sessions", lambda self: calls.append("list") or [{"origin": "mac"}])
    monkeypatch.setattr(RemoteBackend, "tell", lambda self, target, text, lang, *, confirmed:
                        calls.append(("send", target["origin"], confirmed)))
    target = {"origin": "mac", "thread": "other", "via": "voice"}
    worker = LocalBackend(tmp_path, "laptop", "http://127.0.0.1:3790", "test-token")
    assert [row["origin"] for row in worker.sessions()] == ["laptop"]
    with pytest.raises(BackendError, match="hub permission"):
        worker.tell(target, "Check tests.", confirmed=True)
    assert not calls
    cfg["desktop_cross_machine"] = ["laptop"]
    assert worker.sessions() == [{"origin": "mac"}]
    assert [row["origin"] for row in worker._live()] == ["laptop"]
    worker.tell(target, "Check tests.", confirmed=True)
    assert calls == ["list", ("send", "mac", True)]
    unpaired = LocalBackend(tmp_path, "laptop", None, None)
    with pytest.raises(BackendError, match="paired desktop token"):
        unpaired.tell(target, "Check tests.", confirmed=True)
    assert calls == ["list", ("send", "mac", True)]


def test_local_wake_delivery_rechecks_policy_and_enrollment(tmp_path, monkeypatch):
    from desktop.windows.backend import BackendError

    worker = LocalBackend(tmp_path, "laptop", None, None)
    target = session("laptop", "own", "Local")
    target["via"] = "voice"
    monkeypatch.setattr(worker, "_live", lambda: [target])
    policy = [False]
    monkeypatch.setattr(wake_remote, "auto_send_enabled", lambda: policy[0])
    sent = []
    monkeypatch.setattr(store, "talk", lambda root, action, payload: sent.append(json.loads(payload))
                        or {"status": "delivered"})
    draft = dict(owner_enrolled=True, verification="pass", risky=False, verdict="send", candidates=[target])
    with pytest.raises(BackendError, match="Confirm"):
        worker.tell(target, "Check tests.", wake_draft=draft)
    policy[0] = True
    with pytest.raises(BackendError, match="Confirm"):
        worker.tell(target, "Check tests.", wake_draft=dict(draft, owner_enrolled=False))
    assert not sent
    worker.tell(target, "Check tests.", wake_draft=draft)
    assert len(sent) == 1


@pytest.mark.parametrize("restricted", [False, True])
def test_ssh_handoff_is_json_on_stdin_and_never_shell_arguments(tmp_path, monkeypatch, restricted):
    import relay_client

    monkeypatch.setattr(wake_cli.shutil, "which", lambda _: "ssh")
    client = wake_cli.backend_for(settings(host="example", restricted=restricted), home=tmp_path)
    requests = []

    def fake_request(argv, verb, body, **_):
        assert argv[-1] == "example" and verb == "wake"
        requests.append(body)
        return {"ok": True, "data": {"verdict": "empty"}}

    def fake_shell(argv, input, **_):
        assert "example" in argv and argv[-1].endswith("wake_remote.py .hearwire laptop")
        assert "check the tests" not in argv[-1]
        requests.append(json.loads(input))
        return NS(returncode=0, stdout=b'{"ok":true,"data":{"verdict":"empty"}}')

    monkeypatch.setattr(relay_client, "request", fake_request)
    monkeypatch.setattr(subprocess, "run", fake_shell)
    assert client.suggest("Tell Build to check the tests.", "en", False, "off", None) == {"verdict": "empty"}
    assert requests == [upload()]


def test_restricted_broker_scopes_routes_and_confirmation(tmp_path, monkeypatch, capsys):
    import relay_broker
    from speaker_verification import SpeakerVerification

    monkeypatch.setattr(SpeakerVerification, "profile_digest", lambda self: "a" * 64)
    monkeypatch.setattr(os, "umask", lambda _: None)
    monkeypatch.setattr(store, "SEND_WAIT_S", 0)
    store.initialize(tmp_path)
    (tmp_path / "sessions.jsonl").write_text("\n".join(json.dumps(row) for row in (
        session("laptop", "one", "Build"), session("hub", "two", "Other"))) + "\n", encoding="utf8")
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "hearwire-relay-v1 wake")

    def command(body):
        import io
        import sys

        monkeypatch.setattr(sys, "stdin", NS(buffer=io.BytesIO(json.dumps(body).encode())))
        assert relay_broker.main(["--root", str(tmp_path), "--origin", "laptop"]) == 0
        return json.loads(capsys.readouterr().out)

    assert "matching private profile" in command(upload())["error"]
    draft = command(upload(profile="a"*64, verification="borderline"))["data"]
    assert {c["origin"] for c in draft["sessions"]} == {"laptop"}
    target = draft["candidates"][0]
    request = send(target, draft, False)
    assert "Confirm" in command(request)["error"]
    assert "own machine" in command(dict(request, confirmed=True, origin="hub"))["error"]
    assert command(dict(request, confirmed=True))["data"]["status"] == "queued"
    assert "expired" in command(dict(request, confirmed=True))["error"]


def test_paired_wake_scope_and_hold_on_real_hub(tray, tmp_path, monkeypatch):
    monkeypatch.setattr(tray.hub.verification, "profile_digest", lambda: "a" * 64)
    monkeypatch.setattr(store, "SEND_WAIT_S", 0)
    assert tray("POST", "/v1/wake", {"op": "prepare", "profile": None}).status == 400
    assert json.load(tray("POST", "/v1/wake", {"op": "prepare", "profile": "a"*64})) == {"ready": True}
    assert tray("POST", "/v1/wake", upload()).status == 400
    response = tray("POST", "/v1/wake", upload("Check the build.", profile="a"*64, verification="borderline"))
    assert response.status == 200
    draft = json.load(response)
    assert draft["risky"]
    own = {c["origin"] for c in draft["sessions"]}
    assert own == {"laptop"}
    target = (draft["candidates"] or draft["sessions"])[0]
    request = send(target, draft, False)
    assert tray("POST", "/v1/wake", dict(request, origin="foreign")).status == 403
    assert tray("POST", "/v1/wake", request).status == 400
    assert tray("POST", "/v1/wake", dict(request, confirmed=True, text="Change this message.")).status == 400
    assert tray.hub.borderline_hold("laptop")
    assert tray("POST", "/v1/wake", dict(request, confirmed=True)).status == 200
    assert tray("POST", "/v1/wake", dict(request, confirmed=True)).status == 400
    assert not list(tmp_path.rglob("*.wav"))


def test_missing_remote_profile_never_uploads_transcript_and_stop_stays_local(tmp_path):
    sent = []

    def refusing(profile):
        sent.append(("profile_check", profile))
        raise ValueError("Matching profile required")

    backend = NS(remote_wake=True, check_profile=refusing,
                 suggest=lambda *args: pytest.fail("Unverified text left the desktop"))
    verifier = NS(status=lambda: {"enrolled": False}, profile_digest=lambda: None)
    text = "Check the tests."
    decoder = NS(transcribe_for_review=lambda *args: (text, "en", True))
    processor = wake_cli.Processor(tmp_path, backend, wake.Options(), verifier=verifier, decoder=decoder)
    clip = wake.Utterance(KEYWORD, [COMMAND])
    wake.save_grant(tmp_path, True)
    token = wake.grant(tmp_path)
    with pytest.raises(ValueError, match="Matching profile"):
        processor.process(token, clip, lambda: True)
    assert sent == [("profile_check", None)]
    text = "Stop listening."
    assert processor.process(token, clip, lambda: True) == {}
    assert sent == [("profile_check", None)] and not wake.grant(tmp_path)


@pytest.mark.parametrize(("profile", "verification", "policy", "automatic"), [
    (None, "off", True, False), ("a" * 64, "pass", False, False),
    ("a" * 64, "borderline", True, False), ("a" * 64, "pass", True, True),
])
def test_hub_wake_auto_send_requires_all_gates(tmp_path, profile, verification, policy, automatic):
    draft = wake_remote.route(tmp_path, "laptop", upload(profile=profile, verification=verification),
                              [session("laptop", "one", "Build")], profile, auto_send=policy)
    assert draft["wake_auto_send"] is automatic
    request = send(draft["candidates"][0], draft, False)
    if automatic:
        with pytest.raises(ValueError, match="Confirm"):
            wake_remote.claim(tmp_path, "laptop", request, profile, auto_send=False)
        wake_remote.claim(tmp_path, "laptop", request, profile, auto_send=True)
    else:
        with pytest.raises(ValueError, match="Confirm"):
            wake_remote.claim(tmp_path, "laptop", request, profile, auto_send=policy)


def test_wake_auto_send_requires_unflagged_single_route():
    draft = dict(owner_enrolled=True, verification="pass", risky=False, verdict="send", candidates=[{}])
    assert wake_remote.can_auto_send(draft, auto_send_voice=True)
    assert not wake_remote.can_auto_send(dict(draft, risky=True), auto_send_voice=True)
    assert not wake_remote.can_auto_send(dict(draft, candidates=[{}, {}]), auto_send_voice=True)


def test_wake_review_requires_owner_even_when_the_hub_opts_in():
    from desktop.windows.talk import Talk

    sent, echoes = [], []
    backend = NS(tell=lambda *args, **kwargs: sent.append(kwargs["confirmed"]) or {})
    now = [100.0]
    ui = Talk(backend, device="laptop", speaker_status=lambda: (True, False),
              notice=lambda _: None, echo=lambda result, automatic=False: echoes.append((result, automatic)),
              recording=pytest.fail, clock=lambda: now[0], executor=Inline())
    target = dict(origin="laptop", thread="own", label="Local", route="t3")
    draft = dict(verdict="send", candidates=[target], message="Check tests.", risky=False,
                 verification="off", owner_enrolled=False, auto_send_voice=True, wake_auto_send=True)
    ui.tick(False)
    ui.offer_wake(lambda allowed: draft, lambda: True)
    ui.tick(False)
    assert echoes[-1] == (draft, False)
    now[0] += 3
    ui.tick(False)
    ui.send(confirmed=False)
    assert not sent
    ui.send()
    assert sent == [True]


def test_paired_wake_uses_the_same_hub_policy_for_route_claim_and_tell(tray, monkeypatch):
    monkeypatch.setattr(tray.hub.verification, "profile_digest", lambda: "a" * 64)
    monkeypatch.setattr(store, "SEND_WAIT_S", 0)
    monkeypatch.setattr(wake_remote, "auto_send_enabled", lambda: True)
    body = upload("Tell budget-app to summarize the current build status.", profile="a" * 64, verification="pass")
    draft = json.load(tray("POST", "/v1/wake", body))
    assert draft["wake_auto_send"] is False
    tray.hub.auto_send_voice = True
    draft = json.load(tray("POST", "/v1/wake", body))
    assert draft["wake_auto_send"] is True, draft
    request = send(draft["candidates"][0], draft, False)
    tray.hub.auto_send_voice = False
    assert tray("POST", "/v1/wake", request).status == 400
    tray.hub.auto_send_voice = True
    assert tray("POST", "/v1/wake", request).status == 200


def test_bella_replay_from_another_device_cannot_send(tray, tmp_path):
    (tmp_path / wake_remote.MONITOR_FILE).touch()
    tray.hub.emit("line", dict(id="a" * 32, device="phone", text="Hey Bella, check the tests.",
                              audio="/v1/audio/" + "a"*32 + ".m4a"))
    state = json.load(tray("POST", "/v1/wake", {"op": "state"}))
    assert state["muted"] is False and state["speaking"] is True
    assert (tmp_path / "wake-playback" / "phone.json").exists()
    assert tray("POST", "/v1/wake", upload()).status == 400
    assert not (tmp_path / "inbox.jsonl").exists()


def test_playback_receipt_keeps_tail_and_does_not_clear_other_offers(tmp_path, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(wake_remote, "time", NS(time=lambda: now[0]))
    wake_remote.playback(tmp_path, "laptop", "one")
    wake_remote.playback(tmp_path, "laptop", "two")
    wake_remote.playback(tmp_path, "laptop", "two", complete=True)
    now[0] += wake_remote.PLAYBACK_POLL_S
    assert wake_remote.hub_speaking(tmp_path)
    wake_remote.playback(tmp_path, "laptop", "one", complete=True)
    now[0] += wake_remote.PLAYBACK_TAIL_S - 0.1
    assert wake_remote.hub_speaking(tmp_path)
    now[0] += 0.2
    assert not wake_remote.hub_speaking(tmp_path)


def test_remote_playback_unknown_and_inflight_silence_after_offer_fail_closed(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(wake_cli, "time", NS(monotonic=lambda: now[0]))
    quiet = {"speaking": False, "muted": False, "fresh_for": 5}
    replies = iter([quiet, {}, quiet])
    backend = NS(remote_wake=True, playback_status=lambda: next(replies))
    watcher = wake_cli.PlaybackWatch(backend, Inline())
    assert not watcher.quiet("laptop")
    assert watcher.quiet("laptop")
    now[0] += 2
    watcher.quiet("laptop")
    assert not watcher.quiet("laptop")
    now[0] += 2
    watcher.quiet("laptop")
    now[0] += 0.1
    watcher.note_playback()
    assert not watcher.quiet("laptop")


def test_remote_quiet_cache_cannot_outlive_hub_observation(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(wake_cli, "time", NS(monotonic=lambda: now[0]))
    backend = NS(remote_wake=True, playback_status=lambda: dict(speaking=False, muted=False, fresh_for=.5))
    watcher = wake_cli.PlaybackWatch(backend, Inline())
    assert not watcher.quiet("laptop")
    assert watcher.quiet("laptop")
    now[0] += .6
    assert not watcher.quiet("laptop")


def test_wake_status_and_doctor_show_playback_wait_without_network(tmp_path, monkeypatch):
    import diagnostics

    wake.save_grant(tmp_path, True)
    monitor = wake.Monitor(tmp_path, wake.Options(), Inline(), print)
    monitor.token = wake.grant(tmp_path)
    reason = "Waiting for a playback report from desk"
    monitor.report_pause(reason)
    monkeypatch.setattr(wake_cli, "profile_root", lambda: tmp_path)
    monkeypatch.setattr(wake_cli, "tray_configuration", lambda: (False, None))
    assert reason in wake_cli.status(tmp_path)["detail"]
    assert reason in diagnostics.wake_report(tmp_path)["detail"]


def test_local_borderline_hold_survives_a_new_wake_processor(tmp_path, monkeypatch):
    store.initialize(tmp_path)
    backend = LocalBackend(tmp_path, "laptop", None, None)
    monkeypatch.setattr(backend, "_live", lambda: [session("laptop", "own", "Build")])
    monkeypatch.setattr(wake_remote, "auto_send_enabled", lambda: True)
    decoder = NS(transcribe_for_review=lambda *args: ("Tell Build to summarize the current build status.", "en", False))
    clip = wake.Utterance(KEYWORD, [COMMAND])
    for verdict in ("borderline", "pass"):
        verifier = NS(status=lambda: {"enrolled": True}, verify_pcm=lambda _: verdict)
        processor = wake_cli.Processor(tmp_path, backend, wake.Options(), verifier=verifier, decoder=decoder)
        result = processor.process("synthetic", clip, lambda: True)
        assert result["verification"] == verdict and result["risky"] and not result["wake_auto_send"]
        assert wake_remote.hold_active(tmp_path, "laptop")


def test_private_consent_is_checked_at_each_read(tmp_path):
    wake.save_grant(tmp_path, True)
    folder = wake.directory(tmp_path)
    assert wake.grant(tmp_path)
    wake.private_consent_write(folder / "consent.key", "0" * 32)
    assert wake.grant(tmp_path) is None
    assert "consent could not be verified" in wake.status(tmp_path, tmp_path)["detail"]
    wake.save_grant(tmp_path, True)
    path = folder / "consent.json"
    raw = path.read_bytes()
    path.unlink()
    path.write_bytes(raw)
    if os.name != "nt":
        path.chmod(0o644)
    assert wake.grant(tmp_path) is None


@pytest.mark.parametrize(("platform", "api_name"), [("win32", "Windows WASAPI"), ("darwin", "Core Audio"),
                                                    ("linux", "PipeWire"), ("linux", "PulseAudio")])
def test_platform_default_prefers_system_capture_api(platform, api_name):
    devices = [dict(hostapi=0, name="MME default", max_input_channels=1),
               dict(hostapi=1, name="System microphone", max_input_channels=1),
               dict(hostapi=1, name="Headset", max_input_channels=2)]
    audio = NS(query_hostapis=lambda: [dict(name="Other", default_input_device=0),
                                     dict(name=api_name, default_input_device=1)],
               query_devices=lambda i=None: devices if i is None else devices[i],
               WasapiSettings=lambda **kw: kw)
    index, info, extra = wake.select_input(audio, None, platform)
    assert (index, info, extra) == (1, devices[1], {"exclusive": False} if platform == "win32" else None)
    assert wake.select_input(audio, "Headset", platform)[0] == 2
    devices[1]["max_input_channels"] = 0
    with pytest.raises(ValueError, match="System microphone"):
        wake.select_input(audio, None, platform)


def test_one_breath_keeps_only_post_keyword_speech_and_cues_after_mic_closes(tmp_path, monkeypatch):
    class Aligned(Detector):
        def after_keyword(self, history, keyword):
            assert list(history) == [BEFORE, KEYWORD]
            return [COMMAND]

    now = 0.0
    mic = Mic()
    cues = []
    monkeypatch.setattr(wake, "Spotter", lambda *args: Aligned())
    wake.save_grant(tmp_path, True)

    def capture(detector, options):
        return wake.Capture(detector, options, vad=Vad, cue=lambda: cues.append(mic.closed), clock=lambda: now)

    monitor = wake.Monitor(tmp_path, wake.Options(), Inline(), pytest.fail,
                           microphone=lambda _: mic, capture=capture)
    monitor.tick(lambda: True)
    now = 0.5
    mic.frames = [BEFORE, KEYWORD, COMMAND]
    assert monitor.tick(lambda: True) is None and not cues
    assert monitor.tick(lambda: True) is None
    mic.frames = [COMMAND]
    token, clip = monitor.tick(lambda: True)
    assert token == wake.grant(tmp_path) and clip.continuous
    assert clip.frames == [COMMAND] * 3 and cues == [True]
