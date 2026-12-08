#!/usr/bin/env python3
"""Follow the configured hub and dispatch fresh events for this device."""
from collections import deque
from contextlib import closing, contextmanager
import json
import os
import queue
import random
from shlex import quote
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import routing
from auxiliary_log import append_log

sys.path.insert(0, str(routing.ROOT))
from hub_store import GROUP_ID, SKIP_TTL_S, remote_command, skip_fresh
from desktop_control import (RELAY_BEAT, RELAY_PLAYBACK, RELAY_STALE_S, RELAY_FIRST_BEAT_GRACE_S, BeatWatchdog,
                             _stale_seconds,
                             speaker_hold, speaker_skip, relay_presence)
import talkback
import inbox_relay
import desktop_policy
import policy_job
import relay_client
from settings_lock import settings_lock

SPEAK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "speak.py")
CODEX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "codex.py")  # lines tagged _source=codex
HOST = routing.host
STALE_S = 90
LOG = os.path.join(routing.ROOT, "hearwire-relay.log")
ME = routing.device
MODE = os.environ.get("HEARWIRE_MODE", "final")
COUNT_LOG_S = 60
# The only hook events another machine may hand us. A queue writer must not be able to run this
# machine's prompt commands (UserPromptSubmit: mute a session, rename a thread).
RELAYED_EVENTS = ("Stop", "Notification", "MessageDisplay", "PermissionRequest")
SSH = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=10",
       "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3"]
