"""Parity regression tests for the Windows tray polish (Mac Builds 20-34 & iOS Builds 34-36)."""
import base64
import sys
from unittest.mock import Mock
import uuid

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Requires Windows tray modules")
if sys.platform == "win32":
    from desktop.windows import (
        backend,
        brand_icons,
        captions,
        loop,
        markdown_view,
        playback_meter,
        portrait_motion,
        theme,
        threads,
        tray,
        voice_settings,
    )


def test_brand_and_os_icons_resolve_and_render_png():
    assert brand_icons.resolve_brand("claudeAgent", "claude-opus-4-7") == "claude"
    assert brand_icons.resolve_brand("codex", "gpt-5.4") == "codex"
    assert brand_icons.resolve_brand("antigravity", "gemini-4-carbon") == "antigravity"
    assert brand_icons.resolve_brand("", "gemini-2.5-pro") == "gemini"
    assert brand_icons.resolve_brand("", "deepseek-r1") == "deepseek"
    assert brand_icons.resolve_brand("", "gpt-4o") == "openai"
    assert brand_icons.resolve_brand("local", "qwen2.5-coder") == "ollama"
    assert brand_icons.resolve_brand("unknown", "") == ""

    assert brand_icons.resolve_os("desktop", "Desk PC", "desk-pc") == "windows"
    assert brand_icons.resolve_os("", "MacBook Pro", "mac-studio") == "mac"
    assert brand_icons.resolve_os("server", "devbox", "devbox") == "linux"
    assert brand_icons.resolve_os("phone", "iPhone", "iphone-16") == "iphone"

    for kind in ("claude", "codex", "antigravity", "gemini", "deepseek", "openai", "ollama"):
        png = brand_icons._render_brand_png(kind, 16, "#F3F4F6")
        assert png is not None and png.startswith(b"\x89PNG\r\n\x1a\n")

    for os_kind in ("windows", "mac", "linux", "iphone"):
        png = brand_icons._render_os_png(os_kind, 14, "#8A94A2")
        assert png is not None and png.startswith(b"\x89PNG\r\n\x1a\n")


def test_markdown_parser_handles_headings_code_tables_lists_quotes_and_links():
    sample = (
        "# Build Report\n\n"
        "Checked **bold**, *italic*, ~~old~~, `inline()`, and [docs](https://example.com/guide).\n\n"
        "- First item\n"
        "  - Nested item\n\n"
        "> Quoted note\n\n"
        "| Device | Status |\n"
        "| --- | --- |\n"
        "| desk-pc | ready |\n\n"
        "```python\n"
        "print('ok')\n"
        "```\n"
    )
    blocks = markdown_view.parse_markdown(sample)
    kinds = [b[0] for b in blocks]
    assert kinds == ["h1", "para", "list", "list", "quote", "table", "code_block"]
    assert blocks[-1] == ("code_block", "python", "print('ok')")
    assert markdown_view.parse_markdown(sample) is blocks


def test_photo_compression_stays_strictly_under_72kib_for_up_to_four_photos():
    from PIL import Image

    noisy_images = []
    for i in range(4):
        data = [
            ((x * 13 + i * 41) % 256, (y * 17 + i * 73) % 256, ((x ^ y) * 7) % 256)
            for y in range(120)
            for x in range(160)
        ]
        small = Image.new("RGB", (160, 120))
        small.putdata(data)
        noisy_images.append(small.resize((1600, 1200)))

    encoded = markdown_view.compress_photos_for_t3(noisy_images)
    assert len(encoded) == 4
    raw_sizes = [len(base64.b64decode(item)) for item in encoded]
    assert sum(raw_sizes) <= 72 * 1024
    assert all(base64.b64decode(item).startswith(b"\xff\xd8") for item in encoded)


