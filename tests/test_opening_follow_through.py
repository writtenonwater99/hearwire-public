"""A followed T3 opening survives tool activity and is still cancelled by a final, a mute or a focus switch.

The origin side uses a real SQLite projection and the real publisher. The hub, relay decision and
speaker stand-in run in process. No audio device, network or service is used.
"""
import json
import sqlite3
import time
from datetime import datetime, timezone

import pytest

import desktop_policy
import inbox_relay
import inbox_t3
import policy_job
import relay_writes
import speech_policy
from hook import remote_relay
from test_key_updates import Rig
from test_speaker_fakes import FakeEngine, load_speaker, make_speaker, spoken_pieces

OPENING = "I'll check which address the phone is opening."


def stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")


class Origin:
    """The followed thread's machine: a T3 projection, its publisher state and a writer that acts like a busy turn."""

    def __init__(self, root, thread="a"):
        self.root, self.thread = root, thread
        self.state = root / "tts-state"
        self.db = root / "statev2.sqlite"
        self.writer = sqlite3.connect(self.db)
        now = time.time()
        self.writer.executescript("""
            CREATE TABLE projection_projects(project_id TEXT PRIMARY KEY, title TEXT);
            INSERT INTO projection_projects VALUES ('p', 'Hearwire');
            CREATE TABLE orchestration_v2_projection_threads (
                thread_id TEXT PRIMARY KEY, project_id, title, provider_instance_id, default_provider,
                updated_at TEXT, archived_at, deleted_at, payload_json);
            CREATE TABLE orchestration_v2_projection_runs (
                run_id TEXT PRIMARY KEY, thread_id, ordinal INTEGER, status, requested_at, completed_at);
            CREATE TABLE orchestration_v2_projection_runtime_requests (
                runtime_request_id TEXT PRIMARY KEY, thread_id, status, created_at);
            CREATE TABLE orchestration_v2_projection_provider_threads(provider_thread_id, thread_id, driver, payload_json);
            CREATE TABLE orchestration_v2_projection_run_attempts(run_id, thread_id, attempt_ordinal, attempt_id, provider_thread_id);
            CREATE TABLE orchestration_v2_projection_provider_turns(provider_thread_id, provider_turn_id, thread_id, run_attempt_id, ordinal);
            CREATE TABLE orchestration_v2_projection_turn_items(
                ordinal INTEGER PRIMARY KEY, thread_id, run_id, node_id, provider_thread_id, provider_turn_id,
                parent_item_id, type, status, payload_json);
            CREATE TABLE orchestration_v2_projection_messages(
                message_id TEXT PRIMARY KEY, thread_id, run_id, node_id, role, streaming, created_at, payload_json);
        """)
        self.writer.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?, 'p', 'Phone preview', 'codex', "
                            "'codex', ?, NULL, NULL, ?)",
                            (thread, stamp(now), json.dumps(dict(createdBy="user", creationSource="client"))))
        self.writer.execute("INSERT INTO orchestration_v2_projection_runs VALUES ('r', ?, 1, 'running', ?, NULL)",
                            (thread, stamp(now)))
        self.writer.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES ('agent', ?, 'codex', ?)",
                            (thread, json.dumps({"nativeThreadRef": {"nativeId": "native-" + thread}})))
        self.writer.execute("INSERT INTO orchestration_v2_projection_run_attempts VALUES ('r', ?, 1, 'attempt', 'agent')",
                            (thread,))
        self.writer.execute("INSERT INTO orchestration_v2_projection_provider_turns VALUES ('agent', 'turn', ?, 'attempt', 1)",
                            (thread,))
        self.item("assistant_message", dict(messageId="m1", streaming=False, phase="commentary"))
        self.writer.execute("INSERT INTO orchestration_v2_projection_messages VALUES ('m1', ?, 'r', 'node', 'assistant', 0, ?, ?)",
                            (thread, stamp(now), json.dumps(dict(createdBy="agent", creationSource="provider", text=OPENING))))
        self.writer.commit()
        self.reader = inbox_t3.Reader(self.db)
        self.busy = False
        self.writes = 0

    def item(self, kind, payload):
        self.writer.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES (NULL, ?, 'r', 'node', 'agent', "
                            "'turn', NULL, ?, 'completed', ?)", (self.thread, kind, json.dumps(payload)))

    def tool_activity(self):
        """A completed tool call commits while the publisher is between its lifecycle and identity reads."""
        self.item("command_execution", {})
        self.writer.commit()
        self.writes += 1

    def publish(self, reader=None):
        reader = reader or self.reader
        poll = reader.poll

        def poll_then_write():
            result = poll()
            if self.busy:
                self.tool_activity()
            return result

        reader.poll = poll_then_write
        try:
            body, _ = inbox_relay._snapshot(reader, self.state, set())
        finally:
            del reader.poll
        return json.loads(body)

    def row(self, reader=None):
        return next(row for row in self.publish(reader)["threads"] if row["thread"] == self.thread)

    def close(self):
        self.reader.close()
        self.writer.close()