# The restricted broker already applies the hub-clock deadline. The legacy shell tail
# runs this check on the hub for Skip records, without starting Python for speech or holds.
# Keep the SSH command on one line. Reserve exit 1 for an identified, expired Skip.
LEGACY_SKIP_CHECK = (
    "import sys; report = sys.excepthook; sys.excepthook = lambda *exc: (report(*exc), sys.exit(2)); "
    "import json, time; event = json.load(sys.stdin); "
    "is_skip = isinstance(event, dict) and event.get('hook_event_name') == 'Control' and event.get('control') == 'skip'; "
    "at = event.get('_spooled_at') if is_skip else None; now = time.time(); "
    f"sys.exit(is_skip and not (type(at) in (int, float) and now - {SKIP_TTL_S} < at <= now + 1))"
)
# The legacy event tail runs as three supervised children of one remote shell, so no part of it can
# outlive the rest (T0-2). The shell itself only waits, which lets its HUP/INT/TERM traps fire at once:
#   reader  `tail -F events.jsonl | while read`. GNU tail gets --pid=<shell>, so it exits within a
#           second of the shell even after a SIGKILL. Its PID is kept for the other two.
#   beat    one heartbeat every 5 s on stderr. A write failure on stderr (the client is gone) ends it
#           at once; touch errors end it only after three in a row. When it ends it stops the reader.
#   dog     every 2 s: the shell, its parent (sshd's session) and the beat must be alive, and this
#           connection must still hold the device's lease (relay-live/<device>.events; a reconnect
#           takes it over, so a silently dropped connection is reaped on the next connect). Every 16 s
#           the beat must have touched its stamp (catches a stopped or hung beat). Otherwise it kills
#           the beat and the reader.
# Tests replace `tail`, `sleep` and `command` with shell functions, so those names are used exactly as
# before and `tail` still receives exactly "-n 0 -F events.jsonl" when it is not GNU tail.
_LIVE = "relay-live"
TAIL = (f"umask 077; mkdir -p {quote(routing.directory)} && cd {quote(routing.directory)} && touch events.jsonl || exit 1; "
        f"mkdir -p seen bound-followers-v1 {_LIVE} || exit 1; "
        f"me=$$; pp=$PPID; st={_LIVE}/$me; own={quote(_LIVE + '/' + ME + '.events')}; beat=; dog=; reader=; "
        'kill -0 "$pp" 2>/dev/null || pp=$me; '
        'echo "$me" > "$own" && : > "$st" && : > "$st.ref" || exit 1; '
        'hw_gone() { t=; read -r t 2>/dev/null < "$st.tail"; kill $t $reader 2>/dev/null; }; '
        'hw_stop() { trap - EXIT HUP INT TERM; kill $dog $beat 2>/dev/null; hw_gone; o=; read -r o 2>/dev/null < "$own"; '
        '[ "$o" != "$me" ] || rm -f "$own"; rm -f "$st" "$st.ref" "$st.tail"; }; '
        "trap hw_stop EXIT; trap 'exit 1' HUP INT TERM; "
        # GNU getopt permutes, so --pid may follow the file name (skipped under POSIXLY_CORRECT).
        'p=; [ -z "$POSIXLY_CORRECT" ] && tail --pid=$me --version >/dev/null 2>&1 && p=--pid=$me; exec 3<&0; '
        '{ tail -n 0 -F events.jsonl $p <&3 3<&- & echo $! > "$st.tail"; wait; } | while IFS= read -r line; do '
        "case \"$line\" in *'\"control\": \"skip\"'*|*'\"control\":\"skip\"'*) "
        'if command -v python3 >/dev/null; then py=python3; else py="$HOME/hearwire/.venv/bin/python"; fi; '
        f'printf "%s\\n" "$line" | "$py" -c {quote(LEGACY_SKIP_CHECK)} 2>/dev/null '
        '|| { [ "$?" -ne 1 ] || continue; };; esac; '
        # The hub's voice picker choice rides just before each line (see relay_broker.voice_line).
        "v=voice-preferences/settings.json; if [ -f \"$v\" ] && [ ! -L \"$v\" ]; then "
        "v=$(head -c 32768 \"$v\" | tr -d '\\r\\n'); [ -n \"$v\" ] && printf 'hearwire-voices %s\\n' \"$v\"; fi; "
        'owner=$(cat speaker 2>/dev/null || echo unassigned); '
        'if [ -f muted ]; then owner=muted; elif [ "$owner" != muted ] && [ -f policy-active ]; then owner=policy; '
        'elif [ "$owner" = policy ]; then owner=:policy; fi; '
        """printf '%s %s\\n' "$owner" "$line"; done & reader=$!; exec 3<&-; """
        # One heartbeat every 5 s marks this relay connected (the tray app reads it); every sixth
        # beat also asks for the device signals the speech policy has switched on.
        '(f=0; n=0; while kill -0 "$me" 2>/dev/null; do '
        f"echo {RELAY_BEAT} >&2 || break; "
        f'if touch {quote("seen/" + ME)} {quote("bound-followers-v1/" + ME)} "$st" 2>/dev/null; then f=0; '
        'else f=$((f+1)); [ "$f" -lt 3 ] || break; fi; '
        'if [ $((n % 6)) -eq 0 ]; then case "$(cat policy-active 2>/dev/null)" in '
        '"1 activity") echo "hearwire-policy-tick activity" >&2 ;; '
        '"1 headphones") echo "hearwire-policy-tick headphones" >&2 ;; '
        '"1 activity headphones") echo "hearwire-policy-tick activity headphones" >&2 ;; '
        'esac; fi; if [ -f wake-monitor ] && [ -n "$(find wake-monitor -mmin -1 -print 2>/dev/null)" ]; then '
        f'echo {quote(RELAY_PLAYBACK)} >&2; echo "hearwire-wake-tick" >&2; fi; n=$((n+1)); sleep 5 >/dev/null 2>&1; done; hw_gone) & beat=$!; '
        '(i=0; while sleep 2 >/dev/null 2>&1; do '
        'kill -0 "$me" 2>/dev/null && kill -0 "$pp" 2>/dev/null && kill -0 "$beat" 2>/dev/null || break; '
        'o=; read -r o 2>/dev/null < "$own"; [ "$o" = "$me" ] || break; '
        'i=$((i+1)); [ "$i" -lt 8 ] && continue; i=0; [ "$st" -nt "$st.ref" ] || break; touch "$st.ref" 2>/dev/null; '
        'done; kill -9 "$beat" 2>/dev/null; hw_gone) & dog=$!; '
        'wait "$reader"')
# Talk-back: messages for sessions on this machine. Each record names its machine in "to".
# GNU tail exits with sshd's session process (--pid); elsewhere a guard subshell does the same.
INBOX_TAIL = (f"umask 077; mkdir -p {quote(routing.directory)} && cd {quote(routing.directory)} && touch inbox.jsonl || exit 1; "
              'pp=$PPID; kill -0 "$pp" 2>/dev/null || pp=$$; '
              'if [ -z "$POSIXLY_CORRECT" ] && tail --pid=$$ --version >/dev/null 2>&1; then exec tail --pid="$pp" -n 0 -F inbox.jsonl; fi; '
              'tail -n 0 -F inbox.jsonl & t=$!; '
              '(while kill -0 "$pp" 2>/dev/null && kill -0 "$t" 2>/dev/null; do sleep 5 >/dev/null 2>&1; done; kill "$t" 2>/dev/null) & g=$!; '
              """trap 'kill "$t" "$g" 2>/dev/null' EXIT; trap 'exit 1' HUP INT TERM; wait "$t\"""")


def log(msg):
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        append_log(LOG, time.strftime("%Y-%m-%d %H:%M:%S ") + msg)
    except OSError:
        pass


