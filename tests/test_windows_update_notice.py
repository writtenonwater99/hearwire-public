"""The tray's optional update notice, offline, in disposable tray profiles.

The first half drives UpdateNotice with a stand-in App (no Tk). The second half drives the real App,
Tray, home footer and Settings page on Tk, on a private desktop only (as test_windows_button_sweep).
Every release list is a stand-in: nothing reaches hearwire.com, opens a browser, plays a sound,
downloads, installs or restarts anything.
"""
import json
import os
import socket

import pytest

import app_updates as feed
from test_windows_button_sweep import make_app, private_desktop  # noqa: F401  (real tray fixtures)

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows tray")

DAY = 24 * 60 * 60
T0 = 1_800_000_000.0


def listing(version=None, build=None):
    releases = {} if version is None else {"windows": {"version": version, "build": build}}
    return json.dumps({"schema": 1, "releases": releases}).encode()


class Feed:
    """A stand-in release list: bytes, or a FeedError/other exception to raise."""

    def __init__(self, outcome):
        self.outcome, self.calls = outcome, 0

    def __call__(self):
        self.calls += 1
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


class Clock:
    def __init__(self, now=T0):
        self.now = now

    def __call__(self):
        return self.now


class StandIn:
    """The parts of App that UpdateNotice uses."""

    smoke = closed = False
    tray = None

    def __init__(self, config, settings=None):
        self.config, self.settings, self.notices, self.settings_opened = config, dict(settings or {}), [], 0

    def submit(self, _pool, fn, ok, fail=None, **_options):
        try:
            value = fn()
        except Exception as exc:
            fail(exc)
        else:
            ok(value)

    def notice(self, text, show=False):
        self.notices.append((text, show))

    def open_settings(self):
        self.settings_opened += 1


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("a test tried to open a network connection")

    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(feed, "fetch", lambda *_a, **_k: pytest.fail("the real release list was requested"))


@pytest.fixture
def opened(monkeypatch):
    from desktop.windows import updates

    pages = []
    monkeypatch.setattr(updates, "open_page", pages.append)
    return pages


def make_notice(tmp_path, outcome, settings=None, *, clock=None):
    from desktop.windows.updates import UpdateNotice

    app = StandIn(tmp_path / "tray.json", settings)
    source = Feed(outcome)
    notice = UpdateNotice(app, fetch=source, clock=clock or Clock())
    return app, notice, source


def saved(app):
    return json.loads(app.config.read_text(encoding="utf-8"))


# Logic -----------------------------------------------------------------------------------------

def test_checks_at_most_daily_when_the_tray_opens(tmp_path):
    clock = Clock()
    app, notice, source = make_notice(tmp_path, listing("0.1.0", 2), clock=clock)
    try:
        notice.maybe_check()
        assert source.calls == 1 and saved(app)["update_checked_at"] == T0
        for later in (1, 60 * 60, DAY - 1):
            clock.now = T0 + later
            notice.maybe_check()
        assert source.calls == 1
        clock.now = T0 + DAY
        notice.maybe_check()
        assert source.calls == 2
        # A clock set back a day is not a reason to stay silent for a day.
        clock.now = T0
        notice.maybe_check()
        assert source.calls == 3
        assert not app.notices
    finally:
        notice.close()


def test_a_failed_check_also_waits_a_day(tmp_path):
    clock = Clock()
    app, notice, source = make_notice(tmp_path, feed.FeedError(feed.OFFLINE), clock=clock)
    notice.maybe_check()
    clock.now += 60 * 60
    notice.maybe_check()
    assert source.calls == 1 and saved(app)["update_state"] == feed.OFFLINE
    assert "update_ok_at" not in saved(app)
    notice.close()


def test_automatic_checks_off_never_fetch_or_show_a_badge_but_check_now_still_works(tmp_path):
    app, notice, source = make_notice(tmp_path, listing("0.2.0", 1), {"update_checks": False})
    notice.maybe_check()
    assert source.calls == 0 and not app.config.exists()
    notice.check()
    assert source.calls == 1 and notice.available() == feed.Release((0, 2, 0), 1)
    assert notice.badge() is None
    assert notice.status().startswith("Hearwire 0.2.0 (build 1) is available for Windows.")
    notice.close()


