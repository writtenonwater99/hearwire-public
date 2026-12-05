"""Quiet, optional awareness of a newer Hearwire for Windows.

When the tray opens it reads the release list at most once a day, in the background, if the owner has
left automatic checks on. A newer build shows a small "Update available" badge in the panel footer and
a line in Settings > About and updates. Nothing plays a sound, opens a window by itself, downloads,
installs or restarts anything. "Get update…" opens the fixed Windows download page in the browser;
"Later" hides the badge until a newer build than the one dismissed is published.

Saved in the tray preferences (tray.json): update_checks (absent means on), update_checked_at (last
attempt), update_ok_at (last successful read), update_state, update_latest and update_later.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import math
import os
import time

import app_updates as feed

from .backend import save_settings

PLATFORM = "windows"
STALE_S = 7 * 24 * 60 * 60
CLOCK_SKEW_S = 5 * 60


def open_page(url):
    """Open the fixed download page; the address never comes from the feed."""
    os.startfile(url)


def _refuse():
    raise feed.FeedError(feed.OFFLINE, "this tray does not reach the network")


def _number(value):
    return value if type(value) in (int, float) and math.isfinite(value) else None


def _when(at, now):
    if at > now + CLOCK_SKEW_S:
        return "recently"
    days = (date.fromtimestamp(now) - date.fromtimestamp(at)).days
    return "today" if days <= 0 else "yesterday" if days == 1 else f"{days} days ago"


class UpdateNotice:
    def __init__(self, app, *, fetch=None, clock=time.time):
        self.app = app
        # Smoke runs and fixtures never reach the network unless a test hands in its own feed.
        self.fetch = fetch or (_refuse if app.smoke else feed.fetch)
        self.automatic = not app.smoke
        self.clock = clock
        self.pool = None
        self.checking = False
        self.section = None
        self.installed = feed.installed(PLATFORM)

    # Saved state ---------------------------------------------------------------------------------

    def enabled(self):
        return self.app.settings.get("update_checks") is not False

    def latest(self):
        return feed.saved_release(self.app.settings.get("update_latest"))

    def available(self):
        latest = self.latest()
        return latest if latest is not None and latest > self.installed else None

    def dismissed(self, release):
        return self.app.settings.get("update_later") == release.key

    def badge(self):
        """The footer badge's spoken description, or None when there is nothing to show."""
        release = self.available()
        if release is None or not self.enabled() or self.dismissed(release):
            return None
        return f"Hearwire {release.label()} is available"

    def due(self):
        at = _number(self.app.settings.get("update_checked_at"))
        now = self.clock()
        # A clock set back by more than a few minutes would otherwise silence checks for that long.
        return at is None or now - at >= feed.CHECK_INTERVAL_S or at - now > CLOCK_SKEW_S

    def refused(self):
        """The tray could not read tray.json at startup (unsafe, unreadable or damaged)."""
        return getattr(self.app, "profile_refused", False)

    def save(self, **changes):
        preferences = {**self.app.settings, **changes}
        if not self.refused():
            # Never while tray.json went unread: it would replace the owner's preferences with these keys.
            try:
                save_settings(self.app.config, preferences)
            except OSError:
                pass  # Keep it for this session; the next check simply happens again.
        self.app.settings = preferences

    # Checking ------------------------------------------------------------------------------------

    def maybe_check(self):
        """The automatic, at-most-daily check when the tray opens. It never blocks or interrupts."""
        # An unread profile may have turned automatic checks off, so only Check now runs then.
        if (self.automatic and not self.refused() and self.enabled() and not self.checking
                and not self.app.closed and self.due()):
            self.check()

    def check(self):
        if self.checking or self.app.closed:
            return
        self.checking = True
        if self.pool is None:
            self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="Hearwire updates")
        fetch = self.fetch
        self.app.submit(self.pool, lambda: feed.check(PLATFORM, fetch=fetch), self.finished, self.failed,
                        same_connection=False, show_scope_notice=False)
        self.changed()

    def finished(self, result):
        self.checking = False
        if result is None:
            return
        now = self.clock()
        changes = {"update_checked_at": now, "update_state": result.state}
        if result.state in feed.READ_STATES:
            changes.update(update_ok_at=now,
                           update_latest=result.latest.as_dict() if result.latest is not None else None)
        self.save(**changes)
        self.changed()

    def failed(self, _exc):
        self.finished(feed.Check(feed.OFFLINE, PLATFORM, self.installed))

    def later(self):
        release = self.available()
        if release is not None:
            self.save(update_later=release.key)
        self.changed()

    def open_download(self):
        try:
            open_page(feed.download_page(PLATFORM))
        except OSError:
            self.app.notice("Windows could not open the download page. Visit "
                            + feed.download_page(PLATFORM), show=True)

    def open_from_badge(self):
        self.app.open_settings()
        section = self.section
        if section is not None:
            section.reveal()

    def changed(self):
        tray = getattr(self.app, "tray", None)
        if tray is not None:
            tray.refresh_top()
        if self.section is not None:
            self.section.paint()

    def close(self):
        if self.pool is not None:
            self.pool.shutdown(wait=False, cancel_futures=True)

    # Wording -------------------------------------------------------------------------------------

    def status(self):
        if self.checking:
            return "Checking for updates…"
        settings, now = self.app.settings, self.clock()
        state = settings.get("update_state")
        ok_at = _number(settings.get("update_ok_at"))
        tried_at = _number(settings.get("update_checked_at"))
        release = self.available()
        latest = self.latest()
        if state not in feed.STATES or tried_at is None:
            line = "Not checked yet."
        elif release is not None:
            line = f"Hearwire {release.label()} is available for Windows."
            if self.dismissed(release):
                line += " Hidden until a newer build is published."
        elif state == feed.UNPUBLISHED or state in feed.READ_STATES and latest is None:
            line = "No Windows release is published yet."
        elif state in feed.READ_STATES:
            line = ("Hearwire is up to date." if latest == self.installed
                    else f"This build is newer than the published release, {latest.label()}.")
        else:
            line = feed.summary(feed.Check(state, PLATFORM, self.installed))
        if ok_at is not None:
            line += (f" Checked {_when(ok_at, now)}." if state in feed.READ_STATES
                     else f" Last successful check: {_when(ok_at, now)}.")
            if now - ok_at >= STALE_S and not self.checking:
                line += " Select Check now to refresh."
        return line

    def build(self, settings):
        self.section = Section(self, settings)
        return self.section


