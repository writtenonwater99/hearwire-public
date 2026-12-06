"""Offline, opt-in performance review. See perf/README.md."""
import argparse
import json
import os
from pathlib import Path
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(Path(ROOT, "core"))]


def distribution(values):
    values = sorted(values)
    return dict(n=len(values), min=values[0], median=statistics.median(values),
                p95=statistics.quantiles(values, n=100, method="inclusive")[94] if len(values) > 1 else values[0],
                max=values[-1])


def ms(start):
    return (time.perf_counter() - start) * 1000


def environment(base):
    home = base / "home"
    home.mkdir()
    for folder in ("AppData/Roaming", "AppData/Local", ".cache", ".hearwire"):
        (home / folder).mkdir(parents=True)
    scratch = base / "tmp"
    scratch.mkdir()
    config = base / "settings.json"
    config.write_text('{"device":"bench"}', encoding="utf8")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(
        ("HEARWIRE_", "T3CODE_", "CLAUDE_", "CODEX_", "OPENCODE_", "HF_", "HUGGINGFACE_", "PYTHON", "UV_"))
        and k.upper() not in {"BASH_ENV", "ENV", "SSH_AUTH_SOCK", "SSH_ORIGINAL_COMMAND"}}
    env.update(HOME=str(home), USERPROFILE=str(home), APPDATA=str(home / "AppData/Roaming"),
               LOCALAPPDATA=str(home / "AppData/Local"), XDG_CACHE_HOME=str(home / ".cache"),
               TMP=str(scratch), TEMP=str(scratch), TMPDIR=str(scratch),
               XDG_CONFIG_HOME=str(home / ".config"), XDG_DATA_HOME=str(home / ".local/share"),
               XDG_RUNTIME_DIR=str(home / "run"),
               HEARWIRE_CONFIG=str(config), HEARWIRE_DIR=str(base), HEARWIRE_DISCOVERY_HOME=str(home),
               T3CODE_HOME=str(home / ".t3"), HF_HOME=str(home / ".cache/huggingface"),
               HF_HUB_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1", HF_DATASETS_OFFLINE="1",
               UV_OFFLINE="1", HTTP_PROXY="http://127.0.0.1:1", HTTPS_PROXY="http://127.0.0.1:1",
               ALL_PROXY="http://127.0.0.1:1", NO_PROXY="localhost,127.0.0.1",
               PYTHONDONTWRITEBYTECODE="1")
    return env


def machine():
    import psutil

    cpu = platform.processor()
    if sys.platform == "win32":
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
            cpu = winreg.QueryValueEx(key, "ProcessorNameString")[0]
    elif sys.platform.startswith("linux"):
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                cpu = line.partition(":")[2].strip()
                break
    return dict(os=platform.platform(), cpu=cpu, physical_cores=psutil.cpu_count(logical=False),
                logical_cores=psutil.cpu_count(), ram_bytes=psutil.virtual_memory().total,
                python=sys.version, commit=subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip())


def validation(base, args):
    import xml.etree.ElementTree as ET

    from hooks import guarded_test_env

    results = {}
    for name, command in (
        ("suite", ["-m", "pytest", "-q", "-p", "no:cacheprovider", "--durations=30",
                   "--junitxml", str(base / "suite.xml")]),
        ("fresh_install_verifier", [str(ROOT / "tools/scripts/verify_fresh_install.py")]),
    ):
        start = time.perf_counter()
        run = subprocess.run([sys.executable, *command], cwd=ROOT, capture_output=True,
                             env=guarded_test_env(base), text=True, errors="replace", timeout=900)
        results[name] = dict(ms=ms(start), returncode=run.returncode, output=run.stdout, stderr=run.stderr)
    xml = base / "suite.xml"
    if xml.exists():
        cases = ET.parse(xml).findall(".//testcase")
        results["suite"]["slowest"] = [
            dict(test=f"{case.attrib['classname']}.{case.attrib['name']}", seconds=float(case.attrib["time"]))
            for case in sorted(cases, key=lambda case: float(case.attrib["time"]), reverse=True)[:30]]
    results["suite"]["explicit_sleeps"] = {
        str(path.relative_to(ROOT)): [i for i, line in enumerate(path.read_text(encoding="utf8").splitlines(), 1)
                                      if "sleep(" in line]
        for path in sorted((*ROOT.glob("test_*.py"), *(ROOT / "hook").glob("test_*.py")))
        if "sleep(" in path.read_text(encoding="utf8")}
    return results


def failed(result):
    if any(isinstance(section, dict) and "error" in section for section in result.values()):
        return True
    return any(check["returncode"] for check in result.get("validation", {}).values()
               if isinstance(check, dict) and "returncode" in check)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sections = ("hooks", "audio", "hub", "idle", "install", "validation")
    parser.add_argument("--only", choices=sections)
    parser.add_argument("--samples", type=int, default=12)
    parser.add_argument("--soak-seconds", type=int, default=600)
    parser.add_argument("--idle-seconds", type=int, default=60)
    parser.add_argument("--assets", type=Path, help="offline asset staging directory (see README)")
    parser.add_argument("--engine", choices=("kokoro", "pocket"), help="limit the audio section to one engine")
    parser.add_argument("--uv-cache", type=Path, help="read-only source for the optional offline install")
    parser.add_argument("--output", type=Path, default=ROOT / "tools/perf/results.json")
    args = parser.parse_args()
    if min(args.samples, args.soak_seconds, args.idle_seconds) < 1:
        parser.error("counts and durations must be positive")
    if args.assets:
        args.assets = args.assets.resolve(strict=True)
    if args.uv_cache:
        args.uv_cache = args.uv_cache.resolve(strict=True)
    output = args.output.resolve()
    result = dict(machine=machine(), samples=args.samples, soak_seconds=args.soak_seconds,
                  idle_seconds=args.idle_seconds)
    sys.dont_write_bytecode = True
    if not args.only:
        with tempfile.TemporaryDirectory(prefix="hearwire-perf-results-") as temporary:
            for name in sections:
                section = Path(temporary) / f"{name}.json"
                command = [sys.executable, "-B", __file__, *sys.argv[1:], "--only", name, "--output", str(section)]
                subprocess.run(command, check=False)
                result[name] = (json.loads(section.read_text(encoding="utf8"))[name]
                                if section.exists() else dict(error="benchmark process exited without results"))
                output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf8")
        print(output)
        return int(failed(result))
    for name in sections:
        if args.only and args.only != name:
            continue
        if name == "hooks":
            from hooks import measure
        elif name == "hub":
            from hub_case import measure
        elif name == "audio":
            from audio import measure
        elif name == "idle":
            from idle_case import measure
        elif name == "install":
            from audio import measure_install as measure
        else:
            measure = validation
        print(f"Measuring {name}", flush=True)
        with tempfile.TemporaryDirectory(prefix=f"hearwire-perf-{name}-") as temporary:
            base = Path(temporary)
            original = dict(os.environ)
            isolated = environment(base)
            os.environ.clear()
            os.environ.update(isolated)
            try:
                result[name] = measure(base, args)
            except Exception as exc:
                import traceback
                result[name] = dict(error=str(exc), traceback=traceback.format_exc())
                traceback.print_exc()
            finally:
                os.environ.clear()
                os.environ.update(original)
        output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf8")
    print(output)
    return int(failed(result))


if __name__ == "__main__":
    sys.modules["run"] = sys.modules[__name__]
    sys.exit(main())
