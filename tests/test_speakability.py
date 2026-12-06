"""Golden corpus for speakability.py.

Plain pytest functions, stdlib + pytest only. The module under test is loaded by
absolute path, so the suite works from any cwd. Set SPEAKABILITY_PATH to run it
against a modified copy.

Table-driven corpus rows (G01-G37, G55-G64) + named tests (G38-G54, G65+).  The "corpus" referred to by the G43 / G52 / G53 property
tests is exactly the module-level CORPUS list below.
"""
import importlib.util
import os
import re

import pytest

SPK_PATH = os.environ.get("SPEAKABILITY_PATH") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "core", "speakability.py")

_LOADED = []


@pytest.mark.parametrize(("text", "complete", "expected"), [
    ("Okay. I’ll trace one photo from your phone. Then I’ll check the relay.", True,
     "I’ll trace one photo from your phone."),
    ("I’ll check **both microphones**. I’m start", False, "I’ll check both microphones."),
    ("I’ll compare Python 3.", False, None),
    ("I’ll compare Python 3.12 with the previous build. ", False,
     "I’ll compare Python 3.12 with the previous build."),
    ("I’ll look at settings.", False, None),
    ("I'll start with the USB port", False, None),
    ("I'll start with the USB port", True, "I'll start with the USB port"),
    ("Got it.", True, None),
    ("> This is the user's question.", True, None),
    ("<think>internal text</think> I can start.", True, None),
    ("Try `git help`.", True, None),
    ("Read https://example.com/report first.", True, None),
    ("A word " * 60, True, None),
    ("我先检查耳机。然后检查电脑。", False, "我先检查耳机。"),
])
def test_public_opening_sentence(text, complete, expected):
    assert spk().opening_sentence(text, complete=complete) == expected


def spk():
    """Load the module under test lazily, so a MISSING module fails every
    test individually (54 identical failures) instead of erroring collection."""
    if not _LOADED:
        spec = importlib.util.spec_from_file_location(
            "speakability_under_test", SPK_PATH)
        if spec is None or spec.loader is None:
            raise ModuleNotFoundError(SPK_PATH)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        # the corpus owns its codename table so results do not depend on glossary files
        m.CODENAMES.clear()
        m.CODENAMES.update({"NIMBUS": "Nimbus", "ORBITAL": "Orbital", "FALCON": "Falcon"})
        _LOADED.append(m)
    return _LOADED[0]


# Same class the module uses; the test owns its own copy on purpose so a
# mutation that guts the module's emoji rule cannot also guts the assertion.
_EMOJI_RE = re.compile(
    "["
    "\U0001F000-\U0001FAFF"  # emoticons, pictographs, transport, symbols-ext
    "\u2600-\u27BF"          # misc symbols + dingbats
    "\u2B00-\u2BFF"          # misc symbols and arrows
    "\uFE0E\uFE0F"           # variation selectors
    "\u200D"                  # zero-width joiner
    "\u20E3"                  # combining enclosing keycap
    "]+"
)

# --------------------------------------------------------------- the corpus
# Each row: (id, [(input, [(kind, arg), ...]), ...])
# kinds: "in" / "notin" / "eq" / "no_emoji"

G20_TABLE = ("Results:\n| name | score |\n|---|---|\n| alpha | 1 |\n"
             "| beta | 2 |\nDone.")
G21_BULLETS = ("Plan:\n- first item\n- second item\n• third thing\n"
               "1. fourth step")
G31_FENCE = "Done. Results below.\n```python\nsecret = 1\nmore leaked lines"

