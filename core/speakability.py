"""Markdown / terminal text -> text a TTS engine reads well.

speaker.py imports this module and runs every utterance through it:
speakable() for message text (full markdown), phrase() for one-line notify
text, then transport_safe() as the final pass; sentences() and
group_sentences() cut the cleaned text into synthesis pieces for Pocket-TTS.

Pure functions, STDLIB ONLY (`re`; `json`/`os` only for the one I/O, reading
the optional glossary files at import): no env reads, no logging, no global
mutable state after import.  That purity is what keeps it trivially testable.

Golden corpus: test_speakability.py next to this file.
"""
import re

from speech_text_locales import MARKERS, localized_numbers
from language import language_budget, normalize_language

__version__ = "1.4.0"          # bumped on every table/regex change

# ------------------------------------------------------------------ tables

_MONTHS = ("January", "February", "March", "April", "May", "June", "July",
           "August", "September", "October", "November", "December")

# ALL-CAPS project codenames -> spoken form. Matched as a whole token, with an
# optional possessive suffix ('s or ’s) that is preserved. Filled from
# core/glossary.json (shipped examples) and glossary.local.json (yours, gitignored)
# at the checkout root; both optional, both {"codenames": {...}, "glossary": {...}}.
CODENAMES = {}


def _load_glossary_files():
    """The module's one I/O: read the two glossary files at import (json is stdlib)."""
    import json as _json
    import os as _os
    here = _os.path.dirname(_os.path.abspath(__file__))
    for path in (_os.path.join(here, "glossary.json"), _os.path.join(_os.path.dirname(here), "glossary.local.json")):
        try:
            with open(path, encoding="utf-8") as f:
                d = _json.load(f)
        except Exception:
            continue
        CODENAMES.update({str(k).upper(): str(v) for k, v in (d.get("codenames") or {}).items()})
        GLOSSARY.update({str(k): str(v) for k, v in (d.get("glossary") or {}).items()})

# CamelCase tokens that must NOT be split at the lower->upper boundary.
_CAMEL_KEEP = frozenset((
    "GitHub", "GitLab", "JavaScript", "TypeScript", "PowerShell", "YouTube",
    "LinkedIn", "PayPal", "OpenAI", "ChatGPT", "iPhone", "iPad", "macOS",
    "iOS", "DevOps", "PostgreSQL", "MySQL", "SQLite", "NumPy", "PyTorch",
    "TensorFlow", "JSONL", "McpTransport",
))

# Whole-token jargon -> spoken form (case-SENSITIVE, longest key first).
GLOSSARY = {
    "WSL2": "W S L two", "WSL": "W S L", "PCM_16": "P C M sixteen",
    "PCM16": "P C M sixteen", "fcntl": "F control", "tmux": "tee mux",
    "pytest": "pie test", "jsonl": "jason L", "stdin": "standard in",
    "stdout": "standard out", "stderr": "standard error", "onnx": "onyx",
    "venv": "V env", "npm": "N P M", "sudo": "soo doo", "cwd": "C W D",
    "PHI": "P H I", "JSONL": "jason L", "ONNX": "onyx", "Ctrl": "control",
    # 2-3 letter ALL-CAPS words the model would otherwise spell letter by letter
    # (every capital is its own token in Pocket's 4000-piece vocabulary).
    "GO": "go", "NO": "no", "OK": "okay", "RAM": "ram",
}

# ALL-CAPS tokens of 4+ letters are spelled out letter by letter by Pocket-TTS
# (its tokenizer has no multi-letter capital pieces). Most of them in practice
# are shouted WORDS (PASS, FAIL, READY, INCOMPLETE, RUNLOG), not initialisms,
# so a 4+ letter run with an interior vowel is read as a word (Title-cased).
# Initialisms without an interior vowel (HTML, HTTPS, ISBN, NCPDP) and the
# keep-list below are left alone and stay spelled.
_CAPS_KEEP = frozenset((
    "UUID", "GUID", "IEEE", "NVME", "SSID", "SSML", "UDIMM", "DIMM", "FHIR",
    "DMCA", "AEAD", "OIDC", "SAML", "LDAP", "IMAP", "SMTP", "HTTP", "HTTPS",
))
_CAPS_WORD_RE = re.compile(r"\b([A-Z]{4,})(['’]s)?\b")
_VOWELS = frozenset("AEIOU")

# 1.2.0 (his call 10-07): units, "PT" -> Pacific and "a point b point c" versions REMOVED --
# numbers and units go to the engine as written.
# "~67 words" -> "about 67 words" (runs after the home-path rule took its ~/)
_APPROX_RE = re.compile(r"~\s?(?=\d)")

# --- heteronyms -----------------------------------------------------------
# Pocket-TTS has no phoneme input, so a context-dependent pronunciation can
# only be forced by RESPELLING the word. Each rule = (regex, key); the key
# looks up the respelling in HETERONYMS. A value of None means "leave the word
# as written" -- set it only once the respelling has been confirmed by ear
# in a listening test. Rules are ordered; the first match wins per word.
HETERONYMS = {
    "read_past": None,      # was "red" (1.1.0); OFF 10-07, his call
    "live_short": None,     # /lɪv/ "I live on the laptop"  (candidate: "liv")
    "live_long": None,      # /laɪv/ "the site is live"      (candidate: "lyve")
    "record_noun": None,    # /ˈrɛkərd/ "the record"          (candidate: "reckord")
    "close_adj": None,      # /kloʊs/ "close to done"         (candidate: "cloce")
}
_PRON = r"(?:I|we|he|she|it|they|who|I've|we've|they've|you've|has|have|had|having|" \
        r"is|are|was|were|be|been|being|get|gets|got|getting|already|just)"
