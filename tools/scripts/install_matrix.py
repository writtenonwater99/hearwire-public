#!/usr/bin/env python3
"""Install committed Hearwire code from a local bundle in a throwaway user profile."""
import argparse
import array
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from urllib.parse import unquote, urlsplit


SOURCE = Path(__file__).resolve().parents[2]
SETTINGS = {"claude": ("settings.json", "CLAUDE.md", "speak.py"),
            "codex": ("hooks.json", "AGENTS.md", "codex.py")}
OTHER_HOOK = {"hooks": [{"type": "command", "command": "echo keep-original-hook"}]}
ORIGINAL_NOTE = "# Original user notes\n"
OBSOLETE_NOTES = (
    "To move or mute the spoken voice, run `hearwire devices`, `hearwire switch <device words>`, or `hearwire mute`.",
    "To move, mute or repair the spoken voice, run `hearwire devices`, `hearwire switch <device words>`, "
    "`hearwire mute`, or `hearwire doctor --json` and follow its fixes.",
    "For read-only checks, inspect Hearwire logs or run `hearwire doctor --json`. "
    "Ask first if doctor would contact a service or start WSL. "
    "Explain doctor's suggestions and ask before changing anything.",
)


@dataclass(frozen=True)
class Driver:
    installer: tuple[str, ...]
    venv_bin: str
    exe: str = ""

    def hook(self, agent, command, git):
        if self.exe and agent == "codex":
            import base64

            encoded = base64.b64encode(command.encode("utf-16-le")).decode("ascii")
            return [self.installer[0], "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded]
        shell = str(Path(git).parent.parent / "bin/bash.exe") if self.exe else "sh"
        return [shell, "-c", command]


DRIVERS = {
    "Windows": Driver(("powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", r".\install.ps1"),
                      ".venv/Scripts", ".exe"),
    "Darwin": Driver(("sh", "install.sh"), ".venv/bin"),
    "Linux": Driver(("sh", "install.sh"), ".venv/bin"),
}


def require(condition, explanation):
    if not condition:
        raise RuntimeError(explanation)


def file_size(path):
    return path.stat().st_size if path.is_file() else 0


def tree_bytes(root):
    return sum(file_size(path) for path in root.rglob("*"))


def cached_wheels(cache):
    return {(path.parent.name, path.stem) for folder in cache.glob("wheels-v*") for path in folder.rglob("*.http")}


def measure_wheels(lock, entries):
    """Count compressed artifact payloads from the lock, excluding HTTP overhead."""
    known = {}
    for package in tomllib.loads(lock.read_text(encoding="utf-8"))["package"]:
        for wheel in package.get("wheels", []):
            filename = unquote(urlsplit(wheel["url"]).path.rsplit("/", 1)[-1])
            name, tag = filename.removesuffix(".whl").split("-", 1)
            known[(re.sub(r"[-_.]+", "-", name).lower(), tag)] = wheel.get("size")
    sizes = [known.get(entry) for entry in entries]
    return {"wheel_payload_bytes": sum(size for size in sizes if size is not None),
            "wheels_with_known_size": sum(size is not None for size in sizes),
            "wheels_without_known_size": sorted(f"{name} {tag}" for name, tag in entries if known.get((name, tag)) is None)}


def seed(folders):
    original = {"hooks": {"Stop": [OTHER_HOOK]}, "unrelated": True}
    for agent, (settings, notes, _) in SETTINGS.items():
        folder = folders[agent]
        folder.mkdir()
        (folder / settings).write_text(json.dumps(original), encoding="utf-8")
        (folder / notes).write_text(ORIGINAL_NOTE, encoding="utf-8")
    return original


class Matrix:
    def __init__(self, args, scratch, report):
        self.args, self.report = args, report
        self.driver = DRIVERS[platform.system()]
        self.checkout = scratch / ("Hearwire café" if args.unicode_checkout else "Hearwire project")
        self.home = scratch / "Home café"
        self.report["unicode_checkout"] = args.unicode_checkout
        self.state, self.capture = scratch / "state", scratch / "state/audio.f32"
        self.cache = args.uv_cache or scratch / "uv-cache"
        self.git = shutil.which("git")
        require(self.git, "Git must be on PATH to read the local bundle")
        uv = shutil.which("uv")
        self.uv = uv
        # Keep only variables needed by the OS, compiler and documented network
        # setup. Agent directories and hub config are never inherited.
        inherited = {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATHEXT",
                     "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "PROGRAMDATA",
                     "USERNAME", "USERDOMAIN", "OS", "NUMBER_OF_PROCESSORS",
                     "PROCESSOR_ARCHITECTURE", "PROCESSOR_ARCHITEW6432",
                     "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY",
                     "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "LANG", "LC_ALL"}
        self.env = {k: v for k, v in os.environ.items() if k.upper() in inherited}
        if not self.driver.exe:
            self.env.update({k: v for k, v in os.environ.items() if k in {"CC", "CXX", "SDKROOT"}})
        # The parent selects tools from PATH, but the child gets only isolated shims/links for git and uv
        # plus the OS directories so developer-installed agents in ~/.local/bin or /opt/homebrew/bin never leak in.
        isolated_tools = scratch / "tools"
        isolated_tools.mkdir(parents=True, exist_ok=True)
        if not self.driver.exe:
            os.symlink(self.git, isolated_tools / "git")
            if uv:
                os.symlink(uv, isolated_tools / "uv")
            self.paths = [str(isolated_tools), str(Path(sys._base_executable).parent)]
            self.uv_dir = None
        else:
            self.paths = [str(Path(self.git).parent), str(Path(sys._base_executable).parent)]
            self.uv_dir = str(Path(uv).parent) if uv else None
        system_paths = ([os.path.join(os.environ["SystemRoot"], name) for name in
                         ("System32", "System32/WindowsPowerShell/v1.0")]
                        if self.driver.exe else ["/usr/bin", "/bin", "/usr/sbin", "/sbin"])
        self.paths += system_paths
        tools_path = self.paths + ([self.uv_dir] if self.uv_dir else [])
        for folder in (self.home, self.state, scratch / "pilot", scratch / "tmp",
                       self.home / "AppData/Roaming", self.home / "AppData/Local"):
            folder.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SOURCE / "tools/scripts/_install_matrix_child.py", scratch / "pilot/sitecustomize.py")
        self.env.update(
            HOME=str(self.home), USERPROFILE=str(self.home), HEARWIRE_DISCOVERY_HOME=str(self.home),
            APPDATA=str(self.home / "AppData/Roaming"), LOCALAPPDATA=str(self.home / "AppData/Local"),
            XDG_CONFIG_HOME=str(self.home / ".config"), XDG_CACHE_HOME=str(self.home / ".cache"),
            XDG_DATA_HOME=str(self.home / ".local/share"), XDG_STATE_HOME=str(self.home / ".local/state"),
            TEMP=str(scratch / "tmp"), TMP=str(scratch / "tmp"), TMPDIR=str(scratch / "tmp"),
            PATH=os.pathsep.join(tools_path), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
            GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="file",
            UV_CACHE_DIR=str(self.cache), UV_PYTHON_INSTALL_DIR=str(self.home / "uv-python"),
            UV_PYTHON_DOWNLOADS="never", UV_OFFLINE="1" if args.offline else "0",
            UV_NO_PROGRESS="1", HF_HUB_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1",
            PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1",
            PYTHONPATH=str(scratch / "pilot"), HW_MATRIX_CHECKOUT=str(self.checkout),
            HW_MATRIX_STATE=str(self.state),
        )
        self.bin = self.checkout / self.driver.venv_bin
        self.python = self.bin / ("python" + self.driver.exe)
        self.cli = self.bin / ("hearwire" + self.driver.exe)
        self.cli_argv = [self.python, "-B", "hearwire.py"] if self.driver.exe else [self.cli]
        self.default_folders = {agent: self.home / ("." + agent) for agent in SETTINGS}
        self.folders = {agent: scratch / (agent + " settings") for agent in SETTINGS}
        self.env.update(CLAUDE_CONFIG_DIR=str(self.folders["claude"]), CODEX_HOME=str(self.folders["codex"]))
        self.original = seed(self.default_folders)
        seed(self.folders)
        self.seed_obsolete_notes(OBSOLETE_NOTES[0], OBSOLETE_NOTES[2])
        self.setup_bundle(scratch)
        self.model_names = ["kokoro-v1.0.onnx", "voices-v1.0.bin"]
        self.model_dir = self.checkout / "models"
        if args.model_cache:
            self.model_dir.mkdir()
            for name in self.model_names:
                asset = args.model_cache / name
                if asset.is_file():
                    shutil.copyfile(asset, self.model_dir / name)

    def run(self, name, argv, *, cwd=None, env=None, data=None, timeout=120, okay=True):
        started = time.monotonic()
        info = {"name": name}
        self.report["steps"].append(info)
        try:
            result = subprocess.run([str(arg) for arg in argv], cwd=cwd or self.checkout,
                                    env=self.env if env is None else env, input=data,
                                    capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            info.update(stdout=(exc.stdout or b"").decode("utf-8", "replace"),
                        stderr=(exc.stderr or b"").decode("utf-8", "replace"))
            raise
        finally:
            info["seconds"] = round(time.monotonic() - started, 3)
        info.update(exit=result.returncode, stdout=result.stdout.decode("utf-8", "replace"),
                    stderr=result.stderr.decode("utf-8", "replace"))
        print(f"{name}: {result.returncode} ({info['seconds']:.2f}s)", flush=True)
        if okay:
            detail = "\n".join(stream.strip()[-1600:] for stream in (info["stdout"], info["stderr"]) if stream)
            require(result.returncode == 0, f"{name} exited {result.returncode}: {detail.strip()[-2000:]}")
        return info

    def setup_bundle(self, scratch):
        bundle = self.args.bundle or scratch / "hearwire.bundle"
        if self.args.bundle is None:
            self.run("create local bundle", [self.git, "bundle", "create", bundle, "HEAD"], cwd=SOURCE)
        self.report["bundle_bytes"] = bundle.stat().st_size
        self.run("clone local bundle", [self.git, "-c", f"core.hooksPath={os.devnull}", "clone",
                                         "--no-tags", "--template=", bundle, self.checkout], cwd=scratch)
        head = self.run("check bundled commit", [self.git, "rev-parse", "HEAD"])
        self.report["commit"] = head["stdout"].strip()

    def doctor(self, name, *, direct=False, env=None):
        command = [sys.executable, "-B", "hearwire.py"] if direct else self.cli_argv
        result = self.run(name, [*command, "doctor", "--json"], env=env, okay=False)
        try:
            report = json.loads(result["stdout"])
        except ValueError as exc:
            detail = result["stderr"] or result["stdout"]
            raise RuntimeError(f"{name} returned invalid JSON: {detail.strip()[-1200:]}") from exc
        self.report.setdefault("doctor", {})[name] = report
        return report

    def check_doctor_failure(self, report, key, status="fail", *, action=True):
        check = next((row for row in report["checks"] if row["id"] == key), None)
        require(check and check["status"] == status and check["fix"]["explain"]
                and (not action or check["fix"]["commands"]), f"Doctor did not report an actionable {key}")

    def verify_hooks(self, *, instructions=True):
        commands = {}
        for agent, (settings, notes, _) in SETTINGS.items():
            folder = self.folders[agent]
            data = json.loads((folder / settings).read_text(encoding="utf-8-sig"))
            groups = data["hooks"]["Stop"]
            require(groups.count(OTHER_HOOK) == 1 and data.get("unrelated") is True, f"{agent} hook merge lost settings")
            matches = [entry["command"] for group in groups if group != OTHER_HOOK for entry in group["hooks"]]
            require(len(matches) == 1, f"Expected exactly one {agent} Stop hook")
            note = (folder / notes).read_text(encoding="utf-8-sig")
            require(note.startswith(ORIGINAL_NOTE) and not any(old in note for old in OBSOLETE_NOTES)
                    and note.count("When the user asks to move or mute") == int(instructions)
                    and note.count("ask before applying any fix") == int(instructions)
                    and (instructions or note == ORIGINAL_NOTE),
                    f"{agent} notes do not match the expected instruction state")
            require(list((self.home / ".hearwire" / "backups").glob(settings + ".*.hearwire-*.bak")),
                    f"{agent} settings backup missing")
            commands[agent] = matches[0]
        return commands

    def seed_obsolete_notes(self, *wordings):
        for (agent, (_, notes, _)), wording in zip(SETTINGS.items(), wordings, strict=True):
            (self.folders[agent] / notes).write_text(ORIGINAL_NOTE + wording + "\n", encoding="utf-8")

    def wait_audio(self, offset):
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            if file_size(self.capture) > offset:
                with self.capture.open("rb") as file:
                    file.seek(offset)
                    data = file.read()
                samples = array.array("f")
                samples.frombytes(data[:len(data) // 4 * 4])
                if sys.byteorder != "little":
                    samples.byteswap()
                if any(math.isfinite(sample) and abs(sample) > 0.0001 for sample in samples):
                    return
            time.sleep(0.1)
        raise RuntimeError("Speaker produced no nonzero PCM samples")

    def play_hook(self, agent, command):
        # Claude Stop includes a transcript path. Codex Stop also carries turn_id.
        payload = dict(hook_event_name="Stop", stop_hook_active=False, session_id=f"matrix-{agent}",
                       cwd=str(self.checkout), permission_mode="default",
                       transcript_path=str(self.state / f"{agent}.jsonl"),
                       last_assistant_message=f"The {agent} installation matrix is speaking.")
        if agent == "codex":
            payload["turn_id"] = "matrix-turn"
        self.wait_job(agent, self.driver.hook(agent, command, self.git),
                      data=json.dumps(payload).encode("utf-8"))

    def wait_job(self, label, argv, data=None, *, timeout=200):
        # A cue or a name can produce nonzero PCM by itself. Require the real
        # speaker's completed speech record in addition to captured samples.
        log = self.checkout / "hearwire-speaker.log"
        audio_offset, log_offset = file_size(self.capture), file_size(log)
        result = self.run(label, argv, data=data, timeout=timeout)
        if data is not None:
            require(not result["stdout"] and not result["stderr"], f"{label} hook was noisy")
        self.wait_audio(audio_offset)
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            if log.is_file():
                with log.open("rb") as file:
                    file.seek(log_offset)
                    if any(b"spoke speak " in line and b"pieces=0 " not in line for line in file):
                        return
            time.sleep(0.1)
        raise RuntimeError(f"{label} had no completed speech record")

    def failure_cases(self):
        yield "doctor with no uv", {"PATH": ""}, {}, "tool.uv"
        yield "doctor before install", {}, {}, "python.venv"
        yield "doctor with no output", {"HW_MATRIX_SCENARIO": "no-audio"}, {}, "audio.output"
        yield "doctor with unreachable hub", {"HW_MATRIX_SCENARIO": "hub-unreachable"}, {"hub": "matrix.invalid"}, "hub.ssh"
        if self.driver.exe:
            yield "doctor with unsafe ACL", {"HW_MATRIX_SCENARIO": "unsafe-acl"}, {}, "windows.acl.checkout"
        if platform.system() == "Linux":
            yield "doctor with occupied port", {"HW_MATRIX_SCENARIO": "occupied-port"}, {
                "hub_serve": True, "phone_render": False, "local_speaker": False,
            }, "hub.port"

    def failure_checks(self):
        config = self.checkout / "config.local.json"
        findings = self.report.setdefault("findings", [])
        for name, env, settings, key in self.failure_cases():
            try:
                if settings:
                    config.write_text(json.dumps(settings), encoding="utf-8")
                self.check_doctor_failure(self.doctor(name, direct=True, env=dict(self.env, **env)), key)
            except (RuntimeError, ValueError) as exc:
                findings.append(f"{name}: {exc}")
            finally:
                config.unlink(missing_ok=True)
        try:
            self.check_doctor_failure(self.report["doctor"]["doctor before install"], "agent.discovery", status="warn")
            if not all((self.model_dir / name).exists() for name in self.model_names):
                self.check_doctor_failure(self.report["doctor"]["doctor before install"], "speaker.models")
        except (KeyError, RuntimeError) as exc:
            findings.append(str(exc))

    def missing_python(self):
        if self.driver.exe:
            cmd = [self.driver.installer[0], "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
                   r"function global:uv { $global:LASTEXITCODE = 1 }; & .\install.ps1"]
            env = self.env
        else:
            tools = self.state / "no-python-bin"
            tools.mkdir()
            uv = tools / "uv"
            uv.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            uv.chmod(0o700)
            cmd = self.driver.installer
            env = dict(self.env, PATH=str(tools) + os.pathsep + self.env["PATH"])
        timed = self.run("installer without Python", cmd, env=env, okay=False)
        if timed["exit"] == 0 or "uv python install 3.12" not in timed["stderr"]:
            self.report["findings"].append("Installer did not give an actionable command when Python was unavailable")

    def blocked_download(self):
        model = self.model_dir / self.model_names[0]
        backup = self.state / model.name
        model.rename(backup)
        try:
            blocked_env = dict(self.env, UV_OFFLINE="1", HW_MATRIX_SCENARIO="blocked-model")
            failed = self.run("installer with blocked model download", self.driver.installer, env=blocked_env, okay=False)
            require(failed["exit"] != 0 and "blocked or unreachable" in failed["stderr"],
                    "Installer did not diagnose a blocked download")
            doctor = self.doctor("doctor with blocked model download", direct=True)
            self.check_doctor_failure(doctor, "speaker.models")
            require(any("blocked or unreachable" in check["summary"] for check in doctor["checks"]
                        if check["id"] == "speaker.models"), "Doctor did not explain the blocked download")
        finally:
            backup.replace(model)

    def execute(self):
        if self.args.expect_unsupported:
            before = cached_wheels(self.cache)
            result = self.run("unsupported platform", self.driver.installer, okay=False)
            require(result["exit"] != 0 and "requires" in result["stderr"] and not self.python.exists()
                    and cached_wheels(self.cache) == before, "Unsupported platform did not stop before dependency setup")
            return
        dry = self.run("documented installer dry run", [*self.driver.installer, "--dry-run"])
        require(not self.python.exists() and not (self.checkout / "config.local.json").exists(),
                "Dry run wrote installation state")
        if self.uv:
            self.run("uv version", [self.uv, "--version"])
        self.report["dry_run_uv"] = dry["stdout"].splitlines()[0] if dry["stdout"] else ""
        self.failure_checks()
        self.missing_python()
        self.report["uv_cache_bytes_before"] = tree_bytes(self.cache)
        wheel_cache_before = cached_wheels(self.cache)
        models_before = {name: file_size(self.model_dir / name) for name in self.model_names}
        try:
            self.wait_job("documented install", self.driver.installer, timeout=900)
        finally:
            self.report["uv_cache_bytes_after"] = tree_bytes(self.cache)
            self.report["dependency_downloads"] = measure_wheels(
                self.checkout / "uv.lock", cached_wheels(self.cache) - wheel_cache_before)
            self.report["models"] = {name: {"before_bytes": models_before[name],
                                             "after_bytes": file_size(self.model_dir / name)}
                                     for name in self.model_names}
        if self.args.model_cache:
            self.args.model_cache.mkdir(parents=True, exist_ok=True)
            for name in self.model_names:
                dst = self.args.model_cache / name
                if not dst.is_file():
                    shutil.copyfile(self.model_dir / name, dst)
        first = self.verify_hooks()
        doctor = self.doctor("doctor after install")
        failures = [check for check in doctor["checks"] if check["status"] == "fail"]
        require(all(check["summary"] and check["fix"]["explain"] for check in failures),
                "Doctor has unexplained failures")
        self.report["findings"].extend("Doctor after install: " + check["id"] for check in failures)
        # The README uses bare commands after saying to use the venv. Record
        # whether that works in a fresh shell before invoking the venv directly.
        quickstart = ([self.driver.installer[0], "-NoProfile", "-NonInteractive", "-Command", "hearwire test"]
                      if self.driver.exe else ["sh", "-c", "hearwire test"])
        self.run("README bare hearwire test before venv activation", quickstart, okay=False)
        self.wait_job("hearwire test", [*self.cli_argv, "test"])
        voices = self.run("hearwire voice list", [*self.cli_argv, "voice", "list"])
        require("Default: bella" in voices["stdout"] and "bella  Bella" in voices["stdout"]
                and "installed" in voices["stdout"]
                and all(name in voices["stdout"] for name in ("Diana", "Sarah", "Heart")),
                "Voice list did not report installed Bella and public voice catalog")
        self.run("hearwire voice use Bella", [*self.cli_argv, "voice", "use", "Bella", "--agent", "codex"])
        preview = self.run("hearwire voice preview Bella", [*self.cli_argv, "voice", "preview", "Bella"], timeout=200)
        paths = preview["stdout"].strip().splitlines()
        require(paths, "Bella preview did not print a path")
        result = Path(paths[-1])
        require(result.parent == self.home / ".hearwire/cache" and file_size(result) > 44,
                "Bella preview did not write audio to the disposable profile")
        for agent, command in first.items():
            self.play_hook(agent, command)
        self.blocked_download()
        self.install_offline("second install (offline)")
        require(first == self.verify_hooks(), "Second install changed hook commands")
        self.run("documented uninstall", [*self.driver.installer, "--uninstall"])
        self.verify_restored(self.folders)
        self.verify_restored(self.default_folders)
        self.seed_obsolete_notes(*OBSOLETE_NOTES[1:])
        self.install_offline("install without notes", "--no-instructions")
        self.verify_hooks(instructions=False)
        no_notes = self.doctor("doctor with notes disabled")
        for agent in SETTINGS:
            self.check_doctor_failure(no_notes, "instructions." + agent, status="skip", action=False)
        self.run("uninstall without notes", [*self.driver.installer, "--uninstall"])
        self.verify_restored(self.folders)
        require(not (self.state / "speaker-process").exists(), "Speaker survived uninstall")
        require(not self.report["findings"], "One or more doctor checks have findings")

    def verify_restored(self, folders):
        for agent, (settings, notes, _) in SETTINGS.items():
            folder = folders[agent]
            require(self.original == json.loads((folder / settings).read_text(encoding="utf-8-sig")),
                    f"{agent} settings changed in {folder}")
            require((folder / notes).read_text(encoding="utf-8-sig") == ORIGINAL_NOTE,
                    f"{agent} notes changed in {folder}")

    def install_offline(self, label, *flags):
        previous = self.env
        self.env = dict(previous, UV_OFFLINE="1", HW_MATRIX_SCENARIO="blocked-model")
        try:
            self.wait_job(label, [*self.driver.installer, *flags], timeout=300)
        finally:
            self.env = previous

    def cleanup(self):
        marker = self.state / "speaker-process"
        if marker.exists():
            (self.checkout / "stop").touch()
            deadline = time.monotonic() + 35
            while marker.exists() and time.monotonic() < deadline:
                time.sleep(0.1)
            require(not marker.exists(), "Test speaker did not shut down")
        for path in (self.checkout / "hearwire-speaker.log", self.state / "speaker-console.log"):
            if path.is_file():
                self.report[path.name] = path.read_text(encoding="utf-8", errors="replace")[-16000:]
        self.report["captured_pcm_bytes"] = file_size(self.capture)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=lambda value: Path(value).resolve(),
                        help="Local git bundle (default: create locally from committed HEAD)")
    parser.add_argument("--offline", action="store_true", help="Resolve Python dependencies from the local uv cache")
    parser.add_argument("--unicode-checkout", action="store_true", help="Also put a non-ASCII character in the checkout path")
    parser.add_argument("--expect-unsupported", action="store_true", help="Require the installer to reject this platform early")
    parser.add_argument("--uv-cache", type=lambda value: Path(value).resolve())
    parser.add_argument("--model-cache", type=lambda value: Path(value).resolve())
    parser.add_argument("--report", type=Path, default=Path("install-matrix.json"))
    args = parser.parse_args()
    if sys.version_info[:2] != (3, 12):
        parser.error("Run with CPython 3.12, the version selected by the documented installer")
    report = dict(platform=platform.platform(), arch=platform.machine(), python=sys.version, steps=[])
    try:
        # A user's temporary profile is independent of how deeply the developer cloned the sources.
        with tempfile.TemporaryDirectory(prefix="hw-matrix-") as folder:
            os.chmod(folder, 0o700)
            matrix = Matrix(args, Path(folder).resolve(), report)
            try:
                matrix.execute()
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                report["failure"] = str(exc)
            finally:
                matrix.cleanup()
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        if "failure" in report:
            report["cleanup_failure"] = str(exc)
        else:
            report["failure"] = str(exc)
    if "failure" in report:
        print(f"FAIL {report['failure']}", file=sys.stderr)
    args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return int("failure" in report)


if __name__ == "__main__":
    sys.exit(main())
