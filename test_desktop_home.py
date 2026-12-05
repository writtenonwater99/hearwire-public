"""Portable checks for tray preferences and window-management decisions."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from desktop.windows import tray
from desktop.windows.app import App
from desktop.windows.backend import load_settings
from desktop.windows.outer_glow import LayeredImage
from desktop.windows.panel import recipient_line
from desktop.windows.playback_meter import PlaybackFrame, thread_fingerprint


def test_talk_hint_is_consumed_once_when_a_tap_really_opens_the_microphone():
    app = App.__new__(App)
    app.settings = {}
    app.root = Mock()
    app.tray = Mock()
    app.icon = Mock()
    app.dismiss = Mock()
    app.compact_talk = None
    app.talk_page_visible = Mock(return_value=True)
    app.talk = SimpleNamespace(capture=SimpleNamespace(mode="tap", recipient_changed=False))
    app.recording(False)
    assert "talk_face_seen" not in app.settings
    app.root.after_idle.assert_not_called()
    app.recording(True)
    app.recording(False)
    app.recording(True)
    assert app.settings["talk_face_seen"] is True
    app.root.after_idle.assert_called_once_with(app.save_talk_face_hint)


def test_reply_recipient_is_hidden_only_for_the_same_fingerprinted_thread():
    thread = thread_fingerprint("local-origin", "actual-thread")
    reply = PlaybackFrame((0,) * 4, "A shared title", "Claude", "Bella", thread)
    other = PlaybackFrame((0,) * 4, reply.title, reply.agent, reply.voice,
                          thread_fingerprint("another-origin", "actual-thread"))
    legacy = PlaybackFrame((0,) * 4, reply.title, reply.agent, reply.voice)
    model = {"target": "To Claude · A shared title", "reply_thread": thread}
    assert recipient_line(model, reply) == ""
    for frame in (other, legacy, None):
        assert recipient_line(model, frame) == model["target"]
    assert recipient_line(dict(model, capture_target="To Codex · Recording destination"), reply) == (
        "To Codex · Recording destination")


def test_speaker_output_disclosure_defaults_closed_and_toggles_in_place(tmp_path, monkeypatch):
    """Mac Build 34 parity: the speaker-output list starts closed on every launch, opens and
    closes in place on the Home page, and never resizes the panel or persists a preference."""
    shell = Mock()
    monkeypatch.setattr(tray, "_Shell", Mock(return_value=shell))
    root = Mock(theme=SimpleNamespace(px=lambda x: x, low_resource=True))
    config = tmp_path / "tray.json"
    app = App.__new__(App)
    app.config, app.smoke, app.settings = config, False, {}
    app.mic_active = False
    icon = tray.Tray(root, app)
    assert not icon.speaker_output_open
    icon.refresh_top = Mock()
    icon.toggle_speaker_output()                  # no panel open yet: nothing to disclose
    assert not icon.speaker_output_open
    icon.popup, icon.pinned = Mock(), False
    icon.toggle_speaker_output()
    assert icon.speaker_output_open and icon.rendered is None
    icon.output_expanded, icon.output_order = True, ("a", "b")
    icon.toggle_speaker_output()
    assert not icon.speaker_output_open and not icon.output_expanded and icon.output_order == ()
    icon.toggle_speaker_output()
    icon.collapse_speaker_output()
    assert not icon.speaker_output_open
    assert icon.refresh_top.call_count == 4
    icon.pinned = True                            # a pinned panel keeps its layout
    icon.toggle_speaker_output()
    assert not icon.speaker_output_open
    shell.resize.assert_not_called()
    assert not config.exists()
    assert not tray.Tray(root, SimpleNamespace(settings=load_settings(config))).speaker_output_open


@pytest.mark.parametrize("ink_above_owner", [False, True])
def test_visible_ink_repositions_only_if_the_pinned_owner_covers_it(ink_above_owner):
    owner, ink, hotspot, another_app = 100, 200, 300, 400
    order = [another_app, ink, hotspot, owner] if ink_above_owner else [another_app, hotspot, owner, ink]

    def neighbor(hwnd, relation):
        if relation == 4:  # GW_OWNER
            return owner if hwnd in (ink, hotspot) else None
        assert relation == 3  # GW_HWNDPREV
        index = order.index(hwnd)
        return order[index - 1] if index else None

    api = SimpleNamespace(neighbor=neighbor, style=lambda *_: 8, visible=lambda _: True,
                          setpos=Mock(return_value=True))
    layer = LayeredImage(title="Hearwire glass ink")
    image = SimpleNamespace(size=(1, 1))
    layer.api, layer.owner, layer.hwnd = api, owner, ink
    layer.last = image, 0, 0
    layer.bitmap = SimpleNamespace(size=SimpleNamespace(cx=1, cy=1))
    assert layer.paint(owner, image, 0, 0)
    if ink_above_owner:
        api.setpos.assert_not_called()
    else:
        api.setpos.assert_called_once_with(ink, hotspot, 0, 0, 0, 0, 0x0253)
