"""Intelligent multi-signal + LLM thread router for Hearwire voice input.

Selects which live top-level thread a spoken utterance belongs to when the user
speaks naturally without a rigid 'tell <X> to <Y>' prefix:
  1. Filters out untitled internal helper sessions and AI-spawned child subagents.
  2. Recognizes natural-language thread addressing ('on the site thread, ...').
  3. Combines active conversation continuity, UI-focused thread hints, pending
     question cues, and weighted topic/keyword overlap against each thread's
     title, project, recent spoken replies, and recent owner voice prompts.
  4. Fast-paths confident single-thread matches in <2 ms; steps up to stateless
     gpt-6-luna (via codex exec, zero Claude quota) when multiple live threads
     compete semantically, asking only when genuinely ambiguous.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import time

import router_language as localized
import spoken_script
import talkback

CONTINUITY_RECENT_S = 180
CONTINUITY_WARM_S = 900
CONTINUITY_STICKY_S = 2700
QUESTION_WINDOW_S = 1800
MAX_CANDIDATES_FOR_LLM = 6

NATURAL_SPLITS = [
    re.compile(
        r"^\s*(?:on|in|for|to)\s+(?:the\s+)?(?P<a>[^,:\n]{2,55}?)\s+"
        r"(?:thread|session|chat|project|tab)\s*(?:[:,]|-\s+)?\s*(?P<m>.+)$",
        re.I | re.S,
    ),
    re.compile(
        r"^\s*(?:switch\s+to|go\s+to)\s+(?:the\s+)?(?P<a>[^,:\n]{2,50}?)"
        r"(?:\s+(?:thread|session|chat))?\s*(?:[:,]|\s+and\s+)\s*(?P<m>.+)$",
        re.I | re.S,
    ),
    re.compile(
        r"^\s*(?:on|in|for)\s+(?:the\s+)?(?P<a>[^,:\n]{2,42}?)\s*,\s*(?P<m>.+)$",
        re.I | re.S,
    ),
]

CONVERSATIONAL_STOP = {
    "the", "my", "a", "an", "on", "in", "at", "to", "for", "of", "and", "or",
    "but", "so", "if", "is", "it", "its", "be", "are", "was", "were", "been",
    "have", "has", "had", "do", "does", "did", "can", "could", "should", "would",
    "will", "just", "like", "okay", "ok", "hey", "hi", "hello", "well", "right",
    "now", "then", "there", "here", "this", "that", "these", "those", "what",
    "when", "where", "which", "who", "how", "why", "with", "from", "into",
    "about", "over", "after", "before", "once", "some", "something", "anything",
    "everything", "thing", "things", "make", "made", "need", "needs", "want",
    "wants", "think", "let", "lets", "please", "also", "too", "very", "really",
    "more", "less", "good", "fine", "great", "yes", "yeah", "yep", "no", "nope",
    "you", "your", "yours", "we", "our", "me", "my", "i", "im", "ive", "youre",
    "they", "them", "their", "session", "thread", "agent", "chat", "running",
    "say", "saying", "said", "done", "within", "certain", "might", "maybe",
}

GENERIC_FOLLOWUP_RE = re.compile(
    r"^\s*(?:yes|yeah|yep|no|nope|okay|ok|sure|go ahead|do it|do that|ship it|"
    r"looks good|sounds good|try again|status|what(?:'s| is) the status|"
    r"how(?:'s| is) it going|continue|keep going|fix it|fix that)\b",
    re.I,
)

INTERNAL_UNTITLED_RE = re.compile(r"^hearwire-[0-9a-f]{12,}$", re.I)

ROUTER_SYSTEM_PROMPT = (
    "You route a developer's spoken voice message to the right live coding or research thread.\n"
    "Output ONLY valid single-line JSON with exact keys: "
    '{"choice": <integer 0..N>, "confidence": "high"|"medium"|"low"}\n'
    "Rules:\n"
    "1. Match by topic/subject matter first: compare what the spoken message asks or discusses "
    "against each thread's title, project, machine, and recent assistant/user context.\n"
    "2. If the spoken message is a follow-up with no topic switch, choose the active/focused "
    "thread when one thread was clearly active much more recently or is open in the UI.\n"
    "3. If two or more threads fit equally well and neither topic nor active conversation "
    "cleanly distinguishes them, do NOT guess: return {\"choice\": 0, \"confidence\": \"low\"}.\n"
    "4. Output JSON only. No markdown fences or prose."
)


@dataclass
class ScoredCandidate:
    session: dict
    total: float
    continuity: float
    topic: float
    ui_hint: float
    question: float
    last_active_ago: float
    last_reply: str


def is_background_or_ephemeral_session(session):
    """True for internal untitled helper runs or AI-spawned subagent/delegated threads."""
    thread = str(session.get("thread") or "")
    title = str(session.get("title") or "").strip()
    nick = str(session.get("nick") or "").strip()
    if INTERNAL_UNTITLED_RE.fullmatch(thread) and not title and not nick:
        return True
    lower_thread = thread.lower()
    if (
        lower_thread.startswith("mcp:launch:")
        or "delegated-task" in lower_thread
        or "remote-delegate" in lower_thread
        or session.get("subagent") is True
        or bool(session.get("parent_thread") or session.get("parentThreadId"))
    ):
        return True
    return False


def _stem(token):
    if len(token) <= 4 or not token.isascii():
        return token
    for suffix in ("ing", "tion", "ions", "ments", "ment", "ness", "ed", "es", "s"):
        if token.endswith(suffix) and len(token) - len(suffix) >= 3:
            return token[: -len(suffix)]
    return token


def _content_terms(text):
    raw = talkback.words(text or "")
    out = []
    for w in raw:
        if w in CONVERSATIONAL_STOP or w in localized.STOP_WORDS:
            continue
        if len(w) >= 2 and re.fullmatch(f"[{localized.CJK}]+", w):
            out.append(w)
        elif len(w) >= 3:
            out.append(w)
    return out


def _term_matches(word, vocab_words, vocab_stems):
    if len(word) >= 2 and re.fullmatch(f"[{localized.CJK}]+", word):
        return any(word in v or v in word for v in vocab_words)
    if word in vocab_words:
        return True
    stem = _stem(word)
    if len(stem) >= 4 and stem in vocab_stems:
        return True
    if len(word) >= 4 and any(v.startswith(word) or word.startswith(v) for v in vocab_words if len(v) >= 4):
        return True
    return False


def natural_split(utterance, sessions=()):
    """Extract (address, message), supporting natural 'on the X thread, Y' when X matches a session."""
    address, message = talkback.split(utterance, sessions)
    if address or not message:
        return address, message
    cleaned = talkback.WAKE.sub("", utterance or "", count=1)
    for idx, pattern in enumerate(NATURAL_SPLITS):
        m = pattern.match(cleaned)
        if not m:
            continue
        cand_addr = m["a"].strip()
        cand_msg = m["m"].strip()
        if not cand_addr or not cand_msg:
            continue
        verdict, found = talkback.route(cand_addr, sessions) if sessions else ("none", [])
        if verdict in ("send", "tie") and found:
            return cand_addr, cand_msg
        # Explicit '... thread:' phrasing where user named a missing thread should only trigger
        # on the explicit '... thread/session/chat' pattern (idx == 0) when short and specific.
        if idx == 0 and len(cand_addr.split()) <= 4:
            return cand_addr, cand_msg
    return "", message


def _seconds(value):
    if isinstance(value, bool):
        return None
    try:
        try:
            at = float(value)
        except ValueError:
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            at = stamp.replace(tzinfo=stamp.tzinfo or timezone.utc).timestamp()
        return at if math.isfinite(at) else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def owner_recent_sends(root, *, allowed_origin=None, limit=25):
    """Read recent owner 'sent' records from talkback.jsonl (newest first)."""
    if not root:
        return []
    path = Path(root) / "talkback.jsonl"
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            if size > 32_768:
                f.seek(size - 32_768)
                raw = f.read()
                nl = raw.find(b"\n")
                if nl != -1:
                    raw = raw[nl + 1 :]
            else:
                raw = f.read()
    except OSError:
        return []

    rows = []
    for line in reversed(raw.decode("utf-8", "replace").splitlines()):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict) or item.get("kind") != "sent":
            continue
        origin = item.get("to")
        thread = item.get("thread")
        at = _seconds(item.get("logged") or item.get("at"))
        if not all(isinstance(key, str) and key for key in (origin, thread)) or at is None:
            continue
        if allowed_origin is not None and origin != allowed_origin:
            continue
        rows.append(
            {
                "origin": origin,
                "thread": thread,
                "mic": item.get("mic"),
                "text": str(item.get("text") or "")[:400],
                "at": at,
            }
        )
        if len(rows) >= limit:
            break
    return rows


def recent_spoken_by_thread(hub_recent):
    """Group recent spoken lines by (origin, thread), newest first."""
    grouped = {}
    for line in reversed(list(hub_recent or ())):
        if not isinstance(line, dict):
            continue
        origin = line.get("origin") or line.get("_scope_origin")
        thread = line.get("thread")
        text = str(line.get("text") or "").strip()
        at = _seconds(line.get("at") or line.get("_spooled_at"))
        if not all(isinstance(key, str) and key for key in (origin, thread)) or not text or at is None:
            continue
        key = (origin, thread)
        grouped.setdefault(key, []).append(
            {
                "text": text[:500],
                "at": at,
                "agent": line.get("agent"),
            }
        )
    return grouped


def _score_candidates(message, pool, *, now, spoken_map, owner_sends, hint, mic_device):
    msg_terms = list(dict.fromkeys(_content_terms(message)))

    owner_by_thread = {}
    for item in owner_sends:
        key = (item["origin"], item["thread"])
        owner_by_thread.setdefault(key, []).append(item)

    last_owner_overall = owner_sends[0] if owner_sends else None
    last_owner_from_mic = next((x for x in owner_sends if mic_device and x.get("mic") == mic_device), None)

    # Compute true last interaction timestamp per candidate first so we know recency rank.
    activity_times = {}
    for s in pool:
        key = (s["origin"], s["thread"])
        spoken_at = max((x["at"] for x in spoken_map.get(key, ()) if x["at"] <= now + 5), default=0.0)
        sent_at = max((x["at"] for x in owner_by_thread.get(key, ()) if x["at"] <= now + 5), default=0.0)
        base_at = float(s.get("at") or 0.0)
        activity_times[key] = max(base_at, spoken_at, sent_at)

    sorted_keys = sorted(activity_times, key=lambda k: -activity_times[k])
    most_recent_key = sorted_keys[0] if sorted_keys else None
    second_recent_age = (
        max(0.0, now - activity_times[sorted_keys[1]]) if len(sorted_keys) >= 2 else 999_999.0
    )

    scored = []
    for s in pool:
        key = (s["origin"], s["thread"])
        last_at = activity_times[key]
        age = max(0.0, now - last_at)
        spoken_items = spoken_map.get(key, [])
        sent_items = owner_by_thread.get(key, [])
        latest_reply = spoken_items[0]["text"] if spoken_items else str(s.get("last") or "")

        # 1. Continuity score
        continuity = 0.0
        if age <= 120:
            continuity += 52.0
        elif age <= CONTINUITY_RECENT_S:
            continuity += 40.0
        elif key == most_recent_key and age <= CONTINUITY_WARM_S:
            continuity += 34.0 if second_recent_age - age >= 180 else 22.0
        elif key == most_recent_key and age <= CONTINUITY_STICKY_S:
            continuity += 26.0 if second_recent_age - age >= 300 else 15.0

        if last_owner_from_mic and (last_owner_from_mic["origin"], last_owner_from_mic["thread"]) == key:
            mic_age = max(0.0, now - last_owner_from_mic["at"])
            if mic_age <= CONTINUITY_STICKY_S:
                continuity += 14.0
        elif last_owner_overall and (last_owner_overall["origin"], last_owner_overall["thread"]) == key:
            sent_age = max(0.0, now - last_owner_overall["at"])
            if sent_age <= CONTINUITY_STICKY_S:
                continuity += 10.0

        # 2. UI Context Hint
        ui_hint = 24.0 if (hint and hint == key) else 0.0

        # 3. Open question cue in recent reply
        question = 0.0
        if latest_reply and age <= QUESTION_WINDOW_S and ("?" in latest_reply or "？" in latest_reply):
            question = 16.0

        # 4. Topic / Lexical score
        header_text = " ".join(
            str(s.get(f) or "") for f in ("title", "nick", "project")
        )
        header_words = set(_content_terms(header_text))
        header_stems = {_stem(w) for w in header_words}

        context_text = " ".join(
            [x["text"] for x in spoken_items[:3]]
            + [x["text"] for x in sent_items[:3]]
            + [str(s.get("last") or "")]
        )
        context_words = set(_content_terms(context_text))
        context_stems = {_stem(w) for w in context_words}

        meta_words = set(talkback.words(" ".join(str(s.get(f) or "") for f in ("agent", "origin", "origin_name"))))

        header_hits = sum(1 for t in msg_terms if _term_matches(t, header_words, header_stems))
        context_hits = sum(
            1 for t in msg_terms
            if not _term_matches(t, header_words, header_stems)
            and _term_matches(t, context_words, context_stems)
        )
        meta_hits = sum(1 for t in msg_terms if t in meta_words)

        topic = min(48.0, header_hits * 16.0) + min(28.0, context_hits * 8.0) + min(12.0, meta_hits * 6.0)

        # Phrase bigram bonus on title/project
        if header_hits >= 2 and len(msg_terms) >= 2:
            norm_header = " ".join(_content_terms(header_text))
            for i in range(len(msg_terms) - 1):
                bg = f"{msg_terms[i]} {msg_terms[i + 1]}"
                if bg in norm_header:
                    topic += 12.0
                    break

        total = continuity + ui_hint + question + topic
        scored.append(
            ScoredCandidate(
                session=s,
                total=total,
                continuity=continuity,
                topic=topic,
                ui_hint=ui_hint,
                question=question,
                last_active_ago=age,
                last_reply=latest_reply[:220],
            )
        )

    scored.sort(key=lambda c: (-c.total, c.last_active_ago))
    return scored


def _parse_llm_choice(raw_output, count):
    if not isinstance(raw_output, str) or not raw_output.strip():
        return 0, "low"
    text = raw_output.strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        text = text[start : end + 1]
    try:
        obj = json.loads(text)
    except ValueError:
        return 0, "low"
    if not isinstance(obj, dict):
        return 0, "low"
    choice = obj.get("choice")
    confidence = str(obj.get("confidence") or "low").strip().lower()
    if type(choice) is not int or not (0 <= choice <= count):
        return 0, "low"
    if confidence not in ("high", "medium", "low"):
        confidence = "low"
    return choice, confidence


def _default_llm_runner(system_prompt, user_prompt):
    out = spoken_script._run_codex(
        system_prompt,
        user_prompt,
        model=spoken_script.DEFAULT_CODEX_MODEL,
        timeout=4.0,
    )
    if out:
        return out
    return spoken_script._run_claude(
        system_prompt,
        user_prompt,
        model=spoken_script.DEFAULT_CLAUDE_MODEL,
        timeout=4.0,
    )


def _format_age(seconds):
    sec = max(0, int(seconds))
    if sec < 90:
        return f"{sec}s ago"
    if sec < 5400:
        return f"{sec // 60}m ago"
    return f"{sec // 3600}h ago"


def _ask_llm_router(message, candidates, *, hint, runner):
    subset = candidates[:MAX_CANDIDATES_FOR_LLM]
    lines = ["Candidates:"]
    for idx, c in enumerate(subset, 1):
        s = c.session
        key = (s["origin"], s["thread"])
        title = s.get("nick") or s.get("title") or s.get("project") or "untitled"
        proj = s.get("project") or "-"
        agent = s.get("agent") or "agent"
        machine = s.get("origin_name") or s.get("origin") or "-"
        flags = []
        if hint and hint == key:
            flags.append("open-in-UI")
        if c.question > 0:
            flags.append("awaiting-answer")
        flag_str = f" [{', '.join(flags)}]" if flags else ""
        reply_snip = " ".join((c.last_reply or "").split())[:180]
        lines.append(
            f"{idx}. title={title!r} | project={proj!r} | agent={agent} on {machine} | "
            f"active={_format_age(c.last_active_ago)}{flag_str}"
            + (f" | recent_reply={reply_snip!r}" if reply_snip else "")
        )
    lines.append(f"\nSpoken message: {message!r}")
    raw = runner(ROUTER_SYSTEM_PROMPT, "\n".join(lines))
    return _parse_llm_choice(raw, len(subset))


def _build_suggestion(utterance, address, message, verdict, chosen_sessions, display_pool, now, smart_reason=None):
    if verdict == "send" and chosen_sessions and not talkback.route_kind(chosen_sessions[0]):
        verdict = "unroutable"
    res = dict(
        transcript=utterance,
        address=address,
        message=message,
        verdict=verdict,
        risky=talkback.risky(message) if message else False,
        candidates=[talkback.card(s, now) for s in chosen_sessions],
        sessions=[talkback.card(s, now) for s in display_pool[:12]],
        echo=f"To {talkback.label(chosen_sessions[0])}: {message}" if verdict == "send" and chosen_sessions else None,
    )
    if smart_reason:
        res["smart_reason"] = smart_reason
    return res


def suggest(
    utterance,
    sessions,
    *,
    now=None,
    reply_target=None,
    root=None,
    hub_recent=(),
    hint=None,
    mic_device=None,
    allowed_origin=None,
    allow_llm=True,
    llm_runner=None,
):
    """Smart multi-signal + optional LLM thread routing suggestion."""
    now = time.time() if now is None else now
    valid_sessions = []
    for session in sessions:
        if isinstance(session, dict) and (at := _seconds(session.get("at", 0))) is not None:
            valid_sessions.append(dict(session, at=at))
    if reply_target is not None:
        return talkback.suggest(utterance, valid_sessions, now=now, reply_target=reply_target)
    live_all = sorted((s for s in valid_sessions if now - s["at"] <= talkback.LIVE_S),
                      key=lambda s: -s["at"])
    routable_all = [
        s for s in live_all
        if talkback.route_kind(s) and s.get("online") is not False
    ]
    primary = [s for s in routable_all if not is_background_or_ephemeral_session(s)]
    pool = primary
    display_pool = primary + [s for s in live_all if s not in primary]

    address, message = natural_split(utterance, live_all)
    if not message:
        return talkback.suggest(utterance, display_pool or valid_sessions, now=now)

    spoken_map = recent_spoken_by_thread(hub_recent)
    owner_sends = owner_recent_sends(root, allowed_origin=allowed_origin)
    valid_hint = (
        hint
        if (
            isinstance(hint, tuple)
            and len(hint) == 2
            and all(isinstance(x, str) and x for x in hint)
        )
        else None
    )
    runner = llm_runner or _default_llm_runner

    # 1. Explicit or natural address present
    if address:
        verdict, found = talkback.route(address, live_all, now)
        if verdict == "send":
            return _build_suggestion(
                utterance, address, message, "send", found, display_pool or live_all, now, "explicit_address"
            )
        if verdict == "tie":
            routable_found = [s for s in found if talkback.route_kind(s) and s.get("online") is not False]
            primary_found = [s for s in routable_found if not is_background_or_ephemeral_session(s)]
            narrowed = primary_found or routable_found or found
            if len(narrowed) == 1:
                return _build_suggestion(
                    utterance, address, message, "send", narrowed, display_pool or live_all, now, "explicit_filtered"
                )
            scored_tie = _score_candidates(
                message,
                narrowed,
                now=now,
                spoken_map=spoken_map,
                owner_sends=owner_sends,
                hint=valid_hint,
                mic_device=mic_device,
            )
            if len(scored_tie) >= 2 and scored_tie[0].total >= 32 and (scored_tie[0].total - scored_tie[1].total) >= 20:
                return _build_suggestion(
                    utterance, address, message, "send", [scored_tie[0].session], display_pool or live_all, now, "tie_disambiguated"
                )
            if allow_llm and len(scored_tie) >= 2:
                choice, conf = _ask_llm_router(message, scored_tie, hint=valid_hint, runner=runner)
                if 1 <= choice <= len(scored_tie) and conf == "high":
                    picked = scored_tie[choice - 1].session
                    return _build_suggestion(
                        utterance, address, message, "send", [picked], display_pool or live_all, now, "tie_llm"
                    )
            return _build_suggestion(
                utterance, address, message, "tie", [c.session for c in scored_tie], display_pool or live_all, now
            )
        # verdict == "none": user explicitly named something unknown -> never silently send elsewhere
        return talkback.suggest(utterance, display_pool or sessions, now=now)

    # 2. Unaddressed natural speech
    if not pool:
        return _build_suggestion(utterance, "", message, "none", [], display_pool or live_all, now)

    if len(pool) == 1:
        return _build_suggestion(
            utterance, "", message, "send", [pool[0]], display_pool, now, "only_live_thread"
        )

    scored = _score_candidates(
        message,
        pool,
        now=now,
        spoken_map=spoken_map,
        owner_sends=owner_sends,
        hint=valid_hint,
        mic_device=mic_device,
    )
    best = scored[0]
    runner_up = scored[1]
    margin = best.total - runner_up.total

    # Topic-clash check: if #1 won purely on continuity (topic == 0) while another thread has strong topic overlap,
    # do NOT blindly fast-path #1 without letting topic/LLM decide.
    rival_topic = max((c.topic for c in scored[1:]), default=0.0)
    topic_clash = best.topic == 0 and rival_topic >= 16.0

    # Fast-path deterministic high-confidence match (<2 ms)
    if not topic_clash and best.total >= 36.0 and margin >= 20.0:
        return _build_suggestion(
            utterance, "", message, "send", [best.session], display_pool, now, "deterministic"
        )

    # Strong pure topic match even when all threads have been idle >45 min
    if best.topic >= 32.0 and (best.topic - rival_topic) >= 16.0 and margin >= 16.0:
        return _build_suggestion(
            utterance, "", message, "send", [best.session], display_pool, now, "topic_match"
        )

    # Generic short follow-up ("yes go ahead", "what's the status?") when two threads were active nearly together:
    # if neither UI hint nor strong recency separates them, avoid guessing unless LLM sees a clear question match.
    if allow_llm:
        choice, conf = _ask_llm_router(message, scored, hint=valid_hint, runner=runner)
        if 1 <= choice <= len(scored):
            chosen = scored[choice - 1]
            other_best = max((c.total for i, c in enumerate(scored[:MAX_CANDIDATES_FOR_LLM], 1) if i != choice), default=0.0)
            if conf == "high" or (conf == "medium" and chosen.total >= 16.0 and chosen.total >= other_best):
                return _build_suggestion(
                    utterance, "", message, "send", [chosen.session], display_pool, now, f"llm_{conf}"
                )

    # Fallback: genuinely ambiguous -> ask with ranked candidates
    if GENERIC_FOLLOWUP_RE.match(message) and best.continuity >= 40.0 and margin >= 12.0 and not topic_clash:
        return _build_suggestion(
            utterance, "", message, "send", [best.session], display_pool, now, "recent_followup"
        )

    return _build_suggestion(
        utterance,
        "",
        message,
        "ask",
        [c.session for c in scored[:5]],
        display_pool,
        now,
        "ambiguous",
    )
