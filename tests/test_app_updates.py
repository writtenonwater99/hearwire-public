"""Release feed contract v1 and `hearwire update --check`, entirely offline.

Every fetch here is a stand-in: no test opens a socket, resolves a name or runs Git.
"""
import argparse
from email.message import Message
import io
import json
from pathlib import Path
import socket
import tomllib
from urllib.error import HTTPError, URLError
from urllib.request import Request

import pytest

import agent_cli
import app_updates as feed
import hearwire_update

FEED = {"schema": 1, "releases": {"windows": {"version": "0.2.0", "build": 7},
                                  "linux": {"version": "0.1.0", "build": 1},
                                  "macos": {"version": "0.1.0", "build": 1},
                                  "ios": {"version": "0.1.0", "build": 16}}}


def encoded(document):
    return json.dumps(document).encode()


def with_windows(version, build):
    return encoded({"schema": 1, "releases": {"windows": {"version": version, "build": build}}})


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("a test tried to open a network connection")

    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


# Contract --------------------------------------------------------------------------------------

def test_contract_constants_are_fixed_https_addresses():
    assert feed.FEED_URL == "https://hearwire.com/releases/v1.json"
    assert {platform: feed.download_page(platform) for platform in feed.PLATFORMS} == {
        "windows": "https://hearwire.com/#apps", "linux": "https://hearwire.com/#apps",
        "macos": "https://hearwire.com/downloads/macos/", "ios": "https://hearwire.com/downloads/ios/"}
    with pytest.raises(ValueError):
        feed.download_page("../../elsewhere")


def test_installed_release_matches_the_package_and_sets_the_windows_baseline():
    project = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert feed.VERSION == project["version"] == "0.1.0"
    # Windows 0.1.0 shipped unnumbered (build 1); this notice-capable build must compare above it.
    assert feed.installed("windows") == feed.Release((0, 1, 0), 13)
    assert feed.installed("windows") > feed.Release((0, 1, 0), 1)
    assert all(build >= 1 for build in feed.BUILDS.values()) and set(feed.BUILDS) == {"windows", "linux"}


def test_a_full_feed_parses_every_platform():
    published = feed.parse_feed(encoded(FEED))
    assert published["windows"] == feed.Release((0, 2, 0), 7)
    assert published["ios"].label() == "0.1.0 (build 16)"
    assert published["windows"].key == "0.2.0+7"
    assert feed.parse_feed(encoded({"schema": 1, "releases": {}})) == {}


@pytest.mark.parametrize("document", [
    [],
    {"schema": 1},
    {"releases": {}},
    {"schema": "1", "releases": {}},
    {"schema": True, "releases": {}},
    {"schema": 1.0, "releases": {}},
    {"schema": 1, "releases": []},
    {"schema": 1, "releases": {}, "notes": "extra field"},
    {"schema": 1, "releases": {"android": {"version": "1.0.0", "build": 1}}},
    {"schema": 1, "releases": {"windows": {"version": "1.0.0"}}},
    {"schema": 1, "releases": {"windows": {"build": 3}}},
    {"schema": 1, "releases": {"windows": "1.0.0"}},
    # The feed can never name a file, a command or a destination.
    {"schema": 1, "releases": {"windows": {"version": "1.0.0", "build": 3, "url": "https://evil.example/x.exe"}}},
    {"schema": 1, "releases": {"windows": {"version": "1.0.0", "build": 3, "command": "calc.exe"}}},
    {"schema": 1, "releases": {"windows": {"version": "1.0.0", "build": 3, "download": "\\\\host\\share"}}},
    {"schema": 1, "releases": {"windows": {"version": "1.0.0", "build": True}}},
    {"schema": 1, "releases": {"windows": {"version": "1.0.0", "build": 0}}},
    {"schema": 1, "releases": {"windows": {"version": "1.0.0", "build": -4}}},
    {"schema": 1, "releases": {"windows": {"version": "1.0.0", "build": 2.0}}},
    {"schema": 1, "releases": {"windows": {"version": "1.0.0", "build": "3"}}},
    {"schema": 1, "releases": {"windows": {"version": "1.0.0", "build": 2 ** 31}}},
    {"schema": 1, "releases": {"windows": {"version": "1.0", "build": 3}}},
    {"schema": 1, "releases": {"windows": {"version": "1.0.0.0", "build": 3}}},
    {"schema": 1, "releases": {"windows": {"version": "v1.0.0", "build": 3}}},
    {"schema": 1, "releases": {"windows": {"version": "1.0.0-beta", "build": 3}}},
    {"schema": 1, "releases": {"windows": {"version": "01.0.0", "build": 3}}},
    {"schema": 1, "releases": {"windows": {"version": "1.٢.0", "build": 3}}},
    {"schema": 1, "releases": {"windows": {"version": 1, "build": 3}}},
])
def test_anything_outside_contract_v1_is_unreadable(document):
    with pytest.raises(feed.FeedError) as caught:
        feed.parse_feed(encoded(document))
    assert caught.value.state == feed.INVALID


