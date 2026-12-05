"""Phone and machine routes for native permission approvals."""
from pathlib import Path
import re
import subprocess
from urllib.parse import urlsplit

import approval_protocol as wire
import approvals
import device_scope
from hub_http import BodyError, read_bounded
from hub_store import temporary_directory
import rich_cards
from speaker_verification import VerificationUnavailable
from stt import ModelUnavailable, _decode
import t3_controls
import t3_remote


APP = "/v1/approvals"
RELAY = "/v1/relay/approvals"
ITEM = re.compile(rf"/({wire.KEY.pattern})(/answer|/voice|/take)?")
VOICE_MAX = 4 * 1024 * 1024


def body(handler, media, cap):
    approvals.require(handler.headers.get("Content-Type", "").partition(";")[0].strip().lower() == media)
    size = handler.headers.get("Content-Length", "")
    if re.fullmatch(r"[0-9]{1,10}", size) and int(size) > cap:
        raise BodyError(413, "body_too_large")
    return read_bounded(handler, cap)


def json_body(handler, cap=wire.BODY_MAX):
    obj = wire.decode(body(handler, "application/json", cap))
    approvals.require(isinstance(obj, dict))
    return obj


def voice(handler, state, config, key, device):
    state.check_voice(key, config, device)
    media = handler.headers.get("Content-Type", "").partition(";")[0].strip().lower()
    suffix = {"audio/mp4": ".m4a", "audio/wav": ".wav"}.get(media)
    approvals.require(suffix)
    approvals.require(state.voice_slot.acquire(blocking=False), 429, "rate_limited")
    try:
        clip = body(handler, media, VOICE_MAX)
        profile, phrase = state.begin_voice(key, config, device, clip, handler.headers.get("X-Hearwire-Device-Auth"))
        state.audit("voice_capture", key=key, device=device)
        with temporary_directory(handler.hub.root / "render", prefix="approval-voice-") as directory:
            path = Path(directory) / ("clip" + suffix)
            path.write_bytes(clip)
            pcm = _decode(path)
        verification = handler.hub.verification.verify_pcm(pcm, profile_sha256=profile)
        approvals.require(verification == "pass", 403, "voice_refused")
        transcript, _ = handler.hub.stt.transcribe_pcm(pcm, (), "en")
        # Permit normal STT capitalization and sentence punctuation. Reject extra speech.
        actual = transcript.strip().removesuffix(".").lower().split()
        approvals.require(actual == phrase.split(), 403, "voice_refused")
        return state.finish_answer(key, device, "approve", voice_profile=profile)
    finally:
        state.voice_slot.release()


def is_desktop(handler):
    return t3_controls.device_form(handler) in device_scope.DESKTOP or getattr(handler, "control_only", False)


def desktop_allowed(device):
    allowed = t3_remote.local_settings().get("t3_desktop_devices")
    return isinstance(allowed, list) and device in allowed


def request(handler, state, config, path, method, origin, device, *, desktop=False):
    base = RELAY if origin else APP
    permits = (lambda target_origin: device_scope.permits(handler, target_origin)) if desktop else None
    if path == base:
        if origin and method == "POST":
            approvals.require(config, 403, "disabled")
            return state.create(origin, json_body(handler), config), 201
        if device and method == "GET":
            return state.list(config, device, desktop=desktop, permits=permits), 200
    item = ITEM.fullmatch(path.removeprefix(base))
    if item:
        key, action = item.groups()
        if origin and method == "POST" and action == "/take":
            approvals.require(config, 403, "disabled")
            return state.take(key, origin, config, json_body(handler, 1024),
                              refresh=lambda: approvals.settings(state.root)), 200
        if device:
            if method == "GET" and action is None:
                return state.detail(key, config, device, desktop=desktop, permits=permits), 200
            if method == "POST" and action == "/answer":
                approvals.require(config, 403, "disabled")
                return state.answer(key, config, device, json_body(handler, 1024),
                                    desktop=desktop, permits=permits), 200
            if method == "POST" and action == "/voice":
                approvals.require(not desktop, 403, "forbidden")
                return voice(handler, state, config, key, device), 200
    raise approvals.Refusal(404, "not_found")


def dispatch(handler):
    url = urlsplit(handler.path)
    path = url.path
    relay = path == RELAY or path.startswith(RELAY + "/")
    if not relay and path != APP and not path.startswith(APP + "/"):
        return False
    handler.rich_response = True
    state = handler.hub.approvals
    origin = device = key = None
    try:
        if relay:
            bound_origin = rich_cards.relay_origin(handler)
            handler.admit_authenticated()
            origin = bound_origin
        else:
            if not handler.authenticate():
                return True
            device = handler.device
        item = ITEM.fullmatch(path.removeprefix(RELAY if relay else APP))
        if item:
            key = item[1]
        approvals.require(not url.query and not url.fragment)
        desktop = False
        if device is not None and is_desktop(handler):
            approvals.require(desktop_allowed(device), 403, "forbidden")
            desktop = True
        if not relay and path == APP + "/settings" and handler.command == "POST":
            approvals.require(not desktop, 403, "forbidden")
            obj = json_body(handler, 1024)
            approvals.require(set(obj) == {"phone_approvals"} and type(obj["phone_approvals"]) is bool)
            approvals.require(not obj["phone_approvals"], 403, "local_only")
            handler.reply(approvals.set_enabled(state.root, False, device=device))
            return True
        config = approvals.settings(handler.hub.root)
        data, status = request(handler, state, config, path, handler.command, origin, device, desktop=desktop)
    except (approvals.Refusal, rich_cards.CardError, BodyError) as exc:
        status, code = exc.status, exc.code
    except (ValueError, TypeError, RecursionError):
        status, code = 400, "invalid_input"
    except (OSError, ImportError, subprocess.SubprocessError, VerificationUnavailable, ModelUnavailable):
        status, code = 503, "unavailable"
    else:
        if key and getattr(handler, "_pending_receipt", None) is not None:
            from delivery_receipts import note

            with state.lock:
                record = state.requests.get(key)
                if record:
                    note(handler, origin=record.review["origin"], thread=record.review["thread"], request_id=key)
        handler.reply(data, status)
        return True
    if (origin is not None or device is not None) and code != "disabled":
        try:
            state.audit("refusal", key=key, origin=origin, device=device, reason=code)
        except OSError:
            status, code = 503, "unavailable"
    handler.reply({"error": code, "code": code}, status)
    return True