def decide(raw, now, me=ME, mode=MODE, *, finish_progress=None, local=False):
    """One spooled line -> (script, payload) to run, or (None, reason) to drop it."""
    owner, _, line = raw.partition(" ")
    try:
        d = json.loads(line)
        if not isinstance(d, dict):
            return None, "bad"
        if d.get("hook_event_name") == "PolicyProgressEnd":
            at = d.get("_spooled_at")
            if type(at) not in (int, float) or not now - STALE_S <= at <= now + 30:
                return None, "stale"
            if not desktop_policy.progress_key(d.get("progress_key")) or not isinstance(d.get("targets"), list):
                return None, "bad"
            if me not in d["targets"]:
                return None, "owner"
            return "progress_end", d
        if d.get("hook_event_name") == "Control":
            kind = d.get("control")
            if kind in ("skip", "skip-line") and d.get("to", me) != me:
                return None, "owner"
            if kind == "skip-line":
                if not local or owner == "muted":
                    return None, "owner"
                target_line = d.get("line")
                if "to" not in d or not isinstance(target_line, str) or not GROUP_ID.fullmatch(target_line):
                    return None, "bad"
                return ("control", d) if skip_fresh(d.get("_spooled_at"), now) else (None, "stale")
            if kind == "skip" and "line" in d:
                return None, "bad"
            at = d.get("_spooled_at")
            if kind in ("skip", "skip-line") and type(at) not in (int, float):
                return None, "stale"
            fresh = -30 <= now - float(at or 0) <= 30
            return ("control", d) if fresh else (None, "stale")
        d, reason = desktop_policy.unwrap(owner, d, now, me, STALE_S)
        if reason:
            return None, reason
        observed_at = float(d.pop("_spooled_at", now if d.get("version") == 1 else 0) or 0)
        age = now - observed_at
        if "_progress_key" in d and observed_at:
            # Privacy-safe stage stamps travel with hub speech; voice_timing validates them.
            timing = d.get("_timing")
            d["_timing"] = dict(timing if isinstance(timing, dict) else {}, hub_queued=observed_at)
    except (ValueError, TypeError, AttributeError, OverflowError):
        return None, "bad"
    if not -30 <= age <= STALE_S:
        return None, "stale"
    if mode != "stream" and d.get("hook_event_name") == "MessageDisplay":
        return None, "display"
    if d.get("version") == 1:
        return str(routing.ROOT / "hearwire.py"), d
    if d.get("hook_event_name") not in RELAYED_EVENTS:
        return None, "event"
    if finish_progress and d["hook_event_name"] == "Stop" and "_policy_line" not in d:
        finish_progress(d.get("_origin"), d.get("_thread") or d.get("session_id"), observed_at)
    if d.get("_source") == "codex":
        del d["_source"]
        return CODEX, d
    return SPEAK, d


HOLD = os.path.join(routing.ROOT, "hold")    # read by speaker.py: the user is talking
SKIP = os.path.join(routing.ROOT, "skip")


def control(d, now, *, local=False):
    """A talk-back control from the main: hold (pause Bella while the user talks), release, skip."""
    kind = d.get("control")
    try:
        if kind == "hold":
            on = d.get("on") is True
            skip = d.get("skip") if not on and isinstance(d.get("skip"), str) else None
            speaker_hold(Path(HOLD), d, now)
            log(f"control: hold {'on' if on else 'off'}" + (" (answered the speaking thread)" if skip else ""))
        elif kind == "skip" and "line" not in d:
            speaker_skip(Path(SKIP), now)
            log("control: skip")
        elif kind == "skip-line" and local:
            at, line = d.get("_spooled_at"), d.get("line")
            if d.get("to") != ME or not isinstance(line, str) or not GROUP_ID.fullmatch(line) or not skip_fresh(at, now):
                return
            # A speech child can hold up dispatch after the reader has admitted this control.
            root = Path.home() / routing.directory
            if (root / "muted").exists() or (root / "speaker").read_text().strip() == "muted":
                return
            speaker_skip(Path(SKIP), at, line=line)
            log("control: skip-line")
    except (OSError, ValueError, TypeError) as e:
        log(f"control: {e!r}")


_COUNT_LOCK = threading.Lock()


def count_drop(counts, reason, state, now, amount=1):
    """Tally one dropped line; log the tallies at most once a minute, and only if they moved."""
    with _COUNT_LOCK:
        counts[reason] = counts.get(reason, 0) + amount
        if now - state.get("at", 0) >= COUNT_LOG_S and counts != state.get("last"):
            log("dropped " + " ".join(f"{k}={v}" for k, v in sorted(counts.items())))
            state["at"], state["last"] = now, dict(counts)


