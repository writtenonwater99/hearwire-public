"""A new owner turn in the thread that is speaking: yield at a sentence boundary.

Offsets model an earlier reply of the same thread that is playing (a 4-sentence head, its summary
tail queued) when the opening of the next turn is enqueued. Without yielding it would wait behind
both parts and be obsolete at pickup. A run started by the server for an agent, not by the owner, is
covered separately at the origin. No audio device, network, service or model is used.
"""
import json
import sqlite3
import time

import pytest

import desktop_policy
import inbox_t3
from test_opening_follow_through import OPENING, Origin, stamp
from test_speaker_fakes import FakeEngine, load_speaker, make_speaker, spoken_pieces
import inbox_relay

HEAD = ["I moved the queue check into the speaker.", "The hub now reads the registry sooner.",
        "Both patches are in the private clone.", "The README lists how to roll them back."]
TAIL = "The listening check still needs a fresh prompt."

# Seconds relative to the owner's new turn (T).
HEAD_ENQUEUED = -11.2
TAIL_ENQUEUED = -10.6
OPENING_ENQUEUED = 7.14
LEASE_ENDS = 16.8          # the opening's source start + 12 s


@pytest.fixture
def desk(tmp_path, monkeypatch):
    speaker = load_speaker(tmp_path / "desk", monkeypatch)
    player = make_speaker(speaker, engine=FakeEngine(chunks=2), config=dict(switch_cue=True, switch_name=True))
    player.last_session = "a"   # the thread had been speaking
    played = []
    monkeypatch.setattr(speaker.desktop_receipt, "policy_complete", lambda _p, job, _log: played.append(job))
    return speaker, player, played


def turn():
    """A clock where the owner's new turn began OPENING_ENQUEUED seconds ago."""
    return time.time() - OPENING_ENQUEUED


def head_job(t, session="a", pieces=HEAD, message="m-earlier", **extra):
    return dict(text="|".join(pieces), kind="speak", session=session, title="Set up", ts=t + HEAD_ENQUEUED,
                index="final", part="head", message_id=message, reply_stage="head",
                _policy_line="1" * 32, **extra)


def tail_job(t, session="a", text=TAIL, message="m-earlier", ts=None):
    return dict(text=text, kind="speak", session=session, title="Set up", ts=t + TAIL_ENQUEUED if ts is None else ts,
                index="summary", part="tail", message_id=message, reply_stage="tail", _policy_line="1" * 32)


def opening_job(t, session="a", kind="opening"):
    return dict(text=OPENING, kind="speak", session=session, title="Set up", ts=t + OPENING_ENQUEUED,
                _policy_line="e" * 32, _policy_replay=False, _progress_key="d" * 32, _progress_until=t + LEASE_ENDS,
                _progress_turn_at=t, _progress_kind=kind)


def queue_opening_during(player, speaker, job, lease, after_writes=1):
    """Drop the opening into the spool while the head's first sentence is being written."""
    write = player._write
    count = [0]

    def writing(a):
        count[0] += 1
        if count[0] == after_writes:
            lease(job)
            speaker._put_back("2-0000000009.json", job)
        return write(a)

    player._write = writing


def heard(player):
    return [piece for piece, chunk in spoken_pieces(player) if chunk == 0]


# ------------------------------------------------------------------ the owner's new turn

def test_owner_turn_yields_at_a_sentence_boundary_and_leaves_the_earlier_reply_to_history(desk):
    speaker, player, played = desk
    t = turn()
    speaker._put_back("1-0000000002.json", tail_job(t))
    with desktop_policy.progress_connection(speaker.SPOOL) as lease:
        opening = opening_job(t)
        queue_opening_during(player, speaker, opening, lease)
        assert player.speak(head_job(t), "1-0000000001.json")
        assert heard(player) == HEAD[:1]                    # the sentence that was playing finished
        opens = player.sd.opens
        name, job = player._take_for_turn(speaker._pending())
        assert name == "2-0000000009.json"                  # the opening goes first
        assert speaker._pending() == []                     # the earlier reply's tail is not spoken
        assert player.speak(job, name)
    assert heard(player) == HEAD[:1] + [OPENING]
    assert player.fake.calls.count(OPENING) == 1
    assert player.sd.opens == opens == 1                    # one open stream carried both, no gap to reopen
    assert played == []                                     # nothing was published as heard: the hub keeps it
    log = open(speaker.LOG, encoding="utf-8").read()
    assert "yielded at piece 1/4" in log and "left 1 earlier part(s)" in log
    assert OPENING not in log and HEAD[1] not in log and TAIL not in log   # text-free log lines
    rows = [json.loads(line) for line in open(speaker.os.path.join(speaker.os.path.dirname(speaker.LOG),
                                                                   "hearwire-timing.jsonl"), encoding="utf-8")]
    assert [(r["kind"], r["outcome"]) for r in rows] == [("final", "yielded"), ("opening", "played")]
    assert rows[1]["announce"] == "skipped-addressed"


