from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from desktop.windows import caption_channel as channel
from desktop.windows.captions import Captions
from desktop.windows.playback_meter import PlaybackWriter


def test_caption_snapshot_is_bounded_and_rejects_an_incomplete_write():
    encoded = channel.payload("你好" * 5000)
    header = channel._HEADER
    assert len(encoded) + header.size <= channel._SIZE
    assert len(encoded) + header.size > channel._SIZE - 3
    assert encoded.decode("utf-8")
    assert channel.snapshot(header.pack(3, 82, 27, 2, len(encoded)) + encoded) is None
    frame = channel.snapshot(header.pack(4, 82, 27, 2, len(encoded)) + encoded)
    assert (frame.pid, frame.utterance, frame.piece) == (82, 27, 2)
    assert frame.text.startswith("你好")
    assert "你好" not in repr(frame)
    assert channel.snapshot(header.pack(4, 82, 27, 2, 0)).text == ""
    assert channel.snapshot(header.pack(4, 0, 0, 0, 0)) is None
    assert channel.snapshot(b"\0" * (header.size - 1)) is None
    assert channel.snapshot(header.pack(4, 82, 27, 2, 12) + b"short") is None


def test_caption_mapping_scrubs_previous_bytes_on_shorter_replacement_hold_and_clear():
    import ctypes

    data = ctypes.create_string_buffer(channel._SIZE)
    writer = channel.CaptionWriter.__new__(channel.CaptionWriter)
    writer.address = ctypes.addressof(data)
    writer.rev = 0
    writer.channel = Mock()
    writer.publish(19, 0, "Long fixture phrase")
    assert channel.snapshot(data.raw).text == "Long fixture phrase"
    writer.publish(19, 1, "Next")
    assert channel.snapshot(data.raw).text == "Next"
    assert not any(data.raw[channel._HEADER.size + 4:])
    writer.publish(19, 1, "")
    assert channel.snapshot(data.raw).text == ""
    assert not any(data.raw[channel._HEADER.size:])
    writer.clear()
    assert not any(data.raw[4:]) and channel.snapshot(data.raw) is None
    assert writer.channel.signal.call_count == 4


@pytest.fixture
def writer(monkeypatch, tmp_path):
    from desktop.windows import playback_meter

    monkeypatch.setattr(playback_meter, "_mapping", lambda _: None)
    events = []
    monkeypatch.setattr(channel, "CaptionWriter", lambda _: SimpleNamespace(
        publish=lambda run, index, text: events.append(("caption", index, text)),
        clear=lambda: events.append(("clear",)), close=lambda: None))
    writer = PlaybackWriter(tmp_path, captions=True)
    yield writer, events
    writer.close()


@pytest.mark.parametrize("job", [{"kind": "notify"}, {"_policy_headphones_only": True},
                                 {"kind": "notify", "_policy_priority": "permission", "_policy_headphones_only": True}])
def test_private_jobs_and_plain_notifications_never_publish(writer, job):
    meter, events = writer
    meter.caption_start(job)
    meter.caption_piece(0, "Private")
    meter.write(SimpleNamespace(write=lambda pcm: False), np.ones(960))
    meter.finish(SimpleNamespace(latency=0))
    assert events == []


def test_caption_advances_only_after_audio_acceptance_and_clears_on_finish(writer):
    meter, events = writer
    out = SimpleNamespace(write=lambda pcm: events.append(("audio", bool(np.any(pcm)))))
    meter.caption_start({"reply_origin": "another-machine"})
    meter.caption_piece(0, "Failed piece")
    meter.write(out, np.zeros(960))
    meter.caption_boundary()
    meter.write(out, np.ones(960))
    meter.caption_piece(1, "Spoken summary")
    meter.write(out, np.ones(1920))
    meter.finish(SimpleNamespace(latency=0))
    assert events == [("audio", False), ("audio", True), ("audio", True),
                      ("caption", 1, "Spoken summary"), ("audio", True), ("clear",)]


@pytest.mark.parametrize("priority", ["permission", "question"])
def test_inline_alert_takes_over_until_the_reply_resumes(writer, priority):
    meter, events = writer
    out = SimpleNamespace(write=lambda pcm: False)
    pcm = np.ones(960)
    meter.caption_start({"reply_origin": "another-machine"})
    original = meter._caption_run
    meter.caption_piece(0, "Initial reply")
    meter.write(out, pcm)
    with meter.inline():
        meter.caption_start({"kind": "notify", "_policy_priority": priority}, inline=True)
        assert meter._caption_run != original
        meter.caption_piece(0, "Alert")
        meter.write(out, pcm)
    assert meter._caption_run != original
    meter.caption_piece(1, "Resumed reply")
    meter.write(out, pcm)
    assert events == [("caption", 0, "Initial reply"), ("caption", 0, ""), ("caption", 0, "Alert"),
                      ("caption", 0, ""), ("caption", 1, "Resumed reply")]


