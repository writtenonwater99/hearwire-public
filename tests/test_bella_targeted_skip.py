"""Synthetic device writes drive the production speaker, Skip sender and local relay."""
import json
import queue
from pathlib import Path
import subprocess
import sys
import threading
import time
from unittest.mock import Mock

import pytest

from desktop.windows.app import App
from desktop.windows.backend import LocalBackend, RemoteBackend
from desktop_control import current_attempt
from hook import routing
import hub
import hub_store as store
from hook import remote_relay as relay
from test_hub import api, json_reply, legacy_hub  # noqa: F401 (HTTP fixtures)
from test_hub_speaker import HUB, OTHER, register
from test_speaker_fakes import FakeEngine, load_speaker, make_speaker, spoken_pieces


@pytest.mark.parametrize("selected", ["laptop", "mac"])
def test_windows_tray_skips_selected_ssh_speaker_without_wake_monitor(request, tmp_path, monkeypatch, selected):
    from relay_broker import event_line

    monkeypatch.setattr(hub.Hub, "run", lambda service: service.stop.wait())
    post = request.getfixturevalue("api")
    root = post.hub.root
    store.write(root / "speaker", selected)
    other = "mac" if selected == "laptop" else "laptop"
    for device in (selected, other):
        (root / "seen" / device).touch()

    backend = RemoteBackend("http://127.0.0.1:8912", "fixture", local=True)
    monkeypatch.setattr(backend, "_json", lambda path, body, **_: json_reply(post("POST", path, body)))
    app = App.__new__(App)
    app.backend, app.device, app.reachable = backend, "laptop", True
    app.state = json_reply(post("GET", "/v1/state"))
    app.windows, app.output_checks, app.output_notes = {}, {}, {}
    app.root, app.tray, app.control = Mock(), Mock(), Mock()
    app.submit = lambda _, write, done, failed: done(write())
    assert not (root / "wake-monitor").exists()
    assert app.playback() == 0

    module = load_speaker(tmp_path, monkeypatch)
    player = make_speaker(module, FakeEngine(chunks=3))
    monkeypatch.setattr(relay, "SKIP", module.SKIP)
    monkeypatch.setattr(relay, "log", lambda _: None)
    observed = []

    def on_write(stream, audio):
        if player.fake.decode(audio) != ("first", 0):
            return
        observed.append(app.can_skip())
        if not observed[-1]:
            return
        app.skip()
        event, = map(json.loads, (root / "events.jsonl").read_bytes().splitlines())
        assert (event["control"], event["to"]) == ("skip", selected)
        assert event_line(root, other, event) is None
        action, payload = relay.decide(event_line(root, selected, event), time.time(), me=selected)
        assert action == "control"
        relay.control(payload, time.time())

    player.sd.on_write = on_write
    for line in ("first", "next"):
        player.speak(dict(text=line, ts=time.time()))
    assert observed == [True]
    assert spoken_pieces(player) == [("first", 0), ("next", 0), ("next", 1), ("next", 2)]
    assert not app.can_skip()


@pytest.mark.parametrize(('sender', 'late'), [('http', False), ('typed', False),
                                             ('http', True), ('tray', False),
                                             ('default-tray', False), ('spoken', False),
                                             ('buffered-mute', False)])
def test_switch_during_targeted_skip(request, tmp_path, monkeypatch, sender, late):
    # The fixture supplies an authenticated loopback handler. No housekeeping or live models.
    monkeypatch.setattr(hub.Hub, 'run', lambda service: service.stop.wait())
    post = request.getfixturevalue('api')
    root = post.hub.root
    post.hub.machine = HUB
    monkeypatch.setattr(routing, 'ROOT', tmp_path)
    monkeypatch.setattr(relay.routing, 'ROOT', tmp_path)
    monkeypatch.setattr(relay.routing, 'directory', str(root))
    monkeypatch.setattr(relay, 'ME', HUB)
    decide = relay.decide
    monkeypatch.setattr(relay, 'decide', lambda raw, now, **kw: decide(raw, now, me=HUB, **kw))
    register(root, HUB, 'local')
    register(root, OTHER, 'ssh')
    store.change(root, 'switch', HUB)
    tray = LocalBackend(root, HUB, None, None)
    tray.speaker_root = tmp_path if sender != 'default-tray' else None
    module = load_speaker(tmp_path, monkeypatch)
    player = make_speaker(module, FakeEngine(chunks=3))
    monkeypatch.setattr(relay, 'SKIP', module.SKIP)
    def follow(path, stop):
        yield from path.read_bytes().splitlines()

    monkeypatch.setattr(hub, 'follow', follow)

    if sender == 'spoken':
        from desktop.windows.capture import FRAME_BYTES, pcm_wav
        import listener
        import wake_cli

        monkeypatch.setattr(LocalBackend, 'push_enabled', True)
        monkeypatch.setattr(listener, 'cfg', lambda: {})
        monkeypatch.setattr(wake_cli, 'profile_root', lambda: tmp_path)
        tray._verifier = tmp_path, Mock(verify_pcm=Mock(return_value='off'))
        import stt

        # The recognizer cache key now includes the decoding options, so a hand-built cache
        # entry no longer matched and the real model was loaded: hand the fake out instead.
        decoder = Mock(transcribe_for_review=Mock(return_value=('Skip.', 'en', False)))
        monkeypatch.setattr(stt, 'SpeechToText', Mock(return_value=decoder))
        wav = pcm_wav([bytes(FRAME_BYTES)])

    def dispatch():
        lines = [line for _, _, line in relay.local_events(root, queue.Queue(), threading.Event())]
        if sender == 'buffered-mute':
            store.change(root, 'mute')
        relay.play_events(lines, local=True)

    observed = []

    def on_write(stream, audio):
        piece = player.fake.decode(audio)
        if piece == ('first', 0):
            observed.append(current_attempt(tmp_path))
            if sender in ('http', 'buffered-mute'):
                assert json_reply(post('POST', '/v1/skip', {})) == {'ok': True}
            elif sender == 'typed':
                assert json_reply(post('POST', '/v1/route', {'text': 'Skip.'}))['verdict'] == 'skip'
            elif sender == 'spoken':
                assert tray.utterance(wav)['verdict'] == 'skip'
            else:
                assert tray.skip() == {'ok': True}
            store.change(root, 'switch', OTHER)
            if not late:
                dispatch()
        elif piece == ('next', 0):
            observed.append(current_attempt(tmp_path))
            if late:
                dispatch()

    player.sd.on_write = on_write
    for text in ('first', 'next'):
        player.speak(dict(kind='speak', text=text, ts=time.time(), reply_line='d' * 32))
        assert current_attempt(tmp_path) is None
    assert all(observed) and len(set(observed)) == 2
    events = [json.loads(raw) for raw in (root / 'events.jsonl').read_bytes().splitlines()]
    controls = [event for event in events if event.get('hook_event_name') == 'Control']
    if sender in ('http', 'typed', 'buffered-mute'):
        event, = controls
        assert (event['control'], event['to'], event['line']) == ('skip-line', HUB, observed[0])
    else:
        assert controls == []
    first_chunks = 3 if late or sender == 'buffered-mute' else 1
    assert spoken_pieces(player) == ([('first', n) for n in range(first_chunks)]
                                    + [('next', n) for n in range(3)])