@pytest.mark.parametrize("data", [
    b"", b"not json", b"\xff\xfe{}", b'{"schema": NaN, "releases": {}}',
    b'{"schema": 1, "schema": 1, "releases": {}}',
    b'{"schema": 1, "releases": {"windows": {"version": "1.0.0", "build": 2, "build": 9}}}',
    b"[" * 100000,
])
def test_malformed_bytes_are_unreadable(data):
    with pytest.raises(feed.FeedError) as caught:
        feed.parse_feed(data)
    assert caught.value.state == feed.INVALID


def test_a_newer_schema_is_reported_as_unsupported_not_broken():
    with pytest.raises(feed.FeedError) as caught:
        feed.parse_feed(encoded({"schema": 2, "releases": {"windows": {"anything": "new"}}}))
    assert caught.value.state == feed.UNSUPPORTED


@pytest.mark.parametrize("offered,expected", [
    (("0.1.0", 13), feed.CURRENT),
    (("0.1.0", 14), feed.NEWER),      # same version, later build
    (("0.1.0", 12), feed.OLDER),      # the previous Windows build
    (("0.1.0", 1), feed.OLDER),       # the unnumbered 0.1.0 that shipped before this build
    (("0.1.1", 1), feed.NEWER),       # a later version wins with any build
    (("0.10.0", 1), feed.NEWER),      # numeric, not text, comparison
    (("0.0.9", 99), feed.OLDER),
    (("1.0.0", 1), feed.NEWER),
])
def test_releases_compare_by_numeric_version_then_build(offered, expected):
    result = feed.check("windows", fetch=lambda: with_windows(*offered))
    assert result.state == expected
    assert result.latest == feed.Release(feed.parse_version(offered[0]), offered[1])
    assert result.page == "https://hearwire.com/#apps"


def test_a_missing_platform_is_unpublished():
    result = feed.check("windows", fetch=lambda: encoded({"schema": 1, "releases": {"ios": {"version": "9.0.0",
                                                                                            "build": 1}}}))
    assert (result.state, result.latest) == (feed.UNPUBLISHED, None)


@pytest.mark.parametrize("state", [feed.OFFLINE, feed.NO_FEED, feed.REFUSED, feed.INVALID, feed.UNSUPPORTED])
def test_check_never_raises_for_feed_failures(state):
    def failing():
        raise feed.FeedError(state)

    result = feed.check("windows", fetch=failing)
    assert result.state == state and result.latest is None
    assert feed.summary(result)


# Fetch -----------------------------------------------------------------------------------------

class Response(io.BytesIO):
    def __init__(self, body, *, status=200, url=feed.FEED_URL, length="auto"):
        super().__init__(body)
        self.status, self.url = status, url
        self.headers = Message()
        if length == "auto":
            self.headers["Content-Length"] = str(len(body))
        elif length is not None:
            self.headers["Content-Length"] = length

    def geturl(self):
        return self.url


class Opener:
    def __init__(self, outcome):
        self.outcome, self.requests = outcome, []

    def open(self, request, timeout=None):
        self.requests.append((request, timeout))
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def test_fetch_sends_one_anonymous_bounded_get():
    opener = Opener(Response(encoded(FEED)))
    assert feed.fetch(opener=opener) == encoded(FEED)
    [(request, timeout)] = opener.requests
    assert request.full_url == "https://hearwire.com/releases/v1.json"
    assert request.get_method() == "GET" and request.data is None
    assert timeout == feed.TIMEOUT_S <= 15
    headers = {name.lower(): value for name, value in request.header_items()}
    # Nothing that identifies the machine, its owner or its pairing.
    assert headers == {"user-agent": "Hearwire-update-check", "accept": "application/json",
                       "cache-control": "no-cache"}


