"""Pure-stdlib deterministic shaper turning raw agent reasoning into one natural spoken confirmation.

Runs strictly on the origin machine so raw reasoning text never crosses the wire or lands in hub logs.
Zero LLM/network calls, zero background memory, <3 ms execution.
"""
from collections import OrderedDict
import hashlib
import re
import threading

from hook.inbox_hook import valid_milestone_text
import speakability

PREFIX_CHARS = 600
MAX_CHARS = 110
MIN_WORDS = 5
MAX_WORDS = 16

_BOLD_HEADER_RE = re.compile(r"\*\*([^*\n]{12,180})\*\*")
_XML_TAG_RE = re.compile(r"</?[A-Za-z_][A-Za-z0-9_.:-]*\b[^>\n]*>")
_FENCE_BLOCK_RE = re.compile(r"```.*?```|~~~.*?~~~", re.S)
_FENCE_OPEN_RE = re.compile(r"(?:```|~~~).*\Z", re.S)
_MD_LINK_RE = re.compile(r"\[([^\[\]\n]+)\]\([^()\n]*\)")
_INLINE_TICK_RE = re.compile(r"`([^`\n]+)`")
_URL_RE = re.compile(r"(?:[a-z][a-z0-9+.\-]*://|www\.)\S+", re.I)
_PERCENT_ID_RE = re.compile(r"\b[A-Za-z0-9_.-]*%[0-9A-Fa-f]{2}[A-Za-z0-9_.%-]*%[0-9A-Fa-f]{2}[A-Za-z0-9_.%-]*")
_MCP_TOKEN_RE = re.compile(r"\b(?:mcp[_:][A-Za-z0-9_.:-]+|command:[A-Za-z0-9_.:-]+)\b", re.I)
_UUID_RE = re.compile(r"(?<![0-9A-Za-z])[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}(?![0-9A-Za-z])")
_HEX_RE = re.compile(r"\b(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{12,}\b")
_WIN_PATH_RE = re.compile(r"(?<![A-Za-z0-9.\\])(?:[A-Za-z]:[\\/]|\\\\)(?:[\w.+@$-]+[\\/])+([\w.+@$-]+)")
_POSIX_PATH_RE = re.compile(r"(?<![\w.~])~?/(?:[\w.+@-]+/)+([\w.+@-]+)")
_REL_PATH_RE = re.compile(r"\b(?:[\w.-]+/)+([\w.-]+\.(?:py|swift|ts|tsx|js|jsx|json|jsonl|md|sql|sqlite|sh|ps1|rs|go|toml|yaml|yml|css|html|txt|log|c|cpp|h|hpp))\b", re.I)
_LINE_LOC_RE = re.compile(r"(?<=[A-Za-z0-9_]):\d+(?:[-:]\d+)*\b")
_LINES_PHRASE_RE = re.compile(r"\blines?\s+\d+(?:\s*(?:-|to|through|–|—)\s*\d+)?\b", re.I)
_FILE_EXT_RE = re.compile(
    r"\b([A-Za-z][A-Za-z0-9_-]{1,48})\.(?:py|swift|ts|tsx|js|jsx|json|jsonl|md|sql|sqlite|sh|ps1|rs|go|toml|yaml|yml|css|html|txt|log)\b",
    re.I,
)
_TOOL_NAME_RE = re.compile(
    r"\b(?:run_command|read_file|edit_file|write_file|view_file|list_dir|find_by_name|"
    r"grep_search|search_web|invoke_subagent|define_subagent|manage_task|update_steps|"
    r"apply_patch|exec_command|delegate_task|task_status|t3_thread_[a-z_]+|preview_[a-z_]+)\b",
    re.I,
)

_LEAD_FILLER_RE = re.compile(
    r"^(?:(?:okay|ok|alright|all right|hmm+|hm|well|right|sure|got it|understood|"
    r"so|now|first(?: of all)?|next|wait|let's see|let me see|to start|to begin|to do this)"
    r"(?:\s*[,.:—–-]+\s*|\s+(?=(?:let's|let me|i'll|i will|i need|i should|i'm|we |the user|the owner|user ))))+",
    re.I,
)

_META_REJECT_RE = re.compile(
    r"\b(?:user[_ ]request|t3[_ ]code[_ ]instructions|system prompt|system instructions?|"
    r"critical rules?|user rules?|read-only sandbox|tool[_ ]call|tool calls?|json schema|"
    r"my instructions|follow these rules|strictly read-only|as an ai|"
    r"cannot comply|i am unable to|i'm sorry, i cannot|policy-active|statev2)\b",
    re.I,
)