CORPUS = [
    ("G01", [("Edited /home/alice/project/pkg/judge.py now",
              [("in", "judge.py"), ("notin", "/home"), ("notin", "pkg/")])]),
    ("G02", [("check ~/notes.md later",
              [("in", "home notes.md")])]),
    ("G03", [("wrote /mnt/c/Users/alice/AppData/Local/Temp/kokoro-tts-x.wav",
              [("in", "kokoro-tts-x.wav"), ("notin", "mnt")])]),
    ("G04", [("deployed commit 3f9c2ab7de4451aa90ff to prod",
              [("in", "hash 3f9c2a"), ("notin", "3f9c2ab7de4451aa90ff")])]),
    ("G05", [("master=91037fc is the merge point",
              [("in", "hash 9103"), ("notin", "91037fc")])]),
    ("G06", [("commit 4ffb90a landed",
              [("in", "commit hash 4ffb")])]),
    ("G07", [("the widget id 4ffb90a shows up twice",
              [("in", "4ffb90a")])]),
    ("G08", [("rev acceded to the change",
              [("in", "acceded")])]),
    ("G09", [("shipped 2026-07-28 on time",
              [("in", "July 28, 2026"), ("notin", "2026-07-28")])]),
    ("G10", [("batch 2 sent 07-26 from Proton",
              [("in", "July 26")])]),
    ("G11", [("kokoro-v1.0.onnx with codex-cli 0.144.6",
              [("notin", "July"), ("in", "0.144.6"), ("in", "onyx")])]),
    ("G12", [("blind A/B Sonnet 3-0 confirmed",
              [("notin", "March"), ("in", "3-0")])]),
    ("G13", [("pane 10-12 rebooted",
              [("notin", "October"), ("in", "10-12")])]),
    ("G14", [("raised $462M at a $3.5B cap",
              [("in", "462 million dollars"), ("in", "3.5 billion dollars"),
               ("notin", "$")])]),
    ("G15", [("three paid $149 orders",
              [("in", "149 dollars orders")])]),
    ("G16", [("grew 3.5x this month",
              [("in", "3.5 times")])]),
    ("G17", [("recon → FLEET in one day",
              [("in", " to "), ("notin", "→")])]),
    ("G18", [("winplayer -> one-shot powershell",
              [("in", "winplayer to one-shot"), ("notin", "->")])]),
    ("G19", [("Done.\n---\nNext up.",
              [("notin", "---"), ("in", "Done. Next up.")])]),
    ("G20", [(G20_TABLE,
              [("in", "a table of 2 rows: alpha, beta"), ("notin", "|")])]),
    ("G21", [(G21_BULLETS,
              [("in", "first item. second item. third thing. fourth step.")])]),
    ("G22", [("Falcon · fleet live · Orbital next",
              [("notin", "·"), ("in", "Falcon, fleet live")])]),
    ("G23", [("PayGrid and MockBank are live",
              [("in", "Pay Grid"), ("in", "Mock Bank")])]),
    ("G24", [("pushed to GitHub via PowerShell",
              [("in", "GitHub"), ("notin", "Git Hub"), ("in", "PowerShell")])]),
    ("G25", [("NIMBUS OS is live",
              [("in", "Nimbus"), ("notin", "NIMBUS")])]),
    ("G26", [("NIMBUS's console shipped",
              [("in", "Nimbus's")])]),
    ("G27", [("ORBITAL and FALCON shipped today",
              [("in", "Orbital"), ("in", "Falcon")])]),
    ("G28", [("runs under WSL2 with fcntl locks",
              [("in", "W S L two"), ("in", "F control")])]),
    ("G29", [("the tmux pane died",
              [("in", "tee mux")])]),
    ("G30", [("Deploy complete 🚀🔥 next step ⚠️ check ✅",
              [("no_emoji", None), ("in", "Deploy complete next step check")])]),
    ("G31", [(G31_FENCE,
              [("notin", "secret"), ("notin", "leaked"), ("in", "Done.")])]),
    ("G32", [("see [[nimbus-checklist|the checklist]] and [[falcon-blueprint]]",
              [("in", "the checklist"), ("in", "falcon-blueprint"),
               ("notin", "nimbus-checklist")])]),
    ("G33", [("docs at https://example.com/x are stale",
              [("in", " link "), ("notin", "https")])]),
    ("G34", [("code abc123 ok", [("in", "abc123")]),
             ("id 1234567890123456 ok", [("in", "1234567890123456")])]),
    ("G35", [("register 0x1F is set",
              [("notin", "times")])]),
    ("G36", [("Merged the branch. Ran the suite.",
              [("eq", "Merged the branch. Ran the suite.")])]),
    ("G37", [("", [("eq", "")]),
             ("   ", [("eq", "")])]),
    # ---- v1.1.0: voice polish ----
    ("G55", [("an AppArmor count of `0` and Claude uses `nas-browser text <url>` now",
              [("in", "count of 0"), ("in", "uses nas-browser text url"), ("notin", "`"),
               ("notin", "<")]),
             ("set `pocket_temperature` in `config.json`",
              [("in", "pocket_temperature"), ("in", "config.json")]),
             ("ran `python -m pytest test_speakability.py -q --maxfail=1 --tb=short -p no:cacheprovider`",
              [("notin", "pytest"), ("in", "ran")])]),
    ("G56", [("## What Codex produced\n\nA 23-minute pass.",
              [("in", "What Codex produced. A 23-minute pass."), ("notin", "#")]),
             ("P2a: closed, not by a small margin\n\nThe test bought it.",
              [("in", "margin. The test")])]),
    ("G57", [("1. **The last authors fix (running):**\n   - item one\n2. **A separate check of that fix.**\n3. **Done**",
              [("in", "The last authors fix, running: item one. A separate check of that fix. Done."),
               ("notin", ":."), ("notin", "..")])]),
    ("G58", [("the speaker reloaded at 0.85 (up from 0.7). Fine.",
              [("in", "at 0.85, up from 0.7. Fine.")]),
             ("restored 3 session(s) in 2 app(s)", [("in", "3 sessions in 2 apps")]),
             ("(Note) first", [("in", "Note, first"), ("notin", ", Note")])]),
    ("G59", [("median ~67 words and about ~1.5 hours",
              [("in", "about 67 words"), ("in", "about 1.5 hours"), ("notin", "~")])]),
    ("G60", [("copy at 15 GB of 68GB, 512 MB, 2 TB, 120ms, 198k downloads, finished 22:55 PT",
              [("in", "15 GB of 68GB"), ("in", "512 MB"), ("in", "120ms"), ("in", "198k downloads"),
               ("in", "22:55 PT"), ("notin", "gigabytes"), ("notin", "Pacific")]),
             ("the k8s pod and a 4K panel", [("in", "kubernetes"), ("in", "4K")])]),
    ("G61", [("review says GO, status INCOMPLETE, RUNLOG PASSED, OK. RAM is fine, HTML and ISBN stay",
              [("in", "says go"), ("in", "status Incomplete"), ("in", "Runlog Passed"), ("in", "okay"),
               ("in", "ram is fine"), ("in", "HTML and ISBN")]),
             ("the UUID and DMCA and NVME keep", [("in", "UUID and DMCA and NVME")]),
             ("NIMBUS's console: PASS", [("in", "Nimbus's console: Pass")]),
             ("set KOKORO_CHUNKER=v2", [("in", "Kokoro Chunker")])]),
    ("G62", [("I read the file yesterday, it is read-only, and I'll read the rest. Read the file now.",
              [("in", "I read the file"), ("in", "read-only"), ("in", "I'll read the rest"),
               ("in", "Read the file now")]),
             ("the notes were already read and have been read twice",
              [("in", "already read"), ("in", "been read")]),
             ("it has read access, is read-only, was read from disk; run it, then read the log",
              [("in", "has read access"), ("in", "is read-only"), ("in", "was read from"),
               ("in", "then read the log")])]),
    ("G63", [("my notes from 10-02 say so; the 09-23 items hold; pane 10-12 rebooted",
              [("in", "October 2"), ("in", "September 23"), ("in", "10-12")])]),
    ("G64", [("Ctrl+C stops it; the file is x.jsonl, ONNX runtime",
              [("in", "control plus C"), ("in", "onyx")])]),
    ("G68", [('your inline "(paid link)" choice and the "INCOMPLETE" message',
              [("in", 'inline "paid link" choice'), ("in", 'the "Incomplete" message')])]),
    # ---- v1.3.0: duplicated and garbled text ----
    ("G69", [("See the [setup guide](https://example.com/docs/setup) for details.",
              [("eq", "See the setup guide for details.")]),
             ("The bug is in [speak.py:42](/workspace/example/hook/speak.py:42) and [config.json](/workspace/example/config.json).",
              [("eq", "The bug is in speak.py and config.json.")]),
             ("![chart](/tmp/out/chart.png) shows the trend.", [("eq", "chart shows the trend.")]),
             ("Before ![](/tmp/x.png) after.", [("eq", "Before after.")]),
             ("see [https://example.com/a](https://example.com/a) now", [("eq", "see link now.")]),
             ("open [/workspace/example/hook/speak.py:12:5](/workspace/example/hook/speak.py:12:5) now",
              [("eq", "open speak.py now.")]),
             ('the [wiki](https://en.wikipedia.org/wiki/Foo_(bar)) page and [doc](<my file.md> "Title") here',
              [("eq", "the wiki page and doc here.")]),
             ("at [10:30](https://x.com) sharp", [("eq", "at 10:30 sharp.")]),
             # a host:port is not a file:line; path targets may hold spaces
             ("Listening on [localhost:3000](http://localhost:3000) now",
              [("eq", "Listening on localhost:3000 now.")]),
             ("see [notes.md](/mnt/c/Users/alice/Desktop/New folder (2)/notes.md) there",
              [("eq", "see notes.md there.")]),
             ("see [a.py:7](C:\\Users\\alice\\My Files\\a.py:7) and [b](/x y/b) then (aside) end",
              [("eq", "see a.py and b then, aside, end.")]),
             # the TARGET decides whether ":42" is a line number
             ("[example.com:3000](http://example.com:3000) is up", [("eq", "example.com:3000 is up.")]),
             ("[my notes.md:42](/tmp/my notes.md:42) changed", [("eq", "my notes.md changed.")]),
             ("[meeting at 10:30](/notes/x.md:5) moved", [("eq", "meeting at 10:30 moved.")]),
             ("[Makefile:12](/srv/app/Makefile:12) fixed", [("eq", "Makefile fixed.")]),
             ("[speak.py:42](/srv/app/speak.py) fixed", [("eq", "speak.py fixed.")]),
             ("a[ b ](c)d", [("eq", "a b d.")])]),
    ("G70", [("It lives at C:\\Users\\alice\\voice\\speaker.py on the laptop.",
              [("eq", "It lives at speaker.py on the laptop.")]),
             ("Saved to C:\\Users\\alice\\voice\\speaker.py.", [("eq", "Saved to speaker.py.")]),
             ("share \\\\hub\\tank\\media\\a.mkv done", [("eq", "share a.mkv done.")]),
             ("mixed C:/Users/alice/x.py ok", [("eq", "mixed x.py ok.")]),
             ("just C:\\file.txt has one segment", [("in", "C:\\file.txt")]),
             ("Trailing C:\\Users\\alice\\voice\\ dir", [("eq", "Trailing voice dir.")]),
             # italics around a path, folder names with a space
             ("Emphasis _C:\\Users\\dev\\a.py_ here", [("eq", "Emphasis a.py here.")]),
             ("Open C:\\Program Files\\App\\run.exe now", [("eq", "Open run.exe now.")]),
             ("see C:\\Users\\dev\\Desktop\\New folder (2)\\notes.md there", [("eq", "see notes.md there.")]),
             ("use C:\\tools\\run and docs\\readme today", [("in", "run and docs")])]),
    ("G71", [("Session 66e07a22-a4d5-419e-bcdd-c1aa5dee83c9 is muted.",
              [("eq", "Session hash 66e07a is muted.")]),
             ("hash 66e07a22-a4d5-419e-bcdd-c1aa5dee83c9 again", [("eq", "hash 66e07a again.")]),
             ("id _66e07a22-a4d5-419e-bcdd-c1aa5dee83c9_ ok", [("eq", "id hash 66e07a ok.")])]),
    ("G72", [("- [x] tests pass\n- [ ] deploy pending\n- [X] docs updated",
              [("eq", "tests pass. deploy pending. docs updated.")]),
             ("1. [x] first\n2. [ ] second", [("eq", "first. second.")])]),
]

