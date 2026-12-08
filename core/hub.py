"""Loopback API and local event relay."""
import base64
from collections import deque
from contextlib import contextmanager, ExitStack
from copy import deepcopy
from functools import cached_property, wraps
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from time import monotonic
from urllib.parse import parse_qs, urlencode, urlsplit
import uuid

import hub_store as store
import hub_auth
import hub_audit
import hub_handoff
import hub_retention
import delivery_receipts as receipts
from hub_http import BodyError, HTTPHandler, HubServer, MAX_STREAMS, event_cursor, event_packet
import inbox_api
import privacy_api
import t3_controls
from t3_text import clean as t3_display_text, event_text as t3_event_text
import device_scope
import hub_routes
from inbox import AUTO_SETTLE_AFTER_S, Inbox
import approval_api
from approvals import Approvals
import rich_cards
import secret_requests
import catalog
import policy_hub
import policy_commands
import phone_wake
from desktop_pair import desktop_binding
from reply_windows import ReplyWindows
from speaker_verification import InvalidEnrollment, SpeakerVerification, VerificationUnavailable
from stt import ModelUnavailable, SpeechToText, _decode, options as recognition_options
import talkback
import language_cli
import router_language
import speech_input
import speech_policy
from key_updates import KeyUpdates
import voice_commands
import voice_timing
from language import detect_language, normalize_language

UTTERANCE_MAX = 4 * 1024 * 1024     # about two minutes of AAC; push-to-talk clips are seconds long
AUDIO_TYPES = {"audio/mp4": "m4a", "audio/m4a": "m4a", "audio/x-m4a": "m4a", "audio/aac": "aac",
               "audio/wav": "wav", "audio/x-wav": "wav", "audio/wave": "wav"}
ENROLLMENT_MAX = 12 * 1024 * 1024
SPOOL_RECORD_MAX = 1024 * 1024
RENDER_MAX = 64
RENDER_PER_ORIGIN = 8
BORDERLINE_HOLD_S = 60
SKIPS_PER_SECOND = 5
REPLY_ROUTE_MAX = 256


def tokens(root):
    return store.token_registry(root / "tokens.json")


def authorized(root, header):
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return False
    digest = hashlib.sha256(token.encode()).hexdigest()
    try:
        entry = hub_auth.match(tokens(root), digest)
    except (OSError, ValueError, RecursionError):
        return None
    device = entry.get("device") if entry else None
    return entry if isinstance(device, str) and store.ID.fullmatch(device) else None


def _follow_watch(open_watch, path, directories, lifetime):
    """One wait callable for the log and any extra directories; the log alone if those cannot be watched."""
    if directories:
        # On Windows files=True watches each path's parent: name a child so the directory itself is watched.
        extra = tuple(Path(d) / "_" for d in directories) if os.name == "nt" else tuple(directories)
        wait = open_watch((path, *extra), lifetime, files=True)
        if wait is not None:
            return wait
    return open_watch((path,), lifetime, files=True)


def follow(path, stop, watch=None):
    """Yield complete records and idle ticks, draining the old inode before reopening.

    A change in a `watch` directory also ends an idle wait. By default that is the log's sibling
    render/ directory when it exists, so a phone part receipt is picked up at once, not on the
    next 0.35 s tick."""
    from hook.file_wake import open_watch

    if watch is None:
        sibling = Path(path).parent / "render"
        watch = (sibling,) if sibling.is_dir() else ()
    with hub_retention.open_tail(path) as initial, ExitStack() as lifetime:
        wait = _follow_watch(open_watch, path, watch, lifetime)
        initial.seek(0, 2)
        yield None
        stream = initial
        fragment = b""
        oversized = False
        retry_until = None
        try:
            while not stop.is_set():
                raw = stream.readline(SPOOL_RECORD_MAX + 1)
                if raw:
                    oversized |= len(fragment) + len(raw) > SPOOL_RECORD_MAX
                    if not oversized:
                        fragment += raw
                    if raw.endswith(b"\n"):
                        if not oversized:
                            yield fragment
                        fragment = b""
                        oversized = False
                    continue
                yield None
                try:
                    stat = path.stat()
                    if not os.path.samestat(os.fstat(stream.fileno()), stat):
                        replacement = hub_retention.open_tail(path)
                        if os.fstat(stream.fileno()).st_size > stream.tell():
                            replacement.close()
                            retry_until = None
                            continue
                        stream.close()
                        stream = replacement
                        lifetime.close()
                        wait = _follow_watch(open_watch, path, watch, lifetime)
                        fragment = b""
                        oversized = False
                    elif stat.st_size < stream.tell():
                        stream.seek(0)
                        fragment = b""
                        oversized = False
                except FileNotFoundError:
                    pass
                except PermissionError:
                    if os.name != "nt":
                        raise
                    # Windows can briefly deny access to the successor during rotation.
                    now = monotonic()
                    if retry_until is None:
                        retry_until = now + 3
                    if now >= retry_until:
                        raise
                    stop.wait(min(.05, retry_until - now))
                    continue
                else:
                    retry_until = None
                if wait is None:
                    stop.wait(.15)
                else:
                    try:
                        # Keep pending file processing prompt and bound stop/rotation checks.
                        wait(.35)
                    except OSError:
                        wait = None
        finally:
            stream.close()


LANGUAGE_VERIFY_INTERVAL_S = 10
LANGUAGE_CHANGE_INTERVAL_S = 2
EVENT_HISTORY_SIZE = 512
# One reconnecting device must not exhaust the global MAX_STREAMS event-stream slots.
MAX_DEVICE_STREAMS = 3


class Subscriber(queue.Queue):
    def __init__(self, sse):
        super().__init__(128)
        self.sse = sse
        self.replay = ()


