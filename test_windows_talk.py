"""Windows voice lifecycles with a deterministic clock, fake mic and fake hub."""
from concurrent.futures import Future
from datetime import datetime, timezone
import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from desktop.windows.app import health_color, speaker_status
from desktop.windows.capture import FRAME_BYTES
from desktop.windows.talk import Talk
from desktop_control import RELAY_BEAT, relay_presence

from suite_support import WAIT_TIMEOUT


def test_mic_well_forwards_talk_and_stop_to_the_same_button(tk_root):
    from tkinter import Canvas
    from desktop.windows.app import App
    from desktop.windows.panel import talk_control
    from desktop.windows.theme import LIGHT, Theme

    styles = Theme(tk_root, read=lambda: ("light", LIGHT))
    app = App.__new__(App)
    app.tray = SimpleNamespace(passive=False, root=SimpleNamespace(theme=styles), controller=app)
    app.press_talk, app.release_talk = Mock(), Mock()
    model = dict(mic=False, opening=False, transcribing=False, talk=True, connected=True,
                 connection="Connected", target="To Codex · Audio", capture_label="To Codex · Audio",
                 talk_key=None, elapsed=0)
    try:
        tk_root.geometry("400x140")
        tk_root.deiconify()
        talk, paint, _ = talk_control(app.tray, tk_root, model)
        tk_root.update()
        mic = next(child for child in talk.winfo_children() if isinstance(child, Canvas))
        assert mic.winfo_viewable() and not bool(int(mic.cget("takefocus")))
        for recording in (False, True):
            paint(dict(model, mic=recording))
            assert talk.cget("text").startswith("Stop and review" if recording else "Tap to talk")
            mic.event_generate("<ButtonPress-1>", x=8, y=8)
            app.press_talk.assert_called_once_with(talk, kind="pointer", event_tick=0)
            assert talk.instate(["pressed"])
            mic.event_generate("<ButtonRelease-1>", x=8, y=8)
            app.release_talk.assert_called_once_with(talk, kind="pointer", event_tick=0)
            assert talk.instate(["!pressed"])
            app.press_talk.reset_mock()
            app.release_talk.reset_mock()
        paint(dict(model, talk=False))
        mic.event_generate("<ButtonPress-1>", x=8, y=8)
        app.press_talk.assert_not_called()
    finally:
        styles.close()


class Inline:
    def submit(self, fn, *args, **kwargs):
        result = Future()
        try:
            result.set_result(fn(*args, **kwargs))
        except Exception as exc:
            result.set_exception(exc)
        return result

    def shutdown(self, wait=False):
        pass


class FakeDesk:
    def __init__(self, *, consent=False, risky=False, verification="pass"):
        self.time, self.log = 0, []
        self.alive, self.busy = True, False
        self.current_echo = None
        self.target = dict(origin="pc", thread="thread", label="Work", route="t3", via="voice",
                           name="Work", machine="Desk", agent="Codex", ago=0, online=True, readable=True, last=None)
        self.result = dict(verdict="send", address="Work", candidates=[self.target], message="Check tests", risky=risky,
                           transcript="Work, check tests", echo="To Work: check tests", sessions=[],
                           verification=verification, auto_send_voice=True)
        self.talk = Talk(self, device="pc", speaker_status=lambda: (self.alive, self.busy),
                         notice=lambda text: self.log.append(("notice", text)),
                         echo=self.echo, recording=lambda active: self.log.append(("icon", active)),
                         consent=consent, clock=lambda: self.time, wall=lambda: 1000 + self.time,
                         mic=self.mic, vad=self.vad, beep=lambda on: self.log.append(("cue", on)),
                         executor=Inline())

    def listening(self, on):
        self.log.append(("hold", on))

    def claim(self, key):
        self.log.append(("claim", key))
        return dict(self.target, upload_within_s=60)

    def utterance(self, wav, reply_to=None, window_id=None):
        assert wav[:4] == b"RIFF"
        self.log.append(("utterance", reply_to, window_id))
        return self.result

    def tell(self, target, message, language=None, *, confirmed=False):
        self.confirmed = confirmed
        self.log.append(("tell", target, message))
        return {"status": "delivered", "id": "delivery-1", "target": "Work"}

    def echo(self, result, automatic=False):
        self.current_echo = result, automatic

    def mic(self):
        self.log.append(("open",))
        return self

    def drain(self):
        return [bytes(FRAME_BYTES)]

    def close(self):
        self.log.append(("close",))

    def vad(self):
        class Vad:
            started = finished = False
            frames = []

            def suppress_cue(self, buffered_frames):
                pass

            def feed(self, frame):
                self.finished = self.started
                self.started = True
                self.frames.append(frame)
        return Vad()

    def tick(self, when, held=False):
        self.time = when
        self.talk.tick(held)

    def window(self, seconds=6):
        self.talk.event("state", dict(speaker="pc", you="pc", muted=False, reply_window={"enabled": True}))
        self.talk.event("window", dict(device="pc", origin="pc", thread="thread", id="window",
                                       expires_at=datetime.fromtimestamp(1000 + self.time + seconds,
                                                                         timezone.utc).isoformat()))


