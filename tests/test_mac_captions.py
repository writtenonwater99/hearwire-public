"""The macOS speaker's captions: same scope and boundaries as Windows, over an account-private in-memory socket."""
import contextlib
import os
import socket
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

import mac_caption_channel as channel
import mac_playback_meter
from mac_playback_meter import PlaybackMeter

darwin = pytest.mark.skipif(sys.platform != "darwin", reason="macOS caption socket")


def test_frames_are_bounded_and_reject_malformed_input():
    data = channel.frame(82, 27, 2, "你好" * 5000)
    assert len(data) <= channel.SIZE
    caption = channel.snapshot(data[:channel.HEADER.size], data[channel.HEADER.size:])
    assert (caption.pid, caption.utterance, caption.piece) == (82, 27, 2)
    assert caption.text.startswith("你好") and "�" not in caption.text
    assert "你好" not in repr(caption)
    empty = channel.frame(82, 27, 2, "")
    assert channel.snapshot(empty[:channel.HEADER.size], b"").text == ""
    cleared = channel.frame(82, 0, 5, "never shown")
    assert channel.snapshot(cleared[:channel.HEADER.size], cleared[channel.HEADER.size:]) is None
    assert cleared[channel.HEADER.size:] == b""
    with pytest.raises(ValueError):
        channel.snapshot(b"XXXX" + data[4:channel.HEADER.size], data[channel.HEADER.size:])
    with pytest.raises(ValueError):
        channel.snapshot(data[:channel.HEADER.size], data[channel.HEADER.size:-1])


@pytest.fixture
def meter(monkeypatch, tmp_path):
    events = []
    monkeypatch.setattr(channel, "CaptionPublisher", lambda _root: SimpleNamespace(
        publish=lambda run, index, text: events.append(("caption", index, text)),
        clear=lambda: events.append(("clear",)), close=lambda: None))
    writer = PlaybackMeter(str(tmp_path), captions=True)
    yield writer, events
    writer.close()


@pytest.mark.parametrize("job", [{"kind": "notify"}, {"_policy_headphones_only": True}, {"kind": "cue"},
                                 {"kind": "notify", "_policy_priority": "permission", "_policy_headphones_only": True}])
def test_cues_plain_notifications_and_private_jobs_never_publish(meter, job):
    writer, events = meter
    writer.caption_start(job)
    writer.caption_piece(0, "Private")
    writer.write(SimpleNamespace(write=lambda pcm: False), np.ones(960, dtype=np.float32))
    writer.finish(SimpleNamespace(latency=0))
    assert events == []


def test_caption_follows_audio_acceptance_and_clears_on_finish(meter):
    writer, events = meter
    out = SimpleNamespace(write=lambda pcm: events.append(("audio", bool(np.any(pcm)))))
    writer.caption_start({"reply_origin": "another-machine"})
    writer.caption_piece(0, "Failed piece")
    writer.write(out, np.zeros(960, dtype=np.float32))
    writer.caption_boundary()
    writer.write(out, np.ones(960, dtype=np.float32))
    writer.caption_piece(1, "Spoken summary")
    writer.write(out, np.ones(1920, dtype=np.float32))
    writer.finish(SimpleNamespace(latency=0))
    assert events == [("audio", False), ("audio", True), ("audio", True),
                      ("caption", 1, "Spoken summary"), ("audio", True), ("clear",)]


@pytest.mark.parametrize("ending", ["clear", "close"])
def test_skip_interruption_or_failure_clears(meter, ending):
    writer, events = meter
    writer.caption_start({})
    writer.caption_piece(0, "Cut short")
    writer.write(SimpleNamespace(write=lambda pcm: False), np.ones(960, dtype=np.float32))
    getattr(writer, ending)()
    assert events[-1] == ("clear",)


@pytest.mark.parametrize("priority", ["permission", "question"])
def test_inline_alert_takes_over_until_the_reply_resumes(meter, priority):
    writer, events = meter
    out = SimpleNamespace(write=lambda pcm: False)
    pcm = np.ones(960, dtype=np.float32)
    writer.caption_start({"reply_origin": "another-machine"})
    original = writer._caption_run
    writer.caption_piece(0, "Initial reply")
    writer.write(out, pcm)
    with writer.inline():
        writer.caption_start({"kind": "notify", "_policy_priority": priority}, inline=True)
        assert writer._caption_run != original
        writer.caption_piece(0, "Alert")
        writer.write(out, pcm)
    assert writer._caption_run != original
    writer.caption_piece(1, "Resumed reply")
    writer.write(out, pcm)
    assert events == [("caption", 0, "Initial reply"), ("caption", 0, ""), ("caption", 0, "Alert"),
                      ("caption", 0, ""), ("caption", 1, "Resumed reply")]