CORPUS_INPUTS = [inp for _id, subs in CORPUS for inp, _checks in subs]


def _check(out, kind, arg, cid, inp):
    ctx = "%s input=%r out=%r" % (cid, inp, out)
    if kind == "in":
        assert arg in out, "%s: expected %r IN output" % (ctx, arg)
    elif kind == "notin":
        assert arg not in out, "%s: expected %r NOT IN output" % (ctx, arg)
    elif kind == "eq":
        assert out == arg, "%s: expected output == %r" % (ctx, arg)
    elif kind == "no_emoji":
        assert _EMOJI_RE.search(out) is None, "%s: emoji survived" % ctx
    else:  # pragma: no cover - guard against a typo in the table
        raise AssertionError("unknown check kind %r" % (kind,))


@pytest.mark.parametrize("cid", [c[0] for c in CORPUS])
def test_corpus(cid):
    row = dict(CORPUS)[cid]
    m = spk()
    for inp, checks in row:
        out = m.speakable(inp)
        for kind, arg in checks:
            _check(out, kind, arg, cid, inp)


# ---------------------------------------------------------- named tests
# G38-G54.  Not table-driven: each pins one specific contract.

def test_g38_truncate_never_cuts_a_word():
    m = spk()
    src = "The quick brown fox jumps over the lazy dog repeatedly."
    out = m.truncate_speakable(src, 40)
    assert len(out) <= 40, out
    assert out.endswith("."), out
    for w in out.rstrip(".").split():
        assert w in src.split(), "partial word %r in %r" % (w, out)


