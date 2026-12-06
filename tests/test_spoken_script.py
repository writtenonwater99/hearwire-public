"""Tests for spoken_script.py and end-to-end adaptive whole-reply speech."""
import io
import json
import subprocess
import time

import desktop_policy
from hook import codex as codex_hook
from hook import test_speak as speak_test_helpers
import policy_job
import pytest
import relay_writes
import spoken_script

jobs = speak_test_helpers.jobs


@pytest.fixture
def sp(tmp_path, monkeypatch):
    return speak_test_helpers.sp.__wrapped__(tmp_path, monkeypatch)


BUILD_RECEIPT = """[Fix background playback (Build 35)](t3-thread://v2/11111111-2222-4333-8444-555555555555/mcp:launch:example) finished and **Demo Player 1.0 (35)** (`abc1234`) is installed on the test phone:

- **Device log:** Playback now continues when the screen locks.
- **Verified and backed up:** All four simulator cases and 120 unit tests passed. Pushed `abc1234` to `example/player` on branch `fix/playback`. The previous build is saved at `/Users/alice/player-backup/Player.app`, and [HANDOFF.md](file:///C:/Users/Alice/demo/HANDOFF.md#L1-L20) records the results (`def5678`).

Ready whenever you are—what are the main voice improvements you want next?"""


DEEP_EXPLANATION = """Here is how the voice pipeline works under the hood and why you heard both problems at once:

### 1. Why routine replies say too much
Every reply previously read its first 480 characters verbatim (`BUDGET = 480`), and when the remainder was under 350 characters it never summarized at all. Because routine status updates sit around 120 to 150 words, the engine read every bullet, commit hash, file path, and test count word for word instead of giving a quick human takeaway.

### 2. Why important explanations get cut short
Anything past character 480 was handed to a tail summarizer constrained to at most 45 words in one or two short sentences. That crushed architectural explanations, trade-off comparisons, and multi-step plans into a tiny stub after spending the opening reading preamble. Worse, on machines where Claude CLI was not signed in, the summarizer failed and fell back to plucking only the first sentence of the next couple paragraphs.

### 3. Trade-offs in the new architecture
First, shaping once on the origin inside the detached child keeps agent hooks under five milliseconds while giving Mac, iPhone, and Windows the exact same clean spoken script. Second, keeping `last_assistant_message` intact alongside `_spoken_script` means thread history and 'say more' retain every unabridged detail while live speech sounds like a sharp human colleague."""


DECISION_QUESTION = """Before I migrate the pairing store, we need to choose between two options because they change how existing devices reconnect:

1. **Option A (Recommended):** Keep per-device tokens and add automatic 30-day rolling renewal on SSE connect.
2. **Option B:** Replace per-device tokens with one shared hub key stored in Keychain.

Which option would you like me to build?"""


def test_turn_classification_covers_all_modes():
    assert spoken_script.classify_turn("   ").kind == "empty"
    assert spoken_script.classify_turn("<think>internal reasoning only</think>").kind == "empty"

    short = spoken_script.classify_turn("Got it — switched the active speaker back to your MacBook.")
    assert short.kind == "conversational_short"

    receipt = spoken_script.classify_turn(BUILD_RECEIPT)
    assert receipt.kind == "routine_status"
    assert receipt.max_words <= 50

    question = spoken_script.classify_turn(DECISION_QUESTION)
    assert question.kind == "question_or_blocker"
    assert question.max_words >= 100

    explanation = spoken_script.classify_turn(DEEP_EXPLANATION)
    assert explanation.kind == "explanation_or_plan"
    assert explanation.min_words >= 95
    assert explanation.max_words >= 190


def test_short_conversational_turn_skips_llm_completely(monkeypatch):
    monkeypatch.setattr(spoken_script, "_run_codex", lambda *a, **kw: pytest.fail("LLM called on short turn"))
    monkeypatch.setattr(spoken_script, "_run_claude", lambda *a, **kw: pytest.fail("LLM called on short turn"))

    out = spoken_script.shape_reply(
        "Switched voice output to [MacBook](file:///Users/alice/hearwire:12). Want a quick test line?",
        settings={"voice_shaper": "adaptive", "summary": "claude"},
    )
    assert out == "Switched voice output to MacBook. Want a quick test line?"


def test_deterministic_routine_status_drops_hashes_paths_and_tallies():
    out = spoken_script.shape_reply(
        BUILD_RECEIPT,
        settings={"voice_shaper": "adaptive", "voice_shaper_backend": "deterministic"},
    )
    assert "abc1234" not in out
    assert "def5678" not in out
    assert "t3-thread://" not in out
    assert "file:///" not in out
    assert "HANDOFF.md" not in out
    assert "player-backup" not in out
    assert len(out.split()) <= 55
    assert "Build 35" in out
    assert "what are the main voice improvements" in out.lower()