class Hub:
    def __init__(self, root, render_phone=True, stt_model="small.en", machine=None, language="en",
                 stt_language_detection=False, verification=None, *, auto_send_voice=False, secret_machine=None,
                 stt_options=None, voice_cooldown_seconds=2.0, follow_spoken_origin=True, voice_router=None,
                 auto_settle_after_s=AUTO_SETTLE_AFTER_S):
        self.root = root
        self.render_phone = render_phone
        self.follow_spoken_origin = follow_spoken_origin is not False
        self.voice_router = voice_router if voice_router in ("smart", "deterministic") else None
        self.reply_routes = {}  # (origin, thread) -> (device, timestamp)
        self.language = normalize_language(language)
        self.language_update = threading.Lock()
        self.verified_language_packs = {}
        self.next_language_verification = {}
        self.next_language_change = {}
        self.stt_language_detection = stt_language_detection is True
        self.auto_send_voice = auto_send_voice is True
        self.voice_cooldown_seconds = (float(voice_cooldown_seconds)
                                       if type(voice_cooldown_seconds) in (int, float)
                                       and 1.5 <= voice_cooldown_seconds <= 3.0 else 2.0)
        self.stt_ffmpeg = (stt_options or {}).get("ffmpeg")
        self.machine = machine          # this machine's id for agent sessions running on the main
        self.own_catalog = (0, None)
        self.stt = SpeechToText(stt_model, self.language, self.stt_language_detection, **(stt_options or {}))
        self.verification = verification if verification is not None else SpeakerVerification()
        store.initialize(root)
        hub_retention.sweep(root, startup=True)
        self.reply_windows = ReplyWindows(root)
        self.handoffs = hub_handoff.Handoffs()
        self.inbox = Inbox(root, machine, auto_settle_after_s=auto_settle_after_s)
        self.purges = privacy_api.Purges(self)
        self.receipts = receipts.Ledger(root)
        self.cards = rich_cards.Cards(root, self.emit)
        self.approvals = Approvals(root, self.emit)
        self.preauth_refusals = hub_audit.PreAuthRefusals()
        self.secret_requests = secret_requests.SecretRequests(root, self.emit, machine=secret_machine or machine)
        self.recent = deque(maxlen=20)
        self.recent_origins = {}
        self.clients = {}   # subscriber queue -> paired device id
        self.device_streams = {}  # paired device id -> its SSE subscribers, oldest first
        self.control_clients = set()
        # Keep a previous instance's cursor out of this instance's replay window.
        self.event_sequence = secrets.randbits(52)
        self.event_history = deque(maxlen=EVENT_HISTORY_SIZE)
        self.event_history_floor = self.event_sequence
        self.skip_requests = deque()
        self.stream_slots = threading.BoundedSemaphore(MAX_STREAMS)
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.pending = deque()
        self.render_jobs = {}
        self.borderline_until = {}
        initial = store.state(root)
        self.last_owner = initial["speaker"], initial["muted"]
        self.last_devices = initial["devices"]
        self.last_state = initial
        self.next_storage_warning = {}
        self.next_prune = 0
        self.next_managed_voice = 0
        self.receipt_prune_pending = False
        self.next_wake_sample = 0
        self.render_deadline = 0
        self.policy = policy_hub.SpeechPolicy(self, policy_commands.machine_settings)
        self.key_updates = KeyUpdates(self)

    @cached_property
    def voices(self):
        try:
            return voice_commands.VoiceLibrary(self.root)
        except ValueError as exc:
            raise OSError("invalid voice catalog") from exc

    def transcribe(self, path, names=(), language=None):
        """(transcript, language). Speech to text on this machine; the clip never leaves it."""
        return self.stt.transcribe(path, names, language)

    def prewarm_stt(self):
        try:
            self.stt.prewarm()
        except Exception as exc:
            print(f"STT prewarm: {exc}", file=sys.stderr)
        try:
            self.verification.prewarm()
        except Exception:
            print("Speaker verification prewarm unavailable", file=sys.stderr)

    def prewarm_stt_async(self):
        """Hide the Whisper cold load behind the user's speech: a mic opened or a wake claim arrived."""
        start = getattr(self.stt, "prewarm_async", None)
        if start is None:
            return False
        try:
            return start()
        except Exception as exc:
            print(f"STT prewarm: {type(exc).__name__}", file=sys.stderr)
            return False

    def set_language(self, code, device):
        from hook import routing
        from settings_lock import settings_lock

        if code == self.language:
            return True
        if not self.language_update.acquire(blocking=False):
            raise FileExistsError("Another language change is in progress.")
        try:
            if code == self.language:
                return True
            now = monotonic()
            if self.next_language_change.get(device, now) > now:
                raise FileExistsError("This device recently changed the language.")
            if not self.verify_language_pack(code, device):
                return False
            with settings_lock(routing.local):
                language_cli.save_language(routing.local, code, backup_interval_s=LANGUAGE_CHANGE_INTERVAL_S)
                now = monotonic()
                self.next_language_change = {key: until for key, until in self.next_language_change.items()
                                             if until > now}
                self.next_language_change[device] = now + LANGUAGE_CHANGE_INTERVAL_S
                with self.lock:
                    self.language = self.stt.language = code
                    self.emit("state", self.snapshot())
            return True
        finally:
            self.language_update.release()

    def verify_language_pack(self, code, device):
        from language_packs import pack_dependencies_ready, pack_installed, pack_stamp

        if code == "en":
            return True
        observed = pack_stamp(code)
        if observed is None:
            return False
        stamp, reusable = observed
        if reusable and self.verified_language_packs.get(code) == stamp:
            return pack_dependencies_ready(code)
        now = monotonic()
        if self.next_language_verification.get(device, 0) > now:
            raise FileExistsError("A language pack was recently checked for this device.")
        self.next_language_verification = {key: until for key, until in self.next_language_verification.items()
                                           if until > now}
        self.next_language_verification[device] = now + LANGUAGE_VERIFY_INTERVAL_S
        if not pack_installed(code):
            return False
        if pack_stamp(code) != observed:
            raise FileExistsError("Language pack files changed during verification.")
        if reusable:
            self.verified_language_packs[code] = stamp
        return True

    def catalog(self, origin):
        """A machine's catalog: the main's own is built here (cached a minute); others are what
        their relays published to catalogs/."""
        if origin and origin == self.machine:
            if time.time() - self.own_catalog[0] > 60:
                from hook import routing

                built = catalog.build({"t3_watch": routing.load()[0].get("t3_watch", "auto")})
                device = next((d for d in store.records(self.root) if d["id"] == origin and d["transport"] == "local"), {})
                built.update(origin=self.machine, name=device.get("name", self.machine),
                             platform=routing.machine_platform(), form=device.get("form", "server"))
                self.own_catalog = (time.time(), built)
            return self.own_catalog[1]
        try:
            return json.loads((self.root / "catalogs" / (store.device_id(origin) + ".json")).read_text(encoding="utf8"))
        except (OSError, ValueError):
            return None

    def patch_catalog(self, origin, summary):
        """Show a confirmed summary change before the relay's next catalog upload."""
        if origin == self.machine:
            self.own_catalog = (0, None)
            return
        path = self.root / "catalogs" / (store.device_id(origin) + ".json")
        try:
            data = json.loads(path.read_text(encoding="utf8"))
        except (OSError, ValueError):
            return
        data["summary"] = dict(data.get("summary") or {}, **summary)
        store.write(path, json.dumps(data))

    def catalog_origins(self):
        folder = self.root / "catalogs"
        if self.machine:
            yield self.machine
        for path in sorted(folder.glob("*.json")):
            if path.stem != self.machine and store.ID.fullmatch(path.stem):
                yield path.stem

    def machines(self):
        out = []
        for origin in self.catalog_origins():
            data = self.catalog(origin)
            if not data:
                continue
            age = time.time() - float(data.get("observed") or 0)
            out.append(dict(origin=origin, name=data.get("name") or origin, platform=data.get("platform"),
                            form=data.get("form"), online=origin == self.machine or age < 300,
                            t3=bool(data.get("t3")), rev=data.get("rev"), agents=len(data.get("agents", [])),
                            local=len(data.get("local", [])), summary=data.get("summary")))
        return out

    def command(self, origin, kind, fields, wait=None):
        return store.read(self.root, dict(fields, id=uuid.uuid4().hex, at=time.time(), to=origin), wait=wait, kind=kind)

    def live_sessions(self, *, readonly=False):
        now = time.time()
        base = [s for s in store.sessions(self.root) if now - s.get("at", 0) <= talkback.LIVE_S]
        if isinstance(getattr(self, "inbox", None), Inbox):
            seen = {(s.get("origin"), s.get("thread")) for s in base}
            for s in self.inbox.t3_sessions(max_age=talkback.LIVE_S):
                key = (s["origin"], s["thread"])
                if key not in seen:
                    seen.add(key)
                    base.append(s)
            base.sort(key=lambda s: -s.get("at", 0))
        return self.cards.sessions(base, readonly=readonly)

    def heard(self, device, result):
        """Audit line for one utterance or typed route: transcript, verdict and target. No audio."""
        try:
            store.talk(self.root, "log", json.dumps(dict(
                id=uuid.uuid4().hex, mic=device, transcript=result["transcript"][:4000], verdict=result["verdict"],
                candidates=[c["label"] for c in result["candidates"]][:5],
                verification=result.get("verification"))))
        except (OSError, ValueError):
            pass

    def borderline_hold(self, device, *, start=False, desktop=False):
        from wake_remote import hold_active, set_hold

        with self.lock:
            now = time.monotonic()
            self.borderline_until = {key: expires for key, expires in self.borderline_until.items() if expires > now}
            if start:
                self.borderline_until[device] = now + BORDERLINE_HOLD_S
                if desktop:
                    set_hold(self.root, device)
            return device in self.borderline_until or hold_active(self.root, device)

    def voice_policy(self):
        return dict(auto_send_voice=self.auto_send_voice, voice_cooldown_seconds=self.voice_cooldown_seconds)

    def stt_voice_policy(self):
        return dict(auto_send_voice=self.auto_send_voice, cooldown_seconds=self.voice_cooldown_seconds)

    def verification_enabled(self):
        try:
            return self.verification.status().get("enrolled") is not False
        except (VerificationUnavailable, AttributeError, OSError):
            return True

    def snapshot(self, recent=True, *, origin=None):
        from wake_remote import PLAYBACK_TAIL_S, playback_gate

        with self.lock:
            result = store.state(self.root, {device for client, device in self.clients.items()
                                            if client not in self.control_clients})
            result.update(language=self.language, stt_language_detection=self.stt_language_detection)
            result.update(self.voice_policy())
            result["delivery_receipts"] = True
            result["event_sequence"] = self.event_sequence
            now = time.time()
            phone_wake_enabled = phone_wake.enabled(self)
            until, valid_until, reason = playback_gate(self.root, now)
            if phone_wake_enabled and valid_until <= now:
                until = max(until, now + PLAYBACK_TAIL_S)
            result["speaking"] = {"active": until > now, "until": until}
            if phone_wake_enabled:
                result["speaking"].update(reason)
            result["language_requirements"] = {code: language_cli.requirements(code) for code in language_cli.PACK_MB.keys() | {"en"}}
            result["reply_window"] = dict(self.reply_windows.settings)
            if phone_wake_enabled:
                result["phone_wake_tickets"] = True
            if recent:
                result["recent"] = self.recent_lines(origin)
            return result

    def note_reply_route(self, origin, thread, device, now=None):
        """Remember which device originated a prompt for (origin, thread) so replies follow it."""
        if (not isinstance(origin, str) or not store.ID.fullmatch(origin)
                or not isinstance(thread, str) or not store.THREAD.fullmatch(thread)
                or not isinstance(device, str) or not store.ID.fullmatch(device)):
            return
        if not self.follow_spoken_origin:
            return
        from relay_writes import REPLY_ROUTES_FILE, REPLY_ROUTE_TTL_S, reply_route_key

        at = time.time() if now is None else now
        with self.lock:
            self.reply_routes[(origin, thread)] = (device, at)
            cutoff = at - REPLY_ROUTE_TTL_S
            for key, (_, stamp) in list(self.reply_routes.items()):
                if stamp < cutoff:
                    del self.reply_routes[key]
            while len(self.reply_routes) > REPLY_ROUTE_MAX:
                oldest = min(self.reply_routes, key=lambda k: self.reply_routes[k][1])
                del self.reply_routes[oldest]
            try:
                store.write(self.root / REPLY_ROUTES_FILE, json.dumps(
                    {reply_route_key(*key): route for key, route in self.reply_routes.items()}))
            except OSError as exc:
                self.storage_warning("reply routes", exc)

    def reply_route(self, origin, thread, state, now=None):
        """Return (device, transport) if follow_spoken_origin has a live, unmuted route."""
        if not self.follow_spoken_origin or not origin or not thread:
            return None
        if state.get("muted") or state.get("speaker") == "muted":
            return None
        from relay_writes import REPLY_ROUTE_TTL_S

        at = time.time() if now is None else now
        with self.lock:
            entry = self.reply_routes.get((origin, thread))
            if not entry:
                return None
            device, stamp = entry
            if at - stamp > REPLY_ROUTE_TTL_S or at < stamp - 5:
                self.reply_routes.pop((origin, thread), None)
                return None
            dev = next((d for d in state["devices"] if d["id"] == device), None)
            if not dev:
                return None
            transport = dev.get("transport")
            if transport == "app":
                live_sse = any(d == device and c not in self.control_clients for c, d in self.clients.items())
                return (device, "app") if (live_sse and self.render_phone) else None
            if transport in store.DESKTOP_TRANSPORTS:
                bound = store.follower_bound(self.root, dev)
                live = (bound is True) or (bound is None and dev.get("online") is not False)
                return (device, transport) if live else None
            return None

    def recent_lines(self, origin):
        with self.lock:
            return [line for line in self.recent if origin is None
                    or self.recent_origins.get(line["id"], line.get("origin")) == origin]

    def _record_event(self, event, data, to):
        self.event_sequence += 1
        entry = self.event_sequence, event, deepcopy(data), to
        self.event_history.append(entry)
        return entry

    def clear_event_history(self):
        with self.lock:
            self.event_history.clear()
            self.event_history_floor = self.event_sequence

    @staticmethod
    def event_payload(event, data, to, device, control_only, own):
        if to is not None and device != to:
            return None
        if event in ("window", secret_requests.EVENT) and device != data["device"]:
            return None
        if event == "desktop.counts" and not control_only:
            return None
        if not device_scope.event_allowed(event, data, own):
            return None
        if event == "approval":
            if control_only and not approval_api.desktop_allowed(device):
                return None
            if not control_only and device != data["device"]:
                return None
            return {key: data[key] for key in ("id", "state")}
        if event == secret_requests.EVENT:
            return {}
        payload = policy_commands.client_event(event, device_scope.state(data, own) if event == "state" else data,
                                               device)
        if event == "line" and control_only:
            payload = dict(payload, origin=device_scope.source(data))
        return device_scope.public(payload)

    def emit(self, event, data, *, to=None):
        with self.lock:
            if event == "line" and "prompt_start_expires_at" in data:
                # Openings are live only. Never seed reconnect history or inbox replay.
                to = data["device"]
                if (not data.get("audio") or data.get("part", 0) != 0
                        or not self.key_updates.phone_current(data)):
                    return
            elif event == "line":
                if data.get("audio"):
                    self.wake_playback(data.get("device"), data.get("group") or data["id"])
                self.inbox.remember_clip(dict(data, origin=device_scope.source(data)))
                if data.get("part", 0):
                    previous = next((item for item in self.recent if item.get("group") == data["group"]), None)
                    if previous:
                        self.recent.remove(previous)
                self.recent.append(device_scope.public(data))
                self.recent_origins[data["id"]] = device_scope.source(data)
                self.recent_origins = {line["id"]: self.recent_origins.get(line["id"]) for line in self.recent}
            entry = self._record_event(event, data, to)
            for client, device in self.clients.copy().items():
                control_only = client in self.control_clients
                own = device_scope.origin_limit(device, control_only)
                payload = self.event_payload(event, data, to, device, control_only, own)
                if payload is None:
                    continue
                if event == "skip" and client.qsize() >= client.maxsize - 1:
                    continue  # Leave room for other events on a slow stream.
                try:
                    client.put_nowait(entry if client.sse else (event, payload))
                except queue.Full:
                    self.clients.pop(client, None)

    def skip(self, pairing):
        """Route a Skip using the speaker selected when the hub accepts it."""
        with self.lock:
            now = monotonic()
            while self.skip_requests and self.skip_requests[0][0] <= now - 1:
                self.skip_requests.popleft()
            if sum(key == pairing for _, key in self.skip_requests) >= SKIPS_PER_SECOND:
                return False
            self.route_skip()
            self.skip_requests.append((now, pairing))
            return True

    def route_skip(self):
        from desktop_control import route_skip
        from hook import routing

        with self.lock:
            route_skip(self.root, self.machine, routing.ROOT, emit_phone=self.emit)

    def wake_playback(self, device, line, **timing):
        from wake_remote import monitoring, playback

        try:
            if monitoring(self.root):
                playback(self.root, device, line, **timing)
        except (OSError, ValueError, TypeError):
            pass  # A wake bookkeeping failure must not drop speech.

    def offer_wake_playback(self, device, line, chars):
        from wake_remote import offer_seconds

        tracked = isinstance(line, str) and bool(store.GROUP_ID.fullmatch(line))
        self.wake_playback(device, line if tracked else uuid.uuid4().hex,
                           seconds=offer_seconds(chars, tracked=tracked))

    def changed(self):
        with self.lock:
            state = self.snapshot(False)
            owner = state["speaker"], state["muted"]
            def picker(devices):
                return [{k: v for k, v in d.items() if k != "last_seen" and (k != "online" or d["transport"] == "local")}
                        for d in devices]
            if owner != self.last_owner or picker(state["devices"]) != picker(self.last_devices):
                if owner != self.last_owner:
                    self.reply_windows.reset()
                    self.key_updates.phone_opening = None
                self.last_devices = state["devices"]
                self.last_owner = owner
                self.emit("state", state)
            self.last_devices = state["devices"]
            self.last_state = state
            return state

    def complete_playback(self, device, line, origin, thread, card_id=None):
        if self.last_owner != (device, False):
            return False
        # The final receipt covers all progressive parts of the playback group.
        self.wake_playback(device, re.sub(r"-p[0-9]+$", "", line), complete=True)
        # A playback receipt only reads sessions: never take the cards write lock here.
        target = next((s for s in self.live_sessions(readonly=True)
                       if (s["origin"], s["thread"]) == (origin, thread)), None)
        if not target:
            return False
        title = talkback.card(target)["name"]
        can_reply = bool(talkback.route_kind(target)) and (not card_id or self.cards.voice)
        events = self.reply_windows.complete(line, device, target, title, can_reply)
        if not events:
            return False
        spoken, window = events
        rich_cards.note_playback(self, card_id, origin, thread, device)
        rich_cards.bind_window(self.cards, window)
        self.emit("spoken", spoken)
        if window:
            self.emit("window", window)
        return True

    def desktop_playback(self, event):
        device, line, origin, thread = (event.get(key) for key in ("device", "line", "origin", "thread"))
        if not all(isinstance(value, str) and pattern.fullmatch(value) for value, pattern in
                   zip((device, line, origin, thread), (store.ID, store.GROUP_ID, store.ID, store.THREAD))):
            return
        at = event.get("_spooled_at")
        if type(at) not in (int, float) or not -3 <= time.time() - at <= 15:
            return
        with self.lock:
            self.changed()
            if self.last_owner != (device, False):
                return
            if any(d["id"] == device and d["transport"] in store.DESKTOP_TRANSPORTS for d in self.last_devices):
                offer = self.reply_windows.take_offer(line, device, target=(origin, thread))
                if offer:
                    try:
                        self.complete_playback(device, line, *offer)
                    except sqlite3.OperationalError as exc:
                        # SQLite contention must never take down serve(); the reply window is just not offered.
                        self.storage_warning("playback receipt", exc)

    @contextmanager
    def subscribe(self, device=None, control_only=False, *, sse=False, resume_from=None):
        client = Subscriber(sse)
        try:
            with self.lock:
                self.clients[client] = device
                if sse and device:
                    streams = self.device_streams.setdefault(device, [])
                    streams.append(client)
                    while len(streams) > MAX_DEVICE_STREAMS:
                        self.evict_stream(streams.pop(0))
                if control_only:
                    self.control_clients.add(client)
                elif device:
                    store.client_poll(self.root, device)
                if not sse:
                    client.put_nowait(("state", dict(self.snapshot(False), you=device)))
                elif resume_from is None:
                    client.put_nowait((self.event_sequence, "state", self.snapshot(False), None))
                else:
                    latest = self.event_sequence
                    oldest_cursor = self.event_history[0][0] - 1 if self.event_history else latest
                    if oldest_cursor <= resume_from <= latest:
                        client.replay = tuple(entry for entry in self.event_history if entry[0] > resume_from)
                    else:
                        client.replay = ((latest, "snapshot_required", dict(type="snapshot_required", reason="gap"),
                                          None),)
            yield client
        finally:
            with self.lock:
                self.clients.pop(client, None)
                self.control_clients.discard(client)
                streams = self.device_streams.get(device)
                if streams is not None:
                    if client in streams:
                        streams.remove(client)
                    if not streams:
                        self.device_streams.pop(device, None)

    def evict_stream(self, client):
        """Close a device's oldest SSE stream: its loop exits once it no longer finds itself in clients."""
        self.clients.pop(client, None)
        self.control_clients.discard(client)
        try:
            client.put_nowait(None)  # Wake the stream now instead of at its next keep-alive.
        except queue.Full:
            pass  # A full queue wakes the stream anyway.

    def register_local(self, event):
        """Sessions whose hook ran on the main itself (no _origin): register them here."""
        record = talkback.hub_session(event, self.machine) if self.machine else None
        if record:
            if record.pop("last", None):
                record["finished"] = True
            with store.locked(self.root), (self.root / "sessions.jsonl").open("ab", buffering=0) as f:
                f.write((json.dumps(record, ensure_ascii=False) + "\n").encode("utf8"))
        return record

    def deliver_local(self, records):
        """Talk-back messages and thread reads for sessions on the main: there is no relay here."""
        done = deque(maxlen=500)
        for raw in records:
            if raw is None:
                continue
            try:
                record = json.loads(raw)
            except (ValueError, RecursionError):
                continue
            if not isinstance(record, dict) or record.get("to") != self.machine:
                continue
            key = record.get("id")
            if not isinstance(key, str) or not store.GROUP_ID.fullmatch(key) or key in done:
                continue
            done.append(key)
            try:
                result = talkback.handle(record, self.machine)
                if result is None:
                    continue
                if not isinstance(result, dict) or result.get("id") != key:
                    raise ValueError("invalid local delivery result")
                encoded = json.dumps(result, allow_nan=False)
            except Exception:
                kind = "reply" if record.get("kind") in store.COMMANDS else "result"
                result = dict(id=key, kind=kind, status="failed", detail="Local delivery failed")
                encoded = json.dumps(result)
                print("Local delivery adapter failed", file=sys.stderr)
            try:
                from relay_client import enabled
                verb = "reply" if result.get("kind") == "reply" else "result"
                if enabled():
                    from relay_writes import dispatch
                    dispatch(self.root, self.machine, verb, result, local=True)
                elif verb == "reply":
                    store.write(self.root / "replies" / (key + ".json"), encoded)
                else:
                    store.talk(self.root, verb, encoded)
            except (OSError, ValueError, RecursionError):
                print("Local delivery result could not be stored", file=sys.stderr)

    def accept(self, event):
        from relay_writes import APP_REPLY, CAPTION_REPLY, FOLLOW_REPLY, POLICY_REPLY, REPLY_EVENTS

        from ssh_spool import ordinary_reply

        app = caption = desktop = None
        envelope = event.get("hook_event_name")
        if envelope == "PolicySpeech" and event.get("follow_origin") is True:
            return  # The originating reply already produced its caption.
        if envelope in (APP_REPLY, CAPTION_REPLY, FOLLOW_REPLY, POLICY_REPLY, 'DesktopReply'):
            target, speech = event.get("to", ""), event.get("speech")
            at = event.get("_spooled_at")
            now = time.time()
            origin = speech.get("_origin") if isinstance(speech, dict) else None
            if ((envelope != FOLLOW_REPLY and (not isinstance(target, str) or not store.ID.fullmatch(target)))
                    or not isinstance(origin, str) or not store.ID.fullmatch(origin)
                    or not ordinary_reply(speech)
                    or type(at) not in (float, int) or not now - 90 <= at <= now + 30):
                return
            if envelope == CAPTION_REPLY:
                if target not in ("muted", "unassigned"):
                    return
                caption = target
            elif envelope == APP_REPLY:
                app = target
            elif envelope == 'DesktopReply':
                desktop = target
            elif envelope == POLICY_REPLY and target != "policy":
                return
            event = dict(speech, _spooled_at=at)
        kind = event.get("hook_event_name")
        if kind == "PlaybackComplete":
            return self.desktop_playback(event)
        if kind == "PlaybackOffer":
            with self.lock:
                state = self.changed()
                owner = state["speaker"]
                age = time.time() - float(event.get("_spooled_at", 0))
                if (not state["muted"] and owner == event.get("_origin") and -30 <= age <= 90
                        and any(d["id"] == owner and d["transport"] in store.DESKTOP_TRANSPORTS for d in state["devices"])):
                    if event.get("_reply_line"):
                        self.key_updates.finish(owner, event.get("_thread"), time.time() - age)
                    self.reply_windows.offer_desktop(event, owner)
                    self.offer_wake_playback(owner, event.get("_reply_line") or event.get("_playback_id"),
                                             event.get("_playback_chars"))
            return
        local = None
        try:
            if not str(kind).startswith("Policy"):
                local = self.register_local(event)
        except (OSError, ValueError) as exc:
            print(f"Session registry: {exc}", file=sys.stderr)
        if (local and local["t3"]) or (isinstance(event.get("_thread"), str)
                                       and not event["_thread"].startswith("local:")):
            event = t3_event_text(event)
        if (kind not in policy_hub.SPEECH_EVENTS and event.get("version") != 1
                and not str(kind).startswith("Policy")):
            return
        if envelope == kind and kind in REPLY_EVENTS:
            target = event.get("to")
            if isinstance(target, str) and store.ID.fullmatch(target):
                desktop = target
        recipient = app or desktop or caption
        state = self.changed() if recipient or envelope == FOLLOW_REPLY or event.get("_reply_line") else self.snapshot(False)
        with self.lock:
            if kind == "Stop" or kind in ("PermissionRequest", "Notification") and (
                    speech_policy.classify(event) in ("permission", "question")):
                at = event.get("_spooled_at", time.time())
                if type(at) in (float, int) and -3 <= time.time() - at <= 90:
                    self.key_updates.finish(local["origin"] if local else event.get("_origin", self.machine),
                                            local["thread"] if local else event.get("_thread") or event.get("session_id"),
                                            at)
            if recipient is None and envelope != FOLLOW_REPLY and self.policy.accept(event, state, local):
                return
        if kind == "MessageDisplay" and event.get("version") != 1:
            return
        if envelope == POLICY_REPLY:
            caption = "muted" if state["muted"] else "unassigned"
        if local:
            event = dict(event, _origin=local["origin"], _thread=local["thread"])
        ts = float(event.get("_spooled_at", time.time()))
        if ordinary_reply(event) and recipient is None and -30 <= time.time() - ts <= 90:
            reply_origin = event.get("_origin") or self.machine
            reply_thread = event.get("_thread") or event.get("session_id")
            routed = self.reply_route(reply_origin, reply_thread, state)
            if routed and routed[0] != state["speaker"] and not (self.root / "policy-active").exists():
                r_device, r_transport = routed
                if r_transport == "app" and self.render_phone:
                    line = self.line(event, r_device, policy=True, targets=[r_device])
                    self.render(event, line)
                    return
                if r_transport in store.DESKTOP_TRANSPORTS:
                    key = uuid.uuid4().hex
                    desktop_event = dict(event, _reply_line=key)
                    self.offer_wake_playback(r_device, key, len(speech_policy.event_text(event)))
                    store.append_event(self.root, dict(
                        hook_event_name="PolicySpeech", targets=[r_device], speech=desktop_event, follow_origin=True,
                        line=key, headphones_only=False, priority=speech_policy.classify(event), replay=False))
                    self.emit("line", self.line(event, r_device, targets=[r_device]))
                    return
        if envelope == FOLLOW_REPLY:
            from relay_writes import ordinary_selection, queued_local_reply

            with store.locked(self.root):
                bound = queued_local_reply(self.root, ordinary_selection(self.root), event)
                store.append_event(self.root, bound, already_locked=True)
            return
        owner = caption or recipient or ("muted" if state["muted"] else state["speaker"])
        line = self.line(event, owner)
        if caption or (recipient and (state["muted"] or state["speaker"] != recipient
                                      or (self.root / "policy-active").exists())):
            self.emit("line", line)
            return
        app_speaker = desktop is None and any(d["id"] == owner and d["transport"] == "app" for d in state["devices"] )
        if app is None and -30 <= time.time() - ts <= 90 and not state["muted"] and not app_speaker:
            with self.lock:
                self.reply_windows.offer_desktop(event, owner)
                if owner not in ("", "unassigned", "muted"):
                    self.offer_wake_playback(owner, event.get("_reply_line") or event.get("_playback_id"),
                                             len(speech_policy.event_text(event)))
        if not self.render_phone or not app_speaker or not -30 <= time.time() - ts <= 90:
            self.emit("line", line)
            return
        self.render(event, line)

    def line(self, event, owner, **extra):
        text = (event.get("_spoken_script") or event.get("last_assistant_message")
                or event.get("notification_message") or event.get("message") or event.get("text") or "")
        title = event.get("_title") or event.get("project") or re.split(r"[\\/]", str(event.get("cwd", "")).rstrip("/\\"))[-1]
        ts = float(event.get("_spooled_at", time.time()))
        return dict(id=uuid.uuid4().hex, at=store.iso(ts), device=owner, project=title,
                    _scope_origin=event.get("_origin", self.machine),
                    agent=event.get("_source") or event.get("agent", "claude"), text=str(text)[:300], audio=None,
                    language=speech_input.event_language(event) or detect_language(str(text), self.language), **extra)

    def render(self, event, line):
        with self.lock:
            self._queue_render(event, line)

    def _queue_render(self, event, line):
        origin = event.get("_origin")
        origin = origin if isinstance(origin, str) and store.ID.fullmatch(origin) else None
        scope_origin = device_scope.source(line)
        pending_paths = {job[0] for job in self.pending}
        self.render_jobs = {path: owner for path, owner in self.render_jobs.items()
                            if path in pending_paths or path.exists()}
        if (len(self.pending) >= RENDER_MAX
                or sum(owner == scope_origin for owner in self.render_jobs.values()) >= RENDER_PER_ORIGIN
                or sum(1 for _ in (self.root / "render").glob("*.json")) >= RENDER_MAX):
            return
        thread = event.get("_thread") or event.get("session_id")
        if ((event.get("version") == 1 and event.get("_mcp") is True or
             event.get("hook_event_name") == "Stop" and not str(event.get("session_id", "")).startswith("hearwire-"))
                and origin is not None
                and isinstance(thread, str) and store.THREAD.fullmatch(thread)):
            line.update(origin=origin, thread=thread)
            if event.get("_mcp_card"):
                line["ask_card"] = event["_mcp_card"]
        key = line["id"]
        path = self.root / "render" / f"{time.time_ns()}-{key}.json"
        request = dict(event=event, id=key, device=line["device"])
        if line.get("policy"):
            request["policy"] = True
        store.write(path, json.dumps(request))
        self.render_jobs[path] = scope_origin
        if not self.pending:
            self.render_deadline = time.monotonic() + 120
        self.pending.append((path, device_scope.public(line), 0))

    def storage_warning(self, operation, exc):
        now = time.monotonic()
        if now >= self.next_storage_warning.get(operation, 0):
            self.next_storage_warning[operation] = now + 60
            print(f"Hub {operation}: {exc}", file=sys.stderr)

    def tick(self):
        if time.monotonic() >= self.next_managed_voice:
            import managed_voice
            self.next_managed_voice = time.monotonic() + 1
            try:
                managed_voice.drain(self)
            except (OSError, sqlite3.Error):
                pass  # A committed, unexpired intent remains eligible on the next tick.
        if time.monotonic() >= self.next_wake_sample:
            self.next_wake_sample = time.monotonic() + 5
            try:
                self.sample_wake_playback()
            except (OSError, ValueError, TypeError):
                pass  # Failed observations expire independently of speech delivery.
        try:
            self.preauth_refusals.flush(self.root)
        except OSError:
            pass  # The aggregate must not interrupt hub work or retry in a tight loop.
        try:
            self.approvals.sweep()
        except OSError:
            pass  # Audit storage failure must not interrupt existing hub services.
        with self.lock:
            try:
                state = self.changed()
            except OSError as exc:
                self.storage_warning("state refresh", exc)
                state = None
            if state is not None:
                try:
                    if self.policy.configured():
                        self.policy.tick(state)
                except (OSError, ValueError) as exc:
                    self.policy.report_error(exc)
            devices = self.last_state["devices"] if state is None else state["devices"]
        self.inbox.tick(self.emit, devices)
        with self.lock:
            if state is not None:
                try:
                    self.key_updates.tick(state)
                except (OSError, ValueError) as exc:
                    self.key_updates.clear_phone_openings()
                    self.policy.report_error(exc)
            self._tick_renders()
        sweep_due = time.monotonic() >= self.next_prune
        if sweep_due:
            try:
                hub_retention.sweep(self.root)
                self.cards.prune()
            except OSError as exc:
                self.storage_warning("retention", exc)
            else:
                self.next_prune = time.monotonic() + 10
        if sweep_due or self.receipt_prune_pending:
            try:
                self.receipt_prune_pending = not self.receipts.prune()
            except (OSError, sqlite3.Error):
                self.receipt_prune_pending = False  # Usual sweep for errors other than a busy lock.

    def sample_wake_playback(self):
        from hook import routing
        from wake_remote import desktop_sample, local_sample, refresh_monitor

        if refresh_monitor(self.root, self.machine) and self.machine:
            sample = local_sample(routing.ROOT, routing.settings.get("local_speaker") is not False, time.time())
            if sample is not None:
                desktop_sample(self.root, self.machine, dict(op="playback", **sample), local=True)

    def _tick_renders(self):
        while self.pending:
            path, line, part = self.pending[0]
            ready = path.with_suffix(f".p{part}")
            if ready.exists():
                try:
                    info = json.loads(ready.read_text(encoding="utf8"))
                    ready.unlink()
                except PermissionError:  # Windows may briefly hold the producer's renamed receipt.
                    if time.monotonic() < self.render_deadline:
                        break
                    raise
                self.render_deadline = time.monotonic() + 120
                group = line.get("group", line["id"])
                key = f"{group}-p{part}"
                text = " ".join(filter(None, [line["text"] if part else "", info["text"]]))
                playable = policy_commands.can_play(self, line)
                audio = f"/v1/audio/{key}.m4a" if info["text"] and playable else None
                item = dict(line, id=key, group=group, part=part, final=info["final"],
                            audio=audio, text=text or line["text"],
                            language=speech_input.event_language(info) or line["language"])
                if line.get("policy") and self.policy.rendered(group, key, info["text"], info["final"], bool(audio)):
                    item["playback_ack"] = True
                if (playable and info["final"] and item.get("thread")
                        and self.last_owner == (item["device"], False)
                        and (audio or (info.get("complete") is True and part and line.get("audio")))):
                    self.reply_windows.offer(key, item["device"], item["origin"], item["thread"], item.get("ask_card"))
                    item["playback_ack"] = True
                self.emit("line", dict(item, _scope_origin=self.render_jobs.get(path, device_scope.source(item))))
                if info["final"]:
                    self.pending.popleft()
                else:
                    self.pending[0] = path, item, part + 1
                continue
            receipt = path.with_suffix(".done")
            if receipt.exists():
                info = json.loads(receipt.read_text(encoding="utf8"))
                if info is not None and policy_commands.can_play(self, line):
                    line.update(audio=f"/v1/audio/{line['id']}.m4a", text=info[:300])
                receipt.unlink()
            elif time.monotonic() < self.render_deadline:
                break
            else:
                path.unlink(missing_ok=True)
            self.pending.popleft()
            self.render_deadline = time.monotonic() + 120
            if part:
                line = dict(line, id=f"{line['group']}-p{part}", part=part, final=True, audio=None)
            self.emit("line", dict(line, _scope_origin=self.render_jobs.get(path, device_scope.source(line))))

    def run(self, records=None):
        if records is None:
            records = follow(self.root / "events.jsonl", self.stop)
        next_advertisement = 0
        for raw in records:
            if time.monotonic() >= next_advertisement:
                try:
                    (self.root / '.bound-hub-v1').touch(mode=0o600)
                except OSError as exc:
                    self.storage_warning("advertisement", exc)
                next_advertisement = time.monotonic() + 10
            if raw:
                try:
                    event = json.loads(raw)
                    if isinstance(event, dict):
                        self.accept(event)
                except (ValueError, TypeError, OverflowError, OSError, sqlite3.OperationalError) as exc:
                    print(f"Skipping event: {exc}", file=sys.stderr)
            try:
                self.tick()
            except OSError as exc:
                self.storage_warning("tick", exc)


