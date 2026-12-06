"""Panel state and actual Tk row checks without a hub or a tray icon."""
from copy import deepcopy
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from desktop.windows import panel
from desktop.windows.app import App
from test_windows_diagnostics import BASE_STATE, mutations
from test_windows_voice_remote import voice_row


@pytest.mark.parametrize("dpi", [96, 144])
@pytest.mark.parametrize("devices", [3, 8])
def test_live_output_notices_scroll_without_replacing_controls(tk_root, tmp_path, monkeypatch, dpi, devices):
    from tkinter import ttk

    from desktop.windows.theme import LIGHT, Theme
    from tools.perf.windows_tray_evidence import descendants
    from test_windows_tray import make_tray

    _, root, _ = make_tray(monkeypatch)
    root.tk_root.return_value = tk_root
    root.hotkeys = {}
    root.theme = styles = Theme(tk_root, read=lambda: ("light", LIGHT))
    styles.set_dpi(dpi)
    app = App(root, tmp_path / "tray.json", {}, Mock(push_enabled=True), "pc", "", smoke=True)
    app.wake_available = lambda: True
    tray = app.tray
    try:
        tray.ensure_panel()
        tray.popup, tray.presenting = tk_root, True
        app.reachable = True
        app.state = dict(speaker="pc", muted=False, devices=[
            dict(id=key, name=key, online=True) for key in ("pc", *(f"speaker-{i}" for i in range(devices - 1)))])
        tray.output_expanded = devices == 8
        height_limit = styles.px(1000)
        tray.panel_limits = lambda: (styles.px(408), height_limit)
        tray.paint_top()
        home = tray.pages.home
        tk_root.geometry(f"{styles.px(408)}x{styles.px(560)}")
        tk_root.deiconify()
        tk_root.update()
        # Speaker output lives in the bottom bar with an upward floating popup.
        assert home.speaker_button is not None and home.speaker_popup is not None
        assert not home.speaker_popup.winfo_ismapped()
        tray.toggle_speaker_output()
        tray.paint_top()
        home = tray.pages.home
        tk_root.update()
        assert home.speaker_popup.winfo_ismapped()
        speaker_rows = [w for w in descendants(home.speaker_popup) if w.winfo_class() == "TRadiobutton"]
        assert len(speaker_rows) == (8 if devices == 8 else 3)
        tray.collapse_speaker_output()
        tray.paint_top()
        home = tray.pages.home
        tk_root.update()
        assert not home.speaker_popup.winfo_ismapped()

        view = home.output_viewport
        tk_root.geometry(f"{styles.px(408)}x{styles.px(260)}")
        tk_root.update()
        chrome = tk_root.winfo_height() - view.winfo_height()
        body = view.nametowidget(view.itemcget(view.find_all()[0], "window"))
        # Constrain viewport slightly above minimum body height so notices trigger scrolling cleanly.
        height_limit = chrome + body.winfo_reqheight() + styles.px(4)
        tk_root.geometry(f"{styles.px(408)}x{height_limit}")
        tk_root.update()
        view_width = view.winfo_width()
        assert not any(isinstance(widget, ttk.Scrollbar) for widget in view.master.winfo_children())
        talk = tray.talk_button
        wake = next(widget for widget in descendants(home) if isinstance(widget, ttk.Checkbutton)
                    and "Wake phrase" in widget.cget("text"))
        talk.focus_force()
        tk_root.update()
        monkeypatch.setattr(app, "talk_destination", lambda _target: "To Codex · Audio check")
        tray.paint_top()
        assert tray.talk_button is talk and home.output_viewport is view
        assert talk.accessible_name.endswith("To Codex · Audio check")
        assert view.yview() == (0.0, 1.0)
        top = view.canvasy(0)
        height_before = int(view.cget("scrollregion").split()[3])
        notes = {"speaker": "Couldn't confirm. Showing what the hub reports.",
                 "mute": "Couldn't confirm. Couldn't reach the hub.",
                 "skip": "Couldn't confirm the skip."}
        for count in (1, 2, 3, 2, 1, 0):
            app.output_notes = dict(list(notes.items())[:count])
            tray.paint_top()
            tk_root.update_idletasks()
            assert home.output_viewport is view and tray.talk_button is talk
            assert tk_root.focus_get() is talk
            assert view.winfo_width() == view_width
            height = int(view.cget("scrollregion").split()[3])
            if count:
                assert height > height_before and height > view.winfo_height()
            else:
                assert height == height_before
                assert height <= view.winfo_height()
            assert abs(view.canvasy(0) - top) <= 1
        app.output_notes = notes
        tray.paint_top()
        tk_root.update_idletasks()
        wake.event_generate("<MouseWheel>", delta=-60)
        assert view.canvasy(0) == top
        wake.event_generate("<MouseWheel>", delta=-60)
        tk_root.update_idletasks()
        assert view.canvasy(0) > top
        view.yview_moveto(0)
        tk_root.update_idletasks()
        assert wake.winfo_rooty() + wake.winfo_height() > view.winfo_rooty() + view.winfo_height()
        wake.focus_force()
        tk_root.update()
        assert wake.winfo_rooty() + wake.winfo_height() <= view.winfo_rooty() + view.winfo_height()
    finally:
        tray.popup = None
        app.quit()
        styles.close()


def test_panel_hides_unavailable_actions_and_shows_phone_counts():
    values = dict(paired=True, state=BASE_STATE, device="fixture", talk=True, counts=BASE_STATE)
    online = panel.panel_model(reachable=True, **values)
    assert online["connection"] == "Connected" and online["talk"]
    assert online["pending_icons"] == ("Warning", "Lock")
    offline = panel.panel_model(reachable=False, **values)
    assert not offline["talk"] and not offline["pending"] and not offline["devices"]