def test_a_smoke_tray_never_checks_by_itself_or_reaches_the_network(tmp_path):
    from desktop.windows.updates import UpdateNotice

    app = StandIn(tmp_path / "tray.json")
    app.smoke = True
    notice = UpdateNotice(app)
    notice.maybe_check()
    assert not app.config.exists()
    notice.check()
    assert saved(app)["update_state"] == feed.OFFLINE
    notice.close()


def test_later_hides_this_build_only(tmp_path):
    app, notice, source = make_notice(tmp_path, listing("0.2.0", 4))
    notice.check()
    assert notice.badge() == "Hearwire 0.2.0 (build 4) is available"
    notice.later()
    assert notice.badge() is None and saved(app)["update_later"] == "0.2.0+4"
    assert notice.status().endswith("Hidden until a newer build is published. Checked today.")

    # The dismissal survives a restart of the tray.
    from desktop.windows.backend import load_settings
    from desktop.windows.updates import UpdateNotice

    restarted = UpdateNotice(StandIn(app.config, load_settings(app.config)), fetch=source, clock=Clock())
    assert restarted.badge() is None and restarted.available() == feed.Release((0, 2, 0), 4)

    source.outcome = listing("0.2.0", 5)
    notice.check()
    assert notice.badge() == "Hearwire 0.2.0 (build 5) is available"
    assert not app.notices
    notice.close()


@pytest.mark.parametrize("outcome,status", [
    (listing("0.1.0", 2), "Hearwire is up to date. Checked today."),
    (listing("0.1.0", 1), "This build is newer than the published release, 0.1.0 (build 1). Checked today."),
    (listing(), "No Windows release is published yet. Checked today."),
    (feed.FeedError(feed.NO_FEED), "No releases are published yet."),
    (feed.FeedError(feed.OFFLINE), "Couldn’t reach hearwire.com. Check your connection and try again."),
    (feed.FeedError(feed.UNSUPPORTED), "The release list uses a newer format. Visit the download page to update."),
    (feed.FeedError(feed.INVALID), "The release list couldn’t be read. Try again later."),
    (RuntimeError("unexpected"), "Couldn’t reach hearwire.com. Check your connection and try again."),
])
def test_current_older_unpublished_and_unavailable_show_no_badge(tmp_path, outcome, status):
    app, notice, _source = make_notice(tmp_path, outcome)
    assert notice.status() == "Not checked yet."
    notice.check()
    assert notice.badge() is None and notice.available() is None and not notice.checking
    assert notice.status() == status
    assert not app.notices
    notice.close()


def test_offline_keeps_the_last_known_release_and_says_when_it_was_read(tmp_path):
    clock = Clock()
    app, notice, source = make_notice(tmp_path, listing("0.3.0", 1), clock=clock)
    notice.check()
    source.outcome = feed.FeedError(feed.OFFLINE)
    clock.now += 2 * DAY
    notice.check()
    assert notice.badge() == "Hearwire 0.3.0 (build 1) is available"
    assert notice.status() == ("Hearwire 0.3.0 (build 1) is available for Windows. "
                               "Last successful check: 2 days ago.")
    clock.now += 8 * DAY
    assert notice.status().endswith("Last successful check: 10 days ago. Select Check now to refresh.")
    assert saved(app)["update_ok_at"] == T0
    notice.close()


def test_an_installed_upgrade_clears_the_badge_without_a_new_check(tmp_path):
    current = feed.installed("windows")
    _app, notice, source = make_notice(tmp_path, None, {
        "update_latest": current.as_dict(), "update_state": feed.NEWER,
        "update_checked_at": T0, "update_ok_at": T0})
    assert notice.badge() is None and notice.status() == "Hearwire is up to date. Checked today."
    assert source.calls == 0


@pytest.mark.parametrize("stored", [
    {"update_latest": {"version": "9.0.0", "build": 1, "url": "https://evil.example/x.exe"}},
    {"update_latest": {"version": "9.0", "build": 1}},
    {"update_latest": "9.0.0+1"},
    {"update_latest": {"version": "9.0.0", "build": True}},
    {"update_checked_at": "yesterday", "update_state": "newer"},
    {"update_checked_at": float("nan")},
    {"update_checked_at": True},
])
def test_tampered_saved_state_is_ignored(tmp_path, stored):
    _app, notice, source = make_notice(tmp_path, listing("0.1.0", 2), stored)
    assert notice.badge() is None and notice.available() is None
    notice.maybe_check()
    assert source.calls == 1
    notice.close()


