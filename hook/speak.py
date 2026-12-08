#!/usr/bin/env python3
"""Claude Code -> voice hook. Stdlib only; runs on Windows, macOS, Linux and WSL.

Wired to three events (settings.json):
  MessageDisplay  each batch of displayed assistant lines -> spoken as it lands
  Stop            fallback only: speaks last_assistant_message if nothing was
                  spoken for this session in the last STOP_FALLBACK_S seconds
Final-only mode (the default): models narrate every step between tool calls,
so MessageDisplay stays silent and Stop speaks only the turn's final answer.
HEARWIRE_MODE=stream restores speaking each displayed line as it lands.
  Notification    permission_prompt|idle_prompt -> priority line

It never synthesizes. It writes one small JSON job into the Windows-side spool
(VOICE_DIR/spool) and exits in a few ms; speaker.py on Windows does the rest.
If the speaker's heartbeat is stale it is respawned (rate-limited).

Per-message budget: the first BUDGET chars of each assistant message are spoken
verbatim as they stream. If the message runs longer, the remainder is handed at
`final` to a detached summarizer (`claude -p` on Haiku, recursion-guarded) and
the 1-3 sentence summary is spoken as the tail -- the old opener-overlap trick,
now with the opener streamed instead of scraped from the transcript.

Kill switch: touch ~/.hearwire/tts-off (delete to re-enable).
"""
import json
import os
import re
import subprocess
import sys
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import routing

sys.path.insert(0, str(routing.ROOT))
import inbox_hook
import permission_speech
import policy_job
import summary_backend
import ssh_spool
import hook_storage
import quiet
from t3_text import clean as t3_display_text, event_text as t3_event_text
from hook import db_budget


# language and speakability cost ~10-15 ms to import and the hub-mode foreground hook never
# calls them (it only writes the event file and detaches), so they load on first use.
def detect_language(*args, **kwargs):
    from language import detect_language as impl
    return impl(*args, **kwargs)


def normalize_language(*args, **kwargs):
    from language import normalize_language as impl
    return impl(*args, **kwargs)


def language_budget(*args, **kwargs):
    from language import language_budget as impl
    return impl(*args, **kwargs)


def detection_text(*args, **kwargs):
    from speakability import detection_text as impl
    return impl(*args, **kwargs)


def sentences(*args, **kwargs):
    from speakability import sentences as impl
    return impl(*args, **kwargs)


# The voice dir is wherever this file's repo lives (hook/ is one level down). It must be
# on the Windows filesystem (/mnt/c/...) because speaker.py runs there.
VOICE_DIR = os.environ.get("HEARWIRE_DIR") or os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))
SPOOL = os.path.join(VOICE_DIR, "spool")
HEARTBEAT = os.path.join(VOICE_DIR, "heartbeat")
STATE = os.path.expanduser("~/.hearwire/tts-state")
LOG = os.path.join(VOICE_DIR, "hearwire-hook.log")
OFF = os.path.expanduser("~/.hearwire/tts-off")
MUTE_DIR = os.path.expanduser("~/.hearwire/tts-mute")   # one empty file per muted session id
MUTE_RE = re.compile(r"^\s*voice\s+(off|on)\s*[.!]?\s*$", re.I)
NAMES_DIR = os.path.expanduser("~/.hearwire/tts-names")  # one file per thread: its spoken nickname
# Matched against _command_line(): one stripped line of at most CMD_MAX chars with its final
# period removed. The earlier pattern ran straight on the prompt with overlapping \s quantifiers:
# "voice name" + 600 blanks + a second line took 16 s inside this blocking hook.
NAME_RE = re.compile(r"voice\s+name(?:\s+(.*))?$", re.I)
CMD_MAX = 80
NAME_CLEAR = {"", "off", "clear", "auto"}
NAME_MAX = 40
GUARD_ENV = "HEARWIRE_SUMMARIZER"

BUDGET = 480              # verbatim chars per assistant message
SUMMARY_MIN = 350         # remainder shorter than this is just spoken, not summarized (a 2-sentence
                          # summary is ~250-400 chars itself; see the longer-than-source guard in summarize)
# Default summary model: in a small timing check on long answers it was the fastest and kept the
# listener's decision most reliably.
SUMMARY_MODEL = os.environ.get("HEARWIRE_SUMMARY_MODEL", "claude-sonnet-5-5")
SUMMARY_TIMEOUT_S = 20
STOP_FALLBACK_S = 20      # Stop speaks last_assistant_message only if THIS session was silent this long
SUMMARY_MAX_IN = 20_000   # chars of remainder handed to the summarizer (it speaks three sentences)
_SID_RE = re.compile(r"[A-Za-z0-9-]{1,64}")
SPAWN_COOLDOWN_S = 30
HEARTBEAT_STALE_S = 6

SPEAK_MODE = os.environ.get("HEARWIRE_MODE", "final")   # "final" | "stream"
# Hub ownership is checked on each submitted event. Relayed events stay local.
FORWARD_HOST = routing.host
DEFER_ENV = "HEARWIRE_DEFERRED"   # set in the detached child that does the hub round trip
FORWARD_ME = routing.device if FORWARD_HOST else routing.local_identity(routing.settings, routing.device)[0]


NOTIFY = {"permission": "Claude needs permission.", "idle": "Claude is waiting for input."}
FENCE_RE = re.compile(r"^\s*(```|~~~)")


LOG_MAX = 1_000_000       # hearwire-hook.log is trimmed to its newest LOG_KEEP bytes once it passes this
LOG_KEEP = 500_000

# Events the hub did not deliver, one JSON line each (never any text), for the tray, doctor and apps.
UNDELIVERED = "undelivered.jsonl"
UNDELIVERED_MAX, UNDELIVERED_KEEP = 400, 200
NOTICE_EVERY_S = 600      # a fallback notice is spoken at most this often per reason
NOTICES = {
    "relay-outdated": "Your selected speaker can't receive replies right now, so I'm playing this here.",
    "hub-consumer-down": "The hub isn't taking replies right now, so I'm playing this here.",
    "hub-incompatible": "The hub isn't taking replies right now, so I'm playing this here.",
    "hub-unreachable": "I can't reach the hub, so I'm playing this here.",
}
OUTCOME_ENV = "HEARWIRE_REPORT_OUTCOME"   # set by talkback: print one "hearwire-outcome ..." line
_OUTCOME = None           # delivered:<device> | silent:<reason>; None means local jobs decide
_LOCAL_JOBS = 0
_REPORT = False           # True once this process handles an event (never for helper children)


def private_dir(path):
    """Create a directory only its owner can enter: jobs, state and logs carry reply text.
    (Parents it has to create follow the umask, which every entry point sets to 077.)"""
    if os.name == "nt" and routing.hub_speaker(routing.settings):
        from pathlib import Path
        from hub_store import make_directory

        make_directory(Path(path), parents=True)
    else:
        os.makedirs(path, mode=0o700, exist_ok=True)


def detach(argv, *, stdin=subprocess.DEVNULL, breakaway=False, **env):
    """Start a helper that outlives this hook and never shares its console or its pipes."""
    kw = (dict(creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)
          if sys.platform == "win32" else dict(start_new_session=True))
    if breakaway and sys.platform == "win32":
        kw["creationflags"] |= subprocess.CREATE_BREAKAWAY_FROM_JOB
    return subprocess.Popen(argv, env=dict(os.environ, **env), stdin=stdin,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)


def read_event(argv=None, stdin=None):
    """The hook payload: JSON on stdin, or the file a deferred hook left for its child.

    Read as bytes: agents write UTF-8, while a Windows pipe decodes as the ANSI code page, which
    turned every curly quote and dash into mojibake."""
    argv = sys.argv if argv is None else argv
    if len(argv) > 2 and argv[1] == "--event":
        with open(argv[2], "rb") as f:
            raw = f.read()
        try:
            os.remove(argv[2])
        except OSError:
            pass
        _child_maintenance()
    else:
        stdin = stdin or sys.stdin
        raw = getattr(stdin, "buffer", stdin).read()
    return json.loads(raw)


_MAINTAINED = False   # this process already pruned (a deferred child); on_stop need not repeat it


def _child_maintenance():
    """State pruning and notice sweeps, moved off the agent-blocking hook into the detached child
    that reads the deferred event file (speak.py, codex.py, hearwire.py and terminal_wrapper.py
    children all read it here). Best effort: never stops the event."""
    global _MAINTAINED
    _MAINTAINED = True
    try:
        _prune_marks()
    except Exception as e:
        log(f"prune: {e!r}")


