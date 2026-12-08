#!/usr/bin/env python3
"""speaker.py -- resident Hearwire speech service.

    python speaker.py run            foreground service (pythonw.exe for detached)
    python speaker.py say "text"     drop a job into the spool (smoke test)
    python speaker.py say --session ID --title T --nick N --source claude|codex "text"
                                     same, with thread fields (tries the switch cue)
    python speaker.py notify "text"  same, priority lane
    python speaker.py status         heartbeat age + queue depth
    python speaker.py flush          drop everything queued and cut the current line
    python speaker.py unduck         restore app volumes on every render device

Design: the WSL hooks only write small JSON jobs into
./spool/. This process holds Kokoro loaded, watches the spool, cleans the text
(speakability.py), splits it into sentences, synthesizes each one while the
previous one plays, and streams PCM straight into WASAPI through sounddevice.
No PowerShell, no wav files, no seams. Priority-0 jobs (notify) jump the queue
at the next sentence boundary; nothing is dropped.

Ducking: every other audio session is lowered to duck_factor while we speak
and restored duck_release_ms after the queue drains. A ledger file records what
was lowered so a crash mid-duck is repaired on the next start.

Kill switch: a file named `off` in this directory drains the spool silently.
Heartbeat: `heartbeat` is refreshed independently; the hook respawns us when stale.
"""
if __name__ == "__main__":  # run by path from core/: hook/ and desktop/ live at the checkout root
    import sys as _sys
    from os.path import abspath as _abspath, dirname as _dirname
    if _dirname(_dirname(_abspath(__file__))) not in _sys.path:
        _sys.path.insert(1, _dirname(_dirname(_abspath(__file__))))
import atexit
import collections
import contextlib
import json
import os
from pathlib import Path
import queue
import re
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid

# Under pythonw.exe (the detached service) there is no console, so sys.stdout and
# sys.stderr are None. Pocket-TTS writes progress to them while loading, which raised
# AttributeError("'NoneType' object has no attribute 'write'") and forced the Kokoro
# fallback on every start. Point them at the null device so library output is harmless.
for _name in ("stdout", "stderr"):
    if getattr(sys, _name) is None:
        setattr(sys, _name, open(os.devnull, "w", encoding="utf-8"))

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # the checkout root (this file is in core/)
for _path in (HERE, os.path.join(HERE, "core")):
    if _path not in sys.path:
        sys.path.insert(0, _path)
import desktop_policy
import desktop_receipt
from desktop_control import BARGE_TURN_TTL_S, line_skip_pending, publish_attempt, take_skip
import audio_route
import privacy
import sound_mix
import spool_quarantine
import voice_timing
from language import language_budget
from language_packs import SpeechPackUnavailable
from language_tts import job_language, synthesize

WINDOWS = sys.platform == "win32"
SPOOL = os.path.join(HERE, "spool")
HEARTBEAT = os.path.join(HERE, "heartbeat")
OFF = os.path.join(HERE, "off")
LOG = os.path.join(HERE, "hearwire-speaker.log")
SPOKEN = os.path.join(HERE, "hearwire-spoken.log")   # what was actually sent to the engine, one line per job
LEDGER = os.path.join(HERE, "duck_ledger.json")
NORMALS = os.path.join(HERE, "duck_normals.json")
PIDFILE = os.path.join(HERE, "speaker.pid")
STOPFLAG = os.path.join(HERE, "stop")
BARGE = os.path.join(HERE, "barge")         # listener.py raises it when the user talks over us
FLUSH = os.path.join(HERE, "flush")         # `speaker.py flush`: cut playback, drop the queue
SPEAKING = os.path.join(HERE, "speaking")   # held while audio is out: listener.py
HOLD = os.path.join(HERE, "hold")           # the user is talking into a Hearwire mic: pause, then resume or skip
SKIP = os.path.join(HERE, "skip")           # cut the current line, keep the queue
HOLD_MAX_S = 75                             # a hold the relay never released expires on its own
MOSTLY_SAID = 0.75                          # a line this far through is not resumed after a hold
ANSWERED_S = 120                            # later parts of an answered reply (its summary tail) are dropped this long
                                            # discards the mic so Bella is never heard back
MUTEX_NAME = "Local\\HearwireSpeaker"
LOCKFILE = os.path.join(HERE, "speaker.lock")   # macOS single-instance guard (fcntl.flock)
MACOS = sys.platform == "darwin"                # every platform branch asks this one name, so the
                                                # tests can take either path on any machine
CONFIG = os.path.join(HERE, "config.json")
CONFIG_LOCAL = os.environ.get("HEARWIRE_CONFIG") or os.path.join(HERE, "config.local.json")   # per-machine overrides, never committed
MODEL = os.path.join(HERE, "models", "kokoro-v1.0.onnx")
VOICES = os.path.join(HERE, "models", "voices-v1.0.bin")
SR = 24000
BACKOFF_S = (0.25, 0.5, 1.0, 2.0, 4.0)   # reopen attempts after an audio error (S2)
MAX_RECOVERIES = 3                       # per job; then the remainder goes back to the spool
DOWN_PAUSE_S = 5.0                       # run() takes no job this long after the device stayed down
T_START = time.time()       # process start; see the stale-job rule in run()

DEFAULTS = dict(engine="pocket", pocket_voice="voices/bella.safetensors", pocket_threads=4, pocket_temperature=0.7,
                pocket_gain_db=0.0,    # level trim on the engine's output: a newer model can be louder than the last
                voice="af_bella", speed=1.15, lang="en-us", sentence_pause_ms=120,
                duck_factor=0.35, duck_release_ms=600, poll_ms=60, max_sentence_chars=300,
                piece_target_chars=160,
                max_job_age_s=120,     # a line that waited longer is old news: dropped, not read
                switch_cue=True, switch_cue_style="two-note", switch_cue_gain=0.10,
                switch_cue_file="",    # a WAV of your own (PCM16, mono or stereo, 24 kHz); replaces the style
                switch_name=True, switch_name_agent_voice=True, switch_name_words=2, switch_name_pause_ms=200,
                spoken_log=False,
                output_gain_db=0.0,    # final level with a soft ceiling; a machine sets its own in config.local.json
                # Latency work (each behind its own flag; see Speaker._open, InterruptWatch, pcm_cache.py):
                speaker_warm_stream=False,   # keep the output stream open between back-to-back lines...
                speaker_warm_ttl_s=8.0,      # ...for this long after the last one, then close it
                interrupt_watch=True,        # barge/flush/skip/hold reach playback through a file watcher
                pcm_cache_enabled=False,     # keep synthesized notices, permission lines and thread names
                pcm_cache_max_mb=32,
                pcm_cache_max_chars=120,     # only short, repeating lines are cached
                ack_earcon=False,            # a soft tone the moment a final reply is picked up
                ack_earcon_gain=0.06)


def biquad(kind, f0, gain_db, q, sr=SR):
    """RBJ-cookbook peaking ("peak") or slope-1 high-shelf ("shelf") as one second-order section."""
    import numpy as np
    A = 10 ** (gain_db / 40); w = 2 * np.pi * f0 / sr; c, s = np.cos(w), np.sin(w)
    if kind == "peak":
        al = s / (2 * q)
        b = [1 + al * A, -2 * c, 1 - al * A]; a = [1 + al / A, -2 * c, 1 - al / A]
    else:
        sq = 2 * np.sqrt(A) * (s / 2 * np.sqrt(2))
        b = [A * ((A + 1) + (A - 1) * c + sq), -2 * A * ((A - 1) + (A + 1) * c), A * ((A + 1) + (A - 1) * c - sq)]
        a = [(A + 1) - (A - 1) * c + sq, 2 * ((A - 1) - (A + 1) * c), (A + 1) - (A - 1) * c - sq]
    return np.array(b + a) / a[0]


def tone_sos(c, sr=SR):
    """Playback tone (his ear pick 10-08, "softer and more incisive": v2 of tmp-ab/soft.py).
    High shelf takes the edge off; presence bell adds clarity. None = off."""
    if not c.get("tone_eq"):
        return None
    import numpy as np
    return np.vstack([biquad("shelf", float(c.get("tone_shelf_hz", 6000)), float(c.get("tone_shelf_db", -4.0)), 0.707, sr),
                      biquad("peak", float(c.get("tone_presence_hz", 2800)), float(c.get("tone_presence_db", 2.5)),
                             float(c.get("tone_presence_q", 1.0)), sr)])


class Tone:
    """Streaming filter: one per utterance, state carried across chunks so chunk seams don't click."""
    def __init__(self, sos, gain_db=0.0):
        import numpy as np
        self.sos, self.np = sos, np
        self.zi = None if sos is None else np.zeros((sos.shape[0], 2))
        self.gain = 10 ** (float(gain_db) / 20)

    def __call__(self, a):
        np = self.np
        y = a
        if self.sos is not None:
            from scipy.signal import sosfilt
            y, self.zi = sosfilt(self.sos, a, zi=self.zi)
        if self.gain == 1.0:             # 0 dB disables the new stage
            return a if self.sos is None else np.clip(y, -1.0, 1.0).astype(np.float32)
        y = np.asarray(y, dtype=np.float64) * self.gain
        # Linear below -3 dBFS; a smooth knee approaches -1 dBFS without hard clipping.
        # Round the ceiling down so float32 output cannot exceed it.
        ceiling = float(np.nextafter(np.float32(10 ** (-1 / 20)), np.float32(0)))
        knee = 10 ** (-3 / 20)
        hot = np.abs(y) > knee
        y[hot] = np.sign(y[hot]) * (knee + (ceiling - knee)
                                  * np.tanh((np.abs(y[hot]) - knee) / (ceiling - knee)))
        return y.astype(np.float32)


# ------------------------------------------------------------------ session switch (S4)
# When the voice moves to another chat thread: a tiny cue, then the thread's short name.

CUE_NOTES = {"two-note": ((587, 70), (880, 90)),    # (Hz, ms) per note
             "tick": ((1000, 40),),
             "soft-low": ((392, 140),)}
CUE_TAIL_MS = 120
NAME_CACHE = 64
_LABEL_STOP = {"a", "an", "the", "and", "or", "of", "for", "to", "in", "on", "with", "at", "by", "from"}


def cue_wave(style="two-note", gain=0.10, sr=SR):
    """Soft sine blips, 5 ms attack, exponential decay, then CUE_TAIL_MS of silence.
    Every note starts and ends at exactly zero so nothing clicks. Peak = gain."""
    import numpy as np
    parts = []
    for f, ms in CUE_NOTES.get(style, CUE_NOTES["two-note"]):
        n = int(sr * ms / 1000)
        i = np.arange(n)
        t = i / sr
        env = np.minimum(1.0, t / 0.005) * np.exp(-t / (ms / 3000.0))
        env *= np.minimum(1.0, (n - 1 - i) / (sr * 0.005))     # last 5 ms down to zero
        parts.append(np.sin(2 * np.pi * f * t) * env)
    parts.append(np.zeros(int(sr * CUE_TAIL_MS / 1000)))
    a = np.concatenate(parts)
    g = min(max(float(gain), 0.0), 0.5)          # a config typo must not blast the ears
    peak = float(np.max(np.abs(a)))
    return (a * (g / peak) if peak > 0 else a).astype(np.float32)


CUE_FILE_OVERLAP_DB = -18.0   # the name may begin once a file cue has decayed this far below its peak
CUE_FILE_END_DB = -35.0       # ...and what is left of its tail below this is dropped