def stderr_lines(p, ssh, beat=None):
    """The remote heartbeat stream, read once: every line goes to the caller (relay presence), a
    copy feeds the speech-policy reporter, and each beat line also calls beat() (the watchdog)."""
    stream = getattr(p, "stderr", None)
    if stream is None:
        return
    copies = queue.Queue()
    wake_pending = threading.Event()

    def playback():
        try:
            report_playback()
        finally:
            wake_pending.clear()

    desktop_policy.report_ticks(iter(copies.get, None), ssh, routing.directory, ME, log,
                                playback=playback)
    try:
        for line in stream:
            if beat is not None and line.rstrip() in (RELAY_BEAT, RELAY_PLAYBACK):
                beat()
            if line.rstrip() != "hearwire-wake-tick":
                copies.put(line)
            elif not wake_pending.is_set():
                wake_pending.set()
                copies.put(line)
            yield line
    finally:
        copies.put(None)


def report_playback():
    from wake_remote import Client, local_sample

    sample = local_sample(routing.ROOT, routing.settings.get("local_speaker") is not False, time.time())
    if sample is not None:
        Client(routing).request(dict(op="playback", **sample))


@contextmanager
def tail(verb, legacy, stderr):
    restricted = relay_client.enabled(routing.settings)
    argv = relay_client.arguments([*SSH, HOST], verb) if restricted else [*SSH, HOST, legacy]
    popen_opts = {}
    if os.name == "nt" and subprocess.Popen is _REAL_SUBPROCESS_POPEN and hasattr(subprocess, "CREATE_NO_WINDOW"):
        popen_opts["creationflags"] = subprocess.CREATE_NO_WINDOW
    with subprocess.Popen(argv, stdin=subprocess.PIPE if restricted else None, stdout=subprocess.PIPE,
                          stderr=stderr, text=True, encoding="utf-8", errors="replace", **popen_opts) as p:
        try:
            yield p
        finally:
            if restricted:
                p.stdin.close()
                try:
                    p.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    p.kill()


def _win_run_opts():
    if os.name == "nt" and subprocess.run is _REAL_SUBPROCESS_RUN and hasattr(subprocess, "CREATE_NO_WINDOW"):
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


FIRST_BEAT_GRACE_S = RELAY_FIRST_BEAT_GRACE_S


def relay_stale_s(settings=None):
    """No beat for this long ends the connection (settings relay_stale_s, env HEARWIRE_RELAY_STALE_S)."""
    settings = routing.settings if settings is None else settings
    return _stale_seconds(settings.get("relay_stale_s"), RELAY_STALE_S)


def _kill(p):
    kill = getattr(p, "kill", None)
    if kill is not None:
        try:
            kill()
        except OSError:
            pass


def _stale_killer(p):
    def on_stale(age):
        log(f"relay: no heartbeat for {age:.1f}s; dropping the connection")
        _kill(p)
    return on_stale


def remote_records(stream):
    """Remote tail lines as (is_control, voice line, line), the shape playback_lines reads ahead.

    A hub voice line belongs to the line after it, so the pair stays together."""
    from voices import HUB_VOICES_LINE

    voices = None
    for raw in stream:
        line = raw.strip()
        if not line:
            continue
        if line.startswith(HUB_VOICES_LINE + " "):
            voices = line
            continue
        _, _, body = line.partition(" ")
        yield '"Control"' in body and _is_control(body), voices, line
        voices = None


def _is_control(body):
    try:
        record = json.loads(body)
    except (ValueError, RecursionError):
        return False
    return isinstance(record, dict) and record.get("hook_event_name") == "Control"


def priority_controls(counts, state, *, local=False):
    """Handle a Control line on the reader thread, before speech queued behind a slow hook child.

    Returns True when the line was consumed (handled or dropped); anything else stays queued."""
    def handle(line):
        line = line.strip()
        now = time.time()
        script, d = decide(line, now, local=local)
        if script is None:
            count_drop(counts, d, state, now)
            return True
        if script != "control":
            return False
        control(d, now, local=local)
        return True
    return handle


def relay_once(counts=None, state=None):
    metadata = dict(name=routing.settings.get("device_name") or socket.gethostname(),
                    platform=routing.machine_platform(), form=routing.settings.get("device_form") or routing.machine_form())
    if relay_client.enabled(routing.settings):
        relay_client.request([*SSH, HOST], "register", metadata, timeout=30)
    else:
        command = remote_command(routing.directory, "register", json.dumps([ME, metadata["name"], metadata["platform"], metadata["form"]]))
        subprocess.run([*SSH, HOST, command], input=(routing.ROOT / "core" / "hub_store.py").read_bytes(),
                       check=True, timeout=30, **_win_run_opts())
    counts = {} if counts is None else counts
    state = {} if state is None else state
    with tail("tail-events", TAIL, subprocess.PIPE) as p:
        watchdog = BeatWatchdog(_stale_killer(p), relay_stale_s(), grace_s=FIRST_BEAT_GRACE_S)
        with (relay_presence(routing.ROOT, stderr_lines(p, [*SSH, HOST], watchdog.beat),
                             peer=[HOST, relay_client.enabled(routing.settings), routing.directory]),
              watchdog):
            log(f"connected to {HOST}")
            stop = threading.Event()
            lines = playback_lines(remote_records(p.stdout), stop, counts, state,
                                   priority=priority_controls(counts, state))
            with closing(lines):
                try:
                    play_events(lines, counts, state)
                except BaseException:
                    _kill(p)    # the reader thread is blocked on stdout until the child ends
                    raise
    return p.wait()


