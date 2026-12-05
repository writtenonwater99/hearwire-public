"""Turn-scoped delegated activity for a T3 thread, from the local read-only projection.

The tray and phone surfaces share one question about a thread: which delegated
child runs did a given parent turn start, and how far did each get. This module is
the shared, GUI-free foundation for that question. It never imports a GUI toolkit,
an audio device, the network, or a live provider, and it adds no authority, action,
cross-origin visibility or replay — it only reshapes rows the local hub already has
permission to read for one thread.

Source of truth and observation boundary
----------------------------------------
Everything here comes from T3's local state database (``statev2.sqlite``), the same
file the watcher and inbox already read, via two projection tables:

* ``orchestration_v2_projection_subagents`` — one row per delegated child run. The
  columns that carry the relationship, timing and completeness of the activity are:

  - ``run_id``            the parent turn (a ``run:thread:<id>:ordinal:<n>`` id).
                          This is the *only* thing that ties children to a turn.
  - ``parent_node_id``    the node inside that turn's tree that spawned the child.
  - ``subagent_id``       the child row's own id.
  - ``child_thread_id``   the child run's thread id (the existing ``thread`` field).
  - ``origin``            ``provider_native`` or ``app_owned``.
  - ``status``            ``completed`` / ``failed`` / ``interrupted`` / ``running``.
  - ``started_at``, ``completed_at``, ``updated_at``   ISO-8601 UTC timestamps.
  - ``completion_delivery_state``  the completeness marker: ``delivered``,
                          ``acknowledged``, ``claimed``, ``disposed``, or NULL.

* ``orchestration_v2_projection_threads`` — joined on ``child_thread_id`` for the
  child's display title.

Exact upstream gaps (do not paper over them)
--------------------------------------------
* T3 stores **no explicit group id**. A "group" is, and can only be, the set of
  subagent rows that share one ``run_id``. ``group_by_turn`` derives it; nothing
  invents a key.
* ``run_id`` (the parent turn) can be **NULL** in the projection; such a child has
  no discoverable parent turn and is grouped under ``None`` rather than dropped or
  guessed.
* The existing authorized read path caps a thread's subagent list at
  ``OUTPUT_LIMIT`` children (ordered newest first), so a single turn larger than
  that is truncated — this module does not widen the cap.
* Completeness is ``completion_delivery_state`` plus ``status`` and ``completed_at``;
  there is no single boolean "complete" flag upstream, so none is invented here.

Duplicate updates are collapsed by identity: the projection can contain several rows
for one child as T3 updates its state; the row with the newest ``updated_at`` wins.
"""

from t3_adapter import NATIVE_ID
from t3_media import valid_uuid
from t3_text import clean
import hub_store as store

# The read path's existing cap, kept as the public limit rather than widened.
OUTPUT_LIMIT = 20

# Optional fields added to each child, keyed by the field name the hub already uses,
# mapped from the projection column that carries it. A field is present only when its
# column holds a non-empty value, so a NULL or legacy row never fabricates one.
_OPTIONAL = (
    ("id", "subagent_id", 512),
    ("run", "run_id", 256),
    ("parentNode", "parent_node_id", 512),
    ("origin", "origin", 64),
    ("startedAt", "started_at", 64),
    ("completedAt", "completed_at", 64),
    ("updatedAt", "updated_at", 64),
    ("delivery", "completion_delivery_state", 64),
)


