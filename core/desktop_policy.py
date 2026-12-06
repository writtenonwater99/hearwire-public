"""Desktop end of the opt-in hub speech policy. No input capture or audio streams."""
if __name__ == "__main__":  # run by path from core/: hook/ and desktop/ live at the checkout root
    import sys as _sys
    from os.path import abspath as _abspath, dirname as _dirname
    if _dirname(_dirname(_abspath(__file__))) not in _sys.path:
        _sys.path.insert(1, _dirname(_dirname(_abspath(__file__))))
from contextlib import contextmanager, suppress
import ctypes
import json
import os
from pathlib import Path
import re
import ssh_spool
import subprocess
import sys
import threading
import time
import uuid

import audio_route
import policy_job
import relay_client
from hook import routing
from hub_store import GROUP_ID, write


PROGRESS_MAX_S = 90
ENDED_PREFIX = policy_job.PROGRESS_ENDED
LINK_PREFIX = ".progress-link-"


def progress_key(value):
    return isinstance(value, str) and GROUP_ID.fullmatch(value) is not None


@contextmanager
def progress_connection(spool):
    """Queued progress expires when this relay stream can no longer receive cancellations."""
    folder = Path(spool)
    routes = folder / policy_job.PROGRESS_ROUTES
    for previous in folder.glob(LINK_PREFIX + "*"):
        old_link = previous.name[len(LINK_PREFIX):]
        if progress_key(old_link):
            try:
                previous.unlink(missing_ok=True)
                (routes / old_link).unlink(missing_ok=True)
                for route_file in routes.glob(f"{old_link}-*.json"):
                    route_file.unlink(missing_ok=True)
            except OSError:
                pass  # Its original short deadline still applies.
    link = uuid.uuid4().hex
    marker = folder / (LINK_PREFIX + link)
    active = False

    def stamp(job):
        nonlocal active
        if not active:
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            with marker.open("xb"):
                pass
            active = True
        if job.get("_origin") and job.get("_thread") and "_progress_turn_at" in job and progress_key(job.get("_progress_key")):
            routes.mkdir(mode=0o700, exist_ok=True)
            route_path = routes / f"{link}-{job['_progress_key']}.json"
            write(route_path, json.dumps(dict(origin=job["_origin"], thread=job["_thread"],
                                              since=job["_progress_turn_at"], until=job["_progress_until"],
                                              key=job["_progress_key"])))
        job["_progress_link"] = link

    try:
        yield stamp
    finally:
        if active:
            marker.unlink(missing_ok=True)
            with suppress(OSError):
                (routes / link).unlink(missing_ok=True)
                for route_file in routes.glob(f"{link}-*.json"):
                    route_file.unlink(missing_ok=True)


def end_progress(spool, key):
    """Only the addressed turn loses its lease, including jobs yet to reach the speaker."""
    if not progress_key(key):
        raise ValueError("invalid progress key")
    folder = Path(spool)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    write(folder / (ENDED_PREFIX + key), "")
    cutoff = time.time() - 3 * PROGRESS_MAX_S
    with os.scandir(folder) as entries:
        for entry in entries:
            if entry.name.startswith(ENDED_PREFIX) and progress_key(entry.name[len(ENDED_PREFIX):]):
                try:
                    if entry.is_file(follow_symlinks=False) and entry.stat(follow_symlinks=False).st_mtime < cutoff:
                        os.unlink(entry.path)
                except OSError:
                    continue  # An expired marker can be collected on a later turn.


def progress_obsolete(spool, job):
    if "_progress_key" not in job:
        return False
    key = job.get("_progress_key")
    until = job.get("_progress_until")
    now = time.time()
    if not progress_key(key) or type(until) not in (float, int) or not now < until <= now + PROGRESS_MAX_S + 30:
        return True
    folder = Path(spool)
    link = job.get("_progress_link")
    if not progress_key(link) or not (folder / (LINK_PREFIX + link)).is_file():
        return True
    try:
        (folder / (ENDED_PREFIX + key)).lstat()
    except FileNotFoundError:
        return False
    except OSError:
        pass  # A progress update of uncertain freshness can be skipped.
    return True


