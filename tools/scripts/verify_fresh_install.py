#!/usr/bin/env python3
"""Safe, non-admin fresh-install and privacy verification harness.

Runs only isolated checks inside temporary directories:
- Never touches real ~/.claude, ~/.codex, live services, live spools, or the user's live Hearwire checkout.
- Never downloads models or packages, never requests admin rights, never boots stopped WSL distros.
- Exits 0 if all checks pass, 1 on any failure.
"""
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import urllib.request

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path[:0] = [str(ROOT), str(Path(ROOT, "core"))]


def _snapshot(directory: Path) -> dict[str, tuple[int, str]]:
    snap = {}
    for path in sorted(directory.rglob("*")):
        rel = path.relative_to(directory).as_posix()
        st = path.lstat()
        checksum = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ""
        snap[rel] = (st.st_mode, checksum)
    return snap


def check_dry_run_isolation() -> tuple[bool, str]:
    """Verify install_user.py --dry-run writes nothing into an isolated home or checkout."""
    with tempfile.TemporaryDirectory(prefix="hw-dryrun-") as td:
        base = Path(td)
        home = base / "home"
        checkout = base / "checkout"
        home.mkdir()
        if sys.platform == "win32":
            # Windows PowerShell resolves its roaming profile directory at startup.
            (home / "AppData/Roaming").mkdir(parents=True)
        checkout.mkdir()
        (checkout / "hook").mkdir()
        (checkout / "core").mkdir()
        for name in ("core/install_user.py", "core/install_paths.py", "core/privacy.py", "core/verified_download.py",
                     "core/windows_acl.py", "hook/routing.py", "config.json", "install.ps1", "core/install-wsl-hub.ps1",
                     "core/install-paths.ps1"):
            shutil.copy2(ROOT / name, checkout / name)
        env = {k: v for k, v in os.environ.items() if not k.startswith("HEARWIRE_")}
        env.update(
            HOME=str(home),
            USERPROFILE=str(home),
            PYTHONDONTWRITEBYTECODE="1",
            HTTP_PROXY="http://127.0.0.1:1",
            HTTPS_PROXY="http://127.0.0.1:1",
        )
        before = _snapshot(base)
        proc = subprocess.run(
            [sys.executable, "-B", str(checkout / "core" / "install_user.py"), "--dry-run"],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        if proc.returncode != 0:
            return False, f"dry-run exited {proc.returncode}: {proc.stderr.strip() or proc.stdout.strip()}"
        if "Dry run: nothing is changed." not in proc.stdout:
            return False, f"unexpected dry-run output: {proc.stdout[:160]!r}"
        if sys.platform == "win32":
            # Any guest command is a failure, even if the fake WSL would have returned success.
            command = (
                "function global:wsl.exe { if (\"$args\" -ne '--list --verbose') { throw 'WSL guest invoked' }; "
                "$global:LASTEXITCODE = 0 }; "
                "& .\\install.ps1 --hub-serve --dry-run"
            )
            proc = subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
                                  cwd=checkout, env=env, capture_output=True, text=True, timeout=20)
            if proc.returncode:
                return False, f"WSL dry-run failed: {proc.stderr.strip() or proc.stdout.strip()}"
        after = _snapshot(base)
        if before != after:
            changed = sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))
            return False, f"dry-run mutated temporary home or checkout: {changed}"
        return True, "zero filesystem mutations in isolated home and checkout"


def check_windows_uninstall_without_venv() -> tuple[bool, str]:
    if sys.platform != "win32":
        return True, "Windows only"
    with tempfile.TemporaryDirectory(prefix="hw-uninstall-") as td:
        root = Path(td)
        (root / "core").mkdir()
        for name in ("install.ps1", "core/install-paths.ps1"):
            shutil.copy2(ROOT / name, root / name)
        command = (
            "function global:py.exe { if (\"$args\" -notmatch 'install_user.py --uninstall$') "
            "{ throw 'unexpected Python arguments' }; Write-Output 'uninstaller invoked'; $global:LASTEXITCODE = 0 }; "
            "function global:uv { throw 'uninstall invoked uv' }; "
            "& .\\install.ps1 --uninstall"
        )
        result = subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
                                cwd=root, capture_output=True, text=True, timeout=20)
        success = not result.returncode and "uninstaller invoked" in result.stdout
        return success, "system Python selected without uv" if success else (result.stderr or result.stdout).strip()