def defer(d, script):
    """With a hub configured, every event starts with an SSH round trip: a fraction of a second
    when the hub answers, several seconds when it does not. Hand the event to a detached child so
    the agent never waits for it. True if the child took the event."""
    local_shaper = (
        not FORWARD_HOST
        and routing.settings.get("voice_shaper") == "adaptive"
        and d.get("hook_event_name") == "Stop"
        and os.environ.get(OUTCOME_ENV) != "1"
    )
    if (not FORWARD_HOST and not local_shaper) or os.environ.get("HEARWIRE_FROM_RELAY") or os.environ.get(DEFER_ENV):
        return False
    permission = (_permission(d, d.get("hook_event_name"))
                  and routing.settings.get("phone_approvals") is not True)
    path = None
    try:
        private_dir(STATE)
        # _prune_marks and the notice sweeps run in the detached child (see _child_maintenance): the agent
        # waits only for this event file and one fork.
        path = os.path.join(STATE, f"evt-{hook_storage.queue_name(time.time_ns())}.json")
        with hook_storage.atomic_writer(path) as f:
            json.dump(d, f)
        if permission:
            detach([sys.executable, os.path.abspath(script), "--event", path], breakaway=True, **{DEFER_ENV: "1"})
        else:
            detach([sys.executable, os.path.abspath(script), "--event", path], **{DEFER_ENV: "1"})
        return True
    except Exception as e:
        if path:
            try:
                os.remove(path)
            except OSError:
                pass
        log(f"defer: {e!r}; {'routing permission now' if permission else 'dropped event'}")
        return not permission


def log(msg):
    try:
        private_dir(os.path.dirname(LOG))
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(time.strftime("%m-%d %H:%M:%S ") + msg + "\n")
            big = f.tell() > LOG_MAX
        if big:
            _trim_log()
    except Exception:
        pass


def _trim_log():
    """Keep the newest ~LOG_KEEP bytes, starting at a whole line. A line another hook appends
    during the swap may be lost; that is fine for a log."""
    with open(LOG, "rb") as f:
        f.seek(-LOG_KEEP, os.SEEK_END)
        tail = f.read()
    with hook_storage.atomic_writer(LOG, "wb") as f:
        f.write(tail[tail.find(b"\n") + 1:])


def _key_file(key):
    """Thread ids carry ':' (thread:delegated-task:...), which no filename on /mnt/c may hold."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", key)[:200]


def _one_line(text, cap=120):
    return " ".join(str(text).split())[:cap]


def _t3_query(sql, arg):
    """One value from T3 Code's state DB, read-only. T3 is alpha and its layout may change, so any
    failure (no file, no table, locked, corrupt) is just None."""
    try:
        db = os.path.join(os.environ.get("T3CODE_HOME") or os.path.expanduser("~/.t3"),
                          "userdata", "statev2.sqlite")
        if not arg:
            return None
        uri = "file:" + db.replace("\\", "/").replace("%", "%25").replace("?", "%3f").replace("#", "%23")
        return db_budget.read_identity(uri + "?mode=ro", sql, arg)
    except Exception as exc:
        db_budget.note_error(exc)
        return None


def _t3_title(tid):
    title = _t3_query("SELECT title FROM orchestration_v2_projection_threads WHERE thread_id = ?", tid)
    return _one_line(t3_display_text(title, len(title))) if title else ""


def _t3_thread_for(session_id):
    """The T3 thread a provider session belongs to. T3 runs Codex as one shared app-server, so a
    Codex hook inside T3 has no T3CODE_THREAD_ID; T3 records the mapping as the provider thread's
    nativeThreadRef."""
    return _t3_query("SELECT thread_id FROM orchestration_v2_projection_provider_threads "
                     "WHERE json_extract(payload_json, '$.nativeThreadRef.nativeId') = ?", session_id)


def _nick_for(key):
    try:
        path = os.path.join(NAMES_DIR, _key_file(key))
        if not hook_storage.active_metadata(path):
            return ""
        with open(path, encoding="utf-8") as f:
            return _one_line(f.read(), NAME_MAX)
    except (OSError, ValueError):
        return ""


def _thread_key(d):
    """(key, is_t3): the thread this event belongs to. A relayed event names its own thread in
    _thread, because only the machine it ran on knows its T3 id."""
    t = d.get("_thread")
    if isinstance(t, str) and t:
        return t, not t.startswith("local:")
    t = os.environ.get("T3CODE_THREAD_ID")
    if t:
        sid = d.get("session_id")
        if isinstance(sid, str) and sid:
            quiet.remember_thread(sid, t)
        return t, True
    sid = d.get("session_id")
    if not (isinstance(sid, str) and sid):
        return None, False
    if d.get("hook_event_name") in ("Stop", "Notification", "MessageDisplay", "PermissionRequest"):
        known = quiet.remembered_thread(sid)
        if known and quiet.listen_mode(known) == "off":
            return known, True
    t = _t3_thread_for(sid)
    if t:
        quiet.remember_thread(sid, t)
    elif db_budget.blocked() or d.get("hook_event_name") == "PermissionRequest":
        t = quiet.remembered_thread(sid)
    return (t, True) if t else (sid, False)


def _workspace_label(cwd, nick):
    """Use the workspace name as a last-resort display label, never as a thread ID."""
    if not isinstance(cwd, str):
        return ""
    leaf = re.split(r"[\\/]", cwd.rstrip("/\\"))[-1]
    scratch = os.path.join(os.environ.get("T3CODE_HOME") or os.path.expanduser("~/.t3"), "scratch")
    parent = os.path.dirname(os.path.normpath(cwd))
    if os.name == "nt":
        parent = parent.removeprefix("\\\\?\\")
    if os.path.normcase(parent) == os.path.normcase(os.path.normpath(scratch)):
        slug = re.fullmatch(r"\d{4}-\d{2}-\d{2}-([a-z0-9]+(?:-[a-z0-9]+)*)-[0-9a-f]{8}", leaf)
        if slug:
            return nick or _one_line(slug[1].replace("-", " ").capitalize())
    return _one_line(leaf)


def ident(d, source="claude"):
    """Who is speaking: job fields the speaker uses to announce a thread. Payload fields stamped
    by the machine the thread runs on win over local lookups."""
    key, is_t3 = _thread_key(d)
    who = {"source": source}
    playback_id = d.get("_reply_line") or d.get("_playback_id")
    if playback_id:
        who["playback_id"] = playback_id
    if os.environ.get("HEARWIRE_FROM_RELAY"):
        who.update(policy_job.fields(d))
    if key:
        who["session"] = key
    if "_nick" in d:
        who["nick"] = _one_line(d.get("_nick") or "", NAME_MAX)
    else:
        who["nick"] = _nick_for(key) if key else ""
    if "_title" in d:
        who["title"] = _one_line(d.get("_title") or "")
    else:
        title = _t3_title(key) if is_t3 else ""
        who["title"] = title or _workspace_label(d.get("cwd"), who["nick"])
    who.update(title=t3_display_text(who["title"], 120), nick=t3_display_text(who["nick"], NAME_MAX))
    return who


def stamp(d):
    """The payload plus _thread/_title/_nick, for an event spoken on another machine."""
    who = ident(d)
    if "session" not in who:
        return d
    return dict(d, _thread=who["session"], _title=who["title"], _nick=who["nick"])


def _command_line(d):
    """The prompt if it could be a typed voice command (one short line), else "". Long or
    multi-line prompts are never handed to a command regex: this hook blocks the prompt."""
    p = (d.get("prompt") or "")
    if not isinstance(p, str) or len(p) > 4 * CMD_MAX:
        return ""
    p = p.strip()
    return p if p and len(p) <= CMD_MAX and "\n" not in p and "\r" not in p else ""


def _mark_path(session):
    """Per-session "spoke recently" marker: one session's speech must not silence another's Stop."""
    sid = session if isinstance(session, str) and _SID_RE.fullmatch(session) else "none"
    return os.path.join(STATE, f"last-enqueue-{sid}")


def _reply_language(text):
    return detect_language(detection_text(text), routing.settings.get("language", "en"))


def enqueue(text, kind="speak", session=None, after=None, who=None, *, start_speaker=True, mark=True, **meta):
    """Write one job; return the number used in its file name (None if nothing was written).

    after=<a head's number>: a tail. The speaker takes the lowest name first, so a tail named
    head+1 is spoken right after its own head even when another thread's message was enqueued
    in between (summaries arrive seconds later). job["ts"] stays the real time for the stale rule.
    mark=False leaves the session's "spoke recently" marker alone (a notice is not the reply)."""
    global _LOCAL_JOBS
    if not text or not text.strip():
        return None
    phone_line = os.environ.get("HEARWIRE_PHONE_LINE")
    if phone_line:
        meta["line_id"] = phone_line
    if not phone_line and not routing.host and not routing.settings.get("hub_serve") and os.path.isfile(
            os.path.expanduser(os.path.join("~", routing.directory, "muted"))):
        return _outcome("silent:muted")
    if not phone_line and routing.settings.get("local_speaker") is False:
        # a source-only machine (installed with --no-speaker): nothing here would ever play it
        log(f"enqueue: no local speaker and the hub did not take it; dropped {len(text)} chars")
        _outcome("silent:no-local-speaker")
        return None
    private_dir(SPOOL)
    priority = (who or {}).get("_policy_priority", meta.get("_policy_priority"))
    prio = 0 if kind == "notify" or priority in ("question", "permission") else 1
    if "_progress_key" in meta:
        prio = 2   # foreground replies and question/permission notices have the floor first
    if after is None:
        n = time.time_ns()
    else:
        n = int(after) + 1
        taken = {x.split("-")[1] for x in os.listdir(SPOOL) if x.startswith(f"{prio}-") and x.count("-") >= 2}
        while str(n) in taken:
            n += 1
    name = f"{prio}-{hook_storage.queue_name(n)}.json"
    job = {"kind": kind, "text": text, "ts": time.time(), **meta, **(who or {})}
    job["language"] = normalize_language(job["language"]) if job.get("language") else _reply_language(text)
    job.pop("hub_voices", None)
    hub_voices = _hub_voices()
    if hub_voices is not None:
        job["hub_voices"] = hub_voices
    with hook_storage.atomic_writer(os.path.join(SPOOL, name)) as f:
        json.dump(job, f)
    _LOCAL_JOBS += 1
    if _JOB_SINK is not None:
        _JOB_SINK.append(n)
    if mark and "_progress_key" not in meta:
        _touch(_mark_path(session))
    if not phone_line and start_speaker:
        _ensure_speaker()
    return n


