"""GUI-free presenters for the thread composer and its reply-refresh loop.

The tray pages in ``thread_pages.py`` are thin: they build widgets, then hand
every decision to the two presenters here and bind their own buttons, edit events
and timers to these callbacks. Because neither presenter imports a GUI toolkit or
an audio device, the exact production callbacks the widgets use can be driven in
a pure-Python test with an injected fake view, scheduler and receiver — the Smart
App Control restriction on this host never has to be lifted.

Two correctness problems the presenters exist to fix, both traced from the
production event timing:

* The Send button starts an asynchronous access check before the hub is told the
  message. Anything typed — or pasted — into the field during that gap must not
  change what is submitted, and a late acknowledgment must not erase or resend a
  newer edit (including identical text re-entered). The composer therefore
  freezes ``(text, revision, target)`` at activation and the verdict only clears
  the field when the entry and the scoped draft are still at that revision.

* An open thread needs to show the sent message and any reply that arrives. The
  refresher polls the transcript with the app's existing submit/after facilities,
  runs at most one fetch at a time, coalesces a fetch that arrives while another
  is in flight, and drops every callback once the window is closed or the pairing
  has changed.
"""
from . import threads
from .backend import BackendError
from .delivery import DeliveryResult, UNKNOWN

# A settled outcome, not an unresolved one, clears the captured draft.
SETTLED = ("delivered", "queued")


class Transcript:
    """A validated thread history: its session, readable body and message frames.

    The body is the same plain text ``threads.transcript_body`` produces; the
    frames record each message's identity and its character span within the body,
    so a reading position can be restored by message instead of by a fraction of
    the whole transcript, which drifts as soon as the transcript changes length.
    """

    __slots__ = ("session", "body", "frames")

    def __init__(self, session, body, frames):
        self.session = session
        self.body = body
        self.frames = frames

    def view_anchor(self, surface):
        if surface.yview()[1] >= 1.0:
            return ("bottom",)
        top = len(surface.get("1.0", "@0,0"))
        return capture_anchor(self, top, following=False)

    def restore_view(self, surface, anchor):
        offset = restore_offset(anchor, self)
        if offset >= len(self.body):
            surface.yview_moveto(1.0)
        else:
            surface.yview(f"1.0 + {offset} chars")


def message_who(message):
    return message.get("role") or message.get("author") or message.get("agent") or "message"


def message_text(message):
    return message.get("text") or message.get("content") or ""


def rendered_message(message):
    return f"{message_who(message)}: {message_text(message)}"


_IDENTITY_KEYS = ("id", "message_id", "key")


def message_identity(message):
    """Identify one message by a stable hub id when present, else by content.

    Returns ``(kind, key)``. ``kind`` is ``"id"`` for a hub-supplied identifier
    and ``"text"`` for legacy history, whose key is the message's rendered
    content — bounded context, because the hub already clamps a thread read to a
    fixed window. Two legacy messages that render identically therefore share a
    key; that is the best a history without identifiers can offer, and the
    identifier path disambiguates them the moment the hub stamps one.
    """
    for name in _IDENTITY_KEYS:
        value = message.get(name)
        if isinstance(value, str) and value:
            return "id", value
    return "text", f"{message_who(message)}\x00{message_text(message)}"


def render_history(session, messages):
    """Render a validated history into a ``Transcript`` with per-message spans.

    Body text matches ``threads.transcript_body`` exactly. Each frame records
    ``kind``/``key`` (the identity) and ``start``/``end`` character offsets into
    the body, plus the rendered ``text``, so positions can be restored by message.
    """
    lines = []
    frames = []
    for message in messages:
        kind, key = message_identity(message)
        text = rendered_message(message)
        frame = {"kind": kind, "key": key, "text": text, "start": 0, "end": len(text), "raw_message": message}
        run = message.get("run")
        if isinstance(run, str) and run:
            frame["run"] = run
        frames.append(frame)
        lines.append(text)
    body = "\n\n".join(lines) if lines else "No messages yet."
    offset = 0
    for index, frame in enumerate(frames):
        frame["start"] = offset
        frame["end"] = offset + len(lines[index])
        offset = frame["end"] + 2   # the "\n\n" between messages
    return Transcript(session, body, frames)


