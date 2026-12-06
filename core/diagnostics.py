"""Read-only installation probes for agents. Check order is repair order."""
import ctypes.util
import json
import os
from pathlib import Path
import platform
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import time
from summary_backend import LOCAL_URL, local_model, local_request, loopback_url

import audio_route
import hub_store
import install_user as installer
from privacy import summary_disclosure
import relay_lockdown
import routing
import spool_quarantine
from t3_text import clean

TAP_RESTART = 'launchctl kickstart -k "gui/$(id -u)/hearwire-tap"'
TAP_PERMISSION = "Grant permission to hearwire-tap in System Settings."
TAP_CONFIG_OFF = "off (bgfx is disabled in config.local.json). Enable it before running `hearwire-tap on`."
TAP_REINSTALL = "Reinstall Hearwire to restore the tap executable."


def data_text(value, limit=512):
    """Bound external data and keep it on one terminal line."""
    return clean(str(value), limit)


def installed_config(root):
    try:
        base = json.loads((root / "config.json").read_text(encoding="utf8"))
    except (OSError, ValueError):
        base = {}
    return {**(base if isinstance(base, dict) else {}), **routing.settings}


def bella_playback(root, config):
    """Report observed playback without importing the synthesizer in the doctor process."""
    if config.get("engine", "pocket") != "pocket":
        return "ok", "Standard Kokoro Bella is configured."
    try:
        with (root / "hearwire-speaker.log").open("rb") as log:
            size = log.seek(0, os.SEEK_END)
            log.seek(max(0, size - 64 * 1024))
            for line in reversed(log.read(64 * 1024).splitlines()):
                if line[20:].startswith(b"ready: kokoro "):
                    return "warn", "Pocket playback unavailable at the last startup. Using standard Kokoro Bella."
                if line[20:].startswith(b"ready: pocket "):
                    break
    except OSError:
        pass
    from pocket_english import verified_assets
    from voices import VoiceLibrary

    try:
        library = VoiceLibrary(root, checkout=root)
        library.configured_state_path(root / config.get("pocket_voice", "voices/bella.safetensors")).stat()
        verified_assets(root)
    except (OSError, ValueError, TypeError):
        return "warn", "Pocket playback files are unavailable. Speech uses standard Kokoro Bella."
    return "ok", "Tuned Bella playback files are verified."


def t3_send_json_status():
    from t3_adapter import cli_send_supports_json, command

    argv = command()
    if argv:
        return "available" if cli_send_supports_json(argv) else "not detected"
    return None


def wake_report(root):
    import wake_cli

    wake = wake_cli.status(root)
    if wake["enabled"] and routing.settings.get("hub_serve"):
        from wake_remote import playback_gate, playback_reason_text

        _, _, reason = playback_gate(Path.home() / routing.directory, time.time())
        if reason.get("reason") == "no_playback_report":
            detail = playback_reason_text(reason)
            if detail not in wake["detail"]:
                wake["detail"] += f". {detail}"
            wake["detail"] += ". Update or restart Hearwire on that machine."
    return dict(wake, **{key: data_text(value) for key, value in wake.items() if isinstance(value, str)},
                detail_is_data=True)


def probe(argv, **kwargs):
    try:
        result = subprocess.run(argv, capture_output=True, timeout=15, **kwargs)
        data = result.stdout or result.stderr
        encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8"
        detail = data.decode(encoding, errors="replace").strip()
        return result.returncode == 0, detail
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)


def tap_off_detail(stop):
    label = "off (saved stop)"
    try:
        info = stop.lstat()
        at = info.st_mtime
        if stat.S_ISREG(info.st_mode):
            try:
                with stop.open("rb") as marker:
                    recorded = float(marker.read(64))
                if 0 <= recorded < 253402300800:
                    at = recorded
            except (OSError, ValueError):
                pass
        label = "off since " + time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))
    except (OSError, OverflowError, ValueError):
        pass
    return label + ". Run `hearwire-tap on` to turn it back on."


def mac_tap_status(tap, root, *, bgfx=None):
    installed = tap.is_file()
    if bgfx is True and not installed:
        return "missing", "unknown", TAP_REINSTALL
    disabled = TAP_CONFIG_OFF if bgfx is False else ""
    stop = root / "tap-stop"
    if stop.exists():
        disabled = tap_off_detail(stop)
        if bgfx is True:
            disabled += " Saved off overrides configured bgfx=true."
        elif bgfx is False:
            disabled += " Enable bgfx in config.local.json first."
    if disabled and not installed:
        return "off", "unknown", disabled
    ok, detail = probe([str(tap), "status", "--json"], env=dict(os.environ, HEARWIRE_DIR=str(root)))
    try:
        status = json.loads(detail)
    except (ValueError, RecursionError):
        status = {}
    if isinstance(status, dict) and status.get("state") in ("live", "idle", "stale", "off", "stopped"):
        state = "off" if disabled else status["state"]
        permission = status.get("permission", "unknown") if state in ("live", "idle") else "unknown"
        build = status.get("build_revision", "unknown")
        detail = str(disabled or status.get("detail", state)).rstrip(".") + f". Build {build}."
        if state in ("live", "idle") and (running := status.get("running_revision")) and running != build:
            detail += f" Running build {running}."
        return state, permission, detail

    # Installed older binaries ignore --json and print their existing status line.
    line = detail.partition("\n")[0]
    if disabled or line.startswith("hearwire-tap: not running (stopped with `off`)"):
        return "off", "unknown", disabled or tap_off_detail(stop)
    if ok:
        return "live", "unknown", line
    if line.startswith("hearwire-tap: running, idle ("):
        permission = line.partition("permission ")[2].partition(")")[0]
        return "idle", permission, line
    if line.startswith("hearwire-tap: not running"):
        try:
            heartbeat = json.loads((root / "tap-heartbeat").read_text(encoding="utf-8"))
            at = heartbeat["ts"]
            if type(at) in (int, float) and at > 0 and time.time() - at >= 3:
                return "stale", "unknown", "hearwire-tap: not responding (stale heartbeat)"
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            pass
        return "stopped", "unknown", line
    return "unavailable", "unknown", detail