def upload_timer(handler, kind):
    """A voice_timing.Upload for this request with HEARWIRE_CAPTURE_TIMING=1, else None."""
    if os.environ.get("HEARWIRE_CAPTURE_TIMING") != "1":
        return None
    content = handler.headers.get("Content-Type", "").partition(";")[0].strip().lower()
    return voice_timing.Upload(kind, monotonic, getattr(handler, "_arrived", None), audio=AUDIO_TYPES.get(content),
                               capture_id=handler.headers.get(voice_timing.CAPTURE_HEADER))


@contextmanager
def timing_upload(handler, timer):
    """Own one upload timer: replies stamp it, and its row is written on every exit."""
    handler._upload_timer = timer
    try:
        yield timer
    except BaseException as exc:
        if timer is not None:
            timer.respond(exc.status if isinstance(exc, BodyError) else None)
        raise
    finally:
        handler._upload_timer = None
        if timer is not None:
            timer.save(handler.hub.root)


def timed_upload(kind):
    """With HEARWIRE_CAPTURE_TIMING=1, one voice_timing row per audio upload, written on every exit."""
    def wrap(endpoint):
        @wraps(endpoint)
        def run(self):
            timer = getattr(self, "_upload_timer", None)
            if isinstance(timer, voice_timing.Upload):   # dispatch_request owns it: a receipt read the body
                return endpoint(self, timer)
            with timing_upload(self, upload_timer(self, kind)) as timer:
                return endpoint(self, timer)
        return run
    return wrap