def test_interrupted_and_failed_output_leave_no_caption(writer):
    meter, events = writer
    out = SimpleNamespace(write=Mock(side_effect=OSError("Fixture sink failed")))
    pcm = np.ones(960)
    meter.caption_start({"reply_origin": "another-machine"})
    meter.caption_piece(0, "Speech that never played")
    with pytest.raises(OSError):
        meter.write(out, pcm)
    assert events == []
    meter.clear()
    meter.caption_start({})
    meter.caption_piece(0, "Speech that played")
    meter.write(SimpleNamespace(write=lambda _: False), pcm)
    meter.clear()  # The speaker aborts the meter on skip, hold, and error.
    assert events == [("caption", 0, "Speech that played"), ("clear",)]


def test_caption_view_reserves_height_and_drops_text_and_reader_when_unavailable(monkeypatch):
    canvas = Mock(winfo_width=Mock(return_value=120), winfo_height=Mock(return_value=90))
    constructor = Mock(return_value=canvas)
    monkeypatch.setattr("tkinter.Canvas", constructor)
    font = Mock()
    font.measure.side_effect = lambda text: 8 * len(text)
    font.metrics.return_value = 14
    reader = Mock()
    reader.read.side_effect = [channel.Caption(10, 11, 0, "First short sentence."),
                               channel.Caption(10, 11, 1, "This reply wraps over many lines."), None]
    monkeypatch.setattr("desktop.windows.captions.CaptionReader", Mock(return_value=reader))
    theme = Mock(px=lambda x: x, low_resource_preference=True, mode="dark", accent_colors=False,
                 body_font=font, title_font=font, colors={"bg": "#11141A", "fg": "#FFF", "muted": "#EEE"})
    theme.glass_text_active.return_value = False
    tray = SimpleNamespace(root=SimpleNamespace(theme=theme), controller=SimpleNamespace(default_voice_name="Bella"))
    parent, heading = object(), object()
    viewport = Mock(winfo_viewable=Mock(return_value=True))
    allowed = Mock(return_value=True)
    playing = Mock(return_value=True)
    view = Captions(tray, parent, viewport, ".", allowed, playing=playing, heading=heading)

    view.paint()
    view.refresh()
    view.refresh()
    assert view.previous[0].text == "First short sentence."
    assert view.current.piece == 1
    assert view.motion_job is None
    assert all(row.y + 14 <= 90 for row in view.rows)
    view.refresh()
    assert view.current is None and view.previous == ()
    playing.return_value = False
    view.refresh()
    assert view.reader is reader and view.current is None and reader.read.call_count == 3
    allowed.return_value = False
    view.refresh()
    reader.close.assert_called_once_with()
    assert view.reader is None and reader.read.call_count == 3
    assert constructor.call_args.kwargs["height"] == 90
    canvas.pack.assert_called_once_with(fill="x", expand=False, anchor="w", padx=0, after=heading, pady=(9, 4))
    assert all("height" not in call.kwargs for call in canvas.configure.call_args_list)
    canvas.pack_forget.assert_not_called()


def test_caption_listener_drops_the_dead_writer_wait_handle():
    reader = channel.CaptionReader.__new__(channel.CaptionReader)
    frame = channel.Caption(82, 27, 2, "Stale")
    reader.stop, reader.rejected_pid = 1, None
    reader.channel = Mock(event=2, read=Mock(return_value=frame),
                          live_process=Mock(return_value=3), wait=Mock(side_effect=[2, 0]))
    count = []
    reader._listen(lambda: count.append(reader.rejected_pid))
    assert count == [None, 82]
    assert [call.args[0] for call in reader.channel.wait.call_args_list] == [3, 2]
    assert reader.read() is None


@pytest.mark.parametrize("openable", [None, 3])
def test_caption_reader_refuses_a_writer_that_cannot_be_verified(openable):
    reader = channel.CaptionReader.__new__(channel.CaptionReader)
    reader.rejected_pid = None
    ch = reader.channel = channel._Channel.__new__(channel._Channel)
    ch.read = Mock(return_value=channel.Caption(82, 27, 2, "Stale"))
    ch.open_process = Mock(return_value=openable)
    ch.wait_one = Mock(return_value=0)
    ch.close_handle = Mock()
    assert reader.read() is None
    if openable:
        ch.close_handle.assert_called_once_with(openable)


@pytest.mark.parametrize(("card", "ink"), [("#F4F5F7", "#0D1420"), ("#181C23", "#F3F4F6")])
def test_all_speaking_swatches_keep_caption_ink_legible(card, ink):
    from desktop.windows.captions import caption_ground
    from desktop.windows.design import GLOW_COLOURS

    def luminance(color):
        levels = (channel / 255 for channel in bytes.fromhex(color[1:]))
        return sum(weight * (level / 12.92 if level <= .04045 else ((level + .055) / 1.055) ** 2.4)
                   for weight, level in zip((.2126, .7152, .0722), levels))

    for swatch, *_ in GLOW_COLOURS.values():
        low, high = sorted((luminance(ink), luminance(caption_ground(card, swatch))))
        assert (high + .05) / (low + .05) >= 4.5
