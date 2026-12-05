"""Talk-back hold: Bella pauses while the user talks into a Hearwire mic, then resumes from the
start of the cut sentence or drops the rest. A skip cuts only the current line."""
import json
import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import pytest

from desktop_control import speaker_skip
from test_speaker_fakes import FakeEngine, load_speaker, make_speaker, spoken_pieces


@pytest.fixture
def mod(tmp_path, monkeypatch):
    return load_speaker(tmp_path, monkeypatch)


def hold(mod, on, skip=None):
    with open(mod.HOLD, "w", encoding="utf-8") as f:
        json.dump(dict(on=on, until=time.time() + 30, skip=skip), f)


def run_with_hold(mod, sp, text, at_write, skip=None, session=None):
    """Raise the hold at the given write, release it 0.3 s later."""
    def on_write(_stream, _a):
        if sp.sd.n_writes == at_write:
            hold(mod, True)
            threading.Timer(.3, hold, (mod, False, skip)).start()
    sp.sd.on_write = on_write
    job = {"kind": "speak", "text": text, "ts": time.time()}
    if session:
        job["session"] = session
    sp.speak(job)
    return [p for p in spoken_pieces(sp)]


def test_hold_early_resumes_from_the_start_of_the_cut_sentence(mod):
    sp = make_speaker(mod, FakeEngine(chunks=2))
    got = run_with_hold(mod, sp, "aaa | bbb | ccc | ddd", at_write=3)      # during bbb chunk 0: cut before chunk 1
    assert got[:3] == [("aaa", 0), ("aaa", 1), ("bbb", 0)]
    assert got[3:] == [("bbb", 0), ("bbb", 1), ("ccc", 0), ("ccc", 1), ("ddd", 0), ("ddd", 1)]
    assert "resuming at piece 1" in open(mod.LOG, encoding="utf-8").read()


def test_hold_when_mostly_said_drops_the_rest(mod):
    sp = make_speaker(mod, FakeEngine(chunks=2))
    got = run_with_hold(mod, sp, "aaa | bbb | ccc | ddd", at_write=9)      # during ddd chunk 0: 75% said
    assert got[-1] == ("ddd", 0) and ("ddd", 1) not in got
    assert "dropping the rest" in open(mod.LOG, encoding="utf-8").read()


def test_answering_the_speaking_thread_drops_its_line(mod):
    sp = make_speaker(mod, FakeEngine(chunks=2))
    got = run_with_hold(mod, sp, "aaa | bbb | ccc | ddd", at_write=0, skip="t-1", session="t-1")
    assert not [p for p in got if p[0] == "bbb"]      # nothing after the cut is said
    assert "answered this thread" in open(mod.LOG, encoding="utf-8").read()


def test_answering_another_thread_still_resumes(mod):
    sp = make_speaker(mod, FakeEngine(chunks=2))
    got = run_with_hold(mod, sp, "aaa | bbb", at_write=1, skip="t-other", session="t-1")
    assert got[-2:] == [("bbb", 0), ("bbb", 1)]