def test_g39_dangling_connective_is_dropped():
    m = spk()
    # budget 30 is load-bearing: the raw cut is "alpha beta gamma delta and",
    # so the _DANGLING branch is the only thing that removes "and".
    out = m.truncate_speakable("alpha beta gamma delta and epsilon zeta", 30)
    assert out == "alpha beta gamma delta.", out


def test_g40_whole_sentence_preference():
    m = spk()
    # budget 20 is load-bearing: the input is 54 chars, so the
    # len(text) <= budget short-circuit does NOT fire.
    src = "Short one. A considerably longer second sentence here."
    assert len(src) > 20
    assert m.truncate_speakable(src, 20) == "Short one."


def test_g41_sentences_abbreviation_safe():
    m = spk()
    assert len(m.sentences("Dr. Smith merged it. Next up.")) == 2


def test_g42_sentences_eg_is_not_a_boundary():
    m = spk()
    assert len(m.sentences("Use a queue, e.g. a ring buffer. Then measure.")) == 2


def test_g43_idempotent_and_no_artifacts():
    m = spk()
    for x in CORPUS_INPUTS:
        once = m.speakable(x)
        assert m.speakable(once) == once, "not idempotent on %r -> %r" % (x, once)
        for bad in ("```", "|", "[[", "→", "$", "/mnt/", "~/"):
            assert bad not in once, "artifact %r survived %r -> %r" % (bad, x, once)
        assert _EMOJI_RE.search(once) is None, "emoji survived %r -> %r" % (x, once)


