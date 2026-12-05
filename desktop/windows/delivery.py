"""Validate the answer to one voice request and, if needed, one status read."""
from dataclasses import dataclass
from hashlib import sha256
from hmac import compare_digest
import re
import shutil

from hub_store import ID, THREAD


SPEECH_REFUSALS = {
    "empty": "unavailable", "unavailable": "unavailable", "disabled": "unavailable",
    "confirmation_required": "refused",
}


@dataclass(frozen=True)
class DeliveryResult:
    status: str
    code: str = ""


UNKNOWN = DeliveryResult("unknown")


def receipt_result(data, key, route, target=None):
    """Only an exact hash and matching action identity can prove a receipt-only result."""
    if not key or not isinstance(data, dict):
        return UNKNOWN
    proof = data.get("keySha256")
    if (not isinstance(proof, str) or not re.fullmatch(r"[0-9a-f]{64}", proof)
            or not compare_digest(proof, sha256(key.encode("ascii")).hexdigest())):
        return UNKNOWN
    status, code = data.get("outcome"), data.get("code", "")
    if status == "unknown" or not isinstance(code, str) or data.get("route") != route:
        return UNKNOWN
    for field in ("origin", "thread"):
        expected = (target or {}).get(field)
        if expected is not None and (field in data or status != "refused") and data.get(field) != expected:
            return UNKNOWN
    if route == "utterance":
        if status == "settled" and (not identifier(data.get("requestId")) or not option(data.get("index"))):
            return UNKNOWN
        if status == "settled" and (target or {}).get("card", data.get("requestId")) != data.get("requestId"):
            return UNKNOWN
        if status not in ("review", "settled", "refused"):
            return UNKNOWN
    elif ("requestId" in data or status not in ("delivered", "queued", "settled", "refused")
          or status == "refused" and code == "unknown_command"):
        return UNKNOWN
    return DeliveryResult(status, code)


def started_destination(receipt, key, origin):
    if not isinstance(origin, str) or not ID.fullmatch(origin):
        return None
    result = receipt_result(receipt, key, "start", {"origin": origin})
    if result.status != "delivered":
        return None
    thread = receipt.get("thread")
    if isinstance(thread, str) and THREAD.fullmatch(thread):
        return {"origin": origin, "thread": thread}
    return None


def direct_result(data, key, route, target=None):
    if not isinstance(data, dict):
        return UNKNOWN
    if "unanswered" in data:
        return UNKNOWN
    status = data.get("status")
    if status == "refused" and "verdict" not in data and isinstance(data.get("code"), str):
        direct = DeliveryResult("refused", data["code"])
    elif route == "utterance" and data.get("replayed") is not True:
        if not valid_upload(data):
            return UNKNOWN
        if "card" in data and (target or {}).get("card", data["card"]) != data["card"]:
            return UNKNOWN
        direct = DeliveryResult("settled" if data["verdict"] == "card_answered" else "review")
    elif data.get("verdict") == "speech_command":
        if not valid_speech_command(data):
            return UNKNOWN
        if status == "ok":
            direct = DeliveryResult("settled")
        elif isinstance(status, str) and status in SPEECH_REFUSALS:
            direct = DeliveryResult("refused", SPEECH_REFUSALS[status])
        else:
            return UNKNOWN
    elif status == "expired":
        direct = DeliveryResult("refused", "expired")
    elif status in ("delivered", "queued") and identifier(data.get("id")) and isinstance(data.get("target"), str):
        http = getattr(data, "http_status", 200)
        if (status == "delivered" and http != 200
                or status == "queued" and http != 202 and data.get("detail") != "Queued."):
            return UNKNOWN
        direct = DeliveryResult(status)
    elif data.get("replayed") is True:
        return receipt_result(data.get("receipt"), key, route, target)
    else:
        return UNKNOWN
    if "receipt" not in data:
        return direct
    metadata = data["receipt"]
    if not isinstance(metadata, dict) or metadata.get("outcome") != direct.status:
        return UNKNOWN
    if "keySha256" not in metadata:
        return direct  # The complete first reply is independent of a legacy receipt.
    bound = receipt_result(metadata, key, route, target)
    if bound.status != direct.status or direct.code and bound.code != direct.code:
        return UNKNOWN
    if direct.status in ("delivered", "queued") and "deliveryId" in metadata and metadata["deliveryId"] != data["id"]:
        return UNKNOWN
    if route == "utterance" and direct.status == "settled" and (
            metadata.get("requestId") != data["card"] or metadata.get("index") != data["index"]):
        return UNKNOWN
    return bound