# "read" used as a noun-adjunct stays /riːd/: "has read access", "is read-only"
_READ_NOUN_NEXT = r"(?!\s*-|\s+(?:access|permissions?|speed|path|only|mode|locks?|replicas?|rate|" \
                  r"requests?|write|heavy|side|through|cache|scope|calls?|ops?|timeouts?|buffers?|" \
                  r"latency|pointers?|heads?|from|into)\b)"
_HET_RULES = (
    # past/participle "read": "I read the file", "is read", "already read"
    (re.compile(r"(?i)\b(%s\s+)(read)\b%s" % (_PRON, _READ_NOUN_NEXT)), "read_past"),
    # "I live on the laptop", "people live in", "where they live"
    (re.compile(r"(?i)\b((?:I|you|we|they|people|users|humans|families|who|to)\s+)(live)\b"),
     "live_short"),
    # every other "live" in Claude's output is the adjective/adverb: "is live", "go live", "live site"
    (re.compile(r"(?i)\b()(live)\b"), "live_long"),
    # noun "record": "the record", "a record of", "its record"
    (re.compile(r"(?i)\b((?:the|a|this|that|its|his|her|their|my|our|your|each|every|one|two|three|"
                r"new|public|official|ledger|run|no|of|per|all|these|those|several|many|more|some|\d+)"
                r"\s+)(records?)\b"), "record_noun"),
    # adjective "close": "close to done", "is close", "too close", "a close call"
    (re.compile(r"(?i)\b()(close)(?=\s+(?:to|enough|call|by|range|second|match|together)\b)"),
     "close_adj"),
    (re.compile(r"(?i)\b((?:too|very|so|pretty|quite|how|that|is|are|was|were|getting|get|got|"
                r"still|not)\s+)(close)\b(?!\s+(?:the|it|them|this|that|your|my|our|out|down|up)\b)"),
     "close_adj"),
)
# NOTE: "wav" is deliberately NOT in GLOSSARY — it would mangle filenames
# ("kokoro-tts-x.wav" -> "...x.wave"). Do not add it.

_DANGLING = frozenset((
    "and", "or", "but", "the", "a", "an", "to", "of", "in", "on", "for",
    "with", "at", "by", "from", "that", "which", "is", "was", "as", "into",
))

# Trailing characters a word-boundary cut leaves behind that must be REMOVED
# (not decorated with a '.') by repair_terminal_punctuation.
_TRAILING_JUNK = ",;-–—、，；"

# Money. NOTE the `(?:\s*([kKmMbB]))?` grouping — it differs from the shipped
# speak-summary `_MONEY_RE` and the difference is a BUG FIX: `\s*([kKmMbB])?\b`
# swallows the space after a suffix-less amount, so "$149 orders" became
# "149 dollarsorders". Making the whitespace part of the optional suffix group
# keeps the space.
_MONEY_RE = re.compile(r"\$(\d+(?:,\d{3})*(?:\.\d+)?)(?:\s*([kKmMbB]))?\b")

# Underscores. `test_judge.py` must survive; `_emphasis_` must not.
_SNAKE_RE = re.compile(r"[A-Za-z0-9]+(?:_[A-Za-z0-9]+)+")
_EDGE_US_RE = re.compile(r"(?<![A-Za-z0-9])_|_(?![A-Za-z0-9])")

_ABBREV = ("Dr", "Mr", "Mrs", "Ms", "Prof", "Sr", "Jr", "St", "vs", "etc",
           "approx", "Fig", "No", "Inc", "Ltd", "Co", "cf", "al", "Sept",
           "Jan", "Feb", "Mar", "Apr", "Jun", "Jul", "Aug", "Oct", "Nov", "Dec")

# ----------------------------------------------------------------- stage 1a

_FENCE_RE = re.compile(r"```.*?```", re.S)
_FENCE_TAIL_RE = re.compile(r"```.*", re.S)
_TICK_RE = re.compile(r"`[^`]*`")
# Inline code up to this long is KEPT (minus the backticks) and cleaned by the
# later rules; dropping it left holes like "an AppArmor count of." (the `0`
# went missing) and "Claude uses and," (two command names gone).
TICK_KEEP_MAX = 48
_TICK_INNER_SKIP_RE = re.compile(r"[\n`]")
_WIKILINK_ALIAS_RE = re.compile(r"\[\[([^\[\]|]*)\|([^\[\]|]*)\]\]")
_WIKILINK_RE = re.compile(r"\[\[([^\[\]|]*)\]\]")
_URL_RE = re.compile(r"https?://[^\s。！？；：、，」』]+")
# Inline markdown links/images. The chat host writes EVERY file reference as
# [name:line](/abs/path/name:line), so without this the name was read twice
# (once from the text, once from the target's basename). The target may hold
# one level of balanced parens or be wrapped in <>, plus an optional "title".
# A target that is plainly a file path (/..., ~/..., C:\..., \\host\...) may also
# hold spaces ("Desktop/New folder (2)/x.md"): chat hosts write those unescaped.
# Inside such a target a run of blanks must be followed by more target, so each
# run can be claimed in one way only: an unclosed "[x](/   ...   " then fails in
# linear time (it was quadratic: 64,000 blanks took 3.8 s). Group 2 is the target.
_LINK_TARGET = (r"\(\s*(<[^<>\n]*>"
                r"|(?:/|~/|[A-Za-z]:[\\/]|\\\\)(?:[^()\s]|\([^()\n]*\)|[ \t]+(?=[^()\s]|\())*"
                r"|(?:[^()\s]|\([^()\s]*\))*)(?:\s+\"[^\"\n]*\")?\s*\)")
_IMAGE_RE = re.compile(r"!\[([^\[\]\n]*)\]" + _LINK_TARGET)
_LINK_RE = re.compile(r"\[([^\[\]\n]*)\]" + _LINK_TARGET)
# ":42" / ":42:7" at the end of a link label or of a file target
_LOC_RE = re.compile(r":\d+(?::\d+)?$")

# ----------------------------------------------------------------- stage 1b