def test_g44_numeric_dash_range():
    m = spk()
    out = m.speakable("scaled 2–3 nodes overnight")
    assert "2 to 3" in out, out
    assert "–" not in out, out


def test_g45_equals_is_residue_and_allcaps_snake_splits():
    m = spk()
    out = m.speakable("set KOKORO_CHUNKER=v2 and rerun")
    assert "=" not in out, out
    assert "Kokoro Chunker" in out, out   # split at the underscore, then read as words (v1.1)


def test_g46_snake_case_filename_keeps_its_underscore():
    m = spk()
    out = m.speakable("Edited /home/a/b/test_judge.py after the fix")
    assert "test_judge.py" in out, out
    assert "test judge.py" not in out, out


def test_g47_no_whitespace_fallback():
    m = spk()
    out = m.truncate_speakable("a" * 80, 20)
    assert len(out) <= 20, out
    assert out.endswith("."), out


def test_g48_trailing_junk_is_removed_not_decorated():
    m = spk()
    out = m.truncate_speakable(
        "Ready for review, then we ship it out tomorrow morning", 20)
    assert len(out) <= 20, out
    assert ",." not in out, out
    assert ";." not in out, out


def test_g49_phrase_runs_stage_1a():
    m = spk()
    out = m.phrase("build failed, see https://ci.example.com/job/42 for the log")
    assert "link" in out, out
    assert "https" not in out, out
    out2 = m.phrase("done ```secret = 1``` ok")
    assert "secret" not in out2, out2
    assert "code block" in out2, out2


