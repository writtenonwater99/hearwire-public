"""Explicit replay of an available spoken reply from the Windows thread detail.

``thread_pages.py`` is a thin Tk shell; the replay decision lives in
``desktop.windows.backend`` (fetching and identity validation) and
``desktop.windows.thread_presenter.ReplayController`` (confirm, download, play),
which import no GUI toolkit or audio device. These checks drive the same backend
methods and presenter the widgets use, with a fake hub, synthetic MP4 bytes and a
fake player — no real audio decoding or output.

The pinned properties:

* A line is offered only when it names the reviewed ``(origin, thread)`` and a
  valid clip id, and its audio path is rebuilt from that id — never the hub's own
  ``audio`` field.
* Replay re-confirms the exact clip id (and reviewed thread) before downloading,
  checks ``stop`` before every step, and hands the bytes to an injected player.
* Full-length playback is wired without the voice-preview cap: ``clip_decode.decode``
  accepts ``max_seconds=None`` and ``preview.play_clip`` accepts ``deadline=None``.
"""
import inspect
import io
from threading import Event
from unittest.mock import Mock

import pytest

from desktop.windows import backend, thread_presenter
from desktop.windows.backend import BackendError, validated_reply_line


# --------------------------------------------------------------------------- #
# Identity validation and the fixed same-hub audio path                       #
# --------------------------------------------------------------------------- #

def test_validated_reply_line_keeps_the_reviewed_thread_and_rebuilds_the_path():
    key = "a" * 32
    clip = validated_reply_line(dict(id=key, origin="desk", thread="t-1",
                                     at="2026-11-27T00:00:00+00:00",
                                     audio="https://elsewhere/redirect.m4a"), "desk", "t-1")
    assert clip == dict(id=key, origin="desk", thread="t-1", at="2026-11-27T00:00:00+00:00",
                        audio=f"/v1/audio/{key}.m4a")


@pytest.mark.parametrize("raw", [
    None,
    dict(id="short"),                              # not a line id
    dict(id="a" * 32, origin="other", thread="t-1"),
    dict(id="a" * 32, origin="desk", thread="other"),
    dict(id="a" * 32),                             # missing origin/thread
])
def test_validated_reply_line_drops_malformed_or_foreign_lines(raw):
    assert validated_reply_line(raw, "desk", "t-1") is None


def test_thread_lines_fetches_and_drops_foreign_lines():
    client = backend.RemoteBackend("https://hub.test", "fixture")
    key = "b" * 32
    client._json = Mock(return_value={"lines": [
        dict(id=key, origin="desk", thread="t-1", at="2026-11-27T00:00:00+00:00", audio="/elsewhere/x.m4a"),
        dict(id="c" * 32, origin="other", thread="t-1"),   # foreign origin
        dict(id="bad"),                                     # malformed id
    ]})
    clips = client.thread_lines("desk", "t-1")
    assert clips == [dict(id=key, origin="desk", thread="t-1", at="2026-11-27T00:00:00+00:00",
                          audio=f"/v1/audio/{key}.m4a")]
    client._json.assert_called_once_with("/v1/inbox/lines?origin=desk&thread=t-1")


def test_thread_lines_rejects_an_unreadable_listing():
    client = backend.RemoteBackend("https://hub.test", "fixture")
    client._json = Mock(return_value={"lines": "not-a-list"})
    with pytest.raises(BackendError, match="reply list"):
        client.thread_lines("desk", "t-1")


def test_thread_lines_rejects_an_invalid_identity():
    client = backend.RemoteBackend("https://hub.test", "fixture")
    with pytest.raises(BackendError, match="identity"):
        client.thread_lines("desk", "../bad")


# --------------------------------------------------------------------------- #
# /v1/inbox/replay confirmation                                               #
# --------------------------------------------------------------------------- #

def test_replay_confirms_the_exact_clip_and_reviewed_thread():
    client = backend.RemoteBackend("https://hub.test", "fixture")
    key = "d" * 32
    client._json = Mock(return_value=dict(id=key, origin="desk", thread="t-1"))
    assert client.replay(key, "desk", "t-1")["id"] == key
    client._json.assert_called_once_with("/v1/inbox/replay", {"id": key})


@pytest.mark.parametrize("mismatch", [
    dict(id="e" * 32, origin="desk", thread="t-1"),   # wrong id
    dict(id="d" * 32, origin="other", thread="t-1"),  # wrong origin
    dict(id="d" * 32, origin="desk", thread="other"), # wrong thread
    "not-a-dict",
])
def test_replay_rejects_a_different_reply(mismatch):
    client = backend.RemoteBackend("https://hub.test", "fixture")
    client._json = Mock(return_value=mismatch)
    with pytest.raises(BackendError, match="different reply"):
        client.replay("d" * 32, "desk", "t-1")


def test_replay_rejects_an_invalid_id():
    client = backend.RemoteBackend("https://hub.test", "fixture")
    with pytest.raises(BackendError, match="reply identity"):
        client.replay("../speaker")


# --------------------------------------------------------------------------- #
# /v1/audio/{id}.m4a download from the validated id                          #
# --------------------------------------------------------------------------- #

class Response(io.BytesIO):
    status = 200