_FILLER_SENTENCE_RE = re.compile(
    r"^(?:ok(?:ay)?|alright|all right|hmm+|hm|wait|hold on|one moment|sure|got it|"
    r"right|let me think|let's think|let's see|let me see|thinking|interesting|good|"
    r"makes sense|great|nice|cool)[.!…\s]*$",
    re.I,
)

_ACTION_PREFIX_RE = re.compile(
    r"^(?:(?:let's|let me|i'll|i will|i'm going to|i am going to|i need to|i should|"
    r"i have to|i must|i want to|i'd like to|i can|we need to|we should|we'll|we will|we can)"
    r"\s+(?:(?:first|quickly|carefully|now|also|just|briefly|go ahead and|try to|start by|begin by)\s+)*)"
    r"([a-z]+)\b(.*)$",
    re.I,
)

_IM_GERUND_RE = re.compile(
    r"^(?:i'm|i am|we're|we are)\s+(?:(?:going to\s+)|(?:now\s+|just\s+|currently\s+)?([a-z]+ing)\b)(.*)$",
    re.I,
)

_START_BY_RE = re.compile(
    r"^(?:starting|beginning)\s+(?:by|with)\s+([a-z]+ing)\b(.*)$",
    re.I,
)

_USER_RESTATEMENT_RE = re.compile(r"^(?:the\s+)?(?:user|owner)\s+(?:wants|is asking|asked|asks|said|says|would like|needs)\b", re.I)

_GERUND_START_RE = re.compile(r"^[A-Z]?[a-z]{2,}ing\b")
_LIST_MARKER_RE = re.compile(r"^(?:[-*•]|\d{1,3}[.)])\s+")

_DANGLING_TAIL = frozenset({
    "a", "about", "after", "already", "although", "an", "and", "are", "as", "at",
    "be", "because", "been", "before", "being", "both", "but", "by", "can", "cannot",
    "could", "currently", "did", "do", "does", "during", "each", "either", "every",
    "for", "from", "had", "has", "have", "having", "how", "if", "in", "into", "is",
    "its", "may", "might", "must", "neither", "nor", "not", "of", "on", "once",
    "only", "onto", "or", "our", "shall", "should", "simultaneously", "since", "so",
    "still", "such", "than", "that", "the", "their", "then", "these", "this",
    "those", "though", "through", "to", "toward", "towards", "under", "unless",
    "until", "upon", "very", "via", "was", "were", "what", "when", "whenever",
    "where", "wherever", "whether", "which", "while", "who", "whose", "why", "will",
    "with", "within", "without", "would", "yet", "your",
})