def test_a1_17_risky_manual_single_recipient_requires_a_choice(monkeypatch):
    desk = FakeDesk(risky=True)
    desk.result["auto_send_voice"] = False
    app = hybrid_app(desk, monkeypatch)
    app.root.hotkeys = {}
    app.shortcut_voice = False
    app.dismiss, app.dialog = Mock(), Mock()
    review = app.dialog.return_value
    buttons = {"Send": Mock(), "Cancel": Mock()}
    review.actions.return_value = buttons
    chooser = review.combobox.return_value
    chooser.current.return_value = -1
    desk.talk.draft = (desk.result, None, 30, None)
    app.echo(desk.result)
    app.root.theme.control_state.assert_called_once_with(buttons["Send"], "disabled")
    assert review.boxed.call_args.args[0] == "Review this message carefully before sending."
    send = review.actions.call_args.args[1][1]
    send()
    assert not any(row[0] == "tell" for row in desk.log)
    chooser.current.return_value = 0
    chooser.bind.call_args.args[1](None)
    app.root.theme.control_state.assert_called_with(buttons["Send"], "normal")
    send()
    assert [row[0] for row in desk.log] == ["tell"]


def test_single_recipient_review_shows_machine_and_end_of_long_thread_id(monkeypatch):
    desk = FakeDesk()
    app = hybrid_app(desk, monkeypatch)
    app.root.hotkeys = {}
    app.dismiss, app.dialog = Mock(), Mock()
    review = app.dialog.return_value
    review.actions.return_value = {"Cancel": Mock(), "Send": Mock()}
    target = dict(desk.target, name="Deployment", machine="Desk PC", thread="x" * 192 + "final-09")
    app.echo(dict(desk.result, candidates=[target]))
    call = review.text.call_args_list[1]
    assert call.args[0].endswith(" · Desk PC · …xxxxfinal-09")
    assert review.text.return_value.accessible_name.endswith(target["thread"])


def hybrid_app(desk, monkeypatch):
    from desktop.windows import app as module

    app = module.App.__new__(module.App)
    app.windows = {}
    app.talk = desk.talk
    app.backend, app.reachable, app.suspended = Mock(push_enabled=True), True, False
    app.tray, app.root = Mock(), Mock()
    app.start_manual_capture = Mock(return_value=True)
    app.schedule_tick = Mock()
    app.spoken_target = desk.target
    app.talk_press, app.talk_started = None, 0
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: desk.time))
    return app