# >=3 repeats of the SAME char and nothing else on the line, so a markdown
# table separator (`|---|---|`, which contains `|`) can never match.
_DIVIDER_RE = re.compile(r"^[ \t]*([-*_=])(?:[ \t]*\1){2,}[ \t]*$", re.M)
_BULLET_RE = re.compile(r"^(\s*)(?:[-*•·‣]|\d+[.)])\s+(.*\S)\s*$")
# GFM task-list box at the start of a list item: "[x]" was read as "x"
_TASK_BOX_RE = re.compile(r"^\[[ xX]\]\s+")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.*\S)\s*$")
_EMPH_TAIL_RE = re.compile(r"[*_]+$")
_EMPH_HEAD_RE = re.compile(r"^[*_]+")
_LINE_END_PUNCT_RE = re.compile(r"""[.!?:;,…。！？；：、，][」』”’）】]*$""")

# ------------------------------------------------------------------ stage 2

# absolute (or ~-rooted) path with >=2 segments -> spoken as its basename
_PATH_RE = re.compile(r"(?<![\w.~])~?/(?:[\w.+@-]+/)+[\w.+@-]*[\w+@-]")
# Windows drive-letter or UNC path with >=2 segments -> its last segment, like
# _PATH_RE. Ends on a word char so a sentence's closing '.' stays outside.
_WINPATH_RE = re.compile(
    r"(?<![A-Za-z0-9.\\])(?:[A-Za-z]:[\\/]|\\\\)"
    # a folder name may be two words and may end in " (2)": "Program Files", "New folder (2)".
    # Not more: a longer run would swallow prose that stands between two paths.
    r"(?:[\w.+@$-]+(?: [\w.+@$-]+)?(?: \(\d+\))?[\\/])+"
    r"[\w.+@$-]*[\w+@$-][\\/]?")
_HOME_RE = re.compile(r"(?<![\w.])~/")
# >=12-char hex run with at least one letter -> "hash <first-6>"
_HEX_RE = re.compile(r"\b(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{12,}\b")
# full 8-4-4-4-12 UUID -> "hash <first-6>"; taken BEFORE _HEX_RE, which would
# otherwise hash only the 12-char tail and leave four groups to be read out
# (letters and digits bound it, not \b: "_<uuid>_" in italics must match on the first pass,
# or a second pass would, and the result would not be a fixed point)
_UUID_RE = re.compile(r"(?<![0-9A-Za-z])[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}(?![0-9A-Za-z])")

_SHA_RE = re.compile(
    r"\b(?=[0-9a-f]{7,11}\b)(?=[0-9a-f]*[a-f])(?=[0-9a-f]*[0-9])[0-9a-f]{7,11}\b")
_SHA_CTX_RE = re.compile(
    r"(?i)(?:\b(?:commit|commits|committed|sha|sha1|hash|rev|revision|head|tag|"
    r"tagged|pushed|merged|master|branch|at|in)\b[^\n]{0,12}|[=:@]\s*)$")

_ISO_RE = re.compile(r"\b(20\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])\b")

_PAREN_PLURAL_RE = re.compile(r"\((?:s|es)\)")
_PAREN_RE = re.compile(r"[()]")
_QUOTED_PAREN_RE = re.compile(r"(?<=[\"'])\(|\)(?=[\"'])")   # "(paid link)" -> "paid link"
_PLUS_RE = re.compile(r"(?<=\w)\+(?=\w)")                     # Ctrl+C -> control plus C
_MMDD_RE = re.compile(r"(?<![\w./-])(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])(?![\w./%-])")
_DATE_CUE_RE = re.compile(
    r"(?i)(?:\b(?:on|by|since|until|through|thru|shipped|sent|due|dated|updated|"
    r"upd|launched|scheduled|eta|deadline|effective|revisit|review-by|as of|"
    r"from|after|before|the|my|our|his|her)\b"
    r"[^\n]{0,12}|~)$")

_DASH_RANGE_RE = re.compile(r"(?<=\d)\s*[–—]\s*(?=\d)")
_TIMES_RE = re.compile(r"\b(\d+(?:\.\d+)?)x\b")
_ARROW_TO_RE = re.compile(r"-{1,2}>|→|=>|⇒")
_ARROW_FROM_RE = re.compile(r"<-{1,2}|←")
_SEP_BULLET_RE = re.compile(r"[•·‣]")
_ENDASH_LOOSE_RE = re.compile(r"(?<![0-9])–|–(?![0-9])")
_CODENAME_RE = re.compile(r"\b([A-Z]{3,})(['’]s)?\b")
_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9]*")
_CAMEL_SPLIT_RE = re.compile(r"(?<=[a-z])(?=[A-Z])")
_load_glossary_files()
_GLOSSARY_ORDER = sorted(GLOSSARY, key=len, reverse=True)
_GLOSSARY_RE = {k: re.compile(r"\b%s\b" % re.escape(k)) for k in GLOSSARY}
_EMOJI_RE = re.compile(
    "["
    "\U0001F000-\U0001FAFF"  # emoticons, pictographs, transport, symbols-ext
    "\u2600-\u27BF"          # misc symbols + dingbats
    "\u2B00-\u2BFF"          # misc symbols and arrows
    "\uFE0E\uFE0F"           # variation selectors
    "\u200D"                  # zero-width joiner between emoji parts
    "\u20E3"                  # combining enclosing keycap
    "]+"
)
# Leftover markdown chars. `_` is owned by 2.15b; `~` stays excluded (it marks
# home-paths handled by 2.1/2.2).
_RESIDUE_RE = re.compile(r"[#*>|\[\]{}()=<]")
_HASH_DEDUPE_RE = re.compile(r"(?i)\bhash\s+hash\b")

# ------------------------------------------------------------------ stage 3

