"""Isolated detector and loopback text-handoff smoke check. Never opens audio devices."""
import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import wave

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(Path(ROOT, "core"))]


def check_model(folder):
    from wake_model import install, ready

    install(folder, lambda text: print(text, flush=True))
    assert ready(folder), "cached model hashes failed"


def check_fixtures(folder):
    from wake_model import FRAME, RATE, Spotter
    from wake import THRESHOLD

    detector = Spotter(folder, ("Hey Bella",), THRESHOLD)
    for name, expected in (("wake-hey-bella.wav", True), ("wake-near-miss.wav", False),
                           ("wake-bella-replay.wav", True)):
        detector.reset()
        with wave.open(str(ROOT / "tools" / "samples" / name), "rb") as clip:
            assert (clip.getnchannels(), clip.getsampwidth(), clip.getframerate()) == (1, 2, RATE)
            found = False
            while frame := clip.readframes(FRAME):
                if detector.feed(frame.ljust(2 * FRAME, b"\0")):
                    found = True
                    break
        assert found is expected, name


def check_handoff(state):
    from desktop.windows.backend import RemoteBackend
    import hub_store
    from wake_remote import Client, claim, prepare, route

    hub = state / "fake-hub"
    hub_store.initialize(hub)
    sessions = [dict(origin="laptop", thread="test", t3=True, title="Build", at=time.time())]
    seen = []

    class Endpoint(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == "/v1/wake"
            assert self.headers["Authorization"] == "Bearer isolated-fixture"
            assert self.headers["Content-Type"] == "application/json"
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append(request)
            if request["op"] == "prepare":
                result = prepare(request, None)
            elif request["op"] == "route":
                result = route(hub, "laptop", request, sessions, None)
            else:
                result = claim(hub, "laptop", request, None)
            body = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    with HTTPServer(("127.0.0.1", 0), Endpoint) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            api = RemoteBackend(f"http://127.0.0.1:{server.server_port}", "isolated-fixture", local=True)
            client = Client(SimpleNamespace(), api)
            client.check_profile(None)
            reply = client.suggest("Tell Build to check the tests.", "en", True, "off", None)
            assert reply["risky"] and reply["verdict"] == "send"
            sent = client.tell(reply["candidates"][0], reply["message"], "en", confirmed=True)
            assert sent["thread"] == "test" and sent["text"] == "check the tests."
            assert all("audio" not in request for request in seen)
            assert seen[0] == {"op": "prepare", "profile": None}
        finally:
            server.shutdown()
            worker.join()


def check_bella_replay(state):
    from concurrent.futures import Future
    import wake
    import wake_cli
    import wake_remote
    from wake_model import Spotter

    class Inline:
        def submit(self, fn, *args):
            done = Future()
            done.set_result(fn(*args))
            return done

    opened = []

    class OtherDeviceReplay:
        def __init__(self, device):
            opened.append(device)
            with wave.open(str(ROOT / "tools" / "samples" / "wake-bella-replay.wav"), "rb") as clip:
                self.samples = [frame.ljust(1024, b"\0") for frame in iter(lambda: clip.readframes(512), b"")]

        def drain(self):
            result, self.samples = self.samples, []
            return result

        def close(self):
            self.samples = []

    hub = state / "fake-hub"
    wake_remote.playback(hub, "phone", "bella-replay")
    backend = SimpleNamespace(remote_wake=True,
                              playback_status=lambda: wake_remote.playback_status(hub, {"op": "state"}))
    desktop = state / "playback-desktop"
    wake.save_grant(desktop, True)
    watch = wake_cli.PlaybackWatch(backend, Inline())
    monitor = wake.Monitor(desktop, wake.Options(), Inline(), print, microphone=OtherDeviceReplay)
    monitor.token = wake.grant(desktop)
    monitor.detector = Spotter(state / "keyword-model", ("Hey Bella",), wake.THRESHOLD)
    assert monitor.tick(lambda: watch.quiet("laptop")) is None
    assert monitor.tick(lambda: watch.quiet("laptop")) is None
    assert not opened and monitor.mic is None
    try:
        wake_remote.require_quiet(hub)
    except ValueError:
        return
    raise AssertionError("Playback did not block the handoff")


def child(state):
    checks = [
        ("Pinned model download and hashes", lambda: check_model(state / "keyword-model")),
        ("Bundled positive and negative WAVs", lambda: check_fixtures(state / "keyword-model")),
        ("Paired client text handoff on loopback", lambda: check_handoff(state)),
        ("Bella replay from another device is gated", lambda: check_bella_replay(state)),
    ]
    failed = False
    print("| Result | Check | Detail |\n| --- | --- | --- |")
    for label, run in checks:
        try:
            run()
        except Exception as exc:
            failed = True
            print(f"| FAIL | {label} | {exc} |")
        else:
            print(f"| PASS | {label} | |")
    return int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--isolated-child", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.isolated_child:
        return child(args.isolated_child)
    with tempfile.TemporaryDirectory(prefix="hw-wake-smoke-") as temp:
        state = Path(temp)
        config = state / "config.local.json"
        config.write_text("{}", encoding="utf8")
        env = dict(os.environ, HOME=str(state), USERPROFILE=str(state),
                   HEARWIRE_CONFIG=str(config), HEARWIRE_DISCOVERY_HOME=str(state),
                   HF_HUB_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1", PYTHONDONTWRITEBYTECODE="1")
        return subprocess.run([sys.executable, str(Path(__file__).resolve()),
                               "--isolated-child", str(state)], env=env, check=False).returncode


if __name__ == "__main__":
    sys.exit(main())
