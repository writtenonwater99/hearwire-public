"""Full-stack Hearwire post-install and uninstall helpers (STT, desktop apps, and Windows CLI shim).

Invoked by install.ps1 and install.sh after core environment/service provisioning so a single
install command sets up all of Hearwire on Windows, macOS, and Linux without admin rights.
"""
from __future__ import annotations

if __name__ == "__main__":  # run by path from core/: hook/ and desktop/ live at the checkout root
    import sys as _sys
    from os.path import abspath as _abspath, dirname as _dirname
    if _dirname(_dirname(_abspath(__file__))) not in _sys.path:
        _sys.path.insert(1, _dirname(_dirname(_abspath(__file__))))
import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import plistlib
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.error import URLError
from urllib.request import Request, build_opener

import install_paths as paths
from install_paths import Problem, atomic

ROOT = Path(__file__).resolve().parents[1]

PSF_PYTHON_VERSION = "3.14.10"
PSF_PYTHON_URL = f"https://www.python.org/ftp/python/{PSF_PYTHON_VERSION}/python-{PSF_PYTHON_VERSION}-amd64.exe"
PSF_PYTHON_SIZE = 33_498_520
PSF_PYTHON_SHA256 = "92480239264744fe0386a1bd8275786fefa126e3129e56a68e22b52c73329965"
PSF_SIGNER_PREFIX = "CN=Python Software Foundation,"

MAC_EXECUTABLE_NAME = "HearwireMac"
MAC_GGML_MODEL_FILENAME = "ggml-small.en-q5_1.bin"
MAC_GGML_MODEL_URL = f"https://huggingface.co/ggerganov/whisper.cpp/resolve/main/{MAC_GGML_MODEL_FILENAME}"
MAC_GGML_MODEL_SIZE = 190_098_681
MAC_GGML_MODEL_SHA256 = "bfdff4894dcb76bbf647d56263ea2a96645423f1669176f4844a1bf8e478ad30"

DOWNLOAD_USER_AGENT = "Hearwire-voice-download"

MODERN_DEFAULTS = (
    ("spoken_openings", "auto"),
    ("voice_shaper", "adaptive"),
    ("voice_router", "smart"),
    ("voice_cooldown_seconds", 2.5),
)

LOCAL_HUB_URL = "http://127.0.0.1:3790"
LOCAL_DESKTOP_TOKEN_NAME = "Local Desktop App"
LOCAL_DESKTOP_BOOTSTRAP = "local-desktop-bootstrap.json"

SAC_BLOCK_PHRASES = (
    "Application Control policy has blocked",
    "blocked by Smart App Control",
    "WinError 4551",
)


def say_default(message: str) -> None:
    print(message, flush=True)


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _is_offline() -> bool:
    return _env_truthy("UV_OFFLINE") or _env_truthy("HF_HUB_OFFLINE")


def _no_launch_app() -> bool:
    return _env_truthy("HEARWIRE_NO_LAUNCH_APP") or bool(os.environ.get("HW_MATRIX_STATE"))


def _is_sac_blocked(returncode: int, stderr: str) -> bool:
    if returncode in (4551, -2147020745):
        return True
    return any(phrase.lower() in (stderr or "").lower() for phrase in SAC_BLOCK_PHRASES)


def _is_sac_blocked_exc(exc: BaseException) -> bool:
    if isinstance(exc, OSError) and getattr(exc, "winerror", None) == 4551:
        return True
    return any(phrase.lower() in str(exc).lower() for phrase in SAC_BLOCK_PHRASES)


def ensure_windows_cli_wrappers(checkout: Path, *, say=say_default) -> None:
    """Replace uv's unsigned Windows .exe script stubs with a cmd wrapper that runs python.exe."""
    if sys.platform != "win32":
        return
    scripts_dir = Path(checkout) / ".venv" / "Scripts"
    python_exe = scripts_dir / "python.exe"
    if not python_exe.is_file():
        return
    for stub in ("hearwire.exe", "hearwire-tray.exe"):
        candidate = scripts_dir / stub
        paths.inspect(candidate)
        if candidate.is_file():
            try:
                paths.unlink(candidate)
            except PermissionError:
                say(f"Note: {stub} is currently in use and could not be removed; continuing.")
    cmd_wrapper = scripts_dir / "hearwire.cmd"
    paths.inspect(cmd_wrapper)
    body = '@echo off\r\n"%~dp0python.exe" -B "%~dp0..\\..\\hearwire.py" %*\r\n'
    atomic(cmd_wrapper, body.encode("ascii"))


def apply_modern_defaults(checkout: Path) -> None:
    """Populate modern voice defaults in config.local.json without overwriting user choices."""
    config_path = Path(checkout) / "config.local.json"
    if not config_path.is_file():
        return
    from settings_lock import settings_lock

    with settings_lock(config_path):
        raw = paths.read_bytes(config_path, default=b"{}")
        data = json.loads(raw.decode("utf-8-sig"))
        if not isinstance(data, dict):
            return
        if data.get("local_speaker") is False and not data.get("hub_serve"):
            return
        changed = False
        for key, value in MODERN_DEFAULTS:
            if key not in data:
                data[key] = value
                changed = True
        if data.get("hub_serve") is True and data.get("hub_local_speaker") is True and not data.get("hub"):
            device = data.get("device")
            if isinstance(device, str) and device:
                for scope_key in ("desktop_voice_settings", "t3_desktop_devices"):
                    if scope_key not in data:
                        data[scope_key] = [device]
                        changed = True
        if changed:
            atomic(config_path, (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))


