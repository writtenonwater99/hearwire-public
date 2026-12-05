"""Reading-position preservation and the single-flight load/refresh lifecycle.

The tray's ``open_thread`` page is a thin Tk shell; the decisions it makes live in
``desktop.windows.thread_presenter``, which imports no GUI toolkit or audio device.
These checks drive the *same* ``read_thread``, ``capture_anchor`` / ``restore_offset``
and ``ThreadRefresher`` the page uses, over scripted transcripts and injected
schedulers/submitters, so the Smart App Control restriction on this host never has
to be lifted.

Two behaviours are pinned down:

* A reading position is an *anchor* — a message identity plus a within-message
  offset, or "following the bottom" — not a fraction of the whole body. A fraction
  drifts the moment the transcript changes length, so it cannot keep the reader on
  the message they were actually reading. The identifier path disambiguates
  duplicate text; legacy history without identifiers falls back to its rendered
  content (bounded by the hub's history window).

* One guarded, single-flight loop runs the initial load *and* the reply polling,
  starting on entry, so a reply generated elsewhere appears before any local send;
  a send just asks for a coalesced immediate fetch. A mismatched session identity is
  never shown, read errors recover on the next poll, and every callback is dropped
  once the view is inactive.
"""
from unittest.mock import Mock

import pytest

from desktop.windows import thread_presenter
from desktop.windows.backend import BackendError


def msg(text, role="user", *, mid=None):
    message = {"role": role, "text": text}
    if mid is not None:
        message["id"] = mid
    return message


def hist(*messages):
    return thread_presenter.render_history(
        {"origin": "laptop", "thread": "t-1"}, list(messages))


def _message_at(transcript, offset):
    for frame in transcript.frames:
        if frame["start"] <= offset < frame["end"]:
            return frame["text"]
    return None


# --------------------------------------------------------------------------- #
# Rendering: identity and character spans                                       #
# --------------------------------------------------------------------------- #

def test_render_history_records_identity_and_spans():
    transcript = hist({"role": "user", "text": "hi", "id": "u1"},
                      {"role": "assistant", "text": "yo", "id": "a2"})
    assert transcript.body == "user: hi\n\nassistant: yo"
    assert [f["kind"] for f in transcript.frames] == ["id", "id"]
    assert [f["key"] for f in transcript.frames] == ["u1", "a2"]
    assert transcript.frames[0]["start"] == 0 and transcript.frames[0]["end"] == 8
    assert transcript.frames[1]["start"] == 10 and transcript.frames[1]["end"] == 23


def test_render_history_empty_transcript_is_explicit():
    transcript = hist()
    assert transcript.body == "No messages yet."
    assert transcript.frames == []


def test_legacy_messages_without_ids_fall_back_to_content():
    transcript = hist({"role": "user", "text": "apple"}, {"role": "user", "text": "banana"})
    assert [f["kind"] for f in transcript.frames] == ["text", "text"]
    assert transcript.frames[0]["key"] != transcript.frames[1]["key"]


# --------------------------------------------------------------------------- #
# Reading position: anchors survive changing history                           #
# --------------------------------------------------------------------------- #

def test_append_keeps_the_message_being_read():
    old = hist(msg("first", mid="a"), msg("second", mid="b"), msg("third", mid="c"))
    new = hist(msg("first", mid="a"), msg("second", mid="b"), msg("third", mid="c"),
               msg("fourth", mid="d"))

    anchor = thread_presenter.capture_anchor(old, old.frames[1]["start"], following=False)
    assert anchor == ("message", "id", "b", 0)
    assert thread_presenter.restore_offset(anchor, new) == new.frames[1]["start"]


@pytest.mark.parametrize("separator_offset", [0, 1])
def test_separator_keeps_next_message_in_view(separator_offset):
    old = hist(msg("first", mid="a"), msg("second", mid="b"), msg("third", mid="c"))
    new = hist(msg("second", mid="b"), msg("third", mid="c"), msg("reply", mid="d"))
    top = old.frames[0]["end"] + separator_offset
    anchor = thread_presenter.capture_anchor(old, top, following=False)
    assert thread_presenter.restore_offset(anchor, new) == new.frames[0]["start"]


