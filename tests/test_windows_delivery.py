"""Contracts for the Windows tray's one-shot writes."""
from concurrent.futures import Future, ThreadPoolExecutor
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
from threading import Event, Thread
from unittest.mock import Mock

import pytest

from desktop.windows.app import App
from desktop.windows.backend import RemoteBackend
from desktop.windows.capture import FRAME_BYTES
from desktop.windows.delivery import clear_old_records, direct_result, receipt_result, valid_upload
from desktop.windows.talk import Capture
from test_windows_talk import FakeDesk, hybrid_app

KEY = "0123456789abcdef0123456789abcdef"
TARGET = {"origin": "pc", "thread": "thread"}


def receipt(status, key=KEY, route="tell", **fields):
    return dict(outcome=status, route=route, **TARGET, **fields,
                keySha256=sha256(key.encode("ascii")).hexdigest())


@pytest.mark.parametrize("proof", ["missing", "wrong", "wrong-route", "wrong-origin", "wrong-thread", "request-id"])
def test_receipt_only_result_requires_key_and_identity(proof):
    good = receipt("delivered")
    assert receipt_result(good, KEY, "tell", TARGET).status == "delivered"
    if proof == "missing":
        good.pop("keySha256")
    elif proof == "wrong":
        good["keySha256"] = sha256(("f" * 32).encode()).hexdigest()
    else:
        good[{"wrong-route": "route", "wrong-origin": "origin", "wrong-thread": "thread",
              "request-id": "requestId"}[proof]] = "other"
    assert receipt_result(good, KEY, "tell", TARGET).status == "unknown"
    assert direct_result({"receipt": good, "replayed": True}, KEY, "tell", TARGET).status == "unknown"


@pytest.mark.parametrize(("http", "reply", "outcome"), [
    (200, {"status": "delivered", "detail": "Sent."}, "delivered"),
    (200, {"status": "queued", "detail": "Queued."}, "queued"),
    (202, {"status": "queued", "detail": "Waiting for the agent to call inbox"}, "queued"),
    (200, {"status": "queued", "detail": ""}, "unknown"),
    (200, {"status": "queued", "detail": "", "unanswered": True}, "unknown"),
    (200, {"status": "queued", "detail": "Waiting for the agent"}, "unknown"),
    (202, {"status": "queued", "detail": "Queued.", "unanswered": True}, "unknown"),
])
@pytest.mark.parametrize("keyed", [False, True])
def test_queue_and_unanswered_wire_shapes(http, reply, outcome, keyed):
    data = dict(reply, id="a", target="Work")
    if keyed:
        data.update(receipt=receipt(outcome), replayed=False)
    assert direct_result(RemoteBackend._delivery_response(http, data), KEY if keyed else None,
                         "tell", TARGET).status == outcome


@pytest.mark.parametrize(("status", "outcome", "code"), [
    ("ok", "settled", ""), ("unavailable", "refused", "unavailable"), ("empty", "refused", "unavailable"),
    ("disabled", "refused", "unavailable"), ("confirmation_required", "refused", "refused"),
    ("failed", "unknown", ""), ("refused", "unknown", ""), ("new_status", "unknown", ""),
])
def test_speech_command_outcomes_and_receipt_only_results(status, outcome, code):
    lookup = receipt(outcome, **({"code": code} if code else {}))
    body = dict(verdict="speech_command", command="repeat", status=status, receipt=lookup,
                transcript="repeat", message="", address="", candidates=[], sessions=[], echo=None, risky=False)
    for result in (direct_result(body, KEY, "tell", TARGET), receipt_result(lookup, KEY, "tell", TARGET)):
        assert (result.status, result.code) == (outcome, code)


@pytest.mark.parametrize("changes", [
    {"transcript": 8}, {"address": None}, {"risky": 1}, {"verification": None}, {"echo": []}, {"auto_send_voice": None},
    {"verdict": "skip"}, {"verdict": "tie", "candidates": []}, {"verdict": "card_answered", "index": 9},
    {"sessions": [{"origin": "pc", "thread": "thread"}]},
])
def test_malformed_upload_is_unconfirmed(changes):
    desk = FakeDesk()
    assert valid_upload(desk.result)
    assert direct_result(dict(desk.result, **changes), None, "utterance").status == "unknown"


