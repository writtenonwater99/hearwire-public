"""Provision Hearwire inside one checkout and the current user's session.

Run through install.ps1 (Windows) or install.sh (macOS, Linux, WSL), which create .venv first.
Nothing here needs admin rights: models go into the checkout, services are per-user (a Scheduled
Task, a LaunchAgent or a systemd user unit) and hooks go into the agent settings under the home
directory, each behind a timestamped backup. Every step can be repeated.
"""
if __name__ == "__main__":  # run by path from core/: hook/ and desktop/ live at the checkout root
    import sys as _sys
    from os.path import abspath as _abspath, dirname as _dirname
    if _dirname(_dirname(_abspath(__file__))) not in _sys.path:
        _sys.path.insert(1, _dirname(_dirname(_abspath(__file__))))
import argparse
import base64
from codecs import BOM_UTF8
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import platform
import plistlib
import re
import xml.etree.ElementTree as ET
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.error import URLError

import install_paths as paths
from install_paths import Problem, atomic

if __name__ == "__main__" and "--dry-run" in sys.argv:
    sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "hook"))
import routing  # noqa: E402

# The macOS bundle can preview the destination before copying Core there.
if __name__ == "__main__" and "--dry-run" in sys.argv and os.environ.get("HEARWIRE_PLAN_ROOT"):
    ROOT = Path(os.environ["HEARWIRE_PLAN_ROOT"]).resolve()

WINDOWS = sys.platform == "win32"
PY = str(Path(sys.executable).absolute())
CLAUDE_PERMISSION_TOOLS = r"^(Bash|PowerShell|Edit|Write|MultiEdit|NotebookEdit|WebFetch|WebSearch|ExitPlanMode|mcp__.+)$"
CLAUDE_COMPLETION_EVENTS = ("PostToolUse", "PostToolUseFailure")
# agent -> (settings file, hook script, {event: hook options})
#   matcher  only fire for these notification types / tools
#   async    Claude Code does not wait for the hook: speech can never delay the agent.
#            UserPromptSubmit stays synchronous because its output ("voice off") is context.
#   timeout  override the command timeout in seconds for an event with a tighter limit.
AGENTS = {
    "claude": ("settings.json", "speak.py", {
        "Stop": {"async": True},
        "SessionStart": {"async": True},
        "SubagentStart": {"async": True},
        "SubagentStop": {"async": True},
        "PostToolUse": {"async": True, "matcher": CLAUDE_PERMISSION_TOOLS},
        "PostToolUseFailure": {"async": True, "matcher": CLAUDE_PERMISSION_TOOLS},
        "PermissionDenied": {"async": True},
        "SessionEnd": {"async": True},
        "Elicitation": {},
        "Notification": {"matcher": "permission_prompt|idle_prompt|elicitation_dialog", "async": True},
        "UserPromptSubmit": {},
    }),
    "codex": ("hooks.json", "codex.py", {
        "Stop": {},
        "PermissionRequest": {"matcher": "*"},
        "SessionStart": {},
        "PostToolUse": {"async": True, "matcher": "Bash|Edit|Write|apply_patch|mcp__.*"},
        "SubagentStop": {"async": True},
        "Interrupt": {"async": True, "timeout": 3},
        "UserPromptSubmit": {},
    }),
}
MODELS = {
    "kokoro-v1.0.onnx": ("7d5df8ecf7d4b1878015a32686053fd0eebe2bc377234608764cc0ef3636a6c5", 325_532_387),
    "voices-v1.0.bin": ("bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d", 28_214_398),
}
MODEL_BASE = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/"
MODEL_NETWORK_FAILURE = ".download-network-failure"
PORTAUDIO_HELP = """PortAudio is missing, so this machine cannot play audio yet.
Installing it needs admin rights: ask the user before running one of these, then rerun the installer.
  Debian, Ubuntu:  sudo apt-get install -y libportaudio2
  Fedora, RHEL:    sudo dnf install -y portaudio
  Arch:            sudo pacman -S --needed portaudio
  openSUSE:        sudo zypper install -y portaudio
A machine that only runs agents and has no loudspeaker does not need it:
rerun with --no-speaker --hub HOST instead."""


INSTRUCTION = ("When the user asks to move or mute the spoken voice, run `hearwire devices`, "
               "`hearwire switch <device words>`, or `hearwire mute` as needed. "
               "For problems, run `hearwire doctor --json` (ask first if it would contact a service or start WSL), "
               "explain its suggestions, and ask before applying any fix or making other system changes.")
LEGACY_INSTRUCTIONS = (
    b"To move or mute the spoken voice, run `hearwire devices`, `hearwire switch <device words>`, or `hearwire mute`.",
    b"To move, mute or repair the spoken voice, run `hearwire devices`, `hearwire switch <device words>`, "
    b"`hearwire mute`, or `hearwire doctor --json` and follow its fixes.",
    b"For read-only checks, inspect Hearwire logs or run `hearwire doctor --json`. "
    b"Ask first if doctor would contact a service or start WSL. "
    b"Explain doctor's suggestions and ask before changing anything.",
)


def say(message):
    print(message, flush=True)


BACKUP_SUBFOLDER = "hearwire-backups"


def backup_location():
    """Where settings snapshots go: ~/.hearwire/backups, or a hearwire-backups folder inside the folder
    HEARWIRE_BACKUP_DIR names. That folder itself may be the user's own, so it is never made private."""
    override = os.environ.get("HEARWIRE_BACKUP_DIR")
    if override:
        return paths.absolute(Path(override) / BACKUP_SUBFOLDER)
    return paths.absolute(Path.home() / ".hearwire" / "backups")


def backup_directory():
    """Create or repair the private backup folder: 0700, or a private DACL on Windows. Only this
    Hearwire-named folder is changed; its parent keeps the permissions it already has."""
    folder = backup_location()
    if os.name == "nt":
        from windows_acl import harden_path
        paths.make_directory(folder)
        harden_path(folder)
    else:
        with paths._directory(folder, create=True) as fd:
            if os.fstat(fd).st_uid != os.getuid():
                raise Problem(f"{folder} belongs to another user. Inspect it before rerunning Hearwire.")
            os.fchmod(fd, 0o700)
    return folder


def backup_prefix(path):
    """Name snapshots after the resolved target, so two files called settings.json never share a series."""
    target = paths.absolute(path)
    digest = hashlib.sha256(str(target).encode("utf-8", "surrogatepass")).hexdigest()[:16]
    return re.sub(r"[^A-Za-z0-9._-]", "_", target.name)[:64] + "." + digest


def backups_for(path, folder=None):
    """Snapshots of one target, newest first."""
    folder = backup_directory() if folder is None else folder
    pattern = re.compile(re.escape(backup_prefix(path)) + r"\.hearwire-(\d+)\.bak")
    found = [(int(match[1]), candidate) for candidate in folder.iterdir()
             if (match := pattern.fullmatch(candidate.name))]
    return [candidate for _, candidate in sorted(found, reverse=True)]


def sibling_backups(path):
    """Backups that older versions wrote beside the target itself."""
    path = Path(path)
    pattern = re.compile(re.escape(path.name) + r"\.hearwire-\d+\.bak")
    try:
        return sorted(candidate for candidate in path.parent.iterdir() if pattern.fullmatch(candidate.name))
    except OSError:
        return []


def note_sibling_backups(path):
    """Name, in one line, the backups an older version left beside the file. They are never deleted here."""
    old = sibling_backups(path)
    if old:
        say(f"Older Hearwire backups of {path.name} remain in {path.parent} and can contain credentials: "
            f"{', '.join(candidate.name for candidate in old)}. New backups go to {backup_location()}. "
            "Delete the old ones when you no longer need them.")


def backup_settings(path, *, minimum_interval_s=0):
    """Back up a regular file privately under backup_directory(), retaining three snapshots per target
    and coalescing close writes if requested."""
    path = Path(path)
    folder = backup_directory()
    prefix = backup_prefix(path)
    pattern = re.compile(re.escape(prefix) + r"\.hearwire-(\d+)\.bak")

    def snapshots():
        return [(int(match[1]), candidate) for candidate in folder.iterdir()
                if (match := pattern.fullmatch(candidate.name))]

    previous = snapshots()
    for _, candidate in previous:
        paths.inspect(candidate)
    latest = max((stamp for stamp, _ in previous), default=0)
    now = time.time_ns()
    if minimum_interval_s and latest and now - latest < minimum_interval_s * 1_000_000_000:
        return None
    stamp = max(now, latest + 1)
    with paths.read(path) as src:
        while True:
            backup = folder / f"{prefix}.hearwire-{stamp}.bak"
            try:
                if os.name == "nt":
                    from windows_acl import create_private_file, harden_path
                    paths.inspect(backup)
                    with create_private_file(backup) as dst:
                        try:
                            shutil.copyfileobj(src, dst)
                        except BaseException:
                            dst.close()
                            paths.unlink(backup)
                            raise
                else:
                    with paths.staged_file(backup, replace=False) as dst:
                        shutil.copyfileobj(src, dst)
                break
            except FileExistsError:
                src.seek(0)
                stamp += 1
    for i, (_, candidate) in enumerate(sorted(snapshots(), reverse=True)):
        if i >= 3:
            paths.unlink(candidate)
        elif candidate != backup:
            if os.name == "nt":
                paths.inspect(candidate)
                harden_path(candidate)
            else:
                with paths.read(candidate) as stream:
                    os.fchmod(stream.fileno(), 0o600)
    return backup


def save_config(path, config, wanted):
    if wanted != config:
        if paths.inspect(path):
            backup_settings(path)
        atomic(path, (json.dumps(wanted, indent=2) + "\n").encode())


def settings(path):
    """The JSON object in `path` ({} if the file is absent). Problem if it is not a JSON object."""
    try:
        content = paths.read_bytes(path, default=b"{}")
        data = json.loads(content.decode("utf-8-sig"))
    except Problem:
        raise
    except (OSError, ValueError) as e:
        raise Problem(f"{path} is not valid JSON ({e}). Fix or remove it, then rerun.")
    if not isinstance(data, dict):
        raise Problem(f"{path} does not hold a JSON object. Fix or remove it, then rerun.")
    return data