def test_opening_waiting_behind_a_finished_head_goes_before_its_tail(desk):
    """The head ended before the opening arrived: no cut, the tail is left to the thread's history."""
    speaker, player, played = desk
    t = turn()
    assert player.speak(head_job(t), "1-0000000001.json")
    speaker._put_back("1-0000000002.json", tail_job(t, ts=t + 1.5))   # a slow summary, written after T
    with desktop_policy.progress_connection(speaker.SPOOL) as lease:
        opening = opening_job(t)
        lease(opening)
        speaker._put_back("2-0000000009.json", opening)
        name, job = player._take_for_turn(speaker._pending())
        assert name == "2-0000000009.json" and speaker._pending() == []
        assert player.speak(job, name)
    assert heard(player)[-1] == OPENING


def test_an_earlier_reply_not_yet_heard_follows_the_opening(desk):
    speaker, player, _ = desk
    t = turn()
    speaker._put_back("1-0000000001.json", head_job(t))
    with desktop_policy.progress_connection(speaker.SPOOL) as lease:
        opening = opening_job(t)
        lease(opening)
        speaker._put_back("2-0000000009.json", opening)
        name, _ = player._take_for_turn(speaker._pending())
    assert name == "2-0000000009.json"
    assert speaker._pending() == ["1-0000000001.json"]     # kept, and spoken after the opening


# ------------------------------------------------------------------ what never yields

def guarded(desk, head=None, queued=(), opening=None, flag=None):
    speaker, player, played = desk
    t = turn()
    for name, job in queued:
        speaker._put_back(name, job(t) if callable(job) else job)
    if flag:
        open(getattr(speaker, flag), "w").close()
    with desktop_policy.progress_connection(speaker.SPOOL) as lease:
        job = (opening or opening_job)(t)
        queue_opening_during(player, speaker, job, lease)
        assert player.speak((head or head_job)(t), "1-0000000001.json")
        return speaker, player, player._turn_floor(speaker._pending())


def test_another_threads_reply_is_never_cut_for_this_threads_opening(desk):
    _, player, floor = guarded(desk, head=lambda t: head_job(t, session="b"))
    assert heard(player) == HEAD and floor is not None    # it finished; then the idle opening may play


def test_another_threads_queued_line_keeps_its_place(desk):
    speaker, player, floor = guarded(desk, queued=[("1-0000000002.json", lambda t: tail_job(t, session="b"))])
    assert heard(player) == HEAD and floor is None


@pytest.mark.parametrize("line", ["I can’t apply that update.", "The sign-in failed.",
                                  "Please confirm the destination.", "أأتابع؟"])
def test_unmarked_blocker_or_question_keeps_playing(desk, line):
    pieces = [HEAD[0], line]
    _, player, _ = guarded(desk, head=lambda t: head_job(t, pieces=pieces))
    assert heard(player) == pieces


def test_a_question_in_what_is_left_keeps_the_reply_going(desk):
    asks = HEAD[:3] + ["Should I keep the old patch?"]
    _, player, floor = guarded(desk, head=lambda t: head_job(t, pieces=asks))
    assert heard(player) == asks                          # it finished; only then may the opening play
    _, player2, floor2 = guarded(desk_again(desk), queued=[("1-0000000002.json", lambda t: tail_job(t, text="Want me to install it?"))])
    assert heard(player2) == HEAD and floor2 is None


def desk_again(desk):
    speaker, _, played = desk
    for name in speaker._pending():
        speaker.os.remove(speaker.os.path.join(speaker.SPOOL, name))
    player = make_speaker(speaker, engine=FakeEngine(chunks=2), config=dict(switch_cue=True, switch_name=True))
    player.last_session = "a"
    return speaker, player, played


def test_notices_permissions_and_questions_keep_the_floor(desk):
    speaker, player, _ = desk
    t = turn()
    with desktop_policy.progress_connection(speaker.SPOOL) as lease:
        opening = opening_job(t)
        lease(opening)
        speaker._put_back("2-0000000009.json", opening)
        speaker._put_back("1-0000000002.json", tail_job(t))
        assert player._turn_floor(speaker._pending()) is not None
        speaker._put_back("0-0000000001.json", dict(text="Approve the edit?", kind="notify", session="a", ts=time.time()))
        assert player._turn_floor(speaker._pending()) is None
        assert player._take_for_turn(speaker._pending())[0] == "0-0000000001.json"
    _, player, _ = guarded(desk_again(desk), head=lambda t: head_job(t, _policy_priority="question"))
    assert heard(player)[:len(HEAD)] == HEAD


def test_a_needs_input_line_is_not_an_opening(desk):
    _, player, floor = guarded(desk, opening=lambda t: opening_job(t, kind="needs"))
    assert heard(player) == HEAD and floor is None


def test_waiting_needs_input_line_keeps_its_place_ahead_of_an_opening(desk):
    speaker, player, floor = guarded(desk, queued=[
        ("2-0000000004.json", lambda t: opening_job(t, session="b", kind="needs")),
    ])
    assert heard(player) == HEAD
    assert floor is None
    assert player._take_for_turn(speaker._pending())[0] == "2-0000000004.json"


