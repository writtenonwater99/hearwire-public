"""Published Hearwire releases (feed contract v1) and the verified in-app Core update.

The feed is one small JSON document at a constant HTTPS address:

    {"schema": 1,
     "releases": {"windows": {"version": "0.1.0", "build": 1},
                  "linux":   {"version": "0.1.0", "build": 1},
                  "macos":   {"version": "0.1.0", "build": 1},
                  "ios":     {"version": "0.1.0", "build": 1}}}

A platform that is missing from "releases" has no published release yet. A release may also name its
Core package, all three together or not at all:

    "windows": {"version": "0.1.1", "build": 16,
                "url": "https://hearwire.com/downloads/hearwire-core-1.0.zip",
                "sha256": "<64 lowercase hex digits>", "size": 1834567}

The package address must be a .zip under https://hearwire.com/downloads/, the digest 64 lowercase hex
digits and the size a positive integer no larger than MAX_PACKAGE_BYTES. Any other key at any level, a
version that is not three plain numbers, a build that is not a positive integer or a package that breaks
those rules makes the whole document unreadable. The feed can never name a command, and a package is
used only after its exact size and SHA-256 match.

Releases compare by their numeric (major, minor, patch) triple, then by the integer build.

Checking sends one anonymous GET with no cookies, credentials, pairing secrets or device details. It
follows at most a few redirects, and only within the feed's own origin. It reads at most MAX_BYTES and
gives up after TIMEOUT_S. Checking never downloads, installs, restarts or changes a checkout.

download_and_install() runs only when the owner asks (Update & Restart). It downloads the small Core
package from hearwire.com (redirects may not leave the site), verifies its byte length and SHA-256
before touching the disk, inspects every ZIP entry (no "..", absolute paths, drive letters, links or
device names), stages the code folders and launchers beside the install, backs up every file it will
replace, swaps the files in and rolls everything back if any step fails. It never touches .venv,
models, voices, config.local.json, sound-mix.json, the spool or any other local state.
"""
import ast
from dataclasses import dataclass, field
import hashlib
import hmac
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import ssl
import stat
import sys
import time
import zipfile
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

FEED_URL = "https://hearwire.com/releases/v1.json"
SCHEMA = 1
PLATFORMS = ("windows", "linux", "macos", "ios")
PLATFORM_NAMES = {"windows": "Windows", "linux": "Linux", "macos": "macOS", "ios": "iOS"}
MAX_BYTES = 64 * 1024
TIMEOUT_S = 10.0
MAX_REDIRECTS = 3
CHECK_INTERVAL_S = 24 * 60 * 60
MAX_BUILD = 2 ** 31 - 1

# This checkout's own release. Builds only ever increase for a platform. Windows 0.1.0 shipped before
# builds were numbered and counts as build 1; the current Windows release is build 16.
# The feed's macos and ios entries are the menu-bar and iPhone apps, which report their own builds;
# a Python checkout on a Mac has no channel of its own, so it never compares itself with the app.
VERSION = "0.1.0"
BUILDS = {"windows": 16, "linux": 1}

# States of a finished check. The first four mean the feed was read.
NEWER, CURRENT, OLDER, UNPUBLISHED = "newer", "current", "older", "unpublished"
OFFLINE, NO_FEED, REFUSED, INVALID, UNSUPPORTED = "offline", "no-feed", "refused", "invalid", "unsupported"
READ_STATES = (NEWER, CURRENT, OLDER, UNPUBLISHED)
STATES = READ_STATES + (OFFLINE, NO_FEED, REFUSED, INVALID, UNSUPPORTED)


class FeedError(ValueError):
    """The feed could not be used; `state` is one of the failure states above."""

    def __init__(self, state, detail=""):
        super().__init__(detail or state)
        self.state = state


