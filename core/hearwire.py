"""Send an agent event to the selected speaker.

    hearwire say "text" [--project P] [--agent A] [--kind speak|notify]   (text may come from stdin)
    hearwire event      one version 1 JSON event on stdin
    hearwire doctor     check models, the speaker service, the output device and the hub settings
    hearwire test       play one line on this machine and wait until the speaker reports it played
    hearwire sessions   live agent sessions that can take a message
    hearwire agent      chat with a local Ollama model; Bella reads each reply
    hearwire tell <who> -- <message>   send a message to one agent session (talk-back)
"""
if __name__ == "__main__":  # run by path from core/: hook/ and desktop/ live at the checkout root
    import sys as _sys
    from os.path import abspath as _abspath, dirname as _dirname
    if _dirname(_dirname(_abspath(__file__))) not in _sys.path:
        _sys.path.insert(1, _dirname(_dirname(_abspath(__file__))))
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "hook"), str(ROOT / "core"), str(ROOT)]   # checkout modules (speaker, bgfx, audio_route) for the installed command
import routing
import speak
import language_cli
import policy_commands
import policy_job
import privacy
from language import LANGUAGES, normalize_language
from locales import translator, ui_language

TEST_TEXT = "Hearwire is ready. If you can hear this, the speaker works."
# speaker.py log lines that mean the test line was not played
TEST_FAILURES = ("run: FATAL", "audio: still down", "synth: FAILED", "stale: dropped", "off: drained",
                 "speak: ERROR")
_CLI_ERRORS = {
    "expected a version 1 event": "event_error",
    "text must contain 1 to 16384 characters": "text_error",
    "invalid kind, agent or project": "event_fields_error",
    "no text: pass it as an argument or pipe it on stdin": "stdin_error",
    "this machine has no local speaker": "no_speaker_error",
    "language must be en, es, zh or ja": "event_language_error",
    "specify device words or --here": "devices_words",
    "invalid device words": "devices_words_invalid",
    "unknown token name": "token_unknown",
    "device id already exists; choose another name": "device_exists",
}


def deliver(event, here=False):
    if not isinstance(event, dict) or type(event.get("version")) is not int or event["version"] != 1:
        raise ValueError("expected a version 1 event")
    text = event.get("text")
    kind = event.get("kind", "speak")
    project = event.get("project", "")
    agent = event.get("agent", "generic")
    if not isinstance(text, str) or not text.strip() or len(text) > 16384:
        raise ValueError("text must contain 1 to 16384 characters")
    if kind not in ("notify", "speak") or not all(isinstance(x, str) and len(x) <= 120 for x in (project, agent)):
        raise ValueError("invalid kind, agent or project")
    language = normalize_language(event.get("language"), None)
    if "language" in event and language is None:
        raise ValueError("language must be en, es, zh or ja")
    # with a hub, the SSH round trip runs in a detached child so the calling agent never waits
    if here and not _speaker_here():
        raise ValueError('this machine has no local speaker')
    if here:
        speak._set_direct_hub_voices(None)   # speech kept on this machine uses local preferences
    if here or (not speak.defer(event, __file__) and not speak.forward_if_owned_elsewhere(event)):
        if not _speaker_here() and not os.environ.get("HEARWIRE_PHONE_LINE"):
            raise ValueError("source_only_no_route")
        who = dict(session=project or agent, title=project, source=agent)
        meta = {"language": language} if language else {}
        playback_id = event.get("_reply_line") or event.get("_playback_id")
        if playback_id:
            meta["playback_id"] = playback_id
        if os.environ.get("HEARWIRE_FROM_RELAY"):
            meta.update(policy_job.fields(event))
            if "_progress_key" in meta and event.get("_thread"):
                who.update(session=event["_thread"], title=event.get("_title") or project,
                           _thread=event["_thread"])
                if event.get("_origin"):
                    who["_origin"] = event["_origin"]
        if event.get("_mcp") is True:
            from mcp_inbox import playback_metadata
            session, receipt = playback_metadata(event)
            who.update(session)
            meta.update(receipt)
        speak.enqueue(text, kind, who=who, **meta)


def _stdin_text():
    """Piped text is UTF-8 whatever the console code page is (a Windows pipe would decode as ANSI)."""
    if sys.stdin is None or sys.stdin.isatty():
        raise ValueError("no text: pass it as an argument or pipe it on stdin")
    raw = getattr(sys.stdin, "buffer", sys.stdin).read()
    return raw.decode("utf-8-sig", "replace") if isinstance(raw, bytes) else raw