def unsafe_windows_acl(path, check_path, *, inherited=False, walk=None):
    if not check_path(path, inherited_ok=inherited):
        return path
    try:
        if walk is not None and path.is_dir():
            for child in walk(path):
                unsafe = unsafe_windows_acl(child, check_path, inherited=True, walk=walk)
                if unsafe is not None:
                    return unsafe
    except OSError:
        return path
    return None


def hub_port_occupied():
    try:
        with socket.create_connection(("127.0.0.1", 3790), timeout=1):
            return True
    except OSError:
        return False


def mac_hub_service(root, unit):
    ok, output = probe(["launchctl", "print", installer.launch_agent_domain(unit)])
    if not ok:
        return False, "The LaunchAgent is not loaded or could not be inspected."
    program = installer.launch_agent_field(output, "program")
    if program != str(root / ".venv/bin/python"):
        return False, "The loaded LaunchAgent does not belong to this checkout."
    state = installer.launch_agent_field(output, "state")
    return state == "running", state or "Could not read the LaunchAgent state."


def mac_tailnet_route(output):
    """Return the private root proxy to Hearwire and whether a public route was found."""
    origin, access, private, public = "", "", "", False
    for line in output.splitlines():
        if line.startswith("https://"):
            origin, _, access = line.partition(" ")
        elif origin and line.rstrip("/").split()[-3:] == ["/", "proxy", "http://127.0.0.1:3790"]:
            if access == "(tailnet only)":
                private = origin
            elif "funnel" in access.lower():
                public = True
    return private, public


def mac_hub_checks(root, config):
    repair = "Rerun sh install.sh --hub-serve --hub-speaker with the options for this checkout."
    hub_ok, detail = mac_hub_service(root, "hub")
    occupied = not hub_ok and hub_port_occupied()
    yield dict(key="hub.port", passed=not occupied if not hub_ok else None,
               summary="Hub loopback port 3790",
               explain="Another process is listening on 127.0.0.1:3790. Free the port before restarting the hub.",
               commands=["lsof -nP -iTCP:3790 -sTCP:LISTEN"], detail="In use" if occupied else "")
    yield dict(key="hub.service.hub", passed=hub_ok, summary="Hub LaunchAgent", explain=repair, detail=detail)
    render = config.get("phone_render", True)
    okay, detail = mac_hub_service(root, "phone") if render else (None, "Phone playback disabled.")
    yield dict(key="hub.service.phone", passed=okay, summary="Phone renderer LaunchAgent", explain=repair, detail=detail)
    if render:
        from phone import ffmpeg_path

        yield dict(key="hub.ffmpeg", passed=bool(ffmpeg_path(path=installer.MAC_HUB_PATH)),
                   summary="FFmpeg for phone playback", explain="Install FFmpeg where the LaunchAgent can find it.",
                   commands=["brew install ffmpeg"], kind="install")
    okay, detail = mac_hub_service(root, "relay")
    yield dict(key="hub.service.follower", passed=okay, summary="Local hub follower LaunchAgent",
               explain=repair, detail=detail)

    from pairing_url import checked_url

    okay, output = probe(["tailscale", "serve", "status"])
    private, public = mac_tailnet_route(output) if okay else ("", False)
    if public:
        publication = "Tailscale Funnel publishes the hub publicly. Ask the tailnet operator to make it private."
    elif private:
        publication = private
    else:
        publication = "No private Tailscale Serve route to 127.0.0.1:3790 found." if okay else "Tailscale status is unavailable."
    yield dict(key="hub.tailscale", passed=bool(private) and not public, summary="Tailnet publication",
               explain="Ask the tailnet operator to publish the loopback API privately.",
               commands=[installer.TAILSCALE_SERVE], needs=["login"], detail=publication)
    try:
        url = checked_url(config.get("hub_url"), require_remote=True)
    except ValueError as exc:
        url, detail = None, str(exc)
    else:
        detail = url if private and url.lower() == private.lower() else f"{url} (reachability from the phone unverified)"
    matches = not private or bool(url and url.lower() == private.lower())
    yield dict(key="hub.pair_url", passed=bool(url) and matches and not public, summary="Phone pairing address",
               explain="Set hub_url to the hub's reachable private HTTPS address before pairing.", kind="config",
               detail=detail)


