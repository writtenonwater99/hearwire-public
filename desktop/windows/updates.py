"""Quiet, optional awareness of a newer Hearwire for Windows.

When the tray opens it reads the release list at most once a day, in the background, if the owner has
left automatic checks on. A newer build shows a small badge in the panel footer and a line in
Settings > About and updates. Checking never plays a sound, opens a window by itself, downloads,
installs or restarts anything.

When the release list names a verified Core package (url, sha256 and size), the offer is
"Update & Restart": only when the owner selects it, a background worker downloads the small Core ZIP,
verifies its size and SHA-256, installs it with a rollback backup (app_updates.download_and_install),
then a detached helper waits for this tray to exit, restarts the local speaker task if this install
runs it, and opens the tray again. Without a package, or if installing fails (the current version is
kept), the offer is "Open download page", which opens the fixed Windows download page in the browser.
"Later" hides the badge until a newer build than the one dismissed is published.

Saved in the tray preferences (tray.json): update_checks (absent means on), update_checked_at (last
attempt), update_ok_at (last successful read), update_state, update_latest, update_artifact (the
latest release's package, tied to its key) and update_later.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time

import app_updates as feed

from .backend import save_settings

PLATFORM = "windows"
STALE_S = 7 * 24 * 60 * 60
CLOCK_SKEW_S = 5 * 60
ROOT = Path(__file__).resolve().parents[2]
SPEAKER_TASK = "Hearwire speaker"
STAGE_TEXT = {"downloading": "Downloading update…", "verifying": "Verifying…",
              "installing": "Installing…", "restarting": "Restarting Hearwire…"}
QUIT_DELAY_MS = 700

# Phases of the update offer, for the Settings section and the footer badge.
IDLE, CHECKING, READY, DOWNLOAD, INSTALLING, RESTARTING, FAILED = (
    "idle", "checking", "ready", "download", "installing", "restarting", "failed")

# Runs detached with `pythonw -I -c`, so it depends on nothing in the (just replaced) checkout.
RELAUNCH_HELPER = r"""
import ctypes, json, os, subprocess, sys, time
plan = json.loads(sys.argv[1])
NO_WINDOW, DETACHED, NEW_GROUP = 0x08000000, 0x00000008, 0x00000200
kernel = ctypes.WinDLL("kernel32", use_last_error=True)
kernel.OpenProcess.restype = ctypes.c_void_p
kernel.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
kernel.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
handle = kernel.OpenProcess(0x00100000, 0, int(plan["pid"]))
if handle:
    kernel.WaitForSingleObject(handle, 60000)
    kernel.CloseHandle(handle)