def test_failed_opening_claim_keeps_an_earlier_tail(desk, monkeypatch):
    speaker, player, _ = desk
    t = turn()
    assert player.speak(head_job(t), "1-0000000001.json")
    opening_name, tail_name = "2-0000000009.json", "1-0000000002.json"
    speaker._put_back(tail_name, tail_job(t))
    with desktop_policy.progress_connection(speaker.SPOOL) as lease:
        opening = opening_job(t)
        lease(opening)
        speaker._put_back(opening_name, opening)
        original = player.spool_reader.take
        monkeypatch.setattr(player.spool_reader, "take", lambda n: None if n == opening_name else original(n))
        name, job = player._take_for_turn(speaker._pending())
        assert name == tail_name
        assert job["text"] == TAIL


def test_silent_head_keeps_its_unheard_tail(desk, monkeypatch):
    speaker, player, _ = desk
    monkeypatch.setattr(player.fake, "chunks", 0)
    t = turn()
    player.speak(head_job(t), "1-0000000001.json")
    assert not getattr(player, "_started_heads", {})


@pytest.mark.parametrize("flag", ["OFF", "HOLD"])
def test_mute_and_a_held_floor_never_reorder(desk, flag):
    speaker, player, _ = desk
    open(getattr(speaker, flag), "w").close()
    if flag == "HOLD":
        speaker._holding = lambda: True
    assert player._turn_floor(["1-0000000001.json", "2-0000000009.json"]) is None


def test_an_old_hub_without_turn_marks_keeps_todays_order(desk):
    """An opening relayed by a hub or relay from before the marks: ordinary progress, no reordering."""
    def unmarked(t):
        job = opening_job(t)
        del job["_progress_kind"], job["_progress_turn_at"]
        return job
    _, player, floor = guarded(desk, opening=unmarked)
    assert heard(player) == HEAD and floor is None


def test_an_expired_opening_does_not_cut_anything(desk):
    def expired(t):
        job = opening_job(t)
        job["_progress_until"] = time.time() - 1
        return job
    _, player, floor = guarded(desk, opening=expired)
    assert heard(player) == HEAD and floor is None


def test_a_reply_of_the_new_turn_is_never_left_unspoken(desk):
    """Parts written after the owner's turn began are that turn's own: the opening waits (and is superseded)."""
    def current(t):
        return dict(head_job(t), ts=t + 3, message_id="m-new")
    _, player, floor = guarded(desk, head=current)
    assert heard(player) == HEAD and floor is None


# ------------------------------------------------------------------ the observed case: not an owner prompt

@pytest.fixture
def origin(tmp_path, monkeypatch):
    monkeypatch.setitem(inbox_relay.routing.settings, "spoken_opening_threads", ["a"])
    root = tmp_path / "origin"
    root.mkdir()
    machine = Origin(root)
    yield machine
    machine.close()


def user_message(origin, by, source, ident="u1"):
    origin.writer.execute("INSERT INTO orchestration_v2_projection_messages VALUES (?, 'a', 'r', 'node0', 'user', 0, ?, ?)",
                          (ident, stamp(time.time() - 1), json.dumps(dict(createdBy=by, creationSource=source, text="x"))))
    origin.writer.commit()


@pytest.mark.parametrize("by,source", [("agent", "server"), ("agent", "mcp"), ("agent", "provider")])
def test_a_run_an_agent_or_the_server_started_offers_no_opening(origin, by, source):
    """The run that follows here was started by a delegated task's result."""
    user_message(origin, by, source)
    row = origin.row()
    assert row["progress_eligible"] is True and "opening" not in row


@pytest.mark.parametrize("by,source", [("user", "web"), ("user", "mobile"), ("user", "server")])
def test_a_run_the_owner_started_keeps_its_opening(origin, by, source):
    user_message(origin, by, source)
    assert origin.row()["opening"]["text"] == OPENING


def test_an_owner_message_among_agent_messages_keeps_the_opening(origin):
    user_message(origin, "agent", "server")
    user_message(origin, "user", "web", ident="u2")
    assert origin.row()["opening"]["text"] == OPENING


def test_a_projection_without_marks_keeps_the_opening(origin):
    assert origin.row()["opening"]["text"] == OPENING                      # no user message on record
    origin.writer.execute("INSERT INTO orchestration_v2_projection_messages VALUES ('u1', 'a', 'r', 'node0', 'user', 0, ?, '{}')",
                          (stamp(time.time() - 1),))
    origin.writer.commit()
    assert inbox_t3._owner_started(origin.writer, "a", "r") is True
    assert origin.row()["opening"]["text"] == OPENING


def test_authorship_read_error_defers_the_opening(origin, monkeypatch):
    from hook import quiet

    def locked(*_):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(quiet, "owner_asked", locked)
    assert "opening" not in origin.row()
