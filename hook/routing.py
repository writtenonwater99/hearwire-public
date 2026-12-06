"""Shared configuration for a POSIX SSH hub.

Every hook imports this module, so it never raises: a broken config.local.json or an unusable
hub value disables the hub (speech stays local) and leaves the reason in `error` for
`hearwire doctor` and the hook log. The hub values end up inside an SSH command line, so they
are restricted to characters that no shell treats specially and may not start with a dash.
"""
import json
import os
import re
import socket
import subprocess
import sys
from pathlib import Path, PureWindowsPath

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "core") not in sys.path:   # the checkout's Python modules live in core/
    sys.path.insert(0, str(ROOT / "core"))
local = Path(os.environ.get("HEARWIRE_CONFIG") or ROOT / "config.local.json")   # override: tests
HOST_RE = re.compile(r"[A-Za-z0-9_][\w.@-]*", re.ASCII)
DEVICE_RE = re.compile(r"[\w][\w.-]*", re.ASCII)
DIRECTORY_RE = re.compile(r"[\w./][\w./-]*", re.ASCII)


def windows_hub_directory(directory):
    if not isinstance(directory, str) or any(ord(char) < 32 or char in '<>:"|?*' for char in directory):
        return False
    path = PureWindowsPath(directory)
    return not path.anchor and bool(path.parts) and all(
        not part.endswith((' ', '.')) and not PureWindowsPath(part).is_reserved() for part in path.parts
    )


def check(host="", device="x", directory=".hearwire", *, windows_local=False):
    """The reason these hub values are unusable, or "" when they are fine."""
    if host and not (isinstance(host, str) and HOST_RE.fullmatch(host)):
        return "hub must be an SSH alias or user@hostname (letters, digits, . _ @ -)"
    if not (isinstance(device, str) and DEVICE_RE.fullmatch(device) and len(device) <= 120
            and device not in ("muted", "unassigned")):
        return "device must be one name without spaces (letters, digits, . _ -)"
    if windows_local and not host:
        if not windows_hub_directory(device):
            return "device must be a usable Windows file name"
        if not windows_hub_directory(directory):
            return "hub_directory must be a Windows directory relative to the home folder"
    elif not (isinstance(directory, str) and DIRECTORY_RE.fullmatch(directory)):
        return "hub_directory must be a simple absolute or home-relative POSIX path"
    return ""


def machine_platform():
    return {"darwin": "macos", "win32": "windows"}.get(sys.platform, "linux")


def machine_form():
    """laptop when a system battery is present, else desktop. Never raises: a guess is fine."""
    try:
        return _battery_form()
    except Exception:
        return "desktop"


def _battery_form():
    if sys.platform == "win32":
        import ctypes
        power = (ctypes.c_ubyte * 12)()
        windll = getattr(ctypes, "windll", None)     # absent when a test fakes win32 elsewhere
        if windll and windll.kernel32.GetSystemPowerStatus(power) and power[1] not in (128, 255):
            return "laptop"
    elif sys.platform == "darwin":
        result = subprocess.run(["pmset", "-g", "batt"], capture_output=True)
        if b"InternalBattery" in result.stdout:
            return "laptop"
    else:
        for path in Path("/sys/class/power_supply").glob("*/type"):
            try:
                scope = path.with_name("scope")
                if path.read_text().strip() == "Battery" and not (scope.exists() and scope.read_text().strip() == "Device"):
                    return "laptop"
            except OSError:
                continue
    return "desktop"


def default_device():
    return re.sub(r"[^\w.-]", "-", socket.gethostname(), flags=re.ASCII).strip("-") or "device"


def hub_speaker(settings):
    return bool(settings.get("hub_serve") and settings.get("hub_local_speaker") is True)


def local_identity(settings, device):
    machine = settings.get("machine") or default_device()
    origin = machine if settings.get("hub_serve") and not hub_speaker(settings) else device
    return origin, machine


def spoken_openings_config(cfg=None):
    """Return (mode, explicit_threads) where mode is 'auto', 'list', or 'off'.

    Defaults to 'auto' when neither 'spoken_openings' nor 'spoken_opening_threads' is set.
    Honors an explicit 'spoken_opening_threads' list for backward compatibility.
    """
    cfg = settings if cfg is None else cfg
    mode = cfg.get("spoken_openings")
    if mode in ("off", False):
        return "off", set()
    if "spoken_opening_threads" in cfg:
        raw = cfg["spoken_opening_threads"]
        if isinstance(raw, list):
            return "list", {tid for tid in raw if isinstance(tid, str)}
        if mode == "auto":
            return "auto", set()
        return "off", set()
    return "auto", set()


def load(path=None, env=None):
    """(settings, host, device, directory, error) from config.local.json and the environment."""
    path = local if path is None else path
    env = os.environ if env is None else env
    settings, error = {}, ""
    try:
        if os.path.exists(path):
            with open(path, encoding="utf-8-sig") as f:
                settings = json.load(f)
            if not isinstance(settings, dict):
                raise ValueError("expected a JSON object")
    except (OSError, ValueError) as e:
        settings, error = {}, f"config.local.json is unreadable ({e}); hub disabled"
    host = env.get("HEARWIRE_RELAY_HOST", settings.get("hub") or "")
    device = env.get("HEARWIRE_RELAY_ME", settings.get("device") or default_device())
    directory = settings.get("hub_directory") or ".hearwire"
    windows_local = sys.platform == "win32" and hub_speaker(settings)
    problem = check(host, device, directory, windows_local=windows_local)
    if problem:
        error = error or problem + "; hub disabled"
        host, directory = "", ".hearwire"
        if check(device=device, windows_local=windows_local):
            device = default_device()
    return settings, host, device, directory, error


settings, host, device, directory, error = load()
