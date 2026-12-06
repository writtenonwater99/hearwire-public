"""Tray lifecycle tests use a fake shell and event queue, without a Tk display."""

from unittest.mock import Mock, call

import pytest

from desktop.windows import tray
from desktop.windows.icon import dib, tray_rgba


def test_portrait_eyes_brighten_together_without_changing_the_silhouette():
    from PIL import ImageChops
    from desktop.windows.portrait import EYE_STEPS, portrait_image

    for size in (25, 68, 85, 136):
        idle, half, bright = (portrait_image(size, step) for step in (0, EYE_STEPS // 2, EYE_STEPS))
        assert ImageChops.difference(idle.getchannel("A"), bright.getchannel("A")).getbbox() is None
        assert idle.getpixel((0, 0))[-1] == 0
        hair = (size // 3, size // 3)
        assert idle.getpixel(hair) == bright.getpixel(hair)
        for nx, ny in ((.345, .685), (.63, .62)):
            iris = (round(nx * (size - 1)), round(ny * (size - 1)))
            low, mid, high = (pose.getpixel(iris) for pose in (idle, half, bright))
            assert low[1] < mid[1] < high[1] and high[1] - high[2] > 80


def test_packaged_windows_icon_matches_the_silhouette_and_retains_tray_states():
    from io import BytesIO
    from PIL import Image
    from desktop.windows.icon import APP_ICON, INK_DARK, INK_LIGHT, SILHOUETTE, app_ico
    from desktop.windows.portrait import portrait_image

    with Image.open(SILHOUETTE) as art, Image.open(APP_ICON) as icon, Image.open(BytesIO(app_ico())) as generated:
        master = art.convert("RGBA")
        for size in (16, 20, 24, 32, 48, 64, 256):
            pixels = master.resize((size, size), Image.Resampling.LANCZOS).tobytes()
            assert pixels != portrait_image(size).tobytes()
            for asset in (icon, generated):
                assert asset.ico.getimage((size, size)).tobytes() == pixels
            for colors in (INK_LIGHT, INK_DARK):
                assert tray_rgba(size, "green", False, colors) == pixels
                if size <= 32:
                    red = tray_rgba(size, "red", False, colors)
                    assert len({pixels, red, tray_rgba(size, "amber", False, colors),
                                tray_rgba(size, "green", True, colors)}) == 4


def make_tray(monkeypatch):
    root, controller, shell = Mock(), Mock(), Mock()
    controller.talk = Mock(capture=None, pending=None, draft=None)
    controller.mic_active = False
    controller.talk_press = None
    shell.show.return_value = True
    shell.anchor_area.side_effect = lambda x, y: (x, y, None)
    shell.double_click_time.return_value = 500
    root.winfo_pointerxy.return_value = (0, 0)
    monkeypatch.setattr(tray, "_Shell", Mock(return_value=shell))
    return tray.Tray(root, controller), root, shell


def test_health_recording_and_explorer_restart(monkeypatch):
    icon, _, shell = make_tray(monkeypatch)
    icon.update_icon("green", False)
    icon.update_icon("green", False)
    icon.update_icon("green", True)
    icon._restart()
    assert shell.show.call_args_list == [
        call("amber", False, False), call("green", False, True),
        call("green", True, True), call("green", True, False),
    ]
    states = {tray_rgba(16, color, False) for color in tray._COLORS}
    assert len(states) == 3
    assert tray_rgba(16, "red", True) not in states
    for size in (16, 20, 24, 32):
        pixels = tray_rgba(size, "green", True)
        assert len(pixels) == size * size * 4
        assert any(0 < alpha < 255 for alpha in pixels[3::4])
        assert len(dib(size, pixels)) == 40 + len(pixels) + size * 4


@pytest.mark.parametrize("start_pinned", [False, True])
def test_drag_position_survives_pin_changes_and_resize(monkeypatch, start_pinned):
    icon, root, shell = make_tray(monkeypatch)
    icon.pinned = start_pinned
    popup = icon.popup = Mock()
    popup.winfo_rootx.return_value, popup.winfo_rooty.return_value = 120, 80
    icon.pages = Mock()
    icon.anchor, icon.anchor_work = (900, 700), Mock()
    root.theme.px.side_effect = int
    header = Mock()
    icon.drag_header(header)
    handlers = dict(call.args for call in header.bind.call_args_list)
    handlers["<ButtonPress-1>"](Mock(x_root=130, y_root=90))
    handlers["<B1-Motion>"](Mock(x_root=450, y_root=300))
    callback, *args = root.after_idle.call_args.args
    callback(*args)
    shell.move.assert_called_once_with(popup, 440, 290)
    for _ in range(2):
        icon.toggle_pin()
        icon.position_panel(popup, *icon.anchor)
        icon.resize_panel(popup, 408, 500)
        shell.position.assert_not_called()
        shell.resize.assert_called_with(popup, 408, 500, None, pinned_gap=8)


def test_anchored_tray_leaves_room_for_halo_and_fits_small_work_areas():
    from desktop.windows.outer_glow import LIGHT_BLEED_DIP

    area = tray.w.RECT(-1280, 0, 0, 720)
    assert tray.popup_position(area, 0, 744, 408, 412, LIGHT_BLEED_DIP) == (
        -408 - LIGHT_BLEED_DIP, 720 - 412 - LIGHT_BLEED_DIP)
    small = tray.w.RECT(0, 0, 430, 430)
    assert tray.popup_position(small, 430, 440, 408, 420, LIGHT_BLEED_DIP) == (11, 5)


def test_retry_and_close(monkeypatch):
    icon, root, shell = make_tray(monkeypatch)
    shell.show.side_effect = [False, True, False]
    icon.update_icon("red", False)
    delay, retry = root.after.call_args.args
    assert delay > 0
    retry()
    shell.show.assert_called_with("red", False, False)
    icon._restart()
    icon.close()
    icon.close()
    root.after_cancel.assert_called_once_with(root.after.return_value)
    shell.close.assert_called_once()
    icon._restart()
    assert shell.show.call_count == 4


def test_selection_runs_after_native_menu_without_destroying_popup(monkeypatch):
    icon, root, _ = make_tray(monkeypatch)
    popup = icon.popup = Mock()
    action = Mock()
    icon._select(action)
    popup.destroy.assert_not_called()
    assert icon.popup is popup
    action.assert_not_called()
    root.after_idle.call_args.args[0]()
    action.assert_called_once()


def test_late_click_during_shutdown(monkeypatch):
    icon, root, _ = make_tray(monkeypatch)
    icon._clicked()
    open_popup = root.after_idle.call_args.args[0]
    icon.close()
    open_popup()
    icon.controller.panel_data.assert_not_called()


def test_shell_restarts_and_failures_dispatch_outside_native_callback(monkeypatch):
    icon, root, shell = make_tray(monkeypatch)
    _clicked, restarted, _message, failed = tray._Shell.call_args.args
    restarted()
    shell.show.assert_called_once()
    root.after_idle.assert_called_once_with(icon._restart)
    error = ValueError("shell failed")
    failed(error)
    root.report_error.assert_not_called()
    root.after_idle.assert_called_with(root.report_error, "shell-window", error)


def test_flyout_rebuilds_current_panel(monkeypatch):
    import sys
    from desktop.windows import panel

    icon, root, shell = make_tray(monkeypatch)
    window = Mock()
    root.tk_root.return_value = window
    root.winfo_pointerxy.return_value = (-400, 700)
    root.theme.px.side_effect = lambda value: value
    window.winfo_children.return_value = []
    window.winfo_ismapped.return_value = False
    window.focus_displayof.return_value = None
    control = type("Control", (), {})
    home = Mock()
    home.winfo_children.return_value = []
    pages = Mock(home=home, current=home, notice=None, sheet=None)
    import desktop.windows.pages as hosting
    monkeypatch.setattr(hosting, "Pages", lambda *_args: pages)
    tk = Mock(ttk=Mock(Button=control, Checkbutton=control, Radiobutton=control))
    monkeypatch.setitem(sys.modules, "tkinter", tk)
    render = Mock()
    monkeypatch.setattr(panel, "render", render)
    monkeypatch.setattr(icon, "fit_panel", Mock())
    monkeypatch.setattr(icon, "refresh_panel_dpi", Mock())
    icon.controller.panel_data.side_effect = [dict(connection="Connected", elapsed=0),
                                              dict(connection="Hub unavailable", elapsed=0)]
    icon._open()
    window.state.return_value = "withdrawn"
    icon.present(window)
    assert icon.panel is window and icon.anchor == (-400, 700)
    assert render.call_args.args[-1]["connection"] == "Connected"
    icon._dismiss()
    icon._open()
    assert icon.panel is window
    assert render.call_args.args[-1]["connection"] == "Hub unavailable"


def test_right_click_queues_native_menu_and_executes_selected_action(monkeypatch):
    icon, root, shell = make_tray(monkeypatch)
    quit_ = Mock()
    icon.controller.quick_menu.return_value = [("Open Hearwire", icon._open), (None, None), ("Quit", quit_)]
    shell.menu.return_value = quit_
    icon._clicked(right=True)
    root.after_idle.call_args.args[0]()
    shell.menu.assert_called_once_with(icon.controller.quick_menu.return_value, (0, 0), default=True, activate=True)
    shell.return_focus.assert_called_once_with()
    assert not quit_.called and not icon.controller.panel_data.called
    root.after_idle.call_args.args[0]()
    quit_.assert_called_once_with()


def test_page_stack_restores_input_and_makes_no_the_first_escape(monkeypatch, tk_root):
    from tkinter import ttk
    from desktop.windows.theme import LIGHT, Theme

    icon, root, shell = make_tray(monkeypatch)
    root.tk_root.return_value = tk_root
    root.after_idle.side_effect = tk_root.after_idle
    root.winfo_pointerxy.return_value = (0, 0)
    root.theme = Theme(tk_root, read=lambda: ("light", LIGHT))
    shell.anchor_area.return_value = 0, 0, None
    shell.work_area.return_value = None
    def resize(window, width, height, anchor=None, *, pinned_gap=None):
        window.geometry(f"{width}x{height}")

    shell.resize.side_effect = resize
    try:
        home = icon.ensure_panel()
        icon.pinned = True
        page = icon.new_page("settings", "Fixture page", lambda: icon.pages.drop(page))
        entry = ttk.Entry(page)
        entry.pack()
        entry.insert(0, "http://127.0.0.1")
        page.preferred_focus = entry
        tk_root.update()
        entry.focus_force()
        icon._dismiss()
        icon._open()
        tk_root.update()
        assert icon.popup is home is tk_root
        assert icon.pages.current is page and entry.get() == "http://127.0.0.1"
        sheet = icon.new_page("confirm", "Confirm", lambda: icon.pages.drop(sheet))
        no = ttk.Button(sheet, text="No")
        yes = ttk.Button(sheet, text="Yes")
        for widget in (no, yes):
            widget.pack()
        sheet.preferred_focus = no
        tk_root.update()
        assert no.focus_displayof() is no
        assert not page.winfo_ismapped() and not entry.winfo_viewable()
        assert icon.pages.scrim.winfo_children()[0].cget("text") == "Fixture page"
        assert tk_root.winfo_height() == sheet.winfo_reqheight() + icon.pages.context_height
        yes.focus_force()
        yes.event_generate("<Tab>")
        tk_root.update()
        assert yes.focus_displayof() is no
        icon._escape(None)
        tk_root.update()
        assert icon.pages.sheet is None and entry.focus_displayof() is entry
        assert entry.get() == "http://127.0.0.1" and icon.pages.current is page
    finally:
        icon.close()
        root.theme.close()


def test_losing_focus_pauses_review_even_when_pinned(monkeypatch):
    icon, _, _ = make_tray(monkeypatch)
    icon.popup = window = Mock()
    icon.pages = Mock()
    icon.pinned = True
    window.focus_displayof.return_value = None
    icon._check_focus(window)
    icon.controller.pause_auto_send.assert_called_once_with()
    window.withdraw.assert_not_called()


def test_tray_click_guard_and_protected_raise(monkeypatch):
    icon, _, shell = make_tray(monkeypatch)
    clock = [1.0]
    monkeypatch.setattr(tray.time, "monotonic", lambda: clock[0])
    icon._open = Mock(side_effect=lambda: setattr(icon, "popup", Mock()))
    icon.controller.show_running.side_effect = icon._open
    icon._toggle()
    clock[0] += .1
    icon._toggle()
    assert icon.popup is not None and icon._open.call_count == 1
    window = icon.popup
    icon.pages = Mock(home=Mock(), current=Mock(key="echo"), sheet=None)
    clock[0] += 1
    icon._toggle()
    window.withdraw.assert_not_called()
    icon.pages.current.key = "settings"
    clock[0] += 1
    icon._toggle()
    assert icon.popup is None
    clock[0] += .1
    icon._toggle()
    assert icon.popup is None
    shell.double_click_time.assert_called()


def test_close_returns_notification_focus_when_it_hides_the_panel(monkeypatch):
    icon, root, shell = make_tray(monkeypatch)
    icon.popup = Mock()
    icon.pages = Mock(current=Mock(key="health"), sheet=None)
    icon.close_panel()
    assert icon.popup is None
    root.after_idle.assert_called_once_with(shell.return_focus)


def test_hiding_clears_windows_attention_only_while_panel_stays_hidden(monkeypatch):
    icon, root, shell = make_tray(monkeypatch)
    icon.panel = icon.popup = window = Mock()
    icon.pages = Mock(current=Mock(key="health"), sheet=None)
    icon._dismiss()
    root.after_idle.assert_called_once_with(icon.stop_hidden_attention, window)
    shell.stop_flashing.assert_not_called()

    icon.popup = window
    icon.stop_hidden_attention(window)
    shell.stop_flashing.assert_not_called()

    icon.popup = None
    icon.stop_hidden_attention(window)
    shell.stop_flashing.assert_called_once_with(window)


def test_taskbar_style_changes_while_hidden_and_wait_during_capture(monkeypatch):
    icon, _, shell = make_tray(monkeypatch)
    icon.popup = icon.panel = window = Mock()
    window.focus_displayof.return_value = None
    icon.pages = Mock(current=Mock(key="echo"), sheet=None)
    icon.frame_panel = Mock()
    icon.fit_panel = Mock()
    icon.controller.talk.capture = object()
    icon.update_window_mode()
    window.withdraw.assert_not_called()
    icon.controller.talk.capture = None
    icon.update_window_mode()
    assert window.mock_calls[-7:] == [
        call.withdraw(), call.attributes("-toolwindow", False), call.attributes("-topmost", False),
        call.update_idletasks(), call.update_idletasks(), call.deiconify(), call.update_idletasks(),
    ]
    shell.borderless.assert_called_once_with(window)
    assert icon.taskbar_mode


def test_anchor_is_kept_across_resize_and_page_changes(monkeypatch):
    icon, root, shell = make_tray(monkeypatch)
    area = Mock()
    shell.anchor_area.side_effect = None
    shell.anchor_area.return_value = 12, 34, area
    icon.resolve_anchor()
    icon.popup = Mock()
    root.winfo_pointerxy.return_value = (90, 120)
    icon.position_panel(icon.popup, *icon.anchor)
    icon.position_panel(icon.popup, *icon.anchor)
    shell.anchor_area.assert_called_once_with(0, 0)
    assert shell.position.call_args_list == [
        call(icon.popup, 12, 34, root.theme.px.return_value, area),
        call(icon.popup, 12, 34, root.theme.px.return_value, area),
    ]


def test_context_menu_uses_icon_location_and_restores_notification_focus(monkeypatch):
    icon, _, shell = make_tray(monkeypatch)
    shell.anchor_area.side_effect = None
    shell.anchor_area.return_value = 222, 333, None
    shell.menu.return_value = None
    icon._right_menu()
    shell.menu.assert_called_once_with(icon.controller.quick_menu.return_value, (222, 333), default=True, activate=True)
    shell.return_focus.assert_called_once_with()


@pytest.mark.parametrize("passive", (False, True))
def test_native_menu_does_not_block_an_open_microphone(monkeypatch, passive):
    icon, root, shell = make_tray(monkeypatch)
    icon.popup = Mock()
    icon.passive = passive
    icon._open = Mock()
    icon.controller.talk.capture = object()
    icon._right_menu()
    icon._open.assert_called_once_with(activate=not passive)
    widget = Mock()
    widget.winfo_rootx.return_value = widget.winfo_rooty.return_value = widget.winfo_height.return_value = 0
    icon.dropdown(widget, [])
    root.after_idle.call_args.args[0]()
    shell.menu.assert_not_called()


def test_hiding_pairing_ends_its_page_instance(monkeypatch):
    icon, _, _ = make_tray(monkeypatch)
    pairing = Mock(key="pairing")
    icon.pages = Mock(current=pairing, sheet=None)
    icon.popup = window = Mock()
    icon._dismiss()
    pairing.clear_secret.assert_called_once_with()
    icon.controller.dismiss.assert_called_once_with("pairing")
    window.withdraw.assert_called_once_with()


def test_native_menu_treats_ampersands_as_literal_text():
    from desktop.windows.tray import _Shell

    shell = Mock(spec=_Shell)
    shell.create_menu = Mock(return_value=7)
    shell.track_menu = Mock(return_value=1)
    shell.hwnd = 8
    shell.add_item = Mock()
    shell.foreground = Mock()
    shell.post = Mock()
    shell.destroy_menu = Mock()
    selected = Mock()
    assert _Shell.menu(shell, [("R&D", selected), (None, None)], at=(0, 0)) is selected
    assert shell.add_item.call_args_list[0].args == (7, 0, 1, "R&&D")
def test_passive_activation_waits_for_outer_dispatch():
    icon = tray.Tray.__new__(tray.Tray)
    icon.closed, icon.passive = False, True
    icon.root, icon.controller = Mock(), Mock()
    icon.pages = Mock(current=Mock(delivery_displayed="unknown"))
    icon.end_passive, icon.update_window_mode, icon._show_panel = Mock(), Mock(), Mock()
    icon._open()
    icon.controller.pause_auto_send.assert_called_once()
    icon.end_passive.assert_not_called()
    icon.update_window_mode.assert_not_called()
    icon._show_panel.assert_not_called()
    callback = icon.root.after_idle.call_args.args[0]
    callback()
    icon.end_passive.assert_called_once()
    icon.update_window_mode.assert_called_once()
    icon._show_panel.assert_called_once_with(entering=True)
    icon.pages.schedule.assert_called_once_with(True)


def test_pinned_growth_translates_only_as_far_as_the_work_area_requires():
    import ctypes as c
    from ctypes import wintypes as w

    shell = tray._Shell.__new__(tray._Shell)
    shell.ancestor = Mock(return_value=1)
    shell.place = Mock()
    shell.work_area = Mock(return_value=w.RECT(0, 0, 1024, 740))

    def rect(_handle, out):
        c.cast(out, c.POINTER(w.RECT))[0] = w.RECT(40, 400, 448, 725)
        return True

    shell.rect = rect
    shell.resize(Mock(), 408, 532, pinned_gap=8)
    shell.place.assert_called_once_with(1, None, 40, 200, 408, 532, 0x0014)