@pytest.mark.parametrize("dpi", [96, 144])
def test_home_keeps_its_size_and_footer_through_updates_and_work_area_changes(tk_root, tmp_path, monkeypatch, dpi):
    from tkinter import ttk
    from desktop.windows.theme import LIGHT, Theme
    from tools.perf.windows_tray_evidence import descendants
    from test_windows_tray import make_tray

    _, root, shell = make_tray(monkeypatch)
    root.tk_root.return_value = tk_root
    root.hotkeys = {}
    styles = root.theme = Theme(tk_root, read=lambda: ("light", LIGHT))
    styles.set_dpi(dpi)
    app = App(root, tmp_path / "tray.json", {}, Mock(push_enabled=True), "pc", "", smoke=True)
    app.wake_available = lambda: False
    tray = app.tray
    tray.ensure_panel()
    tray.popup, tray.presenting, tray.pinned = tk_root, True, False
    shell.resize.side_effect = lambda window, w, h, *args, **kwargs: window.geometry(f"{w}x{h}")
    height_limit = styles.px(700)
    tray.panel_limits = lambda: (styles.px(408), height_limit)
    rows = [dict(id=key, name=key, online=True) for key in ("pc", "Mac", "iPhone")]
    try:
        for limit in (700, 300, 700):
            height_limit = styles.px(limit)
            frame_sizes = []
            for connected, speaking, devices in ((True, False, rows), (True, True, rows),
                                                  (False, False, []), (True, False, rows[:1])):
                app.reachable = connected
                app.state = dict(speaker="pc", muted=False, devices=devices,
                                 speaking={"active": True} if speaking else {})
                tray.paint_top()
                if not tk_root.winfo_ismapped():
                    tray.fit_panel()
                    tk_root.deiconify()
                tk_root.update()
                tray.fit_visible_panel(tk_root)
                tk_root.update()
                home = tray.pages.home
                view = home.output_viewport
                frame_sizes.append((tk_root.winfo_width(), tk_root.winfo_height()))
                assert tk_root.winfo_height() <= height_limit
                for name in ("Settings", "Health"):
                    button = next(w for w in descendants(home) if isinstance(w, ttk.Button)
                                  and w.cget("text") == name)
                    assert button.winfo_ismapped() and button.winfo_height() == button.winfo_reqheight()
                    assert str(button.cget("compound")) == "image"
                    if name == "Settings":
                        settings_left = button.winfo_rootx()
                    else:
                        assert 0 <= settings_left - (button.winfo_rootx() + button.winfo_width()) <= styles.px(5)
                    assert (view.winfo_rooty() + view.winfo_height() <= button.winfo_rooty()
                            and button.winfo_rooty() + button.winfo_height()
                            <= tk_root.winfo_rooty() + tk_root.winfo_height())
                assert not any(isinstance(w, ttk.Scrollbar) for w in view.master.winfo_children())
                assert (view.yview() != (0.0, 1.0)) == (
                    int(view.cget("scrollregion").split()[3]) > view.winfo_height()
                )
            assert len(set(frame_sizes)) == 1
            assert frame_sizes[0] == (styles.px(408), styles.px(min(limit, 560)))
        # Pinned mode hides the footer completely while preserving the same panel size.
        tray.pinned = True
        tray.rendered = None
        tray.paint_top()
        tk_root.update()
        assert not any(isinstance(w, ttk.Button) and w.cget("text") in ("Settings", "Health")
                       for w in descendants(tray.pages.home))
    finally:
        tray.popup = None
        app.quit()
        styles.close()


def test_header_uses_the_static_silhouette_at_each_display_scale(tk_root):
    from io import BytesIO
    from PIL import Image
    from desktop.windows.icon import silhouette_image
    from desktop.windows.theme import DARK, Theme

    styles = Theme(tk_root, read=lambda: ("dark", DARK), accent_colors=True)
    try:
        styles.prepare_panel()
        for dpi in (96, 120):
            styles.set_dpi(dpi)
            mark = styles.images["Mark"]
            for step in (0, 6, 12):
                assert styles.portrait(68, step) is not mark
            styles.draw_mark()
            assert styles.images["Mark"] is mark
            data = tk_root.tk.call(str(mark), "data", "-format", "png")
            size = styles.px(25)
            with Image.open(BytesIO(data)) as rendered:
                assert rendered.convert("RGBA").tobytes() == silhouette_image(size).tobytes()
    finally:
        styles.close()