_VERB_GERUNDS = {
    "add": "Adding",
    "adjust": "Adjusting",
    "align": "Aligning",
    "analyze": "Analyzing",
    "archive": "Archiving",
    "audit": "Auditing",
    "bind": "Binding",
    "build": "Building",
    "cancel": "Cancelling",
    "capture": "Capturing",
    "catch": "Catching",
    "change": "Changing",
    "chat": "Chatting",
    "check": "Checking",
    "clean": "Cleaning",
    "clear": "Clearing",
    "close": "Closing",
    "collect": "Collecting",
    "commit": "Committing",
    "compare": "Comparing",
    "configure": "Configuring",
    "confirm": "Confirming",
    "connect": "Connecting",
    "convert": "Converting",
    "copy": "Copying",
    "create": "Creating",
    "debug": "Debugging",
    "delete": "Deleting",
    "deliver": "Delivering",
    "deploy": "Deploying",
    "design": "Designing",
    "diagnose": "Diagnosing",
    "dig": "Digging",
    "disable": "Disabling",
    "display": "Displaying",
    "distill": "Distilling",
    "draft": "Drafting",
    "drop": "Dropping",
    "edit": "Editing",
    "enable": "Enabling",
    "ensure": "Ensuring",
    "evaluate": "Evaluating",
    "examine": "Examining",
    "explain": "Explaining",
    "explore": "Exploring",
    "extract": "Extracting",
    "fetch": "Fetching",
    "figure": "Figuring",
    "filter": "Filtering",
    "find": "Finding",
    "fix": "Fixing",
    "follow": "Following",
    "format": "Formatting",
    "gather": "Gathering",
    "get": "Getting",
    "handle": "Handling",
    "hide": "Hiding",
    "hook": "Hooking",
    "identify": "Identifying",
    "implement": "Implementing",
    "inspect": "Inspecting",
    "install": "Installing",
    "investigate": "Investigating",
    "isolate": "Isolating",
    "keep": "Keeping",
    "launch": "Launching",
    "link": "Linking",
    "list": "Listing",
    "locate": "Locating",
    "look": "Looking",
    "make": "Making",
    "map": "Mapping",
    "measure": "Measuring",
    "merge": "Merging",
    "migrate": "Migrating",
    "monitor": "Monitoring",
    "move": "Moving",
    "open": "Opening",
    "organize": "Organizing",
    "parse": "Parsing",
    "patch": "Patching",
    "pin": "Pinning",
    "plan": "Planning",
    "polish": "Polishing",
    "prepare": "Preparing",
    "profile": "Profiling",
    "pull": "Pulling",
    "push": "Pushing",
    "query": "Querying",
    "read": "Reading",
    "rebase": "Rebasing",
    "refactor": "Refactoring",
    "remove": "Removing",
    "render": "Rendering",
    "repair": "Repairing",
    "replace": "Replacing",
    "reply": "Replying",
    "reproduce": "Reproducing",
    "reset": "Resetting",
    "resize": "Resizing",
    "resolve": "Resolving",
    "restart": "Restarting",
    "review": "Reviewing",
    "rewrite": "Rewriting",
    "route": "Routing",
    "run": "Running",
    "save": "Saving",
    "scan": "Scanning",
    "search": "Searching",
    "see": "Checking",
    "send": "Sending",
    "set": "Setting",
    "shape": "Shaping",
    "ship": "Shipping",
    "show": "Showing",
    "skip": "Skipping",
    "sort": "Sorting",
    "start": "Starting",
    "stop": "Stopping",
    "strip": "Stripping",
    "style": "Styling",
    "summarize": "Summarizing",
    "support": "Supporting",
    "switch": "Switching",
    "sync": "Syncing",
    "test": "Testing",
    "trace": "Tracing",
    "track": "Tracking",
    "trim": "Trimming",
    "understand": "Looking into",
    "update": "Updating",
    "upgrade": "Upgrading",
    "validate": "Validating",
    "verify": "Verifying",
    "walk": "Walking",
    "weigh": "Weighing",
    "wire": "Wiring",
    "write": "Writing",
}

_SENTENCE_DONE_RE = re.compile(r'(?:[.!?]["\')\]]*(?:\s|\n)|[。！？]|\n)')
_CLAUSE_BOUNDARY_RE = re.compile(r"(?:[,;:]\s|\s[-–—]\s|—)")
_CLAUSE_CUT_RE = re.compile(r"(?:,\s*(?:and\s+then|then|so\s+that|which|before|after)\b|\s+and\s+then\b|;\s+|\s+[–—-]\s+)", re.I)


def _to_gerund(verb):
    low = verb.lower()
    if low in _VERB_GERUNDS:
        return _VERB_GERUNDS[low]
    if len(low) < 3 or not low.isalpha():
        return None
    if low.endswith("ing"):
        return low.capitalize()
    if low.endswith("ie"):
        return (low[:-2] + "ying").capitalize()
    if low.endswith("e") and not low.endswith(("ee", "ye", "oe")):
        return (low[:-1] + "ing").capitalize()
    return (low + "ing").capitalize()


def streaming_ready(text, *, streaming=True, elapsed_s=0.0):
    """True when a reasoning buffer has enough complete structure to extract a confirmation."""
    if not isinstance(text, str):
        return False
    prefix = text[:PREFIX_CHARS].strip()
    if not prefix:
        return False
    if not streaming:
        return True
    if _BOLD_HEADER_RE.search(prefix):
        return True
    cleaned = _XML_TAG_RE.sub(" ", prefix)
    cleaned = _LEAD_FILLER_RE.sub("", cleaned.lstrip())
    for match in _SENTENCE_DONE_RE.finditer(cleaned):
        if match.start() >= 30:
            head = cleaned[:match.start()].strip()
            if head and not _FILLER_SENTENCE_RE.match(head):
                return True
    if elapsed_s >= 1.0:
        for match in _CLAUSE_BOUNDARY_RE.finditer(cleaned):
            if match.start() >= 45:
                return True
    return False


