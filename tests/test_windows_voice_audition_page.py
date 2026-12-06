"""The real Settings page: Play auditions on Bella's output without staging; Save writes one choice.

Drives the real App, Tray and Voice section on Tk (private desktop only, as test_windows_button_sweep),
against the loopback fixture hub. Each Play fetches a real AAC preview over loopback, decodes it and
plays through mix_route into a file-backed stand-in for PortAudio. Windows' default is the cable and
Bella's output is USB Headset. Nothing opens a real device, microphone or hub.
"""
import array
import os
import time

import pytest

from test_windows_button_sweep import control, make_app, press, private_desktop, pump, scroll_into_view, wait_for  # noqa: F401
from test_windows_voice_audition import (  # noqa: F401
    RATE, TONES, Sink, clips, dominant_hz, no_real_playback, rig, served)
from test_windows_voice_remote import voice_hub, voice_row  # noqa: F401

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows tray widgets")


def blank_png(size, *_args):
    """A transparent PNG, standard library only, standing in for Pillow artwork."""
    import struct
    import zlib

    width, height = (size if isinstance(size, tuple) else (size, size))

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    rows = b"".join(b"\0" + b"\0" * 4 * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


@pytest.fixture(autouse=True)
def no_pillow(monkeypatch):
    """Pillow is not in the signed runtime used here: draw the artwork blank. Layout is unchanged."""
    from desktop.windows import icon, portrait, theme, tray

    monkeypatch.setattr(tray, "tray_rgba", lambda size, *_args, **_kwargs: bytes(4 * size * size))
    monkeypatch.setattr(theme, "glyph_png", lambda _label, size, _ink: blank_png(size))
    monkeypatch.setattr(icon, "silhouette_png", blank_png)
    monkeypatch.setattr(icon, "app_rgba", lambda size: bytes(4 * size * size))
    monkeypatch.setattr(portrait, "portrait_png", lambda size, *_args, **_kwargs: blank_png(size))


def expand_default_voice(app, page):
    """Open the Default voice group with its own toggle, unless an earlier test left it open."""
    names = ("Expand Default voice", "Collapse Default voice")
    wait_for(lambda: any(control(page, "TButton", name=name) for name in names), 5)   # the catalogue arrived
    toggle = control(page, "TButton", name=names[0])
    if toggle is not None:
        scroll_into_view(app, toggle)
        press(toggle)
    wait_for(lambda: control(page, "TButton", name=names[1]) is not None)


def test_settings_play_steps_voices_on_usb_headset_and_save_selects_one(make_app, voice_hub, served, rig,
                                                                      monkeypatch):
    from desktop.windows import mix_route

    hub = voice_hub
    hub.state.update(desktop_voice_settings=True)
    hub.catalogue["voices"] = [voice_row(name, preview=f"/v1/voices/{name}/preview.m4a")
                               for name in ("bella", "heart", "clara", "diana")]
    real_play = mix_route._play
    monkeypatch.setattr(mix_route, "_play", lambda *args, **kwargs: real_play(*args, sd=rig.sink, **kwargs))
    previews = []

    def voice_preview(voice, path):          # the real loopback read of a real, playable preview
        previews.append(voice)
        return served.backend.voice_preview(voice, path)

    monkeypatch.setattr(hub.backend, "voice_preview", voice_preview)
    rig.sink.realtime = True
    app = make_app(hub.backend)
    app.sound_mix_root = lambda: rig.root    # this PC's speaker: USB Headset behind the cable
    app.snapshot(dict(hub.state))
    app.open_settings()
    pump(0.2)
    page = app.windows["settings"]
    voice = page.voice
    expand_default_voice(app, page)
    wait_for(lambda: control(page, "TButton", name="Preview Heart") is not None)
    hub.writes.clear()

    def play(name):
        before = len(rig.sink.streams)
        button = control(page, "TButton", name="Preview " + name.title())
        scroll_into_view(app, button)
        press(button)
        assert app.preview_id == name, (voice.status, len(rig.sink.streams), previews)
        assert control(page, "TButton", name="Stop preview " + name.title()) is not None
        wait_for(lambda: app.preview_id is None, 10)
        assert control(page, "TButton", name="Preview " + name.title()) is not None
        stream = rig.sink.streams[before]
        assert Sink.DEVICES[stream.device]["name"] == "Headphones (USB Headset)", name
        assert stream.ended == "stop" and abs(dominant_hz(stream.pcm, stream.rate) - TONES[name]) < 15, name
        assert array.array("f", stream.file.read_bytes()) == stream.pcm

    for name in ("heart", "diana", "clara"):
        play(name)
    assert previews == ["heart", "diana", "clara"]
    assert not voice.changes and not hub.writes and hub.catalogue["default"] == "bella"   # Play never stages

    # Switch mid-line with the next row's Play, then the row's own Stop: each cuts the line at once.
    before = len(rig.sink.streams)
    press(control(page, "TButton", name="Preview Heart"))
    wait_for(lambda: len(rig.sink.streams) > before and len(rig.sink.streams[-1].pcm) > 0, 5)
    press(control(page, "TButton", name="Preview Bella"))
    assert app.preview_id == "bella" and control(page, "TButton", name="Preview Heart") is not None
    wait_for(lambda: len(rig.sink.streams) > before + 1 and len(rig.sink.streams[-1].pcm) > 0, 5)
    press(control(page, "TButton", name="Stop preview Bella"))
    assert app.preview_id is None
    wait_for(lambda: rig.sink.streams[-1].ended is not None, 5)
    cut_heart, cut_bella = rig.sink.streams[before:]
    assert cut_heart.ended == cut_bella.ended == "abort"
    assert len(cut_heart.pcm) < 0.5 * RATE and len(cut_bella.pcm) < 0.5 * RATE
    assert abs(dominant_hz(cut_bella.pcm, RATE) - TONES["bella"]) < 25
    pump(0.3)
    assert not voice.status and not voice.changes and not hub.writes

    use = control(page, "TRadiobutton", name="Use Clara")
    scroll_into_view(app, use)
    press(use)
    assert voice.changes == {("voice", None): "clara"} and not hub.writes
    play("diana")                            # auditioning another voice keeps the staged choice
    assert voice.changes == {("voice", None): "clara"} and not hub.writes

    save = control(page, "TButton", text="Save")
    press(save)
    wait_for(lambda: hub.writes and not voice.saving, 5)
    pump(0.1)
    assert hub.writes == [("POST", "/v1/voices", {"voice": "clara"})]
    assert hub.catalogue["default"] == "clara" and app.voice_catalogue["default"] == "clara"
    assert app.default_voice_name == "Clara"
    assert all(Sink.DEVICES[s.device]["name"] != Sink.DEVICES[0]["name"] for s in rig.sink.streams)

    # Save closed Settings. Open it again: Clara is now the hub's confirmed default.
    pump(0.1)
    assert "settings" not in app.windows
    app.open_settings()
    pump(0.2)
    page = app.windows["settings"]
    voice = page.voice
    expand_default_voice(app, page)
    pump(0.1)
    assert control(page, "TRadiobutton", name="Use Clara").instate(["selected"])

    # Bella starts speaking: Play refuses to talk over her and says so; nothing is selected.
    (rig.root / "speaking").write_text("")
    before = len(rig.sink.streams)
    button = control(page, "TButton", name="Preview Diana")
    scroll_into_view(app, button)
    press(button)
    wait_for(lambda: app.preview_id is None and "diana" in voice.status, 5)
    assert voice.status["diana"] == "Bella is speaking. Preview again when she finishes."
    (rig.root / "speaking").unlink()

    # The catalogue says Heart is installed but the hub can't find it: say so, re-read the list.
    served.missing.add("heart")
    reads = len(hub.reads)
    pump(0.1)
    button = control(page, "TButton", name="Preview Heart")
    scroll_into_view(app, button)
    press(button)
    wait_for(lambda: app.preview_id is None and "heart" in voice.status, 5)
    assert voice.status["heart"] == "The hub didn’t find this voice. Refreshing the voice list."
    wait_for(lambda: "/v1/voices" in hub.reads[reads:], 5)
    hub.catalogue["voices"] = [row for row in hub.catalogue["voices"] if row["id"] != "heart"]
    voice.refresh()
    wait_for(lambda: control(page, "TButton", name="Preview Heart") is None, 5)
    assert len(rig.sink.streams) == before
    assert hub.writes == [("POST", "/v1/voices", {"voice": "clara"})] and hub.catalogue["default"] == "clara"