def check_hook_merge_and_uninstall() -> tuple[bool, str]:
    """Verify wire() backs up, merges idempotently, and cleanly uninstalls without harming unrelated hooks."""
    import install_user

    with tempfile.TemporaryDirectory(prefix="hw-hooks-") as td:
        home = Path(td)
        claude_dir = home / ".claude"
        codex_dir = home / ".codex"
        claude_dir.mkdir()
        codex_dir.mkdir()

        unrelated = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo keep-me"}]}]}}
        (claude_dir / "settings.json").write_text(json.dumps(unrelated), encoding="utf-8")
        (claude_dir / "CLAUDE.md").write_text("# User notes\n", encoding="utf-8")
        (codex_dir / "hooks.json").write_text(json.dumps(unrelated), encoding="utf-8")
        (codex_dir / "AGENTS.md").write_text("# Codex notes\n", encoding="utf-8")

        # Install twice (idempotency check)
        for _ in range(2):
            problems = install_user.wire(home, uninstall=False)
            if problems:
                return False, f"wire(install) reported problems: {problems}"

        claude_data = json.loads((claude_dir / "settings.json").read_text(encoding="utf-8"))
        stop_cmds = [e["command"] for g in claude_data["hooks"]["Stop"] for e in g["hooks"]]
        if "echo keep-me" not in stop_cmds:
            return False, "unrelated Claude hook was lost"
        if sum("speak.py" in c for c in stop_cmds) != 1:
            return False, f"expected 1 speak.py hook after 2 installs, got {stop_cmds}"
        if not install_user.backups_for(claude_dir / "settings.json"):
            return False, "missing timestamped backup for Claude settings.json"

        # Uninstall twice
        for _ in range(2):
            problems = install_user.wire(home, uninstall=True)
            if problems:
                return False, f"wire(uninstall) reported problems: {problems}"

        claude_after = json.loads((claude_dir / "settings.json").read_text(encoding="utf-8"))
        codex_after = json.loads((codex_dir / "hooks.json").read_text(encoding="utf-8"))
        if claude_after != unrelated or codex_after != unrelated:
            return False, "uninstall did not restore original unrelated hooks cleanly"
        if install_user.INSTRUCTION in (claude_dir / "CLAUDE.md").read_text(encoding="utf-8"):
            return False, "Claude instruction line remained after uninstall"
        if install_user.INSTRUCTION in (codex_dir / "AGENTS.md").read_text(encoding="utf-8"):
            return False, "Codex instruction line remained after uninstall"
        return True, "backups created, idempotent install, clean uninstall, unrelated hooks preserved"


def check_sha256_verification() -> tuple[bool, str]:
    """Verify voices._verify and language_packs._valid reject tampered bytes and accept valid bytes."""
    import language_packs
    import voices

    payload = b"hearwire-integrity-test-bytes"
    good_sha = hashlib.sha256(payload).hexdigest()
    entry = {"id": "test", "size": len(payload), "sha256": good_sha}
    voices._verify(entry, io.BytesIO(payload))
    try:
        voices._verify(entry, io.BytesIO(b"tampered" + payload[8:]))
        return False, "voices._verify accepted tampered bytes"
    except OSError:
        pass

    with tempfile.TemporaryDirectory(prefix="hw-sha-") as td:
        p = Path(td) / "asset.bin"
        p.write_bytes(payload)
        asset = ("https://example.invalid/asset.bin", "asset.bin", len(payload), good_sha)
        if not language_packs._valid(p, asset):
            return False, "language_packs._valid rejected valid asset"
        p.write_bytes(b"X" * len(payload))
        # A same-size rewrite can land in the same filesystem timestamp tick.
        stamp = p.stat()
        os.utime(p, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 2_000_000_000))
        if language_packs._valid(p, asset):
            return False, "language_packs._valid accepted tampered asset"
    return True, "SHA-256 and exact-size checks enforced for voices and language packs"


