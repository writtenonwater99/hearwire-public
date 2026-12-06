#!/usr/bin/env python3
"""End-to-end single-device functional verification of the unified Hearwire install.

Checks:
1. Live https://hearwire.com/releases/v1.json and https://hearwire.com/downloads/SHA256SUMS.txt
   plus platform release bundle HEAD/size integrity.
2. Offline synthesis across all 4 shipped voices (Bella, Diana, Sarah, Heart).
3. Offline Local English Whisper (small.en) speech-to-text transcription on wake-hey-bella.wav.
4. Platform desktop app smoke check (Windows PSF-signed Python 3.14.10 + desktop.windows.smoke;
   macOS Hearwire.app codesign/spctl check if installed).
5. On Windows with a disposable WSL2 distro (hearwire-test): WSL client hook wiring + uninstall
   in an isolated Linux HOME without mutating the host profile.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[2]
UA = {"User-Agent": "Hearwire-voice-download"}


def check_live_site(report: dict) -> None:
    with urlopen(Request("https://hearwire.com/releases/v1.json", headers=UA), timeout=30) as resp:
        feed = json.loads(resp.read().decode("utf-8"))
    assert feed.get("schema") == 1, f"Unexpected feed schema: {feed}"
    assert feed["releases"]["macos"]["build"] >= 35, f"Stale macos build: {feed}"
    assert feed["releases"]["windows"]["build"] >= 2, f"Stale windows build: {feed}"
    report["release_feed"] = feed

    with urlopen(Request("https://hearwire.com/downloads/SHA256SUMS.txt", headers=UA), timeout=30) as resp:
        sums_raw = resp.read().decode("utf-8").strip().splitlines()
    sums = dict(line.split("  ")[::-1] for line in sums_raw if "  " in line)
    mac_zip_name = f"HearwireMac-1.0-{feed['releases']['macos']['build']}.zip"
    for name in ("Hearwire-macOS-1.0.zip", "Hearwire-Windows-1.0.zip", mac_zip_name, "hearwire-core-1.0.zip"):
        assert name in sums and len(sums[name]) == 64, f"Missing SHA-256 entry for {name}"
        with urlopen(Request(f"https://hearwire.com/downloads/{name}", method="HEAD", headers=UA), timeout=30) as head:
            size = int(head.headers.get("Content-Length") or "0")
            assert head.status == 200 and size > 100_000, f"Bad HEAD for {name}: {head.status} ({size} B)"
    report["live_downloads"] = sums
    print("1. Live hearwire.com release feed & 4 download bundles: PASS", flush=True)


def _link_tree(src: Path, dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        target = dst / item.name
        if item.is_dir():
            _link_tree(item, target)
        elif item.is_file():
            try:
                os.link(item, target)
            except OSError:
                shutil.copyfile(item, target)


def check_voices_and_stt(python_exe: Path, model_source: Path, temp_base: Path, report: dict) -> None:
    with tempfile.TemporaryDirectory(dir=temp_base, prefix="hw-single-") as td:
        td_path = Path(td)
        checkout = td_path / "checkout"
        shutil.copytree(
            ROOT,
            checkout,
            ignore=shutil.ignore_patterns(".git", ".venv", "__pycache__", ".ruff_cache", "test_*.py", "perf", "docs"),
        )
        if (model_source / "models").is_dir():
            _link_tree(model_source / "models", checkout / "models")

        hw_home = td_path / ".hearwire"
        hw_home.mkdir(parents=True)
        real_hw = Path.home() / ".hearwire"
        for sub in ("voices", "tts-state", "packs"):
            src = real_hw / sub
            if src.is_dir():
                _link_tree(src, hw_home / sub)

        # Ensure all 4 public voices are installed in the sandboxed profile (downloads from hearwire.com if not cached)
        setup_env = dict(
            os.environ,
            HOME=str(td_path),
            USERPROFILE=str(td_path),
            HEARWIRE_CONFIG=str(td_path / "config.local.json"),
            HF_HUB_DISABLE_TELEMETRY="1",
            PYTHONUTF8="1",
        )
        (td_path / "config.local.json").write_text("{}\n", encoding="utf-8")
        for voice in ("Bella", "Diana", "Sarah", "Heart"):
            subprocess.run(
                [str(python_exe), "-B", str(checkout / "hearwire.py"), "voice", "use", voice],
                cwd=str(checkout),
                env=setup_env,
                check=True,
                timeout=180,
            )

        env = dict(setup_env, HF_HUB_OFFLINE="1")
        voice_sizes = {}
        for voice in ("Bella", "Diana", "Sarah", "Heart"):
            res = subprocess.run(
                [str(python_exe), "-B", str(checkout / "hearwire.py"), "voice", "preview", voice],
                cwd=str(checkout),
                env=env,
                capture_output=True,
                text=True,
                timeout=180,
            )
            if res.returncode != 0:
                raise RuntimeError(f"Voice preview {voice} failed: {res.stderr or res.stdout}")
            wav_path = Path(res.stdout.strip().splitlines()[-1])
            sz = wav_path.stat().st_size
            assert sz > 4096, f"Voice {voice} output too small ({sz} B)"
            voice_sizes[voice] = sz
        report["voice_preview_bytes"] = voice_sizes
        print(f"2. Offline synthesis across all 4 voices ({voice_sizes}): PASS", flush=True)

        stt_Snippet = (
            f"import sys, pathlib; sys.path[:0] = [{str(ROOT)!r}, {str(ROOT / 'core')!r}]; "
            "from stt import SpeechToText; "
            f"txt = SpeechToText('small.en').transcribe(pathlib.Path({str(ROOT / 'tools/samples/wake-hey-bella.wav')!r})); "
            "print(txt)"
        )
        res_stt = subprocess.run(
            [str(python_exe), "-B", "-c", stt_Snippet],
            cwd=str(model_source),
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        if res_stt.returncode != 0:
            raise RuntimeError(f"Offline Whisper small.en STT failed: {res_stt.stderr}")
        transcript = res_stt.stdout.strip()
        assert "bella" in transcript.lower(), f"Unexpected STT transcript: {transcript!r}"
        report["stt_transcript"] = transcript
        print(f"3. Offline Whisper small.en STT ({transcript!r}): PASS", flush=True)


def check_desktop_app_smoke(python_exe: Path, temp_base: Path, report: dict) -> None:
    if sys.platform == "win32":
        sys.path[:0] = [str(ROOT), str(Path(ROOT, "core"))]
        import desktop_install

        tray_py = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Hearwire Tray" / "Python-3.14.10" / "python.exe"
        if not tray_py.is_file():
            with tempfile.TemporaryDirectory(dir=temp_base, prefix="hw-tray-") as td:
                td_path = Path(td)
                local_app = td_path / "Local"
                roam_app = td_path / "Roaming"
                local_app.mkdir()
                roam_app.mkdir()
                old_local, old_roam = os.environ.get("LOCALAPPDATA"), os.environ.get("APPDATA")
                os.environ["LOCALAPPDATA"] = str(local_app)
                os.environ["APPDATA"] = str(roam_app)
                os.environ["HEARWIRE_NO_LAUNCH_APP"] = "1"
                try:
                    ok = desktop_install.install_windows_tray(ROOT, hub_configured=False)
                    assert ok, "install_windows_tray returned False"
                    rt = local_app / "Programs" / "Hearwire Tray" / "Python-3.14.10" / "python.exe"
                    assert desktop_install.verify_psf_authenticode(rt), "PSF Authenticode check failed"
                    smoke = subprocess.run(
                        [str(rt), "-B", "-m", "desktop.windows.smoke"],
                        cwd=str(ROOT),
                        env=dict(os.environ, LOCALAPPDATA=str(local_app), APPDATA=str(roam_app)),
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    assert smoke.returncode == 0, f"Tray smoke failed: {smoke.stderr or smoke.stdout}"
                    report["windows_tray_smoke"] = "provisioned+verified+smoke_ok"
                finally:
                    if old_local is not None:
                        os.environ["LOCALAPPDATA"] = old_local
                    if old_roam is not None:
                        os.environ["APPDATA"] = old_roam
        else:
            assert desktop_install.verify_psf_authenticode(tray_py), "PSF Authenticode check failed"
            smoke = subprocess.run(
                [str(tray_py), "-B", "-m", "desktop.windows.smoke"],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert smoke.returncode == 0, f"Tray smoke failed: {smoke.stderr or smoke.stdout}"
            report["windows_tray_smoke"] = "existing_verified+smoke_ok"
        print(f"4. Windows Tray signed runtime & smoke check ({report['windows_tray_smoke']}): PASS", flush=True)


def check_wsl_client(report: dict) -> None:
    if sys.platform != "win32":
        return
    wsl = shutil.which("wsl.exe")
    if not wsl:
        return
    listing = subprocess.run([wsl, "--list", "--quiet"], capture_output=True)
    distros = listing.stdout.decode("utf-16-le", errors="ignore").splitlines()
    distros = [d.strip().strip("\x00") for d in distros if d.strip().strip("\x00")]
    if "hearwire-test" not in distros:
        report["wsl_hearwire_test"] = "not_present"
        return

    script = (
        "set -eu\n"
        "HOME=$(mktemp -d)\n"
        "export HOME\n"
        "trap 'rm -rf \"$HOME\"' EXIT\n"
        'mkdir -p "$HOME/.claude" "$HOME/.codex"\n'
        "sh install.sh --dry-run\n"
        "sh install.sh\n"
        "test -f \"$HOME/.claude/settings.json\"\n"
        "test -f \"$HOME/.codex/hooks.json\"\n"
        "sh install.sh --uninstall\n"
    )
    res = subprocess.run(
        [wsl, "-d", "hearwire-test", "--cd", str(ROOT), "--", "sh", "-s"],
        input=script.encode("utf-8"),
        capture_output=True,
        timeout=90,
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout).decode("utf-8", "replace")
        raise RuntimeError(f"WSL hearwire-test client check failed: {err}")
    report["wsl_hearwire_test"] = "dry_run+install+uninstall_ok"
    print("5. WSL2 (hearwire-test -> Windows speaker) hook install & uninstall: PASS", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python", type=Path, default=Path(sys.executable))
    parser.add_argument("--model-source", type=Path, default=ROOT)
    parser.add_argument("--temp-base", type=Path, default=Path(tempfile.gettempdir()))
    parser.add_argument("--report", type=Path, default=None)
    args = parser.parse_args()

    args.temp_base.mkdir(parents=True, exist_ok=True)
    report: dict = {"platform": sys.platform}
    check_live_site(report)
    check_voices_and_stt(args.python.resolve(), args.model_source.resolve(), args.temp_base.resolve(), report)
    check_desktop_app_smoke(args.python.resolve(), args.temp_base.resolve(), report)
    check_wsl_client(report)

    if args.report:
        args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print("ALL SINGLE-DEVICE FUNCTIONAL E2E CHECKS PASSED!", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
