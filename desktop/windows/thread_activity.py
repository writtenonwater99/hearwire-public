"""Turn-scoped delegated activity for the Windows thread view, GUI-free.

The Windows tray opens one thread and shows its transcript plus a text composer.
This module adds the *delegated activity* section: which delegated child runs a
given parent turn started and how far each got, shown as independently expandable
groups. It is the GUI-free decision layer; ``thread_pages`` only renders what this
module decides, so the exact callbacks and labels the widgets use can be driven in
a pure-Python test without loading ``tkinter``, ``thread_pages`` or any native
audio module Smart App Control restricts on this host.

Transcript placement
--------------------
The reader requests ``turns=1`` on ``GET /v1/thread``. When the history source
provides a validated run ID, the message carries it in ``run``. The scoped
``GET /v1/t3/detail`` response supplies the parent run for each observed child.
``thread_presenter.place_activity`` places a group after the last visible message
with the same run ID. Groups without a matching message expand in the activity
section. Children without a parent run appear under "Unknown parent turn".

Observation classes
-------------------
``build`` collapses duplicate updates (newest ``updatedAt`` wins, via
``delegated_activity.latest``) and then distinguishes four observations, so the
view never mislabels data:

* ``groups``          one or more child runs, grouped by their parent turn.
* ``parent_only``     the parent conversation has no delegated child runs at all.
* ``unavailable``     the detail reply could not be trusted or read (no data shown).
* partial (flag)      the read path caps a thread's children at
                      ``delegated_activity.OUTPUT_LIMIT``; a list at that size may
                      have omitted older runs, so the section says so.
* unknown parent      at least one child has no ``run``; that group is shown under
                      a distinct "Unknown parent turn" heading and never merged
                      into a guessed turn.

Nothing here sends, plays, or mutates: it only reshapes a read-only list the hub
already authorized for this thread.
"""

import delegated_activity

# The read path's cap, kept as the public limit rather than widened.
PARTIAL = delegated_activity.OUTPUT_LIMIT

UNAVAILABLE_NOTE = "Delegated activity is unavailable on this PC."
PARENT_ONLY_NOTE = "No delegated child runs in this thread."
UNKNOWN_PARENT_LABEL = "Unknown parent turn"


def parse_subagents(payload, origin, thread):
    """Trust one ``/v1/t3/detail`` reply and return its subagent list, or ``None``.

    The hub is not trusted to return the thread that was asked for: a reply whose
    ``thread`` (or ``origin``, when present) differs is refused, so another
    thread's activity can never be shown here. A reply without a ``subagents``
    list is also refused — that is ``unavailable``, not "no children".
    """
    if not isinstance(payload, dict) or payload.get("thread") != thread:
        return None
    if "origin" in payload and payload.get("origin") != origin:
        return None
    subagents = payload.get("subagents")
    return subagents if isinstance(subagents, list) else None


def run_label(run):
    """A short display label for one parent-turn key.

    Turn ids look like ``run:thread:<id>:ordinal:<n>``; show ``Turn <n>`` when the
    trailing ordinal parses, and fall back to the raw id otherwise. A missing turn
    is the unknown-parent label — never a guessed number.
    """
    if not isinstance(run, str) or not run:
        return UNKNOWN_PARENT_LABEL
    ordinal = run.rsplit(":ordinal:", 1)[-1] if ":ordinal:" in run else ""
    return f"Turn {ordinal}" if ordinal.isdigit() else run


def child_line(record):
    """One readable line for a child record, tolerating absent fields."""
    title = (record.get("title") or "").strip() or "Untitled child"
    status = (record.get("status") or "").strip() or "unknown"
    provider = (record.get("provider") or "").strip()
    return " · ".join(part for part in (title, status, provider) if part)


def reconcile_expansion(expanded, groups):
    """Keep expansion for group keys that still exist; new groups stay collapsed.

    The view holds a set of expanded group keys across refreshes. When an update
    reorders or drops groups, this returns the keys still present, so a refresh
    never collapses a group the reader had open and never expands a brand-new one.
    """
    keys = {group["key"] for group in groups}
    return {key for key in expanded if key in keys}


def _note(count, group_count, partial, has_unknown_parent):
    parts = [f"{count} delegated run{'s' if count != 1 else ''} across "
             f"{group_count} parent turn{'s' if group_count != 1 else ''}"]
    if partial:
        parts.append(f"showing at most {PARTIAL} (older runs may be omitted)")
    if has_unknown_parent:
        parts.append("one run has no discoverable parent turn")
    return " · ".join(parts) + "."


def build(subagents, *, unavailable=False):
    """The delegated-activity section model for one thread.

    ``subagents`` is the already-shaped child list (the ``records`` the read path
    produced). ``unavailable`` is true when the detail reply could not be trusted
    or read. Returns a plain dict the view renders directly.
    """
    if unavailable:
        return dict(kind="unavailable", note=UNAVAILABLE_NOTE, groups=[],
                    partial=False, has_unknown_parent=False, count=0)
    children = [rec for rec in subagents if isinstance(rec, dict)]
    children = delegated_activity.latest(children)
    if not children:
        return dict(kind="parent_only", note=PARENT_ONLY_NOTE, groups=[],
                    partial=False, has_unknown_parent=False, count=0)
    grouped = delegated_activity.group_by_turn(children)
    groups = [dict(key=run, label=run_label(run), unknown_parent=run is None,
                   children=list(runs))
              for run, runs in grouped.items()]
    partial = len(children) >= PARTIAL
    has_unknown_parent = any(group["unknown_parent"] for group in groups)
    return dict(kind="groups", groups=groups, partial=partial,
                has_unknown_parent=has_unknown_parent, count=len(children),
                note=_note(len(children), len(groups), partial, has_unknown_parent))