def place_activity(transcript, groups, expanded):
    """Place a group once, after the last visible message of its exact run."""
    from .thread_activity import child_line

    last_message = {frame["run"]: index for index, frame in enumerate(transcript.frames)
                    if frame.get("run")}
    placements = {last_message[group["key"]]: group for group in groups
                  if group["key"] in last_message}
    if not placements:
        return transcript

    frames = []
    for index, frame in enumerate(transcript.frames):
        frames.append(dict(frame))
        group = placements.get(index)
        if group is None:
            continue
        count = len(group["children"])
        label = f"{group['label']} · {count} delegated run{'s' if count != 1 else ''}"
        lines = [label]
        shown_children = list(group["children"]) if group["key"] in expanded else []
        if shown_children:
            lines.extend(child_line(child) for child in shown_children)
        frames.append(dict(kind="activity", key=group["key"], text="\n".join(lines), children=shown_children))

    offset = 0
    for frame in frames:
        frame["start"] = offset
        frame["end"] = offset + len(frame["text"])
        offset = frame["end"] + 2
    body = "\n\n".join(frame["text"] for frame in frames)
    return Transcript(transcript.session, body, frames)


def read_thread(backend, origin, thread):
    """Fetch one thread's history and prove it belongs to ``(origin, thread)``.

    The hub is not trusted to return the thread that was asked for: a same-titled
    thread on another machine, or a stale fallback, must never be shown as this
    thread's history. Raises ``BackendError`` unless the returned session identity
    matches exactly, and otherwise returns the validated ``Transcript``.
    """
    session, messages = threads.parse_thread(backend.thread(origin, thread))
    if session.get("origin") != origin or session.get("thread") != thread:
        raise BackendError("Hub returned a different thread.")
    return render_history(session, messages)


def capture_anchor(transcript, top, *, following):
    """Capture a reading position as an anchor, from a body character offset.

    ``top`` is the character offset of the topmost visible position in the body
    (the Tk surface's ``@0,0`` index, converted to a character count). ``following``
    is true when the viewport is scrolled to the bottom, so new messages keep the
    reader on the newest message. Returns ``("bottom",)`` or a message anchor
    ``("message", kind, key, within)`` naming the message under ``top`` and the
    character offset within it.
    """
    frames = transcript.frames
    if following or not frames:
        return ("bottom",)
    for frame in frames:
        if top < frame["end"]:
            # A separator belongs to the next visible message.
            return ("message", frame["kind"], frame["key"], max(0, top - frame["start"]))
    return ("bottom",)


def restore_offset(anchor, transcript):
    """Return the character offset in a new body that keeps the anchor's position.

    Following the bottom returns the end of the new body, whatever messages were
    appended or aged out. A message anchor resolves by identity; when that message
    has aged out of the bounded window the reader is pinned to the new oldest
    message rather than left pointing at empty space.
    """
    if not anchor or anchor[0] == "bottom":
        return len(transcript.body)
    _, kind, key, within = anchor
    for frame in transcript.frames:
        if frame["kind"] == kind and frame["key"] == key:
            length = frame["end"] - frame["start"]
            return frame["start"] + min(within, max(length - 1, 0))
    return transcript.frames[0]["start"] if transcript.frames else 0