def load_cue_file(path, gain=0.10, sr=SR):
    """A switch cue of the user's own: PCM16 WAV, mono or stereo, at the speaker's rate.
    Returns (audio, lead): float32 (n,) or (n, 2) with peak = gain; audio[:lead] is played
    alone, audio[lead:] is the decaying tail that may sound under the name. Raises on a file
    it cannot use (the caller falls back to the generated cue)."""
    import wave
    import numpy as np
    with wave.open(path, "rb") as w:
        ch, width, rate, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
        if ch not in (1, 2) or width != 2 or rate != sr or n == 0:
            raise ValueError(f"need 16-bit mono/stereo at {sr} Hz, got {ch} ch, {8 * width} bit, {rate} Hz, {n} frames")
        a = np.frombuffer(w.readframes(n), dtype="<i2").astype(np.float32).reshape(-1, ch) / 32768.0
    peak = float(np.max(np.abs(a)))
    if peak < 1e-4:
        raise ValueError("the file is silent")
    fr = int(sr * 0.02)
    k = max(1, len(a) // fr)
    rms = np.sqrt(np.mean(a[:k * fr].reshape(k, -1, ch) ** 2, axis=1)).max(axis=1)     # the louder channel
    rel = 20 * np.log10(rms / max(float(rms.max()), 1e-9) + 1e-12)

    def last_above(db):
        idx = np.flatnonzero(rel > db)
        return int((idx[-1] + 1) * fr) if len(idx) else len(a)
    a = a[:min(len(a), last_above(CUE_FILE_END_DB) + int(sr * 0.06))].copy()
    fade = min(int(sr * 0.06), len(a))
    a[-fade:] *= np.linspace(1.0, 0.0, fade)[:, None]            # the cut must not click
    lead = min(len(a), last_above(CUE_FILE_OVERLAP_DB))
    a *= min(max(float(gain), 0.0), 0.5) / peak
    return (a[:, 0] if ch == 1 else a).astype(np.float32), lead


def switch_label(job, words=2, cap=28):
    """Short spoken name of a thread: the nick, else the first words of the title."""
    nick = " ".join(str(job.get("nick") or "").split())
    if nick:
        return nick
    t = str(job.get("title") or "").strip()
    if re.fullmatch(r"\S+", t) and re.search(r"[\\/]", t):    # one token with slashes: a path
        t = re.split(r"[\\/]+", t.rstrip("\\/"))[-1]
    t = t.replace("\u2019", "'")
    t = re.sub(r"[^\w\s']|_", " ", t)                         # dashes, colons, quotes, brackets...
    t = re.sub(r"(?<!\w)'|'(?!\w)", " ", t)                   # quotes go; "don't" keeps its apostrophe
    if re.search(r"[\u3040-\u30ff\u3400-\u9fff]", t):
        cap = min(cap, 12)
    ws = [w for w in t.split() if w.lower() not in _LABEL_STOP][:max(1, int(words))]
    while len(ws) > 1 and len(" ".join(ws)) > cap:
        ws.pop()
    return " ".join(ws)[:cap].strip()


def addressed_opening(job):
    """The followed thread's own first public sentence for the turn the owner just started.
    The hub marks it; only a progress line can carry the mark (see policy_job.fields)."""
    return "_progress_key" in job and job.get("_progress_kind") == "opening"


def _name_languages(label, job, config):
    # A short project name can look foreign even when the reply is English.
    label_lang = job_language(dict(text=label), config)
    yield label_lang
    reply_lang = job_language(job, config)
    if reply_lang != label_lang:
        yield reply_lang
    if "en" not in (label_lang, reply_lang):
        yield "en"


def wants_announce(job, last):
    """Announce when the job names a thread other than the last one spoken. Jobs without
    a session never announce; a requeued remainder already announced. The owner just
    addressed the thread an opening comes from, so its cue and name would say nothing new,
    unless multiple threads collided within the active window."""
    s = job.get("session")
    return bool(s) and not job.get("resumed") and s != last and (
        not addressed_opening(job) or job.get("_progress_multi_thread") is True
    )


def final_reply(job):
    """The first part of a turn's final reply (not a tail, progress line or notice)."""
    return ("_progress_key" not in job and job.get("kind", "speak") == "speak"
            and (job.get("index") in ("final", "stop-fallback") or job.get("reply_stage") in ("final", "head")))


_QUOTES = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2026": "..."})
# Words that carry a limit, a negation, a contrast or a change of plan. A sentence holding any
# of them is spoken again even when it repeats the opening word for word.
_KEEP_WORDS = frozenset("""not no never none nothing nobody cannot without only but except however
although though unless until yet still instead rather actually failed fail fails failing error errors
unable blocked limit limits limited changed change changing switch switched anymore longer""".split())


def _sentence_key(text):
    t = " ".join(str(text).translate(_QUOTES).casefold().split())
    return t.rstrip(" .!")


_FUTURE_INTENT_RE = re.compile(r"^(?:i(?:'ll| will)|let me|i'm going to|i am going to)\b", re.I)
_ECHO_STOP = frozenset("""a an the to of in on for with into at by from and or is are be it this that my your our now just first let me i ill will going""".split())


def _echo_words(text):
    t = str(text).translate(_QUOTES).casefold()
    words = []
    for w in re.findall(r"[a-z]+", t):
        if w in _ECHO_STOP:
            continue
        if len(w) > 5 and w.endswith("ing"):
            w = w[:-3]
        words.append(w)
    return set(words)


def _future_intent_echo(opening_sentences, candidate):
    """True when candidate is a pure future-intent stub ('I'll check...') closely echoing the opening."""
    t = str(candidate).translate(_QUOTES).strip()
    if not _FUTURE_INTENT_RE.match(t):
        return False
    cand_words = _echo_words(t)
    if len(cand_words) < 2:
        return False
    for opened in opening_sentences:
        open_words = _echo_words(opened)
        if not open_words:
            continue
        union = cand_words | open_words
        if union and len(cand_words & open_words) / len(union) >= 0.70:
            return True
    return False


def restatable(sentence):
    """True when skipping this sentence after hearing it verbatim cannot drop meaning.
    Questions, numbers, negations, limits and changes of plan always stay audible."""
    t = str(sentence).translate(_QUOTES)
    if "?" in t or re.search(r"\d", t) or len(t.strip()) < 12:
        return False
    words = re.findall(r"[a-z']+", t.casefold())
    return not any(w in _KEEP_WORDS or w.endswith("n't") for w in words)


def shape_name(a, sr=SR, target_db=-25.0, peak_max=0.6, edge_ms=40):
    """A one- or two-word piece comes out quieter than speech and padded with
    near-silence: trim the padding to edge_ms and bring its active RMS to target_db."""
    import numpy as np
    a = np.asarray(a, dtype=np.float32).reshape(-1)
    peak = float(np.max(np.abs(a))) if a.size else 0.0
    if peak < 1e-4:
        return None
    loud = np.flatnonzero(np.abs(a) > peak * 0.1)
    edge = int(sr * edge_ms / 1000)
    a = a[max(0, loud[0] - edge):loud[-1] + 1 + edge].astype(np.float64)
    frame = int(sr * 0.02)
    n = len(a) // frame
    if n:
        e = np.mean(a[:n * frame].reshape(n, frame) ** 2, axis=1)
        active = e[e >= e.max() * 0.01]                # frames within 20 dB of the loudest
        rms = float(np.sqrt(np.mean(active)))
    else:
        rms = float(np.sqrt(np.mean(a ** 2)))
    gain = 10 ** (target_db / 20) / max(rms, 1e-9)
    gain = min(gain, peak_max / float(np.max(np.abs(a))))
    a = a * gain
    fade = min(int(sr * 0.005), len(a) // 2)           # the trimmed edges must not click
    if fade:
        ramp = np.linspace(0.0, 1.0, fade)
        a[:fade] *= ramp
        a[-fade:] *= ramp[::-1]
    return a.astype(np.float32)


def cfg():
    """DEFAULTS, then config.json (shared, in the repo), then config.local.json (this machine only,
    gitignored): e.g. the Mac plays 3 dB louder without changing the laptop."""
    c = dict(DEFAULTS)
    for path in (CONFIG, CONFIG_LOCAL):
        try:
            with open(path, encoding="utf-8") as f:
                c.update(json.load(f))
        except Exception:
            pass
    return c


_LOG_LOCK = threading.Lock()  # worker threads (win_tap, heartbeat) log too: one rotation at a time


def log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n"
    try:
        with _LOG_LOCK:
            if os.path.exists(LOG) and os.path.getsize(LOG) > 512_000:
                with open(LOG, encoding="utf-8", errors="replace") as f:
                    tail = f.readlines()[-800:]
                with open(LOG, "w", encoding="utf-8") as f:
                    f.writelines(tail)
            with open(LOG, "a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        pass
    if sys.stdout and sys.stdout.isatty():
        print(line, end="", flush=True)


def spoken_log(c, job, pieces):
    """One line per job: the cleaned text exactly as sent to the engine. Never raises."""
    try:
        if not c.get("spoken_log", False):
            return
        def one(v):                       # a field with a line break must not split the line
            return "".join(str(v).split())
        sess = one(job.get("session") or "")[-8:] or "-"
        text = " | ".join(" ".join(str(p).split()) for p in pieces)
        line = (time.strftime("%Y-%m-%d %H:%M:%S ") + f"{one(job.get('kind') or 'speak')} "
                f"part={one(job.get('part') or '-')} source={one(job.get('source') or '-')} session={sess} "
                f"chars={len(job.get('text', ''))} | {text}\n")
        if os.path.exists(SPOKEN) and os.path.getsize(SPOKEN) > 2_000_000:
            with open(SPOKEN, encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
            with open(SPOKEN, "w", encoding="utf-8") as f:
                f.writelines(lines[len(lines) // 2:])          # keep the newest half
        with open(SPOKEN, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


# ------------------------------------------------------------------ spool

def enqueue(text, kind="speak", meta=None):
    """Atomic drop into the spool. Used by `say`/`notify` and mirrored by the hook."""
    os.makedirs(SPOOL, mode=0o700, exist_ok=True)
    prio = 0 if kind == "notify" else 1
    from hook_storage import queue_name

    name = f"{prio}-{queue_name(time.time_ns())}.json"
    job = {"kind": kind, "text": text, "ts": time.time()}
    if meta:
        job.update(meta)
    _put_back(name, job)
    return name


_ignored_entries = set()


def _pending(prio_only=None):
    names = []
    ignored = set()
    prefix = f"{prio_only}-" if prio_only is not None else ""
    try:
        with os.scandir(SPOOL) as entries:
            for entry in entries:
                if not entry.name.endswith(".json"):
                    continue
                reason = "non-regular"
                try:
                    regular = entry.is_file(follow_symlinks=False) and (
                        os.name != "nt" or not (entry.stat(follow_symlinks=False).st_file_attributes
                                               & stat.FILE_ATTRIBUTE_REPARSE_POINT))
                except FileNotFoundError:
                    continue
                except OSError:
                    regular = False
                    reason = "inaccessible"
                if regular:
                    if entry.name.startswith(prefix):
                        names.append(entry.name)
                else:
                    ignored.add(entry.path)
                    if entry.path not in _ignored_entries:
                        log(f"spool: ignored {reason} entry {entry.name!r}")
    except FileNotFoundError:
        pass
    _ignored_entries.intersection_update(ignored)
    _ignored_entries.update(ignored)
    return sorted(names)


def _take(name):
    path = os.path.join(SPOOL, name)
    try:
        info = os.lstat(path)
        if (not stat.S_ISREG(info.st_mode) or
                getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError("expected a regular spool file")
        with open(path, encoding="utf-8", opener=_open_spool_file) as stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                raise ValueError("spool file changed while opening")
            job = json.load(stream)
        if (not isinstance(job, dict) or not isinstance(job.get("text"), str) or
                ("ts" in job and type(job["ts"]) not in (int, float))):
            raise ValueError("invalid spool job")
        os.remove(path)
        return job
    except FileNotFoundError:
        return None


def _peek(name):
    """A queued job without taking it, or None."""
    try:
        with open(os.path.join(SPOOL, name), encoding="utf-8", opener=_open_spool_file) as stream:
            job = json.loads(stream.read(65536))
    except (OSError, ValueError):
        return None
    return job if isinstance(job, dict) else None


_KEEP_SPOKEN = re.compile(
    r"[?？¿؟]|\b(?:cannot|can't|won't|unable|blocked|refused?|denied|failed|approval|permission|"
    r"needs? your (?:input|help|decision|confirmation)|please confirm)\b", re.IGNORECASE)


def _needs_attention(text):
    return bool(_KEEP_SPOKEN.search(str(text).translate(_QUOTES)))


def _earlier_part(job, session, turn_at, heads):
    """An ordinary spoken part of a reply in `session` that belongs to a turn before `turn_at`.
    A summary tail can be written after the new turn began; it belongs to its head's turn."""
    if (not isinstance(job, dict) or job.get("session") != session or job.get("kind", "speak") != "speak"
            or "_progress_key" in job or job.get("_policy_priority") not in (None, "reply", "routine")
            or job.get("part") not in ("head", "tail") or job.get("resumed")):
        return False
    ts = job.get("ts")
    if job.get("part") == "tail" and job.get("message_id"):
        head = heads.get((session, job["message_id"]))
        if head is not None:
            ts = head[0]
    return type(ts) in (int, float) and ts < turn_at


def _open_spool_file(path, flags):
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))


class SpoolReader:
    RETRY_DELAYS = (.01, .05, .20, .75)
    MAX_RETRY_AGE = 3.0

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.retries = {}
        self.skipped = set()
        self.discarding = set()

    def refresh(self, names):
        if self.retries or self.skipped or self.discarding:
            current = set(names)
            for name in self.retries.keys() - current:
                del self.retries[name]
            self.skipped.intersection_update(current)
            self.discarding.intersection_update(current)

    def take(self, name):
        if name in self.discarding:
            self._discard(name)
            return None
        return self._attempt(name, _take)

    def discard(self, names):
        self.discarding.update(names)
        return sum(self._discard(name) for name in names)

    def _discard(self, name):
        if self._attempt(name, _remove_spool_file):
            self.discarding.discard(name)
            return True
        return False

    def _attempt(self, name, operation):
        now = self.clock()
        count, first, retry_at = self.retries.get(name, (0, now, now))
        if name in self.skipped or now < retry_at:
            return None
        try:
            result = operation(name)
        except (OSError, ValueError, RecursionError) as exc:
            now = self.clock()
            expires = first + self.MAX_RETRY_AGE
            if count < len(self.RETRY_DELAYS) and now < expires:
                self.retries[name] = (count + 1, first, min(now + self.RETRY_DELAYS[count], expires))
            else:
                self.retries.pop(name, None)
                moved = spool_quarantine.move(SPOOL, name)
                if not moved:
                    self.skipped.add(name)
                outcome = "quarantined" if moved else "skipped for this run"
                log(f"spool: {outcome} {name!r} ({type(exc).__name__})")
            return None
        self.retries.pop(name, None)
        return result

    def take_next(self, names):
        for name in names:
            if job := self.take(name):
                return name, job
        return None, None

    def retry_delay(self, names):
        deadline = min((self.retries[name][2] for name in names if name in self.retries), default=float("inf"))
        return max(0.0, deadline - self.clock())


def _remove_spool_file(name):
    try:
        os.remove(os.path.join(SPOOL, name))
    except FileNotFoundError:
        return False
    return True


def _discard(name):
    for attempt in range(2):
        try:
            return _remove_spool_file(name)
        except PermissionError:
            if attempt == 0:
                time.sleep(.01)
        except OSError:
            break
    return False


# ------------------------------------------------------------------ ducking

class Ducker:
    """Lower every other Windows audio session while speaking. Best-effort:
    any failure is logged and speech proceeds undimmed."""

    TOLERANCE = 0.02
    NEAR_MUTE = 0.005
    REPAIR_EVERY_S = 15
    LEDGER_MAX_AGE_S = 3 * 86400
    MAX_REPAIR_RECEIPTS = 128

    def __init__(self, factor, repair=True):
        self.factor = max(0.0, min(1.0, float(factor)))
        self.held = {}      # exe -> {normal, sessions: {instance: normal}}
        self._muffler = None
        self.ok = self._audio_available()
        self._repair_failures = set()
        self.next_repair = time.monotonic() + self.REPAIR_EVERY_S
        if repair:
            self.repair()

    def _audio_available(self):
        if MACOS or sys.platform.startswith("linux"):
            # no public per-app volume API on macOS, and the Mac's own output is the only thing
            # playing anyway; nothing to lower
            log("duck: macOS ducking uses hearwire-tap" if sys.platform == "darwin" else
                "duck: per-app ducking requires Windows")
            return False
        try:
            from pycaw.pycaw import AudioUtilities  # noqa: F401
            return True
        except Exception as e:
            log(f"duck: pycaw unavailable ({e!r}); ducking disabled")
            return False

    def _sessions(self):
        """Sessions on the default render endpoint, asked of the enumerator directly.
        pycaw's GetAllSessions() and GetSpeakers() each build an AudioDevice first, which reads
        the endpoint's whole property store: about 115 ms apiece when measured, against a few
        milliseconds here. hold() runs before the first sound of every burst."""
        try:
            import comtypes
            from pycaw.constants import CLSID_MMDeviceEnumerator
            from pycaw.pycaw import (AudioSession, IAudioSessionControl2,
                                     IAudioSessionManager2, IMMDeviceEnumerator)
            enum = comtypes.CoCreateInstance(
                CLSID_MMDeviceEnumerator, IMMDeviceEnumerator,
                comtypes.CLSCTX_INPROC_SERVER)
            device = enum.GetDefaultAudioEndpoint(0, 1)      # eRender, eMultimedia: pycaw's GetSpeakers()
            endpoint = device.GetId()
            iface = device.Activate(IAudioSessionManager2._iid_, comtypes.CLSCTX_ALL, None)
            found = iface.QueryInterface(IAudioSessionManager2).GetSessionEnumerator()
            sessions = []
            for i in range(found.GetCount()):
                ctl = found.GetSession(i)
                if ctl is None:
                    continue
                ctl2 = ctl.QueryInterface(IAudioSessionControl2)
                if ctl2 is not None:
                    session = AudioSession(ctl2)
                    session._duck_endpoint_id = endpoint
                    sessions.append(session)
            return sessions
        except Exception as e:
            log(f"duck: direct session enumeration failed {e!r}; using pycaw")
        return self._sessions_pycaw()

    def _sessions_pycaw(self):
        from pycaw.pycaw import AudioUtilities
        sessions = AudioUtilities.GetAllSessions()
        try:
            endpoint = AudioUtilities.GetSpeakers().id
            for session in sessions:
                session._duck_endpoint_id = endpoint
        except Exception as e:
            log(f"duck: default endpoint identity failed {e!r}")
        return sessions

    def _all_sessions(self):
        """Sessions on active render endpoints, and presence across all device states."""
        out = []
        self._all_sessions_complete = True
        self._enumerated_endpoints = set()
        self._present_endpoints = None
        try:
            import comtypes
            from pycaw.constants import CLSID_MMDeviceEnumerator
            from pycaw.pycaw import (AudioSession, IAudioSessionControl2,
                                     IAudioSessionManager2, IMMDeviceEnumerator)
            enum = comtypes.CoCreateInstance(
                CLSID_MMDeviceEnumerator, IMMDeviceEnumerator,
                comtypes.CLSCTX_INPROC_SERVER)
            devices = enum.EnumAudioEndpoints(0, 0xF)  # eRender, DEVICE_STATEMASK_ALL
            count = devices.GetCount()
        except Exception as e:
            self._all_sessions_complete = False
            log(f"duck: endpoint enumeration failed {e!r}")
            return out
        present = set()
        presence_complete = True
        for i in range(count):
            try:
                device = devices.Item(i)
                endpoint = device.GetId()
                present.add(endpoint)
            except Exception as e:
                presence_complete = self._all_sessions_complete = False
                log(f"duck: endpoint {i} identity failed {e!r}")
                continue
            try:
                if device.GetState() != 1:  # DEVICE_STATE_ACTIVE
                    continue
                iface = device.Activate(IAudioSessionManager2._iid_,
                                        comtypes.CLSCTX_ALL, None)
                manager = iface.QueryInterface(IAudioSessionManager2)
                sessions = manager.GetSessionEnumerator()
                for j in range(sessions.GetCount()):
                    ctl = sessions.GetSession(j)
                    if ctl is None:
                        continue
                    ctl2 = ctl.QueryInterface(IAudioSessionControl2)
                    if ctl2 is not None:
                        session = AudioSession(ctl2)
                        session._duck_endpoint_id = endpoint
                        out.append(session)
                self._enumerated_endpoints.add(endpoint)
            except Exception as e:
                self._all_sessions_complete = False
                log(f"duck: endpoint {i} sessions failed {e!r}")
        if presence_complete:
            self._present_endpoints = present
        return out

    @staticmethod
    def _valid_volume(value):
        try:
            value = float(value)
            return value == value and 0.0 <= value <= 1.0
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _read(path):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return None
        except Exception as e:
            log(f"duck: cannot read {os.path.basename(path)}: {e!r}")
            return None

    @staticmethod
    def _write(path, data):
        tmp = f"{path}.{os.getpid()}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, sort_keys=True)
            os.replace(tmp, path)
            return True
        except Exception as e:
            log(f"duck: cannot write {os.path.basename(path)}: {e!r}")
            try:
                os.remove(tmp)
            except OSError:
                pass
            return False

    def _load_normals(self):
        raw = self._read(NORMALS) or {}
        self._normal_times = {}
        if not isinstance(raw, dict):
            return {}
        apps = raw.get("apps", raw)
        if not isinstance(apps, dict):
            return {}
        now = time.time()
        stamps = raw.get("seen", {})
        if not isinstance(stamps, dict):
            stamps = {}
        normals = {}
        for app, volume in apps.items():
            stamp = stamps.get(app, now)  # migrate existing volume preferences
            if (self._valid_volume(volume) and type(stamp) in (int, float)
                    and now - 90 * 86400 <= stamp):
                normals[app.lower()] = float(volume)
                self._normal_times[app.lower()] = min(now, stamp)
        return normals

    def _save_normals(self, normals, observed):
        now = time.time()
        self._normal_times.update(dict.fromkeys(observed, now))
        keys = sorted(normals, key=self._normal_times.get, reverse=True)[:256]
        self._write(NORMALS, {"version": 2, "apps": {k: normals[k] for k in keys},
                              "seen": {k: self._normal_times[k] for k in keys}})

    def _load_ledger(self):
        raw = self._read(LEDGER) or {}
        self._ledger_dirty = False
        now = time.time()
        self._legacy_at = now
        if not isinstance(raw, dict):
            return {}, {}
        if "apps" not in raw:
            legacy = {str(pid): float(volume) for pid, volume in raw.items()
                      if str(pid).isdigit() and self._valid_volume(volume)}
            self._ledger_dirty = bool(legacy)
            return {}, legacy
        apps = {}
        raw_apps = raw.get("apps", {})
        if not isinstance(raw_apps, dict):
            raw_apps = {}
        for app, entry in raw_apps.items():
            if not isinstance(entry, dict) or not self._valid_volume(entry.get("normal")):
                continue
            sessions = entry.get("sessions", {})
            if not isinstance(sessions, dict):
                sessions = {}
            at = entry.get("at")
            if type(at) not in (int, float) or not 0 < at <= now:
                at = now
                self._ledger_dirty = True
            apps[str(app).lower()] = {
                "normal": float(entry["normal"]),
                "at": at,
                "sessions": {str(key): float(volume) for key, volume in sessions.items()
                             if self._valid_volume(volume)}
            }
            factor = entry.get("factor")
            if type(factor) in (int, float) and 0.0 <= factor <= 1.0:
                # The duck level this app was lowered to; a crash at a non-default Sound mix
                # level must be recognised at that level, not at today's factor.
                apps[str(app).lower()]["factor"] = float(factor)
            repaired = entry.get("repaired")
            if isinstance(repaired, list):
                receipts = [key for key in repaired if isinstance(key, str)]
                apps[str(app).lower()]["repaired"] = receipts[:self.MAX_REPAIR_RECEIPTS]
                self._ledger_dirty |= len(receipts) > self.MAX_REPAIR_RECEIPTS
        legacy = raw.get("legacy_pids", {})
        if not isinstance(legacy, dict):
            legacy = {}
        legacy = {str(pid): float(volume) for pid, volume in legacy.items()
                  if str(pid).isdigit() and self._valid_volume(volume)}
        legacy_at = raw.get("legacy_at")
        if type(legacy_at) in (int, float) and 0 < legacy_at <= now:
            self._legacy_at = legacy_at
        elif legacy:
            self._ledger_dirty = True
        return apps, legacy

    def _save_ledger(self, apps, legacy=None):
        if not apps and not legacy:
            try:
                os.remove(LEDGER)
            except OSError:
                pass
            return True
        serial = {}
        for app, entry in apps.items():
            serial[app] = {"normal": float(entry["normal"]),
                           "at": entry["at"],
                           "factor": float(entry.get("factor", self.factor)),
                           "sessions": dict(entry.get("sessions", {}))}
            if entry.get("repaired"):
                serial[app]["repaired"] = entry["repaired"]
        data = {"version": 2, "apps": serial}
        if legacy:
            data["legacy_pids"] = legacy
            data["legacy_at"] = self._legacy_at
        return self._write(LEDGER, data)

    @staticmethod
    def _pid(session):
        try:
            return int(session.ProcessId)
        except Exception:
            try:
                return int(session.Process.pid)
            except Exception:
                return 0

    @staticmethod
    def _app(session):
        try:
            process = session.Process
            if process is not None:
                name = process.name()
                return str(name).replace("\\", "/").rsplit("/", 1)[-1].lower()
        except Exception:
            pass
        if Ducker._pid(session) != 0:
            return None
        for attr in ("Identifier", "DisplayName"):
            try:
                value = getattr(session, attr)
                if value:
                    return "system:" + str(value).strip().lower()
            except Exception:
                pass
        return "system:sounds"

    @staticmethod
    def _session_key(session):
        endpoint = str(getattr(session, "_duck_endpoint_id", "default"))
        for attr in ("InstanceIdentifier", "Identifier"):
            try:
                value = getattr(session, attr)
                if value:
                    return endpoint + "|" + str(value)
            except Exception:
                pass
        return endpoint + "|object:" + str(id(session))

    def _repair_key(self, session, key):
        endpoint, _, identity = key.partition("|")
        if identity.startswith("object:"):
            # COM can return a fresh Python wrapper on each pass. Without a
            # session identifier, protect this endpoint/process as a group.
            return f"{endpoint}|anonymous-pid:{self._pid(session)}"
        return key

    @staticmethod
    def _entry_endpoints(entry):
        return {key.partition("|")[0] for key in entry["sessions"] if "|" in key}

    def _at_ducked_level(self, current, normal, factor=None):
        factor = self.factor if factor is None else factor
        return (abs(current - normal * factor) <= self.TOLERANCE
                or abs(current - normal * self.NEAR_MUTE) <= self.TOLERANCE)

    def _remember_repair(self, entry, receipt):
        repaired = entry.setdefault("repaired", [])
        if receipt not in repaired and len(repaired) < self.MAX_REPAIR_RECEIPTS:
            repaired.append(receipt)
            return True
        return False

    def repair(self, force=False, *, quiet=False):
        """Repair a stale ledger; force=True is the manual all-device reset."""
        if not self.ok or (self.held and not force):
            return []
        apps, legacy = self._load_ledger()
        if not force and not apps and not legacy:
            self._repair_failures.clear()
            return []
        normals = self._load_normals()
        changed = []
        seen, failed = set(), set()
        recorded = self._ledger_dirty
        previous = {app: set(entry.get("repaired", ())) for app, entry in apps.items()}
        self._enumerated_endpoints = set()
        self._present_endpoints = None
        try:
            sessions = self._all_sessions()
        except Exception as e:
            log(f"duck: repair enumeration failed {e!r}")
            if force:
                try:
                    os.remove(LEDGER)
                except OSError:
                    pass
            return []
        total = len(apps) + len(legacy)
        endpoints = {app: self._entry_endpoints(entry) for app, entry in apps.items()}
        if not force:
            cutoff = time.time() - self.LEDGER_MAX_AGE_S
            for app, entry in list(apps.items()):
                devices = endpoints[app]
                if entry["at"] <= cutoff or (self._present_endpoints is not None and devices
                        and "default" not in devices and devices.isdisjoint(self._present_endpoints)):
                    del apps[app]
                    recorded = True
            # Legacy PID-only records cannot prove which device was ducked.
            if legacy and self._legacy_at <= cutoff:
                legacy.clear()
                recorded = True
        for session in sessions:
            app = self._app(session)
            pid = str(self._pid(session))
            entry = apps.get(app)
            legacy_normal = legacy.get(pid)
            if app is None:
                app = f"pid:{pid}"
            key = self._session_key(session)
            receipt = self._repair_key(session, key)
            if not force:
                if entry is None or key.partition("|")[0] not in endpoints[app]:
                    continue
                seen.add(app)
                if receipt in previous.get(app, ()):
                    continue
                if len(entry.get("repaired", ())) >= self.MAX_REPAIR_RECEIPTS:
                    continue  # Do not write when we cannot remember a successful repair.
            else:
                seen.add(app)
            if force:
                target = normals.get(app)
                if target is None and entry is not None:
                    target = entry["normal"]
                if target is None:
                    target = 1.0
            elif entry is not None:
                target = entry["sessions"].get(key, entry["normal"])
            else:
                target = legacy_normal
            try:
                volume = session.SimpleAudioVolume
                current = float(volume.GetMasterVolume())
                needs_restore = (abs(current - target) > 0.000001 if force else
                                 current < target - 0.000001 and self._at_ducked_level(
                                     current, target,
                                     entry.get("factor", self.factor) if entry is not None else None))
                if needs_restore:
                    volume.SetMasterVolume(float(target), None)
                    changed.append((app, key, current, float(target)))
                if entry is not None and app not in normals:
                    normals[app] = float(entry["normal"])
                elif legacy_normal is not None and app not in normals:
                    normals[app] = float(legacy_normal)
                if force:
                    normals[app] = float(target)
                elif entry is not None:
                    recorded |= self._remember_repair(entry, receipt)
            except Exception as e:
                if force or app not in (failed | self._repair_failures):
                    log(f"duck: repair {app} failed {e!r}")
                failed.add(app)
        self._repair_failures.difference_update(seen)
        self._repair_failures.update(failed)
        consumed = set()
        if force:
            try:
                os.remove(LEDGER)
            except OSError:
                pass
        else:
            for app in seen - failed:
                entry = apps.get(app)
                if entry is None:
                    continue
                keys = entry["sessions"].keys()
                if endpoints[app] <= self._enumerated_endpoints or keys <= set(entry.get("repaired", ())):
                    del apps[app]
                    consumed.add(app)
            if recorded or consumed:
                self._save_ledger(apps, legacy)
        if normals and (force or recorded) and seen:
            self._save_normals(normals, seen)
        if force:
            log(f"duck: unduck changed {len(changed)} session(s) across all render endpoints")
        elif not quiet or consumed:
            log(f"duck: repaired {len(consumed)}/{total} app(s) from ledger")
        return changed

    def retry_repair(self):
        if not self.ok or self.held or time.monotonic() < self.next_repair:
            return
        self.next_repair = time.monotonic() + self.REPAIR_EVERY_S
        self.repair(quiet=True)

    def hold(self):
        if not self.ok or self.held:
            return
        if os.path.isfile(LEDGER):
            self.repair(quiet=True)
        apps, legacy = self._load_ledger()
        normals = self._load_normals()
        groups = {}
        try:
            me = os.getpid()
            for s in self._sessions():
                pid = self._pid(s)
                if pid in (0, me):
                    continue
                try:
                    app = self._app(s)
                    volume = s.SimpleAudioVolume
                    current = float(volume.GetMasterVolume())
                    if app is None or current <= 0.001 or volume.GetMute():
                        continue
                    groups.setdefault(app, []).append(
                        (s, self._session_key(s), current))
                except Exception as e:
                    log(f"duck: inspect session failed {e!r}")
        except Exception as e:
            log(f"duck: hold failed {e!r}")
            return

        for app, sessions in groups.items():
            stale = apps.get(app)
            endpoints = self._entry_endpoints(stale) if stale else set()
            known = normals.get(app)
            session_normals = {}
            suspected = False
            for session, key, current in sessions:
                if stale is not None:
                    target = stale["sessions"].get(key, stale["normal"])
                    if (key.partition("|")[0] in endpoints
                            and self._at_ducked_level(current, target, stale.get("factor", self.factor))
                            and self._repair_key(session, key) not in stale.get("repaired", ())):
                        continue  # Leave an unresolved stale duck for repair.
                    normal = current
                elif known is not None and self._at_ducked_level(current, known):
                    normal = known
                    suspected = True
                else:
                    normal = current
                session_normals[key] = float(normal)
            if not session_normals:
                continue
            if stale is not None:
                app_normal = float(stale["normal"])
            elif suspected and known is not None:
                app_normal = float(known)
            else:
                app_normal = max(session_normals.values())
                normals[app] = app_normal       # observed while not ducking
            self.held[app] = {"normal": app_normal,
                              "sessions": session_normals}
            apps[app] = {"normal": app_normal,
                         "at": stale["at"] if stale else time.time(),
                         "factor": self.factor,
                         "sessions": {**(stale["sessions"] if stale else {}), **session_normals}}
            if stale and stale.get("repaired"):
                ducked = {self._repair_key(session, key) for session, key, _ in sessions}
                apps[app]["repaired"] = [key for key in stale["repaired"] if key not in ducked]

        if normals or os.path.exists(NORMALS):
            self._save_normals(normals, groups)
        if self.held:
            if not self._save_ledger(apps, legacy):  # ledger first: a crash stays repairable
                log("duck: ledger unavailable; skipping hold")
                self.held = {}
                return

        lowered = 0
        for app, sessions in groups.items():
            entry = self.held.get(app)
            if entry is None:
                continue
            for session, key, current in sessions:
                if key not in entry["sessions"]:
                    continue
                normal = entry["sessions"][key]
                try:
                    volume = session.SimpleAudioVolume
                    if current <= normal * self.factor + self.TOLERANCE:
                        volume.SetMasterVolume(float(normal), None)
                    volume.SetMasterVolume(max(0.0, normal * self.factor), None)
                    lowered += 1
                except Exception as e:
                    log(f"duck: lower {app} failed {e!r}")
        if self.held:
            log(f"duck: lowered {lowered} session(s) in {len(self.held)} app(s) "
                f"to x{self.factor}: "
                + ", ".join(f"{app}@{entry['normal']:.2f}"
                            for app, entry in self.held.items()))

    def persist_held(self):
        """Copy normals adopted mid-reply (win_tap sees the user raise a slider) into the
        crash ledger, so a crash restores the new level rather than the one before it."""
        if not self.held:
            return True
        apps, legacy = self._load_ledger()
        changed = False
        for app, entry in list(self.held.items()):
            pending = apps.get(app)
            if pending is None:
                continue
            for key, normal in dict(entry["sessions"]).items():
                if key in pending["sessions"] and pending["sessions"][key] != normal:
                    pending["sessions"][key] = float(normal)
                    changed = True
        return self._save_ledger(apps, legacy) if changed else True

    def release(self, *, all_endpoints=False):
        if getattr(self, "_muffler", None) is not None:
            self._muffler.stop_before_restore()
        if not self.held:
            return
        apps, legacy = self._load_ledger()
        live = {}
        try:
            sessions = self._all_sessions() if all_endpoints else self._sessions()
            for session in sessions:
                app = self._app(session)
                if app in self.held:
                    endpoint = self._session_key(session).partition("|")[0]
                    if not any(key.partition("|")[0] == endpoint for key in self.held[app]["sessions"]):
                        continue
                    live.setdefault(app, []).append(session)
        except Exception as e:
            log(f"duck: release failed {e!r}")
        restored = 0
        for app, entry in self.held.items():
            failed = False
            pending = apps.get(app)
            sessions = live.get(app, [])
            for session in sessions:
                key = self._session_key(session)
                target = entry["sessions"].get(key, entry["normal"])
                try:
                    session.SimpleAudioVolume.SetMasterVolume(float(target), None)
                    restored += 1
                    if pending is not None:
                        receipt = self._repair_key(session, key)
                        self._remember_repair(pending, receipt)
                except Exception as e:
                    failed = True
                    log(f"duck: release {app} failed {e!r}")
            if pending is not None and sessions and not failed and (
                    not all_endpoints or getattr(self, "_all_sessions_complete", True)):
                for key in entry["sessions"]:
                    pending["sessions"].pop(key, None)
                if not pending["sessions"]:
                    del apps[app]
        log(f"duck: restored {restored} session(s) in {len(self.held)} app(s)")
        self.held = {}
        self._save_ledger(apps, legacy)          # absent/failed apps stay repairable


def _speaking_on():
    try:
        with open(SPEAKING, "w") as f:
            f.write(str(time.time()))
    except Exception:
        pass


def _speaking_off():
    try:
        os.remove(SPEAKING)
    except OSError:
        pass


def start_heartbeat():
    """Beat from before the model load until exit.

    The load is the long pole (pocket: 40-130s cold), and the WSL hook treats a
    heartbeat older than 6s as death. A single pre-load write only covers the
    first few seconds of that, so a slow cold start used to invite a respawn
    every cooldown -- two `run` processes racing the same spool.
    """
    from hook import routing
    seen = None
    local_hub = routing.hub_speaker(routing.settings)
    if not routing.host and not routing.error and routing.settings.get("local_speaker") is not False:
        candidate = Path.home() / routing.directory / ("local-seen" if local_hub else "seen") / routing.device
        if local_hub or candidate.is_file():
            seen = candidate

    def beat():
        last_seen = 0
        while True:
            try:
                with open(HEARTBEAT, "w") as f:
                    f.write(desktop_receipt.heartbeat(time.time()))
                if seen and local_hub:
                    from hub_store import write

                    try:
                        if os.name == "nt" and os.utime not in os.supports_follow_symlinks:
                            from windows_acl import touch_nofollow

                            touch_nofollow(seen)
                        else:
                            os.utime(seen, follow_symlinks=False)
                    except FileNotFoundError:
                        write(seen, "")
                elif seen and time.monotonic() - last_seen >= 30:
                    os.utime(seen)
                    last_seen = time.monotonic()
            except Exception:
                pass
            time.sleep(3.0)  # hooks and doctor allow a six-second age
    threading.Thread(target=beat, daemon=True).start()


# ------------------------------------------------------------------ speaker

class AudioDown(Exception):
    """The output stream failed to open or to take a write; .err is the original error."""
    def __init__(self, err):
        super().__init__(repr(err))
        self.err = err


def _flagged():
    return os.path.exists(STOPFLAG) or os.path.exists(BARGE) or os.path.exists(FLUSH)


def _hold_state():
    """None: no hold. ("on", None) while the user talks. ("off", skip) once released, where skip
    is the thread the user's message went to (its interrupted line is not resumed)."""
    try:
        with open(HOLD, encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict):
            raise ValueError
    except FileNotFoundError:
        return None
    except (OSError, ValueError):          # unreadable: treat as on, bounded by the file's age
        try:
            on = time.time() - os.path.getmtime(HOLD) < HOLD_MAX_S
        except OSError:
            return None
        return ("on", None) if on else ("off", None)
    if d.get("on") and time.time() < min(float(d.get("until") or 0), time.time() + HOLD_MAX_S):
        return ("on", None)
    skip = d.get("skip") if not d.get("on") else None
    return ("off", skip if isinstance(skip, str) else None)


def _holding():
    return os.path.exists(HOLD) and _hold_state() == ("on", None)


def _barge_turn_active():
    try:
        return -1 <= time.time() - os.path.getmtime(BARGE + "-turn") < BARGE_TURN_TTL_S
    except OSError:
        return False


def _clear(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _put_back(name, job):
    """Requeue under the SAME spool name so the job keeps its place in the queue."""
    from hub_store import write
    write(Path(SPOOL) / name, json.dumps(job))


PCM_CACHE_DIR = os.path.join(HERE, "pcm-cache")
INTERRUPT_SAFETY_S = 0.25       # with a watcher, the control files are still re-read this often
INTERRUPT_SLICE = SR // 50      # 20 ms writes while the watcher runs (40 ms without it)
FADE_S = 0.006                  # fast fade on a cut, used only when the device buffer is this short:
FADE_MAX_LATENCY_S = 0.025      # a longer buffer is aborted (instant, may click) instead of drained


class InterruptWatch:
    """Turns changes in the control directory (barge, flush, skip, hold, stop) into an
    in-memory Event, so playback checks a flag per 20 ms slice instead of stat()ing five
    files per 40 ms block. The files stay the truth: `dirty()` only says when to re-read
    them, and says so at least every INTERRUPT_SAFETY_S as a safety net for a missed event
    (and always when no watcher could be opened)."""

    def __init__(self, paths, *, opener=None, timeout=0.5):
        self.event = threading.Event()
        self._stop = threading.Event()
        self._last = time.monotonic()
        self._thread = None
        dirs = tuple(dict.fromkeys(os.path.dirname(os.path.abspath(p)) for p in paths))
        if opener is None:
            from hook.file_wake import open_watch as opener
        stack = contextlib.ExitStack()
        try:
            wait = opener(dirs, stack)
        except Exception:
            wait = None
        if wait is None:
            stack.close()
            return

        def watch():
            with stack:
                while not self._stop.is_set():
                    started = time.monotonic()
                    try:
                        wait(timeout)
                    except Exception:
                        break
                    # The wait callables do not say whether a change woke them: an early
                    # return is a change; a full timeout is not (the safety net covers it).
                    if time.monotonic() - started < timeout * 0.9:
                        self.event.set()
            self.event.set()     # dead watcher: dirty() falls back to every check

        self.event.set()         # a flag raised before the watch began is read on the first check
        self._thread = threading.Thread(target=watch, name="hearwire-interrupts", daemon=True)
        self._thread.start()

    def alive(self):
        return self._thread is not None and self._thread.is_alive() and not self._stop.is_set()

    def dirty(self):
        """True when the control files may have changed since the last True."""
        if not self.alive():
            return True
        now = time.monotonic()
        if self.event.is_set():
            self.event.clear()      # clear BEFORE the caller reads: a later change sets it again
            self._last = now
            return True
        if now - self._last >= INTERRUPT_SAFETY_S:
            self._last = now
            return True
        return False

    def close(self):
        self._stop.set()


_COREAUDIO = []
_PCM_LOCK = threading.Lock()


def _coreaudio_default_getter():
    """macOS: a callable returning the default output AudioDeviceID, or None elsewhere."""
    if _COREAUDIO:
        return _COREAUDIO[0]
    get = None
    if sys.platform == "darwin":
        try:
            import ctypes

            lib = ctypes.CDLL("/System/Library/Frameworks/CoreAudio.framework/CoreAudio")

            class Address(ctypes.Structure):
                _fields_ = [("selector", ctypes.c_uint32), ("scope", ctypes.c_uint32),
                            ("element", ctypes.c_uint32)]

            fn = lib.AudioObjectGetPropertyData
            fn.argtypes = (ctypes.c_uint32, ctypes.POINTER(Address), ctypes.c_uint32, ctypes.c_void_p,
                           ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p)
            fn.restype = ctypes.c_int32
            # kAudioObjectSystemObject, kAudioHardwarePropertyDefaultOutputDevice ('dOut'),
            # kAudioObjectPropertyScopeGlobal ('glob'), kAudioObjectPropertyElementMain
            address = Address(0x644F7574, 0x676C6F62, 0)

            def get():
                device, size = ctypes.c_uint32(0), ctypes.c_uint32(4)
                if fn(1, ctypes.byref(address), 0, None, ctypes.byref(size), ctypes.byref(device)) != 0:
                    return None
                return int(device.value) or None
        except Exception:
            get = None
    _COREAUDIO.append(get)
    return get


class Speaker:
    def __init__(self, *, headless=False, voice_library=None, preview_only=False, kokoro_preview_voice=None):
        self.c = cfg()
        self.spool_reader = SpoolReader()
        if voice_library is None:
            from voices import VoiceLibrary
            root = self.c.get("hub_directory", ".hearwire") if self.c.get("hub_serve") else ".hearwire"
            try:
                voice_library = VoiceLibrary(Path.home() / root, checkout=Path(HERE), warn=log)
            except (OSError, ValueError) as exc:
                log(f"voice: catalog unavailable {exc!r}; using legacy voice configuration")
        self.voice_library = voice_library
        self._states = collections.OrderedDict()
        self.preview_only = preview_only
        import numpy as np
        self.np = np
        if not headless:
            import sounddevice
            self.sd = sounddevice
            self._out_id = self._default_out_id()   # the device PortAudio just enumerated
        import speakability
        self.spk = speakability
        if not headless:
            self.duck = Ducker(self.c["duck_factor"])
        self.mix = sound_mix.Watcher(HERE, self.c)   # Settings > Sound mix, followed without a restart
        self._voice_gain = None
        self.stream = None
        self.pause = np.zeros(int(SR * self.c["sentence_pause_ms"] / 1000), dtype=np.float32)
        self.tone_sos = tone_sos(self.c)
        self.synth_lock = threading.Lock()   # one synthesis at a time: see _synth_piece
        self.last_session = None             # thread of the last job spoken (S4)
        self.answered = {}                   # (session, message_id) -> until: replies the user answered mid-line
        self._names = collections.OrderedDict()   # spoken thread names, by label
        self._cue_file = None if preview_only else self._load_cue_file()    # (audio, lead) or None: the user's own switch cue
        # a stereo cue needs a stereo stream; speech is then written to both ears alike
        self.out_channels = 2 if self._cue_file is not None and self._cue_file[0].ndim == 2 else 1
        self._tail = None                         # the decaying end of a file cue, mixed under what follows
        t0 = time.perf_counter()
        self.engine = None
        if kokoro_preview_voice is not None:
            self.c.update(voice=kokoro_preview_voice, lang="en-us")
        elif preview_only or self.c["engine"] == "pocket":
            try:
                self._load_pocket()
            except Exception as e:
                if preview_only:
                    raise
                log(f"pocket: load failed {e!r}; falling back to kokoro")
        if self.engine is None:
            self._load_kokoro()
        t1 = time.perf_counter()
        if preview_only:
            return  # the first explicit preview exercises the model
        for _ in self._synth_stream("Ready."):   # first inference is slow; pay it now
            pass
        if self.tone_sos is not None:
            # The tone filter imports scipy.signal on first use: about 0.9 s when measured,
            # otherwise paid before the first word of the first line after every start.
            Tone(self.tone_sos)(np.zeros(8, dtype=np.float32))
        log(f"ready: {self.engine} loaded in {t1-t0:.2f}s warmup {time.perf_counter()-t1:.2f}s "
            f"voice={self.c['pocket_voice'] if self.engine == 'pocket' else self.c['voice']} "
            f"temp={self.c.get('pocket_temperature', 0.7) if self.engine == 'pocket' else '-'} "
            f"tone={'on' if self.tone_sos is not None else 'off'} "
            f"out_gain={float(self.c.get('output_gain_db', 0.0)):+.1f}dB "
            f"out={'phone' if headless else self._out_name()!r}"
            + (f" pocket={self._pocket_version()} gain={float(self.c.get('pocket_gain_db', 0.0)):+.1f}dB"
               if self.engine == "pocket" else ""))

    @staticmethod
    def _pocket_version():
        try:
            import importlib.metadata as md
            return md.version("pocket-tts")
        except Exception:
            return "?"

    def _load_pocket(self):
        if not self.preview_only:
            path = Path(HERE) / self.c["pocket_voice"]
            if self.voice_library is not None:
                path = self.voice_library.configured_state_path(path)
            elif path.resolve() == (Path(HERE) / DEFAULTS["pocket_voice"]).resolve():
                raise ValueError("Bella requires a verified voice catalog")
            if not path.is_file():
                raise FileNotFoundError(path)
        self._init_pocket_model()
        if not self.preview_only:
            self.pocket_state = self.pocket.get_state_for_audio_prompt(path)
        self.engine = "pocket"

    def _init_pocket_model(self):
        if getattr(self, "_pocket_load_error", None):
            raise RuntimeError(self._pocket_load_error)
        try:
            self.pocket = self._load_pocket_model()
        except Exception as exc:
            self._pocket_load_error = f"Pocket model failed to load ({type(exc).__name__})"
            raise

    def _load_pocket_model(self):
        import torch
        from pocket_english import load_english_model
        self.pocket_gain = 10 ** (float(self.c.get("pocket_gain_db", 0.0)) / 20)
        torch.set_num_threads(int(self.c["pocket_threads"]))
        model = load_english_model(temp=float(self.c.get("pocket_temperature", 0.7)))
        if getattr(model, "sample_rate", SR) != SR:
            raise RuntimeError(f"pocket sample rate {model.sample_rate} != {SR}")
        return model

    def _load_kokoro(self):
        self.kokoro = self._kokoro_engine()
        self.engine = "kokoro"

    @staticmethod
    def _kokoro_engine():
        import onnxruntime
        from kokoro_onnx import Kokoro
        from kokoro_onnx.session import resolve_providers

        options = onnxruntime.SessionOptions()
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        options.add_session_config_entry("session.inter_op.allow_spinning", "0")
        session = onnxruntime.InferenceSession(MODEL, sess_options=options, providers=resolve_providers())
        return Kokoro.from_session(session, VOICES)

    def _load_cue_file(self):
        """The cue named by switch_cue_file, or None (then the generated style is used)."""
        name = self.c.get("switch_cue_file")
        if not name or not self.c.get("switch_cue", True):
            return None
        path = name if os.path.isabs(str(name)) else os.path.join(HERE, str(name))
        try:
            audio, lead = load_cue_file(path, self.c.get("switch_cue_gain", 0.10))
        except Exception as e:
            log(f"cue: {name} unusable ({e!r}); using the generated {self.c.get('switch_cue_style', 'two-note')!r} cue")
            return None
        log(f"cue: {name} {len(audio) / SR:.2f}s {'stereo' if audio.ndim == 2 else 'mono'} "
            f"peak={float(self.np.max(self.np.abs(audio))):.2f}; the name starts {lead / SR:.2f}s in")
        return audio, lead

    # -- audio device
    def _default_out_id(self):
        """Windows default render endpoint id, or None. Never raises. Asked of the device
        enumerator directly: about 1 ms. pycaw's GetSpeakers() wrapper returns the same id
        but took 55-280 ms when measured, too slow for a check that runs
        before every burst; it stays as the fallback."""
        try:
            import comtypes
            from pycaw.constants import CLSID_MMDeviceEnumerator
            from pycaw.pycaw import IMMDeviceEnumerator
            enum = comtypes.CoCreateInstance(CLSID_MMDeviceEnumerator, IMMDeviceEnumerator,
                                             comtypes.CLSCTX_INPROC_SERVER)
            return enum.GetDefaultAudioEndpoint(0, 1).GetId()      # eRender, eMultimedia
        except Exception:
            pass
        try:
            from pycaw.pycaw import AudioUtilities
            return AudioUtilities.GetSpeakers().id
        except Exception:
            return None

    def _follow_default(self):
        """PortAudio keeps the device list from its initialisation, so after the
        Windows default output changes (headphones, remote desktop) a new stream
        would still open on the old device. Re-initialise only on a real change:
        it costs time on Windows."""
        try:
            new = self._default_out_id()
        except Exception:
            new = None
        if new and self._out_id and new != self._out_id:
            log("audio: default output changed, reinitialising")
            try:
                self._reinit_portaudio()
            except Exception as e:
                log(f"audio: reinitialise failed {e!r}")
        if new:
            self._out_id = new

    def _open(self, private=False):
        if private:
            self._close()
        if self.stream is not None and self.__dict__.pop("_warm_until", None) is not None:
            # A warm stream from the last line (speaker_warm_stream): reuse it unless the
            # default output moved meanwhile, which must reopen on the new device.
            if self._default_moved():
                log("out: default device changed while warm; reopening")
                self._close()
            else:
                self._warm_resume = True      # its first write reports the idle underflow
        if self.stream is None:
            if private:
                self._reinit_portaudio()  # inspect a fresh endpoint list before pinning the stream
            elif MACOS:
                self._mac_follow_default()
            else:
                self._follow_default()
            dev, extra = self._pinned_out(), {}
            if private:
                dev = desktop_policy.private_output(self.sd, dev)
            if dev is not None and self.sd.query_devices(dev)["hostapi"] == self._wasapi():
                extra["extra_settings"] = self.sd.WasapiSettings(auto_convert=True)   # shared mode runs at the device rate
            if WINDOWS and not MACOS:
                name = self.sd.query_devices(dev)["name"]
                if name != getattr(self, "_last_output", None):
                    mode = "follow" if audio_route.follows(self.c, "output_device") else self.c.get("output_device") or "default"
                    log(f"out: Bella -> {name!r} ({mode})")
                    self._last_output = name
            try:
                stream = self.sd.OutputStream(samplerate=SR, channels=getattr(self, "out_channels", 1),
                                              dtype="float32", device=dev, **extra)
            except Exception:
                self._mac_out_id = None       # the next open re-reads the device list
                raise
            try:
                stream.start()
            except Exception:
                self._mac_out_id = None
                try:
                    stream.close()
                except Exception:
                    pass
                raise
            self.stream = stream
            if WINDOWS and not MACOS:
                from bgfx import sync_bella_on_open

                self._bgfx_endpoints = sync_bella_on_open(name, getattr(self, "_bgfx_endpoints", None))

    def _duck_hold(self):
        """Lower the background once: bgfx owns it while its filter is live, the ducker otherwise."""
        self._muffle_mix = None
        mixes = getattr(self, "mix", None)
        cur_mix = None
        live = WINDOWS and not MACOS and audio_route.live()
        if mixes is not None:
            cur_mix = mixes.current()
            factor = sound_mix.duck_factor(cur_mix, self.c, live)
            if factor is None:
                return
            self.duck.factor = max(0.0, min(1.0, factor))
        self.duck.hold()
        if WINDOWS and not MACOS and not live and cur_mix is not None and cur_mix.muffle > 0 and getattr(self.duck, "held", None):
            # Started by _start_muffle() only once our output stream is open: _open() may
            # re-initialise PortAudio, which must never happen under a live win_tap stream.
            self._muffle_mix = cur_mix

    def _start_muffle(self):
        """Start the driverless Windows muffle for the mix recorded by _duck_hold(), after _open()."""
        cur_mix = getattr(self, "_muffle_mix", None)
        if cur_mix is None or not getattr(self.duck, "held", None):
            return
        try:
            import win_tap

            if win_tap.supported(self.c):
                if getattr(self.duck, "_muffler", None) is None:
                    self.duck._muffler = win_tap.WinTapMuffler(HERE, log)
                out_idx = self._pinned_out(refresh=False)
                self.duck._muffler.start(self.duck, cur_mix, self.c, out_device=out_idx)
        except Exception as exc:
            log(f"win_tap: start failed {exc!r}; continuing with plain duck")

    def _voice_level(self, a):
        """Bella's volume from the sound mix, ramped across the chunk when it changes."""
        mixes = getattr(self, "mix", None)
        if mixes is None:
            return a
        gain = sound_mix.voice_gain(mixes.current())
        if MACOS:
            gain = self._mac_draft_gain(gain)
        last = gain if self._voice_gain is None else self._voice_gain
        self._voice_gain = gain
        if gain == 1.0 and last == 1.0 or not len(a):
            return a
        if last == gain:
            return (a * self.np.float32(gain)).astype(self.np.float32)
        ramp = self.np.linspace(last, gain, len(a), dtype=self.np.float32)
        return (a * (ramp[:, None] if a.ndim == 2 else ramp)).astype(self.np.float32)

    def _mac_draft_gain(self, gain):
        """The Mac app's unsaved Settings slider (sound-mix.draft.json, a short lease), heard while it
        moves. sound_settings.py reads it by the same rules as hearwire-tap (tools/mac-tap/sound.swift).
        Without a live draft the saved mix above stands; a bad file never costs the line."""
        try:
            settings = getattr(self, "_sound_settings", None)
            if settings is None:
                from sound_settings import SoundSettings
                settings = self._sound_settings = SoundSettings(getattr(self.mix, "root", HERE))
            overrides = settings.overrides()
            volume = overrides.get("voice_volume")
            if overrides.get("source") == "draft" and volume is not None:
                return (volume / 100) ** 2
        except Exception:
            pass
        return gain

    @contextlib.contextmanager
    def _playback_attempt(self):
        parent = getattr(self, "_skip_attempt", None)
        self._skip_attempt = uuid.uuid4().hex
        self._audio_started = False
        # Hide the parent while an inline notification prepares its own output.
        if parent:
            with contextlib.suppress(OSError):
                publish_attempt(SKIP, None)
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                publish_attempt(SKIP, None)
            self._skip_attempt = parent
            self._audio_started = False  # Republish the parent only when it writes again.

    def _write(self, a):
        """stream.write, with any failure (device gone, driver error) raised as AudioDown."""
        try:
            if getattr(self, "out_channels", 1) == 2 and getattr(a, "ndim", 1) == 1:
                a = self.np.repeat(a[:, None], 2, axis=1)       # speech: the same in both ears
            tail = getattr(self, "_tail", None)
            if tail is not None:                                # a file cue's decay sounds under what follows
                n = min(len(tail), len(a))
                a = a.copy()                                    # never touch a cached array (name, pause)
                a[:n] += tail[:n]
                self._tail = tail[n:] if n < len(tail) else None
            a = self._voice_level(a)
            if not getattr(self, "_audio_started", False):
                take_skip(SKIP, playing=False)  # Discard requests left over while idle.
                self._audio_started = True
                if getattr(self, "_skip_attempt", None):
                    with contextlib.suppress(OSError):
                        publish_attempt(SKIP, self._skip_attempt)
            meter = getattr(self, "_playback_meter", None)
            if meter is not None:
                under = meter.write(self.stream, a)
            else:
                under = self.stream.write(a)
            if len(a):
                self._last_out = a[-1]        # where a fast fade on a cut starts from
            if self.__dict__.pop("_warm_resume", False):
                return False                  # a warm stream idled on silence: not an underrun of this line
            return under
        except Exception as e:
            self._tail = None
            self._clear_meter()
            raise AudioDown(e)

    def _reinit_portaudio(self):
        """PortAudio pins its device list at initialisation; re-initialising picks up
        the current Windows default output. Only call with no stream open."""
        duck = getattr(self, "duck", None)
        muffler = getattr(duck, "_muffler", None)
        if muffler is not None:
            # The win_tap worker owns a PortAudio stream of its own: stop it (back to plain
            # duck) before PortAudio is torn down under it.
            try:
                muffler.abandon(duck)
            except Exception as e:
                log(f"win_tap: abandon failed {e!r}")
        try:
            self.sd._terminate()
        except Exception as e:
            log(f"audio: terminate failed {e!r}")
        self.sd._initialize()

    def _wasapi(self):
        try:
            for k, h in enumerate(self.sd.query_hostapis()):
                if "WASAPI" in h["name"]:
                    return k
        except Exception:
            pass
        return None

    def _find_out(self, want):
        """WASAPI first: its devices are endpoints with fixed ids. MME numbers its devices by position,
        and that order changes whenever the Windows default changes, so a stale PortAudio list then
        maps an MME index to another device (Bella would play on the wrong speakers after
        bgfx.py switched the default twice between two of her lines)."""
        devs = self.sd.query_devices()
        for ha in (self._wasapi(), self.sd.default.hostapi):
            if ha is None:
                continue
            for i, d in enumerate(devs):
                if d["hostapi"] == ha and d["max_output_channels"] > 0 and want in d["name"].lower():
                    return i
        return None

    def _pinned_out(self, refresh=True):
        """config `output_device` (a name substring): speak on that device instead of the Windows
        default. bgfx.py makes a virtual cable the default so it can filter every other app; Bella
        must bypass it. Absent device -> the default, after one refresh of PortAudio's pinned list
        (it never notices a device that was plugged in after init)."""
        if WINDOWS and not MACOS:
            return audio_route.resolve_output(self.sd, self.c, self._reinit_portaudio if refresh else None, log)
        want = str(self.c.get("output_device") or "").strip().lower()
        if not want:
            return None
        try:
            i = self._find_out(want)
            if i is None and refresh:          # only with no stream open
                self._reinit_portaudio()
                i = self._find_out(want)
            return i
        except Exception as e:
            log(f"out: output_device lookup failed {e!r}")
            return None

    def _out_name(self):
        try:
            i = self._pinned_out(refresh=False)
            return self.sd.query_devices(i)["name"] if i is not None else self.sd.query_devices(kind="output")["name"]
        except Exception:
            return "?"

    def _recover(self, err, attempt):
        """Abort, re-initialise PortAudio and reopen with backoff. True = reopened,
        False = still down, None = a stop/barge/flush flag arrived meanwhile."""
        log(f"audio: write failed {err!r}; recovering (attempt {attempt})")
        t0 = time.time()
        self._abort()
        for delay in BACKOFF_S:
            end = time.time() + delay
            while time.time() < end:
                if _flagged():
                    return None
                time.sleep(min(0.05, max(0.0, end - time.time())))
            if _flagged():
                return None
            try:
                self._reinit_portaudio()
                self._out_id = self._default_out_id() or self._out_id   # fresh list = current default
                if MACOS:
                    self._mac_out_id = None      # re-read on this reopen as well (as before)
                self._open()
            except Exception:
                self._abort()
                continue
            log(f"audio: recovered on {self._out_name()} after {time.time() - t0:.1f}s")
            return True
        return False

    def _refresh_default_device(self):
        """macOS: PortAudio pins the device list at init, so a Bluetooth speaker or headphones
        picked after the service started would never be heard (replies would play on the
        internal speakers while the system default was a Bluetooth speaker). Re-initialising
        between utterances (stream closed) makes each one open the current system default."""
        try:
            before = self.sd.query_devices(kind="output")["name"]
            self.sd._terminate()
            self.sd._initialize()
            after = self.sd.query_devices(kind="output")["name"]
            if after != before:
                log(f"out: default device changed {before!r} -> {after!r}")
        except Exception as e:
            log(f"out: device refresh failed {e!r}")

    def _mac_follow_default(self):
        """macOS before an open. Re-initialising PortAudio costs 30-150 ms, so it happens only
        when CoreAudio's default output device id changed since the last open, after an open
        error, or on every open when that id cannot be read (the old behaviour)."""
        current = self._mac_default_out_id()
        known = self.__dict__.get("_mac_out_id")
        if current is None or known is None or current != known:
            self._refresh_default_device()
        self._mac_out_id = current

    @staticmethod
    def _mac_default_out_id():
        """CoreAudio's default output AudioDeviceID (about a microsecond), or None."""
        get = _coreaudio_default_getter()
        if get is None:
            return None
        try:
            return get()
        except Exception:
            return None

    def _default_moved(self):
        """Cheap check before reusing a warm stream: did the system default output change?"""
        try:
            if MACOS:
                current = self._mac_default_out_id()
                return current is None or current != self.__dict__.get("_mac_out_id")
            if WINDOWS:
                new = self._default_out_id()
                return bool(new and self._out_id and new != self._out_id)
        except Exception:
            return True
        return False

    def _warm_enabled(self):
        return bool(self.c.get("speaker_warm_stream", False)) and not self.__dict__.get("_warm_off")

    def _park_stream(self, ttl=None):
        """speaker_warm_stream: the queue drained and the duck is released, but the stream stays
        open for `ttl` seconds so a next line skips the open. The duck release has already waited
        out the device buffer (duck_release_ms >> output latency), so the lines are drained."""
        if self.stream is None:
            return
        self._tail = None
        self._clear_meter()
        desktop_receipt.remember_drain(self.__dict__.pop("_wake_lines", ()))
        ttl = float(self.c.get("speaker_warm_ttl_s", 8.0)) if ttl is None else ttl
        self._warm_until = time.time() + max(0.0, ttl)

    def _warm_expired(self, now):
        until = self.__dict__.get("_warm_until")
        return until is not None and now >= until

    # -- interrupts (T0-7)
    def start_interrupt_watch(self):
        """Start the control-file watcher (run() does this). Without it every check reads the files."""
        if not self.c.get("interrupt_watch", True) or self.__dict__.get("_interrupts") is not None:
            return self.__dict__.get("_interrupts")
        watch = InterruptWatch((BARGE, FLUSH, SKIP, HOLD, STOPFLAG))
        if watch.alive():
            self._interrupts = watch
            log("interrupts: watching the control directory")
        else:
            log("interrupts: no file watcher here; reading the control files per block")
        return self.__dict__.get("_interrupts")

    def _interrupts_live(self):
        watch = self.__dict__.get("_interrupts")
        return watch is not None and watch.alive()

    def _controls_dirty(self):
        """Should the control files be read now? Always, unless the watcher runs and saw nothing."""
        watch = self.__dict__.get("_interrupts")
        return True if watch is None else watch.dirty()

    def _cut(self):
        """Stop the sound now. With the watcher on and a short device buffer, end on a 6 ms
        fade from the last sample and drain it (at most ~30 ms) instead of a hard abort, so a
        cut does not click; any other case aborts at once, as before."""
        stream = self.stream
        last = self.__dict__.pop("_last_out", None)
        latency = getattr(stream, "latency", None) if stream is not None else None
        if (stream is not None and last is not None and self._interrupts_live()
                and isinstance(latency, (int, float)) and 0 < latency <= FADE_MAX_LATENCY_S):
            try:
                n = max(2, int(SR * FADE_S))
                ramp = self.np.linspace(1.0, 0.0, n, dtype=self.np.float32)
                last = self.np.asarray(last, dtype=self.np.float32)
                fade = ramp[:, None] * last[None, :] if last.ndim == 1 else ramp * last
                self._clear_meter()
                stream.write(fade.astype(self.np.float32))
                self._close()            # stop() drains the fade (bounded by the short buffer)
                return
            except Exception:
                pass
        self._abort()

    @staticmethod
    def _playback_line(job):
        return job.get("_policy_line") or job.get("reply_line") or job.get("playback_id")

    def _wake_offer(self, job):
        line = self._playback_line(job)
        if isinstance(line, str) and desktop_receipt.GROUP_ID.fullmatch(line):
            self.__dict__.setdefault("_wake_lines", collections.deque(maxlen=64)).append(line)

    def _clear_meter(self):
        meter = getattr(self, "_playback_meter", None)
        if meter is not None:
            meter.clear()

    def _close(self):
        self._tail = None       # a cue tail never carries over to the next burst
        for attr in ("_warm_until", "_warm_resume", "_last_out"):
            self.__dict__.pop(attr, None)
        stream, self.stream = self.stream, None
        lines = self.__dict__.pop("_wake_lines", ())
        if stream is None:
            return False
        drained = False
        try:
            stream.stop()
            drained = True
        except Exception:
            pass
        try:
            stream.close()
        except Exception:
            return False
        finally:
            self._clear_meter()
        if drained:
            desktop_receipt.remember_drain(lines)
        return drained

    def _abort(self):
        """Cut immediately. stop() drains whatever portaudio has already buffered
        -- fine at the end of a turn, wrong when the user is mid-sentence."""
        self._clear_meter()
        if self.stream is not None:
            try:
                self.stream.abort()
            except Exception:
                pass
        self._close()

    # -- synthesis: a generator of float32 chunks per sentence (pocket streams
    #    sub-sentence chunks; kokoro yields the sentence whole)
    def _job_voice(self, job, *, announcement=False):
        library = getattr(self, "voice_library", None)
        if library is None or (self.engine != "pocket" and self.c.get("engine") != "pocket"):
            return "bella"
        try:
            return library.resolve(job, announcement=announcement,
                                   announce_agent=self.c.get("switch_name_agent_voice", True))
        except Exception as exc:
            log(f"voice: selection unavailable {exc!r}; using Bella")
            return "bella"

    def _voice_state(self, name):
        # Called under synth_lock. Bella's resident legacy state is separate.
        entry = self.voice_library.entry(name)
        # Private voices can be re-exported or gain-adjusted under the same name.
        revision = (entry.get("sha256"), entry.get("gain_db"))
        if name in self._states and self._states[name][0] == revision:
            self._states.move_to_end(name)
            return self._states[name][1:]
        path = self.voice_library.state_path(name, download=False)
        if not hasattr(self, "pocket"):
            self._init_pocket_model()
        state = self.pocket.get_state_for_audio_prompt(path)
        trim = entry.get("gain_db")
        gain = self.pocket_gain if trim is None else 10 ** (float(trim) / 20)
        self._states[name] = revision, state, gain
        if len(self._states) > 4:
            self._states.popitem(last=False)
        return state, gain

    def _pocket_stream(self, sentence, state, gain):
        for chunk in self.pocket.generate_audio_stream(state, sentence):
            a = chunk.detach().cpu().numpy() if hasattr(chunk, "detach") else self.np.asarray(chunk)
            a = a.reshape(-1).astype(self.np.float32)
            yield a * self.np.float32(gain) if gain != 1.0 else a

    def _selected_stream(self, sentence, voice, strict):
        started = False
        try:
            for chunk in self._pocket_stream(sentence, *self._voice_state(voice)):
                started |= len(chunk) > 0
                self._render_voice = voice
                yield chunk
        except Exception as exc:
            self._states.pop(voice, None)
            if strict:
                raise
            if started:
                log(f"voice: {voice} stopped mid-piece {type(exc).__name__}")
                return
            log(f"voice: {voice} failed {type(exc).__name__}; using Bella")
            yield from self._synth_stream(sentence)

    def _synth_stream(self, sentence):
        if self.engine == "pocket":
            try:
                configured = getattr(self, "c", {}).get("pocket_voice")
                self._render_voice = "bella" if configured == DEFAULTS["pocket_voice"] else ""
                yield from self._pocket_stream(sentence, self.pocket_state, getattr(self, "pocket_gain", 1.0))
                return
            except Exception as e:
                log(f"pocket: synth failed {type(e).__name__}; kokoro for this piece")
                if not hasattr(self, "kokoro"):
                    self.kokoro = self._kokoro_engine()
        a = self._synth(sentence)
        if a is not None:
            self._render_voice = getattr(self, "c", {}).get("voice", "")
            yield a

    def _synth(self, sentence):
        try:
            a, sr = self.kokoro.create(sentence, voice=self.c["voice"], speed=self.c["speed"],
                                       lang=self.c["lang"])
            return a.astype(self.np.float32)
        except Exception as e:
            # kokoro-onnx's known IndexError zone: retry on halves, then give up on this piece
            if len(sentence) > 40:
                mid = sentence.rfind(" ", 0, len(sentence) // 2 + 20)
                if mid > 0:
                    log(f"synth: retry split after {type(e).__name__}")
                    parts = [self._synth(sentence[:mid]), self._synth(sentence[mid:].strip())]
                    parts = [p for p in parts if p is not None]
                    return self.np.concatenate(parts) if parts else None
            self._synth_losses = getattr(self, "_synth_losses", 0) + 1
            log(f"synth: FAILED {type(e).__name__} chars={len(sentence)}")
            return None

    def _pieces(self, text, kind, lang="en"):
        clean = self.spk.phrase(text, lang=lang) if kind == "notify" else self.spk.speakable(text, lang=lang)
        clean = self.spk.transport_safe(clean, lang=lang)
        # Short consecutive sentences are synthesized together (up to
        # piece_target_chars): Pocket pads inputs under five words and resets
        # its prosody per call, so one-line list items read alone come out
        # clipped and flat. Stop/flush are still honoured at piece boundaries.
        group = getattr(self.spk, "group_sentences", None)
        sents = self.spk.sentences(clean)
        if group is None:
            return sents
        return group(sents, target=language_budget(int(self.c.get("piece_target_chars", 160)), lang),
                     max_len=language_budget(int(self.c["max_sentence_chars"]), lang))

    @staticmethod
    def _kokoro_first_split(piece):
        words = list(re.finditer(r"\S+", piece))
        for index in range(3, min(8, len(words) - 3) + 1):
            if (words[index - 1].group().endswith((",", ";", ":", ".", "!", "?", "—"))
                    or words[index].group().casefold() in {"and", "but", "so", "because", "while"}):
                at = words[index].start()
                return piece[:at].rstrip(), piece[at:]
        if len(words) >= 13:
            at = words[7].start()
            return piece[:at].rstrip(), piece[at:]
        return None

    def _kokoro_lead(self, parts, cancel):
        for index, part in enumerate(parts):
            if cancel is not None and cancel.is_set():
                return
            audio = self._synth(part)
            if audio is None:
                continue
            # Join at silence without inserting a second sentence pause.
            frames = min(len(audio), SR // 200)
            if frames > 1:
                ramp = self.np.linspace(0, 1, frames, dtype=self.np.float32)
                if index == 0:
                    audio[-frames:] *= ramp[::-1]
                else:
                    audio[:frames] *= ramp
            self._render_voice = getattr(self, "c", {}).get("voice", "")
            yield audio

    def _synth_piece(self, piece, cancel=None, *, voice="bella", strict=False, lang="en",
                     first_piece=False):
        """Chunks of one piece with the engine lock held throughout. The model is not
        re-entrant and two syntheses at once only slow each other down, so the producer
        and _speak_inline take turns per piece. Callers wrap this in contextlib.closing:
        an abandoned generator (exception, early stop) would otherwise keep the lock
        until garbage collection."""
        with self.synth_lock:
            self._render_voice = ""
            if lang != "en":         # a language pack voice; selected voices are English
                chunks = synthesize(piece, lang, self.c["speed"])
            elif strict or voice != "bella":
                chunks = self._selected_stream(piece, voice, strict)
            else:
                parts = self._kokoro_first_split(piece) if first_piece and self.engine == "kokoro" else None
                chunks = self._kokoro_lead(parts, cancel) if parts else self._synth_stream(piece)
            try:
                for a in chunks:
                    if cancel is not None and cancel.is_set():
                        return
                    yield a
            finally:
                chunks.close()

    def _playback_chunks(self, piece, cancel=None, cache=False, **options):
        # Whole-sentence engines can yield seconds of PCM at once. Return to the
        # playback controls between 40 ms writes (20 ms while the interrupt watcher
        # runs), including for inline notices.
        block = INTERRUPT_SLICE if self._interrupts_live() else SR // 25
        source = self._cached_chunks(piece, cancel, **options) if cache else self._synth_piece(piece, cancel, **options)
        with contextlib.closing(source) as chunks:
            for audio in chunks:
                if len(audio) <= block:
                    yield audio
                    continue
                for start in range(0, len(audio), block):
                    if cancel is not None and cancel.is_set():
                        return
                    yield audio[start:start + block]

    # -- PCM cache for fixed speech (T0-10)
    def _pcm_cache(self):
        if not self.c.get("pcm_cache_enabled", False):
            return None
        store = self.__dict__.get("_pcm")
        if store is None:
            with _PCM_LOCK:
                store = self.__dict__.get("_pcm")
                if store is None:
                    from pcm_cache import PcmCache
                    store = self._pcm = PcmCache(
                        PCM_CACHE_DIR, max_bytes=float(self.c.get("pcm_cache_max_mb", 32)) * 2**20, log=log)
        return store

    def _pcm_version(self):
        version = self.__dict__.get("_pocket_ver")
        if version is None:
            version = self._pocket_ver = self._pocket_version()
        return version

    def _cache_voice_key(self, voice, lang):
        """Everything that changes how a cached line would sound, or None (not cacheable)."""
        if lang != "en":
            return None             # language-pack voices carry no identity to key on
        c = self.c
        if voice != "bella":
            library = getattr(self, "voice_library", None)
            if library is None:
                return None
            entry = library.entry(voice)
            return ["library", voice, entry.get("sha256"), entry.get("gain_db"), self._pcm_version()]
        if self.engine == "pocket":
            return ["pocket", c.get("pocket_voice"), c.get("pocket_gain_db", 0.0),
                    c.get("pocket_temperature", 0.7), self._pcm_version()]
        if self.engine == "kokoro":
            return ["kokoro", c.get("voice"), c.get("lang")]
        return None

    def _expected_render(self, voice):
        """The `_render_voice` a synthesis of `voice` reports when nothing fell back."""
        if voice != "bella":
            return voice
        if self.engine == "pocket":
            return "bella" if self.c.get("pocket_voice") == DEFAULTS["pocket_voice"] else ""
        return self.c.get("voice", "")

    def _cacheable(self, job, piece, lang):
        """Fixed speech only: notices, permission lines, confirmation/progress templates; short."""
        if not self.c.get("pcm_cache_enabled", False) or lang != "en":
            return False
        if len(piece) > int(self.c.get("pcm_cache_max_chars", 120)):
            return False
        return (job.get("kind") == "notify" or job.get("index") == "notice"
                or job.get("_policy_priority") in ("permission", "question")
                or job.get("_progress_kind") in ("opening", "needs"))

    def _cached_chunks(self, piece, cancel=None, *, voice="bella", lang="en", strict=False, **options):
        """_synth_piece, served from the PCM cache when it holds this line. A hit never takes the
        engine lock. A miss is synthesized as usual and kept only when it completed in the
        requested voice (no cancel, no fallback, no lost piece)."""
        store, key = None, None
        if not strict:
            try:
                store = self._pcm_cache()
                identity = self._cache_voice_key(voice, lang) if store is not None else None
                if identity is not None:
                    from pcm_cache import cache_key
                    key = cache_key("piece", identity, piece, self.c.get("speed", 1.0), SR)
            except Exception as exc:
                log(f"pcm cache: skipped {type(exc).__name__}")
                store = key = None
        if key is not None:
            hit = store.get(key)
            if hit is not None:
                self._render_voice = self._expected_render(voice)
                yield hit
                return
        parts, losses = [], getattr(self, "_synth_losses", 0)
        with contextlib.closing(self._synth_piece(piece, cancel, voice=voice, lang=lang, strict=strict,
                                                  **options)) as chunks:
            for a in chunks:
                parts.append(a)
                yield a
        if (key is not None and parts and not (cancel is not None and cancel.is_set())
                and losses == getattr(self, "_synth_losses", 0)
                and getattr(self, "_render_voice", "") == self._expected_render(voice)):
            try:
                store.put(key, self.np.concatenate(parts))
            except Exception as exc:
                log(f"pcm cache: not kept {type(exc).__name__}")

    @staticmethod
    def _reap(producer, q, timeout=0.05):
        """Drop a cancelled producer's leftovers without holding up the next job. A producer still
        inside the engine (a Kokoro sentence cannot be interrupted) is joined on a daemon thread;
        the engine lock already keeps it from overlapping the next synthesis."""
        def drain():
            while True:
                try:
                    q.get_nowait()
                except queue.Empty:
                    break

        producer.join(timeout)
        if not producer.is_alive():
            drain()
            return

        def later():
            producer.join(5.0)
            if producer.is_alive():
                log("synth: producer still busy after cancel; the engine lock keeps it from overlapping")
            drain()

        threading.Thread(target=later, name="hearwire-reap", daemon=True).start()

    # -- one job: producer thread synthesizes ahead, main thread streams
    def speak(self, job, name=None):
        """Speak one job. Return False when the service should pause and retry."""
        box = dict(stamps=dict(speaker_picked=time.time()))
        try:
            return self._speak(job, name, box)
        finally:
            self._record_timing(job, box)

    def _record_timing(self, job, box):
        """One privacy-safe timing record per relayed or progress line. Never raises."""
        try:
            if not (job.get("_policy_line") or "_progress_key" in job):
                return
            st = box.get("st") or {}
            stamps = voice_timing.clean(job.get("_timing"))
            stamps.update(box["stamps"])
            stamps.update(st.get("stamps", {}))
            if type(job.get("ts")) in (int, float):
                stamps["speaker_enqueued"] = job["ts"]
            stamps["finished"] = time.time()
            if "_progress_key" in job:
                kind = job.get("_progress_kind") if job.get("_progress_kind") in ("opening", "needs") else "speech"
            else:
                kind = "final" if final_reply(job) else "speech"
            turn = None
            if "_progress_key" in job:
                turn = voice_timing.turn_key(job.get("session"), job.get("_progress_turn_at"))
            if "outcome" in box:
                outcome = box["outcome"]
            elif st.get("superseded"):
                outcome = "superseded"
            elif st.get("obsolete"):
                outcome = "obsolete"
            elif st.get("yielded"):
                outcome = "yielded"
            elif st.get("skipped"):
                outcome = "skipped"
            elif st.get("complete"):
                outcome = "played"
            elif st.get("stamps", {}).get("first_task_write"):
                outcome = "partial"
            else:
                outcome = "failed"
            announce = st.get("announced") or ("skipped-addressed" if addressed_opening(job) else "none")
            voice_timing.record(os.path.dirname(LOG), kind, stamps, turn=turn, outcome=outcome, announce=announce,
                                underruns=st.get("under", 0), repeat_trimmed=box.get("trimmed", 0),
                                chars=len(job.get("text", "")))
        except Exception:
            pass

    def _superseded(self, job):
        """A final reply from the same thread, at or after this turn began, already played or is
        waiting: give the confirmed result the floor instead of the opening."""
        session, turn_at = job.get("session"), job.get("_progress_turn_at")
        if "_progress_key" not in job or not session or type(turn_at) not in (int, float):
            return False
        if getattr(self, "_finals", {}).get(session, 0) >= turn_at:
            return True
        for name in _pending():
            if name.startswith("2-"):
                continue  # other progress lines
            other = _peek(name)
            if (other and other.get("session") == session and final_reply(other)
                    and type(other.get("ts")) in (int, float) and other["ts"] >= turn_at):
                return True
        return False

    def _owner_opening(self, names):
        """The queued opening of the turn the owner just started in a followed thread, while it is
        still current: (name, job), else None. Only the hub marks openings, only for the addressed
        thread, and the origin offers one only for a run the owner started."""
        for name in names:
            if not name.startswith("2-"):
                continue
            job = _peek(name)
            if (job and addressed_opening(job) and job.get("session") and job.get("kind", "speak") == "speak"
                    and type(job.get("_progress_turn_at")) in (int, float)
                    and not desktop_policy.progress_obsolete(SPOOL, job) and not self._superseded(job)):
                return name, job
            break  # An earlier progress item, including a needs-input cue, keeps its place.
        return None

    def _turn_floor(self, names, current=None, rest=()):
        """When the owner starts a new turn in the thread that is speaking, its opening may go
        before what is left of that thread's earlier reply: (opening name, earlier names to leave
        to the thread's history), else None.

        Every line ahead of the opening must be an ordinary part of an earlier turn's reply from
        the same thread. A notice, question, permission request or another thread's line keeps
        its place, and so does any part that holds a question. Only parts of a reply that already
        began playing are left unspoken; an earlier reply not yet heard at all follows the opening.
        Nothing is published as heard, so the hub keeps the reply, and the thread keeps its final."""
        if os.path.exists(OFF) or _holding() or os.path.exists(FLUSH) or os.path.exists(BARGE):
            return None
        if any(n.startswith("0-") for n in names):
            return None
        found = self._owner_opening(names)
        if not found:
            return None
        name, opening = found
        session, turn_at = opening["session"], opening["_progress_turn_at"]
        ahead = [n for n in names if n < name and n.startswith("1-")]
        jobs = {}
        for n in ahead:
            job = _peek(n)
            if job is None:
                return None     # unreadable: no guess about whose line it is
            jobs[n] = job
        heads = dict(getattr(self, "_started_heads", {}))
        for job in jobs.values():
            if job.get("part") == "head" and type(job.get("ts")) in (int, float) and job.get("message_id"):
                heads.setdefault((job.get("session"), job["message_id"]), (job["ts"], False))
        lines = list(jobs.values()) + ([current] if current is not None else [])
        for job in lines:
            if not _earlier_part(job, session, turn_at, heads):
                return None
        if current is not None and _needs_attention(" ".join(rest)):
            return None
        if any(_needs_attention(job.get("text", "")) for job in jobs.values()):
            return None
        leave = [n for n, job in jobs.items() if heads.get((session, job.get("message_id")), (0, False))[1]]
        return name, leave

    def _note_head(self, job):
        """Remember that this reply began playing, so its later parts can yield to a new turn."""
        if job.get("part") == "head" and job.get("message_id") and job.get("session") and type(job.get("ts")) in (int, float):
            heads = self.__dict__.setdefault("_started_heads", collections.OrderedDict())
            heads[(job["session"], job["message_id"])] = (job["ts"], True)
            while len(heads) > 64:
                heads.popitem(last=False)

    def _take_for_turn(self, names):
        """Pick the next job as the run loop does, letting the owner's new turn go first."""
        floor = self._turn_floor(names) if any(n.startswith("2-") for n in names) else None
        if floor:
            opening, leave = floor
            job = self.spool_reader.take(opening)
            if job is None:
                return self.spool_reader.take_next(n for n in names if n != opening)
            if leave:
                left = self.spool_reader.discard(leave)
                log(f"turn: the owner started a new turn; left {left} earlier part(s) of this thread's reply to its history")
            return opening, job
        return self.spool_reader.take_next(names)

    def _trim_repeat(self, job, pieces):
        """Drop a final's leading sentence only when it repeats, word for word (or as a pure
        future-intent stub echoing the active-intent opening), an opening of the same turn
        that played in full, and only when it holds no limit, negation, number or question.
        The final always keeps at least one sentence of its own."""
        heard = getattr(self, "_heard", {}).pop(job.get("session"), None) if final_reply(job) else None
        if not heard or len(pieces) < 2:
            return pieces, 0
        sentences, turn_at, at = heard
        if not (type(job.get("ts")) in (int, float) and job["ts"] >= turn_at and time.time() - at < 300):
            return pieces, 0
        if restatable(pieces[0]) and (_sentence_key(pieces[0]) in sentences or _future_intent_echo(sentences, pieces[0])):
            log("repeat: skipped one sentence the opening already spoke")
            return pieces[1:], 1
        return pieces, 0

    def _speak(self, job, name, box):
        if desktop_policy.progress_obsolete(SPOOL, job):
            box["outcome"] = "obsolete"
            return True
        if self._superseded(job):
            log("progress: the final reply superseded the opening")
            box["outcome"] = "superseded"
            return True
        if final_reply(job) and job.get("session") and type(job.get("ts")) in (int, float):
            if not hasattr(self, "_finals"):
                self._finals = {}
            self._finals[job["session"]] = max(self._finals.get(job["session"], 0), job["ts"])
            # An opening outlives its turn by at most PROGRESS_MAX_S; older finals cannot matter.
            for session, at in list(self._finals.items()):
                if at < job["ts"] - 3600:
                    del self._finals[session]
        job["language"] = job_language(job, self.c)
        pieces = job.get("pieces")         # a requeued remainder carries its cleaned pieces
        if not (isinstance(pieces, list) and all(isinstance(p, str) for p in pieces)):
            pieces = self._pieces(job.get("text", ""), job.get("kind", "speak"), job["language"])
            pieces, box["trimmed"] = self._trim_repeat(job, pieces)
            spoken_log(self.c, job, pieces)      # a requeued remainder was logged the first time
        if not pieces:
            return True
        self._wake_offer(job)
        # t0 before the name is synthesized: first-audio is the wait for the first SOUND of the job
        st = dict(piece=0, under=0, first=None, lag=None, t0=time.perf_counter(), held=False, announce=None,
                  stamps={})
        box["st"] = st
        if wants_announce(job, self.last_session):
            # the name is synthesized before the producer starts, so it does not wait
            # behind the first piece for the engine
            st["announce"] = self._switch_audio_safe(job)
        synth_losses = getattr(self, "_synth_losses", 0)
        recoveries = 0
        while True:
            try:
                with self._playback_attempt():
                    self._play(job, pieces, st)
                if os.path.exists(BARGE):
                    interrupted = st.get("inline_barge", job)
                    self._mark_interrupted(interrupted)
                    if interrupted is not job and name and (rest := pieces[st["piece"]:]):
                        _put_back(name, dict(job, pieces=rest, text=" ".join(rest), resumed=True))
                    break
                if st.get("obsolete"):
                    return True
                if st.get("yielded"):
                    # The sentence and its pause were written; the stream stays open for the opening.
                    rest = pieces[st["piece"]:]
                    log(f"turn: yielded at piece {st['piece']}/{len(pieces)} to the owner's new turn in this thread; "
                        f"left {sum(len(p) for p in rest)} chars to its history")
                    break
                if st.pop("skipped", False):
                    log(f"skip: cut {job.get('kind', 'speak')} at piece {st['piece']}/{len(pieces)}")
                    break
                if st.pop("paused", False) and self._hold(job, pieces, st) and st["piece"] < len(pieces):
                    continue            # resumed after a hold: from the start of the cut sentence
                if (st.get("complete") and addressed_opening(job) and not recoveries
                        and type(job.get("_progress_turn_at")) in (int, float)):
                    # Only an opening that played in full may later spare a verbatim repeat.
                    if not hasattr(self, "_heard"):
                        self._heard = {}
                    self._heard[job.get("session")] = (
                        {_sentence_key(p) for p in pieces}, job["_progress_turn_at"], time.time())
                if (st.get("complete") and not recoveries and not job.get("playback_failed")
                        and synth_losses == getattr(self, "_synth_losses", 0)):
                    completed = dict(job, _policy_spoken=" ".join(pieces)) if job.get("_policy_line") else job
                    self._complete_reply(completed)
                break
            except desktop_policy.HeadphonesUnavailable:
                log("policy: headphones unavailable; dropped queued speech")
                return True
            except AudioDown as e:
                if job.get("_policy_headphones_only"):
                    self._abort()
                    log("policy: lost headphone output; stopped queued speech")
                    return True
                # A device change (Bluetooth, remote desktop) fails the write; it is
                # usually back within seconds. Resume from the start of the piece that
                # was playing; pieces fully played are not repeated.
                ok = self._recover(e.err, recoveries + 1) if recoveries < MAX_RECOVERIES else False
                if ok is None:
                    break               # stop/barge/flush arrived: same as a cut at a boundary
                if not ok:
                    self._abort()
                    rest = pieces[st["piece"]:]
                    if name and rest:
                        j = dict(job, playback_failed=True)
                        j["text"] = " ".join(rest)
                        j["pieces"] = rest
                        if st["announce"] is None:
                            j["resumed"] = True     # announced (or nothing to announce): not again
                        try:
                            _put_back(name, j)
                        except Exception as e2:
                            log(f"audio: requeue failed {type(e2).__name__}")
                    log(f"audio: still down, requeued {sum(len(p) for p in rest)} chars")
                    return False
                recoveries += 1
        log(f"spoke {job.get('kind','speak')} pieces={st['piece']} first-audio={st['first'] or 0:.2f}s "
            f"enqueue-to-first={st['lag'] or 0:.2f}s chars={len(job.get('text',''))} underruns={st['under']}"
            + (f" recoveries={recoveries}" if recoveries else ""))
        return True

    def _complete_reply(self, job):
        stage, line = job.get("reply_stage"), job.get("reply_line")
        legacy = (stage in ("head", "tail", "final") and isinstance(line, str)
                  and re.fullmatch("[0-9a-f]{32}", line) and job.get("reply_origin")
                  and job.get("session") and job.get("kind") == "speak" and not job.get("line_id"))
        policy = job.get("_policy_line") and job.get("_policy_replay") is not False
        if not legacy and not policy:
            return
        if not self._close() or _flagged() or _holding() or os.path.exists(OFF):
            return
        if legacy:
            heads = self.__dict__.setdefault("_drained_heads", collections.OrderedDict())
            if stage == "head":
                heads[line] = True
                if len(heads) > 256:
                    heads.popitem(last=False)
            elif stage == "final" or heads.pop(line, False):
                desktop_receipt.publish(job, log)
        if policy:
            desktop_receipt.policy_complete(self, job, log)

    def _was_answered(self, job):
        now = time.time()
        self.answered = {k: v for k, v in self.__dict__.get("answered", {}).items() if v > now}
        return bool(job.get("message_id")) and (job.get("session"), job.get("message_id")) in self.answered

    def _mark_interrupted(self, job):
        if job.get("session") and job.get("message_id"):
            self.__dict__.setdefault("answered", {})[(job["session"], job["message_id"])] = time.time() + ANSWERED_S

    def _hold(self, job, pieces, st):
        """The user started talking mid-line: stop the sound now, keep the music ducked, wait.
        True to resume from the start of the interrupted sentence, False to drop the rest."""
        self._abort()           # drops audio already buffered in the device
        log(f"hold: user is talking, paused at piece {st['piece']}/{len(pieces)}")
        skip = None
        while True:
            take_skip(SKIP, playing=False)
            if os.path.exists(BARGE):
                _speaking_off()
                self._mark_interrupted(job)
                return False
            state = _hold_state()
            if state is None or state[0] == "off":
                skip = state[1] if state else None
                _clear(HOLD)
                break
            if _flagged():
                return False
            time.sleep(0.1)
        if "_progress_key" in job:
            log("hold: dropping disposable progress update instead of resuming")
            return False
        said = sum(len(p) for p in pieces[:st["piece"]])
        total = sum(len(p) for p in pieces) or 1
        if skip and skip == job.get("session"):
            log("hold: released; the user answered this thread, dropping the rest")
            if job.get("message_id"):    # its summary tail is a separate job, maybe still being written
                self.__dict__.setdefault("answered", {})[(job.get("session"), job["message_id"])] = time.time() + ANSWERED_S
            return False
        if said / total >= MOSTLY_SAID:
            log(f"hold: released; {said * 100 // total}% was said, dropping the rest")
            return False
        log(f"hold: released; resuming at piece {st['piece']}")
        return True

    def _play(self, job, pieces, st):
        """Stream pieces[st['piece']:]. st['piece'] advances only once a piece and its
        pause are written, so after an AudioDown it names the piece to restart."""
        # Unbounded: the producer must never block on a full queue while it holds the
        # engine lock (the main thread may need the lock for an inline notify). A job is
        # at most about a minute of audio.
        playback_line = self._skip_attempt
        q = queue.Queue()
        END = object()
        FAILED_END = object()
        cancel = threading.Event()
        todo = pieces[st["piece"]:]

        voice = self._job_voice(job)
        meter = getattr(self, "_playback_meter", None)
        if meter is not None:
            meter.describe(job, "")
        caption_piece = getattr(meter, "caption_piece", None)
        if caption_piece is not None:
            meter.caption_start(job)

        def produce():          # chunks as they come; END marks a sentence boundary
            try:
                for index, p in enumerate(todo, start=st["piece"]):
                    failed = False
                    try:
                        has_audio = False
                        with contextlib.closing(self._playback_chunks(
                                p, cancel, voice=voice, lang=job["language"],
                                cache=self._cacheable(job, p, job["language"]),
                                first_piece=index == 0 and job.get("kind") != "notify")) as chunks:
                            for a in chunks:
                                if (job.get("reply_line") or job.get("_policy_line")) and not has_audio:
                                    has_audio = bool(self.np.any(a))
                                # The producer may synthesize ahead or change engines on a fallback.
                                q.put((a, getattr(self, "_render_voice", "")) if meter is not None else a)
                        if (job.get("reply_line") or job.get("_policy_line")) and not has_audio:
                            st["synth_failed"] = True
                    except Exception as e:
                        failed = True
                        st["synth_failed"] = True
                        # one piece the engine cannot say must not take the rest of the
                        # line with it (it used to end the job silently)
                        log(f"synth: piece failed {type(e).__name__} chars={len(p)}")
                    if cancel.is_set():
                        return
                    q.put(FAILED_END if failed else END)
            finally:
                q.put(None)     # always: the consumer must never wait on a dead producer

        producer = threading.Thread(target=produce, daemon=True)
        producer.start()
        exhausted = False
        try:
            if st["t0"] is None:
                st["t0"] = time.perf_counter()
            if not st["held"]:          # duck and open while the first piece synthesizes
                st["held"] = True
                self._duck_hold()
            try:
                if job.get("_policy_headphones_only"):
                    self._open(private=True)
                else:
                    self._open()
            except desktop_policy.HeadphonesUnavailable:
                raise
            except Exception as e:
                raise AudioDown(e)
            self._start_muffle()
            stamps = st.setdefault("stamps", {})
            stamps.setdefault("output_opened", time.time())
            if desktop_policy.progress_obsolete(SPOOL, job):
                st["obsolete"] = True
                return
            progress_pending = "_progress_key" in job
            if os.path.exists(BARGE):
                return
            if _holding():
                st["paused"] = True
                return
            if not progress_pending:
                self._ack(job, st)          # T2-9: a soft tone while the first words synthesize
                self._announce_job(job, st)
            if job.get("session") and not progress_pending:
                self.last_session = job["session"]      # only once its audio is on the way
            tone = Tone(self.tone_sos, self.c.get("output_gain_db", 0.0))
            # With the interrupt watcher the control files are read only when it saw a change
            # (or its safety interval passed), and an idle consumer wakes every 20 ms, not 100.
            idle_wait = .02 if self._interrupts_live() else .1
            while True:
                try:
                    a = q.get(timeout=idle_wait)
                except queue.Empty:
                    # Synthesis can pause between words. Listen for interruption
                    # even while there is no next chunk to wake this consumer.
                    if not self._controls_dirty():
                        continue
                    if self._audio_started and (take_skip(SKIP, playing=True) or line_skip_pending(SKIP, playback_line)):
                        st["skipped"] = True
                        break
                    if os.path.exists(BARGE) or os.path.exists(FLUSH):
                        break
                    if _holding():
                        st["paused"] = True
                        break
                    continue
                if a is None:
                    exhausted = True
                    st["complete"] = st["piece"] == len(pieces) and not st.get("synth_failed")
                    break
                if progress_pending and desktop_policy.progress_obsolete(SPOOL, job):
                    st["obsolete"] = True
                    return
                boundary = a is END or a is FAILED_END
                dirty = boundary or self._controls_dirty()   # sentence boundaries always read the files
                if dirty and self._audio_started and (take_skip(SKIP, playing=True) or line_skip_pending(SKIP, playback_line)):
                    st["skipped"] = True
                    break
                if dirty and os.path.exists(BARGE):
                    break
                if boundary:
                    if caption_piece is not None:
                        meter.caption_boundary(failed=a is FAILED_END)
                    if not progress_pending:
                        st["under"] += bool(self._write(tone(self.pause)))
                    st["piece"] += 1
                    if os.path.exists(STOPFLAG) or os.path.exists(BARGE) or os.path.exists(FLUSH):
                        log("stop: flag seen mid-utterance, finishing at sentence boundary")
                        break
                    if ("_progress_key" in job and st["piece"] < len(pieces)
                            and (desktop_policy.progress_obsolete(SPOOL, job) or self._superseded(job))):
                        st["yielded"] = True
                        break
                    if (st["piece"] < len(pieces) and job.get("part") in ("head", "tail")
                            and self._turn_floor(_pending(), current=job, rest=pieces[st["piece"]:])):
                        st["yielded"] = True    # a sentence boundary: the owner's new turn has the floor
                        break
                    # a notify may jump in between sentences of a long utterance
                    if job.get("kind") != "notify":
                        for name in _pending(prio_only=0):
                            j = self.spool_reader.take(name)
                            if j and (j.get("_policy_line") or j.get("_policy_headphones_only")):
                                _put_back(name, j)  # policy needs its own checked stream and drain
                            elif j:
                                if self._was_answered(j):
                                    continue
                                with self._playback_attempt(), meter.inline() if meter is not None else contextlib.nullcontext():
                                    self._speak_inline(j, name)
                                if os.path.exists(BARGE):
                                    st["inline_barge"] = j
                                    break
                                if line_skip_pending(SKIP, playback_line):
                                    st["skipped"] = True
                                    break
                    if st.get("inline_barge") or st.get("skipped"):
                        break
                    continue
                if dirty and os.path.exists(FLUSH):
                    break
                if dirty and _holding():
                    st["paused"] = True
                    break
                if progress_pending:
                    # A disposable update has no audible introduction until its actual
                    # speech is ready. The final can also arrive during a long switch cue.
                    if not self.np.any(a[0] if meter is not None else a):
                        continue
                    if self._superseded(job):
                        log("progress: the final reply superseded the opening")
                        self._tail = None
                        st["obsolete"] = st["superseded"] = True
                        return
                    self._announce_job(job, st)
                    if desktop_policy.progress_obsolete(SPOOL, job):
                        self._tail = None
                        st["obsolete"] = True
                        return
                if st["first"] is None:
                    st["first"] = time.perf_counter() - st["t0"]
                    st["lag"] = time.time() - job.get("ts", time.time())
                if meter is not None:
                    a, rendered_voice = a
                    meter.describe(job, rendered_voice)
                if caption_piece is not None and st["piece"] < len(pieces):
                    caption_piece(st["piece"], pieces[st["piece"]])
                first_word = "first_task_write" not in stamps and self.np.any(a)
                if first_word:
                    handed = time.time()     # time of the device write, before any blocking I/O
                st["under"] += bool(self._write(tone(a)))
                if first_word:
                    stamps["first_task_write"] = handed
                    stamps.setdefault("first_output_write", handed)
                    self._note_head(job)
                if progress_pending:
                    progress_pending = False
                    if job.get("session"):
                        self.last_session = job["session"]
        finally:
            cancel.set()        # however playback ended, the producer stops between chunks
            try:
                if os.path.exists(BARGE):
                    self._cut()
                    _speaking_off()
                elif st.get("skipped"):
                    self._cut()  # Drop device buffers before waiting for the producer.
                elif meter is not None:
                    if exhausted:
                        meter.finish(self.stream)
                    else:
                        meter.clear()  # Release immediately, even if the producer is still winding down.
            except Exception as exc:
                log(f"playback meter: stopped after {type(exc).__name__}")
                with contextlib.suppress(Exception):
                    meter.close()
            finally:
                self._reap(producer, q)

    def _speak_inline(self, job, name=None):
        self._audio_started = False
        playback_line = getattr(self, "_skip_attempt", None)
        self._wake_offer(job)
        tone = Tone(self.tone_sos, self.c.get("output_gain_db", 0.0))
        meter = getattr(self, "_playback_meter", None)
        if meter is not None:
            meter.describe(job, "")
        caption_piece = getattr(meter, "caption_piece", None)
        if caption_piece is not None:
            meter.caption_start(job, inline=True)
        try:
            if wants_announce(job, self.last_session):   # cue + name; the read job keeps its thread
                self._announce(job, *self._switch_audio_safe(job))
            lang = job_language(job, self.c)
            pieces = self._pieces(job.get("text", ""), "notify", lang)
            spoken_log(self.c, job, pieces)
            voice = self._job_voice(job)
            for index, p in enumerate(pieces):
                with contextlib.closing(self._playback_chunks(
                        p, voice=voice, lang=lang, cache=self._cacheable(dict(job, kind="notify"), p, lang))) as chunks:
                    for a in chunks:
                        if self._controls_dirty():
                            if os.path.exists(BARGE):
                                return
                            if self._audio_started and (take_skip(SKIP, playing=True) or line_skip_pending(SKIP, playback_line)):
                                log("skip: cut inline notification")
                                return
                        if meter is not None:
                            meter.describe(job, getattr(self, "_render_voice", ""))
                        if caption_piece is not None:
                            caption_piece(index, p)
                        self._write(tone(a))
                if caption_piece is not None:
                    meter.caption_boundary()
                if os.path.exists(BARGE):
                    return
                self._write(tone(self.pause))
        except AudioDown:
            if name:            # not heard in full: back in the queue, retaken after recovery
                try:
                    _put_back(name, job)
                except Exception as e:
                    log(f"audio: requeue failed {type(e).__name__}")
            raise
        log(f"spoke notify (inline) chars={len(job.get('text',''))}")

    def _switch_audio_safe(self, job):
        """_switch_audio, but a bad switch_* setting or any surprise costs only the name:
        it must never raise out of speak() and take the dequeued line with it."""
        try:
            return self._switch_audio(job)
        except Exception as e:
            log(f"announce: name skipped {e!r}")
            return None, None

    def _switch_audio(self, job):
        """(label, name audio or None) for a thread switch; the name is synthesized
        once per label per run and kept in memory."""
        if not self.c.get("switch_name", True):
            return None, None
        label = switch_label(job, int(self.c.get("switch_name_words", 2)))
        if not label:
            return None, None
        if self._names is None:
            self._names = collections.OrderedDict()
        voice = self._job_voice(job, announcement=True)
        for lang in _name_languages(label, job, self.c):
            try:
                return label, self._name_audio(label, voice, lang)
            except SpeechPackUnavailable:
                continue
            except Exception as e:
                log(f"announce: name synth failed {type(e).__name__}")
                break
        return label, None

    def _name_audio(self, label, voice, lang):
        key = label if voice == "bella" and lang == "en" else (label, voice, lang)
        a = self._names.get(key)
        if a is not None:
            self._names.move_to_end(key)
            return a
        text = self.spk.transport_safe(self.spk.phrase(label, lang=lang), lang=lang)
        if text and text[-1] not in ".!?":
            text += "."     # a full stop gives the lone name a finished tone, not a hanging one
        store, disk_key = self._name_store(text, voice, lang)
        if disk_key is not None:
            a = store.get(disk_key)          # a name from an earlier run: no synthesis at all
            if a is not None:
                self._keep_name(key, a)
                return a
        parts = []
        if text:
            with contextlib.closing(self._synth_piece(text, voice=voice, lang=lang)) as chunks:
                parts = list(chunks)
        a = shape_name(self.np.concatenate(parts)) if parts else None
        if a is None:
            return None          # the cue still plays
        if voice != "bella" and voice not in self._states:
            return a  # retry the requested voice after its state is installed
        self._keep_name(key, a)
        if disk_key is not None and getattr(self, "_render_voice", "") == self._expected_render(voice):
            try:
                store.put(disk_key, a)
            except Exception as exc:
                log(f"pcm cache: name not kept {type(exc).__name__}")
        return a

    def _keep_name(self, key, a):
        self._names[key] = a
        while len(self._names) > NAME_CACHE:
            self._names.popitem(last=False)

    def _name_store(self, text, voice, lang):
        """(PcmCache, key) for a spoken thread name kept across restarts, or (None, None)."""
        if not text:
            return None, None
        try:
            store = self._pcm_cache()
            identity = self._cache_voice_key(voice, lang) if store is not None else None
            if identity is None:
                return None, None
            from pcm_cache import cache_key
            return store, cache_key("name", identity, text, self.c.get("speed", 1.0), SR)
        except Exception as exc:
            log(f"pcm cache: name lookup skipped {type(exc).__name__}")
            return None, None

    def _ack(self, job, st):
        """T2-9 (ack_earcon): the moment a final reply is picked up, a soft ~45 ms tone says it
        was heard while its first words are still being synthesized. Not for a resumed line,
        a progress update, or a thread switch (its cue already says it)."""
        if (not self.c.get("ack_earcon", False) or st.get("acked") or st["piece"]
                or job.get("resumed") or not final_reply(job)):
            return
        ann = st.get("announce")
        if ann is not None and (self.c.get("switch_cue", True) or ann[1] is not None):
            return                  # the switch cue or the thread's name is about to sound
        st["acked"] = True
        try:
            from pcm_cache import ack_earcon
            wave = ack_earcon(SR, float(self.c.get("ack_earcon_gain", 0.06)))
        except Exception as exc:
            log(f"ack: earcon skipped {type(exc).__name__}")
            return
        st.setdefault("stamps", {}).setdefault("ack_write", time.time())
        self._write(wave)

    def _announce_job(self, job, st):
        ann = st["announce"]
        if ann is None:
            return
        if st["first"] is None and (self.c.get("switch_cue", True) or ann[1] is not None):
            st["first"] = time.perf_counter() - st["t0"]
            st["lag"] = time.time() - job.get("ts", time.time())
        stamps = st.setdefault("stamps", {})
        self._announce(job, *ann, stamps=stamps)
        cue, name = "cue_write" in stamps, "name_write" in stamps
        st["announced"] = "cue+name" if cue and name else "cue" if cue else "name" if name else "none"
        st["announce"] = None   # only after a successful write, so audio recovery can retry

    def _announce(self, job, label, name_audio, stamps=None):
        """Cue (raw, not through the tone EQ), then the name through the EQ, then a pause."""
        try:
            style = self.c.get("switch_cue_style", "two-note") if self.c.get("switch_cue", True) else None
            cue, tail = (cue_wave(style, self.c.get("switch_cue_gain", 0.10)) if style else None), None
            own = getattr(self, "_cue_file", None)
            if style and own is not None:                 # the user's own sound replaces the style
                style, cue, tail = "file", own[0][:own[1]], own[0][own[1]:]
            gap = self.np.zeros(int(SR * float(self.c.get("switch_name_pause_ms", 200)) / 1000),
                                dtype=self.np.float32)
            og = 10 ** (float(self.c.get("output_gain_db", 0.0)) / 20)
            if og != 1.0:           # the cue keeps its balance with the voice on a machine that plays louder
                cue = None if cue is None else (cue * og).astype(self.np.float32)
                tail = None if tail is None else (tail * og).astype(self.np.float32)
        except Exception as e:      # a typo in config.json must cost the announce, not the line
            log(f"announce: bad switch_* setting {e!r}; skipped")
            return
        log(f"announce: cue={style or 'off'} name={label if name_audio is not None else '-'} "
            f"session={str(job.get('session'))[-8:]}")

        def write(audio, stage=None):
            if stamps is not None and stage and len(audio):
                handed = time.time()
                stamps.setdefault(stage, handed)
                stamps.setdefault("first_output_write", handed)
            if "_progress_key" not in job:
                self._write(audio)
                return True
            # A custom WAV or synthesized name can be several seconds long. Give
            # a newly arrived final an opening before queuing the rest on the device.
            block = SR // 20
            for start in range(0, len(audio), block):
                if desktop_policy.progress_obsolete(SPOOL, job):
                    self._tail = None
                    return False
                self._write(audio[start:start + block])
            return True

        if cue is not None:
            if not write(cue, "cue_write"):
                return
            if tail is not None and len(tail):
                self._tail = tail   # mixed under the name (or the first words) by _write
        if _flagged():              # a flush or barge during the cue: do not go on to the name
            self._tail = None
            return
        if name_audio is not None:
            tone = Tone(self.tone_sos, self.c.get("output_gain_db", 0.0))
            if write(tone(name_audio), "name_write"):
                write(tone(gap))

    # -- main loop
    def run(self):
        from hook.file_wake import open_watch

        os.makedirs(SPOOL, mode=0o700, exist_ok=True)
        with contextlib.ExitStack() as lifetime:
            if WINDOWS and not MACOS:
                from desktop.windows.playback_meter import PlaybackWriter
                self._playback_meter = PlaybackWriter(Path(PIDFILE).parent, captions=True)
                lifetime.callback(self._playback_meter.close)
            elif MACOS:
                try:
                    from mac_playback_meter import PlaybackMeter
                    self._playback_meter = PlaybackMeter(HERE, captions=True)
                    lifetime.callback(self._playback_meter.close)
                except (ImportError, OSError, ValueError) as exc:
                    log(f"playback meter unavailable: {type(exc).__name__}")
            meter = getattr(self, "_playback_meter", None)
            if meter is not None and meter._captions is not None:
                from desktop.caption_power import watch_caption_power

                try:
                    lifetime.callback(watch_caption_power(meter.caption_power))
                except (AttributeError, OSError):
                    meter._close_captions()
                    log("captions: power notifications unavailable")
            wait = open_watch((SPOOL, os.path.dirname(STOPFLAG)), lifetime)
            watch = self.start_interrupt_watch()
            if watch is not None:
                lifetime.callback(watch.close)
            self._run(wait)

    def _run(self, wait):
        with open(PIDFILE, "w") as f:
            f.write(str(os.getpid()))
        atexit.register(self.shutdown)
        try:
            os.remove(STOPFLAG)
        except OSError:
            pass
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, lambda *_: sys.exit(0))
            except Exception:
                pass
        poll = self.c["poll_ms"] / 1000
        release_at = None

        ready_at = time.time()     # jobs that queued during the model load age from here,
                                   # so a slow cold start does not throw the first lines away
        max_age = float(self.c.get("max_job_age_s") or 0)
        down_until = 0.0           # audio device stayed down: let it settle instead of
                                   # burning through the queue (flags and timers still run)
        log(f"run: pid={os.getpid()} watching {SPOOL}")
        while True:
            now = time.time()
            if os.path.exists(STOPFLAG):
                log("stop: flag seen, exiting cleanly")
                try:
                    os.remove(STOPFLAG)
                except OSError:
                    pass
                self.shutdown()
                os._exit(0)        # torch/onnx worker threads can stall interpreter teardown
                                   # for many seconds while the mutex stays held; hard-exit after cleanup
            names = _pending()
            self.spool_reader.refresh(names)
            if os.path.exists(BARGE):
                self._abort()
                _speaking_off()
                self.duck.release()
                release_at = None
                _clear(BARGE)
                log("barge: cut playback")
            if os.path.exists(FLUSH):
                dropped = self.spool_reader.discard(names)
                self._abort()
                _speaking_off()
                self.duck.release()
                release_at = None
                try:
                    os.remove(FLUSH)
                except OSError:
                    job = None
                    if dropped:
                        log(f"flush: dropped {dropped} queued job(s)")
                else:
                    log(f"flush: dropped {dropped} queued job(s)")
                    continue
            else:
                off = names and os.path.exists(OFF)
                if names and now < down_until and not off:
                    names = []
                if os.path.exists(HOLD) and not _holding():
                    _clear(HOLD)              # released while nothing was playing
                if names and (_holding() or _barge_turn_active()):
                    names = []                # the user is talking: new lines wait
                if not names:
                    take_skip(SKIP, playing=False)
                if names and off:
                    dropped = self.spool_reader.discard(names)
                    if dropped:
                        log(f"off: drained {dropped} job(s) silently")
                    job = None
                else:
                    name, job = self._take_for_turn(names)
            if job:
                if self._was_answered(job):
                    log(f"left the rest of an answered or interrupted reply in its thread ({job.get('part') or job.get('kind')})")
                    continue
                if max_age > 0:
                    ts = job.get("ts", now)
                    if ts >= T_START - max_age:        # queued while we were loading:
                        ts = max(ts, ready_at)         # its wait starts when we could speak
                    age = now - ts
                    if age > max_age:
                        log(f"stale: dropped {job.get('kind','speak')} aged {age:.0f}s "
                            f"chars={len(job.get('text',''))}")
                        continue
                _speaking_on()
                try:
                    if self.speak(job, name) is False:
                        down_until = time.time() + DOWN_PAUSE_S
                except Exception as e:
                    log(f"speak: ERROR {type(e).__name__}")
                release_at = time.time() + self.c["duck_release_ms"] / 1000
                continue
            if release_at and now >= release_at:
                self.duck.release()
                if self._warm_enabled() and self.stream is not None:
                    self._park_stream()      # T0-6: unduck now, close only once idle
                else:
                    self._close()
                _speaking_off()
                release_at = None
            if self._warm_expired(now):
                self._close()
            self.duck.retry_repair()
            delay = min(.75 if wait else poll, self.spool_reader.retry_delay(names))
            if release_at is not None:
                delay = min(delay, max(0, release_at - time.time()))
            warm_until = self.__dict__.get("_warm_until")
            if warm_until is not None:
                delay = min(delay, max(0, warm_until - time.time()))
            if now < down_until and _pending():
                delay = min(delay, max(0, down_until - time.time()))
            if wait is not None:
                try:
                    wait(delay)
                except OSError:
                    wait = None
            else:
                time.sleep(delay)

    def shutdown(self):
        try:
            self.duck.release(all_endpoints=True)
            muffler = getattr(self.duck, "_muffler", None)
            if muffler is not None:
                muffler.close_watchdog()  # volumes are restored: the crash watchdog has nothing left to guard
            self._close()
            os.remove(PIDFILE)
        except Exception:
            pass
        finally:
            _speaking_off()


# ------------------------------------------------------------------ cli

def _is_speaker_process(pid):
    """True only when `pid` is a live `speaker.py run` process (never SIGTERM a recycled PID)."""
    if pid <= 0 or pid == os.getpid():
        return False
    argv = None
    try:
        import psutil

        argv = psutil.Process(pid).cmdline()
    except ImportError:
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                argv = [a.decode("utf-8", "replace") for a in f.read().split(b"\0") if a]
        except OSError:
            return False
    except Exception:
        return False
    if not argv:
        return False
    names = [os.path.basename(a).lower() for a in argv]
    return "speaker.py" in names and "run" in names


def status():
    try:
        age = time.time() - os.path.getmtime(HEARTBEAT)
        alive = age < 5 and os.path.exists(PIDFILE)
    except OSError:
        age, alive = None, False
    print(f"service: {'alive' if alive else 'DOWN'}"
          + (f" (heartbeat {age:.1f}s ago)" if age is not None else " (no heartbeat)"))
    print(f"queue: {len(_pending())} job(s)   off-switch: {'ON' if os.path.exists(OFF) else 'off'}")
    return 0 if alive else 1


def _single_instance():
    """Windows named mutex: a second `run` exits immediately instead of racing the spool.
    macOS: an fcntl.flock on a lock file in the voice dir (released by the kernel on exit)."""
    if MACOS or sys.platform.startswith("linux"):
        import fcntl
        try:
            fd = open(LOCKFILE, "w")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fd.write(str(os.getpid()))
            fd.flush()
            return fd                      # keep the file object alive for the process lifetime
        except BlockingIOError:
            return None
        except Exception as e:
            log(f"lock: unavailable {e!r}; continuing without single-instance guard")
            return True
    try:
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.restype = ctypes.c_void_p
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        ctypes.set_last_error(0)
        h = k32.CreateMutexW(None, True, MUTEX_NAME)
        if ctypes.get_last_error() == 183:      # ERROR_ALREADY_EXISTS: another instance holds the name
            # Close OUR handle to that instance's mutex. Left open it keeps the name alive after
            # the other instance exits, so every later attempt by this process fails as well: a
            # start issued while the old instance was still exiting could never succeed, however
            # long it waited, and the voice stayed down until it was started again by hand.
            if h:
                k32.CloseHandle(h)
            return None
        return h                           # keep the handle alive for the process lifetime
    except Exception as e:
        log(f"mutex: unavailable {e!r}; continuing without single-instance guard")
        return True


def main(argv):
    os.umask(0o077)     # the spool, the logs and the spoken transcript carry reply text
    cmd = argv[1] if len(argv) > 1 else "run"
    if cmd == "run":
        global _MUTEX
        # A restart's old instance may still be exiting, so wait up to 30 s: an instance that has run
        # for a day or more can hold the mutex for more than 10 s after `stop` returns, and a new
        # one that gave up sooner would leave the voice down until it was started again by hand.
        for _ in range(120):
            _MUTEX = _single_instance()
            if _MUTEX is not None:
                break
            time.sleep(0.25)
        if _MUTEX is None:
            log("run: another speaker holds the mutex; exiting")
            return 0
        # The previous process may have died between its first write and cleanup.
        with contextlib.suppress(OSError):
            publish_attempt(SKIP, None)
        start_heartbeat()                      # before the model loads: a slow cold start
        try:                                   # must not read as death to the hook
            Speaker().run()
        except Exception as e:
            # a detached service has no console: without this line a missing model or a missing
            # PortAudio library is a silent exit, and `hearwire test` has nothing to report
            log(f"run: FATAL {e!r}")
            raise
    elif cmd in ("say", "notify"):
        args, meta = list(argv[2:]), {}
        flags = {"--session": "session", "--title": "title", "--nick": "nick", "--source": "source"}
        while len(args) >= 2 and args[0] in flags:     # thread fields, to try the switch cue
            key, value = flags[args[0]], args[1]
            meta[key] = value
            del args[:2]
        text = " ".join(args) or "If you can hear this, the new voice path works."
        print("queued", enqueue(text, kind="notify" if cmd == "notify" else "speak", meta=meta or None))
    elif cmd == "status":
        return status()
    elif cmd == "flush":
        n = len(_pending())
        with open(FLUSH, "w") as f:       # the service cuts playback and drains the spool;
            f.write(str(time.time()))     # with no service running the files are removed here
        if not os.path.exists(PIDFILE):
            for name in _pending():
                _discard(name)
            os.remove(FLUSH)
        print(f"flushed {n} job(s)")
    elif cmd == "unduck":
        ducker = Ducker(cfg()["duck_factor"], repair=False)
        if not ducker.ok:
            print("unduck: pycaw unavailable; no volumes changed")
            return 1
        changed = ducker.repair(force=True)
        for app, session, before, after in changed:
            print(f"unduck: {app} {session}: {before:.2f} -> {after:.2f}")
        print(f"unduck: changed {len(changed)} session(s); ledger cleared")
    elif cmd == "start":
        # detached background start, used by the WSL hook and by hand
        # python.exe + a hidden console, not pythonw.exe: Smart App Control (enforce mode)
        # can block the unsigned pythonw.exe while it still allows python.exe.
        if MACOS or sys.platform.startswith("linux"):
            subprocess.Popen([os.path.join(HERE, ".venv", "bin", "python"),
                              os.path.join(HERE, "speaker.py"), "run"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
        else:
            subprocess.Popen([os.path.join(HERE, ".venv", "Scripts", "python.exe"),
                              os.path.join(HERE, "speaker.py"), "run"],
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
                             | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
                             close_fds=True)
        print("started")
    elif cmd == "stop":
        # cooperative stop: the loop sees the flag, releases ducking, closes the device, exits.
        # (os.kill on Windows is TerminateProcess -- no cleanup -- so it is only the fallback.)
        if not os.path.exists(PIDFILE):
            print("not running")
            return 0
        with open(STOPFLAG, "w") as f:
            f.write(str(time.time()))
        for _ in range(120):
            time.sleep(0.25)
            if not os.path.exists(PIDFILE):   # removed by shutdown(), i.e. fully exited
                try:
                    os.remove(STOPFLAG)
                except OSError:
                    pass
                print("stopped")
                return 0
        try:
            with open(PIDFILE) as f:
                pid = int(f.read().strip())
            if not _is_speaker_process(pid):
                # A stale pidfile can name a recycled PID that now belongs to anything else.
                print("not running (stale pid file for", pid, ")")
                try:
                    os.remove(PIDFILE)
                except OSError:
                    pass
            else:
                os.kill(pid, signal.SIGTERM)
                print("killed (was not responding)", pid)
        except Exception as e:
            print("not running?", e)
        try:
            os.remove(STOPFLAG)
        except OSError:
            pass
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv) or 0)
