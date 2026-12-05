"""S5: hearwire-spoken.log keeps the cleaned text exactly as sent to the engine."""
import os
import time

import pytest

from test_speaker_fakes import FakeEngine, load_speaker, make_speaker


@pytest.fixture
def mod(tmp_path, monkeypatch):
    return load_speaker(tmp_path, monkeypatch)


def _lines(mod):
    try:
        with open(mod.SPOKEN, encoding="utf-8") as f:
            return f.read().splitlines()
    except FileNotFoundError:
        return []


def test_job_writes_one_line_with_cleaned_pieces(mod):
    sp = make_speaker(mod, FakeEngine(chunks=1), config={"spoken_log": True, "switch_cue": False, "switch_name": False})
    sp.spk.speakable = lambda t, budget=None, lang="en": t.replace("**", "")      # cleaning is visible
    raw = "**one** | two\nlines"
    sp.speak({"kind": "speak", "text": raw, "ts": time.time(), "part": "head",
              "source": "claude", "session": "0123456789abcdef"})
    lines = _lines(mod)
    assert len(lines) == 1
    head, text = lines[0].split(" | ", 1)
    assert head.endswith(f"speak part=head source=claude session=89abcdef chars={len(raw)}")
    assert text == "one | two lines"
    assert sp.fake.calls == ["one", "two\nlines"]      # what the engine got, whitespace folded


def test_plain_job_and_inline_notify_logged(mod):
    sp = make_speaker(mod, FakeEngine(chunks=1), config={"spoken_log": True})
    mod.enqueue("note", kind="notify")
    sp.speak({"kind": "speak", "text": "a | b", "ts": time.time()})
    lines = _lines(mod)
    assert len(lines) == 2
    assert " speak part=- source=- session=- chars=5 | a | b" in lines[0]
    assert " notify part=- source=- session=- chars=4 | note" in lines[1]


def test_disabled_writes_nothing(mod):
    sp = make_speaker(mod, FakeEngine(chunks=1), config={"spoken_log": False})
    sp.speak({"kind": "speak", "text": "a", "ts": time.time()})
    assert not os.path.exists(mod.SPOKEN)


def test_write_error_is_swallowed(mod, monkeypatch, tmp_path):
    monkeypatch.setattr(mod, "SPOKEN", str(tmp_path / "missing-dir" / "hearwire-spoken.log"))
    sp = make_speaker(mod, FakeEngine(chunks=1), config={"spoken_log": True})
    sp.speak({"kind": "speak", "text": "a", "ts": time.time()})
    assert sp.fake.calls == ["a"]
    mod.spoken_log({"spoken_log": True}, {"text": object()}, [object()])        # garbage in, still no raise


def test_rotation_keeps_newest_half(mod):
    with open(mod.SPOKEN, "w", encoding="utf-8") as f:
        for i in range(30000):
            f.write(f"old line {i:06d} " + "x" * 60 + "\n")
    assert os.path.getsize(mod.SPOKEN) > 2_000_000
    mod.spoken_log({"spoken_log": True}, {"kind": "speak", "text": "new"}, ["new"])
    lines = _lines(mod)
    assert lines[0].startswith("old line 015000") and lines[-1].endswith("| new")
    assert len(lines) == 15001


def test_metadata_cannot_split_the_line(mod):
    """A line break inside a field would have made two physical lines."""
    sp = make_speaker(mod, FakeEngine(chunks=1), config={"spoken_log": True})
    sp.speak({"kind": "speak", "text": "hello", "ts": time.time(), "session": "A\nB", "part": "he\rad", "source": "cl\naude"})
    assert len(_lines(mod)) == 1

def test_requeued_identifier_only_piece_keeps_language(mod, monkeypatch):
    sp = make_speaker(mod)
    calls = []

    def synthesize(text, lang, speed):
        calls.append((text, lang))
        yield from sp.fake.stream(text)

    monkeypatch.setattr(mod, "synthesize", synthesize)
    sp.speak({"text": "API", "pieces": ["API"], "language": "ja"})
    sp._speak_inline({"text": "API", "language": "zh"})
    assert calls == [("API", "ja"), ("API", "zh")]