# The hub's voice picker choice for the event this process speaks as the hub's direct owner.
# Set only from the hub's own answer to this process's forward; never from the event or the environment.
_DIRECT_HUB_VOICES = None


def _hub_voices():
    """The hub's voice picker choice for this hook's speech, if any.

    A relayed hook gets it from remote_relay, from the hub's own line; children such as the
    summarizer inherit it. A hook that speaks as the hub's direct owner gets it from the hub's
    answer to its forward. Anything else speaks with local preferences."""
    if os.environ.get("HEARWIRE_FROM_RELAY"):
        raw = os.environ.get("HEARWIRE_HUB_VOICES")
        if not raw:
            return None
        from voices import shared_preferences
        return shared_preferences(raw)
    return _DIRECT_HUB_VOICES


def _set_direct_hub_voices(value):
    """Keep the hub's choice for this process's direct speech. Invalid or missing clears it."""
    global _DIRECT_HUB_VOICES
    _DIRECT_HUB_VOICES = None
    if value is not None:
        from voices import shared_preferences
        _DIRECT_HUB_VOICES = shared_preferences(value)


def _legacy_hub_voices(reply):
    """The one voice line the legacy forwarder printed for the direct owner, or None."""
    from voices import HUB_VOICES_LINE

    prefix = HUB_VOICES_LINE + " "
    found = [line[len(prefix):] for line in (getattr(reply, "stderr", "") or "").splitlines()
             if line.startswith(prefix)]
    return found[0] if len(found) == 1 else None


def _touch(path):
    try:
        private_dir(os.path.dirname(path))
        with open(path, "w") as f:
            f.write(str(time.time()))
    except Exception:
        pass


def _age(path):
    try:
        return time.time() - os.path.getmtime(path)
    except OSError:
        return 1e9


def _claim_spawn():
    """Win the right to spawn, atomically. Only one caller gets True.

    The old mtime marker was read-then-write: two hook events in the same second
    (MessageDisplay and Stop both fire on a turn) could both see it stale and both
    spawn. O_EXCL makes the create itself the arbiter, so the loser never spawns.
    A lock older than the cooldown is stale and up for grabs: it is renamed to a
    private tombstone first (an atomic step only one caller can win), so a slow
    caller can never unlink a lock that a faster one has just re-created.
    """
    lock = os.path.join(STATE, "spawn.lock")
    try:
        private_dir(STATE)
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            if _age(lock) < SPAWN_COOLDOWN_S:
                return False
            tomb = f"{lock}.{os.getpid()}.{time.monotonic_ns()}.stale"
            try:
                os.replace(lock, tomb)
            except OSError:
                return False                   # another caller took the stale lock first
            try:
                if _age(tomb) < SPAWN_COOLDOWN_S:
                    # Lost a race: we moved a lock someone just re-created. Put it back
                    # (only if the slot is still free) and let its owner spawn.
                    try:
                        os.link(tomb, lock)
                    except OSError:
                        pass
                    return False
            finally:
                try:
                    os.unlink(tomb)
                except OSError:
                    pass
            try:
                fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                return False
        try:
            os.write(fd, str(time.time()).encode())
        finally:
            os.close(fd)
        return True
    except Exception:
        return False


def _ensure_speaker():
    """Respawn speaker.py on Windows if its heartbeat is stale. Rate-limited, and never inline:
    MessageDisplay holds the displayed batch until this hook returns, so the wslpath + powershell
    work runs in a detached child and the hook only pays for one fork."""
    if _age(HEARTBEAT) < HEARTBEAT_STALE_S:
        return
    if not _claim_spawn():
        return
    try:
        detach([sys.executable, os.path.abspath(__file__), "--spawn-speaker"], **{GUARD_ENV: "1"})
    except Exception as e:
        log(f"speaker: spawn failed {e!r}")


def _spawn_speaker():
    import pathlib
    root = pathlib.Path(VOICE_DIR)
    windows = root / ".venv" / "Scripts" / "python.exe"
    if sys.platform == "win32":
        subprocess.Popen([str(windows), str(root / "speaker.py"), "run"],
                         creationflags=subprocess.CREATE_NO_WINDOW)
    elif windows.exists():
        script = subprocess.check_output(["wslpath", "-w", str(root / "speaker.py")], text=True).strip()
        subprocess.Popen([str(windows), script, "start"], start_new_session=True)
    else:
        subprocess.Popen([str(root / ".venv/bin/python"), str(root / "speaker.py"), "run"],
                         start_new_session=True)


# ------------------------------------------------------------ MessageDisplay

def _state_path(message_id, prefix="msg"):
    """Ids come from the agent, or from the hub queue through the relay: never let one name a
    path outside the state directory ("../../.claude/settings" would otherwise be removed)."""
    return os.path.join(STATE, f"{prefix}-{_key_file(str(message_id))}.json")


def _load(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"spoken": 0, "rest": "", "in_fence": False, "head": "", "head_n": None}


def _save(path, st):
    private_dir(STATE)
    with hook_storage.atomic_writer(path) as f:
        json.dump(st, f)


def _strip_fences(delta, in_fence):
    """Drop fenced code blocks (they may span batches); return (prose, in_fence)."""
    keep = []
    for line in delta.splitlines(keepends=True):
        if FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if not in_fence:
            keep.append(line)
    return "".join(keep), in_fence


_SENT_END_RE = re.compile(r"[.!?][\"')\]]?(?=\s)|[。！？]+[」』”’）】]*")


def _split_at_budget(prose, room, lang="en"):
    """Speak up to `room` chars, cut at the last sentence end before the limit
    (allowing a modest overrun to finish a sentence). Rest goes to the summary."""
    window = room + language_budget(80, lang)
    minimum = language_budget(40, lang)
    if len(prose) <= window:
        return prose, ""
    cut = None
    for m in _SENT_END_RE.finditer(prose):
        if m.end() <= window:
            cut = m.end()
        else:
            break
    if cut is None or cut < minimum:
        cut = room
        sp = prose.rfind(" ", 0, room)
        for boundary in re.finditer("[、，；：]", prose[:room]):
            sp = max(sp, boundary.end())
        if sp > minimum:
            cut = sp
    return prose[:cut], prose[cut:]


def _event_source(d):
    return d.get("_source") or ("unknown" if os.environ.get("HEARWIRE_FROM_RELAY") else "claude")


def mark_wrapped_provider(event):
    session = os.getenv("HEARWIRE_WRAPPED_SESSION")
    text = event.get("last_assistant_message")
    final = event.get("hook_event_name") == "Stop" and isinstance(text, str) and bool(text.strip())
    if session and (event.get("hook_event_name") == "SessionStart" or final):
        from terminal_wrapper import mark_native_output
        mark_native_output(session, final=final)