def test_rejected_recording_cannot_report_a_held_answer():
    row = {"verdict": "card_answered", "card": "held", "index": 1, "transcript": "", "address": "",
           "message": "", "risky": False, "candidates": [], "sessions": [], "echo": None, "verification": "pass"}
    assert direct_result(row, None, "utterance").status == "settled"
    assert direct_result(dict(row, verification="reject"), None, "utterance").status == "unknown"
    assert direct_result(dict(row, risky=True), None, "utterance").status == "unknown"


@pytest.mark.parametrize("duration", [0, -1, False, "60", float("inf")])
def test_invalid_claim_duration_stops_before_upload(duration):
    desk = FakeDesk()
    claim = Future()
    claim.set_result(dict(TARGET, upload_within_s=duration))
    capture = Capture("reply", 20, window=dict(TARGET, id="window"), claim=claim, frames=[bytes(FRAME_BYTES)])
    desk.talk._finish(capture, 0)
    desk.tick(1)
    assert not any(row[0] == "utterance" for row in desk.log)


@pytest.mark.parametrize("route", ["tell", "utterance"])
@pytest.mark.parametrize("cancel", ["escape", "sleep", "lock", "device", "pairing", "hide"])
def test_cancel_after_preflight_before_transport(monkeypatch, tmp_path, route, cancel):
    from test_windows_tray import make_tray

    entered, proceed = Event(), Event()
    transport = Mock()

    def connect():
        entered.set()
        assert proceed.wait(3)

    transport.connect.side_effect = connect
    monkeypatch.setattr("desktop.windows.backend.http.client.HTTPSConnection", Mock(return_value=transport))
    backend = RemoteBackend("https://hub.test", "fixture")
    _, root, _ = make_tray(monkeypatch)
    root.hotkeys = {}
    app = App(root, tmp_path / "tray.json", {}, backend, "pc", "", smoke=True)
    talk, desk = app.talk, FakeDesk()
    talk.check_recipient = None
    app.start_backend = app.configure_hotkey = Mock()
    app.dismiss = Mock()
    app.tray._dismiss = app.cancel_talk
    talk.state = {"delivery_receipts": True}
    try:
        if route == "tell":
            talk.draft = desk.result, None, talk.clock() + 50, None
            talk.send()
            work = talk.delivering
        else:
            talk._finish(Capture("tap", 50, frames=[bytes(FRAME_BYTES)]), talk.clock())
            work = talk.pending[0]
        assert entered.wait(3)
        action = {"escape": app.cancel_talk, "sleep": lambda: app.power(True),
                  "lock": lambda: app.power(True, lock=True), "device": app.capture_devices_changed,
                  "pairing": lambda: app.activate({}, None, "pc"), "hide": app.tray._dismiss}[cancel]
        if cancel == "device" and route == "tell":
            action = app.cancel_talk  # A microphone event applies to recording and transcription.
        action()
        proceed.set()
        work.result(timeout=3)
        transport.request.assert_not_called()
        assert not list(tmp_path.iterdir())
    finally:
        proceed.set()
        app.quit()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows cancellation of the buffered HTTP reader")
@pytest.mark.parametrize("settled", [False, True])
def test_cancel_interrupts_a_transmitted_wav_and_only_reports_a_confirmed_answer(settled):
    entered, release = Event(), Event()
    requests = []

    class Hub(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            key = self.headers["Idempotency-Key"]
            body = self.rfile.read(int(self.headers["Content-Length"]))
            requests.append(("POST", self.path, key, body[:4]))
            entered.set()
            release.wait(6)

        def do_GET(self):
            key = self.path.rpartition("/")[2]
            requests.append(("GET", self.path, key, b""))
            reply = receipt("settled" if settled else "unknown", key, "utterance", requestId="held", index=0)
            data = json.dumps(reply).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Hub) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
        thread.start()
        desk = FakeDesk()
        talk = desk.talk
        talk.backend = RemoteBackend(f"http://127.0.0.1:{server.server_port}", "fixture")
        talk.io = ThreadPoolExecutor(max_workers=1)
        talk.state = {"delivery_receipts": True}
        try:
            talk._finish(Capture("tap", 50, frames=[bytes(FRAME_BYTES)]), talk.clock())
            future = talk.pending[0]
            assert entered.wait(3)
            talk.cancel()
            future.result(timeout=3)
            talk.io.submit(lambda: None).result(timeout=3)
            key = requests[0][2]
            assert requests == [("POST", "/v1/utterance", key, b"RIFF"),
                                ("GET", f"/v1/delivery-receipts/{key}", key, b"")]
            assert desk.log.count(("notice", "Your recording had already reached the hub: it recorded your answer.")) == int(settled)
            assert talk.pending is None and talk.draft is None
        finally:
            release.set()
            talk.io.shutdown(wait=True)
            server.shutdown()
            thread.join(3)


