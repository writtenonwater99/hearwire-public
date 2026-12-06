"""Capture isolated Windows tray screenshots with the built-in GDI API."""
import argparse
from concurrent.futures import Future
import ctypes as c
from ctypes import wintypes as w
import os
from pathlib import Path
import re
import struct
import sys
from tempfile import TemporaryDirectory
from threading import Timer
import time
from types import SimpleNamespace
import zlib

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(Path(ROOT, "core"))]
from desktop.windows.app import App
from desktop.windows.loop import MessageLoop
from desktop.windows.presentation import pairing_prompts
from desktop.windows.smoke import FakeBackend
from desktop.windows.talk import Capture, DeliveryResult
from desktop.windows.tray import _bind
from desktop.windows.icon import INK_DARK, INK_LIGHT, tray_rgba


THREADS = [
    dict(origin="test", thread="volume", label="Volume fix", project="budget-app",
         last="Running the test suite…", agent="Codex", status="working", route="local", readable=True),
    dict(origin="test", thread="installer", label="Windows installer", project="desktop",
         last="Wants to run a build", agent="Claude", status="needs", route="local", readable=True),
    dict(origin="test", thread="preview", label="Polish the preview", project="website",
         last="Published the preview.", agent="Gemini", status="finished", route="local", readable=True),
]


def png(path, width, height, rows):
    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data)))

    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
                     + chunk(b"IDAT", zlib.compress(b"".join(b"\0" + row for row in rows)))
                     + chunk(b"IEND", b""))


def screenshot(window, file, *, window_render=False):
    user, gdi = c.windll.user32, c.windll.gdi32
    ptr = c.c_void_p
    ancestor = _bind(user, "GetAncestor", w.HWND, w.HWND, w.UINT)
    rect = _bind(user, "GetWindowRect", w.BOOL, w.HWND, c.POINTER(w.RECT))
    repaint = _bind(user, "RedrawWindow", w.BOOL, w.HWND, ptr, ptr, w.UINT)
    position = _bind(user, "SetWindowPos", w.BOOL, w.HWND, w.HWND,
                     c.c_int, c.c_int, c.c_int, c.c_int, w.UINT)
    print_window = _bind(user, "PrintWindow", w.BOOL, w.HWND, w.HDC, w.UINT)
    get_dc = _bind(user, "GetDC", w.HDC, w.HWND)
    release = _bind(user, "ReleaseDC", c.c_int, w.HWND, w.HDC)
    above = _bind(user, "GetWindow", w.HWND, w.HWND, w.UINT)
    visible = _bind(user, "IsWindowVisible", w.BOOL, w.HWND)
    owner = _bind(user, "GetWindowThreadProcessId", w.DWORD, w.HWND, c.POINTER(w.DWORD))
    window_class = _bind(user, "GetClassNameW", c.c_int, w.HWND, w.LPWSTR, c.c_int)
    attribute = _bind(c.windll.dwmapi, "DwmGetWindowAttribute", c.c_long, w.HWND, w.DWORD, ptr, w.DWORD)
    blit = _bind(gdi, "BitBlt", w.BOOL, w.HDC, c.c_int, c.c_int, c.c_int, c.c_int,
                 w.HDC, c.c_int, c.c_int, w.DWORD)
    create_dc = _bind(gdi, "CreateCompatibleDC", w.HDC, w.HDC)
    bitmap = _bind(gdi, "CreateCompatibleBitmap", ptr, w.HDC, c.c_int, c.c_int)
    select = _bind(gdi, "SelectObject", ptr, w.HDC, ptr)
    delete = _bind(gdi, "DeleteObject", w.BOOL, ptr)
    delete_dc = _bind(gdi, "DeleteDC", w.BOOL, w.HDC)
    dib = _bind(gdi, "GetDIBits", c.c_int, w.HDC, ptr, w.UINT, w.UINT, ptr, ptr, w.UINT)
    if isinstance(window, int):
        handle = window
    else:
        window.attributes("-topmost", True)
        window.update()
        handle = ancestor(window.winfo_id(), 2)
        repaint(handle, None, None, 0x0181)
        window.update()
        handle = ancestor(window.winfo_id(), 2)
        position(handle, c.c_void_p(-1), 0, 0, 0, 0, 0x0013)
    process = w.DWORD()
    if not owner(handle, c.byref(process)) or process.value != os.getpid():
        raise RuntimeError("Screenshot target is outside the fixture process")
    c.windll.dwmapi.DwmFlush()
    box = w.RECT()
    if not visible(handle) or not rect(handle, c.byref(box)):
        raise RuntimeError("Cannot locate screenshot window")
    frame = w.RECT()
    if attribute(handle, 9, c.byref(frame), c.sizeof(frame)) == 0:
        box = frame

    def covering_window():
        candidate = above(handle, 3)  # GW_HWNDPREV, the window above this one
        while candidate:
            other, hidden = w.RECT(), w.DWORD()
            if visible(candidate) and rect(candidate, c.byref(other)):
                attribute(candidate, 14, c.byref(hidden), c.sizeof(hidden))
                if (not hidden.value and other.left < box.right and other.right > box.left
                        and other.top < box.bottom and other.bottom > box.top):
                    name = c.create_unicode_buffer(128)
                    window_class(candidate, name, len(name))
                    return name.value or "a higher window"
            candidate = above(candidate, 3)
        return None

    width, height = box.right - box.left, box.bottom - box.top
    dc = get_dc(None)
    memory = create_dc(dc)
    image = bitmap(dc, width, height)
    old = select(memory, image)
    pixels = (c.c_ubyte * (4 * width * height))()
    header = c.create_string_buffer(struct.pack("<IiiHHIIiiII", 40, width, -height, 1, 32, 0, 0, 0, 0, 0, 0))
    try:
        data = b""
        if not window_render:
            # Copy only the verified, unobscured fixture rectangle.
            if covering := covering_window():
                raise RuntimeError(f"The fixture window is covered by {covering}.")
            if not blit(memory, 0, 0, width, height, dc, box.left, box.top, 0x40CC0020):
                raise RuntimeError("Could not read the fixture rectangle.")
            if covering := covering_window():
                raise RuntimeError(f"The fixture window became covered by {covering}.")
            select(memory, old)
            if dib(memory, image, 0, height, pixels, header, 0) != height:
                raise RuntimeError("Cannot read window bitmap")
            data = bytes(pixels)
        if window_render or not any(data[0::4]) and not any(data[1::4]) and not any(data[2::4]):
            select(memory, image)
            rendered = print_window(handle, memory, 2)  # PW_RENDERFULLCONTENT, fixture HWND only.
            select(memory, old)
            if not rendered or dib(memory, image, 0, height, pixels, header, 0) != height:
                raise RuntimeError("The desktop and fixture did not provide pixels.")
            data = bytes(pixels)
            if not any(data[0::4]) and not any(data[1::4]) and not any(data[2::4]):
                raise RuntimeError("The desktop and fixture both returned black pixels.")
            print(f"{file.name}: fixture window rendering (screen pixels unavailable)", flush=True)
        rows = []
        for pos in range(0, len(data), 4 * width):
            bgra = data[pos:pos + 4 * width]
            rgb = bytearray(3 * width)
            rgb[0::3], rgb[1::3], rgb[2::3] = bgra[2::4], bgra[1::4], bgra[0::4]
            rows.append(bytes(rgb))
        png(file, width, height, rows)
    finally:
        select(memory, old)
        delete(image)
        delete_dc(memory)
        release(None, dc)