DOWNLOAD_PREFIX = "https://hearwire.com/downloads/"
MAX_PACKAGE_BYTES = 100 * 1024 * 1024
PACKAGE_FIELDS = frozenset({"url", "sha256", "size"})
_PACKAGE_URL = re.compile(r"https://hearwire\.com/downloads/(?:[A-Za-z0-9][A-Za-z0-9._-]{0,127}/){0,4}"
                          r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.zip")
_SHA256 = re.compile(r"[0-9a-f]{64}")


def package_url_ok(url):
    """True only for a .zip under https://hearwire.com/downloads/ with nothing else in the address."""
    if not isinstance(url, str) or not url.isascii() or len(url) > 512 or not _PACKAGE_URL.fullmatch(url):
        return False
    parts = urlsplit(url)
    try:
        port = parts.port
    except ValueError:
        return False
    return (parts.scheme == "https" and parts.hostname == "hearwire.com" and port is None
            and not parts.username and not parts.password and not parts.query and not parts.fragment
            and parts.path.startswith("/downloads/") and ".." not in parts.path.split("/"))


@dataclass(frozen=True)
class Artifact:
    """A verified-on-arrival Core package named by the feed."""
    url: str
    sha256: str
    size: int

    def as_dict(self):
        return {"url": self.url, "sha256": self.sha256, "size": self.size}


def artifact(entry):
    """An Artifact from {"url", "sha256", "size"}, or FeedError(INVALID)."""
    if not isinstance(entry, dict) or set(entry) != PACKAGE_FIELDS:
        raise FeedError(INVALID, "a package has exactly a url, a sha256 and a size")
    if not package_url_ok(entry["url"]):
        raise FeedError(INVALID, "a package must be a .zip under https://hearwire.com/downloads/")
    digest = entry["sha256"]
    if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
        raise FeedError(INVALID, "sha256 must be 64 lowercase hex digits")
    size = entry["size"]
    if type(size) is not int or not 1 <= size <= MAX_PACKAGE_BYTES:
        raise FeedError(INVALID, "size must be a positive integer within the package limit")
    return Artifact(entry["url"], digest, size)


@dataclass(frozen=True, order=True)
class Release:
    version: tuple
    build: int
    # The package travels with the release but is not part of its identity or order.
    artifact: Artifact = field(default=None, compare=False, repr=False)

    @property
    def text(self):
        return ".".join(map(str, self.version))

    @property
    def key(self):
        """A stable name for this exact build, for remembering a dismissal."""
        return f"{self.text}+{self.build}"

    def label(self):
        return f"{self.text} (build {self.build})"

    def as_dict(self):
        return {"version": self.text, "build": self.build}


def parse_version(text):
    if not isinstance(text, str) or not text.isascii() or len(text) > 32:
        raise FeedError(INVALID, "version must be MAJOR.MINOR.PATCH")
    parts = text.split(".")
    if len(parts) != 3 or any(not part.isdigit() or (len(part) > 1 and part[0] == "0") or len(part) > 9
                              for part in parts):
        raise FeedError(INVALID, "version must be MAJOR.MINOR.PATCH")
    return tuple(int(part) for part in parts)


def release(entry):
    """A Release from a feed or saved entry, or FeedError(INVALID)."""
    base = {"version", "build"}
    if not isinstance(entry, dict) or set(entry) not in (base, base | PACKAGE_FIELDS):
        raise FeedError(INVALID, "a release has exactly a version and a build, and optionally a package")
    build = entry["build"]
    if type(build) is not int or not 1 <= build <= MAX_BUILD:
        raise FeedError(INVALID, "build must be a positive integer")
    package = artifact({key: entry[key] for key in PACKAGE_FIELDS}) if PACKAGE_FIELDS <= set(entry) else None
    return Release(parse_version(entry["version"]), build, package)


def saved_release(entry):
    """A Release from local preferences, or None when they hold anything else."""
    try:
        return release(entry)
    except FeedError:
        return None


def installed(platform):
    return Release(parse_version(VERSION), BUILDS[platform])


def _no_duplicates(pairs):
    keys = [key for key, _value in pairs]
    if len(keys) != len(set(keys)):
        raise FeedError(INVALID, "duplicate key")
    return dict(pairs)


def _no_constant(name):
    raise FeedError(INVALID, f"{name} is not JSON")


def parse_feed(data):
    """{platform: Release} for every published platform, or FeedError."""
    try:
        document = json.loads(data.decode("utf-8"), object_pairs_hook=_no_duplicates,
                              parse_constant=_no_constant)
    except FeedError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise FeedError(INVALID, "the release list is not JSON") from exc
    if not isinstance(document, dict):
        raise FeedError(INVALID, "the release list is not an object")
    schema = document.get("schema")
    if type(schema) is int and schema > SCHEMA:
        raise FeedError(UNSUPPORTED, f"release list schema {schema}")
    if schema != SCHEMA or type(schema) is not int or set(document) != {"schema", "releases"}:
        raise FeedError(INVALID, "the release list does not follow schema 1")
    releases = document["releases"]
    if not isinstance(releases, dict) or not set(releases) <= set(PLATFORMS):
        raise FeedError(INVALID, "unknown platform in the release list")
    return {platform: release(entry) for platform, entry in releases.items()}


def _origin(url):
    parts = urlsplit(url)
    try:
        port = parts.port
    except ValueError:
        return None
    if parts.scheme.lower() != "https" or not parts.hostname or parts.username or parts.password:
        return None
    return parts.hostname.lower(), port or 443


class _SameOrigin(HTTPRedirectHandler):
    max_redirections = MAX_REDIRECTS

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        origin = _origin(newurl)
        if origin is None or origin != _origin(req.full_url):
            raise FeedError(REFUSED, "the release list redirected to another site")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url=FEED_URL, *, timeout=TIMEOUT_S, max_bytes=MAX_BYTES, opener=None):
    """The feed's bytes, or FeedError. One anonymous GET; no cookies, credentials or identifiers."""
    if _origin(url) is None:
        raise FeedError(REFUSED, "the release list must use HTTPS")
    opener = opener or build_opener(_SameOrigin(), HTTPSHandler(context=ssl.create_default_context()))
    # A fixed, generic client name: nothing that identifies this machine, its owner or its pairing.
    request = Request(url, headers={"User-Agent": "Hearwire-update-check", "Accept": "application/json",
                                    "Cache-Control": "no-cache"})
    deadline = time.monotonic() + timeout
    try:
        with opener.open(request, timeout=timeout) as response:
            if response.status != 200 or _origin(response.geturl()) != _origin(url):
                raise FeedError(REFUSED, f"unexpected response {response.status}")
            length = response.headers.get("Content-Length")
            if length is not None and (not length.strip().isdigit() or int(length) > max_bytes):
                raise FeedError(INVALID, "the release list is too large")
            body = b""
            while len(body) <= max_bytes:
                if time.monotonic() > deadline:
                    raise FeedError(OFFLINE, "the release list took too long")
                chunk = response.read(min(8192, max_bytes + 1 - len(body)))
                if not chunk:
                    return body
                body += chunk
            raise FeedError(INVALID, "the release list is too large")
    except FeedError:
        raise
    except HTTPError as exc:
        exc.close()
        raise FeedError(NO_FEED if exc.code in (404, 410) else REFUSED, f"HTTP {exc.code}") from None
    except (URLError, OSError, ValueError) as exc:
        # Includes timeouts, DNS failures, refused connections and certificate failures.
        raise FeedError(OFFLINE, type(exc).__name__) from None