def test_captions_markdown_stripper_and_feathered_highlight():
    raw = "## Summary\nRead **file** `app.py` at [app.py](file:///C:/example/app.py) ~~old~~"
    assert captions.clean_caption_text(raw) == "Summary Read file app.py at app.py old"
    plate = captions._diffused_highlight_rgba(320, 26, 4, 7, "#283428", "dark")
    assert plate.mode == "RGBA"
    assert plate.size == (320, 34)
    assert plate.getpixel((0, 0))[3] < 20
    assert plate.getpixel((160, 17))[3] > 100


def test_threads_all_devices_picker_and_subagent_partition():
    single = [{"origin": "desk-pc", "name": "Desk PC"}]
    multi = [{"origin": "desk-pc", "name": "Desk PC"}, {"origin": "devbox", "name": "Dev Box"}]
    assert threads.picker_origins(single) == single
    picked = threads.picker_origins(multi)
    assert picked[0] == {"origin": threads.ALL_DEVICES_ORIGIN, "name": "All devices"}
    assert picked[1:] == multi

    rows = [
        {"origin": "desk-pc", "thread": "t-pin", "pinned": True},
        {"origin": "desk-pc", "thread": "t-main", "pinned": False},
        {"origin": "desk-pc", "thread": "thread:delegated-task:sub1", "pinned": False},
        {"origin": "devbox", "thread": "t-sub2", "parent": "t-main", "pinned": True},
    ]
    pinned, regular, sub_count = threads.partition_rows(rows, show_subagents=False)
    assert sub_count == 2
    assert [r["thread"] for r in pinned] == ["t-pin"]
    assert [r["thread"] for r in regular] == ["t-main"]

    pinned_all, regular_all, sub_count_all = threads.partition_rows(rows, show_subagents=True)
    assert sub_count_all == 2
    assert [r["thread"] for r in pinned_all] == ["t-pin", "t-sub2"]
    assert [r["thread"] for r in regular_all] == ["t-main", "thread:delegated-task:sub1"]


def test_ui_scale_and_window_size_clamping():
    assert theme.normalize_ui_scale(1.0) == 1.0
    assert theme.normalize_ui_scale(0.5) == theme.UI_SCALE_MIN
    assert theme.normalize_ui_scale(2.0) == theme.UI_SCALE_MAX
    assert theme.normalize_ui_scale(1.12) == 1.10

    assert tray._MIN_PANEL_DIP == (340, 420)
    assert tray._MAX_PANEL_DIP == (820, 1100)

    assert voice_settings.voice_cooldown(2.5) == 2.5
    assert voice_settings.voice_cooldown(3.0) == 3.0
    assert voice_settings.voice_cooldown(None) == 2.0


def test_single_modifier_hotkeys_and_playback_meter_metadata(tmp_path):
    import numpy as np

    assert loop.HOTKEYS["Right Alt"] == (0, 0xA5)
    assert loop.HOTKEYS["Right Ctrl"] == (0, 0xA3)

    writer = playback_meter.PlaybackWriter(tmp_path)
    reader = playback_meter.PlaybackReader(tmp_path)
    try:
        writer.describe(
            {"title": "Deploy", "source": "Codex", "_origin": "hub", "_thread": "t-1", "_progress_kind": "opening"},
            "Diana",
        )
        stream = Mock(write=Mock(return_value=False))
        writer.write(stream, np.full(960, 0.25, dtype=np.float32))
        frame = reader.read()
        assert frame is not None
        assert frame.opening is True
        assert frame.origin == "hub"
    finally:
        writer.close()
        reader.close()


def test_portrait_hair_boost_amps_chrominance_without_tinting_greyscale():
    from PIL import Image

    img = Image.new("RGBA", (4, 1))
    img.putpixel((0, 0), (120, 120, 120, 255))  # greyscale face pixel
    img.putpixel((1, 0), (195, 150, 210, 255))  # lavender hair pixel matching _light_hair
    boosted = portrait_motion.boost_hair_speaking(img, "Lilac", 0.9)
    assert boosted.getpixel((0, 0)) == (120, 120, 120, 255)
    assert boosted.getpixel((1, 0)) != (195, 150, 210, 255)