def _clean_source(text):
    t = text[:PREFIX_CHARS]
    t = _FENCE_BLOCK_RE.sub(" ", t)
    t = _FENCE_OPEN_RE.sub(" ", t)
    t = _XML_TAG_RE.sub(" ", t)
    t = _MD_LINK_RE.sub(r"\1", t)
    t = _INLINE_TICK_RE.sub(r" \1 ", t)
    t = _URL_RE.sub(" ", t)
    t = _PERCENT_ID_RE.sub(" ", t)
    t = _MCP_TOKEN_RE.sub(" ", t)
    t = _UUID_RE.sub(" ", t)
    t = _HEX_RE.sub(" ", t)
    t = _WIN_PATH_RE.sub(r"\1", t)
    t = _POSIX_PATH_RE.sub(r"\1", t)
    t = _REL_PATH_RE.sub(r"\1", t)
    t = _LINE_LOC_RE.sub("", t)
    t = _LINES_PHRASE_RE.sub("", t)
    t = _FILE_EXT_RE.sub(r"\1", t)
    t = _TOOL_NAME_RE.sub(" ", t)
    t = re.sub(r"\b([A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+)\b", lambda m: m.group(1).replace("_", " "), t)
    return t


def _rewrite_intent(sentence):
    s = sentence.strip()
    s = re.sub(r"^[\-\*•#>:\s]+", "", s)
    s = re.sub(r"\*\*([^*\n]+)\*\*", r"\1", s)
    s = _LEAD_FILLER_RE.sub("", s).strip()
    if not s or _FILLER_SENTENCE_RE.match(s) or _META_REJECT_RE.search(s):
        return None

    m = _START_BY_RE.match(s)
    if m:
        s = m.group(1).capitalize() + m.group(2)

    m = _IM_GERUND_RE.match(s)
    if m and m.group(1):
        s = m.group(1).capitalize() + m.group(2)

    m = _ACTION_PREFIX_RE.match(s)
    converted_gerund = False
    if m:
        gerund = _to_gerund(m.group(1))
        rest = m.group(2).strip()
        if gerund and rest:
            s = f"{gerund} {rest}"
            converted_gerund = True
        elif rest:
            s = f"Checking {rest}"
            converted_gerund = True

    if converted_gerund:
        def _parallel_verb(match):
            verb = match.group(1).lower()
            ger = _VERB_GERUNDS.get(verb)
            return f"and {ger.lower()}" if ger else match.group(0)
        s = re.sub(r"\band\s+([a-z]+)\b", _parallel_verb, s)

    # Strip leftover "let's see" or "check to see" redundancies and first-person meta tails.
    s = re.sub(r"^(?:Checking|Looking)\s+to\s+see\b", "Checking", s, flags=re.I)
    s = re.sub(r"^Looking\s+into\s+into\b", "Looking into", s, flags=re.I)
    s = re.sub(r"\b(?:first|next)\s*[.!?]*$", "", s, flags=re.I).strip()
    s = re.sub(r"\s+", " ", s).strip()
    if not s:
        return None
    if s[0].islower():
        s = s[0].upper() + s[1:]
    return s


def _trim_words(text, max_words=MAX_WORDS, min_words=MIN_WORDS):
    full_words = text.split()
    if len(full_words) <= max_words:
        return text
    # Prefer cutting at an internal clause boundary if one falls inside [min_words, max_words].
    cut_mid_phrase = False
    for match in _CLAUSE_CUT_RE.finditer(text):
        head = text[:match.start()].strip(" ,;:-–—")
        if min_words <= len(head.split()) <= max_words:
            words = head.split()
            break
    else:
        words = full_words[:max_words]
        cut_mid_phrase = True
    # Avoid slicing a multi-word Proper Noun (e.g. "upload to App Store" -> "upload to App").
    if (
        cut_mid_phrase
        and len(words) > min_words + 1
        and words[-1][:1].isupper()
        and full_words[len(words)][:1].isupper()
        and words[-2].rstrip(",;:").lower() in {"to", "in", "on", "for", "from", "with", "at", "into", "via"}
    ):
        words.pop()
    while len(words) > min_words and words[-1].rstrip(",;:.!?").lower() in _DANGLING_TAIL:
        words.pop()
    return " ".join(words).rstrip(" ,;:-–—")