@dataclass(frozen=True)
class Check:
    state: str
    platform: str
    installed: Release
    latest: Release = None
    detail: str = ""

    @property
    def page(self):
        return download_page(self.platform)

    @property
    def artifact(self):
        """The verified package of a newer release, or None (then only the download page helps)."""
        return self.latest.artifact if self.state == NEWER and self.latest is not None else None


def compare(current, offered):
    return NEWER if offered > current else OLDER if offered < current else CURRENT


def check(platform, *, fetch=None):
    """Check once. Never raises for network or feed problems; the state says what happened."""
    mine = installed(platform)
    read = fetch if fetch is not None else sys.modules[__name__].fetch
    try:
        published = parse_feed(read())
    except FeedError as exc:
        return Check(exc.state, platform, mine, detail=str(exc))
    latest = published.get(platform)
    if latest is None:
        return Check(UNPUBLISHED, platform, mine)
    return Check(compare(mine, latest), platform, mine, latest)


def download_page(platform):
    if platform not in PLATFORMS:
        raise ValueError("unknown platform")
    if platform in ("windows", "linux"):
        return "https://hearwire.com/#apps"
    return f"https://hearwire.com/downloads/{platform}/"


def current_platform():
    return {"win32": "windows", "linux": "linux", "darwin": "macos"}.get(sys.platform)


