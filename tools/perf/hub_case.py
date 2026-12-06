"""Exercise authenticated HTTP and the event stream on a private loopback server."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import http.client
from http.server import ThreadingHTTPServer
import json
import socket
import sys
import threading
import time
from types import SimpleNamespace

from run import distribution, ms

HOST = "127.0.0.1"
TOKEN = "synthetic-perf-token"
HEADER = {"Authorization": "Bearer " + TOKEN}
TELL = json.dumps(dict(text="Please continue the checks.", origin="bench", thread="perf-thread", confirmed=True))


@contextmanager
def start_server(instance, server_type):
    from hub import Handler

    with server_type((HOST, 0), Handler) as server:
        server.hub = instance
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def request(server, path, body=None):
    start = time.perf_counter()
    conn = http.client.HTTPConnection(HOST, server.server_port, timeout=25)
    try:
        conn.request("POST" if body else "GET", path, body, HEADER)
        response = conn.getresponse()
        value = json.loads(response.read())
        return ms(start), response.status, value
    finally:
        conn.close()


def traffic(server, path, body, workers, count):
    start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(lambda _: request(server, path, body), range(count)))
    elapsed = ms(start)
    for _, status, result in results:
        if status != 200 or (body and result.get("status") != "delivered"):
            raise AssertionError(f"{path}: unexpected response {status} {result}")
    return dict(concurrency=workers, requests_per_second=count * 1000 / elapsed,
                latency_ms=distribution([elapsed for elapsed, _, _ in results]))


class Stream:
    def __init__(self, server):
        self.socket = socket.create_connection((HOST, server.server_port), 5)
        self.input = self.socket.makefile("rb")
        self.socket.sendall((f"GET /v1/events HTTP/1.0\r\nAuthorization: Bearer {TOKEN}\r\n\r\n").encode())
        self.status = int(self.input.readline().split()[1])
        while self.input.readline().strip():
            pass
        if self.status == 200:
            self.read()

    def read(self):
        lines = []
        while line := self.input.readline().strip():
            lines.append(line)
        return lines

    def close(self):
        self.socket.shutdown(socket.SHUT_RDWR)
        self.input.close()
        self.socket.close()


@contextmanager
def subscribers(server, count):
    streams = []
    try:
        for _ in range(count):
            streams.append(Stream(server))
        if any(stream.status != 200 for stream in streams):
            raise AssertionError("unexpected stream refusal")
        yield streams
    finally:
        for stream in streams:
            stream.close()
        # A closed subscriber blocked in queue.get sees the reset on its next write.
        from hooks import wait_for
        def drained():
            if server.hub.clients:
                server.hub.emit("state", server.hub.snapshot(False))
                return False
            return True
        wait_for(drained, seconds=8)


def fanout(server, streams, count):
    elapsed = []
    for index in range(count):
        start = time.perf_counter()
        server.hub.emit("state", dict(server.hub.snapshot(False), bench=index))
        for stream in streams:
            events = stream.read()
            if not any(event.startswith(b"data: ") and json.loads(event[6:]).get("bench") == index
                       for event in events):
                raise AssertionError("lost synthetic event")
        elapsed.append(ms(start))
    return dict(subscribers=len(streams), events_per_second=count * 1000 / sum(elapsed),
                last_subscriber_ms=distribution(elapsed))


def limits(server, streams):
    from hooks import wait_for

    extra_streams = []
    partial = []
    try:
        # All authenticated slots occupied, with the stream and request limits independent.
        extra_streams.append(Stream(server))
        for _ in range(16):
            sock = socket.create_connection((HOST, server.server_port), 3)
            partial.append(sock)
            sock.sendall((f"POST /v1/tell HTTP/1.0\r\nAuthorization: Bearer {TOKEN}\r\n"
                          "Content-Length: 100\r\n\r\n{").encode())
        wait_for(lambda: server.slots._value == 0, seconds=3)
        latency, status, body = request(server, "/v1/state")
        return dict(active_streams=len(streams), excess_stream_status=extra_streams[0].status,
                    occupied_authenticated=32, excess_request_status=status, excess_request=body,
                    excess_request_ms=latency)
    finally:
        for stream in extra_streams:
            # The 503 response can already have closed its half of the socket.
            stream.input.close()
            stream.socket.close()
        for sock in partial:
            sock.close()


def preauth_limits(server):
    from hooks import wait_for
    socks = []
    start = time.perf_counter()
    try:
        for _ in range(17):
            socks.append(socket.create_connection((HOST, server.server_port), 3))
        status = socks[0].recv(1024).splitlines()[0].decode()
        peak = len(server.awaiting_headers)
        wait_for(lambda: not server.awaiting_headers, seconds=4)
        return dict(awaiting_after_overflow=peak, oldest_status=status, drained_ms=ms(start))
    finally:
        for sock in socks:
            sock.close()


def receive(instance, stop):
    """A fake terminal acknowledges persisted requests through the actual audit path."""
    import hub_store
    path = instance.root / "inbox.jsonl"
    seen = set()
    while not stop.wait(.01):
        if path.exists():
            try:
                for line in path.read_text(encoding="utf8").splitlines():
                    item = json.loads(line)
                    if item["id"] not in seen:
                        hub_store.talk(instance.root, "result", json.dumps(
                            {"id": item["id"], "status": "delivered", "detail": ""}))
                        seen.add(item["id"])
            except (OSError, ValueError):
                continue


def routes(count):
    import hub_routes

    desktop = SimpleNamespace(control_only=True)
    results = []
    for _ in range(7):
        start = time.perf_counter()
        for _ in range(count):
            for method, path in (("GET", "/v1/state"), ("GET", "/v1/sessions"), ("GET", "/v1/events"),
                                 ("GET", "/v1/inbox"), ("POST", "/v1/utterance"), ("GET", "/no-route")):
                route, match = hub_routes.find(method, path)
                hub_routes.permits(desktop, route, match, "")
        results.append(ms(start) * 1000 / (count * 6))
    return distribution(results)


def soak(instance, server, seconds):
    import psutil

    proc = psutil.Process()
    samples = []
    start = time.perf_counter()
    with subscribers(server, 8) as streams:
        next_sample = 0
        rounds = 0
        while (elapsed := time.perf_counter() - start) < seconds:
            if elapsed >= next_sample:
                samples.append(dict(seconds=elapsed, rss_bytes=proc.memory_info().rss,
                                    threads=proc.num_threads()))
                next_sample += 10
            request(server, "/v1/state")
            request(server, "/v1/sessions")
            if rounds % 5 == 0:
                request(server, "/v1/tell", TELL)
            fanout(server, streams, 1)
            rounds += 1
            instance.stop.wait(max(0, min(start + rounds, start + seconds) - time.perf_counter()))
    return dict(seconds=time.perf_counter() - start, rounds=rounds, samples=samples,
                end_rss_bytes=proc.memory_info().rss)


def relay(base, args):
    import os
    from pathlib import Path
    import hub_store
    from hooks import event, git_bash, guarded_test_env, trial

    home = Path.home()
    root = home / ".hearwire"
    hub_store.initialize(root)
    (root / "speaker").write_text("receiver", encoding="utf8")
    env = dict(guarded_test_env(base), HEARWIRE_DEFERRED="1", PERF_RELAY_ROOT=str(root),
               PERF_BROKER=str(base / "broker.py"))
    # Import the actual broker in a fresh process without going through SSH.
    from run import ROOT
    (base / "broker.py").write_text(
        "import sys\nsys.path.insert(0, " + repr(str(ROOT / "core")) + ")\n"
        "from relay_broker import main\nraise SystemExit(main(sys.argv[1:]))\n", encoding="utf8")
    bash = git_bash()
    results = {}
    mark = base / "transport.jsonl"
    for profile, locked in (("legacy-shell" if bash else "mock", False), ("broker", True)):
        Path(env["HEARWIRE_CONFIG"]).write_text(
            json.dumps(dict(hub="127.0.0.1", device="bench", hub_locked_down=locked, local_speaker=False)),
            encoding="utf8")
        wall = [trial("hook/codex.py", event("Stop"), dict(env, PERF_TRANSPORT=profile, PERF_BASH=bash or ""))[0]
                for _ in range(args.samples)]
        measurements = [json.loads(line)["ms"] for line in mark.read_text().splitlines()
                        if json.loads(line)["profile"] == profile] if mark.exists() else []
        if len(measurements) != len(wall):
            log = base / "hearwire-hook.log"
            results[profile] = dict(error="benchmark failed to reach mock transport",
                                    log=log.read_text(encoding="utf8", errors="replace")[-1000:] if log.exists() else "")
        else:
            results[profile] = dict(deferred_worker_ms=distribution(wall), transport_and_dispatch_ms=distribution(measurements),
                                    outside_transport_ms=distribution([a-b for a, b in zip(wall, measurements)]))
    return results


def measure(base, args):
    import subprocess
    import hub
    import hub_store
    from hub_http import HubServer
    from run import ROOT

    startup = []
    for index in range(min(5, args.samples)):
        command = ("from pathlib import Path; from hub import Hub, HubServer, Handler; "
                   f"h=Hub(Path({str(base / f'startup-{index}')!r}), render_phone=False); "
                   "s=HubServer(('127.0.0.1', 0), Handler); print('ready', flush=True); s.server_close()")
        stamp = time.perf_counter()
        with subprocess.Popen([sys.executable, "-B", "-c", command], cwd=ROOT,
                              stdout=subprocess.PIPE) as proc:
            if proc.stdout.readline().strip() != b"ready":
                raise RuntimeError("hub failed to bind")
            startup.append(ms(stamp))
    instance = hub.Hub(base / "hub", render_phone=False)
    hub_store.write(instance.root / "tokens.json", json.dumps({
        hashlib.sha256(TOKEN.encode()).hexdigest(): {"device": "perf-phone", "form": "phone"}}))
    with hub_store.locked(instance.root):
        hub_store.register(instance.root, "bench", "Benchmark", "linux", "desktop", "ssh")
        hub_store.register(instance.root, "perf-phone", "Synthetic Phone", "ios", "phone", "app")
    session = dict(origin="bench", thread="perf-thread", agent="codex", at=time.time(), t3=True)
    (instance.root / "sessions.jsonl").write_text(json.dumps(session) + "\n", encoding="utf8")
    ack = threading.Thread(target=receive, args=(instance, instance.stop))
    ack.start()
    result = dict(process_to_bound_ms=distribution(startup), route_and_scope_us=routes(2000), http={}, sse={})
    try:
        with start_server(instance, ThreadingHTTPServer) as bare:
            result["comparison_server"] = traffic(bare, "/v1/state", None, 1, 40)
        with start_server(instance, HubServer) as server:
            follow = hub.follow(instance.root / "events.jsonl", instance.stop)
            next(follow)
            worker = threading.Thread(target=instance.run, args=(follow,), daemon=True)
            worker.start()
            for name, body in (("state", None), ("sessions", None), ("tell", TELL)):
                result["http"][name] = [traffic(server, f"/v1/{name}", body, workers,
                                                args.samples * factor)
                                        for workers, factor in ((1, 2), (8, 4))]
            for count in (1, 8, 16):
                with subscribers(server, count) as streams:
                    result["sse"][str(count)] = fanout(server, streams, args.samples * 2)
                    if count == 16:
                        result["limits"] = limits(server, streams)
            result["preauth_limits"] = preauth_limits(server)
            result["memory_soak"] = soak(instance, server, args.soak_seconds)
    finally:
        instance.stop.set()
        ack.join(3)
    result["relay"] = relay(base, args)
    return result