def test_remote_backend_t3_inbox_approvals_and_route_hint_contracts():
    client = backend.RemoteBackend("https://hub.test", "fixture")
    cancel = backend.RequestCancellation(lambda: True)

    # Route hint forwarded on /v1/route
    client._local_transcription = Mock(return_value=("ship it", "en", False))
    client._json = Mock(return_value={
        "transcript": "ship it", "message": "ship it", "verdict": "send",
        "smart_reason": "recent_followup", "candidates": [{"origin": "hub", "thread": "t-1"}],
    })
    client.recognize_voice(
        b"\x00\x00" * 1600,
        cancellation=cancel,
        hint_target=("hub", "t-1"),
        hints={"language": "en", "names": [], "heard_as": {}},
    )
    route_body = client._json.call_args[0][1]
    assert route_body["hint_origin"] == "hub" and route_body["hint_thread"] == "t-1"

    # /v1/t3/action strict payload
    client._json = Mock(return_value={"ok": True})
    client.t3_action("hub", "t-1", "interrupt")
    assert client._json.call_args[0] == (
        "/v1/t3/action",
        {"origin": "hub", "thread": "t-1", "action": "interrupt", "confirmed": True},
    )

    attempt = str(uuid.uuid4())
    rev = "a" * 64
    client.t3_action("hub", "t-1", "answer", requestId="req-1", answers={"q1": ["Yes"]}, revision=rev, attempt=attempt)
    assert client._json.call_args[0][1] == {
        "origin": "hub", "thread": "t-1", "action": "answer", "confirmed": True,
        "requestId": "req-1", "answers": {"q1": ["Yes"]}, "revision": rev, "attempt": attempt,
    }

    # /v1/t3/photo single vs multi
    client._json = Mock(return_value=backend.DeliveryReply({"ok": True}, 200))
    client.t3_photo("hub", "t-1", ["AAAA"], caption="one", attempt=attempt)
    assert "image" in client._json.call_args[0][1] and "images" not in client._json.call_args[0][1]
    client.t3_photo("hub", "t-1", ["AAAA", "BBBB"], caption="two", attempt=attempt)
    assert client._json.call_args[0][1]["images"] == ["AAAA", "BBBB"]

    # /v1/t3/attachment chunked assembly
    chunk1 = b"x" * (192 * 1024)
    chunk2 = b"tail"
    calls = [
        {"thread": "t-1", "ref": "att_1", "offset": 0, "data": base64.b64encode(chunk1).decode("ascii")},
        {"thread": "t-1", "ref": "att_1", "offset": len(chunk1), "data": base64.b64encode(chunk2).decode("ascii")},
    ]
    client._json = Mock(side_effect=calls)
    assembled = client.t3_attachment("hub", "t-1", "att_1")
    assert assembled == chunk1 + chunk2

    # Inbox pin / settle / snooze
    client._json = Mock(return_value={"ok": True})
    client.inbox_pin("hub", "t-1", True)
    assert client._json.call_args[0] == (
        "/v1/inbox/pin",
        {"origin": "hub", "thread": "t-1", "pinned": True, "confirmed": True},
    )
    client.inbox_settle("hub", "t-1", False)
    assert client._json.call_args[0] == (
        "/v1/inbox/settle",
        {"origin": "hub", "thread": "t-1", "settled": False, "confirmed": True},
    )

    # Approvals list + decision
    client._json = Mock(return_value={"enabled": True, "desktop_approve": True, "requests": [{"id": "ap-1"}]})
    snap = client.approvals()
    assert snap["desktop_approve"] is True and len(snap["requests"]) == 1
    client._json = Mock(return_value={"ok": True})
    client.answer_approval("ap-1", "approve")
    assert client._json.call_args[0] == ("/v1/approvals/ap-1/answer", {"decision": "approve", "confirmed": True})


