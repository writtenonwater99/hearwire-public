"""Read-only awareness of published Hearwire releases (feed contract v1).

The feed is one small JSON document at a constant HTTPS address:

    {"schema": 1,
     "releases": {"windows": {"version": "0.1.0", "build": 1},
                  "linux":   {"version": "0.1.0", "build": 1},
                  "macos":   {"version": "0.1.0", "build": 1},
                  "ios":     {"version": "0.1.0", "build": 1}}}

A platform that is missing from "releases" has no published release yet. Version 1 of the contract is
closed: any other key at any level, a version that is not three plain numbers or a build that is not a
positive integer makes the whole document unreadable. In particular the feed can never name a file, a
command or an address: the only page Hearwire opens is the fixed download page for its own platform.

Releases compare by their numeric (major, minor, patch) triple, then by the integer build.

Checking sends one anonymous GET with no cookies, credentials, pairing secrets or device details. It
follows at most a few redirects, and only within the feed's own origin. It reads at most MAX_BYTES and
gives up after TIMEOUT_S. Nothing here downloads, installs, restarts or changes a checkout.
"""
from dataclasses import dataclass
import json
import ssl
import sys
import time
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
# builds were numbered and counts as build 1; the current Windows release is build 14.
# The feed's macos and ios entries are the menu-bar and iPhone apps, which report their own builds;
# a Python checkout on a Mac has no channel of its own, so it never compares itself with the app.
VERSION = "0.1.0"
BUILDS = {"windows": 14, "linux": 1}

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


@dataclass(frozen=True, order=True)
class Release:
    version: tuple
    build: int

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
    if not isinstance(entry, dict) or set(entry) != {"version", "build"}:
        raise FeedError(INVALID, "a release has exactly a version and a build")
    build = entry["build"]
    if type(build) is not int or not 1 <= build <= MAX_BUILD:
        raise FeedError(INVALID, "build must be a positive integer")
    return Release(parse_version(entry["version"]), build)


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