def test_playback_heading_shows_only_the_selected_laptops_actual_thread(tk_root, monkeypatch):
    from dataclasses import replace
    from tkinter import ttk
    from desktop.windows import playback_meter, playback_motion
    from desktop.windows.theme import DARK, Theme

    # Rebuilding Home in a quiet interval must preserve the title on its first paint.
    frame = playback_meter.PlaybackFrame((0.,) * 4, "The thread being read", "codex", "heart")
    reader = Mock()
    reader.read.return_value = frame
    monkeypatch.setattr(playback_meter, "PlaybackReader", lambda _path: reader)
    now = [100.]
    monkeypatch.setattr(playback_motion, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(playback_motion, "_allows_motion", lambda: True)
    styles = Theme(tk_root, read=lambda: ("dark", DARK))
    styles.set_dpi(96)
    tk_root.geometry("408x560")
    home = ttk.Frame(tk_root)
    home.pack(fill="both", expand=True)
    tray = SimpleNamespace(root=SimpleNamespace(theme=styles), popup=tk_root, last_spoken_frame=None,
                           controller=SimpleNamespace(smoke=False, device="pc", voice_names={"heart": "Heart"},
                                                      invoke_talk=Mock(), bind_tap=Mock(), portrait_unavailable=Mock(),
                                                      cancel_talk=Mock()),
                           pages=SimpleNamespace(sheet=None, current=home, home=home))
    state = {"speaker": "pc", "devices": [{"id": "pc", "online": True}, {"id": "mac", "online": True}]}
    model = panel.panel_model(paired=True, reachable=True, state=state, device="pc")
    model.update(opening=False, transcribing=False, capture_label="", target="To Claude · Unrelated thread")
    heading = panel.PlaybackHeading(tray, home, model)
    try:
        tk_root.update_idletasks()
        title_height = heading.title_row.winfo_reqheight()
        heading.attach(home)
        tk_root.update_idletasks()
        assert heading.title_row.winfo_reqheight() == title_height
        assert heading.status.cget("text") == "Now speaking"
        assert heading.title.accessible_name == frame.title and heading.detail.cget("text") == ""
        assert heading.mark.winfo_manager() == "pack"
        # The final meter frame settles in place even if the hub's playing flag lags.
        lights = heading.lights
        tk_root.deiconify()
        tk_root.update_idletasks()
        lights.refresh()
        heading.update(dict(model, playing=True))
        reader.read.return_value = None
        lights.refresh()
        now[0] += 1.
        lights.refresh()
        assert heading.status.cget("text") == "Last spoken"
        assert heading.title.accessible_name == frame.title and heading.detail.cget("text") == ""
        assert not heading.mark.winfo_manager()
        heading.update(model)
        assert heading.status.cget("text") == "Last spoken"
        reader.read.return_value = replace(frame, title="A different thread")
        lights.refresh()
        assert heading.title.accessible_name == "A different thread" and heading.status.cget("text") == "Now speaking"
        heading.update(dict(model, speaker_id="mac"))
        # Idle and connected: no "Ready" word and no voice or device name; the stack folds to the wave.
        assert heading.status.cget("text") == "" and heading.title.cget("text") == ""
        assert heading.detail.cget("text") == "" and not heading.mark.winfo_manager()
        assert heading.collapsed and not heading.tag.winfo_manager() and not heading.title_row.winfo_manager()
        heading.update(dict(model, muted=True))
        assert heading.title.accessible_name == "Speaker muted" and not heading.mark.winfo_manager()
        recording = dict(model, mic=True, capture_target="To Codex · Budget app", capture_label="Codex · Budget app")
        heading.update(recording)
        assert heading.recipient.cget("text") == "To Codex · Budget app"
        assert heading.detail.cget("text") == ""
        heading.update(dict(recording, capture_label="Recording limit approaching"))
        assert heading.recipient.cget("text") == "To Codex · Budget app"
        assert heading.detail.cget("text") == "Recording limit approaching"
    finally:
        heading.lights.close()
        home.destroy()
        styles.close()


def test_picker_is_themed_marks_current_choice_and_selects_by_keyboard(tk_root, monkeypatch):
    from tkinter import ttk

    from desktop.windows.theme import DARK, Theme
    from test_windows_tray import make_tray

    tray, root, shell = make_tray(monkeypatch)
    root.theme = Theme(tk_root, read=lambda: ("dark", DARK))
    root.after_idle.side_effect = lambda run: run()
    tray.popup = tk_root
    tray.pages = SimpleNamespace(sheet=None)
    field = ttk.Combobox(tk_root, values=("English", "Spanish"), state="readonly")
    field.accessible_name = "Speech language"
    field.pack(pady=40)
    field.current(1)
    tk_root.geometry("408x260")
    tk_root.deiconify()
    tk_root.update()
    try:
        tray.dropdown(field, [("English", lambda: field.current(0)), ("Spanish", lambda: field.current(1))])
        frame, _ = tray.choice_overlay
        choice = next(w for w in frame.winfo_children() if w.winfo_class() == "Listbox")
        assert choice.cget("background") == DARK["card"]
        assert choice.get(0).strip() == "English" and choice.get(1) == "✓ Spanish"
        assert choice.curselection() == (1,)
        tray.controller.pause_auto_send.assert_called_once()
        shell.menu.assert_not_called()
        choice.focus_force()
        tk_root.update()
        choice.event_generate("<Up>")
        choice.event_generate("<Return>")
        assert field.current() == 0 and tray.choice_overlay is None
        assert tk_root.focus_get() is field
        field.accessible_name = "Recipient"
        field.recipient_names = ("Thread A on this PC", "Thread B on this PC")
        tray.dropdown(field, [("Codex · " + "W" * 200 + " · …thread-a", lambda: None),
                              ("Codex · " + "W" * 200 + " · …thread-b", lambda: None)])
        frame, _ = tray.choice_overlay
        choice = next(w for w in frame.winfo_children() if w.winfo_class() == "Listbox")
        assert choice.get(0).endswith(" · …thread-a")
        assert choice.get(1).endswith(" · …thread-b")
        other = ttk.Button(tk_root, text="Another control")
        other.place(x=8, y=8)
        tk_root.update()
        other.focus_force()
        tray._check_focus(tk_root)
        assert tray.choice_overlay is None and tk_root.focus_get() is other
    finally:
        tray.close_dropdown()
        tk_root.withdraw()
        root.theme.close()


def test_focused_talk_has_a_pressed_fill_and_keeps_its_focus_ring(tk_root):
    from tkinter import ttk

    from desktop.windows.theme import DARK, LIGHT, Theme

    palette = LIGHT
    styles = Theme(tk_root, read=lambda: ("light" if palette is LIGHT else "dark", palette))
    try:
        for palette in (LIGHT, DARK):
            styles.refresh()
            styles.prepare_panel()
            styles.prepare_capture()
            art = styles.images["Talk focused press"]
            center = art.width() // 2
            assert bytes(art.get(center, art.height() // 2)).hex() == palette["talk_press"][1:].lower()
            assert bytes(art.get(center, 0)).hex() == palette["focus"][1:].lower()
        app = App.__new__(App)
        app.tray = SimpleNamespace(passive=False)
        app.press_talk, app.release_talk = Mock(), Mock()
        talk = ttk.Button(tk_root, text="Tap to talk", style="Talk.TButton")
        talk.pack()
        app.bind_tap(talk)
        tk_root.deiconify()
        talk.focus_force()
        tk_root.update()
        for kind, press, release in (("pointer", "<ButtonPress-1>", "<ButtonRelease-1>"),
                                      ("key", "<KeyPress-space>", "<KeyRelease-space>")):
            talk.event_generate(press, time=1240)
            assert talk.instate(["focus", "pressed"])
            app.press_talk.assert_called_with(talk, kind=kind, event_tick=1240)
            talk.event_generate(release, time=1305)
            assert talk.instate(["focus", "!pressed"])
            app.release_talk.assert_called_with(talk, kind=kind, event_tick=1305)
    finally:
        tk_root.withdraw()
        styles.close()


def test_right_menu_omits_unavailable_actions_and_starts_with_open():
    app = App.__new__(App)
    app.backend, app.reachable, app.state = Mock(), False, {}
    app.windows = {}
    app.tray, app.talk = Mock(popup=None, pinned=False), Mock(capture=None, pending=None)
    items = app.quick_menu()
    # Mute/Skip are omitted while disconnected, but Threads and Needs attention stay
    # visible whenever this PC is paired, so a brief disconnect never hides the only
    # way to reach them.
    assert [item[0] for item in items] == [
        "Open Hearwire", None, "Threads", "Needs attention", "Settings", "Health", None, "Quit Hearwire"
    ]
    # With the panel on screen, the tray can pin it, and unpin or hide it when it passes clicks through.
    app.tray.popup = object()
    items = app.quick_menu()
    assert items[2] == ("Pin panel", app.tray.toggle_pin, False)
    app.tray.pinned = True
    items = app.quick_menu()
    assert items[2] == ("Pin panel", app.tray.toggle_pin, True)
    assert items[3] == ("Hide Hearwire", app.tray.close_panel)
    app.tray.popup, app.tray.pinned = None, False
    app.reachable, app.state, app.talk.capture = True, {"muted": True}, object()
    items = app.quick_menu()
    assert items[0] == ("Open Hearwire", app.show_running)
    assert items[1] == ("Cancel voice capture", app.cancel_talk)
    assert [item[0] for item in items[2:]] == [None, "Quit Hearwire"]
    app.talk.capture = None
    assert app.quick_menu()[1][:3:2] == ("Mute", True)
    app.windows["confirm"] = object()
    assert [item[0] for item in app.quick_menu()] == ["Open Hearwire", None, "Quit Hearwire"]


def test_home_target_requires_latest_scoped_playback_receipt(monkeypatch, tmp_path):
    from desktop.windows import app as module

    monkeypatch.setattr(module, "Tray", Mock())
    backend = Mock(push_enabled=True)
    app = App(Mock(hotkeys={}), tmp_path / "tray.json", {}, backend, "pc", "", smoke=True)
    app.wake_available = lambda: False
    app.submit = Mock()
    ack = {"device": "pc", "origin": "pc", "thread": "second"}
    card = dict(ack, name="Work\u202e", agent="Codex", route="t3")
    session = dict(card, thread="first")
    state = {"you": "pc", "recent": [session]}
    try:
        app.event("state", state)
        app.event("line", ack)
        app.event("spoken", dict(ack, device="other"))
        app.event("spoken", dict(ack, origin="other"))
        app.event("spoken", dict(ack, thread=None))
        assert app.panel_data()["target"] == ""
        app.submit.assert_not_called()

        app.event("spoken", dict(ack, thread="first"))
        _, load, previous, _ = app.submit.call_args.args
        assert load is backend.sessions
        app.event("spoken", ack)
        _, _, latest, _ = app.submit.call_args.args
        previous([session])
        assert app.talk_target() is None
        latest([session, dict(card, online=False), dict(card, origin="other")])
        assert app.talk_target() is None
        app.refresh_recipients()
        _, _, latest, _ = app.submit.call_args.args
        latest([session, card])
        assert app.talk_target() is card
        assert app.panel_data()["target"] == "To Codex · Work"
        app.event("sessions", {"origin": "pc"})
        _, _, latest, _ = app.submit.call_args.args
        latest([dict(card, online=False)])
        assert app.talk_target() is None and app.panel_data()["no_recipients"]

        app.event("disconnect", "Offline")
        latest([card])
        assert app.talk_target() is None
    finally:
        app.quit()


def test_recipient_labels_distinguish_the_ends_of_long_legal_ids():
    app = App.__new__(App)
    target = {"origin": "x" * 119, "agent": "Codex", "name": "Work", "machine": "PC"}
    labels = app.recipient_labels([dict(target, thread="a" * 198 + tail) for tail in ("b", "c")])
    assert labels == ["Codex · Work · PC · …b", "Codex · Work · PC · …c"]


def test_default_voice_updates_home_with_settings_closed_and_is_cached_per_pairing(monkeypatch, tmp_path):
    from desktop.windows import app as module
    from desktop.windows.backend import load_settings

    monkeypatch.setattr(module, "Tray", Mock(return_value=Mock(popup=None)))
    config = tmp_path / "tray.json"
    backend = Mock(push_enabled=True, voice_enabled=True)
    backend.voice_catalog.return_value = {"default": "george", "by_agent": {}, "voices": [
        voice_row("george", "George\u202e"), voice_row("heart")]}
    app = App(Mock(hotkeys={}), config, {"mode": "remote", "voice_display_name": "Clara"},
              backend, "pc", "", smoke=True)
    app.wake_available = lambda: False
    app.submit = lambda _pool, read, done, _failed=None: done(read())
    app.start_backend = lambda: None
    try:
        assert app.panel_data()["default_voice_name"] == "Clara"
        app.event("state", {"you": "pc", "speaking": {"origin": "pc", "voice": "heart"}})
        app.event("voices", {})
        assert app.panel_data()["default_voice_name"] == "George"
        assert app.panel_data()["playback_voice_name"] == "Heart"
        assert load_settings(config)["voice_display_name"] == "George"
        app.state["speaking"] = {"origin": "other", "voice": "heart"}
        assert app.panel_data()["playback_voice_name"] == "George"
        backend.voice_catalog.return_value = {"default": "heart", "by_agent": {}, "voices": [voice_row("heart", "\u202e\n")]}
        app.event("voices", {})
        assert load_settings(config)["voice_display_name"] == "George"
        app.activate({}, None, "pc")
        assert app.panel_data()["default_voice_name"] == "Bella"
    finally:
        app.quit()


@pytest.mark.parametrize("mode", ["idle", "muted", "speaking"])
def test_voice_event_updates_home_in_place_at_fixed_size(tk_root, tmp_path, monkeypatch, mode):
    import time

    from desktop.windows import theme
    from tools.perf.windows_tray_evidence import descendants
    from test_windows_tray import make_tray

    _, root, _ = make_tray(monkeypatch)
    root.tk_root.return_value = tk_root
    root.hotkeys = {}
    root.theme = styles = theme.Theme(tk_root, read=lambda: ("light", theme.LIGHT))
    styles.set_dpi(144)
    backend = Mock(push_enabled=True, voice_enabled=True)
    catalogue = {"default": "george", "by_agent": {}, "voices": [voice_row("george")]}
    backend.voice_catalog.side_effect = lambda: catalogue
    app = App(root, tmp_path / "tray.json", {}, backend, "fixture", "", smoke=True)
    app.wake_available = lambda: True
    app.submit = lambda _pool, read, done, _failed=None: done(read())
    tray = app.tray
    try:
        tray.ensure_panel()
        tray.popup, tray.presenting = tk_root, True
        state = {"you": "fixture", "speaker": "fixture", "muted": mode == "muted",
                 "devices": [{"id": "fixture", "name": "Desk", "online": True}]}
        if mode == "speaking":
            state["speaking"] = {"active": True, "until": time.time() + 10}
        app.event("state", state)
        tray.paint_top()
        home = tray.pages.home
        rows = list(descendants(home))
        # The panel never names the voice: the detail row is only the brand and OS icons.
        assert not any(getattr(w, "accessible_name", "") in ("Bella · Desk", "Bella") for w in rows)
        title_text = {"idle": None, "muted": "Speaker muted", "speaking": "Voice playback"}[mode]
        title = next((w for w in rows if getattr(w, "accessible_name", "") == title_text), None) if title_text else None
        wake = next(w for w in rows if w.winfo_class() == "TCheckbutton" and "Wake phrase" in w.cget("text"))
        assert wake.cget("text") == "Wake phrase: “Hey Bella”"
        mute = next(w for w in rows if getattr(w, "focus_key", "") == "mute")
        tk_root.update_idletasks()
        dimensions = (home.winfo_reqwidth(), home.winfo_reqheight(), home.output_viewport.winfo_reqheight())

        app.event("voices", {"default": "george"})
        tray.paint_top()
        assert not any("George" in str(getattr(w, "accessible_name", "")) for w in descendants(home))
        assert title is None or title.cget("text") == title_text
        assert mute.cget("text") == ("Unmute" if mode == "muted" else "Mute")
        assert app.quick_menu()[1][0] == "Mute"

        catalogue["voices"][0]["name"] = "G\u202e\x00\n\x1b" + "W" * 200
        app.event("voices", {"default": "george"})
        tray.paint_top()
        tk_root.update_idletasks()
        assert len(app.default_voice_name) == 40
        assert app.default_voice_name.startswith("G    W")
        assert dimensions == (home.winfo_reqwidth(), home.winfo_reqheight(), home.output_viewport.winfo_reqheight())
        assert set(rows) == set(descendants(home))

        app.event("disconnect", None)
        tray.paint_top()
        values = [(str(w.cget("text")) if "text" in w.keys() else "") + " " + getattr(w, "accessible_name", "")
                  for w in descendants(home)]
        assert not any(" is muted" in text or " is speaking" in text for text in values)
        assert not any(app.default_voice_name in text for text in values)
        assert any("Waiting for the hub…" in text for text in values)
    finally:
        tray.popup = None
        app.quit()
        styles.close()


def test_native_accessibility_exposes_names_roles_and_checked_state(tk_root):
    import ctypes as c
    from ctypes import wintypes as w
    from tkinter import ttk
    from desktop.windows.accessibility import Accessibility, CLIENT, Guid, Variant, method
    from desktop.windows.tray import _bind

    root = tk_root
    annotations = Accessibility()
    try:
        button = ttk.Button(root, text="Talk to Preview")
        switch = ttk.Checkbutton(root, text="Hey Bella")
        switch.state(["selected"])
        field = ttk.Entry(root, show="*")
        field.accessible_name = "Pairing link or code"
        field.insert(0, "fixture-secret")
        group = ttk.Frame(root)
        group.accessible_name = "Bella speaks on"
        annotations.tree(root)
        query = _bind(c.windll.oleacc, "AccessibleObjectFromWindow", c.c_long,
                      w.HWND, w.DWORD, c.POINTER(Guid), c.POINTER(c.c_void_p))
        free = _bind(c.windll.oleaut32, "SysFreeString", None, c.c_void_p)
        iid = Guid.parse("618736e0-3c3d-11cf-810c-00aa00389b71")
        for widget, name, role, expected in (
                (button, "Talk to Preview", 0x2B, 0x100000),
                (switch, "Hey Bella", 0x2C, 0x100010),
                (field, "Pairing link or code", 0x2A, 0x20100000),
                (group, "Bella speaks on", 0x14, 0)):
            accessible = c.c_void_p()
            assert query(widget.winfo_id(), CLIENT, c.byref(iid), c.byref(accessible)) == 0
            try:
                label = c.c_void_p()
                assert method(accessible, 10, c.c_long, Variant, c.POINTER(c.c_void_p))(
                    accessible, Variant(3), c.byref(label)) == 0
                try:
                    assert c.wstring_at(label) == name
                finally:
                    free(label)
                for slot, value in ((13, role), (14, expected)):
                    result = Variant()
                    assert method(accessible, slot, c.c_long, Variant, c.POINTER(Variant))(
                        accessible, Variant(3), c.byref(result)) == 0
                    assert result.kind == 3 and result.value == value
            finally:
                method(accessible, 2, w.ULONG)(accessible)
    finally:
        for widget in root.winfo_children():
            widget.destroy()
        annotations.close()


def test_leaving_an_unconfirmed_review_drops_the_draft(tk_root, tmp_path, monkeypatch):
    import time

    from desktop.windows import theme
    from desktop.windows.backend import load_settings
    from desktop.windows.smoke import FakeBackend, TARGET
    from desktop.windows.talk import DeliveryResult
    from tools.perf.windows_tray_evidence import find_control
    from test_windows_tray import make_tray

    _, root, _ = make_tray(monkeypatch)
    root.tk_root.return_value = tk_root
    root.hotkeys = {}
    root.theme = styles = theme.Theme(tk_root, read=lambda: ("light", theme.LIGHT))
    config = tmp_path / "tray.json"
    app = App(root, config, {}, FakeBackend(), "smoke", "", smoke=True)
    try:
        app.tray.ensure_panel()
        app.tray.popup, app.tray.presenting = tk_root, True
        app.reachable = True
        result = {"verdict": "send", "message": "Check the tests", "candidates": [TARGET]}
        app.talk.draft = (result, None, time.monotonic() + 30, None)
        app.talk.delivery_phase = "unknown"
        app.talk.delivery_result = DeliveryResult("unknown")
        app.echo(result)
        app.open_settings()
        settings = app.windows["settings"]
        find_control(settings, "TCheckbutton", text="Notify when a message is delivered").invoke()
        find_control(settings, "TButton", text="Save").invoke()
        assert load_settings(config)["notifications"] is True
        assert app.talk.draft is None and app.talk.send_request is None
        assert "echo" not in app.windows
    finally:
        app.tray.popup = None
        app.quit()
        styles.close()


def test_appearance_picker_saves_and_cancel_preserves_preference(tk_root, tmp_path, monkeypatch):
    from desktop.windows import theme
    from desktop.windows.backend import load_settings
    from desktop.windows.loop import MessageLoop
    from desktop.windows.smoke import FakeBackend
    from tools.perf.windows_tray_evidence import find_control
    from test_windows_tray import make_tray

    _, root, _ = make_tray(monkeypatch)
    root.tk_root.return_value = tk_root
    root.hotkeys = {}
    root.theme = styles = theme.Theme(tk_root, read=lambda: ("light", theme.LIGHT))
    root.refresh_theme.side_effect = lambda: MessageLoop.refresh_theme(root)
    config = tmp_path / "tray.json"
    app = App(root, config, {}, FakeBackend(), "smoke", "", smoke=True)
    try:
        app.tray.ensure_panel()
        app.tray.popup, app.tray.presenting = tk_root, True
        for choice, action in (("Dark", "Save"), ("Light", "Cancel")):
            app.open_settings()
            page = app.windows["settings"]
            picker = find_control(page, "TCombobox", values=("System", "Light", "Dark"))
            assert picker.get() == ("System" if action == "Save" else "Dark")
            picker.set(choice)
            find_control(page, "TButton", text=action).invoke()
            assert load_settings(config)["appearance"] == "dark"
            assert root.theme.mode == "dark"
    finally:
        app.tray.popup = None
        app.quit()
        styles.close()


def test_saving_and_hydrating_settings_preserves_the_unshown_saved_microphone(tk_root, tmp_path, monkeypatch):
    from desktop.windows import app as module, theme
    from desktop.windows.backend import load_settings
    from desktop.windows.smoke import FakeBackend
    from tools.perf.windows_tray_evidence import find_control
    from test_windows_tray import make_tray

    monkeypatch.setattr(module, "startup_status", lambda _path: (False, False))
    _, root, _ = make_tray(monkeypatch)
    root.tk_root.return_value = tk_root
    root.hotkeys = {}
    root.theme = styles = theme.Theme(tk_root, read=lambda: ("light", theme.LIGHT))
    config = tmp_path / "tray.json"
    app = App(root, config, {"microphone": "saved-input"}, FakeBackend(), "smoke", "", smoke=True)
    app.smoke = False
    app.wasapi_inputs = lambda: {"Headset": "saved-input"}
    app.submit = Mock()
    try:
        app.tray.ensure_panel()
        app.tray.popup, app.tray.presenting = tk_root, True
        app.reachable = True
        app.open_settings()
        settings = app.windows["settings"]
        find_control(settings, "TCheckbutton", text="Notify when a message is delivered").invoke()
        find_control(settings, "TButton", text="Save").invoke()
        assert load_settings(config)["microphone"] == "saved-input"
        app.open_settings()
        settings = app.windows["settings"]
        _, list_devices, load, _ = app.submit.call_args.args
        load(list_devices())
        assert not settings.voice.local_pending()
        field = find_control(settings, "TCombobox", values=("System default", "Headset"))
        assert field.get() == "Headset"
    finally:
        app.tray.popup = None
        app.quit()
        styles.close()


def test_fitted_recipient_choices_distinguish_same_visible_prefix(tk_root):
    from desktop.windows.theme import DARK, Theme

    app = App.__new__(App)
    styles = Theme(tk_root, read=lambda: ("dark", DARK))
    try:
        rows = [dict(origin="pc", thread=f"thread-{tail}", name="W" * 113 + tail, machine="Desk PC")
                for tail in ("a", "b")]
        labels = app.recipient_labels(rows, fit=lambda stem, tail: styles.trim(stem + tail, 330, keep_tail=tail),
                                      fit_machine=lambda machine: machine)
        assert len(set(labels)) == 2
        assert labels[0].endswith(" · Desk PC · …a") and labels[1].endswith(" · Desk PC · …b")
        assert all(styles.body_font.measure(label) <= styles.px(330) for label in labels)
    finally:
        styles.close()


def test_paired_local_reloads_voice_name_while_tokenless_falls_back(tmp_path, monkeypatch):
    from desktop.windows import app as module
    from desktop.windows.backend import LocalBackend, load_settings

    monkeypatch.setattr(module, "Tray", Mock(return_value=Mock(popup=None)))
    path = tmp_path / "tray.json"
    paired = LocalBackend(tmp_path, "pc", "http://127.0.0.1:3737", "test")
    app = App(Mock(), path, {"mode": "local"}, paired, "pc", "", smoke=True)
    try:
        app.accept_voice_identity({"default": "george", "voices": [{"id": "george", "name": "George"}]})
        settings = load_settings(path)
    finally:
        app.quit()
    for client, name in ((paired, "George"), (LocalBackend(tmp_path, "pc", "", ""), "Bella")):
        app = App(Mock(), path, settings, client, "pc", "", smoke=True)
        try:
            assert app.default_voice_name == name
        finally:
            app.quit()


def test_voice_refresh_restores_keyboard_picker_and_contrast_highlight(tk_root, tmp_path, monkeypatch):
    from desktop.windows import theme
    from tools.perf.windows_tray_evidence import descendants
    from test_windows_tray import make_tray

    _, root, _ = make_tray(monkeypatch)
    root.tk_root.return_value = tk_root
    root.after_idle.side_effect = tk_root.after_idle
    root.hotkeys = {}
    palette = dict(theme.DARK, hover=theme.DARK["card"])
    root.theme = styles = theme.Theme(tk_root, read=lambda: ("contrast", palette))
    backend = Mock(push_enabled=True, voice_enabled=True)
    catalogue = {"default": "bella", "by_agent": {"codex": "heart"}, "voices": [
        voice_row(key) for key in ("bella", "heart")]}
    backend.voice_catalog.return_value = catalogue
    backend.machine_catalog.return_value = {}
    app = App(root, tmp_path / "tray.json", {}, backend, "pc", "", smoke=True)
    app.submit = lambda _pool, read, loaded, _failed=None: loaded(read())
    try:
        app.tray.ensure_panel()
        app.tray.popup, app.tray.presenting = tk_root, True
        app.reachable = True
        state = {"you": "pc", "desktop_voice_settings": True}
        app.event("state", state)
        app.open_settings()
        page = app.windows["settings"]
        tk_root.geometry("408x590")
        tk_root.deiconify()
        tk_root.update()
        page.voice.mapped()

        def codex_field():
            return next(w for w in descendants(page) if getattr(w, "voice_focus", None) == ("voice", "codex"))

        next(w for w in descendants(page) if getattr(w, "accessible_name", None) == "Expand Agents").invoke()
        field = codex_field()
        field.focus_force()
        tk_root.update()
        field.show_options()
        tk_root.update()
        overlay = app.tray.choice_overlay[0]
        choice = overlay.picker
        assert choice.cget("selectbackground") == palette["accent"]
        assert choice.cget("selectforeground") == palette["on_accent"]
        choice.focus_force()
        choice.event_generate("<Up>")
        active = overlay.option_labels[choice.index("active")]
        assert active != field.get()
        app.event("voices", {})
        tk_root.update()
        renewed, new_field = app.tray.choice_overlay
        assert new_field is codex_field() is field
        assert renewed.option_labels[renewed.picker.index("active")] == active

        page.dialog.scroller.yview_moveto(1)
        tk_root.update()
        assert app.tray.choice_overlay is None and tk_root.focus_get() is page.dialog.header_focus
        assert page.dialog.scroller.yview()[1] == 1.0
        field.focus_set()
        tk_root.update()
        field.show_options()
        tk_root.update()
        assert app.tray.choice_overlay is not None

        backend.voice_catalog.return_value = dict(catalogue, voices=[catalogue["voices"][1]])
        app.event("voices", {})
        tk_root.update()
        assert app.tray.choice_overlay is None and tk_root.focus_get() is codex_field()
    finally:
        app.tray.close_dropdown()
        app.tray.popup = None
        app.quit()
        styles.close()


def test_theme_change_and_fuzz_through_actual_home_render(tmp_path, monkeypatch, tk_root):
    from tkinter import ttk
    from desktop.windows import app as module, theme

    window = tk_root
    palette = ["light", theme.LIGHT]
    styles = theme.Theme(window, read=lambda: palette)
    try:
        assert styles.mode == "light" and not styles.refresh()
        styles.preference = "dark"
        assert styles.refresh() and styles.colors == theme.DARK
        palette[:] = ("contrast", theme.LIGHT)
        assert styles.refresh() and styles.contrast
        palette[:] = ("light", theme.LIGHT)
        assert styles.refresh() and styles.colors == theme.DARK
        styles.preference = "system"
        assert styles.refresh() and styles.colors == theme.LIGHT
        palette[:] = ("dark", theme.DARK)
        assert styles.refresh() and styles.colors["bg"] == theme.DARK["bg"]
        palette[:] = ("contrast", theme.LIGHT)
        assert styles.refresh() and styles.contrast
        for dpi, width in ((96, 408), (144, 612), (192, 816)):
            styles.set_dpi(dpi)
            assert styles.px(408) == width

        monkeypatch.setattr(module, "Tray", Mock())
        app = App(Mock(hotkeys={}), tmp_path / "tray.json", {}, Mock(push_enabled=True), "fixture", "", smoke=True)
        app.wake_available = lambda: False
        app.tray.root = SimpleNamespace(theme=styles)
        app.tray.controller = app
        app.tray.popup = None
        app.tray.pinned = False
        app.tray.output_expanded = False
        app.tray.output_order = ()
        app.tray.panel_limits.return_value = (1000, 1500)
        session = dict(origin="fixture", thread="fixture-thread", label="Review", project="desktop",
                       agent="Codex", status="working", route="t3")
        app.spoken_target = session
        seen = set()

        def render():
            model = app.panel_data()
            fingerprint = repr(model)
            if fingerprint not in seen:
                seen.add(fingerprint)
                holder = ttk.Frame(window)
                try:
                    panel.render(app.tray, holder, model)
                    assert isinstance(app.tray.talk_button, ttk.Button)
                finally:
                    holder.destroy()

        try:
            for path in ((), ("speaking",), ("devices", 0), ("recent", 0)):
                for altered in mutations(BASE_STATE, path):
                    app.snapshot(altered)
                    render()
                    app.event("state", deepcopy(BASE_STATE))
                    app.event("state", altered)
                    render()
            app.event("state", deepcopy(BASE_STATE))
            for key in ("agent", "label"):
                app.spoken_target = dict(session, **{key: {"unexpected": []}})
                render()
            assert len(seen) >= 12
        finally:
            app.quit()
    finally:
        styles.close()

def test_rounded_theme_images_have_a_wide_center_without_resizing_controls(tk_root):
    from tkinter import ttk
    from desktop.windows import theme

    styles = theme.Theme(tk_root, read=lambda: ("light", theme.LIGHT))
    normal = ttk.Button(tk_root, text="Settings")
    try:
        styles.set_dpi(96)
        radius = 12
        assert ("Talk.TButton", "normal") not in styles.images
        styles.prepare_panel()
        assert ("Talk.TButton", "normal") not in styles.images
        styles.prepare_capture()
        background = styles.images[("Talk.TButton", "normal")]
        assert background.width() - 2 * radius >= 48
        assert background.height() - 2 * radius >= 48
        assert background.transparency_get(0, 0)
        assert not background.transparency_get(radius, radius)
        # The image-element minimum overrides the larger source tile.
        assert 15 < normal.winfo_reqheight() < styles.images[(6, "bg", "control_line", 1)].height()
    finally:
        normal.destroy()
        styles.close()


def test_dialog_action_labels_fit_at_every_scale(tk_root):
    from subprocess import PIPE
    from tools.perf.windows_tray import isolated_child

    program = "from test_windows_panel import check_dialog_action_labels; check_dialog_action_labels()"
    with isolated_child([sys.executable, "-X", "faulthandler", "-c", program],
                        stdout=PIPE, stderr=PIPE, text=True) as child:
        output, errors = child.communicate(timeout=10)
    assert child.returncode == 0 and not errors, (output, errors)


@pytest.mark.parametrize("dpi", [96, 144, 192])
def test_output_control_focus_and_disabled_surfaces(tk_root, dpi):
    from desktop.windows import theme

    styles = theme.Theme(tk_root, read=lambda: ("dark", theme.DARK))
    try:
        styles.set_dpi(dpi)
        styles.prepare_panel()
        palette, images = styles.colors, styles.images

        def rgb(color):
            return tuple(bytes.fromhex(color[1:]))

        assert styles.style.lookup("OutputAction.TCheckbutton", "foreground", ["selected", "disabled"]) == palette[
            "disabled_ink"]
        normal, focus = images[("GroupFooter.surface", "normal")], images[("GroupFooter.surface", "focus")]
        x = focus.width() // 2
        assert normal.get(0, 0) == rgb(palette["card_line"])
        assert normal.get(normal.width() - 1, 0) == rgb(palette["card_line"])
        assert focus.get(x, styles.px(1)) == rgb(palette["focus"])
        assert focus.get(x, focus.height() - 1 - styles.px(1)) == rgb(palette["focus"])
        unmuted = images[("mute", "focus")]
        assert unmuted.get(unmuted.width() // 2, 0) == rgb(palette["focus"])
    finally:
        styles.close()


@pytest.mark.parametrize("page", ["settings", "health", "pairing", "echo"])
def test_first_page_uses_rounded_controls_before_home(tk_root, tmp_path, page):
    from subprocess import PIPE
    from tools.perf.windows_tray import isolated_child

    program = "import sys; from test_windows_panel import check_first_page; check_first_page(*sys.argv[1:])"
    with isolated_child([sys.executable, "-X", "faulthandler", "-c", program, page, str(tmp_path / "tray.json")],
                        stdout=PIPE, stderr=PIPE, text=True) as child:
        output, errors = child.communicate(timeout=10)
    assert child.returncode == 0 and not errors, (output, errors)


def check_first_page(key, config):
    from pathlib import Path
    from unittest.mock import patch

    from desktop.windows.loop import MessageLoop
    from desktop.windows.smoke import FakeBackend, TARGET
    from tools.perf.windows_tray_evidence import descendants

    loop = MessageLoop()
    with patch("desktop.windows.tray._Shell", return_value=Mock(hwnd=None)):
        backend = FakeBackend() if key != "pairing" else None
        app = App(loop, Path(config), {}, backend, "smoke", "", smoke=True)
    try:
        app.local_available = lambda: False
        app.reachable = bool(backend)
        app.submit = lambda _pool, read, done, _failed=None: done(read())
        assert loop.tk is None and app.tray.panel is None
        open_page = {"settings": app.open_settings, "health": app.show_health, "pairing": app.open_pairing,
                     "echo": lambda: app.echo({"message": "Example draft", "candidates": [TARGET]})}
        open_page[key]()
        page = app.windows[key]
        assert app.tray.pages.current is page
        assert not loop.theme.panel_styled and not app.tray.pages.home.winfo_children()
        layout = loop.theme.style.layout
        assert layout("Quiet.TButton")[0][0] == "Quiet.TButton.rounded"
        navigation = [w for w in descendants(page.header) if w.winfo_class() == "TButton"]
        assert len(navigation) == (1 if key == "pairing" else 2)
        assert all(str(w.cget("style")) == "Quiet.TButton" for w in navigation)
        if key == "settings":
            backend.voice_enabled = True
            backend.voice_catalog = lambda: {"default": "bella", "by_agent": {}, "voices": [voice_row("bella")]}
            backend.machine_catalog = lambda _device: {}
            page.voice.mapped()
            controls = [w for w in descendants(page) if w.winfo_class() == "TButton"]
            assert any(str(w.cget("style")) == "SectionToggle.TButton" for w in controls)
            assert layout("SectionToggle.TButton") == layout("Quiet.TButton")
    finally:
        app.quit()


def check_dialog_action_labels():
    from tkinter import Tk, ttk
    from desktop.windows import theme

    # The child owns a fresh interpreter for the four DPI image registries.
    window = Tk()
    window.withdraw()
    styles = theme.Theme(window, read=lambda: ("light", theme.LIGHT))
    holder = ttk.Frame(window)
    noop = lambda: None
    groups = (
        ("pairing", ("Use local Hearwire", "Cancel", "Review hub address…")),
        ("pairing", ("Cancel", "Review hub address…")),
        ("pairing", ("Cancel", "Keep earlier pairing…", "Review hub address…")),
        ("settings", ("Cancel", "Save")),
        ("echo", ("Cancel", "Send")),
        ("health", ("Close",)),
        ("mic", ("Cancel",)),
        ("confirm", ("No", "Yes")),
    )
    try:
        for dpi in (96, 120, 144, 192):
            styles.set_dpi(dpi)
            holder.place(width=styles.px(406), height=styles.px(240))
            for key, names in groups:
                check_action_widths(window, holder, styles, key, names, noop)
    finally:
        holder.destroy()
        styles.close()
        window.update_idletasks()
        window.destroy()


def check_action_widths(window, holder, styles, key, names, noop):
    from tkinter import ttk
    from desktop.windows import theme

    page = ttk.Frame(holder)
    try:
        page.pack(fill="both", expand=True)
        page.pack_propagate(False)
        page.key = key
        page.host = SimpleNamespace(tray=SimpleNamespace(
            controller=SimpleNamespace(backend=None, panel_data=lambda: dict(
                connected=False, connection="Not paired")),
            root=SimpleNamespace(theme=styles), pinned=False, tooltip=lambda *_: None,
            drag_header=lambda _widget: None, panel_limits=lambda: (styles.px(408), styles.px(700)),
            _escape=lambda _event: None, close_panel=noop, toggle_pin=noop,
        ), schedule=noop)
        dialog = theme.Dialog(page, styles, "Fixture", before_menu=noop)
        primary = "No" if key == "confirm" else names[-1]
        buttons = dialog.actions(*((name, noop) for name in names), primary=primary,
                                 primary_style="Ink.Dialog.TButton" if key == "confirm"
                                 else "Primary.Dialog.TButton")
        window.update_idletasks()
        for name, button in buttons.items():
            assert button.winfo_reqwidth() >= styles.title_font.measure(name), (key, name, styles.dpi)
            assert button.winfo_width() == button.winfo_reqwidth(), (key, name, styles.dpi)
    finally:
        page.destroy()


def test_dialog_styles_keep_native_selection_and_scaled_control_sizes(tk_root):
    from tkinter import BooleanVar, StringVar, ttk
    from desktop.windows import theme

    palette = ["light", theme.LIGHT]
    styles = theme.Theme(tk_root, read=lambda: palette)
    holder = ttk.Frame(tk_root)
    try:
        dialog = theme.Dialog(holder, styles, "Dialog fixture")
        assert not styles.forms_styled and not styles.panel_styled
        problem = styles.status(holder, "Hub unavailable", "Problem")
        assert problem.winfo_reqheight() == styles.px(22)
        assert not styles.panel_styled
        enabled = BooleanVar(tk_root, False)
        mode = StringVar(tk_root, "auto")
        check = dialog.choice(text="Enable", variable=enabled)
        auto = dialog.choice(text="Auto", variable=mode, value="auto")
        off = dialog.choice(text="Off", variable=mode, value="off")
        field = dialog.combobox(state="readonly", values=("First", "Second"))
        field.set("Choose a recipient")
        actions = dialog.actions(("Cancel", lambda: None), ("Save", lambda: None), primary="Save")

        assert field.current() == -1
        field.current(1)
        assert field.get() == "Second"
        styles.annotate(holder)
        assert not check._accessible_properties[2] & 16
        assert auto._accessible_properties[2] & 16
        check.invoke()
        off.invoke()
        tk_root.update_idletasks()
        assert enabled.get() and mode.get() == "off"
        assert check.instate(["selected"]) and check._accessible_properties[2] & 16
        assert off.instate(["selected"]) and off._accessible_properties[2] & 16
        assert not auto._accessible_properties[2] & 16
        styles.control_state(actions["Save"], "disabled")
        assert actions["Save"]._accessible_properties[2] & 1
        styles.control_state(actions["Save"], "normal")
        assert not actions["Save"]._accessible_properties[2] & 1

        for dpi, mode_name, colors in ((96, "light", theme.LIGHT), (144, "dark", theme.DARK)):
            styles.set_dpi(dpi)
            palette[:] = mode_name, colors
            styles.refresh()
            tk_root.update_idletasks()
            assert field.winfo_reqheight() == styles.px(36)
            assert int(field.tk.call("font", "configure", field.cget("font"), "-size")) == -styles.px(14)
            assert {control.winfo_reqheight() for control in actions.values()} == {styles.px(32)}
            switch = styles.images["switch-True"]
            assert (switch.width(), switch.height()) == (styles.px(32), styles.px(18))
            radio = styles.images[("radio", True, False)]
            assert radio.height() == styles.px(16)
            assert radio.transparency_get(styles.px(16), styles.px(8))
            field.tk.call(field.cget("postcommand"))
            popup = field.tk.call("ttk::combobox::PopdownWindow", str(field))
            assert field.tk.call(popup + ".f.l", "cget", "-background") == colors["bg"]
            assert field.tk.call(popup + ".f.l", "cget", "-selectforeground") == colors["on_accent"]
        styles.clear_annotations(holder)
        assert holder.winfo_exists() and not hasattr(actions["Save"], "_accessible_properties")
    finally:
        holder.destroy()
        styles.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows theme and DWM")
def test_theme_uses_named_semibold_without_bold_and_falls_back_from_old_dwm():
    from desktop.windows.theme import Theme, text_faces

    assert text_faces({"Segoe UI Variable Text", "Segoe UI Variable Text Semibold"}) == (
        "Segoe UI Variable Text", "Segoe UI Variable Text Semibold", "normal")
    assert text_faces({"Segoe UI", "Segoe UI Semibold"}) == ("Segoe UI", "Segoe UI Semibold", "normal")
    assert text_faces({"Segoe UI"}) == ("Segoe UI", "Segoe UI", "bold")
    unsupported = Mock(return_value=-1)
    assert not Theme.native_border(unsupported, 7, "#D8DDE6")
    assert [call.args[1] for call in unsupported.call_args_list] == [33]
    native = Mock(side_effect=[0, 0])
    assert Theme.native_border(native, 7, "#2B3240")
    assert [call.args[1] for call in native.call_args_list] == [33, 34]
def test_theme_images_survive_worker_gc_and_release_on_the_ui_thread(tk_root, monkeypatch, capsys):
    import gc
    import sys
    from threading import Thread
    from weakref import ref

    from desktop.windows.theme import LIGHT, Theme

    styles = Theme(tk_root, read=lambda: ("light", LIGHT))
    styles.prepare_panel()
    image = ref(styles.images["Mark"])
    failures = []
    monkeypatch.setattr(sys, "unraisablehook", failures.append)

    def collect():
        worker = Thread(target=gc.collect)
        worker.start()
        worker.join(timeout=5)
        assert not worker.is_alive()

    try:
        collect()
        assert image() is not None
        assert all(str(sprite) in tk_root.image_names() for sprite in styles.images.values())
        cycle = [image()]
        cycle.append(cycle)
        styles.close()
        del cycle
        collect()
        assert image() is None
        assert failures == [] and capsys.readouterr().err == ""
    finally:
        styles.close()


def test_text_only_mode_drops_the_portrait_column_and_puts_a_compact_mic_beside_mute_and_skip():
    """Build 13 (Mac Build 46 Text only): no left portrait / mic column, so the eyebrow, title and
    icon row start flush at the 16 px margin; an icon-only Mic joins Mute and Skip on the right."""
    import inspect

    from desktop.windows import panel

    init = inspect.getsource(panel.PlaybackHeading.__init__)
    talk = inspect.getsource(panel.PlaybackHeading.build_talk)
    # Expanded Text only builds no left Talk control; Portrait mode and the compact strip still do.
    assert "self.inline_mic = not compact and not self.show_portrait" in init
    assert "if not self.inline_mic:\n            self.build_talk(self.portrait_column)" in init
    assert "self.portrait.pack(side=\"left\"" not in init
    # The Mic lands in the Mute/Skip actions row, after Skip (column 1), on their pill style.
    assert "self.build_talk(self.actions)" in init
    assert "self.portrait.grid(row=0, column=2" in init
    assert 'style = "OutputAction.TButton" if self.inline_mic else "Portrait.TButton"' in talk
    # Same Talk wiring as the portrait face: tap / hold handlers, tooltip and talk_face.
    assert "tray.controller.invoke_talk" in talk and "tray.controller.bind_tap(self.portrait" in talk
    assert 'tray.tooltip(self.portrait, "Talk")' in talk and "inline=self.inline_mic" in talk
    assert "content.talk_face = playback.portrait" in inspect.getsource(panel)
    # Portrait mode keeps its 60 px circular face on the left.
    assert panel.PlaybackHeading.portrait_dip == 60
    assert "PortraitPlayer(self.portrait, self.theme, dip, self.model)" in talk