def test_the_default_opener_follows_only_same_origin_redirects(monkeypatch):
    handlers = []

    def build(*given):
        handlers.extend(given)
        return Opener(Response(encoded(FEED)))

    monkeypatch.setattr(feed, "build_opener", build)
    feed.fetch()
    assert any(isinstance(handler, feed._SameOrigin) for handler in handlers)
    redirect = feed._SameOrigin()
    original = Request(feed.FEED_URL)
    moved = redirect.redirect_request(original, None, 302, "Found", {}, "https://hearwire.com/releases/v1-cdn.json")
    assert moved.full_url == "https://hearwire.com/releases/v1-cdn.json"
    assert redirect.max_redirections <= 3
    for elsewhere in ("https://evil.example/releases/v1.json", "http://hearwire.com/releases/v1.json",
                      "https://hearwire.com.evil.example/v1.json", "https://hearwire.com:8443/v1.json",
                      "https://user:pass@hearwire.com/v1.json", "file:///C:/Windows/notepad.exe"):
        with pytest.raises(feed.FeedError) as caught:
            redirect.redirect_request(original, None, 302, "Found", {}, elsewhere)
        assert caught.value.state == feed.REFUSED


@pytest.mark.parametrize("response,state", [
    (Response(b"x" * (feed.MAX_BYTES + 1)), feed.INVALID),
    (Response(b"x" * (feed.MAX_BYTES + 1), length=None), feed.INVALID),
    (Response(b"{}", length=str(10 ** 9)), feed.INVALID),
    (Response(b"{}", length="12, 13"), feed.INVALID),
    (Response(b"{}", status=203), feed.REFUSED),
    (Response(b"{}", url="https://evil.example/v1.json"), feed.REFUSED),
])
def test_fetch_rejects_oversized_or_foreign_responses(response, state):
    with pytest.raises(feed.FeedError) as caught:
        feed.fetch(opener=Opener(response))
    assert caught.value.state == state


@pytest.mark.parametrize("error,state", [
    (HTTPError(feed.FEED_URL, 404, "Not Found", Message(), io.BytesIO()), feed.NO_FEED),
    (HTTPError(feed.FEED_URL, 410, "Gone", Message(), io.BytesIO()), feed.NO_FEED),
    (HTTPError(feed.FEED_URL, 401, "Password required", Message(), io.BytesIO()), feed.REFUSED),
    (HTTPError(feed.FEED_URL, 503, "Unavailable", Message(), io.BytesIO()), feed.REFUSED),
    (URLError(socket.gaierror(11001, "getaddrinfo failed")), feed.OFFLINE),
    (TimeoutError("timed out"), feed.OFFLINE),
    (ConnectionResetError(), feed.OFFLINE),
])
def test_fetch_failures_become_states(error, state):
    with pytest.raises(feed.FeedError) as caught:
        feed.fetch(opener=Opener(error))
    assert caught.value.state == state


def test_a_slow_drip_response_stops_at_the_deadline(monkeypatch):
    clock = iter([0.0, 0.0, 99.0, 99.0])
    monkeypatch.setattr(feed.time, "monotonic", lambda: next(clock))
    with pytest.raises(feed.FeedError) as caught:
        feed.fetch(opener=Opener(Response(b"{" + b" " * 20000, length=None)))
    assert caught.value.state == feed.OFFLINE


def test_fetch_refuses_a_non_https_address():
    with pytest.raises(feed.FeedError) as caught:
        feed.fetch("http://hearwire.com/releases/v1.json", opener=Opener(Response(b"{}")))
    assert caught.value.state == feed.REFUSED


# hearwire update --check -----------------------------------------------------------------------

def parse(*argv):
    parser = argparse.ArgumentParser()
    agent_cli.arguments(parser.add_subparsers(dest="cmd"))
    return parser.parse_args(list(argv))