def windows_hub_service(root, name):
    import windows_hub_tasks

    script = installer.HUB_UNITS[name]
    try:
        task = installer.owned_windows_hub_task(name, script, root=root)
        if task is None:
            return False, "Scheduled Task missing"
        if not task.enabled:
            return False, "Scheduled Task disabled"
        if not task.running:
            return False, "Scheduled Task stopped"
        if not windows_hub_tasks.process_running(name, root / script, installer.SERVICE_ARGS.get(name, [])):
            return False, "Scheduled Task has no running Hearwire process"
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    return True, "Scheduled Task and Hearwire process are running"


def windows_hub_port():
    available = installer.windows_hub_port_available()
    detail = "" if available else "The loopback port is in use while the hub task is down."
    return available, detail


def windows_hub_access(config):
    from urllib.parse import urlsplit
    from pairing_url import checked_url

    ok, status = probe(["tailscale", "serve", "status"])
    addresses, origin = set(), None
    if ok:
        for line in status.splitlines():
            if line.startswith("https://"):
                url, _, visibility = line.partition(" ")
                origin = url.casefold() if visibility.strip() == "(tailnet only)" else None
            if origin and line.strip().removesuffix("/").endswith(" / proxy http://127.0.0.1:3790"):
                addresses.add(origin)
    published = bool(addresses)
    try:
        url = checked_url(config.get("hub_url"))
        configured = urlsplit(url)
        if configured.scheme != "https":
            raise ValueError("Set hub_url to the private HTTPS address shown by Tailscale Serve.")
    except ValueError as exc:
        return published, status, False, str(exc)
    if url.casefold() not in addresses:
        return published, status, False, "The configured HTTPS origin is not listed for the hub by Tailscale Serve."
    return published, status, True, url


REPLIES_SUMMARY = "Selected speaker accepts replies"
# Ledger reasons that count even when the reply played locally instead.
REPLY_FIXES = {"relay-outdated": "Restart or update the Hearwire relay on the selected speaker.",
               "hub-unreachable": "Check the hub address, network and service.",
               "hub-consumer-down": "Restart or update the Hearwire hub service on the hub.",
               "hub-incompatible": "Update Hearwire on the hub and make sure python3 is available there.",
               "hub-outdated": "Update Hearwire on the hub."}
# Reasons that count only when silent. Not policy-unadmitted: an active speech policy saves the reply
# and gives the hook the same answer, so it is not a lost reply.
LOST_REASONS = ("uncertain", "invalid", "unknown-rc", "config-error")


def undelivered_path():
    """The hooks' undelivered ledger (speak.STATE/undelivered.jsonl): reasons only, never text."""
    return Path.home() / ".hearwire" / "tts-state" / "undelivered.jsonl"


def undelivered_counts(path=None, now=None, window=3600):
    """(counts by reason, silent total) of replies not delivered in the last hour, or None when unreadable."""
    try:
        with open(undelivered_path() if path is None else path, "rb") as ledger:
            ledger.seek(max(0, ledger.seek(0, os.SEEK_END) - 256 * 1024))
            lines = ledger.read(256 * 1024).splitlines()
    except OSError:
        return None
    now = time.time() if now is None else now
    counts, silent = {}, 0
    for line in lines:
        try:
            entry = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(entry, dict) or type(entry.get("at")) not in (int, float):
            continue
        reason = data_text(entry["reason"], 40) if isinstance(entry.get("reason"), str) else ""
        lost = entry.get("action") == "silent"
        if now - window <= entry["at"] <= now + 60 and (reason in REPLY_FIXES or lost and reason in LOST_REASONS):
            counts[reason] = counts.get(reason, 0) + 1
            silent += lost
    return counts, silent


def speaker_replies(state, recent):
    """(status, detail, explain, commands) for the selected speaker check; skip when nothing is known.

    `state` is hub inspect data and `recent` is undelivered_counts(). Only a fresh relay marker proves
    the speaker accepts replies; recent ledger problems warn on their own, except relay-outdated rows:
    they name no device, so the live flag or a selected phone app (never refused that way) outranks
    them. Device names stay in the detail."""
    facts, fixes, commands, live = [], [], [], None
    devices, speaker = (state.get("devices"), state.get("speaker")) if isinstance(state, dict) else (None, None)
    devices = [d for d in devices if isinstance(d, dict)] if isinstance(devices, list) else []
    selected = next((d for d in devices if isinstance(speaker, str) and d.get("id") == speaker), None)
    if selected and selected.get("transport") == "ssh" and isinstance(selected.get("bound"), bool):
        live = selected["bound"]
        name = data_text(selected.get("name") or selected["id"], 120)
        if live:
            facts.append(f"{name}'s relay is connected")
        else:
            facts.append(f"{name}'s relay is out of date or disconnected")
            others = [d for d in devices if d is not selected and isinstance(d.get("id"), str)
                      and hub_store.ID.fullmatch(d["id"]) and d.get("online") is True and d.get("bound") is not False]
            # A bound relay or the hub's own speaker first: a backgrounded phone app may play nothing.
            others.sort(key=lambda d: not (d.get("bound") is True or d.get("transport") == "local"))
            device = selected["id"] if hub_store.ID.fullmatch(selected["id"]) else "the selected speaker"
            other = others[0]["id"] if others else None
            fixes.append(f"Restart or update the Hearwire relay on {device}, "
                         f"or run 'hearwire switch {other or '<other device>'}'.")
            commands = ["hearwire devices", *(["hearwire switch " + other] if other else [])]
    known = live is not None or bool(selected) and selected.get("transport") == "app"
    if recent is not None:
        counts, silent = recent
        if counts:
            facts.append("Undelivered replies in the last hour: " + ", ".join(
                f"{reason} {count}" for reason, count in sorted(counts.items()))
                + (f" ({silent} not played on this machine)" if silent else ""))
            for reason in sorted(counts):
                fix = REPLY_FIXES.get(reason, "Read hearwire-hook.log on this machine.")
                if fix not in fixes and not (reason == "relay-outdated" and known):
                    fixes.append(fix)
        else:
            facts.append("No undelivered replies in the last hour")
    explain = " ".join(fixes) or ("If replies stop, restart or update the Hearwire relay on the selected speaker, "
                                  "or run 'hearwire switch <other device>'.")
    return "warn" if fixes else "ok" if live else "skip", "; ".join(facts), explain, commands