def test_smart_router_unaddressed_voice_auto_sends_and_supports_retarget():
    from test_windows_talk import FakeDesk

    desk = FakeDesk()
    target_a = dict(desk.target, origin="devbox", thread="t-1", name="API Server", label="API Server")
    target_b = dict(desk.target, origin="desk-pc", thread="t-2", name="Tray UI", label="Tray UI")
    desk.result.update(
        address="",
        transcript="run the unit tests now",
        message="run the unit tests now",
        verdict="send",
        smart_reason="topic_match",
        auto_send_voice=True,
        cooldown_seconds=2.5,
        candidates=[target_a],
        sessions=[target_a, target_b],
    )
    desk.talk.tap(hint=("desk-pc", "t-2"))
    desk.tick(1)
    desk.tick(2)
    assert desk.talk.draft is not None
    result, _window, _expiry, deadline = desk.talk.draft
    assert result.get("recipient_required") is not True
    assert result["candidates"][0]["origin"] == "devbox"
    assert deadline is not None

    # 1-click recipient switch updates target and pauses auto-send for review.
    assert desk.talk.retarget_draft(target_b) is True
    assert desk.talk.draft[0]["candidates"][0]["origin"] == "desk-pc"
    assert desk.talk.draft[3] is None


def test_wave2_control_glyphs_and_backdrop_focus_translucency():
    from desktop.windows import backdrop as bp
    from desktop.windows import control_glyphs as cg

    required = {
        "Close", "Back", "Chevron up", "Chevron down", "Chevron right",
        "More", "Stop", "Photo", "Copy", "Agents", "Search", "Older",
        "Snoozed", "Approvals", "Check", "Swap", "Plus", "Minus",
    }
    assert required <= cg.CONTROL_GLYPHS
    for name in required:
        rgba = cg.glyph_image(name, 20, "#F3F4F6")
        assert rgba is not None and rgba.size == (20, 20)

    # Focused vs unfocused/pinned backdrop translucency (Mac Build 31 parity).
    glass = bp.Backdrop(50)
    assert glass.focused is True and glass.effective_opacity == 50
    glass.set_focused(False)
    assert glass.focused is False and glass.effective_opacity == 21
    glass.set_opacity(100)
    assert glass.effective_opacity == 100


def test_wave2_speaker_auto_collapse_and_unified_workspace_height(monkeypatch, tmp_path):
    from desktop.windows.app import App
    from desktop.windows.tray import _HOME_HEIGHT_DIP, _WORKSPACE_HEIGHT_DIP, _WORKSPACE_PAGES
    from test_windows_tray import make_tray

    assert _HOME_HEIGHT_DIP == 560 and _WORKSPACE_HEIGHT_DIP == 560
    assert {"settings", "health", "threads", "thread", "echo"} <= _WORKSPACE_PAGES

    _, root, _ = make_tray(monkeypatch)
    root.hotkeys = {}
    backend = Mock(push_enabled=True, voice_enabled=True)
    app = App(root, tmp_path / "tray.json", {}, backend, "pc", "", smoke=True)
    try:
        app.reachable = True
        app.state = {
            "speaker": "pc",
            "devices": [
                {"id": "pc", "name": "Windows laptop", "online": True},
                {"id": "mac", "name": "MacBook Pro", "online": True},
            ],
        }
        tray = app.tray
        assert tray.speaker_output_open is False
        tray.speaker_output_open = True
        # Selecting the ALREADY-active speaker still auto-collapses immediately.
        app.output_action("speaker", "pc")
        assert tray.speaker_output_open is False

        # Selecting a different speaker also auto-collapses immediately.
        tray.speaker_output_open = True
        app.submit = Mock()
        app.output_action("speaker", "mac")
        assert tray.speaker_output_open is False

        # Entering any sub-page or toggling pin/compact also resets speaker_output_open.
        tray.speaker_output_open = True
        app.enter_page("threads")
        assert tray.speaker_output_open is False
    finally:
        app.quit()