@pytest.mark.parametrize("legacy", [False, True])
def test_skip_cuts_only_the_current_line(mod, monkeypatch, legacy):
    sp = make_speaker(mod, FakeEngine(chunks=2))
    clock = [100.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    def on_write(_stream, _a):
        if sp.sd.n_writes == 0:
            clock[0] += .1
            if legacy:
                Path(mod.SKIP).touch()
                os.utime(mod.SKIP, (clock[0], clock[0]))
            else:
                speaker_skip(Path(mod.SKIP), time.time())
    sp.sd.on_write = on_write
    mod.enqueue("next line")
    sp.speak({"kind": "speak", "text": "aaa | bbb", "ts": time.time()})
    assert spoken_pieces(sp) == [("aaa", 0)]
    assert mod._pending()                      # the queue is untouched
    assert not __import__("os").path.exists(mod.SKIP)


@pytest.mark.parametrize("matches", [True, False])
def test_line_scoped_skip_checks_the_playing_job(mod, monkeypatch, matches):
    sp = make_speaker(mod, FakeEngine(chunks=2))
    current = "a" * 32
    target = current if matches else "b" * 32
    monkeypatch.setattr(mod, "uuid", SimpleNamespace(uuid4=lambda: SimpleNamespace(hex=current)))
    monkeypatch.setattr(time, "time", lambda: 100.0)

    def on_write(*_):
        if sp.sd.n_writes == 0:
            speaker_skip(Path(mod.SKIP), line=target)

    sp.sd.on_write = on_write
    sp.speak({"kind": "speak", "text": "current", "playback_id": current, "ts": time.time()})
    expected_chunks = 1 if matches else 2
    assert spoken_pieces(sp) == [("current", index) for index in range(expected_chunks)]
    assert not Path(mod.SKIP).exists()


def test_scoped_skip_survives_inline_notification_and_leaves_next_job_alone(mod, monkeypatch):
    sp = make_speaker(mod, FakeEngine(chunks=2))
    parent, inline, following = (letter * 32 for letter in "abc")
    instances = iter((parent, inline, following))
    monkeypatch.setattr(mod, "uuid", SimpleNamespace(uuid4=lambda: SimpleNamespace(hex=next(instances))))
    monkeypatch.setattr(time, "time", lambda: 100.0)

    def on_write(_stream, audio):
        if sp.fake.decode(audio) == ("notice", 0):
            speaker_skip(Path(mod.SKIP), line=parent)

    sp.sd.on_write = on_write
    mod.enqueue("notice", kind="notify")
    group = "d" * 32
    sp.speak(dict(kind="speak", text="head | remainder", reply_line=group, ts=time.time()))
    sp.speak(dict(kind="speak", text="tail", reply_line=group, ts=time.time()))
    assert spoken_pieces(sp) == [("head", 0), ("head", 1), ("notice", 0),
                                 ("notice", 1), ("tail", 0), ("tail", 1)]


def test_skip_received_while_idle_does_not_cut_the_next_queued_line(mod, monkeypatch):
    sp = make_speaker(mod, FakeEngine(chunks=2))
    clock = [100.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    mod.enqueue("already queued")
    Path(mod.SPEAKING).touch()  # The old flag can outlast the last audible line.
    speaker_skip(Path(mod.SKIP), clock[0])
    clock[0] += .1
    sp.speak({"kind": "speak", "text": "next", "ts": clock[0]})
    assert spoken_pieces(sp) == [("next", 0), ("next", 1)]
    assert not Path(mod.SKIP).exists()


@pytest.mark.parametrize("relay_clock_offset", [-1.5, 2.5])
def test_stamped_skip_uses_local_receipt_even_with_an_old_hub_stamp(mod, monkeypatch, relay_clock_offset):
    sp = make_speaker(mod, FakeEngine(chunks=2))
    clock = [100.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    def on_write(*_):
        if sp.sd.n_writes == 0:
            clock[0] -= .125  # A local clock correction must not move the playback boundary.
            Path(mod.SKIP).write_text(json.dumps([clock[0] - relay_clock_offset, clock[0]]), encoding="utf-8")

    sp.sd.on_write = on_write
    sp.speak({"kind": "speak", "text": "aaa | bbb", "ts": clock[0]})
    assert spoken_pieces(sp) == [("aaa", 0)]
    assert not Path(mod.SKIP).exists()


@pytest.mark.parametrize("legacy", [False, True])
def test_skip_expires_two_seconds_after_local_receipt_during_playback(mod, monkeypatch, legacy):
    sp = make_speaker(mod, FakeEngine(chunks=2))
    clock = [100.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    def on_write(_stream, _a):
        if sp.sd.n_writes == 0:
            clock[0] = 100.25
            if legacy:
                Path(mod.SKIP).touch()
                os.utime(mod.SKIP, (clock[0], clock[0]))
            else:
                speaker_skip(Path(mod.SKIP), clock[0])
            clock[0] += 2

    sp.sd.on_write = on_write
    sp.speak({"kind": "speak", "text": "next", "ts": clock[0]})
    assert spoken_pieces(sp) == [("next", 0), ("next", 1)]
    assert not Path(mod.SKIP).exists()


def test_a_hold_nobody_released_expires(mod):
    hold(mod, True)
    assert mod._holding()
    with open(mod.HOLD, "w", encoding="utf-8") as f:
        json.dump(dict(on=True, until=time.time() - 1), f)
    assert not mod._holding() and mod._hold_state() == ("off", None)
    with open(mod.HOLD, "w", encoding="utf-8") as f:
        f.write("{half a write")
    assert mod._holding()                      # unreadable but fresh: still on


def test_answering_drops_the_replys_summary_tail_too(mod):
    """The summary of a long reply is its own job, often queued (or still being written) when the
    user answers the head: it must not play after the release."""
    sp = make_speaker(mod, FakeEngine(chunks=2))
    run_with_hold(mod, sp, "aaa | bbb | ccc | ddd", at_write=0, skip="t-1", session="t-1")
    tail = {"kind": "speak", "text": "summary", "session": "t-1", "message_id": "m-1", "part": "tail"}
    other = dict(tail, message_id="m-2")
    assert not sp._was_answered(tail)                     # the cut job had no message id
    sp.answered = {("t-1", "m-1"): time.time() + 60}
    assert sp._was_answered(tail) and not sp._was_answered(other)
    assert not sp._was_answered(dict(tail, session="t-2"))
    sp.answered[("t-1", "m-1")] = time.time() - 1
    assert not sp._was_answered(tail)                     # expired


def test_answered_cut_remembers_its_message(mod):
    sp = make_speaker(mod, FakeEngine(chunks=2))

    def on_write(_stream, _a):
        if sp.sd.n_writes == 0:
            hold(mod, True)
            threading.Timer(.3, hold, (mod, False, "t-1")).start()
    sp.sd.on_write = on_write
    sp.speak({"kind": "speak", "text": "aaa | bbb | ccc", "ts": time.time(), "session": "t-1", "message_id": "m-9"})
    assert sp._was_answered({"session": "t-1", "message_id": "m-9", "part": "tail"})