def test_a_failing_channel_never_disturbs_audio(monkeypatch, tmp_path):
    def broken(*_):
        raise OSError("gone")
    monkeypatch.setattr(channel, "CaptionPublisher", lambda _root: SimpleNamespace(
        publish=broken, clear=lambda: None, close=lambda: None))
    writer = PlaybackMeter(str(tmp_path), captions=True)
    written = []
    writer.caption_start({})
    writer.caption_piece(0, "Words")
    writer.write(SimpleNamespace(write=lambda pcm: written.append(len(pcm))), np.ones(1920, dtype=np.float32))
    assert written == [960, 960] and writer._captions is None
    assert writer._caption_pending is None
    writer.close()


def test_speaker_turns_captions_on_for_the_mac_meter():
    source = open(os.path.join(os.path.dirname(mac_playback_meter.__file__), "speaker.py"), encoding="utf-8").read()
    assert "PlaybackMeter(HERE, captions=True)" in source


@pytest.fixture
def private_dir():
    path = tempfile.mkdtemp(prefix="hwcap-test-")
    os.chmod(path, 0o700)
    yield path
    for name in os.listdir(path):
        with contextlib.suppress(OSError):
            os.unlink(os.path.join(path, name))
    with contextlib.suppress(OSError):
        os.rmdir(path)


def _raw(path, timeout=1.0):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    sock.connect(path)
    return sock


def _drain(sock, seconds=0.5):
    data, end = b"", time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            part = sock.recv(65536)
        except socket.timeout:
            continue
        except OSError:
            break
        if not part:
            return data, True
        data += part
    return data, False


@darwin
def test_round_trip_is_private_and_text_only_comes_on_request(private_dir, tmp_path):
    publisher = channel.CaptionPublisher(str(tmp_path), directory=private_dir)
    try:
        info = os.lstat(publisher.path)
        assert info.st_mode & 0o777 == 0o600 and info.st_uid == os.getuid()
        reader = channel.CaptionReader(str(tmp_path), directory=private_dir)
        assert reader.snapshot() is None                     # starts empty
        publisher.publish(41, 3, "Bella reads this")
        reader.wait_change()
        caption = reader.snapshot()
        assert (caption.pid, caption.utterance, caption.piece, caption.text) == (os.getpid(), 41, 3, "Bella reads this")
        publisher.publish(41, 3, "")
        reader.wait_change()
        assert reader.snapshot().text == ""                  # textless transition keeps the space
        publisher.clear()
        reader.wait_change()
        assert reader.snapshot() is None
        assert sorted(os.listdir(private_dir)) == sorted([os.path.basename(publisher.path),
                                                          os.path.basename(channel.lock_path(str(tmp_path), private_dir))])
        assert os.path.getsize(channel.lock_path(str(tmp_path), private_dir)) == 0
    finally:
        publisher.close()
    with pytest.raises((EOFError, ConnectionError)):
        reader.snapshot()
    reader.close()
    assert not os.path.exists(publisher.path)


@darwin
def test_no_text_is_readable_after_clear_or_after_close(private_dir, tmp_path):
    """A reader that leaves everything unread must find no text in its stream afterwards."""
    publisher = channel.CaptionPublisher(str(tmp_path), directory=private_dir)
    lazy = _raw(publisher.path)
    time.sleep(0.1)
    publisher.publish(9, 0, "Secret words")
    time.sleep(0.1)
    publisher.clear()
    data, _ = _drain(lazy, 0.3)
    assert b"Secret words" not in data                       # after clear: notices only
    later = _raw(publisher.path)
    publisher.publish(9, 1, "More secret words")
    time.sleep(0.1)
    publisher.close()
    data, ended = _drain(later, 0.5)
    assert b"secret" not in data.lower() and ended          # after close: nothing but notices, then end of file
    lazy.close()
    later.close()


@darwin
def test_cleared_state_wins_over_an_earlier_change(private_dir, tmp_path):
    publisher = channel.CaptionPublisher(str(tmp_path), directory=private_dir)
    try:
        reader = channel.CaptionReader(str(tmp_path), directory=private_dir)
        publisher.publish(5, 0, "Spoken")
        publisher.clear()
        time.sleep(0.1)
        assert reader.snapshot() is None                     # the reply is built from the state at the request
        reader.close()
    finally:
        publisher.close()