def on_message_display(d):
    mid = str(d.get("message_id") or "unknown")
    src = _event_source(d)
    path = _state_path(mid)
    st = _load(path)
    # An old or mixed-provider stream cannot claim single-provider cloud consent.
    if "source" not in st:
        st["source"] = "unknown" if st["head"] or st["rest"] else src
    if st["source"] != src:
        st["source"] = "unknown"
    prose, st["in_fence"] = _strip_fences(d.get("delta") or "", st["in_fence"])
    if prose.strip():
        # The first display delta can be just an identifier. Let later opener
        # batches supply language evidence before carrying the tag to the tail.
        lang = st.get("language")
        if not lang or st["spoken"] < language_budget(BUDGET, lang):
            lang = _reply_language(st["head"] + " " + prose)
            st["language"] = lang
        room = language_budget(BUDGET, lang) - st["spoken"]
        if room > 0:
            head, tail = _split_at_budget(prose, room, lang)
            n = enqueue(head, session=d.get("session_id"), who=ident(d, src), message_id=mid,
                        index=d.get("index"), part="head", language=lang)
            st["head_n"] = n or st.get("head_n")       # the tail follows the LAST head batch
            st["spoken"] += len(head)
            st["head"] = (st["head"] + head)[-600:]
            st["rest"] += tail
        else:
            st["rest"] += prose
    if d.get("final"):
        rest = st["rest"].strip()
        try:
            os.remove(path)
        except OSError:
            pass
        if rest:
            lang = st.get("language") or _reply_language(st["head"] + rest)
            if len(rest) < language_budget(SUMMARY_MIN, lang):
                enqueue(rest, session=d.get("session_id"), after=st.get("head_n"), who=ident(d, src),
                        message_id=mid, index="tail", part="tail", language=lang)
            else:
                _spawn_summarizer(mid, st["head"], rest, d.get("session_id"), st.get("head_n"), ident(d, st["source"]), lang)
        return
    _save(path, st)


def _spawn_summarizer(mid, head, rest, session=None, head_n=None, who=None, lang=None):
    if not summary_backend.permitted(routing.settings, (who or {}).get("source")):
        return
    private_dir(STATE)
    payload = os.environ.get("HEARWIRE_PHONE_SUMMARY") or _state_path(mid, "sum")
    with hook_storage.atomic_writer(payload) as f:
        json.dump({"head": head, "rest": rest[:SUMMARY_MAX_IN], "message_id": mid, "session": session,
                   "head_n": head_n, "who": who, "language": lang or _reply_language(head + " " + rest),
                   **({"hub_voices": _DIRECT_HUB_VOICES} if _DIRECT_HUB_VOICES is not None else {})}, f)
    if os.environ.get("HEARWIRE_PHONE_SUMMARY"):
        return  # The phone renderer runs this payload after publishing the head.
    detach([sys.executable, os.path.abspath(__file__), "--summarize", payload], **{GUARD_ENV: "1"})
    log(f"summarizer: spawned for {mid[:8]} rest={len(rest)} chars")


def _extract_fallback(rest, lang="en"):
    out = []
    for para in re.split(r"\n\s*\n", rest):
        para = " ".join(para.split())
        if not para:
            continue
        first = sentences(para)[0]
        out.append(first if _SENT_END_RE.search(first + " ") else first[:language_budget(160, lang)])
        if len(" ".join(out)) > language_budget(400, lang):
            break
    return " ".join(out)


def summarize(payload):
    with open(payload, encoding="utf-8") as f:
        p = json.load(f)
    try:
        os.remove(payload)
    except OSError:
        pass
    lang = normalize_language(p["language"]) if p.get("language") else _reply_language(p["head"] + " " + p["rest"])
    _set_direct_hub_voices(p.get("hub_voices"))   # written by the direct owner's hook, not by the agent
    language_name = {"en": "English", "es": "Spanish", "zh": "Mandarin Chinese", "ja": "Japanese"}[lang]
    prompt = (f"Speak in {language_name}, the language of the reply. "
              "You are voicing the rest of a message that a listener has ALREADY heard the "
              "beginning of. Summarize ONLY the remainder in one or two short spoken sentences, "
              "at most 45 words in total. Lead with the outcome or the ask. Do not repeat the "
              "beginning. No markdown, no lists, no code.\n\n"
              f"BEGINNING (already heard):\n{p['head']}\n\nREMAINDER (summarize this):\n{p['rest']}")
    t0 = time.time()
    mode = routing.settings.get("summary", "off")
    source = (p.get("who") or {}).get("source")
    if not summary_backend.permitted(routing.settings, source):
        return
    text = request_summary(prompt, mode, routing.settings, source=source)
    if not text:
        text = _extract_fallback(p["rest"], lang)
    if len(text) >= 0.8 * len(p["rest"]):
        # a "summary" as long as its source is just a slower, paraphrased remainder: speak the original
        log(f"summarizer: {len(text)} chars for {len(p['rest'])} of remainder, speaking the remainder")
        text, _ = _split_at_budget(p["rest"], language_budget(620, lang), lang)
    enqueue(text[:language_budget(700, lang)], session=p.get("session"), after=p.get("head_n"),
            who=p.get("who"), message_id=p["message_id"], index="summary", part="tail", language=lang)
    # the prefix up to the id is parsed by a log reader; new fields go after it
    model = routing.settings.get("summary_model") if mode == "local" else SUMMARY_MODEL
    log(f"summarizer: spoke {len(text)} chars for {p['message_id'][:8]} in {time.time() - t0:.1f}s "
        f"model={model}")


def request_summary(prompt, mode, settings, *, source=None):
    """Use the existing summary backend, returning empty text if it is unavailable."""
    return summary_backend.summarize(prompt, mode, settings, model=SUMMARY_MODEL, timeout=SUMMARY_TIMEOUT_S, log=log,
                                     source=source)


# ------------------------------------------------------------ Stop / Notification

def _prune_marks():
    """Per-session markers are tiny but one per session; drop any a day old. Same for message
    state and summarizer payloads a crash or a missing `final` left behind."""
    hook_storage.maintain_metadata(STATE, (MUTE_DIR, NAMES_DIR, quiet.LISTEN_DIR))
    hook_storage.sweep_approval_notices()
    quiet.maintain_digest(STATE)
    try:
        for f in os.listdir(STATE):
            stale_kind = f.startswith("last-enqueue") or (f.startswith(("msg-", "sum-", "evt-")) and f.endswith(".json"))
            if stale_kind and _age(os.path.join(STATE, f)) > 86400:
                os.remove(os.path.join(STATE, f))
    except OSError:
        pass


def _receipt_fields(d, who):
    if os.environ.get("HEARWIRE_PHONE_LINE") or not (FORWARD_HOST or routing.settings.get("hub_serve")):
        return {}
    if os.environ.get("HEARWIRE_FROM_RELAY"):
        origin = d.get("_origin")
        if not d.get("_thread"):
            return {}
    else:
        origin = FORWARD_ME
    if not origin or not d.get("session_id") or not who.get("session"):
        return {}
    line = d.get("_reply_line")
    if not isinstance(line, str) or not re.fullmatch(r"[a-f0-9]{32}", line):
        return {}
    return dict(reply_line=line, reply_origin=origin)


def shape_event_if_enabled(d, source="claude"):
    """Shape a final reply once on the origin (inside the detached child) before forwarding."""
    if routing.settings.get("voice_shaper") != "adaptive":
        return True
    if os.environ.get("HEARWIRE_FROM_RELAY") or "_spoken_script" in d or d.get("hook_event_name") != "Stop":
        return True
    raw = (d.get("last_assistant_message") or "").strip()
    if not raw:
        return False
    import spoken_script

    if _speak_first_here() and spoken_script.speak_first_plan(
            raw, settings=routing.settings, source=source, lang=d.get("language")) is not None:
        return True   # spoken on this machine: _speak_final speaks the lead now and shapes the rest behind it
    title = ident(d, source).get("title") or ""
    shaped = spoken_script.shape_reply(
        raw, settings=routing.settings, source=source, title=title, lang=d.get("language"), log=log
    )
    if not shaped:
        return False
    d["_spoken_script"] = shaped
    return True


def _speak_first_here():
    """speak_first_shape_behind is on and this machine is the one that will enqueue the reply. With a
    hub (remote, or served here) the origin still shapes the whole reply once before forwarding,
    because the receiving device may have no shaper and the hub wire carries one script per reply."""
    import spoken_script

    return (spoken_script.speak_first_enabled(routing.settings)
            and (bool(os.environ.get("HEARWIRE_FROM_RELAY"))
                 or not (FORWARD_HOST or routing.settings.get("hub_serve"))))


def _speak_first_final(d, text, source):
    """Speak a deterministic lead sentence at once, then shape only the rest behind it as a tail
    (enqueue(after=head_n) keeps it right after its head). False when the reply has no lead to split
    off or no model may shape it; the caller then shapes the whole reply as before."""
    import spoken_script

    plan = spoken_script.speak_first_plan(text, settings=routing.settings, source=source, lang=d.get("language"))
    if plan is None:
        return False
    sid = d.get("session_id")
    who = ident(d, source)
    receipt = _receipt_fields(d, who)
    mid = "final-" + (receipt.get("reply_line") or uuid.uuid4().hex)
    if receipt or who.get("_policy_line"):
        receipt["reply_stage"] = "head"
    t0 = time.monotonic()
    head_n = enqueue(plan.lead, session=sid, who=who, message_id=mid, index="final", part="head",
                     language=plan.lang, **receipt)
    if receipt and head_n is not None:
        who = {**who, **receipt, "reply_stage": "tail"}
    tail = spoken_script.shape_remainder(plan, settings=routing.settings, source=source,
                                         title=who.get("title") or "", log=log)
    enqueue(tail, session=sid, after=head_n, who=who, message_id=mid, index="tail", part="tail", language=plan.lang)
    log(f"stop: spoke lead first ({len(plan.lead)} chars), tail {len(tail)} chars after "
        f"{time.monotonic() - t0:.2f}s, from {len(text)} chars")
    return True


