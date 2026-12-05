import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from desktop.windows.app import App
from desktop.windows.backend import LocalBackend, RemoteBackend
from desktop_control import speaker_hold
from test_speaker_fakes import load_speaker, make_speaker, spoken_pieces
from test_windows_talk import FakeDesk, hybrid_app


@pytest.mark.parametrize("local", [True, False])
def test_hotkey_opens_after_ordinary_hold_even_with_speaking_flag_and_no_relay(tmp_path, monkeypatch, local):
    (tmp_path / "speaking").touch()
    desk = FakeDesk()
    app = hybrid_app(desk, monkeypatch)
    app.hotkey = Mock()
    app.tray.foreground_in_panel.return_value = True
    app.epoch, app.relay = 0, True
    app.state, app.device = {"speaker": "pc"}, "pc"
    monkeypatch.setattr("desktop.windows.app.ROOT", tmp_path)

    def selected_other(*_):
        app.state["speaker"] = "other"

    if local:
        backend = LocalBackend(tmp_path, "pc", None, None)
        backend.speaker_root = tmp_path
        backend._control = Mock(side_effect=lambda **_: selected_other())
        monkeypatch.setattr(LocalBackend, "push_enabled", True)
    else:
        backend = RemoteBackend("http://127.0.0.1:3790", "fixture")

        def hold(path, body, **_):
            assert path == "/v1/listening" and set(body) == {"on"}
            selected_other()
            return {"ok": True, "holding": body["on"]}

        backend._json = Mock(side_effect=hold)

    app.backend = desk.talk.backend = backend
    app.bind_pairing()
    app.hotkey_pressed()
    assert ("open",) in desk.log and ("icon", True) in desk.log
    assert not (tmp_path / "barge").exists()
    if local:
        assert json.loads((tmp_path / "hold").read_text())["on"] is True
    else:
        assert not (tmp_path / "hold").exists()
    desk.talk.cancel()
    if local:
        assert json.loads((tmp_path / "hold").read_text())["on"] is False
    else:
        assert backend._json.call_args.args == ("/v1/listening", {"on": False})


@pytest.mark.parametrize("local", [True, False])
@pytest.mark.parametrize("has_speaker", [True, False])
def test_pairing_preserves_backend_speaker_folder(tmp_path, monkeypatch, local, has_speaker):
    backend = (LocalBackend(tmp_path, "pc", None, None) if local
               else RemoteBackend("http://127.0.0.1:3790", "fixture"))
    configured = tmp_path / "configured" if has_speaker else None
    backend.speaker_root = configured
    app = App.__new__(App)
    app.backend, app.epoch, app.relay = backend, 1, False
    monkeypatch.setattr("desktop.windows.app.ROOT", tmp_path)
    app.bind_pairing()
    assert backend.speaker_root == configured
    assert callable(backend.on_pairing_rejected)


def test_hold_arriving_after_pickup_defers_switch_cue_and_preserves_reply(tmp_path, monkeypatch):
    mod = load_speaker(tmp_path, monkeypatch)
    sp = make_speaker(mod, config={"switch_cue": True, "switch_name": False})
    hold = Path(mod.HOLD)
    open_output = sp._open
    paused = []

    def open_then_hold(*args, **kwargs):
        result = open_output(*args, **kwargs)
        if not paused:
            speaker_hold(hold, {"on": True})
        return result

    def release(_):
        paused.append(len(sp.sd.writes))
        speaker_hold(hold, {"on": False})

    sp._open = open_then_hold
    monkeypatch.setattr(mod.time, "sleep", release)
    sp.speak({"text": "next | still playing", "session": "other", "title": "Work"})
    assert paused == [0]
    assert ("still playing", 1) in spoken_pieces(sp)
    assert len(sp.sd.writes) > 6


def test_late_local_hold_can_pause_but_does_not_cut_the_next_reply(tmp_path, monkeypatch):
    mod = load_speaker(tmp_path, monkeypatch)
    sp = make_speaker(mod, config={"switch_cue": False, "switch_name": False})
    hold = Path(mod.HOLD)
    speaker_hold(hold, {"on": False})

    def echo(_stream, _audio):
        if sp.sd.n_writes == 0:
            speaker_hold(hold, {"on": True})

    sp.sd.on_write = echo
    monkeypatch.setattr(mod.time, "sleep", lambda _: speaker_hold(hold, {"on": False}))
    sp.speak({"text": "next | still playing", "session": "other", "message_id": "next"})
    assert ("still playing", 1) in spoken_pieces(sp)
    assert not Path(mod.BARGE).exists()