_WS_RE = re.compile(r"\s+")
_SPACE_BEFORE_PUNCT_RE = re.compile(r"\s+([,.;:!?])")
_DOUBLE_SEP_RE = re.compile(r"([,;:])\s*(?=[,;:])")
_COMMA_BEFORE_STOP_RE = re.compile(r",\s*(?=[.!?;:])")
_STOP_BEFORE_COMMA_RE = re.compile(r"(?<=[.!?;:])\s*,")
_LEAD_COMMA_RE = re.compile(r"(^|(?<=[.!?:;]) ),\s*")
_COLON_STOP_RE = re.compile(r":\.(?!\.)")
_DOUBLE_STOP_RE = re.compile(r"(?<![.!?])([.!?])\1(?![.!?])")

# --------------------------------------------------------------- sentences()

_SPLIT_CANDIDATE_RE = re.compile(r'(?P<cjk>[。！？]+[」』”’）】]*)\s*|(?<=[.!?…])["\')\]]*\s+')
_ABBREV_TAIL_RE = re.compile(
    r"(?:\b(?:%s)|\b[A-Za-z]|\b(?:e\.g|i\.e|a\.m|p\.m|U\.S|U\.K))\.$"
    % "|".join(_ABBREV))
_NUM_TAIL_RE = re.compile(r"\d\.$")

_TERMINAL = ".!?…:。！？："

# A clause boundary inside an over-long sentence: the space after ", ", "; ",
# ": " or a spaced dash. Cutting there keeps a list item whole instead of
# ending a piece on "... the stale rule, the".
_CLAUSE_END_RE = re.compile(r"(?:[,;:]| [-–—])(?= )|[、，；：]")


# ============================================================ stage functions

_THINK_RE = re.compile(r"<(think|thinking|reasoning)>.*?</\1>", re.S | re.I)
_THINK_TAIL_RE = re.compile(r"\A.*?^[ \t]*</(?:think|thinking|reasoning)>[ \t]*$", re.S | re.I | re.M)
_THINK_OPEN_RE = re.compile(r"\A\s*<(?:think|thinking|reasoning)>.*\Z", re.S | re.I)


def _strip_reasoning(text):
    """Local reasoning models (Qwen, DeepSeek) put their thinking in <think> tags, sometimes with
    the opening tag missing; Bella reads only the answer. A reply that is all thinking is dropped."""
    text = _THINK_RE.sub(" ", text)
    text = _THINK_TAIL_RE.sub(" ", text)     # "...reasoning</think> answer": the opener was cut off
    return _THINK_OPEN_RE.sub(" ", text)     # "<think> ...never closed": nothing to say yet


def _stage0(text):
    """Normalize line endings and drop model reasoning. No Unicode NFKC: it would rewrite
    emoji/quote forms the later rules and the SAPI escaper depend on."""
    return _strip_reasoning(text.replace("\r\n", "\n").replace("\r", "\n"))


def _tick_keep(m):
    inner = m.group(0)[1:-1].strip()
    if not inner or len(inner) > TICK_KEEP_MAX or _TICK_INNER_SKIP_RE.search(inner):
        return " "
    return " " + inner + " "


def _link_text(m):
    """The label of a link. "speak.py:42" pointing at .../speak.py:42 reads as
    "speak.py": the line number is for the click, not the ear. Whether the
    suffix is a line number is decided by the TARGET, never by the label alone:
    a web address keeps its port ("example.com:3000"), a time stays a time."""
    raw = m.group(1)
    label = raw.strip()
    loc = _LOC_RE.search(label)
    if not loc:
        return raw
    target = (m.group(2) or "").strip()
    if target.startswith("<") and target.endswith(">"):
        target = target[1:-1].strip()
    if "://" in target:
        return raw
    stem = label[:loc.start()]
    t_loc = _LOC_RE.search(target)
    t_stem = target[:t_loc.start()] if t_loc else target
    base = re.split(r"[\\/]", t_stem.rstrip("\\/"))[-1]
    if stem and ((t_loc and t_loc.group(0) == loc.group(0)) or stem in (base, t_stem)):
        # outer blanks stay: "a[ b ](c)d" must not glue its neighbours together
        return raw[:len(raw) - len(raw.lstrip())] + stem + raw[len(raw.rstrip()):]
    return raw


def _links(text):
    """[text](target) reads as its text once; ![alt](src) as its alt (or
    nothing). Runs before the URL rule so a target never reaches it; a URL or
    path in the TEXT still goes through the URL / path rules."""
    text = _IMAGE_RE.sub(lambda m: m.group(1), text)
    return _LINK_RE.sub(_link_text, text)


def detection_text(text):
    """Use visible prose for language detection, ignoring markup targets and reasoning."""
    return _stage1a(_stage0(text), markers=False)


def _stage1a(text, lang="en", markers=True):
    """Inline structure — runs in BOTH entry points and in transport_safe."""
    code, link = MARKERS[lang][:2] if markers else ("", "")
    text = _FENCE_RE.sub(" " + code + " ", text)
    text = _FENCE_TAIL_RE.sub(" " + code + " ", text)
    text = _TICK_RE.sub(_tick_keep if markers else " ", text)
    text = _WIKILINK_ALIAS_RE.sub(r"\2", text)
    text = _WIKILINK_RE.sub(r"\1", text)
    text = _links(text)
    text = _URL_RE.sub(" " + link + " ", text)
    return text


def _is_table_sep(line):
    return ("|" in line and "---" in line
            and re.fullmatch(r"[\s|:\-]+", line) is not None)