def _finalize(candidate, *, lang="en", from_header=False, min_words=MIN_WORDS):
    if not candidate:
        return None
    # Cut multi-clause run-ons before speakability truncation.
    if len(candidate) > MAX_CHARS:
        for match in _CLAUSE_CUT_RE.finditer(candidate):
            head = candidate[:match.start()].strip(" ,;:-–—")
            if 24 <= len(head) <= MAX_CHARS - 2 and len(head.split()) >= min_words:
                candidate = head
                break
    cleaned = speakability.opening_phrase(candidate, budget=MAX_CHARS, lang=lang)
    if not cleaned:
        return None
    if _META_REJECT_RE.search(cleaned):
        return None
    if re.search(r"\b(?:the user|user wants|user asked|owner asked|owner wants)\b", cleaned, re.I):
        return None
    is_cjk = bool(re.search(r"[\u3040-\u30ff\u3400-\u9fff]", cleaned))
    if is_cjk:
        if len(cleaned) < 6 or len(cleaned) > MAX_CHARS:
            return None
    else:
        words = cleaned.split()
        was_truncated = len(candidate.strip()) > len(cleaned)
        if len(words) > MAX_WORDS or was_truncated:
            cap = min(len(words), MAX_WORDS)
            trimmed = _trim_words(candidate.strip().rstrip(".!?"), cap, min_words=min_words)
            cleaned = speakability.opening_phrase(trimmed, budget=MAX_CHARS, lang=lang)
            if not cleaned:
                return None
            words = cleaned.split()
        if from_header and 3 <= len(words) < min_words and _GERUND_START_RE.match(cleaned):
            suffix = " now" if len(words) == min_words - 1 else " right now"
            cleaned = speakability.opening_phrase(cleaned.rstrip(".!?") + suffix, budget=MAX_CHARS, lang=lang)
            words = cleaned.split()
        if not (min_words <= len(words) <= MAX_WORDS):
            return None
    if len(cleaned) > MAX_CHARS or not valid_milestone_text(cleaned):
        return None
    return cleaned


def _extract_candidates(raw, *, streaming=False):
    """Read opening candidates, ignoring explicit recaps of the request."""
    headers = []
    for match in _BOLD_HEADER_RE.finditer(raw[:PREFIX_CHARS]):
        body = _clean_source(match.group(1)).strip()
        if body:
            headers.append(body)

    cleaned = _clean_source(raw)
    # Remove bold header lines from body splitting so we don't glue a header onto sentence 1.
    body_text = _BOLD_HEADER_RE.sub("\n", cleaned)
    lines = [line.strip() for line in body_text.splitlines() if line.strip()]
    raw_sentences = []
    for line in lines[:6]:
        for sent in speakability.sentences(line):
            raw_sentences.append(sent)
            if len(raw_sentences) >= 6:
                break
        if len(raw_sentences) >= 6:
            break

    # While streaming without a completed sentence, allow a clause prefix from the first line.
    if streaming and raw_sentences:
        last = raw_sentences[-1]
        if not last.rstrip("\"'”’)]").endswith((".", "!", "?", "。", "！", "？")):
            if len(raw_sentences) > 1:
                raw_sentences.pop()
            else:
                m = _CLAUSE_BOUNDARY_RE.search(last, 40) if len(last) >= 45 else None
                if m:
                    raw_sentences = [last[:m.start()].strip()]
                else:
                    raw_sentences = []

    actions = []
    for sent in raw_sentences[:5]:
        trimmed = _LEAD_FILLER_RE.sub("", _LIST_MARKER_RE.sub("", sent.strip()))
        if not trimmed or _META_REJECT_RE.search(trimmed):
            continue
        if (_ACTION_PREFIX_RE.match(trimmed) or _IM_GERUND_RE.match(trimmed)
                or _START_BY_RE.match(trimmed) or _GERUND_START_RE.match(trimmed)):
            actions.append(trimmed)
    return headers, actions