class Section:
    """Settings > About and updates."""

    def __init__(self, notice, settings):
        import tkinter as tk
        from tkinter import ttk

        self.notice, self.settings = notice, settings
        body, px = settings.body, settings.px
        self.version = settings.text(f"Hearwire {notice.installed.label()} for Windows", gap=2)
        self.line = settings.text("", style="Muted.TLabel", gap=8)  # read aloud by its own text
        row = self.row = ttk.Frame(body)
        row.pack(fill="x", pady=(0, px(8)))
        self.check_now = ttk.Button(row, text="Check now", style="Dialog.TButton", command=notice.check)
        self.check_now.pack(side="left", padx=(0, px(8)))
        self.get = ttk.Button(row, text="Get update…", style="Dialog.TButton", command=notice.open_download)
        self.get.accessible_name = "Get update: opens hearwire.com downloads in your browser"
        self.later = ttk.Button(row, text="Later", style="Quiet.TButton", command=notice.later)
        self.later.accessible_name = "Later: hide this update until a newer build"
        self.automatic = tk.BooleanVar(master=settings.window, value=notice.enabled())
        settings.choice(text="Check for updates automatically", variable=self.automatic).pack(fill="x")
        settings.text("At most once a day when Hearwire opens. It only reads the newest version number "
                      "from hearwire.com and never downloads or installs anything.", style="Muted.TLabel")
        row.bind("<Destroy>", self.gone, add="+")
        self.paint()

    def alive(self):
        return self.row.winfo_exists()

    def gone(self, event):
        if event.widget is self.row and self.notice.section is self:
            self.notice.section = None

    def paint(self):
        if not self.alive():
            return
        notice = self.notice
        self.line.configure(text=notice.status())
        self.check_now.state(["disabled"] if notice.checking else ["!disabled"])
        release = notice.available()
        offer = release is not None and not notice.checking
        for button, wanted in ((self.get, offer), (self.later, offer and not notice.dismissed(release))):
            if wanted and not button.winfo_manager():
                button.pack(side="left", padx=(0, self.settings.px(8)))
            elif not wanted and button.winfo_manager():
                button.pack_forget()
        theme = self.settings.theme
        if theme.accessibility is not None:
            theme.accessibility.annotate(self.line)

    def reveal(self):
        def scroll():
            scroller = getattr(self.settings, "scroller", None)
            if scroller is not None and self.alive():
                scroller.yview_moveto(1.0)

        # Settings is still laying out (the voice list fills in after it maps): scroll again once settled.
        self.row.after_idle(scroll)
        self.row.after(250, scroll)
