"""The Python side of the WebView2 panel: ``window.pywebview.api`` plus live pushes.

The page calls the methods listed in ``API_METHODS`` (each returns a plain JSON-ready
dict) and receives pushes through ``window.__hwPush(kind, payload)``:

- ``"meter"``: ``{active, rms, peak, bands, captions, status_label, title, agent, voice_name, source}``,
  sent only when a value changes. Read at about 30 Hz while something sounds, 2 Hz when idle.
- ``"state"``: the same snapshot ``get_state()`` returns (without the portrait), after hub events.
  Bursts of hub events coalesce into one push.
- ``"update"``: the update status while checking and installing, with live progress.

Three behaviours are deliberate (the Noble369 reports):

1. The live caption reader opens when the bridge starts and stays open until the app exits.
   It is never tied to a page being visible, so the first words of a reply are never lost.
2. "Now speaking" comes from this PC's own playback meter first: the Windows speaker's
   session-local mapping, else the ``mac-playback-v2``/``mac-playback-v1`` file a speaker in
   this checkout writes. Only then does the hub's ``speaking`` state count, then the last
   routed line ("Last routed"), then "Idle". Windows' Animation effects setting plays no part.
3. Home activity reads ``/v1/inbox?snoozed=false&settled=false`` (``phase``, ``pinned``, ``status``)
   and refreshes on every hub event and after every reconnect.

Nothing here imports Tk or a GUI toolkit, so the whole bridge runs headless in tests.
"""
import base64
import json
import math
import os
from pathlib import Path
import re
import secrets
import struct
import sys
import threading
import time

from ..backend import (BackendError, LegacyPairing, LocalBackend, PairingRejected, RemoteBackend, UnsafeProfile,
                       load_settings, load_token, make_backend, save_pairing, save_settings,
                       valid_voice_catalogue)
from ..output import playing_until
from ..presentation import objects, plain
from ..threads import (SETTLED, deliver_text, delegated_keys, is_delegated_row, is_subagent_row,
                       needs_you_approvals, parse_thread, session_rows, thread_title)

ROOT = Path(__file__).resolve().parents[3]
PORTRAIT = Path(__file__).resolve().parents[1] / "portrait.png"
PLATFORM = "windows"

API_METHODS = (
    "get_state", "set_speaker", "toggle_mute", "skip", "toggle_pin", "toggle_compact",
    "get_threads", "get_thread", "send_reply", "get_attention", "decide_approval",
    "save_prefs", "save_sound_mix", "preview_sound_mix", "set_voice",
    "check_updates", "install_update", "pair", "report_hotspots",
    "start_drag", "resize_window", "hide_window", "show_window", "quit_app", "open_url",
)

ACTIVE_HZ = 30
IDLE_HZ = 2
DEBOUNCE_S = 0.25
POLL_LOCAL_S = 5.0
CAPTION_RETRY_S = 5.0
CAPTION_HISTORY = 40
WINDOW_MIN = (300, 56)
WINDOW_MAX = (1200, 1400)
COMPACT_HEIGHT = 104
HOME_SIZE = (408, 560)
REPLY_MAX = 8000

PREFS = {  # page name -> (tray.json key, default)
    "theme": ("appearance", "system"),
    "accent": ("theme_colour", ""),
    "glass": ("webview_glass", "acrylic"),
    "glow": ("webview_glow", True),
    "pinned": ("tray_pinned", False),
    "compact": ("tray_compact", False),
    "opacity": ("backdrop_opacity", 70),
    "force_glow": ("webview_force_glow", False),
}
_GLASS = ("acrylic", "mica", "none")
_THEMES = ("system", "light", "dark")
_ACCENT = re.compile(r"#[0-9A-Fa-f]{6}")
_VOICE = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_OPEN_URL = re.compile(r"https://[^\s\"'<>\\]{1,2000}")


def _pref_value(name, value):
    """A validated preference value, or raise ValueError."""
    if name == "theme" and value in _THEMES:
        return value
    if name == "accent" and isinstance(value, str) and (value == "" or _ACCENT.fullmatch(value)):
        return value.upper()
    if name == "glass" and value in _GLASS:
        return value
    if name in ("glow", "pinned", "compact", "force_glow") and type(value) is bool:
        return value
    if name == "opacity" and type(value) in (int, float) and math.isfinite(value):
        return max(0, min(100, int(round(value))))
    raise ValueError(f"Invalid preference: {name}")


def read_prefs(settings):
    prefs = {}
    for name, (key, default) in PREFS.items():
        try:
            prefs[name] = _pref_value(name, settings.get(key, default))
        except ValueError:
            prefs[name] = default
    return prefs


def _error(exc):
    if isinstance(exc, (BackendError, ValueError)) and str(exc):
        return str(exc)
    if isinstance(exc, OSError):
        return "Hearwire couldn’t reach the hub."
    return "Something went wrong."


