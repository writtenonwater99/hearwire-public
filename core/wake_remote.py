"""Bounded text-only wake handoff shared by HTTP and the origin-bound SSH broker."""
if __name__ == "__main__":  # run by path from core/: hook/ and desktop/ live at the checkout root
    import sys as _sys
    from os.path import abspath as _abspath, dirname as _dirname
    if _dirname(_dirname(_abspath(__file__))) not in _sys.path:
        _sys.path.insert(1, _dirname(_dirname(_abspath(__file__))))
import hashlib
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time
import uuid

import hub_store as store
import router_language
import talkback

MAX_BODY = 24_576
DRAFT_S = 55
HOLD_S = 60
PLAYBACK_POLL_S = 2
PLAYBACK_TAIL_S = 8
PLAYBACK_LEASE_S = 120
PLAYBACK_FRESH_S = 12
PLAYBACK_SEEN_S = 35  # The hub machine's local speaker refreshes seen every 30 seconds.
MONITOR_FRESH_S = 20
MONITOR_FILE = "wake-monitor"
SETTLE_NS = 2_000_000_000
PLAYBACK_OFFERS = 64
PLAYBACK_BYTES = 24_576
HEX = re.compile(r"[0-9a-f]{64}")


def auto_send_enabled():
    from hook.routing import load

    return load()[0].get("auto_send_voice") is True


def can_auto_send(draft, *, auto_send_voice):
    """The wake rule used by the review UI and by each delivery authority."""
    candidates = draft.get("candidates")
    return (auto_send_voice is True and draft.get("owner_enrolled") is True
            and draft.get("verification") == "pass" and draft.get("risky") is False
            and draft.get("verdict") == "send" and isinstance(candidates, list) and len(candidates) == 1)


def state_path(root, device, folder):
    from relay_writes import child, checked

    return child(checked(root, directory=True), folder, store.device_id(device) + ".json")


def offer_seconds(chars, *, tracked):
    # Allow a thread announcement and slow delivery of short cues.
    chars = min(chars, 16384) if type(chars) is int and chars >= 0 else 40
    return min(PLAYBACK_LEASE_S if tracked else 28, 5 + chars / 8 + PLAYBACK_TAIL_S)


