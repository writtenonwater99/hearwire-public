"""Exercise Windows tray reconnects with only loopback HTTP and a scratch profile."""
import argparse
from collections import deque
from contextlib import ExitStack
import hashlib
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(Path(ROOT, "core"))]
from tools.perf.windows_tray import isolated_child

TOKEN = os.environ.get("HEARWIRE_TRAY_TEST_TOKEN") or secrets.token_urlsafe(32)
DEVICE = {"id": "fixture", "name": "Fixture PC"}


class FixtureHub(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False

    def __init__(self, port, failures=()):
        self.connections = set()
        self.stopped = threading.Event()
        self.request_arrived = threading.Event()
        self.request_released = threading.Event()
        self.failures = deque(failures)
        self.responses = []
        self.state = dict(you="fixture", device_form="laptop", speaker="fixture", muted=False,
                          devices=[DEVICE], revision=0)
        super().__init__(("127.0.0.1", port), Handler)
        self.worker = threading.Thread(target=self.serve_forever, daemon=True)
        self.worker.start()

    def get_request(self):
        conn, addr = super().get_request()
        self.connections.add(conn)
        return conn, addr

    def close_request(self, conn):
        self.connections.discard(conn)
        super().close_request(conn)

    def stop(self):
        if self.stopped.is_set():
            return
        self.stopped.set()
        self.shutdown()
        for conn in tuple(self.connections):
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self.request_released.set()
        self.server_close()
        self.worker.join()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        if self.headers.get("Authorization") != "Bearer " + TOKEN:
            return self.send_error(401)
        if self.path != "/v1/events":
            return self.send_error(404)
        failure = self.server.failures.popleft() if self.server.failures else None
        self.server.responses.append(failure)
        if failure in (401, 502):
            return self.send_error(failure)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        try:
            if failure == "garbage":
                self.wfile.write(b"event: state\ndata: {invalid json}\n\n")
                return
            previous = None
            while not self.server.stopped.is_set():
                state = self.server.state.copy()
                if previous != state:
                    self.wfile.write(f"event: state\ndata: {json.dumps(state)}\n\n".encode())
                    previous = state
                self.server.stopped.wait(.15)
        except OSError:
            pass

    def do_POST(self):
        if self.path != "/v1/speaker" or self.headers.get("Authorization") != "Bearer " + TOKEN:
            return self.send_error(404)
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.server.request_arrived.set()
        self.server.request_released.wait(20)


class RealHub:
    """Production handler and connection admission with scratch state."""

    def __init__(self, root, port):
        if str(ROOT) not in sys.path:
            sys.path[:0] = [str(ROOT), str(Path(ROOT, "core"))]
        import hub
        import hub_store as store
        import t3_remote
        from hook import routing

        self.root = root
        root.mkdir(exist_ok=True)
        routing.ROOT = root
        t3_remote.local_settings = lambda: {"t3_desktop_devices": ["fixture"]}
        self.service = hub.Hub(root, render_phone=False, machine="standin")
        if not (root / "tokens.json").exists():
            store.register(root, "fixture", "Fixture PC", "windows", "laptop", "ssh")
            store.register(root, "other", "Fixture speaker", "windows", "desktop", "ssh")
            store.write(root / "tokens.json", json.dumps({
                hashlib.sha256(TOKEN.encode()).hexdigest():
                    {"name": "Scratch fixture", "device": "fixture", "form": "laptop"}
            }), private=True)
        self.service.catalog = lambda _origin: {"t3Remote": {"features": ["digest"]}}
        self.service.command = lambda *_args, **_kwargs: {"status": "ok", "data": {"count": 3, "threads": []}}
        self.connections = set()
        sockets = self.connections

        class Handler(hub.Handler):
            def setup(self):
                super().setup()
                sockets.add(self.connection)

            def finish(self):
                sockets.discard(self.connection)
                super().finish()

            def log_message(self, *_args):
                pass

        self.server = hub.HubServer(("127.0.0.1", port), Handler, connections=2)
        self.server.daemon_threads = True
        self.server.block_on_close = False
        self.server.hub = self.service
        self.server_port = self.server.server_port
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()
        self.stopped = False

    def request(self, path, body=None):
        conn = HTTPConnection("127.0.0.1", self.server_port, timeout=4)
        try:
            conn.request("GET" if body is None else "POST", path, body=json.dumps(body) if body else None,
                         headers={"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def publish(self):
        self.service.emit("state", self.service.snapshot(False))

    def stop(self):
        if self.stopped:
            return
        self.stopped = True
        self.service.stop.set()
        self.server.shutdown()
        for socket_ in tuple(self.connections):
            try:
                socket_.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self.server.server_close()
        self.worker.join()


def exercise_hub(hub, root, downtime, expect, action):
    import hub_store as store
    import wake
    import wake_remote

    action("open")
    expect("Real hub panel opened", lambda s: s.get("panel"))
    assert hub.request("/v1/speaker", {"id": "other"})[0] == 200
    expect("Real speaker changed", lambda s: s.get("speaker") == "other")
    assert hub.request("/v1/mute", {"muted": True})[0] == 200
    expect("Real mute changed", lambda s: s.get("muted") is True)
    assert hub.request("/v1/mute", {"muted": False})[0] == 200
    expect("Real unmute changed", lambda s: s.get("muted") is False)

    wake_remote.playback(root, "other", "1" * 32, seconds=10)
    hub.publish()
    expect("Real speaking lease without reason/device", lambda s: (s.get("speaking") or {}).get("active") is True
           and "reason" not in s["speaking"] and "device" not in s["speaking"])
    wake.save_grant(root, True)
    wake_remote.refresh_monitor(root, "standin")
    hub.publish()
    expect("Real phone wake capability and speaking reason/device", lambda s: s.get("phone_wake") is True
           and s["speaking"].get("reason") == "no_playback_report"
           and s["speaking"].get("device") in ("fixture", "other"))
    wake.save_grant(root, False)
    wake_remote.refresh_monitor(root, "standin")
    hub.publish()
    expect("Real phone wake capability off", lambda s: s.get("phone_wake") is False)
    with store.locked(root):
        records = store.records(root)
        store.save(root, [row for row in records if row["id"] != "fixture"])
    hub.publish()
    expect("Real own device temporarily missing", lambda s: "fixture" not in s.get("devices", []))
    with store.locked(root):
        store.save(root, records)
    hub.publish()
    expect("Real own device returned", lambda s: "fixture" in s.get("devices", []))

    expiry = time.monotonic() + 60
    hub.service.approvals.requests["fixture"] = SimpleNamespace(
        review={"origin": "fixture"}, consumed=False, deadline=expiry, state="pending")
    hub.service.secret_requests.requests["fixture"] = SimpleNamespace(
        card={"machine": "fixture"}, deadline=expiry, state="pending")
    hub.publish()
    expect("Real hub published both pending counts", lambda s: all(s.get("counts", {}).get(key) == 1
           for key in ("pending_approvals", "pending_secret_requests")))
    action("digest")
    expect("Real digest route supplied count", lambda s: s.get("digest") == 3)
    assert hub.server.slots.acquire(timeout=5)
    try:
        status, response = hub.request("/v1/state")
        assert status == 503 and response["code"] == "connection_limit"
        action("snapshot")
        expect("Real connection_limit handled", lambda s: "HTTP 503" in s.get("status", ""))
    finally:
        hub.server.slots.release()
    assert hub.request("/v1/state")[0] == 200
    action("snapshot")
    expect("Real state request recovered", lambda s: s.get("snapshot_result") == "ok", limit=10)
    hub.stop()
    expect("Real hub restart closed the stream", lambda s: s.get("reachable") is False)
    time.sleep(downtime)
    hub.__init__(root, hub.server_port)
    expect("Real hub restarted and tray reconnected", lambda s: s.get("reachable") is True)
    action("close")
    expect("Panel closed normally", lambda s: s.get("panel") is False)


def child(source, config, port):
    sys.path[:0] = [str(source), str(Path(source, "core"))]
    from desktop.windows import app, backend
    from hook import routing

    folder = config.parent
    if hasattr(app, "show_fatal_notice"):
        app.show_fatal_notice = lambda: print("Isolated tray fatal notice", file=sys.stderr)
    app.ROOT = folder
    routing.host, routing.device, routing.directory = "", "fixture", str(folder)
    backend.save_settings(config, {"mode": "remote", "url": f"http://127.0.0.1:{port}", "device": "fixture"})
    backend.save_token(config, TOKEN, url=f"http://127.0.0.1:{port}")
    start = app.App.__init__

    def init(self, *args, **kwargs):
        start(self, *args, **kwargs)
        previous = None
        snapshot_result = None
        health_digest = None

        def digest_loaded(value):
            nonlocal health_digest
            health_digest = value

        def received(data):
            nonlocal snapshot_result
            self.snapshot(data)
            snapshot_result = "ok"

        def snapshot_failed(error):
            nonlocal snapshot_result
            snapshot_result = "failed"
            self.failure(error)

        def tick():
            nonlocal previous
            command = folder / "command"
            if command.exists():
                action = command.read_text()
                command.unlink()
                if action == "quit":
                    self.quit()
                    return
                if action == "open":
                    self.tray._open()
                if action == "close":
                    self.tray._dismiss()
                if action == "request":
                    self.command("speaker", "fixture")
                if action == "snapshot":
                    self.submit(self.readers, self.backend.state, received, snapshot_failed)
                if action == "digest":
                    if hasattr(self, "digest_checked"):
                        self.digest_checked = -10
                        self.load_digest()
                    else:
                        self.load_digest(digest_loaded)
                if action == "faults":
                    def fault():
                        raise ValueError(f"private text; https://example.test/?token={TOKEN}")

                    self.root.after_idle(fault)
                    self.root.tk_root().after_idle(fault)
                    threading.Thread(target=fault).start()
                    poll = self.root.tk.dooneevent

                    def broken_poll(flags):
                        self.root.tk.dooneevent = poll
                        fault()

                    self.root.tk.dooneevent = broken_poll
            wire = self.state
            state = dict(reachable=self.reachable, revision=wire.get("revision"),
                         panel=self.tray.popup is not None, speaker=wire.get("speaker"),
                         devices=[row.get("id") for row in wire.get("devices", [])],
                         muted=wire.get("muted"), speaking=wire.get("speaking"),
                         phone_wake=wire.get("phone_wake_tickets", False),
                         counts=self.counts, digest=getattr(self, "digest_count", health_digest), status=self.status,
                         snapshot_result=snapshot_result)
            if self.tray.popup is not None and state != previous:
                self.tray.refresh_top()
            if state != previous:
                stage = folder / "status.tmp"
                stage.write_text(json.dumps(state))
                os.replace(stage, folder / "status.json")
                previous = state
            self.root.after(100, tick)

        self.root.after(100, tick)
        self.root.after(420000, self.quit)

    app.App.__init__ = init
    args = ["--config", str(config)]
    if hasattr(app.App, "start_surface"):
        args.append("--sign-in")
    return app.main(args)


def exercise(source, downtime, faults, real=False):
    with tempfile.TemporaryDirectory(prefix="hearwire-reconnect-") as temp, ExitStack() as cleanup:
        profile = Path(temp)
        missing = profile / "hub"
        hub = RealHub(missing, 0) if real else FixtureHub(0)
        cleanup.callback(lambda: hub.stop())
        port = hub.server_port
        args = [sys.executable, __file__, "--source", str(source), "--child", str(profile / "tray.json"),
                "--port", str(port)]
        env = dict(os.environ, LOCALAPPDATA=temp, HEARWIRE_DISCOVERY_HOME=temp, PYTHONUNBUFFERED="1",
                   HEARWIRE_TRAY_TEST_TOKEN=TOKEN)
        with isolated_child(args, env=env) as tray:
            def expect(label, condition, limit=150):
                deadline = time.monotonic() + limit
                while time.monotonic() < deadline:
                    if tray.poll() is not None:
                        raise RuntimeError(f"{label}: tray exited with code {tray.returncode}")
                    try:
                        state = json.loads((profile / "status.json").read_text())
                    except (OSError, ValueError):
                        state = {}
                    if condition(state):
                        print(label, flush=True)
                        return
                    time.sleep(.1)
                raise RuntimeError(f"{label}: timed out")

            def action(name):
                pending = profile / "pending"
                pending.write_text(name)
                os.replace(pending, profile / "command")

            try:
                expect("Initial event stream connected", lambda s: s.get("reachable") is True)
                if real:
                    exercise_hub(hub, missing, downtime, expect, action)
                    action("quit")
                    if tray.wait(timeout=8):
                        raise RuntimeError(f"Tray exit code {tray.returncode}")
                    return
                for revision, label in enumerate(("idle", "panel open", "request and stream in flight"), 1):
                    if revision == 2:
                        action("open")
                        expect("Panel opened", lambda s: s.get("panel"))
                    if revision == 3:
                        action("request")
                        if not hub.request_arrived.wait(6):
                            raise RuntimeError("Expected an in-flight speaker request")
                    hub.stop()
                    expect(f"Disconnected ({label})", lambda s: s.get("reachable") is False)
                    time.sleep(downtime)
                    if tray.poll() is not None:
                        raise RuntimeError(f"{label}: tray exited during outage")
                    hub = FixtureHub(port, (401, 502, "garbage") if revision == 3 else ())
                    hub.state["revision"] = revision
                    expect(f"Reconnected ({label})",
                           lambda s: s.get("reachable") is True and s.get("revision") == revision)
                if hub.responses[:3] != [401, 502, "garbage"]:
                    raise RuntimeError(f"Missing rejection sequence: {hub.responses}")
                print("Survived 401, 502 and invalid SSE", flush=True)
                hub.state.update(revision=4, devices=[{"id": "other", "name": "Other device"}])
                expect("Own device disappeared", lambda s: s.get("revision") == 4)
                hub.state.update(revision=5, devices=[DEVICE])
                expect("Own device returned", lambda s: s.get("revision") == 5)
                if faults:
                    def recorded(_):
                        path = profile / "tray.log"
                        return path.exists() and all(kind in path.read_text() for kind in
                            ("ui-dispatch", "tk-poll", "tk-callback", "background-thread"))

                    action("faults")
                    expect("Callback, poll and thread exceptions recorded", recorded)
                    details = (profile / "tray.log").read_text()
                    assert all(secret not in details for secret in (TOKEN, "private text", "example.test", "token="))
                    hub.state["revision"] = 6
                    expect("Tray continued after injected faults", lambda s: s.get("revision") == 6)
            finally:
                if tray.poll() is None:
                    action("quit")
                    try:
                        tray.wait(timeout=8)
                    except subprocess.TimeoutExpired:
                        pass  # The child context owns forced termination and reaping.
        if tray.returncode:
            raise RuntimeError(f"Tray exit code {tray.returncode}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT)
    parser.add_argument("--downtime", type=float, default=15)
    parser.add_argument("--child", type=Path)
    parser.add_argument("--port", type=int)
    parser.add_argument("--faults", action="store_true", help="Also verify guards and sanitized diagnostics.")
    parser.add_argument("--real", action="store_true", help="Use the product hub on a scratch loopback listener.")
    args = parser.parse_args()
    if args.child:
        sys.exit(child(args.source.resolve(), args.child, args.port))
    exercise(args.source.resolve(), args.downtime, args.faults, args.real)