class Handler(HTTPHandler):
    @property
    def hub(self):
        return self.server.hub

    def reply(self, value, status=200, content_type="application/json"):
        timer = getattr(self, "_upload_timer", None)
        if timer is not None:
            timer.respond(status)
        if (getattr(self, "command", None) == "POST" and self.path in ("/v1/tell", "/v1/thread/message")
                and isinstance(value, dict) and 200 <= status < 300):
            if value.get("status") == "delivered":
                value = dict(value, ack="sent")
            elif value.get("status") == "queued":
                value = dict(value, ack="queued")
        pending = getattr(self, "_pending_receipt", None)
        if pending is not None:
            self._pending_receipt = None
            try:
                result = receipts.status_fields(pending.route, status, value)
                saved = self.hub.receipts.finish(pending.pair, pending.key, pending.reservation, pending.match, status, result)
            except (OSError, sqlite3.Error):
                saved = None
            # The original response is available to this client even if the outcome ledger fails.
            if isinstance(value, dict):
                receipt = saved.public(pending.key_hash) if saved else dict(receipts.UNKNOWN, keySha256=pending.key_hash)
                value = dict(value, receipt=receipt, replayed=False)
        body = value if isinstance(value, bytes) else json.dumps(value).encode()
        self.send_response(status)
        # Every hub reply belongs to the paired device that asked for it.
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def authenticate(self):
        if getattr(self, "_authenticated", False):
            return True
        entry = authorized(self.hub.root, self.headers.get("Authorization", ""))
        if not entry:
            hub_audit.note_preauth_refusal(self)
            self.reply({"error":"unauthorized"}, 401)
            return False
        self.admit_authenticated()
        self.device = entry["device"]
        self.device_form = entry.get("form", "phone")
        self.control_only = entry.get("form") in ("laptop", "desktop")
        self._authenticated = True
        return True

    def dispatch_request(self):
        self._arrived = monotonic() if os.environ.get("HEARWIRE_CAPTURE_TIMING") == "1" else None
        self._upload_timer = None
        self._authenticated = False
        self._parsed_body = None
        self._receipt_body = self._pending_receipt = None
        self._buffer_receipt_body = False
        try:
            target = urlsplit(self.path)
        except ValueError:
            return t3_controls.error(self, 400, "invalid_input")
        route, match = hub_routes.find(self.command, target.path)
        relay = target.path.startswith("/v1/relay/")
        if relay:
            entry = authorized(self.hub.root, self.headers.get("Authorization", ""))
            self.control_only = bool(entry and entry.get("form") in device_scope.DESKTOP)
            self.device = entry["device"] if entry else None
        elif not self.authenticate():
            return
        if not relay and self.command == "POST" and self.headers.get(receipts.HEADER) is not None:
            from wake_remote import MAX_BODY as wake_limit

            limits = dict(utterance_limit=UTTERANCE_MAX, voice_limit=approval_api.VOICE_MAX, wake_limit=wake_limit)
            self._buffer_receipt_body = bool(receipts.action(target.path, {}, **limits) or target.path == "/v1/t3/action")
        try:
            if not hub_routes.permits(self, route, match, target.query):
                return t3_controls.error(self, 403, "forbidden")
        except (ValueError, TypeError):
            return t3_controls.error(self, 400, "invalid_input")
        if route is None:
            if relay:
                try:
                    rich_cards.relay_origin(self)
                except rich_cards.CardError as exc:
                    return t3_controls.error(self, exc.status, exc.code)
            return t3_controls.error(self, 404, "not_found")
        if self._buffer_receipt_body:
            # The receipt reads an utterance body before its endpoint runs, so its timing starts here.
            with timing_upload(self, upload_timer(self, "utterance") if target.path == "/v1/utterance" else None):
                return self.dispatch_app_route(route) if self.begin_receipt(target, limits) else None
        return self.dispatch_app_route(route)

    def dispatch_app_route(self, route):
        adapters = {"approval": approval_api.dispatch, "secrets": secret_requests.dispatch,
                    "cards": rich_cards.dispatch, "inbox": inbox_api.handle, "t3": t3_controls.handle,
                    "privacy": privacy_api.dispatch}
        if route.endpoint in ("inbox", "t3"):
            return adapters[route.endpoint](self, self.command)
        if route.endpoint in adapters:
            return adapters[route.endpoint](self)
        return getattr(self, route.endpoint)()

    def receipt_keys(self, key, raw=b""):
        token = self.headers["Authorization"].partition(" ")[2]
        return receipts.fingerprints(token, key, self.path, self.headers, raw)

    def begin_receipt(self, target, limits):
        fields = self.headers.get_all(receipts.HEADER)
        if len(fields) != 1 or not receipts.valid(receipts.KEY, fields[0]):
            t3_controls.error(self, 400, "invalid_idempotency_key")
            return False
        path = target.path
        item = receipts.action(path, {}, **limits)
        cap = item[1] if item else 16384  # /v1/t3/action is classified by its existing JSON action.
        if item and item[0].startswith("approval_"):
            raw = rich_cards.read_bounded(self, cap, oversized=True)
        else:
            raw = rich_cards.read_bounded(self, cap)
        timer = getattr(self, "_upload_timer", None)
        if isinstance(timer, voice_timing.Upload):
            timer.body_read(raw)
        obj = {}
        if path != "/v1/utterance" and (not item or item[0] != "approval_voice"):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    obj = parsed
            except (ValueError, RecursionError):
                pass  # The endpoint still applies its existing request decoder.
        item = receipts.action(path, obj, **limits)
        if not item:
            return True
        name, _ = item
        own = device_scope.limit(self)
        # Record actual destination/thread/request IDs once the native handler has
        # resolved its authorized resource. Do not copy client body fields into the ledger.
        match = receipts.identity(own)
        key_hash = receipts.key_sha256(fields[0])
        pair, key, fingerprint = self.receipt_keys(fields[0], raw)
        try:
            decision, record = self.hub.receipts.reserve(pair, key, fingerprint, name, match)
        except (OSError, sqlite3.Error):
            t3_controls.error(self, 503, "receipts_unavailable")
            return False
        if decision == "reserved":
            self._pending_receipt = receipts.Pending(pair, key, key_hash, record, name, match)
            return True
        if decision == "full":
            t3_controls.error(self, 429, "receipts_full")
        elif not self.receipt_origin_permitted(record):
            self.reply({"receipt": dict(receipts.UNKNOWN, keySha256=key_hash), "replayed": True}, 409)
        elif decision == "conflict":
            t3_controls.error(self, 409, "idempotency_conflict")
        else:
            self.reply({"receipt": record.public(key_hash), "replayed": True}, record.status or 409)
        return False

    def delivery_receipt(self):
        url = urlsplit(self.path)
        if url.query or url.fragment:
            return t3_controls.error(self, 400, "invalid_input")
        request_key = url.path.rsplit("/", 1)[1]
        key_hash = receipts.key_sha256(request_key)
        pair, key, _ = self.receipt_keys(request_key)
        try:
            record = self.hub.receipts.get(pair, key)
        except (OSError, sqlite3.Error):
            return t3_controls.error(self, 503, "receipts_unavailable")
        if record is None or not self.receipt_origin_permitted(record):
            return self.reply(dict(receipts.UNKNOWN, keySha256=key_hash))
        return self.reply(record.public(key_hash))

    def receipt_origin_permitted(self, record):
        origin = record.identity.get("origin")
        if self.control_only:
            if record.route.startswith("secret_") or record.route == "approval_voice":
                return False
            if record.route in ("approval_answer", "card_photo") or record.route.startswith("t3_"):
                return t3_controls.may_control(self, origin)
        return device_scope.permits(self, origin)

    do_GET = do_POST = do_PUT = do_DELETE = dispatch_request

    def desktop_counts(self):
        """Only counts from this desktop's origin, even with cross-machine access."""
        approvals = self.hub.approvals
        secrets = self.hub.secret_requests
        with approvals.lock:
            now = time.monotonic()
            approval_count = sum(r.review["origin"] == self.device and not r.consumed
                                 and r.deadline > now and r.state in ("pending", "approve_pending")
                                 for r in approvals.requests.values())
        with secrets.lock:
            now = secrets.clock()
            secret_count = sum(r.card["machine"] == self.device and r.deadline > now and r.state == "pending"
                               for r in secrets.requests.values())
        return dict(pending_approvals=approval_count, pending_secret_requests=secret_count)

    def get_app(self):
        if self.path == "/v1/state":
            if not self.control_only:
                import phone_pair

                store.client_poll(self.hub.root, self.device)
                if self.device_form in ("phone", "tablet") and phone_pair.consume_first_connect_switch(
                    self.hub.root, self.headers.get("Authorization", "")
                ):
                    self.hub.changed()
            state = policy_commands.client_state(self.hub.snapshot(origin=device_scope.limit(self)), self.device)
            if self.control_only:
                state.update(self.desktop_counts())
            self.advertise_voice_settings(state)
            return self.reply(dict(state, device_form=self.device_form))
        if self.path == "/v1/devices/pair-phone":
            import phone_pair

            return phone_pair.handle_get(self)
        if self.path == policy_commands.RULES:
            return policy_commands.rules(self)
        if self.path == "/v1/settings/reply-window":
            return self.reply(self.hub.snapshot(False)["reply_window"])
        if self.path == policy_commands.SETTINGS:
            return policy_commands.settings(self)
        if self.path == "/v1/voiceprint":
            return self.voiceprint()
        if self.path == "/v1/machines":
            machines = self.hub.machines()
            if self.control_only:
                for machine in machines:
                    if machine["origin"] != self.device:
                        machine["summary"] = None
                    if not device_scope.permits(self, machine["origin"]):
                        machine.update(agents=0, local=0)
            return self.reply(dict(machines=machines))
        if self.path == "/v1/voices":
            try:
                return self.reply(voice_commands.picker_state(
                    self.hub.voices.snapshot(), allow_download=self.device_form in ("phone", "tablet")))
            except (OSError, ValueError) as exc:
                print(f"Voice catalog: {exc}", file=sys.stderr)
                return self.reply({"error": "voice catalog unavailable", "code": "voice_unavailable"}, 503)
        match = re.fullmatch(r"/v1/voices/([a-z][a-z0-9_-]{0,63})/preview\.m4a", self.path)
        if match:
            return self.voice_preview(match[1])
        match = re.fullmatch(r"/v1/machines/(" + store.ID.pattern + r")/catalog", self.path)
        if match:
            found = self.hub.catalog(match[1])
            return self.reply(dict(t3_controls.device_catalog(self, match[1], found),
                                   auto_send_voice=self.hub.auto_send_voice)) if found else self.reply(
                {"error": "unknown machine", "code": "not_found"}, 404)
        if self.path.startswith("/v1/thread?"):
            return self.thread()
        if self.path == "/v1/stt-hints":
            return self.reply(dict(names=speech_input.session_names(device_scope.sessions(self))[:12],
                                   heard_as=router_language.read_heard_as(), language=self.hub.language,
                                   verification_enabled=self.hub.verification_enabled(),
                                   **self.hub.stt_voice_policy()))
        if self.path == "/v1/sessions":
            now = time.time()
            return self.reply(dict(sessions=[rich_cards.session_card(s, now) for s in device_scope.sessions(self)],
                                   **self.hub.voice_policy()))
        match = re.fullmatch(rf"/v1/audio/({store.LINE_ID.pattern})\.m4a", self.path)
        if match:
            if device_scope.limit(self) is not None:
                clip = self.hub.inbox.clip(match[1])
                if not clip or not device_scope.permits(self, clip.get("origin")):
                    return t3_controls.error(self, 403, "forbidden")
            path = self.hub.root / "audio" / (match[1] + ".m4a")
            try:
                if time.time() - path.stat().st_mtime < store.AUDIO_TTL_S:
                    return self.reply(path.read_bytes(), content_type="audio/mp4")
            except FileNotFoundError:
                pass
        self.reply({"error":"not found"}, 404)

    def events(self):
        if not self.hub.stream_slots.acquire(blocking=False):
            return self.reply({"error": "event_stream_limit", "code": "event_stream_limit"}, 503)
        try:
            values = parse_qs(urlsplit(self.path).query, keep_blank_values=True).get("resumeFrom")
            cursor = event_cursor(values if values is not None else self.headers.get_all("Last-Event-ID"))
            self.stream_events(cursor)
        finally:
            self.hub.stream_slots.release()

    def stream_events(self, cursor):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.connection.settimeout(20)
        with self.hub.subscribe(self.device, self.control_only, sse=True, resume_from=cursor) as client:
            counts = None
            replay = iter(client.replay)
            client.replay = ()
            while client in self.hub.clients and not self.hub.stop.is_set():
                entry = next(replay, None)
                historical = entry is not None and entry[1] != "snapshot_required"
                if entry is None:
                    try:
                        entry = client.get(timeout=15)
                    except queue.Empty:
                        if self.control_only:
                            current = self.desktop_counts()
                            if current != counts:
                                with self.hub.lock:
                                    if not client.empty():
                                        continue  # Send already queued events before assigning a later sequence.
                                    entry = self.hub._record_event("desktop.counts", current, self.device)
                packet = b": keep-alive\n\n"
                opening = None
                if entry is not None:
                    sequence, event, raw, to = entry
                    is_opening = event == "line" and "prompt_start_expires_at" in raw
                    if historical and (is_opening or sequence <= self.hub.event_history_floor):
                        continue
                    if event == "skip" and not store.skip_fresh(raw["at"], time.time()):
                        continue
                    own = device_scope.limit(self)
                    data = self.hub.event_payload(event, raw, to, self.device, self.control_only, own)
                    if data is None:
                        continue
                    if event == "state":
                        data = dict(data, device_form=self.device_form, event_sequence=sequence)
                        self.advertise_voice_settings(data)
                        if self.control_only:
                            counts = self.desktop_counts()
                            data.update(counts)
                    elif event == "desktop.counts":
                        counts = data
                    packet = event_packet(event, data, sequence)
                    if is_opening:
                        opening = data
                if not authorized(self.hub.root, self.headers.get("Authorization", "")):
                    return
                if opening is not None:
                    with self.hub.lock:
                        if self.control_only or not self.hub.key_updates.claim_phone(opening, self.device):
                            continue
                        self.hub.wake_playback(self.device, opening.get("group", opening["id"]))
                try:
                    self.wfile.write(packet)
                    self.wfile.flush()
                    if not self.control_only:
                        store.client_poll(self.hub.root, self.device)
                except OSError:
                    return

    def transcribe_clip(self, body, kind, names, lang, *, wake_capture=False, review=True, timing=False):
        path = None
        transcript = ""
        uncertain = False
        profile = None
        timer = timing if isinstance(timing, voice_timing.Upload) else None
        try:
            if wake_capture:
                profile = self.hub.verification.profile_digest()
            with tempfile.NamedTemporaryFile(dir=self.hub.root / "render", prefix="utterance-",
                                             suffix=f".{kind}", delete=False) as clip:
                path = Path(clip.name)
                clip.write(body)
            if timer:
                timer.stamp("dictate_decode_start")
            ffmpeg = self.hub.stt_ffmpeg
            pcm = _decode(path, ffmpeg) if isinstance(ffmpeg, (str, Path)) else _decode(path)
            if timer:
                timer.decoded(pcm)
            verification = (self.hub.verification.verify_pcm(pcm, profile_sha256=profile) if wake_capture
                            else self.hub.verification.verify_pcm(pcm))
            if timer:
                timer.verified(verification)
            if verification != "reject":
                try:
                    if review:
                        transcript, lang, uncertain = self.hub.stt.transcribe_for_review(pcm, names, lang)
                    else:
                        transcript, lang = self.hub.stt.transcribe_pcm(pcm, names, lang)
                finally:
                    if timer:
                        timer.recognition(getattr(self.hub.stt, "last_timing", dict)())
                if timer:
                    timer.stamp("dictate_recognized")
        except VerificationUnavailable:
            return self.talkback_error(503, "verification_unavailable", "speaker verification is unavailable")
        except ModelUnavailable:
            return self.talkback_error(503, "stt_model_unavailable", "the configured Whisper model is not available locally")
        except FileNotFoundError as exc:
            return self.reply({"error": str(exc), "code": "missing_dependency"}, 503)
        except ImportError:
            return self.reply({"error": "speech-to-text is not installed on Hearwire; rerun its installer",
                               "code": "missing_dependency"}, 503)
        except Exception:     # undecodable audio or a local inference failure
            return self.reply({"error": "could not transcribe audio"}, 422)
        finally:
            if path is not None:
                path.unlink(missing_ok=True)
        return transcript, lang, verification, profile, uncertain

    @timed_upload("dictate")
    def thread_dictate(self, timer):
        """Transcribe a draft for the specified thread, without interpreting its words."""
        try:
            query = parse_qs(urlsplit(self.path).query, keep_blank_values=True, max_num_fields=3)
            if set(query) - {"origin", "thread", "language"} or any(len(v) != 1 for v in query.values()):
                raise ValueError("Invalid thread dictation query")
            origin = query.get("origin", [""])[0]
            thread = query.get("thread", [""])[0]
            if not store.ID.fullmatch(origin) or not store.THREAD.fullmatch(thread):
                raise ValueError("Expected the origin and thread")
            lang = speech_input.request_language(query.get("language", [None])[0])
        except ValueError as exc:
            return self.talkback_error(400, "invalid_input", str(exc))
        if not device_scope.permits(self, origin):
            return t3_controls.error(self, 403, "forbidden")
        sessions = device_scope.sessions(self)
        target = next((row for row in sessions if row["origin"] == origin and row["thread"] == thread), None)
        if target is None and isinstance(getattr(self.hub, "inbox", None), Inbox):
            target = self.hub.inbox.t3_session(origin, thread)
            if target is not None:
                sessions = [target, *sessions]
        if target is None:
            return t3_controls.error(self, 404, "reply_target_unavailable")
        kind = AUDIO_TYPES.get(self.headers.get("Content-Type", "").partition(";")[0].strip().lower())
        if not kind:
            return self.talkback_error(400, "invalid_input", "Expected audio/mp4 or audio/wav")
        names = tuple(speech_input.session_names(sessions, (origin, thread)))
        body = rich_cards.read_bounded(self, UTTERANCE_MAX)
        if timer:
            timer.body_read(body)
        result = self.transcribe_clip(body, kind, names, lang, timing=timer or False)
        if result is None:
            return
        transcript, lang, verification, _, uncertain = result
        if verification == "reject":
            return t3_controls.error(self, 403, "rejected_speaker")
        clean = router_language.strip_controls(transcript)
        lang = lang or self.hub.language
        if verification == "borderline":
            self.hub.borderline_hold(self.device, start=True, desktop=self.control_only)
        tripwire = self.hub.borderline_hold(self.device) or talkback.risky(clean, lang)
        return self.reply(dict(origin=origin, thread=thread, transcript=clean, language=lang,
                               verification=verification, uncertain=uncertain or router_language.has_controls(transcript),
                               risky=tripwire or verification == "borderline", tripwire_risky=tripwire,
                               **self.hub.stt_voice_policy()))

    @timed_upload("utterance")
    def utterance(self, timer):
        """Push-to-talk clip -> transcript -> routing suggestion. Nothing is sent from here."""
        query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        thread, window = query.get("reply_to", [""]), query.get("window_id", [""])
        bound = "reply_to" in query or "window_id" in query
        if bound and (len(thread) != 1 or len(window) != 1 or not store.THREAD.fullmatch(thread[0])
                      or not store.GROUP_ID.fullmatch(window[0])):
            return self.talkback_error(400, "invalid_reply", "expected reply_to and window_id")
        wake_capture = False
        from wake_remote import TicketError

        if "trigger" in query and not self.phone_wake_enabled():
            # A wake capture must never degrade into an ordinary draft when wake is off.
            return self.talkback_error(403, "not_enabled", "Wake is not enabled for this device.")
        if ("trigger" in query or bound) and self.phone_wake_enabled():
            try:
                if "trigger" in query:
                    phone_wake.validate_trigger(query["trigger"][0] if len(query["trigger"]) == 1 else None)
                    wake_capture = True
                if bound:
                    with self.hub.lock:
                        wake_capture |= self.hub.reply_windows.is_wake_claim(window[0], self.device, thread[0])
                if wake_capture:
                    phone_wake.require_quiet(self.hub)
            except TicketError as exc:
                return phone_wake.error(self, exc)
        kind = AUDIO_TYPES.get(self.headers.get("Content-Type", "").split(";")[0].strip().lower())
        if not kind:
            return self.reply({"error": "send audio/mp4 or audio/wav, at most 4 MB"}, 400)
        query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        try:
            lang = None if wake_capture else speech_input.request_language(query.get("language", [None])[-1])
        except ValueError as exc:
            return self.reply({"error": str(exc)}, 400)
        try:
            capture = rich_cards.for_upload(self.hub, self.device, window[0] if bound else None, query.get("card"))
        except rich_cards.CardError as exc:
            return self.talkback_error(exc.status, exc.code, exc.code)
        if capture and not device_scope.permits(self, capture[1]):
            return t3_controls.error(self, 403, "forbidden")
        if capture:
            receipts.note(self, origin=capture[1], thread=capture[2], request_id=capture[0])
        if capture and wake_capture:
            return self.talkback_error(400, "invalid_wake_request", "Wake cannot answer permission or card prompts.")
        body = rich_cards.read_bounded(self, UTTERANCE_MAX)
        if timer:
            timer.body_read(body)
        origin = None
        if bound:
            with self.hub.lock:
                self.hub.changed()
                origin = self.hub.reply_windows.take_claim(window[0], self.device, thread[0])
                generation = self.hub.reply_windows.generation
            if origin is None:
                return self.talkback_error(409, "window_unavailable", "reply window expired or unavailable")
            if not device_scope.permits(self, origin):
                return t3_controls.error(self, 403, "forbidden")
            receipts.note(self, origin=origin, thread=thread[0])
        sessions = device_scope.sessions(self)
        hint = (origin, thread[0]) if bound else (
            tuple(capture[1:3]) if capture else (query.get("hint_origin", [""])[0], query.get("hint_thread", [""])[0]))
        names = speech_input.session_names(sessions, hint)
        # Wake uploads use the review recognizer too: its uncertainty must reach the wake ticket.
        result = self.transcribe_clip(body, kind, names, lang, wake_capture=wake_capture,
                                      review=not capture, timing=timer or False)
        if result is None:
            return
        transcript, lang, verification, profile, uncertain = result
        if verification == "reject":
            result = dict(talkback.suggest("", []), verification="reject")
            if wake_capture:
                from wake_remote import issue

                result.update(verdict="rejected_speaker", owner_enrolled=profile is not None,
                              auto_send_voice=self.hub.auto_send_voice, language=lang or self.hub.language)
                issue(self.hub.root, self.device, result, profile, phone=True)
            self.hub.heard(self.device, dict(result, verdict="rejected_speaker"))
            return self.reply(result)
        controls = wake_capture and router_language.has_controls(transcript)
        transcript = router_language.strip_controls(transcript)
        if verification == "borderline":
            self.hub.borderline_hold(self.device, start=True,
                                     desktop=self.device_form in device_scope.DESKTOP or self.control_only)
        if capture:
            try:
                return rich_cards.voice_reply(self, capture, transcript, verification,
                                              auto_send_voice=self.hub.auto_send_voice)
            finally:
                if bound:
                    with self.hub.lock:
                        self.hub.reply_windows.finish_upload(window[0], self.device)
        target = None
        if bound:
            with self.hub.lock:
                self.hub.changed()
                if (self.hub.reply_windows.generation != generation
                        or not self.hub.reply_windows.finish_upload(window[0], self.device)):
                    return self.talkback_error(409, "window_unavailable", "reply window expired or unavailable")
            sessions = device_scope.sessions(self)
            target = next((s for s in sessions if (s["origin"], s["thread"]) == (origin, thread[0])), None)
            if not target:
                return self.talkback_error(409, "reply_target_unavailable", "reply target is no longer live")
            if " ".join(talkback.words(transcript)) in {"cancel", "never mind", "ignore", "nothing"}:
                transcript = ""
        if wake_capture:
            try:
                return phone_wake.suggest(self, transcript, sessions, target, verification, profile,
                                          lang or self.hub.language, uncertain=controls or uncertain is True)
            except (TicketError, VerificationUnavailable) as exc:
                return phone_wake.error(self, exc)
        result = self.skip_or_suggest(transcript, sessions, target, verification != "borderline", hint=hint)
        result["verification"] = verification
        result["uncertain"] = uncertain
        result.update(self.hub.stt_voice_policy())
        result["language"] = lang or self.hub.language
        result["risky"] = result["risky"] or verification == "borderline" or talkback.risky(
            result["message"], result["language"])
        result["tripwire_risky"] = result["risky"]
        # Older clients use risky to decide whether to start their countdown.
        result["risky"] |= bool(result["message"]) and not self.hub.auto_send_voice
        self.hub.heard(self.device, result)
        self.reply(result)

    def talkback_error(self, status, code, error):
        return self.reply({"error": error, "code": code}, status)

    def phone_wake_enabled(self):
        return self.device_form in ("phone", "tablet") and not self.control_only and phone_wake.enabled(self.hub)

    def active_talkback(self, obj):
        with self.hub.lock:
            self.hub.changed()
            if self.path == "/v1/settings/reply-window":
                result = self.hub.reply_windows.update(obj)
                self.hub.emit("state", self.hub.snapshot(False))
            elif self.path in ("/v1/reply-window/claim", "/v1/reply-window/cancel"):
                key = obj.get("window_id")
                if not isinstance(key, str) or not store.GROUP_ID.fullmatch(key):
                    raise ValueError("expected window_id")
                if self.path.endswith("/cancel"):
                    cancelled = self.hub.reply_windows.cancel(
                        key, self.device, lambda origin: device_scope.permits(self, origin))
                    if not cancelled:
                        return self.talkback_error(409, "window_unavailable", "reply window expired or unavailable")
                    offered = self.hub.cards.ask_windows.pop(key, None)
                    if offered and self.hub.cards.capture == offered[1]:
                        self.hub.cards.capture = None
                    return self.reply({"ok": True})
                wake_claim = "trigger" in obj and self.phone_wake_enabled()
                if wake_claim and obj["trigger"] != "wake":
                    return self.talkback_error(400, "invalid_trigger", "Expected trigger=wake.")
                result = self.hub.reply_windows.claim(key, self.device, wake=wake_claim)
                if not result:
                    return self.talkback_error(409, "window_unavailable", "reply window expired or unavailable")
                self.hub.prewarm_stt_async()   # a claimed window (or wake word) means an upload is coming
                if not device_scope.permits(self, result["origin"]):
                    return t3_controls.error(self, 403, "forbidden")
                offered = self.hub.cards.ask_windows.get(key)
                if offered and offered[1][1:3] == (result["origin"], result["thread"]) and offered[1][7] == self.device:
                    result["card"] = offered[1][0]
            else:
                line = obj.get("line")
                if not isinstance(line, str) or not store.LINE_ID.fullmatch(line):
                    raise ValueError("expected playback line id")
                offer = (self.hub.reply_windows.take_offer(line, self.device)
                         if not self.control_only and self.hub.last_owner == (self.device, False) else None)
                policy_played = not self.hub.last_owner[1] and self.hub.policy.played(self.device, line, phone=True)
                try:
                    reply_completed = offer and self.hub.complete_playback(self.device, line, *offer)
                except sqlite3.OperationalError as exc:
                    self.hub.storage_warning("playback receipt", exc)
                    reply_completed = False
                if not (policy_played or reply_completed):
                    return self.talkback_error(409, "playback_unavailable", "playback line expired or unavailable")
                result = {"ok": True}
        return self.reply(result)

    def voiceprint(self):
        try:
            if self.command == "GET":
                return self.reply(self.hub.verification.status())
            if self.command == "DELETE":
                if (self.headers.get_all("Content-Length", []) in ([], ["0"])
                        and not self.headers.get_all("Transfer-Encoding")):
                    return self.talkback_error(409, "confirmation_required", "confirm voiceprint deletion")
                if self.body().get("confirmed") is not True:
                    return self.talkback_error(409, "confirmation_required", "confirm voiceprint deletion")
                result = self.hub.verification.delete()
                self.audit_voiceprint("voiceprint_deleted")
                return self.reply(result)
            payload = json.loads(rich_cards.read_bounded(self, ENROLLMENT_MAX))
            if not isinstance(payload, dict):
                raise ValueError("expected enrollment object")
            clips = []
            for speaker in ("owner", "bella"):
                group = payload.get(speaker)
                if not isinstance(group, list) or not 2 <= len(group) <= 12:
                    raise ValueError(f"expected 2 to 12 base64 WAV clips for {speaker}")
                clips.append([base64.b64decode(clip, validate=True) for clip in group])
            result = self.hub.verification.enroll(*clips)
            self.audit_voiceprint("voiceprint_enrolled")
            return self.reply(result, 201)
        except InvalidEnrollment as exc:
            return self.talkback_error(422, "invalid_enrollment", str(exc))
        except (ValueError, TypeError) as exc:
            return self.talkback_error(400, "invalid_input", str(exc))
        except (VerificationUnavailable, OSError):
            return self.talkback_error(503, "verification_unavailable", "speaker verification is unavailable")

    def audit_voiceprint(self, verdict):
        store.talk(self.hub.root, "log", json.dumps(dict(id=uuid.uuid4().hex, mic=self.device, verdict=verdict)))

    def delete_app(self):
        return self.voiceprint()

    def listening(self, obj):
        """The user opened or closed a mic: every speaker pauses Bella, then resumes or skips.
        `answered` names the thread the message went to, so its interrupted line is dropped."""
        if not isinstance(obj.get("on"), bool):
            raise ValueError("expected boolean on")
        answered = obj.get("answered") if isinstance(obj.get("answered"), dict) else {}
        thread = answered.get("thread") if isinstance(answered.get("thread"), str) else None
        event = dict(hook_event_name="Control", control="hold", on=obj["on"], ttl=65)
        if not obj["on"] and thread and store.THREAD.fullmatch(thread):
            event["skip"] = thread
        store.append_event(self.hub.root, event)
        if obj["on"]:
            self.hub.prewarm_stt_async()   # the clip follows when this mic closes
        self.reply({"ok": True, "holding": event["on"]})

    def suggest_utterance(self, text, sessions, target=None, hint=None):
        mode = self.hub.voice_router
        if target is None and mode in ("smart", "deterministic"):
            import smart_router

            limit = device_scope.limit(self)
            valid_hint = None
            if (isinstance(hint, tuple) and len(hint) == 2
                    and isinstance(hint[0], str) and store.ID.fullmatch(hint[0])
                    and isinstance(hint[1], str) and store.THREAD.fullmatch(hint[1])
                    and device_scope.permits(self, hint[0])):
                valid_hint = hint
                if (not any((s.get("origin"), s.get("thread")) == valid_hint for s in sessions)
                        and isinstance(getattr(self.hub, "inbox", None), Inbox)):
                    hint_session = self.hub.inbox.t3_session(*valid_hint)
                    if hint_session is not None:
                        fresh_at = max(hint_session.get("at", 0), time.time() - talkback.LIVE_S + 60)
                        sessions = [dict(hint_session, at=fresh_at), *sessions]
            return smart_router.suggest(
                text,
                sessions,
                root=self.hub.root,
                hub_recent=self.hub.recent_lines(limit),
                hint=valid_hint,
                mic_device=self.device,
                allowed_origin=limit,
                allow_llm=(mode == "smart"),
            )
        return talkback.suggest(text, sessions, reply_target=target)

    def skip_or_suggest(self, text, sessions, target=None, allow_skip=True, hint=None):
        """"skip" / "stop" said on its own cuts Bella's current line instead of being routed."""
        command = policy_commands.local_command(self.hub, text, allow_skip, origin=device_scope.limit(self),
                                                global_talk=target is None)
        if command is not None:
            return command
        if allow_skip and talkback.is_skip(text):
            self.hub.route_skip()
            return talkback.skip_result(text)
        return self.suggest_utterance(text, sessions, target=target, hint=hint)

    def route(self, obj):
        """The same suggestion for typed text (also how the app retries a misheard clip)."""
        text = obj.get("text")
        if not isinstance(text, str) or not 0 < len(text) <= talkback.TEXT_MAX:
            raise ValueError("expected text")
        local_voice = obj.get("via") == "voice"
        if local_voice and self.hub.verification_enabled():
            return self.talkback_error(409, "verification_required", "upload audio for speaker verification")
        uncertain = local_voice and (obj.get("uncertain") is not False or router_language.has_controls(text))
        text = router_language.strip_controls(text)
        lang = speech_input.request_language(obj.get("language")) or detect_language(text, self.hub.language)
        held = self.hub.borderline_hold(self.device)
        sessions = device_scope.sessions(self)
        hint_origin, hint_thread = obj.get("hint_origin"), obj.get("hint_thread")
        hint = (hint_origin, hint_thread) if isinstance(hint_origin, str) and isinstance(hint_thread, str) else None
        suggestion = (self.suggest_utterance(text, sessions, hint=hint) if uncertain or (local_voice and held) else
                      self.skip_or_suggest(text, sessions, allow_skip=not held, hint=hint))
        result = dict(suggestion, language=lang, **self.hub.stt_voice_policy())
        if local_voice:
            result.update(verification="off", uncertain=uncertain)
        result["tripwire_risky"] = held or result["risky"] or (local_voice and talkback.risky(result["message"], lang))
        result["risky"] = result["tripwire_risky"] or (bool(result["message"]) and not self.hub.auto_send_voice)
        self.hub.heard(self.device, result)
        self.reply(result)

    def thread_access(self):
        from thread_access import handle
        return handle(self)

    def selected_text(self):
        return self.thread(selected=True)

    def thread(self, *, selected=False):
        """Read a session on its owning machine, subject to the same scope for history and selection."""
        params = parse_qs(urlsplit(self.path).query, keep_blank_values=selected)
        query = {k: v[-1] for k, v in params.items()}
        if selected:
            from t3_adapter import valid_text_request
            if (set(query) != {'origin', 'thread', 'message', 'revision'} or any(len(v) != 1 for v in params.values())
                    or not valid_text_request(dict(to=query['origin'], thread=query['thread'], message=query['message'],
                                                   revision=query['revision'], private=True))):
                return t3_controls.error(self, 400, 'invalid_input')
        if not device_scope.permits(self, query.get("origin")):
            return t3_controls.error(self, 403, "forbidden")
        target = next((s for s in self.hub.live_sessions()
                       if s["origin"] == query.get("origin") and s["thread"] == query.get("thread")), None)
        from_inbox = not target
        if from_inbox:
            target = self.hub.inbox.find(query.get("origin"), query.get("thread"))
        if not target:
            origin, thread = query.get("origin"), query.get("thread")
            if (isinstance(origin, str) and store.ID.fullmatch(origin)
                    and isinstance(thread, str) and store.NATIVE_THREAD.fullmatch(thread)
                    and self._origin_is_t3(origin)):
                # An older or pre-relay T3 thread is absent from both the live window and the
                # bounded inbox snapshot. It stays readable on an authorized, T3-capable origin.
                target = dict(origin=origin, thread=thread, t3=True, agent="", title="")
                from_inbox = True
            elif selected:
                return t3_controls.error(self, 404, 'not_found')
            else:
                return self.reply({"error": "that session is not live any more"}, 404)
        if target.get("t3") and not t3_controls.may_read(self, target["origin"]):
            return t3_controls.error(self, 403, "forbidden")
        if selected:
            from relay_writes import reply_data
            if not target.get('t3') or target.get('mcp'):
                return t3_controls.error(self, 501, 'unsupported')
            fields = dict(thread=target['thread'], message=query['message'], revision=query['revision'], private=True)
            answer = self.hub.command(target['origin'], 'thread_text', fields)
            if answer.get('status') == 'queued':
                return t3_controls.error(self, 504, 'machine_unavailable')
            data = answer.get('data')
            if answer.get('status') != 'ok' or not reply_data(dict(fields, kind='thread_text', to=target['origin']), data):
                return t3_controls.error(self, 502, 'invalid_reply')
            if 'code' in data:
                statuses = {'not_found': 404, 'message_changed': 409, 'unsupported': 501}
                return t3_controls.error(self, statuses[data['code']], data['code'])
            return self.reply(data)
        try:
            limit = max(1, min(int(query.get("limit", 30)), talkback.READ_MAX))
        except ValueError:
            limit = 30
        record = dict(id=uuid.uuid4().hex, at=time.time(), to=target["origin"], thread=target["thread"],
                      t3=bool(target.get("t3")), agent=target.get("agent"),
                      transcript=target.get("transcript", ""), limit=limit,
                      target=talkback.label(target))
        if record["t3"] and query.get("media") == "1":
            record.update(private=True, media=True)
        if record["t3"] and query.get("turns") == "1":
            record.update(private=True, turns=True, message_identity=True, historySubagents=True)
        if record['t3'] and query.get('expandable') == '1':
            record.update(private=True, turns=True, message_identity=True, expandable=True)
        if from_inbox:
            record.update(private=True, agent=target["agent"])
        card = rich_cards.session_card(target)
        if target.get("mcp"):
            return self.reply(dict(session=card, status=card.get("managedState", "idle"),
                                   messages=rich_cards.projection(self.hub, target, [], limit)))
        answer = store.read(self.hub.root, record)
        if answer.get("status") == "ok":
            data = answer.get("data") or {}
            if not target.get("title") and isinstance(data.get("title"), str) and data["title"].strip():
                target["title"] = data["title"]
                card = rich_cards.session_card(target)
            messages = [dict(m, language=speech_input.event_language(m) or
                             detect_language(m.get("text", ""), self.hub.language)) for m in data.get("messages") or []]
            reply = dict(session=card, status=data.get("status"), messages=rich_cards.projection(self.hub, target, messages, limit))
            if record.get("historySubagents") and "subagents" in data:
                visible_runs = {m["run"] for m in reply["messages"] if m.get("run")}
                reply["subagents"] = [child for child in data["subagents"] if child.get("run") in visible_runs]
            if record.get("media") and data.get("environmentId"):
                reply["environmentId"] = data["environmentId"]
            return self.reply(reply)
        if answer.get("status") == "queued":
            return self.reply({"error": f"{card['machine']} did not answer; is its Hearwire relay running?",
                               "session": card}, 504)
        return self.reply({"error": answer.get("detail") or "could not read that thread", "session": card}, 502)

    def live_thread(self, origin, thread):
        found = next((s for s in self.hub.live_sessions()
                      if s["origin"] == origin and s["thread"] == thread), None)
        if found is not None:
            return found
        inbox = getattr(self.hub, "inbox", None)
        if isinstance(inbox, Inbox):
            return inbox.t3_session(origin, thread)
        return None

    def threads(self):
        """Page the authorized T3 thread inventory for one origin.

        GET /v1/threads?origin=<id>&limit=<n>&archived=<active|archived|all>&cursor=<opaque>
        """
        from inbox_t3 import INVENTORY_MAX
        params = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        query = {key: value[-1] for key, value in params.items()}
        origin = query.get("origin")
        if (set(query) - {"origin", "limit", "archived", "cursor"} or any(len(v) != 1 for v in params.values())
                or not (isinstance(origin, str) and store.ID.fullmatch(origin))):
            return t3_controls.error(self, 400, "invalid_input")
        if not device_scope.permits(self, origin):
            return t3_controls.error(self, 403, "forbidden")
        catalog = self.hub.catalog(origin)
        if not catalog:
            return t3_controls.error(self, 404, "not_found")
        if "list" not in t3_controls.machine_features(catalog):
            return t3_controls.error(self, 409, "unsupported")
        observed = catalog.get("observed")
        if origin != self.hub.machine and not (type(observed) in (int, float) and -30 <= time.time() - observed <= 300):
            return t3_controls.error(self, 504, "machine_timeout")
        try:
            limit = max(1, min(int(query.get("limit", "50")), INVENTORY_MAX))
        except ValueError:
            return t3_controls.error(self, 400, "invalid_input")
        archived = query.get("archived", "active")
        if archived not in ("active", "archived", "all"):
            return t3_controls.error(self, 400, "invalid_input")
        cursor = query.get("cursor")
        if cursor is not None and not re.fullmatch(rf"[A-Za-z0-9_-]{{1,{store.CURSOR_MAX}}}", cursor):
            return t3_controls.error(self, 400, "invalid_input")
        fields = dict(op="list", limit=limit, archived=archived)
        if cursor is not None:
            fields["cursor"] = cursor
        answer = self.hub.command(origin, t3_controls.KIND, dict(fields, private=True))
        if answer.get("status") != "ok":
            if answer.get("status") in ("queued", "expired"):
                return t3_controls.error(self, 504, "machine_timeout")
            return t3_controls.error(self, 502, "machine_failed")
        data = answer.get("data")
        if not isinstance(data, dict):
            return t3_controls.error(self, 502, "invalid_reply")
        if "code" in data:
            status = {"not_found": 404, "machine_unavailable": 503}.get(data["code"], 409)
            return t3_controls.error(self, status, data["code"])
        if "threads" not in data:
            return t3_controls.error(self, 502, "invalid_reply")
        return self.reply(dict(data, origin=origin, archived=archived))

    def _origin_is_t3(self, origin):
        catalog = self.hub.catalog(origin)
        return isinstance(catalog, dict) and catalog.get("t3") is True

    def thread_message(self):
        try:
            obj = self.body(16384)
            if (set(obj) - {"origin", "thread", "text", "language", "via", "confirmed", "uncertain"}
                    or "uncertain" in obj and type(obj["uncertain"]) is not bool
                    or not store.ID.fullmatch(obj.get("origin", ""))
                    or not store.THREAD.fullmatch(obj.get("thread", ""))
                    or obj.get("via") not in ("text", "voice")):
                raise ValueError("Expected a thread message with an explicit destination and input method")
            if obj.get("confirmed") is not True and (
                    obj["via"] != "voice" or obj.get("uncertain") is True):
                return t3_controls.error(self, 409, "confirmation_required")
            return self.tell(obj, thread_message=True)
        except (ValueError, TypeError) as exc:
            return self.talkback_error(400, "invalid_input", str(exc))

    def tell(self, obj, *, wake=False, thread_message=False):
        """Send a confirmed message to one live session. Blocks until its machine reports, up to 20 s."""
        if not device_scope.permits(self, obj.get("origin")):
            return t3_controls.error(self, 403, "forbidden")
        text = obj.get("text")
        if (not isinstance(text, str) or router_language.has_controls(text)
                or not 0 < len(text.strip()) <= talkback.TEXT_MAX):
            raise ValueError("expected text")
        via = "typed" if obj.get("via") == "text" else "voice"
        held = self.hub.borderline_hold(self.device)
        if obj.get("confirmed") is not True and (held or (via == "voice" and not self.hub.auto_send_voice)):
            if thread_message:
                return t3_controls.error(self, 409, "confirmation_required")
            return self.reply({"ok": False, "error": "confirmation_required",
                               "risky": held or talkback.risky(text)}, 409)
        command = None if wake or thread_message else policy_commands.local_command(self.hub, text, origin=device_scope.limit(self))
        if command is not None:
            return self.reply(command)
        lang = speech_input.request_language(obj.get("language")) or detect_language(text, self.hub.language)
        if talkback.risky(text, lang) and obj.get("confirmed") is not True:
            if thread_message:
                return t3_controls.error(self, 409, "confirmation_required")
            return self.reply({"ok": False, "error": "confirmation_required", "risky": True}, 409)
        target = self.live_thread(obj.get("origin"), obj.get("thread"))
        if not target:
            if thread_message:
                return t3_controls.error(self, 404, "reply_target_unavailable")
            return self.reply({"error": "that session is not live any more"}, 404)
        receipts.note(self, origin=target["origin"], thread=target["thread"])
        self.hub.note_reply_route(target["origin"], target["thread"], self.device)
        if target.get("mcp"):
            import mcp_inbox
            return mcp_inbox.tell(self, target, obj)
        connector = talkback.route_kind(target)
        if not connector:
            return self.reply({"error": f"{talkback.label(target)} can't take messages yet"}, 409)
        if connector == "tmux":
            from thread_access import native_state
            if native_state(self.hub, target, "tmux") != "ready":
                return self.talkback_error(409, "unverified_session",
                                           "Cannot verify the terminal's active thread. Choose a bound session to send.")
        record = talkback.record_for(target, text.strip(), via, obj.get("address") or "", 1)
        if connector == "t3":
            record["deliveryFacts"] = True
        record["language"] = lang
        record["mic"] = self.device
        result = store.talk(self.hub.root, "send", json.dumps(record))
        if connector == "pty" and result.get("status") == "delivered":
            result = dict(result, deliveryStage="staged")
        self.reply(dict(result, target=talkback.label(target), language=record["language"]))

    def body(self, limit=20000):
        if getattr(self, "_parsed_body", None) is not None:
            obj, size = self._parsed_body
            if size > limit:
                raise BodyError(413, "body_too_large")
            return obj
        raw = rich_cards.read_bounded(self, limit)
        obj = json.loads(raw)
        if not isinstance(obj, dict):
            raise ValueError("expected JSON object")
        self._parsed_body = obj, len(raw)
        return obj

    def voice_preview(self, name):
        try:
            library = self.hub.voices
            name = library.entry(library.compatible_selection(name))["id"]
        except ValueError:
            return self.reply({"error": "unknown voice", "code": "not_found"}, 404)
        except OSError as exc:
            print(f"Voice catalog: {exc}", file=sys.stderr)
            return self.reply({"error": "voice catalog unavailable", "code": "voice_unavailable"}, 503)
        try:
            clip = voice_commands.preview_clip(
                library, name, allow_download=self.device_form in ("phone", "tablet"))
        except Exception as exc:
            print(f"Voice preview {name}: {exc}", file=sys.stderr)
            return self.reply({"error": "voice preview unavailable", "code": "voice_unavailable"}, 503)
        self.reply(clip, content_type="audio/mp4")

    def voice_agent_ids(self):
        own = device_scope.limit(self)
        yield from (session.get("agent") for session in device_scope.sessions(self))
        yield from self.hub.inbox.agent_ids(own)
        yield from (line.get("agent") for line in self.hub.recent_lines(own))
        for origin in (own,) if own is not None else self.hub.catalog_origins():
            data = self.hub.catalog(origin)
            if isinstance(data, dict):
                yield from catalog.agent_ids(t3_controls.device_catalog(self, origin, data))

    def select_voice(self):
        allow_download = self.device_form in ("phone", "tablet")
        try:
            obj = self.body(4096)
            if obj.keys() - {"voice", "agent"} or not isinstance(obj.get("voice"), str):
                raise ValueError("expected voice and optional agent")
            if obj.get("agent") is not None and not isinstance(obj["agent"], str):
                raise ValueError("expected an agent ID")
            if obj.get("agent") is not None and not self.hub.voices.known_agent(
                    obj["agent"], self.voice_agent_ids()):
                raise ValueError("unknown agent ID")
            state = self.hub.voices.select(obj["voice"], obj.get("agent"), allow_download=allow_download)
        except ValueError as exc:
            return self.reply({"error": str(exc), "code": "invalid_input"}, 400)
        except OSError as exc:
            print(f"Voice selection: {exc}", file=sys.stderr)
            return self.reply({"error": "voice unavailable", "code": "voice_unavailable"}, 503)
        picker = voice_commands.picker_state(state, allow_download=allow_download)
        self.hub.emit("voices", {key: picker[key] for key in ("default", "by_agent")})
        self.reply(picker)

    def advertise_voice_settings(self, state):
        if not self.control_only or device_scope.voice_settings(self.device):
            from language_packs import installed_choices

            state["installed_languages"] = installed_choices()
            if self.control_only:
                state["desktop_voice_settings"] = True

    def select_language(self):
        from language import LANGUAGES

        try:
            obj = self.body(4096)
            code = obj.get("language")
            if obj.keys() != {"language"} or not isinstance(code, str) or code not in LANGUAGES:
                return self.talkback_error(400, "invalid_input", "Expected a supported language code.")
            if not self.hub.set_language(code, self.device):
                return self.talkback_error(409, "language_not_installed", "Install this speech pack on the hub first.")
        except ValueError as exc:
            return self.talkback_error(400, "invalid_input", str(exc))
        except FileExistsError:
            return self.talkback_error(409, "settings_busy", "Speech language settings are busy. Wait and retry.")
        except OSError:
            return self.talkback_error(503, "language_unavailable", "Speech language settings are unavailable.")
        return self.reply({"language": code})

    def put_app(self):
        if self.path == "/v1/settings/language":
            return self.select_language()
        if self.path == "/v1/voiceprint":
            return self.voiceprint()
        if self.path == policy_commands.SETTINGS:
            return policy_commands.settings(self)
        match = re.fullmatch(r"/v1/machines/(" + store.ID.pattern + r")/summary", self.path)
        if not match:
            return self.reply({"error": "not found"}, 404)
        try:
            obj = self.body()
            if obj.get("mode") not in ("claude", "cloud", "local", "off"):
                raise ValueError("mode must be cloud, local or off")
        except (ValueError, TypeError) as exc:
            return self.reply({"error": str(exc), "code": "invalid_input"}, 400)
        if not self.hub.catalog(match[1]):
            return self.reply({"error": "unknown machine", "code": "not_found"}, 404)
        answer = self.hub.command(match[1], "summary", dict(mode=obj["mode"], model=obj.get("model")))
        if answer.get("status") != "ok":
            return self.command_error(answer)
        self.hub.patch_catalog(match[1], answer["data"])
        self.reply(dict(origin=match[1], **answer["data"]))

    def command_error(self, answer):
        if answer.get("detail") == "t3_start_pending":
            return self.reply({"error": "A matching Start may still finish. Check the inbox before retrying.",
                               "code": "start_pending"}, 409)
        if answer.get("detail") == store.START_UNCERTAIN:
            return self.reply({"error": store.START_UNCERTAIN, "code": "start_uncertain"}, 504)
        if answer.get("detail") == "t3_start_unsupported":
            return t3_controls.error(self, 409, "unsupported")
        if answer.get("detail") == "confirmation_required":
            return t3_controls.error(self, 409, "confirmation_required")
        if answer.get("status") == "queued":
            return self.reply({"error": "that machine did not answer; is its Hearwire relay running?",
                               "code": "relay_timeout"}, 504)
        return self.reply({"error": answer.get("detail") or "the machine refused", "code": "adapter_failed"}, 502)

    def start(self, obj):
        """Start a T3 thread on one machine with a catalog-listed project, agent and model."""
        origin = obj.get("origin")
        if not device_scope.permits(self, origin):
            return t3_controls.error(self, 403, "forbidden")
        found = self.hub.catalog(origin) if isinstance(origin, str) and store.ID.fullmatch(origin) else None
        if not found:
            return self.reply({"error": "unknown machine", "code": "not_found"}, 404)
        message = obj.get("message")
        if not isinstance(message, str) or not message.strip() or len(message.encode()) > 16384:
            raise ValueError("the first message must be 1 to 16384 bytes")
        observed = found.get("observed")
        if (not found.get("rev") or obj.get("catalogRev") != found["rev"]
                or type(observed) not in (int, float) or not -30 <= time.time() - observed <= 300):
            return self.reply({"error": "refresh the machine catalog", "code": "stale_catalog"}, 409)
        project, instance, model = obj.get("project"), obj.get("instance"), obj.get("model")
        agent = next((a for a in found.get("agents", []) if a.get("instance") == instance), None)
        if (not any(p.get("id") == project for p in found.get("projects", [])) or not agent
                or not any(m.get("id") == model for m in agent.get("models", []))):
            return self.reply({"error": "that project, agent or model is not offered on this machine; refresh",
                               "code": "stale_catalog"}, 409)
        prompt = message.strip()
        if "handoff" in obj:
            background = self.hub.handoffs.verify(self, origin, obj["handoff"])
            if background is None:
                return self.reply({"error": "review the source again", "code": "snapshot_changed"}, 409)
            prompt = background + prompt
            if len(prompt.encode()) > 16384:
                raise ValueError("the combined message must be at most 16384 bytes")
            fresh = self.hub.catalog(origin)
            if not fresh or fresh.get("rev") != found["rev"] or time.time() - observed > 300:
                return self.reply({"error": "refresh the machine catalog", "code": "stale_catalog"}, 409)
        fields = dict(project=project, instance=instance, model=model, message=prompt)
        if instance != talkback.LOCAL:
            if code := t3_controls.start_fields(self, obj, found, fields):
                return t3_controls.error(self, 409, code)
            if request_id := receipts.start_request_id(self, origin):
                fields["client_request_id"] = request_id
        if t3_controls.device_form(self) in device_scope.DESKTOP and origin != self.device:
            hub_audit.delivery(self.hub.root, uuid.uuid4().hex, self.device, dict(origin=origin, thread="start"),
                               "", via="desktop:start", verdict="requested")
        answer = self.hub.command(origin, "start", fields, wait=store.START_WAIT_S)
        if answer.get("status") != "ok":
            return self.command_error(answer)
        thread = answer["data"]["thread"]
        receipts.note(self, origin=origin, thread=thread)
        if instance == talkback.LOCAL:
            hub_audit.delivery(self.hub.root, uuid.uuid4().hex, self.device, dict(origin=origin, thread=thread),
                               message.strip(), via="start", verdict="delivered")
        else:
            t3_controls.audit(self, origin, thread, "start")
        title = obj.get("title") if isinstance(obj.get("title"), str) and obj["title"].strip() else message
        record = dict(origin=origin, agent=talkback.AGENT_KIND.get(instance, instance), thread=thread,
                      t3=instance != talkback.LOCAL and not thread.startswith("local:"),
                      title=" ".join(title.split())[:60], nick="", at=round(time.time(), 1))
        if record["t3"]:
            record["title"] = t3_display_text(title, 60)
        with store.locked(self.hub.root), (self.hub.root / "sessions.jsonl").open("ab", buffering=0) as f:
            f.write((json.dumps(record, ensure_ascii=False) + "\n").encode("utf8"))
        session = next((s for s in self.hub.live_sessions() if s["origin"] == origin and s["thread"] == thread), record)
        self.reply(dict(origin=origin, thread=thread, session=talkback.card(session)), 201)

    def help(self, obj):
        """Start a troubleshooting thread: an agent that can run commands on that machine, in the
        Hearwire project when T3 has one, told to begin with `hearwire doctor --json`."""
        origin = obj.get("origin")
        if not device_scope.permits(self, origin):
            return t3_controls.error(self, 403, "forbidden")
        found = self.hub.catalog(origin) if isinstance(origin, str) and store.ID.fullmatch(origin) else None
        if not found:
            return self.reply({"error": "unknown machine", "code": "not_found"}, 404)
        problem = obj.get("problem") or ""
        if not isinstance(problem, str) or len(problem) > 2000:
            raise ValueError("problem must be text up to 2000 characters")
        projects = found.get("projects") or []
        project = next((p for p in projects if hub_handoff.help_project(p)), None)
        if not project:
            return self.reply({"ok": False, "error": "no_hearwire_project"}, 409)
        agents = [a for a in found.get("agents") or [] if a.get("runtime", "t3") == "t3" and a.get("models")]
        rank = {"claudeAgent": 0, "codex": 1}
        agents.sort(key=lambda a: (a.get("instance") != obj.get("instance"), rank.get(a.get("instance"), 2)))
        if not agents:
            return self.reply({"error": "no agent on that machine can run commands; open Hearwire's setup guide instead",
                               "code": "no_agent"}, 409)
        agent = agents[0]
        models = agent["models"]
        model = next((m for m in models if m.get("id") == obj.get("model")),
                     next((m for m in models if m.get("recent")), models[0]))
        message = HELP_PROMPT + (f"\n\nWhat I noticed: {problem.strip()}" if problem.strip() else "")
        return self.start(dict(origin=origin, catalogRev=found.get("rev"), project=project["id"],
                               instance=agent["instance"], model=model["id"],
                               message=message, title="Hearwire help", confirmed=obj.get("confirmed") is True))

    def handoff(self, obj):
        """A reviewable recap of a thread, to continue it with another agent or model."""
        if not device_scope.permits(self, obj.get("origin")):
            return t3_controls.error(self, 403, "forbidden")
        target = hub_handoff.find(self.hub.live_sessions(), obj)
        if not target:
            return self.reply({"error": "that session is not live any more", "code": "not_found"}, 404)
        return self.hub.handoffs.prepare(self, target)

    def post_app(self):
        if self.path == "/v1/wake":
            return self.wake_text()
        if self.path == "/v1/devices/pair-phone":
            import phone_pair

            return phone_pair.handle_post(self)
        if self.path in policy_commands.POST:
            return policy_commands.post(self)
        if self.path == "/v1/agents/setup":
            from agent_setup import post

            return post(self)
        if self.path == "/v1/voices":
            return self.select_voice()
        if self.path == "/v1/test":
            store.test_event(self.hub.root)
            return self.reply({"ok":True})
        if urlsplit(self.path).path == "/v1/utterance":
            return self.utterance()
        if self.path == "/v1/voiceprint":
            return self.voiceprint()
        if self.path in ("/v1/settings/reply-window", "/v1/playback", "/v1/reply-window/claim", "/v1/reply-window/cancel"):
            try:
                return self.active_talkback(self.body())
            except (ValueError, TypeError) as exc:
                return self.talkback_error(400, "invalid_input", str(exc))
        if self.path in ("/v1/threads", "/v1/threads/handoff", "/v1/threads/help"):
            try:
                obj = self.body()
                if self.path == "/v1/threads/help":
                    return self.help(obj)
                return self.start(obj) if self.path == "/v1/threads" else self.handoff(obj)
            except (ValueError, TypeError) as exc:
                return self.reply({"error": str(exc), "code": "invalid_input"}, 400)
        if self.path in ("/v1/route", "/v1/tell", "/v1/listening", "/v1/skip"):
            try:
                obj = self.body(16384)
                if self.path == "/v1/listening":
                    return self.listening(obj)
                if self.path == "/v1/skip":
                    token = self.headers["Authorization"].partition(" ")[2]
                    if not self.hub.skip(hashlib.sha256(token.encode()).digest()):
                        return t3_controls.error(self, 429, "rate_limited")
                    return self.reply({"ok": True})
                if "trigger" in obj or "wake_ticket" in obj:
                    if not self.phone_wake_enabled():
                        # Wake markers always need a valid wake ticket; never fall through to an ordinary Tell.
                        return self.talkback_error(403, "not_enabled", "Wake is not enabled for this device.")
                    from wake_remote import TicketError

                    try:
                        if "trigger" in obj:
                            phone_wake.validate_trigger(obj["trigger"])
                        if self.path == "/v1/tell":
                            return phone_wake.tell(self, obj)
                        return phone_wake.preview(self, obj)
                    except (TicketError, VerificationUnavailable) as exc:
                        return phone_wake.error(self, exc)
                return self.route(obj) if self.path == "/v1/route" else self.tell(obj)
            except (ValueError, TypeError) as exc:
                return self.reply({"error": str(exc)}, 400)
        rename = re.fullmatch(r"/v1/devices/(" + store.ID.pattern + ")", self.path)
        if not rename and self.path not in ("/v1/speaker", "/v1/mute"):
            return self.reply({"error":"not found"}, 404)
        try:
            obj = self.body(4096)
            with self.hub.lock:
                if rename:
                    with store.locked(self.hub.root):
                        store.edit(self.hub.root, "rename", rename[1], obj.get("name"))
                elif self.path == "/v1/speaker":
                    store.change(self.hub.root, "switch", obj.get("id"))
                elif isinstance(obj.get("muted"), bool):
                    store.change(self.hub.root, "mute" if obj["muted"] else "unmute")
                else:
                    raise ValueError("expected boolean muted")
                self.hub.changed()
                result = policy_commands.client_state(self.hub.snapshot(origin=device_scope.limit(self)), self.device)
        except (ValueError, TypeError) as exc:
            return self.reply({"error":str(exc)}, 400)
        self.reply(result)

    def wake_text(self):
        import wake_remote

        if self.device_form not in device_scope.DESKTOP and not self.control_only:
            return t3_controls.error(self, 403, "forbidden")
        try:
            obj = self.body(wake_remote.MAX_BODY)
            if not isinstance(obj, dict):
                raise ValueError("Expected a wake text object.")
            if obj.get("op") == "state":
                return self.reply(wake_remote.playback_status(self.hub.root, obj))
            wake_remote.require_quiet(self.hub.root)
            # /v1/wake claims the scoped draft before tell applies the
            # ordinary current-policy, hold, and tripwire gates.
            auto_send = self.hub.auto_send_voice
            profile = self.hub.verification.profile_digest()
            if obj.get("op") == "prepare":
                return self.reply(wake_remote.prepare(obj, profile))
            held = self.hub.borderline_hold(self.device)
            if obj.get("op") == "route":
                return self.reply(wake_remote.route(self.hub.root, self.device, obj,
                                  device_scope.sessions(self), profile, held=held, audit=self.hub.heard,
                                  auto_send=auto_send))
            if not device_scope.permits(self, obj.get("origin")):
                return t3_controls.error(self, 403, "forbidden")
            message = wake_remote.claim(self.hub.root, self.device, obj, profile, held=held, auto_send=auto_send)
            return self.tell(message, wake=True)
        except VerificationUnavailable:
            return self.talkback_error(503, "verification_unavailable", "Hub voiceprint is unavailable")
        except (ValueError, TypeError) as exc:
            return self.talkback_error(400, "invalid_wake_request", str(exc))