def _fake_transport(payload, monkeypatch):
    """Return the request log of a fake HTTPS transport serving `payload`."""
    calls = []

    class FakeSocket:
        def settimeout(self, seconds):
            calls.append(("settimeout", seconds))

    class FakeConnection:
        def __init__(self, host, port, timeout):
            calls.append(("open", host, port, timeout))
            self.sock = FakeSocket()
            self.auto_open = False
            self.response = Response(payload)

        def connect(self):
            pass

        def request(self, method, path, body, headers):
            calls.append(("request", method, path, body, headers))

        def getresponse(self):
            return self.response

        def close(self):
            pass

    monkeypatch.setattr(backend.http.client, "HTTPSConnection", FakeConnection)
    return calls


def test_replay_audio_downloads_from_a_fixed_same_hub_path(monkeypatch):
    calls = _fake_transport(b"\x00\x00\x00\x20ftyp" + b"rendered", monkeypatch)
    client = backend.RemoteBackend("https://hub.test", "fixture")
    key = "a" * 32
    assert client.replay_audio(key) == b"\x00\x00\x00\x20ftyp" + b"rendered"
    requests = [call for call in calls if call[0] == "request"]
    method, path, body, headers = requests[-1][1:]
    assert (method, path, body) == ("GET", f"/v1/audio/{key}.m4a", None)
    assert headers == {"Authorization": "Bearer fixture"}
    # A full reply download is not bounded to the default read timeout.
    assert ("settimeout", 25) in calls


@pytest.mark.parametrize("payload", [b"short", b"\x00\x00\x00\x20notmp4!"])
def test_replay_audio_rejects_an_invalid_payload(monkeypatch, payload):
    _fake_transport(payload, monkeypatch)
    client = backend.RemoteBackend("https://hub.test", "fixture")
    with pytest.raises(BackendError, match="invalid spoken reply"):
        client.replay_audio("a" * 32)


def test_replay_audio_rejects_an_invalid_id(monkeypatch):
    calls = _fake_transport(b"\x00\x00\x00\x20ftyp" + b"rendered", monkeypatch)
    client = backend.RemoteBackend("https://hub.test", "fixture")
    with pytest.raises(BackendError, match="reply identity"):
        client.replay_audio("../speaker")
    assert not [call for call in calls if call[0] == "request"]


# --------------------------------------------------------------------------- #
# The presenter the widgets drive                                             #
# --------------------------------------------------------------------------- #

def test_available_reply_picks_the_most_recent_validated_line():
    client = Mock()
    client.thread_lines = Mock(return_value=[
        dict(id="a" * 32, at="2026-11-27T00:00:00+00:00"),
        dict(id="b" * 32, at="2026-11-27T01:00:00+00:00"),
    ])
    assert thread_presenter.available_reply(client, "desk", "t-1")["id"] == "b" * 32
    client.thread_lines.assert_called_once_with("desk", "t-1")


def test_available_reply_is_none_without_lines():
    client = Mock()
    client.thread_lines = Mock(return_value=[])
    assert thread_presenter.available_reply(client, "desk", "t-1") is None


def _clip():
    return dict(id="c" * 32, origin="desk", thread="t-1", at="2026-11-27T00:00:00+00:00")


def test_replay_run_confirms_then_downloads_then_plays():
    client = Mock()
    client.replay_audio = Mock(return_value=b"\x00\x00\x00\x20ftyp")
    played = []

    def play(audio, stop):
        played.append((audio, stop.is_set()))

    controller = thread_presenter.ReplayController(client, "desk", "t-1", play)
    controller.run(_clip(), Event())
    client.replay.assert_called_once_with("c" * 32, "desk", "t-1")
    client.replay_audio.assert_called_once_with("c" * 32)
    assert played == [(b"\x00\x00\x00\x20ftyp", False)]


def test_replay_run_honors_stop_before_every_step():
    played = []
    play = lambda audio, stop: played.append(audio)

    # Already stopped: never downloads or plays.
    client = Mock()
    client.replay_audio = Mock(return_value=b"x")
    stop = Event()
    stop.set()
    thread_presenter.ReplayController(client, "desk", "t-1", play).run(_clip(), stop)
    client.replay_audio.assert_not_called()
    assert played == []

    # Stop between confirm and download.
    client = Mock()

    def replay(*_args):
        stop.set()

    client.replay = replay
    client.replay_audio = Mock(return_value=b"x")
    stop = Event()
    thread_presenter.ReplayController(client, "desk", "t-1", play).run(_clip(), stop)
    client.replay_audio.assert_not_called()
    assert played == []

    # Stop between download and play.
    client = Mock()
    client.replay = Mock()

    def replay_audio(*_args):
        stop.set()
        return b"x"

    client.replay_audio = replay_audio
    stop = Event()
    thread_presenter.ReplayController(client, "desk", "t-1", play).run(_clip(), stop)
    assert played == []


# --------------------------------------------------------------------------- #
# Full-length playback is not capped at the voice-preview limit               #
# --------------------------------------------------------------------------- #

def test_full_reply_playback_accepts_an_unbounded_length():
    from desktop.windows import clip_decode, preview

    assert inspect.signature(clip_decode.decode).parameters["max_seconds"].default == clip_decode.MAX_SECONDS
    assert inspect.signature(preview.play_clip).parameters["deadline"].default == 15.0