def _heartbeat_fresh():
    return os.path.exists(speak.HEARTBEAT) and time.time() - os.path.getmtime(speak.HEARTBEAT) < speak.HEARTBEAT_STALE_S


def _speaker_here():
    return routing.settings.get("local_speaker") is not False


def doctor(outcome=None):
    """Print the plain doctor report and return its exit code (0 when every check passed).

    When `outcome` is a dict it receives what this run already found: `checks` as (what, passed) pairs
    and `warnings`, the WARN and CHECK lines printed outside the checks list."""
    import diagnostics

    warnings = []

    def data(label, value):
        print(f"INFO {label} (diagnostic data): {json.dumps(diagnostics.data_text(value), ensure_ascii=False)}")

    wake = diagnostics.wake_report(ROOT)
    data("Wake status", " ".join(wake[key] for key in ("detail", "voice", "route") if wake.get(key)))
    from t3_remote import start_diagnostic

    status, path, warning = start_diagnostic()
    print(f"{'WARN' if status == 'warn' else 'INFO'} T3 phone Start" + (f": {warning}" if warning else ""))
    if status == "warn":
        warnings.append("T3 phone Start")
    data("T3 phone Start mode", path)
    if capability := diagnostics.t3_send_json_status():
        print(f"INFO T3 CLI thread send --json is {capability}.")
    if routing.settings.get("hub_serve"):
        from device_scope import diagnostics as desktop_diagnostics

        for device, allowed in desktop_diagnostics(Path.home() / routing.directory):
            if allowed:
                print("WARN Desktop can control agents and read replies on other machines.")
                warnings.append("Desktop scope")
            else:
                print("INFO Desktop is restricted to its own origin.")
            data("Desktop ID", device)
    tr = translator(routing.settings)
    checks = []          # (what, passed, what to do when it did not)
    phone_render = routing.settings.get("hub_serve") and routing.settings.get("phone_render", True)
    if sys.platform == "darwin" and routing.hub_speaker(routing.settings):
        for row in diagnostics.mac_hub_checks(ROOT, routing.settings):
            if row.get("detail"):
                data(row["summary"], row["detail"])
            if row["passed"] is not None:
                hint = " ".join([row["explain"], *row.get("commands", ())])
                checks.append((row["summary"], row["passed"], hint))
    elif phone_render and routing.hub_speaker(routing.settings):
        from phone import ffmpeg_path

        checks.append(("FFmpeg for phone playback", bool(ffmpeg_path()), "Install FFmpeg for phone clips."))
    if sys.platform == "win32" and routing.hub_speaker(routing.settings):
        up, detail = diagnostics.windows_hub_service(ROOT, "hub")
        checks.append(("Hearwire hub task", up, diagnostics.data_text(detail)))
        if not up:
            available, detail = diagnostics.windows_hub_port()
            checks.append(("Hub loopback port 3790", available, detail + " Run Get-NetTCPConnection -LocalPort 3790."))
        if phone_render:
            up, detail = diagnostics.windows_hub_service(ROOT, "phone")
            checks.append(("Hearwire phone renderer task", up, diagnostics.data_text(detail)))
        up, detail = diagnostics.windows_hub_service(ROOT, "relay")
        checks.append(("Hearwire local follower task", up, diagnostics.data_text(detail)))
        published, status, address_ok, address = diagnostics.windows_hub_access(routing.settings)
        data("Tailscale Serve status", status)
        checks.append(("Tailnet publication", published, "Run manually: " + diagnostics.installer.TAILSCALE_SERVE))
        checks.append(("Private HTTPS address for phone pairing", address_ok, address))
    if _speaker_here() or phone_render:
        status, summary = diagnostics.bella_playback(ROOT, diagnostics.installed_config(ROOT))
        print(f"{'WARN' if status == 'warn' else 'INFO'} {summary}")
        if status == "warn":
            warnings.append("Bella playback")
    if _speaker_here():
        if problem := diagnostics.spool_quarantine.problem(ROOT / "spool"):
            print("WARN Spool jobs need attention.")
            warnings.append("Speaker spool")
            data("Speaker spool", problem)
        checks.append((tr("doctor_model"), all((ROOT / "models" / f).is_file() for f in (
            "kokoro-v1.0.onnx", "voices-v1.0.bin")), tr("doctor_install")))
        checks.append((tr("doctor_heartbeat"), _heartbeat_fresh(), tr("doctor_heartbeat_hint")))
        try:
            import sounddevice
            if sys.platform == "win32":
                import audio_route
                import bgfx
                config = bgfx.cfg()
                for key in ("bgfx_out", "output_device"):
                    mode = "follow" if audio_route.follows(config, key) else config.get(key) or "default"
                    data(key, mode)
                target = audio_route.read_target().get("name") or "none"
                state = "live" if audio_route.live() else "last recorded"
                data(f"bgfx target ({state})", target)
                device = audio_route.resolve_output(sounddevice, config)
                name = sounddevice.query_devices(device)["name"]
            else:
                name = sounddevice.query_devices(kind="output")["name"]
        except Exception as exc:
            name = ""
            data("Audio probe", exc)
        label = tr("doctor_bella_output" if sys.platform == "win32" else "doctor_output")
        if name:
            data("Audio output", name)
        checks.append((label, bool(name), tr("doctor_device_hint", detail="See audio probe above.")))
    else:
        print("INFO " + tr("speaker_mode"))
        checks.append((tr("doctor_hub_required"), bool(routing.host or routing.settings.get("hub_serve")),
                       tr("doctor_hub_install")))
    if routing.error:
        data("Hub configuration", routing.error)
    checks.append((tr("doctor_settings"), not routing.error, "Check config.local.json."))
    if not routing.host and (routing.settings.get("hub_serve") or
                             (Path.home() / routing.directory / "approvals.json").is_file()):
        from approvals import doctor_status

        okay, detail = doctor_status(Path.home() / routing.directory)
        data("Phone approval policy", detail)
        checks.append(("Phone approval policy", okay, "Check the local approval rules, key and hub configuration."))
    hub_state = None
    if routing.host or routing.settings.get("hub_serve"):
        import hub_store
        from remote_relay import SSH
        try:
            if routing.host and routing.settings.get("hub_locked_down") is True:
                from relay_lockdown import verify
                verify(routing)
                okay = True
            elif routing.host:
                remote, detail = diagnostics.probe([*SSH, routing.host, "true"])
                if not remote:
                    raise ValueError(detail)
                command = hub_store.remote_command(routing.directory, "inspect")
                okay, detail = diagnostics.probe([*SSH, routing.host, command],
                                                 input=(ROOT / "core" / "hub_store.py").read_bytes())
                if not okay:
                    data("Hub directory probe", detail)
                try:
                    hub_state = json.loads(detail) if okay else None
                except (ValueError, RecursionError):
                    pass
            else:
                state = hub_state = hub_store.inspect(Path.home() / routing.directory)
                if routing.hub_speaker(routing.settings):
                    device = next((d for d in state["devices"] if d["id"] == routing.device
                                   and d["transport"] == "local"), {})
                    checks.append(("Hub's local speaker registered", bool(device), "Check hearwire-relay.log."))
                    checks.append(("Hub's local speaker online", device.get("online") is True,
                                   "Check the local speaker service."))
                    from desktop_control import relay_heartbeat_fresh

                    checks.append(("Hub's local follower heartbeat", relay_heartbeat_fresh(ROOT),
                                   "Check the local hearwire-relay service."))
                okay = True
            if routing.host:
                checks.append((tr("doctor_ssh"), True, ""))
            checks.append((tr("doctor_hub_devices"), okay, tr("doctor_hub_dir")))
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            data("Hub probe", exc)
            checks.append((tr("doctor_connection"), False, "Check the hub address, network and service."))
    status, detail, explain, _ = diagnostics.speaker_replies(hub_state, diagnostics.undelivered_counts())
    if status != "skip":
        print(f"CHECK {diagnostics.REPLIES_SUMMARY}: {explain}" if status == "warn" else
              f"INFO {diagnostics.REPLIES_SUMMARY}.")
        data(diagnostics.REPLIES_SUMMARY, detail)
        if status == "warn":
            warnings.append(diagnostics.REPLIES_SUMMARY)
    for name in ("speaker", "spoken", "hook", "relay", "input", "listener", "bgfx", "tap"):
        print("INFO " + tr("doctor_log", name=name,
                           path=diagnostics.data_text(Path(speak.VOICE_DIR) / f"hearwire-{name}.log")))
    for name in ("hook", "relay", "input"):
        legacy = Path.home() / ".hearwire" / f"hearwire-{name}.log"
        if legacy.exists():
            print("INFO " + tr("doctor_old_log", name=name, path=diagnostics.data_text(legacy)))
    print("INFO " + tr("doctor_service_log"))
    print("INFO " + privacy.storage_line(privacy.storage_report(privacy.storage_files(_privacy_roots()))))
    if routing.settings.get("hub_serve"):
        from delivery_receipts import Ledger

        info = Ledger(Path.home() / routing.directory).permissions()
        print("INFO Hub delivery receipt ledger. " + diagnostics.receipt_detail(info))
    data("Summary mode", routing.settings.get("summary", "off"))
    print("INFO " + privacy.summary_disclosure())
    if sys.platform == "darwin":
        state, permission, detail = diagnostics.mac_tap_status(Path.home() / ".local/bin/hearwire-tap", ROOT,
                                                               bgfx=routing.settings.get("bgfx"))
        if state == "missing":
            checks.append(("Hearwire Tap executable", False, detail))
        else:
            data("hearwire-tap", detail)
        if state in ("stale", "stopped", "unavailable"):
            data("Restart tap", diagnostics.TAP_RESTART)
        if permission == "denied":
            print("CHECK hearwire-tap: " + diagnostics.TAP_PERMISSION)
            warnings.append("hearwire-tap permission")
    elif sys.platform == "win32":
        command = ["schtasks", "/Query", "/TN", "Hearwire background fx", "/FO", "LIST"]
        try:
            result = subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=10,
                                    env=dict(os.environ, HEARWIRE_DIR=str(ROOT)))
            detail = (result.stdout or result.stderr).strip() or f"exit {result.returncode}"
        except (OSError, subprocess.SubprocessError) as exc:
            detail = str(exc)
        data("bgfx task", detail)
    for label, passed, hint in checks:
        print(f"OK {label}" if passed else f"CHECK {label}: {hint}")
    print("INFO " + tr("doctor_device", name=diagnostics.data_text(routing.device)))
    name = (tr("doctor_hub_remote", host=diagnostics.data_text(routing.host),
               directory=diagnostics.data_text(routing.directory)) if routing.host else
            tr("doctor_hub_local" if routing.settings.get("hub_serve") else "doctor_hub_none"))
    print("INFO " + tr("doctor_hub", name=name))
    if os.path.exists(speak.OFF):
        print("INFO " + tr("doctor_off", path=diagnostics.data_text(speak.OFF)))
    healthy = all(passed for _, passed, _ in checks)
    if outcome is not None:
        outcome.update(checks=[(label, passed) for label, passed, _ in checks], warnings=list(warnings))
    return int(not healthy)