HELP_PROMPT = (
    "Help me troubleshoot Hearwire, the voice and phone app for my coding agents, on this machine. "
    "Start by running hearwire doctor --json and read every finding. Then explain in plain words what "
    "is wrong and fix what you can, one step at a time, checking each fix (hearwire test plays a line "
    "through Bella). Keep my settings and gitignored files. Anything that needs admin rights, a login, a "
    "password or accepting terms: give me the exact command and wait for me. Keep security features "
    "such as Smart App Control and macOS privacy settings enabled. Finish with a short summary of what "
    "you changed and anything left for me to do.")


def serve(root, port, render_phone=True, stt_model="small.en", machine=None, language="en",
          stt_language_detection=False, auto_send_voice=False, *, secret_machine=None, native_windows=False,
          stt_options=None, voice_cooldown_seconds=2.0, follow_spoken_origin=True, voice_router=None,
          auto_settle_after_s=AUTO_SETTLE_AFTER_S):
    hub = Hub(root, render_phone, stt_model, machine, language, stt_language_detection,
              auto_send_voice=auto_send_voice, secret_machine=secret_machine, stt_options=stt_options,
              voice_cooldown_seconds=voice_cooldown_seconds, follow_spoken_origin=follow_spoken_origin,
              voice_router=voice_router, auto_settle_after_s=auto_settle_after_s)
    server_options = {"exclusive_address": True} if native_windows else {}
    with receipts.hub_instance(root), HubServer(("127.0.0.1", port), Handler, **server_options) as server:
        server.hub = hub
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        records = follow(root / "events.jsonl", hub.stop)
        next(records)  # establish EOF before accepting writes through the API
        if machine:
            from inbox_relay import start_local
            start_local(root, machine, hub.stop)
            (root / "inbox.jsonl").open("ab").close()
            store.make_directory(root / "replies")
            inbox = follow(root / "inbox.jsonl", hub.stop)
            next(inbox)
            threading.Thread(target=hub.deliver_local, args=(inbox,), daemon=True).start()
        worker.start()
        threading.Thread(target=hub.prewarm_stt, name="stt-prewarm", daemon=True).start()
        try:
            hub.run(records)
        finally:
            hub.stop.set()
            (root / '.bound-hub-v1').unlink(missing_ok=True)
            records.close()
            server.shutdown()


