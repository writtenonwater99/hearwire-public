#!/usr/bin/env python3
"""Verify native T3 socket identity using a fake local server and a temporary home."""

import http.client
import json
import os
from contextlib import nullcontext
from pathlib import Path
import select
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[2]), str(Path(__file__).resolve().parents[2] / "core")]

SERVER = """
import socket
with socket.socket() as listener:
    listener.bind(('127.0.0.1', 0))
    listener.listen()
    print(listener.getsockname()[1], flush=True)
    peer, _ = listener.accept()
    with peer:
        peer.settimeout(5)
        data = peer.recv(4096)
        if data:
            peer.sendall(b'HTTP/1.0 200 OK\\r\\nContent-Length: 0\\r\\n\\r\\n')
        print('request' if data else 'closed', flush=True)
"""

def copy_executable(source, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)
    destination.chmod(0o755)


def check(peer, exe, marker, allowed, *, wrong_pid=False, fixture=None):
    args = [str(exe), "-I", "-S", "-B", "-c", SERVER]
    with subprocess.Popen(args, stdout=subprocess.PIPE, text=True, encoding="utf-8") as server:
        connection = None
        try:
            if not select.select([server.stdout], [], [], 5)[0]:
                raise OSError("fake server did not start")
            port = int(server.stdout.readline())
            marker.write_text(json.dumps(dict(pid=os.getpid() if wrong_pid else server.pid,
                                              port=port, startedAt="probe")), encoding="utf-8")
            scope = nullcontext()
            if fixture is not None:
                # The stock Python may exec a framework binary from its launcher.
                # Only this probe substitutes a CLI candidate. The ownership,
                # executable-path and socket checks still run in production code.
                image = peer.mac_image(server.pid)
                if not image:
                    raise OSError("could not resolve the running fixture interpreter")
                scope = patch.object(peer.t3_adapter, "command", return_value=[image if fixture else str(marker)])
            connection = http.client.HTTPConnection(peer.HOST, port, timeout=5)
            try:
                with scope:
                    peer.connect_verified(connection, port)
            except OSError:
                verified = False
            else:
                verified = True
                connection.request("GET", "/probe")
                if connection.getresponse().status != 200:
                    raise OSError("fake server returned an unexpected HTTP status")
            connection.close()
            result, _ = server.communicate(timeout=5)
            expected = "request" if allowed else "closed"
            if verified != allowed or result.strip() != expected:
                raise OSError(f"expected {expected}, got verified={verified}, server={result.strip()!r}")
        finally:
            if connection is not None:
                connection.close()
            if server.poll() is None:
                server.kill()


def run_case(peer, interpreter_allowed, wrong_pid):
    with tempfile.TemporaryDirectory(prefix="hearwire-t3-peer-") as temp:
        root = Path(temp).resolve()
        marker = root / "t3/userdata/server-runtime.json"
        marker.parent.mkdir(parents=True)
        with patch.dict(os.environ, {"HOME": str(root), "T3CODE_HOME": str(root / "t3")}):
            os.environ.pop("T3CODE_CLI_PATH", None)
            allowed = interpreter_allowed and not wrong_pid
            if sys.platform == "darwin":
                check(peer, Path(sys.executable), marker, allowed, wrong_pid=wrong_pid, fixture=interpreter_allowed)
            else:
                exe = root / ("t3/runtime/versions/0.1.11/t3" if interpreter_allowed else "other-process")
                copy_executable(Path(sys.executable).resolve(), exe)
                check(peer, exe, marker, allowed, wrong_pid=wrong_pid)


def main():
    if sys.platform not in ("darwin", "linux"):
        print("This native probe runs on macOS or Linux.")
        return 2
    try:
        import t3_peer
    except (ImportError, SyntaxError, AttributeError, TypeError):
        print("Could not load the T3 peer check. Run it with Python 3.12 at ~/hearwire/.venv/bin/python.")
        return 2
    print("Case | Result\n--- | ---", flush=True)
    failed = False
    for name, interpreter_allowed, wrong_pid in (
            ("Allowed executable owns the socket", True, False),
            ("Unlisted executable owns the socket", False, False),
            ("Marker PID does not own the socket", True, True)):
        try:
            run_case(t3_peer, interpreter_allowed, wrong_pid)
        except Exception as exc:
            detail = " ".join(str(exc).splitlines()).replace("|", "\\|")
            print(f"{name} | FAIL ({type(exc).__name__}: {detail})", flush=True)
            failed = True
        else:
            print(f"{name} | PASS", flush=True)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