def check_download_and_lock() -> tuple[bool, str]:
    """Validate tracked locks and simulate bounded, verified release downloads without a network."""
    from urllib.request import Request
    from verified_download import _HTTPSRedirect, publish

    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    for package in lock["package"]:
        files = [*package.get("wheels", []), *([package["sdist"]] if "sdist" in package else [])]
        if "registry" in package["source"] and (
                not files or any(not file.get("hash", "").startswith("sha256:") for file in files)):
            return False, f"Unhashed locked artifact: {package['name']}"
    for name in ("install", "ja", "zh"):
        if "--hash=sha256:" not in (ROOT / f"core/locales/{name}.lock").read_text(encoding="utf-8"):
            return False, f"Missing language hashes in {name}.lock"
    for name in ("install.sh", "install.ps1"):
        if "uv sync --locked" not in (ROOT / name).read_text(encoding="utf-8"):
            return False, f"{name} does not use the dependency lock"
    for name in ("install.sh", "install.ps1", "core/install-wsl-hub.ps1", "core/diagnostics.py", "SETUP.md"):
        if "astral.sh/uv/install.sh" in (ROOT / name).read_text(encoding="utf-8"):
            return False, f"{name} refers to the moving uv installer"

    with tempfile.TemporaryDirectory(prefix="hw-download-") as td:
        dest = Path(td) / "asset"
        good = b"verified"
        options = dict(sha256=hashlib.sha256(good).hexdigest(), max_bytes=len(good), size=len(good))
        publish(io.BytesIO(good), dest, **options)
        for bad in (good + b"x", b"no match"):
            try:
                publish(io.BytesIO(bad), dest, **options)
            except ValueError:
                pass
            else:
                return False, "Unverified asset was accepted"
        if dest.read_bytes() != good or list(dest.parent.iterdir()) != [dest]:
            return False, "Failed download changed the verified asset or left a temporary file"
    try:
        _HTTPSRedirect().redirect_request(Request("https://example.invalid"), None, 302, "", {},
                                          "http://example.invalid")
    except ValueError:
        return True, "installer and pack locks present, valid content published, size/hash/downgrade failures refused"
    return False, "HTTPS downgrade accepted"


def check_private_files() -> tuple[bool, str]:
    import install_user
    import stat

    with tempfile.TemporaryDirectory(prefix="hw-acl-") as td:
        checkout = Path(td).resolve() / "checkout"
        checkout.mkdir()
        settings = checkout / "settings.json"
        if sys.platform == "win32":
            from windows_acl import check_path, harden_path

            # Change only the disposable folder. The numeric SID is independent of UI language.
            grant = subprocess.run(["icacls.exe", str(checkout), "/grant", "*S-1-5-11:(OI)(CI)M"],
                                   capture_output=True, timeout=10)
            if grant.returncode or check_path(checkout):
                return False, "could not establish an unsafe test ACL"
            settings.touch()
            harden_path(checkout)
            if not check_path(checkout) or not check_path(settings):
                return False, "checkout or existing child ACL remained unsafe"
        for revision in range(5):
            settings.write_text(str(revision), encoding="utf-8")
            install_user.backup_settings(settings)
        backups = install_user.backups_for(settings)
        if sorted(path.read_text(encoding="utf-8") for path in backups) != ["2", "3", "4"]:
            return False, "failed to keep exactly the newest three settings backups"
        if sys.platform == "win32":
            owner_only = all(check_path(path) for path in backups)
        else:
            owner_only = all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in backups)
        return owner_only, "newest three settings backups have private permissions" if owner_only else "unsafe backup"


def check_pairing() -> tuple[bool, str]:
    from contextlib import redirect_stderr
    from pairing_url import checked_url

    warning = io.StringIO()
    with redirect_stderr(warning):
        checked_url(None, "phone")
    if "cannot reach this hub" not in warning.getvalue():
        return False, "missing loopback pairing warning"
    try:
        checked_url("http://example.invalid", "phone")
    except ValueError:
        pass
    else:
        return False, "accepted non-loopback HTTP pairing"
    return True, "pairing URL guarded: loopback warning shown, non-loopback HTTP refused"


def check_auxiliary_log_bound() -> tuple[bool, str]:
    from hook.auxiliary_log import append_log

    with tempfile.TemporaryDirectory(prefix="hw-log-") as td:
        path = Path(td) / "service.log"
        for revision in range(9):
            append_log(path, f"message {revision}", cap=15)
        history = path.with_name("service.log.old")
        if path.read_bytes() != b"message 8\n" or history.read_bytes() != b"message 7\n":
            return False, "runtime log rotation lost the latest records"
        if set(path.parent.iterdir()) != {path, history}:
            return False, "runtime log rotation retained unexpected segments"
    return True, "one capped previous segment retained"