def summary(result):
    """One plain sentence for a finished check."""
    name = PLATFORM_NAMES[result.platform]
    if result.state == NEWER:
        return f"Hearwire {result.latest.label()} is available for {name}."
    if result.state == CURRENT:
        return "Hearwire is up to date."
    if result.state == OLDER:
        return f"This build is newer than the published release, {result.latest.label()}."
    if result.state == UNPUBLISHED:
        return f"No {name} release is published yet."
    if result.state == NO_FEED:
        return "No releases are published yet."
    if result.state == UNSUPPORTED:
        return "The release list uses a newer format. Visit the download page to update."
    if result.state == OFFLINE:
        return "Couldn’t reach hearwire.com. Check your connection and try again."
    return "The release list couldn’t be read. Try again later."


def cli_check(*, fetch=None, platform=None, out=print):
    """`hearwire update --check`: report only. No Git, no files written, nothing downloaded."""
    platform = platform or current_platform()
    if platform == "macos":
        raise ValueError("on a Mac, the Hearwire menu-bar app reports its own updates")
    if platform not in BUILDS:
        raise ValueError("Hearwire publishes no release for this system")
    result = check(platform, fetch=fetch)
    out(f"Installed: Hearwire {result.installed.label()} for {PLATFORM_NAMES[platform]}")
    if result.latest is not None:
        out(f"Published: Hearwire {result.latest.label()}")
    out(summary(result))
    if result.state in (NEWER, UNSUPPORTED):
        out(f"Download page: {result.page}")
    return 0 if result.state in READ_STATES else 1


# Verified in-app Core update ------------------------------------------------------------------------

ROOT = Path(__file__).resolve().parents[1]
UPDATE_DIR = ".hearwire-update"
DOWNLOAD_READ_TIMEOUT_S = 30.0
DOWNLOAD_DEADLINE_S = 15 * 60
MAX_ENTRIES = 10_000
MAX_UNPACKED_BYTES = 200 * 1024 * 1024
KEEP_BACKUPS = 3
LOCK_STALE_S = 15 * 60
STAGES = ("downloading", "verifying", "installing", "restarting")

# Only code is replaced: these folders and the root launchers. Everything else in the package (and
# every local file) is left exactly as it is.
CODE_DIRS = ("core", "hook", "desktop", "agent_adapters", "locales")
CODE_FILES = ("pyproject.toml",)
# Never written, wherever they appear inside a package.
PROTECTED_PARTS = frozenset({".venv", "venv", "models", "voices", "spool", "inbox", "cues", "__pycache__",
                             ".git", UPDATE_DIR, "audition", "node_modules"})
PROTECTED_FILES = frozenset({"config.local.json", "sound-mix.json", "glossary.local.json", "tray.json"})
_WINDOWS_DEVICES = frozenset({"con", "prn", "aux", "nul", "conin$", "conout$",
                              *(f"com{n}" for n in range(1, 10)), *(f"lpt{n}" for n in range(1, 10))})


class InstallError(Exception):
    """The update was not installed. `stage` says where it stopped; `rolled_back` that files were restored."""

    def __init__(self, stage, detail, *, rolled_back=False):
        super().__init__(detail)
        self.stage, self.rolled_back = stage, rolled_back


@dataclass(frozen=True)
class Installed:
    release: Release
    backup: Path
    replaced: int
    created: int


