"""Thread list, history, composer and receipt-scoped text delivery for the Windows tray.

These are the UI-independent parts of the first desktop milestone: a searchable
recent-thread list whose rows keep distinct labels even when titles collide, a
readable history, and a text composer whose draft is scoped to one thread and
cleared only after the submitted revision is acknowledged.

Nothing here imports a GUI toolkit or an audio device, so the model and the
scoped backend it drives can be verified without loading the tray modules that
Smart App Control restricts on this host.
"""
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from secrets import token_hex
from threading import Lock
import time

from .backend import BackendError, StartRefused
from .delivery import DeliveryResult, UNKNOWN, direct_result, receipt_result, started_destination
from .presentation import plain

SETTLED = ("delivered", "queued", "settled")

# The archive filter picker's display label mapped to the wire value the hub's
# /v1/threads route expects. The picker must never hand the capitalized label to
# ``backend.history``: it validates strictly against the lowercase wire values.
ARCHIVE_FILTERS = (("Active", "active"), ("Archived", "archived"), ("All", "all"))
ALL_DEVICES_ORIGIN = "__all__"


def is_subagent_row(row):
    """True when ``row`` represents a delegated child / subagent thread."""
    if not isinstance(row, dict):
        return False
    if row.get("parent") or row.get("parent_thread") or row.get("parentThreadId"):
        return True
    if type(row.get("subagent")) is bool:
        return row["subagent"]
    tid = str(row.get("thread") or "").lower()
    return ("delegated-task" in tid or "remote-delegate" in tid or tid.startswith("mcp:launch:"))


def is_delegated_row(row):
    """True for a thread an agent spawned: ``subagent`` is True or a parent is named.

    Needs attention (the Windows "Needs you") leaves these out; Threads still lists them.
    """
    if not isinstance(row, dict):
        return False
    if row.get("subagent") is True:
        return True
    return any(isinstance(row.get(key), str) and row[key].strip()
               for key in ("parent", "parent_thread", "parentThreadId"))


def needs_you_rows(rows):
    """Needs attention and Snoozed rows without delegated/subagent threads (Mac Build 41 parity)."""
    return [row for row in rows or () if not is_delegated_row(row)]


def delegated_keys(rows):
    """``(origin, thread)`` of every delegated row, so approvals from them can be matched."""
    return {thread_key(row) for row in rows or ()
            if is_delegated_row(row) and isinstance(row.get("origin"), str) and isinstance(row.get("thread"), str)}


def needs_you_approvals(requests, delegated=()):
    """Approval requests that belong on Needs you: none from a delegated/subagent thread."""
    delegated = {(origin, thread.removeprefix("t3:")) for origin, thread in delegated}
    kept = []
    for request in requests or ():
        if not isinstance(request, dict) or is_delegated_row(request):
            continue
        origin = request.get("origin")
        identities = (value.removeprefix("t3:") for key in ("thread", "session")
                      if isinstance((value := request.get(key)), str))
        if any(identity.lower().startswith(("thread:delegated-task:", "thread:subagent:"))
               or isinstance(origin, str) and (origin, identity) in delegated for identity in identities):
            continue
        kept.append(request)
    return tuple(kept)


def picker_origins(origins):
    """Prepend 'All devices' when multiple permitted machines are available."""
    items = list(origins or [])
    if len(items) > 1:
        return [{"origin": ALL_DEVICES_ORIGIN, "name": "All devices"}, *items]
    return items


def partition_rows(rows, *, show_subagents=False):
    """Filter subagents (unless ``show_subagents``) and split into ``(pinned, regular, subagent_count)``."""
    subagent_count = sum(1 for row in rows if is_subagent_row(row))
    kept = list(rows) if show_subagents else [row for row in rows if not is_subagent_row(row)]
    pinned = [row for row in kept if row.get("pinned") is True]
    regular = [row for row in kept if row.get("pinned") is not True]
    return pinned, regular, subagent_count


def thread_key(row):
    """The one identity that survives a title change."""
    return row["origin"], row["thread"]


def thread_title(row):
    return plain(row.get("name") or row.get("label") or row.get("title") or "", 200) or "Untitled thread"


def _machine(row):
    return plain(row.get("machine") or row.get("origin") or "", 200)


def _agent(row):
    return plain(row.get("agent") or "", 200)


def _short(thread, width=8):
    return thread if len(thread) <= width else thread[-width:]