def tap_paths(home, owner, *, uninstall=False):
    plist = home / "Library/LaunchAgents/hearwire-tap.plist"
    app = home / "Library/Application Support/Hearwire/HearwireTap.app"
    link = home / ".local/bin/hearwire-tap"
    binary = app / "Contents/MacOS/hearwire-tap"
    content = paths.read_bytes(plist, default=b"")
    if paths.inspect(plist):
        try:
            current = plistlib.loads(content).get("EnvironmentVariables", {}).get("HEARWIRE_DIR")
        except (AttributeError, ValueError, plistlib.InvalidFileException):
            current = None
        if not current or Path(current) != owner:
            if uninstall:
                return None
            raise Problem(f"{plist} belongs to another installation.")
    elif uninstall:
        return None
    elif paths.inspect(app, "dir") or paths.inspect(link, "link"):
        raise Problem("Inspect the existing Hearwire Tap installation before replacing it.")
    if paths.inspect(link, "link") and Path(os.readlink(link)) != binary:
        raise Problem(f"Inspect the existing Hearwire Tap CLI link: {link}")
    verify_tree(app)
    return plist, app, link, binary


def verify_tree(root):
    if paths.inspect(root, "dir"):
        for folder, dirs, files in os.walk(root):
            for name in dirs:
                paths.inspect(Path(folder) / name, "dir")
            for name in files:
                paths.inspect(Path(folder) / name)


def publish_tap_bundle(source, destination):
    """Stage the entire app beside its destination before moving it into place."""
    verify_tree(source)
    verify_tree(destination)
    paths.make_directory(destination.parent)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".hearwire-tap-") as directory:
        staged, previous = (Path(directory) / name for name in ("new.app", "old.app"))
        shutil.copytree(source, staged)
        if paths.inspect(destination, "dir"):
            destination.rename(previous)
        try:
            staged.rename(destination)
        except OSError:
            if previous.is_dir():
                previous.rename(destination)
            raise


def deploy_tap(source, owner, home=None):
    plist, app, link, binary = tap_paths(home or Path.home(), owner)
    log = owner / "hearwire-tap.log"
    paths.inspect(log)
    paths.make_directory(link.parent)
    publish_tap_bundle(source, app)
    if not paths.inspect(link, "link"):
        link.symlink_to(binary)
    write_tap_agent(plist, owner, binary)


def write_tap_agent(plist, owner, binary):
    atomic(plist, plistlib.dumps({
        "Label": "hearwire-tap",
        "ProgramArguments": [str(binary), "run"],
        "EnvironmentVariables": {"HEARWIRE_DIR": str(owner)},
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 10,
        "ProcessType": "Interactive",
        "StandardErrorPath": str(owner / "hearwire-tap.log"),
    }))


MAC_TAP_SAVED_OFF = "Hearwire Tap stays off because you turned it off. Run `hearwire-tap on` to turn it back on."
MAC_TAP_RELEASE = {
    "filename": "HearwireTap-1.0.zip",
    "url": "https://hearwire.com/downloads/HearwireTap-1.0.zip",
    "size": 130676,
    "sha256": "c480cc1f58226c0a705e59c6586c6b5db1c8c7b3cfd7f79d848a0d86c6a8b72e",
}


def _macos_supports_tap():
    ver = platform.mac_ver()[0]
    if not ver:
        return True
    parts = [int(piece) for piece in ver.split(".")[:2] if piece.isdigit()]
    return tuple(parts) >= (14, 2) if parts else True


# Only Hearwire's own Developer ID build may be reused in place. An ad-hoc or Apple Development
# build passes a plain `codesign --verify`, so the reuse check pins the signer as well.
MAC_TAP_VERSION = "1.0"
MAC_TAP_REQUIREMENT = (
    'anchor apple generic and identifier "com.hearwire.tap"'
    " and certificate 1[field.1.2.840.113635.100.6.2.6] exists"
    " and certificate leaf[field.1.2.840.113635.100.6.1.13] exists"
    ' and certificate leaf[subject.OU] = "525J38588C"'
)


def _verify_notarized_tap(app):
    """True only for the notarized Developer ID HearwireTap.app of the pinned version."""
    try:
        info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
    except (OSError, ValueError, plistlib.InvalidFileException):
        return False
    if not isinstance(info, dict) or str(info.get("CFBundleShortVersionString", "")).strip() != MAC_TAP_VERSION:
        return False
    checks = (
        ["codesign", "--verify", "--deep", "--strict", "--test-requirement", "=" + MAC_TAP_REQUIREMENT, str(app)],
        ["spctl", "--assess", "--type", "execute", str(app)],
    )
    return all(subprocess.run(argv, capture_output=True).returncode == 0 for argv in checks)


def _install_notarized_mac_tap(home):
    """Download, SHA-256 + Gatekeeper verify, and deploy notarized HearwireTap.app (macOS 14.2+).

    Every failure, including a leftover Tap or a plist from a moved checkout, is a warning: the
    rest of install.sh (hooks, relay) must still run."""
    from verified_download import download

    try:
        plist, app, link, binary = tap_paths(home, ROOT)
        already_valid = (paths.inspect(app, "dir") and binary.is_file()
                         and _verify_notarized_tap(app))
        if already_valid:
            paths.make_directory(link.parent)
            if not paths.inspect(link, "link"):
                link.symlink_to(binary)
            write_tap_agent(plist, ROOT, binary)
        else:
            with tempfile.TemporaryDirectory(prefix="hearwire-tap-dl-") as directory:
                stage = Path(directory)
                archive = stage / MAC_TAP_RELEASE["filename"]
                say("Downloading signed and notarized Hearwire Tap for macOS background muffle...")
                download(MAC_TAP_RELEASE["url"], archive,
                         sha256=MAC_TAP_RELEASE["sha256"],
                         size=MAC_TAP_RELEASE["size"],
                         max_bytes=MAC_TAP_RELEASE["size"],
                         timeout=30)
                subprocess.run(["ditto", "-x", "-k", str(archive), str(stage)], check=True, capture_output=True)
                staged_app = stage / "HearwireTap.app"
                if not staged_app.is_dir():
                    raise ValueError("HearwireTap-1.0.zip did not contain HearwireTap.app")
                subprocess.run(["codesign", "--verify", "--deep", "--strict",
                                "--test-requirement", "=" + MAC_TAP_REQUIREMENT, str(staged_app)],
                               check=True, capture_output=True)
                subprocess.run(["spctl", "--assess", "--type", "execute", str(staged_app)],
                               check=True, capture_output=True)
                deploy_tap(staged_app, ROOT, home=home)
        domain = f"gui/{os.getuid()}"
        subprocess.run(["launchctl", "bootout", f"{domain}/hearwire-tap"], capture_output=True)
        # bootout can finish asynchronously; retry bootstrap so a reinstall never leaves Tap stopped.
        bootstrap_launch_agent(plist, domain)
        if (ROOT / "tap-stop").exists():
            say(MAC_TAP_SAVED_OFF)
        else:
            say("Allow Hearwire Tap in the one-time System Audio Recording prompt to enable macOS ducking.")
        return True
    except (OSError, ValueError, URLError, subprocess.SubprocessError) as exc:
        say(f"Warning: could not install notarized Hearwire Tap ({exc}). Continuing without background muffle.")
        return False


def mac_tap(home, uninstall=False, *, prefer_notarized=False):
    if prefer_notarized and not uninstall:
        # A signing identity in the environment must not turn a notarized request into a local
        # swiftc build; main() asks for the local build explicitly (bgfx True + HEARWIRE_TAP_SIGN).
        if os.environ.get("HEARWIRE_NO_TAP") == "1" or not _macos_supports_tap():
            return False
        return _install_notarized_mac_tap(home)
    installed = tap_paths(home, ROOT, uninstall=uninstall)
    if uninstall:
        if installed is not None:
            plist, app, link, _ = installed
            subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/hearwire-tap"], capture_output=True)
            paths.unlink(link, kind="link")
            if paths.inspect(app, "dir"):
                shutil.rmtree(app)
            paths.unlink(plist)
        paths.unlink(ROOT / "tap-stop")
        return False
    try:
        subprocess.run(["xcrun", "--find", "swiftc"], capture_output=True, check=True)
        identity = os.environ.get("HEARWIRE_TAP_SIGN")
        if not identity:
            identities = subprocess.check_output(["security", "find-identity", "-v", "-p", "codesigning"],
                                                 text=True)
            if not any(name in identities for name in ('"Apple Development:', '"Developer ID Application:')):
                say("Warning: no signing identity for hearwire-tap. Continuing without the effect.")
                return False
        if (ROOT / "tap-stop").exists():
            say(MAC_TAP_SAVED_OFF)
        else:
            say("Allow Hearwire Tap in the one-time System Audio Recording prompt to enable macOS ducking.")
        subprocess.run(["bash", str(ROOT / "tools/mac-tap/build.sh"), "install"], check=True,
                       env=dict(os.environ, HEARWIRE_DIR=str(ROOT), HEARWIRE_TAP_PYTHON=PY))
        return True
    except (OSError, subprocess.SubprocessError) as exc:
        say(f"Warning: could not install hearwire-tap ({exc}). Continuing without the effect.")
        return False


_PS_QUOTES = "'\u2018\u2019\u201a\u201b"
_POWERSHELL_EXE = "System32/WindowsPowerShell/v1.0/powershell.exe"
_POWERSHELL_FLAGS = " -NoProfile -NonInteractive -EncodedCommand "


def powershell_literal(value):
    return "'" + "".join(c * 2 if c in _PS_QUOTES else c for c in value) + "'"


class HookPathProblem(Problem):
    """The selected shell cannot safely carry a hook path."""