@pytest.fixture
def no_git(monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("update --check must never run Git or update the checkout")

    monkeypatch.setattr(hearwire_update, "update", forbidden)
    monkeypatch.setattr(hearwire_update, "_git", forbidden)
    monkeypatch.setattr(hearwire_update.subprocess, "run", forbidden)


@pytest.mark.parametrize("data,code,expected", [
    (with_windows("0.3.1", 1), 0, ["Installed: Hearwire 0.1.0 (build 13) for Windows",
                                   "Published: Hearwire 0.3.1 (build 1)",
                                   "Hearwire 0.3.1 (build 1) is available for Windows.",
                                   "Download page: https://hearwire.com/#apps"]),
    (with_windows("0.1.0", 13), 0, ["Installed: Hearwire 0.1.0 (build 13) for Windows",
                                    "Published: Hearwire 0.1.0 (build 13)", "Hearwire is up to date."]),
    (with_windows("0.1.0", 1), 0, ["Installed: Hearwire 0.1.0 (build 13) for Windows",
                                   "Published: Hearwire 0.1.0 (build 1)",
                                   "This build is newer than the published release, 0.1.0 (build 1)."]),
    (encoded({"schema": 1, "releases": {}}), 0, ["Installed: Hearwire 0.1.0 (build 13) for Windows",
                                                 "No Windows release is published yet."]),
    (feed.FeedError(feed.NO_FEED), 1, ["Installed: Hearwire 0.1.0 (build 13) for Windows",
                                       "No releases are published yet."]),
    (feed.FeedError(feed.OFFLINE), 1, ["Installed: Hearwire 0.1.0 (build 13) for Windows",
                                       "Couldn’t reach hearwire.com. Check your connection and try again."]),
])
def test_update_check_reports_without_touching_git(monkeypatch, tmp_path, no_git, data, code, expected):
    def fake_fetch():
        if isinstance(data, Exception):
            raise data
        return data

    monkeypatch.setattr(feed, "fetch", fake_fetch)
    monkeypatch.setattr(feed, "current_platform", lambda: "windows")
    before = sorted(path.name for path in tmp_path.iterdir())
    lines = []
    assert feed.cli_check(fetch=fake_fetch, platform="windows", out=lines.append) == code
    assert lines == expected
    # The real command line reaches the same report and returns the same code.
    assert agent_cli.cli(parse("update", "--check"), tmp_path, None) == code
    assert sorted(path.name for path in tmp_path.iterdir()) == before


def test_update_without_check_keeps_the_explicit_git_update(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(hearwire_update, "update",
                        lambda root, settings, remote_hub=False: calls.append((root, settings, remote_hub)) or 0)
    monkeypatch.setattr(feed, "fetch", lambda: pytest.fail("a plain update must not read the release list"))
    routing = argparse.Namespace(settings={"bgfx": True}, host="hub")
    assert parse("update").check is False
    assert agent_cli.cli(parse("update"), tmp_path, routing) == 0
    assert calls == [(tmp_path, {"bgfx": True}, "hub")]


def test_update_check_on_a_system_without_a_channel_is_an_error():
    with pytest.raises(ValueError, match="no release for this system"):
        feed.cli_check(fetch=lambda: pytest.fail("no fetch"), platform="ios")
    # The feed's macos entry is the menu-bar app (1.0.0 build 6 at launch), not a Python checkout.
    with pytest.raises(ValueError, match="menu-bar app reports its own updates"):
        feed.cli_check(fetch=lambda: pytest.fail("no fetch"), platform="macos")


def test_the_launch_feed_shows_this_private_candidate_no_update(no_git):
    launch = encoded({"schema": 1, "releases": {"windows": {"version": "0.1.0", "build": 1},
                                                "linux": {"version": "0.1.0", "build": 1},
                                                "macos": {"version": "1.0.0", "build": 6},
                                                "ios": {"version": "1.0.0", "build": 17}}})
    assert feed.check("windows", fetch=lambda: launch).state == feed.OLDER
    assert feed.check("linux", fetch=lambda: launch).state == feed.CURRENT
    lines = []
    assert feed.cli_check(fetch=lambda: launch, platform="windows", out=lines.append) == 0
    assert lines[-1] == "This build is newer than the published release, 0.1.0 (build 1)."
