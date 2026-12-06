"""Short, disposable speech about active owner-initiated turns. Called under the hub lock."""
import time
import uuid

import hub_store as store
import speech_policy
from t3_text import clean

NEEDS_DELAY = 5
FRESH_SECONDS = 10
OPENING_WINDOW = 35
MAX_ACTIVE_TURNS = 16
MULTI_THREAD_WINDOW = 15
_INVALID = object()


class TurnState:
    __slots__ = (
        "revision",
        "revision_at",
        "closed_at",
        "closed_revision",
        "announced",
        "pending",
        "phone_opening",
        "phone_published",
        "last_seen",
    )

    def __init__(self):
        self.revision = None
        self.revision_at = 0.0
        self.closed_at = 0.0
        self.closed_revision = None
        self.announced = set()
        self.pending = None          # (key, device, expires)
        self.phone_opening = None    # (group, device, expires, key) before SSE delivery
        self.phone_published = None  # (key, group, device, expires) after SSE delivery
        self.last_seen = 0.0


class KeyUpdates:
    def __init__(self, hub):
        self.hub = hub
        self.focus = None  # None = auto-track eligible turns, (origin, thread) = explicit override, _INVALID = malformed
        self.config_stamp = None
        self.since = time.time()
        self.next_check = 0.0
        self.turns = {}  # (origin, thread) -> TurnState
        self.snapshot_seen = None
        self.last_opening_thread = None
        self.last_opening_at = 0.0

    def _has_phone_opening(self):
        return any(turn.phone_opening is not None for turn in self.turns.values())

    def clear_phone_openings(self):
        for turn in self.turns.values():
            turn.phone_opening = None

    def _find_phone_turn(self, line):
        expires = line.get("prompt_start_expires_at")
        group = line.get("group", line.get("id"))
        device = line.get("device")
        for key, turn in self.turns.items():
            pending = turn.phone_opening
            if pending and pending[:3] == (group, device, expires):
                return key, turn, pending
        return None, None, None

    def _phone_eligible(self, line):
        device = line.get("device")
        if not device or self.hub.last_owner[1]:
            return False
        if self.hub.last_owner == (device, False):
            return True
        if line.get("policy"):
            return any(d == device and c not in self.hub.control_clients for c, d in self.hub.clients.items())
        return False

    def phone_current(self, line):
        _, _, pending = self._find_phone_turn(line)
        if not pending:
            return False
        return time.time() < pending[2] and self._phone_eligible(line)

    def claim_phone(self, line, device):
        # Two subscriptions can briefly overlap during a reconnect. Spend the
        # group once, after checking the live route and thread under the hub lock.
        if device != line.get("device") or not self.phone_current(line):
            return False
        try:
            self.tick(self.hub.changed())
        except (OSError, ValueError) as exc:
            self.clear_phone_openings()
            self.hub.policy.report_error(exc)
        _, turn, pending = self._find_phone_turn(line)
        if not pending or not (time.time() < pending[2] and self._phone_eligible(line)):
            return False
        group, target_device, expires, pkey = pending
        turn.phone_opening = None
        turn.phone_published = (pkey, group, target_device, expires)
        return True

    def _retire_turn(self, key_tuple, turn):
        turn.phone_opening = None
        if turn.phone_published:
            pkey, group, device, expires = turn.phone_published
            turn.phone_published = None
            if time.time() < expires:
                self.hub.emit(
                    "progress_end",
                    dict(progress_key=pkey, group=group, origin=key_tuple[0], thread_id=key_tuple[1], device=device),
                    to=device,
                )
        if turn.pending:
            pkey, device, _ = turn.pending
            store.append_event(
                self.hub.root,
                dict(hook_event_name="PolicyProgressEnd", progress_key=pkey, targets=[device]),
            )
            turn.pending = None

    def retire(self):
        for key_tuple, turn in list(self.turns.items()):
            self._retire_turn(key_tuple, turn)

    def _prune_turns(self, now):
        for key_tuple in list(self.turns):
            turn = self.turns[key_tuple]
            if turn.pending and now >= turn.pending[2]:
                turn.pending = None
            if turn.phone_opening and now >= turn.phone_opening[2]:
                turn.phone_opening = None
            if turn.phone_published and now >= turn.phone_published[3]:
                turn.phone_published = None
            if (turn.pending is None and turn.phone_opening is None and turn.phone_published is None
                    and now - max(turn.last_seen, turn.revision_at, turn.closed_at) > 60):
                del self.turns[key_tuple]
        while len(self.turns) > MAX_ACTIVE_TURNS:
            oldest = min(self.turns, key=lambda k: max(self.turns[k].last_seen, self.turns[k].revision_at))
            self._retire_turn(oldest, self.turns.pop(oldest))

    def configure(self, now):
        try:
            stamp = (self.hub.root / speech_policy.FOCUS_FILE).stat().st_mtime_ns
        except FileNotFoundError:
            stamp = None
        if stamp == self.config_stamp:
            return
        self.retire()
        self.turns.clear()
        self.focus = None
        if stamp is not None:
            try:
                config = speech_policy.load_key_updates(self.hub.root)
            except (OSError, ValueError):
                config = None
            if config:
                self.focus = (config["origin"], config["thread"])
            else:
                self.focus = _INVALID  # Malformed settings silence progress while ordinary speech continues.
        self.since = max(self.since, min(now, stamp / 1e9)) if stamp is not None else max(self.since, now)
        self.config_stamp = stamp

    def finish(self, origin, thread, at):
        try:
            self.configure(time.time())  # The owner may have changed focus between hub ticks.
            if self.focus is _INVALID or not origin or not thread:
                return
            key_tuple = (origin, thread)
            if self.focus is not None and key_tuple != self.focus:
                return
            turn = self.turns.get(key_tuple)
            if turn is None:
                turn = self.turns[key_tuple] = TurnState()
            turn.last_seen = max(turn.last_seen, at)
            if at >= turn.revision_at:
                turn.closed_at = max(turn.closed_at, at)
                turn.closed_revision = turn.revision
                self._retire_turn(key_tuple, turn)
            self._prune_turns(time.time())
        except (OSError, ValueError) as exc:
            self.hub.policy.report_error(exc)  # The final answer must still be delivered.

    def message(self, turn, row, now, agent):
        """(text, expiry, kind). An opening is the thread's first public commentary or shaped
        thinking confirmation for the turn the owner just started."""
        started = turn.revision_at
        if turn.revision not in turn.announced and started >= self.since:
            if row["phase"] == "needs" and NEEDS_DELAY <= now - started < FRESH_SECONDS:
                return f"{agent} needs your input.", started + FRESH_SECONDS, "needs"
            note = row.get("opening")
            if row["phase"] == "working" and note and started <= note["at"] <= now:
                expires = min(note["at"] + FRESH_SECONDS, started + OPENING_WINDOW)
                if now < expires:
                    return note["text"], expires, "opening"
        return None, None, None

    def _resolve_target(self, origin, thread, state, event, settings, now):
        policy = self.hub.policy
        decision = policy.decision(settings, state, event, preview=True)
        if decision["reason"] in ("muted", "quiet_hours", "rule_hold"):
            return None, None, False
        routed = self.hub.reply_route(origin, thread, state, now)
        if routed:
            r_device, r_transport = routed
            if r_transport in store.DESKTOP_TRANSPORTS:
                if not settings["headphones_only"] or r_device in {
                    dev for dev, (on, stamp) in policy.headphones.items()
                    if on and now - stamp <= 90
                }:
                    return r_device, r_transport, True
            elif r_transport == "app" and self.hub.render_phone:
                return r_device, r_transport, True
        targets = decision["targets"]
        device = targets[0] if len(targets) == 1 else state["speaker"]
        transport = next((d["transport"] for d in state["devices"] if d["id"] == device and device in targets), None)
        return device, transport, False

    def tick(self, state):
        monotonic = time.monotonic()
        # A fresh snapshot from the followed (or any) origin is checked on the tick that read it,
        # rather than up to a second later.
        if self.focus is not None and self.focus is not _INVALID:
            stamps = self.hub.inbox.snapshot_stamps(self.focus[0])
        else:
            stamps = self.hub.inbox.all_snapshot_stamps()
        if not self._has_phone_opening() and monotonic < self.next_check and (not stamps or stamps == self.snapshot_seen):
            return
        self.snapshot_seen = stamps
        self.next_check = monotonic + 1
        now = time.time()
        self.configure(now)
        if self.focus is _INVALID:
            return

        if self.focus is not None:
            row = self.hub.inbox.progress_row(*self.focus, now)
            active_rows = {self.focus: row} if (row and row.get("progress_eligible") and row["phase"] in ("working", "needs")) else {}
        else:
            active_rows = {
                (origin, thread): row
                for origin, thread, row in self.hub.inbox.progress_rows(now)
            }

        # Retire turns that left working/needs or lost eligibility.
        for key_tuple, turn in list(self.turns.items()):
            if key_tuple not in active_rows:
                self._retire_turn(key_tuple, turn)

        # First pass: update revision state for all active rows so multi-thread collision detection is accurate.
        ready_turns = []
        for key_tuple, row in sorted(active_rows.items(), key=lambda kv: kv[1].get("phase_at", kv[1].get("at", 0))):
            turn = self.turns.get(key_tuple)
            if turn is None:
                turn = self.turns[key_tuple] = TurnState()
            turn.last_seen = now
            if row["revision"] != turn.revision:
                self._retire_turn(key_tuple, turn)
                started = row.get("phase_at", 0) if row["t3"] else row["at"]
                if started < turn.revision_at:
                    continue
                if started > turn.revision_at:
                    turn.announced.clear()
                turn.revision = row["revision"]
                turn.revision_at = started
            elif row["t3"] and row["phase"] == "working":
                turn.revision_at = max(turn.revision_at, row.get("phase_at", 0))
            if turn.revision == turn.closed_revision or turn.revision_at <= turn.closed_at:
                self._retire_turn(key_tuple, turn)
                continue
            ready_turns.append((key_tuple, turn, row))

        # Count distinct active turns started within MULTI_THREAD_WINDOW.
        concurrent_keys = {
            key_tuple
            for key_tuple, turn, _ in ready_turns
            if turn.revision_at >= self.since and 0 <= now - turn.revision_at <= MULTI_THREAD_WINDOW
        }

        policy = self.hub.policy
        settings = policy.settings()
        for key_tuple, turn, row in ready_turns:
            origin, thread = key_tuple
            agent = clean(row["agent"], 60) or "Your agent"
            text, expires, kind = self.message(turn, row, now, agent)
            if turn.pending and now >= turn.pending[2]:
                turn.pending = None
            if turn.phone_opening and now >= turn.phone_opening[2]:
                turn.phone_opening = None
            if not text and not turn.pending and not turn.phone_opening:
                continue
            title = clean(row["title"] or row["project"], 80)
            event = dict(version=1, kind="speak", agent=agent, project=title, _title=title,
                         _origin=origin, _thread=thread, priority="routine")
            device, transport, routed_by_origin = self._resolve_target(origin, thread, state, event, settings, now)
            desktop = transport in store.DESKTOP_TRANSPORTS
            phone = (transport == "app" and self.hub.render_phone
                     and (routed_by_origin or device == state["speaker"] or device is not None))
            if turn.phone_opening and (not phone or turn.phone_opening[1] != device or not row.get("opening")):
                turn.phone_opening = None
            if turn.pending and (not desktop or turn.pending[1] != device):
                self._retire_turn(key_tuple, turn)
            if not text:
                continue
            multi_thread = (
                len(concurrent_keys) >= 2
                or (
                    self.last_opening_thread is not None
                    and self.last_opening_thread != key_tuple
                    and 0 <= now - self.last_opening_at <= MULTI_THREAD_WINDOW
                )
            )
            turn.announced.add(turn.revision)
            if phone and kind == "opening":
                pkey = uuid.uuid4().hex
                event.update(
                    text=text,
                    _progress_key=pkey,
                    _progress_until=expires,
                    _progress_turn_at=turn.revision_at,
                    _progress_kind=kind,
                )
                if multi_thread:
                    event["_progress_multi_thread"] = True
                line = self.hub.line(
                    event,
                    device,
                    priority="routine",
                    policy=True,
                    targets=[device],
                    prompt_start_expires_at=expires,
                    ephemeral=True,
                    progress_key=pkey,
                    progress_kind=kind,
                    progress_turn_at=turn.revision_at,
                    origin=origin,
                    thread_id=thread,
                )
                self.hub.render(event, line)
                turn.phone_opening = (line["id"], device, expires, pkey)
                self.last_opening_thread = key_tuple
                self.last_opening_at = now
                continue
            if not desktop:
                continue  # Quiet hours, mute, offline or a held route never create a backlog.
            self._retire_turn(key_tuple, turn)
            pkey = uuid.uuid4().hex
            line_id = uuid.uuid4().hex
            event.update(
                text=text,
                _progress_key=pkey,
                _progress_until=expires,
                _progress_turn_at=turn.revision_at,
                _progress_kind=kind,
            )
            if multi_thread:
                event["_progress_multi_thread"] = True
            stamps_origin = self.hub.inbox.snapshot_stamps(origin)
            if kind == "opening" and stamps_origin:
                # Hub-clock stamps only; _spooled_at adds the queue time.
                event["_timing"] = dict(hub_registry_written=stamps_origin[0], hub_registry_read=stamps_origin[1])
            store.append_event(
                self.hub.root,
                dict(
                    hook_event_name="PolicyProgress",
                    speech=event,
                    line=line_id,
                    targets=[device],
                    headphones_only=settings["headphones_only"],
                    priority="routine",
                    replay=False,
                ),
            )
            turn.pending = (pkey, device, expires)
            if kind == "opening":
                self.last_opening_thread = key_tuple
                self.last_opening_at = now
            self.hub.offer_wake_playback(device, line_id, len(text))

        self._prune_turns(now)
