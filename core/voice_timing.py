"""Privacy-safe timing stamps for spoken openings, progress cues and relayed replies.

Reply stamps use wall-clock seconds. Listener capture stamps use monotonic elapsed
seconds in one process, starting at the last frame observed as voiced. Records carry
no prompt, reply, title or path text: only stage names, numbers, booleans, a few fixed
labels and a salted hash that joins the origin's and the speaker's records for one turn.

Clock domains differ: ``origin`` stamps come from the machine that reads the agent's
projection, ``hub`` stamps from the hub, ``speaker`` stamps from the machine that plays.
An interval across domains includes clock skew and is reported as approximate. Output
stamps mark when samples were handed to the audio API, not when they reached the ear.

Set HEARWIRE_CAPTURE_TIMING=1 in the continuous listener's environment to collect
capture intervals for successful transcriptions. The frame timestamp is taken when
the listener dequeues it, so it reflects software observation. Transcript readiness
marks completion of transcription and filtering before normal inbox publication. In
the hub environment the same opt-in writes one row per audio upload, kind ``dictate``
(thread dictation) or ``utterance`` (push-to-talk), on every exit: arrival, body read,
decode, verification, STT lock, recognition and reply stamps; clip seconds, bytes, audio
family, Whisper's highest fallback temperature (0 unless stt_temperature sets a fallback
ladder), HTTP status and an outcome. Utterance rows reuse the ``dictate_*`` stage names.
A client may send ``X-Hearwire-Capture: <8-64 letters, digits or dashes>`` so its own
stamps can be joined to the hub's row later.

    python voice_timing.py [LEDGER]    # per-turn intervals and medians, no text
"""
if __name__ == "__main__":  # run by path from core/: hook/ and desktop/ live at the checkout root
    import sys as _sys
    from os.path import abspath as _abspath, dirname as _dirname
    if _dirname(_dirname(_abspath(__file__))) not in _sys.path:
        _sys.path.insert(1, _dirname(_dirname(_abspath(__file__))))
import hashlib
import json
import math
import os
import re
import sys
import threading
import time
from functools import wraps

FILE = "hearwire-timing.jsonl"
MAX_BYTES = 1_000_000
VERSION = 1
_WRITE = threading.Lock()   # hub handler threads share one ledger; a trim must not drop a row

# stage: (clock domain, precision class)
#   ms    a time.time() or ISO millisecond stamp
#   poll  observed by a poller; the event happened up to one poll interval earlier
#   tick  stamped by a periodic loop; up to one tick after the event
STAGES = {
    "source_started": ("origin", "ms"),      # the public message first appeared in the projection
    "source_complete": ("origin", "ms"),     # its last projection update (complete, not streaming)
    "registry_observed": ("origin", "poll"),
    "registry_published": ("origin", "ms"),  # the snapshot carrying it reached the hub
    "hub_registry_written": ("hub", "ms"),   # registry file write on the hub
    "hub_registry_read": ("hub", "tick"),    # the hub inbox parsed that snapshot
    "hub_queued": ("hub", "ms"),             # the speech event was appended to the hub event log
    "relay_received": ("speaker", "ms"),
    "relay_spawned": ("speaker", "ms"),
    "speaker_enqueued": ("speaker", "ms"),
    "speaker_picked": ("speaker", "ms"),
    "output_opened": ("speaker", "ms"),
    "first_output_write": ("speaker", "ms"),  # cue, name or speech: whichever came first
    "cue_write": ("speaker", "ms"),
    "name_write": ("speaker", "ms"),
    "first_task_write": ("speaker", "ms"),    # first non-silent sample of the line's own words
    "finished": ("speaker", "ms"),
    "last_voiced_frame": ("capture", "ms"),
    "capture_committed": ("capture", "ms"),
    "transcript_ready": ("capture", "ms"),
    "dictate_received": ("hub", "ms"),       # request headers parsed; the body not yet read
    "dictate_body_read": ("hub", "ms"),
    "dictate_decode_start": ("hub", "ms"),
    "dictate_decoded": ("hub", "ms"),
    "dictate_verified": ("hub", "ms"),
    "dictate_stt_locked": ("hub", "ms"),     # the recognizer's lock acquired
    "dictate_recognized": ("hub", "ms"),
    "dictate_responded": ("hub", "ms"),      # the reply was ready to send
    # Reply-path stage split (Phase 0 latency harness). Names only: never the reply's words.
    "hook_started": ("origin", "ms"),        # hook process start (the TTFA clock starts here)
    "hook_booted": ("origin", "ms"),         # imports done, event parsed
    "child_booted": ("origin", "ms"),        # the detached speak child is running
    "shape_done": ("origin", "ms"),          # the shaper returned (or timed out / failed over)
    "forwarded": ("origin", "ms"),           # handed to the local speaker or the hub
    "hub_dispatched": ("hub", "ms"),         # the hub routed the line to its speaker
    "first_synth_chunk": ("speaker", "ms"),  # the engine yielded its first audio chunk
    "ducked": ("speaker", "ms"),             # other audio lowered before the cue
}

