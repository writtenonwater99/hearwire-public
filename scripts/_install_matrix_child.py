"""Child-process boundaries for install_matrix.py, copied as sitecustomize.py.

Only the harness loads this module. Keep the real installer, CLI, hook and
synthesizer in the loop. Substitute the desktop service and audio device.
"""
import ctypes.util
import os
from pathlib import Path
import subprocess
import sys
import time
from types import ModuleType, SimpleNamespace
from urllib.error import URLError


ROOT = Path(os.environ["HW_MATRIX_CHECKOUT"])
STATE = Path(os.environ["HW_MATRIX_STATE"])
SCENARIO = os.environ.get("HW_MATRIX_SCENARIO")
SERVICE = STATE / "speaker-process"
CAPTURE = STATE / "audio.f32"
ENTRY = Path(sys.argv[0]).stem


def stop_speaker():
    if not SERVICE.exists():
        return
    (ROOT / "stop").touch()
    deadline = time.monotonic() + 30
    while SERVICE.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    if SERVICE.exists():
        raise RuntimeError("Test speaker failed to stop")
    (ROOT / "stop").unlink(missing_ok=True)
    (ROOT / "heartbeat").unlink(missing_ok=True)


def services(name, script, uninstall):
    if name != "speaker":
        if uninstall and name in ("relay", "background fx"):
            return
        raise RuntimeError(f"Unexpected matrix service: {name}")
    stop_speaker()
    if not uninstall:
        SERVICE.touch()
        with (STATE / "speaker-console.log").open("ab") as log:
            try:
                subprocess.Popen(
                    [sys.executable, "-B", __file__, str(ROOT / script)],
                    cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                    start_new_session=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except BaseException:
                SERVICE.unlink(missing_ok=True)
                raise


DEVICE = {"name": "Install matrix capture", "max_output_channels": 2,
          "hostapi": 0, "default_samplerate": 24000}


def query_devices(device=None, kind=None):
    if SCENARIO == "no-audio":
        if device is None and kind is None:
            return []
        raise RuntimeError("No playback devices reported by the test backend")
    return [DEVICE] if device is None and kind is None else DEVICE


class CaptureStream:
    def __init__(self, *, samplerate, channels, dtype, **kwargs):
        if samplerate != 24000 or channels != 1 or dtype != "float32":
            raise ValueError("Unexpected test audio format")

    def start(self):
        pass

    def stop(self):
        pass

    def close(self):
        pass

    def write(self, samples):
        with CAPTURE.open("ab") as stream:
            stream.write(samples.astype("<f4", copy=False).tobytes())


def capture_output():
    audio = ModuleType("sounddevice")
    audio.query_devices = query_devices
    audio.query_hostapis = lambda: [{"name": "Capture", "default_output_device": 0}]
    audio.OutputStream = CaptureStream
    audio.default = SimpleNamespace(device=(-1, 0), hostapi=0)
    audio._terminate = audio._initialize = lambda: None
    sys.modules["sounddevice"] = audio

    # The hosted runner need not have PortAudio when its PCM sink is substituted.
    find_library = ctypes.util.find_library
    ctypes.util.find_library = lambda name: "capture" if name == "portaudio" else find_library(name)


def patch_diagnostics():
    """Model the status of the owned foreground child and an offline SSH failure."""
    import diagnostics

    probe = diagnostics.probe

    def matrix_probe(argv, **kwargs):
        command = Path(argv[0]).stem.lower()
        labels = {"Hearwire speaker", "hearwire-speaker", f"gui/{getattr(os, 'getuid', lambda: 0)()}/hearwire-speaker"}
        if command in ("schtasks", "launchctl", "systemctl") and labels.intersection(argv):
            return SERVICE.exists(), str(ROOT)
        if command == "ssh" and SCENARIO == "hub-unreachable":
            return False, "ssh: connect to host matrix.invalid port 22: Connection timed out"
        return probe(argv, **kwargs)

    diagnostics.probe = matrix_probe
    diagnostics.installer.systemd_session = lambda: False
    if SCENARIO == "occupied-port":
        diagnostics.hub_port_occupied = lambda: True
    if SCENARIO == "unsafe-acl":
        import windows_acl

        windows_acl.check_path = lambda path, **kwargs: False


def patch_entry(frame, event, arg):
    if (event != "call" or frame.f_globals.get("__name__") not in {"__main__", "hearwire"}
            or frame.f_code.co_name != "main"):
        return
    sys.settrace(None)
    namespace = frame.f_globals
    if ENTRY == "install_user":
        namespace["services"] = services
        if SCENARIO == "blocked-model":
            import verified_download

            def denied(url, timeout):
                raise URLError("release download blocked by the test proxy")

            verified_download.urlopen = denied
    elif ENTRY == "speaker":
        # Avoid host audio sessions and the desktop's shared Windows mutex.
        namespace["_single_instance"] = lambda: True
        namespace["Ducker"] = lambda *args: SimpleNamespace(
            hold=lambda: None, release=lambda **options: None, retry_repair=lambda: None)
        namespace["Speaker"]._default_out_id = lambda self: None
    elif ENTRY == "hearwire":
        patch_diagnostics()


def guard(event, arguments):
    if event == "subprocess.Popen":
        executable, command_line = arguments[:2]
        if executable is None:
            executable = (command_line.split('"', 2)[1] if command_line.startswith('"')
                          else command_line.split(maxsplit=1)[0])
        executable = Path(os.fsdecode(executable)).stem.lower()
        if executable in {"ssh", "wsl", "schtasks", "launchctl", "systemctl", "tailscale", "cmd"}:
            raise PermissionError(f"Install matrix blocked host command: {executable}")
    model_download = ENTRY == "install_user" and SCENARIO != "blocked-model"
    if event in {"socket.connect", "socket.getaddrinfo"} and not model_download:
        raise PermissionError("Install matrix blocked runtime network access")


def setup():
    if ENTRY not in {"install_user", "speaker", "hearwire", "speak", "codex"}:
        return
    if Path.home() != Path(os.environ["HOME"]) or Path.cwd() != ROOT or ROOT.parent != STATE.parent:
        raise RuntimeError("Expected an isolated home and checkout")
    (STATE / "instrumented").touch()
    capture_output()
    sys.addaudithook(guard)
    if ENTRY in {"install_user", "speaker", "hearwire"}:
        sys.settrace(patch_entry)


try:
    setup()
except BaseException as exc:
    # Python normally logs and ignores exceptions from sitecustomize. Fail closed.
    print(f"Install matrix isolation failed: {exc}", file=sys.stderr, flush=True)
    os._exit(125)


if __name__ == "__main__":
    # A native library can exit without running Python's atexit handlers.
    try:
        sys.exit(subprocess.run([sys.executable, "-B", sys.argv[1], "run"], check=False).returncode)
    finally:
        SERVICE.unlink(missing_ok=True)