def unwrap(owner, record, now, me, stale):
    """Resolve the raw owner or addressed policy envelope before normal speech dispatch."""
    kind = record.get("hook_event_name")
    if kind not in ("PolicySpeech", "PolicyProgress"):
        if owner == "policy":
            return None, "owner"
        if owner == ":policy":
            owner = "policy"  # legacy selected device whose literal name collides with the sentinel
        if owner != me or record.get("to", me) != me:
            return None, "owner"
        if kind == 'DesktopReply':
            speech = record.get('speech')
            if record.get('to') != me or not isinstance(speech, dict) or not ssh_spool.ordinary_reply(speech):
                return None, 'bad'
            record = dict(speech, _spooled_at=record.get('_spooled_at'))
        record.pop("_policy_headphones_only", None)
        record.pop("_policy_line", None)
        record.pop("_policy_priority", None)
        record.pop("_policy_replay", None)
        record.pop("_progress_key", None)
        record.pop("_progress_until", None)
        record.pop("_progress_link", None)
        record.pop("_progress_kind", None)
        record.pop("_progress_multi_thread", None)
        record.pop("_timing", None)
        return record, None
    selected = "policy" if owner == ":policy" else owner
    if owner == "muted" or (kind == "PolicyProgress" and owner != "policy" and selected != me):
        return None, "owner"
    stamp = record.get("_spooled_at")
    if type(stamp) not in (float, int) or not now - stale <= stamp <= now + 30:
        return None, "stale"
    targets = record.get("targets")
    speech = record.get("speech")
    line = record.get("line")
    only = record.get("headphones_only", False)
    if (not isinstance(targets, list) or not all(isinstance(t, str) and not routing.check(device=t) for t in targets)
            or not isinstance(speech, dict) or not isinstance(line, str) or not GROUP_ID.fullmatch(line)
            or type(only) is not bool):
        return None, "bad"
    if me not in targets:
        return None, "owner"
    payload = dict(speech, _spooled_at=stamp, _policy_line=line, _policy_headphones_only=only)
    payload.pop("_progress_link", None)  # assigned locally for this stream
    if kind == "PolicyProgress":
        until = speech.get("_progress_until")
        if (not progress_key(speech.get("_progress_key")) or type(until) not in (float, int)
                or not stamp < until <= stamp + PROGRESS_MAX_S or not now < until):
            return None, "stale"
        since = speech.get("_progress_turn_at", stamp)
        if type(since) not in (int, float) or not 0 < since <= stamp + 3:
            return None, "bad"
        payload["_progress_turn_at"] = since
        if (type(speech.get("version")) is not int or speech["version"] != 1 or speech.get("kind") != "speak"
                or record.get("priority") != "routine" or record.get("replay") is not False
                or any(key in speech for key in ("hook_event_name", "_mcp", "_reply_line", "_mcp_card"))):
            return None, "bad"
        if payload.get("_progress_kind") not in ("opening", "needs"):
            payload.pop("_progress_kind", None)
        if payload.get("_progress_multi_thread") is not True:
            payload.pop("_progress_multi_thread", None)
    else:
        payload.pop("_progress_key", None)
        payload.pop("_progress_until", None)
        payload.pop("_progress_kind", None)
        payload.pop("_progress_multi_thread", None)
    payload.pop("_policy_priority", None)
    if isinstance(record.get("priority"), str):
        payload["_policy_priority"] = record["priority"]
    if "replay" in record:
        payload["_policy_replay"] = record["replay"] is True
    return payload, None