# Stage-name constants for the reply path, in pipeline order. Producers stamp these names only.
STAGE_HOOK_STARTED = "hook_started"
STAGE_HOOK_BOOTED = "hook_booted"
STAGE_CHILD_BOOTED = "child_booted"
STAGE_SHAPE_DONE = "shape_done"
STAGE_FORWARDED = "forwarded"
STAGE_HUB_DISPATCHED = "hub_dispatched"
STAGE_RELAY_RECEIVED = "relay_received"
STAGE_ENQUEUED = "speaker_enqueued"
STAGE_PICKED = "speaker_picked"
STAGE_FIRST_SYNTH_CHUNK = "first_synth_chunk"
STAGE_OUTPUT_OPENED = "output_opened"
STAGE_DUCKED = "ducked"
STAGE_FIRST_CUE_WRITE = "cue_write"
STAGE_FIRST_WORD_WRITE = "first_task_write"
STAGE_FINISHED = "finished"
REPLY_PATH = (STAGE_HOOK_STARTED, STAGE_HOOK_BOOTED, STAGE_CHILD_BOOTED, STAGE_SHAPE_DONE, STAGE_FORWARDED,
              STAGE_HUB_DISPATCHED, STAGE_RELAY_RECEIVED, STAGE_ENQUEUED, STAGE_PICKED, STAGE_FIRST_SYNTH_CHUNK,
              STAGE_OUTPUT_OPENED, STAGE_DUCKED, STAGE_FIRST_CUE_WRITE, STAGE_FIRST_WORD_WRITE, STAGE_FINISHED)
assert set(REPLY_PATH) <= set(STAGES)

KINDS = frozenset(("opening", "needs", "speech", "final", "capture", "dictate", "utterance", "bench"))
LABELS = {
    "announce": frozenset(("none", "cue+name", "cue", "name", "skipped-addressed")),
    "outcome": frozenset(("played", "superseded", "obsolete", "skipped", "failed", "partial", "yielded",
                          "ok", "rejected", "408", "422", "503", "error")),
    "source": frozenset(("t3", "t3-no-complete", "terminal", "unknown")),
    "audio": frozenset(("wav", "m4a", "other")),
    "route": frozenset(("local", "loopback-hub", "ssh-localhost")),
    "length": frozenset(("xs", "s", "m", "l", "xl")),
}
NUMBERS = frozenset(("poll_s", "publish_attempts", "underruns", "repeat_trimmed", "chars",
                     "clip_s", "bytes", "status", "max_temperature", "segments",
                     "lock_wait_s", "model_ready_s", "recognize_s"))
CAPTURE_HEADER = "X-Hearwire-Capture"
CAPTURE_ID = re.compile(r"[A-Za-z0-9-]{8,64}")

# Intervals in report order: (label, from stage, to stage)
INTERVALS = (
    ("hub dictation: upload", "dictate_received", "dictate_body_read"),
    ("hub dictation: decode", "dictate_decode_start", "dictate_decoded"),
    ("hub dictation: verification", "dictate_decoded", "dictate_verified"),
    ("hub dictation: recognition", "dictate_verified", "dictate_recognized"),
    ("hub dictation: STT lock wait", "dictate_verified", "dictate_stt_locked"),
    ("hub dictation: model and inference", "dictate_stt_locked", "dictate_recognized"),
    ("hub dictation: recognized to reply", "dictate_recognized", "dictate_responded"),
    ("hub dictation: total", "dictate_received", "dictate_responded"),
    ("capture: last voiced frame to commit", "last_voiced_frame", "capture_committed"),
    ("capture: commit to transcript ready", "capture_committed", "transcript_ready"),
    ("capture: last voiced frame to transcript", "last_voiced_frame", "transcript_ready"),
    ("source: started to complete", "source_started", "source_complete"),
    ("registry: complete to observed", "source_complete", "registry_observed"),
    ("registry: observed to published", "registry_observed", "registry_published"),
    ("hub: published to registry written", "registry_published", "hub_registry_written"),
    ("hub: written to read", "hub_registry_written", "hub_registry_read"),
    ("hub: read to queued", "hub_registry_read", "hub_queued"),
    ("relay: hub queued to received", "hub_queued", "relay_received"),
    ("relay: received to spawn", "relay_received", "relay_spawned"),
    ("relay: spawn to enqueued", "relay_spawned", "speaker_enqueued"),
    ("speaker: enqueued to picked", "speaker_enqueued", "speaker_picked"),
    ("speaker: picked to output open", "speaker_picked", "output_opened"),
    ("speaker: picked to first output", "speaker_picked", "first_output_write"),
    ("speaker: first output to first task word", "first_output_write", "first_task_write"),
    ("total: complete to first task word", "source_complete", "first_task_write"),
    ("total: complete to picked", "source_complete", "speaker_picked"),
    ("reply: hook boot", "hook_started", "hook_booted"),
    ("reply: child boot", "hook_booted", "child_booted"),
    ("reply: shape", "child_booted", "shape_done"),
    ("reply: forward", "shape_done", "forwarded"),
    ("reply: hub dispatch", "forwarded", "hub_dispatched"),
    ("reply: enqueued to first synth chunk", "speaker_enqueued", "first_synth_chunk"),
    ("reply: first synth chunk to first word", "first_synth_chunk", "first_task_write"),
    ("reply: TTFA (hook start to first word)", "hook_started", "first_task_write"),
)