def test_get_update_opens_only_the_fixed_windows_page(tmp_path, opened):
    app, notice, _source = make_notice(tmp_path, listing("0.2.0", 1))
    notice.check()
    notice.open_download()
    assert opened == ["https://hearwire.com/#apps"]
    notice.open_from_badge()
    assert app.settings_opened == 1 and opened == ["https://hearwire.com/#apps"]
    notice.close()


def test_an_unwritable_profile_keeps_the_result_for_this_session(tmp_path):
    folder = tmp_path / "tray.json"
    folder.mkdir()
    app, notice, _source = make_notice(tmp_path, listing("0.2.0", 1))
    app.config = folder
    notice.check()
    notice.later()
    assert notice.available() == feed.Release((0, 2, 0), 1) and notice.badge() is None
    notice.close()


@pytest.mark.parametrize("outcome", [listing("0.2.0", 1), feed.FeedError(feed.OFFLINE)])
def test_a_refused_profile_is_never_rewritten_by_the_update_notice(tmp_path, outcome):
    # Startup could not read tray.json (UnsafeProfile), so App.settings is empty: no automatic check
    # (the owner may have turned them off) and no write that would replace the owner's preferences.
    profile = tmp_path / "tray.json"
    profile.write_bytes(b'{"url": "https://hub.example:8443", "device": "laptop", "update_checks": false}\n')
    before = profile.read_bytes()
    app, notice, source = make_notice(tmp_path, outcome)
    app.profile_refused = True
    notice.maybe_check()
    assert source.calls == 0
    notice.check()                                  # Check now still answers for this session
    notice.later()
    assert source.calls == 1 and app.settings["update_state"] in feed.STATES
    assert profile.read_bytes() == before
    notice.close()


# The real tray on Tk (private desktop only) ----------------------------------------------------

@pytest.fixture
def tray(request, opened, monkeypatch):
    from test_windows_button_sweep import connected_app

    request.getfixturevalue("private_desktop")  # Skip before Tk loads anywhere but a private desktop.
    app, _hub = connected_app(request.getfixturevalue("make_app"), play=False)
    balloons = []
    monkeypatch.setattr(app.tray, "notify", balloons.append)
    app.balloons, app.opened = balloons, opened
    app.updates.clock = Clock()
    app.updates.automatic = True
    return app


def use_feed(app, outcome):
    source = Feed(outcome)
    app.updates.fetch = source
    return source


def footer_buttons(app):
    from test_windows_button_sweep import control

    return (control(app.tray.popup, "TButton", text="Update available"),
            control(app.tray.popup, "TButton", text="Later"))


def show_panel(app):
    from test_windows_button_sweep import pump

    app.tray._dismiss()
    pump()
    app.tray._open()
    pump(0.1)


def settle(app):
    from test_windows_button_sweep import pump, wait_for

    wait_for(lambda: not app.updates.checking, 5)
    pump(0.1)


def quiet(app):
    """No sound, no balloon, no notice page and no browser unless the owner asked."""
    assert not app.balloons and "notice" not in app.windows
    assert not any(call[0] in ("play", "preview", "say") for call in getattr(app.backend, "calls", ()))


def test_opening_the_panel_checks_once_and_shows_a_quiet_badge_that_later_dismisses(tray):
    from test_windows_button_sweep import press, pump

    source = use_feed(tray, listing("0.2.0", 3))
    show_panel(tray)
    settle(tray)
    assert source.calls == 1
    review, later = footer_buttons(tray)
    assert review is not None and later is not None
    assert review.accessible_name == "Hearwire 0.2.0 (build 3) is available. Review it in Settings"
    quiet(tray)
    assert tray.windows.get("settings") is None and not tray.opened  # the badge never opens anything itself

    show_panel(tray)
    settle(tray)
    assert source.calls == 1  # at most daily

    press(later)
    pump(0.1)
    assert footer_buttons(tray) == (None, None)
    assert json.loads(tray.config.read_text(encoding="utf-8"))["update_later"] == "0.2.0+3"
    show_panel(tray)
    assert footer_buttons(tray) == (None, None)
    quiet(tray)