class SendController:
    """The asynchronous send flow for one thread's composer.

    ``activate`` freezes the text, target and revision at the moment Send was
    clicked. ``run`` is the blocking worker body: it re-checks the destination's
    access snapshot, then sends exactly the frozen text. ``finish`` returns the
    verdict the view applies — the message to show and whether the field may be
    cleared — and refuses to clear when a later edit replaced the captured text.
    """

    def __init__(self, backend, origin, thread, *, composer=None,
                 can_receive=threads.thread_can_receive):
        self.backend = backend
        self.origin = origin
        self.thread = thread
        self.composer = composer if composer is not None else threads.Composer(
            backend, origin, thread)
        self.can_receive = can_receive
        self.activation = None

    @property
    def text(self):
        return self.composer.text

    @property
    def revision(self):
        return self.composer.revision

    def edit(self, text):
        """Track one edit — typed, pasted, cut or cleared — into the scoped draft."""
        return self.composer.edit(text)

    def activate(self, text):
        """Freeze the exact text, target and revision at the moment of Send.

        Returns the activation, or ``None`` when there is nothing to send. The
        revision is captured from the same text the entry actually holds, so a
        paste or any other non-keyboard edit is included before anything goes out.
        """
        if not text or not text.strip():
            return None
        revision = self.composer.edit(text)
        self.activation = {
            "text": text,
            "revision": revision,
            "target": {"origin": self.origin, "thread": self.thread, "via": "text"},
        }
        return self.activation

    def run(self, activation):
        """Blocking worker body: gate on a fresh access snapshot, then send the
        frozen text. Never sends the draft's *current* text, which an edit during
        the access check may have already changed."""
        try:
            ready = self.can_receive(self.backend, self.origin, self.thread)
        except BackendError:
            return UNKNOWN
        if not ready:
            return DeliveryResult("refused", "thread_unavailable")
        return self.composer.send_text(activation["text"], activation["revision"],
                                       backend=self.backend)

    def finish(self, activation, outcome, *, entry_text):
        """The verdict the view applies once the outcome lands.

        Returns ``(message, clear)``. ``clear`` is true only when the entry still
        holds the captured text *and* the scoped draft confirms nothing newer took
        its place — ``send_text`` clears the draft through ``reconcile`` only when
        the captured revision is still current, so an edit (typed, pasted, or
        identical text re-entered under a newer revision) leaves a non-empty draft
        and survives a late acknowledgment.
        """
        if outcome.status in SETTLED:
            clear = (entry_text == activation["text"] and not self.composer.text)
            message = "Message sent." if outcome.status == "delivered" else "Queued for the agent."
        elif outcome.status == "refused":
            clear = False
            if outcome.code == "thread_unavailable":
                message = "This thread cannot receive text from this PC."
            else:
                message = "The hub refused the message. Your draft is kept."
        else:
            clear = False
            message = "Delivery unconfirmed. Check the agent before sending again."
        return message, clear


def _identity_key(frame):
    return frame["kind"], frame["key"]


def unread_count(previous, current):
    """Messages in ``current`` that were not in ``previous``, counted by identity.

    A fresh open has no ``previous`` and reports zero. An appended reply counts once;
    an aged-out or reordered bounded window does not inflate the count, because a
    message already seen keeps its identity.
    """
    if previous is None:
        return 0
    seen = {_identity_key(frame) for frame in previous.frames}
    return sum(1 for frame in current.frames if _identity_key(frame) not in seen)


def access_note(backend, origin, thread):
    """Probe a thread's access snapshot and return a user-facing read-only note.

    An empty string means text is ready; a refusal to read the snapshot (a scope
    change, a pairing replacement) is reported as a check failure, never silently
    treated as ready or as a definitive read-only thread.
    """
    try:
        ready = threads.thread_can_receive(backend, origin, thread)
    except BackendError:
        return "This thread's access could not be checked."
    return "" if ready else "This thread cannot receive text from this PC."


def scroll_target(yview):
    """The fraction to restore after a body refresh, from a surface's ``yview()``.

    A reader at the end (``bottom == 1.0``) follows replies and keeps the newest
    message visible; a reader scrolled above the bottom keeps their place, so the
    refreshed body does not yank them to the newest message.
    """
    top, bottom = yview
    return 1.0 if bottom >= 1.0 else top