def test_text_surface_restores_top_message_after_window_shift():
    old = hist(msg("first", mid="a"), msg("second", mid="b"))
    new = hist(msg("second", mid="b"), msg("reply", mid="c"))
    surface = Mock()
    surface.yview.return_value = (0.3, 0.7)
    surface.get.return_value = old.body[:old.frames[1]["start"] + 2]
    anchor = old.view_anchor(surface)
    surface.get.assert_called_once_with("1.0", "@0,0")
    new.restore_view(surface, anchor)
    surface.yview.assert_called_with("1.0 + 2 chars")
    surface.yview_moveto.assert_not_called()


def test_text_surface_follows_bottom_after_append():
    old = hist(msg("first"))
    new = hist(msg("first"), msg("reply"))
    surface = Mock()
    surface.yview.return_value = (0.4, 1.0)
    new.restore_view(surface, old.view_anchor(surface))
    surface.yview_moveto.assert_called_once_with(1.0)


def test_within_message_position_is_preserved():
    old = hist(msg("hello", mid="a"), msg("world", mid="b"))
    new = hist(msg("hello", mid="a"), msg("world", mid="b"), msg("tail", mid="c"))

    anchor = thread_presenter.capture_anchor(old, old.frames[1]["start"] + 3, following=False)
    assert anchor == ("message", "id", "b", 3)
    assert thread_presenter.restore_offset(anchor, new) == new.frames[1]["start"] + 3


def test_bounded_window_shift_keeps_the_message():
    old = hist(msg("m1", mid="1"), msg("m2", mid="2"), msg("m3", mid="3"))
    # The oldest aged out and a new one arrived: the same message is now first.
    new = hist(msg("m2", mid="2"), msg("m3", mid="3"), msg("m4", mid="4"))

    anchor = thread_presenter.capture_anchor(old, old.frames[1]["start"], following=False)
    assert anchor == ("message", "id", "2", 0)
    assert thread_presenter.restore_offset(anchor, new) == new.frames[0]["start"]


def test_oldest_message_aging_out_pins_to_the_new_top():
    old = hist(msg("m1", mid="1"), msg("m2", mid="2"), msg("m3", mid="3"))
    new = hist(msg("m2", mid="2"), msg("m3", mid="3"), msg("m4", mid="4"))

    anchor = thread_presenter.capture_anchor(old, old.frames[0]["start"], following=False)
    assert anchor == ("message", "id", "1", 0)
    # "m1" is gone from the bounded window: pin to the new oldest, not empty space.
    assert thread_presenter.restore_offset(anchor, new) == new.frames[0]["start"]


def test_following_the_bottom_keeps_following():
    old = hist(msg("a", mid="1"), msg("b", mid="2"))
    new = hist(msg("b", mid="2"), msg("c", mid="3"), msg("d", mid="4"))
    assert thread_presenter.restore_offset(("bottom",), new) == len(new.body)


def test_duplicate_text_is_distinguished_by_identifier():
    old = hist(msg("dup", mid="x"), msg("dup", mid="y"))
    new = hist(msg("dup", mid="x"), msg("dup", mid="y"), msg("tail", mid="z"))

    anchor = thread_presenter.capture_anchor(old, old.frames[1]["start"], following=False)
    assert anchor == ("message", "id", "y", 0)
    assert thread_presenter.restore_offset(anchor, new) == new.frames[1]["start"]


def test_legacy_history_without_ids_matches_by_content():
    old = hist(msg("apple"), msg("banana"))
    new = hist(msg("apple"), msg("banana"), msg("cherry"))

    anchor = thread_presenter.capture_anchor(old, old.frames[1]["start"], following=False)
    assert anchor[0] == "message" and anchor[1] == "text"
    assert thread_presenter.restore_offset(anchor, new) == new.frames[1]["start"]


