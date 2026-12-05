"""Desktop-driven and zero-flag CLI phone pairing, QR matrix generation, and Tailscale HTTPS setup."""
from collections import deque
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from threading import Lock
import time
from urllib.parse import urlencode, urlsplit

import hub_store as store
from pairing_url import checked_url
from settings_lock import settings_lock

ENDPOINT = "/v1/devices/pair-phone"
TAILSCALE_DOWNLOAD_URL = "https://tailscale.com/download"
DEFAULT_HTTPS_PORT = 8443
DEFAULT_HUB_PORT = 3790
MAX_MINTS_PER_MINUTE = 8

_MINT_TIMES = deque()
_MINT_LOCK = Lock()
_TS_DNS_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,240}\.ts\.net$", re.I)
_TS_URL_RE = re.compile(r"https://login\.tailscale\.com/[^\s\"'<>]+")


def _config_path():
    from hook import routing

    override = os.environ.get("HEARWIRE_CONFIG")
    if override:
        return Path(override)
    return Path(routing.ROOT) / "config.local.json"


def _load_local_settings():
    from hook import routing

    cfg = routing.load(os.environ.get("HEARWIRE_CONFIG"))[0]
    return cfg if isinstance(cfg, dict) else {}


def _subprocess_kwargs():
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


def find_tailscale_cli():
    found = shutil.which("tailscale")
    if found:
        return found
    candidates = []
    if sys.platform == "darwin":
        candidates = [
            Path("/opt/homebrew/bin/tailscale"),
            Path("/usr/local/bin/tailscale"),
            Path("/Applications/Tailscale.app/Contents/MacOS/Tailscale"),
        ]
    elif sys.platform == "win32":
        prog = Path(os.environ.get("ProgramFiles") or r"C:\Program Files")
        prog86 = Path(os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)")
        candidates = [
            prog / "Tailscale" / "tailscale.exe",
            prog86 / "Tailscale" / "tailscale.exe",
        ]
    else:
        candidates = [Path("/usr/bin/tailscale"), Path("/usr/local/bin/tailscale")]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def probe_tailscale(cli_path=None):
    """Return {'state': 'missing'|'offline'|'running', 'dns_name': str|None, 'cli': str|None}."""
    exe = cli_path or find_tailscale_cli()
    if not exe:
        return {"state": "missing", "dns_name": None, "cli": None}
    try:
        res = subprocess.run(
            [exe, "status", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3.0,
            **_subprocess_kwargs(),
        )
        if res.returncode != 0 or not (res.stdout or "").strip():
            return {"state": "offline", "dns_name": None, "cli": exe}
        data = json.loads(res.stdout)
    except Exception:
        return {"state": "offline", "dns_name": None, "cli": exe}
    backend = str(data.get("BackendState") or "")
    self_node = data.get("Self") if isinstance(data.get("Self"), dict) else {}
    dns = str(self_node.get("DNSName") or "").strip().rstrip(".")
    if backend != "Running" or not dns or not _TS_DNS_RE.fullmatch(dns):
        return {"state": "offline", "dns_name": None, "cli": exe}
    return {"state": "running", "dns_name": dns.lower(), "cli": exe}


def phone_pairing_status(settings=None, *, local_owner=False, probe_fn=probe_tailscale):
    """Inspect whether this hub has a reachable HTTPS URL ready for iPhone/iPad pairing."""
    cfg = settings if isinstance(settings, dict) else _load_local_settings()
    raw_url = cfg.get("hub_url")
    if isinstance(raw_url, str) and raw_url.strip():
        try:
            url = checked_url(raw_url.strip(), "phone", require_remote=True)
            return {
                "ready": True,
                "hub_url": url,
                "can_enable_https": False,
                "download_url": TAILSCALE_DOWNLOAD_URL,
            }
        except ValueError:
            pass

    if not local_owner:
        return {
            "ready": False,
            "reason": "hub_url_missing",
            "can_enable_https": False,
            "message": "Set hub_url to your hub's Tailscale HTTPS address in config.local.json before pairing a phone.",
            "download_url": TAILSCALE_DOWNLOAD_URL,
        }

    ts = probe_fn()
    if ts["state"] == "missing":
        return {
            "ready": False,
            "reason": "tailscale_missing",
            "can_enable_https": False,
            "message": "Install free Tailscale on this computer and your iPhone so your phone can connect privately.",
            "download_url": TAILSCALE_DOWNLOAD_URL,
        }
    if ts["state"] != "running" or not ts.get("dns_name"):
        return {
            "ready": False,
            "reason": "tailscale_offline",
            "can_enable_https": False,
            "message": "Open Tailscale on this computer and sign in (and sign in on your iPhone), then try again.",
            "download_url": TAILSCALE_DOWNLOAD_URL,
        }
    proposed = f"https://{ts['dns_name']}:{DEFAULT_HTTPS_PORT}"
    return {
        "ready": False,
        "reason": "https_not_enabled",
        "can_enable_https": True,
        "dns_name": ts["dns_name"],
        "proposed_url": proposed,
        "message": "Tailscale is connected. Enable private HTTPS access so your iPhone can pair.",
        "download_url": TAILSCALE_DOWNLOAD_URL,
    }


def _save_hub_url(url, config_path=None):
    path = Path(config_path or _config_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    with settings_lock(path):
        existing = {}
        if path.is_file():
            existing = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(existing, dict):
                raise ValueError("config.local.json must contain a JSON object")
        existing["hub_url"] = url
        body = (json.dumps(existing, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            tmp.write(body)
            tmp_path = Path(tmp.name)
        try:
            if os.name == "posix":
                os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, path)
            if os.name == "nt":
                try:
                    import windows_acl

                    windows_acl.restrict_user_only(path)
                except Exception:
                    pass
        finally:
            tmp_path.unlink(missing_ok=True)


def enable_tailscale_https(*, hub_port=DEFAULT_HUB_PORT, https_port=DEFAULT_HTTPS_PORT, config_path=None, probe_fn=probe_tailscale, run_fn=subprocess.run):
    """Configure `tailscale serve --bg` for the local hub and persist `hub_url` in config.local.json."""
    ts = probe_fn()
    if ts["state"] == "missing" or not ts.get("cli"):
        raise ValueError("Install Tailscale first from https://tailscale.com/download.")
    if ts["state"] != "running" or not ts.get("dns_name"):
        raise ValueError("Open Tailscale on this computer and sign in first.")
    dns = ts["dns_name"]
    url = checked_url(f"https://{dns}:{int(https_port)}", "phone", require_remote=True)
    target = f"http://127.0.0.1:{int(hub_port)}"
    res = run_fn(
        [ts["cli"], "serve", "--bg", f"--https={int(https_port)}", target],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15.0,
        **_subprocess_kwargs(),
    )
    combined = f"{res.stdout or ''}\n{res.stderr or ''}".strip()
    if res.returncode != 0:
        url_match = _TS_URL_RE.search(combined)
        if url_match:
            raise ValueError(
                f"Enable HTTPS certificates in your Tailscale admin console ({url_match.group(0)}), then click Enable Phone Access again."
            )
        detail = combined.splitlines()[-1] if combined else f"exit {res.returncode}"
        raise ValueError(f"Tailscale could not enable HTTPS ({detail}).")
    _save_hub_url(url, config_path=config_path)
    return url


def qr_matrix_rows(link):
    """Return compact '0'/'1' row strings (including quiet zone) for crisp native GUI rendering."""
    import qrcode

    qr = qrcode.QRCode(border=2)
    qr.add_data(link)
    qr.make(fit=True)
    return ["".join("1" if cell else "0" for cell in row) for row in qr.get_matrix()]


def _choose_phone_slot(records, entries, requested_name, form, replace):
    base_name = (requested_name or "").strip() or ("iPad" if form == "tablet" else "iPhone")
    if len(base_name) > 64 or not base_name.isprintable():
        raise ValueError("Invalid device name.")
    slug = re.sub(r"[^a-z0-9]+", "-", base_name.lower()).strip("-") or form
    store.device_id(slug)

    app_devices = [d for d in records if d.get("transport") == "app" and d.get("form") == form]
    existing_ids = {d["id"] for d in records}

    if replace:
        # Match exact requested slug/name first; else if default "iPhone"/"Phone" and one phone exists, reuse it cleanly.
        exact = next((d for d in app_devices if d["id"] == slug or d.get("name", "").lower() == base_name.lower()), None)
        if exact is None and base_name.lower() in ("iphone", "phone") and len(app_devices) == 1:
            exact = app_devices[0]
        if exact is not None:
            dev_id = exact["id"]
            dev_name = exact.get("name") or base_name
            kept = {k: v for k, v in entries.items() if v.get("device") != dev_id}
            return dev_id, dev_name, kept, False
        if slug not in existing_ids:
            return slug, base_name, dict(entries), True

    # Allocate a fresh non-colliding slot ("iphone-2", "iphone-3", ...).
    if slug not in existing_ids:
        return slug, base_name, dict(entries), True
    idx = 2
    while f"{slug}-{idx}" in existing_ids:
        idx += 1
    return f"{slug}-{idx}", f"{base_name} {idx}", dict(entries), True


def mint_phone_pairing(root, *, hub_url, name="iPhone", form="phone", replace=True):
    """Mint a fresh phone/tablet token, register/reuse its device slot, and return QR + link."""
    if form not in ("phone", "tablet"):
        raise ValueError("form must be phone or tablet")
    url = checked_url(hub_url, form, require_remote=True)
    root = Path(root)
    store.initialize(root)
    with store.locked(root):
        entries = store.token_registry(root / "tokens.json")
        records = store.records(root)
        dev_id, dev_name, kept_entries, need_register = _choose_phone_slot(records, entries, name, form, replace)
        token = secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        kept_entries[digest] = {
            "name": dev_name,
            "device": dev_id,
            "form": form,
            "created": store.iso(time.time()),
            "select_on_first_connect": True,
        }
        updated = json.dumps(kept_entries)
        if len(updated.encode("utf-8")) > store.TOKEN_REGISTRY_MAX:
            raise ValueError("device token registry is full")
        store.write(root / "tokens.json", updated)
        if need_register:
            store.register(root, dev_id, dev_name, "ios", form, "app")
    link = "hearwire://pair?" + urlencode({"url": url, "token": token})
    return {
        "ready": True,
        "device": dev_id,
        "name": dev_name,
        "hub_url": url,
        "link": link,
        "qr_rows": qr_matrix_rows(link),
    }


def consume_first_connect_switch(root, auth_header):
    """If this bearer token carries `select_on_first_connect`, clear the flag and switch speaker to its device."""
    scheme, _, token = (auth_header or "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        return False
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    root = Path(root)
    switched_device = None
    with store.locked(root):
        try:
            entries = store.token_registry(root / "tokens.json")
        except (OSError, ValueError, RecursionError):
            return False
        entry = entries.get(digest)
        if not isinstance(entry, dict) or entry.get("select_on_first_connect") is not True:
            return False
        entry = dict(entry)
        entry.pop("select_on_first_connect", None)
        entries[digest] = entry
        store.write(root / "tokens.json", json.dumps(entries))
        switched_device = entry.get("device")
    if isinstance(switched_device, str) and store.ID.fullmatch(switched_device):
        try:
            store.change(root, "switch", switched_device)
            return True
        except ValueError:
            return False
    return False


def _is_loopback_host_header(handler):
    host_hdr = (handler.headers.get("Host") or "").strip()
    if not host_hdr:
        return False
    try:
        parsed = urlsplit(f"http://{host_hdr}")
        host = parsed.hostname or ""
    except ValueError:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress_is_loopback(host)
    except ValueError:
        return False


def ipaddress_is_loopback(host):
    import ipaddress

    return ipaddress.ip_address(host).is_loopback


def may_pair(device):
    from device_scope import settings

    devices = settings().get("desktop_phone_pairing")
    return isinstance(devices, list) and device in devices


def _desktop_authorized(handler):
    import device_scope

    if handler.device_form not in device_scope.DESKTOP and not handler.control_only:
        return False, False
    local_owner = (
        handler.device == getattr(handler.hub, "machine", None)
        and _is_loopback_host_header(handler)
        and not handler.headers.get("X-Forwarded-For")
        and not handler.headers.get("Tailscale-User-Login")
    )
    return True, local_owner


def handle_get(handler):
    allowed, local_owner = _desktop_authorized(handler)
    if not allowed:
        return handler.reply({"error": "forbidden", "code": "forbidden"}, 403)
    return handler.reply(phone_pairing_status(local_owner=local_owner))


def handle_post(handler):
    allowed, local_owner = _desktop_authorized(handler)
    if not allowed or not may_pair(handler.device):
        return handler.reply({"error": "forbidden", "code": "forbidden"}, 403)
    try:
        obj = handler.body(4096) if int(handler.headers.get("Content-Length") or "0") > 0 else {}
        if not isinstance(obj, dict):
            raise ValueError("expected JSON object")
    except (ValueError, TypeError) as exc:
        return handler.reply({"error": str(exc), "code": "invalid_input"}, 400)

    action = obj.get("action") or "mint"
    if action == "enable_https":
        if not local_owner:
            return handler.reply(
                {"error": "Tailscale HTTPS setup can only be run on the hub computer itself.", "code": "forbidden"},
                403,
            )
        try:
            hub_port = getattr(handler.server, "server_port", DEFAULT_HUB_PORT)
            enable_tailscale_https(hub_port=hub_port)
        except ValueError as exc:
            return handler.reply({"error": str(exc), "code": "tailscale_setup_failed"}, 409)
        except Exception as exc:
            return handler.reply({"error": f"Could not configure Tailscale HTTPS ({exc}).", "code": "tailscale_setup_failed"}, 502)
        action = "mint" if obj.get("mint", True) else "status"
        if action == "status":
            return handler.reply(phone_pairing_status(local_owner=local_owner))

    if action != "mint":
        return handler.reply({"error": "unknown action", "code": "invalid_input"}, 400)

    status = phone_pairing_status(local_owner=local_owner)
    if not status.get("ready"):
        return handler.reply(status, 200)

    name = obj.get("name") if isinstance(obj.get("name"), str) else "iPhone"
    form = obj.get("form") if obj.get("form") in ("phone", "tablet") else "phone"
    replace = obj.get("replace") is not False
    with _MINT_LOCK:
        now = time.monotonic()
        while _MINT_TIMES and _MINT_TIMES[0] <= now - 60:
            _MINT_TIMES.popleft()
        reserved = len(_MINT_TIMES) < MAX_MINTS_PER_MINUTE
        if reserved:
            _MINT_TIMES.append(now)
    if not reserved:
        return handler.reply({"error": "Too many pairing codes requested. Wait a moment and try again.", "code": "rate_limited"}, 429)
    try:
        with handler.hub.lock:
            result = mint_phone_pairing(
                handler.hub.root,
                hub_url=status["hub_url"],
                name=name,
                form=form,
                replace=replace,
            )
            handler.hub.changed()
            store.talk(
                handler.hub.root,
                "log",
                json.dumps(
                    {
                        "id": secrets.token_hex(16),
                        "verdict": "phone_pair_minted",
                        "by": handler.device,
                        "device": result["device"],
                        "replace": replace,
                    }
                ),
            )
        return handler.reply(result, 200)
    except ValueError as exc:
        return handler.reply({"error": str(exc), "code": "invalid_input"}, 400)


def cli_pair(args, routing):
    """Interactive zero-flag `hearwire pair` / `hearwire hub pair` across local hubs and SSH spokes."""
    form = getattr(args, "form", "phone") or "phone"
    name = getattr(args, "name", None)
    replace = not getattr(args, "new", False)
    show_token = bool(getattr(args, "show_token", False))

    # Remote-hub spoke (e.g. laptop or Mac connected to my-hub over SSH): run interactively on the hub!
    if getattr(routing, "host", None) and not routing.settings.get("hub_serve"):
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            raise ValueError("Run `hearwire pair` directly in an interactive terminal.")
        from remote_relay import SSH
        from shlex import quote

        remote_args = ["~/hearwire/.venv/bin/python", "~/hearwire/hearwire.py", "pair", "--form", form]
        if name:
            remote_args += ["--name", name]
        if not replace:
            remote_args.append("--new")
        if show_token:
            remote_args.append("--show-token")
        remote_cmd = " ".join(quote(a) if not a.startswith("~/") else a for a in remote_args)
        ssh_cmd = [SSH[0], "-t", *SSH[1:], routing.host, remote_cmd]
        return subprocess.run(ssh_cmd).returncode

    if (sys.platform == "win32" and sys.stdout is None) or not sys.stdout.isatty():
        raise ValueError("Run `hearwire pair` directly in a private terminal. Pairing credentials cannot be redirected.")

    cfg = _load_local_settings()
    status = phone_pairing_status(cfg, local_owner=True)
    if not status.get("ready"):
        if status.get("can_enable_https"):
            print("Enabling private Tailscale HTTPS access for your phone...", file=sys.stderr)
            hub_url = enable_tailscale_https()
        else:
            raise ValueError(status.get("message") or "Set hub_url to your hub's HTTPS address before pairing a phone.")
    else:
        hub_url = status["hub_url"]

    root = Path.home() / routing.directory
    result = mint_phone_pairing(
        root,
        hub_url=hub_url,
        name=name or ("iPad" if form == "tablet" else "iPhone"),
        form=form,
        replace=replace,
    )
    print(
        f"Scan this QR code in the Hearwire app on your {result['name']} (Settings -> Pair iPhone in the desktop app works too).\n"
        "Keep it private and clear terminal scrollback after pairing.",
        file=sys.stderr,
    )
    if show_token:
        print(result["link"])
    try:
        import qrcode

        qr = qrcode.QRCode()
        qr.add_data(result["link"])
        qr.print_ascii(tty=False)
    except ImportError:
        if not show_token:
            print(result["link"])
    return 0