@pytest.fixture
def origin(tmp_path, monkeypatch):
    monkeypatch.setitem(inbox_relay.routing.settings, "spoken_opening_threads", ["a"])
    root = tmp_path / "origin"
    root.mkdir()
    machine = Origin(root)
    yield machine
    machine.close()


def test_tool_activity_between_reads_keeps_a_turn_eligible(origin):
    first = origin.row()
    assert first["progress_eligible"] is True and first["opening"]["text"] == OPENING
    origin.busy = True
    for _ in range(5):
        assert origin.row().get("progress_eligible") is True
    assert origin.writes == 5
    # Nothing has to be remembered: a publisher that never read this thread before agrees.
    fresh = inbox_t3.Reader(origin.db)
    try:
        assert origin.row(fresh).get("progress_eligible") is True
    finally:
        fresh.close()
    # The owner's mute applies on the very next poll.
    (origin.root / "tts-mute").mkdir()
    (origin.root / "tts-mute" / "native-a").touch()
    assert "progress_eligible" not in origin.row()
    (origin.root / "tts-mute" / "native-a").unlink()
    assert origin.row().get("progress_eligible") is True


def test_a_native_id_t3_attaches_during_a_busy_turn_is_muted_at_once(origin):
    assert origin.row()["progress_eligible"] is True
    origin.busy = True
    assert origin.row().get("progress_eligible") is True
    # T3 attaches a second provider thread, as on a provider switch, and that session is muted.
    origin.writer.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES ('agent-2', 'a', 'claudeAgent', ?)",
                          (json.dumps({"nativeThreadRef": {"nativeId": "native-b"}}),))
    origin.writer.commit()
    (origin.root / "tts-mute").mkdir()
    (origin.root / "tts-mute" / "native-b").touch()
    for _ in range(3):
        assert "progress_eligible" not in origin.row()
    (origin.root / "tts-mute" / "native-b").unlink()
    assert origin.row().get("progress_eligible") is True


def test_a_standalone_session_t3_adopts_during_a_busy_turn_stops_speaking_on_its_own(origin, monkeypatch):
    from hook import inbox_hook

    for key in ("T3CODE_THREAD_ID", "HEARWIRE_FROM_RELAY", "HEARWIRE_DEFERRED", "HEARWIRE_MODE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setitem(inbox_relay.routing.settings, "spoken_opening_threads", ["a", "solo"])
    inbox_hook.capture(dict(hook_event_name="UserPromptSubmit", session_id="solo", turn_id="t1"), "codex",
                       origin.state, lambda d: ("solo", False))

    def solo():
        return next(row for row in origin.publish()["threads"] if row["thread"] == "solo")

    assert solo()["progress_eligible"] is True
    origin.busy = True
    assert solo().get("progress_eligible") is True
    # T3 now owns that session: it speaks as thread a, never again as a standalone session.
    origin.writer.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES ('adopted', 'a', 'codex', ?)",
                          (json.dumps({"nativeThreadRef": {"nativeId": "solo"}}),))
    origin.writer.commit()
    for _ in range(3):
        rows = {row["thread"]: row for row in origin.publish()["threads"]}
        assert "progress_eligible" not in rows["solo"] and rows["a"]["progress_eligible"] is True


def test_a_slow_identity_read_reuses_an_answer_only_for_an_unchanged_projection(origin, monkeypatch):
    assert origin.row()["progress_eligible"] is True
    # Every identity read now exceeds its budget, retry included.
    monkeypatch.setattr(inbox_t3, "IDENTITY_STEPS", 1)
    monkeypatch.setattr(inbox_t3, "IDENTITY_BUDGET_S", -1)
    assert origin.row().get("progress_eligible") is True  # nothing changed since the last full read
    origin.busy = True
    assert "progress_eligible" not in origin.row()  # bindings may have changed: not proven, so silent
    monkeypatch.undo()
    assert origin.row().get("progress_eligible") is True


