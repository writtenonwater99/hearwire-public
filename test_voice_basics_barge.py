from pathlib import Path

import pytest

from test_speaker_fakes import load_speaker, make_speaker, spoken_pieces
from desktop_control import speaker_hold


class Finished(Exception):
    pass


@pytest.mark.parametrize("inline", [False, True])
def test_barge_keeps_other_replies_queued_until_user_finishes(tmp_path, monkeypatch, inline):
    mod = load_speaker(tmp_path, monkeypatch)
    sp = make_speaker(mod, config={"switch_cue": False, "switch_name": False})
    monkeypatch.setattr(mod.atexit, "register", lambda *_: None)
    monkeypatch.setattr(mod.signal, "signal", lambda *_: None)
    parent = {"session": "one", "message_id": "parent", "part": "head"}
    interrupted = {"session": "two", "message_id": "alert"} if inline else parent
    mod.enqueue("first | remaining", meta=parent)
    tail = mod.enqueue("cut tail", meta=dict(interrupted, part="tail"))
    survivor = mod.enqueue("other thread", meta={"session": "three", "message_id": "next"})
    turn = Path(mod.BARGE + "-turn")
    waits = 0

    def on_write(_stream, audio):
        piece = sp.fake.decode(audio)
        if inline and piece == ("first", 0):
            mod.enqueue("urgent | cut alert", "notify", interrupted)
        if piece == (("urgent" if inline else "first"), 0):
            turn.touch()
            Path(mod.BARGE).touch()

    def wait(_delay):
        nonlocal waits
        waits += 1
        if waits <= 2:
            assert tail in mod._pending() and survivor in mod._pending()
            assert not Path(mod.BARGE).exists()
            assert not any(p in ("other thread", "remaining") for p, _ in spoken_pieces(sp))
            if waits == 2:
                turn.unlink()
            return
        raise Finished

    sp.sd.on_write = on_write
    with pytest.raises(Finished):
        sp._run(wait)
    spoken = spoken_pieces(sp)
    assert ("other thread", 0) in spoken
    assert ("remaining", 0) in spoken if inline else ("remaining", 0) not in spoken
    assert ("cut tail", 0) not in spoken
    assert ("cut alert", 0) not in spoken
    assert not mod._pending()


def test_barge_aborts_output_before_waiting_for_synthesis(tmp_path, monkeypatch):
    mod = load_speaker(tmp_path, monkeypatch)
    sp = make_speaker(mod, config={"switch_cue": False, "switch_name": False})
    mod._speaking_on()
    original_reap = sp._reap
    observed = []

    def reap(producer, pending):
        observed.append((sp.stream is None, not Path(mod.SPEAKING).exists()))
        original_reap(producer, pending)

    sp._reap = reap
    sp.sd.on_write = lambda *_: Path(mod.BARGE).touch()
    sp.speak({"text": "first | remaining"})
    assert observed == [(True, True)]
    assert spoken_pieces(sp) == [("first", 0)]


def test_barge_during_an_existing_hold_clears_speaking_and_marks_the_cut_reply(tmp_path, monkeypatch):
    mod = load_speaker(tmp_path, monkeypatch)
    sp = make_speaker(mod, config={"switch_cue": False, "switch_name": False})
    mod._speaking_on()
    hold = Path(mod.HOLD)
    speaker_hold(hold, {"on": True})
    job = {"text": "first | remaining", "session": "one", "message_id": "reply"}
    monkeypatch.setattr(mod.time, "sleep", lambda _: Path(mod.BARGE).touch())
    sp.speak(job)
    assert sp._was_answered(dict(job, part="tail"))
    assert not Path(mod.SPEAKING).exists()