@pytest.mark.parametrize("source", ["pointer", "keyboard", "hotkey"])
def test_hybrid_ignores_early_second_gesture_and_stops_after_debounce(monkeypatch, source):
    desk = FakeDesk()
    tray = hybrid_app(desk, monkeypatch)
    desk.result["auto_send_voice"] = False
    tray.press_talk(source)
    desk.time = .10
    tray.release_talk(source)
    desk.time = .299
    tray.press_talk(source)
    desk.time = .8
    tray.press_talk(source)  # held key repetition
    tray.release_talk(source)
    assert desk.talk.capture is not None and not desk.talk.draft
    tray.press_talk(source)
    assert desk.talk.capture is None and desk.talk.draft is not None
    assert [row for row in desk.log if row[0] == "utterance"] == [("utterance", None, None)]
    assert not any(row[0] == "tell" for row in desk.log)


@pytest.mark.parametrize(("duration", "stops"), [(.399, False), (.45, False), (.549, False), (.550, True)])
def test_hybrid_hold_releases_at_boundary(monkeypatch, duration, stops):
    desk = FakeDesk()
    tray = hybrid_app(desk, monkeypatch)
    tray.press_talk("pointer")
    desk.time = duration
    tray.release_talk("pointer")
    assert (desk.talk.capture is None) is stops
    assert (desk.talk.draft is not None) is stops


@pytest.mark.parametrize(("physical_ms", "stops"), [(65, False), (400, False), (549, False), (550, True)])
def test_talk_uses_physical_press_length_when_the_microphone_opens_slowly(monkeypatch, physical_ms, stops):
    desk = FakeDesk()
    tray = hybrid_app(desk, monkeypatch)

    def slow_mic():
        desk.time += .65
        return desk.mic()

    desk.talk.mic = slow_mic
    down = 0xfffffff0  # Windows' millisecond clock can roll over between down and up.
    tray.press_talk("portrait", event_tick=down)
    tray.release_talk("portrait", event_tick=(down + physical_ms) & 0xffffffff)
    assert (desk.talk.capture is None) is stops
    assert (desk.talk.draft is not None) is stops


def test_screen_reader_invoke_is_a_tap_even_when_rendering_takes_longer(monkeypatch):
    desk = FakeDesk()
    tray = hybrid_app(desk, monkeypatch)
    tray.tray.refresh_top.side_effect = lambda: setattr(desk, "time", desk.time + .5)
    tray.invoke_talk()
    assert desk.talk.capture is not None and desk.talk.draft is None


def test_tap_ceiling_and_recipient_change_keep_existing_confirmed_send_path():
    desk = FakeDesk()
    desk.result["candidates"] = [dict(desk.target, thread="replacement")]
    desk.talk.tap(("pc", "thread"))
    desk.tick(30)
    assert desk.talk.capture is None
    result, automatic = desk.current_echo
    assert result["recipient_changed"] and not automatic
    desk.tick(33)
    assert not any(row[0] == "tell" for row in desk.log)
    desk.talk.send()
    assert not any(row[0] == "tell" for row in desk.log)
    desk.talk.send(0)
    assert desk.confirmed
    assert [entry[1]["thread"] for entry in desk.log if entry[0] == "tell"] == ["replacement"]


@pytest.mark.parametrize("address", [None, "", " ", ["Work"], "Work"])
def test_unknown_recipient_needs_spoken_address_or_explicit_review_choice(address):
    desk = FakeDesk()
    desk.result["address"] = address
    desk.talk._suggest(desk.result, None, 30, 0)
    result, automatic = desk.current_echo
    assert automatic is (address == "Work")
    if address != "Work":
        assert result["recipient_required"]
        desk.tick(3)
        assert not any(row[0] == "tell" for row in desk.log)
        desk.talk.send()
        assert not any(row[0] == "tell" for row in desk.log)
        desk.talk.send(0)
        assert desk.confirmed


