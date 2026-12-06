"""The two Windows thread-view fixes, driven through the production presenters.

``thread_pages.py`` is a thin Tk shell; every decision lives in
``desktop.windows.thread_presenter``, which imports no GUI toolkit or audio
device. These checks instantiate the *same* ``SendController`` and
``ThreadRefresher`` the widgets use, and inject a fake backend, scheduler and
receiver, so the exact callbacks the tray runs are what is exercised here —
without loading ``tkinter``, ``thread_pages`` or anything Smart App Control
restricts on this host.

Two production-timing defects are pinned down:

* Send freezes ``(text, revision, target)`` at the click, so an edit typed or
  pasted during the asynchronous access check neither changes what is submitted
  nor is erased by a late acknowledgment — including identical text re-entered
  under a newer revision.
* An open thread polls its transcript with a coalescing single-flight loop that
  stops on close or pairing replacement, never renders a stale or duplicate body,
  and keeps a scrolled-up reader anchored while a follower stays on the newest
  message.
"""
from unittest.mock import Mock

from desktop.windows import thread_presenter, threads
from desktop.windows.backend import BackendError
from desktop.windows.delivery import DeliveryResult

# --------------------------------------------------------------------------- #
# Send flow: freeze the activation, never send or erase a later edit           #
# --------------------------------------------------------------------------- #

def _delivered_backend():
    backend = Mock()
    backend.thread_access = Mock(return_value={"text": {"state": "ready"}})
    backend.tell = Mock(return_value={"status": "delivered", "id": "x", "target": "laptop/t-1"})
    return backend


def _unknown_backend():
    backend = Mock()
    backend.thread_access = Mock(return_value={"text": {"state": "ready"}})
    backend.tell = Mock(return_value={"status": "unknown"})
    backend.delivery_receipt = Mock(side_effect=BackendError("timeout"))
    return backend


def _sent_text(backend):
    return backend.tell.call_args.args[1]


def test_edit_during_access_check_does_not_change_what_is_sent():
    backend = _delivered_backend()
    controller = thread_presenter.SendController(backend, "laptop", "t-1")
    activation = controller.activate("hello")
    # The user keeps typing while the access check is in flight.
    controller.edit("hello world")
    outcome = controller.run(activation)
    assert outcome.status == "delivered"
    assert _sent_text(backend) == "hello"          # the frozen text, not the later edit


def test_late_success_does_not_erase_a_newer_edit():
    backend = _delivered_backend()
    controller = thread_presenter.SendController(backend, "laptop", "t-1")
    activation = controller.activate("hello")
    controller.edit("hello world")                  # newer edit during the gap
    controller.run(activation)
    message, clear = controller.finish(activation, DeliveryResult("delivered"),
                                       entry_text="hello world")
    assert clear is False
    assert message == "Message sent."
    assert controller.text == "hello world"         # the newer edit survives


def test_identical_text_reentered_under_a_new_revision_is_not_erased():
    backend = _delivered_backend()
    controller = thread_presenter.SendController(backend, "laptop", "t-1")
    activation = controller.activate("hello")       # revision 1
    controller.edit("")                             # revision 2 (cleared)
    controller.edit("hello")                        # revision 3 (re-entered)
    controller.run(activation)
    message, clear = controller.finish(activation, DeliveryResult("delivered"),
                                       entry_text="hello")
    # The entry text matches, but the revision does not: keep it.
    assert clear is False
    assert controller.text == "hello"


def test_no_edit_during_the_gap_clears_the_field():
    backend = _delivered_backend()
    controller = thread_presenter.SendController(backend, "laptop", "t-1")
    activation = controller.activate("hello")
    controller.run(activation)
    message, clear = controller.finish(activation, DeliveryResult("delivered"),
                                       entry_text="hello")
    assert clear is True
    assert message == "Message sent."
    assert controller.text == ""


def test_paste_is_tracked_and_sent_as_the_activation_text():
    backend = _delivered_backend()
    controller = thread_presenter.SendController(backend, "laptop", "t-1")
    # A non-keyboard edit arrives through the same edit callback the <<Paste>>
    # binding uses; the model must mirror the field, not only typed keys.
    controller.edit("pasted reply")
    activation = controller.activate(controller.text)
    controller.run(activation)
    assert _sent_text(backend) == "pasted reply"
    assert controller.text == ""


def test_empty_activation_sends_nothing():
    backend = _delivered_backend()
    controller = thread_presenter.SendController(backend, "laptop", "t-1")
    assert controller.activate("") is None
    assert controller.activate("   ") is None
    assert not backend.tell.called


