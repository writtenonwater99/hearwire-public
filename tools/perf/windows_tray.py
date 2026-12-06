"""Measure an isolated tray against a loopback hub. Requires 64-bit Windows Python."""
import argparse
from contextlib import ExitStack, contextmanager
import ctypes as c
from ctypes import wintypes as w
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
TOKEN = "isolated-benchmark"
STATE = {"you": "bench", "speaker": "bench", "muted": False,
         "devices": [{"id": "bench", "name": "Benchmark"}]}
STOP = threading.Event()
BENCHMARK_QUIT = 0x8003


class FakeHub(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_POST(self):
        if self.path != "/v1/wake" or self.headers.get("Authorization") != "Bearer " + TOKEN:
            self.send_error(404)
            return
        self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"speaking": false, "muted": false, "fresh_for": 5}')

    def do_GET(self):
        if self.headers.get("Authorization") != "Bearer " + TOKEN:
            self.send_error(401)
            return
        if self.path != "/v1/events":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(STATE if self.path == "/v1/state"
                                        else {"sessions": []}).encode())
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        try:
            self.wfile.write(f"event: state\ndata: {json.dumps(STATE)}\n\n".encode())
            self.wfile.flush()
            while not STOP.wait(15):
                self.wfile.write(b": keep-alive\n\n")
                self.wfile.flush()
        except OSError:
            pass


def tray_child(profile, seconds, url, wake_audio, wake_model, open_window, source):
    sys.path[:0] = [str(source), str(Path(source, "core"))]
    from desktop.windows import app, backend, tray
    from hook import routing

    # Never resolve or contact the owner's agents, hub, relay or sensor.
    folder = profile.parent
    app.ROOT = folder
    if hasattr(app, "show_fatal_notice"):
        app.show_fatal_notice = lambda: print("Isolated tray failed; see the benchmark profile log.", file=sys.stderr)
    routing.host, routing.device, routing.directory = "", "bench", str(folder)
    if hasattr(app, "doctor"):
        app.doctor = lambda: {"version": 1, "checks": []}
    backend.save_settings(profile, {"mode": "remote", "url": url, "device": "bench"})
    backend.save_token(profile, TOKEN, url=url)
    if wake_audio:
        setup_wake(folder, wake_audio, wake_model)
    show = tray._Shell.show

    def measured_show(shell, *args):
        result = show(shell, *args)
        if result and not (folder / "icon").exists():
            (folder / "icon").write_text(f"{time.perf_counter()} {os.getpid()} {shell.hwnd}")
        return result

    tray._Shell.show = measured_show
    init = app.App.__init__

    def measured_init(self, *args, **kwargs):
        root = args[0]
        message = root.message

        def benchmark_message(kind, wp, lp):
            if kind == BENCHMARK_QUIT:
                # End the sample without an idle polling timer in the tray.
                root.after_idle(self.quit)
                return True
            return message(kind, wp, lp)

        root.message = benchmark_message
        init(self, *args, **kwargs)
        if wake_audio and hasattr(self.tray, "wake_surface_visible"):
            self.tray._check_focus = lambda _window: None
            root.after_idle(self.tray._open)
        if open_window and not wake_audio:
            self.tray._check_focus = lambda _window: None
            self.root.after(10, self.tray._open)

            def close_window():
                if self.tray.popup is not None:
                    self.tray._dismiss()

            self.root.after(120, close_window)
        if not wake_audio:
            self.root.after(140 if open_window else 10, lambda: (folder / "ready").touch())
        self.root.after(int(seconds * 1000) + 20000, self.quit)

    app.App.__init__ = measured_init
    args = ["--config", str(profile)]
    if hasattr(app.App, "start_surface"):
        args.append("--sign-in")
    return app.main(args)