def _speak_final(d, source="claude"):
    """Final-only mode turn end: adaptive whole-reply spoken script when enabled, else legacy budget + tail."""
    text = (d.get("last_assistant_message") or "").strip()
    if "_spoken_script" in d or routing.settings.get("voice_shaper") == "adaptive":
        if "_spoken_script" not in d and _speak_first_here() and _speak_first_final(d, text, source):
            return
        if "_spoken_script" in d:
            shaped = (d.get("_spoken_script") or "").strip()
        else:
            import spoken_script

            title = ident(d, source).get("title") or ""
            shaped = spoken_script.shape_reply(
                text, settings=routing.settings, source=source, title=title, lang=d.get("language"), log=log
            )
        if not shaped:
            return _outcome("silent:empty")
        sid = d.get("session_id")
        lang = normalize_language(d["language"]) if d.get("language") else _reply_language(shaped)
        who = ident(d, source)
        receipt = _receipt_fields(d, who)
        mid = "final-" + (receipt.get("reply_line") or uuid.uuid4().hex)
        if receipt or who.get("_policy_line"):
            receipt["reply_stage"] = "final"
        enqueue(shaped, session=sid, who=who, message_id=mid, index="final", part="head", language=lang, **receipt)
        log(f"stop: spoke adaptive final message ({len(shaped)} chars from {len(text)} chars)")
        return
    prose, _ = _strip_fences(text, False)
    if not prose.strip():
        return _outcome("silent:empty")
    sid = d.get("session_id")
    lang = _reply_language(prose)
    head, rest = _split_at_budget(prose, language_budget(BUDGET, lang), lang)
    rest = rest.strip()
    who = ident(d, source)
    receipt = _receipt_fields(d, who)
    mid = "final-" + (receipt.get("reply_line") or uuid.uuid4().hex)
    has_tail = bool(rest) and (len(rest) < language_budget(SUMMARY_MIN, lang)
                              or summary_backend.permitted(routing.settings, source))
    if receipt or who.get("_policy_line"):
        receipt["reply_stage"] = "head" if has_tail else "final"
    head_n = enqueue(head, session=sid, who=who, message_id=mid, index="final", part="head", language=lang, **receipt)
    if receipt and has_tail and head_n is not None:
        who = {**who, **receipt, "reply_stage": "tail"}
    if rest:
        if len(rest) < language_budget(SUMMARY_MIN, lang):
            enqueue(rest, session=sid, after=head_n, who=who, message_id=mid, index="tail", part="tail", language=lang)
        else:
            _spawn_summarizer(mid, head[-600:], rest, sid, head_n, who, lang)
    log(f"stop: spoke final message ({len(prose)} chars)")


def on_stop(d):
    if not _MAINTAINED:
        _prune_marks()
    if SPEAK_MODE == "final":
        return _speak_final(d, _event_source(d))
    if _age(_mark_path(d.get("session_id"))) < STOP_FALLBACK_S:
        return
    text = (d.get("last_assistant_message") or "").strip()
    if not text:
        return
    prose, _ = _strip_fences(text, False)
    who = ident(d)
    enqueue(prose[:BUDGET + 200], session=d.get("session_id"), who=who, index="stop-fallback", part="head",
            reply_stage="final", **_receipt_fields(d, who))
    log("stop: fallback spoke last_assistant_message")


def _permission(d, event):
    if event == "PermissionRequest":
        return True
    if event != "Notification":
        return False
    typ = (d.get("notification_type") or "").lower()
    msg = (d.get("notification_message") or d.get("message") or "").lower()
    return "permission" in typ or "permission" in msg or d.get("_policy_priority") == "permission"


def _relay_alert(d):
    priority = d.get("_policy_priority")
    if os.environ.get("HEARWIRE_FROM_RELAY") and priority in ("question", "permission"):
        return priority
    return None


def _structured_permission(d, event):
    return event == "PermissionRequest" or event == "Notification" and d.get("notification_type") in (
        "permission_prompt", "permission_request", "permission", permission_speech.NOTICE, *permission_speech.REMINDERS)


def on_notification(d):
    typ = (d.get("notification_type") or "").lower()
    msg = (d.get("notification_message") or d.get("message") or "").lower()
    priority = _relay_alert(d)
    if priority:
        return enqueue(d.get("notification_message") or d.get("message") or NOTIFY["permission"],
                       kind="notify", session=d.get("session_id"), who=ident(d), _policy_priority=priority)
    if typ == "question":
        return enqueue(d.get("notification_message") or d.get("message"),
                       kind="notify", session=d.get("session_id"), who=ident(d), _policy_priority="question")
    if _permission(d, "Notification"):
        kind = "permission"
    elif "idle" in typ or "waiting" in msg or "idle" in msg:
        kind = "idle"
    else:
        return
    priority = {"_policy_priority": "permission"} if _structured_permission(d, "Notification") else {}
    enqueue(NOTIFY[kind], kind="notify", session=d.get("session_id"), who=ident(d), **priority)


def _quiet(d, ev, source="claude"):
    """True when this event comes from a thread another agent started and nobody asked the owner
    for anything (see quiet.py). Decided on the machine the agent runs on, never on a relayed copy."""
    if os.environ.get("HEARWIRE_FROM_RELAY"):
        return False
    if _permission(d, ev):
        return False
    sid = d.get("session_id")
    known = d.get("_thread") or os.environ.get("T3CODE_THREAD_ID") or quiet.remembered_thread(sid)
    marker = known or sid
    if isinstance(marker, str) and quiet.listen_mode(marker) == "off":
        if ev == "Stop" and d.get("last_assistant_message"):
            quiet.record_quiet(marker, d.get("_title") or "")
        log(f"quiet: {source} thread {marker[:40]} reply suppressed")
        return True
    if d.get("_thread"):  # forwarded copies already had their automatic quiet check
        return False
    key, is_t3 = _thread_key(d)
    if not is_t3 or not quiet.silent(key, routing.settings.get("quiet_agent_threads", True) is not False):
        return False
    if ev == "Stop" and d.get("last_assistant_message"):
        quiet.record_quiet(key, _t3_title(key) or "")
    log(f"quiet: {source} thread {key[:40]} reply suppressed")
    return True


def _muted(sid):
    return (isinstance(sid, str) and bool(_SID_RE.fullmatch(sid))
            and hook_storage.active_metadata(os.path.join(MUTE_DIR, sid)))


def capture_tool_milestone(d, source):
    if (routing.settings.get("report_tool_milestones") is not True or d.get("agent_id")
            or d.get("parent_session_id") or os.path.exists(OFF) or _muted(d.get("session_id"))):
        return
    text = inbox_hook.tool_milestone(d, source)
    if text and not _quiet(d, d.get("hook_event_name"), source):
        inbox_hook.capture(d, source, STATE, _thread_key, milestone=text)


def on_name_command(d):
    """`voice name <text>` as a whole message sets this thread's spoken nickname; `voice name`
    alone (or off/clear/auto) removes it. True if the prompt was this command."""
    prompt = line = _command_line(d)
    if line.endswith("."):
        line = line[:-1].rstrip()
    m = NAME_RE.match(line)
    if not m:
        return False
    key, is_t3 = _thread_key(d)
    if not key or db_budget.blocked() or is_t3 and not quiet.owner_wrote_last(key, prompt=prompt):
        return False
    text = _one_line(re.sub(r"[\x00-\x1f\x7f]", " ", m.group(1) or ""), 10_000)
    if len(text) > NAME_MAX:
        return False     # a sentence that happens to start "voice name ..." is a real prompt
    path = os.path.join(NAMES_DIR, _key_file(key))
    if text.lower() in NAME_CLEAR:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        log(f"name: {key} cleared")
        print("[voice hook] This thread's spoken name is cleared; it is announced by its title again. "
              "Acknowledge in one short sentence; do nothing else.")
        return True
    private_dir(NAMES_DIR)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    hook_storage.prune_metadata(NAMES_DIR)
    log("name: updated")
    print(f'[voice hook] This thread\'s spoken name is now "{text}". '
          "Acknowledge in one short sentence; do nothing else.")
    return True


