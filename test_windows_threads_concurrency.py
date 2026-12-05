"""Concurrency regressions for the thread composer's shared draft/pending registries.

The composer's state is shared and threaded in production: ``ComposerRow`` builds a
``threads.Composer`` backed by the controller-wide ``thread_drafts`` and
``thread_sends`` registries, the Tk main thread mutates them through
``SendController.edit``/``activate``/``finish``, and the single ``readers`` executor
thread mutates them through ``SendController.run`` -> ``Composer.send_text`` ->
``Composer.reconcile``. Two windows of the same thread (or one window after a
close/reopen) are *two* ``Composer``/``SendController`` pairs sharing the same two
registries, so the same keys can be read and written from different threads at once.

Three interleavings used to corrupt that state, all because the registries were plain
dicts with check-then-act mutations and no lock:

* Two overlapping activations of the same revision both read an empty pending slot,
  both minted an idempotency key, both ``POST /v1/tell`` - one submission, two sends.
* An edit landing between ``clear_submitted``'s revision compare and its ``pop`` was
  silently discarded, so a late acknowledgment could erase a newer draft (including
  identical text re-entered under a newer revision).
* A late/duplicate settlement of attempt A read the slot at revision A, then popped it
  after attempt B had moved the slot to revision B - clearing B's draft or reservation.

The fix makes each transition a single lock-held step (``ThreadDrafts``,
``PendingSends``) and reserves a send slot atomically via ``PendingSends.reserve``, so
overlapping activations see one stored key and reconcile instead of POSTing again. No
lock is ever held while the hub is contacted. These checks exercise the production
presenter and model with real threads, barriers, a gated synthetic receiver and a
controlled executor - no tkinter, ``thread_pages``, audio device, network or service.
"""
import hashlib
import threading
import time
from unittest.mock import Mock

from desktop.windows import thread_presenter, threads
from desktop.windows.delivery import DeliveryResult
from suite_support import WAIT_TIMEOUT, wait_until

KEY = "0123456789abcdef" * 2


def _proof(key):
    return hashlib.sha256(key.encode("ascii")).hexdigest()


def _receipt(key, outcome="delivered", origin="laptop", thread="t-1", route="tell"):
    return {"outcome": outcome, "code": "", "route": route, "origin": origin,
            "thread": thread, "keySha256": _proof(key)}


class GatedBackend:
    """A synthetic receiver whose ``tell`` can be held open, so a test can park one
    worker inside its send while a second worker (or the UI thread) races it."""

    def __init__(self, outcome="unknown"):
        self.outcome = outcome
        self.guard = threading.Lock()
        self.tell_calls = []
        self.receipt_calls = []
        self.tell_entered = threading.Event()
        self.release = threading.Event()

    def thread_access(self, origin, thread):
        return {"text": {"state": "ready"}}

    def tell(self, target, text, language=None, confirmed=False, receipt_key=None, cancellation=None):
        with self.guard:
            self.tell_calls.append((target, text, receipt_key))
        self.tell_entered.set()
        self.release.wait(timeout=WAIT_TIMEOUT)
        if self.outcome == "unknown":
            return {"status": "unknown"}
        return {"status": "delivered", "id": "x", "target": f"{target['origin']}/{target['thread']}"}

    def delivery_receipt(self, key):
        with self.guard:
            self.receipt_calls.append(key)
        return _receipt(key)


class CountingBackend:
    """A synthetic receiver that counts and keys every tell, replying delivered.

    Used to drive two queued ``SendController.run`` bodies in order, the way a
    ``ThreadPoolExecutor(max_workers=1)`` drains them, without any real threading.
    """

    def __init__(self):
        self.tell_calls = []
        self.receipt_calls = []

    def thread_access(self, origin, thread):
        return {"text": {"state": "ready"}}

    def tell(self, target, text, language=None, confirmed=False, receipt_key=None, cancellation=None):
        self.tell_calls.append((target, text, receipt_key))
        return {"status": "delivered", "id": "x", "target": f"{target['origin']}/{target['thread']}"}

    def delivery_receipt(self, key):
        self.receipt_calls.append(key)
        return _receipt(key)