def local_events(root, reports, stop):
    from hub import follow
    import hub_store as store
    from relay_broker import document, event_line, marker, TICKS, voice_line

    if os.name == "nt" and routing.hub_speaker(routing.settings):
        store.require_private_windows_root(root)
    store.initialize(root)
    with closing(follow(root / "events.jsonl", stop)) as records:
        with store.locked(root):
            if not any(d["id"] == ME and d["transport"] == "local" for d in store.records(root)):
                raise ValueError("local speaker is not registered")
        next_beat = next_report = 0
        heartbeat = routing.ROOT / "relay-heartbeat"
        for raw in records:
            now = time.monotonic()
            if now >= next_beat:
                next_beat = now + 5
                store.make_directory(root / 'bound-followers-v1')
                (root / 'bound-followers-v1' / ME).touch(mode=0o600)
                heartbeat.touch()
                if now >= next_report:
                    next_report = now + 30
                    signals = marker(root / "policy-active")
                    if signals in TICKS:
                        reports.put("hearwire-policy-tick " + signals[2:])
            if not raw:
                continue
            try:
                record = document(raw)
            except (ValueError, RecursionError):
                continue
            if line := event_line(root, ME, record):
                control = record.get("hook_event_name") in ("Control", "PolicyProgressEnd")
                yield control, voice_line(root), line


LOCAL_BACKLOG = 128
_REAL_SUBPROCESS_RUN = subprocess.run
_REAL_SUBPROCESS_POPEN = subprocess.Popen


def playback_lines(records, stop, counts, state, *, limit=LOCAL_BACKLOG, priority=None):
    """Read ahead independently of hook children, keeping each voice choice with its event.

    With priority, a control line is offered to priority(line) on the reader thread first; a line
    it consumes never waits behind queued speech."""
    mailbox = threading.Condition()
    pending = deque()
    dropped = 0
    done = False
    error = None

    def read():
        nonlocal dropped, done, error
        try:
            with closing(records) as source:
                for item in source:
                    if priority is not None and item[0]:
                        try:
                            if priority(item[2]):
                                continue
                        except Exception as exc:
                            log(f"priority control: {exc!r}")
                    with mailbox:
                        if len(pending) == limit:
                            oldest = next((i for i, record in enumerate(pending) if not record[0]), None)
                            dropped += 1
                            if oldest is None:
                                continue  # Preserve queued controls when the hand-off is full of them.
                            del pending[oldest]
                        pending.append(item)
                        mailbox.notify()
        except Exception as exc:
            error = exc
        finally:
            with mailbox:
                done = True
                mailbox.notify()

    reader = threading.Thread(target=read, name="local hub events", daemon=True)
    reader.start()
    try:
        while True:
            with mailbox:
                mailbox.wait_for(lambda: pending or done)
                item = pending.popleft() if pending else None
                lost, dropped = dropped, 0
            if lost:
                count_drop(counts, "local_backlog", state, time.time(), lost)
            if item is None:
                if error:
                    raise error
                return
            _, voices, line = item
            if voices:
                yield voices
            yield line
    finally:
        stop.set()
        reader.join()


def relay_local(counts, state, *, stop=None):
    root = Path.home() / routing.directory
    reports = queue.Queue()
    desktop_policy.report_ticks(iter(reports.get, None), (), routing.directory, ME, log, local_root=root)
    if stop is None:
        stop = threading.Event()
    try:
        with closing(playback_lines(local_events(root, reports, stop), stop, counts, state,
                                    priority=priority_controls(counts, state, local=True))) as lines:
            play_events(lines, counts, state, local=True)
    finally:
        reports.put(None)
        (routing.ROOT / "relay-heartbeat").unlink(missing_ok=True)


