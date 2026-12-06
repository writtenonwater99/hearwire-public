"""Hub to desktop relay fixtures. All clocks, devices, and thread registries are local."""
import json
import time
from types import SimpleNamespace

import pytest

import hub
import hub_store as store
import key_updates
import relay_writes
import speech_policy
from hook import remote_relay


class Rig:
    def __init__(self, root, monkeypatch):
        self.root = root
        self.service = hub.Hub(root, machine="desk")
        with store.locked(root):
            store.register(root, "desk", "Desk", "windows", "desktop", "ssh")
            store.register(root, "mac", "Mac", "macos", "laptop", "ssh")
            store.register(root, "phone", "Phone", "ios", "phone", "app")
        (root / "seen/mac").touch()
        self.now = time.time() + 0.01
        clock = SimpleNamespace(time=lambda: self.now, monotonic=lambda: self.now, time_ns=lambda: int(self.now * 1e9))
        for module in (key_updates, hub, relay_writes):
            monkeypatch.setattr(module, "time", clock)
        self.service.inbox.clock = lambda: self.now
        self.follow()

    def follow(self, origin="mac", thread="a"):
        speech_policy.set_key_updates(self.root, {"origin": origin, "thread": thread})

    def report(self, origin="mac", thread="a", phase="working", revision="turn1", **fields):
        row = dict(thread=thread, phase=phase, revision=revision, at=self.now, agent="Codex",
                   title="Photo bug", progress_eligible=True)
        row.update(fields)
        relay_writes.dispatch(self.root, origin, "registry", dict(threads=[row]))

    def opening(self, text="I'll trace the first photo through the relay.", **fields):
        fields.setdefault("opening", {"at": self.now, "revision": fields.get("revision", "turn1"), "text": text})
        self.report(**fields)

    def tick(self, seconds=1):
        self.now += seconds
        self.service.tick()

    def messages(self):
        return [item for line in (self.root / "events.jsonl").read_text().splitlines()
                if (item := json.loads(line)).get("hook_event_name") in ("PolicyProgress", "PolicyProgressEnd")]


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return Rig(tmp_path, monkeypatch)


def test_focus_is_opt_in_and_independent_of_existing_routing(tmp_path):
    store.initialize(tmp_path)
    assert speech_policy.load_key_updates(tmp_path) is None
    for bad in ({}, {"origin": "muted", "thread": "a"}, {"origin": "desk", "thread": "../a"}):
        with pytest.raises(ValueError):
            speech_policy.set_key_updates(tmp_path, bad)
    speech_policy.set_key_updates(tmp_path, {"origin": "desk", "thread": "a"})
    assert speech_policy.load(tmp_path) == speech_policy.DEFAULTS
    assert not (tmp_path / "policy-active").exists()
    speech_policy.set_key_updates(tmp_path, None)
    assert speech_policy.load_key_updates(tmp_path) is None


def test_two_agents_fast_final_and_out_of_order_registry(rig):
    rig.report(origin="desk")
    rig.report()
    rig.tick(1)
    rig.service.accept(dict(hook_event_name="Stop", _origin="mac", _thread="a", _spooled_at=rig.now,
                            last_assistant_message="Found the issue."))
    rig.tick(5)
    assert rig.messages() == []
    assert rig.service.recent[-1]["text"] == "Found the issue."


def test_opening_is_immediate_once_and_final_retires_only_its_thread(rig):
    started = rig.now
    rig.opening(t3=True, phase_at=started)
    rig.tick()
    first, = rig.messages()
    assert first["targets"] == ["desk"] and first["speech"]["text"] == "I'll trace the first photo through the relay."
    assert first["speech"]["_thread"] == "a"
    assert first["replay"] is False and not rig.service.reply_windows.offers
    assert remote_relay.decide("desk " + json.dumps(first), rig.now, me="desk")[0]
    rig.opening("Another piece of commentary.", t3=True, phase_at=started)
    rig.tick()
    assert rig.messages() == [first]
    assert rig.service.policy.last is None and not rig.service.policy.deliveries
    rig.service.accept(dict(hook_event_name="Stop", _origin="desk", _thread="a", _spooled_at=rig.now,
                            last_assistant_message="Other result."))
    assert rig.messages() == [first]
    rig.service.accept(dict(hook_event_name="Stop", _origin="mac", _thread="a", _spooled_at=rig.now,
                            last_assistant_message="Edit verified."))
    assert rig.messages()[-1]["progress_key"] == first["speech"]["_progress_key"]
    rig.tick()
    assert len(rig.messages()) == 2


def test_final_between_follow_and_the_first_poll(rig):
    rig.opening()
    rig.service.accept(dict(hook_event_name="Stop", _origin="mac", _thread="a", _spooled_at=rig.now,
                            last_assistant_message="Already finished."))
    rig.tick(6)
    assert rig.messages() == []