def check_atomic_settings_cleanup() -> tuple[bool, str]:
    from unittest.mock import patch
    import install_user

    with tempfile.TemporaryDirectory(prefix="hw-settings-") as td:
        settings = Path(td) / "settings.json"
        settings.write_bytes(b"original")
        with patch.object(install_user.os, "replace", side_effect=PermissionError("fixture")):
            try:
                install_user.atomic(settings, b"replacement")
            except PermissionError:
                pass
            else:
                return False, "settings write did not report replacement failure"
        if settings.read_bytes() != b"original" or list(settings.parent.iterdir()) != [settings]:
            return False, "failed settings write altered original or left a temporary file"
    return True, "failed atomic settings write preserved original and cleaned the temporary file"


def check_telemetry_and_temp_hub_network() -> tuple[bool, str]:
    """Run a live temporary hub with proxy trap + audit hook; assert loopback-only and telemetry disabled."""
    script = """
import faulthandler, hashlib, http.client, json, os, secrets, socket, sys, tempfile, threading, time
sys.path[:0] = [os.path.join(os.getcwd(), "core"), os.getcwd()]
from pathlib import Path

faulthandler.dump_traceback_later(60)

def phase(text):
    print(text, file=sys.stderr, flush=True)

trap = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
trap.bind(("127.0.0.1", 0))
trap_port = trap.getsockname()[1]
trap.listen(16)
trap.settimeout(0.2)
trap_hits = []
stop_trap = threading.Event()

def _trap():
    while not stop_trap.is_set():
        try:
            c, addr = trap.accept()
            trap_hits.append(addr)
            c.close()
        except socket.timeout:
            pass
        except OSError:
            break

threading.Thread(target=_trap, daemon=True).start()
proxy = f"http://127.0.0.1:{trap_port}"
for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy"):
    os.environ[k] = proxy

non_loopback = []
reverse_dns = []
LOOPBACK = {"127.0.0.1", "::1", "localhost", ""}

def audit(event, args):
    if event == "socket.connect":
        addr = args[1]
        host = addr[0] if isinstance(addr, tuple) and addr else str(addr)
        if host not in LOOPBACK:
            non_loopback.append((event, host))
    elif event in {"socket.getaddrinfo", "socket.gethostbyname"}:
        host = args[0]
        if host is not None and host not in LOOPBACK:
            non_loopback.append((event, host))
    elif event in {"socket.gethostbyaddr", "socket.getnameinfo"}:
        reverse_dns.append((event, args[0]))
    elif event == "urllib.Request":
        url = str(args[0])
        if not (url.startswith("http://127.0.0.1") or url.startswith("http://localhost") or url.startswith("file:")):
            non_loopback.append((event, url))

sys.addaudithook(audit)

with tempfile.TemporaryDirectory(prefix="hw-hub-audit-") as td:
    home = Path(td) / "home"
    home.mkdir()
    os.environ.update(HOME=str(home), USERPROFILE=str(home), T3CODE_HOME=str(home / ".t3"),
                      APPDATA=str(home / "AppData/Roaming"), LOCALAPPDATA=str(home / "AppData/Local"))
    phase("Importing hub")
    import privacy, hub, hub_store

    phase("Initializing temporary hub")
    root = Path(td) / "hub"
    h = hub.Hub(root, render_phone=False, machine="audit-temp")
    tok = secrets.token_urlsafe(32)
    hub_store.write(root / "tokens.json", json.dumps({
        hashlib.sha256(tok.encode()).hexdigest(): {
            "name": "audit", "device": "audit-phone", "form": "phone",
            "created": hub_store.iso(time.time()),
        }
    }))
    hub_store.initialize(root)
    srv = hub.HubServer(("127.0.0.1", 0), hub.Handler)
    srv.hub = h
    srv.daemon_threads = False  # Join request handlers before removing the temporary hub.
    bind_host, port = srv.server_address
    serving = threading.Thread(target=srv.serve_forever, daemon=True)
    serving.start()
    headers = {"Authorization": f"Bearer {tok}"}

    def request(path, body=None, *, event=False):
        phase(path)
        connection = http.client.HTTPConnection(bind_host, port, timeout=60)
        try:
            connection.request("GET" if body is None else "POST", path, body, headers={
                **headers, "Content-Type": "application/json"})
            with connection.getresponse() as response:
                assert response.status == 200, (path, response.status)
                if event:
                    assert response.readline().startswith(b"event: state")
                else:
                    response.read()
        finally:
            connection.close()

    try:
        for path in ("/v1/state", "/v1/sessions", "/v1/machines", "/v1/voices", "/v1/voiceprint", "/v1/settings/reply-window"):
            request(path)
        request("/v1/route", json.dumps({"text": "hello"}))
        request("/v1/events", event=True)
    finally:
        phase("Stopping temporary hub")
        h.stop.set()
        h.emit("state", h.snapshot(False))  # Wake the event handler if it is waiting for the next event.
        srv.shutdown()
        serving.join()
        srv.server_close()

stop_trap.set()
trap.close()
print(json.dumps({
    "bind_host": bind_host,
    "hf_disable_telemetry": os.environ.get("HF_HUB_DISABLE_TELEMETRY"),
    "do_not_track": os.environ.get("DO_NOT_TRACK"),
    "trap_hits": len(trap_hits),
    "non_loopback": non_loopback,
    "reverse_dns": reverse_dns,
}))
"""
    try:
        proc = subprocess.run(
            [sys.executable, "-B", "-c", script],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=90,
        )
    except subprocess.TimeoutExpired as exc:
        return False, "hub audit exceeded 90 seconds:\n" + (exc.stderr or b"").decode("utf-8", "replace")
    if proc.returncode != 0:
        return False, f"sub-check failed rc={proc.returncode}: {proc.stderr.strip()}"
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip().startswith("{")]
    if not lines:
        return False, f"no JSON summary from hub audit: {proc.stdout[:200]}"
    result = json.loads(lines[-1])
    if result["bind_host"] != "127.0.0.1":
        return False, f"hub bound non-loopback host {result['bind_host']!r}"
    if result["trap_hits"] != 0:
        return False, f"unexpected proxy trap hits: {result['trap_hits']}"
    if result["non_loopback"]:
        return False, f"unexpected non-loopback network activity: {result['non_loopback']}"
    if result["reverse_dns"]:
        return False, f"unexpected reverse lookup during hub audit: {result['reverse_dns']}"
    if result["hf_disable_telemetry"] != "1" or result["do_not_track"] != "1":
        return False, f"telemetry opt-out env missing: {result}"
    return True, "bound 127.0.0.1 only, 0 proxy hits, 0 non-loopback attempts, 0 reverse lookups, HF/DNT opt-outs active"


