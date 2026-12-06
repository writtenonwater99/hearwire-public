"""Voice feel, first private Windows path: timing stamps, the addressed opening, final first, no repeat.

Every fixture is isolated in tmp_path: a real SQLite projection and publisher for the origin,
the real hub in process, the relay's own decision function and a speaker with a fake engine
and device. No audio device, network, service or model is used.
"""
import json
import subprocess
import threading
import time

import pytest

import desktop_policy
import inbox_relay
import inbox_t3
import policy_job
import relay_writes
import voice_timing
from hook import remote_relay
from test_key_updates import Rig, rig  # noqa: F401  (rig is a fixture)
from test_opening_follow_through import OPENING, Origin, stamp
from test_speaker_fakes import FakeEngine, load_speaker, make_speaker, spoken_pieces

FINAL_LINE = "f" * 32


# ------------------------------------------------------------------ fixtures

@pytest.fixture
def origin(tmp_path, monkeypatch):
    monkeypatch.setitem(inbox_relay.routing.settings, "spoken_opening_threads", ["a"])
    root = tmp_path / "origin"
    root.mkdir()
    machine = Origin(root)
    yield machine
    machine.close()


def timed(origin, complete_after=.25):
    """Give the projection T3's message update column, as the live schema has it."""
    origin.writer.execute("ALTER TABLE orchestration_v2_projection_messages ADD COLUMN updated_at")
    created = origin.writer.execute("SELECT created_at FROM orchestration_v2_projection_messages").fetchone()[0]
    started = inbox_t3._seconds(created)
    origin.writer.execute("UPDATE orchestration_v2_projection_messages SET updated_at=?", (stamp(started + complete_after),))
    origin.writer.commit()
    return started


def relayed(rig, me="desk"):
    """The hub's newest progress envelope, through the relay's own decision, as hearwire.py would enqueue it."""
    progress = [m for m in rig.messages() if m["hook_event_name"] == "PolicyProgress"][-1]
    script, payload = remote_relay.decide(f"{me} " + json.dumps(progress), rig.now, me=me)
    assert script
    return payload


def job_for(payload, lease):
    lease(payload)
    return dict(text=payload["text"], kind="speak", session=payload["_thread"], title=payload["_title"],
                ts=time.time(), **policy_job.fields(payload))


@pytest.fixture
def desk(tmp_path, monkeypatch):
    speaker = load_speaker(tmp_path / "desk", monkeypatch)
    player = make_speaker(speaker, engine=FakeEngine(chunks=3), config=dict(switch_cue=True, switch_name=True))
    player.last_session = "previous"   # another thread spoke last, as in the live incident
    return speaker, player


def ledger(speaker):
    import os
    return voice_timing.read(voice_timing.ledger_path(os.path.dirname(speaker.LOG)))


def progress_job(speaker, session="a", text=OPENING, kind="opening", turn_at=None, until=30):
    now = time.time()
    return dict(text=text, kind="speak", session=session, title="Phone preview", ts=now,
                _policy_line="e" * 32, _progress_key="d" * 32, _progress_until=now + until,
                _progress_turn_at=now - 5 if turn_at is None else turn_at, _progress_kind=kind)


def final_job(session="a", text="I corrected the preview address.|Could you open it on the phone once?", ts=None):
    return dict(text=text, kind="speak", session=session, title="Phone preview", ts=time.time() if ts is None else ts,
                index="final", part="head", _policy_line=FINAL_LINE)


# ------------------------------------------------------------------ timing ledger

def test_ledger_keeps_numbers_and_fixed_labels_only(tmp_path):
    assert voice_timing.record(tmp_path, "opening",
                               dict(source_complete=10.0, speaker_picked=12.5, text="private", prompt=3.0,
                                    first_task_write=float("nan")),
                               turn=voice_timing.turn_key("a", 1.0), outcome="played", announce="cue+name",
                               source="I'll check the phone", underruns=0, chars=40, title="Phone preview")
    raw = (tmp_path / voice_timing.FILE).read_text()
    assert "private" not in raw and "phone" not in raw.lower() and "prompt" not in raw and "title" not in raw
    row, = voice_timing.read(tmp_path / voice_timing.FILE)
    assert row["stages"] == dict(source_complete=10.0, speaker_picked=12.5)
    assert row["outcome"] == "played" and "source" not in row
    assert not voice_timing.record(tmp_path, "transcript", dict(speaker_picked=1.0))
    assert not voice_timing.record(tmp_path, "opening", dict(nonsense=1.0))


