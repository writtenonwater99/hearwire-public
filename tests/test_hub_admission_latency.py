import socket
import threading
import hub_http

from hub_http import HTTPHandler, HubServer

from suite_support import WAIT_TIMEOUT


class Health(HTTPHandler):
    def do_GET(self):
        self.admit_authenticated()
        self.send_response(204)
        self.end_headers()


class ObservedServer(HubServer):
    def service_actions(self):
        oldest = super().service_actions()
        if oldest is not None:
            self.partial_seen.set()
        return oldest


def test_admission_does_not_depend_on_poll_interval(monkeypatch):
    monkeypatch.setattr(hub_http, "PREAUTH_TIMEOUT", 2 * WAIT_TIMEOUT)
    monkeypatch.setattr(Health, "timeout", 2 * WAIT_TIMEOUT)
    with ObservedServer(("127.0.0.1", 0), Health) as server:
        server.partial_seen = threading.Event()
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 2 * WAIT_TIMEOUT})
        worker.start()
        try:
            with socket.create_connection(server.server_address, timeout=WAIT_TIMEOUT) as client:
                client.sendall(b"GET / HTTP/1.0\r\n")
                assert server.partial_seen.wait(WAIT_TIMEOUT)
                client.sendall(b"\r\n")
                with client.makefile("rb") as response:
                    assert response.readline().startswith(b"HTTP/1.0 204")
        finally:
            server.shutdown()
            worker.join()