def on_user_prompt(d):
    """`voice off` / `voice on` as a whole message mutes or unmutes this one session. The prompt
    still reaches the model; stdout becomes context so it just acknowledges."""
    if on_name_command(d):
        return
    prompt = _command_line(d)
    m = MUTE_RE.match(prompt)
    sid = d.get("session_id")
    if not m or not (isinstance(sid, str) and _SID_RE.fullmatch(sid)):
        return
    key, is_t3 = _thread_key(d)
    if db_budget.blocked() or is_t3 and not quiet.owner_wrote_last(key, prompt=prompt):
        return
    path = os.path.join(MUTE_DIR, sid)
    if m.group(1).lower() == "off":
        private_dir(MUTE_DIR)
        _touch(path)
        hook_storage.prune_metadata(MUTE_DIR)
    else:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
    if is_t3:     # the owner's `voice on` makes a quiet thread speak
        quiet.set_listen(key, m.group(1).lower() == "on")
    log(f"mute: session {sid} voice {m.group(1).lower()}")
    print(f"[voice hook] Voice is now {m.group(1).lower()} for this thread only. "
          "Acknowledge in one short sentence; do nothing else.")


def session_record(d):
    """One sessions.jsonl line for talk-back: which agent session this is, where it runs and how a
    message can reach it. "" for events that are not an agent session (hearwire say)."""
    if d.get("version") == 1:
        return ""
    key, is_t3 = _thread_key(d)
    if not key or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9:_.-]{0,199}", key):
        return ""
    who = ident(d, d.get("_source") or "claude")
    record = dict(origin=FORWARD_ME, agent=who["source"], thread=key, t3=is_t3, title=who["title"],
                  nick=who["nick"], at=round(time.time(), 1))
    cwd = d.get("cwd")
    if isinstance(cwd, str) and cwd.strip("/\\"):
        record["project"] = t3_display_text(_one_line(re.split(r"[\\/]", cwd.rstrip("/\\"))[-1]), 120)
    last = d.get("last_assistant_message")
    if isinstance(last, str) and last.strip():
        record["finished"] = True
    transcript = d.get("transcript_path")
    if not is_t3 and isinstance(transcript, str) and 0 < len(transcript) <= 500:
        record["transcript"] = transcript     # lets the phone app read a terminal session's history
    pane = os.environ.get("TMUX_PANE", "")
    if re.fullmatch(r"%[0-9]{1,6}", pane):
        record["tmux"] = pane
    return json.dumps(record, separators=(",", ":"), ensure_ascii=False)


def register_session(d, local_dir, standalone=False):
    """Append the session record to a hub directory on this machine (standalone or the main)."""
    line = session_record(d)
    if line:
        try:
            private_dir(local_dir)
            with open(os.path.join(local_dir, "sessions.jsonl"), "ab", buffering=0) as f:
                f.write((line + "\n").encode("utf8"))
            if standalone:
                from hub_store import schedule_session_compaction
                schedule_session_compaction(local_dir, detach)
        except OSError as e:
            log(f"sessions: {e!r}")


def _legacy_forward_state(reply=None):
    """Record or recover the hub's latest routing decision across detached hooks."""
    scope = [FORWARD_HOST, routing.directory, FORWARD_ME]
    path = os.path.join(STATE, "legacy-forward-state.json")
    if reply is not None:
        status = re.findall(r"(?m)^hearwire-state ([01]) ([01])(?: ([01-]))?$", getattr(reply, "stderr", "") or "")
        if reply.returncode == 4 and not status:
            # A spool without a usable lock or policy reader cannot authorize offline playback.
            status = [('0', '1', '-')]
        if reply.returncode in (0, 3, 4) and len(status) == 1:
            muted, policy, selected = status[0]
            if not selected:
                owner = reply.stdout.strip()
                selected = ("1" if owner in (FORWARD_ME, ":local-offer")
                            else "-" if owner in ("", "unassigned", "muted") else "0")
            state = dict(hub=scope, at=time.time(), muted=muted == "1", policy=policy == "1",
                         selected=None if selected == "-" else selected == "1")
            try:
                private_dir(STATE)
                with hook_storage.atomic_writer(path) as stream:
                    json.dump(state, stream)
            except OSError:
                pass
            return state
        return None
    try:
        with open(path, encoding="utf-8") as stream:
            state = json.load(stream)
        if (state.get("hub") == scope and "selected" in state and (state["selected"] is None
                or type(state["selected"]) is bool) and all(type(state.get(k)) is bool for k in ("muted", "policy"))):
            return state
        if state.get("hub") == scope[:2] and (state.get("muted") is True or state.get("policy") is True):
            return dict(muted=state.get("muted") is True, policy=state.get("policy") is True, selected=False)
    except (OSError, ValueError, AttributeError):
        pass
    return None


def _legacy_offline_silent(permission, state):
    if permission:
        return False
    mode = routing.settings.get("offline_speech", "recent")
    if mode == "never" or (state and (state["muted"] or state["policy"] or state["selected"] is False)):
        return True
    if mode == "always":
        return False
    at = state.get("at") if state else None
    return type(at) not in (int, float) or state["selected"] is not True or not 0 <= time.time() - at <= 600


def _offline_silent(permission, state):
    """offline_speech when ssh never reached the hub: "always" speaks unless the hub was last seen muted
    or under a speech policy (a cached selection of another device no longer silences it); other modes
    keep the legacy rules."""
    if not permission and routing.settings.get("offline_speech") == "always":
        return bool(state and (state["muted"] or state["policy"]))
    return _legacy_offline_silent(permission, state)


# ssh failures before a session exists, so the hub program never ran. Any other exit 255 (a reset,
# "closed by remote host", a broken pipe) can come after the hub appended the reply.
SSH_UNREACHED = re.compile(r"(?m)^(?:ssh: connect to host |ssh: Could not resolve hostname "
                           r"|kex_exchange_identification: |Host key verification failed"
                           r"|Connection timed out during banner exchange|.*Permission denied \([\w,-]+\)\.?\s*$)")


def _outcome(value):
    """Record what happened to this event, for a caller that set HEARWIRE_REPORT_OUTCOME."""
    global _OUTCOME
    _OUTCOME = value


def _delivered(device):
    """The hub's answer: a muted or unassigned hub only shows a caption, so nothing speaks it."""
    if device in ("muted", "unassigned"):
        return _outcome("silent:hub-muted" if device == "muted" else "silent:unassigned")
    ok = isinstance(device, str) and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.:-]{0,63}", device)
    _outcome("delivered:" + (device if ok else "hub"))


def report_outcome():
    """One final stdout line, only when the caller asked: hooks' stdout must stay unchanged."""
    if _REPORT and os.environ.get(OUTCOME_ENV) == "1":
        print("hearwire-outcome " + (_OUTCOME or ("local" if _LOCAL_JOBS else "silent:skipped")), flush=True)


def note_undelivered(d, reason, action, to=None):
    """Append one line to the undelivered ledger. Best effort, bounded, and never any reply text."""
    try:
        private_dir(STATE)
        path = os.path.join(STATE, UNDELIVERED)
        event = d.get("hook_event_name") or ("say" if d.get("version") == 1 else "unknown")
        source = d.get("_source") or d.get("agent") or "unknown"
        row = dict(at=time.time(), event=str(event)[:40], source=str(source)[:40], reason=reason,
                   action=action, to=to)
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(row, separators=(",", ":")) + "\n")
            big = f.tell() > UNDELIVERED_KEEP * 100
        if big:
            with open(path, "rb") as f:
                lines = f.read().splitlines(keepends=True)
            if len(lines) > UNDELIVERED_MAX:
                with hook_storage.atomic_writer(path, "wb") as f:
                    f.writelines(lines[-UNDELIVERED_KEEP:])
    except Exception:
        pass


def _fallback_notice(d, reason):
    """Say why a reply plays here, just before it: at most once per NOTICE_EVERY_S per reason."""
    text = NOTICES.get(reason)
    spoken = d.get("last_assistant_message") or d.get("delta") or d.get("text")
    if not text or not isinstance(spoken, str) or not _strip_fences(spoken, False)[0].strip():
        return
    path = os.path.join(STATE, f"notice-{reason}")
    if _age(path) < NOTICE_EVERY_S:
        return
    if enqueue(text, language="en", index="notice", mark=False) is not None:
        _touch(path)


def _undelivered(d, reason, silent, detail=""):
    """Log and ledger an event the hub did not deliver; returns `silent`, forward_if_owned_elsewhere's answer.
    An ordinary reply that will play here (False) gets the rate-limited notice queued first. A source-only
    machine plays nothing either way: the ledger says silent, but the caller still gets False."""
    dropped = (not silent and routing.settings.get("local_speaker") is False
               and not os.environ.get("HEARWIRE_PHONE_LINE"))
    if dropped:
        detail = (detail + ", " if detail else "") + "no local speaker"
    verb = {"uncertain": "not confirmed", "unknown-rc": "not delivered", "no-owner": "not delivered",
            "config-error": "not forwarded"}.get(reason, "not admitted")
    log(f"forward: {d.get('hook_event_name') or 'event'} {verb} ({reason}{': ' + detail if detail else ''}); "
        f"{'staying silent' if silent or dropped else 'speaking locally'}")
    note_undelivered(d, reason, "silent" if silent or dropped else "local")
    if silent or dropped:
        _outcome("silent:" + reason)
    elif not _permission(d, d.get("hook_event_name")) and ssh_spool.ordinary_reply(d):
        _fallback_notice(d, reason)
    return silent