def test_unconfirmed_review_has_only_two_actions_and_focus_starts_at_back(monkeypatch):
    desk = FakeDesk()
    app = hybrid_app(desk, monkeypatch)
    app.root.hotkeys = {}
    app.tray.passive = False
    app.dismiss, app.dialog, app.ask = Mock(), Mock(), Mock()
    review = app.dialog.return_value
    review.actions.return_value = {"Cancel": Mock(), "Send": Mock()}
    desk.talk.draft = desk.result, None, 30, None
    app.echo(desk.result)
    app.windows["echo"] = review.window
    desk.talk.delivery_phase = "unknown"
    app.delivery_changed("unknown")
    review.header_focus.focus_set.assert_called_once()
    review.actions.return_value["Cancel"].configure.assert_called_once_with(text="Discard")
    review.actions.return_value["Send"].configure.assert_called_once_with(text="Send again…", style="Dialog.TButton")
    actions = dict(review.actions.call_args.args)
    assert set(actions) == {"Cancel", "Send"}
    actions["Send"]()
    assert "first attempt may already have arrived" in app.ask.call_args.args[2]


def test_passive_unconfirmed_wake_offers_discard_and_defers_back_focus(monkeypatch):
    desk = FakeDesk()
    app = hybrid_app(desk, monkeypatch)
    app.root.hotkeys = {}
    app.tray.passive, app.tray.pages = True, Mock()
    app.dismiss, app.dialog, app.ask = Mock(), Mock(), Mock()
    review = app.dialog.return_value
    review.actions.return_value = {"Cancel": Mock(), "Send": Mock()}
    desk.talk.draft = desk.result, None, 30, None
    desk.talk.wake_allowed = lambda: True
    app.echo(desk.result)
    app.windows["echo"] = review.window
    desk.talk.delivery_phase = "unknown"
    app.delivery_changed("unknown")
    review.window.delivery_status.configure.assert_called_once_with(
        text="Couldn't confirm this was sent. Check the agent, then say it again if needed.")
    review.actions.return_value["Send"].pack_forget.assert_called_once()
    assert review.window.preferred_focus is review.header_focus
    review.header_focus.focus_set.assert_not_called()
    app.tray.pages.schedule.assert_called_with(True)
    dict(review.actions.call_args.args)["Send"]()
    app.ask.assert_not_called()


def test_only_development_files_for_this_profile_are_cleaned(tmp_path):
    profile = tmp_path / "tray.json"
    sibling = tmp_path / ("other.json.delivery-" + "a" * 32)
    trial = tmp_path / ("tray.json.delivery-" + "a" * 32)
    for folder in (sibling, trial):
        folder.mkdir()
        for suffix in (".dpapi", ".conflict", ".unanswered"):
            (folder / ("b" * 32 + suffix)).write_text("fixture")
        (folder / "key-hash-v1").write_text("1")
    clear_old_records(profile)
    clear_old_records(profile)
    assert list(tmp_path.iterdir()) == [sibling]


def test_removed_delivery_ui_and_storage_are_absent():
    source = "\n".join(path.read_text(encoding="utf-8") for path in
                       (Path(__file__).resolve().parents[1] / "desktop" / "windows").glob("*.py"))
    for removed in ("DeliveryJournal", "Review unresolved deliveries", "Check delivery", "Delivery recovery",
                    "Retry same send", "Retry the same send", "reconcile_pending", "show_delivery_recovery",
                    "Skip is available again with the next reply", "skip_retired", "skip_hint"):
        assert removed.casefold() not in source.casefold()