root = plan["root"]
def tasks(*args):
    try:
        subprocess.run(["schtasks", *args, "/TN", plan["task"]], creationflags=NO_WINDOW,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    except Exception:
        pass
if plan.get("speaker"):
    pid = os.path.join(root, "speaker.pid")
    if os.path.exists(pid):
        try:
            with open(os.path.join(root, "stop.updating"), "w") as flag:
                flag.write(str(time.time()))
            os.replace(os.path.join(root, "stop.updating"), os.path.join(root, "stop"))
        except OSError:
            pass
        for _ in range(120):
            if not os.path.exists(pid):
                break
            time.sleep(0.25)
        else:
            tasks("/End")
    tasks("/Run")
subprocess.Popen(plan["tray"], cwd=root, creationflags=DETACHED | NEW_GROUP, close_fds=True,
                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
"""


def pythonw():
    candidate = Path(sys.executable).with_name("pythonw.exe")
    return candidate if candidate.is_file() else Path(sys.executable)


def speaker_managed(root):
    """True when this install runs the local speaker task (its marker names this folder) and it is up."""
    try:
        owner = (Path.home() / ".hearwire" / "windows-speaker").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return False
    return (bool(owner) and os.path.normcase(os.path.abspath(owner)) == os.path.normcase(str(root))
            and (Path(root) / "speaker.pid").exists())


def relaunch_plan(root, config, *, pid, speaker):
    executable = pythonw()
    tray = [str(executable), str(Path(root) / "desktop" / "windows" / "launch.py"), "--config", str(config)]
    plan = {"pid": pid, "root": str(root), "tray": tray, "speaker": bool(speaker), "task": SPEAKER_TASK}
    return [str(executable), "-I", "-c", RELAUNCH_HELPER, json.dumps(plan)]


def relaunch_tray(root, config, *, pid=None, popen=subprocess.Popen, speaker=None):
    """Start the detached helper that reopens the tray (and restarts a managed speaker) after we exit."""
    argv = relaunch_plan(root, config, pid=os.getpid() if pid is None else pid,
                         speaker=speaker_managed(root) if speaker is None else speaker)
    options = dict(cwd=str(root), close_fds=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL)
    detached = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    try:
        return popen(argv, creationflags=detached | 0x01000000, **options)  # CREATE_BREAKAWAY_FROM_JOB
    except OSError:
        return popen(argv, creationflags=detached, **options)  # the job forbids breakaway


def open_page(url):
    """Open the fixed download page; the address never comes from the feed."""
    os.startfile(url)


def _refuse():
    raise feed.FeedError(feed.OFFLINE, "this tray does not reach the network")


def _refuse_download(_url, _size, _progress):
    raise feed.InstallError("downloading", "this tray does not reach the network")


def _number(value):
    return value if type(value) in (int, float) and math.isfinite(value) else None


def _when(at, now):
    if at > now + CLOCK_SKEW_S:
        return "recently"
    days = (date.fromtimestamp(now) - date.fromtimestamp(at)).days
    return "today" if days <= 0 else "yesterday" if days == 1 else f"{days} days ago"


class UpdateNotice:
    def __init__(self, app, *, fetch=None, clock=time.time, fetch_bytes=None, relaunch=None, root=None):
        self.app = app
        # Smoke runs and fixtures never reach the network unless a test hands in its own feed.
        self.fetch = fetch or (_refuse if app.smoke else feed.fetch)
        self.fetch_bytes = fetch_bytes or (_refuse_download if app.smoke else None)
        self.relaunch = relaunch or relaunch_tray
        self.root = Path(root) if root is not None else ROOT
        self.automatic = not app.smoke
        self.clock = clock
        self.pool = None
        self.checking = False
        self.installing = False
        self.stage = None          # one of feed.STAGES while installing or restarting
        self.fraction = None
        self.install_error = None  # why the last Update & Restart did not finish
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

    def artifact(self):
        """The verified package of the available release, or None (then only the download page)."""
        release = self.available()
        saved = self.app.settings.get("update_artifact")
        if release is None or not isinstance(saved, dict) or saved.get("key") != release.key:
            return None
        try:
            return feed.artifact({name: value for name, value in saved.items() if name != "key"})
        except feed.FeedError:
            return None

    def can_install(self):
        return self.artifact() is not None and feed.install_blocker(self.root) is None

    def phase(self):
        if self.stage == "restarting":
            return RESTARTING
        if self.installing:
            return INSTALLING
        if self.checking:
            return CHECKING
        if self.available() is None:
            return IDLE
        if self.install_error is not None:
            return FAILED
        return READY if self.can_install() else DOWNLOAD

    def offer(self):
        """(label, enabled, action) for the update button, or None when there is nothing to offer."""
        phase = self.phase()
        if phase in (INSTALLING, RESTARTING):
            return self.progress_text(), False, None
        if phase == READY:
            return "Update & Restart", True, self.install
        if phase in (DOWNLOAD, FAILED):
            return "Open download page", True, self.open_download
        return None

    def progress_text(self):
        text = STAGE_TEXT.get(self.stage, STAGE_TEXT["downloading"])
        if self.stage == "downloading" and self.fraction:
            text = f"Downloading update… {int(self.fraction * 100)}%"
        return text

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
        if self.checking or self.installing or self.app.closed:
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
            latest = result.latest
            package = latest.artifact if latest is not None else None
            changes.update(update_ok_at=now, update_latest=latest.as_dict() if latest is not None else None,
                           update_artifact={"key": latest.key, **package.as_dict()} if package else None)
            self.install_error = None
        self.save(**changes)
        self.changed()

    def failed(self, _exc):
        self.finished(feed.Check(feed.OFFLINE, PLATFORM, self.installed))

    def later(self):
        release = self.available()
        if release is not None:
            self.save(update_later=release.key)
        self.changed()

    # Update & Restart --------------------------------------------------------------------------------

    def install(self):
        """Download, verify and install the published Core package, then restart. Falls back to the page."""
        if self.installing or self.checking or self.app.closed:
            return
        release, package = self.available(), self.artifact()
        if release is None or package is None or feed.install_blocker(self.root) is not None:
            self.open_download()
            return
        self.installing, self.install_error = True, None
        self.stage, self.fraction = "downloading", 0.0
        target = feed.Check(feed.NEWER, PLATFORM, self.installed,
                            feed.Release(release.version, release.build, package))
        root, fetch_bytes = self.root, self.fetch_bytes

        def work():
            # Never raises: the outcome comes back to the Tk thread as a value.
            try:
                return feed.download_and_install(target, root=root, on_progress=self.progress,
                                                 fetch_bytes=fetch_bytes)
            except feed.InstallError as exc:
                return exc
            except Exception as exc:  # noqa: BLE001 - reported to the owner, current version kept
                return feed.InstallError("installing", f"unexpected error ({type(exc).__name__})")

        if self.pool is None:
            self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="Hearwire updates")
        self.app.submit(self.pool, work, self.install_finished, self.install_failed,
                        same_connection=False, show_scope_notice=False)
        self.changed()

    def install_from_badge(self):
        self.install()
        if self.installing:
            self.open_from_badge()  # Settings shows the live progress

    def progress(self, stage, fraction):
        """Called on the worker thread; repaints on the Tk thread."""
        self.stage, self.fraction = stage, fraction
        call_soon = getattr(getattr(self.app, "root", None), "call_soon", None)
        if call_soon is not None:
            call_soon(self.changed)
        else:
            self.changed()

    def install_finished(self, outcome):
        if isinstance(outcome, BaseException) or outcome is None:
            self.install_failed(outcome)
            return
        self.stage, self.fraction = "restarting", None
        self.changed()
        try:
            self.relaunch(self.root, self.app.config, pid=os.getpid())
        except (OSError, ValueError) as exc:
            self.installing, self.stage = False, None
            self.install_error = "Installed. Quit and reopen Hearwire to finish"
            self.app.notice(f"Hearwire {outcome.release.label()} is installed. Quit and reopen Hearwire to "
                            f"finish ({type(exc).__name__}).", show=True)
            self.changed()
            return
        after = getattr(getattr(self.app, "root", None), "after", None)
        if after is not None:
            after(QUIT_DELAY_MS, self.quit_app)  # let "Restarting Hearwire…" paint first
        else:
            self.quit_app()

    def quit_app(self):
        quit_ = getattr(self.app, "quit", None)
        if quit_ is not None and not self.app.closed:
            quit_()

    def install_failed(self, exc):
        self.installing, self.stage, self.fraction = False, None, None
        detail = str(exc) if isinstance(exc, feed.InstallError) and str(exc) else "it could not be installed"
        self.install_error = detail
        self.app.notice(f"Hearwire couldn’t update: {detail}. Your current version was kept.")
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
        if self.installing or self.stage == "restarting":
            return self.progress_text()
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
            if self.install_error is not None:
                line += f" The update couldn’t be installed: {self.install_error}. Your current version was kept."
            elif self.dismissed(release):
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
        self.get = ttk.Button(row, text="Open download page", style="Dialog.TButton", command=self.act)
        self.get.accessible_name = "Open download page: opens hearwire.com downloads in your browser"
        self.later = ttk.Button(row, text="Later", style="Quiet.TButton", command=notice.later)
        self.later.accessible_name = "Later: hide this update until a newer build"
        self.automatic = tk.BooleanVar(master=settings.window, value=notice.enabled())
        settings.choice(text="Check for updates automatically", variable=self.automatic).pack(fill="x")
        settings.text("At most once a day when Hearwire opens. It only reads the newest version number "
                      "from hearwire.com. Nothing is downloaded or installed until you select "
                      "Update & Restart.", style="Muted.TLabel")
        row.bind("<Destroy>", self.gone, add="+")
        self.paint()

    def alive(self):
        return self.row.winfo_exists()

    def act(self):
        offer = self.notice.offer()
        if offer is not None and offer[1]:
            offer[2]()

    def gone(self, event):
        if event.widget is self.row and self.notice.section is self:
            self.notice.section = None

    def paint(self):
        if not self.alive():
            return
        notice = self.notice
        self.line.configure(text=notice.status())
        busy = notice.checking or notice.installing or notice.stage == "restarting"
        self.check_now.state(["disabled"] if busy else ["!disabled"])
        release = notice.available()
        action = notice.offer()
        if action is not None:
            label, enabled = action[0], action[1]
            self.get.configure(text=label)
            self.get.state(["!disabled"] if enabled else ["disabled"])
            self.get.accessible_name = (
                f"{label}: downloads, verifies and installs Hearwire {release.label()}, then restarts it"
                if label == "Update & Restart"
                else f"{label}: opens hearwire.com downloads in your browser" if enabled else label)
        offer = action is not None
        later = offer and not busy and not notice.dismissed(release)
        for button, wanted in ((self.get, offer), (self.later, later)):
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
