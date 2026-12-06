"""Metadata shared by relayed speech and local speaker jobs."""
import json
import os
import re
import time


PROGRESS_ROUTES = ".progress-routes"
PROGRESS_ENDED = ".progress-ended-"


def retire_progress_for_final(spool, origin, thread, observed_at):
    """Give a completed turn the floor before its hub cancellation makes the round trip."""
    if not origin or not thread:
        return
    try:
        # One small record per active relay connection. An unfollowed installation
        # pays one absent-directory lookup, even when its audio spool is large.
        with os.scandir(os.path.join(spool, PROGRESS_ROUTES)) as routes:
            for entry in routes:
                try:
                    if (not re.fullmatch(r"[0-9a-f]{32}(?:-[0-9a-f]{32}\.json)?", entry.name)
                            or not entry.is_file(follow_symlinks=False)):
                        continue
                    with open(entry.path, "rb") as stream:
                        route = json.loads(stream.read(2048))
                    if (route["origin"] == origin and route["thread"] == thread and
                            route["since"] <= observed_at and time.time() < route["until"] and
                            re.fullmatch(r"[0-9a-f]{32}", route["key"])):
                        # Exclusive creation is atomic and an already-retired key is fine.
                        with open(os.path.join(spool, PROGRESS_ENDED + route["key"]), "xb"):
                            pass
                except (OSError, KeyError, TypeError, ValueError):
                    continue  # The explicit end event and expiry still apply.
    except OSError:
        pass  # An unavailable progress lease must never prevent the final reply.


def fields(event):
    line = event.get("_policy_line")
    if not isinstance(line, str) or not re.fullmatch("[0-9a-f]{32}", line):
        return {}
    result = dict(_policy_line=line, _policy_headphones_only=event.get("_policy_headphones_only") is True,
                  _policy_priority=event.get("_policy_priority"),
                  _policy_replay=event.get("_policy_replay") is not False)
    if "_progress_key" in event:
        result.update(_progress_key=event["_progress_key"], _progress_until=event.get("_progress_until"),
                      _progress_link=event.get("_progress_link"))
        turn_at = event.get("_progress_turn_at")
        if type(turn_at) in (int, float):
            result["_progress_turn_at"] = turn_at
        if event.get("_progress_kind") in ("opening", "needs"):
            result["_progress_kind"] = event["_progress_kind"]
        if event.get("_progress_multi_thread") is True:
            result["_progress_multi_thread"] = True
    import voice_timing

    timing = voice_timing.clean(event.get("_timing"))
    if timing:
        result["_timing"] = timing
    return result


def replay_text(event, spoken):
    """Return the playback text and the unabridged tail of a budgeted final reply."""
    from hook import speak
    from language import language_budget
    from speakability import speakable
    from speech_policy import event_text

    text = event.get("last_assistant_message") if event.get("_spoken_script") else event_text(event)
    text = text or event_text(event)
    if event.get("hook_event_name") != "Stop":
        return spoken or text, ""
    prose, _ = speak._strip_fences(text, False)
    if event.get("_spoken_script"):
        repeat = spoken or event["_spoken_script"]
        plain_full = " ".join(speakable(prose, lang=speak._reply_language(prose)).split())
        plain_spoken = " ".join(repeat.split())
        if len(plain_full) > max(len(plain_spoken) + 80, int(len(plain_spoken) * 1.35)):
            return repeat, prose.strip()
        return repeat, ""
    lang = speak._reply_language(prose)
    head, rest = speak._split_at_budget(prose, language_budget(speak.BUDGET, lang), lang)
    rest = rest.strip()
    if len(rest) < language_budget(speak.SUMMARY_MIN, lang):
        return spoken or prose, ""
    plain = " ".join(speakable(rest, lang=lang).split())
    if plain and plain in " ".join(spoken.split()):
        return spoken, ""
    return spoken or head, rest