def _not_admitted(d, reason, permission, online_only, state=None):
    """The hub refused before writing anything, so speaking here cannot double the reply. It plays
    here unless it is online-only, offline_speech is never, or the hub's state says it is muted or under
    a speech policy. Without that state only a desktop relay refusal proves neither (the hub binds a
    DesktopReply only to an unmuted, policy-free speaker). Permission alerts keep their offline rule."""
    never = routing.settings.get("offline_speech", "recent") == "never"
    detail = ("online only" if online_only else "" if permission else "offline_speech is never" if never
              else "hub muted" if state and state["muted"] else "speech policy" if state and state["policy"]
              else "hub state unknown" if state is None and reason != "relay-outdated" else "")
    return _undelivered(d, reason, bool(detail), detail)


def forward_if_owned_elsewhere(d, source=None):
    """True if the hub took responsibility for the event."""
    local_hub = routing.settings.get("hub_serve")
    hub_speaker = routing.hub_speaker(routing.settings)
    locked_down = routing.settings.get("hub_locked_down") is True
    permission = _permission(d, d.get("hook_event_name"))
    online_only = bool(FORWARD_HOST and d.get("notification_type") in permission_speech.REMINDERS)
    _set_direct_hub_voices(None)
    if os.environ.get("HEARWIRE_FROM_RELAY"):
        return False
    if routing.error and hub_speaker:
        raise ValueError(routing.error)
    if locked_down and routing.error:
        who = source or d.get("_source") or (d.get("agent") if d.get("version") == 1 else "claude")
        return _undelivered(dict(d, _source=who), "config-error", online_only or not permission)
    original = d
    if source:
        d = dict(d, _source=source)
    if not FORWARD_HOST and not (locked_down and local_hub):
        register_session(d, os.path.join(os.path.expanduser("~"), routing.directory), standalone=not local_hub)
    if not FORWARD_HOST and not local_hub:
        return False
    session = "" if local_hub and not FORWARD_HOST and not locked_down else session_record(d)
    # stamped here: only this machine has the thread's T3 id and title
    allowed = ("version", "text", "agent", "project", "kind", "hook_event_name", "message_id",
               "turn_id", "session_id", "delta", "final", "index", "last_assistant_message", "_spoken_script",
               "notification_type", "notification_message", "message", "_source", "_thread", "_nick", "_title",
               "language")
    stamped = d if d.get("version") == 1 else stamp(d)
    d = {key: stamped[key][:16384] if isinstance(stamped[key], str) else stamped[key]
         for key in allowed if key in stamped}
    if d.get("version") != 1:
        d.setdefault("_source", "claude")
    d.update(_spooled_at=time.time(), _origin=FORWARD_ME)
    if d.get("hook_event_name") == "Stop" and routing.settings.get("local_speaker") is not False:
        policy_job.retire_progress_for_final(SPOOL, FORWARD_ME, d.get("_thread"), d["_spooled_at"])
    if d.get("hook_event_name") == "Stop" and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9:_.-]{0,199}", d.get("_thread") or ""):
        d["_reply_line"] = uuid.uuid4().hex
    elif d.get("version") == 1 or d.get("hook_event_name") in ("Stop", "Notification", "PermissionRequest", "MessageDisplay"):
        from desktop_control import supports_playback_id

        if not FORWARD_HOST or supports_playback_id(routing.ROOT, [FORWARD_HOST, locked_down, routing.directory]):
            d["_playback_id"] = uuid.uuid4().hex
    if locked_down:
        if hub_speaker or (local_hub and not FORWARD_HOST):
            from pathlib import Path
            from relay_writes import local_forward

            reply = local_forward(Path.home() / routing.directory, FORWARD_ME,
                                  dict(event=d, session=json.loads(session) if session else None),
                                  bind_reply=hub_speaker and not FORWARD_HOST)
            handled = reply["handled"]
        else:
            from relay_client import reserve_speech

            reply = {}
            handled = reserve_speech(routing, FORWARD_ME, d, session, log, permission=permission,
                                     online_only=online_only, reply=reply)
            if reply.get("not_admitted"):
                return _not_admitted(d, reply["not_admitted"], permission, online_only)
            if reply.get("undelivered"):
                handled = _undelivered(d, reply["undelivered"], handled)
        if not handled:
            _set_direct_hub_voices(reply.get("voices"))
        if not handled and "_reply_line" in d:
            original["_reply_line"] = d["_reply_line"]
        if not handled and "_playback_id" in d:
            original["_playback_id"] = d["_playback_id"]
        if not reply.get("undelivered"):
            _delivered("hub" if handled else FORWARD_ME)
        return handled
    offer = ""
    if "_reply_line" in d:
        offer = json.dumps(dict(hook_event_name="PlaybackOffer", _origin=FORWARD_ME,
                                _thread=d["_thread"], _reply_line=d["_reply_line"],
                                _spooled_at=d["_spooled_at"]), separators=(",", ":"))
    elif d.get("_playback_id"):
        from speech_policy import event_text

        offer = json.dumps(dict(hook_event_name="PlaybackOffer", _origin=FORWARD_ME,
                                _playback_id=d["_playback_id"], _playback_chars=len(event_text(d)),
                                _spooled_at=d["_spooled_at"]), separators=(",", ":"))
    line = json.dumps(d, separators=(",", ":"), ensure_ascii=False) + "\n"
    if local_hub:
        from pathlib import Path
        from hub_store import locked, write_event_record
        from relay_writes import checked, direct_offer, ordinary_selection, private_append, queued_local_reply

        root = Path.home() / routing.directory
        with locked(root):
            selected = ordinary_selection(root) if hub_speaker else None
            if hub_speaker and selected == FORWARD_ME and not checked(root / "muted").exists():
                reply = direct_offer(root, FORWARD_ME, d)
                _set_direct_hub_voices(reply.get("voices"))
                for key in ("_reply_line", "_playback_id"):
                    if key in d:
                        original[key] = d[key]
                _delivered(FORWARD_ME)
                return False
            if hub_speaker and not FORWARD_HOST:
                record = queued_local_reply(root, selected, d)
                if record is not d:
                    line = json.dumps(record, separators=(",", ":"), ensure_ascii=False) + "\n"
            with private_append(root / "events.jsonl") as spool:
                write_event_record(spool, line.encode("utf8"))
        _delivered(selected or "hub")
        return True
    ordinary_reply = not permission and ssh_spool.ordinary_reply(d)
    base = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=3"]
    # Unrestricted path only: the restricted path (relay_client) keeps ControlMaster=no on purpose.
    mux = ssh_spool.control_options(routing.settings)
    remote = ssh_spool.command(routing.directory, 'forward', FORWARD_ME,
                               bound=ssh_spool.ordinary_reply(d), stamp=d['_spooled_at'])
    outgoing = [*base, *mux, FORWARD_HOST, remote]
    deadline = time.monotonic() + 6
    try:
        r = subprocess.run(outgoing, input=session + "\n" + line + offer + "\n",
                           capture_output=True, encoding="utf-8", timeout=6)
        if mux and ssh_spool.control_rejected(r):
            # OpenSSH refused the options before connecting, so nothing was sent: retry plainly.
            log("forward: ssh rejected connection sharing; sending without it")
            mux, outgoing = [], [*base, FORWARD_HOST, remote]
            r = subprocess.run(outgoing, input=session + "\n" + line + offer + "\n", capture_output=True,
                               encoding="utf-8", timeout=max(0.5, deadline - time.monotonic()))
        if mux:
            ssh_spool.warm_control_master(base, FORWARD_HOST, routing.settings, detach, log)
    except (OSError, subprocess.SubprocessError, UnicodeError) as e:
        # Once SSH may have sent the reply, cached selection cannot establish non-admission.
        unsent = isinstance(e, FileNotFoundError)
        quiet_fallback = (online_only or (ordinary_reply and not unsent)
                          or _legacy_offline_silent(permission, _legacy_forward_state()))
        return _undelivered(d, "hub-unreachable" if unsent else "uncertain", quiet_fallback, type(e).__name__)
    if r.returncode == 1 and r.stdout.strip() == ":invalid":
        if d.pop("_playback_id", None) is None:
            return _undelivered(d, "invalid", online_only or ordinary_reply, "rejected")
        if "_reply_line" not in d:
            offer = ""
        line = json.dumps(d, separators=(",", ":"), ensure_ascii=False) + "\n"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return _undelivered(d, "invalid", online_only or ordinary_reply, "no time to retry")
        try:
            r = subprocess.run(outgoing, input=session + "\n" + line + offer + "\n",
                               capture_output=True, encoding="utf-8", timeout=remaining)
        except (OSError, subprocess.SubprocessError, UnicodeError) as e:
            return _undelivered(d, "uncertain", online_only or ordinary_reply, f"retry {type(e).__name__}")
        if r.returncode == 1 and r.stdout.strip() == ":invalid":
            return _undelivered(d, "invalid", online_only or ordinary_reply, "rejected twice")
    state = _legacy_forward_state(r)
    hub_ran = bool(re.search(r"(?m)^hearwire-state ", getattr(r, "stderr", "") or ""))
    if r.returncode == 4:
        reason = r.stdout.strip()
        if reason in ssh_spool.COMPATIBILITY_ERRORS:
            from relay_client import NOT_ADMITTED

            # Exit 4 is a refusal before the append, so speaking here cannot double the reply.
            return _not_admitted(d, NOT_ADMITTED.get(reason, "hub-incompatible"), permission, online_only,
                                 state if hub_ran else None)
        return _undelivered(d, "unknown-rc", True, "rc 4")
    if r.returncode == 255 and not hub_ran and not r.stdout.strip() and SSH_UNREACHED.search(r.stderr or ""):
        # ssh itself failed (refused, timed out, DNS, auth) before any session, so the hub never ran.
        return _undelivered(d, "hub-unreachable", online_only or _offline_silent(permission, _legacy_forward_state()),
                            "ssh exit 255")
    # Only the owner branch prints this. A Windows text-mode pipe can turn an empty offer line into a bare CR,
    # so the answer, not whether this side sent an offer, says the line is ours to speak.
    if r.returncode == 0 and r.stdout.strip() == ":local-offer":
        _set_direct_hub_voices(_legacy_hub_voices(r))
        if "_reply_line" in d:
            original["_reply_line"] = d["_reply_line"]
        if "_playback_id" in d:
            original["_playback_id"] = d["_playback_id"]
        _delivered(FORWARD_ME)
        return False
    # "policy" is ambiguous: an active policy appended the reply, an inactive policy file did not.
    if r.returncode == 0 and r.stdout.strip():
        log(f"forward: {d.get('hook_event_name')} -> {r.stdout.strip()} via {FORWARD_HOST}")
        _delivered(r.stdout.strip())
        return True
    # Older forwarders can still return the live local-owner status without an offer.
    if (r.returncode == 3 and not offer and state and state["selected"] and not state["muted"]
            and not state["policy"]):
        _set_direct_hub_voices(_legacy_hub_voices(r))
        _delivered(FORWARD_ME)
        return False
    silent = (online_only or ordinary_reply
              or _legacy_offline_silent(permission, state if state is not None else _legacy_forward_state()))
    # Exit 3 is the hub's "no owner" for an alert; an ordinary reply gets it only from a missing spool.
    reason = ("uncertain" if r.returncode == 255 else "no-owner" if r.returncode == 3 and not ordinary_reply
              else "unknown-rc")
    return _undelivered(d, reason, silent, f"rc {r.returncode}")