def provision_local_desktop_pairing(
    checkout: Path,
    *,
    hub_root: Path | None = None,
    tray_config: Path | None = None,
    platform_override: str | None = None,
    say=say_default,
) -> dict | None:
    """Auto-provision a loopback (127.0.0.1:3790) desktop token for single-machine hub+speaker installs."""
    config_path = Path(checkout) / "config.local.json"
    if not config_path.is_file():
        return None
    try:
        saved = json.loads(paths.read_bytes(config_path).decode("utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(saved, dict):
        return None
    if not (saved.get("hub_serve") is True and saved.get("hub_local_speaker") is True and not saved.get("hub")):
        return None

    import hub_store

    device = saved.get("device")
    if not isinstance(device, str) or not hub_store.ID.fullmatch(device):
        return None
    raw_form = saved.get("device_form")
    form = raw_form if raw_form in ("laptop", "desktop") else "desktop"
    directory = saved.get("hub_directory") or ".hearwire"
    base_home = Path(os.environ.get("HEARWIRE_DISCOVERY_HOME") or Path.home())
    root = Path(hub_root) if hub_root is not None else (base_home / directory)
    if not (root / "devices.json").is_file():
        return None
    if not any(row.get("id") == device and row.get("transport") == "local" for row in hub_store.records(root)):
        return None

    target_platform = platform_override or sys.platform
    if target_platform == "win32":
        if tray_config is None:
            tray_config = _windows_profile_folder("LOCALAPPDATA") / "Hearwire" / "tray.json"
        if str(checkout) not in sys.path:
            sys.path.insert(0, str(checkout))
        from desktop.windows.backend import LegacyPairing, load_settings, load_token, save_pairing

        existing_settings: dict = {}
        if tray_config.is_file():
            existing_settings = load_settings(tray_config)
            existing_url = existing_settings.get("url") or existing_settings.get("hub_url")
            if existing_settings.get("mode") == "remote" or (existing_url and existing_url != LOCAL_HUB_URL):
                return None
            if existing_url == LOCAL_HUB_URL:
                try:
                    existing_token = load_token(tray_config)
                except LegacyPairing:
                    existing_token = ""
                if existing_token:
                    digest = hashlib.sha256(existing_token.encode()).hexdigest()
                    entries = hub_store.token_registry(root / "tokens.json")
                    if digest in entries and entries[digest].get("device") == device:
                        return {"url": LOCAL_HUB_URL, "device": device, "reused": True}

        with hub_store.locked(root):
            entries = hub_store.token_registry(root / "tokens.json")
            entries = {k: v for k, v in entries.items() if v.get("name") != LOCAL_DESKTOP_TOKEN_NAME}
            token = secrets.token_urlsafe(32)
            digest = hashlib.sha256(token.encode()).hexdigest()
            entries[digest] = {
                "name": LOCAL_DESKTOP_TOKEN_NAME,
                "device": device,
                "form": form,
                "created": hub_store.iso(time.time()),
            }
            hub_store.write(root / "tokens.json", json.dumps(entries), private=True)

        merged_settings = dict(existing_settings, mode="local", url=LOCAL_HUB_URL, device=device)
        merged_settings.pop("hub_url", None)
        save_pairing(tray_config, merged_settings, token)
        say(f"Auto-paired Windows Tray to local Hearwire hub ({LOCAL_HUB_URL}).")
        return {"url": LOCAL_HUB_URL, "device": device, "reused": False}

    if target_platform == "darwin":
        bootstrap_path = root / LOCAL_DESKTOP_BOOTSTRAP
        paths.inspect(bootstrap_path)
        with hub_store.locked(root):
            entries = hub_store.token_registry(root / "tokens.json")
            if any(v.get("name") == LOCAL_DESKTOP_TOKEN_NAME and v.get("device") == device for v in entries.values()):
                return {"url": LOCAL_HUB_URL, "device": device, "reused": True}
            token = secrets.token_urlsafe(32)
            digest = hashlib.sha256(token.encode()).hexdigest()
            entries[digest] = {
                "name": LOCAL_DESKTOP_TOKEN_NAME,
                "device": device,
                "form": form,
                "created": hub_store.iso(time.time()),
            }
            hub_store.write(root / "tokens.json", json.dumps(entries), private=True)
            hub_store.write(
                bootstrap_path,
                json.dumps({"url": LOCAL_HUB_URL, "token": token}) + "\n",
                private=True,
            )
        say(f"Prepared one-time local loopback pairing for Hearwire.app ({LOCAL_HUB_URL}).")
        return {"url": LOCAL_HUB_URL, "device": device, "bootstrap": str(bootstrap_path), "reused": False}

    return None


# Sent on stdin so an installer can provision a hub running an earlier Core release.
_REMOTE_DESKTOP_PAIRING = """\
import hashlib
import json
from pathlib import Path
import secrets
import sys
import time

sys.path.insert(0, "core")  # newer checkouts keep these modules in core/; older ones at the root
import hub_store
from pairing_url import checked_url

device, form = sys.argv[1:]
config = json.loads(Path("config.local.json").read_text(encoding="utf-8-sig"))
url = checked_url(config.get("hub_url"), require_remote=True)
root = Path.home() / (config.get("hub_directory") or ".hearwire")
name = f"{device} Desktop App"
path = root / "tokens.json"
with hub_store.locked(root):
    entries = hub_store.token_registry(path)
    entries = {key: row for key, row in entries.items()
               if (row.get("device"), row.get("name")) != (device, name)}
    token = secrets.token_urlsafe(32)
    entries[hashlib.sha256(token.encode()).hexdigest()] = dict(
        device=device, name=name, form=form, created=hub_store.iso(time.time()))
    payload = json.dumps(entries)
    if len(payload.encode()) > hub_store.TOKEN_REGISTRY_MAX:
        raise ValueError("device token registry is full")
    hub_store.write(path, payload, private=True)
print(json.dumps(dict(url=url, token=token)))
"""


def _remote_desktop_credentials(host, device, form):
    from pairing_url import checked_url
    from relay_client import ISOLATION

    # device is a validated hub_store.ID and form is one of two fixed words.
    command = ('cd "$HOME/hearwire" || exit 1; py=python3; '
               'if [ -x .venv/bin/python ]; then py=.venv/bin/python; fi; '
               f'exec "$py" - {device} {form}')
    response = subprocess.run(
        ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
         "-o", "StrictHostKeyChecking=yes", *ISOLATION, "--", host, command],
        input=_REMOTE_DESKTOP_PAIRING.encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        check=True, timeout=25,
    )
    data = json.loads(response.stdout)
    if not isinstance(data, dict) or not isinstance(data.get("token"), str) or not data["token"].strip():
        raise ValueError("missing desktop credentials")
    return checked_url(data.get("url"), require_remote=True), data["token"]


def _pair_remote_desktop(saved, target_platform, tray_config, say):
    import hub_store
    from hook.routing import HOST_RE

    host, device = saved.get("hub"), saved.get("device")
    if (saved.get("hub_locked_down") or not isinstance(host, str) or not HOST_RE.fullmatch(host)
            or not isinstance(device, str) or not hub_store.ID.fullmatch(device)):
        return None
    form = "laptop" if saved.get("device_form") == "laptop" else "desktop"

    if target_platform == "darwin":
        home = Path(os.environ.get("HEARWIRE_DISCOVERY_HOME") or Path.home())
        pairing = paths.inspect(home / "Library/Application Support/Hearwire/pairing.json")
        if pairing and pairing.st_size:
            return {"device": device, "reused": True}
        bootstrap = home / ".hearwire/desktop-bootstrap.json"
        paths.inspect(bootstrap)
    else:
        from desktop.windows.backend import load_settings, load_token, save_pairing
        from pairing_url import checked_url

        if tray_config is None:
            tray_config = _windows_profile_folder("LOCALAPPDATA") / "Hearwire" / "tray.json"
        settings = load_settings(tray_config)
        existing_url = settings.get("url") or settings.get("hub_url")
        if isinstance(existing_url, str):
            try:
                checked_url(existing_url.removesuffix("/"), require_remote=True)
            except ValueError:
                pass  # A loopback pairing (legacy or bound) is replaced when joining a remote hub.
            else:
                if load_token(tray_config):
                    return {"url": existing_url, "device": settings.get("device"), "reused": True}

    url, token = _remote_desktop_credentials(host, device, form)
    if target_platform == "darwin":
        with paths.staged_file(bootstrap, preserve_mode=False) as output:
            output.write((json.dumps({"url": url, "token": token}) + "\n").encode())
        say(f"Prepared remote pairing for Hearwire.app ({url}).")
    else:
        settings.update(mode="remote", url=url, device=device)
        settings.pop("hub_url", None)
        save_pairing(tray_config, settings, token)
        say(f"Auto-paired Windows Tray to the Hearwire hub ({url}).")
    return {"url": url, "device": device, "reused": False}


def provision_remote_desktop_pairing(
    checkout: Path, *, tray_config: Path | None = None, platform_override: str | None = None, say=say_default,
) -> dict | None:
    """Use the relay owner's SSH access to pair a remote-hub desktop installation."""
    from settings_lock import settings_lock

    target_platform = platform_override or sys.platform
    config = Path(checkout) / "config.local.json"
    try:
        if target_platform not in ("darwin", "win32") or not config.is_file():
            return None
        # Serialize installers through the local save, and honor lock-down edits before minting.
        with settings_lock(config):
            saved = json.loads(paths.read_bytes(config).decode("utf-8-sig"))
            if isinstance(saved, dict):
                return _pair_remote_desktop(saved, target_platform, tray_config, say)
    except Exception:
        # Neither SSH diagnostics nor backend exceptions should disclose pairing credentials.
        say("Automatic desktop pairing was unavailable. Use hearwire hub pair to pair manually.")
    return None


def install_english_stt(*, say=say_default) -> bool:
    """Install verified local English Whisper recognition (small.en) unless offline."""
    import language_packs

    try:
        language_packs.english_stt_path()
        say("Local English speech recognition (Whisper small.en): ready.")
        return True
    except FileNotFoundError:
        pass

    if _is_offline():
        say("Local English speech recognition skipped while offline; run `hearwire lang add en` when online.")
        return False

    try:
        say("Downloading local English speech recognition model (Whisper small.en, ~463 MiB)...")
        language_packs.install_pack("en")
        say("Local English speech recognition (Whisper small.en): installed.")
        return True
    except (OSError, ValueError, URLError, http.client.HTTPException) as exc:
        say(f"Local English speech recognition model unavailable right now ({exc}). "
            "Playback works; run `hearwire lang add en` later to retry.")
        return False


def _windows_profile_folder(env_name: str) -> Path:
    value = os.environ.get(env_name, "")
    if not value or not os.path.isabs(value) or value.startswith("\\\\"):
        raise Problem(f"Sign in to a standard Windows profile with a local {env_name} folder.")
    resolved = Path(os.path.abspath(value))
    paths.inspect(resolved, "dir")
    return resolved


def verify_psf_authenticode(*targets: Path) -> bool:
    """Return True iff every target file exists and carries a valid PSF Authenticode signature."""
    if sys.platform != "win32" or not targets:
        return False
    for target in targets:
        if not target.is_file():
            return False
        paths.inspect(target)
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        "$paths = $env:HW_SIG_PATHS -split '\\|'\n"
        "foreach ($p in $paths) {\n"
        "  $sig = Get-AuthenticodeSignature -LiteralPath $p\n"
        "  if ($sig.Status -ne 'Valid' -or -not $sig.SignerCertificate -or "
        "-not $sig.SignerCertificate.Subject.StartsWith($env:HW_SIG_PREFIX)) {\n"
        "    exit 1\n"
        "  }\n"
        "}\n"
        "exit 0\n"
    )
    powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    res = subprocess.run(
        [str(powershell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
        env=dict(os.environ, HW_SIG_PATHS="|".join(str(t) for t in targets), HW_SIG_PREFIX=PSF_SIGNER_PREFIX),
        capture_output=True,
        text=True,
        timeout=30,
    )
    return res.returncode == 0


def _stop_windows_tray(checkout: Path) -> None:
    if sys.platform != "win32":
        return
    launcher = str((Path(checkout) / "desktop/windows/launch.py").resolve())
    script = (
        "$all = @(Get-CimInstance Win32_Process -Filter \"Name = 'pythonw.exe' or Name = 'python.exe'\")\n"
        "foreach ($p in $all) {\n"
        "  if ($p.ProcessId -ne $PID -and $p.CommandLine -and "
        "$p.CommandLine.IndexOf($env:HW_TRAY_LAUNCHER, [StringComparison]::OrdinalIgnoreCase) -ge 0) {\n"
        "    Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue\n"
        "  }\n"
        "}\n"
    )
    powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    subprocess.run(
        [str(powershell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
        env=dict(os.environ, HW_TRAY_LAUNCHER=launcher),
        capture_output=True,
        timeout=20,
    )


def _quote_win_arg(value: str) -> str:
    return f'"{value}"' if " " in value else value


def _project_version(checkout: Path) -> str:
    try:
        import tomllib

        return tomllib.loads((checkout / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    except Exception:
        return "0.1.0"


def _run_psf_installer(args: list[str], say) -> bool:
    """Run one PSF installer pass. Return False when Smart App Control blocked it."""
    try:
        res = subprocess.run(args, capture_output=True, text=True, timeout=300)
    except OSError as exc:
        if _is_sac_blocked_exc(exc):
            say("Windows Application Control blocked the tray Python installer; stopping optional tray setup. "
                "Core speech remains active.")
            return False
        raise
    if _is_sac_blocked(res.returncode, res.stderr):
        say("Windows Application Control blocked the tray Python installer; stopping optional tray setup. "
            "Core speech remains active.")
        return False
    if res.returncode != 0:
        action = "repair" if "/repair" in args else "install"
        raise Problem(
            f"Could not {action} signed Python runtime for Windows Tray (exit {res.returncode}). "
            f"If Python {PSF_PYTHON_VERSION} is already installed elsewhere, repair or remove that per-user copy first."
        )
    return True


def _startup_opted_out(tray_config) -> bool:
    """True when the saved tray settings explicitly turned login startup off."""
    try:
        saved = json.loads(Path(tray_config).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(saved, dict) and saved.get("start_with_windows") is False


def install_windows_tray(checkout: Path, *, hub_configured: bool = False, say=say_default) -> bool:
    """Provision the PSF-signed Python runtime, locked tray dependencies, Start Menu shortcut, and tray config."""
    if sys.platform != "win32":
        return False
    from verified_download import download
    from windows_acl import harden_path
    import hub_store

    checkout = Path(checkout).resolve()
    local_data = _windows_profile_folder("LOCALAPPDATA")
    roaming_data = _windows_profile_folder("APPDATA")

    install_dir = local_data / "Programs" / "Hearwire Tray"
    runtime_dir = install_dir / f"Python-{PSF_PYTHON_VERSION}"
    python_exe = runtime_dir / "python.exe"
    pythonw_exe = runtime_dir / "pythonw.exe"
    tkinter_pyd = runtime_dir / "DLLs" / "_tkinter.pyd"
    profile_dir = local_data / "Hearwire"
    tray_config = profile_dir / "tray.json"
    programs_dir = roaming_data / "Microsoft" / "Windows" / "Start Menu" / "Programs"
    shortcut_link = programs_dir / "Hearwire Tray.lnk"
    startup_record = install_dir / "startup-command.txt"

    for folder in (install_dir, profile_dir, programs_dir):
        paths.inspect(folder, "dir")
    for file_path in (shortcut_link, startup_record, tray_config, Path(str(tray_config) + ".dpapi")):
        paths.inspect(file_path)

    _stop_windows_tray(checkout)

    paths.make_directory(install_dir)
    paths.make_directory(profile_dir)
    paths.make_directory(programs_dir)
    harden_path(install_dir)
    harden_path(profile_dir)

    if not verify_psf_authenticode(python_exe, pythonw_exe, tkinter_pyd):
        if _env_truthy("UV_OFFLINE"):
            say("Windows tray runtime skipped while offline.")
            return False
        say(f"Downloading signed Python {PSF_PYTHON_VERSION} runtime for Windows Tray ({PSF_PYTHON_SIZE // (1024 * 1024)} MiB)...")
        with tempfile.TemporaryDirectory(prefix="hw-psf-") as tmp:
            installer_exe = Path(tmp) / f"python-{PSF_PYTHON_VERSION}-amd64.exe"
            download(PSF_PYTHON_URL, installer_exe, sha256=PSF_PYTHON_SHA256,
                     size=PSF_PYTHON_SIZE, max_bytes=PSF_PYTHON_SIZE, timeout=180)
            if not verify_psf_authenticode(installer_exe):
                raise Problem("Downloaded Python runtime did not pass PSF Authenticode verification.")
            install_args = [
                str(installer_exe), "/quiet", "InstallAllUsers=0", f"TargetDir={runtime_dir}",
                "Include_tcltk=1", "Include_test=0", "Include_doc=0",
                "Include_launcher=0", "PrependPath=0", "Shortcuts=0", "AssociateFiles=0",
            ]
            if not _run_psf_installer(install_args, say):
                return False
            runtime_files = (python_exe, pythonw_exe, tkinter_pyd)
            if not all(f.is_file() for f in runtime_files):
                # Windows Installer can still have this exact version registered (for example after
                # the runtime folder was deleted by hand) and exit 0 without writing any files.
                say(f"Python {PSF_PYTHON_VERSION} runtime files are missing after install; repairing the registered copy...")
                if not _run_psf_installer([str(installer_exe), "/quiet", "/repair"], say):
                    return False
            missing = [str(f) for f in runtime_files if not f.is_file()]
            if missing:
                raise Problem(
                    f"The Python {PSF_PYTHON_VERSION} runtime files were not created at {runtime_dir} "
                    f"(missing: {', '.join(missing)}). If Python {PSF_PYTHON_VERSION} is registered at another "
                    "path, repair or uninstall that copy in Settings > Apps, then run the installer again."
                )
        if not verify_psf_authenticode(python_exe, pythonw_exe, tkinter_pyd):
            raise Problem("Installed Windows Tray Python runtime did not pass PSF Authenticode verification.")
        harden_path(runtime_dir)

    try:
        probe = subprocess.run(
            [
                str(python_exe), "-I", "-B", "-c",
                "import tkinter, PIL, sounddevice, soundfile, numpy, onnxruntime, faster_whisper, qrcode, cryptography",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except OSError as exc:
        if _is_sac_blocked_exc(exc):
            say("Windows Application Control blocked the tray Python runtime; stopping optional tray setup without retrying.")
            return False
        raise
    if _is_sac_blocked(probe.returncode, probe.stderr):
        say("Windows Application Control blocked a tray native module; stopping optional tray setup without retrying. "
            "Core speech remains active.")
        return False

    if probe.returncode != 0:
        uv = shutil.which("uv")
        if not uv:
            raise Problem("uv is required on PATH to install locked Windows Tray packages.")
        lock_file = checkout / "core" / "locales" / "tray-win32.lock"
        say("Installing locked Windows Tray packages into signed runtime...")
        sync = subprocess.run(
            [uv, "pip", "install", "--python", str(python_exe), "--require-hashes",
             "--no-build-isolation", "--no-deps", "--link-mode", "copy", "-r", str(lock_file)],
            capture_output=True,
            text=True,
            timeout=300,
        )
        if _is_sac_blocked(sync.returncode, sync.stderr):
            say("Windows Application Control blocked a tray package; stopping optional tray setup without retrying.")
            return False
        if sync.returncode != 0:
            detail = (sync.stderr or sync.stdout or "").strip()[-600:]
            raise Problem(f"Could not install Windows Tray packages: {detail}")
        recheck = subprocess.run(
            [str(python_exe), "-I", "-B", "-c", "import tkinter, PIL, sounddevice, soundfile, numpy"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if _is_sac_blocked(recheck.returncode, recheck.stderr):
            say("Windows Application Control blocked a tray module after install; stopping without retrying.")
            return False
        if recheck.returncode != 0:
            raise Problem(f"Windows Tray dependencies failed verification: {(recheck.stderr or '').strip()[:400]}")
        harden_path(runtime_dir)

    version = _project_version(checkout)
    atomic(install_dir / "Hearwire.ico", (checkout / "desktop/windows/Hearwire.ico").read_bytes())
    atomic(install_dir / "Uninstall.ps1", (checkout / "desktop/windows/release/Uninstall.ps1").read_bytes())
    atomic(install_dir / "VERSION.txt", f"Hearwire Tray {version}\n".encode("utf-8"))

    launcher_py = checkout / "desktop" / "windows" / "launch.py"
    run_command = " ".join([
        _quote_win_arg(str(pythonw_exe)),
        _quote_win_arg(str(launcher_py)),
        "--config",
        _quote_win_arg(str(tray_config)),
        "--sign-in",
    ])
    atomic(startup_record, (run_command + "\n").encode("utf-8"))

    shortcut_script = (
        "$ErrorActionPreference = 'Stop'\n"
        "$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:HW_LNK)\n"
        "$s.TargetPath = $env:HW_PYW\n"
        "$s.Arguments = '\"' + $env:HW_LAUNCH + '\" --config \"' + $env:HW_CFG + '\"'\n"
        "$s.WorkingDirectory = $env:HW_WD\n"
        "$s.Description = 'Hearwire Tray'\n"
        "$s.IconLocation = $env:HW_ICO + ',0'\n"
        "$s.Save()\n"
        "$rk = 'HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Run'\n"
        "if (-not (Test-Path -LiteralPath $rk)) { New-Item -Path $rk -Force | Out-Null }\n"
        "$cur = (Get-ItemProperty -LiteralPath $rk -Name 'Hearwire Tray' -ErrorAction SilentlyContinue).'Hearwire Tray'\n"
        "if (-not $env:HW_NO_STARTUP -and (-not $cur -or $cur.IndexOf($env:HW_LAUNCH, [StringComparison]::OrdinalIgnoreCase) -ge 0 -or $cur.IndexOf('Hearwire', [StringComparison]::OrdinalIgnoreCase) -ge 0)) {\n"
        "  Set-ItemProperty -LiteralPath $rk -Name 'Hearwire Tray' -Value $env:HW_RUNCMD\n"
        "}\n"
    )
    powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    subprocess.run(
        [str(powershell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", shortcut_script],
        env=dict(
            os.environ,
            HW_LNK=str(shortcut_link),
            HW_PYW=str(pythonw_exe),
            HW_LAUNCH=str(launcher_py),
            HW_CFG=str(tray_config),
            HW_WD=str(checkout),
            HW_ICO=str(install_dir / "Hearwire.ico"),
            HW_RUNCMD=run_command,
            HW_NO_STARTUP="1" if _startup_opted_out(tray_config) else "",
        ),
        check=True,
        timeout=30,
    )

    paired = provision_local_desktop_pairing(checkout, tray_config=tray_config, platform_override="win32", say=say)
    if not paired:
        paired = provision_remote_desktop_pairing(checkout, tray_config=tray_config, platform_override="win32", say=say)
    if not paired and not tray_config.exists():
        hub_store.write(tray_config, json.dumps({"mode": "local"}, indent=2) + "\n", private=True)

    say("Windows Tray app installed (Start Menu -> Hearwire Tray).")
    if not _no_launch_app():
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        subprocess.Popen(
            [str(pythonw_exe), str(launcher_py), "--config", str(tray_config)],
            cwd=str(checkout),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
    return True


def uninstall_windows_tray(checkout: Path, *, say=say_default) -> None:
    if sys.platform != "win32":
        return
    _stop_windows_tray(checkout)
    try:
        local_data = _windows_profile_folder("LOCALAPPDATA")
    except Problem:
        return
    install_dir = local_data / "Programs" / "Hearwire Tray"
    uninstall_ps1 = install_dir / "Uninstall.ps1"
    record = install_dir / "startup-command.txt"
    if not uninstall_ps1.is_file():
        return
    launcher = str((Path(checkout) / "desktop/windows/launch.py").resolve())
    if record.is_file():
        saved = record.read_text(encoding="utf-8-sig", errors="replace")
        if launcher.casefold() not in saved.casefold():
            return
    powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    res = subprocess.run(
        [str(powershell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(uninstall_ps1)],
        capture_output=True,
        timeout=30,
    )
    if res.returncode == 0:
        say("Removed Hearwire Tray Start Menu shortcut (saved tray preferences kept).")


def load_mac_app_manifest(checkout: Path) -> dict:
    manifest_path = Path(checkout) / "voices" / "mac-app.json"
    return json.loads(manifest_path.read_text(encoding="utf-8"))


def _verify_mac_bundle(app_path: Path, min_build: int = 1) -> bool:
    info_plist = app_path / "Contents" / "Info.plist"
    if not info_plist.is_file():
        return False
    try:
        info = plistlib.loads(info_plist.read_bytes())
        exe_name = str(info.get("CFBundleExecutable", "")).strip()
        build_num = int(str(info.get("CFBundleVersion", "0")).strip())
    except (OSError, ValueError, plistlib.InvalidFileException):
        return False
    if exe_name and exe_name != MAC_EXECUTABLE_NAME:
        return False
    if build_num < min_build:
        return False
    verify = subprocess.run(
        ["/usr/bin/codesign", "--verify", "--deep", "--strict", str(app_path)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if verify.returncode != 0:
        return False
    dv = subprocess.run(
        ["/usr/bin/codesign", "-dvv", str(app_path)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    details = (dv.stderr or "") + "\n" + (dv.stdout or "")
    if "Authority=Developer ID Application:" not in details:
        return False
    return True


def _download_mac_archive(manifest: dict, dest: Path) -> None:
    from verified_download import _HTTPSRedirect, publish

    url = manifest["url"]
    size = int(manifest["size"])
    sha256 = manifest["sha256"].strip().lower()
    if not url.startswith("https://") or size <= 0 or len(sha256) != 64:
        raise ValueError("macOS app manifest has incomplete release metadata")
    req = Request(url, headers={"User-Agent": DOWNLOAD_USER_AGENT, "Accept": "application/octet-stream"})
    with build_opener(_HTTPSRedirect()).open(req, timeout=120) as stream:
        publish(stream, dest, sha256=sha256, size=size, max_bytes=size)


def _real_posix_home() -> Path | None:
    try:
        import pwd

        return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    except Exception:
        return None


def install_mac_app(
    checkout: Path,
    *,
    app_from: Path | None = None,
    sys_app: Path | None = None,
    say=say_default,
) -> bool:
    """Install and verify Developer ID notarized Hearwire.app into ~/Applications (or writable /Applications)."""
    if sys.platform != "darwin":
        return False
    manifest = load_mac_app_manifest(checkout)
    want_build = int(manifest.get("build", 34))

    home = Path.home()
    user_apps = home / "Applications"
    user_app = user_apps / "Hearwire.app"
    real_home = _real_posix_home()
    is_real_home = real_home is not None and home.resolve() == real_home
    if sys_app is None and is_real_home:
        sys_app = Path("/Applications/Hearwire.app")

    candidates = (user_app, sys_app) if sys_app is not None else (user_app,)
    if app_from is None:
        for existing in candidates:
            if existing is not None and existing.is_dir() and _verify_mac_bundle(existing, min_build=want_build):
                say(f"Mac menu-bar app (Hearwire {manifest.get('version', '1.0')} build {want_build}+): ready at {existing}.")
                provision_local_desktop_pairing(checkout, platform_override="darwin", say=say)
                provision_remote_desktop_pairing(checkout, platform_override="darwin", say=say)
                if is_real_home and not _no_launch_app():
                    subprocess.run(["/usr/bin/open", "-g", str(existing)], capture_output=True, timeout=15)
                return True

    if app_from is None and (not manifest.get("sha256") or int(manifest.get("size") or 0) <= 0):
        say("Mac menu-bar app release metadata not yet populated; skipping optional app download.")
        return False

    if app_from is None and _env_truthy("UV_OFFLINE"):
        say("Mac menu-bar app download skipped while offline.")
        return False

    with tempfile.TemporaryDirectory(prefix="hw-macapp-") as tmp:
        os.chmod(tmp, 0o700)
        tmp_dir = Path(tmp)
        archive = Path(app_from).expanduser().resolve() if app_from is not None else tmp_dir / manifest["filename"]
        if app_from is None:
            try:
                size_mib = int(manifest["size"]) / (1024 * 1024)
                say(f"Downloading signed Hearwire Mac menu-bar app ({size_mib:.1f} MiB)...")
                _download_mac_archive(manifest, archive)
            except (OSError, ValueError, URLError, http.client.HTTPException) as exc:
                say(f"Mac menu-bar app download unavailable right now ({exc}). "
                    "Core speech is active; download Hearwire for macOS from https://hearwire.com when online.")
                return False
        elif manifest.get("sha256") and int(manifest.get("size") or 0) > 0:
            actual_size = archive.stat().st_size
            with archive.open("rb") as f:
                actual_sha = hashlib.file_digest(f, "sha256").hexdigest()
            if actual_size != int(manifest["size"]) or actual_sha != manifest["sha256"]:
                raise Problem("Local Mac app archive did not match expected size and SHA-256.")

        stage = tmp_dir / "stage"
        stage.mkdir(mode=0o700)
        subprocess.run(["/usr/bin/ditto", "-x", "-k", str(archive), str(stage)], check=True, timeout=60)
        staged_app = stage / "Hearwire.app"
        if not staged_app.is_dir() or not _verify_mac_bundle(staged_app, min_build=1):
            raise Problem("Extracted Hearwire.app failed Developer ID signature verification.")
        spctl = subprocess.run(
            ["/usr/sbin/spctl", "-a", "-t", "exec", str(staged_app)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if spctl.returncode != 0:
            raise Problem("Extracted Hearwire.app was rejected by macOS Gatekeeper (spctl).")

        if sys_app is not None and sys_app.is_dir() and os.access(sys_app.parent, os.W_OK) and os.access(sys_app, os.W_OK):
            dest_app = sys_app
        else:
            user_apps.mkdir(mode=0o755, parents=True, exist_ok=True)
            dest_app = user_app

        if is_real_home and not _no_launch_app():
            subprocess.run(["/usr/bin/killall", MAC_EXECUTABLE_NAME], capture_output=True, timeout=10)
        backup_app = dest_app.with_name("Hearwire.app.hw-prev")
        if backup_app.exists():
            shutil.rmtree(backup_app)
        if dest_app.exists():
            dest_app.rename(backup_app)
        try:
            subprocess.run(["/usr/bin/ditto", str(staged_app), str(dest_app)], check=True, timeout=60)
            subprocess.run(["/usr/bin/xattr", "-dr", "com.apple.quarantine", str(dest_app)], capture_output=True, timeout=15)
        except BaseException:
            if dest_app.exists():
                shutil.rmtree(dest_app, ignore_errors=True)
            if backup_app.exists():
                backup_app.rename(dest_app)
            raise
        if backup_app.exists():
            shutil.rmtree(backup_app, ignore_errors=True)

    say(f"Installed Hearwire Mac menu-bar app at {dest_app}.")
    provision_local_desktop_pairing(checkout, platform_override="darwin", say=say)
    provision_remote_desktop_pairing(checkout, platform_override="darwin", say=say)
    if is_real_home and not _no_launch_app():
        subprocess.run(["/usr/bin/open", "-g", str(dest_app)], capture_output=True, timeout=15)
    return True


def install_mac_whisper_model(*, models_dir: Path | None = None, say=say_default) -> bool:
    """Provision SHA-256 verified ggml-small.en-q5_1.bin for Hearwire.app Metal local STT on macOS."""
    if sys.platform != "darwin":
        return False
    from verified_download import download

    if models_dir is None:
        real_home = _real_posix_home()
        home = Path.home()
        if _no_launch_app() or (real_home is not None and home.resolve() != real_home):
            return False
        models_dir = home / "Library" / "Application Support" / "Hearwire" / "models"

    dest = models_dir / MAC_GGML_MODEL_FILENAME
    if dest.is_file() and dest.stat().st_size == MAC_GGML_MODEL_SIZE:
        say("Mac Metal Whisper model (ggml-small.en-q5_1.bin): ready.")
        return True
    if _is_offline():
        say("Mac Metal Whisper model skipped while offline.")
        return False

    paths.make_directory(models_dir)
    with tempfile.TemporaryDirectory(prefix="hw-ggml-", dir=str(models_dir)) as tmp:
        staged = Path(tmp) / MAC_GGML_MODEL_FILENAME
        say("Downloading Mac Metal Whisper model (ggml-small.en-q5_1.bin, ~181 MiB)...")
        download(
            MAC_GGML_MODEL_URL,
            staged,
            sha256=MAC_GGML_MODEL_SHA256,
            size=MAC_GGML_MODEL_SIZE,
            max_bytes=MAC_GGML_MODEL_SIZE,
            timeout=300,
        )
        os.chmod(staged, 0o600)
        os.replace(staged, dest)
    say("Mac Metal Whisper model (ggml-small.en-q5_1.bin): installed.")
    return True


def uninstall_mac_app(*, say=say_default) -> None:
    if sys.platform != "darwin":
        return
    real_home = _real_posix_home()
    if _no_launch_app() or (real_home is not None and Path.home().resolve() != real_home):
        return
    res = subprocess.run(["/usr/bin/killall", MAC_EXECUTABLE_NAME], capture_output=True, timeout=10)
    if res.returncode == 0:
        say("Stopped running Hearwire Mac menu-bar app (app bundle and Keychain pairing kept).")


def main(argv: list[str] | None = None, *, say=say_default) -> int:
    if os.environ.get("HW_MATRIX_CHECKOUT"):
        return 0
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--post-install", action="store_true")
    parser.add_argument("--uninstall", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-app", action="store_true")
    parser.add_argument("--no-stt", action="store_true")
    parser.add_argument("--no-speaker", action="store_true")
    parser.add_argument("--hub-serve", action="store_true")
    parser.add_argument("--hub-speaker", action="store_true")
    parser.add_argument("--hub", default=None)
    parser.add_argument("--app-from", type=Path, default=None)
    args, _ = parser.parse_known_args(argv)

    if args.dry_run:
        return 0

    if args.uninstall:
        if not args.no_app:
            try:
                if sys.platform == "win32":
                    uninstall_windows_tray(ROOT, say=say)
                elif sys.platform == "darwin":
                    uninstall_mac_app(say=say)
            except Exception as exc:
                say(f"Note: optional desktop app cleanup reported: {exc}")
        return 0

    if not args.post_install:
        return 0

    ensure_windows_cli_wrappers(ROOT, say=say)
    apply_modern_defaults(ROOT)

    config_path = ROOT / "config.local.json"
    saved = {}
    if config_path.is_file():
        try:
            saved = json.loads(paths.read_bytes(config_path).decode("utf-8-sig"))
        except (OSError, ValueError):
            saved = {}
    hub = args.hub or (saved.get("hub") if isinstance(saved, dict) else None)
    has_speaker_or_hub = (not args.no_speaker) or args.hub_serve

    if has_speaker_or_hub and not args.no_stt:
        try:
            install_english_stt(say=say)
        except Exception as exc:
            say(f"Local English speech recognition setup skipped ({exc}). Run `hearwire lang add en` later.")

    if not args.no_app and not args.no_speaker:
        try:
            if sys.platform == "win32":
                install_windows_tray(ROOT, hub_configured=bool(hub), say=say)
            elif sys.platform == "darwin":
                install_mac_app(ROOT, app_from=args.app_from, say=say)
                if not args.no_stt:
                    try:
                        install_mac_whisper_model(say=say)
                    except Exception as exc:
                        say(f"Optional Mac Metal Whisper model setup skipped ({exc}); hub/Apple STT remains available.")
        except Exception as exc:
            if _is_sac_blocked_exc(exc):
                say("Windows Application Control blocked optional tray setup; core speech remains active.")
            else:
                say(f"Optional desktop app setup skipped ({exc}); core speech remains active.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (Problem, OSError, ValueError) as exc:
        sys.exit(f"hearwire desktop setup: {exc}")