def test_g50_truncate_rule_ordering():
    m = spk()
    assert m.truncate_speakable("x", 1) == "x"
    assert m.truncate_speakable("hello world", 1) == ""


G51_INPUT = ("Merged ~/notes.md and /home/a/b/test_judge.py 🚀 "
             "see https://ci.example.com/job/42 — NIMBUS ships 2026-07-28, "
             "PayGrid took $149, hash 3f9c2ab7de4451aa90ff, WSL2 only")


def test_g51_transport_safe_is_conservative():
    m = spk()
    out = m.transport_safe(G51_INPUT)
    # removed by the subset
    assert " link " in out, out
    assert "https" not in out, out
    assert "/home/" not in out, out
    assert "test_judge.py" in out, out
    assert "home notes.md" in out, out
    assert _EMOJI_RE.search(out) is None, out
    assert "hash 3f9c2a" in out, out
    assert "3f9c2ab7de4451aa90ff" not in out, out
    # PRESERVED — this is the point of the case: a transport_safe that quietly
    # ran the producer-quality rules fails here.
    assert "NIMBUS" in out, out
    assert "2026-07-28" in out, out
    assert "$149" in out, out
    assert "PayGrid" in out, out
    assert "WSL2" in out, out
    assert "—" in out, out


def test_g52_transport_safe_is_a_fixed_point_on_producer_output():
    """Hard invariant 9 — the transport must be a no-op on producer output,
    or ~/.hearwire/hearwire-spoken.log is a lie."""
    m = spk()
    for x in CORPUS_INPUTS:
        s = m.speakable(x)
        assert m.transport_safe(s) == s, "speakable %r -> %r changed" % (x, s)
        p = m.phrase(x)
        assert m.transport_safe(p) == p, "phrase %r -> %r changed" % (x, p)


def test_g53_transport_safe_is_idempotent():
    m = spk()
    for x in CORPUS_INPUTS:
        once = m.transport_safe(x)
        assert m.transport_safe(once) == once, "not idempotent on %r" % (x,)
        assert "\r" not in once, once


CLEAN_4000 = ("The migration finished and the console is live. " * 100)[:4000]


def test_g54_transport_safe_never_truncates():
    m = spk()
    assert m.transport_safe("") == ""
    assert m.transport_safe("   ") == ""
    assert len(CLEAN_4000) == 4000
    assert m.transport_safe(CLEAN_4000) == CLEAN_4000


def test_g53b_phrase_is_idempotent():
    m = spk()
    for x in CORPUS_INPUTS:
        once = m.phrase(x)
        assert m.phrase(once) == once, "phrase not idempotent on %r -> %r" % (x, once)


def test_g69b_links_read_once_in_phrase_and_transport():
    """The link rule lives in stage 1a, so phrase() and transport_safe() agree."""
    m = spk()
    src = "The bug is in [speak.py:42](/workspace/example/hook/speak.py:42) now"
    assert m.phrase(src) == "The bug is in speak.py now"
    assert m.transport_safe(src) == "The bug is in speak.py now"