def activity(now):
    """Time of last session input, without subscribing to or inspecting individual events."""
    try:
        if sys.platform == "win32":
            class LastInput(ctypes.Structure):
                _fields_ = [("cbSize", ctypes.c_uint32), ("dwTime", ctypes.c_uint32)]
            info = LastInput()
            info.cbSize = ctypes.sizeof(info)
            if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
                return None
            elapsed = ((ctypes.windll.kernel32.GetTickCount() - info.dwTime) & 0xffffffff) / 1000
        elif sys.platform == "darwin":
            cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
            idle = cg.CGEventSourceSecondsSinceLastEventType
            idle.argtypes = [ctypes.c_int, ctypes.c_uint32]
            idle.restype = ctypes.c_double
            elapsed = idle(0, 0xffffffff)  # combined session, any input event
        elif os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
            elapsed = float(subprocess.check_output(["xprintidle"], timeout=2, stderr=subprocess.DEVNULL)) / 1000
        else:
            return None
        if 0 <= elapsed <= now:
            return now - elapsed
    except (AttributeError, OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


class HeadphonesUnavailable(Exception):
    pass


def private_output(sd, dev):
    """Pin a recognizable headphone endpoint, rejecting aliases and ambiguous speaker ports."""
    try:
        if dev is None:
            dev = sd.default.device[1]
        if dev >= 0:
            info = sd.query_devices(dev)
            name = info["name"].casefold()
            host = sd.query_hostapis()[info["hostapi"]]["name"].casefold()
            if (host in ("windows wasapi", "wasapi", "core audio", "alsa")
                    and info["max_output_channels"] and not audio_route.is_virtual(name)
                    and not re.search(r"speaker|default|virtual|monitor", name)
                    and re.search(r"\b(headphones?|headsets?|earbuds?|earphones?|airpods?)\b", name)):
                return dev
    except Exception:
        pass
    raise HeadphonesUnavailable()


def probe():
    """Run in a short-lived process so PortAudio enumerates current endpoints every time."""
    import sounddevice as sd
    config = {}
    for path in (routing.ROOT / "config.json", routing.local):
        if path.exists():
            config.update(json.loads(path.read_text(encoding="utf-8-sig")))
    if sys.platform == "win32":
        dev = audio_route.resolve_output(sd, config)
    else:
        want = str(config.get("output_device") or "").strip().casefold()
        dev = next((i for i, row in enumerate(sd.query_devices()) if want and row["max_output_channels"]
                    and row["hostapi"] == sd.default.hostapi and want in row["name"].casefold()), None)
    private_output(sd, dev)


def report_ticks(stderr, ssh, directory, me, log, *, playback=None, local_root=None):
    """The heartbeat requests only the device signals enabled on the hub."""
    if stderr is None:
        return

    def follow():
        for tick in stderr:
            command, _, requested = tick.strip().partition(" ")
            if command == "hearwire-wake-tick" and playback is not None:
                try:
                    playback()
                except (OSError, ValueError, subprocess.SubprocessError) as e:
                    log(f"wake playback heartbeat: {e!r}")
                continue
            fields = set(requested.split())
            if command != "hearwire-policy-tick" or not fields or fields - {"activity", "headphones"}:
                continue
            try:
                now = time.time()
                event = dict(hook_event_name="PolicyDevice", device=me, _spooled_at=now)
                last = activity(now) if "activity" in fields else None
                if last is not None:
                    event["activity"] = last
                if "headphones" in fields:
                    try:
                        result = subprocess.run([sys.executable, __file__], capture_output=True, timeout=5)
                        if result.returncode in (0, 1):
                            event["headphones"] = result.returncode == 0
                    except (OSError, subprocess.SubprocessError):
                        pass  # idle time remains useful without a working audio driver
                if "activity" not in event and "headphones" not in event:
                    continue
                if local_root is not None:
                    from relay_writes import dispatch

                    dispatch(local_root, me, "policy", event, local=True)
                    continue
                if relay_client.enabled():
                    relay_client.request(ssh, "policy", event, timeout=8)
                    continue
                ssh_spool.send_report(ssh, directory, 'policy', (json.dumps(event) + '\n').encode(), timeout=8)
            except (OSError, ValueError, subprocess.SubprocessError) as e:
                log(f"policy heartbeat: {e!r}")

    threading.Thread(target=follow, daemon=True, name="policy-heartbeat").start()


if __name__ == "__main__":
    try:
        probe()
    except HeadphonesUnavailable:
        sys.exit(1)
    except Exception:
        sys.exit(2)