def _tables_to_speech(text, lang="en"):
    """Markdown tables -> 'a table of N rows: <first-column values>'."""
    lines = text.split("\n")
    out, i = [], 0
    while i < len(lines):
        if "|" not in lines[i]:
            out.append(lines[i])
            i += 1
            continue
        j = i
        while j < len(lines) and "|" in lines[j]:
            j += 1
        group = lines[i:j]
        i = j
        if not any(_is_table_sep(ln) for ln in group):
            out.extend(group)  # pipes but no separator: not a table
            continue
        sep_at = next(k for k, ln in enumerate(group) if _is_table_sep(ln))
        data = [ln for k, ln in enumerate(group)
                if not _is_table_sep(ln) and k != sep_at - 1]  # drop header row
        firsts = []
        for row in data:
            cells = [c.strip() for c in row.strip().strip("|").split("|")]
            if cells and cells[0]:
                firsts.append(cells[0])
        spoken = MARKERS[lang][2] % len(data)
        if firsts:
            spoken += ": " + ", ".join(firsts)
        out.append(spoken + ("。" if lang in ("ja", "zh") else "."))
    return "\n".join(out)


def _end_sentence(item, lang="en"):
    """Give a list item / heading / paragraph terminal punctuation, looking past
    a closing **bold** marker so "**fix.**" does not become "fix.." and
    "(running):**" does not become "running:."."""
    core = _EMPH_TAIL_RE.sub("", item.rstrip())
    if not core:
        return item
    if _LINE_END_PUNCT_RE.search(core):
        return core
    return core + ("。" if lang in ("ja", "zh") else ".")


def _is_block_start(line):
    s = line.strip()
    return (not s or _BULLET_RE.match(line) is not None or _HEADING_RE.match(line) is not None
            or "|" in s)


def _bullets_to_sentences(text, lang="en"):
    """Line-leading bullets and headings become their own sentences, and a
    paragraph's last line gets a period, so items, headings and paragraphs
    don't run together once whitespace collapses ("...small margin The test
    bought...")."""
    lines = text.split("\n")
    out = []
    for i, ln in enumerate(lines):
        mh = _HEADING_RE.match(ln)
        if mh:
            out.append(_end_sentence(mh.group(1), lang))
            continue
        mm = _BULLET_RE.match(ln)
        if mm:
            out.append(mm.group(1) + _end_sentence(_TASK_BOX_RE.sub("", mm.group(2)), lang))
            continue
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if ln.strip() and _is_block_start(nxt):
            # paragraph end (blank line, list, heading or table follows)
            lead = ln[:len(ln) - len(ln.lstrip())]
            out.append(lead + _end_sentence(ln.strip(), lang))
            continue
        out.append(ln)
    return "\n".join(out)


def _stage1b(text, lang="en"):
    """Block structure — needs real newlines; speakable() ONLY."""
    text = _DIVIDER_RE.sub("", text)
    text = _tables_to_speech(text, lang)
    text = _bullets_to_sentences(text, lang)
    return text


# --- stage 2, one function per numbered rule (order is load-bearing) -------

def _r21_path(text):
    # rstrip: a directory written with its trailing separator ("...\\voice\\") is still "voice"
    text = _WINPATH_RE.sub(lambda m: re.split(r"[\\/]", m.group(0).rstrip("\\/"))[-1], text)
    return _PATH_RE.sub(lambda m: m.group(0).rsplit("/", 1)[-1], text)


def _r22_home(text):
    return _HOME_RE.sub("home ", text)


def _r22b_approx(text):
    return _APPROX_RE.sub("about ", text)


def _r23_hex(text):
    text = _UUID_RE.sub(lambda m: "hash " + m.group(0)[:6], text)
    return _HEX_RE.sub(lambda m: "hash " + m.group(0)[:6], text)


def _r24_short_sha(text):
    out, last = [], 0
    for m in _SHA_RE.finditer(text):
        ctx = text[max(0, m.start() - 24):m.start()]
        if not _SHA_CTX_RE.search(ctx):
            continue
        out.append(text[last:m.start()])
        out.append("hash " + m.group(0)[:4])
        last = m.end()
    out.append(text[last:])
    return _HASH_DEDUPE_RE.sub("hash", "".join(out))


def _r25_iso_date(text):
    def rep(m):
        return "%s %d, %s" % (_MONTHS[int(m.group(2)) - 1], int(m.group(3)),
                              m.group(1))
    return _ISO_RE.sub(rep, text)


def _r26_mmdd_date(text):
    out, last = [], 0
    for m in _MMDD_RE.finditer(text):
        ctx = text[max(0, m.start() - 20):m.start()]
        if not _DATE_CUE_RE.search(ctx):
            continue
        out.append(text[last:m.start()])
        out.append("%s %d" % (_MONTHS[int(m.group(1)) - 1], int(m.group(2))))
        last = m.end()
    out.append(text[last:])
    return "".join(out)


def _r27_dash_range(text):
    return _DASH_RANGE_RE.sub(" to ", text)


def _money_words(m):
    suffix = {"k": " thousand", "m": " million", "b": " billion"}.get(
        (m.group(2) or "").lower(), "")
    return m.group(1) + suffix + " dollars"


def _r28_money(text):
    return _MONEY_RE.sub(_money_words, text)


def _r29_times(text):
    return _TIMES_RE.sub(r"\1 times", text)


def _r210_arrows(text):
    text = _ARROW_TO_RE.sub(" to ", text)
    text = _ARROW_FROM_RE.sub(" from ", text)
    return text


def _r211_separators(text):
    text = _SEP_BULLET_RE.sub(", ", text)
    text = text.replace("—", ", ")
    text = _ENDASH_LOOSE_RE.sub(", ", text)
    return text


def _r212_codenames(text):
    def rep(m):
        spoken = CODENAMES.get(m.group(1))
        if spoken is None:
            return m.group(0)
        return spoken + (m.group(2) or "")
    return _CODENAME_RE.sub(rep, text)


def _r212b_caps_words(text):
    def rep(m):
        w = m.group(1)
        if w in _CAPS_KEEP or w in GLOSSARY or not (_VOWELS & set(w[1:-1])):
            return m.group(0)
        return w.capitalize() + (m.group(2) or "")
    return _CAPS_WORD_RE.sub(rep, text)