def _enqueue_progress_in_process(spool, event, hub_voices_json):
    """Fast in-process spool enqueue for validated PolicyProgress (avoids ~210 ms Python spawn)."""
    if routing.settings.get("local_speaker") is False:
        return False
    text = event.get("text")
    kind = event.get("kind", "speak")
    project = event.get("project", "")
    agent = event.get("agent", "generic")
    if (type(event.get("version")) is not int or event["version"] != 1
            or not isinstance(text, str) or not text.strip() or len(text) > 16384
            or kind != "speak" or not all(isinstance(x, str) and len(x) <= 120 for x in (project, agent))):
        return False
    from hub_store import make_directory
    import hook_storage
    from language import normalize_language
    from language_tts import detect_language
    from voices import shared_preferences

    language = normalize_language(event.get("language"), None)
    if "language" in event and language is None:
        return False
    meta = policy_job.fields(event)
    if "_progress_key" not in meta:
        return False
    who = dict(session=event.get("_thread") or project or agent,
               title=event.get("_title") or project,
               source=agent)
    if event.get("_origin"):
        who["_origin"] = event["_origin"]
    if event.get("_thread"):
        who["_thread"] = event["_thread"]
    playback_id = event.get("_reply_line") or event.get("_playback_id")
    if playback_id:
        meta["playback_id"] = playback_id
    job = dict(kind=kind, text=text, ts=time.time(), **meta, **who)
    job["language"] = language or detect_language(text, routing.settings.get("language", "en"))
    if hub_voices_json:
        voices = shared_preferences(hub_voices_json)
        if voices is not None:
            job["hub_voices"] = voices
    make_directory(spool, parents=True)
    name = f"2-{hook_storage.queue_name(time.time_ns())}.json"
    with hook_storage.atomic_writer(spool / name) as f:
        json.dump(job, f)
    return True


IN_PROCESS_EVENTS = ("Stop", "Notification")
_SPEAK_LOCK = threading.Lock()
_SPEAK_MODULE = None


def in_process_dispatch_enabled(settings=None):
    """Canary flag relay_in_process_dispatch (default off): run relayed Stop and Notification
    hooks inside this process instead of starting speak.py for each one."""
    settings = routing.settings if settings is None else settings
    return settings.get("relay_in_process_dispatch") is True


def _speak_module():
    global _SPEAK_MODULE
    if _SPEAK_MODULE is None:
        import speak
        if os.path.realpath(getattr(speak, "__file__", "")) != os.path.realpath(SPEAK):
            raise ImportError("speak resolves to another file")
        _SPEAK_MODULE = speak
    return _SPEAK_MODULE


def _dispatch_in_process(script, d, choice):
    """Run one relayed Stop or Notification through speak.main() in this process (T0-3).

    Returns False, before anything is spoken, when this event must take the subprocess path:
    the flag is off, the event is another kind, or the Stop would call the reply shaper (which can
    block for seconds; the child path keeps its 20 s kill). An error once speak.main() has started
    is logged and not retried, as speak.py's own entry point does, so nothing is spoken twice."""
    if (script != SPEAK or d.get("version") == 1 or d.get("hook_event_name") not in IN_PROCESS_EVENTS
            or not in_process_dispatch_enabled() or routing.settings.get("local_speaker") is False):
        return False
    if (d["hook_event_name"] == "Stop" and "_spoken_script" not in d
            and routing.settings.get("voice_shaper") == "adaptive"):
        return False
    from voices import HUB_VOICES_ENV

    speak = _speak_module()   # an ImportError here falls back to the child
    event = json.loads(json.dumps(d))   # the same copy a child would read from stdin
    with _SPEAK_LOCK:
        saved = {k: os.environ.get(k) for k in ("HEARWIRE_FROM_RELAY", HUB_VOICES_ENV)}
        read_event = speak.read_event
        try:
            os.environ["HEARWIRE_FROM_RELAY"] = "1"
            os.environ.pop(HUB_VOICES_ENV, None)
            if choice:
                os.environ[HUB_VOICES_ENV] = choice
            speak._OUTCOME, speak._LOCAL_JOBS, speak._REPORT = None, 0, False
            speak._DIRECT_HUB_VOICES = None
            speak.read_event = lambda *args, **kwargs: event
            try:
                speak.main()
            except Exception as exc:
                log(f"in-process {d['hook_event_name']}: {exc!r}")
        finally:
            speak.read_event = read_event
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
    return True