def machine_label(machine):
    """A stable human display name for one machine row, falling back to its id."""
    if not isinstance(machine, dict):
        return ""
    return plain(machine.get("name") or machine.get("origin") or "", 200) or machine.get("origin") or ""


def startable_machines(machines, own):
    """The machines this desktop may start a thread on, own first, then by name.

    The hub already masks a non-permitted machine's agent count to zero, so
    ``agents > 0`` is the eligibility signal: a machine with no catalog agents has
    nothing to start and a machine this desktop is not allowed to target reads as
    zero. ``own`` is sorted first so the common case is the default.
    """
    eligible = []
    for machine in machines:
        if not isinstance(machine, dict):
            continue
        origin = machine.get("origin")
        if not isinstance(origin, str) or not origin:
            continue
        if not isinstance(machine.get("agents"), int) or machine["agents"] <= 0:
            continue
        eligible.append(machine)
    eligible.sort(key=lambda m: (m.get("origin") != own, machine_label(m).casefold(), m.get("origin")))
    return eligible


def history_origins(machines, own):
    """The permitted machines this desktop may browse full history for.

    Unlike ``startable_machines`` this is independent of start eligibility: a
    read-only machine (``agents == 0``) can still serve its history through the
    hub's list route, so every permitted origin is offered here and the route's
    own refusal is surfaced if a machine cannot list. ``own`` is sorted first so
    the common case is the default.
    """
    permitted = []
    for machine in machines:
        if not isinstance(machine, dict):
            continue
        origin = machine.get("origin")
        if not isinstance(origin, str) or not origin:
            continue
        permitted.append(machine)
    permitted.sort(key=lambda m: (m.get("origin") != own, machine_label(m).casefold(), m.get("origin")))
    return permitted


def label_rows(rows, *, show_machine=False):
    """Give every row a short visible label and a full accessible label.

    Two rows with the same title first get a machine qualifier. When title and
    machine still collide, each gets a short stable suffix drawn from its thread
    id. The accessible label always carries the agent, machine and thread id, so
    a screen reader can reach one specific row without reading the whole list.
    """
    titled = [dict(row, title=thread_title(row)) for row in rows]
    by_title = {}
    by_machine = {}
    for row in titled:
        by_title.setdefault(row["title"], []).append(row)
        by_machine.setdefault((row["title"], _machine(row)), []).append(row)
    title_collides = {title for title, group in by_title.items() if len(group) > 1}
    machine_collides = {key for key, group in by_machine.items() if len(group) > 1}
    labelled = []
    for row in titled:
        machine = _machine(row)
        qualifier = ""
        if machine and (show_machine or row["title"] in title_collides):
            qualifier = f" — {machine}"
        if (row["title"], machine) in machine_collides:
            qualifier = f"{qualifier} …{_short(row['thread'])}"
        display = row["title"] + qualifier
        accessible = " · ".join(part for part in (row["title"], _agent(row), machine) if part)
        accessible = f"{accessible} ({row['thread']})"
        labelled.append(dict(row, display=display, accessible=accessible, qualifier=qualifier,
                             meta=" · ".join(part for part in (_agent(row), machine) if part)))

    display_counts = Counter(row["display"] for row in labelled)
    accessible_counts = Counter(row["accessible"] for row in labelled)
    for row in labelled:
        if display_counts[row["display"]] > 1 or accessible_counts[row["accessible"]] > 1:
            destination = f"{row['origin']}/{row['thread']}"
            row["qualifier"] = f" — {_machine(row)} ({destination})"
            row["display"] = f"{row['title']}{row['qualifier']}"
            row["accessible"] = " · ".join(filter(None, (row["display"], _agent(row))))
    return labelled