# --------------------------------------------------------------------------- #
# Overlapping activation: one submission, one POST                              #
# --------------------------------------------------------------------------- #

def test_overlapping_activation_across_reopen_posts_once(monkeypatch):
    monkeypatch.setattr(threads, "token_hex", lambda n: KEY)
    backend = GatedBackend(outcome="unknown")   # first reply is lost after the hub accepts
    drafts = threads.ThreadDrafts()
    pending = threads.PendingSends()
    drafts.edit("laptop", "t-1", "hello")
    revision = drafts.revision("laptop", "t-1")

    # Close and reopen: two composers that share the controller's registries.
    first = threads.Composer(backend, "laptop", "t-1", drafts=drafts, pending=pending)
    reopened = threads.Composer(backend, "laptop", "t-1", drafts=drafts, pending=pending)

    gate = threading.Barrier(2)
    outcomes = []

    def activate(composer):
        gate.wait()
        outcomes.append(composer.send_text("hello", revision))

    workers = [threading.Thread(target=activate, args=(composer,))
               for composer in (first, reopened)]
    for worker in workers:
        worker.start()

    # Exactly one worker reserved the slot and is parked inside tell. The other
    # must have seen the reservation and reconciled instead of POSTing.
    wait_until(backend.tell_entered.is_set)
    wait_until(lambda: len(backend.receipt_calls) >= 1)

    backend.release.set()
    for worker in workers:
        worker.join(WAIT_TIMEOUT)

    assert not any(worker.is_alive() for worker in workers)
    assert len(backend.tell_calls) == 1          # one POST for the unresolved submission
    assert len(backend.receipt_calls) == 2       # the loser's reconcile + the winner's lost-reply read
    assert all(outcome.status == "delivered" for outcome in outcomes)
    assert drafts.text("laptop", "t-1") == ""
    assert pending.get("laptop", "t-1") is None


def test_reserve_is_atomic_under_concurrency():
    pending = threads.PendingSends()
    gate = threading.Barrier(8)
    results = []
    guard = threading.Lock()

    def worker(index):
        gate.wait()
        got = pending.reserve("laptop", "t-1", 7, f"key-{index}")
        with guard:
            results.append(got)

    workers = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(WAIT_TIMEOUT)

    # Exactly one caller claims the slot; every other caller gets the winner's key
    # back (the one to reconcile), so no second send is ever attempted.
    sends = [result for result in results if result.action == "send"]
    reconciles = [result for result in results if result.action == "reconcile"]
    assert len(sends) == 1
    assert len(reconciles) == 7
    assert len({result.key for result in reconciles}) == 1
    assert pending.get("laptop", "t-1") == (7, reconciles[0].key)


def test_reserve_reconciles_same_revision_and_claims_a_new_one():
    pending = threads.PendingSends()
    assert pending.reserve("laptop", "t-1", 1, KEY).action == "send"        # fresh claim
    second = pending.reserve("laptop", "t-1", 1, "second-key")
    assert second.action == "reconcile" and second.key == KEY               # same revision -> reconcile KEY
    assert pending.get("laptop", "t-1") == (1, KEY)                         # slot untouched
    assert pending.reserve("laptop", "t-1", 2, "next-key").action == "send"  # new revision -> fresh claim
    assert pending.get("laptop", "t-1") == (2, "next-key")


# --------------------------------------------------------------------------- #
# Queued settlement: two Send buttons, one single-worker executor, one POST      #
# --------------------------------------------------------------------------- #

