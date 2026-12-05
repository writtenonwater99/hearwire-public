"""Loopback regressions for the Built-6 acknowledgement and lifecycle findings."""
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from desktop.windows.app import App
from desktop.windows.backend import PairingRejected, RemoteBackend
from desktop.windows.capture import FRAME_BYTES
from desktop.windows.talk import Capture
from test_windows_talk import FakeDesk, Inline as TestInline
from test_windows_tray import make_tray
from test_delivery_receipts import DESK, delivery, running
from wake_remote import Client


STATE = dict(you="pc", device_form="desktop", speaker="pc", muted=False,
             delivery_receipts=True, reply_window={"enabled": True}, devices=[])
UNKNOWN = {"outcome": "unknown"}


class Inline(TestInline):
    def shutdown(self, **_):
        pass


@contextmanager
def loopback(dispatch):
    log = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def request(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            row = (self.command, self.path, self.headers.get("Idempotency-Key"), body)
            log.append(row)
            response = dispatch(*row)
            if response is None:
                return
            status, data = response
            if self.path == "/v1/events":
                media = "text/event-stream"
                payload = ("event: state\ndata: " + json.dumps(data) + "\n\n").encode()
            else:
                media = "application/json"
                payload = json.dumps(data).encode()
            try:
                self.send_response(status)
                self.send_header("Content-Type", media)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except OSError:
                pass
        do_POST = do_GET = do_PUT = request

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .01})
        thread.start()
        try:
            yield RemoteBackend(f"http://127.0.0.1:{server.server_port}", "fixture"), log
        finally:
            server.shutdown()
            thread.join(3)


def make_app(monkeypatch, tmp_path, backend):
    _, root, _ = make_tray(monkeypatch)
    root.hotkeys = {}
    root.errors = None
    root.call_soon.side_effect = lambda callback: callback()
    app = App(root, tmp_path / "tray.json", {}, backend, "pc", "", smoke=True)
    app.talk.check_recipient = None
    app.event("state", STATE)
    return app


def put_draft(app):
    app.talk.draft = FakeDesk().result, None, app.talk.clock() + 45, None


def test_production_lifecycle_never_revisits_lost_send(tmp_path, monkeypatch):
    def dispatch(method, path, _key, _body):
        if path == "/v1/events":
            return 200, STATE
        if method == "GET":
            return 200, UNKNOWN
        return None

    with loopback(dispatch) as (backend, log):
        app = make_app(monkeypatch, tmp_path, backend)
        panel = app.tray.panel = Mock()
        app.tray.ensure_panel = Mock(return_value=panel)
        app.tray.pages = SimpleNamespace(home=object(), current=SimpleNamespace(key="echo"), sheet=None, schedule=Mock())
        try:
            put_draft(app)
            app.talk.send()
            app.talk.delivering.result(2)
            app.talk.tick(False)
            first = log[0][2]
            assert app.talk.delivery_phase == "unknown"
            # Exercise actual follower and transport through EOF/reconnect. Make the
            # second disconnect stop the follower instead of waiting for a third SSE.
            class Stop(Event):
                def wait(self, delay=None):
                    if delay in (1, 2) and sum(row[1] == "/v1/events" for row in log) == 2:
                        self.set()
                    return super().wait(delay)
            app.root.invoke.side_effect = lambda callback, _source: callback()
            app.stop = Stop()
            app.follow(backend, app.stop, app.epoch)
            assert app.talk.delivery_phase == "unknown"
            app.talk.send()
            assert app.talk.delivering is None
            app.talk.send(resend=True)
            app.talk.delivering.result(2)
            app.talk.tick(False)
            second = next(key for method, _, key, _ in log[1:] if method == "POST")
            assert second != first
            assert app.talk.delivery_phase == "unknown" and app.talk.draft
            app.show_running()
            assert app.tray.popup is panel
            app.tray._dismiss()
            assert not app.talk.draft and app.tray.popup is None
            app.show_running()
            app.event("state", STATE)
            put_draft(app)
            app.talk.send()
            app.talk.delivering.result(2)
            app.talk.tick(False)
            third = log[-2][2]
            assert third not in (first, second)
            assert app.talk.delivery_phase == "unknown" and app.talk.draft
            app.power(True)
            assert not app.talk.draft
            app.power(False)
            app.event("state", STATE)
            app.talk.tick(False)
            assert [(method, path) for method, path, _, _ in log] == [
                ("POST", "/v1/tell"), ("GET", f"/v1/delivery-receipts/{first}"),
                ("GET", "/v1/events"), ("GET", "/v1/events"),
                ("POST", "/v1/tell"), ("GET", f"/v1/delivery-receipts/{second}"),
                ("POST", "/v1/tell"), ("GET", f"/v1/delivery-receipts/{third}"),
            ]
            assert not list(tmp_path.iterdir())
        finally:
            app.tray.popup = None
            app.quit()