def play_events(lines, counts=None, state=None, *, local=False):
    counts = {} if counts is None else counts
    state = {} if state is None else state
    spool = Path(os.environ.get("HEARWIRE_DIR") or routing.ROOT) / "spool"
    options = {}
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW") and (
        (not HOST and routing.hub_speaker(routing.settings)) or subprocess.run is _REAL_SUBPROCESS_RUN
    ):
        options["creationflags"] = subprocess.CREATE_NO_WINDOW

    def finish_progress(origin, thread, observed_at):
        policy_job.retire_progress_for_final(spool, origin, thread, observed_at)

    with desktop_policy.progress_connection(spool) as stamp_progress:
        from voices import HUB_VOICES_LINE
        hub_voices = None
        for line in lines:
            line = line.strip()
            if not line:
                continue
            if line.startswith(HUB_VOICES_LINE + " "):
                # Applies to the next line only, so a hub change takes effect on the next reply.
                hub_voices = hub_voice_choice(line)
                continue
            choice, hub_voices = hub_voices, None
            now = time.time()
            script, d = decide(line, now, finish_progress=finish_progress, local=local)
            if script is None:
                count_drop(counts, d, state, now)
                continue
            if script == "control":
                control(d, now, local=local)
                continue
            if script == "progress_end":
                try:
                    desktop_policy.end_progress(spool, d["progress_key"])
                except OSError as exc:
                    log(f"could not retire progress: {exc!r}")
                continue
            if "_progress_key" in d:
                try:
                    stamp_progress(d)
                except OSError as exc:
                    log(f"skipping progress without a local lease: {exc!r}")
                    continue
            if isinstance(d.get("_timing"), dict):
                d["_timing"].update(relay_received=now, relay_spawned=time.time())
            if (subprocess.run is _REAL_SUBPROCESS_RUN and "_progress_key" in d
                    and d.get("version") == 1 and d.get("kind") == "speak"):
                try:
                    if _enqueue_progress_in_process(spool, d, choice):
                        continue
                except Exception as exc:
                    log(f"in-process progress enqueue fallback: {exc!r}")
            if subprocess.run is _REAL_SUBPROCESS_RUN:
                try:
                    if _dispatch_in_process(script, d, choice):
                        continue
                except Exception as exc:
                    log(f"in-process dispatch fallback: {exc!r}")
            try:
                subprocess.run([sys.executable, script] + (["event"] if d.get("version") == 1 else []), input=json.dumps(d), encoding="utf-8", timeout=20,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               env=relayed_env(choice), **options)
            except subprocess.TimeoutExpired:
                log("speak.py timed out on one event")


def hub_voice_choice(line):
    """The canonical JSON of a hub voice line, or None when the line is not a valid choice."""
    from voices import HUB_VOICES_LINE, shared_preferences

    shared = shared_preferences(line[len(HUB_VOICES_LINE) + 1:])
    return None if shared is None else json.dumps(shared, ensure_ascii=True, separators=(",", ":"))


def relayed_env(voices):
    """The environment for one relayed hook. Only the hub's own line sets the voice choice."""
    from voices import HUB_VOICES_ENV

    env = dict(os.environ, HEARWIRE_FROM_RELAY="1")
    env.pop(HUB_VOICES_ENV, None)
    if voices:
        env[HUB_VOICES_ENV] = voices
    return env


def store_id(key):
    return bool(GROUP_ID.fullmatch(key))


def report_result(result, *, summary=False):
    if relay_client.enabled(routing.settings):
        verb = "reply" if result.get("kind") == "reply" else "result"
        relay_client.request([*SSH, HOST], verb, result, timeout=30)
    elif result.get("kind") == "reply":
        key = str(result.get("id"))
        if not store_id(key):
            raise ValueError("invalid reply id")
        body = json.dumps(result, ensure_ascii=False).encode("utf-8")[:1_000_000]
        if summary:
            command = remote_command(routing.directory, "relay-summary", json.dumps([ME, result]))
            subprocess.run([*SSH, HOST, command], input=(routing.ROOT / "core" / "hub_store.py").read_bytes(),
                           capture_output=True, check=True, timeout=30, **_win_run_opts())
        else:
            subprocess.run([*SSH, HOST, f"umask 077; cd {quote(routing.directory)} && mkdir -p replies && "
                            f"cat > replies/.{key}.tmp && mv replies/.{key}.tmp replies/{key}.json"],
                           input=body, capture_output=True, timeout=30, **_win_run_opts())
    else:
        subprocess.run([*SSH, HOST, remote_command(routing.directory, "result", json.dumps(result))],
                       input=(routing.ROOT / "core" / "hub_store.py").read_bytes(), capture_output=True, timeout=30, **_win_run_opts())


def handle_summary(record):
    attempted = False

    def acknowledge(data):
        nonlocal attempted
        attempted = True
        report_result(dict(id=record["id"], kind="reply", status="ok", data=data), summary=True)

    with settings_lock(talkback.CONFIG):
        result = talkback.handle(record, ME, acknowledge_summary=acknowledge)
    if attempted and result["status"] != "ok":
        log(f"inbox: summary update failed: {result['detail']}")
    return result, attempted