def _timestamp(value):
    """Parse an epoch timestamp (seconds or ms) or ISO-8601 string into epoch seconds."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        ts = float(value)
        if ts <= 0:
            return None
        return ts / 1000.0 if ts >= 1e11 else ts
    if isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            parsed = datetime.fromisoformat(text)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp()
        except ValueError:
            return None
    return None


def relative_age(row, now=None):
    """Compact relative age (``now``, ``5m``, ``3h``, ``2d``) for a thread row, or ``""``."""
    if not isinstance(row, dict):
        return ""
    ts = _timestamp(row.get("at") or row.get("updatedAt") or row.get("updated_at"))
    if ts is None:
        return ""
    current = time.time() if now is None else float(now)
    delta = current - ts
    if delta < -60:
        return ""
    seconds = max(0, int(delta))
    if seconds < 60:
        return "now"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    if seconds < 86400 * 30:
        return f"{seconds // 86400}d"
    if seconds < 86400 * 365:
        return f"{seconds // (86400 * 30)}mo"
    return f"{seconds // (86400 * 365)}y"


def card_subtitle(row):
    """Split row metadata into ``(base_meta, id_suffix)`` for left-aligned thread cards.

    ``base_meta`` carries the human machine name and agent (``Machine · Agent``).
    ``id_suffix`` is non-empty only when ``label_rows`` added a distinguishing
    thread suffix to resolve a title+machine collision, so callers can keep the
    distinguishing suffix intact with ``keep_tail`` when trimming for width.
    """
    if not isinstance(row, dict):
        return "", ""
    machine = _machine(row)
    agent = _agent(row)
    base_meta = " · ".join(part for part in (machine, agent) if part)
    qualifier = row.get("qualifier") or ""
    id_suffix = ""
    if "(" in qualifier and qualifier.endswith(")"):
        id_suffix = qualifier[qualifier.rfind("("):]
    elif "…" in qualifier:
        id_suffix = qualifier[qualifier.rfind("…"):]
    return base_meta, id_suffix


def _fold(text):
    return " ".join(plain(text or "", 10000).casefold().split())


def search_rows(rows, query):
    """Filter loaded rows by the fields a session card actually carries: its title,
    label, machine and agent. A card has no separate project field, so nothing here
    promises one."""
    folded = _fold(query)
    if not folded:
        return rows
    return [row for row in rows if folded in _fold(" ".join(filter(None, (
        row.get("title") or row.get("name") or row.get("label"), _machine(row), _agent(row)))))]


def session_rows(cards):
    """Only the cards a thread row can key and label, so malformed hub output is
    dropped before labelling rather than raising."""
    return [card for card in cards
            if isinstance(card, dict)
            and isinstance(card.get("origin"), str) and card["origin"]
            and isinstance(card.get("thread"), str) and card["thread"]]


class ThreadDrafts:
    """Thread-scoped text drafts with one revision per edit.

    A send captures the revision at submit time. ``clear_submitted`` removes the
    draft only when the current revision still matches, so an acknowledgment for
    an older revision can never erase newer text.

    The registry is shared by every open composer and by the background executor
    that settles a send, so every mutation is a short lock-held transition. No
    method performs I/O while the lock is held.
    """

    def __init__(self):
        self._lock = Lock()
        self._drafts = {}  # (origin, thread) -> [text, revision]
        self._next_revision = 1

    def edit(self, origin, thread, text):
        key = (origin, thread)
        with self._lock:
            previous = self._drafts.get(key, ("", 0))
            if text == previous[0]:
                return previous[1]
            revision = self._next_revision
            self._next_revision += 1
            self._drafts[key] = [text, revision]
            return revision

    def text(self, origin, thread):
        with self._lock:
            return self._drafts.get((origin, thread), ("", 0))[0]

    def revision(self, origin, thread):
        with self._lock:
            return self._drafts.get((origin, thread), ("", 0))[1]

    def clear_submitted(self, origin, thread, revision):
        """Clear only the submitted revision; a newer edit keeps its text.

        The compare and the removal happen under one lock, so an edit that lands
        between them can never be silently discarded by a stale acknowledgment."""
        key = (origin, thread)
        with self._lock:
            current = self._drafts.get(key)
            if current is None or current[1] != revision:
                return False
            self._drafts.pop(key, None)
            return True

    def destinations(self):
        with self._lock:
            return {key: value[0] for key, value in self._drafts.items()}


def read_receipt(backend, key, route, target):
    """Read one delivery receipt, folding any transport failure into ``unknown``."""
    if not key:
        return UNKNOWN
    try:
        return receipt_result(backend.delivery_receipt(key), key, route, target)
    except Exception:
        return UNKNOWN


def deliver_text(backend, target, text, *, language=None, confirmed=True, receipt_key=None,
                 cancellation=None):
    """Send one text message and reconcile an uncertain first reply with the receipt.

    The four outcomes stay distinct: ``delivered`` and ``queued`` settle, ``refused``
    keeps the draft for a corrected retry, and ``unknown`` keeps it so the same
    idempotency key can be reconciled instead of sending a second message. Transport
    failures (a lost connection, a revoked pairing, a cancelled request) fold into
    ``unknown`` rather than raising.
    """
    options = {"receipt_key": receipt_key}
    if cancellation is not None:
        options["cancellation"] = cancellation
    try:
        data = backend.tell(target, text, language, confirmed=confirmed, **options)
    except (BackendError, OSError):
        return UNKNOWN
    outcome = direct_result(data, receipt_key, "tell", target)
    if outcome.status == "unknown" and receipt_key:
        outcome = read_receipt(backend, receipt_key, "tell", target)
    return outcome


@dataclass(frozen=True)
class Reservation:
    """What ``PendingSends.reserve`` decided for one submit.

    ``action`` is ``"send"`` (claim the slot and POST with the fresh key),
    ``"reconcile"`` (an unresolved attempt at this revision already owns ``key``;
    read its receipt instead of POSTing), or ``"settled"`` (this revision already
    settled; share ``outcome`` without POSTing).
    """
    action: str
    key: str = ""
    outcome: DeliveryResult = None


class PendingSends:
    """One unresolved send attempt per thread, plus the latest settled submission.

    The registry is shared by every open composer and by the settling executor, so
    reservation and settlement are single lock-held transitions. ``reserve`` is the
    one atomic step a send performs before any network I/O: it either finds the
    same revision already unresolved (whose key must be reconciled) or already
    settled (whose outcome is shared), or claims the slot for the new attempt.

    A settled submission is retained — bounded to the latest per thread — so a
    second run queued behind the single-worker executor, which captured the same
    ``(text, revision)`` before the first run settled, resolves through the stored
    outcome instead of POSTing a second message with a fresh key.
    """

    def __init__(self):
        self._lock = Lock()
        self._pending = {}  # (origin, thread) -> (revision, key)   unresolved
        self._settled = {}  # (origin, thread) -> (revision, key, outcome)  latest completed

    def set(self, origin, thread, revision, key):
        with self._lock:
            self._pending[(origin, thread)] = (revision, key)

    def get(self, origin, thread):
        with self._lock:
            return self._pending.get((origin, thread))

    def clear(self, origin, thread, revision):
        """Drop the unresolved attempt at ``revision`` (a refusal means a new retry)."""
        key = (origin, thread)
        with self._lock:
            current = self._pending.get(key)
            if current is None or current[0] != revision:
                return False
            self._pending.pop(key, None)
            return True

    def settle(self, origin, thread, revision, outcome):
        """Record a settled outcome, bounded to the latest per thread.

        Only a settled outcome is retained here; the draft itself was released by
        ``ThreadDrafts.clear_submitted``. The record is keyed by the attempt's own
        idempotency key and replaced by the next send, so no per-send history
        accumulates. A stale settlement whose revision has been superseded leaves
        the newer attempt alone.
        """
        slot = (origin, thread)
        with self._lock:
            current = self._pending.get(slot)
            if current is not None and current[0] == revision:
                self._pending.pop(slot, None)
                self._settled[slot] = (revision, current[1], outcome)
                return True
            settled = self._settled.get(slot)
            if settled is not None and settled[0] == revision:
                self._settled[slot] = (revision, settled[1], outcome)
                return True
            return False

    def reserve(self, origin, thread, revision, key):
        """Claim the slot for ``(revision, key)``, or share an existing submission.

        The three outcomes are decided atomically under one lock: a settled
        submission at the same revision shares its outcome (no second POST); an
        unresolved attempt at the same revision returns its key to reconcile; and
        anything else claims the slot (replacing a stale different-revision attempt)
        and reports ``"send"``.
        """
        slot = (origin, thread)
        with self._lock:
            settled = self._settled.get(slot)
            if settled is not None and settled[0] == revision:
                return Reservation("settled", outcome=settled[2])
            current = self._pending.get(slot)
            if current is not None and current[0] == revision:
                return Reservation("reconcile", key=current[1])
            self._pending[slot] = (revision, key)
            return Reservation("send")


class Composer:
    """One thread's composer: a revision-tracked draft and a visible destination.

    Switching threads never moves a draft or a destination between threads; each
    ``Composer`` owns its own, keyed by ``(origin, thread)``. A send captures the
    draft revision at submit time and clears only that revision after a settled
    receipt, so a late acknowledgment cannot erase newer edits. An unresolved
    attempt keeps its idempotency key, so a repeated activation reconciles the
    receipt instead of sending a second message.
    """

    def __init__(self, backend, origin, thread, *, drafts=None, receipts=True,
                 pending=None, clock=time.monotonic):
        self.backend = backend
        self.origin, self.thread = origin, thread
        self.drafts = drafts if drafts is not None else ThreadDrafts()
        self.receipts = receipts
        self.pending = pending if pending is not None else PendingSends()
        self.clock = clock
        self.last_outcome = None

    @property
    def key(self):
        return self.origin, self.thread

    @property
    def text(self):
        return self.drafts.text(self.origin, self.thread)

    @property
    def revision(self):
        return self.drafts.revision(self.origin, self.thread)

    @property
    def visible_destination(self):
        return {"origin": self.origin, "thread": self.thread}

    def edit(self, text):
        return self.drafts.edit(self.origin, self.thread, text)

    def send(self, *, backend=None):
        """Send the current draft, reconciling an unresolved attempt first."""
        return self.send_text(self.text, self.revision, backend=backend)

    def send_text(self, text, revision, *, backend=None):
        """Send one captured ``text`` at its captured ``revision``.

        The caller freezes ``(text, revision)`` at activation time so the
        asynchronous access check, and any edit that lands during it, can never
        change what is submitted or resend a later edit. An empty draft is refused
        without touching the hub. If this thread already has an unresolved attempt
        at the same revision, its idempotency key is read back from the receipt
        instead of sending a second message; if it already settled, that outcome is
        shared, so a second Send queued behind the single-worker executor does not
        POST a second message.

        The reservation is one atomic step (``PendingSends.reserve``): a concurrent
        activation for the same revision sees the same stored key and reconciles
        instead of POSTing again, so overlapping sends never produce two messages
        for one submission. No lock is held while the hub is contacted.
        """
        if not text.strip():
            return DeliveryResult("refused", "empty")
        active = backend or self.backend
        target = {"origin": self.origin, "thread": self.thread, "via": "text"}
        key = token_hex(16) if self.receipts else None
        if key is None:
            outcome = deliver_text(active, target, text, receipt_key=None)
            return self.reconcile(revision, outcome)
        reservation = self.pending.reserve(self.origin, self.thread, revision, key)
        if reservation.action == "settled":
            return self.reconcile(revision, reservation.outcome)
        if reservation.action == "reconcile":
            return self.reconcile(revision, read_receipt(active, reservation.key, "tell", target))
        outcome = deliver_text(active, target, text, receipt_key=key)
        return self.reconcile(revision, outcome)

    def reconcile(self, revision, outcome):
        """Apply a delivery outcome to the draft and attempt captured at ``revision``."""
        if outcome.status in SETTLED:
            self.drafts.clear_submitted(self.origin, self.thread, revision)
            self.pending.settle(self.origin, self.thread, revision, outcome)
        elif outcome.status == "refused":
            # A refusal did not send, so a corrected retry is a new attempt.
            self.pending.clear(self.origin, self.thread, revision)
        self.last_outcome = outcome
        return outcome


def parse_thread(payload):
    """Validate a ``/v1/thread`` response into ``(session, messages)``."""
    if not isinstance(payload, dict):
        raise BackendError("Expected a thread object from the hub.")
    session = payload.get("session")
    messages = payload.get("messages")
    if not isinstance(session, dict) or not isinstance(messages, list):
        raise BackendError("Expected a thread with a session and messages.")
    return session, messages


AGENT_RANK = {"claudeAgent": 0, "codex": 1}


def _start_features(catalog):
    remote = catalog.get("t3Remote") if isinstance(catalog, dict) else None
    features = remote.get("features") if isinstance(remote, dict) else None
    return isinstance(features, list), remote


def catalog_options(catalog):
    """Every eligible ``(project, agent, model)`` triple in a machine's catalog.

    Selection is never a silent first element: this returns the full, deterministically
    ordered list a picker presents. A T3 agent is only offered when the machine
    advertises ``start`` and lists the chosen model in its remote models; the local
    chat agent is always eligible for each of its models. The local agent's most
    recently used model is listed first so the default is the familiar one.
    """
    if not isinstance(catalog, dict):
        raise BackendError("That machine's catalog is unavailable.")
    projects = [p for p in (catalog.get("projects") or [])
                if isinstance(p, dict) and isinstance(p.get("id"), str) and p["id"]]
    if not projects:
        raise BackendError("That machine offers no project to start a thread in.")
    agents = [a for a in (catalog.get("agents") or [])
              if isinstance(a, dict) and a.get("instance") and a.get("models")]
    if not agents:
        raise BackendError("That machine offers no agent that can start a thread.")
    has_features, remote = _start_features(catalog)
    can_start = has_features and "start" in (remote.get("features") or [])
    remote_models = remote.get("models") if isinstance(remote, dict) else None
    remote_ids = {(m.get("instance"), m.get("id"))
                  for m in (remote_models or [])
                  if isinstance(m, dict) and isinstance(m.get("instance"), str) and isinstance(m.get("id"), str)}
    agents.sort(key=lambda a: (a.get("instance") not in AGENT_RANK, AGENT_RANK.get(a.get("instance"), 2)))
    options = []
    for project in projects:
        for agent in agents:
            models = [m for m in (agent.get("models") or [])
                      if isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"]]
            if not models:
                continue
            if agent.get("runtime") == "local" and agent["instance"] == "local":
                models = sorted(models, key=lambda m: not m.get("recent"))
                options.extend((project, agent, model) for model in models)
            elif can_start:
                options.extend((project, agent, model) for model in models
                               if (agent["instance"], model["id"]) in remote_ids)
    return options


def catalog_choice(catalog):
    """The deterministic first eligible ``(project, agent, model)``, or why not."""
    options = catalog_options(catalog)
    if not options:
        raise BackendError("That machine cannot start a thread from this PC.")
    return options[0]


def picker_options(options):
    """Distinct projects, agents and per-agent models from a flat option list.

    Returns ``(projects, agents, models_by_agent)`` in the order ``catalog_options``
    produced, so the New thread pickers render stable, deduplicated choices."""
    projects, agents = [], []
    models_by_agent = {}
    seen_projects, seen_agents = set(), set()
    for project, agent, model in options:
        project_id = project.get("id")
        if project_id not in seen_projects:
            seen_projects.add(project_id)
            projects.append(project)
        instance = agent.get("instance")
        if instance not in seen_agents:
            seen_agents.add(instance)
            agents.append(agent)
            models_by_agent[instance] = []
        model_ids = {m.get("id") for m in models_by_agent[instance]}
        if model.get("id") not in model_ids:
            models_by_agent[instance].append(model)
    return projects, agents, models_by_agent


def find_option(options, project_id, agent_instance, model_id):
    """The canonical ``(project, agent, model)`` for one chosen triple, or ``None``.

    Used to validate a picker selection against a (possibly refreshed) option list."""
    for project, agent, model in options:
        if (project.get("id") == project_id and agent.get("instance") == agent_instance
                and model.get("id") == model_id):
            return project, agent, model
    return None


def start_payload(catalog, origin, message, *, selection=None):
    """Assemble a ``/v1/threads`` request from one machine's reviewed catalog.

    ``selection`` is an explicit ``(project, agent, model)`` triple the pickers
    chose; omitted, the deterministic first choice is used.
    """
    project, agent, model = selection if selection is not None else catalog_choice(catalog)
    return dict(origin=origin, catalogRev=catalog.get("rev"), project=project["id"],
                instance=agent["instance"], model=model["id"], message=message, title=message)


def start_request(catalog, origin, message, *, selection=None):
    """A reviewed, confirmed start: the reviewed selection plus the user's
    confirmation, which the hub's confirmation flow requires for a risky first
    message. Never adds a second attempt; the caller's idempotency key does that.
    """
    payload = start_payload(catalog, origin, message, selection=selection)
    payload["confirmed"] = True
    return payload


class StartAttempt:
    """One scoped thread-start attempt: the reviewed fields and its idempotency key.

    A lost or repeated response is resolved through the delivery receipt for the
    same key, so a single user action never creates two threads.
    """

    def __init__(self, backend, fields, *, key=None):
        self.backend = backend
        self.fields = fields
        self.key = key or token_hex(16)

    def start(self):
        """One start attempt. Returns ``("created", created)`` on success (a replayed
        attempt still resolves to the single created thread), ``("refused", message)``
        when the hub definitively refused, and ``("unknown", None)`` on a lost
        response whose receipt could not be read — so a later activation reconciles
        the same key instead of starting again."""
        try:
            created = self.backend.start_thread(self.fields, receipt_key=self.key)
        except StartRefused as exc:
            return "refused", str(exc)
        except BackendError:
            created = self.reconcile()
            if created is not None:
                return "created", dict(created, replayed=True)
            return "unknown", None
        if created.get("replayed") is True:
            return "created", created
        return "created", created

    def reconcile(self):
        """The thread this attempt already created, or ``None`` when unknown."""
        try:
            receipt = self.backend.delivery_receipt(self.key)
        except Exception:
            return None
        return started_destination(receipt, self.key, self.fields["origin"])


def transcript_body(backend, origin, thread):
    """The readable history of one thread as a single plain-text body."""
    session, messages = parse_thread(backend.thread(origin, thread))
    lines = []
    for message in messages:
        who = message.get("role") or message.get("author") or message.get("agent") or "message"
        lines.append(f"{who}: {message.get('text') or message.get('content') or ''}")
    return "\n\n".join(lines) or "No messages yet."


def thread_can_receive(backend, origin, thread):
    """True when the current backend reports the thread can receive text now."""
    return text_ready(parse_access(backend.thread_access(origin, thread)))


def parse_access(payload):
    """Validate a ``/v1/thread/access`` snapshot and expose text readiness."""
    if not isinstance(payload, dict) or not isinstance(payload.get("text"), dict):
        raise BackendError("Expected a thread access snapshot.")
    return payload


def text_ready(access):
    text = access.get("text") if isinstance(access, dict) else None
    return isinstance(text, dict) and text.get("state") == "ready"


# --- full-history browsing (hub worker's route) ----------------------------- #

def history_rows(payload):
    """Validate a full-history page into labelled rows keyed by ``(origin, thread)``.

    Contract: ``{origin, archived, threads:[{thread, title, project, agent, model,
    at, phase, archived, settled, pinned, parent, snoozed_until}], nextCursor,
    hasMore}``. Identity is ``(response.origin, row.thread)`` — never a title. Each
    row is normalised onto the Recents card shape so ``label_rows`` disambiguates
    same titles exactly the same way, and the origin field is the response's.
    """
    if not isinstance(payload, dict):
        raise BackendError("Expected a thread history page from the hub.")
    origin = payload.get("origin")
    if not isinstance(origin, str) or not origin:
        raise BackendError("Expected a history page with an origin.")
    rows = payload.get("threads")
    if not isinstance(rows, list):
        raise BackendError("Expected a thread history page from the hub.")
    cards = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("thread"), str) or not row["thread"]:
            continue
        card = dict(
            origin=origin, thread=row["thread"], name=row.get("title"), title=row.get("title"),
            agent=row.get("agent"), machine=None, project=row.get("project"),
            model=row.get("model"), phase=row.get("phase"), archived=row.get("archived"),
            settled=row.get("settled"), pinned=row.get("pinned"), parent=row.get("parent"),
            snoozed_until=row.get("snoozed_until"), at=row.get("at"),
            route="t3", online=None, readable=True)
        if type(row.get("subagent")) is bool:
            card["subagent"] = row["subagent"]
        cards.append(card)
    return label_rows(cards)


def history_next(payload):
    """The opaque cursor for the next older page, or ``None`` at the end."""
    if not isinstance(payload, dict):
        return None
    cursor = payload.get("nextCursor")
    return cursor if isinstance(cursor, str) and cursor else None


def history_has_more(payload):
    """Whether another page remains after this one."""
    return bool(payload.get("hasMore")) if isinstance(payload, dict) else False


def history_origin(payload):
    """The origin a history page is scoped to, or ``None`` for a foreign shape."""
    if not isinstance(payload, dict):
        return None
    origin = payload.get("origin")
    return origin if isinstance(origin, str) and origin else None


def history_filter(payload):
    """The filter a history page reflects (``active``/``archived``/``all``)."""
    if not isinstance(payload, dict):
        return None
    value = payload.get("archived")
    return value if value in ("active", "archived", "all") else None


def merge_history(existing, page):
    """Append a labelled history page to ``existing`` in place.

    Rows whose ``(origin, thread)`` already appear in ``existing`` are dropped, so
    the same thread seen across pages is never shown twice. The contract is
    *mutating*: ``existing`` is returned, so a caller must hand it a real, owned
    list it wants updated — passing ``recents or []`` when ``recents`` is empty
    mutates a throwaway list and loses the page.
    """
    seen = {thread_key(row) for row in existing}
    for row in page:
        if thread_key(row) not in seen:
            seen.add(thread_key(row))
            existing.append(row)
    return existing


def combine_rows(recents, history, *, machines=()):
    """Recents first, then the selected history page's rows, re-labelled together.

    Recents stays a separate list (an older hub has only Recents); the selected
    history rows are appended without mutating Recents. The merged list is run
    back through ``label_rows`` because each page is labelled in isolation, so a
    cross-page (or recents-vs-history) title collision would otherwise render as
    identical bare titles after the merge.
    """
    merged = list(recents or [])
    merge_history(merged, history or [])
    names = {row["origin"]: _machine(row) for row in recents or []
             if row.get("machine") and row["machine"] != row["origin"]}
    names.update((machine["origin"], machine_label(machine)) for machine in machines
                 if machine.get("name") and machine["name"] != machine["origin"])
    return label_rows(dict(row, machine=names.get(row["origin"], row.get("machine"))) for row in merged)


class HistoryBrowser:
    """Per-origin + archive-filter full-history paging state.

    The controller owns one instance and drives it with hub pages; every decision
    here is pure (no widgets, no network), so the stale-reply, per-selection
    isolation and exhaustion rules are unit-testable. State is keyed by
    ``(origin, archived)`` and holds the accumulated rows, the next cursor, the
    exhausted flag, the loading flag and the last error — never mixed across a
    selection change.

    ``snapshot`` freezes the request parameters before dispatch; the controller
    tags the snapshot with its own request token so a superseded reply is dropped.
    ``accept`` re-checks the page's echoed origin/filter against the snapshot
    before merging, so a foreign page never writes into the selected state.
    """

    def __init__(self):
        self._states = {}

    def state(self, origin, archived):
        key = (origin, archived)
        state = self._states.get(key)
        if state is None:
            state = {"rows": [], "cursor": None, "exhausted": False, "loading": False, "error": ""}
            self._states[key] = state
        return state

    def snapshot(self, origin, archived):
        """The request parameters frozen before dispatch, bound to one state."""
        return {"origin": origin, "archived": archived,
                "cursor": self.state(origin, archived)["cursor"]}

    def begin(self, snapshot):
        state = self.state(snapshot["origin"], snapshot["archived"])
        state["loading"] = True
        state["error"] = ""

    def accept(self, snapshot, page):
        """Apply a page whose echoed origin/filter match the snapshot, else refuse.

        Returns ``True`` when the page was merged. A foreign or malformed page is
        refused without touching the accumulated rows or cursor, so the next
        request resumes the same page.
        """
        state = self.state(snapshot["origin"], snapshot["archived"])
        state["loading"] = False
        if history_origin(page) != snapshot["origin"] or history_filter(page) != snapshot["archived"]:
            state["error"] = "The hub returned a different history view."
            return False
        try:
            rows = history_rows(page)
        except BackendError as exc:
            state["error"] = str(exc)
            return False
        merge_history(state["rows"], rows)
        state["cursor"] = history_next(page)
        state["exhausted"] = not history_has_more(page) or state["cursor"] is None
        state["error"] = ""
        return True

    def fail(self, snapshot, message):
        """Record a request failure, keeping partial results and the cursor.

        The accumulated rows stay so a retry resumes the same page instead of
        starting over, and only the error line is replaced.
        """
        state = self.state(snapshot["origin"], snapshot["archived"])
        state["loading"] = False
        state["error"] = message

    def abandon(self):
        """Drop in-flight loading flags after a token bump (selection/refresh)."""
        for state in self._states.values():
            state["loading"] = False

    def reset(self):
        self._states = {}

    def rows(self, origin, archived):
        return self.state(origin, archived)["rows"]

    def exhausted(self, origin, archived):
        return self.state(origin, archived)["exhausted"]

    def loading(self, origin, archived):
        return self.state(origin, archived)["loading"]

    def error(self, origin, archived):
        return self.state(origin, archived)["error"]


def started_session(created, *, message, agent="", machine=""):
    """A session card for a just-started thread so its page opens with the real
    title, agent and machine instead of "Untitled thread".

    The identity is always the hub-returned ``(origin, thread)``; the display fields
    come from the first message and the reviewed selection.
    """
    if not isinstance(created, dict):
        return created
    return {"origin": created.get("origin"), "thread": created.get("thread"),
            "name": message or None, "agent": agent or None, "machine": machine or None,
            "route": "t3", "readable": True, "online": True}