def shape_thinking_confirmation(text, *, streaming=False, elapsed_s=0.0, lang="en", prompt_text=""):
    """Shape raw reasoning text into one crisp, natural spoken confirmation (5-16 words, <=110 chars).

    Returns None when no clean, informative confirmation can be formed. Never returns boilerplate.
    """
    if not streaming_ready(text, streaming=streaming, elapsed_s=elapsed_s):
        return None
    headers, actions = _extract_candidates(text, streaming=streaming)
    for group, is_header in ((actions, False), (headers, True)):
        for raw_candidate in group:
            if _USER_RESTATEMENT_RE.match(raw_candidate) or re.search(r"\b(?:maybe|perhaps|might)\b", raw_candidate, re.I):
                continue
            # Judge the recap before coordinated verbs become gerunds the prompt never used.
            if speakability.opening_is_recap(raw_candidate, prompt_text):
                continue
            rewritten = _rewrite_intent(raw_candidate)
            result = _finalize(rewritten, lang=lang, from_header=is_header)
            if result and not speakability.opening_is_recap(result, prompt_text):
                return result
    return None


# -- Instant owner-prompt spoken confirmations (<1 ms on origin) -------------------------

_BLOCK_WRAPPER_RE = re.compile(
    r"<(?:t3_code_instructions|runtime_info|SYSTEM_MESSAGE|ADDITIONAL_METADATA)\b[^>]*>.*?"
    r"</(?:t3_code_instructions|runtime_info|SYSTEM_MESSAGE|ADDITIONAL_METADATA)>",
    re.S | re.I,
)
_USER_REQ_EXTRACT_RE = re.compile(
    r"<user_request>\s*(.*?)\s*</user_request>",
    re.S | re.I,
)
_T3_RELAY_BANNER_RE = re.compile(
    r"^\s*\[T3 Code:[^\]]+\]\s*",
    re.I,
)
_VOICE_TAG_RE = re.compile(r"^\s*\[(?:voice|hearwire)\]\s*", re.I)
_WAKE_LEAD_RE = re.compile(r"^\s*(?:hey\s+|hi\s+)?(?:bella|diana|sarah|heart|hearwire)\s*[,:;-]?\s*", re.I)

_TRIVIAL_PROMPT_ONLY_RE = re.compile(
    r"^\s*(?:hi|hello|hey|yo|sup|thanks|thank you|ok|okay|good|cool|nice|great|"
    r"skip|skip it|stop|stop talking|quiet|mute|unmute|"
    r"(?:hi[,\s]+|hey[,\s]+|hide[,\s]+)?doing a voice test(?:\s+on\s+[\w\s]+)?|"
    r"voice test|testing(?:\s+1\s*2\s*3)?|can you hear me)[.!?,\s]*$",
    re.I,
)

_WARMUP_SENTENCE_RE = re.compile(
    r"^\s*(?:(?:okay|ok|alright|hi|hey|hello|well)[,\s]+)*(?:okay|ok|alright|hi|hey|hello|"
    r"yes(?:\s+confirmed\s+works.*)?|"
    r"i\s+think\s+it\s+needs\s+(?:a\s+)?few\s+things|"
    r"some\s*where\s+you\s+might\s+be|"
    r"there\s+might\s+be\s+(?:a\s+)?thing\s+we\s+can\s+fix|"
    r"it(?:'s|\s+is)\s+fine|i\s+wasn'?t\s+here.*|ok\s+good)[.!?,\s]*$",
    re.I,
)

def _extract_user_prompt_body(raw_prompt):
    if not isinstance(raw_prompt, str) or not raw_prompt.strip():
        return ""
    t = _BLOCK_WRAPPER_RE.sub(" ", raw_prompt)
    m = _USER_REQ_EXTRACT_RE.search(t)
    if m:
        t = m.group(1)
    t = _T3_RELAY_BANNER_RE.sub("", t.strip())
    t = _VOICE_TAG_RE.sub("", t.strip())
    t = _WAKE_LEAD_RE.sub("", t.strip())
    t = _clean_source(t)
    return " ".join(t.split()).strip()