def apply_to_speaker(rig, spool, seen):
    """Deliver the hub's progress envelopes to the desktop exactly as the relay would."""
    for message in rig.messages()[seen[0]:]:
        seen[0] += 1
        if message["hook_event_name"] == "PolicyProgressEnd":
            script, payload = remote_relay.decide("desk " + json.dumps(message), rig.now, me="desk")
            assert script == "progress_end"
            desktop_policy.end_progress(spool, payload["progress_key"])


@pytest.mark.parametrize("interruption,reason", [
    ("tool_activity", None), ("unproven_identity", "ineligible"),
    ("final", "final"), ("owner_mute", "ineligible"), ("focus_switch", "focus_changed")])
def test_opening_reaches_every_phrase_frame_unless_genuinely_cancelled(tmp_path, monkeypatch, origin,
                                                                      interruption, reason):
    hub_root = tmp_path / "hub"
    hub_root.mkdir()
    rig = Rig(hub_root, monkeypatch)
    rig.now = time.time() + .01
    # The focus started before this turn, so the opening belongs to it.
    import os
    os.utime(hub_root / speech_policy.FOCUS_FILE, (rig.now - 5, rig.now - 5))
    rig.service.key_updates.since = rig.now - 5

    def publish_and_tick():
        relay_writes.dispatch(hub_root, "mac", "registry", origin.publish())
        rig.tick()

    publish_and_tick()
    progress, = rig.messages()
    script, payload = remote_relay.decide("desk " + json.dumps(progress), rig.now, me="desk")
    assert script and payload["text"] == OPENING

    speaker = load_speaker(tmp_path / "desk", monkeypatch)
    # As in the live incident, the followed thread differs from the last one spoken, so a
    # switch cue and the thread's name play before the opening's own words.
    player = make_speaker(speaker, engine=FakeEngine(chunks=6), config=dict(switch_cue=True, switch_name=True))
    player.last_session = "previous"
    seen = [1]
    origin.busy = True
    if interruption == "unproven_identity":
        # From here, identity reads never finish while the projection keeps changing. The
        # opening can no longer be proven eligible, so it ends at the first tool write.
        monkeypatch.setattr(inbox_t3, "IDENTITY_STEPS", 1)
        monkeypatch.setattr(inbox_t3, "IDENTITY_BUDGET_S", -1)
    events = {"tool_activity": 0}

    def between_frames(_stream, _frames):
        events["tool_activity"] += 1
        if events["tool_activity"] == 2:
            if interruption == "final":
                rig.service.accept(dict(hook_event_name="Stop", _origin="mac", _thread="a", _spooled_at=rig.now,
                                        last_assistant_message="The phone was opening the old address."))
            elif interruption == "owner_mute":
                (origin.root / "tts-mute").mkdir()
                (origin.root / "tts-mute" / "native-a").touch()
            elif interruption == "focus_switch":
                speech_policy.set_key_updates(hub_root, {"origin": "mac", "thread": "other"})
        publish_and_tick()
        apply_to_speaker(rig, speaker.SPOOL, seen)

    player.sd.on_write = between_frames
    with desktop_policy.progress_connection(speaker.SPOOL) as lease:
        lease(payload)
        job = dict(text=payload["text"], kind="speak", session=payload["_thread"], title=payload["_title"],
                   **policy_job.fields(payload))
        # As from a hub without the addressed-opening mark: the cue and name still lead.
        # test_voice_feel covers the marked opening, whose own words lead instead.
        assert job.pop("_progress_kind") == "opening"
        assert player.speak(job)

    ends = [m for m in rig.messages() if m["hook_event_name"] == "PolicyProgressEnd"]
    frames = spoken_pieces(player)
    assert origin.writes >= 1
    if reason is None:
        assert ends == []
        assert frames == [(OPENING, i) for i in range(6)]
        assert player.last_session == "a"
    else:
        # Cancelled during the switch cue: none of the opening's words reach the device.
        end, = ends
        assert end["progress_key"] == payload["_progress_key"]
        # An unprovable identity ends it on the first tool write; genuine events at the second.
        assert frames == [] and player.sd.n_writes == (1 if interruption == "unproven_identity" else 2)
        assert player.last_session == "previous"
        relayed = remote_relay.decide("desk " + json.dumps(end), rig.now, me="desk")[1]
        assert relayed["progress_key"] == payload["_progress_key"]