def playback(root, device, line, *, complete=False, seconds=PLAYBACK_LEASE_S):
    from relay_writes import checked

    if (not isinstance(device, str) or not store.ID.fullmatch(device)
            or not isinstance(line, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", line)):
        return
    checked(root / ".lock")
    with store.locked(root):
        _playback_locked(root, device, {line: None if complete else seconds}, complete)


def _playback_locked(root, device, lines, complete):
    from relay_writes import read

    path = state_path(root, device, "wake-playback")
    now = time.time()
    current = playback_offers(read(path, PLAYBACK_BYTES, "{}"))
    offers = {key: until for key, until in current.items() if until > now}
    for line, seconds in lines.items():
        if complete:
            if line in current:
                offers[line] = now + PLAYBACK_TAIL_S if seconds is None else seconds
        else:
            offers[line] = max(now + seconds, offers.get(line, 0))
    while len(offers) > PLAYBACK_OFFERS + 1:
        oldest = next(key for key in offers if key)
        offers[""] = max(offers.get("", 0), offers.pop(oldest))
    store.write(path, json.dumps({"offers": offers}), private=True)


def monitoring(root):
    from relay_writes import checked

    try:
        return -1 <= time.time() - checked(root / MONITOR_FILE).stat().st_mtime < MONITOR_FRESH_S
    except (OSError, ValueError):
        return False


def _stamp(path):
    try:
        stat = path.stat()
        return stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino
    except FileNotFoundError:
        return None


def _remembered(check, folder, stamp):
    # A folder that changed moments ago can change again without its timestamp moving,
    # because the clock ticks coarsely (about 16 ms on Windows). An answer is remembered
    # only once the folder has been still for longer than that; until then it is read again.
    if stamp is not None and abs(time.time_ns() - stamp[0]) < SETTLE_NS:
        return check.__wrapped__(folder, stamp)
    return check(folder, stamp)


@lru_cache(maxsize=16)
def _catalog_wake(folder, stamp):
    # Catalog writers must replace their files, not rewrite them in place.
    from relay_writes import checked, read

    if stamp is not None:
        for path in checked(folder, directory=True).glob("*.json"):
            if not store.ID.fullmatch(path.stem):
                continue
            try:
                if json.loads(read(path, 1024**2, "{}")).get("wake_word") is True:
                    return True
            except (ValueError, AttributeError):
                continue
    return False


@lru_cache(maxsize=16)
def _consent_wake(root, stamp):
    from wake import grant

    return stamp is not None and grant(root) is not None


def refresh_monitor(root, machine):
    from hook import routing
    from relay_writes import checked
    from wake import directory

    marker = root / MONITOR_FILE
    enabled = bool(machine and _remembered(_consent_wake, routing.ROOT, _stamp(directory(routing.ROOT))))
    if not enabled:
        catalogs = root / "catalogs"
        enabled = _remembered(_catalog_wake, catalogs, _stamp(catalogs))
    if enabled:
        store.write(checked(marker), machine or "", private=True)
    elif marker.exists():
        checked(marker).unlink(missing_ok=True)
    return enabled


def local_sample(root, has_speaker, now):
    from relay_writes import checked, read

    if not has_speaker:
        return dict(at=now, speaking=False, done={})
    try:
        beat = json.loads(read(root / "heartbeat", PLAYBACK_BYTES, "null"))
        if not isinstance(beat, dict):
            beat = dict(at=beat, done={})  # older desktop speaker
        if type(beat.get("at")) not in (int, float) or not 0 <= now - beat["at"] < 8:
            return None
        # A queued line can begin after its offer expires. Treat the backlog
        # as active even while the speaker is between jobs or held.
        try:
            with os.scandir(checked(root / "spool", directory=True)) as entries:
                pending = any(entry.name.endswith(".json") and entry.is_file(follow_symlinks=False)
                              for entry in entries)
        except FileNotFoundError:
            pending = False
        try:
            checked(root / "speaking").stat()
            playing = True
        except FileNotFoundError:
            playing = pending
        done = {line: at for line, at in beat.get("done", {}).items() if 0 <= now - at <= 30}
        return dict(at=now, speaking=playing, done=done)
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def desktop_sample(root, device, obj, *, local=False):
    """Record a fresh playback observation originating from this desktop."""
    from relay_writes import checked, read

    at, speaking, done = (obj.get(key) for key in ("at", "speaking", "done"))
    now = time.time()
    if (not monitoring(root) or not store.ID.fullmatch(device)
            or set(obj) != {"op", "at", "speaking", "done"}
            or type(at) not in (int, float) or not -3 <= now - at < PLAYBACK_FRESH_S
            or type(speaking) is not bool or not isinstance(done, dict) or len(done) > PLAYBACK_OFFERS
            or any(not store.GROUP_ID.fullmatch(key) or type(end) not in (int, float)
                   or not 0 <= at - end <= 30 for key, end in done.items())):
        raise ValueError("Invalid or stale desktop playback observation.")
    checked(root / ".lock")
    checked(root / "devices.json")
    with store.locked(root):
        if not local and not any(row["id"] == device and row["transport"] in store.DESKTOP_TRANSPORTS for row in store.records(root)):
            raise ValueError("Unknown desktop playback device.")
        path = state_path(root, device, "wake-samples")
        previous = json.loads(read(path, 512, "{}"))
        if at <= previous.get("at", 0):
            return {"ok": True}
        if done:
            _playback_locked(root, device, {key: end + PLAYBACK_TAIL_S for key, end in done.items()}, True)
        tail = previous.get("tail", 0)
        if not speaking and (previous.get("speaking") is not False or at - previous.get("at", 0) >= PLAYBACK_FRESH_S):
            tail = now + PLAYBACK_TAIL_S
        store.write(path, json.dumps(dict(at=min(at, now), speaking=speaking, tail=tail)), private=True)
    return {"ok": True}


def monitor_state(root, now, offered):
    from relay_writes import checked, read

    marker = root / MONITOR_FILE
    if not monitoring(root):
        return (now + PLAYBACK_TAIL_S if marker.exists() else 0), 0, {"reason": "monitor_unavailable"}
    valid_until = marker.stat().st_mtime + MONITOR_FRESH_S
    local = read(marker, 120, "")
    selected = read(root / "speaker", 256, "").strip()
    sources = set(offered)
    if store.ID.fullmatch(selected) and selected not in ("unassigned", "muted"):
        sources.add(selected)
    for path in checked(root / "seen", directory=True).glob("*"):
        if store.ID.fullmatch(path.name):
            try:
                if -1 <= now - checked(path).stat().st_mtime < PLAYBACK_SEEN_S:
                    sources.add(path.name)
            except FileNotFoundError:
                pass
    # App playback is covered by offers and receipts, not the desktop sampler.
    apps = {row["id"] for row in store.records(root) if row["transport"] == "app"}
    deadline = 0
    for source in sorted(sources - (apps - {local})):
        path = root / "wake-samples" / (store.device_id(source) + ".json")
        sample = json.loads(read(path, 512, "{}"))
        at = sample.get("at", 0)
        tail = sample.get("tail", 0)
        if (not 0 <= now - at < PLAYBACK_FRESH_S or type(sample.get("speaking")) is not bool
                or type(tail) not in (int, float) or not 0 <= tail <= 1e12):
            return now + PLAYBACK_TAIL_S, 0, {"reason": "no_playback_report", "device": source}
        if sample["speaking"]:
            deadline = max(deadline, now + PLAYBACK_TAIL_S)
        deadline = max(deadline, tail)
        valid_until = min(valid_until, at + PLAYBACK_FRESH_S)
    return deadline, valid_until, {}


def playback_offers(raw):
    entry = json.loads(raw)
    if not isinstance(entry, dict):
        raise ValueError("Invalid wake playback state.")
    offers = entry.get("offers", {entry["line"]: entry.get("until")} if isinstance(entry.get("line"), str) else {})
    if (not isinstance(offers, dict) or len(offers) > PLAYBACK_OFFERS + 1
            or any(type(until) not in (float, int) or not 0 <= until <= 1e12
                   for until in offers.values())):
        raise ValueError("Invalid wake playback state.")
    return offers


def playback_gate(root, now):
    from relay_writes import checked, read

    try:
        folder = checked(root / "wake-playback", directory=True)
        offered = {}
        for path in folder.glob("*.json"):
            until = max(playback_offers(read(path, PLAYBACK_BYTES, "{}")).values(), default=0)
            if until > now:
                offered[path.stem] = until
        deadline, valid_until, reason = monitor_state(root, now, offered)
        return max(max(offered.values(), default=0), deadline), valid_until, reason
    except (OSError, ValueError, TypeError, AttributeError):
        return now + 120, 0, {"reason": "monitor_unavailable"}


def playback_deadline(root):
    return playback_gate(root, time.time())[0]


def hub_speaking(root):
    return playback_deadline(root) > time.time()


def playback_status(root, obj):
    if set(obj) != {"op"}:
        raise ValueError("Invalid wake playback state request.")
    now = time.time()
    deadline, valid_until, reason = playback_gate(root, now)
    return {"speaking": deadline > now or valid_until <= now, "muted": (root / "muted").exists(),
            "fresh_for": max(0, valid_until - now), "reason": playback_reason_text(reason)}


def playback_reason_text(reason):
    if reason.get("reason") == "no_playback_report":
        return f"Waiting for a playback report from {reason['device']}"
    return "Waiting for hub playback monitoring" if reason else ""


def require_quiet(root):
    if hub_speaking(root) or (root / "muted").exists():
        raise ValueError("Hearwire playback is active. Try again when it is quiet.")


def hold_active(root, device):
    from relay_writes import checked, read

    try:
        folder = checked(root / "wake-holds", directory=True)
        return float(read(folder / (store.device_id(device) + ".json"), 128, "0")) > time.time()
    except (OSError, ValueError):
        return True


def set_hold(root, device):
    store.write(state_path(root, device, "wake-holds"), str(time.time() + HOLD_S), private=True)


def require_profile(installed, proof):
    if proof is not None and (not isinstance(proof, str) or not HEX.fullmatch(proof)):
        raise ValueError("Invalid wake profile revision.")
    if installed is not None and installed != proof:
        raise ValueError("The hub has a voiceprint. Install its matching private profile and verifier model on this desktop.")


def prepare(obj, profile):
    if set(obj) != {"op", "profile"}:
        raise ValueError("Invalid wake preparation request.")
    require_profile(profile, obj["profile"])
    return {"ready": True}


def route(root, device, obj, sessions, profile, *, held=False, audit=None, auto_send=False):
    fields = {"op", "text", "language", "verification", "profile", "uncertain"}
    if not isinstance(obj, dict) or set(obj) != fields or obj["op"] != "route":
        raise ValueError("Invalid wake text request.")
    text, language = obj["text"], obj["language"]
    proof, verdict = obj["profile"], obj["verification"]
    if (not isinstance(text, str) or len(text) > talkback.TEXT_MAX or router_language.has_controls(text)
            or not isinstance(language, str) or not re.fullmatch(r"[a-z]{2,3}", language)
            or type(obj["uncertain"]) is not bool
            or verdict not in ("off", "pass", "borderline", "reject")):
        raise ValueError("Invalid wake text or verification metadata.")
    require_profile(profile, proof)
    if profile is not None and verdict == "off":
        raise ValueError("The hub requires local wake speaker verification.")
    if verdict != "off" and proof is None:
        raise ValueError("Wake verification requires a matching profile revision.")
    if verdict == "reject":
        result = dict(talkback.suggest("", []), verdict="rejected_speaker")
    else:
        result = talkback.suggest(text, sessions)
    result.update(verification=verdict, language=language, owner_enrolled=profile is not None,
                  auto_send_voice=auto_send is True,
                  risky=(result["risky"] or obj["uncertain"] or held or hold_active(root, device)
                         or verdict == "borderline" or talkback.risky(result["message"], language)))
    issue(root, device, result, profile)
    if audit is not None:
        audit(device, result)
    else:
        store.talk(root, "log", json.dumps(dict(id=uuid.uuid4().hex, mic=device, transcript=result["transcript"],
                       verdict=result["verdict"], verification=verdict, candidates=[c["label"] for c in result["candidates"]])))
    return result


class TicketError(ValueError):
    def __init__(self, code, message, *, status=409):
        super().__init__(message)
        self.code, self.status = code, status


def issue(root, device, result, profile, *, phone=False):
    result["wake_auto_send"] = can_auto_send(result, auto_send_voice=result["auto_send_voice"])
    ticket = uuid.uuid4().hex
    with store.locked(root):
        path = state_path(root, device, "wake-drafts")
        path.unlink(missing_ok=True)
        if result["verification"] in ("borderline", "reject"):
            set_hold(root, device)
        if result["message"]:
            candidates = result["candidates"] or (result["sessions"] if result["verdict"] in ("ask", "none") else [])
            targets = [[c["origin"], c["thread"]] for c in candidates if c.get("route")
                       and c.get("online") is not False]
            result["wake_auto_send"] &= len(targets) == 1
            if phone and (len(targets) != 1 or result["verdict"] != "send"):
                return
            grant = dict(id=ticket, expires=time.time() + DRAFT_S, content=ticket_content(result["message"]),
                         profile=profile, targets=targets, verdict=result["verdict"], phone=phone,
                         verification=result["verification"], owner_enrolled=profile is not None,
                         candidates=targets if result["wake_auto_send"] else [],
                         risky=result["risky"], language=result["language"])
            store.write(path, json.dumps(grant), private=True)
            if phone:
                result["wake_ticket"] = ticket
    if not phone:
        for field in ("candidates", "sessions"):
            for target in result[field]:
                target.update(wake_ticket=ticket, via="voice")


def ticket_content(text):
    return hashlib.sha256(text.encode("utf8")).hexdigest()


def claim(root, device, obj, profile, *, held=False, auto_send=False, phone=False, quiet=None):
    from relay_writes import read

    if (not isinstance(obj, dict) or set(obj) != {"op", "ticket", "origin", "thread", "text", "confirmed"}
            or obj["op"] != "send" or type(obj["confirmed"]) is not bool
            or not isinstance(obj["text"], str) or not 0 < len(obj["text"]) <= talkback.TEXT_MAX
            or router_language.has_controls(obj["text"])
            or not isinstance(obj["ticket"], str) or not store.GROUP_ID.fullmatch(obj["ticket"])
            or not isinstance(obj["origin"], str) or not store.ID.fullmatch(obj["origin"])
            or not isinstance(obj["thread"], str) or not store.THREAD.fullmatch(obj["thread"])):
        raise TicketError("invalid_wake_request", "Invalid wake send request.", status=400)
    with store.locked(root):
        if quiet is not None:
            quiet()
        path = state_path(root, device, "wake-drafts")
        draft = json.loads(read(path, MAX_BODY, "{}"))
        changed = "Wake draft expired or its recipient or voiceprint changed."
        if (draft.get("id") != obj["ticket"] or draft.get("phone", False) != phone
                or draft.get("content") != ticket_content(obj["text"])
                or [obj["origin"], obj["thread"]] not in draft.get("targets", [])
                or draft.get("profile") != profile):
            raise TicketError("wake_ticket_mismatch", changed)
        if draft.get("used"):
            raise TicketError("wake_ticket_reused", "This wake draft has already been used.")
        if draft.get("expires", 0) <= time.time():
            raise TicketError("wake_ticket_expired", changed)
        if not obj["confirmed"] and (held or hold_active(root, device)
                                     or not can_auto_send(draft, auto_send_voice=auto_send)
                                     or phone and talkback.risky(obj["text"], draft["language"])):
            raise TicketError("wake_confirmation_required", "Confirm this wake message before sending.")
        if phone:
            draft["used"] = True
            store.write(path, json.dumps(draft), private=True)
        else:
            path.unlink()
    return dict(origin=obj["origin"], thread=obj["thread"], text=obj["text"], language=draft["language"],
                via="voice", confirmed=obj["confirmed"])


def ssh_dispatch(root, device, obj):
    from relay_writes import checked
    from speaker_verification import SpeakerVerification

    if not isinstance(obj, dict):
        raise ValueError("Expected a wake text object.")
    for name in (".lock", "sessions.jsonl", "devices.json", "speaker", "muted", "inbox.jsonl", "talkback.jsonl",
                 "sessions.compacting"):
        checked(root / name)
    checked(root / "seen", directory=True)
    checked(root / "clients", directory=True)
    checked(root / "wake-holds", directory=True)
    if obj.get("op") == "state":
        return playback_status(root, obj)
    if obj.get("op") == "playback":
        return desktop_sample(root, device, obj)
    require_quiet(root)
    profile = SpeakerVerification().profile_digest()
    if obj.get("op") == "prepare":
        return prepare(obj, profile)
    sessions = [s for s in store.sessions(root) if s["origin"] == device and time.time() - s["at"] <= talkback.LIVE_S]
    if obj.get("op") == "route":
        return route(root, device, obj, sessions, profile, auto_send=auto_send_enabled())
    if obj.get("origin") != device:
        raise ValueError("This relay can send only to its own machine.")
    message = claim(root, device, obj, profile, auto_send=auto_send_enabled())
    target = next((s for s in sessions if s["thread"] == message["thread"] and talkback.route_kind(s)), None)
    if target is None:
        raise ValueError("Wake recipient is no longer live.")
    record = talkback.record_for(target, message["text"], via="voice")
    record.update(mic=device, language=message["language"])
    return store.talk(root, "send", json.dumps(record))


def tell_payload(target, message, confirmed):
    return dict(op="send", ticket=target["wake_ticket"], origin=target["origin"],
                thread=target["thread"], text=message, confirmed=confirmed)


class Client:
    remote_wake = True

    def __init__(self, routing, api=None):
        self.routing, self.api = routing, api

    def request(self, body, *, receipt_key=None, cancellation=None):
        if self.api is not None:
            options = {"receipt_key": receipt_key, "delivery": True} if receipt_key else {}
            if cancellation is not None:
                options["cancellation"] = cancellation
            return self.api._json("/v1/wake", body, **options)
        import relay_client

        args = [*relay_client.SSH, self.routing.host]
        timeout = 6 if body["op"] in ("state", "playback") else 35
        if relay_client.enabled(self.routing.settings):
            reply = relay_client.request(args, "wake", body, timeout=timeout)
            if reply.get("error"):
                raise ValueError(reply["error"])
            return reply["data"]
        checkout = self.routing.settings.get("wake_hub_checkout", "hearwire")
        from hook.routing import check

        if (not isinstance(checkout, str) or not checkout or len(checkout) > 4096
                or checkout.startswith("-") or router_language.has_controls(checkout)
                or check(self.routing.host, self.routing.device, self.routing.directory)):
            raise ValueError("Invalid legacy wake relay configuration.")
        command = ("cd " + shlex.quote(checkout) + " && exec .venv/bin/python wake_remote.py "
                   + shlex.join([self.routing.directory, self.routing.device]))
        result = subprocess.run([*args, command], input=json.dumps(body, ensure_ascii=False).encode("utf8"),
                                capture_output=True, timeout=timeout)
        if result.returncode:
            raise OSError("Legacy wake relay failed. Check wake_hub_checkout and update the hub.")
        response = json.loads(result.stdout)
        if response.get("ok") is not True:
            raise ValueError(response.get("error", "Hub refused wake text."))
        return response["data"]

    def suggest(self, text, language, uncertainty, verification, profile):
        return self.request(dict(op="route", text=text, language=language, uncertain=uncertainty,
                                 verification=verification, profile=profile))

    def check_profile(self, profile):
        if self.request(dict(op="prepare", profile=profile)).get("ready") is not True:
            raise ValueError("The hub could not verify wake enrollment.")

    def playback_status(self):
        return self.request({"op": "state"})

    def tell(self, target, message, language=None, *, confirmed=False, receipt_key=None, cancellation=None):
        options = {"receipt_key": receipt_key} if receipt_key else {}
        if cancellation is not None:
            options["cancellation"] = cancellation
        return self.request(tell_payload(target, message, confirmed), **options)


def legacy_main(args):
    from hook.routing import check
    from relay_writes import checked

    if len(args) != 2 or check(device=args[1], directory=args[0]):
        return 2
    try:
        body = sys.stdin.buffer.read(MAX_BODY + 1)
        if len(body) > MAX_BODY:
            raise ValueError("Wake relay request is too large.")
        data = ssh_dispatch(checked(Path.home() / args[0], directory=True), args[1], json.loads(body))
        print(json.dumps(dict(ok=True, data=data)))
    except (OSError, ValueError, RuntimeError) as exc:
        print(json.dumps(dict(ok=False, error=str(exc))))
    return 0


if __name__ == "__main__":
    sys.exit(legacy_main(sys.argv[1:]))