def test_two_queued_activations_of_the_same_revision_post_once():
    """Two windows both freeze the same ``(text, revision)`` and queue their runs
    before the single-worker executor releases. The second queued run must share
    the settled submission, not POST a second tell with a fresh key."""
    backend = CountingBackend()
    drafts = threads.ThreadDrafts()
    pending = threads.PendingSends()

    first = thread_presenter.SendController(
        backend, "laptop", "t-1",
        composer=threads.Composer(backend, "laptop", "t-1", drafts=drafts, pending=pending))
    reopened = thread_presenter.SendController(
        backend, "laptop", "t-1",
        composer=threads.Composer(backend, "laptop", "t-1", drafts=drafts, pending=pending))

    # Both Send buttons are clicked before the executor drains, so both capture the
    # same revision (the draft text is unchanged between the two edits).
    activation_a = first.activate("hello")
    activation_b = reopened.activate("hello")
    assert activation_a["revision"] == activation_b["revision"]

    # A ThreadPoolExecutor(max_workers=1) releases the two runs in order.
    outcome_a = first.run(activation_a)
    outcome_b = reopened.run(activation_b)

    assert outcome_a.status == "delivered"
    assert outcome_b.status == "delivered"
    assert len(backend.tell_calls) == 1                          # the regression: was 2
    assert len({call[2] for call in backend.tell_calls}) == 1    # one submission, one key
    assert drafts.text("laptop", "t-1") == ""


def test_settled_submission_is_shared_not_reserved_again():
    pending = threads.PendingSends()
    assert pending.reserve("laptop", "t-1", 1, KEY).action == "send"
    assert pending.settle("laptop", "t-1", 1, DeliveryResult("delivered")) is True

    # A queued duplicate run for the same revision shares the settled outcome.
    again = pending.reserve("laptop", "t-1", 1, "fresh-key")
    assert again.action == "settled"
    assert again.outcome.status == "delivered"

    # A newer revision is a fresh submission, not the settled one.
    assert pending.reserve("laptop", "t-1", 2, "next-key").action == "send"


def test_explicit_resend_of_identical_text_is_a_new_submission():
    """Clearing then re-typing the same text bumps the revision, so it sends again."""
    backend = CountingBackend()
    drafts = threads.ThreadDrafts()
    pending = threads.PendingSends()
    composer = threads.Composer(backend, "laptop", "t-1", drafts=drafts, pending=pending)

    composer.edit("hello")
    first_revision = composer.revision
    assert composer.send_text("hello", first_revision).status == "delivered"
    assert drafts.text("laptop", "t-1") == ""

    composer.edit("")
    composer.edit("hello")
    second_revision = composer.revision
    assert second_revision != first_revision
    assert composer.send_text("hello", second_revision).status == "delivered"

    assert len(backend.tell_calls) == 2
    assert drafts.text("laptop", "t-1") == ""


def test_settled_retention_is_bounded_to_the_latest_per_thread():
    pending = threads.PendingSends()
    for revision in (1, 2, 3):
        assert pending.reserve("laptop", "t-1", revision, f"k-{revision}").action == "send"
        pending.settle("laptop", "t-1", revision, DeliveryResult("delivered"))

    # Only the latest completed submission is retained, never a per-send history.
    assert len(pending._settled) == 1
    assert pending._settled[("laptop", "t-1")][0] == 3


# --------------------------------------------------------------------------- #
# Edits during receipt completion survive, including identical text re-entered   #
# --------------------------------------------------------------------------- #

def test_edit_during_receipt_completion_survives_identical_reentry(monkeypatch):
    monkeypatch.setattr(threads, "token_hex", lambda n: KEY)
    backend = GatedBackend(outcome="delivered")
    controller = thread_presenter.SendController(backend, "laptop", "t-1")
    activation = controller.activate("hello")          # revision 1

    outcome_box = {}
    worker = threading.Thread(target=lambda: outcome_box.setdefault(
        "outcome", controller.run(activation)))
    worker.start()

    # The executor has reserved the attempt and is inside tell; the UI edits during
    # that gap: clear the field, then re-enter the identical text (a new revision).
    wait_until(backend.tell_entered.is_set)
    controller.edit("")
    controller.edit("hello")
    assert controller.revision == 3

    backend.release.set()
    worker.join(WAIT_TIMEOUT)

    assert not worker.is_alive()
    assert outcome_box["outcome"].status == "delivered"
    message, clear = controller.finish(activation, outcome_box["outcome"], entry_text="hello")
    assert clear is False                             # identical text re-entered is not erased
    assert message == "Message sent."
    assert controller.text == "hello"                 # the newer edit survives