def test_legacy_duplicate_text_without_ids_is_deterministically_first():
    # Without identifiers two identical messages share a content key; the restore
    # is deterministic (first match) but cannot tell them apart. The identifier
    # path above is what disambiguates once the hub stamps an id.
    old = hist(msg("dup"), msg("dup"))
    new = hist(msg("dup"), msg("dup"), msg("tail"))

    anchor = thread_presenter.capture_anchor(old, old.frames[1]["start"], following=False)
    assert thread_presenter.restore_offset(anchor, new) == new.frames[0]["start"]


def test_anchor_survives_reopen_after_the_transcript_changed():
    old = hist(msg("one", mid="1"), msg("two", mid="2"))
    anchor = thread_presenter.capture_anchor(old, old.frames[1]["start"], following=False)
    # Reopen later, once an extra message has arrived.
    reopened = hist(msg("one", mid="1"), msg("two", mid="2"), msg("three", mid="3"))
    assert thread_presenter.restore_offset(anchor, reopened) == reopened.frames[1]["start"]


def test_older_fraction_logic_drifts_off_the_anchored_message():
    # A yview fraction is a ratio of the whole body, so it is only valid for the
    # body it was read from. The old rule restores the same fraction into a longer
    # body, which lands on a different message; the identity anchor does not drift.
    old = hist(msg("AA", mid="a"), msg("BB", mid="b"), msg("CC", mid="c"))
    new = hist(msg("AA", mid="a"), msg("BB", mid="b"), msg("CC", mid="c"),
               msg("C" * 40, mid="d"))

    top = old.frames[1]["start"]               # the reader is on "BB"
    fraction = top / len(old.body)
    restored_fraction = thread_presenter.scroll_target((fraction, fraction))
    assert restored_fraction == fraction        # the old rule keeps the fraction

    anchor = thread_presenter.capture_anchor(old, top, following=False)
    identity_offset = thread_presenter.restore_offset(anchor, new)
    fraction_offset = round(restored_fraction * len(new.body))

    assert _message_at(new, identity_offset) == "user: BB"
    assert _message_at(new, fraction_offset) != "user: BB"


# --------------------------------------------------------------------------- #
# Lifecycle: one guarded single-flight load/refresh loop                       #
# --------------------------------------------------------------------------- #

class FakeScheduler:
    def __init__(self):
        self.timers = []          # (token, delay, callback)
        self.cancelled = []

    def schedule(self, delay, callback):
        token = object()
        self.timers.append((token, delay, callback))
        return token

    def cancel(self, token):
        self.cancelled.append(token)

    def fire_next(self):
        _token, _delay, callback = self.timers.pop(0)
        return callback()


class FakeSubmitter:
    def __init__(self):
        self.calls = []           # each: (blocking_fn, ok, fail)

    def submit(self, fn, ok, fail):
        self.calls.append((fn, ok, fail))

    def complete(self, index, *, body=None, error=None):
        fn, ok, fail = self.calls[index]
        if error is not None:
            fail(error)
        elif body is not None:
            ok(body)
        else:
            try:
                ok(fn())
            except Exception as exc:
                fail(exc)


class ScriptedBackend:
    """Returns the real ``read_thread`` path, scripted per-read message lists."""
    def __init__(self, *histories):
        self.histories = list(histories)
        self.thread_calls = []

    def thread(self, origin, thread):
        self.thread_calls.append((origin, thread))
        messages = self.histories.pop(0) if len(self.histories) > 1 else self.histories[0]
        return {"session": {"origin": origin, "thread": thread}, "messages": messages}


def _refresher(backend, renders, errors, alive, scheduler, submitter, **kw):
    return thread_presenter.ThreadRefresher(
        backend, "laptop", "t-1",
        schedule=scheduler.schedule, cancel=scheduler.cancel,
        submit=submitter.submit, alive=alive, render=renders.append,
        on_error=errors.append, **kw)


def test_entry_poll_shows_a_reply_generated_elsewhere_without_a_local_send():
    backend = ScriptedBackend(
        [msg("ask")],
        [msg("ask"), msg("answer", role="assistant")],
    )
    renders, errors = [], []
    scheduler, submitter = FakeScheduler(), FakeSubmitter()
    refresher = _refresher(backend, renders, errors, lambda: True, scheduler, submitter)

    refresher.start(immediate=True)          # thread entry: initial load + armed timer
    submitter.complete(0)
    assert [t.body for t in renders] == ["user: ask"]

    scheduler.fire_next()                    # a later poll, no local send at all
    submitter.complete(1)
    assert renders[-1].body == "user: ask\n\nassistant: answer"
    assert errors == []