def test_ambiguous_address_keeps_review_choices_even_when_one_spoke_last():
    desk = FakeDesk()
    desk.result.update(verdict="tie", candidates=[desk.target, dict(desk.target, thread="second")])
    desk.talk._suggest(desk.result, None, 30, 0, target=("pc", "thread"))
    result, automatic = desk.current_echo
    assert not automatic
    assert [row["thread"] for row in result["candidates"]] == ["thread", "second"]


def test_entering_a_modal_loop_disarms_the_countdown_but_keeps_explicit_send(monkeypatch):
    desk = FakeDesk()
    app = hybrid_app(desk, monkeypatch)
    app.windows["echo"] = review = Mock()
    desk.talk._suggest(desk.result, None, 30, 0)
    assert desk.talk.draft[3] == 2
    app.pause_auto_send()
    app.root.after_idle.call_args.args[0]()
    review.countdown_label.configure.assert_called_once()
    desk.tick(5)
    assert desk.talk.draft[3] is None and not any(item[0] == "tell" for item in desk.log)
    desk.talk.send()
    assert desk.confirmed is True


def test_review_does_not_arm_a_countdown_during_an_existing_tk_grab(monkeypatch):
    desk = FakeDesk()
    app = hybrid_app(desk, monkeypatch)
    app.dismiss, app.dialog = Mock(), Mock()
    app.dialog.return_value.actions.return_value = {"Cancel": Mock(), "Send": Mock()}
    app.root.hotkeys = {2: Mock()}
    app.root.tk_root.return_value.grab_current.return_value = object()
    assert app.echo(desk.result, automatic=True) is False
    app.root.watch_modal.assert_not_called()


def test_fresh_hold_opens_mic_and_release_only_sends_after_echo():
    d = FakeDesk()
    d.tick(0, True)
    assert not d.log
    d.tick(0.1)
    d.tick(0.2, True)
    assert d.log == [("open",), ("hold", True), ("icon", True)]
    d.tick(0.5)
    assert d.log[3:7] == [("hold", False), ("close",), ("icon", False), ("utterance", None, None)]
    assert d.current_echo == (d.result, True)
    d.tick(2.49)
    assert not any(row[0] == "tell" for row in d.log)
    d.tick(2.5)
    assert ("tell", d.target, "Check tests") in d.log
    assert d.confirmed is False
    d.tick(3)
    assert sum(row[0] == "tell" for row in d.log) == 1


@pytest.mark.parametrize("risky,verification", [(True, "pass"), (False, "borderline")])
def test_risky_or_borderline_requires_explicit_send(risky, verification):
    d = FakeDesk(risky=risky, verification=verification)
    d.tick(0)
    d.tick(0.1, True)
    d.tick(0.2)
    d.tick(10)
    assert d.current_echo == (d.result, False)
    assert not any(row[0] == "tell" for row in d.log)
    d.talk.send()
    if risky:
        assert not any(row[0] == "tell" for row in d.log)
        d.talk.send(0)
    assert ("tell", d.target, "Check tests") in d.log
    assert d.confirmed is True


def test_cancel_echo_and_missing_hold_do_not_send():
    d = FakeDesk()
    d.tick(0)
    d.tick(1, True)
    d.tick(2)
    d.talk.cancel()
    d.tick(5)
    assert not any(row[0] == "tell" for row in d.log)

    def refused(_):
        raise OSError("network error")

    d.listening = refused
    d.log.clear()
    d.tick(6, True)
    d.tick(7)
    assert ("open",) in d.log
    assert not any(row[0] == "utterance" for row in d.log)


def test_overlong_hold_closes_and_creates_one_review_without_reopening():
    d = FakeDesk()
    d.tick(0)
    d.tick(1, True)
    d.tick(32, True)
    d.tick(33, True)
    d.tick(34)
    assert d.log.count(("open",)) == 1
    assert ("close",) in d.log and ("hold", False) in d.log
    assert d.log.count(("utterance", None, None)) == 1
    assert d.current_echo[0]["incomplete"] is True
    assert not any(row[0] == "tell" for row in d.log)