def test_unknown_outcome_keeps_the_draft_and_pending_attempt():
    backend = _unknown_backend()
    controller = thread_presenter.SendController(backend, "laptop", "t-1")
    activation = controller.activate("draft")
    outcome = controller.run(activation)
    assert outcome.status == "unknown"
    message, clear = controller.finish(activation, outcome, entry_text="draft")
    assert clear is False
    assert message == "Delivery unconfirmed. Check the agent before sending again."
    assert controller.text == "draft"               # kept for a reconciled retry
    assert controller.composer.pending.get("laptop", "t-1") is not None


def test_unavailable_destination_refuses_without_sending():
    backend = Mock()
    backend.thread_access = Mock(return_value={"text": {"state": "unsupported"}})
    controller = thread_presenter.SendController(backend, "laptop", "t-1")
    activation = controller.activate("hello")
    outcome = controller.run(activation)
    assert outcome.status == "refused" and outcome.code == "thread_unavailable"
    message, clear = controller.finish(activation, outcome, entry_text="hello")
    assert clear is False
    assert message == "This thread cannot receive text from this PC."
    assert not backend.tell.called
    assert controller.text == "hello"               # draft kept


def test_scoped_text_is_exposed_accurately_per_thread():
    backend = _delivered_backend()
    a = thread_presenter.SendController(backend, "laptop", "t-1")
    b = thread_presenter.SendController(backend, "mac", "t-2")
    a.edit("to A")
    b.edit("to B")
    assert a.text == "to A"
    assert b.text == "to B"
    assert a.composer.visible_destination == {"origin": "laptop", "thread": "t-1"}


# --------------------------------------------------------------------------- #
# Refresh loop: coalescing, lifetime, destination, reply arrival, anchor       #
# --------------------------------------------------------------------------- #

class FakeScheduler:
    def __init__(self):
        self.timers = []          # (token, delay, callback) in schedule order
        self.cancelled = []

    def schedule(self, delay, callback):
        token = object()
        self.timers.append((token, delay, callback))
        return token

    def cancel(self, token):
        self.cancelled.append(token)

    def fire_next(self):
        token, _delay, callback = self.timers.pop(0)
        return callback()


class FakeSubmitter:
    def __init__(self):
        self.calls = []           # each: (blocking_fn, ok, fail)

    def submit(self, fn, ok, fail):
        self.calls.append((fn, ok, fail))

    def complete(self, index, body=None):
        fn, ok, _fail = self.calls[index]
        ok(body if body is not None else fn())


class ScriptedBackend:
    """Returns the real ``transcript_body`` path, scripted message lists."""
    def __init__(self, *bodies):
        self.bodies = list(bodies)
        self.thread_calls = []

    def thread(self, origin, thread):
        self.thread_calls.append((origin, thread))
        messages = self.bodies.pop(0) if len(self.bodies) > 1 else self.bodies[0]
        return {"session": {"origin": origin, "thread": thread}, "messages": messages}


def _refresher(backend, renders, alive, scheduler, submitter, transcript=threads.transcript_body):
    return thread_presenter.ThreadRefresher(
        backend, "laptop", "t-1",
        schedule=scheduler.schedule, cancel=scheduler.cancel,
        submit=submitter.submit, alive=alive, render=renders.append,
        transcript=transcript)


def test_refresh_coalesces_a_tick_that_lands_during_a_fetch():
    backend = ScriptedBackend(
        [{"role": "user", "text": "first"}],
        [{"role": "user", "text": "second"}],
    )
    renders, scheduler, submitter = [], FakeScheduler(), FakeSubmitter()
    refresher = _refresher(backend, renders, lambda: True, scheduler, submitter)

    refresher.start(immediate=True)             # fetch #1 in flight, timer armed
    assert len(submitter.calls) == 1

    scheduler.fire_next()                        # timer fires while #1 is running
    assert len(submitter.calls) == 1             # coalesced, not a parallel fetch

    submitter.complete(0)                        # #1 lands: renders, then the trailing fetch
    assert renders == ["user: first"]
    assert len(submitter.calls) == 2             # exactly one trailing fetch, not two

    submitter.complete(1)
    assert renders == ["user: first", "user: second"]


def test_refresh_uses_the_constructed_destination():
    backend = ScriptedBackend([{"role": "user", "text": "hi"}])
    renders, scheduler, submitter = [], FakeScheduler(), FakeSubmitter()
    refresher = _refresher(backend, renders, lambda: True, scheduler, submitter)
    refresher.start(immediate=True)
    submitter.complete(0)
    assert backend.thread_calls == [("laptop", "t-1")]
    assert renders == ["user: hi"]