def test_the_badge_opens_about_and_updates_and_get_update_opens_the_fixed_page(tray):
    from test_windows_button_sweep import control, press, pump

    use_feed(tray, listing("0.4.0", 1))
    show_panel(tray)
    settle(tray)
    press(footer_buttons(tray)[0])
    pump(0.4)
    page = tray.windows["settings"]
    assert tray.updates.section.settings.scroller.yview()[1] == 1.0  # scrolled down to About and updates
    assert getattr(tray.updates.section.line, "accessible_name", None) is None  # screen readers read the status
    assert control(page, "TLabel", text="Hearwire 0.1.0 (build 2) for Windows") is not None
    status = tray.updates.section.line
    assert status.cget("text") == "Hearwire 0.4.0 (build 1) is available for Windows. Checked today."
    get = control(page, "TButton", text="Open download page")
    assert get.winfo_ismapped()
    press(get)
    assert tray.opened == ["https://hearwire.com/#apps"]
    press(control(page, "TButton", text="Later"))
    pump(0.1)
    assert control(page, "TButton", text="Later").winfo_manager() == ""
    assert status.cget("text").startswith("Hearwire 0.4.0 (build 1) is available for Windows. Hidden until")
    press(control(page, "TButton", text="Cancel"))
    pump(0.1)
    assert footer_buttons(tray) == (None, None)
    quiet(tray)


@pytest.mark.parametrize("outcome,status,offer", [
    (listing("0.5.0", 2), "Hearwire 0.5.0 (build 2) is available for Windows. Checked today.", True),
    (listing("0.1.0", 2), "Hearwire is up to date. Checked today.", False),
    (listing("0.1.0", 1), "This build is newer than the published release, 0.1.0 (build 1). Checked today.", False),
    (listing(), "No Windows release is published yet. Checked today.", False),
    (feed.FeedError(feed.NO_FEED), "No releases are published yet.", False),
    (feed.FeedError(feed.OFFLINE), "Couldn’t reach hearwire.com. Check your connection and try again.", False),
])
def test_check_now_reports_newer_current_older_unpublished_and_unavailable(tray, outcome, status, offer):
    from test_windows_button_sweep import control, press, pump, scroll_into_view

    tray.updates.automatic = False
    source = use_feed(tray, outcome)
    show_panel(tray)
    tray.open_settings()
    pump(0.2)
    page = tray.windows["settings"]
    label = tray.updates.section.line
    assert label.cget("text") == "Not checked yet." and source.calls == 0
    check = control(page, "TButton", text="Check now")
    scroll_into_view(tray, check)
    press(check)
    settle(tray)
    assert source.calls == 1 and label.cget("text") == status
    assert bool(control(page, "TButton", text="Open download page").winfo_manager()) is offer
    assert check.instate(["!disabled"])
    # Checking changes nothing else: Settings has no unsaved changes and Cancel closes it directly.
    press(control(page, "TButton", text="Cancel"))
    pump(0.1)
    assert "settings" not in tray.windows
    assert (footer_buttons(tray)[0] is not None) is offer
    quiet(tray)


def test_turning_automatic_checks_off_is_saved_and_stops_the_badge_and_the_daily_check(tray):
    from test_windows_button_sweep import control, press, pump, scroll_into_view

    source = use_feed(tray, listing("0.2.0", 9))
    show_panel(tray)
    settle(tray)
    assert footer_buttons(tray)[0] is not None
    tray.open_settings()
    pump(0.2)
    page = tray.windows["settings"]
    automatic = control(page, "TCheckbutton", text="Check for updates automatically")
    scroll_into_view(tray, automatic)
    press(automatic)
    press(control(page, "TButton", text="Save"))
    pump(0.1)
    assert "settings" not in tray.windows
    assert json.loads(tray.config.read_text(encoding="utf-8"))["update_checks"] is False
    assert footer_buttons(tray) == (None, None)
    tray.updates.clock.now += 3 * DAY
    show_panel(tray)
    settle(tray)
    assert source.calls == 1 and footer_buttons(tray) == (None, None)

    # Turning it back on removes the saved "off" (absent means on) and the badge returns.
    tray.open_settings()
    pump(0.2)
    page = tray.windows["settings"]
    automatic = control(page, "TCheckbutton", text="Check for updates automatically")
    scroll_into_view(tray, automatic)
    press(automatic)
    press(control(page, "TButton", text="Save"))
    pump(0.1)
    assert "update_checks" not in json.loads(tray.config.read_text(encoding="utf-8"))
    assert footer_buttons(tray)[0] is not None
    quiet(tray)


def test_an_offline_open_leaves_the_panel_unchanged(tray):
    source = use_feed(tray, feed.FeedError(feed.OFFLINE))
    show_panel(tray)
    settle(tray)
    assert source.calls == 1 and footer_buttons(tray) == (None, None)
    quiet(tray)