def test_deterministic_explanation_preserves_full_walkthrough_without_480_cut():
    out = spoken_script.shape_reply(
        DEEP_EXPLANATION,
        settings={"voice_shaper": "adaptive", "voice_shaper_backend": "deterministic"},
    )
    # Unlike the old 480-char cut + 45-word stub, all three points survive cleanly.
    assert len(out) > 650
    assert "480 characters" in out
    assert "45 words" in out
    assert "detached child" in out
    assert "###" not in out


def test_deterministic_question_keeps_every_option():
    out = spoken_script.shape_reply(
        DECISION_QUESTION,
        settings={"voice_shaper": "adaptive", "voice_shaper_backend": "deterministic"},
    )
    assert "Option A" in out
    assert "Option B" in out
    assert "Which option would you like me to build?" in out


def test_codex_primary_falls_back_to_claude_then_deterministic(monkeypatch):
    order = []

    def fail_codex(*args, **kwargs):
        order.append("codex")
        return ""

    def ok_claude(*args, **kwargs):
        order.append("claude")
        return "Build 35 is live on your iPhone and pushed. Ready for the voice improvements whenever you are."

    monkeypatch.setattr(spoken_script, "_run_codex", fail_codex)
    monkeypatch.setattr(spoken_script, "_run_claude", ok_claude)

    out = spoken_script.shape_reply(
        BUILD_RECEIPT,
        settings={"voice_shaper": "adaptive", "summary": "claude"},
        source="codex",
    )
    assert order == ["codex", "claude"]
    assert out == "Build 35 is live on your iPhone and pushed. Ready for the voice improvements whenever you are."


def test_over_truncated_llm_stub_on_explanation_is_rejected_for_full_fallback(monkeypatch):
    monkeypatch.setattr(spoken_script, "_run_codex", lambda *a, **kw: "Here is how the pipeline works.")
    monkeypatch.setattr(spoken_script, "_run_claude", lambda *a, **kw: "")

    out = spoken_script.shape_reply(
        DEEP_EXPLANATION,
        settings={"voice_shaper": "adaptive", "summary": "claude"},
    )
    assert len(out.split()) >= 90
    assert "detached child" in out


def test_meta_commentary_output_is_rejected(monkeypatch):
    monkeypatch.setattr(spoken_script, "_run_codex", lambda *a, **kw: "Nice work: the assistant updated Build 35.")
    monkeypatch.setattr(spoken_script, "_run_claude", lambda *a, **kw: "")

    out = spoken_script.shape_reply(
        BUILD_RECEIPT,
        settings={"voice_shaper": "adaptive", "summary": "claude"},
    )
    assert not out.lower().startswith("nice work")
    assert "Build 35" in out


def test_summary_off_and_cloud_consent_are_respected(monkeypatch):
    monkeypatch.setattr(spoken_script, "_run_codex", lambda *a, **kw: pytest.fail("cloud called while off/unpermitted"))
    monkeypatch.setattr(spoken_script, "_run_claude", lambda *a, **kw: pytest.fail("cloud called while off/unpermitted"))

    out_off = spoken_script.shape_reply(
        BUILD_RECEIPT,
        settings={"voice_shaper": "adaptive", "summary": "off"},
        source="claude",
    )
    assert "Build 35" in out_off

    out_cross = spoken_script.shape_reply(
        BUILD_RECEIPT,
        settings={"voice_shaper": "adaptive", "summary": "cloud"},
        source="codex",
    )
    assert "Build 35" in out_cross


def test_local_loopback_shaper_mode(monkeypatch):
    def fake_local(url, *, timeout, data=None):
        assert url == "http://127.0.0.1:11434/v1/chat/completions"
        payload = json.loads(data)
        assert payload["model"] == "qwen3:4b"
        return io.BytesIO(
            b'{"choices":[{"message":{"content":"Build 35 is installed and verified on your phone."}}]}'
        )

    monkeypatch.setattr(spoken_script.summary_backend, "local_request", fake_local)
    out = spoken_script.shape_reply(
        BUILD_RECEIPT,
        settings={"voice_shaper": "adaptive", "summary": "local", "summary_model": "qwen3:4b"},
    )
    assert out == "Build 35 is installed and verified on your phone."


def test_cjk_language_drift_rejected(monkeypatch):
    zh_reply = "我已经更新了语音管道，并且所有两百零二个测试都已经顺利通过，代码也已经推送到私有仓库。" * 4
    monkeypatch.setattr(spoken_script, "_run_codex", lambda *a, **kw: "I updated the voice pipeline and pushed it.")
    monkeypatch.setattr(spoken_script, "_run_claude", lambda *a, **kw: "")

    out = spoken_script.shape_reply(
        zh_reply,
        settings={"voice_shaper": "adaptive", "summary": "claude"},
    )
    assert "语音管道" in out