def test_refresh_drops_a_reply_that_lands_after_the_window_is_gone():
    backend = ScriptedBackend([{"role": "user", "text": "hi"}])
    renders, scheduler, submitter = [], FakeScheduler(), FakeSubmitter()
    state = {"alive": True}
    refresher = _refresher(backend, renders, lambda: state["alive"], scheduler, submitter)
    refresher.start(immediate=True)
    state["alive"] = False                       # window closed / pairing replaced
    submitter.complete(0)
    assert renders == []                         # nothing drawn after death
    refresher.stop()
    assert scheduler.cancelled, "stop must cancel the armed timer"


def test_refresh_stop_ignores_inflight_and_future_ticks():
    backend = ScriptedBackend([{"role": "user", "text": "hi"}])
    renders, scheduler, submitter = [], FakeScheduler(), FakeSubmitter()
    refresher = _refresher(backend, renders, lambda: True, scheduler, submitter)
    refresher.start(immediate=True)
    refresher.stop()
    submitter.complete(0)                        # in-flight reply after stop
    assert renders == []
    assert len(submitter.calls) == 1             # no further fetch was scheduled


def test_refresh_renders_a_reply_when_it_arrives():
    backend = ScriptedBackend(
        [{"role": "user", "text": "show the totals"}],
        [{"role": "user", "text": "show the totals"},
         {"role": "assistant", "text": "Totals are off by a cent."}],
    )
    renders, scheduler, submitter = [], FakeScheduler(), FakeSubmitter()
    refresher = _refresher(backend, renders, lambda: True, scheduler, submitter)
    refresher.start(immediate=True)
    submitter.complete(0)
    scheduler.fire_next()                        # next poll
    submitter.complete(1)
    assert renders == [
        "user: show the totals",
        "user: show the totals\n\nassistant: Totals are off by a cent.",
    ]


def test_scroll_target_keeps_a_reader_anchored_and_a_follower_at_the_end():
    assert thread_presenter.scroll_target((0.4, 0.6)) == 0.4   # scrolled up: keep place
    assert thread_presenter.scroll_target((0.0, 0.5)) == 0.0   # at the very top
    assert thread_presenter.scroll_target((0.9, 1.0)) == 1.0   # following: newest visible


# --------------------------------------------------------------------------- #
# Unread signal and the open-time access probe                                #
# --------------------------------------------------------------------------- #

def _transcript(*texts):
    return thread_presenter.render_history(
        {"origin": "laptop", "thread": "t-1"},
        [{"role": "user", "text": t, "id": f"m{i}"} for i, t in enumerate(texts)])


def test_unread_count_counts_only_messages_not_already_seen():
    previous = _transcript("one", "two")
    current = _transcript("one", "two", "three")
    assert thread_presenter.unread_count(previous, current) == 1
    assert thread_presenter.unread_count(None, current) == 0       # fresh open: no cue
    assert thread_presenter.unread_count(current, current) == 0


def test_unread_count_is_identity_based_across_an_aged_out_window():
    def with_ids(*pairs):
        return thread_presenter.render_history(
            {"origin": "laptop", "thread": "t-1"},
            [{"role": "user", "text": text, "id": mid} for text, mid in pairs])

    previous = with_ids(("one", "m0"), ("two", "m1"), ("three", "m2"))
    current = with_ids(("two", "m1"), ("three", "m2"), ("four", "m3"))   # "one" aged out
    assert thread_presenter.unread_count(previous, current) == 1          # only "four" is new


def test_access_note_reports_readiness_and_failures():
    ready = Mock()
    ready.thread_access = Mock(return_value={"text": {"state": "ready"}})
    assert thread_presenter.access_note(ready, "laptop", "t-1") == ""

    readonly = Mock()
    readonly.thread_access = Mock(return_value={"text": {"state": "unsupported"}})
    assert thread_presenter.access_note(readonly, "laptop", "t-1") == \
        "This thread cannot receive text from this PC."

    broken = Mock()
    broken.thread_access = Mock(side_effect=BackendError("gone"))
    assert thread_presenter.access_note(broken, "laptop", "t-1") == \
        "This thread's access could not be checked."


def test_hidden_thread_cancels_polling_and_refreshes_when_mapped_again():
    backend = ScriptedBackend([{"role": "user", "text": "first"}])
    renders, scheduler, submitter = [], FakeScheduler(), FakeSubmitter()
    refresher = _refresher(backend, renders, lambda: True, scheduler, submitter)
    refresher.start(immediate=True)
    refresher.pause()
    refresher.refresh_now()
    assert scheduler.cancelled and len(submitter.calls) == 1
    submitter.complete(0)
    assert len(submitter.calls) == 1
    refresher.start(immediate=True)
    assert len(submitter.calls) == 2
