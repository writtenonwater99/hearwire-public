import threading
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from desktop.windows import caption_channel, playback_meter
import hub_store
import mac_caption_channel
import mac_playback_meter
from test_speaker_fakes import FakeEngine, load_speaker, make_speaker


PCM = np.ones(960)
OUT = SimpleNamespace(write=lambda _: False)


@pytest.fixture(params=["Windows", "Mac"])
def transport(request, tmp_path, monkeypatch):
    cleared = threading.Event()
    caption = []

    def publish(*value):
        caption[:] = [value]
        cleared.clear()

    def clear():
        caption.clear()
        cleared.set()

    create = lambda _: SimpleNamespace(publish=publish, clear=clear, close=clear)
    if request.param == "Windows":
        monkeypatch.setattr(playback_meter, "_mapping", lambda _: None)
        monkeypatch.setattr(caption_channel, "CaptionWriter", create)
        meter = playback_meter.PlaybackWriter(tmp_path, captions=True)
    else:
        monkeypatch.setattr(mac_caption_channel, "CaptionPublisher", create)
        meter = mac_playback_meter.PlaybackMeter(tmp_path, captions=True)
    try:
        yield meter, caption, cleared
    finally:
        meter.close()


def test_caption_expires_while_no_more_pcm_is_accepted(transport):
    meter, caption, cleared = transport
    meter.caption_start({})
    meter.caption_piece(0, "Active")
    meter.write(OUT, PCM)
    assert caption[0][2] == "Active"
    assert cleared.wait(1) and not caption


@pytest.mark.parametrize("failed", [False, True])
def test_silent_or_failed_piece_revokes_previous_caption_at_boundary(transport, failed):
    meter, caption, cleared = transport
    meter.caption_start({})
    meter.caption_piece(0, "First")
    meter.write(OUT, PCM)
    meter.caption_boundary()
    assert caption[0][2] == "First"
    if failed:
        meter.caption_piece(1, "Failed halfway")
        meter.write(OUT, PCM)
        assert caption[0][2] == "Failed halfway"
    meter.caption_boundary(failed=failed)
    assert cleared.is_set() and not caption


def test_suspend_clears_and_discards_the_inline_restore(transport):
    meter, caption, _ = transport
    meter.caption_start({})
    meter.caption_piece(0, "Reply")
    meter.write(OUT, PCM)
    with meter.inline():
        meter.caption_start({"kind": "notify", "_policy_priority": "question"}, inline=True)
        meter.caption_piece(0, "Alert")
        meter.write(OUT, PCM)
        meter.caption_power(True)
        assert not caption
        meter.caption_start({})
        meter.caption_piece(0, "Suspended")
        meter.write(OUT, PCM)
        assert not caption
        meter.caption_power(False)
    meter.caption_piece(1, "Pre-suspend reply continued")
    meter.write(OUT, PCM)
    assert not caption
    meter.caption_start({})
    meter.caption_piece(0, "New reply")
    meter.write(OUT, PCM)
    assert caption[0][2] == "New reply"


@pytest.mark.parametrize(("action", "target"), [("mute", None), ("switch", "other")])
def test_mute_or_switch_during_speech_keeps_the_piece_live_until_finish(transport, tmp_path, monkeypatch, action, target):
    from hook import routing

    meter, caption, cleared = transport
    mod = load_speaker(tmp_path, monkeypatch)
    monkeypatch.setattr(routing, "host", "")
    monkeypatch.setattr(routing, "device", "laptop")
    monkeypatch.setattr(routing, "directory", str(tmp_path))
    monkeypatch.setattr(routing, "settings", {"hub_serve": True})
    hub_store.initialize(tmp_path)
    with hub_store.locked(tmp_path):
        for device in ("laptop", "other"):
            hub_store.register(tmp_path, device, device, "windows", "laptop", "ssh")
    hub_store.change(tmp_path, "switch", "laptop")
    speaker = make_speaker(mod, engine=FakeEngine(chunks=3, size=960),
                           config={"switch_cue": False, "switch_name": False})
    speaker._playback_meter = meter
    observed = []

    def change_output(_stream, pcm):
        if speaker.sd.n_writes == 1:
            hub_store.change(tmp_path, action, target)
        if np.any(pcm):
            observed.append(caption[0][2] if caption else None)

    speaker.sd.on_write = change_output
    assert speaker.speak({"text": "First reply", "announced": True})
    assert (tmp_path / "speaker").read_text().strip() == (target or "muted")
    assert observed == [None, "First reply", "First reply"]
    assert speaker.stream is not None
    assert cleared.is_set() and not caption


@pytest.mark.parametrize("platform", ["windows", "mac"])
def test_expiry_worker_start_failure_releases_publisher_and_preserves_audio(tmp_path, monkeypatch, platform):
    publisher = Mock()
    start = threading.Thread.start

    def start_without_expiry(thread):
        if thread.name == "caption expiry":
            raise RuntimeError("cannot start thread")
        start(thread)

    monkeypatch.setattr(threading.Thread, "start", start_without_expiry)
    if platform == "windows":
        monkeypatch.setattr(playback_meter, "_mapping", lambda _: None)
        monkeypatch.setattr(caption_channel, "CaptionWriter", lambda _: publisher)
        meter = playback_meter.PlaybackWriter(tmp_path, captions=True)
    else:
        monkeypatch.setattr(mac_caption_channel, "CaptionPublisher", lambda _: publisher)
        meter = mac_playback_meter.PlaybackMeter(tmp_path, captions=True)
    try:
        publisher.close.assert_called_once_with()
        assert meter._captions is None and meter._caption_worker is None
        meter.caption_start({})
        meter.caption_piece(0, "Audio still plays")
        sink = Mock()
        meter.write(sink, PCM)
        sink.write.assert_called_once()
        publisher.publish.assert_not_called()
    finally:
        meter.close()


def test_mac_publisher_start_failure_preserves_audio(tmp_path, monkeypatch):
    monkeypatch.setattr(mac_caption_channel, "CaptionPublisher", Mock(side_effect=RuntimeError("cannot start thread")))
    meter = mac_playback_meter.PlaybackMeter(tmp_path, captions=True)
    try:
        sink = Mock()
        meter.write(sink, PCM)
        sink.write.assert_called_once()
        assert meter._captions is None and meter._caption_worker is None
    finally:
        meter.close()
