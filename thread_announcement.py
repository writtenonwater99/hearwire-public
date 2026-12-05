"""What a listener hears when a thread's turn changes state (agent-agnostic).

A port of T3's ``threadActivityAnnouncement.ts`` (``nextThreadAnnouncement``,
``announcedRun``, ``runOutcomeText``) and the status words of ``threadStatus.ts``.
The first snapshot of a thread is a silent baseline, so opening, following or
switching to a thread never replays what already happened. A queued message
cancelled before it ran is not the turn's ending: the turn ended however the
last run that did run ended.

Snapshots are plain dicts: ``status`` ("working" | "approval" | "input" | "idle"),
``request_id``, ``run_id`` and ``run_status`` (T3 run status or None).
Memory is a dict: ``snapshot``, ``turn_run_id`` (a run id, "unknown" or None),
``settled_run_id`` and ``idle_run_id``.
"""

STATUS_TEXT = dict(working="Working", approval="Needs approval", input="Needs your input",
                   done="Done", failed="Failed", stopped="Stopped")

ACTIVE_RUN_STATUSES = frozenset(("preparing", "starting", "running", "waiting"))
STARTING_RUN_STATUSES = frozenset(("queued", "preparing", "starting"))
UNKNOWN = "unknown"


def run_outcome_text(status):
    if status == "completed":
        return STATUS_TEXT["done"]
    if status == "failed":
        return STATUS_TEXT["failed"]
    if status in ("interrupted", "cancelled"):
        return STATUS_TEXT["stopped"]
    return None


def latest_executed_run(runs):
    """The newest run that actually ran: queued runs and never-started cancellations are skipped.

    ``runs`` are dicts with ``run_id``, ``status``, ``started_at`` and ``ordinal`` (or input order)."""
    latest = None
    for index, run in enumerate(runs):
        if run.get("status") == "queued":
            continue
        if run.get("status") == "cancelled" and run.get("started_at") is None:
            continue
        rank = run.get("ordinal", index)
        if latest is None or rank >= latest[0]:
            latest = rank, run
    return latest[1] if latest else None


def announced_run(activity_run, runs=()):
    """A queued message cancelled before it started keeps its place in line, so it shows up as the
    thread's latest run. It never ran, so the turn ended however the last run that did ran."""
    if (activity_run is None or activity_run.get("status") != "cancelled"
            or activity_run.get("started_at") is not None):
        return activity_run
    run = latest_executed_run(runs)
    return None if run is None else dict(run_id=run["run_id"], status=run["status"])


def next_thread_announcement(previous, snapshot):
    """Return (memory, announcement or None) for the next activity snapshot of one thread."""
    status, run_id, run_status = snapshot["status"], snapshot.get("run_id"), snapshot.get("run_status")
    idle = status == "idle"
    # A run still starting up while the thread looks idle (a queued message, a resume)
    # is the next turn's, not a leftover from the last one.
    if idle and run_status not in STARTING_RUN_STATUSES:
        idle_run_id = run_id
    else:
        idle_run_id = previous["idle_run_id"] if previous else None
    # A run doing new work; the run left over from the last turn doesn't count.
    new_run_id = run_id if (not idle and run_status in ACTIVE_RUN_STATUSES and run_id != idle_run_id) else None

    if previous is None:
        return dict(snapshot=snapshot, turn_run_id=None if idle else (new_run_id or UNKNOWN),
                    settled_run_id=run_id if run_outcome_text(run_status) else None,
                    idle_run_id=idle_run_id), None
    memory = dict(previous, snapshot=snapshot, idle_run_id=idle_run_id)
    turn_run_id = previous["turn_run_id"]
    before = previous["snapshot"]

    if not idle:
        # A turn is tied to its run as soon as one appears; only another run taking
        # over (a queued message starting) is a new turn.
        turn_started = turn_run_id is None or (
            new_run_id is not None and turn_run_id != UNKNOWN and new_run_id != turn_run_id)
        next_turn = (new_run_id or UNKNOWN) if (turn_started or turn_run_id == UNKNOWN) else turn_run_id
        if status == "approval":
            same = before["status"] == "approval" and before.get("request_id") == snapshot.get("request_id")
            text = None if same else STATUS_TEXT["approval"]
        elif status == "input":
            same = before["status"] == "input" and before.get("request_id") == snapshot.get("request_id")
            text = None if same else STATUS_TEXT["input"]
        else:
            text = STATUS_TEXT["working"] if turn_started else None
        return dict(memory, turn_run_id=next_turn), text

    # Work can stop a moment before the run settles; the ending waits for the run.
    outcome = run_outcome_text(run_status)
    if turn_run_id is None:
        # A run that settled unseen is history too, or the next failed send would claim it.
        settled = previous["settled_run_id"] if outcome is None else run_id
        return dict(memory, settled_run_id=settled), None
    if run_status == "rolled_back":
        return dict(memory, turn_run_id=None, settled_run_id=run_id), None
    if outcome is None:
        return memory, None
    # Work stopped without a new run, e.g. a send that failed; the retry is a new turn.
    if run_id == previous["settled_run_id"]:
        return dict(memory, turn_run_id=None), None
    # The last turn's run settling while this turn waits for its own run is not this turn's ending.
    if turn_run_id == UNKNOWN and run_id == previous["idle_run_id"]:
        return dict(memory, settled_run_id=run_id), None
    return dict(memory, turn_run_id=None, settled_run_id=run_id), outcome