def test_inline_skip_targets_notification_then_restores_parent(tmp_path, monkeypatch):
    root = tmp_path / 'hub'
    store.initialize(root)
    register(root, HUB, 'local')
    tray = LocalBackend(root, HUB, None, None)
    tray.speaker_root = tmp_path
    module = load_speaker(tmp_path, monkeypatch)
    player = make_speaker(module, FakeEngine(chunks=2))
    seen = {}

    def on_write(stream, audio):
        piece = player.fake.decode(audio)
        if piece and piece[1] == 0:
            seen[piece[0]] = current_attempt(tmp_path)
            if piece[0] == 'notice':
                tray.skip()

    module.enqueue('notice', kind='notify')
    player.sd.on_write = on_write
    player.speak(dict(text='head | remainder', ts=time.time()))
    assert spoken_pieces(player) == [('head', 0), ('head', 1), ('notice', 0),
                                     ('remainder', 0), ('remainder', 1)]
    assert all(seen.values()) and seen['head'] == seen['remainder'] != seen['notice']
    assert current_attempt(tmp_path) is None


@pytest.mark.parametrize('inline', [False, True])
def test_skip_inside_whole_sentence_preserves_following_audio(tmp_path, monkeypatch, inline):
    import numpy as np
    from desktop_control import speaker_skip

    module = load_speaker(tmp_path, monkeypatch)
    player = make_speaker(module)
    block = module.SR // 25
    samples = {
        'current': np.repeat(np.array([.25, .5, .5], dtype=np.float32), block),
        'following': np.full(block + 17, .75, dtype=np.float32),
        'parent': np.full(8, .125, dtype=np.float32),
    }

    def synth(piece):
        yield samples[piece]  # One engine result, including the entire late tail.

    attempts = {}

    def on_write(stream, audio):
        if len(audio) and audio[0]:
            attempts[float(audio[0])] = current_attempt(tmp_path)
            if audio[0] == .25:
                assert attempts[.25]
                speaker_skip(Path(module.SKIP), line=attempts[.25])

    player._synth_stream = synth
    player.sd.on_write = on_write
    if inline:
        module.enqueue('current', kind='notify')
        player.speak(dict(text='parent | following'))
    else:
        player.speak(dict(text='current'))
        player.speak(dict(text='following'))
    expected = ([samples['parent']] if inline else []) + [samples['current'][:block], samples['following']]
    written = np.concatenate(player.sd.writes)
    np.testing.assert_array_equal(written[written != 0], np.concatenate(expected))
    assert attempts[.75] and attempts[.75] != attempts[.25]
    if inline:
        assert attempts[.125] == attempts[.75]
    assert current_attempt(tmp_path) is None


def test_skip_after_player_process_loss_cannot_stop_restart(tmp_path, monkeypatch):
    root = tmp_path / 'hub'
    store.initialize(root)
    register(root, HUB, 'local')
    tray = LocalBackend(root, HUB, None, None)
    tray.speaker_root = tmp_path
    # Exit at the first synthetic device write, before the attempt context can clean up.
    child = '''
import os, sys
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])
import speaker
speaker.SKIP = sys.argv[2]
player = object.__new__(speaker.Speaker)
player._voice_level = lambda audio: audio
player.stream = SimpleNamespace(write=lambda audio: os._exit(0))
with player._playback_attempt():
    player._write([0.5])
raise AssertionError('device write did not run')
'''
    subprocess.run([sys.executable, '-I', '-B', '-c', child, str(Path(__file__).resolve().parents[1]),
                    str(tmp_path / 'skip')], cwd=tmp_path, check=True, timeout=15)
    lost = current_attempt(tmp_path)
    assert lost and tray.skip() == {'ok': True}
    module = load_speaker(tmp_path, monkeypatch)
    restarted = make_speaker(module, FakeEngine(chunks=2))
    attempts = []
    restarted.sd.on_write = lambda *_: attempts.append(current_attempt(tmp_path))
    restarted.speak(dict(text='restarted', ts=time.time()))
    assert attempts and all(line and line != lost for line in attempts)
    assert spoken_pieces(restarted) == [('restarted', 0), ('restarted', 1)]
    assert current_attempt(tmp_path) is None