def _safe(method):
    """API methods never raise into the page: failures come back as {ok: false, error}."""
    def wrapper(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except PairingRejected as exc:
            self._pairing_rejected(exc)
            return {"ok": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 - reported to the page, never to the WebView
            self._last_error = _error(exc)
            return {"ok": False, "error": self._last_error}

    wrapper.__name__ = method.__name__
    wrapper.__doc__ = method.__doc__
    wrapper.__wrapped__ = method
    return wrapper


# ------------------------------------------------------------------------------------- local meter

# Mirrors core/mac_playback_meter.py (tests hold the two in step); not imported so the reader
# never loads numpy or the speaker's playback stack.
MAC_V1 = ("mac-playback-v1", 128, struct.Struct("<4sIdd4f48s"), b"HWM1")
MAC_V2 = ("mac-playback-v2", 512, struct.Struct("<4sIdd4fI48s128s48s64s160s"), b"HWM2")
_REV = struct.Struct("<I")
LEVEL_TTL_S = 0.28   # a level older than this is silence (same window as the Windows meter)
LEASE_TTL_S = 1.0    # the writer renews its identity every 120 ms while a line is open
FLAG_OPENING = 1


def _text(raw, limit):
    return plain(raw.split(b"\0", 1)[0].decode("utf-8", "ignore"), limit).strip()


def read_mac_playback(root, *, now=None):
    """The newest valid frame from a ``mac-playback-v2`` (else ``-v1``) file in ``root``, or None."""
    now = time.monotonic() if now is None else now
    for name, size, frame, magic in (MAC_V2, MAC_V1):
        try:
            with open(os.path.join(root, name), "rb") as f:
                data = f.read(size)
        except OSError:
            continue
        if len(data) != size:
            continue
        head, tail = _REV.unpack_from(data, 0)[0], _REV.unpack_from(data, size - 4)[0]
        if head & 1 or head != tail:
            continue  # A writer was mid-update; the next read gets a whole frame.
        fields = frame.unpack_from(data, 4)
        if fields[0] != magic:
            continue
        active, lease, accepted = fields[1], fields[2], fields[3]
        bands = tuple(float(v) for v in fields[4:8])
        if not all(math.isfinite(v) for v in (lease, accepted, *bands)):
            continue
        bands = tuple(max(0.0, min(1.0, v)) for v in bands)
        if not active or not 0 <= now - lease < LEASE_TTL_S:
            return None
        if not 0 <= now - accepted < LEVEL_TTL_S:
            bands = (0.0,) * 4
        if magic == b"HWM2":
            flags, voice, title, agent, origin = fields[8], fields[9], fields[10], fields[11], fields[12]
            return {"bands": bands, "voice": _text(voice, 48), "title": _text(title, 128),
                    "agent": _text(agent, 48), "origin": _text(origin, 64),
                    "opening": bool(flags & FLAG_OPENING), "source": name}
        return {"bands": bands, "voice": _text(fields[8], 48), "title": "", "agent": "", "origin": "",
                "opening": False, "source": name}
    return None


def levels(bands):
    """(rms, peak) of four 0..1 band levels, rounded so tiny jitter does not cause pushes."""
    if not bands:
        return 0.0, 0.0
    rms = math.sqrt(sum(v * v for v in bands) / len(bands))
    return round(rms, 3), round(max(bands), 3)


class LocalMeter:
    """This PC's own playback, read first: the Windows speaker's mapping, then the mac-playback files."""

    def __init__(self, speaker_root, *, windows_reader=None):
        self.root = Path(speaker_root) if speaker_root is not None else None
        self.windows = windows_reader
        if self.windows is None and sys.platform == "win32" and self.root is not None:
            try:
                from ..playback_meter import PlaybackReader

                self.windows = PlaybackReader(self.root)
            except (ImportError, OSError, ValueError):
                self.windows = None

    def read(self):
        if self.windows is not None:
            try:
                frame = self.windows.read()
            except (OSError, ValueError, struct.error):
                frame = None
            if frame is not None:
                return {"bands": tuple(frame.bands), "voice": frame.voice, "title": frame.title,
                        "agent": frame.agent, "origin": getattr(frame, "origin", ""),
                        "opening": bool(getattr(frame, "opening", False)), "source": "windows-playback"}
        if self.root is not None:
            return read_mac_playback(self.root)
        return None

    def close(self):
        close = getattr(self.windows, "close", None)
        if close is not None:
            try:
                close()
            except OSError:
                pass


# ------------------------------------------------------------------------------------ live captions

_MD_LINK = re.compile(r"\[([^\[\]\n]{1,300})\]\([^()\n]{1,600}\)")
_MD_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+", re.M)
_MD_DECOR = re.compile(r"(\*\*|__|~~|`+)")


def clean_caption(text):
    """Spoken captions without residual Markdown (same rules as the Tk captions)."""
    if not isinstance(text, str) or not text:
        return ""
    text = _MD_LINK.sub(r"\1", text)
    text = _MD_HEADING.sub("", text)
    text = _MD_DECOR.sub("", text)
    return " ".join(plain(text, 4096).split())


class _MacCaptions:
    """macOS: the account-private caption socket, asked for a snapshot on each read."""

    def __init__(self, root):
        from mac_caption_channel import CaptionReader

        self.reader = CaptionReader(str(root), timeout=0.25)

    def read(self):
        try:
            return self.reader.snapshot()
        except TimeoutError:
            return None

    def close(self):
        self.reader.close()


def default_caption_opener(root, changed):
    if sys.platform == "win32":
        from ..caption_channel import CaptionReader

        return CaptionReader(root, changed)
    if sys.platform == "darwin":
        return _MacCaptions(root)
    return None


class CaptionFeed:
    """The live caption reader. Opened once at start and kept until the app exits.

    If the speaker is not running yet the open is retried every few seconds from the pump;
    a reader that fails mid-way is reopened the same way. ``read()`` returns the pieces of
    the utterance that is sounding now (oldest first), or ``[]`` when nothing sounds."""

    def __init__(self, root, *, opener=default_caption_opener, on_change=None, clock=time.monotonic):
        self.root = root
        self.opener = opener
        self.on_change = on_change or (lambda: None)
        self.clock = clock
        self.reader = None
        self.retry_at = 0.0
        self.closed = False
        self.current = None
        self.previous = ()
        self.lock = threading.Lock()

    @property
    def open(self):
        return self.reader is not None

    def ensure_open(self):
        if self.closed or self.reader is not None or self.opener is None or self.root is None:
            return self.reader is not None
        if self.clock() < self.retry_at:
            return False
        try:
            self.reader = self.opener(self.root, self.on_change)
        except Exception:  # noqa: BLE001 - not running yet; try again shortly
            self.reader = None
        if self.reader is None:
            self.retry_at = self.clock() + CAPTION_RETRY_S
        return self.reader is not None

    def read(self):
        with self.lock:
            if not self.ensure_open():
                return []
            try:
                frame = self.reader.read()
            except (OSError, EOFError, ValueError):
                self._drop()
                return []
            if frame is None:
                self.current, self.previous = None, ()
                return []
            if frame != self.current:
                same = (self.current is not None and self.current.text and frame.text
                        and (self.current.pid, self.current.utterance) == (frame.pid, frame.utterance))
                if same:
                    if self.current.piece != frame.piece:
                        self.previous = (*self.previous[-(CAPTION_HISTORY - 2):], self.current)
                else:
                    self.previous = ()
                self.current = frame
            pieces = [clean_caption(piece.text) for piece in (*self.previous, self.current)]
            return [piece for piece in pieces if piece][-CAPTION_HISTORY:]

    def _drop(self):
        reader, self.reader = self.reader, None
        self.current, self.previous = None, ()
        self.retry_at = self.clock() + CAPTION_RETRY_S
        if reader is not None:
            try:
                reader.close()
            except Exception:  # noqa: BLE001
                pass

    def close(self):
        with self.lock:
            self.closed = True
            self._drop()


# ------------------------------------------------------------------------------------------- inbox

def inbox_item(row):
    pinned = row.get("pinned") is True
    status = row.get("status") if isinstance(row.get("status"), str) else ""
    phase = row.get("phase") if isinstance(row.get("phase"), str) else ""
    at = row.get("at") if type(row.get("at")) in (int, float) and math.isfinite(row["at"]) else None
    return {
        "origin": row["origin"], "thread": row["thread"], "title": thread_title(row),
        "project": plain(row.get("project"), 120), "agent": plain(row.get("agent"), 48),
        "model": plain(row.get("model"), 64), "machine": plain(row.get("machine"), 100),
        "phase": phase, "status": status, "status_text": plain(row.get("status_text"), 120),
        "pinned": pinned, "at": at, "revision": row.get("revision") if isinstance(row.get("revision"), str) else "",
        "needs_you": needs_you(row),
    }


def needs_you(row):
    return (row.get("needs_you") is True or row.get("phase") == "needs"
            or row.get("status") in ("needs_approval", "needs_input"))


def is_working(row):
    return row.get("phase") == "working" or row.get("status") in ("working", "waiting")


def partition_inbox(rows, *, recent_limit=20):
    """Home activity: ``needs_you`` > ``pinned`` > ``working``; everything else is ``recent``.

    Each thread appears once, newest first. Helper threads (subagents, delegated tasks) stay
    on their parent; a delegated row never lands on Needs you (Mac Build 41 parity)."""
    groups = {"pinned": [], "working": [], "needs_you": [], "recent": []}
    seen = set()
    for row in rows or ():
        if not isinstance(row, dict) or is_subagent_row(row):
            continue
        key = (row.get("origin"), row.get("thread"))
        if not all(isinstance(part, str) and part for part in key) or key in seen:
            continue
        seen.add(key)
        item = inbox_item(row)
        if item["needs_you"] and not is_delegated_row(row):
            groups["needs_you"].append(item)
        elif item["pinned"]:
            groups["pinned"].append(item)
        elif is_working(row):
            groups["working"].append(item)
        else:
            groups["recent"].append(item)
    for items in groups.values():
        items.sort(key=lambda item: item["at"] or 0, reverse=True)
    groups["recent"] = groups["recent"][:recent_limit]
    return groups


# ------------------------------------------------------------------------------------------ bridge

class WebViewBridge:
    """Everything the page can ask for, plus the threads that keep it live."""

    def __init__(self, config, *, settings=None, backend=None, device="", status="", profile_refused=False,
                 speaker_root=ROOT, meter=None, captions=None, caption_opener=default_caption_opener,
                 push=None, controller=None, window=None, clock=time.time, debounce=DEBOUNCE_S,
                 update_root=None, fetch=None, fetch_bytes=None, relaunch=None, portrait=PORTRAIT,
                 local_root=None, open_external=None, sound_root=None):
        self.config = Path(config) if config is not None else None
        self.settings = dict(settings or {})
        self.backend = backend
        self.device = device or self.settings.get("device") or ""
        self.local_root = local_root
        self.speaker_root = speaker_root
        self.sound_root = Path(sound_root) if sound_root is not None else (Path(speaker_root) if speaker_root else ROOT)
        self.profile_refused = profile_refused
        self.controller = controller
        self.window = window
        self._push_fn = push
        self.clock = clock
        self.debounce = debounce
        self.portrait = Path(portrait) if portrait else None
        self.open_external = open_external
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._dirty = threading.Event()
        self._wake = threading.Event()
        self._threads = []
        self._status = status
        self._last_error = ""
        self._connected = False
        self._ever_connected = False
        self._reconnects = 0
        self._last_event_at = None
        self._events_mode = "offline"
        self._hub_state = None
        self._inbox = partition_inbox(())
        self._inbox_rows = []
        self._approvals = ()
        self._voices = None
        self._portrait_uri = None
        self._last_meter = None
        self._closed = False
        self._preview_stop = None
        self.meter = meter if meter is not None else LocalMeter(speaker_root)
        self.captions = captions if captions is not None else CaptionFeed(
            speaker_root, opener=caption_opener, on_change=self._wake.set)
        # Updates (same tray.json keys as the Tk tray's UpdateNotice, so both agree).
        import app_updates as feed

        self._feed = feed
        self._update_root = Path(update_root) if update_root is not None else ROOT
        self._fetch = fetch
        self._fetch_bytes = fetch_bytes
        self._relaunch = relaunch
        self._installed = feed.installed(PLATFORM)
        self._update = {"busy": False, "stage": None, "progress": None, "error": None}
        self._install_thread = None

    # -- construction from the real profile ---------------------------------------------------------

    @classmethod
    def from_profile(cls, config, **options):
        """Load tray.json and its pairing exactly as the Tk tray does, without opening any window."""
        from hook import routing

        local_root = Path(os.environ.get("HEARWIRE_DISCOVERY_HOME") or Path.home()) / routing.directory
        settings, backend, device, status, refused = {}, None, routing.device, "Pair this PC to connect.", False
        try:
            settings = load_settings(config)
            device = settings.get("device") or device
            try:
                token = load_token(config)
            except LegacyPairing as legacy:
                token = None
                status = ("Review this PC’s earlier pairing in Hearwire Tray to keep using it." if legacy.url
                          else "An earlier pairing has no saved hub address. Pair this PC again.")
            if token is None:
                pass
            elif settings.get("mode") == "local" and not (local_root / "speaker").is_file():
                status = "Local Hearwire files are unavailable. Check your installation."
            elif settings.get("mode") == "local" or token:
                candidate = make_backend(settings, token, device, local_root)
                if isinstance(candidate, LocalBackend):
                    if not routing.host:
                        candidate.speaker_root = ROOT
                    backend = candidate
                elif candidate.voice_enabled:
                    backend = candidate
                if backend is not None:
                    status = ""
        except UnsafeProfile as exc:
            status, refused = str(exc), True
        except (OSError, ValueError, BackendError):
            status, refused = "Could not load this connection. Pair Hearwire again.", True
        return cls(config, settings=settings, backend=backend, device=device, status=status,
                   profile_refused=refused, local_root=local_root, **options)

    # -- lifecycle -----------------------------------------------------------------------------------

    def attach_window(self, window, controller=None):
        self.window = window
        if controller is not None:
            self.controller = controller
        prefs = self.prefs()
        if self.controller is not None:
            self.controller.apply_glass(dark=prefs["theme"] != "light", backdrop=prefs["glass"])
            self.controller.set_pinned(prefs["pinned"])

    def start(self):
        """Open the caption reader now (and keep it), then start the live pump and hub follower."""
        if self._threads:
            return
        self.captions.ensure_open()
        for name, target in (("hw-webview-meter", self._meter_loop), ("hw-webview-hub", self._hub_loop),
                             ("hw-webview-refresh", self._refresh_loop)):
            thread = threading.Thread(target=target, name=name, daemon=True)
            self._threads.append(thread)
            thread.start()
        self._dirty.set()

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._stop.set()
        self._dirty.set()
        self._wake.set()
        if self._preview_stop is not None:
            self._preview_stop.set()
        backend = self.backend
        if isinstance(backend, RemoteBackend):
            try:
                backend.shutdown()
            except Exception:  # noqa: BLE001
                pass
        for thread in self._threads:
            if thread is not threading.current_thread():
                thread.join(timeout=2)
        self.captions.close()
        close = getattr(self.meter, "close", None)
        if close is not None:
            close()

    # -- pushes ----------------------------------------------------------------------------------------

    def push(self, kind, payload):
        if self._push_fn is not None:
            try:
                self._push_fn(kind, payload)
            except Exception:  # noqa: BLE001
                pass
            return
        window = self.window
        if window is None:
            return
        script = (f"window.__hwPush && window.__hwPush({json.dumps(kind)}, "
                  f"{json.dumps(payload, ensure_ascii=False, allow_nan=False)})")
        try:
            run = getattr(window, "run_js", None)
            (run or window.evaluate_js)(script)
        except Exception:  # noqa: BLE001 - a closing window must not stop the pump
            pass

    # -- hub reads --------------------------------------------------------------------------------------

    def _pairing_rejected(self, exc=None):
        with self._lock:
            self._connected = False
            self._status = str(exc) if exc else "The hub requires a valid pairing. Pair this PC again."
            self._events_mode = "offline"

    def _fetch_state(self):
        backend = self.backend
        if backend is None:
            return None
        try:
            state = backend.state()
        except PairingRejected as exc:
            self._pairing_rejected(exc)
            return None
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._connected = False
                self._last_error = _error(exc)
            return None
        if not isinstance(state, dict):
            return None
        self._set_state(state)
        return state

    def _set_state(self, state):
        with self._lock:
            if not self._connected and self._ever_connected:
                self._reconnects += 1
            self._hub_state = state
            self._connected = True
            self._ever_connected = True
            self._status = ""
            you = state.get("you")
            if isinstance(you, str) and you:
                self.device = you

    def _inbox_available(self):
        backend = self.backend
        return backend is not None and getattr(backend, "voice_enabled", False) and hasattr(backend, "_json")

    def _fetch_inbox(self):
        """Home activity from /v1/inbox (unsnoozed, unsettled), partitioned for the page."""
        if not self._inbox_available():
            return None
        backend = self.backend
        try:
            listing = backend._json("/v1/inbox?snoozed=false&settled=false")
            rows, _issues = RemoteBackend._inbox_rows(listing)
        except PairingRejected as exc:
            self._pairing_rejected(exc)
            return None
        except Exception as exc:  # noqa: BLE001 - keep the last good list
            with self._lock:
                self._last_error = _error(exc)
            return None
        try:
            requests = backend.approvals().get("requests", [])
        except Exception:  # noqa: BLE001 - approvals are optional on older hubs
            requests = list(self._approvals)
        approvals = needs_you_approvals(requests, delegated_keys(rows))
        with self._lock:
            self._inbox_rows = rows
            self._inbox = partition_inbox(rows)
            self._approvals = approvals
        return self._inbox

    def refresh(self, *, state=True):
        """Read the hub now (state, inbox, approvals). Safe to call from any thread."""
        if state:
            self._fetch_state()
        if self._connected:
            self._fetch_inbox()

    # -- snapshot ---------------------------------------------------------------------------------------

    def prefs(self):
        return read_prefs(self.settings)

    def _devices(self, state):
        speaker = state.get("speaker") if isinstance(state.get("speaker"), str) else ""
        rows = []
        for row in objects(state.get("devices"))[:64]:
            key = row.get("id")
            if not isinstance(key, str) or not key:
                continue
            platform = next((row[field] for field in ("platform", "os", "form")
                             if isinstance(row.get(field), str) and row[field]), "")
            rows.append({"id": key, "name": plain(row.get("name"), 100).strip() or plain(key, 80),
                         "platform": plain(platform, 24), "online": row.get("online") is True,
                         "active": key == speaker, "here": key == self.device})
        return rows

    def _routed(self, state):
        speaker = state.get("speaker")
        for line in objects(state.get("recent")):
            if line.get("device") == speaker and isinstance(line.get("text"), str) and line["text"].strip():
                return line
        return None

    def _voice_name(self, voice):
        for entry in self._voices or ():
            if entry["id"] == voice:
                return entry["name"]
        return plain(voice, 48)

    def speaking(self, local=None, state=None):
        """Local meter first, then the hub's speaking state, then the last routed line, else Idle."""
        state = self._hub_state if state is None else state
        state = state if isinstance(state, dict) else {}
        devices = {row["id"]: row for row in self._devices(state)}
        if local is not None:
            rms, peak = levels(local["bands"])
            origin = local.get("origin") or self.device
            return {"active": True, "status_label": "Thinking" if local.get("opening") else "Now speaking",
                    "title": local.get("title") or "Voice playback", "agent": local.get("agent", ""),
                    "platform": devices.get(origin, {}).get("platform", ""), "rms": rms, "peak": peak,
                    "voice_name": self._voice_name(local.get("voice", "")), "source": "local"}
        speaker = state.get("speaker") if isinstance(state.get("speaker"), str) else ""
        platform = devices.get(speaker, {}).get("platform", "")
        routed = self._routed(state)
        routed_title = plain(routed.get("text"), 160).strip() if routed else ""
        if self._connected and playing_until(state, self.clock()):
            spoken = state.get("speaking") if isinstance(state.get("speaking"), dict) else {}
            return {"active": True, "status_label": "Now speaking",
                    "title": plain(spoken.get("title"), 160).strip() or routed_title or "Voice playback",
                    "agent": plain(spoken.get("agent") or (routed or {}).get("agent"), 48),
                    "platform": platform, "rms": 0.0, "peak": 0.0,
                    "voice_name": self._voice_name(spoken.get("voice") or ""), "source": "hub"}
        if routed_title:
            return {"active": False, "status_label": "Last routed", "title": routed_title,
                    "agent": plain(routed.get("agent"), 48), "platform": platform, "rms": 0.0, "peak": 0.0,
                    "voice_name": "", "source": "hub"}
        return {"active": False, "status_label": "Idle", "title": "", "agent": "", "platform": platform,
                "rms": 0.0, "peak": 0.0, "voice_name": "", "source": ""}

    def _portrait_data_uri(self):
        if self._portrait_uri is None:
            try:
                self._portrait_uri = "data:image/png;base64," + base64.b64encode(self.portrait.read_bytes()).decode()
            except (OSError, AttributeError):
                self._portrait_uri = ""
        return self._portrait_uri

    def _health(self):
        age = None if self._last_event_at is None else round(time.monotonic() - self._last_event_at, 1)
        backend = self.backend
        return {"connected": self._connected, "paired": backend is not None,
                "mode": "local" if isinstance(backend, LocalBackend) else "remote" if backend else "none",
                "hub": plain(self.settings.get("url") or self.settings.get("hub_url") or "", 300),
                "device": self.device, "events": self._events_mode, "reconnects": self._reconnects,
                "last_event_age": age, "last_error": self._last_error,
                "captions_open": self.captions.open, "profile_refused": self.profile_refused}

    def _status_text(self):
        if self._connected:
            return "Connected"
        if self.backend is None:
            return self._status or "Not paired"
        return self._status or ("Reconnecting…" if self._ever_connected else "Connecting…")

    def snapshot(self, *, portrait=False, local=None, captions=None):
        with self._lock:
            state = self._hub_state if isinstance(self._hub_state, dict) else {}
            connected = self._connected
            devices = self._devices(state) if connected else []
            speaker = state.get("speaker") if connected and isinstance(state.get("speaker"), str) else ""
            if speaker in ("muted", "unassigned"):
                speaker = ""
            inbox = {key: list(self._inbox[key]) for key in ("pinned", "working", "needs_you", "recent")}
            approvals = len(self._approvals)
        if local is None:
            local = self.meter.read()
        snapshot = {
            "connected": connected, "status_text": self._status_text(),
            "you": state.get("you") or self.device, "speaker": speaker, "devices": devices,
            "muted": connected and state.get("muted") is True,
            "speaking": self.speaking(local, state),
            "captions": self.captions.read() if captions is None else captions,
            "home_inbox": inbox, "attention_count": len(inbox["needs_you"]) + approvals,
            "health": self._health(), "prefs": self.prefs(), "sound_mix": self._sound_mix(),
            "voices": list(self._voices or ()), "update": self._update_status(),
        }
        if portrait:
            snapshot["portrait_data_uri"] = self._portrait_data_uri()
        return snapshot

    # -- live pump -----------------------------------------------------------------------------------------

    def meter_payload(self):
        local = self.meter.read()
        captions = self.captions.read()
        speaking = self.speaking(local)
        rms, peak = levels(local["bands"]) if local else (0.0, 0.0)
        return {"active": speaking["active"], "rms": rms, "peak": peak,
                "bands": [round(v, 3) for v in local["bands"]] if local else [0.0, 0.0, 0.0, 0.0],
                "captions": captions, "status_label": speaking["status_label"], "title": speaking["title"],
                "agent": speaking["agent"], "voice_name": speaking["voice_name"], "source": speaking["source"]}

    def pump_once(self):
        """One meter tick: push only when something changed. Returns the next interval in seconds."""
        payload = self.meter_payload()
        if payload != self._last_meter:
            self._last_meter = payload
            self.push("meter", payload)
        return 1 / ACTIVE_HZ if payload["active"] or payload["captions"] else 1 / IDLE_HZ

    def _meter_loop(self):
        while not self._stop.is_set():
            try:
                interval = self.pump_once()
            except Exception:  # noqa: BLE001 - the pump never dies on one bad frame
                interval = 1 / IDLE_HZ
            self._wake.wait(interval)
            self._wake.clear()

    def request_refresh(self):
        self._dirty.set()

    def _refresh_loop(self):
        while not self._stop.is_set():
            self._dirty.wait()
            if self._stop.is_set():
                return
            # Coalesce a burst of hub events into one read and one push.
            self._stop.wait(self.debounce)
            self._dirty.clear()
            if self._stop.is_set():
                return
            try:
                self.refresh(state=self._events_mode != "streaming" or self._hub_state is None)
                self.push("state", self.snapshot())
            except Exception:  # noqa: BLE001
                pass

    def handle_event(self, kind, data):
        """One hub SSE event: a state event replaces the hub state; every event refreshes Home."""
        self._last_event_at = time.monotonic()
        if kind == "state" and isinstance(data, dict) and isinstance(data.get("devices", []), list):
            self._set_state(data)
        self.request_refresh()

    def _hub_loop(self):
        backoff = 1
        while not self._stop.is_set():
            backend = self.backend
            if backend is None:
                self._stop.wait(1)
                continue
            if isinstance(backend, LocalBackend) and not backend.voice_enabled:
                self._events_mode = "polling"
                self._fetch_state()
                self.request_refresh()
                self._stop.wait(POLL_LOCAL_S)
                continue
            since = time.monotonic()
            try:
                stream = backend.events(self._stop)
                opened = False
                for kind, data in stream:
                    if not opened:
                        opened = True
                        self._events_mode = "streaming"
                    self.handle_event(kind, data)
                    if self._stop.is_set():
                        return
            except PairingRejected as exc:
                self._pairing_rejected(exc)
                self.push("state", self.snapshot())
                return
            except Exception as exc:  # noqa: BLE001 - reconnect with backoff
                with self._lock:
                    self._last_error = _error(exc)
            if self._stop.is_set():
                return
            with self._lock:
                self._events_mode = "offline"
                was_connected, self._connected = self._connected, False
            if was_connected:
                self.push("state", self.snapshot())
            if time.monotonic() - since >= 15:
                backoff = 1
            self._stop.wait(backoff)
            backoff = min(backoff * 2, 30)
            # Reconnecting: read the state and Home activity again before the stream resumes.
            self._fetch_state()
            self.request_refresh()

    # -- page API: state and controls ------------------------------------------------------------------

    @_safe
    def get_state(self):
        if self._hub_state is None and self.backend is not None:
            self.refresh()
        if self._voices is None and self._connected:
            self._load_voices()
        return self.snapshot(portrait=True)

    def _require_backend(self):
        if self.backend is None:
            raise BackendError("Pair this PC with your hub first.")
        return self.backend

    def _after_control(self, result):
        if isinstance(result, dict) and isinstance(result.get("you"), str) and isinstance(result.get("devices"), list):
            self._set_state(result)
        else:
            self._fetch_state()
        self.request_refresh()
        return dict(self.snapshot(), ok=True)

    @_safe
    def set_speaker(self, device_id):
        if not isinstance(device_id, str) or not 0 < len(device_id) <= 128:
            raise ValueError("Choose a speaker.")
        return self._after_control(self._require_backend().speaker(device_id))

    @_safe
    def toggle_mute(self):
        state = self._hub_state if isinstance(self._hub_state, dict) else {}
        return self._after_control(self._require_backend().mute(state.get("muted") is not True))

    @_safe
    def skip(self):
        self._require_backend().skip()
        return {"ok": True}

    @_safe
    def toggle_pin(self):
        return self.save_prefs({"pinned": not self.prefs()["pinned"]})

    @_safe
    def toggle_compact(self):
        compact = not self.prefs()["compact"]
        result = self.save_prefs({"compact": compact})
        width = HOME_SIZE[0]
        self._resize(width, COMPACT_HEIGHT if compact else HOME_SIZE[1])
        return result

    # -- threads and attention -----------------------------------------------------------------------------

    @_safe
    def get_threads(self):
        cards = session_rows(self._require_backend().sessions())
        rows = []
        for card in cards[:200]:
            rows.append({"origin": card["origin"], "thread": card["thread"], "title": thread_title(card),
                         "agent": plain(card.get("agent"), 48), "machine": plain(card.get("machine"), 100),
                         "project": plain(card.get("project"), 120), "pinned": card.get("pinned") is True,
                         "at": card.get("at") if type(card.get("at")) in (int, float) else None})
        rows.sort(key=lambda row: row["at"] or 0, reverse=True)
        return {"ok": True, "threads": rows}

    @_safe
    def get_thread(self, origin, thread_id):
        if not isinstance(origin, str) or not isinstance(thread_id, str):
            raise ValueError("Invalid thread identity.")
        session, messages = parse_thread(self._require_backend().thread(origin, thread_id))
        return {"ok": True, "session": session, "messages": messages}

    @_safe
    def send_reply(self, origin, thread_id, text):
        if not isinstance(origin, str) or not isinstance(thread_id, str) or not origin or not thread_id:
            raise ValueError("Invalid thread identity.")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Write a reply first.")
        if len(text) > REPLY_MAX:
            raise ValueError("That reply is too long.")
        target = {"origin": origin, "thread": thread_id, "via": "text"}
        outcome = deliver_text(self._require_backend(), target, text, receipt_key=secrets.token_hex(16))
        self.request_refresh()
        return {"ok": outcome.status in SETTLED, "status": outcome.status, "code": outcome.code}

    @_safe
    def get_attention(self):
        backend = self._require_backend()
        rows, issues = backend.attention_threads()
        try:
            requests = backend.approvals().get("requests", [])
        except BackendError:
            requests = []
        approvals = needs_you_approvals(requests, delegated_keys(rows))
        threads = [inbox_item(row) for row in rows if isinstance(row, dict) and not is_delegated_row(row)]
        with self._lock:
            self._approvals = approvals
        return {"ok": True, "threads": threads, "approvals": list(approvals), "issues": len(issues),
                "attention_count": len(threads) + len(approvals)}

    @_safe
    def decide_approval(self, approval_id, decision):
        result = self._require_backend().answer_approval(approval_id, decision)
        self.request_refresh()
        return {"ok": True, "result": result if isinstance(result, dict) else {}}

    # -- preferences ------------------------------------------------------------------------------------------

    @_safe
    def save_prefs(self, patch):
        """Validate, merge into tray.json (keeping every other key) and apply to the window."""
        if not isinstance(patch, dict) or not patch:
            raise ValueError("Nothing to save.")
        changes = {}
        for name, value in patch.items():
            if name not in PREFS:
                raise ValueError(f"Unknown preference: {name}")
            changes[PREFS[name][0]] = _pref_value(name, value)
        persisted = False
        with self._lock:
            if self.config is not None and not self.profile_refused:
                # Re-read so a key another Hearwire window wrote since start is never lost.
                try:
                    current = load_settings(self.config)
                except FileNotFoundError:
                    current = {}
                merged = {**current, **changes}
                save_settings(self.config, merged)
                persisted = True
                self.settings = {**self.settings, **merged}
            else:
                # tray.json went unread at start: never replace the owner's file with a partial one.
                self.settings = {**self.settings, **changes}
            prefs = self.prefs()
        controller = self.controller
        if controller is not None:
            if "pinned" in patch:
                controller.set_pinned(prefs["pinned"])
            if "theme" in patch or "glass" in patch:
                controller.apply_glass(dark=prefs["theme"] != "light", backdrop=prefs["glass"])
        return {"ok": True, "persisted": persisted, "prefs": prefs}

    # -- sound mix and voices ------------------------------------------------------------------------------------

    def _mix_context(self):
        import sound_mix

        root = str(self.sound_root)
        config = sound_mix.read_config(root)
        filtered = sound_mix.filter_available(root, config)
        live = False
        if filtered:
            try:
                import audio_route

                live = sound_mix.win_tap_available(config) or audio_route.live(root)
            except Exception:  # noqa: BLE001
                live = False
        return sound_mix, root, config, filtered, live

    def _sound_mix(self):
        try:
            sound_mix, root, config, filtered, live = self._mix_context()
            mix = sound_mix.load(root, config, live if filtered else None)
        except Exception:  # noqa: BLE001
            return {"available": False}
        return dict(mix.as_dict(), available=True, filtered=bool(filtered),
                    previewing=self._preview_stop is not None and not self._preview_stop.is_set())

    @_safe
    def save_sound_mix(self, patch):
        if not isinstance(patch, dict):
            raise ValueError("Invalid sound mix.")
        sound_mix, root, config, filtered, live = self._mix_context()
        current = sound_mix.load(root, config, live if filtered else None)
        unknown = set(patch) - set(current.as_dict())
        if unknown:
            raise ValueError("Unknown sound mix setting.")
        mix = sound_mix.parse({**current.as_dict(), **patch}, current)
        saved = sound_mix.save(root, mix)
        return dict(saved.as_dict(), ok=True, available=True, filtered=bool(filtered))

    @_safe
    def preview_sound_mix(self):
        """Play (or stop) the Sound mix sample on Bella's physical output, with the saved values."""
        if self._preview_stop is not None and not self._preview_stop.is_set():
            self._preview_stop.set()
            return {"ok": True, "previewing": False}
        if sys.platform != "win32":
            raise BackendError("The sound mix preview plays on Windows only.")
        from .. import mix_route
        from ..mix_preview import SR, render

        sound_mix, root, config, filtered, live = self._mix_context()
        mix = sound_mix.load(root, config, live if filtered else None)
        stop = threading.Event()
        self._preview_stop = stop

        def play():
            try:
                samples = render(mix, filtered=live, config=dict(config))[0]
                mix_route.play(samples, SR, root, stop)
            except Exception as exc:  # noqa: BLE001 - shown in Settings
                self._last_error = _error(exc) if str(exc) else "The preview stopped."
            finally:
                stop.set()
                self.push("state", self.snapshot())

        threading.Thread(target=play, name="hw-webview-mix-preview", daemon=True).start()
        return {"ok": True, "previewing": True}

    def _load_voices(self):
        backend = self.backend
        if backend is None or not getattr(backend, "voice_enabled", False):
            return
        try:
            catalogue = backend.voice_catalog()
        except Exception:  # noqa: BLE001 - voices are optional
            return
        if not valid_voice_catalogue(catalogue):
            return
        default = catalogue["default"]
        self._voices = [{"id": v["id"], "name": plain(v["name"], 64), "accent": plain(v["accent"], 32),
                         "installed": v["installed"], "status": plain(v["status"], 24),
                         "selected": v["id"] == default} for v in catalogue["voices"][:100]]

    @_safe
    def set_voice(self, voice_id):
        if not isinstance(voice_id, str) or not _VOICE.fullmatch(voice_id):
            raise ValueError("Choose a voice.")
        self._require_backend().select_voice(voice_id)
        self._load_voices()
        return {"ok": True, "voices": list(self._voices or ())}

    # -- updates -----------------------------------------------------------------------------------------------

    def _saved_latest(self):
        return self._feed.saved_release(self.settings.get("update_latest"))

    def _available(self):
        latest = self._saved_latest()
        return latest if latest is not None and latest > self._installed else None

    def _artifact(self):
        release = self._available()
        saved = self.settings.get("update_artifact")
        if release is None or not isinstance(saved, dict) or saved.get("key") != release.key:
            return None
        try:
            return self._feed.artifact({k: v for k, v in saved.items() if k != "key"})
        except self._feed.FeedError:
            return None

    def _update_status(self):
        latest = self._saved_latest()
        state = self.settings.get("update_state")
        available = self._available()
        return {"state": state if state in self._feed.STATES else "unchecked",
                "installed": self._installed.label(), "latest": latest.label() if latest else None,
                "available": available is not None, "has_artifact": self._artifact() is not None,
                "busy": self._update["busy"], "stage": self._update["stage"],
                "progress": self._update["progress"], "error": self._update["error"],
                "checked_at": self.settings.get("update_checked_at")}

    def _save_update(self, **changes):
        with self._lock:
            if self.config is not None and not self.profile_refused:
                try:
                    current = load_settings(self.config)
                except FileNotFoundError:
                    current = {}
                try:
                    save_settings(self.config, {**current, **changes})
                    self.settings = {**self.settings, **current, **changes}
                    return
                except OSError:
                    pass
            self.settings = {**self.settings, **changes}

    @_safe
    def check_updates(self):
        if self._update["busy"]:
            return dict(self._update_status(), ok=True)
        self._update.update(busy=True, stage="checking", progress=None, error=None)
        self.push("update", self._update_status())
        try:
            fetch = self._fetch or self._feed.fetch
            result = self._feed.check(PLATFORM, fetch=fetch)
            now = self.clock()
            changes = {"update_checked_at": now, "update_state": result.state}
            if result.state in self._feed.READ_STATES:
                latest = result.latest
                package = latest.artifact if latest is not None else None
                changes.update(update_ok_at=now, update_latest=latest.as_dict() if latest is not None else None,
                               update_artifact={"key": latest.key, **package.as_dict()} if package else None)
            self._save_update(**changes)
        finally:
            self._update.update(busy=False, stage=None)
        status = self._update_status()
        self.push("update", status)
        return dict(status, ok=True)

    def _progress(self, stage, fraction):
        self._update.update(stage=stage, progress=None if fraction is None else round(float(fraction), 3))
        self.push("update", self._update_status())

    def relaunch_argv(self, pid=None):
        """The detached helper that waits for this app to exit, then reopens the WebView panel."""
        from ..updates import RELAUNCH_HELPER, SPEAKER_TASK, pythonw, speaker_managed

        executable = pythonw()
        app = [str(executable), str(self._update_root / "desktop" / "windows" / "webview_app.py")]
        if self.config is not None:
            app += ["--config", str(self.config)]
        plan = {"pid": os.getpid() if pid is None else pid, "root": str(self._update_root), "tray": app,
                "speaker": speaker_managed(self._update_root), "task": SPEAKER_TASK}
        return [str(executable), "-I", "-c", RELAUNCH_HELPER, json.dumps(plan)]

    def _default_relaunch(self):
        import subprocess

        options = dict(cwd=str(self._update_root), close_fds=True, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        detached = 0x00000008 | 0x00000200
        try:
            return subprocess.Popen(self.relaunch_argv(), creationflags=detached | 0x01000000, **options)
        except OSError:
            return subprocess.Popen(self.relaunch_argv(), creationflags=detached, **options)

    @_safe
    def install_update(self):
        """Download, verify and install the published package with live progress, then relaunch."""
        if self._update["busy"]:
            return dict(self._update_status(), ok=True)
        feed = self._feed
        release, package = self._available(), self._artifact()
        blocker = feed.install_blocker(self._update_root) if package is not None else None
        if release is None or package is None or blocker is not None:
            self._update["error"] = blocker or "No verified update package is published for this build."
            return dict(self._update_status(), ok=False, error=self._update["error"],
                        download_page=feed.download_page(PLATFORM))
        self._update.update(busy=True, stage="downloading", progress=0.0, error=None)
        target = feed.Check(feed.NEWER, PLATFORM, self._installed, feed.Release(release.version, release.build, package))

        def work():
            try:
                outcome = feed.download_and_install(target, root=self._update_root, on_progress=self._progress,
                                                    fetch_bytes=self._fetch_bytes)
            except feed.InstallError as exc:
                self._update.update(busy=False, stage=None, progress=None,
                                    error=str(exc) or "it could not be installed")
                self.push("update", self._update_status())
                return
            except Exception as exc:  # noqa: BLE001 - current version kept
                self._update.update(busy=False, stage=None, progress=None,
                                    error=f"unexpected error ({type(exc).__name__})")
                self.push("update", self._update_status())
                return
            self._update.update(stage="restarting", progress=None)
            self.push("update", self._update_status())
            try:
                (self._relaunch or self._default_relaunch)()
            except (OSError, ValueError) as exc:
                label = getattr(getattr(outcome, "release", None), "label", lambda: "The update")()
                self._update.update(busy=False, stage=None,
                                    error=f"{label} is installed. Quit and reopen Hearwire to finish "
                                          f"({type(exc).__name__}).")
                self.push("update", self._update_status())
                return
            if not self._stop.wait(0.7):  # let "Restarting Hearwire…" paint first
                self.quit_app()

        self._install_thread = threading.Thread(target=work, name="hw-webview-update", daemon=True)
        self._install_thread.start()
        status = self._update_status()
        self.push("update", status)
        return dict(status, ok=True)

    # -- pairing ---------------------------------------------------------------------------------------------

    @_safe
    def pair(self, url, address="", confirmed=False):
        """Pair with a ``hearwire://pair?...`` link (or a code plus ``address``).

        The first call returns the same hub-address review the Tk tray shows; the page asks the
        owner and calls again with ``confirmed=True``. Only then is anything sent to the hub."""
        from ..backend import resolves_to_tailnet
        from ..presentation import needs_lookup, pairing_details, pairing_prompts

        if not isinstance(url, str) or not isinstance(address, str):
            raise ValueError("Paste a Hearwire pairing link.")
        origin, token = pairing_details(url, address)
        previous = self.settings.get("url") if isinstance(self.settings.get("url"), str) else None
        tailnet = resolves_to_tailnet(origin) if needs_lookup(origin) else False
        if confirmed is not True:
            try:
                from hook import routing

                configured = routing.settings.get("hub_url")
            except Exception:  # noqa: BLE001
                configured = None
            prompts = [{"title": title, "message": message} for title, message in
                       pairing_prompts(origin, previous, configured_hub=configured, resolve=lambda _o: tailnet)]
            return {"ok": False, "review": True, "url": origin, "prompts": prompts}
        if self.profile_refused:
            raise BackendError("Hearwire couldn’t read its saved preferences, so it won’t replace them.")
        preferences = dict(self.settings, mode="remote", url=origin)
        preferences.pop("hub_url", None)
        preferences.pop("voice_display_name", None)
        backend = make_backend(preferences, token, self.device, self.local_root)
        state = backend.check_pairing()
        preferences["device"] = state["you"]
        if self.config is not None:
            save_pairing(self.config, preferences, token)
        old, self.backend = self.backend, backend
        if isinstance(old, RemoteBackend) and old is not backend:
            try:
                old.shutdown()
            except Exception:  # noqa: BLE001
                pass
        with self._lock:
            self.settings = preferences
            self._voices = None
        self._set_state(state)
        self.request_refresh()
        return dict(self.snapshot(), ok=True, url=origin)

    # -- window -------------------------------------------------------------------------------------------

    @_safe
    def report_hotspots(self, rects):
        from .win32_window import sanitize_rects

        kept = sanitize_rects(rects)
        if self.controller is not None:
            kept = self.controller.set_hotspots(rects)
        return {"ok": True, "count": len(kept)}

    @_safe
    def start_drag(self):
        moved = self.controller.start_drag() if self.controller is not None else False
        return {"ok": bool(moved)}

    def _resize(self, width, height):
        window = self.window
        if window is not None:
            window.resize(int(width), int(height))

    @_safe
    def resize_window(self, width, height):
        if not all(type(v) in (int, float) and math.isfinite(v) for v in (width, height)):
            raise ValueError("Invalid window size.")
        width = max(WINDOW_MIN[0], min(WINDOW_MAX[0], int(round(width))))
        height = max(WINDOW_MIN[1], min(WINDOW_MAX[1], int(round(height))))
        self._resize(width, height)
        return {"ok": True, "width": width, "height": height}

    @_safe
    def hide_window(self):
        if self.window is not None:
            self.window.hide()
        return {"ok": True}

    @_safe
    def show_window(self):
        if self.window is not None:
            self.window.show()
        return {"ok": True}

    def toggle_window(self):
        """For the tray icon: show a hidden panel, hide a visible one."""
        controller = self.controller
        visible = controller.visible() if controller is not None else True
        return self.hide_window() if visible else self.show_window()

    @_safe
    def quit_app(self):
        window = self.window
        threading.Thread(target=self.close, name="hw-webview-close", daemon=True).start()
        if self.controller is not None:
            self.controller.close()
        if window is not None:
            window.destroy()
        return {"ok": True}

    @_safe
    def open_url(self, url):
        """Open an https address in the default browser. Nothing else leaves the panel."""
        if not isinstance(url, str) or not _OPEN_URL.fullmatch(url):
            raise ValueError("Only https links open from Hearwire.")
        if self.open_external is not None:
            self.open_external(url)
        elif sys.platform == "win32":
            os.startfile(url)  # noqa: S606 - validated https URL, opened by the shell's browser
        else:
            import webbrowser

            webbrowser.open(url)
        return {"ok": True}


class JsApi:
    """The object handed to pywebview as ``js_api``.

    pywebview exposes every public attribute it finds and walks nested objects, so this facade
    holds the bridge under a private name and offers only the page's methods."""

    def __init__(self, bridge):
        self._bridge = bridge

    def get_state(self):
        return self._bridge.get_state()

    def set_speaker(self, device_id):
        return self._bridge.set_speaker(device_id)

    def toggle_mute(self):
        return self._bridge.toggle_mute()

    def skip(self):
        return self._bridge.skip()

    def toggle_pin(self):
        return self._bridge.toggle_pin()

    def toggle_compact(self):
        return self._bridge.toggle_compact()

    def get_threads(self):
        return self._bridge.get_threads()

    def get_thread(self, origin, thread_id):
        return self._bridge.get_thread(origin, thread_id)

    def send_reply(self, origin, thread_id, text):
        return self._bridge.send_reply(origin, thread_id, text)

    def get_attention(self):
        return self._bridge.get_attention()

    def decide_approval(self, approval_id, decision):
        return self._bridge.decide_approval(approval_id, decision)

    def save_prefs(self, patch):
        return self._bridge.save_prefs(patch)

    def save_sound_mix(self, patch):
        return self._bridge.save_sound_mix(patch)

    def preview_sound_mix(self):
        return self._bridge.preview_sound_mix()

    def set_voice(self, voice_id):
        return self._bridge.set_voice(voice_id)

    def check_updates(self):
        return self._bridge.check_updates()

    def install_update(self):
        return self._bridge.install_update()

    def pair(self, url, address="", confirmed=False):
        return self._bridge.pair(url, address, confirmed)

    def report_hotspots(self, rects):
        return self._bridge.report_hotspots(rects)

    def start_drag(self):
        return self._bridge.start_drag()

    def resize_window(self, width, height):
        return self._bridge.resize_window(width, height)

    def hide_window(self):
        return self._bridge.hide_window()

    def show_window(self):
        return self._bridge.show_window()

    def quit_app(self):
        return self._bridge.quit_app()

    def open_url(self, url):
        return self._bridge.open_url(url)