class ThreadRefresher:
    """A coalescing poll of one open thread's transcript.

    The page supplies the facilities it already has — ``schedule(delay_seconds,
    fn)`` and ``cancel(token)`` for pacing, ``submit(blocking_fn, on_ok, on_fail)``
    for the worker, and ``alive()`` for the window/pairing lifetime — and a
    ``render(body)`` callback that draws the latest transcript. The refresher never
    holds a widget or the pairing epoch itself; the view maps its callbacks onto
    the real facilities, so the same methods a GUI-free test drives are the ones
    the tray uses.

    At most one fetch runs at a time. A tick that lands while a fetch is in flight
    is remembered as "one more" instead of starting in parallel, and every callback
    is dropped once ``alive()`` turns false or ``stop`` is called, so closing the
    window or replacing the pairing ends all refresh work.
    """

    def __init__(self, backend, origin, thread, *, schedule, cancel, submit, alive,
                 render, transcript=read_thread, on_error=None, interval=4.0):
        self.backend = backend
        self.origin = origin
        self.thread = thread
        self.schedule = schedule
        self.cancel = cancel
        self.submit = submit
        self.alive = alive
        self.render = render
        self.transcript = transcript
        self.on_error = on_error if on_error is not None else (lambda _exc: None)
        self.interval = interval
        self._timer = None
        self._running = False
        self._again = False
        self._stopped = False
        self._paused = True

    def start(self, *, immediate=False):
        """Begin polling. ``immediate`` fetches now (right after a send); the timer
        is always armed so the next poll still arrives on schedule."""
        if self._stopped or not self._paused:
            return
        self._paused = False
        self._arm()
        if immediate:
            self._fetch()

    def stop(self):
        """End all refresh work: cancel the timer and ignore every in-flight reply."""
        self._stopped = True
        self.pause()

    def pause(self):
        """Suspend polling while the page is hidden."""
        self._paused = True
        self._again = False
        if self._timer is not None:
            self.cancel(self._timer)
            self._timer = None

    def refresh_now(self):
        """Ask for an immediate fetch, coalesced into any in-flight fetch.

        The page calls this after each relevant send so the sent message and any
        reply appear right away, without starting a second fetch in parallel with
        the initial load or with the poll already in flight.
        """
        if self._stopped:
            return
        self._fetch()

    def _arm(self):
        if self._stopped or self._paused or self._timer is not None or not self.alive():
            return
        self._timer = self.schedule(self.interval, self._tick)

    def _tick(self):
        self._timer = None
        if self._stopped or not self.alive():
            return
        self._fetch()
        self._arm()

    def _fetch(self):
        if self._paused:
            return
        if self._running:
            self._again = True       # coalesce: remember, don't run in parallel
            return
        if not self.alive():
            return
        self._running = True

        def done(body):
            self._running = False
            if self._stopped or not self.alive():
                return
            self.render(body)
            self._drain()

        def failed(exc):
            self._running = False
            if self._stopped or not self.alive():
                return
            self.on_error(exc)
            self._drain()

        self.submit(lambda: self.transcript(self.backend, self.origin, self.thread),
                    done, failed)

    def _drain(self):
        # A tick that arrived while this fetch was running became one trailing
        # fetch, never a parallel one; any further ticks coalesce onto it too.
        if self._again:
            self._again = False
            self._fetch()


def available_reply(backend, origin, thread):
    """The most recent spoken reply the hub still lists for one reviewed thread.

    Every line is validated to the thread (origin, thread and a valid clip id) by
    the backend before it is considered, so a malformed or foreign line is never
    offered for replay. A read failure — including a freshly started thread whose
    inbox-lines route is not registered yet — folds into "no reply available"
    rather than a scary error, so replay stays graceful when there simply is no
    reply yet."""
    try:
        lines = backend.thread_lines(origin, thread)
    except BackendError:
        return None
    return max(lines, key=lambda line: line.get("at") or "") if lines else None


class ReplayController:
    """Confirm, download and play one reviewed spoken reply.

    ``play(audio, stop)`` is injected by the app (full-length local playback), so
    this presenter stays free of any audio device and can be driven with a fake
    player in the GUI-free tests. ``run`` re-confirms the exact clip id against the
    reviewed thread, downloads it from a fixed same-hub path, and plays it —
    checking ``stop`` before every step so Stop, a window close or a pairing
    replacement never reaches the player.
    """

    def __init__(self, backend, origin, thread, play):
        self.backend = backend
        self.origin = origin
        self.thread = thread
        self.play = play

    def run(self, clip, stop):
        self.backend.replay(clip["id"], self.origin, self.thread)
        if stop.is_set():
            return
        audio = self.backend.replay_audio(clip["id"])
        if stop.is_set():
            return
        self.play(audio, stop)