def test_verified_401_discards_inflight_results_and_forbids_new_dispatch(tmp_path, monkeypatch):
    entered, release = Event(), Event()
    def dispatch(_method, path, _key, _body):
        if path == "/v1/skip":
            entered.set()
            release.wait(5)
            return 200, {"ok": True}
        return 401, {"error": "unauthorized"}

    with loopback(dispatch) as (backend, log):
        app = make_app(monkeypatch, tmp_path, backend)
        completed = Mock()
        try:
            with ThreadPoolExecutor() as pool:
                app.submit(pool, backend.skip, completed, completed)
                assert entered.wait(2)
                try:
                    with pytest.raises(PairingRejected):
                        backend.state()
                    assert app.stop.is_set() and app.pairing_rejected
                    for request in (backend.state, backend.skip, backend.voice_catalog):
                        with pytest.raises(PairingRejected):
                            request()
                finally:
                    release.set()
            completed.assert_not_called()
            assert [row[1] for row in log] == ["/v1/skip", "/v1/state"]
        finally:
            app.quit()


def test_401_while_another_request_connects_prevents_transmission(monkeypatch):
    from http.client import HTTPConnection

    connected, release = Event(), Event()

    class Connecting(HTTPConnection):
        def connect(self):
            super().connect()
            if not connected.is_set():
                connected.set()
                assert release.wait(3)

    monkeypatch.setattr("desktop.windows.backend.http.client.HTTPConnection", Connecting)
    with loopback(lambda *_: (401, {})) as (backend, log):
        with ThreadPoolExecutor() as pool:
            older = pool.submit(backend.skip)
            try:
                assert connected.wait(2)
                with pytest.raises(PairingRejected):
                    backend.state()
            finally:
                release.set()
            with pytest.raises(PairingRejected):
                older.result(2)
        assert [row[1] for row in log] == ["/v1/state"]


@pytest.mark.parametrize("reply", [
    {"verdict": "speech_command", "command": "repeat", "status": "ok"},
    dict(verdict="speech_command", command="repeat", status="ok", unanswered=True, transcript="repeat",
         address="", message="", risky=False, candidates=[], sessions=[], echo=None),
])
def test_tell_never_announces_a_partial_speech_command(tmp_path, monkeypatch, reply):
    def dispatch(method, _path, _key, _body):
        return (200, UNKNOWN) if method == "GET" else (200, reply)
    with loopback(dispatch) as (backend, log):
        app = make_app(monkeypatch, tmp_path, backend)
        try:
            put_draft(app)
            app.talk.send()
            app.talk.delivering.result(2)
            app.talk.tick(False)
            assert app.talk.delivery_phase == "unknown"
            assert len(log) == 2
        finally:
            app.quit()