def hook_command(script, *, shell=None):
    """Build the command for the adapter's shell, with a portable Windows Codex launcher."""
    script = ROOT / "hook" / script
    if not WINDOWS:
        return shlex.join([PY, str(script)])
    shell = shell or {"speak.py": "bash", "codex.py": "codex"}.get(script.name, "cmd")
    parts = [PureWindowsPath(p).as_posix() for p in (PY, script)]
    if shell == "cmd":
        # Aider uses subprocess with shell=True. Its outer /c quotes are added by
        # Python. Percent and delayed expansion can still happen inside quotes.
        if any(c in '%!"<>|' or ord(c) < 32 for p in parts for c in p):
            raise HookPathProblem("Windows Command Prompt cannot safely run this hook from a path "
                                  'containing %, !, ", <, >, |, or control characters. '
                                  "Use a checkout and Python path without those characters.")
        return " ".join(f'"{p}"' for p in parts)
    if shell == "codex":
        if all(re.fullmatch(r"[A-Za-z0-9._/:-]+", p) for p in parts):
            return " ".join(parts)
        # Codex normally runs PowerShell and can fall back to cmd.exe. Pass the
        # same literal invocation through either outer shell as a single token.
        launcher = (PureWindowsPath(os.environ.get("SystemRoot") or r"C:\Windows") / _POWERSHELL_EXE).as_posix()
        if not re.fullmatch(r"[A-Za-z]:/[A-Za-z0-9._/-]+", launcher):
            raise HookPathProblem("Codex needs a Windows PowerShell system path that Command Prompt and "
                                  "PowerShell can both launch. Use a standard Windows PowerShell installation.")
        invocation = "& " + " ".join(map(powershell_literal, parts)) + "; exit $LASTEXITCODE"
        return launcher + _POWERSHELL_FLAGS + base64.b64encode(invocation.encode("utf-16-le")).decode("ascii")
    if shell == "powershell":
        if all(re.fullmatch(r"[A-Za-z0-9._/: -]+", p) for p in parts):
            return "& " + " ".join(f'"{p}"' for p in parts)
        return "& " + " ".join(map(powershell_literal, parts))
    if shell != "bash":
        raise ValueError("Unknown hook shell.")
    # Keep existing commands stable when Bash double quotes carry the path literally.
    return " ".join(shlex.quote(p) if any(c in p for c in '"$`\\') else f'"{p}"' for p in parts)


def _hook_script(entry):
    """Extract the Python script from this or an older Hearwire hook command."""
    command = entry.get("command") if isinstance(entry, dict) else None
    if not isinstance(command, str):
        return ""
    if WINDOWS:
        launcher, flags, payload = command.partition(_POWERSHELL_FLAGS)
        if flags and launcher.casefold().endswith("/" + _POWERSHELL_EXE.casefold()):
            try:
                invocation = base64.b64decode(payload, validate=True).decode("utf-16-le")
            except ValueError:
                return ""
            if not invocation.endswith("; exit $LASTEXITCODE"):
                return ""
            command = invocation.removesuffix("; exit $LASTEXITCODE")
        command = command.replace("\\", "/")
    literal = r"'((?:[^']|'')*)'"
    quoted = re.fullmatch(r"& " + literal + " " + literal, command) if WINDOWS else None
    try:
        parts = ([re.sub(r"([" + _PS_QUOTES + r"])\1", r"\1", value) for value in quoted.groups()]
                 if quoted else shlex.split(command.removeprefix("& ")))
    except ValueError:
        return ""
    if len(parts) != 2 or not re.fullmatch(r"pythonw?(?:[0-9.]+)?(?:\.exe)?", Path(parts[0]).name, re.I):
        return ""
    return Path(parts[1]).as_posix()


def _ours(entry, script):
    actual = _hook_script(entry)
    want = (ROOT / "hook" / script).as_posix()
    return actual.casefold() == want.casefold() if WINDOWS else actual == want