def check_wsl_readonly() -> tuple[bool, str]:
    """On Windows, inspect WSL distros read-only without booting any distro."""
    if sys.platform != "win32":
        return True, "non-Windows host (WSL check not applicable)"
    if not shutil.which("wsl.exe"):
        return True, "wsl.exe not installed (owner runs `wsl --install` if Windows hub is wanted)"
    proc = subprocess.run(["wsl.exe", "--list", "--verbose"], capture_output=True, timeout=10)
    raw = proc.stdout or proc.stderr
    text = raw.decode("utf-16-le" if b"\x00" in raw else "utf-8", errors="replace").strip()
    distros = [ln.strip() for ln in text.splitlines()[1:] if ln.strip()]
    return True, f"read-only wsl -l -v ok ({len(distros)} distro(s), none started)"


def main() -> int:
    # Settings snapshots from these checks stay in a temporary folder, never in the runner's ~/.hearwire.
    with tempfile.TemporaryDirectory(prefix="hw-backups-") as backups:
        os.environ["HEARWIRE_BACKUP_DIR"] = backups
        return run_checks()


def run_checks() -> int:
    checks = [
        ("dry_run_isolation", check_dry_run_isolation),
        ("windows_uninstall_without_venv", check_windows_uninstall_without_venv),
        ("hook_merge_and_uninstall", check_hook_merge_and_uninstall),
        ("sha256_verification", check_sha256_verification),
        ("download_and_lock", check_download_and_lock),
        ("private_files", check_private_files),
        (("pairing", check_pairing)),
        ("auxiliary_log_bound", check_auxiliary_log_bound),
        ("atomic_settings_cleanup", check_atomic_settings_cleanup),
        ("telemetry_and_temp_hub_network", check_telemetry_and_temp_hub_network),
        ("wsl_readonly", check_wsl_readonly),
    ]
    failed = 0
    for name, fn in checks:
        try:
            ok, detail = fn()
        except Exception as exc:
            ok, detail = False, f"{type(exc).__name__}: {exc}"
        status = "PASS" if ok else "FAIL"
        print(f"[{status}] {name}: {detail}")
        if not ok:
            failed += 1
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