def test_open_health_recovers_connected_status(tmp_path, monkeypatch):
    import tkinter.ttk as ttk
    from desktop.windows import panel
    monkeypatch.setattr(ttk, "Frame", Mock())
    monkeypatch.setattr(ttk, "Label", Mock())
    monkeypatch.setattr(panel, "button", Mock())
    def dispatch(_method, _path, _key, _body):
        return 200, STATE
    with loopback(dispatch) as (backend, _):
        app = make_app(monkeypatch, tmp_path, backend)
        try:
            view = Mock()
            view.actions.return_value = {"Close": Mock()}
            app.dialog = Mock(return_value=view)
            app.windows["health"] = view.window
            app.load_digest = Mock(side_effect=lambda loaded: loaded(1))
            app.show_health()
            app.event("disconnect", None)
            view.reading_surface.return_value.insert.assert_called_with("1.0", "Hub unavailable.")
            app.event("state", STATE)
            assert app.reachable
            assert any("Connected to the hub." in str(call) for call in
                       view.reading_surface.return_value.insert.call_args_list)
        finally:
            app.quit()


@pytest.mark.parametrize("successful", [True, False])
def test_read_aloud_completion_cannot_change_health_after_reconnect(tmp_path, monkeypatch, successful):
    import tkinter.ttk as ttk
    from desktop.windows import panel
    from desktop.windows.backend import BackendError

    label, feedback = Mock(), Mock()
    monkeypatch.setattr(ttk, "Frame", Mock())
    monkeypatch.setattr(ttk, "Label", Mock(side_effect=[label, feedback]))
    read_button = Mock()
    monkeypatch.setattr(panel, "button", read_button)
    with loopback(lambda *_args: (200, STATE)) as (backend, _):
        app = make_app(monkeypatch, tmp_path, backend)
        try:
            view = Mock()
            view.theme.icon.return_value = None
            view.actions.return_value = {"Close": Mock()}
            app.dialog = Mock(return_value=view)
            app.windows["health"] = view.window
            app.load_digest = Mock(side_effect=lambda loaded: loaded(1))
            app.submit = Mock()
            app.show_health()
            read_button.call_args.args[2]()
            _, _, done, failed = app.submit.call_args.args
            app.event("disconnect", None)
            app.event("state", STATE)
            reads = app.load_digest.call_count
            if successful:
                done({"ok": True})
            else:
                failed(BackendError())
            assert app.load_digest.call_count == reads
            feedback.pack.assert_not_called()
        finally:
            app.quit()


def test_queued_receipt_must_identify_the_same_delivery(tmp_path, monkeypatch):
    def dispatch(method, _path, key, _body):
        if method == "GET":
            return 200, UNKNOWN
        receipt = dict(outcome="queued", route="tell", origin="pc", thread="thread",
                       deliveryId="different-id", keySha256=sha256(key.encode()).hexdigest())
        return 200, dict(status="queued", detail="Queued.", id="sent-id", target="Work",
                         receipt=receipt, replayed=False)
    with loopback(dispatch) as (backend, _):
        app = make_app(monkeypatch, tmp_path, backend)
        try:
            put_draft(app)
            app.talk.send()
            app.talk.delivering.result(2)
            app.talk.tick(False)
            assert app.talk.delivery_phase == "unknown"
        finally:
            app.quit()


def test_receipt_lookup_has_absolute_deadline(monkeypatch):
    from http.client import HTTPConnection
    from time import sleep
    import desktop.windows.backend as module

    class DripHTTPConnection(HTTPConnection):
        def __init__(self, host, port, *, timeout):
            assert timeout == 4
            super().__init__(host, port, timeout=.2)

    monkeypatch.setattr(module.http.client, "HTTPConnection", DripHTTPConnection)
    monkeypatch.setattr(module, "RECEIPT_SECONDS", .3)
    class SlowHub(BaseHTTPRequestHandler):
        def do_GET(self):
            try:
                for byte in b"HTTP/1.1 200 OK\r\n":
                    self.request.sendall(bytes([byte]))
                    sleep(.05)
            except OSError:
                pass

    with ThreadingHTTPServer(("127.0.0.1", 0), SlowHub) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .01})
        thread.start()
        try:
            backend = RemoteBackend(f"http://127.0.0.1:{server.server_port}", "fixture")
            with ThreadPoolExecutor() as pool:
                future = pool.submit(FakeDesk().talk.read_once, backend, "a"*32, "tell", None)
                assert future.result(.45).status == "unknown"
        finally:
            server.shutdown()
            thread.join(3)