def main():
    try:
        with db_budget.event(log):
            _main()
    except Exception:
        if not _LOCAL_JOBS:
            _outcome("silent:error")
        raise
    finally:
        report_outcome()


def _main():
    global _REPORT
    if len(sys.argv) > 2 and sys.argv[1] == "--summarize":
        return summarize(sys.argv[2])
    if len(sys.argv) > 1 and sys.argv[1] == "--spawn-speaker":
        return _spawn_speaker()
    if len(sys.argv) == 4 and sys.argv[1] == "--permission-check":
        return permission_speech.check(sys.modules[__name__], *sys.argv[2:], require_registered=True)
    if os.environ.get(GUARD_ENV):
        return
    _REPORT = True
    if not _hub_foreground():
        hook_storage.sweep_approval_notices()
    try:
        d = read_event()
    except Exception:
        return _outcome("silent:invalid-event")
    if not isinstance(d, dict):
        return _outcome("silent:invalid-event")
    return _handle_event(d)


def _hub_foreground():
    """The agent-blocking hook of a hub client: it defers (nearly) every event to a detached child,
    which does the sweeps instead, so the agent only waits for stdin -> event file -> fork."""
    return bool(FORWARD_HOST) and not os.environ.get(DEFER_ENV) and not os.environ.get("HEARWIRE_FROM_RELAY")


def _handle_event(d):
    """Everything after the payload is read: one hook event, dispatched as `speak.py < event` does."""
    global _REPORT
    mark_wrapped_provider(d)
    d = t3_event_text(d)
    phone_approvals = routing.settings.get("phone_approvals") is True
    if phone_approvals:
        import approval_hook
        if approval_hook.handle(sys.modules[__name__], d, "claude"):
            return
    inbox_hook.capture(d, "claude", STATE, _thread_key)
    ev = d.get("hook_event_name")
    permission_speech.observe(sys.modules[__name__], d, "claude")
    if os.path.exists(OFF):
        return _outcome("silent:off")
    if d.get("hook_event_name") in ("SessionStart", "SubagentStart", "SubagentStop", "Elicitation"):
        return
    if ev in permission_speech.RESOLUTION and ev not in ("Stop", "UserPromptSubmit"):
        capture_tool_milestone(d, "claude")
        return
    if ev == "Notification" and d.get("notification_type") == "elicitation_dialog" and not _relay_alert(d):
        return
    if routing.error:
        log(f"config: {routing.error}")
    permission = _permission(d, ev)
    if _structured_permission(d, ev) and not phone_approvals and permission_speech.intercept(
            sys.modules[__name__], d, "claude", __file__):
        return
    if d.get("agent_id") and not permission:  # subagent chatter is not for the ear
        return
    if ev == "UserPromptSubmit":
        return on_user_prompt(d)
    if not permission and _muted(d.get("session_id")):
        return _outcome("silent:muted")
    if ev == "MessageDisplay" and SPEAK_MODE == "final":
        return
    if ev in ("MessageDisplay", "Stop", "Notification") and _quiet(d, ev):
        return _outcome("silent:quiet")
    if defer(d, __file__):
        _REPORT = False   # the detached child decides; this process cannot tell
        return
    if ev == "Stop" and shape_event_if_enabled(d, _event_source(d)) is False:
        return _outcome("silent:empty")
    if forward_if_owned_elsewhere(d):
        return
    if ev == "MessageDisplay":
        on_message_display(d)
    elif ev == "Stop":
        on_stop(d)
    elif ev == "Notification":
        on_notification(d)
    elif ev == "PermissionRequest":
        permission_speech.render(sys.modules[__name__], d, "claude")


_JOB_SINK = None   # a list while event_to_jobs runs: the spool numbers this event wrote


def event_to_jobs(d, *, hub_voices=None):
    """In-process twin of `HEARWIRE_FROM_RELAY=1 speak.py < event` for a relay that already holds a
    relayed hook event (remote_relay.play_events spawns one Python per event today).

    Returns the spool numbers this call wrote (a summarizer tail may still follow from its own
    child). Signatures, CLI behaviour and the per-process globals stay as they were: this saves and
    restores them, and sets the relay environment only for the call. Not thread-safe (it changes
    os.environ); the relay plays events one at a time. Raises nothing for a bad event."""
    global _JOB_SINK, _LOCAL_JOBS, _OUTCOME, _REPORT, _DIRECT_HUB_VOICES
    keys = ("HEARWIRE_FROM_RELAY", "HEARWIRE_HUB_VOICES")
    saved_env = {k: os.environ.get(k) for k in keys}
    saved = (_JOB_SINK, _LOCAL_JOBS, _OUTCOME, _REPORT, _DIRECT_HUB_VOICES)
    sink = []
    _JOB_SINK, _LOCAL_JOBS, _OUTCOME, _REPORT = sink, 0, None, False
    os.environ["HEARWIRE_FROM_RELAY"] = "1"
    if hub_voices:
        os.environ["HEARWIRE_HUB_VOICES"] = hub_voices if isinstance(hub_voices, str) else json.dumps(hub_voices)
    else:
        os.environ.pop("HEARWIRE_HUB_VOICES", None)
    try:
        if isinstance(d, dict):
            with db_budget.event(log):
                _handle_event(dict(d))
    except Exception as e:
        log(f"hook: ERROR {e!r}")
    finally:
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        _JOB_SINK, _LOCAL_JOBS, _OUTCOME, _REPORT, _DIRECT_HUB_VOICES = saved
    return sink


if __name__ == "__main__":
    os.umask(0o077)       # jobs, state and logs carry reply text: owner-only on shared machines
    try:
        main()
    except Exception as e:
        log(f"hook: ERROR {e!r}")
    # Only an explicitly enabled and answered native permission hook emits decision JSON.
    sys.exit(0)