# A literal limit or purpose can make the confirmation specific even if no model is
# available. Keep the clause whole: clipping "without X unless Y" changes the promise.
_SCOPE_RE = re.compile(
    r"(?:^|[,.!;?]\s*|\bbut\s+)(?:please\s+)?(?:don['’]t|do not)\s+([^.!?;]+)", re.I,
)
_PURPOSE_RE = re.compile(r"\b(?:so (?:that )?(?:I|we) can|in order to)\s+([^.!?;]+)", re.I)
_EXPLAIN_ONLY_RE = re.compile(r"^(?:just|only) explain(?: it| this| that)?(?: for now)?[.!]?$", re.I)
_ORDER_RE = re.compile(
    r"^(?:before (?:you|we) [^,]+,\s*(?P<before>[^,.!?;]+)|"
    r"(?P<first>[^,.!?;]+?)\s+first(?:[,.!?;]|$)|(?P<then>[^,.!?;]+?)\s+(?:and )?then\b)", re.I,
)
_CONTRAST_FAILURE_RE = re.compile(
    r"\b(?:works?|fine|okay)\b[^.!?;]{0,40}\bbut\s+"
    r"([a-z][a-z ’'-]+?\s+(?:fails?|is silent|is missing|is cut off|is blank|is broken))$",
    re.I,
)
_SENSITIVE_RE = re.compile(
    r"\b(?:password|passphrase|passcode|credential|token|secret|recovery phrase|seed phrase|"
    r"private key|api key|verification code|security code|social security|credit card|PIN|OTP)s?\b|"
    r"\S+@\S+|\b\d{4,}\b", re.I,
)
_UNCERTAIN_RE = re.compile(
    r"""["“”‘’](?=\s|$)|(?:^|\s)['‘“"]|\b(?:if|unless|suppose|imagine|example|hypothetically|actually|on second thought|never mind|scratch that)\b""", re.I,
)
_LATER_PROHIBITION_RE = re.compile(
    r"\b(?:no|not|never|don['’]t|do not|instead|cancel|skip|stop|without|avoid|forget)\b", re.I,
)
_ACKS = ("I'm on it.", "Got it.", "Understood.", "Okay.")
_ACK_CACHE = OrderedDict()
_ACK_LOCK = threading.Lock()


def _acknowledge(body):
    # A hook process may only see one prompt. A stable seed varies those calls too.
    key = hashlib.blake2b(body.encode("utf-8", "replace"), digest_size=8).digest()
    with _ACK_LOCK:
        if key not in _ACK_CACHE:
            recent = list(_ACK_CACHE.values())[-2:]
            choices = [line for line in _ACKS if line not in recent]
            _ACK_CACHE[key] = choices[key[0] % len(choices)]
            if len(_ACK_CACHE) > 128:
                _ACK_CACHE.popitem(last=False)
        return _ACK_CACHE[key]


def _is_sensitive(text):
    # Identifiers hide keywords from word boundaries ("access_token", "apiKey") until the
    # spoken body splits them, so test the split form too.
    split = re.sub(r"(?<=[a-z])(?=[A-Z])|_+", " ", text)
    return bool(_SENSITIVE_RE.search(text) or _SENSITIVE_RE.search(split))


def prompt_can_be_interpreted(prompt):
    # Quotes, conditionals and truncated text can reverse the apparent request.
    return (len(prompt) <= PREFIX_CHARS and not _is_sensitive(prompt)
            and not _UNCERTAIN_RE.search(prompt))


def _short_clause(match):
    if not match:
        return None
    clause = next((part.strip(" ,.") for part in match.groups() if part), "")
    if (not re.fullmatch(r"[A-Za-z][A-Za-z '’-]*", clause) or len(clause.split()) > 10
            or re.search(r"\b(?:and|but|then|because|instead|except|until|unless|only|so)\b", clause, re.I)
            or clause.split()[-1].casefold() in _DANGLING_TAIL):
        return None
    return clause


_ACTOR_PRONOUN_RE = re.compile(r"\b(?:i|you)(?:['’](?:m|re|ve|ll|d))?\b", re.I)


def _to_listener(clause):
    """Re-voice possessives for the listener, or None when an embedded actor would swap sides."""
    if _ACTOR_PRONOUN_RE.search(clause):
        # "the settings I use" cannot become "the settings I use" in my voice, nor safely "you use".
        return None
    pronouns = {"my": "your", "mine": "yours", "me": "you", "your": "my", "yours": "mine"}
    return re.sub(r"\b(?:my|mine|me|your|yours)\b", lambda m: pronouns[m.group().lower()], clause, flags=re.I)