def test_unconfirmed_wake_cannot_dispatch_a_second_post_on_real_hub(tmp_path, monkeypatch, delivery):
    import hub
    import hub_store as store
    from threading import Lock
    log, lock = [], Lock()
    monkeypatch.setattr(delivery.verification, "profile_digest", lambda: None)
    monkeypatch.setattr(store, "SEND_WAIT_S", 0)

    class LoggedHub(hub.Handler):
        def reply(self, value, status=200, **kwargs):
            with lock:
                log.append((self.command, self.path, self.headers.get("Idempotency-Key"), status, value))
            return super().reply(value, status, **kwargs)

    with running(delivery, LoggedHub) as server:
        backend = RemoteBackend(f"http://127.0.0.1:{server.server_port}", DESK)
        client = Client(None, backend)
        profile = tmp_path / "tray-profile"
        profile.mkdir()
        app = make_app(monkeypatch, profile, backend)
        app.talk.device = "desk"
        try:
            draft = client.suggest("Check the tests.", "en", False, "off", None)
            draft["candidates"] = draft["candidates"] or draft["sessions"]
            assert draft["candidates"][0]["wake_ticket"]
            app.talk.draft = draft, None, app.talk.clock() + 40, None
            app.talk.wake_send = lambda target, result, **options: client.tell(target, result["message"], **options)
            app.talk.wake_allowed = lambda: True
            app.talk.wake_receipts = backend
            app.talk.send(0)
            app.talk.delivering.result(2)
            app.talk.tick(False)
            assert app.talk.delivery_phase == "unknown", log
            assert log[1][4]["unanswered"] is True
            app.talk.send(0, resend=True)
            assert app.talk.delivering is None
            writes = [(key,status,value) for method,path,key,status,value in log if method == "POST" and key]
            assert len(writes) == 1
            assert not list(profile.iterdir())
        finally:
            app.quit()


def test_uncertain_native_menu_mute_reads_back_with_home_closed(tmp_path, monkeypatch):
    def dispatch(_method, path, _key, _body):
        return 200, STATE

    with loopback(dispatch) as (backend, log):
        app = make_app(monkeypatch, tmp_path, backend)
        app.smoke = False
        app.tray.wake_surface_visible = lambda: False
        app.control = app.readers = Inline()
        try:
            next(item[1] for item in app.quick_menu() if item[0] == "Mute")()
            assert [row[:2] for row in log] == [("POST", "/v1/mute"), ("GET", "/v1/state")]
            assert app.output_notes == {"mute": "Couldn't confirm. Showing what the hub reports."}
        finally:
            app.quit()


def test_rate_limited_skip_is_unconfirmed_and_leaves_playback_intact(tmp_path, monkeypatch):
    from time import time

    with loopback(lambda *_args: (429, {"ok": False})) as (backend, log):
        app = make_app(monkeypatch, tmp_path, backend)
        app.control = Inline()
        lease = {"active": True, "until": time() + 20}
        app.snapshot(dict(STATE, speaking=lease))
        try:
            app.skip()
            assert [row[:2] for row in log] == [("POST", "/v1/skip")]
            assert app.output_notes == {"skip": "Couldn't confirm the skip."}
            assert app.state["speaking"] is lease and not app.can_skip()
        finally:
            app.quit()