def _r213_camel(text):
    def rep(m):
        tok = m.group(0)
        if tok in _CAMEL_KEEP:
            return tok
        return _CAMEL_SPLIT_RE.sub(" ", tok)
    return _TOKEN_RE.sub(rep, text)


def _r214_glossary(text):
    for k in _GLOSSARY_ORDER:
        v = GLOSSARY[k]
        text = _GLOSSARY_RE[k].sub(lambda m, v=v: v, text)
    return text


_HET_GUARD = "xqzq"   # letters, so the guarded word has no \b for later rules to match


def _r214b_heteronyms(text):
    """Respell context-dependent words (see HETERONYMS). A rule whose respelling
    is None still CLAIMS its word so a later, broader rule cannot rewrite it."""
    for rx, key in _HET_RULES:
        spoken = HETERONYMS.get(key)

        def rep(m, spoken=spoken):
            word = m.group(2)
            if spoken is None:
                return m.group(1) + _HET_GUARD + word + _HET_GUARD
            out = spoken + word[len(word.rstrip("sS")):]          # keep a plural s
            if word[0].isupper():
                out = out[0].upper() + out[1:]
            return m.group(1) + out
        text = rx.sub(rep, text)
    return text.replace(_HET_GUARD, "")


def _r215_emoji(text):
    return _EMOJI_RE.sub(" ", text)


def _r215b_underscores(text):
    text = _SNAKE_RE.sub(
        lambda m: (m.group(0) if any(c.islower() for c in m.group(0))
                   else m.group(0).replace("_", " ")), text)
    return _EDGE_US_RE.sub(" ", text)


def _r216_residue(text):
    text = _PAREN_PLURAL_RE.sub(lambda m: m.group(0)[1:-1], text)
    text = _QUOTED_PAREN_RE.sub("", text)
    text = _PAREN_RE.sub(", ", text)       # a parenthesis is a spoken pause
    text = _PLUS_RE.sub(" plus ", text)
    return _RESIDUE_RE.sub(" ", text)


def _local_identifiers(text, lang):
    def short_hash(match):
        return MARKERS[lang][3] + " " + match[0][:6]
    text = _UUID_RE.sub(short_hash, text)
    return _LOCAL_HEX_RE.sub(short_hash, text)


_LOCAL_HEX_RE = re.compile(_HEX_RE.pattern, re.ASCII)


def _stage2(text, lang="en"):
    if lang != "en":
        text = localized_numbers(text, lang)
        text = _local_identifiers(_r21_path(text), lang)
        return _RESIDUE_RE.sub(" ", _r215b_underscores(_r215_emoji(text)))

    text = _r21_path(text)
    text = _r22_home(text)
    text = _r22b_approx(text)
    text = _r23_hex(text)
    text = _r24_short_sha(text)
    text = _r25_iso_date(text)
    text = _r26_mmdd_date(text)
    text = _r27_dash_range(text)
    text = _r28_money(text)
    text = _r29_times(text)
    text = _r210_arrows(text)
    text = _r211_separators(text)
    text = _r212_codenames(text)
    text = _r213_camel(text)
    text = _r214_glossary(text)
    text = _r214b_heteronyms(text)
    text = _r215_emoji(text)
    text = _r215b_underscores(text)
    text = _r212b_caps_words(text)   # after the underscore split so both passes agree
    text = _r216_residue(text)
    return text


def _stage3(text):
    text = _WS_RE.sub(" ", text).strip()
    text = _SPACE_BEFORE_PUNCT_RE.sub(r"\1", text)
    text = _COMMA_BEFORE_STOP_RE.sub("", text)
    text = _STOP_BEFORE_COMMA_RE.sub("", text)
    text = _DOUBLE_SEP_RE.sub("", text)
    text = _LEAD_COMMA_RE.sub(r"\1", text)
    text = _COLON_STOP_RE.sub(":", text)
    text = _DOUBLE_STOP_RE.sub(r"\1", text)
    return text


# ================================================================ public API

def speakable(text, budget=None, lang="en"):
    """Full pipeline for multi-line markdown/terminal prose (the speak-summary
    lane). budget=None means no truncation. Empty/whitespace-only input
    returns ''. Idempotent."""
    if not text:
        return ""
    lang = normalize_language(lang)
    t = _stage0(text)
    t = _stage1a(t, lang)
    t = _stage1b(t, lang)
    t = _stage2(t, lang)
    t = _stage3(t)
    return truncate_speakable(t, budget, lang)


def phrase(text, budget=None, lang="en"):
    """Single-line pipeline for already-composed one-liners (voicefleet judge
    lines, arbiter digests). Identical to speakable() MINUS the *block* stage
    (1b), because a 20-word status line has no block structure and the bullet
    rule would mis-fire on a leading hyphen. It DOES run stage 1a. Idempotent.
    Never appends terminal punctuation unless it truncated."""
    if not text:
        return ""
    lang = normalize_language(lang)
    t = _stage0(text)
    t = _stage1a(t, lang)
    t = _stage2(t, lang)
    t = _stage3(t)
    return truncate_speakable(t, budget, lang)


def sentences(text):
    """Abbreviation-safe sentence split. No truncation, no rewriting."""
    text = _WS_RE.sub(" ", text or "").strip()
    if not text:
        return []
    out, start = [], 0
    for m in _SPLIT_CANDIDATE_RE.finditer(text):
        head = text[start:m.end()] if m.group("cjk") else text[start:m.start()]
        if _ABBREV_TAIL_RE.search(head):
            continue
        if (_NUM_TAIL_RE.search(head) and m.end() < len(text)
                and (text[m.end()].islower() or text[m.end()].isdigit())):
            continue
        h = head.strip()
        if h:
            out.append(h)
        start = m.end()
    tail = text[start:].strip()
    if tail:
        out.append(tail)
    return out