def test_ledger_never_raises_and_rotates(tmp_path, monkeypatch):
    assert voice_timing.record(tmp_path / "missing" / "dir", "opening", dict(speaker_picked=1.0)) is False
    monkeypatch.setattr(voice_timing, "MAX_BYTES", 2000)
    for i in range(100):
        voice_timing.record(tmp_path, "speech", dict(speaker_picked=float(i + 1)))
    assert (tmp_path / voice_timing.FILE).stat().st_size < 4000


def test_report_joins_origin_and_speaker_and_marks_precision(tmp_path):
    turn = voice_timing.turn_key("thread", 100.0)
    voice_timing.record(tmp_path, "opening", dict(source_started=100.0, source_complete=100.3,
                                                  registry_observed=100.8, registry_published=101.4),
                        turn=turn, source="t3", poll_s=.6, publish_attempts=1)
    voice_timing.record(tmp_path, "opening", dict(hub_queued=101.9, relay_received=102.0, relay_spawned=102.01,
                                                  speaker_enqueued=102.5, speaker_picked=102.55,
                                                  output_opened=103.4, first_output_write=103.6,
                                                  first_task_write=103.6, finished=106.0),
                        turn=turn, announce="skipped-addressed", outcome="played")
    entry, = voice_timing.merge(voice_timing.read(tmp_path / voice_timing.FILE))
    spans = {label: (seconds, approximate) for label, seconds, approximate in voice_timing.intervals(entry)}
    assert spans["registry: complete to observed"] == (.5, True)      # bounded by the poll
    assert spans["relay: spawn to enqueued"] == (.49, False)
    assert spans["relay: hub queued to received"][1] is True          # crosses clocks
    assert spans["speaker: first output to first task word"] == (0, False)
    assert spans["total: complete to first task word"] == (3.3, False)  # one machine wrote both records
    import io
    out = io.StringIO()
    voice_timing.report(voice_timing.read(tmp_path / voice_timing.FILE), out)
    assert "announce=skipped-addressed" in out.getvalue() and "not the ear" in out.getvalue()


# ------------------------------------------------------------------ origin stamps

def test_reader_stamps_source_completion_and_falls_back_without_it(origin):
    started = timed(origin)
    row = origin.row()
    assert row["opening"]["text"] == OPENING and "_timing" not in json.dumps(row)
    assert origin.reader.opening_timing["a"] == dict(source_started=started, source_complete=started + .25)
    (origin.root.parent / "plain").mkdir()
    plain = Origin(origin.root.parent / "plain")    # an older projection: no update column
    try:
        assert plain.row()["opening"]["text"] == OPENING
        assert "source_complete" not in plain.reader.opening_timing["a"]
    finally:
        plain.close()


def test_publisher_stamps_observed_and_published_and_counts_retries(origin, tmp_path, monkeypatch):
    timed(origin)
    attempts, bodies = [], []
    stop = threading.Event()

    def publish(body):
        attempts.append(time.time())
        if len(attempts) <= 2:
            raise subprocess.TimeoutExpired("ssh", 30)      # the hub is unreachable twice
        bodies.append(json.loads(body))
        stop.set()

    publish.timing_root = tmp_path
    monkeypatch.setattr(inbox_relay, "AWAITING_POLL_S", .01)
    monkeypatch.setattr(inbox_relay, "IDLE_POLL_S", .01)
    monkeypatch.setattr(inbox_t3, "t3_db", lambda: origin.db)
    monkeypatch.setattr(inbox_relay.Path, "home", lambda: origin.root)
    monkeypatch.setattr(inbox_relay.inbox_hook, "records", lambda state: [])
    time.sleep(.3)   # the publisher first polls after T3 finished updating the message
    reader_class = inbox_t3.Reader
    monkeypatch.setattr(inbox_t3, "Reader", lambda: reader_class(origin.db))
    inbox_relay.run(stop, publish)
    # An unchanged body after a failure is still republished, so the opening reaches the hub.
    assert len(attempts) == 3 and bodies[0]["threads"][0]["opening"]["text"] == OPENING
    row, = voice_timing.read(tmp_path / voice_timing.FILE)
    stages = row["stages"]
    assert row["kind"] == "opening" and row["source"] == "t3" and row["publish_attempts"] == 3
    assert "poll_s" not in row     # seen on the first poll: no earlier poll bounds it
    assert stages["source_started"] < stages["source_complete"] <= stages["registry_observed"] <= stages["registry_published"]
    assert row["turn"] == voice_timing.turn_key("a", bodies[0]["threads"][0]["phase_at"])
    assert OPENING not in (tmp_path / voice_timing.FILE).read_text()