@darwin
def test_readers_are_capped_and_publishing_stays_fast(private_dir, tmp_path):
    publisher = channel.CaptionPublisher(str(tmp_path), directory=private_dir)
    peers = []
    try:
        for _ in range(20):
            with contextlib.suppress(OSError):
                peers.append(_raw(publisher.path, timeout=0.2))
        time.sleep(0.3)
        closed = sum(1 for peer in peers if _drain(peer, 0.2)[1])
        assert len(peers) - closed <= 4                       # MAX_CLIENTS
        started = time.perf_counter()
        for n in range(2000):
            publisher.publish(7, n, "A sentence of ordinary length for the caption." * 4)
        assert (time.perf_counter() - started) / 2000 < 0.001
    finally:
        for peer in peers:
            peer.close()
        publisher.close()


@darwin
@pytest.mark.parametrize("noise", [b"xyz", b"?" * 40, b"\x00" * 64])
def test_a_reader_that_breaks_the_protocol_is_dropped(private_dir, tmp_path, noise):
    publisher = channel.CaptionPublisher(str(tmp_path), directory=private_dir)
    try:
        good = channel.CaptionReader(str(tmp_path), directory=private_dir)
        bad = _raw(publisher.path)
        bad.sendall(noise)
        assert _drain(bad, 0.5)[1], "the server hung up"
        publisher.publish(3, 0, "Still served")
        good.wait_change()
        assert good.snapshot().text == "Still served"
        good.close()
        bad.close()
    finally:
        publisher.close()


@darwin
def test_an_idle_reader_is_dropped(private_dir, tmp_path):
    publisher = channel.CaptionPublisher(str(tmp_path), directory=private_dir, idle=0.3)
    try:
        idle = _raw(publisher.path)
        assert _drain(idle, 1.2)[1]
        idle.close()
    finally:
        publisher.close()


@darwin
def test_accept_failures_back_off_instead_of_spinning(private_dir, tmp_path, monkeypatch):
    publisher = channel.CaptionPublisher(str(tmp_path), directory=private_dir)
    calls = []

    def exhausted(self):
        calls.append(1)
        raise OSError(24, "Too many open files")

    monkeypatch.setattr(socket.socket, "accept", exhausted)
    try:
        peer = _raw(publisher.path)
        time.sleep(0.5)
        assert len(calls) <= 2
        peer.close()
    finally:
        monkeypatch.undo()
        publisher.close()