def test_malformed_send_does_not_fall_back_to_unconfirmed_session():
    d = FakeDesk()
    d.result.update(candidates=[], sessions=[d.target])
    d.tick(0)
    d.tick(1, True)
    d.tick(2)
    d.tick(5)
    assert not d.current_echo[0]
    assert not any(row[0] == "tell" for row in d.log)


def test_reply_window_needs_local_consent_and_waits_for_playback():
    d = FakeDesk()
    d.tick(0)
    d.window()
    d.tick(1)
    assert d.talk.capture is None
    d.talk.consent = True
    d.window()
    d.busy = True
    d.tick(2)
    assert not d.log
    d.busy = False
    d.tick(2.1)
    d.tick(2.5)
    assert d.log == [("open",), ("cue", True), ("icon", True)]
    d.tick(2.6)
    d.tick(2.8)
    assert ("claim", "window") in d.log
    assert ("utterance", "thread", "window") in d.log
    assert ("cue", False) in d.log


@pytest.mark.parametrize("reason", ["expired", "disconnected", "muted", "speaker-changed", "relay", "playback"])
def test_reply_capture_closes_and_discards_on_interrupt(reason):
    d = FakeDesk(consent=True)
    d.tick(0)
    d.window()
    d.tick(0)
    d.tick(0.4)
    if reason == "expired":
        d.tick(6.01)
    elif reason == "disconnected":
        d.talk.event("disconnect", {})
    elif reason in {"muted", "speaker-changed"}:
        d.talk.event("state", dict(d.talk.state, muted=reason == "muted", speaker="other"))
    elif reason == "relay":
        d.alive = False
        d.tick(0.45)
    else:
        d.talk.event("line", {"device": "pc"})
    assert ("close",) in d.log
    assert ("icon", False) in d.log
    assert not any(row[0] in {"claim", "utterance", "tell"} for row in d.log)


def test_relay_heartbeat_affects_gate_and_clears_at_disconnect(tmp_path, monkeypatch):
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "heartbeat").touch()
    assert speaker_status(tmp_path, relay=True) == (False, True)
    exit_stream = threading.Event()
    got_beat = threading.Event()

    def stream():
        yield RELAY_BEAT + "\n"
        got_beat.set()
        exit_stream.wait(WAIT_TIMEOUT)

    try:
        with relay_presence(tmp_path, stream()):
            assert got_beat.wait(WAIT_TIMEOUT)
            assert speaker_status(tmp_path, relay=True)[0]
            (tmp_path / "speaking").touch()
            assert speaker_status(tmp_path, relay=True) == (True, True)
    finally:
        exit_stream.set()
    assert not (tmp_path / "relay-heartbeat").exists()


def test_health_dot_combines_hub_reachability_and_doctor():
    hooks = {"checks": [dict(id="hooks.codex", status="fail")]}
    assert health_color(False, hooks) == "red"
    assert health_color(True, hooks) == "amber"
    assert health_color(True, {"checks": [dict(id="device.online", status="ok")]}) == "green"


def test_reply_gate_respects_another_mics_playback_hold(tmp_path, monkeypatch):
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "heartbeat").touch()
    (tmp_path / "hold").write_text(json.dumps(dict(on=True, until=time.time() + 30)))
    assert speaker_status(tmp_path) == (True, True)
    assert speaker_status(tmp_path, own_hold=True) == (True, False)

@pytest.mark.parametrize("flags", [
    {"tripwire_risky": True}, {"auto_send_voice": False}, {"auto_send_voice": None},
])
def test_current_voice_policy_requires_send(flags):
    d = FakeDesk()
    d.result.update(flags)
    d.talk._suggest(d.result, None, 50, 0)
    d.tick(5)
    assert d.current_echo == (d.result, False)
    assert not any(row[0] == "tell" for row in d.log)
    d.talk.cancel()
    d.tick(10)
    assert not any(row[0] == "tell" for row in d.log)