def receipt_detail(info):
    if info["present"] is False:
        detail = "Absent"
    elif info["present"] is None:
        detail = "Could not inspect the ledger"
    else:
        detail = f"Present, {info['mode']}" + (". Review permissions." if not info["private"] else "")
    if at := info.get("quarantined_at"):
        detail = detail.rstrip(".") + f". A corrupt ledger was set aside at {at}."
    return detail


def report(root, heartbeat, off):
    cfg = installed_config(root)
    osname = routing.machine_platform()
    win, mac = osname == "windows", osname == "macos"
    hub_speaker = routing.hub_speaker(cfg)
    native_hub = win and hub_speaker
    windows_main = win and not native_hub and os.path.lexists(root / ".wsl-hub")
    only_wsl = windows_main and not (root / "config.local.json").is_file()
    speaker = not only_wsl and cfg.get("local_speaker") is not False
    serve, client = bool(cfg.get("hub_serve")), bool(routing.host)
    phone_render = serve and cfg.get("phone_render", True)
    effect = speaker and cfg.get("bgfx") is True
    machine = dict(os=data_text(osname), arch=data_text(platform.machine()), hostname=data_text(socket.gethostname()),
                   form=data_text(routing.machine_form()), wsl="microsoft" in platform.release().lower())
    checks = []
    install = ("powershell -NoProfile -ExecutionPolicy Bypass -File .\\install.ps1" if win else "sh install.sh")
    if serve:
        install += " --hub-serve" + (" --hub-speaker" if hub_speaker else "") + ("" if phone_render else " --no-speaker")
    host = routing.host if client and len(routing.host) <= 253 and not routing.check(host=routing.host) else ""
    if not serve and not speaker and host:
        install += " --no-speaker --hub " + host
    if cfg.get("no_hooks"):
        install += " --no-hooks"
    if cfg.get("no_instructions"):
        install += " --no-instructions"

    def add(key, status, summary, explain, commands=(), kind="command", needs=(), detail=""):
        checks.append(dict(id=key, status=status, summary=summary, detail=data_text(detail), detail_is_data=True,
                           fix=dict(kind=kind, commands=[c for c in commands if data_text(c, 4096) == c],
                                    needs=list(needs), explain=explain)))

    def check(key, passed, summary, explain, commands=(), **kwargs):
        add(key, "skip" if passed is None else "ok" if passed else "fail",
            summary, explain, commands, **kwargs)

    check("tool.uv", None if only_wsl else bool(shutil.which("uv")), "uv package installer on PATH",
          "If uv is missing, install it for the current user, open a new shell and rerun the installer. "
          "Ask before accepting package-manager terms. If the package manager is missing, see SETUP.md.",
          ["winget install --id astral-sh.uv -e --scope user" if win else
           "brew install uv" if mac else "pipx install uv"], kind="install")
    py = root / (".venv/Scripts/python.exe" if win else ".venv/bin/python")
    check("python.venv", None if only_wsl else py.is_file(), "Hearwire Python environment",
          "The installer creates the checkout's Python 3.12 environment. If uv cannot find or download Python, "
          "check the uv error and run uv python install 3.12 before retrying.", [install])
    if win:
        from windows_acl import check_path

        def quote(path):
            return installer.powershell_literal(str(path))

        scripts = {".py", ".sh", ".ps1", ".bat", ".cmd", ".vbs", ".js", ".mjs", ".cjs"}

        def checkout_files(folder):
            for item in folder.iterdir():
                if folder != root or item.name in ("core", "hook", "desktop", "tools", "agent_adapters", "scripts") or (
                    item.suffix.lower() in scripts
                ):
                    yield item
                elif folder == root and item.name != "config.local.json" and (
                    item.match("config*.json") or item.match("*.local.json")
                ):
                    yield item

        tool = quote(root / "core" / "windows_acl.py")
        locations = [("checkout", root, checkout_files), ("config", root / "config.local.json", None),
                     ("state", Path.home() / ".hearwire", Path.iterdir)]
        if local_appdata := os.environ.get("LOCALAPPDATA"):
            locations.append(("tray", Path(local_appdata) / "Hearwire", Path.iterdir))
        for key, path, walk in locations:
            repair = f"& {quote(sys.executable)} -I -B {tool} --repair {quote(path)}"
            unsafe, safe = None, None
            if key == "checkout" or os.path.lexists(path):
                unsafe = unsafe_windows_acl(path, check_path, inherited=(key == "config"), walk=walk)
                safe = unsafe is None
            check("windows.acl." + key, safe,
                  f"Windows file permissions for {key}",
                  "Only the installing user, SYSTEM and Administrators may have access. "
                  "Repair with a trusted copy of windows_acl.py while signed in as the installing user. "
                  "If an elevated install left Administrators as owner, use the original elevated account for repair.",
                  [repair], detail=unsafe or path)
    check("hub.config", not routing.error and (speaker or client or serve or only_wsl), "Hub configuration",
          "Correct the hub alias, directory and device ID in config.local.json.", kind="config", detail=routing.error)
    check("audio.portaudio", bool(ctypes.util.find_library("portaudio")) if speaker and osname == "linux" else None,
          "Linux PortAudio library", installer.PORTAUDIO_HELP, kind="install", needs=["admin"])
    models = root / "models"
    model_files = all((models / name).is_file() for name in installer.MODELS)
    blocked = not model_files and (models / installer.MODEL_NETWORK_FAILURE).is_file()
    check("speaker.models", model_files if speaker or phone_render else None,
          "Voice model download was blocked or unreachable" if blocked else "Voice model files",
          "Check HTTPS access to GitHub release assets and your proxy, then rerun the installer." if blocked
          else "Rerun the installer to download and verify missing models.", [install])
    if model_files and (speaker or phone_render):
        status, summary = bella_playback(root, cfg)
        add("speaker.bella", status, summary, "Rerun the installer to restore tuned Bella playback files.", [install])
    audio, cable, name = None, None, ""
    if speaker:
        try:
            import sounddevice as sd
            devices = sd.query_devices()
            cable = any(audio_route.is_virtual(d["name"]) for d in devices)
            name = (sd.query_devices(audio_route.resolve_output(sd, cfg)) if win else
                    sd.query_devices(kind="output"))["name"]
            audio = bool(name) and not audio_route.is_virtual(name)
        except Exception as exc:
            audio, name = False, str(exc)
    audio_command = ("Start-Process ms-settings:sound" if win else
                     'open -a "System Settings"' if mac else ".venv/bin/python -m sounddevice")
    check("audio.output", audio, "No usable playback device" if audio is False else "Physical playback output",
          "Connect or enable a playback device and select it as the system output. On Windows set "
          "output_device to auto in config.local.json to follow the default. Then run hearwire test.",
          [audio_command], kind="config", detail=name)
    service, detail = None, ""
    if speaker and native_hub:
        service, detail = windows_hub_service(root, "speaker")
    elif speaker:
        if win:
            command = ["schtasks", "/Query", "/TN", "Hearwire speaker", "/XML"]
        elif mac:
            command = ["launchctl", "print", f"gui/{os.getuid()}/hearwire-speaker"]
        else:
            command = ["systemctl", "--user", "is-active", "hearwire-speaker"]
        service, detail = probe(command)
        if win and service:
            # A scheduled task for a different checkout cannot repair this one.
            service = str(root).casefold() in detail.replace("/", "\\").casefold()
            detail = "Task configured for this checkout" if service else "Task belongs to another checkout"
        if not service and osname == "linux" and not installer.systemd_session():
            service = heartbeat()
    check("speaker.service", service, "Speaker service", "Rerun the installer.", [install], detail=detail)
    check("speaker.heartbeat", heartbeat() if speaker else None, "Speaker heartbeat",
          "Read hearwire-speaker.log and repair the service.", [install])
    if speaker and (problem := spool_quarantine.problem(root / "spool")):
        add("speaker.spool", "warn", "Spool jobs need attention", "Review the speaker log and local spool.",
            kind="ask_user", detail=problem)
    check("speaker.enabled", not any(p.exists() for p in (Path(off), root / "off")) if speaker else None,
          "Voice enabled", "Ask whether to remove the voice kill switch.", kind="ask_user")
    for agent, path in installer.targets(Path.home()):
        script, events = installer.AGENTS[agent][1:]
        hooks_ok = instruction = None
        if not only_wsl and not cfg.get("no_hooks"):
            try:
                hooks = installer.settings(installer.agent_path(path, Path.home())).get("hooks", {})
                hooks_ok = all(any(installer._ours(entry, script) for group in hooks.get(event, [])
                                   for entry in group["hooks"]) for event in events)
            except (installer.Problem, AttributeError, KeyError, TypeError, OSError):
                hooks_ok = False
            if not cfg.get("no_instructions"):
                instructions = path.parent / installer.AGENT_NOTES[agent]
                try:
                    instructions = installer.agent_path(instructions, Path.home())
                    content = installer.paths.read_bytes(instructions, default=b"")
                    instruction = installer.INSTRUCTION in content.decode("utf-8-sig", errors="replace").splitlines()
                except (installer.Problem, OSError):
                    instruction = False
        check("hooks." + agent, hooks_ok, agent + " hooks", "Reinstall hooks, then reload the agent.", [install])
        check("instructions." + agent, instruction, agent + " repair instruction",
              "Rerun the installer to merge the instruction.", [install])

    remote, key, writable, registered, online = (None,) * 5
    detail = ""
    restricted = cfg.get("hub_locked_down") is True
    verified = None
    if client and restricted:
        try:
            health = relay_lockdown.verify(routing)
            remote = key = verified = True
            writable = health.get("events") is True
            if speaker:
                online = health.get("online")
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            remote = verified = False
            detail = str(exc)
    elif client:
        from remote_relay import SSH
        # Strict checking tests the negotiated key as well as authentication.
        remote, detail = probe([*SSH, routing.host, "true"])
        if remote or "permission denied" in detail.lower():
            key = True
        elif "host key" in detail.lower():
            key = False
    check("hub.host_key", key, "Trusted SSH host key", "Verify the fingerprint with the hub owner before trusting it.",
          kind="ask_user", needs=["user_click"], detail=detail)
    check("hub.ssh", remote, "Cannot reach or authenticate to the hub" if remote is False else "Batch SSH to the hub",
          "Inspect the resolved SSH alias without connecting. Check the address, network and hub availability. "
          "If authentication failed, ask the owner to verify the key.",
          ["ssh -G " + host] if host else [], kind="config", detail=detail)
    if (client or cfg.get("hub") or (serve and not native_hub) or windows_main) and not restricted:
        add("hub.lock_down", "warn", "Restricted relay SSH",
            "Follow SETUP.md to enroll dedicated keys. Legacy SSH gives relay peers shell and shared spool access.",
            ["hearwire hub lock-down --verify" if client or cfg.get("hub") else "hearwire hub lock-down"],
            kind="config", detail="Legacy mode")
    else:
        check("hub.lock_down", verified, "Restricted relay SSH",
              "Verify with the dedicated relay key.", ["hearwire hub lock-down --verify"], kind="config",
              detail=detail if verified is False else "Configured" if restricted else "")
    standalone = speaker and not client and not serve and bool(cfg.get("device"))
    hub_state = None
    if (remote and not restricted) or serve or standalone:
        directory = Path.home() / routing.directory
        try:
            if remote:
                command = 'umask 077; test -w ' + shlex.quote(routing.directory) + ' && '
                command += hub_store.remote_command(routing.directory, "inspect")
                writable, detail = probe([*SSH, routing.host, command], input=(root / "core" / "hub_store.py").read_bytes())
                hub_state = json.loads(detail) if writable else None
                devices = hub_state["devices"] if writable else []
            else:
                writable = directory.is_dir() and os.access(directory, os.W_OK)
                hub_state = hub_store.inspect(directory) if (directory / "devices.json").exists() else None
                devices = hub_state["devices"] if hub_state else []
            if speaker:
                device = next((d for d in devices if d["id"] == routing.device
                               and (not hub_speaker or d["transport"] == "local")), {})
                registered, online = bool(device), device.get("online") is True
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            writable, detail = False, str(exc)
    check("hub.directory", writable, "Writable hub directory", "Verify hub_directory and ownership on the hub.",
          kind="config", detail=detail if writable is False else "")
    if native_hub:
        directory = Path.home() / routing.directory
        unsafe = unsafe_windows_acl(directory, check_path, walk=Path.iterdir)
        check("hub.permissions", unsafe is None, "Private Windows hub directory and files",
              "Repair the hub ACLs as the installing user.",
              [f"& {quote(sys.executable)} -I -B {tool} --repair {quote(directory)}"],
              kind="config", detail=unsafe or directory)
    else:
        check("hub.permissions", relay_lockdown.directory_private(Path.home() / routing.directory) if serve else None,
              "Owner-only hub directories", "Repair POSIX hub directory modes on the hub.", kind="config")
    if not client and (serve or (Path.home() / routing.directory / "approvals.json").is_file()):
        try:
            from approvals import doctor_status
        except ImportError as exc:
            okay, approval_detail = None if not py.is_file() else False, str(exc)
        else:
            okay, approval_detail = doctor_status(Path.home() / routing.directory)
        check("hub.approvals", okay, "Phone approval policy", "Check the local approval rules, key and hub configuration.",
              [install], kind="config", detail=approval_detail)
    check("device.registered", registered, "Speaker registered", "Restore the device registration using the installer.", [install])
    check("device.online", online, "Local speaker presence" if hub_speaker else "Recent relay heartbeat",
          "Check the local speaker service." if hub_speaker else "Inspect hearwire-relay.log and restart the relay.",
          [install])
    if hub_speaker:
        from desktop_control import relay_heartbeat_fresh

        if native_hub:
            follower, detail = windows_hub_service(root, "relay")
            if follower and not relay_heartbeat_fresh(root):
                follower, detail = False, "Local hub follower heartbeat is stale or missing"
            check("hub.local_follower", follower, "Local hub follower",
                  "Inspect hearwire-relay.log and restart the Hearwire relay task.", [install], detail=detail)
        else:
            check("hub.local_follower", relay_heartbeat_fresh(root), "Local hub follower heartbeat",
                  "Inspect hearwire-relay.log and restart the local follower.", [install])
    status, detail, explain, commands = speaker_replies(hub_state, undelivered_counts())
    if status != "skip":  # nothing known leaves an existing role's report unchanged
        add("speaker.accepts_replies", status, REPLIES_SUMMARY, explain, commands, kind="ask_user", detail=detail)
    if win:
        marker = root / ".wsl-hub"
        distro, marker_error = "", ""
        if windows_main:
            try:
                distro = installer.paths.read_bytes(marker).decode("utf-8-sig").strip()
                if not distro or distro.startswith("-") or data_text(distro, 255) != distro:
                    raise ValueError("Invalid recorded WSL distro")
            except (ValueError, OSError) as exc:
                marker_error = str(exc)
        wsl = ["wsl.exe", "-d", distro] if distro else ["wsl.exe"]
        ready, detail = ((False, marker_error) if marker_error else
                         probe([*wsl, "--exec", "true"]) if windows_main else (None, ""))
        check("windows.wsl", ready, "WSL shared hub",
              "Run wsl --list --verbose. A fresh WSL installation or inbound SSH setup can require admin. "
              "Tailscale inside WSL requires a login.", ["wsl --list --verbose"],
              kind="install", needs=["admin", "restart"], detail=detail)
        if windows_main and ready:
            script = 'cd "$HOME/hearwire-main" && exec .venv/bin/python hearwire.py doctor --json'
            command = [*wsl, "--exec", "sh", "-c", script]
            _, detail = probe(command)
            try:
                nested = json.loads(detail)
                if nested["version"] != 1:
                    raise ValueError("Unexpected WSL report format")
                next_check = nested["next"]
                if next_check is not None and not isinstance(next_check, str):
                    raise ValueError("Unexpected WSL check ID")
                detail = next_check or ""
            except (ValueError, KeyError, TypeError):
                next_check = "unavailable"
            command_line = "wsl.exe -d " + quote(distro) + " --exec sh"
            check("wsl.install", next_check is None, "WSL hub installation",
                  "Open the recorded distro and run: cd ~/hearwire-main && .venv/bin/python hearwire.py doctor --json",
                  [command_line], detail=detail)
    if mac and hub_speaker:
        for row in mac_hub_checks(root, cfg):
            check(**row)
    else:
        for unit in ("hub", "phone"):
            active = serve if unit == "hub" else phone_render
            if native_hub:
                ok, detail = windows_hub_service(root, unit) if active else (None, "")
            else:
                ok, detail = probe(["systemctl", "--user", "is-active", "hearwire-" + unit]) if active else (None, "")
            if unit == "hub":
                if native_hub:
                    available, port_detail = (None, "") if ok else windows_hub_port()
                    check("hub.port", available, "Hub loopback port 3790",
                          "Identify the process using port 3790 and free the port before restarting the hub.",
                          ["Get-NetTCPConnection -LocalPort 3790"], detail=port_detail)
                else:
                    occupied = hub_port_occupied() if osname == "linux" and active and not ok else None
                    check("hub.port", None if occupied is None else not occupied, "Hub loopback port 3790",
                          "Another process is listening on 127.0.0.1:3790. Identify it and ask its owner to free "
                          "the port before restarting the hub.", ["ss -ltnp 'sport = :3790'"], detail="In use" if occupied else "")
            check("hub.service." + unit, ok, "hearwire-" + unit, "Repair the hub services.", [install], detail=detail)
        if hub_speaker and phone_render:
            from phone import ffmpeg_path

            check("hub.ffmpeg", bool(ffmpeg_path()), "FFmpeg for phone playback",
                  "Put ffmpeg.exe on PATH or in ~/.local/bin." if native_hub else "Install FFmpeg for phone clips.",
                  kind="install")
        if native_hub:
            published, detail, address_ok, address_detail = windows_hub_access(cfg)
            check("hub.pairing_url", address_ok, "Private HTTPS address for phone pairing",
                  "Use the HTTPS origin shown by Tailscale Serve as --hub-url on the native installer.",
                  kind="config", detail=address_detail)
        else:
            ok, detail = probe(["tailscale", "serve", "status"]) if serve else (None, "")
            published = ok and "127.0.0.1:3790" in detail
        check("hub.tailscale", published, "Tailnet publication",
              "Ask the tailnet operator to publish the loopback API.",
              [installer.TAILSCALE_SERVE], needs=["login"], detail=detail)
    ok, detail = probe(["schtasks", "/Query", "/TN", "Hearwire background fx"]) if win and effect else (None, "")
    check("windows.bgfx", ok, "Background effect task", "Rerun the Windows installer.", [install], detail=detail)
    check("windows.cable", bool(cable) if win and effect else None, "VB-Audio Virtual Cable",
          "Ask before installing the VB-Audio driver.", kind="install", needs=["admin", "restart"])
    tap = Path.home() / ".local/bin/hearwire-tap"
    installed = mac and tap.is_file()
    tap_enabled = cfg.get("bgfx") is True
    state, permission, detail = None, None, ""
    if mac and (installed or tap_enabled or (root / "tap-stop").exists() or cfg.get("bgfx") is False):
        state, permission, detail = mac_tap_status(tap, root, bgfx=cfg.get("bgfx"))
    check("mac.tap", installed if mac and tap_enabled else None, "hearwire-tap executable",
          TAP_REINSTALL, [install])
    if state not in (None, "missing"):
        if state in ("live", "idle"):
            add("mac.tap.liveness", "ok", "Hearwire Tap control loop", "The tap is responding.", detail=detail)
        elif state == "off":
            add("mac.tap.liveness", "ok", "Hearwire Tap is off",
                "Use hearwire-tap on to start the configured effect.", detail=detail)
        else:
            summary = "Hearwire Tap not responding (stale heartbeat)" if state == "stale" else "Hearwire Tap not responding"
            add("mac.tap.liveness", "fail", summary, "Restart the tap.",
                [TAP_RESTART], detail=detail)
        if permission == "denied":
            add("mac.tap.permission", "fail", "System Audio Recording permission",
                TAP_PERMISSION, kind="ask_user", needs=["user_click"],
                detail="macOS denied System Audio Recording")
        else:
            check("mac.tap.permission", True if permission == "granted" else None,
                  "System Audio Recording permission", "The latest live tap report supplies permission status.",
                  detail=permission)
    else:
        check("mac.tap.permission", None, "System Audio Recording permission", "The tap check is unavailable.")
    mode = cfg.get("summary", "off")
    available, detail = mode == "off" or mode in ("claude", "cloud") and bool(shutil.which("claude")), mode
    if mode in ("cloud", "claude"):
        cross_vendor = mode == "claude" or cfg.get("summary_cross_vendor") is True
        detail = "Claude CLI, all provider sources" if cross_vendor else "Claude CLI, Claude/Anthropic sources only"
    if mode == "local":
        try:
            url = loopback_url(cfg.get("summary_url", LOCAL_URL))
            if not local_model(cfg.get("summary_model")):
                raise ValueError("select an installed local model")
            with local_request(url + "/models", timeout=3) as f:
                available = any(m.get("id") == cfg.get("summary_model") for m in json.loads(f.read(1_048_576))["data"])
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            detail = str(exc)
    add("summary.mode", "ok" if available else "warn" if mode in ("claude", "cloud") else "fail",
        "Long reply summaries", f"{summary_disclosure()} Cloud mode defaults to Claude sources. "
        "Explicit legacy claude or summary_cross_vendor=true with cloud permits other providers.",
        kind="config", detail=detail)
    if not only_wsl and not cfg.get("no_hooks"):
        from agent_adapters import discover, health
        from hook.permission_speech import settings as permission_settings

        mode, grace = permission_settings(cfg)
        add("hooks.child_permissions", "ok", "Child permission announcements",
            "Configure speak_child_permissions and child_permission_grace_s on the machine running the agent.",
            kind="config", detail=f"{mode} ({grace:g} s grace)" if mode == "after_grace" else mode)

        for row in health():
            fix = row["fix"]
            explain = ("Review the local agent configuration." if fix["kind"] == "ask_user" else fix["explain"])
            add(row["id"], row["status"], row["summary"], explain, fix["commands"],
                kind=fix["kind"], needs=fix["needs"], detail=row["detail"])
        detected = discover()
        if not any(entry["abilities"]["start"] for entry in detected) and not any(
                shutil.which(agent) for agent in ("aider", "cursor-agent")):
            add("agent.discovery", "warn", "No supported agent command was found",
                "Open the shell that starts your agent and run discovery again. For another tool, "
                "use hearwire say or hearwire event to send speech directly.", ["hearwire agents"])
    if not only_wsl:
        from t3_remote import start_diagnostic

        status, path, warning = start_diagnostic()
        add("t3.phone_start", status, "T3 phone Start", warning, kind="config", detail=path)
        if capability := t3_send_json_status():
            add("t3.cli_send_json", "ok" if capability == "available" else "skip",
                "T3 CLI thread send --json", "Hearwire uses plain sends when JSON output is unavailable.",
                detail=capability)
    ledger = None
    if serve and not only_wsl:
        from delivery_receipts import Ledger
        from device_scope import diagnostics as desktop_diagnostics, voice_settings

        spool = Path.home() / routing.directory
        ledger = Ledger(spool).permissions()
        add("hub.delivery_receipts", "warn" if ledger["private"] is False or "quarantined_at" in ledger else "ok",
            "Hub delivery receipt ledger",
            "Keep the ledger owner-only. Use hearwire privacy to inspect retention.", kind="config",
            detail=receipt_detail(ledger))
        for device, allowed in desktop_diagnostics(spool):
            if routing.check(device=device):
                continue
            add("desktop.cross_machine." + device, "warn" if allowed else "ok",
                "Desktop cross-machine access",
                "This desktop can control agents and read replies on other machines." if allowed
                else "This desktop is restricted to its own origin.", kind="config",
                detail=device)
            enabled = voice_settings(device)
            add("desktop.voice_settings." + device, "ok", "Desktop voice settings",
                "This desktop can change the hub voice and installed speech language." if enabled
                else "Hub voice settings are read-only for this desktop.", kind="config", detail=device)

    result = dict(version=1, machine=machine, role=dict(speaker=speaker, hub_client=client, hub_serve=serve or windows_main),
                  wake=wake_report(root),
                  hub_lockdown=dict(configured=restricted, verified=verified),
                  checks=checks, next=next((c["id"] for c in checks if c["status"] == "fail"), None))
    if ledger is not None:
        result["delivery_receipts"] = ledger
    return result