def download_artifact(url, size, *, on_progress=None, opener=None, timeout=DOWNLOAD_READ_TIMEOUT_S,
                      deadline_s=DOWNLOAD_DEADLINE_S):
    """Exactly `size` bytes from a hearwire.com package address, or InstallError. Anonymous GET."""
    if not package_url_ok(url):
        raise InstallError("downloading", "the update address is not a hearwire.com download")
    if type(size) is not int or not 1 <= size <= MAX_PACKAGE_BYTES:
        raise InstallError("downloading", "the update size is not allowed")
    opener = opener or build_opener(_SameOrigin(), HTTPSHandler(context=ssl.create_default_context()))
    request = Request(url, headers={"User-Agent": "Hearwire-update", "Accept": "application/zip",
                                    "Cache-Control": "no-cache"})
    deadline = time.monotonic() + deadline_s
    try:
        with opener.open(request, timeout=timeout) as response:
            if response.status != 200 or _origin(response.geturl()) != ("hearwire.com", 443):
                raise InstallError("downloading", f"unexpected response {response.status}")
            length = response.headers.get("Content-Length")
            if length is not None and (not length.strip().isdigit() or int(length) != size):
                raise InstallError("downloading", "the update is not the published size")
            body = bytearray()
            while len(body) <= size:
                if time.monotonic() > deadline:
                    raise InstallError("downloading", "the download took too long")
                chunk = response.read(min(64 * 1024, size + 1 - len(body)))
                if not chunk:
                    break
                body += chunk
                if on_progress is not None:
                    on_progress(min(len(body) / size, 1.0))
            return bytes(body)
    except InstallError:
        raise
    except FeedError as exc:  # a redirect away from hearwire.com
        raise InstallError("downloading", str(exc)) from None
    except HTTPError as exc:
        exc.close()
        raise InstallError("downloading", f"HTTP {exc.code}") from None
    except (URLError, OSError, ValueError) as exc:
        raise InstallError("downloading", f"couldn’t reach hearwire.com ({type(exc).__name__})") from None


def verify_download(data, package):
    """Exact byte length and SHA-256, before anything is written."""
    if len(data) != package.size:
        raise InstallError("verifying", f"the download is {len(data)} bytes, not {package.size}")
    if not hmac.compare_digest(hashlib.sha256(data).hexdigest(), package.sha256):
        raise InstallError("verifying", "the download does not match its published SHA-256")


def _bad_name(name):
    if not name or "\x00" in name or "\\" in name or ":" in name or name.startswith("/"):
        return True
    parts = name.rstrip("/").split("/")
    for part in parts:
        if part in ("", ".", "..") or part != part.rstrip(". ") or any(ord(ch) < 32 for ch in part):
            return True
        if part.split(".")[0].lower() in _WINDOWS_DEVICES:
            return True
    return False


def _installable(parts):
    if any(part in PROTECTED_PARTS or part.endswith(".egg-info") for part in parts):
        return False
    if parts[-1] in PROTECTED_FILES or parts[-1].endswith((".pyc", ".pyo")):
        return False
    if len(parts) == 1:
        return parts[0] in CODE_FILES or parts[0].endswith(".py")
    return parts[0] in CODE_DIRS


def inspect_package(data):
    """(zipfile, [(ZipInfo, relative path)]) for the code entries to install, or InstallError.

    Every entry is checked, installed or not: no traversal, absolute or drive paths, links, devices,
    encryption, duplicates (ignoring case) or oversize content."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
        infos = archive.infolist()
    except (zipfile.BadZipFile, zipfile.LargeZipFile, ValueError, OSError) as exc:
        raise InstallError("verifying", "the update is not a readable ZIP") from exc
    if not infos or len(infos) > MAX_ENTRIES:
        raise InstallError("verifying", "the update has an unexpected number of files")
    seen, total, names = set(), 0, []
    for info in infos:
        name = info.orig_filename
        if _bad_name(name) or _bad_name(info.filename):
            raise InstallError("verifying", f"unsafe path in the update: {name!r}")
        mode = info.external_attr >> 16
        kind = stat.S_IFMT(mode)
        if stat.S_ISLNK(mode) or (kind and kind not in (stat.S_IFREG, stat.S_IFDIR)):
            raise InstallError("verifying", f"link or special file in the update: {name!r}")
        if info.flag_bits & 0x1:
            raise InstallError("verifying", "the update contains encrypted files")
        folded = name.rstrip("/").casefold()
        if folded in seen:
            raise InstallError("verifying", f"duplicate path in the update: {name!r}")
        seen.add(folded)
        total += info.file_size
        if info.file_size < 0 or total > MAX_UNPACKED_BYTES:
            raise InstallError("verifying", "the update unpacks too large")
        names.append(name)
    # The site packages Core under one top folder ("hearwire/"); accept it with or without that folder.
    firsts = {name.split("/", 1)[0] for name in names}
    prefix = ""
    if (len(firsts) == 1 and all("/" in name for name in names)
            and next(iter(firsts)) not in CODE_DIRS):
        prefix = next(iter(firsts)) + "/"
    members = []
    for info, name in zip(infos, names):
        if info.is_dir():
            continue
        relative = name[len(prefix):]
        parts = tuple(relative.split("/"))
        if _installable(parts):
            members.append((info, "/".join(parts)))
    if not any(relative == "core/app_updates.py" for _info, relative in members):
        raise InstallError("verifying", "the update is not a Hearwire Core package")
    return archive, members


def _package_release(source, platform):
    """The (version, build) a package's core/app_updates.py declares, without running it."""
    try:
        tree = ast.parse(source, "core/app_updates.py")
        values = {}
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id in ("VERSION", "BUILDS"):
                        values[target.id] = ast.literal_eval(node.value)
        return Release(parse_version(values["VERSION"]), int(values["BUILDS"][platform]))
    except (SyntaxError, ValueError, KeyError, TypeError, FeedError) as exc:
        raise InstallError("verifying", "the update does not say which build it is") from exc