STAR_MARKER = ROOT / ".github-star-shown"
STAR_LINE = "If Hearwire is useful, a star helps: https://github.com/writtenonwater99/hearwire-public"


def _doctor_star_line(outcome):
    """Print the one GitHub star line the first time doctor runs healthy, and record that it was shown.

    This is the only place Hearwire asks. Agents pass the line on once; they never star on their own.
    The decision reads only `outcome`, the results plain doctor already printed in this run: every check
    passed and no warning was shown. It runs no check of its own, so it never probes another machine or
    starts WSL. Without a clear healthy answer the line waits for a later run."""
    if routing.settings.get("github_star_prompt", True) is not True or STAR_MARKER.exists():
        return
    checks = outcome.get("checks") or []
    if not checks or not all(passed for _, passed in checks) or outcome.get("warnings", ["missing"]):
        return
    try:
        with STAR_MARKER.open("x"):
            pass
    except OSError:
        return
    print(STAR_LINE)


def _privacy_roots():
    return (ROOT, Path(speak.VOICE_DIR), Path.home() / ".hearwire")


def _log_since(path, offset):
    """(new lines, new offset). The speaker trims its log by rewriting it, so a shorter file restarts at 0."""
    try:
        size = os.path.getsize(path)
        if size < offset:
            offset = 0
        with open(path, "rb") as f:
            f.seek(offset)
            data = f.read()
    except OSError:
        return [], offset
    end = data.rfind(b"\n") + 1          # leave a line that is still being written for the next read
    return data[:end].decode("utf-8", "replace").splitlines(), offset + end


