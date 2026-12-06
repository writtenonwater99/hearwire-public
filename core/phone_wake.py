"""Adapter from phone audio capture to the shared wake delivery ticket."""
import device_scope
import router_language
import talkback
import wake_remote
from language import detect_language
from speaker_verification import VerificationUnavailable


def enabled(hub):
    from hook import routing
    from wake import grant

    return bool(hub.machine and grant(routing.ROOT))


def validate_trigger(value):
    if value != "wake":
        raise wake_remote.TicketError("invalid_trigger", "Expected trigger=wake.", status=400)


def require_quiet(hub):
    state = wake_remote.playback_status(hub.root, {"op": "state"})
    if state["speaking"] or state["muted"]:
        raise wake_remote.TicketError("wake_playback_active", "Wait for Hearwire playback to become quiet.")


def suggest(handler, text, sessions, target, verdict, profile, language, *, uncertain=False, review=False):
    hub = handler.hub
    require_quiet(hub)
    if hub.verification.profile_digest() != profile:
        raise wake_remote.TicketError("wake_ticket_mismatch", "The hub voiceprint changed. Review the draft again.")
    uncertain |= len(text) > talkback.TEXT_MAX
    result = talkback.suggest(text[:talkback.TEXT_MAX], sessions, reply_target=target)
    if review:
        result.update(message=text, verdict="send", candidates=[talkback.card(target)],
                      echo=f"To {talkback.label(target)}: {text}")
    result.update(verification=verdict, owner_enrolled=profile is not None, auto_send_voice=hub.auto_send_voice,
                  language=language, uncertain=uncertain, risky=result["risky"] or review or uncertain or verdict != "pass"
                  or profile is None or hub.borderline_hold(handler.device)
                  or talkback.risky(result["message"], language))
    result["tripwire_risky"] = result["risky"]
    wake_remote.issue(hub.root, handler.device, result, profile, phone=True)
    result["risky"] |= bool(result["message"]) and not hub.auto_send_voice
    hub.heard(handler.device, result)
    return handler.reply(result)


def preview(handler, obj):
    require_quiet(handler.hub)
    text = obj.get("text")
    if (not isinstance(text, str) or router_language.has_controls(text)
            or not 0 < len(text.strip()) <= talkback.TEXT_MAX):
        raise wake_remote.TicketError("invalid_wake_request", "Expected a nonempty wake message.", status=400)
    target, sessions = live_target(handler, obj)
    language = detect_language(text, handler.hub.language)
    return suggest(handler, text.strip(), sessions, target, "off", handler.hub.verification.profile_digest(),
                   language, review=True)


def live_target(handler, obj):
    origin, thread = obj.get("origin"), obj.get("thread")
    if not device_scope.permits(handler, origin):
        raise wake_remote.TicketError("forbidden", "This destination is outside the paired device scope.", status=403)
    sessions = device_scope.sessions(handler)
    target = next((entry for entry in sessions if (entry["origin"], entry["thread"]) == (origin, thread)
                   and entry.get("online") is not False and talkback.route_kind(entry)), None)
    if target is None:
        raise wake_remote.TicketError("reply_target_unavailable", "The wake destination is no longer available.")
    return target, sessions


def tell(handler, obj):
    hub = handler.hub
    require_quiet(hub)
    if not obj.get("wake_ticket"):
        raise wake_remote.TicketError("wake_ticket_required", "Review the wake draft before sending.")
    live_target(handler, obj)
    text, confirmed = obj.get("text"), obj.get("confirmed", False)
    if not isinstance(text, str) or type(confirmed) is not bool:
        raise wake_remote.TicketError("invalid_wake_request", "Expected text and boolean confirmed.", status=400)
    message = wake_remote.claim(
        hub.root, handler.device, dict(op="send", ticket=obj["wake_ticket"], origin=obj.get("origin"),
                                      thread=obj.get("thread"), text=text.strip(), confirmed=confirmed),
        hub.verification.profile_digest(), held=hub.borderline_hold(handler.device), auto_send=hub.auto_send_voice,
        phone=True, quiet=lambda: require_quiet(hub))
    return handler.tell(message, wake=True)


def error(handler, exc):
    if isinstance(exc, VerificationUnavailable):
        return handler.talkback_error(503, "verification_unavailable", "Hub voiceprint is unavailable")
    return handler.talkback_error(exc.status, exc.code, str(exc))