def test_g70b_windows_path_and_uuid_in_transport():
    m = spk()
    assert m.transport_safe("at C:\\Users\\alice\\voice\\speaker.py now") == "at speaker.py now"
    assert m.transport_safe("id 66e07a22-a4d5-419e-bcdd-c1aa5dee83c9 x") == "id hash 66e07a x"


# ---------------------------------------------------- v1.1.0 named tests

def test_g65_heteronym_rules_claim_their_word():
    """With a respelling injected, each context rule rewrites its word; a rule
    whose respelling is None still protects the word from a later rule."""
    m = spk()
    saved = dict(m.HETERONYMS)
    try:
        m.HETERONYMS.update({"live_short": "liv", "live_long": "lyve",
                             "record_noun": "reckord", "close_adj": "cloce"})
        out = m.speakable("The site is live now. I live on the laptop. We go live tonight. Live site.")
        assert "is lyve now" in out, out
        assert "I liv on" in out, out
        assert "go lyve tonight" in out, out
        assert "Lyve site" in out, out
        out = m.speakable("Record the ledger entry. The record is in the ledger; two records.")
        assert out.startswith("Record the ledger"), out
        assert "The reckord is" in out, out
        assert "two reckords" in out, out
        out = m.speakable("Close the browser, we are close to done. Too close. Close it.")
        assert "Close the browser" in out, out
        assert "are cloce to done" in out, out
        assert "Too cloce" in out, out
        assert "Close it" in out, out
        # None protects: the pronoun rule claims "I live" so live_long cannot touch it
        m.HETERONYMS["live_short"] = None
        out = m.speakable("I live here and the site is live.")
        assert "I live here" in out, out
        assert "is lyve" in out, out
    finally:
        m.HETERONYMS.clear()
        m.HETERONYMS.update(saved)


def test_g66_heteronym_defaults_leave_unconfirmed_words_alone():
    m = spk()
    out = m.speakable("The site is live. The record is close to done.")
    assert "is live" in out, out
    assert "record is close to" in out, out
    assert "xqzq" not in out


def test_g67_group_sentences():
    m = spk()
    ss = ["Pride and Prejudice, 198 thousand.", "Moby-Dick, 164 thousand.",
          "The Odyssey, 121 thousand.", " ".join(["word"] * 70), "Done."]
    out = m.group_sentences(ss, target=80, max_len=300)
    assert out[0] == "Pride and Prejudice, 198 thousand. Moby-Dick, 164 thousand.", out
    assert out[1] == "The Odyssey, 121 thousand.", out
    assert all(len(p) <= 300 for p in out), [len(p) for p in out]
    assert out[-1].endswith(" Done.")   # the long tail and "Done." fit one piece together
    assert m.group_sentences([], 80, 300) == []
    # a long sentence with spaces is cut at a space, never mid-word
    long = " ".join(["word"] * 100)
    parts = m.group_sentences([long], 160, 300)
    assert all(len(p) <= 300 for p in parts) and " ".join(parts) == long


# ---------------------------------------------------- v1.3.0 named tests

G67_LIST = ("This pass touched the speaker loop, the queue writer, the playback device picker, "
            "the hook that reads the transcript, the spool, the stale rule, the flush command, "
            "and the barge-in path, so every one of them needs a quick listen tomorrow morning "
            "before we call the rig done and move on to the listener work that has been waiting "
            "since the start of the month.")


def _pieces_ok(m, src, parts, max_len):
    assert all(len(p) <= max_len for p in parts), [len(p) for p in parts]
    assert " ".join(parts) == " ".join(src.split()), parts   # nothing lost or doubled
    for p in parts[:-1]:
        assert p.split()[-1].lower() not in m._DANGLING, "dangling end %r" % p