def self_test(timeout=180.0, poll=0.25):
    """Play one line on THIS machine and wait for the speaker's own report that it left the output
    device. A queued job proves nothing (the service may be down, the model missing, the device
    gone), so the installer and SETUP.md both end here. Exit code 0 only when the line played."""
    tr = translator(routing.settings)
    if not _speaker_here():
        print("CHECK " + tr("test_no_speaker"))
        return 2
    off = [p for p in (speak.OFF, os.path.join(speak.VOICE_DIR, "off")) if os.path.exists(p)]
    if off:
        print("CHECK " + tr("test_off", path=off[0]))
        return 1
    log_path = os.path.join(speak.VOICE_DIR, "hearwire-speaker.log")
    try:
        offset = os.path.getsize(log_path)
    except OSError:
        offset = 0
    deadline = time.monotonic() + timeout
    while not _heartbeat_fresh():
        if time.monotonic() >= deadline:
            print("CHECK " + tr("test_wait"))
            return 1
        time.sleep(poll)
    language = normalize_language(routing.settings.get("language"))
    text = TEST_TEXT if language == "en" else translator({"ui_lang": language})("test_text")
    speak.enqueue(text, start_speaker=False)
    seen, played = [], None
    while time.monotonic() < deadline and played is None:
        lines, offset = _log_since(log_path, offset)
        seen += lines
        for line in lines:
            if any(mark in line for mark in TEST_FAILURES):
                played = False
            elif "spoke speak " in line and f"chars={len(text)} " in line + " ":
                played = "pieces=0 " not in line
        if played is None:
            time.sleep(poll)
    if played:
        device = ""
        try:
            with open(log_path, encoding="utf-8", errors="replace") as f:
                ready = [m.group(1) for m in re.finditer(r"ready: .* out='([^']*)'", f.read())]
                device = tr("test_device", name=repr(ready[-1])) if ready else ""
        except OSError:
            pass
        print("OK " + tr("test_played", device=device))
        print(tr("test_ask"))
        return 0
    if played is None:
        print("CHECK " + (tr("test_timeout", seconds=timeout) if _heartbeat_fresh() else tr("test_stale")))
    else:
        print("CHECK " + tr("test_failed"))
    for line in seen[-8:] or [tr("test_no_log", path=log_path)]:
        print("     " + line)
    print(tr("test_next"))
    return 1