def test_origin_shapes_once_relay_schema_accepts_and_speaker_plays_whole_script(sp, monkeypatch):
    calls = []

    def fake_shape(raw_text, **kwargs):
        calls.append(raw_text)
        # Longer than legacy BUDGET (480) to prove receiving speaker does NOT chop at 480 chars!
        return ("First, the routine status turns were reading every markdown bullet aloud. " * 9).strip()

    monkeypatch.setattr(spoken_script, "shape_reply", fake_shape)
    monkeypatch.setitem(sp.routing.settings, "voice_shaper", "adaptive")

    now = time.time()
    event = {
        "hook_event_name": "Stop",
        "session_id": "sess-42",
        "last_assistant_message": DEEP_EXPLANATION,
        "_thread": "mcp:thread-42",
        "_title": "Voice Rework",
        "_source": "codex",
    }
    assert sp.shape_event_if_enabled(event, "codex") is True
    assert len(calls) == 1
    assert "_spoken_script" in event and len(event["_spoken_script"]) > 600

    # Verify strict relay_writes forward schema accepts _spoken_script.
    wire_event = dict(event, _origin="laptop", _spooled_at=now, _reply_line="a" * 32)
    _, validator = relay_writes.SCHEMAS["forward"]
    assert validator({"session": None, "event": wire_event})

    # Verify desktop_policy.unwrap preserves _spoken_script across DesktopReply.
    unwrapped, err = desktop_policy.unwrap(
        "mac",
        {"hook_event_name": "DesktopReply", "to": "mac", "speech": wire_event, "_spooled_at": now},
        now,
        "mac",
        90,
    )
    assert err is None and unwrapped["_spoken_script"] == event["_spoken_script"]

    # Receiving speaker enqueues ONE coherent final job with zero second shape_reply call and zero 480-char cut.
    monkeypatch.setenv("HEARWIRE_FROM_RELAY", "1")
    monkeypatch.setattr(sp, "FORWARD_HOST", "my-hub")
    sp._speak_final(unwrapped, "codex")
    assert len(calls) == 1
    enqueued = jobs(sp)
    assert len(enqueued) == 1
    _, job = enqueued[0]
    assert job["text"] == event["_spoken_script"]
    assert job["reply_stage"] == "final"
    assert job["reply_line"] == "a" * 32
    assert not sp.spawned


def test_local_hub_blocking_hook_defers_when_adaptive_shaper_enabled(sp, monkeypatch):
    monkeypatch.setattr(sp, "FORWARD_HOST", None)
    monkeypatch.setitem(sp.routing.settings, "voice_shaper", "adaptive")
    monkeypatch.delenv("HEARWIRE_FROM_RELAY", raising=False)
    monkeypatch.delenv(sp.DEFER_ENV, raising=False)
    monkeypatch.delenv(sp.OUTCOME_ENV, raising=False)

    d = {"hook_event_name": "Stop", "session_id": "s1", "last_assistant_message": BUILD_RECEIPT}
    assert sp.defer(d, __file__) is True
    assert len(sp.spawned) == 1


def test_policy_replay_more_returns_unabridged_reply_after_condensed_script():
    event = {
        "hook_event_name": "Stop",
        "last_assistant_message": DEEP_EXPLANATION,
        "_spoken_script": "I reworked the voice pipeline so routine updates stay brief and explanations play in full.",
    }
    repeat, more = policy_job.replay_text(event, event["_spoken_script"])
    assert repeat == event["_spoken_script"]
    assert "Why routine replies say too much" in more


def test_codex_hook_runs_origin_shaper_before_forward(sp, monkeypatch):
    shaped_seen = []
    monkeypatch.setattr(codex_hook, "speak", sp)
    monkeypatch.setitem(sp.routing.settings, "voice_shaper", "adaptive")
    monkeypatch.setenv(sp.DEFER_ENV, "1")
    monkeypatch.setattr(
        sp,
        "read_event",
        lambda: {"hook_event_name": "Stop", "session_id": "c1", "last_assistant_message": "Short clean answer."},
    )
    monkeypatch.setattr(sp, "_quiet", lambda *a, **kw: False)
    monkeypatch.setattr(
        sp,
        "forward_if_owned_elsewhere",
        lambda d, source=None: shaped_seen.append((source, d.get("_spoken_script"))) or True,
    )
    codex_hook.main()
    assert shaped_seen == [("codex", "Short clean answer.")]


def test_codex_cli_invocation_uses_ephemeral_read_only_and_guard_env(monkeypatch):
    captured = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(argv, 0, "Build 35 is installed and all tests passed.", "")

    monkeypatch.setattr(spoken_script, "_find_cli", lambda name: "/usr/bin/codex" if name == "codex" else None)
    monkeypatch.setattr(spoken_script.subprocess, "run", fake_run)

    out = spoken_script.shape_reply(
        BUILD_RECEIPT,
        settings={"voice_shaper": "adaptive", "summary": "claude", "voice_shaper_backend": "codex"},
    )
    assert out == "Build 35 is installed and all tests passed."
    argv = captured["argv"]
    assert "--ephemeral" in argv
    assert "--ignore-user-config" in argv
    assert "-s" in argv and argv[argv.index("-s") + 1] == "read-only"
    assert captured["kwargs"]["env"][spoken_script.GUARD_ENV] == "1"