def arguments(commands):
    hub = commands.add_parser("hub").add_subparsers(dest="action", required=True)
    hub.add_parser("serve").add_argument("--port", type=int, default=receipts.HUB_PORT)
    pair = hub.add_parser("pair")
    pair.add_argument("--name", default=None, help="device name (defaults to iPhone or iPad)")
    pair.add_argument("--form", choices=["phone", "tablet", "laptop", "desktop"], default="phone")
    pair.add_argument("--device", help="existing relay speaker for desktop or laptop pairing")
    pair.add_argument("--new", action="store_true", help="add another phone/tablet instead of replacing existing")
    display = pair.add_mutually_exclusive_group()
    display.add_argument("--qr-only", action="store_true", help="display only the QR (default)")
    display.add_argument("--show-token", action="store_true", help="also print the plaintext pairing link")
    top_pair = commands.add_parser("pair", help="Show a QR code to pair your iPhone or iPad")
    top_pair.add_argument("--name", default=None, help="device name (defaults to iPhone or iPad)")
    top_pair.add_argument("--form", choices=["phone", "tablet"], default="phone")
    top_pair.add_argument("--new", action="store_true", help="add another phone/tablet instead of replacing existing")
    top_pair.add_argument("--show-token", action="store_true", help="also print the plaintext pairing link")
    devices = commands.add_parser("device").add_subparsers(dest="action", required=True)
    for action in ("rename", "forget", "alias"):
        command = devices.add_parser(action)
        command.add_argument("id")
        if action != "forget":
            command.add_argument("value")
    hub.add_parser("tokens")
    from relay_lockdown import arguments as lockdown_arguments
    lockdown_arguments(hub)
    hub.add_parser("revoke").add_argument("name")
    for command in ("devices", "mute", "unmute"):
        commands.add_parser(command)
    switch = commands.add_parser("switch")
    switch.add_argument("--here", action="store_true")
    switch.add_argument("words", nargs="*")