def valid_speech_command(data):
    return (getattr(data, "http_status", 200) == 200 and isinstance(data.get("transcript"), str)
            and data.get("address") == data.get("message") == ""
            and type(data.get("risky")) is bool and data.get("candidates") == data.get("sessions") == []
            and "echo" in data and data["echo"] is None and data.get("command") in ("repeat", "more"))


def identifier(value):
    return isinstance(value, str) and bool(value)


def option(value):
    return type(value) is int and 0 <= value <= 7


def valid_claim(claim, window):
    if not isinstance(claim, dict) or any(not identifier(claim.get(field)) or claim[field] != window[field]
                                         for field in ("origin", "thread")):
        return False
    duration = claim.get("upload_within_s")
    return (type(duration) in (int, float) and 0 < duration <= 60
            and ("card" not in claim or isinstance(claim["card"], str) and ID.fullmatch(claim["card"])))


def valid_upload(data):
    if (not isinstance(data, dict)
            or any(not isinstance(data.get(field), str) for field in ("transcript", "address", "message", "verdict"))
            or type(data.get("risky")) is not bool or data.get("verification") not in ("off", "pass", "borderline", "reject")
            or any(field in data and type(data[field]) is not bool
                   for field in ("auto_send_voice", "tripwire_risky", "wake_auto_send"))
            or "language" in data and not isinstance(data["language"], str)
            or "echo" not in data or not (data["echo"] is None or isinstance(data["echo"], str))
            or not all(isinstance(data.get(field), list) for field in ("candidates", "sessions"))):
        return False
    candidates, sessions = data["candidates"], data["sessions"]
    for row in candidates + sessions:
        if (not isinstance(row, dict) or any(not isinstance(row.get(field), str)
                for field in ("origin", "thread", "label", "name", "agent", "machine"))
                or not row["origin"] or not row["thread"] or type(row.get("ago")) is not int
                or type(row.get("readable")) is not bool
                or any(field not in row for field in ("route", "online", "last"))
                or not (row["online"] is None or type(row["online"]) is bool)
                or any(value is not None and not isinstance(value, str) for value in (row["route"], row["last"]))):
            return False
    verdict, message = data["verdict"], data["message"].strip()
    verification = data["verification"]
    if verification == "reject" and verdict not in ("empty", "rejected_speaker"):
        return False
    if verdict == "send":
        return bool(message and len(candidates) == 1 and candidates[0]["route"] and data["echo"])
    if verdict == "tie":
        return bool(message and len(candidates) >= 2)
    if verdict in ("ask", "none"):
        return bool(message)
    if verdict == "unroutable":
        return len(candidates) == 1 and candidates[0]["route"] is None and bool(message)
    if message or candidates or data["echo"] is not None:
        return False
    if verdict == "empty":
        return verification != "reject" or not (data["transcript"] or data["address"] or sessions)
    if sessions or data["address"]:
        return False
    if verdict == "skip":
        return True
    if verdict == "speech_command":
        if data.get("command") == "team_status":
            status = data.get("status")
            if status == "confirmation_required":
                return "statusText" not in data
            return (status in ("ok", "unavailable") and isinstance(data.get("statusText"), str)
                    and 0 < len(data["statusText"]) <= 640 and data["statusText"].isprintable())
        return data.get("command") in ("repeat", "more") and data.get("status") in ("ok", *SPEECH_REFUSALS)
    if data["transcript"]:
        return False
    if verdict == "rejected_speaker":
        return verification == "reject" and data.get("wake_auto_send") is False and "wake_ticket" not in data
    if verdict in ("card_answered", "card_retry"):
        return (identifier(data.get("card")) and ID.fullmatch(data["card"]) and (option(data.get("index"))
                if verdict == "card_answered" or "index" in data else True)
                and (verdict != "card_answered" or verification in ("off", "pass") and not data["risky"])
                and (verdict != "card_retry" or "index" not in data or data["risky"] is True))
    return False


def clear_old_records(config):
    """Remove the obsolete record folders for this profile and every prior pairing."""
    profile = config.parent.resolve()
    if not profile.is_dir():
        return
    prefix = config.name + ".delivery-"
    for folder in profile.iterdir():
        if not folder.name.startswith(prefix):
            continue
        try:
            if folder.is_symlink():
                folder.unlink()
            elif folder.is_junction():
                folder.rmdir()
            elif folder.is_dir() and folder.resolve().parent == profile:
                shutil.rmtree(folder)
        except OSError:
            pass