def shape_prompt_confirmation(prompt_text, *, thread_title="", lang="en"):
    """Speak an explicit constraint or purpose; acknowledge an otherwise unqualified request."""
    body = _extract_user_prompt_body(prompt_text)
    if not body or _TRIVIAL_PROMPT_ONLY_RE.match(body) or _META_REJECT_RE.search(body):
        return None
    if body.startswith("/"):
        parts = body.split(None, 1)
        if len(parts) != 2 or parts[0].lower() not in {"/plan", "/boost", "/teamwork", "/grill-me", "/goal"}:
            return None
        body = parts[1]
    lines = speakability.sentences(body)
    if all(_WARMUP_SENTENCE_RE.match(line) for line in lines):
        return None
    # The spoken body is cleaned text, so check it as well as the raw prompt.
    if prompt_can_be_interpreted(prompt_text) and prompt_can_be_interpreted(body):
        for index, line in enumerate(lines):
            if line.endswith("?"):
                continue
            if index == len(lines) - 1 and _EXPLAIN_ONLY_RE.fullmatch(line):
                return "I'll stick to an explanation."
            scope = _short_clause(_SCOPE_RE.search(line))
            goal = _short_clause(_PURPOSE_RE.search(line))
            first = _short_clause(_ORDER_RE.match(re.sub(r"^(?:ok(?:ay)?|please)[, ]+", "", line, flags=re.I)))
            failure = _short_clause(_CONTRAST_FAILURE_RE.search(line.rstrip(".!")))
            if scope and index == len(lines) - 1 and scope.split()[0].casefold() in _VERB_GERUNDS:
                lead, clause, tail = "I won't ", scope, ""
            elif failure:
                lead, clause, tail = "I'll focus on why ", failure, ""
            elif first and first.split()[0].casefold() in _VERB_GERUNDS:
                lead, clause, tail = "I'll ", first[0].lower() + first[1:], " first"
            elif goal and not re.search(r"\b(?:no|never|not|don['’]t|instead of)\b", line, re.I):
                lead, clause, tail = "The goal is to ", goal, ""
            else:
                continue
            # A later prohibition can cancel or narrow what an earlier sentence asked for.
            if _LATER_PROHIBITION_RE.search(" ".join(lines[index + 1:])):
                break
            listener = _to_listener(clause)
            if listener is None:
                continue
            candidate = lead + listener + tail
            finalized = _finalize(candidate, lang=lang, min_words=2)
            if finalized:
                return finalized
    return _acknowledge(body)


# The prompt model may rearrange the person's content words into a goal. New
# nouns, quantities, tools or actions must come from real agent commentary.
_GOAL_LANGUAGE = frozenset("""
    a an the and that this to on of from for by in with as at than how what where whether when which who
    it its they them you your yours my our we i is are be can should needs need able matters goal
    clearly clear tell understand understood mean means meaning request focus match matches keep stay
""".split())


def finalize_prompt_plan(candidate, *, lang="en", source_text=""):
    """Validate an inferred goal before speaking it. A failed guess falls back locally."""
    if not isinstance(candidate, str):
        return None
    line = candidate.strip().strip('"“”')
    if (line.casefold() == "pass" or not valid_milestone_text(line)
            or len(line) > 85 or len(line.split()) > 14
            or speakability.opening_is_recap(line, source_text)):
        return None
    low = line.casefold()
    if not re.search(r"\b(?:should|needs? to|the goal is to|what matters is)\b", low):
        return None
    # Constraints with explicit prohibitions are voiced by the extractive path.
    # Reordering their words can silently invert who may do what.
    if (not prompt_can_be_interpreted(source_text)
            or re.search(r"\b(?:no|not|never|without|avoid|except|instead|rather|[a-z]+n['’]t)\b",
                         source_text, re.I)):
        return None
    tokens = set(re.findall(r"\w+", low)) - _GOAL_LANGUAGE
    source_words = set(re.findall(r"\w+", source_text.casefold()))
    if len(tokens) < 2 or not tokens.issubset(source_words) or _reverses_direction(low, source_text):
        return None
    return _finalize(line, lang=lang, min_words=4)


_DIRECTION_RE = re.compile(
    r"\b(\w+)\s+(?:into|onto|to|from|toward|towards|than|over)\s+(?:(?:the|a|an|my|your|our|its|their)\s+)?(\w+)",
    re.I,
)


def _reverses_direction(line, source_text):
    """True when the goal names both ends of a directional phrase in the opposite order."""
    words = re.findall(r"\w+", line.casefold())
    for match in _DIRECTION_RE.finditer(source_text.casefold()):
        start, end = match.groups()
        if start in _GOAL_LANGUAGE or end in _GOAL_LANGUAGE or start == end:
            continue
        if start in words and end in words and words.index(start) > words.index(end):
            return True
    return False