def install_blocker(root=None):
    """Why this folder cannot update itself in place, or None."""
    root = Path(root or ROOT)
    if (root / ".git").exists():
        return "this copy of Hearwire is a Git checkout; update it with `hearwire update`"
    if not (root / "core" / "app_updates.py").is_file():
        return "this folder is not a Hearwire install"
    return None


def _linked(path):
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def _safe_target(root, relative):
    target = root.joinpath(*relative.split("/"))
    probe = root
    for part in relative.split("/"):
        probe = probe / part
        if _linked(probe):
            raise InstallError("installing", f"{relative} goes through a link; nothing was changed")
    if target.exists() and not target.is_file():
        raise InstallError("installing", f"{relative} is not a plain file here; nothing was changed")
    return target


def _swap_file(source, target):
    os.replace(source, target)


def _take_lock(folder, clock):
    lock = folder / "install.lock"
    for _attempt in range(2):
        try:
            handle = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            try:
                stale = clock() - lock.stat().st_mtime > LOCK_STALE_S
            except OSError:
                stale = True
            if not stale:
                raise InstallError("installing", "another update is already running") from None
            lock.unlink(missing_ok=True)
            continue
        os.write(handle, str(os.getpid()).encode())
        os.close(handle)
        return lock
    raise InstallError("installing", "another update is already running")


def _prune_backups(folder):
    backups = sorted((path for path in folder.glob("backup-*") if path.is_dir()), key=lambda p: p.name)
    for old in backups[:-KEEP_BACKUPS]:
        shutil.rmtree(old, ignore_errors=True)


def _rollback(root, backup, replaced, created, made_dirs):
    problems = []
    for relative in reversed(replaced):
        target = root.joinpath(*relative.split("/"))
        temporary = target.with_name(target.name + ".hearwire-rollback")
        try:
            shutil.copy2(backup.joinpath(*relative.split("/")), temporary)
            os.replace(temporary, target)
        except OSError as exc:
            problems.append(f"{relative}: {exc}")
    for relative in reversed(created):
        try:
            root.joinpath(*relative.split("/")).unlink(missing_ok=True)
        except OSError as exc:
            problems.append(f"{relative}: {exc}")
    for folder in reversed(made_dirs):
        try:
            folder.rmdir()
        except OSError:
            pass
    return problems