def read_children(connection, thread, *, runs=None):
    columns = {row[1] for row in connection.execute(
        "PRAGMA table_info(orchestration_v2_projection_subagents)")}
    fields = ["s.child_thread_id", "t.title", "s.status", "s.provider_instance_id"]
    fields.extend(f"s.{source}" for _, source, _ in _OPTIONAL if source in columns)
    if {"payload_json", "origin"} <= columns:
        # An app-owned remote delegate has no local thread to join. Project only
        # card metadata. Other payload fields can include the prompt and result.
        for path, alias in (("title", "delegate_title"), ("remoteChild.threadId", "remote_thread"),
                            ("remoteChild.environmentId", "remote_env"), ("remoteChild.label", "remote_label"),
                            ("remoteChild.runId", "remote_run")):
            fields.append(
                "CASE WHEN s.child_thread_id IS NULL AND s.origin = 'app_owned' AND json_valid(s.payload_json) "
                f"THEN CASE WHEN json_type(s.payload_json, '$.{path}') = 'text' "
                f"THEN json_extract(s.payload_json, '$.{path}') END END AS {alias}")
    where = "s.thread_id = ?"
    params = [thread]
    if runs is not None:
        if "run_id" not in columns:
            return None  # This projection cannot associate children with history turns.
        if not runs:
            return []
        where += f" AND s.run_id IN ({', '.join('?' for _ in runs)})"
        params.extend(runs)
    rows = connection.execute(
        f"SELECT {', '.join(fields)} FROM orchestration_v2_projection_subagents s "
        "LEFT JOIN orchestration_v2_projection_threads t ON s.child_thread_id = t.thread_id "
        f"WHERE {where} ORDER BY s.updated_at DESC LIMIT 500", params)
    return records(rows)


def _get(row, key):
    """Read one column from a mapping or a sqlite Row, tolerating an absent key."""
    if isinstance(row, dict):
        return row.get(key)
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return None


def _valid_thread(value):
    return value if isinstance(value, str) and store.THREAD.fullmatch(value) else None


def record(row):
    """Map one subagent projection row to the backward-compatible child record.

    ``thread``, ``title``, ``status`` and ``provider`` keep their existing meaning and
    are always present (a title or provider may be empty; ``thread`` may be ``None``
    when the child id does not fit the hub's thread grammar). The relationship, timing
    and completeness columns are emitted as optional fields only when the source
    supplied a non-empty value.
    """
    rec = dict(
        thread=_valid_thread(_get(row, "child_thread_id")),
        title=clean(_get(row, "title"), 160) or clean(_get(row, "delegate_title"), 160),
        status=clean(_get(row, "status"), 64),
        provider=clean(_get(row, "provider_instance_id"), 120),
    )
    remote_thread = _valid_thread(_get(row, "remote_thread"))
    environment = _get(row, "remote_env")
    if remote_thread and valid_uuid(environment):
        target = dict(environmentId=environment, threadId=remote_thread)
        label = clean(_get(row, "remote_label"), 160)
        if label:
            target["label"] = label
        child_run = _get(row, "remote_run")
        if isinstance(child_run, str) and NATIVE_ID.fullmatch(child_run):
            target["runId"] = child_run
        rec["remoteChild"] = target
    for key, source, limit in _OPTIONAL:
        value = clean(_get(row, source), limit)
        if value:
            rec[key] = value
    return rec


def _stamp(rec):
    return rec.get("updatedAt") or ""


def latest(records):
    """Collapse duplicate updates to one record per child, the newest update winning.

    A child's identity is its ``id`` (subagent id), falling back to ``thread``. A
    record with neither is kept as-is. Output order follows first appearance; a later,
    newer duplicate replaces in place and never reorders the list.
    """
    index = {}
    out = []
    for rec in records:
        key = rec.get("id") or rec.get("thread")
        if key is None:
            out.append(rec)
            continue
        pos = index.get(key)
        if pos is None:
            index[key] = len(out)
            out.append(rec)
        elif _stamp(rec) > _stamp(out[pos]):
            out[pos] = rec
    return out


def group_by_turn(records):
    """Turn-scoped view: records grouped by their parent turn (``run``).

    Returns a dict mapping each distinct ``run`` value to its records, in first-seen
    order. A child whose parent turn is absent groups under ``None``. T3 supplies no
    group id, so a group is exactly the children sharing one ``run``.
    """
    groups = {}
    for rec in records:
        groups.setdefault(rec.get("run"), []).append(rec)
    return groups


def records(rows):
    """Shape raw projection rows into the read path's flat, deduplicated child list."""
    return latest([record(row) for row in rows])[:OUTPUT_LIMIT]