_OPENING_FILLERS = frozenset({
    "ok", "okay", "sure", "got it", "understood",
    "alright", "all right", "right", "hmm",
    "let's see", "let me see", "one moment", "hold on", "thinking",
})
_PERCENT_ID_RE = re.compile(r"\b[A-Za-z0-9_.-]*%[0-9A-Fa-f]{2}[A-Za-z0-9_.%-]*%[0-9A-Fa-f]{2}[A-Za-z0-9_.%-]*")
_MCP_ID_RE = re.compile(r"\b(?:mcp|command|t3)(?:[:_][A-Za-z0-9_.-]+){2,}\b", re.I)
_LINE_RANGE_RE = re.compile(r"(?<=[A-Za-z0-9_]):\d+(?:[-:]\d+)*\b")
_LINE_WORD_RANGE_RE = re.compile(r"\blines?\s+\d+(?:\s*(?:-|to|through|–|—)\s*\d+)?\b", re.I)


def opening_phrase(text, budget=110, lang="en"):
    """Single-sentence opening confirmation cleanup: strips percent-encoded MCP/T3 IDs,
    bare UUIDs/hashes, and :line ranges before speakability.phrase() + terminal punctuation."""
    if not isinstance(text, str) or not text.strip():
        return ""
    lang = normalize_language(lang)
    cleaned = _PERCENT_ID_RE.sub(" ", text)
    cleaned = _MCP_ID_RE.sub(" ", cleaned)
    cleaned = _UUID_RE.sub(" ", cleaned)
    cleaned = _HEX_RE.sub(" ", cleaned)
    cleaned = _LINE_RANGE_RE.sub("", cleaned)
    cleaned = _LINE_WORD_RANGE_RE.sub("", cleaned)
    limit = language_budget(budget, lang) if budget else None
    out = phrase(cleaned, budget=limit, lang=lang)
    out = repair_terminal_punctuation(out, lang=lang)
    if limit and len(out) > limit:
        out = repair_terminal_punctuation(phrase(cleaned, budget=max(2, budget - 1), lang=lang), lang=lang)
    return out


_OPENING_RECAP_LEAD = re.compile(
    r"^(?:(?:okay|got it|sure|understood)[,.: ]+)?(?:you(?:'d like| want| asked| are asking)|"
    r"you['’]re (?:asking|looking for)|(?:the )?(?:user|owner) (?:wants?|asked|needs?|is asking))\b", re.I,
)
_OPENING_ACK_LEAD = re.compile(
    r"^(?:(?:got it|on it|sure|okay|alright|let me|i['’]ll|i will|i['’]m|we['’]ll|please|can you|could you)"
    r"\b[,! ]*)+", re.I,
)

_OPENING_GENERIC = re.compile(
    r"^(?:take a look|(?:look|check|work|look into|investigate)(?: at| on| into)? (?:it|this|that))"
    r"(?: (?:now|for you))?[.!]?$", re.I,
)
_OPENING_VAGUE_TOPIC = re.compile(
    r"^(?:look into|investigate|check|work on|take a look at) (?:the |this |that )?"
    r"(?:[a-z]+ ){0,4}(?:issue|problem|request|change)[.!]?$", re.I,
)


def opening_is_recap(line, prompt=""):
    """Detect an explicit recap or a request repeated with an acknowledgment prefix."""
    if _OPENING_RECAP_LEAD.match(line.strip()):
        return True
    lowered = line.casefold().strip()
    candidate = _OPENING_ACK_LEAD.sub("", lowered)
    if _OPENING_GENERIC.fullmatch(candidate):
        return True
    if not prompt:
        return False
    led = candidate != lowered  # "I'll", "let me", "sure" ... before the restated request
    candidate = re.sub(r"\s+(?:for you|right now)[.!]*$", "", candidate)
    # Match whole content words in order. An extra diagnostic detail or a changed
    # condition should keep genuine commentary eligible to be heard.
    def words(value):
        return [
            w for w in re.findall(r"\w+", value.casefold())
            if w not in {"a", "an", "the", "my", "your", "our", "please"}
        ]

    action = words(candidate)
    source = words(prompt)
    # Shared words alone are not a recap: "The tests pass." answers "Check whether the tests pass."
    # Only a restatement shape counts: an acknowledgment lead, the prompt's own verb, or its -ing form.
    restates = led or bool(action and source and action[0] == source[0])
    if action and action[0].endswith("ing"):
        stem = action[0][:-3]
        if stem in source or stem + "e" in source:
            action[0] = stem if stem in source else stem + "e"
            restates = True
    width = len(action)
    return bool(restates and width
                and any(source[i:i + width] == action for i in range(len(source) - width + 1)))


def opening_sentence(text, *, complete=True, clean_markup=False, prompt_text=""):
    """Choose a short sentence from author-visible opening prose, before speech cleanup."""
    if not isinstance(text, str):
        return None
    # Only the opening paragraph belongs in the greeting. A fenced example,
    # quoted user message or tool listing isn't an introduction from the agent.
    prefix = text[:512].lstrip()
    if not prefix or prefix.startswith(("#", ">", "-", "* ", "~~~", "`", "<")):
        return None
    if re.search(r"</?(?:think|thinking|reasoning)\b", prefix, re.I):
        return None
    paragraph = re.split(r"\n\s*\n", prefix, maxsplit=1)[0]
    if "```" in paragraph or "~~~" in paragraph:
        return None
    plain = re.sub(r"\*\*([^*\n]+)\*\*", r"\1", paragraph)
    if clean_markup:
        plain = _links(plain)
        plain = _TICK_RE.sub(_tick_keep, plain)
        plain = _WS_RE.sub(" ", plain).strip()
        if paragraph and paragraph[-1].isspace():
            plain += " "
    parts = sentences(plain)
    general = None
    for index, line in enumerate(parts):
        if line.rstrip(".!…").casefold() in _OPENING_FILLERS:
            continue
        # A streaming suffix such as "I'll compare version 3." can still grow
        # into "3.12". Prefer a known boundary over speaking a partial thought.
        if index == len(parts) - 1 and len(paragraph) == len(prefix):
            if not complete or len(text) > 512:
                ending = line.rstrip("\"'”’)]")
                if (not ending.endswith((".", "!", "?", "。", "！", "？"))
                        or (ending.endswith(".") and not paragraph[-1].isspace())
                        or _ABBREV_TAIL_RE.search(ending) or _NUM_TAIL_RE.search(ending)):
                    return None
        if (len(line) > 180 or not line.isprintable() or not any(c.isalnum() for c in line)
                or re.search(r"[<>`\[\]*]|(?:[a-z][a-z0-9+.\-]*://|\bwww\.)", line, re.I)):
            return None
        if opening_is_recap(line, prompt_text):
            continue
        if _OPENING_VAGUE_TOPIC.fullmatch(_OPENING_ACK_LEAD.sub("", line)):
            general = general or line
            continue
        return line
    return general if complete else None