def cli(args, routing):
    if routing.error:
        raise ValueError(routing.error)
    from hook.routing import check, hub_speaker

    root = Path.home() / routing.directory
    native_windows = os.name == "nt" and not routing.host and hub_speaker(getattr(routing, "settings", {}))
    if native_windows:
        store.require_private_windows_root(root)
    if args.cmd == "pair" or (
        args.cmd == "hub"
        and args.action == "pair"
        and getattr(args, "form", "phone") in ("phone", "tablet")
        and not getattr(args, "device", None)
        and (getattr(args, "name", None) is None or (getattr(routing, "host", None) and not routing.settings.get("hub_serve")))
    ):
        import phone_pair

        return phone_pair.cli_pair(args, routing)
    if args.cmd != "hub":
        words = ""
        if args.cmd == "switch":
            if args.here == bool(args.words):
                raise ValueError("specify device words or --here")
            words = routing.device if args.here else " ".join(args.words)
            if not words.strip() or not words.isprintable() or len(words) > 256:
                raise ValueError("invalid device words")
        action = "here" if args.cmd == "switch" and args.here else args.cmd
        if args.cmd == "device":
            action = args.action
            words = json.dumps([args.id, getattr(args, "value", "")])
        from locales import catalog as messages_for, ui_language
        language = ui_language(getattr(routing, "settings", {}))
        messages = ({key: value for key, value in messages_for(language).items() if key.startswith("devices_")}
                    if language != "en" else None)
        if routing.host:
            from relay_client import require_owner
            require_owner(routing)
            from remote_relay import SSH
            command = store.remote_command(routing.directory, action, words, messages)
            return subprocess.run([*SSH, routing.host, command], input=Path(store.__file__).read_bytes()).returncode
        return store.control(root, action, words, messages)
    if args.action == "lock-down":
        from relay_lockdown import cli as lockdown_cli
        return lockdown_cli(args, routing, root)
    qrcode = None
    if args.action == "pair":
        from pairing_url import checked_url

        form = getattr(args, "form", "phone")
        remote_phone = sys.platform == "darwin" and hub_speaker(routing.settings) and form in ("phone", "tablet")
        url = checked_url(routing.settings.get("hub_url"), form, require_remote=remote_phone)
        if (sys.platform == "win32" and sys.stdout is None) or not sys.stdout.isatty():
            raise ValueError("Run hub pair directly in a private terminal. Pairing credentials cannot be redirected.")
        try:
            import qrcode
        except ImportError:
            if not getattr(args, "show_token", False):
                raise ValueError("QR-only pairing requires the qrcode package.") from None
    store.initialize(root)
    if args.action == "serve":
        from hook.routing import local_identity

        if not routing.host and not routing.settings.get("no_hooks"):
            import t3_adapter
            t3_adapter.watch(routing.settings, talkback.speak_reply, lambda m: print(m, flush=True))
        options = {"native_windows": True} if native_windows else {}
        if "follow_spoken_origin" in routing.settings:
            options["follow_spoken_origin"] = routing.settings.get("follow_spoken_origin") is not False
        if {"stt_temperature", "stt_condition_on_previous", "stt_device", "stt_idle_unload_s",
                "stt_ffmpeg", "low_resource"} & set(routing.settings):
            options["stt_options"] = recognition_options(routing.settings)
        if "voice_cooldown_seconds" in routing.settings:
            options["voice_cooldown_seconds"] = routing.settings["voice_cooldown_seconds"]
        if "voice_router" in routing.settings:
            options["voice_router"] = routing.settings["voice_router"]
        if "auto_settle_after_s" in routing.settings:
            options["auto_settle_after_s"] = routing.settings["auto_settle_after_s"]
        if hub_speaker(routing.settings):
            origin, options["secret_machine"] = local_identity(routing.settings, routing.device)
        else:
            origin = routing.settings.get("machine") or routing.default_device()
        serve(root, args.port, routing.settings.get("phone_render", True), routing.settings.get("stt_model", "small.en"),
              origin, routing.settings.get("language", "en"), routing.settings.get("stt_language_detection", False),
              routing.settings.get("auto_send_voice", False), **options)
        return 0
    with store.locked(root):
        entries = tokens(root)
        if args.action == "tokens":
            for item in entries.values():
                print(item["name"], item["created"])
            return 0
        if args.action == "revoke":
            remaining = {key: v for key, v in entries.items() if v["name"] != args.name}
            if remaining == entries:
                raise ValueError("unknown token name")
            removed = {v["device"] for v in entries.values() if v["name"] == args.name}
            apps = {d["id"] for d in store.records(root) if d["transport"] == "app"}
            for key in (removed & apps) - {v["device"] for v in remaining.values()}:
                store.edit(root, "forget", key)
            store.write(root / "tokens.json", json.dumps(remaining))
            return 0
        if not args.name:
            raise ValueError("--name is required for desktop or laptop pairing")
        bound = desktop_binding(args, root)
        device = bound or re.sub(r"[^a-z0-9]+", "-", args.name.lower()).strip("-")
        if not bound and device in {d["id"] for d in store.records(root)}:
            raise ValueError("device id already exists; choose another name")
        store.device_id(device)
        if native_windows and (problem := check(device=device, windows_local=True)):
            raise ValueError(problem + ". Choose another pairing name.")
        form = getattr(args, "form", "phone")
        token = secrets.token_urlsafe(32)
        entries[hashlib.sha256(token.encode()).hexdigest()] = dict(name=args.name, device=device, form=form, created=store.iso(time.time()))
        updated = json.dumps(entries)
        if len(updated.encode()) > store.TOKEN_REGISTRY_MAX:
            raise ValueError("device token registry is full")
        store.write(root / "tokens.json", updated)
        if not bound:
            store.register(root, device, args.name, "ios", form, "app")
    link = "hearwire://pair?" + urlencode(dict(url=url, token=token))
    print("This QR or link grants access to your Hearwire hub. Keep it private and clear terminal scrollback after pairing.",
          file=sys.stderr)
    if form in ("desktop", "laptop"):
        print("This device gets full control of your agents. Pair only a device you trust as much as the hub.",
              file=sys.stderr)
    if getattr(args, "show_token", False):
        print(link)
    if qrcode is not None:
        qr = qrcode.QRCode()
        qr.add_data(link)
        qr.print_ascii(tty=False)
    return 0
