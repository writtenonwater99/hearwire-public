from queue import Queue
from threading import Event
from unittest.mock import Mock

import hub
import t3_controls
import t3_remote
from desktop.windows.backend import RemoteBackend
from test_delivery_receipts import DESK, delivery, running
from test_windows_voice_confirmation import STATE, make_app


def test_read_aloud_scope_refusal_cannot_restore_status_after_reconnect(tmp_path, monkeypatch, delivery):
    from tkinter import ttk
    from desktop.windows import panel

    entered, release = Event(), Event()
    responses = []
    config = {"t3_desktop_devices": ["desk"]}
    monkeypatch.setattr(t3_remote, "local_settings", lambda: config)
    handler = t3_controls.handle

    def delay_digest(request, method):
        if (method, request.path) == ("POST", "/v1/t3/digest"):
            entered.set()
            assert release.wait(4)
        return handler(request, method)

    monkeypatch.setattr(t3_controls, "handle", delay_digest)

    class LoggedHub(hub.Handler):
        def reply(self, data, status=200, **kwargs):
            if self.path == "/v1/t3/digest":
                responses.append((status, data))
            return super().reply(data, status, **kwargs)

    with running(delivery, LoggedHub) as server:
        backend = RemoteBackend(f"http://127.0.0.1:{server.server_port}", DESK)
        app = make_app(monkeypatch, tmp_path, backend)
        app.device = "desk"
        app.event("state", dict(STATE, you="desk", speaker="desk"))
        view = Mock()
        view.theme.icon.return_value = None
        view.actions.return_value = {"Close": Mock()}
        app.dialog = Mock(return_value=view)
        app.windows["health"] = view.window
        app.load_digest = Mock(side_effect=lambda loaded: loaded(1))
        label, feedback = Mock(), Mock()
        monkeypatch.setattr(ttk, "Frame", Mock())
        monkeypatch.setattr(ttk, "Label", Mock(side_effect=[label, feedback]))
        button = Mock()
        monkeypatch.setattr(panel, "button", button)
        try:
            app.show_health()
            callbacks = Queue()
            app.root.call_soon.side_effect = callbacks.put
            button.call_args.args[2]()
            assert entered.wait(2)
            app.event("disconnect", None)
            config["t3_desktop_devices"] = []
            app.event("state", dict(STATE, you="desk", speaker="desk"))
            assert app.reachable and not app.status
            release.set()
            callback = callbacks.get(timeout=3)
            assert responses == [(403, {"error": "forbidden", "code": "forbidden"})]
            callback()
            assert app.load_digest.call_count == 2
            feedback.pack.assert_not_called()
            assert not app.status, app.health_details()
        finally:
            release.set()
            app.quit()