# ------------------------------------------------------------------ hub marks

def test_hub_marks_openings_and_questions_and_carries_hub_stamps(rig):
    rig.opening(t3=True, phase_at=rig.now)
    rig.tick(.2)   # the snapshot that brought the opening is checked on the tick that read it
    opening = relayed(rig)
    assert opening["_progress_kind"] == "opening"
    timing = opening["_timing"]
    assert set(timing) == {"hub_registry_written", "hub_registry_read", "hub_queued"}
    # The rig moves the hub's clock by hand, so only check they are this moment's stamps.
    assert all(abs(value - time.time()) < 30 for value in timing.values())
    rig.report(revision="ask1", phase="needs", phase_at=rig.now, t3=True)
    rig.tick(6)
    needs = relayed(rig)
    assert needs["text"] == "Codex needs your input." and needs["_progress_kind"] == "needs"


def test_fresh_followed_snapshot_is_checked_on_the_tick_that_read_it(rig):
    rig.tick(.1)
    # The focus check's own once-a-second gate can lag the inbox's by part of a second.
    rig.service.key_updates.next_check = rig.now + 1.5
    rig.opening(t3=True, phase_at=rig.now)
    rig.tick(1.0)          # the inbox reads the new snapshot now; the focus check follows at once
    assert [m["speech"]["text"] for m in rig.messages()] == ["I'll trace the first photo through the relay."]
    rig.tick(.1)           # nothing new: the gate applies again
    assert len(rig.messages()) == 1


def test_progress_marks_cannot_be_claimed_by_ordinary_speech():
    now = time.time()
    ordinary = dict(hook_event_name="PolicySpeech", targets=["desk"], line="a" * 32, _spooled_at=now,
                    speech=dict(version=1, kind="speak", text="Done.", _progress_kind="opening",
                                _timing=dict(hub_queued=now, text=1)))
    payload, reason = desktop_policy.unwrap("policy", ordinary, now, "desk", 90)
    assert reason is None and "_progress_kind" not in payload
    assert "_progress_kind" not in policy_job.fields(payload)
    raw, reason = desktop_policy.unwrap("desk", dict(hook_event_name="Stop", _progress_kind="opening"), now, "desk", 90)
    assert "_progress_kind" not in raw and "_timing" not in raw


# ------------------------------------------------------------------ the addressed opening

def test_followed_opening_speaks_its_own_words_first_end_to_end(tmp_path, monkeypatch, origin, desk):
    """Origin projection to the device write: no cue, no name, and one joined timing record."""
    speaker, player = desk
    timed(origin)
    hub_root = tmp_path / "hub"
    hub_root.mkdir()
    rig = Rig(hub_root, monkeypatch)
    rig.service.key_updates.since = rig.now - 5
    import os
    from speech_policy import FOCUS_FILE
    os.utime(hub_root / FOCUS_FILE, (rig.now - 5, rig.now - 5))
    body = origin.publish()
    relay_writes.dispatch(hub_root, "mac", "registry", body)
    rig.tick()
    payload = relayed(rig)
    with desktop_policy.progress_connection(speaker.SPOOL) as lease:
        assert player.speak(job_for(payload, lease))
    pieces = spoken_pieces(player)
    assert pieces == [(OPENING, i) for i in range(3)]
    assert player.fake.calls == [OPENING]                                     # no name was synthesized
    assert player.fake.decode(player.sd.writes[0]) == (OPENING, 0)            # the first write is a word
    assert player.last_session == "a"
    row, = ledger(speaker)
    assert row["kind"] == "opening" and row["announce"] == "skipped-addressed" and row["outcome"] == "played"
    assert row["stages"]["first_output_write"] == row["stages"]["first_task_write"]
    assert row["turn"] == voice_timing.turn_key("a", body["threads"][0]["phase_at"])
    assert {"hub_queued", "speaker_enqueued", "speaker_picked", "output_opened"} <= set(row["stages"])
    # The final that follows comes from the thread just heard: no cue or name either.
    writes = len(player.sd.writes)
    assert player.speak(final_job(text="I corrected the preview address."))
    assert player.fake.decode(player.sd.writes[writes]) == ("I corrected the preview address.", 0)