def _number(value):
    return type(value) in (int, float) and math.isfinite(value) and 0 <= value < 1e11


def clean(stages):
    """Keep known stage names with plausible timestamps or elapsed seconds."""
    if not isinstance(stages, dict):
        return {}
    return {k: round(float(v), 3) for k, v in stages.items() if k in STAGES and _number(v)}


def machine():
    """A short machine tag so a report can tell same-clock intervals apart."""
    import socket

    try:
        name = socket.gethostname()
    except OSError:
        name = ""
    return _digest("machine", name)[:8]


def _digest(*parts):
    # The origin and the speaker must derive the same key, so the salt is fixed.
    return hashlib.sha256("\0".join(["hearwire-timing-v1", *map(str, parts)]).encode("utf-8", "replace")).hexdigest()


def turn_key(thread, turn_at):
    """Join key for one turn. The same on the origin and the speaker; not reversible to an ID."""
    if not isinstance(thread, str) or not thread or not _number(turn_at):
        return None
    return _digest("turn", thread, f"{float(turn_at):.3f}")[:16]


def ledger_path(root):
    return os.path.join(os.fspath(root), FILE)


def record(root, kind, stages, *, turn=None, capture_id=None, **labels):
    """Append one record. Diagnostics must never cost speech, so this never raises."""
    try:
        if kind not in KINDS:
            return False
        entry = dict(v=VERSION, kind=kind, machine=machine(), at=round(time.time(), 3), stages=clean(stages))
        if isinstance(turn, str) and len(turn) == 16 and all(c in "0123456789abcdef" for c in turn):
            entry["turn"] = turn
        if isinstance(capture_id, str) and CAPTURE_ID.fullmatch(capture_id):
            entry["capture_id"] = capture_id
        for key, value in labels.items():
            if key in LABELS and value in LABELS[key]:
                entry[key] = value
            elif key in NUMBERS and _number(value):
                entry[key] = round(float(value), 3)
        if not entry["stages"]:
            return False
        path = ledger_path(root)
        line = json.dumps(entry, sort_keys=True, separators=(",", ":")) + "\n"
        with _WRITE:
            try:
                if os.path.getsize(path) > MAX_BYTES:
                    with open(path, encoding="utf-8", errors="replace") as f:
                        lines = f.readlines()
                    with open(path, "w", encoding="utf-8") as f:
                        f.writelines(lines[len(lines) // 2:])
            except FileNotFoundError:
                pass
            with open(path, "a", encoding="utf-8") as f:
                f.write(line)
        return True
    except Exception:
        return False


def _quiet(method):
    """Upload stamps run inside the hub's transcription path: diagnostics must never cost speech."""
    @wraps(method)
    def run(*args, **kwargs):
        try:
            return method(*args, **kwargs)
        except Exception:
            return None
    return run


class Upload:
    """Stamps for one hub audio upload, in seconds since it arrived on the hub's monotonic clock.

    Keeps stage names, numbers and fixed labels only: never the transcript, audio or a thread."""

    OUTCOMES = {200: "ok", 408: "408", 422: "422", 503: "503"}
    RECOGNITION = ("lock_wait_s", "model_ready_s", "recognize_s", "segments", "max_temperature")

    def __init__(self, kind, clock, arrived=None, *, audio=None, capture_id=None):
        self.kind, self.clock = kind, clock
        self.start = arrived if _number(arrived) else clock()
        self.stages = {"dictate_received": 0.0}
        self.fields = {"audio": audio if audio in ("wav", "m4a") else "other"}
        self.capture_id = capture_id
        self.status = self.verdict = None
        self.responded = False

    @_quiet
    def stamp(self, stage):
        self.stages[stage] = self.clock() - self.start

    @_quiet
    def body_read(self, body):
        if "dictate_body_read" not in self.stages:   # the first read; a receipt hands the endpoint a copy
            self.stamp("dictate_body_read")
            self.fields["bytes"] = len(body)

    @_quiet
    def decoded(self, pcm):
        self.stamp("dictate_decoded")
        size = getattr(pcm, "size", None)
        if isinstance(size, int):
            self.fields["clip_s"] = size / 16000   # uploads decode to 16 kHz mono

    @_quiet
    def verified(self, verdict):
        self.stamp("dictate_verified")
        self.verdict = verdict

    @_quiet
    def recognition(self, info):
        """Fold in SpeechToText.last_timing(). Recognition starts right after verification."""
        if not isinstance(info, dict):
            return
        self.fields.update((key, info[key]) for key in self.RECOGNITION if key in info)
        wait = info.get("lock_wait_s")
        if "dictate_verified" in self.stages and _number(wait):
            self.stages["dictate_stt_locked"] = self.stages["dictate_verified"] + wait

    @_quiet
    def respond(self, status):
        """The first reply, or the exception that ended the request, fixes the outcome."""
        if not self.responded:
            self.responded = True
            self.status = status if type(status) is int else None
            self.stamp("dictate_responded")

    def outcome(self):
        return "rejected" if self.verdict == "reject" else self.OUTCOMES.get(self.status, "error")

    def save(self, root):
        try:
            self.respond(None)
            return record(root, self.kind, self.stages, capture_id=self.capture_id, outcome=self.outcome(),
                          status=self.status, **self.fields)
        except Exception:
            return False


def read(path):
    rows = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("v") == VERSION and isinstance(row.get("stages"), dict):
                    row["stages"] = clean(row["stages"])
                    rows.append(row)
    except FileNotFoundError:
        pass
    return rows


def merge(rows):
    """Combine origin and speaker records for each turn. Records without a turn stand alone."""
    turns, alone = {}, []
    for row in rows:
        key = row.get("turn")
        if not key:
            alone.append(dict(row, machines={row.get("machine")}))
            continue
        merged = turns.setdefault((key, row.get("kind")), dict(turn=key, kind=row.get("kind"), stages={}, machines=set()))
        for stage, value in row["stages"].items():
            merged["stages"].setdefault(stage, value)
        merged["machines"].add(row.get("machine"))
        for label in (*LABELS, *NUMBERS):
            if label in row:
                merged[label] = row[label]
    return [*turns.values(), *alone]


def intervals(entry):
    """[(label, seconds, approximate)] for the stages this entry has."""
    stages = entry["stages"]
    result = []
    for label, start, end in INTERVALS:
        if start in stages and end in stages:
            # origin and speaker share a clock when one machine wrote both records
            same_clock = STAGES[start][0] == STAGES[end][0] or (
                {STAGES[start][0], STAGES[end][0]} == {"origin", "speaker"} and len(entry.get("machines", ())) == 1)
            approximate = not same_clock or {"poll", "tick"} & {STAGES[start][1], STAGES[end][1]}
            approximate = bool(approximate)
            result.append((label, round(stages[end] - stages[start], 3), approximate))
    return result


def report(rows, out=sys.stdout):
    entries = merge(rows)
    by_label = {}
    for entry in entries:
        head = [entry.get("kind", "?")]
        for label in ("announce", "outcome", "source", "audio", "route", "length", "capture_id"):
            if label in entry:
                head.append(f"{label}={entry[label]}")
        for label in ("status", "clip_s", "max_temperature", "model_ready_s"):
            if _number(entry.get(label)):
                head.append(f"{label}={entry[label]:g}")
        print(" ".join(head), file=out)
        for label, seconds, approximate in intervals(entry):
            by_label.setdefault((entry.get("kind"), label), []).append(seconds)
            print(f"  {label:44s} {seconds:7.3f}s{' ~' if approximate else ''}", file=out)
    if by_label:
        print("\nmedians (n)", file=out)
        for (kind, label), values in sorted(by_label.items(), key=lambda kv: (kv[0][0] or "", kv[0][1])):
            values.sort()
            print(f"  {kind:8s} {label:44s} {values[len(values) // 2]:7.3f}s ({len(values)})", file=out)
    print("\n~ crosses clocks or has poll/tick precision. Output stamps are device writes, not the ear.", file=out)


def main(argv):
    path = argv[0] if argv else ledger_path(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    report(read(path))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