# --------------------------------------------------------------------------- #
# Late duplicate settlement leaves the next submission intact                    #
# --------------------------------------------------------------------------- #

def test_late_duplicate_settlement_leaves_next_submission_intact(monkeypatch):
    monkeypatch.setattr(threads, "token_hex", lambda n: KEY)
    drafts = threads.ThreadDrafts()
    pending = threads.PendingSends()
    fake = Mock()
    fake.tell = Mock(return_value={"status": "delivered", "id": "x", "target": "laptop/t-1"})
    composer = threads.Composer(fake, "laptop", "t-1", drafts=drafts, pending=pending)

    # Submission A (revision 1) is sent and settled.
    composer.edit("first")
    revision_a = composer.revision
    assert composer.send_text("first", revision_a).status == "delivered"
    assert drafts.text("laptop", "t-1") == ""

    # Submission B (revision 2) is the next submission, reserved but not yet settled.
    composer.edit("second")
    revision_b = composer.revision
    pending.set("laptop", "t-1", revision_b, KEY)

    # A duplicate/late settlement of A arrives on a background thread.
    done = {}
    worker = threading.Thread(target=lambda: done.setdefault(
        "outcome", composer.reconcile(revision_a, DeliveryResult("delivered"))))
    worker.start()
    worker.join(WAIT_TIMEOUT)

    assert done["outcome"].status == "delivered"
    assert drafts.text("laptop", "t-1") == "second"      # B's draft survives
    assert pending.get("laptop", "t-1") == (revision_b, KEY)  # B's reservation survives


def test_clear_submitted_and_clear_settle_exactly_once_under_concurrency():
    drafts = threads.ThreadDrafts()
    drafts.edit("laptop", "t-1", "hello")               # revision 1
    pending = threads.PendingSends()
    pending.set("laptop", "t-1", 1, KEY)

    gate = threading.Barrier(8)
    draft_results = []
    pending_results = []
    guard = threading.Lock()

    def worker():
        gate.wait()
        cleared_draft = drafts.clear_submitted("laptop", "t-1", 1)
        cleared_pending = pending.clear("laptop", "t-1", 1)
        with guard:
            draft_results.append(cleared_draft)
            pending_results.append(cleared_pending)

    workers = [threading.Thread(target=worker) for _ in range(8)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(WAIT_TIMEOUT)

    # A matching-revision clear is a single atomic step: exactly one caller wins.
    assert draft_results.count(True) == 1
    assert pending_results.count(True) == 1
    assert drafts.text("laptop", "t-1") == ""
    assert pending.get("laptop", "t-1") is None


def test_contended_clear_never_drops_a_newer_edit():
    drafts = threads.ThreadDrafts()
    drafts.edit("laptop", "t-1", "seed")
    stop = threading.Event()
    state = {"writes": [], "cleared": []}
    guard = threading.Lock()

    def editor():
        n = 0
        while not stop.is_set():
            n += 1
            text = f"text-{n}"
            revision = drafts.edit("laptop", "t-1", text)
            with guard:
                state["writes"].append((revision, text))

    def settler():
        while not stop.is_set():
            revision = drafts.revision("laptop", "t-1")
            if revision and drafts.clear_submitted("laptop", "t-1", revision):
                with guard:
                    state["cleared"].append(revision)

    editor_thread = threading.Thread(target=editor)
    settler_thread = threading.Thread(target=settler)
    editor_thread.start()
    settler_thread.start()
    time.sleep(0.2)                 # a bounded window of genuine contention
    stop.set()
    editor_thread.join(WAIT_TIMEOUT)
    settler_thread.join(WAIT_TIMEOUT)

    with guard:
        newest_revision, newest_text = state["writes"][-1]
        cleared = list(state["cleared"])

    # The newest edit survives unless a clear matched its exact revision. The bug
    # is the inverse: a stale clear that slips between an older read and a newer
    # write leaves the draft empty without the newest revision ever being cleared.
    assert drafts.text("laptop", "t-1") == newest_text or newest_revision in cleared