def test_question_from_the_followed_thread_keeps_its_cue_and_name(desk):
    speaker, player = desk
    with desktop_policy.progress_connection(speaker.SPOOL) as lease:
        job = progress_job(speaker, text="Codex needs your input.", kind="needs")
        lease(job)
        assert player.speak(job)
    assert player.fake.decode(player.sd.writes[0]) is None          # the cue leads
    assert player.fake.calls[0] != "Codex needs your input."        # the thread's name was synthesized first
    assert ledger(speaker)[-1]["announce"] == "cue+name"


def test_other_threads_and_unmarked_lines_keep_the_switch_announcement(desk):
    speaker, player = desk
    assert player.speak(final_job(session="other-project", text="Acme finished the login page."))
    assert player.fake.decode(player.sd.writes[0]) is None
    assert ledger(speaker)[-1]["kind"] == "final" and ledger(speaker)[-1]["announce"] == "cue+name"
    # A marked opening for a thread that did not come through progress is ordinary speech.
    writes = len(player.sd.writes)
    assert player.speak(dict(final_job(session="third"), _progress_kind="opening"))
    assert player.fake.decode(player.sd.writes[writes]) is None


# ------------------------------------------------------------------ a fast confirmed result

def test_waiting_final_supersedes_its_turns_opening(desk):
    speaker, player = desk
    job = progress_job(speaker)
    speaker._put_back("1-0000000001.json", final_job(ts=job["_progress_turn_at"] + 3))
    with desktop_policy.progress_connection(speaker.SPOOL) as lease:
        lease(job)
        assert player.speak(job)
    assert player.sd.writes == []
    assert ledger(speaker)[-1]["outcome"] == "superseded"


def test_final_already_spoken_supersedes_a_late_opening(desk):
    speaker, player = desk
    turn_at = time.time() - 6
    assert player.speak(final_job(ts=turn_at + 4))
    writes = len(player.sd.writes)
    with desktop_policy.progress_connection(speaker.SPOOL) as lease:
        job = progress_job(speaker, turn_at=turn_at)
        lease(job)
        assert player.speak(job)
    assert len(player.sd.writes) == writes


def test_previous_turns_final_does_not_silence_a_new_opening(desk):
    speaker, player = desk
    turn_at = time.time() - 2
    assert player.speak(final_job(ts=turn_at - 30))
    with desktop_policy.progress_connection(speaker.SPOOL) as lease:
        job = progress_job(speaker, turn_at=turn_at)
        lease(job)
        assert player.speak(job)
    assert spoken_pieces(player)[-3:] == [(OPENING, i) for i in range(3)]


def test_slow_final_only_source_gets_its_final_and_no_made_up_acknowledgment(rig):
    """A source that publishes no opening: the hub says nothing during the turn."""
    rig.report(t3=True, phase_at=rig.now)
    for _ in range(12):
        rig.tick(2.5)
    assert rig.messages() == []


def test_disconnected_relay_drops_its_queued_opening(desk):
    speaker, player = desk
    with desktop_policy.progress_connection(speaker.SPOOL) as lease:
        job = progress_job(speaker)
        lease(job)
    assert player.speak(job)        # the stream that could cancel it is gone
    assert player.sd.writes == [] and ledger(speaker)[-1]["outcome"] == "obsolete"


# ------------------------------------------------------------------ conservative no-repeat

def play_opening(speaker, player, text=OPENING, turn_at=None):
    with desktop_policy.progress_connection(speaker.SPOOL) as lease:
        job = progress_job(speaker, text=text, turn_at=turn_at)
        lease(job)
        assert player.speak(job)
    return job


