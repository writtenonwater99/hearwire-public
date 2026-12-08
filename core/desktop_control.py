"""Local relay liveness and speaker controls shared by the desktop client."""
from contextlib import contextmanager
import json
import os
import stat
import threading
import time

from pathlib import Path

import hub_store as store
from hub_store import GROUP_ID, skip_fresh, write

RELAY_BEAT = "hearwire-relay-beat"
RELAY_PLAYBACK = RELAY_BEAT + " playback-id-v1"
BARGE_TURN_TTL_S = 3


def _stale_seconds(value, default=12.0):
    """A relay staleness bound in seconds: a finite number from 3 to 300, else the default."""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return default
    return value if 3 <= value <= 300 else default


# The hub shell beats every 5 s. No beat for this long means the relay is half-dead (T0-2).
RELAY_STALE_S = _stale_seconds(os.environ.get("HEARWIRE_RELAY_STALE_S"))
RELAY_FIRST_BEAT_GRACE_S = 10.0   # the SSH ConnectTimeout: the first beat may follow the handshake


class BeatWatchdog:
    """Remembers the last relay beat in memory and calls on_stale once when none came in time.

    The caller feeds beat() from the remote stderr stream and passes a callback that kills the SSH
    child, so a connection whose tail went quiet ends and reconnects instead of staying half-dead."""

    def __init__(self, on_stale, stale_s=None, *, grace_s=RELAY_FIRST_BEAT_GRACE_S, poll_s=None,
                 clock=time.monotonic):
        self.stale_s = RELAY_STALE_S if stale_s is None else float(stale_s)
        self._on_stale = on_stale
        self._clock = clock
        self._poll_s = poll_s if poll_s is not None else max(0.05, min(1.0, self.stale_s / 8))
        self._stop = threading.Event()
        self._thread = None
        self.beats = 0
        self.fired = False
        # Until the first beat the deadline also covers the SSH handshake.
        self.last_beat = clock() + grace_s

    def beat(self):
        self.last_beat = self._clock()
        self.beats += 1

    def age(self):
        return self._clock() - self.last_beat

    def _watch(self):
        while not self._stop.wait(self._poll_s):
            if self.age() > self.stale_s:
                self.fired = True
                try:
                    self._on_stale(self.age())
                except Exception:
                    pass
                return

    def __enter__(self):
        self._thread = threading.Thread(target=self._watch, name="relay beat watchdog", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(2)
        return False


def relay_heartbeat_fresh(root):
    try:
        return -1 <= time.time() - (root / "relay-heartbeat").stat().st_mtime < RELAY_STALE_S
    except OSError:
        return False


@contextmanager
def relay_presence(root, stream, *, peer=None):
    """Only a heartbeat from the remote tail can mark the local relay connected."""
    path = root / "relay-heartbeat"
    stop = threading.Event()
    gate = threading.Lock()

    def drain():
        try:
            for line in stream:
                with gate:
                    if stop.is_set():
                        return
                    signal = line.rstrip()
                    if signal in (RELAY_BEAT, RELAY_PLAYBACK):
                        try:
                            if signal == RELAY_PLAYBACK and peer:
                                write(path, json.dumps(dict(peer=peer, playback_id_until=time.time() + RELAY_STALE_S)))
                            else:
                                path.touch()
                        except OSError:
                            pass
        except (OSError, ValueError):
            pass
        finally:
            with gate:
                if not stop.is_set():
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass

    threading.Thread(target=drain, name="relay presence", daemon=True).start()
    try:
        yield
    finally:
        with gate:
            stop.set()
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


def supports_playback_id(root, peer):
    try:
        state = json.loads((root / "relay-heartbeat").read_text(encoding="utf8"))
        return state.get("peer") == peer and state.get("playback_id_until", 0) > time.time()
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def speaker_hold(path, event, now=None):
    """Write a control in the existing speaker hold format."""
    on = event.get("on") is True
    ttl = min(max(float(event.get("ttl") or 65), 1), 75)
    skip = event.get("skip") if not on and isinstance(event.get("skip"), str) else None
    until = (time.time() if now is None else now) + ttl
    write(path, json.dumps(dict(on=on, until=until, skip=skip)))


def publish_attempt(skip_path, line):
    marker = Path(skip_path).with_name("playback-attempt")
    if line is None:
        marker.unlink(missing_ok=True)
    else:
        write(marker, line)


def current_attempt(root):
    try:
        fd = os.open(root / "playback-attempt", os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
                     | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return None
            line = stream.read(33).decode("ascii")
        return line if GROUP_ID.fullmatch(line) else None
    except (OSError, UnicodeError):
        return None


def route_skip(root, machine, player, *, emit_phone=None, direct=False):
    """Capture selection and local attempt at acceptance. An idle local Skip is a no-op."""
    with store.locked(root):
        try:
            selected = (root / "speaker").read_text().strip()
        except FileNotFoundError:
            selected = None
        if selected == "muted" or (root / "muted").exists():
            return
        device = next((d for d in store.records(root) if d["id"] == selected), {})
        if emit_phone and device.get("transport") == "app" and device.get("form") in ("phone", "tablet"):
            emit_phone("skip", {"at": time.time()}, to=selected)
        elif device.get("transport") == "local" or (direct and player and selected == machine):
            if selected != machine:
                return
            if player is None:
                from hook import routing
                player = routing.ROOT
            line = current_attempt(player)
            if line is None:
                return
            if direct:
                speaker_skip(player / "skip", line=line)
            else:
                store.append_event(root, dict(hook_event_name="Control", control="skip-line", to=selected, line=line),
                                   already_locked=True)
        else:
            event = dict(hook_event_name="Control", control="skip")
            if device or not (root / "policy-active").exists():
                # Legacy SSH speakers understand skip. Updated readers also honor its recipient.
                event["to"] = selected or "unassigned"
            store.append_event(root, event, already_locked=True)


def speaker_skip(path, now=None, *, line=None):
    """Write a local Skip, optionally scoped to one playback line."""
    now = time.time() if now is None else now
    if line is None:
        write(path, json.dumps([now, now]))
        return
    if not isinstance(line, str) or not GROUP_ID.fullmatch(line):
        raise ValueError("invalid Skip line")
    write(path.with_name(path.name + ".line"), json.dumps([now, line]))


def line_skip_pending(path, line):
    """Check the latest scoped Skip without consuming one meant for another playback."""
    if line is None:
        return False
    try:
        fd = os.open(os.fspath(path) + ".line", os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
                     | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return False
            at, target = json.loads(stream.read(128))
        return target == line and skip_fresh(at, time.time())
    except (OSError, ValueError, TypeError):
        return False


def take_skip(path, *, playing):
    """Consume an ordinary Skip. It cuts audio only during playback."""
    if not os.path.exists(path):
        return False
    claimed = os.fspath(path) + ".claimed"
    try:
        os.replace(path, claimed)  # A second press can safely create a new flag during the read.
    except OSError:
        return False
    try:
        fd = os.open(claimed, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as f:
            info = os.fstat(f.fileno())
            if not playing or not stat.S_ISREG(info.st_mode):
                return False
            raw = f.read(128)
            if raw:
                _, received_at = json.loads(raw)
            else:
                # Older local producers write an empty flag. Its mtime bounds its local life.
                received_at = info.st_mtime
    except (OSError, ValueError, TypeError):
        return False
    finally:
        try:
            os.unlink(claimed)
        except OSError:
            pass
    return skip_fresh(received_at, time.time())