def setup_wake(folder, wav, model):
    import wave
    import wake
    import wake_cli

    with wave.open(str(wav), "rb") as source:
        if (source.getframerate(), source.getnchannels(), source.getsampwidth()) != (16000, 1, 2):
            raise ValueError("Use 16 kHz mono PCM16 audio")
        pcm = source.readframes(source.getnframes())
    frames = [pcm[i:i + 1024] for i in range(0, len(pcm) - 1023, 1024)]
    if not frames:
        raise ValueError("Audio file must contain at least one full frame")
    wake.save_grant(folder, True)
    wake_cli.profile_root = lambda: folder
    wake_cli.options = wake.Options

    class FileInput:
        def __init__(self, _device):
            self.started = time.monotonic()
            self.delivered = 0
            (folder / "ready").touch()

        def drain(self):
            total = int((time.monotonic() - self.started) / 0.032)
            result = [frames[i % len(frames)] for i in range(self.delivered, total)]
            self.delivered = total
            return result

        def close(self):
            pass

        def discard(self, _active):
            pass

    monitor = wake.Monitor
    capture = partial(wake.Capture, cue=lambda: None)
    wake.Monitor = lambda *a, **kw: monitor(*a, microphone=FileInput, capture=capture, **kw)
    wake_cli.offer = lambda *_: None  # Measure listening; never route a detected fixture phrase.
    if model:
        import wake_model

        if not wake_model.ready(model):
            raise ValueError("Supply a directory containing the pinned keyword model files")
        for name in wake_model.FILES:
            shutil.copyfile(model / name, wake.directory(folder) / name)
    else:
        # Exercise file-fed capture and guards while reporting that inference
        # is absent. No model downloads or device access.
        wake.Spotter = lambda *_: SimpleNamespace(feed=lambda _: None, reset=lambda: None)


def snapshot(pid):
    """Windows kernel process counters and thread dispatches (wake-up proxy)."""
    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    kernel.OpenProcess.restype = w.HANDLE
    handle = kernel.OpenProcess(0x0400 | 0x0010, False, pid)
    if not handle:
        raise c.WinError(c.get_last_error())
    ft = c.c_uint64
    memory = (c.c_size_t * 10)()
    memory[0] = c.sizeof(memory)
    io = (ft * 6)()
    times = (ft * 4)()
    handles = w.DWORD()
    for name, args in (("GetProcessTimes", [w.HANDLE] + [c.c_void_p] * 4),
                       ("GetProcessIoCounters", [w.HANDLE, c.c_void_p]),
                       ("GetProcessHandleCount", [w.HANDLE, c.POINTER(w.DWORD)]),
                       ("CloseHandle", [w.HANDLE])):
        getattr(kernel, name).argtypes = args
    psapi = c.WinDLL("psapi", use_last_error=True)
    psapi.GetProcessMemoryInfo.argtypes = [w.HANDLE, c.c_void_p, w.DWORD]
    try:
        if not (kernel.GetProcessTimes(handle, *(c.byref(times, i * 8) for i in range(4)))
                and kernel.GetProcessIoCounters(handle, io)
                and kernel.GetProcessHandleCount(handle, c.byref(handles))
                and psapi.GetProcessMemoryInfo(handle, memory, c.sizeof(memory))):
            raise c.WinError(c.get_last_error())
    finally:
        kernel.CloseHandle(handle)
    dispatches = thread_dispatches(pid)
    return {"cpu_s": (times[2] + times[3]) / 1e7, "write_ops": io[1],
            "write_bytes": io[4], "working_set_mib": memory[2] / 2**20,
            "private_mib": memory[9] / 2**20, "handles": handles.value,
            "threads": len(dispatches), "dispatches": dispatches}


def thread_dispatches(pid):
    query = c.WinDLL("ntdll").NtQuerySystemInformation
    query.argtypes = [w.ULONG, c.c_void_p, w.ULONG, c.POINTER(w.ULONG)]
    size = w.ULONG(1024 * 1024)
    while size.value <= 64 * 1024 * 1024:
        buffer = c.create_string_buffer(size.value)
        status = query(5, buffer, size.value, c.byref(size))
        if status == 0:
            break
        if status != -1073741820:  # STATUS_INFO_LENGTH_MISMATCH
            raise OSError(f"NtQuerySystemInformation: {status:#x}")
        size.value += 65536
    else:
        raise OSError("Process list too large")
    address = c.addressof(buffer)
    while True:
        next_entry = w.ULONG.from_address(address).value
        if c.c_size_t.from_address(address + 80).value == pid:
            count = w.ULONG.from_address(address + 4).value
            row = address + 256
            return {c.c_size_t.from_address(row + i * 80 + 48).value:
                    w.ULONG.from_address(row + i * 80 + 64).value for i in range(count)}
        if not next_entry:
            raise RuntimeError(f"Process {pid} exited")
        address += next_entry


@contextmanager
def isolated_child(command, **options):
    if command[0] == sys.executable and sys._base_executable != sys.executable:
        # Keep the venv but own the interpreter's handle directly, without the Windows venv redirector.
        options["env"] = dict(options.get("env", os.environ), __PYVENV_LAUNCHER__=sys.executable)
        command = [sys._base_executable, *command[1:]]
    with subprocess.Popen(command, creationflags=subprocess.CREATE_NO_WINDOW, **options) as child:
        try:
            yield child
        finally:
            if child.poll() is None:
                child.kill()  # Terminate this child by its handle, without signalling the console.
            child.wait()