def test_final_skips_only_a_sentence_already_heard_verbatim(desk):
    speaker, player = desk
    opening = play_opening(speaker, player)
    player.fake.calls.clear()
    assert player.speak(final_job(text=f"{OPENING}|It was opening the old address.",
                                  ts=opening["_progress_turn_at"] + 8))
    assert player.fake.calls == ["It was opening the old address."]
    assert ledger(speaker)[-1]["repeat_trimmed"] == 1


@pytest.mark.parametrize("sentence", [
    "I'll check which address the phone is opening?",                 # a question
    "I'll check which address the phone is not opening.",             # a negation
    "I'll check only which address the phone is opening.",            # a limit
    "I'll check port 5173 the phone is opening.",                     # a number
    "Instead I'll check which address the phone is opening.",         # a change of plan
])
def test_meaning_bearing_repeats_stay_audible(desk, sentence):
    speaker, player = desk
    opening = play_opening(speaker, player, text=sentence)
    player.fake.calls.clear()
    assert player.speak(final_job(text=f"{sentence}|Done.", ts=opening["_progress_turn_at"] + 8))
    assert player.fake.calls[0] == sentence


def test_no_repeat_needs_a_fully_played_opening_of_the_same_turn(desk):
    speaker, player = desk
    # A final that is only the repeated sentence is kept: a result is never made silent.
    opening = play_opening(speaker, player)
    player.fake.calls.clear()
    assert player.speak(final_job(text=OPENING, ts=opening["_progress_turn_at"] + 8))
    assert player.fake.calls == [OPENING]
    # A final from before the turn started is not compared.
    opening = play_opening(speaker, player)
    player.fake.calls.clear()
    assert player.speak(final_job(text=f"{OPENING}|Done.", ts=opening["_progress_turn_at"] - 1))
    assert player.fake.calls[0] == OPENING
    # An opening cut short by a skip never counts as heard.
    speaker_skip = speaker.SKIP
    player.sd.on_write = lambda *_: open(speaker_skip, "w").close()
    opening = play_opening(speaker, player)
    player.sd.on_write = None
    player.fake.calls.clear()
    assert player.speak(final_job(text=f"{OPENING}|Done.", ts=opening["_progress_turn_at"] + 8))
    assert player.fake.calls[0] == OPENING


def test_restatable_is_conservative():
    from speaker import restatable
    assert restatable("I'll check which address the phone is opening.")
    for text in ("Done.", "Can I restart it?", "It isn't the router.", "I can't reach the phone.",
                 "The Mac passed, but the phone still needs a test.", "Use 3 retries.",
                 "I changed the plan to test the laptop first."):
        assert not restatable(text), text


def test_relay_hand_off_carries_marks_and_stamps_into_the_speaker_job(rig, monkeypatch):
    """decide() on the relay, then hearwire.py event as the relay spawns it."""
    import hearwire

    rig.opening(t3=True, phase_at=rig.now)
    rig.tick(.2)
    payload = relayed(rig)
    payload["_timing"].update(relay_received=time.time(), relay_spawned=time.time())
    payload["_progress_link"] = "c" * 32
    jobs = []
    monkeypatch.setenv("HEARWIRE_FROM_RELAY", "1")
    monkeypatch.setattr(hearwire.speak, "enqueue", lambda text, kind, who=None, **meta: jobs.append(dict(meta, **who)))
    hearwire.deliver(json.loads(json.dumps(payload)), here=True)
    job, = jobs
    assert job["session"] == "a" and job["_progress_kind"] == "opening"
    assert job["_progress_turn_at"] == payload["_progress_turn_at"]
    assert {"hub_registry_written", "hub_registry_read", "hub_queued", "relay_received", "relay_spawned"} == set(job["_timing"])


def test_final_arriving_before_the_first_word_takes_the_floor(desk):
    """The opening was already picked up and its words were still being synthesized."""
    speaker, player = desk
    player.fake.delay = .3
    job = progress_job(speaker)
    later = threading.Timer(.1, speaker._put_back, ("1-0000000002.json", final_job(ts=job["_progress_turn_at"] + 4)))
    with desktop_policy.progress_connection(speaker.SPOOL) as lease:
        lease(job)
        later.start()
        assert player.speak(job)
    later.join()
    assert player.sd.writes == []
    assert ledger(speaker)[-1]["outcome"] == "superseded"