def install_package(archive, members, root, *, release=None, on_progress=None, clock=time.time):
    """Stage, back up, swap and (on any failure) roll back. Returns Installed or raises InstallError."""
    root = Path(root).resolve()
    folder = root / UPDATE_DIR
    if _linked(folder):
        raise InstallError("installing", f"{UPDATE_DIR} is a link; nothing was changed")
    folder.mkdir(exist_ok=True)
    lock = _take_lock(folder, clock)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(clock())) + f"-{os.getpid()}"
    staging, backup = folder / f"staging-{stamp}", folder / f"backup-{stamp}"
    replaced, created, made_dirs = [], [], []
    try:
        # 1. Stage every file beside the install (same disk, so each swap is one atomic rename).
        staging.mkdir()
        for info, relative in members:
            path = staging.joinpath(*relative.split("/"))
            path.parent.mkdir(parents=True, exist_ok=True)
            written = 0
            with archive.open(info) as source, open(path, "wb") as out:
                while chunk := source.read(64 * 1024):
                    written += len(chunk)
                    if written > info.file_size:
                        raise InstallError("installing", f"{relative} unpacks larger than declared")
                    out.write(chunk)
            if written != info.file_size:
                raise InstallError("installing", f"{relative} is incomplete")
            if relative.endswith(".py"):
                try:
                    compile(path.read_bytes(), relative, "exec", dont_inherit=True)
                except (SyntaxError, ValueError) as exc:
                    raise InstallError("installing", f"{relative} is not valid Python") from exc
        # 2. Check every destination, then back up each file that will be replaced.
        targets = [(relative, _safe_target(root, relative)) for _info, relative in members]
        backup.mkdir()
        manifest = {"release": release.as_dict() if release is not None else None,
                    "replaced": [], "created": []}
        for relative, target in targets:
            if target.exists():
                kept = backup.joinpath(*relative.split("/"))
                kept.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, kept)
                manifest["replaced"].append(relative)
            else:
                manifest["created"].append(relative)
        (backup / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
        # 3. Swap. Any failure restores every file already swapped.
        try:
            for index, (relative, target) in enumerate(targets, 1):
                missing = []
                parent = target.parent
                while not parent.exists():
                    missing.append(parent)
                    parent = parent.parent
                for directory in reversed(missing):
                    directory.mkdir()
                    made_dirs.append(directory)
                existed = target.exists()
                _swap_file(staging.joinpath(*relative.split("/")), target)
                (replaced if existed else created).append(relative)
                if on_progress is not None:
                    on_progress(index / len(targets))
        except BaseException as exc:
            problems = _rollback(root, backup, replaced, created, made_dirs)
            if problems:
                raise InstallError("installing", "the update failed and some files could not be restored "
                                   f"from {backup}: " + "; ".join(problems)) from exc
            raise InstallError("installing", f"the update failed and was rolled back ({exc})",
                               rolled_back=True) from exc
    except InstallError:
        raise
    except OSError as exc:
        raise InstallError("installing", f"the update could not be staged ({exc}); nothing was changed") from exc
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        lock.unlink(missing_ok=True)
    _prune_backups(folder)
    return Installed(release, backup, len(replaced), len(created))


def download_and_install(result, *, root=None, on_progress=None, fetch_bytes=None, clock=time.time):
    """Download, verify and install the Core package of a NEWER check result; InstallError otherwise.

    on_progress(stage, fraction) is called with "downloading", "verifying" and "installing" (fraction
    0..1 or None). The caller reports "restarting" itself once it relaunches. fetch_bytes(url, size,
    progress) stands in for the download in tests."""
    def report(stage, fraction=None):
        if on_progress is not None:
            try:
                on_progress(stage, fraction)
            except Exception:
                pass  # A display problem never stops or corrupts an install.

    package = getattr(result, "artifact", None)
    if getattr(result, "state", None) != NEWER or package is None:
        raise InstallError("downloading", "no verified update package is published for this build")
    if result.platform not in BUILDS:
        raise InstallError("downloading", "this system has no in-app update")
    root = Path(root or ROOT).resolve()
    blocker = install_blocker(root)
    if blocker:
        raise InstallError("downloading", blocker)
    report("downloading", 0.0)
    fetch_bytes = fetch_bytes or (lambda url, size, progress: download_artifact(url, size, on_progress=progress))
    data = fetch_bytes(package.url, package.size, lambda fraction: report("downloading", fraction))
    report("verifying", None)
    verify_download(data, package)
    archive, members = inspect_package(data)
    source = next(archive.read(info) for info, relative in members if relative == "core/app_updates.py")
    offered = _package_release(source, result.platform)
    if offered != result.latest:
        raise InstallError("verifying", f"the package is build {offered.label()}, not {result.latest.label()}")
    report("installing", 0.0)
    with archive:
        return install_package(archive, members, root, release=result.latest,
                               on_progress=lambda fraction: report("installing", fraction), clock=clock)