def main():
    os.umask(0o077)
    if sys.argv[1:2] == ["mcp"]:
        from mcp_cli import cli
        return cli(sys.argv[2:])
    if sys.argv[1:2] == ["secrets"]:
        from secret_identity import cli
        return cli(sys.argv[2:], routing)
    if len(sys.argv) > 2 and sys.argv[1] == "--event":     # the detached child of a deferred event
        try:
            deliver(speak.read_event())
        except Exception as exc:
            speak.log(f"cli: deferred event failed {exc!r}")
        return 0
    tr = translator(routing.settings)
    if ui_language(routing.settings) != "en" or sys.argv[1:2] == ["lang"]:
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure") and not stream.isatty():
                stream.reconfigure(encoding="utf-8")
    if sys.argv[1:2] == ["doctor"]:
        # Setup invokes this before the venv and hub dependencies are installed.
        parser = argparse.ArgumentParser(prog="hearwire doctor", description=tr("doctor_help"))
        parser.add_argument("--json", action="store_true")
        if parser.parse_args(sys.argv[2:]).json:
            import diagnostics

            report = diagnostics.report(ROOT, _heartbeat_fresh, speak.OFF)
            report["privacy"] = privacy.storage_report(privacy.storage_files(_privacy_roots()))
            print(json.dumps(report, ensure_ascii=True))
            return int(report["next"] is not None)
        outcome = {}
        status = doctor(outcome)
        if status == 0:
            _doctor_star_line(outcome)
        return status
    if len(sys.argv) > 1 and sys.argv[1] == "agent":
        import localchat
        return localchat.cli(sys.argv[2:], tr=tr)
    if len(sys.argv) > 1 and sys.argv[1] in ("tell", "sessions"):
        # parsed by hand: "--" separates the address from a message that may itself contain dashes
        import talkback
        try:
            return talkback.cli(sys.argv[1:], routing)
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            print(f"hearwire: {exc}", file=sys.stderr)
            return 1
    parser = argparse.ArgumentParser(prog="hearwire")
    commands = parser.add_subparsers(dest="cmd", required=True)
    say = commands.add_parser("say", help=tr("say_help"))
    say.add_argument("text", nargs="?")
    say.add_argument("--here", action="store_true", help=tr("here_help"))
    say.add_argument("--agent", default="generic")
    say.add_argument("--project", default="")
    say.add_argument("--kind", choices=["speak", "notify"], default="speak")
    say.add_argument("--lang", choices=LANGUAGES, help=tr("say_language_help"))
    progress = commands.add_parser("progress", help="Get a working terminal turn or report its public milestone")
    progress.add_argument("--thread", required=True, help="Local native session ID")
    progress.add_argument("--turn", help="Working revision printed by hearwire progress --thread ID")
    progress.add_argument("--opening", action="store_true",
                          help="Publish the agent's visible opening sentence once for this working turn")
    progress.add_argument("text", nargs="?", help="One short sentence intended for the listener")
    commands.add_parser("event", help=tr("event_help"))
    commands.add_parser("doctor", help=tr("doctor_help"))
    test = commands.add_parser("test", help=tr("test_help"))
    test.add_argument("--timeout", type=float, default=180.0)
    import hub
    import approvals
    import agent_cli
    import voice_commands
    import wake_cli
    hub.arguments(commands)
    approvals.arguments(commands)
    policy_commands.arguments(commands)
    agent_cli.arguments(commands)
    voice_commands.arguments(commands)
    wake_cli.arguments(commands)
    language_cli.arguments(commands, tr)
    privacy.arguments(commands)
    args = parser.parse_args()
    if args.cmd == "progress":
        import sqlite3
        from hook import inbox_hook

        try:
            if (os.path.exists(speak.OFF) or speak._muted(args.thread)
                    or speak.quiet.listen_mode(args.thread, strict=args.opening) == "off"):
                raise ValueError("voice is off for this thread")
            if args.opening:
                selected = routing.settings.get("spoken_opening_threads")
                if not isinstance(selected, list) or args.thread not in selected:
                    raise ValueError("this thread is not selected for spoken openings")
                if speak.SPEAK_MODE != "final":
                    raise ValueError("streaming voice already handles this thread's messages")
            value = inbox_hook.progress(speak.STATE, args.thread, revision=args.turn, text=args.text,
                                        opening=args.opening)
            if value is not None:
                print(value)
            return 0
        except (OSError, ValueError, sqlite3.Error) as exc:
            parser.exit(1, f"hearwire: {exc}\n")
    if args.cmd == "wake":
        try:
            return wake_cli.cli(args, ROOT, routing)
        except (OSError, ValueError, RuntimeError) as exc:
            parser.exit(1, f"hearwire: {exc}\n")
    if args.cmd == "approvals":
        try:
            return approvals.cli(args, routing)
        except (ValueError, OSError) as exc:
            parser.exit(2, f"hearwire: {exc}\n")
    if args.cmd == "privacy":
        try:
            spool = Path.home() / routing.directory if routing.settings.get("hub_serve") else None
            return (privacy.purge if args.privacy_action == "purge" else privacy.report)(_privacy_roots(), spool)
        except OSError as exc:
            parser.exit(1, f"hearwire: {exc}\n")
    if args.cmd in ("rules", "repeat", "say-more", "key-updates"):
        try:
            return policy_commands.cli(args, routing)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            parser.exit(2, f"hearwire: {exc}\n")
    if args.cmd in agent_cli.COMMANDS:
        try:
            return agent_cli.cli(args, ROOT, routing)
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
            parser.exit(1, f"hearwire: {exc}\n")
    if args.cmd == "voice":
        try:
            return voice_commands.cli(args, routing)
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
            parser.exit(2, f"hearwire: {exc}\n")
    if args.cmd == "lang":
        try:
            return language_cli.cli(args, routing, tr)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            parser.exit(1, "hearwire: " + tr("language_error", detail=exc) + "\n")
    if args.cmd in ("hub", "pair", "device", "devices", "switch", "mute", "unmute"):
        try:
            return hub.cli(args, routing)
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            parser.exit(2, f"hearwire: {tr(_CLI_ERRORS.get(str(exc), str(exc)))}\n")
    if args.cmd == "test":
        return self_test(args.timeout)
    try:
        if args.cmd == "event":
            event = json.loads(_stdin_text())
        else:
            event = dict(version=1, kind=args.kind, project=args.project, agent=args.agent,
                         text=args.text if args.text is not None else _stdin_text())
            if args.lang:
                event["language"] = args.lang
        if os.path.exists(speak.OFF):        # the same kill switch the hooks honour
            return 0
        deliver(event, here=getattr(args, 'here', False))
    except (ValueError, OSError) as exc:
        parser.exit(1, f"hearwire: {tr(_CLI_ERRORS.get(str(exc), str(exc)))}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