def test_g67b_long_sentence_cuts_at_a_clause():
    m = spk()
    parts = m.group_sentences([G67_LIST], 160, 300)
    _pieces_ok(m, G67_LIST, parts, 300)
    assert parts[0].endswith("the flush command, and the barge-in path,"), parts
    # a clause boundary in the FIRST half of the window is not used (stub piece)
    early = "First, " + " ".join(["word"] * 70)
    parts = m.group_sentences([early], 160, 300)
    _pieces_ok(m, early, parts, 300)
    assert len(parts[0]) > 150, parts
    # semicolon and spaced dash count as clause boundaries too
    for sep in ("; ", " - ", " – "):
        src = " ".join(["word"] * 40) + sep + " ".join(["more"] * 40)
        parts = m.group_sentences([src], 160, 300)
        _pieces_ok(m, src, parts, 300)
        assert parts[0].endswith("word" + sep.rstrip()), (sep, parts)


def test_g67c_long_sentence_never_ends_on_a_dangling_word():
    m = spk()
    # the last space before 300 falls after "the", and the word before is "and"
    src = "alpha " * 40 + "over the hill and into the trees before nightfall and the long walk home."
    parts = m.group_sentences([src], 160, 300)
    _pieces_ok(m, src, parts, 300)
    assert parts[0].endswith("before nightfall"), parts


# ---------------------------------------------------- regression checks

@pytest.mark.performance
def test_g73_malformed_links_cost_linear_time():
    """An unclosed link followed by a long run of blanks took 3.8 s (quadratic backtracking)."""
    import time
    m = spk()
    for bad in ("[x](/" + " " * 64000, "[x](/a" + " b" * 30000, "[x](/" + "(a " * 20000,
                "[x](" + "a" * 100000, "![x](/" + "\t " * 30000, "[x](C:\\a" + " b" * 30000):
        t = time.perf_counter()
        m.speakable(bad)
        assert time.perf_counter() - t < 1.0, bad[:12]


def test_g74_clause_punctuation_does_not_hide_a_dangling_word():
    m = spk()
    src = "word " * 35 + "and, " + "more " * 40
    parts = m.group_sentences([src.strip()], 160, 300)
    assert all(len(p) <= 300 for p in parts) and " ".join(parts) == " ".join(src.split())
    assert not parts[0].endswith("and,"), parts[0][-30:]


def test_model_reasoning_is_never_spoken():
    import speakability as s
    assert s._strip_reasoning("<think>\nlong musing\n</think>\n\nHello there.").strip() == "Hello there."
    assert s._strip_reasoning("Okay, the user wants...\n</think>\n\nHello there.").strip() == "Hello there."
    assert s._strip_reasoning("<think>still thinking and never closed").strip() == ""
    assert s._strip_reasoning("Use the <thinking> tag? No, the </think> one.") == "Use the <thinking> tag? No, the </think> one."   # prose about tags is kept
    assert s._strip_reasoning("Plain reply with no tags.") == "Plain reply with no tags."


@pytest.mark.parametrize("lang,code,link,date,digest", [
    ("es", "bloque de código", "enlace", "20 de noviembre de 2026", "huella"),
    ("zh", "代码块", "链接", "2026年11月20日", "哈希"),
    ("ja", "コードブロック", "リンク", "2026年11月20日", "ハッシュ"),
])
def test_localized_normalization_and_transport(lang, code, link, date, digest):
    m = spk()
    src = "2026-11-20 ＡＢ１２ https://example.org 0123456789abcd\n```\nx\n```"
    text = m.speakable(src, lang=lang)
    assert all(word in text for word in (code, link, date, digest, "012345", "AB12"))
    assert m.speakable(text, lang=lang) == m.transport_safe(text, lang=lang) == text


@pytest.mark.parametrize("lang", ["ja", "zh"])
def test_cjk_synthesis_boundaries_and_budget(lang):
    m = spk()
    assert m.sentences("「終了！」次へ。完成？") == ["「終了！」", "次へ。", "完成？"]
    clause = "文" * 30 + "、"
    parts = m.group_sentences([clause + "続" * 100], max_len=100, lang=lang)
    assert parts[0] == clause
    assert "".join(parts) == clause + "続" * 100
    assert max(map(len, parts)) == 45
    assert m.speakable("完了。", lang=lang) == "完了。"
    assert m.phrase("文" * 100, budget=40, lang=lang) == "文" * 17 + "。"