def inbox_once(done):
    """Follow the main's inbox and deliver the messages addressed to this machine."""
    with tail("tail-inbox", INBOX_TAIL, subprocess.DEVNULL) as p:
        log("inbox: following")
        for line in p.stdout:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, dict) or record.get("id") in done:
                continue
            try:
                if record.get("kind") == "summary" and record.get("to") == ME:
                    result, attempted = handle_summary(record)
                else:
                    result, attempted = talkback.handle(record, ME), False
                if result is None:
                    continue
                done.append(record.get("id"))
                if record.get("private") is not True:
                    log(f"inbox: {result['status']}")
                if not attempted:
                    report_result(result)
            except (OSError, ValueError, subprocess.SubprocessError) as e:
                log(f"inbox: could not report {type(e).__name__}")
    return p.wait()


CATALOG_EVERY_S = 60


def publish_catalog(last):
    """Send this machine's catalog (projects, agents, models, summary) to the main when it changed,
    or about every two minutes as a liveness refresh (the main calls a machine
    offline after five). Returns the published revision."""
    import catalog
    settings = routing.load()[0]            # fresh: a summary change rewrites config.local.json
    data = catalog.build(settings)
    data.update(origin=ME, name=settings.get("device_name") or socket.gethostname(),
                platform=routing.machine_platform(), form=settings.get("device_form") or routing.machine_form())
    if data["rev"] == last.get("rev") and time.time() - last.get("at", 0) < 110:
        return
    if relay_client.enabled(routing.settings):
        relay_client.request([*SSH, HOST], "catalog", data, timeout=30)
    else:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        tmp, target = quote(f"catalogs/.{ME}.tmp"), quote(f"catalogs/{ME}.json")
        subprocess.run([*SSH, HOST, f"umask 077; cd {quote(routing.directory)} && mkdir -p catalogs && "
                        f"cat > {tmp} && mv {tmp} {target} && touch catalogs"],
                       input=body, capture_output=True, timeout=30, check=True, **_win_run_opts())
    last.update(rev=data["rev"], at=time.time())


def catalog_loop():
    last = {}
    while True:
        try:
            publish_catalog(last)
        except Exception as e:
            log(f"catalog: {e!r}")
        time.sleep(CATALOG_EVERY_S)


RECONNECT_FIRST_S = 0.25
RECONNECT_MAX_S = 60.0
RECONNECT_STEADY_S = 60    # a connection that lasted this long resets the backoff


def reconnect_delay(backoff, lived_s):
    """(sleep now, next backoff). The first retry after a long-lived connection comes in 250 ms;
    quick failures double up to a minute. Jitter of up to +25 % spreads reconnecting machines."""
    if lived_s > RECONNECT_STEADY_S:
        backoff = RECONNECT_FIRST_S
    delay = backoff * random.uniform(1.0, 1.25)
    return delay, min(backoff * 2, RECONNECT_MAX_S)


def inbox_loop():
    done, backoff = deque(maxlen=500), RECONNECT_FIRST_S
    while True:
        started = time.time()
        try:
            log(f"inbox: connection ended rc={inbox_once(done)}")
        except Exception as e:
            log(f"inbox error {type(e).__name__}")
        delay, backoff = reconnect_delay(backoff, time.time() - started)
        time.sleep(delay)


def single_instance(path=None):
    """An open, exclusively locked file while this is the only relay, else None. A restart that
    killed only the console host could otherwise leave two relays speaking every line."""
    f = open(path or os.path.join(routing.ROOT, "relay.lock"), "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def main():
    os.umask(0o077)
    lock = single_instance()
    if lock is None:
        log("another relay is already running; exiting")
        return
    counts, state = {}, {}       # running totals survive reconnects
    if not routing.error and routing.hub_speaker(routing.settings):
        while True:
            try:
                relay_local(counts, state)
            except (OSError, ValueError) as exc:
                log(f"local relay: {exc!r}")
            time.sleep(5)
    if not HOST or routing.settings.get("local_speaker") is False:
        log("no usable hub configured; exiting" + (f" ({routing.error})" if routing.error else ""))
        return
    inbox_relay.start_remote(SSH, HOST, routing.directory, ME)
    threading.Thread(target=inbox_loop, name="inbox", daemon=True).start()
    threading.Thread(target=catalog_loop, name="catalog", daemon=True).start()
    try:
        import t3_adapter
        t3_adapter.watch(routing.settings, talkback.speak_reply, log)
    except Exception as e:     # speech for hooked agents must not depend on the watcher
        log(f"t3watch: not started: {e!r}")
    backoff = RECONNECT_FIRST_S
    while True:
        started = time.time()
        try:
            rc = relay_once(counts, state)
            log(f"connection ended rc={rc}")
        except Exception as e:  # never die; systemd would restart us anyway
            log(f"relay error {e!r}")
        delay, backoff = reconnect_delay(backoff, time.time() - started)
        time.sleep(delay)


if __name__ == "__main__":
    main()