def test_repeated_send_requests_coalesce_into_one_trailing_fetch():
    backend = ScriptedBackend([msg("a")], [msg("a"), msg("b")])
    renders, errors = [], []
    scheduler, submitter = FakeScheduler(), FakeSubmitter()
    refresher = _refresher(backend, renders, errors, lambda: True, scheduler, submitter)

    refresher.start(immediate=True)          # initial load now in flight
    assert len(submitter.calls) == 1
    refresher.refresh_now()                  # send #1 while the load runs
    refresher.refresh_now()                  # send #2 while the load runs
    assert len(submitter.calls) == 1         # no parallel fetches

    submitter.complete(0)                    # the load lands
    assert len(submitter.calls) == 2         # exactly one trailing fetch

    submitter.complete(1)
    assert len(submitter.calls) == 2         # and nothing further


def test_refresh_now_after_the_initial_load_runs_a_single_fetch():
    backend = ScriptedBackend([msg("a")], [msg("a"), msg("b")])
    renders, errors = [], []
    scheduler, submitter = FakeScheduler(), FakeSubmitter()
    refresher = _refresher(backend, renders, errors, lambda: True, scheduler, submitter)

    refresher.start(immediate=True)
    submitter.complete(0)
    refresher.refresh_now()                  # a send after the load settled
    assert len(submitter.calls) == 2
    submitter.complete(1)
    assert len(submitter.calls) == 2


def test_mismatched_session_identity_is_rejected_and_not_rendered():
    backend = Mock()
    backend.thread = Mock(return_value={"session": {"origin": "mac", "thread": "t-9"},
                                        "messages": [{"role": "user", "text": "hi"}]})
    renders, errors = [], []
    scheduler, submitter = FakeScheduler(), FakeSubmitter()
    refresher = _refresher(backend, renders, errors, lambda: True, scheduler, submitter)

    refresher.start(immediate=True)
    submitter.complete(0)                    # read_thread raises inside the worker
    assert renders == []
    assert len(errors) == 1 and isinstance(errors[0], BackendError)


def test_read_thread_rejects_a_mismatched_session_identity_directly():
    backend = Mock()
    backend.thread = Mock(return_value={"session": {"origin": "mac", "thread": "t-9"},
                                        "messages": [{"role": "user", "text": "hi"}]})
    with pytest.raises(BackendError, match="different thread"):
        thread_presenter.read_thread(backend, "laptop", "t-1")


def test_read_error_recovers_on_the_next_poll():
    backend = ScriptedBackend([msg("a")])
    state = {"calls": 0}

    def flaky(backend, origin, thread):
        state["calls"] += 1
        if state["calls"] == 1:
            raise BackendError("connection lost")
        return thread_presenter.read_thread(backend, origin, thread)

    renders, errors = [], []
    scheduler, submitter = FakeScheduler(), FakeSubmitter()
    refresher = _refresher(backend, renders, errors, lambda: True, scheduler, submitter,
                           transcript=flaky)

    refresher.start(immediate=True)
    submitter.complete(0)                    # first read fails
    assert renders == [] and len(errors) == 1

    scheduler.fire_next()
    submitter.complete(1)                    # the next poll succeeds
    assert renders[-1].body == "user: a"


def test_inactive_view_drops_render_and_error_callbacks():
    backend = ScriptedBackend([msg("a")])
    renders, errors = [], []
    state = {"alive": True}
    scheduler, submitter = FakeScheduler(), FakeSubmitter()
    refresher = _refresher(backend, renders, errors, lambda: state["alive"], scheduler, submitter)

    refresher.start(immediate=True)
    state["alive"] = False                   # window closed / pairing replaced
    submitter.complete(0, error=BackendError("gone"))
    assert renders == [] and errors == []