@pytest.mark.parametrize(("operation", "partial"), [
    ("mute", {"muted": True}),
    ("speaker", {"speaker": "other", "devices": [{"id": "other"}], "muted": False}),
])
def test_partial_output_never_publishes_and_notice_waits_for_read(tmp_path, monkeypatch, operation, partial):
    initial = dict(STATE, devices=[{"id": key, "name": key, "online": True} for key in ("pc", "other")])
    reading, release = Event(), Event()

    def dispatch(method, _path, _key, _body):
        if method == "POST":
            return 200, partial
        reading.set()
        release.wait(3)
        return 503, {}

    with loopback(dispatch) as (backend, log):
        app = make_app(monkeypatch, tmp_path, backend)
        app.snapshot(initial)
        try:
            app.output_action(operation, True if operation == "mute" else "other")
            assert reading.wait(2)
            assert app.state is initial and not app.output_notes
            release.set()
            app.readers.shutdown(wait=True)
            assert app.state is initial and app.output_notes == {operation: "Couldn't confirm. Couldn't reach the hub."}
            assert [(method, path) for method, path, _, _ in log] == [("POST", f"/v1/{operation}"), ("GET", "/v1/state")]
        finally:
            release.set()
            app.quit()


@pytest.mark.parametrize(("response", "line"), [
    ((200, dict(id="held", origin="pc", thread="thread", state="pending")), "This question is still open."),
    ((200, dict(id="held", origin="pc", thread="thread", state="answered")), "This question is closed."),
    ((200, dict(id="held", origin="other", thread="thread", state="pending")), "Couldn't check the question."),
    ((403, {}), "Couldn't check the question."),
])
def test_unconfirmed_held_answer_reads_its_scoped_question_once(tmp_path, monkeypatch, response, line):
    def dispatch(method, path, _key, _body):
        return None if method == "POST" else response if path == "/v1/cards/held" else (200, UNKNOWN)

    with loopback(dispatch) as (backend, log):
        app = make_app(monkeypatch, tmp_path, backend)
        app.talk.upload_notice = Mock()
        claim = Future()
        claim.set_result(dict(origin="pc", thread="thread", upload_within_s=60, card="held"))
        try:
            app.talk._finish(Capture("reply", 20, claim=claim, window={**claim.result(), "id": "a" * 32},
                                     frames=[bytes(FRAME_BYTES)]), app.talk.clock())
            app.talk.pending[0].result(2)
            app.talk.tick(False)
            app.talk.upload_notice.assert_called_once_with(line)
            assert [method for method, _, _, _ in log] == ["POST", "GET", "GET"]
            assert log[-1][1] == "/v1/cards/held" and app.talk.draft is None
        finally:
            app.quit()


@pytest.mark.parametrize("replace_pairing", [False, True])
def test_cancel_consumes_a_completed_valid_answer_once_for_its_own_pairing(tmp_path, monkeypatch, replace_pairing):
    recorded = dict(FakeDesk().result, transcript="", message="", address="", verdict="card_answered",
                    candidates=[], sessions=[], echo=None, card="held", index=0)

    def dispatch(method, _path, _key, _body):
        assert method == "POST"
        return 200, recorded

    with loopback(dispatch) as (backend, log):
        app = make_app(monkeypatch, tmp_path, backend)
        claim = Future()
        claim.set_result(dict(origin="pc", thread="thread", upload_within_s=60, card="held"))
        queued = []
        app.talk.call_soon = queued.append
        app.talk.notice = Mock()
        try:
            app.talk._finish(Capture("reply", 20, claim=claim, window={**claim.result(), "id": "a" * 32},
                                     frames=[bytes(FRAME_BYTES)]), app.talk.clock())
            app.talk.pending[0].result(2)
            assert app.panel_data()["transcribing"]
            app.cancel_talk()
            app.talk.tick(False)
            assert not app.panel_data()["transcribing"] and "Transcribing" not in app.status
            assert len(queued) == 1 and len([row for row in log if row[0] == "GET"]) == 0
            if replace_pairing:
                app.talk.backend = RemoteBackend("https://replacement.example.test", "new")
            queued.pop()()
            if replace_pairing:
                app.talk.notice.assert_not_called()
            else:
                app.talk.notice.assert_called_once_with("Your recording had already reached the hub: it recorded your answer.")
        finally:
            app.quit()