def descendants(window):
    pending = list(window.winfo_children())
    while pending:
        widget = pending.pop()
        pending.extend(widget.winfo_children())
        yield widget


def find_control(window, kind, **options):
    for widget in descendants(window):
        if widget.winfo_class() == kind and all(widget.cget(key) == value for key, value in options.items()):
            return widget
    raise RuntimeError(f"Fixture is missing {kind} {options}")


def native_menu_image(action, file, owner, *, window_render=False):
    """Capture this thread's Win32 menu inside its nested modal loop."""
    user, kernel = c.WinDLL("user32", use_last_error=True), c.WinDLL("kernel32")
    proc = c.WINFUNCTYPE(None, w.HWND, w.UINT, c.c_size_t, w.DWORD)
    enum_proc = c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    thread = _bind(kernel, "GetCurrentThreadId", w.DWORD)()
    windows = _bind(user, "EnumThreadWindows", w.BOOL, w.DWORD, enum_proc, w.LPARAM)
    kind = _bind(user, "GetClassNameW", c.c_int, w.HWND, w.LPWSTR, c.c_int)
    visible = _bind(user, "IsWindowVisible", w.BOOL, w.HWND)
    start = _bind(user, "SetTimer", c.c_size_t, w.HWND, c.c_size_t, w.UINT, proc)
    stop = _bind(user, "KillTimer", w.BOOL, w.HWND, c.c_size_t)
    end = _bind(user, "EndMenu", w.BOOL)
    post = _bind(user, "PostMessageW", w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
    result, errors = [], []
    deadline = time.monotonic() + 3

    @enum_proc
    def find(handle, _):
        name = c.create_unicode_buffer(32)
        if visible(handle) and kind(handle, name, len(name)) and name.value == "#32768":
            result.append(handle)
            return False
        return True

    @proc
    def take(_handle, _message, serial, _time):
        windows(thread, find, 0)
        if not result and time.monotonic() < deadline:
            return
        stop(None, serial)
        try:
            if not result:
                raise RuntimeError("The native menu did not map")
            screenshot(result[0], file, window_render=window_render)
        except Exception as exc:
            errors.append(exc)
        finally:
            end()

    timer = start(None, 0, 160, take)
    if not timer:
        raise c.WinError(c.get_last_error())
    watchdog = Timer(4, post, args=(owner, 0x001F, 0, 0))  # WM_CANCELMODE, fixture owner only
    watchdog.daemon = True
    watchdog.start()
    try:
        action()
    finally:
        watchdog.cancel()
        stop(None, timer)
    if errors:
        raise errors[0]
    if not result:
        raise RuntimeError("The native menu closed before capture")


def run(output, panel_only, dpi, review_set, match, interactions=False, window_render=False):
    from desktop.windows import app as app_module, theme

    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="hearwire-evidence-") as temp:
        loop = MessageLoop()
        def fixture_key(key, _mods=0, _code=0, callback=None):
            if callback is None:
                loop.hotkeys.pop(key, None)
            else:
                loop.hotkeys[key] = callback
            return True

        loop.key = fixture_key
        app_module.startup_status = lambda _config: (False, False)
        backend = FakeBackend()
        backend.sessions = lambda: THREADS
        backend.voice_enabled = True
        backend.fixture_voice = "bella"
        backend.supports_digest = lambda _origin: True
        backend.digest = lambda _origin, _speak=False: {"count": 3}
        backend.voice_catalog = lambda: dict(default=backend.fixture_voice, by_agent={"codex": "heart"}, voices=[
            dict(id=key, name=name, accent=accent, status=status, source="fixture", license="fixture",
                 installed=status == "installed",
                 **({"preview": f"/v1/voices/{key}/preview.m4a"} if status == "installed" else {}))
            for key, name, accent, status in (("bella", "Bella", "US English", "installed"),
                ("heart", "Heart", "US English", "installed"), ("george", "George", "UK English", "installed"),
                ("other", "Other", "UK English", "downloadable"))])
        backend.machine_catalog = lambda _id: {"summary": {"mode": "local", "model": "qwen2.5",
                                                             "local_models": ["qwen2.5", "gemma3"]}}
        app = App(loop, Path(temp) / "tray.json", {}, backend, "test", "", smoke=True)
        backend.state = lambda: dict(app.state, you="test")
        backend.voice_state = backend.state
        def fixture_submit(_pool, read, loaded, failed=None, **_options):
            try:
                result = read()
            except Exception as exc:
                (failed or app.failure)(exc)
            else:
                loaded(result)

        app.submit = fixture_submit
        app.wake_available = lambda: True
        app.tray._check_focus = lambda _window: None
        attach_tooltip = app.tray.tooltip
        app.tray.tooltip = lambda *_args: None
        app.hotkey = object()
        app.registered_key = "Ctrl+Alt+Space"
        app.wasapi_inputs = lambda: {"Studio headset microphone": "Studio headset microphone"}
        failures = []
        devices = [dict(id=key, name=name, form=form, online=online) for key, name, form, online in (
            ("studio", "Studio Mac", "desktop", True), ("test", "Desk PC", "desktop", True),
            ("phone", "iPhone", "phone", False), ("travel", "Travel laptop", "laptop", True),
            ("kitchen", "Kitchen iPad", "tablet", True), ("render", "Render node", "server", True),
            ("edit", "Edit suite", "desktop", True), ("office", "Office laptop", "laptop", True))]

        def panel(state):
            app.dismiss("notice")
            app.smoke = True
            app.backend = None if state == "not-paired" else backend
            app.default_voice_name = "George" if state.endswith("-voice") else "Bella"
            app.voice_names = {"heart": "Heart"} if state == "speaking-voice" else {}
            app.reachable = state not in ("not-paired", "hub-problem", "reconnecting")
            app.has_connected = state == "reconnecting"
            app.spoken_target = None if state in ("one-output", "no-known-recipient") else THREADS[0]
            rows = [dict(row) for row in (devices if state.startswith("eight-") else
                    devices[:4] if state == "four-outputs" else
                    devices[1:2] if state == "one-output" else [] if state == "no-outputs" else devices[:3])]
            if state == "long-device-names":
                rows[0]["name"] = "Living Room Studio MacBook Pro 16-inch Display"
                rows[2]["name"] = "Extremely Long Bedroom iPhone Device Name"
            if state == "selected-offline":
                rows[0]["online"] = False
            if state == "unknown-output":
                rows[2]["online"] = None
            if state == "missing-selection":
                rows.pop(0)
            app.output_names["studio"] = "Studio Mac"
            app.state = dict(speaker="test" if state == "one-output" else "unassigned" if state == "no-outputs"
                             else "studio", muted=state in ("muted", "muted-voice", "muted-switching"), devices=rows)
            if state in ("speaking", "speaking-voice", "skip-unconfirmed", "mute-error"):
                app.state["speaking"] = {"active": True, "until": time.time() + 5}
                if state == "speaking-voice":
                    app.state["speaking"].update(origin=app.device, voice="heart")
            app.skip_busy = False
            app.skip_after = 0
            app.tray.output_expanded = state == "eight-expanded"
            app.tray.output_order = ()
            app.tray.keyboard_focus = False
            app.tray.rendered = None
            app.recipient_rows = () if state == "no-recipients" else None
            switching = state in ("switching", "muted-switching")
            app.output_pending = ("speaker", "test") if switching else None
            app.output_feedback = "Switching to Desk PC…" if switching else ""
            app.output_notes = {
                "switch-error": {"speaker": "Couldn't confirm. Showing what the hub reports."},
                "mute-error": {"mute": "Couldn't confirm. Couldn't reach the hub.", "skip": "Couldn't confirm the skip."},
                "skip-unconfirmed": {"skip": "Couldn't confirm the skip."},
            }.get(state, {})
            app.status = "The hub is unreachable." if state == "hub-problem" else ""
            app.mic_active = state == "mic-open"
            app.capture_label = app.talk_destination(THREADS[0]).removeprefix("To ")
            loop.key(2, 0, 0x1b, app.escape_voice) if app.mic_active else loop.key(2)
            app.mic_started = time.monotonic() - 8 if app.mic_active else None
            app.talk.capture = (Capture("tap", time.monotonic() + 20, target=app.thread_key(THREADS[0]))
                                if app.mic_active or state == "opening" else None)
            app.talk.pending = (Future(), None, time.monotonic() + 20) if state in ("transcribing", "transcribing-cancelled") else None
            app.wake_enabled = state == "wake-on"
            app.wake_error = "Couldn't turn on the wake phrase on this PC." if state == "wake-error" else ""
            app.wake = SimpleNamespace(mic=True, close=lambda: None) if app.wake_enabled else None
            app.counts = {"pending_approvals": 2, "pending_secret_requests": 1} if state == "pending" else {}
            if app.tray.popup is None:
                app.tray._open()
            else:
                app.tray.refresh_top()
            if app.tray.pinned != (state == "pinned"):
                app.tray.toggle_pin()
            if state == "pending":
                app.notice("Shortcut unavailable.", show=True)
            if state == "transcribing-cancelled":
                app.cancel_talk()
            if state == "cancelled-answer":
                app.upload_notice("Your recording had already reached the hub: it recorded your answer.")
            elif state == "question-open":
                app.upload_notice("This question is still open.")
            elif state == "question-closed":
                app.upload_notice("This question is closed.")
            elif state == "question-unavailable":
                app.upload_notice("Couldn't check the question.")
            return app.tray.popup, lambda: None

        states = (("connected", "mic-open", "pending") if review_set else
                  ("connected", "connected-voice", "muted", "muted-voice", "mic-open", "not-paired", "hub-problem", "pending", "wake-on",
                   "no-known-recipient", "opening", "transcribing", "transcribing-cancelled", "pinned", "reconnecting", "one-output",
                   "eight-collapsed", "eight-expanded", "selected-offline", "unknown-output", "missing-selection",
                   "no-outputs", "speaking", "speaking-voice", "switching", "switch-error", "skip-unconfirmed", "four-outputs", "long-device-names",
                   "no-recipients", "mute-error", "wake-error", "cancelled-answer", "question-open",
                   "question-closed", "question-unavailable"))
        steps = [(mode, "panel-" + state, lambda state=state: panel(state))
                 for mode in ("light", "dark") for state in states]

        if not panel_only:
            draft = dict(message="Run the Windows tests again and tell me when they are green.",
                         candidates=[THREADS[0]], verdict="send", risky=False)

            def echo(case):
                result = dict(draft)
                if case == "countdown":
                    loop.hotkeys[2] = lambda: None
                    result["auto_send_voice"] = True
                elif case == "paused":
                    result["auto_send_voice"] = True
                    app.tray.focus_in_panel = lambda: False
                elif case == "flagged":
                    result.update(risky=True, auto_send_voice=False)
                elif case == "ambiguous":
                    result.update(candidates=THREADS[:2], verdict="tie")
                elif case == "long-single":
                    result.update(candidates=[dict(THREADS[0], thread="window-review-" + "a" * 174 + "final-09",
                                                    machine="Desk PC",
                                                    name="Review the Windows setup and deployment configuration")])
                elif case.startswith("long-recipient"):
                    result.update(verdict="tie", candidates=[dict(
                        THREADS[0], thread=f"windows-review-{index:02}", machine="Desk PC",
                        name="Review the Windows setup and deployment configuration in the staging workspace")
                        for index in range(12)])
                elif case == "recipient-changed":
                    result["recipient_changed"] = True
                app.echo(result, automatic=case in ("countdown", "paused"))
                if case in ("unconfirmed", "wake-unconfirmed", "sending", "offline-send", "refused"):
                    app.talk.draft = (result, None, time.monotonic() + 55, None)
                    if case == "wake-unconfirmed":
                        app.talk.wake_allowed = lambda: True
                    app.talk.delivery_phase = ("sending" if case == "sending" else
                                               "refused" if case == "refused" else "unknown")
                    if case == "refused":
                        app.talk.delivery_result = DeliveryResult("refused", "receipts_full")
                    if case == "offline-send":
                        app.reachable = False
                    app.delivery_changed(app.talk.delivery_phase)
                if case == "paused":
                    del app.tray.focus_in_panel

            def trust(case):
                public, tailnet = "https://public.example.test", "https://hub.new-tailnet.ts.net"
                prompts = tuple(pairing_prompts(tailnet if case == "tailnet" else public,
                                                "https://hub.original-tailnet.ts.net", resolve=lambda origin: True))
                app.open_pairing()
                title, message = prompts[0 if case == "review" else 1]
                app.ask(app.windows["pairing"], title, message, yes=lambda: None)

            def compact():
                app.mic_active = True
                app.capture_label = app.talk_destination(THREADS[0]).removeprefix("To ")
                app.mic_started = time.monotonic() - 8
                loop.key(2, 0, 0x1b, app.escape_voice)
                app.show_push()

            def forget():
                from tkinter import ttk

                app.open_settings()
                pending = list(app.windows["settings"].winfo_children())
                while pending:
                    widget = pending.pop()
                    pending.extend(widget.winfo_children())
                    if isinstance(widget, ttk.Button) and widget.cget("text") == "Forget connection…":
                        widget.invoke()
                        return
                raise RuntimeError("Settings did not include Forget connection")

            def notice():
                panel("connected")
                app.notice("Hub connection restored.", show=True)

            opens = {
                "pairing": app.open_pairing, "settings": app.open_settings, "health": app.show_health,
                "health-read-aloud-unconfirmed": app.show_health,
                "health-reconnected": app.show_health,
                "settings-granted": app.open_settings, "settings-granted-voice": app.open_settings,
                "settings-local-controls": app.open_settings,
                "settings-speech": app.open_settings, "settings-talk-controls": app.open_settings,
                "settings-preview-active": app.open_settings, "settings-preview-error": app.open_settings,
                "settings-save-error": app.open_settings, "settings-voice-unsaved": app.open_settings,
                "settings-default-unsaved": app.open_settings,
                "settings-partial-save": app.open_settings,
                "settings-shortcut-conflict": app.open_settings,
                "notice": notice,
                "mic": compact,
                **{f"echo-{state}": lambda state=state: echo(state) for state in
                   ("manual", "countdown", "paused", "flagged", "ambiguous", "recipient-changed", "sending",
                    "unconfirmed", "wake-unconfirmed", "offline-send", "refused", "long-recipient-selected",
                    "long-recipient-open", "long-single")},
                **{f"confirm-{state}": lambda state=state: trust(state) for state in ("review", "public", "tailnet")},
                "confirm-forget": forget,
                "replace-pairing": app.open_pairing,
            }

            def dialog(key, open_window):
                app.tray._dismiss()
                app.dismiss("notice")
                app.backend = None if key == "pairing" else backend
                app.voice_recovery = None
                backend.fixture_voice = {"settings-granted-voice": "george",
                                         "settings-partial-save": "heart"}.get(key, "bella")
                app.reachable, app.status = True, ""
                app.mic_active, app.mic_started = False, None
                app.talk.capture = app.talk.pending = None
                app.recipient_rows = None
                app.shortcut_conflict = key == "settings-shortcut-conflict"
                loop.hotkeys.clear()
                app.settings = {"url": "https://hub.example.test", "push_to_talk": True} if app.backend else {}
                app.smoke = False  # Show the actual controls; the app is already initialized in isolation.
                app.local_available = lambda: False
                app.state = {"desktop_voice_settings": key in ("settings-granted", "settings-granted-voice", "settings-speech",
                                                               "settings-save-error", "settings-voice-unsaved",
                                                               "settings-default-unsaved", "settings-partial-save"),
                             "language": "en", "installed_languages": ["en", "es", "ja"],
                             "speaker": "", "muted": False, "devices": []}
                open_window()
                target = ("pairing" if key == "replace-pairing" else "echo" if key.startswith("echo-")
                          else "confirm" if key.startswith("confirm-") else "settings" if key.startswith("settings")
                          else "health" if key.startswith("health-") else key)

                def close():
                    if target == "echo":
                        app.cancel_talk()
                    else:
                        app.dismiss(target)
                    if target == "confirm":
                        app.dismiss("settings" if key == "confirm-forget" else "pairing")

                return app.tray.popup, close

            steps.extend((mode, key, lambda key=key, fn=fn: dialog(key, fn))
                         for mode in ("light", "dark") for key, fn in opens.items())

        def icon_sample():
            from tkinter import PhotoImage, ttk

            app.tray._dismiss()
            window = app.window("icon-sample", "Notification icons")
            size = loop.theme.px(16)
            for label, health, recording in (("Connected", "green", False), ("Problem", "red", False),
                                             ("Microphone open", "green", True)):
                row = ttk.Frame(window, style="Card.TFrame", padding=loop.theme.px(8))
                row.pack(fill="x", padx=loop.theme.px(16), pady=loop.theme.px(4))
                icon = PhotoImage(master=window, width=size, height=size)
                colors = INK_DARK if loop.theme.mode == "dark" else INK_LIGHT
                pixels = tray_rgba(size, health, recording, colors)
                for index, (red, green, blue, alpha) in enumerate(struct.iter_unpack("BBBB", pixels)):
                    if alpha:
                        icon.put(f"#{red:02x}{green:02x}{blue:02x}", (index % size, index // size))
                mark = ttk.Label(row, image=icon, style="SurfaceCopy.TLabel")
                mark.icon = icon
                mark.pack(side="left", padx=(0, loop.theme.px(10)))
                ttk.Label(row, text=label, style="SurfaceCopy.TLabel").pack(side="left")
            return app.tray.popup, lambda: app.dismiss("icon-sample")

        if interactions and not panel_only:
            more = {
                "actions-hover": lambda: dialog("settings", app.open_settings),
                "actions-pressed": lambda: dialog("settings", app.open_settings),
                "actions-primary-focus": lambda: dialog("settings", app.open_settings),
                "actions-secondary-focus": lambda: dialog("settings", app.open_settings),
                "settings-talk-key-open": lambda: dialog("settings", app.open_settings),
                "settings-microphone-open": lambda: dialog("settings", app.open_settings),
                "settings-voice-agent-open": lambda: dialog("settings-granted", app.open_settings),
                "settings-picker-scrolled": lambda: dialog("settings-granted", app.open_settings),
                "settings-speech-language-open": lambda: dialog("settings-granted", app.open_settings),
                "draft-recipient-open": lambda: dialog("echo-ambiguous", lambda: echo("ambiguous")),
                "panel-row-focus": lambda: panel("connected"),
                "panel-row-hover": lambda: panel("connected"),
                "panel-row-pressed": lambda: panel("connected"),
                "panel-selected-hover": lambda: panel("connected"),
                "panel-mute-focus": lambda: panel("connected"),
                "panel-muted-disabled": lambda: panel("muted-switching"),
                "panel-disclosure-focus": lambda: panel("four-outputs"),
                "panel-pin-hover": lambda: panel("connected"),
                "panel-talk-pressed": lambda: panel("connected"),
                "panel-wake-focus": lambda: panel("connected"),
                "tray-right-click-menu": lambda: panel("speaking"),
                "notification-icons": icon_sample,
            }
            steps.extend((mode, key, show) for mode in ("light", "dark") for key, show in more.items())
        work = iter((mode, key, show) for mode, key, show in steps
                    if not match or re.search(match, f"{key}-{mode}"))

        def take(window, file):
            parts = file.stem.rsplit("-", 1)
            name = parts[0]
            settings_page = app.windows.get("settings")
            if settings_page is not None and hasattr(settings_page, "voice") and settings_page.winfo_viewable():
                voice = settings_page.voice
                if not voice.pref and voice.backend and voice.backend.voice_enabled:
                    voice.mapped()
                    window.update_idletasks()
            if name == "settings-local-controls":
                app.windows["settings"].dialog.scroller.yview_moveto(1.0)
            if name == "settings-voice-unsaved":
                voice = app.windows["settings"].voice
                voice.set(("voice", None), "heart", "bella")
                voice.set(("voice", "codex"), "george", "heart")
            if name == "settings-default-unsaved":
                voice = app.windows["settings"].voice
                voice.set(("voice", None), "heart", "bella")
                voice.dialog.scroller.yview_moveto(0)
            if name in ("settings-preview-active", "settings-preview-error"):
                voice = app.windows["settings"].voice
                if name == "settings-preview-active":
                    app.preview_id = "bella"
                    voice.preview_changed()
                else:
                    from desktop.windows.backend import SettingError
                    from desktop.windows.voice_settings import voice_entries

                    voice.preview_failed(voice_entries(voice.pref)["bella"], SettingError(503, "voice_unavailable"))
            if name == "settings-partial-save":
                from desktop.windows.backend import SettingError

                voice = app.windows["settings"].voice
                voice.saved = ["Default voice: Heart"]
                voice.set(("language", None), "es", "en")
                voice.failed(("language", None), SettingError(403, "forbidden"))
            if name in ("settings-speech", "settings-talk-controls", "settings-shortcut-conflict"):
                settings = app.windows["settings"].dialog
                label = "Speech" if name == "settings-speech" else "Talk key"
                heading = find_control(window, "TButton" if name == "settings-speech" else "TLabel", text=label)
                y = heading.winfo_rooty() - settings.body.winfo_rooty()
                settings.scroller.yview_moveto(y / settings.body.winfo_height())
            if name == "tray-right-click-menu":
                shell = app.tray.shell
                captured = []
                menu = shell.menu
                shell.menu = lambda entries, at=None, **options: captured.append((entries, at, options))
                try:
                    app.tray._right_menu()
                finally:
                    shell.menu = menu
                entries, _at, options = captured[0]
                # Keep the fixture's menu on the same monitor without moving the system pointer.
                at = (window.winfo_rootx() + loop.theme.px(16), window.winfo_rooty() + loop.theme.px(48))
                show = _bind(c.windll.user32, "ShowWindow", w.BOOL, w.HWND, c.c_int)
                # The fixture shell needs a mapped owner to track a menu from this background process.
                shell.place(shell.hwnd, None, at[0] - 1, at[1] - 1, 1, 1, 0x0014)
                show(shell.hwnd, 4)
                try:
                    native_menu_image(lambda: menu(entries, at, **options), file, shell.hwnd,
                                      window_render=window_render)
                finally:
                    show(shell.hwnd, 0)
                return
            picker = {"settings-talk-key-open": "Global talk key", "settings-microphone-open": "Microphone",
                      "settings-voice-agent-open": "Codex", "settings-picker-scrolled": "Codex",
                      "settings-speech-language-open": "Speech language", "draft-recipient-open": "Recipient",
                      "echo-long-recipient-open": "Recipient", "echo-long-recipient-selected": "Recipient"}.get(name)
            if picker:
                field = next(widget for widget in descendants(window) if widget.winfo_class() == "TCombobox"
                             and getattr(widget, "accessible_name", None) == picker)
                field.focus_force()
                if settings_page is not None:
                    settings_page.dialog.reveal(SimpleNamespace(widget=field))
                window.update_idletasks()
                enqueue = loop.after_idle
                loop.after_idle = lambda callback, *args: callback(*args)
                try:
                    field.event_generate("<ButtonPress-1>")
                finally:
                    loop.after_idle = enqueue
                assert app.tray.choice_overlay is not None
                if name == "settings-picker-scrolled":
                    settings_page.dialog.scroller.yview_moveto(1)
                    window.update_idletasks()
                    assert app.tray.choice_overlay is None and settings_page.dialog.scroller.yview()[1] == 1.0
                if name == "echo-long-recipient-selected":
                    choice = app.tray.choice_overlay[0].picker
                    window.update_idletasks()
                    choice.activate(9)
                    choice.see(9)
                    choice.focus_force()
                    choice.event_generate("<Return>")
                    assert field.current() == 9 and field.get().endswith("9"), (field.current(), field.get())
            if name.startswith("actions-"):
                save = find_control(window, "TButton", text="Save")
                cancel = find_control(window, "TButton", text="Cancel")
                if name.endswith("focus"):
                    (save if name == "actions-primary-focus" else cancel).focus_force()
                else:
                    for button in (save, cancel):
                        button.state(["active", "pressed"] if name.endswith("pressed") else ["active"])
            if name == "panel-row-focus":
                app.tray.keyboard_focus = True
                find_control(window, "TRadiobutton", value="test").focus_force()
            if name == "panel-mute-focus":
                find_control(window, "TCheckbutton", style="OutputAction.TCheckbutton").focus_force()
            if name == "panel-disclosure-focus":
                find_control(window, "TButton", style="GroupFooter.TButton").focus_force()
            if name == "panel-pin-hover":
                home = app.tray.pages.home
                home.event_generate("<Enter>", rootx=home.winfo_rootx() + 4, rooty=home.winfo_rooty() + 4)
                window.update_idletasks()
                pin = find_control(window, "TCheckbutton", style="Pin.TCheckbutton")
                assert pin.winfo_ismapped()
                pin.state(["active"])
                attach_tooltip(pin, "Pin panel")
                after = loop.after
                loop.after = lambda _delay, callback: callback()
                try:
                    pin.event_generate("<Enter>", rootx=pin.winfo_rootx() + 4, rooty=pin.winfo_rooty() + 4)
                finally:
                    loop.after = after
            if name == "panel-talk-pressed":
                talk = app.tray.talk_button
                talk.focus_force()
                talk.state(["pressed"])
                talk.repaint_press()
            if name == "panel-wake-focus":
                find_control(window, "TCheckbutton", style="Wake.TCheckbutton").focus_force()
            if name in ("panel-row-hover", "panel-row-pressed", "panel-selected-hover"):
                from tkinter import Canvas

                key = "studio" if name == "panel-selected-hover" else "test"
                row = find_control(window, "TRadiobutton", value=key)
                canvas = next(child for child in row.winfo_children() if isinstance(child, Canvas))
                canvas.event_generate("<Enter>")
                if name == "panel-row-pressed":
                    canvas.event_generate("<ButtonPress-1>", x=20, y=15)
            screenshot(window, file, window_render=window_render)

        def next_window():
            try:
                mode, file, show = next(work)
            except StopIteration:
                app.quit()
                return
            try:
                loop.tk_root()
                loop.theme.read = lambda: (mode, theme.LIGHT if mode == "light" else theme.DARK)
                theme_changed = loop.theme.refresh()
                if dpi:
                    loop.theme.update_dpi = lambda _window: False
                    theme_changed = loop.theme.set_dpi(dpi) or theme_changed
                if theme_changed and hasattr(app.tray, "refresh_theme"):
                    app.tray.refresh_theme()
                window, close = show()
                window.update_idletasks()
                delay = 350
                target = output / f"{file}-{mode}.png"
                if file == "health-read-aloud-unconfirmed":
                    loop.after(delay, lambda: read_aloud_failure(window, close, target))
                elif file == "settings-save-error":
                    loop.after(delay, lambda: failed_save(window, close, target))
                elif file == "health-reconnected":
                    app.event("disconnect", None)
                    app.event("state", dict(app.state, you=app.device))
                    loop.after(delay, lambda: save(window, close, target))
                else:
                    loop.after(delay, lambda: save(window, close, target))
            except Exception as exc:
                failed(exc)

        def read_aloud_failure(window, close, file):
            from desktop.windows.backend import BackendError

            def failed_digest(*_args):
                raise BackendError("Couldn't confirm.")

            digest = backend.digest
            backend.digest = failed_digest
            try:
                find_control(window, "TButton", text="Read aloud").invoke()
                loop.after(150, lambda: save(window, close, file))
            except Exception as exc:
                failed(exc)
            finally:
                backend.digest = digest

        def failed_save(window, close, file):
            from desktop.windows.backend import BackendError

            try:
                voice = app.windows["settings"].voice
                voice.set(("language", None), "es", "en")
                voice.failed(("language", None), BackendError())
                loop.after(150, lambda: save(window, close, file))
            except Exception as exc:
                failed(exc)

        def save(window, close, file, retries=2):
            try:
                take(window, file)
                if file.stat().st_size < 3000 and retries and not file.name.startswith("tray-right-click-menu"):
                    loop.after(180, lambda: save(window, close, file, retries - 1))
                    return
                close()
                print(file, flush=True)
                next_window()
            except RuntimeError as exc:
                if retries and "covered" in str(exc):
                    area = app.tray.shell.work_area(window.winfo_rootx(), window.winfo_rooty())
                    if area:
                        x = (area.left + 24 if retries == 2 else area.right - window.winfo_width() - 24)
                        app.tray.shell.move(window, x, area.top + 48)
                    window.lift()
                    window.focus_force()
                    loop.after(220, lambda: save(window, close, file, retries - 1))
                else:
                    failed(exc)
            except Exception as exc:
                failed(exc)

        def failed(exc):
            failures.append(exc)
            app.quit()

        try:
            loop.after(50, next_window)
            loop.run()
        finally:
            if not app.closed:
                app.quit()
        if failures:
            raise failures[0]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--panel-only", action="store_true")
    parser.add_argument("--dpi", type=int, help="Render the fixture at a fixed layout DPI without changing Windows settings.")
    parser.add_argument("--review-set", action="store_true", help="Capture connected, microphone open and pending panels.")
    parser.add_argument("--match", help="Capture only fixture names matching this expression.")
    parser.add_argument("--interactions", action="store_true", help="Include control states and actual popup menus.")
    parser.add_argument("--window-render", action="store_true", help="Render only fixture-owned native windows.")
    args = parser.parse_args()
    run(args.output, args.panel_only, args.dpi, args.review_set, args.match, args.interactions, args.window_render)