def test_wave2_dropdown_supports_action_buttons_without_current(tk_root, monkeypatch):
    from tkinter import ttk
    from types import SimpleNamespace
    from desktop.windows.theme import DARK, Theme
    from test_windows_tray import make_tray

    tray, root, _ = make_tray(monkeypatch)
    styles = root.theme = Theme(tk_root, read=lambda: ("dark", DARK))
    root.after_idle.side_effect = lambda run: run()
    tray.popup = tk_root
    tray.pages = SimpleNamespace(sheet=None, current=None)
    btn = ttk.Button(tk_root, text="•••", style="Quiet.TButton")
    btn.pack(anchor="e", padx=12, pady=24)
    tk_root.geometry("408x300")
    tk_root.deiconify()
    tk_root.update()
    chosen = []
    try:
        tray.dropdown(btn, [("Pin thread", lambda: chosen.append("pin")),
                            ("Archive thread", lambda: chosen.append("archive"))])
        assert tray.choice_overlay is not None
        frame, opener = tray.choice_overlay
        assert opener is btn
        assert frame.winfo_width() >= styles.px(196) or int(frame.place_info()["width"]) >= styles.px(196)
        frame.picker.focus_force()
        tk_root.update()
        frame.picker.event_generate("<Return>")
        assert chosen == ["pin"] and tray.choice_overlay is None
    finally:
        tray.close_dropdown()
        btn.destroy()
        tk_root.withdraw()
        styles.close()


def test_open_pair_phone_live_submit_renders_qr_canvas(tk_root, monkeypatch, tmp_path):
    import time
    import tkinter as tk
    from desktop.windows.app import App
    from desktop.windows.pages import Pages
    from desktop.windows.theme import DARK, Theme
    from test_windows_tray import make_tray

    _, root, _ = make_tray(monkeypatch)
    styles = root.theme = Theme(tk_root, read=lambda: ("dark", DARK))
    root.tk = tk_root
    root.hotkeys = {}
    queued = []
    root.call_soon.side_effect = lambda fn: queued.append(fn)
    root.after_idle.side_effect = lambda fn: fn()

    backend = Mock(push_enabled=True, voice_enabled=True, pairing_rejected=False)
    backend.pair_phone.return_value = {
        "ready": True,
        "device": "phone",
        "name": "Phone",
        "hub_url": "https://hub.example.ts.net:8443",
        "link": "hearwire://pair?url=https%3A%2F%2Fhub.example.ts.net%3A8443&token=test-tok",
        "qr_rows": ["1110111", "1010101", "1110111", "0000000", "1110111", "1010101", "1110111"],
    }
    app = App(root, tmp_path / "tray.json", {}, backend, "laptop", "", smoke=False)
    host = tk.Toplevel(tk_root)
    host.panel_style = "TFrame"
    host.withdraw()
    app.tray.panel = host
    app.tray.popup = host
    app.tray.pages = Pages(app.tray, host)
    try:
        app.open_pair_phone()
        deadline = time.monotonic() + 3.0
        while not queued and time.monotonic() < deadline:
            time.sleep(0.01)
        while queued:
            queued.pop(0)()
        tk_root.update_idletasks()
        backend.pair_phone.assert_called_once_with(action="mint", replace=True)
        win = app.windows.get("pair_phone")
        assert win is not None

        def walk(widget):
            yield widget
            for child in widget.winfo_children():
                yield from walk(child)

        canvases = [w for w in walk(win) if isinstance(w, tk.Canvas) and str(w.cget("bg")).upper() == "#FFFFFF"]
        assert len(canvases) == 1
        assert len(canvases[0].find_all()) > 10
    finally:
        app.quit()
        host.destroy()
        styles.close()


def test_build37_soft_outline_matches_the_flat_panel_grounds():
    """Mac Build 37 parity: the outline is mixed toward the exact ground it is drawn on."""
    from desktop.windows import backdrop as bp

    for mode, palette in (("light", theme.LIGHT), ("dark", theme.DARK)):
        assert palette["bg"].upper() == bp.OUTLINE_GROUNDS[mode]
        assert palette["outer_line"] == bp.OUTER_LINES[mode] != bp.HARD_OUTER_LINES[mode]