def run(args):
    with tempfile.TemporaryDirectory(prefix="hearwire-tray-perf-") as temp, ExitStack() as cleanup:
        folder = Path(temp)
        hub = ThreadingHTTPServer(("127.0.0.1", 0), FakeHub)
        cleanup.callback(hub.server_close)
        worker = threading.Thread(target=hub.serve_forever, daemon=True)
        STOP.clear()
        worker.start()
        cleanup.callback(worker.join)
        cleanup.callback(hub.shutdown)
        cleanup.callback(STOP.set)
        url = f"http://127.0.0.1:{hub.server_port}"
        command = ([str(args.native), url, TOKEN, str(folder), str(args.seconds)] if args.native
                   else [sys.executable, __file__, "--child", str(folder / "tray.json"),
                         "--url", url, "--seconds", str(args.seconds), "--source", str(args.source.resolve())])
        if args.wake_audio:
            command.extend(["--wake-audio", str(args.wake_audio.resolve())])
        if args.wake_model:
            command.extend(["--wake-model", str(args.wake_model.resolve())])
        if args.open_window:
            command.append("--open-window")
        env = dict(os.environ, HEARWIRE_DISCOVERY_HOME=temp, LOCALAPPDATA=temp)
        start = time.perf_counter()
        with isolated_child(command, cwd=ROOT, env=env) as child:
            window = None
            try:
                for marker in ("icon", "ready"):
                    while not (folder / marker).exists():
                        if child.poll() is not None or time.perf_counter() - start > 12:
                            raise RuntimeError(f"Tray failed to report {marker}")
                        time.sleep(0.02)
                icon, pid, *window_id = (folder / "icon").read_text().split()
                if int(pid) != child.pid:
                    raise RuntimeError("Unexpected PID in the fixture's icon marker")
                window = int(window_id[0]) if window_id else None
                begin = snapshot(child.pid)
                measured = time.perf_counter()
                time.sleep(args.seconds)
                end = snapshot(child.pid)
                elapsed = time.perf_counter() - measured
                cpu = (end["cpu_s"] - begin["cpu_s"]) * 100 / elapsed
                writes = (end["write_ops"] - begin["write_ops"]) * 60 / elapsed
                dispatches = sum(value - begin["dispatches"].get(key, 0)
                                 for key, value in end.pop("dispatches").items())
                end["write_ops"] -= begin["write_ops"]
                end["write_bytes"] -= begin["write_bytes"]
                return dict(end, icon_ms=round((float(icon) - start) * 1000, 1),
                            seconds=round(elapsed, 2), cpu_percent_one_core=round(cpu, 4),
                            write_ops_per_minute=round(writes, 3),
                            dispatches_per_second=round(dispatches / elapsed, 3),
                            wake_fixture="real" if args.wake_model else "stub" if args.wake_audio else "off",
                            opened_window=args.open_window)
            finally:
                STOP.set()
                (folder / "quit").touch()
                if window and child.poll() is None:
                    user = c.windll.user32
                    owner = w.DWORD()
                    user.GetWindowThreadProcessId.argtypes = [w.HWND, c.POINTER(w.DWORD)]
                    user.GetWindowThreadProcessId(window, c.byref(owner))
                    if owner.value == child.pid:
                        user.PostMessageW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
                        user.PostMessageW(window, BENCHMARK_QUIT, 0, 0)
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pass  # The child context owns forced termination and reaping.


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=float, default=600)
    parser.add_argument("--wake-audio", type=Path)
    parser.add_argument("--wake-model", type=Path, help="Use an existing pinned model directory; otherwise use a stub")
    parser.add_argument("--open-window", action="store_true", help="Open and close Home before measuring")
    parser.add_argument("--source", type=Path, default=ROOT, help="Use a specific checkout (e.g. baseline)")
    parser.add_argument("--native", type=Path)
    parser.add_argument("--child", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--url", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if (args.seconds <= 0 or (args.native and (args.wake_audio or args.open_window))
            or (args.wake_model and not args.wake_audio) or (args.open_window and args.wake_audio)):
        parser.error("Choose a positive sample duration and one client/mode")
    if not sys.platform == "win32" or c.sizeof(c.c_void_p) != 8:
        parser.error("Requires 64-bit Windows Python")
    if args.child:
        sys.exit(tray_child(args.child, args.seconds, args.url, args.wake_audio, args.wake_model,
                            args.open_window, args.source))
    print(json.dumps(run(args), indent=2))