def _long_cut(s, max_len):
    """Index of the space to cut an over-long sentence at, so s[:cut] fits in
    max_len. Prefer the last clause boundary in the second half of the window
    (a cut in the first half would leave a stub piece); else the last space.
    Never end on a dangling function word: step back a word at a time instead."""
    cut = -1
    for m in _CLAUSE_END_RE.finditer(s, 0, max_len):
        if m.end() >= max_len // 2:
            cut = m.end()
    if cut <= 0:
        cut = s.rfind(" ", 0, max_len)
    while cut > 0:
        words = s[:cut].split()
        if not (words and words[-1].rstrip(",;:").lower() in _DANGLING):   # "and," dangles too
            break
        back = s.rfind(" ", 0, cut - len(words[-1]))
        if back <= 0:
            break
        cut = back
    return cut


def group_sentences(sentences, target=160, max_len=300, lang="en"):
    """Regroup sentence strings into synthesis pieces: consecutive short
    sentences are joined up to `target` chars so the engine hears whole
    thoughts (one-line list items synthesized alone come out clipped and
    flat); nothing exceeds `max_len` -- an over-long sentence is cut by
    _long_cut()."""
    lang = normalize_language(lang)
    max_len = max(1, language_budget(max_len, lang))
    target = min(language_budget(target, lang), max_len)
    out, cur = [], ""
    for s in sentences:
        s = s.strip()
        if not s:
            continue
        while len(s) > max_len:
            cut = _long_cut(s, max_len)
            if cut <= 0:
                if lang not in ("zh", "ja") and not re.search(r"[\u3040-\u30ff\u3400-\u9fff]", s[:max_len]):
                    break
                cut = max_len
            if cur:
                out.append(cur)
                cur = ""
            out.append(s[:cut])
            s = s[cut:].strip()
        if cur and len(cur) + 1 + len(s) <= target:
            cur = cur + " " + s
        else:
            if cur:
                out.append(cur)
            cur = s
    if cur:
        out.append(cur)
    return out


def repair_terminal_punctuation(text, lang="en"):
    """Make text end in speakable terminal punctuation. Never doubles
    punctuation. Idempotent."""
    if not text or not text.strip():
        return text
    out = text.rstrip()
    while out and out[-1] in _TRAILING_JUNK:
        out = out[:-1].rstrip()
    if not out:
        return out
    if out[-1] in _TERMINAL or re.search(r"[。！？][」』”’）】]+$", out):
        return out
    return out + ("。" if lang in ("zh", "ja") else ".")


def truncate_speakable(text, budget, lang="en"):
    """Budget-respecting truncation that never cuts inside a word and never
    leaves a fragment without terminal punctuation. Rules IN THIS ORDER."""
    if budget is None:                     # 1
        return text
    budget = language_budget(budget, lang)
    if len(text) <= budget:                # 2
        return text
    if budget < 2:                         # 3
        return ""
    picked, ln = [], 0                     # 4
    for s in sentences(text):
        add = len(s) if not picked else len(s) + 1
        if ln + add > budget:
            break
        picked.append(s)
        ln += add
    if picked:
        return " ".join(picked)
    cut = text.rfind(" ", 0, budget - 1)   # 5
    if lang in ("zh", "ja"):
        cut = _long_cut(text, budget - 1)
    head = text[:budget - 1] if cut == -1 else text[:cut]
    head = head.strip()                    # 6
    words = head.split()
    if words and words[-1].lower() in _DANGLING:
        head = " ".join(words[:-1])
    return repair_terminal_punctuation(head, lang)


def transport_safe(text, lang="en"):
    """Conservative subset for the TRANSPORT choke point (kokoro_say.py).

    stage 0 -> stage 1a -> 2.1 -> 2.2 -> 2.3 -> 2.15 -> stage 3.

    Never truncates (no budget parameter — deliberately). Never raises.
    Idempotent. MUST be a fixed point on any speakable()/phrase() output
    (hard invariant 9, pinned by G52).

    Every producer-quality rule (short-SHA, dates, dash ranges, money,
    multipliers, arrows, separators, codenames, CamelCase, glossary,
    underscores, markdown residue) and ALL of stage 1b are deliberately
    EXCLUDED: a producer that stopped normalizing must stay audibly wrong,
    and ~/.hearwire/hearwire-spoken.log must not lie about what was spoken.
    """
    try:
        if not text:
            return text if isinstance(text, str) else ""
        t = _stage0(text)
        lang = normalize_language(lang)
        t = _stage1a(t, lang)
        t = _r21_path(t)
        if lang == "en":
            t = _r23_hex(_r22_home(t))
        else:
            t = _local_identifiers(t, lang)
        t = _r215_emoji(t)
        return _stage3(t)
    except Exception:
        return text