def test_t3_thread_activity_neither_delays_nor_restarts_need_for_input(rig):
    started = rig.now
    rig.report(t3=True, phase="needs", phase_at=started)
    for _ in range(6):
        rig.tick()
        rig.report(t3=True, phase="needs", phase_at=started)
    only, = rig.messages()
    assert only["speech"]["text"] == "Codex needs your input."
    assert only["speech"]["_progress_until"] == started + key_updates.FRESH_SECONDS
    rig.report(t3=True, phase="needs", phase_at=started-300, revision="old-but-renamed")
    rig.tick(6)
    assert not any(msg.get("hook_event_name") == "PolicyProgress" for msg in rig.messages()[1:])


def test_disabling_voice_on_origin_retires_current_update(rig):
    rig.opening()
    rig.tick(6)
    rig.report(progress_eligible=False)
    rig.tick()
    progress, end = rig.messages()
    assert end["progress_key"] == progress["speech"]["_progress_key"]


def test_hub_consumes_its_progress_envelopes_without_adding_phone_history(rig):
    rig.opening()
    rig.tick(6)
    rig.report(phase="finished", revision="done")
    rig.tick()
    store.change(rig.root, "switch", "phone")
    for envelope in rig.messages():
        rig.service.accept(envelope)
    assert not rig.service.recent and not rig.service.pending
    assert not rig.service.reply_windows.offers and not rig.service.policy.deliveries


@pytest.mark.parametrize("provider", [True, False])
def test_lifecycle_and_routine_work_stay_quiet_without_public_opening(rig, provider):
    rig.report(t3=provider, milestone={"at": rig.now, "revision": "turn1", "text": "The edit failed."})
    rig.tick(6)
    assert rig.messages() == []


def test_question_followed_by_resumed_work_does_not_repeat_speech(rig):
    started = rig.now
    rig.opening(t3=True, phase_at=started)
    rig.tick()
    requested = rig.now
    rig.report(revision="ask1", phase="needs", phase_at=requested, t3=True)
    rig.tick(5)
    rig.opening(t3=True, phase_at=started)
    rig.tick()
    rig.report(revision="ask1", phase="needs", phase_at=requested, t3=True)
    rig.tick()
    rig.report(revision="ask2", phase="needs", phase_at=rig.now, t3=True)
    rig.tick(5)
    assert [m["speech"]["text"] for m in rig.messages() if "speech" in m] == [
        "I'll trace the first photo through the relay.", "Codex needs your input.", "Codex needs your input."]


def test_needs_input_that_resolves_quickly_does_not_speak(rig):
    started = rig.now
    rig.report(t3=True, phase_at=started)
    rig.tick()
    rig.report(t3=True, phase="needs", phase_at=rig.now, revision="ask")
    rig.tick()
    rig.report(t3=True, phase_at=started)
    rig.tick(5)
    assert rig.messages() == []


@pytest.mark.parametrize("age,late", [(60, 0), (20, 13)])
def test_late_first_comment_or_stale_delivery_stays_quiet(rig, age, late):
    started = rig.now
    rig.report(t3=True, phase_at=started)
    rig.tick(age - late)
    rig.opening(t3=True, phase_at=started)
    rig.tick(late + 1)
    assert rig.messages() == []


def test_following_mid_turn_never_plays_that_turns_opening(rig):
    rig.tick()
    rig.opening(t3=True, phase_at=rig.now-5)
    rig.tick()
    assert rig.messages() == []


def test_legacy_t3_activity_without_phase_start_cannot_revive_an_old_question(rig):
    rig.report(t3=True, phase="needs", revision="existing-question")
    rig.tick(6)
    assert rig.messages() == []


def test_opening_is_absent_from_thread_listing_and_activity(rig):
    rig.opening()
    rig.tick()
    for rows in (rig.service.inbox.listing("desk", {}), rig.service.inbox.recent_activity(None)):
        assert "I'll trace" not in json.dumps(rows)


@pytest.mark.parametrize("state", ["muted", "quiet", "old", "helper", "mismatch", "phone", "snoozed", "off"])
def test_lack_of_current_evidence_or_eligible_speaker_is_silent(rig, state):
    fields = {}
    if state == "muted":
        store.change(rig.root, "mute")
    elif state == "quiet":
        speech_policy.update(rig.root, {"rules": [dict(id="hold", match={}, action={"hold": True})]})
    elif state == "old":
        fields["at"] = rig.now - 120
    elif state == "helper":
        fields["parent"] = "other"
    elif state == "mismatch":
        fields.update(opening=dict(revision="other", at=rig.now, text="Retrying the edit."))
    elif state == "phone":
        store.change(rig.root, "switch", "phone")
    elif state == "snoozed":
        fields["snoozed_until"] = rig.now + 90
    elif state == "off":
        fields["progress_eligible"] = False
    rig.opening(**fields)
    rig.tick(6)
    assert rig.messages() == [] and not rig.service.pending


def test_disabling_follow_with_job_in_flight_only_retires_that_announcement(rig):
    rig.opening()
    rig.tick(6)
    first, = rig.messages()
    speech_policy.set_key_updates(rig.root, None)
    rig.tick()
    assert rig.messages()[-1]["progress_key"] == first["speech"]["_progress_key"]
    assert not (rig.root / "policy-active").exists()