@darwin
def test_racing_speakers_never_remove_the_winner(private_dir, tmp_path):
    for _ in range(5):
        started, results = threading.Barrier(8), []

        def start():
            started.wait()
            try:
                results.append(channel.CaptionPublisher(str(tmp_path), directory=private_dir))
            except OSError:
                results.append(None)

        threads = [threading.Thread(target=start) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        winners = [r for r in results if r is not None]
        assert len(winners) == 1
        reader = channel.CaptionReader(str(tmp_path), directory=private_dir)
        assert reader.snapshot() is None                     # the winner's socket is still there and serving
        reader.close()
        winners[0].close()


@darwin
def test_a_refused_connect_is_not_proof_the_owner_is_gone(private_dir, tmp_path):
    """An owner between bind and listen (or with a full backlog) refuses connections; it must not be replaced."""
    import fcntl
    path = channel.socket_path(str(tmp_path), private_dir)
    lock_name = os.path.join(os.path.realpath(private_dir), os.path.basename(path)[:-len(".sock")] + ".lock")
    lock = os.open(lock_name, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    owner = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    owner.bind(path)                                         # bound, not listening: connect is refused
    try:
        with pytest.raises(OSError):
            channel.CaptionPublisher(str(tmp_path), directory=private_dir)
        assert os.path.exists(path)
    finally:
        owner.close()
        os.close(lock)
        os.unlink(path)
    # Once the owner is gone (lock released), its leftover socket is replaced.
    leftover = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    leftover.bind(path)
    leftover.close()
    channel.CaptionPublisher(str(tmp_path), directory=private_dir).close()


@darwin
def test_refuses_a_shared_directory_or_someone_elses_path(private_dir, tmp_path):
    os.chmod(private_dir, 0o755)
    with pytest.raises(OSError):
        channel.CaptionPublisher(str(tmp_path), directory=private_dir)
    os.chmod(private_dir, 0o700)
    path = channel.socket_path(str(tmp_path), private_dir)
    with open(path, "w") as f:
        f.write("")
    with pytest.raises(OSError):
        channel.CaptionPublisher(str(tmp_path), directory=private_dir)
    os.unlink(path)


@darwin
def test_directory_is_resolved_and_the_umask_is_left_alone(private_dir, tmp_path, monkeypatch):
    link = os.path.join(str(tmp_path), "link")
    os.symlink(private_dir, link)
    monkeypatch.setattr(os, "umask", lambda *_: pytest.fail("process-wide umask changed"))
    publisher = channel.CaptionPublisher(str(tmp_path), directory=link + "/")
    try:
        assert publisher.path.startswith(os.path.realpath(private_dir) + "/") and "//" not in publisher.path
    finally:
        publisher.close()
    monkeypatch.undo()
    with pytest.raises(OSError):
        channel.private_directory("relative/dir")


@darwin
def test_the_reader_keeps_framing_across_a_timeout(private_dir, tmp_path):
    path = channel.socket_path(str(tmp_path), private_dir)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.listen(1)
    try:
        reader = channel.CaptionReader(str(tmp_path), directory=private_dir, timeout=0.2)
        peer, _ = server.accept()
        whole = channel.frame(os.getpid(), 4, 2, "Split across a timeout")
        peer.sendall(channel.NOTE.pack(channel.NOTICE, 1) + whole[:10])
        assert reader.wait_change() == 1
        with pytest.raises(socket.timeout):
            reader.snapshot()
        peer.recv(1)                                          # the request
        peer.sendall(whole[10:])
        assert reader.snapshot(send=False).text == "Split across a timeout"
        peer.sendall(b"HWC1" + whole[4:])                    # a version 1 server: refused, not misread
        with pytest.raises(ValueError):
            reader.snapshot(send=False)
        reader.close()
        peer.close()
    finally:
        server.close()
        os.unlink(path)


@darwin
def test_an_old_reader_fails_cleanly(private_dir, tmp_path):
    publisher = channel.CaptionPublisher(str(tmp_path), directory=private_dir)
    try:
        assert os.path.basename(publisher.path).startswith("hwcap2-")   # a version 1 client looks elsewhere
        peer = _raw(publisher.path)
        first = peer.recv(4)
        assert first == channel.NOTICE and first != b"HWC1"
        peer.close()
    finally:
        publisher.close()


@darwin
def test_channel_name_is_per_installation_and_user(private_dir, tmp_path):
    a = channel.socket_path(str(tmp_path / "a"), private_dir)
    b = channel.socket_path(str(tmp_path / "b"), private_dir)
    assert a != b and os.path.dirname(a) == os.path.realpath(private_dir) and len(a.encode()) < 104
    assert channel.user_directory()


@darwin
def test_a_reader_following_quick_changes_is_served_to_the_end(private_dir, tmp_path):
    publisher = channel.CaptionPublisher(str(tmp_path), directory=private_dir)
    try:
        reader = channel.CaptionReader(str(tmp_path), directory=private_dir)
        reader.wait_change()
        for n in range(5):
            publisher.publish(8, n, f"Piece {n}")
        publisher.clear()
        publisher.publish(9, 0, "Last")
        seen = None
        for _ in range(7):                                     # one request per notice, as the app does
            reader.wait_change()
            seen = reader.snapshot()
            if seen is not None and seen.text == "Last":
                break
        assert seen is not None and seen.text == "Last"
        reader.close()
    finally:
        publisher.close()


@darwin
def test_a_server_thread_that_cannot_start_leaves_nothing_behind(private_dir, tmp_path, monkeypatch):
    def refuse(self):
        raise RuntimeError("can't start new thread")

    before = set(os.listdir("/dev/fd"))
    monkeypatch.setattr(threading.Thread, "start", refuse)
    with pytest.raises(RuntimeError):
        channel.CaptionPublisher(str(tmp_path), directory=private_dir)
    monkeypatch.undo()
    assert not os.path.exists(channel.socket_path(str(tmp_path), private_dir))
    assert set(os.listdir("/dev/fd")) <= before                 # socket, wake pipe and lock descriptor closed
    channel.CaptionPublisher(str(tmp_path), directory=private_dir).close()   # the lock was released


@darwin
def test_the_speaker_starts_with_captions_disabled_when_the_server_cannot(private_dir, tmp_path, monkeypatch):
    real = channel.CaptionPublisher
    starts = []

    def refuse_start(thread):
        starts.append(thread.name)
        raise RuntimeError("no thread")

    def failing(root, **kwargs):
        with monkeypatch.context() as patch:
            patch.setattr(threading.Thread, "start", refuse_start)
            return real(root, directory=private_dir, **kwargs)

    monkeypatch.setattr(channel, "CaptionPublisher", failing)
    meter = PlaybackMeter(str(tmp_path), captions=True)
    try:
        assert starts == ["mac-captions"]
        assert meter._captions is None
        meter.caption_start({})
        meter.caption_piece(0, "Ignored")
        meter.write(SimpleNamespace(write=lambda pcm: False), np.ones(960, dtype=np.float32))
    finally:
        meter.close()