AGENT_HOME_ENV = {"claude": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME"}
AGENT_NOTES = {"claude": "CLAUDE.md", "codex": "AGENTS.md"}


def agent_path(path, home):
    """Allow an existing dotfiles target inside the user's home, then operate on its real path."""
    path = paths.absolute(path)
    try:
        paths.inspect(path)
    except Problem:
        try:
            target = path.resolve(strict=True)
        except FileNotFoundError:
            try:
                target = path.parent.resolve(strict=True) / path.name
            except (OSError, RuntimeError):
                raise Problem(f"Inspect the linked agent file before continuing: {path}") from None
            if os.path.lexists(target):
                raise Problem(f"Inspect the linked agent file before continuing: {path}") from None
        except (OSError, RuntimeError):
            raise Problem(f"Inspect the linked agent file before continuing: {path}") from None
        if target == path or not target.is_relative_to(home.resolve()):
            raise Problem(f"Inspect the linked agent file outside the home directory: {path}")
        paths.inspect(target)
        return target
    return path


def targets(home, uninstall=False, *, env=None):
    """(agent, settings path) for each agent that is installed for this user."""
    for agent, (filename, _, _) in AGENTS.items():
        override = (os.environ if env is None else env).get(AGENT_HOME_ENV[agent])
        directory = Path(override).expanduser() if override else home / ("." + agent)
        if not os.path.lexists(directory) and (uninstall or not shutil.which(agent)):
            continue
        path = directory / filename
        # a settings file kept in a dotfiles repository is a symlink: write through it
        yield agent, path


def wire(home, uninstall=False, *, phone_approvals=False, no_instructions=False, env=None, validate_only=False,
         backups=True):
    """Merge (or remove) the hooks in each detected agent's settings. Returns a list of problems;
    a file that cannot be parsed is reported and left untouched, never overwritten."""
    problems = []
    for agent, path in targets(home, uninstall, env={} if env is None else env):
        directory = path.parent
        _, script, events = AGENTS[agent]
        if agent == "claude":
            events = dict(events, PermissionRequest={"approval_only": True})
        try:
            dest = agent_path(path, home)
            if backups and not validate_only and dest != paths.absolute(path):
                say(f"Settings are linked to {dest}; private backups are stored in {backup_location()}.")
            path = dest
            if backups and not validate_only:
                note_sibling_backups(path)
            data = settings(path)
            instructions = agent_path(directory / AGENT_NOTES[agent], home)
            old = paths.read_bytes(instructions, default=b"")
            hooks = data.get("hooks", {})
            if not isinstance(hooks, dict) or not all(isinstance(g, list) for g in hooks.values()):
                raise Problem(f"{path}: \"hooks\" is not in the expected shape; left untouched.")
            command = hook_command(script)
        except Problem as e:
            problems.append(str(e))
            continue
        if validate_only:
            continue
        if uninstall and not hooks:
            continue
        before = json.dumps(data)
        data["hooks"] = hooks
        removed = False
        for event, options in events.items():
            remove_event = uninstall or (options.get("approval_only") and not phone_approvals)
            timeout = options.get("timeout", 35 if event == "PermissionRequest" and phone_approvals else 10)
            entry = {"type": "command", "command": command, "timeout": timeout}
            if WINDOWS and agent == "claude":
                entry["shell"] = "bash"
            if options.get("async"):
                entry["async"] = True
            groups = hooks.get(event, [])
            found = False
            for group in groups[:]:
                entries = group.get("hooks") if isinstance(group, dict) else None
                if not isinstance(entries, list):
                    continue
                touched = False
                for existing in entries[:]:
                    if not _ours(existing, script):
                        continue
                    touched = True
                    if remove_event or found:
                        entries.remove(existing)
                        removed = True
                    elif (agent == "claude" and event in CLAUDE_COMPLETION_EVENTS
                          and group.get("matcher") != options["matcher"] and len(entries) > 1):
                        entries.remove(existing)
                        groups.append(dict(matcher=options["matcher"], hooks=[entry]))
                    else:
                        entries[entries.index(existing)] = entry          # same place, current form
                        if len(entries) == 1 and "matcher" in options:
                            group["matcher"] = options["matcher"]
                    found = True
                if touched and not entries:
                    groups.remove(group)
            if not remove_event and not found:
                group = {"matcher": options["matcher"]} if "matcher" in options else {}
                hooks.setdefault(event, groups).append(dict(group, hooks=[entry]))
            if found and not groups:
                hooks.pop(event, None)
        if not hooks:
            data.pop("hooks", None)
        existing_settings = paths.inspect(path)
        if before != json.dumps(data) and (not uninstall or existing_settings):
            if existing_settings and backups:
                backup = backup_settings(path)
                say(f"Backed up {path} to {backup}")
            atomic(path, (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
            say(f"{'Removed Hearwire hooks from' if uninstall else 'Hooks written to'} {path}")
        if uninstall and not removed:
            continue
        shared = uninstall and any(
            "/hook/" + script in str(group).replace("\\\\", "/")
            or (isinstance(group, dict) and isinstance(group.get("hooks"), list)
                and any(_hook_script(entry).endswith("/hook/" + script) for entry in group["hooks"]))
            for groups in hooks.values() for group in groups
        )
        new = update_instruction(old, uninstall=uninstall, shared=shared, opt_out=no_instructions)
        if new != old:
            if not uninstall and no_instructions:
                say(f"Removing obsolete Hearwire instructions from {instructions}.")
            elif not uninstall:
                say(f"Adding the Hearwire repair instruction to {instructions}; use --no-instructions to skip it.")
            if paths.inspect(instructions) and backups:
                note_sibling_backups(instructions)
                backup_settings(instructions)
            atomic(instructions, new)
    return problems


def update_instruction(old, *, uninstall, shared, opt_out):
    bom = BOM_UTF8 if old.startswith(BOM_UTF8) else b""
    lines = old[len(bom):].splitlines(keepends=True)
    marker = INSTRUCTION.encode()
    keep = not uninstall or shared
    migrate = keep and not opt_out
    present = any(line.rstrip(b"\r\n") == marker for line in lines)
    result = []
    for line in lines:
        content = line.rstrip(b"\r\n")
        if content in LEGACY_INSTRUCTIONS:
            if migrate and not present:
                result.append(marker + line[len(content):])
                present = True
        elif content != marker or keep:
            result.append(line)
    body = b"".join(result)
    if not uninstall and migrate and not present:
        body += (b"\n" if body and not body.endswith((b"\n", b"\r")) else b"") + marker + b"\n"
    return bom + body


WINDOWS_REGISTER = """
$ErrorActionPreference = 'Stop'
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$a = New-ScheduledTaskAction -Execute $env:HW_EXE -Argument $env:HW_ARGS
$t = New-ScheduledTaskTrigger -AtLogOn -User $user
$p = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$s = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName $env:HW_TASK -Action $a -Trigger $t -Principal $p -Settings $s -Force:($env:HW_REPLACE -eq 'yes') | Out-Null
Start-ScheduledTask -TaskName $env:HW_TASK
"""
# The task runs python inside a headless console host, and ending the task ends only that host.
# Find the python process by the script path on its command line, with any ssh it started.
WINDOWS_KILL = r"""
$all = @(Get-CimInstance Win32_Process)
$mine = @($all | Where-Object { $_.ProcessId -ne $PID -and $_.Name -like 'python*' -and $_.CommandLine -and ($_.CommandLine -match ('(?:^|[\s"])' + [regex]::Escape($env:HW_MATCH) + '(?:$|[\s"])')) })
$ids = @($mine | ForEach-Object { $_.ProcessId })
$kids = @($all | Where-Object { $ids -contains $_.ParentProcessId -and $_.Name -eq 'ssh.exe' })
foreach ($x in @($mine) + $kids) { Stop-Process -Id $x.ProcessId -Force -ErrorAction SilentlyContinue }
"""


def powershell(command, check=True, **env):
    return subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                           "-Command", command], env=dict(os.environ, **env), check=check)


def windows_action(argv):
    """(executable, arguments) for the Scheduled Task. python.exe is a console program: started
    directly by an interactive task it puts a console window on the desktop at every logon, for
    as long as the service runs. conhost --headless gives it a console nobody sees."""
    conhost = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "conhost.exe"
    if conhost.exists():
        return str(conhost), "--headless " + subprocess.list2cmdline(argv)
    return argv[0], subprocess.list2cmdline(argv[1:])


def systemd_session():
    return shutil.which("systemctl") and subprocess.run(
        ["systemctl", "--user", "show-environment"], capture_output=True).returncode == 0


def service_conflict(path, uninstall):
    if uninstall:
        say(f"Kept {path}: current checkout does not own it.")
        return False
    raise Problem(f"{path} belongs to another installation. Remove it from its owning checkout first.")


def windows_task_owned(xml, script, args, *, root=None):
    root = ROOT if root is None else root
    try:
        # schtasks can print an XML document labelled UTF-16 using the console
        # code page when stdout is redirected. Parse decoded text in that case.
        if isinstance(xml, bytes) and 0 not in xml and b"UTF-16" in xml.upper():
            xml = xml.decode("oem" if os.name == "nt" else "utf-8")
        task = ET.fromstring(xml)
        actions = list(task.find("{*}Actions"))
        if len(actions) != 1 or actions[0].tag.split("}")[-1] != "Exec":
            return False
        action = actions[0]
        exe = Path(action.findtext("{*}Command", ""))
        arguments = action.findtext("{*}Arguments", "")
        python = str(root / ".venv/Scripts/python.exe")
        target = [str(root / script), *args]
        direct = exe == Path(python) and arguments == subprocess.list2cmdline(target)
        host, headless = windows_action([python, *target])
        return direct or (exe == Path(host) and arguments == headless)
    except (ET.ParseError, UnicodeError, TypeError):
        return False


SERVICE_ARGS = {"speaker": ["run"], "background fx": ["run"], "hub": ["hub", "serve"]}
HUB_UNITS = {"hub": "hearwire.py", "phone": "phone.py", "speaker": "speaker.py", "relay": "hook/remote_relay.py"}
HUB_ROLE_CHANGE = "To change roles, uninstall, move aside config.local.json and the hub directory, then reinstall."


def unit_path(name):
    return Path.home() / ".config/systemd/user" / f"hearwire-{name}.service"


def unit_contents(name, script, *, uninstall=False):
    path = unit_path(name)
    unit = paths.read_bytes(path, default=b"")
    if not paths.inspect(path):
        return None
    commands = [line[10:] for line in unit.decode("utf-8").splitlines() if line.startswith("ExecStart=")]
    owned = [str(ROOT / ".venv/bin/python"), str(ROOT / script), *SERVICE_ARGS.get(name, [])]
    expected = " ".join(json.dumps(x).replace("%", "%%").replace("$", "$$") for x in owned)
    return unit if commands == [expected] else service_conflict(path, uninstall)


MAC_HUB_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


def launch_agent_path(name):
    return Path.home() / "Library/LaunchAgents" / f"hearwire-{name}.plist"


def launch_agent_domain(name=None):
    domain = f"gui/{os.getuid()}"
    return f"{domain}/hearwire-{name}" if name else domain


def launch_agent_contents(name, argv, *, uninstall, strict=False):
    path = launch_agent_path(name)
    if not paths.inspect(path):
        return None
    try:
        content = paths.read_bytes(path)
        plist = plistlib.loads(content)
        python = str(ROOT / ".venv/bin/python")
        if plist.get("ProgramArguments") == [python, *argv[1:]]:
            if not strict or (plist.get("Label") == "hearwire-" + name and plist.get("Program", python) == python):
                return content
    except (AttributeError, plistlib.InvalidFileException, ValueError):
        pass
    return service_conflict(path, uninstall)


def launch_agent_field(output, field):
    prefix = field + " = "
    return next((line.strip()[len(prefix):] for line in output.splitlines()
                 if line.strip().startswith(prefix)), None)


def mac_launchctl(*args, check=True):
    return subprocess.run(["launchctl", *args], check=check, capture_output=True, text=True,
                          errors="replace", timeout=15)


def mac_agent_status(name):
    target = launch_agent_domain(name)
    result = mac_launchctl("print", target, check=False)
    if result.returncode == 0:
        source = launch_agent_field(result.stdout, "path")
        program = launch_agent_field(result.stdout, "program")
        state = launch_agent_field(result.stdout, "state")
        if source and program and state:
            return Path(source), Path(program), state
    elif "Could not find service" in result.stderr:
        return None
    raise Problem(f"Could not determine whether {target} is loaded.")


def owns_mac_hub_agent(name, status):
    return status[:2] == (launch_agent_path(name), ROOT / ".venv/bin/python")


def mac_hub_agent_state(name, argv, *, uninstall=False):
    content = launch_agent_contents(name, argv, uninstall=uninstall, strict=True)
    if content is False:
        return False
    status = mac_agent_status(name)
    loaded = status is not None
    if loaded and (content is None or not owns_mac_hub_agent(name, status)):
        return service_conflict(launch_agent_domain(name), uninstall)
    return content, loaded, loaded and status[2] == "running"


def stop_mac_hub_agent(name):
    status = mac_agent_status(name)
    if status is None:
        return
    if not owns_mac_hub_agent(name, status):
        service_conflict(launch_agent_domain(name), False)
    mac_launchctl("bootout", launch_agent_domain(name))
    for _ in range(5):
        if mac_agent_status(name) is None:
            return
        time.sleep(1)
    raise Problem(f"hearwire-{name} is still loaded after launchctl bootout.")


def bootstrap_launch_agent(path, domain):
    # bootout can finish asynchronously; bootstrap fails until it has.
    for attempt in range(5):
        last = attempt == 4
        if subprocess.run(["launchctl", "bootstrap", domain, str(path)], check=last,
                          capture_output=not last).returncode == 0:
            break
        time.sleep(1)


def services(name, script, uninstall, *, strict_removal=False, mac_hub=False, windows_hub=False):
    argv = [PY, str(ROOT / script), *SERVICE_ARGS.get(name, [])]
    label = "hearwire-" + name

    def run(*args, check=True):
        return subprocess.run(args, check=check)
    if WINDOWS:
        task = "Hearwire " + name
        marker = Path.home() / ".hearwire/windows-speaker"
        owner = paths.read_bytes(marker, default=b"") if name == "speaker" else b""
        foreign_marker = bool(owner) and Path(owner.decode("utf-8")) != ROOT
        if windows_hub:
            import windows_hub_tasks

            state = windows_hub_tasks.read(name)
            xml = state.xml if state is not None else None
        else:
            query = subprocess.run(["schtasks", "/Query", "/TN", task, "/XML"], capture_output=True)
            xml = query.stdout if query.returncode == 0 else None
        exists = xml is not None
        if exists and not windows_task_owned(xml, script, argv[2:]):
            return service_conflict(task, uninstall)
        if foreign_marker and not uninstall:
            return service_conflict(marker, uninstall)
        if uninstall and not exists:
            if name == "speaker" and not foreign_marker:
                paths.unlink(marker)
            return
        # stop what is running first, so a reinstall picks up new code and settings
        if exists and windows_hub:
            stop_windows_hub_task(name, script, state)
        elif exists:
            if name == "speaker":
                request_windows_speaker_stop()
            if name == "background fx":
                run(PY, str(ROOT / script), "off")
            run("schtasks", "/End", "/TN", task, check=False)
            powershell(WINDOWS_KILL, check=False, HW_MATCH=str(ROOT / script))
        if uninstall:
            if exists:
                run("schtasks", "/Delete", "/TN", task, "/F")
        else:
            # Explicit current-user principal avoids the elevated all-users logon trigger.
            exe, arguments = windows_action(argv)
            try:
                action = dict(HW_REPLACE="yes" if exists else "no", HW_EXE=exe, HW_ARGS=arguments)
                if windows_hub:
                    windows_hub_tasks.run(WINDOWS_REGISTER, name, **action)
                else:
                    powershell(WINDOWS_REGISTER, HW_TASK=task, **action)
            except subprocess.CalledProcessError:
                raise Problem(f"Windows refused to register the per-user scheduled task \"{task}\" (see the "
                              "PowerShell error above). Some organisations restrict Task Scheduler; "
                              "report this to the user instead of retrying elevated.")
        if name == "speaker" and not foreign_marker:
            if uninstall:
                paths.unlink(marker)
            else:
                atomic(marker, str(ROOT).encode("utf-8"))
    elif sys.platform == "darwin":
        domain, path = launch_agent_domain(), launch_agent_path(name)
        if mac_hub:
            state = mac_hub_agent_state(name, argv, uninstall=uninstall)
            if state is False:
                return False
            content, loaded, _ = state
            if loaded:
                stop_mac_hub_agent(name)
        else:
            content = launch_agent_contents(name, argv, uninstall=uninstall)
            if content is False:
                return False
            if content is not None:
                subprocess.run(["launchctl", "bootout", domain + "/" + label], capture_output=True)
        if uninstall:
            if content is not None:
                paths.unlink(path)
        else:
            # Restart after a crash, but stay down after `speaker.py stop` (exit 0).
            plist = dict(Label=label, ProgramArguments=argv, RunAtLoad=True,
                         KeepAlive={"SuccessfulExit": False})
            if mac_hub:
                plist.update(WorkingDirectory=str(ROOT), Umask=0o077, EnvironmentVariables={
                    "HOME": str(Path.home()), "PATH": MAC_HUB_PATH, "LC_ALL": "en_US.UTF-8",
                })
            atomic(path, plistlib.dumps(plist))
            bootstrap_launch_agent(path, domain)
    else:
        path = unit_path(name)
        unit = unit_contents(name, script, uninstall=uninstall)
        if unit is False:
            return False
        installed = unit is not None
        if name == "speaker" and not installed and paths.inspect(ROOT / "speaker.pid"):
            pid = paths.read_bytes(ROOT / "speaker.pid").decode().strip()
            cmdline = Path("/proc") / pid / "cmdline"
            if pid.isdecimal() and cmdline.exists() and os.fsencode(ROOT / script) in cmdline.read_bytes().split(b"\0"):
                run(PY, str(ROOT / script), "stop")
        if not uninstall and not systemd_session():
            if name == "relay":
                raise Problem("A hub speaker needs a systemd user session for the hub relay (see SETUP.md).")
            run(PY, str(ROOT / script), "start")
            say("Started detached. After login run .venv/bin/python speaker.py start from this checkout.")
            return
        if uninstall:
            if installed:
                run("systemctl", "--user", "disable", "--now", path.name, check=strict_removal or name == "hub")
                paths.unlink(path)
                run("systemctl", "--user", "daemon-reload", check=strict_removal)
        else:
            quoted = " ".join(json.dumps(x).replace("%", "%%").replace("$", "$$") for x in argv)
            pulse = os.environ.get("PULSE_SERVER")
            audio_env = ("Environment=" + json.dumps("PULSE_SERVER=" + pulse).replace("%", "%%") + "\n"
                         if name == "speaker" and pulse else "")
            atomic(path, (f"[Unit]\nDescription=Hearwire {name}\n[Service]\n{audio_env}ExecStart={quoted}\n"
                          "Restart=on-failure\nRestartSec=5\n[Install]\nWantedBy=default.target\n").encode())
            run("systemctl", "--user", "daemon-reload")
            run("systemctl", "--user", "enable", path.name)
            run("systemctl", "--user", "restart", path.name)


def preflight():
    """Check audio before changing user settings or starting the speaker."""
    try:
        import sounddevice
    except ImportError as e:
        raise Problem(f"The Python packages are not installed in this environment ({e}). "
                      "Run install.ps1 or install.sh, which create .venv first.")
    except OSError:                       # sounddevice raises OSError("PortAudio library not found")
        raise Problem(PORTAUDIO_HELP)
    try:
        sounddevice.query_devices(kind="output")
    except Exception as e:
        raise Problem(f"No audio output device is available ({e}). Connect or enable one and rerun. "
                      "On a machine that only runs agents, rerun with --no-speaker --hub HOST.")


def models():
    from verified_download import download

    failure = ROOT / "models" / MODEL_NETWORK_FAILURE
    paths.inspect(failure)
    for name, (digest, size) in MODELS.items():
        dest = ROOT / "models" / name
        try:
            if (existing := paths.inspect(dest)) and existing.st_size == size:
                with paths.read(dest) as f:
                    if hashlib.file_digest(f, "sha256").hexdigest() == digest:
                        continue
            say(f"Downloading {name} ({size / 1024**2:.0f} MiB); this can take a few minutes...")
            paths.make_directory(dest.parent)
            download(MODEL_BASE + name, dest, sha256=digest, size=size, max_bytes=size, timeout=90)
        except URLError as e:
            # Keep a useful diagnosis after a failed install, without persisting URLs
            # or proxy credentials from the exception.
            atomic(failure, name.encode("ascii"))
            raise Problem(f"The model download for {name} was blocked or unreachable ({e}). "
                          "Check HTTPS access to GitHub release assets and your proxy, then rerun the installer.")
        except PermissionError as e:
            raise Problem(f"Hearwire cannot write models in {dest.parent} ({e}). "
                          "Use a permanent checkout you can write to without administrator access.")
        except (OSError, ValueError) as e:
            raise Problem(f"Could not install model {name} ({e}). Rerun the installer to retry verification.")
    paths.unlink(failure)


def install_voice_assets(source):
    import http.client
    from pocket_english import install_assets
    from voices import VoiceLibrary

    library = VoiceLibrary(ROOT, checkout=ROOT)
    missing = library.install_public_states(source)
    if missing:
        labels = [library.entry(name)["name"] for name in missing]
        say(f"Tuned voice files not installed: {', '.join(labels)}. "
            "Rerun the installer after the downloads are available, or pass --voices-from /path/to/voice-files.")
    if len(missing) < len(library.public_names):
        try:
            say("Checking the pinned Pocket English playback model (219 MB if missing)...")
            install_assets(ROOT)
        except (OSError, ValueError, http.client.HTTPException):
            retry = ("Re-extract the package and rerun the installer."
                     if (ROOT / "models" / "pocket-english").exists()
                     else "Rerun the installer to retry the model download.")
            say("Pocket English playback model unavailable. Speech will use standard Kokoro Bella. "
                + retry)
    if "bella" in missing:
        say("Bella will use the standard Kokoro voice until the tuned Bella state is installed.")


def plan_voice_assets(source):
    say("Tuned voices: would verify and install Bella, Diana, Sarah and Heart "
        + (f"from {source}" if source is not None else "from hearwire.com")
        + ", plus the pinned Pocket English playback model if needed.")


def saved_file(path):
    try:
        return paths.read_bytes(path)
    except FileNotFoundError:
        return None


def restore_file(path, data):
    if data is None:
        paths.unlink(path)
    else:
        atomic(path, data)


def systemd(*words, query=False):
    return subprocess.run(["systemctl", "--user", *words], check=not query, capture_output=query, text=query)


TAILSCALE_SERVE = "tailscale serve --bg --https=8443 http://127.0.0.1:3790"


def request_windows_speaker_stop():
    # Let the speaker restore the volumes it lowered before it exits. The
    # checkout-local flag is safe even if a stale pid file refers to another process.
    pid = ROOT / "speaker.pid"
    if paths.inspect(pid):
        atomic(ROOT / "stop", str(time.time()).encode())
        for _ in range(120):
            if not paths.inspect(pid):
                break
            time.sleep(0.25)


def owned_windows_hub_task(name, script, *, root=None, settling=False):
    import windows_hub_tasks

    task = windows_hub_tasks.read(name, settling=settling)
    if task is not None and not windows_task_owned(task.xml, script, SERVICE_ARGS.get(name, []), root=root):
        service_conflict("Hearwire " + name, False)
    return task


def windows_hub_port_available():
    socket = routing.socket
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            listener.bind(("127.0.0.1", 3790))
        except OSError:
            return False
    return True


def windows_hub_tasks_snapshot():
    marker = Path.home() / ".hearwire/windows-speaker"
    owner = paths.read_bytes(marker, default=b"")
    if owner and Path(owner.decode("utf-8")) != ROOT:
        service_conflict(marker, False)
    tasks = {}
    for name, script in HUB_UNITS.items():
        task = owned_windows_hub_task(name, script)
        if task is not None:
            tasks[name] = task
    if "speaker" not in tasks and paths.inspect(ROOT / "speaker.pid"):
        raise Problem("Stop the detached speaker before enabling the hub.")
    return tasks


def stop_windows_hub_task(name, script, task):
    import windows_hub_tasks

    if task.running and name == "speaker":
        request_windows_speaker_stop()
    windows_hub_tasks.stop(name, ROOT / script, SERVICE_ARGS.get(name, []))


def windows_hub_state(root, *, prepare=False):
    from windows_acl import create_private_directory, harden_path

    # The speaker keeps its local TTS state and task marker in the default
    # directory even when the hub uses a different home-relative directory.
    for directory in dict.fromkeys((root, Path.home() / ".hearwire")):
        if paths.inspect(directory, "dir"):
            harden_path(directory, validate_only=not prepare)
        elif prepare:
            paths.make_directory(directory.parent)
            create_private_directory(directory)
    if prepare:
        from hub_store import private_windows_directory

        private_windows_directory(root / "local-seen")
        paths.make_directory(Path.home() / ".hearwire/tts-state", mode=0o777)


def snapshot_hub_units():
    units = {}
    for name, script in HUB_UNITS.items():
        content = unit_contents(name, script)
        unit = unit_path(name).name
        enabled = systemd("is-enabled", unit, query=True).stdout.strip()
        active = systemd("is-active", unit, query=True).stdout.strip()
        if content is None:
            if enabled not in ("", "not-found") or active not in ("", "inactive", "unknown"):
                raise Problem(f"{unit} exists outside this checkout's user unit directory.")
        else:
            if enabled not in ("enabled", "disabled") or active not in ("active", "inactive"):
                raise Problem(f"The state of {unit} cannot be restored safely.")
            units[name] = (content, enabled == "enabled", active == "active")
    if "speaker" not in units and paths.inspect(ROOT / "speaker.pid"):
        raise Problem("Stop the detached speaker before enabling the hub.")
    return units


def snapshot_mac_hub_agents():
    if mac_launchctl("print", launch_agent_domain(), check=False).returncode != 0:
        raise Problem("Hub services require a logged-in macOS user session.")
    units = {}
    for name, script in HUB_UNITS.items():
        argv = [PY, str(ROOT / script), *SERVICE_ARGS.get(name, [])]
        content, loaded, running = mac_hub_agent_state(name, argv)
        if content is not None:
            units[name] = (content, loaded, running)
    if "speaker" not in units and paths.inspect(ROOT / "speaker.pid"):
        raise Problem("Stop the detached speaker before enabling the hub.")
    return units


def restore_mac_hub_agents(units, touched, changed, restore):
    for unit in changed:
        restore(restore_file, launch_agent_path(unit), units.get(unit, (None,))[0])
    for unit, (_, loaded, running) in units.items():
        if unit in touched and loaded:
            restore(reload_mac_hub_agent, unit, running)


def reload_mac_hub_agent(unit, running):
    target = launch_agent_domain(unit)
    expected = "running" if running else "not running"
    status = mac_agent_status(unit)
    if status is None:
        bootstrap_launch_agent(launch_agent_path(unit), launch_agent_domain())
    elif not owns_mac_hub_agent(unit, status):
        service_conflict(target, False)
    elif status[2] == expected:
        return
    if running:
        mac_launchctl("kickstart", target)
    else:
        # Exit successfully once so KeepAlive does not respawn an idle job.
        mac_launchctl("debug", target, "--program", "/usr/bin/true", "--", "/usr/bin/true")
        mac_launchctl("kickstart", "-kp", target)
    for _ in range(5):
        status = mac_agent_status(unit)
        if status and owns_mac_hub_agent(unit, status) and status[2] == expected:
            return
        time.sleep(1)
    raise Problem(f"Could not restore {target} to {expected}.")


def validate_hub_speaker(root, config, device):
    """Allow an empty store or this installation's single standalone speaker."""
    import hub_store

    for name in (".lock", "devices.json", "speaker", "muted", "events.jsonl"):
        paths.inspect(root / name)
    paths.inspect(root / "local-seen", "dir")
    paths.inspect(root / "local-seen" / device)
    records = hub_store.records(root)
    if not isinstance(records, list) or any(not isinstance(row, dict) for row in records):
        raise Problem("The speaker registry is invalid.")
    checkout = str(ROOT.resolve())
    if routing.hub_speaker(config):
        if not any(row.get("id") == device and row.get("transport") == "local"
                   and row.get("local_checkout") == checkout for row in records):
            raise Problem("This checkout's local speaker record is missing.")
        return records

    if records:
        if len(records) != 1:
            raise Problem("The hub directory must contain only this checkout's standalone speaker.")
        record = records[0]
        marker = record.get("local_checkout")
        legacy_owner = (marker is None and config.get("device") == device
                        and record.get("platform") == routing.machine_platform()
                        and record.get("form") == (config.get("device_form") or routing.machine_form()))
        if record.get("transport") != "ssh" or record.get("id") != device or not (marker == checkout or legacy_owner):
            raise Problem("The standalone speaker record cannot be shown to belong to this install.")
    if any(hub_store.token_registry(root / name) for name in ("tokens.json", "rich-relays.json", "conversation-relays.json")):
        raise Problem("The hub directory has existing pairings or relay bindings.")
    if any(paths.inspect(root / name) for name in ("approval-device.json", "secret-device-pin.json",
                                                  "approvals-relay.json", "mcp-relay.json",
                                                  "mcp-conversation.json", "rich/cards.sqlite")):
        raise Problem("The hub directory has existing device, relay or conversation enrollments.")
    approvals = settings(root / "approvals.json")
    if approvals.get("relay_keys") or approvals.get("device") is not None or approvals.get("public_key") is not None:
        raise Problem("The hub directory has existing approval enrollments.")
    secrets = settings(root / "secret-requests-settings.json")
    if secrets.get("answer_device") is not None or secrets.get("allow_machines") or secrets.get("secret_requests"):
        raise Problem("The hub directory has existing secret-request enrollments.")
    for name in ("relay-ready", "relay-completions", "catalogs"):
        folder = root / name
        if paths.inspect(folder, "dir") and any(folder.iterdir()):
            raise Problem("The hub directory has existing relay bindings.")
    return records


def hub_speaker_plan(home, config, args):
    from relay_writes import device as relay_device

    combined = routing.hub_speaker(config)
    if (config.get("hub_serve") and not combined) or (WINDOWS and paths.inspect(ROOT / ".wsl-hub")):
        raise Problem("Adding a local speaker to an existing headless hub is unsupported.")
    if config.get("hub") or config.get("local_speaker") is False:
        raise Problem("Only a new install or a standalone speaker can enable a hub with a local speaker.")
    device = config.get("device") or routing.default_device()
    directory = config.get("hub_directory") or ".hearwire"
    if not relay_device(device):
        raise Problem(f"Local speaker ID {device!r} is invalid or reserved by the restricted relay.")
    if problem := routing.check(device=device, directory=directory, windows_local=WINDOWS):
        raise Problem(problem)
    if os.environ.get("HEARWIRE_RELAY_HOST") or os.environ.get("HEARWIRE_RELAY_ME", device) != device:
        raise Problem("Clear the SSH relay overrides before enabling the local hub.")
    promoted = dict(config, hub_serve=True, hub_local_speaker=True)
    if routing.local_identity(config, device) != routing.local_identity(promoted, device):
        raise Problem("Enabling the hub would change an existing local identity.")
    root = home / directory
    records = validate_hub_speaker(root, config, device)
    name, form = config.get("device_name") or routing.socket.gethostname(), config.get("device_form") or routing.machine_form()
    if not isinstance(name, str) or not name.strip() or form not in ("desktop", "laptop", "server"):
        raise Problem("A local speaker needs a display name and a desktop, laptop or server form.")
    if sys.platform == "darwin":
        units = snapshot_mac_hub_agents()
    elif WINDOWS:
        units = windows_hub_tasks_snapshot()
        if os.name == "nt":
            windows_hub_state(root)
    else:
        if not systemd_session():
            raise Problem("Hub services require a systemd user session.")
        units = snapshot_hub_units()
    if not combined and units.keys() - {"speaker"}:
        raise Problem("This checkout already has hub or relay services installed.")
    if not records and "speaker" in units:
        raise Problem("The standalone speaker registration is missing.")
    if WINDOWS and not ("hub" in units and units["hub"].running) and not windows_hub_port_available():
        raise Problem("Another process is using the hub's loopback port 3790. Free the port before installing.")
    hook_files = {}
    options = dict(phone_approvals=config.get("phone_approvals") is True,
                   no_instructions=args.no_instructions, env=os.environ)
    if not args.no_hooks:
        if problems := wire(home, validate_only=True, **options):
            raise Problem(problems[0])
        for agent, target in targets(home, env=os.environ):
            for file in (target, target.parent / AGENT_NOTES[agent]):
                actual = agent_path(file, home)
                hook_files[actual] = saved_file(actual)
    return root, device, name, form, units, hook_files, options


def change_hub_speaker(home, path, config, wanted, args, plan):
    import hub_store

    if settings(path) != config:
        raise Problem("Hearwire configuration changed while preparing the install.")
    root, device, name, form, units, hook_files, options = plan
    stamp = root / "local-seen" / device
    device_files = (root / "devices.json", root / "speaker", root / "muted", stamp)
    files = {file: saved_file(file) for file in (path, *device_files)} | hook_files
    windows_files = ({file: saved_file(file) for file in (ROOT / "stop", home / ".hearwire/windows-speaker")}
                     if WINDOWS else {})
    info = stamp.stat() if files[stamp] is not None else None
    preflight()
    models()
    install_voice_assets(args.voices_from)

    mac = sys.platform == "darwin"
    if mac and snapshot_mac_hub_agents() != units:
        raise Problem("Hearwire LaunchAgents changed while preparing the install.")
    touched, changed_agents = set(), set()
    state_changed = False
    try:
        if WINDOWS:
            if windows_hub_tasks_snapshot() != units:
                raise Problem("Windows task state changed while preparing the install. Rerun setup.")
            for unit, task in units.items():
                if task.running:
                    touched.add(unit)
                    stop_windows_hub_task(unit, HUB_UNITS[unit], task)
            if os.name == "nt":
                windows_hub_state(root, prepare=True)
        else:
            for unit, state in units.items():
                if state[1 if mac else 2]:
                    touched.add(unit)
                    if mac:
                        stop_mac_hub_agent(unit)
                    else:
                        systemd("stop", unit_path(unit).name)
        with hub_store.locked(root):
            records = validate_hub_speaker(root, config, device)
            state_changed = True
            if not routing.hub_speaker(config):
                if not (WINDOWS and os.name == "nt"):
                    paths.make_directory(stamp.parent)
                checkout = str(ROOT.resolve())
                if records:
                    records[0].update(transport="local", local_checkout=checkout)
                    hub_store.save(root, records)
                else:
                    hub_store.register(root, device, name, routing.machine_platform(), form, "local", local_checkout=checkout)
            wanted.update(hub_serve=True, hub_local_speaker=True, hub_url=args.hub_url, phone_render=not args.no_speaker)
            if wanted != config:
                atomic(path, (json.dumps(wanted, indent=2) + "\n").encode())
        if not args.no_hooks:
            if problems := wire(home, backups=False, **options):
                raise Problem(problems[0])
        for unit, script in HUB_UNITS.items():
            touched.add(unit)
            remove = unit == "phone" and args.no_speaker
            if WINDOWS:
                services(unit, script, remove, strict_removal=remove, windows_hub=True)
            elif mac:
                changed_agents.add(unit)
                services(unit, script, remove, mac_hub=True)
            else:
                services(unit, script, remove, strict_removal=remove)
    except (Exception, KeyboardInterrupt) as exc:
        failures = []

        def restore(action, *values):
            try:
                action(*values)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                failures.append(str(error))

        def restore_role_files():
            with hub_store.locked(root):
                for file, data in files.items():
                    restore(restore_file, file, data)
                if info is not None:
                    restore(lambda: os.utime(stamp, ns=(info.st_atime_ns, info.st_mtime_ns)))

        if WINDOWS:
            import windows_hub_tasks

            stopped = {}

            def quiesce(unit, script):
                task = owned_windows_hub_task(unit, script, settling=True)
                if task is not None:
                    windows_hub_tasks.stop(unit, ROOT / script, SERVICE_ARGS.get(unit, []))
                stopped[unit] = task

            for unit, script in HUB_UNITS.items():
                if unit in touched:
                    restore(quiesce, unit, script)
            if state_changed:
                restore(restore_role_files)
            if touched:
                for file, data in windows_files.items():
                    restore(restore_file, file, data)
            for unit, task in stopped.items():
                restore(windows_hub_tasks.restore, unit, task, units.get(unit))
        else:
            for unit in touched:
                if mac:
                    if unit in changed_agents:
                        restore(stop_mac_hub_agent, unit)
                elif unit_path(unit).exists():
                    restore(systemd, "disable", "--now", unit_path(unit).name)
            if state_changed:
                restore_role_files()
            if mac:
                restore_mac_hub_agents(units, touched, changed_agents, restore)
            else:
                for unit in touched:
                    restore(restore_file, unit_path(unit), units.get(unit, (None,))[0])
                if touched:
                    restore(systemd, "daemon-reload")
                for unit in touched & units.keys():
                    _, enabled, active = units[unit]
                    restore(systemd, "enable" if enabled else "disable", unit_path(unit).name)
                    if active:
                        restore(systemd, "restart", unit_path(unit).name)
        if failures:
            details = "\n".join(failures)
            raise Problem(f"{exc}\nRollback needs attention.\n{details}") from exc
        raise Problem(f"{exc}\nRestored the previous configuration, device selection and services.") from exc
    if wanted["phone_render"]:
        say("Phone playback requires FFmpeg (ffmpeg.exe) on PATH or in ~/.local/bin." if WINDOWS else
            "Phone playback requires FFmpeg.")
    say(TAILSCALE_SERVE)
    if mac:
        say("Set hub_url to the private HTTPS address shown by tailscale serve status before pairing a phone.")


def register_speaker(root, config):
    import hub_store

    paths.inspect(root, "dir")
    for name in (".lock", "devices.json", "tokens.json", "speaker", "muted", "events.jsonl"):
        paths.inspect(root / name)
    for name in ("seen", "clients", "audio", "render", "catalogs", "replies", "thread-registry",
                 "rich", "relay-ready", "relay-completions"):
        paths.inspect(root / name, "dir")
    hub_store.initialize(root)
    with hub_store.locked(root):
        hub_store.register(root, config["device"], config["device_name"], routing.machine_platform(),
                           config["device_form"], "ssh")


def plan(args, config):
    """What a real run would do, for --dry-run. Reads only."""
    say("Dry run: nothing is changed.")
    say(f"Checkout: {ROOT}")
    if args.uninstall:
        if args.no_hooks:
            say("Hooks: leave agent settings in place (--no-hooks).")
        else:
            say("Would remove Hearwire hooks from agent settings with a backup.")
        if not args.wsl:
            say("Would remove the user services owned by this checkout.")
        if sys.platform == "darwin" and (ROOT / "tap-stop").exists():
            say("Would remove the saved Hearwire Tap stop.")
        if config.get("hub_serve") or args.hub_serve:
            say("Would also remove the hub delivery receipt ledger (.hearwire-receipts-<hash> beside the hub spool).")
        say("Would keep: backups, config.local.json, models and the checkout.")
        if routing.hub_speaker(config):
            say(HUB_ROLE_CHANGE)
        return
    hub = args.hub or config.get("hub")
    local_speaker = args.hub_serve and (args.hub_speaker or routing.hub_speaker(config))
    if args.hub_serve:
        if local_speaker and WINDOWS:
            say("Hub: would make the spool private and register the per-user Hearwire tasks for future logons, "
                "then start them immediately.")
            say("Local speaker and follower: would start per-user Hearwire speaker and Hearwire relay tasks.")
            if args.no_speaker:
                say("Phone playback: disabled. Would remove this checkout's Hearwire phone task, if present.")
            else:
                say("Phone playback: would start the per-user Hearwire phone task. Requires ffmpeg.exe.")
            missing = [name for name in MODELS if not (ROOT / "models" / name).is_file()]
            say("Models: " + (f"would download {', '.join(missing)} (about 340 MB in total)" if missing else "present"))
            say("For phone access, run manually: " + TAILSCALE_SERVE)
            plan_voice_assets(getattr(args, "voices_from", None))
        else:
            if local_speaker and sys.platform == "darwin":
                say("Hub: would configure the hub directory and per-user LaunchAgent hearwire-hub.")
                if args.no_speaker:
                    say("Phone playback: would omit the hearwire-phone renderer (--no-speaker).")
                say(TAILSCALE_SERVE)
            else:
                say("Hub: would configure the hub directory and systemd user unit hearwire-hub.")
            if local_speaker:
                say(f"Local speaker: would register {config.get('device') or routing.default_device()} "
                    f"in {config.get('hub_directory') or '.hearwire'} and start "
                    "hearwire-speaker and hearwire-relay. Requires a local audio output.")
            if args.no_speaker and not local_speaker:
                say("API only: no speech models or phone renderer.")
            if not args.no_speaker:
                say("Phone playback: would prepare speech models and start the headless hearwire-phone renderer."
                    + (" Requires FFmpeg." if local_speaker else ""))
            if local_speaker or not args.no_speaker:
                plan_voice_assets(getattr(args, "voices_from", None))
    elif args.wsl:
        say("Speaker: reuse the Windows installation in this checkout.")
    elif args.no_speaker:
        say("Speaker: none on this machine (--no-speaker); no local speech models or playback services to install.")
        if config.get("device") and config.get("local_speaker") is not False:
            say("Would retire this checkout's old speaker registration and stop its owned speaker services.")
    elif not args.wsl:
        missing = [n for n in MODELS if not (ROOT / "models" / n).is_file()]
        say("Models: " + (f"would download {', '.join(missing)} (about 340 MB in total)" if missing else "present"))
        plan_voice_assets(getattr(args, "voices_from", None))
        if getattr(args, "no_stt", False):
            say("Speech recognition: skipped (--no-stt).")
        else:
            say("Speech recognition: would verify or download local English Whisper (small.en, ~463 MB if missing; use --no-stt to skip).")
        if WINDOWS or sys.platform == "darwin":
            if getattr(args, "no_app", False):
                say("Desktop app: skipped (--no-app).")
            elif WINDOWS:
                say("Desktop app: would install Hearwire Tray with its signed Python runtime and Start Menu shortcut (use --no-app to skip).")
            else:
                say("Desktop app: would install signed and notarized Hearwire.app into Applications (use --no-app to skip).")
        kind = "Scheduled Task at logon" if WINDOWS else "LaunchAgent" if sys.platform == "darwin" else (
            "systemd user unit or detached process")
        say(f"Services: would install the speaker{' and the hub relay' if hub else ''} as a per-user {kind} (no admin rights).")
        if sys.platform == "darwin" and config.get("bgfx") is not False and os.environ.get("HEARWIRE_NO_TAP") != "1":
            if config.get("bgfx") is True and os.environ.get("HEARWIRE_TAP_SIGN"):
                say("Would build hearwire-tap and install its LaunchAgent for System Audio Recording.")
                if (ROOT / "tap-stop").exists():
                    say(MAC_TAP_SAVED_OFF)
            elif _macos_supports_tap():
                say("Background muffle: would install signed and notarized Hearwire Tap (macOS 14.2+) "
                    "and its LaunchAgent for System Audio Recording (HEARWIRE_NO_TAP=1 skips).")
                if (ROOT / "tap-stop").exists():
                    say(MAC_TAP_SAVED_OFF)
    if not args.hub_serve and not args.wsl:
        say("Hub: " + (f"{hub}" if hub else "none (standalone)"))
    if hub or args.hub_serve:
        plan_t3_watch(config)
    if args.no_hooks:
        say("Hooks: none (--no-hooks).")
    else:
        found = list(targets(Path.home()))
        backup = "in-memory rollback copy only" if local_speaker else "timestamped backup first"
        for agent, path in found:
            say(f"Hooks: would merge {', '.join(AGENTS[agent][2])} into {path} ({backup}).")
            if args.no_instructions:
                say(f"Instructions: would remove any obsolete Hearwire lines from {path.parent / AGENT_NOTES[agent]}.")
            else:
                say(f"Instructions: would add the Hearwire repair line to {path.parent / AGENT_NOTES[agent]} "
                    "(use --no-instructions to skip it).")
        if not found:
            say("Hooks: no Claude Code or Codex found for this user; `hearwire say` still works for other agents.")
    if not args.no_speaker and not args.wsl and not args.hub_serve:
        say("Then: play one spoken test line and wait for the speaker to report it played.")


def plan_t3_watch(config):
    """The hub and relay read a local T3 Code database to speak its replies unless t3_watch is off."""
    from t3watch import t3_db

    if not t3_db().is_file():
        return
    if config.get("t3_watch", "auto") == "off":
        say("T3 Code: found its local database; reading it is off (t3_watch: off).")
    else:
        say("T3 Code: found its local database. The hub/relay would read it (read-only) to speak replies "
            "(t3_watch: auto). Set \"t3_watch\": \"off\" in config.local.json to disable.")


def harden_windows_install():
    from windows_acl import harden_path

    directories = [ROOT, Path.home() / ".hearwire"]
    if local_appdata := os.environ.get("LOCALAPPDATA"):
        directories.append(Path(local_appdata) / "Hearwire")
    for directory in directories:
        paths.make_directory(directory)
        harden_path(directory)


def main():
    parser = argparse.ArgumentParser(description="Install or remove Hearwire for the current user.", allow_abbrev=False)
    parser.add_argument("--check-options", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--dry-run", action="store_true", help="print what would happen and change nothing")
    parser.add_argument("--uninstall", action="store_true", help="remove hooks, services and hub delivery receipts")
    parser.add_argument("--no-hooks", action="store_true", help="speaker-only machine: do not touch agent settings")
    parser.add_argument("--no-instructions", action="store_true",
                        help="install hooks without appending agent notes and remove obsolete Hearwire lines")
    parser.add_argument("--no-speaker", action="store_true",
                        help="omit the phone renderer with --hub-serve, or use --hub for an agents-only client")
    parser.add_argument("--hub-serve", action="store_true", help="host the hub on Linux or WSL. With --hub-speaker, "
                        "set up this computer as hub and speaker on Linux, macOS or Windows")
    parser.add_argument("--hub-speaker", action="store_true",
                        help="add this computer as a speaker with --hub-serve and save the choice. " + HUB_ROLE_CHANGE)
    parser.add_argument("--hub-url", help="HTTPS base URL advertised when pairing")
    parser.add_argument("--hub", help="SSH alias or user@host of the shared hub")
    parser.add_argument("--voices-from", type=Path, metavar="DIR",
                        help="read the four tuned voice states from a local folder instead of hearwire.com")
    parser.add_argument("--no-app", action="store_true",
                        help="skip installing the optional Windows tray or Mac menu-bar app")
    parser.add_argument("--no-stt", action="store_true",
                        help="skip downloading the local English speech recognition model during setup")
    parser.add_argument("--app-from", type=Path, metavar="FILE",
                        help="install the Mac menu-bar app from a local verified archive")
    parser.add_argument("--wsl", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    os.umask(0o077)
    path = ROOT / "config.local.json"
    config = settings(path)
    mac_hub = sys.platform == "darwin" and args.hub_speaker and args.hub_serve and not args.uninstall
    if args.hub_speaker and not mac_hub and (
        not args.hub_serve or (not WINDOWS and sys.platform != "linux") or args.uninstall
    ):
        if sys.platform == "darwin" and not args.hub_serve:
            raise Problem("--hub-speaker needs --hub-serve")
        raise Problem("--hub-speaker requires --hub-serve when installing" if WINDOWS else
                      "--hub-speaker requires --hub-serve on Linux")
    if not args.uninstall:
        if args.hub_url is not None and not args.hub_serve:
            raise Problem("--hub-url is for the machine hosting the hub. Use --hub-serve, or use --hub HOST on a client.")
        if args.hub_url is not None or args.hub_serve:
            from pairing_url import checked_url

            args.hub_url = checked_url(args.hub_url if args.hub_url is not None else config.get("hub_url"))
        if args.no_speaker and not (args.hub_serve or args.hub or config.get("hub")):
            raise Problem("--no-speaker needs --hub HOST: a machine without a speaker has to send its events somewhere.")
    host = args.hub
    if host is None and not (args.uninstall or args.hub_serve):
        host = config.get("hub") or None
    if host is not None:
        problem = routing.check(host=host)
        if problem or not host or host.startswith("-"):
            raise Problem(f"--hub {host!r}: {problem or 'not a host name'}. Put ports, keys and odd "
                          "names in ~/.ssh/config and pass the alias.")
    if args.hub_serve and (args.hub is not None or args.wsl or (not WINDOWS and sys.platform != "linux" and not mac_hub)):
        raise Problem("--hub-serve requires a local Linux hub")
    if routing.hub_speaker(config) and not (args.hub_serve or args.uninstall):
        raise Problem(HUB_ROLE_CHANGE)
    combined = args.hub_serve and not args.uninstall and (
        args.hub_speaker or (not WINDOWS and routing.hub_speaker(config))
    )
    local_plan = hub_speaker_plan(Path.home(), config, args) if combined else None
    if args.check_options:
        return
    if not args.uninstall:
        from privacy import summary_disclosure

        say(summary_disclosure())
        if (host or args.hub_serve) and not (WINDOWS and combined) and config.get("hub_locked_down") is not True:
            say("For a multi-machine setup, follow the SSH lock-down steps in SETUP.md and run "
                "hearwire hub lock-down --verify on each relay. Until then, relay keys allow "
                "shell access as the hub user and access to the shared command and playback spool.")
    if args.hub_serve and WINDOWS and not combined and args.dry_run and not args.hub:
        say("Dry run: would use the selected WSL distro for the Linux hub. Nothing is changed.")
        if args.uninstall:
            say("Would remove the WSL hub's delivery receipt ledger with its services.")
        return
    if WINDOWS and os.name == "nt" and not args.dry_run and not args.uninstall:
        if combined:
            from windows_acl import harden_path

            harden_path(ROOT)
        else:
            harden_windows_install()
    if args.hub_serve and WINDOWS and not combined and not args.hub:
        subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "core" / "install-wsl-hub.ps1"), *sys.argv[1:]], check=True)
        return
    if args.dry_run:
        return plan(args, config)
    home = Path.home()
    if args.uninstall:
        problems = [] if args.no_hooks else wire(home, True, env=os.environ)
        remove_receipts = False
        units = [("relay", "hook/remote_relay.py"), ("speaker", "speaker.py")]
        if WINDOWS:
            units.append(("background fx", "bgfx.py"))
        if sys.platform == "darwin":
            mac_tap(home, uninstall=True)
        if config.get("hub_serve") or args.hub_serve:
            units.extend([("hub", "hearwire.py"), ("phone", "phone.py")])
        for name, script in ([] if args.wsl else units):
            try:
                if WINDOWS and routing.hub_speaker(config) and name in HUB_UNITS:
                    removed = services(name, script, True, windows_hub=True)
                elif sys.platform == "darwin" and routing.hub_speaker(config):
                    removed = services(name, script, True, mac_hub=True)
                else:
                    removed = services(name, script, True)
                if name == "hub":
                    remove_receipts = removed is not False
            except (Problem, OSError, subprocess.CalledProcessError) as e:
                problems.append(f"Could not remove the {name} service: {e}")
        if remove_receipts:
            from delivery_receipts import Ledger

            directory = config.get("hub_directory") or ".hearwire"
            try:
                if issue := routing.check(directory=directory, windows_local=WINDOWS and routing.hub_speaker(config)):
                    raise Problem(issue)
                if Ledger(home / directory).uninstall():
                    say("Removed the hub delivery receipt ledger (.hearwire-receipts-<hash> beside the hub spool), if present.")
                else:
                    say("Kept the hub delivery receipt ledger because the hub or ledger may still be in use.")
            except (Problem, OSError) as e:
                problems.append(f"Could not remove the hub delivery receipt ledger: {e}")
        if problems:
            raise Problem("\n".join(problems))
        say("Hearwire is uninstalled. Backups, config.local.json, models and the checkout were kept.")
        if routing.hub_speaker(config):
            say(HUB_ROLE_CHANGE)
        return
    if args.wsl:
        problems = [] if args.no_hooks else wire(home, phone_approvals=config.get("phone_approvals") is True,
                                                no_instructions=args.no_instructions, env=os.environ)
        if problems:
            raise Problem("\n".join(problems))
        say("WSL hooks are installed; speech is played by the Windows installation in this checkout.")
        if args.voices_from is not None:
            say("Pass --voices-from to the Windows installer to install voices for the Windows speaker.")
        return
    wanted = dict(config)
    if args.no_hooks:
        wanted["no_hooks"] = True
    else:
        wanted.pop("no_hooks", None)
    if args.no_instructions:
        wanted["no_instructions"] = True
    else:
        wanted.pop("no_instructions", None)
    if args.hub:
        wanted["hub"] = args.hub
    if local_plan is not None:
        from settings_lock import settings_lock

        with settings_lock(path):
            return change_hub_speaker(home, path, config, wanted, args, local_plan)
    if args.hub_serve:
        if not systemd_session():
            raise Problem("Hub services require a systemd user session.")
        wanted.update(hub_serve=True, phone_render=not args.no_speaker, local_speaker=False, device="phone")
        wanted.pop("hub", None)
        wanted.setdefault("hub_directory", ".voice-spool")
        wanted["hub_url"] = args.hub_url
        problem = routing.check(directory=wanted["hub_directory"])
        if problem:
            raise Problem(problem)
        if not args.no_speaker:
            models()
            install_voice_assets(args.voices_from)
        save_config(path, config, wanted)
        for name, script in (("speaker", "speaker.py"), ("relay", "hook/remote_relay.py")):
            if paths.inspect(home / f".config/systemd/user/hearwire-{name}.service"):
                services(name, script, True)
        services("hub", "hearwire.py", False)
        services("phone", "phone.py", args.no_speaker)
        problems = [] if args.no_hooks else wire(home, phone_approvals=wanted.get("phone_approvals") is True,
                                                no_instructions=args.no_instructions, env=os.environ)
        if problems:
            raise Problem("\n".join(problems))
        say("tailscale serve --bg --https=8443 http://127.0.0.1:3790")
        return
    if args.no_speaker:
        wanted["local_speaker"] = False
    else:
        wanted.pop("local_speaker", None)
        if wanted.get("hub") and sys.platform.startswith("linux") and not systemd_session():
            raise Problem("A hub speaker needs a systemd user session for the hub relay (see SETUP.md).")
        wanted.setdefault("device", routing.default_device())
        wanted.setdefault("device_name", routing.socket.gethostname())
        reason = routing.check(device=wanted["device"])
        if reason:
            raise Problem(reason)
        if "device_form" not in wanted:
            wanted["device_form"] = routing.machine_form()
        if wanted["device_form"] not in ("desktop", "laptop", "server"):
            raise Problem("device_form must be laptop, desktop or server for a speaker.")
        if not isinstance(wanted["device_name"], str) or not wanted["device_name"].strip():
            raise Problem("device_name must contain a display name.")
        preflight()
        models()
        install_voice_assets(args.voices_from)
    if args.no_speaker and config.get("device") and config.get("local_speaker") is not False:
        # Stop the old relay before removing its record so reconnect cannot recreate it.
        import hub_store
        old_host = config.get("hub", "")
        directory = config.get("hub_directory", ".hearwire")
        reason = routing.check(old_host, config["device"], directory)
        if reason:
            raise Problem(reason)
        if old_host:
            from remote_relay import SSH
            services("relay", "hook/remote_relay.py", True)
            command = hub_store.remote_command(directory, "retire", config["device"])
            subprocess.run([*SSH, old_host, command], input=(ROOT / "core" / "hub_store.py").read_bytes(), check=True)
        else:
            verify_tree(home / directory)
            hub_store.control(home / directory, "retire", config["device"])
        services("speaker", "speaker.py", True)
    save_config(path, config, wanted)
    if not args.no_speaker and not wanted.get("hub"):
        root = home / wanted.get("hub_directory", ".hearwire")
        register_speaker(root, wanted)
        if WINDOWS and os.name == "nt" and root == home / ".hearwire":
            # Python's Windows mode=0700 creates protected child ACLs, even
            # under an already hardened parent. Normalize the freshly made tree.
            from windows_acl import harden_path

            harden_path(root)
    if not args.no_speaker:
        if WINDOWS and os.name == "nt":
            # The speaker and first test can write hook state before an agent
            # runs. Let it inherit the canonical private DACL from .hearwire.
            paths.make_directory(home / ".hearwire/tts-state", mode=0o777)
        services("speaker", "speaker.py", False)
        if sys.platform == "darwin" and wanted.get("bgfx") is not False and os.environ.get("HEARWIRE_NO_TAP") != "1":
            if wanted.get("bgfx") is True and os.environ.get("HEARWIRE_TAP_SIGN"):
                mac_tap(home)
            elif _macos_supports_tap():
                if mac_tap(home, prefer_notarized=True) and wanted.get("bgfx") is not True:
                    wanted["bgfx"] = True
                    save_config(path, config, wanted)
        if WINDOWS and wanted.get("bgfx") is True:
            services("background fx", "bgfx.py", False)
        if wanted.get("hub"):
            services("relay", "hook/remote_relay.py", False)
    problems = [] if args.no_hooks else wire(home, phone_approvals=wanted.get("phone_approvals") is True,
                                            no_instructions=args.no_instructions, env=os.environ)
    if problems:
        raise Problem("\n".join(problems))
    if not args.no_hooks and list(targets(home)):
        say("Restart running agent sessions so they load the hooks. Codex asks you to approve new hooks (/hooks).")
    if args.no_speaker:
        say("Configured to send events to " + wanted["hub"] + ". To verify delivery, finish one reply "
            "in each chosen agent and listen on the selected speaker.")
        return
    say("Playing a test line; the first start loads the model and can take a minute...")
    if subprocess.run([PY, str(ROOT / "hearwire.py"), "test"]).returncode:
        raise Problem("Hearwire is installed, but the spoken test did not play. See the lines above.")


if __name__ == "__main__":
    try:
        main()
    except (Problem, OSError, ValueError) as e:
        sys.exit(f"hearwire install: {e}")
    except subprocess.CalledProcessError as e:
        sys.exit(f"hearwire install: a command failed ({' '.join(map(str, e.cmd))}, exit {e.returncode}).")
