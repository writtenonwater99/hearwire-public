from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import sqlite3
import threading
import time
from unittest.mock import Mock
import urllib.error
import urllib.request

import hub
import hub_store as store
import inbox_t3
import smart_router
import thinking_opening

NOW = 1_800_000_000.0


def _stamp(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _make_t3_db(root, thread="t1", *, user_msgs=(), reasoning=None):
    db = root / "statev2.sqlite"
    con = sqlite3.connect(db)
    now = time.time()
    con.executescript("""
        CREATE TABLE projection_projects(project_id TEXT PRIMARY KEY, title TEXT);
        INSERT INTO projection_projects VALUES ('p', 'Hearwire');
        CREATE TABLE orchestration_v2_projection_threads (
            thread_id TEXT PRIMARY KEY, project_id, title, provider_instance_id, default_provider,
            updated_at TEXT, archived_at, deleted_at, payload_json);
        CREATE TABLE orchestration_v2_projection_runs (
            run_id TEXT PRIMARY KEY, thread_id, ordinal INTEGER, status, requested_at, completed_at, payload_json);
        CREATE TABLE orchestration_v2_projection_runtime_requests (
            runtime_request_id TEXT PRIMARY KEY, thread_id, status, created_at);
        CREATE TABLE orchestration_v2_projection_provider_threads(provider_thread_id, thread_id, driver, payload_json);
        CREATE TABLE orchestration_v2_projection_run_attempts(run_id, thread_id, attempt_ordinal, attempt_id, provider_thread_id);
        CREATE TABLE orchestration_v2_projection_provider_turns(provider_thread_id, provider_turn_id, thread_id, run_attempt_id, ordinal);
        CREATE TABLE orchestration_v2_projection_turn_items(
            ordinal INTEGER PRIMARY KEY, thread_id, run_id, node_id, provider_thread_id, provider_turn_id,
            parent_item_id, type, status, updated_at, payload_json);
        CREATE TABLE orchestration_v2_projection_messages(
            message_id TEXT PRIMARY KEY, thread_id, run_id, node_id, role, streaming, created_at, updated_at, payload_json);
    """)
    con.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?, 'p', 'Caption bug', 'claudeAgent', 'claudeAgent', ?, NULL, NULL, ?)",
        (thread, _stamp(now), json.dumps(dict(createdBy="user", creationSource="web"))),
    )
    con.execute(
        "INSERT INTO orchestration_v2_projection_runs VALUES ('r1', ?, 1, 'running', ?, NULL, ?)",
        (thread, _stamp(now - 4), json.dumps(dict(startedAt=_stamp(now - 1)))),
    )
    con.execute(
        "INSERT INTO orchestration_v2_projection_provider_threads VALUES ('pt1', ?, 'claudeAgent', ?)",
        (thread, json.dumps({"nativeThreadRef": {"nativeId": "native-" + thread}})),
    )
    con.execute("INSERT INTO orchestration_v2_projection_run_attempts VALUES ('r1', ?, 1, 'a1', 'pt1')", (thread,))
    con.execute("INSERT INTO orchestration_v2_projection_provider_turns VALUES ('pt1', 'turn1', ?, 'a1', 1)", (thread,))
    for idx, (mid, payload) in enumerate(user_msgs):
        ts = _stamp(now - 3 + idx * 0.1)
        con.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, 'r1', 'n0', 'user', 0, ?, ?, ?)",
            (mid, thread, ts, ts, json.dumps(payload)),
        )
    if reasoning is not None:
        r_text, r_status, r_streaming = reasoning
        con.execute(
            "INSERT INTO orchestration_v2_projection_turn_items VALUES (NULL, ?, 'r1', 'n1', 'pt1', 'turn1', NULL, 'reasoning', ?, ?, ?)",
            (thread, r_status, _stamp(now - 0.2), json.dumps(dict(startedAt=_stamp(now - 1), streaming=r_streaming, text=r_text))),
        )
    con.commit()
    return db, con, now


@contextmanager
def _running_hub(h):
    with hub.HubServer(("127.0.0.1", 0), hub.Handler) as server:
        server.hub = h
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            yield server.server_address[1]
        finally:
            h.stop.set()
            server.shutdown()
            t.join(timeout=2)


def _http_json(port, method, path, body=None, token=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def _session(thread, title, *, agent="antigravity", origin="laptop", at=NOW - 600, project=None, **extra):
    row = dict(
        origin=origin,
        origin_name={"laptop": "Windows laptop", "mac": "MacBook", "hub": "Hub"}.get(origin, origin),
        thread=thread,
        title=title,
        agent=agent,
        at=at,
        t3=True,
        online=True,
        **extra,
    )
    if project:
        row["project"] = project
    return row


def test_filters_internal_untitled_and_subagent_sessions():
    sessions = [
        _session("hearwire-0123456789abcdef012", "", agent="claude", origin="hub", at=NOW - 20),
        _session("mcp:launch:0123456789abcdef0123456789abcdef", "Package the desktop demo", agent="codex", origin="mac", at=NOW - 10),
        _session("t-voice", "Sample Voice Improvements", at=NOW - 900),
    ]
    res = smart_router.suggest("Add a 2.5 second cooldown bar", sessions, now=NOW, allow_llm=False)
    assert res["verdict"] == "send"
    assert res["candidates"][0]["thread"] == "t-voice"
    assert res["smart_reason"] == "only_live_thread"


def test_natural_language_thread_addressing_without_misparsing_normal_clauses():
    sessions = [
        _session("t-voice", "Sample Voice Improvements", at=NOW - 200),
        _session("t-site", "Sample Site Redesign", project="sample-site", at=NOW - 3600),
    ]
    res = smart_router.suggest("On the sample site thread, check the broken footer links", sessions, now=NOW, allow_llm=False)
    assert res["verdict"] == "send"
    assert res["candidates"][0]["thread"] == "t-site"
    assert res["message"] == "check the broken footer links"

    res2 = smart_router.suggest(
        "For the voice cooldown bar, make it 2.5 seconds",
        sessions,
        now=NOW,
        allow_llm=False,
    )
    assert res2["verdict"] == "send"
    assert res2["candidates"][0]["thread"] == "t-voice"


def test_active_conversation_continuity_past_two_minute_cliff(tmp_path):
    store.initialize(tmp_path)
    (tmp_path / "talkback.jsonl").write_text(
        json.dumps(
            dict(
                id="a" * 32,
                kind="sent",
                mic="mac",
                to="laptop",
                thread="t-voice",
                text="testing mac voice",
                logged=NOW - 480,
            )
        )
        + "\n",
        encoding="utf-8",
    )
    sessions = [
        _session("t-voice", "Fix Background Voice Playback", at=NOW - 480),
        _session("t-biz", "Plan a Workshop", at=NOW - 5600),
        _session("t-patent", "Patent Expiration Calendar", origin="hub", at=NOW - 8400),
    ]
    res = smart_router.suggest(
        "Okay, once you're done saying something, it should auto send within 2 to 3 seconds",
        sessions,
        now=NOW,
        root=tmp_path,
        mic_device="mac",
        allow_llm=False,
    )
    assert res["verdict"] == "send"
    assert res["candidates"][0]["thread"] == "t-voice"


def test_topic_match_and_llm_semantic_tie_breaker():
    sessions = [
        _session("t-voice", "Sample Voice Improvements", at=NOW - 4000),
        _session("t-patent", "Patent Expiration Calendar", project="calendar", origin="hub", at=NOW - 5000),
        _session("t-yt", "Library Channel Schedule", origin="hub", at=NOW - 6000),
    ]
    direct = smart_router.suggest(
        "Check the patent expiration timeline and generic pricing tiers",
        sessions,
        now=NOW,
        allow_llm=False,
    )
    assert direct["verdict"] == "send"
    assert direct["candidates"][0]["thread"] == "t-patent"

    calls = []

    def fake_llm(_sys_prompt, user_prompt):
        calls.append(user_prompt)
        assert "Library Channel Schedule" in user_prompt
        return '{"choice": 3, "confidence": "high"}'

    sem = smart_router.suggest(
        "Brainstorm video hooks from our reading notes for subscriber retention",
        sessions,
        now=NOW,
        allow_llm=True,
        llm_runner=fake_llm,
    )
    assert len(calls) == 1
    assert sem["verdict"] == "send"
    assert sem["candidates"][0]["thread"] == "t-yt"
    assert sem["smart_reason"] == "llm_high"


def test_genuinely_ambiguous_threads_ask_instead_of_guessing():
    sessions = [
        _session("t-a", "Backend API Refactor", at=NOW - 2400),
        _session("t-b", "Frontend Dashboard Polish", at=NOW - 2450),
    ]
    res = smart_router.suggest(
        "Did the build finish cleanly?",
        sessions,
        now=NOW,
        allow_llm=True,
        llm_runner=lambda _s, _u: '{"choice": 0, "confidence": "low"}',
    )
    assert res["verdict"] == "ask"
    assert {c["thread"] for c in res["candidates"]} == {"t-a", "t-b"}


def test_hub_smart_router_and_2_5s_cooldown_over_http(tmp_path):
    verification = Mock()
    verification.status.return_value = {"enrolled": False}
    h = hub.Hub(
        tmp_path,
        render_phone=False,
        verification=verification,
        auto_send_voice=True,
        voice_cooldown_seconds=2.5,
        voice_router="deterministic",
    )
    token = "01" * 16
    store.write(
        tmp_path / "tokens.json",
        json.dumps(
            {
                hashlib.sha256(token.encode("ascii")).hexdigest(): {
                    "name": "desk-app",
                    "device": "desk",
                    "form": "desktop",
                    "control_only": True,
                    "created": "2026-11-29",
                }
            }
        ),
    )
    store.register(tmp_path, "desk", "Desk", "macos", "desktop", "ssh")
    rows = [
        _session("t-voice", "Sample Voice Improvements", origin="desk", at=time.time() - 400),
        _session("t-other", "Patent Expiration Calendar", origin="desk", at=time.time() - 7200),
    ]
    store.write(tmp_path / "sessions.jsonl", "\n".join(map(json.dumps, rows)) + "\n")

    with _running_hub(h) as port:
        status, state_body = _http_json(port, "GET", "/v1/state", token=token)
        assert status == 200
        assert state_body["voice_cooldown_seconds"] == 2.5
        assert state_body["auto_send_voice"] is True

        status, routed = _http_json(
            port,
            "POST",
            "/v1/route",
            {
                "text": "Add a cooldown bar after speaking finishes",
                "via": "voice",
                "uncertain": False,
                "hint_origin": "desk",
                "hint_thread": "t-voice",
            },
            token=token,
        )
        assert status == 200
        assert routed["verdict"] == "send"
        assert routed["candidates"][0]["thread"] == "t-voice"
        assert routed["cooldown_seconds"] == 2.5
        assert routed["auto_send_voice"] is True
        assert routed["risky"] is False


def test_prompt_confirmation_prefers_purpose_or_scope_to_an_echo():
    for prompt, expected in (
        ("Add timestamps so I can see where the delay starts.", "The goal is to see where the delay starts."),
        ("Draft the reply, but don't send it.", "I won't send it."),
        ("Does the upload retry? Just explain it for now.", "I'll stick to an explanation."),
        ("[voice] Doing a voice test on the Mac.", None),
        ("Hello", None),
        ("The mic works on Mac but Windows is silent.", "I'll focus on why Windows is silent."),
        ("Before you change the installer, show me where pairing fails.", "I'll show you where pairing fails first."),
        ("Save then audit the app.", "I'll save first."),
        ("Review my notes first, then update the slides.", "I'll review your notes first."),
        ("Please don't change my schedule.", "I won't change your schedule."),
    ):
        assert thinking_opening.shape_prompt_confirmation(prompt, thread_title="Unrelated Project") == expected

    generic = [
        thinking_opening.shape_prompt_confirmation(prompt) for prompt in (
            "Open the Windows app.", "Check my mail.", "Update the desktop.",
        )
    ]
    assert len(set(generic)) == 3 and set(generic) <= set(thinking_opening._ACKS)
    for prompt in (
        "If I tell you to wait, don't send it.", "Only explain the first step, then fix it.",
        "Don't deploy it. Actually go ahead and deploy it.",
        "She wrote 'don't send it.'", "Please don't change my password.",
        "Don't send the recovery phrase BLUEBIRD-TEST-42.", "Do not enable audio so I can listen.",
    ):
        assert thinking_opening.shape_prompt_confirmation(prompt) in thinking_opening._ACKS


def test_prompt_confirmation_constraint_keeps_the_owner_of_the_action():
    assert thinking_opening.shape_prompt_confirmation("Don't change your plan.") == "I won't change my plan."
    assert thinking_opening.shape_prompt_confirmation("Please don't change my settings.") == "I won't change your settings."
    # An embedded actor cannot be re-voiced without swapping who does what.
    for prompt in ("Don't change the settings I use.", "Don't undo what you're testing."):
        assert thinking_opening.shape_prompt_confirmation(prompt) in thinking_opening._ACKS


def test_prompt_confirmation_never_voices_split_sensitive_identifiers():
    for prompt in ("Don't print the access_token value.", "Don't print the apiKey value.",
                   "Don't log the user_password field."):
        assert not thinking_opening.prompt_can_be_interpreted(prompt)
        assert thinking_opening.shape_prompt_confirmation(prompt) in thinking_opening._ACKS


def test_prompt_confirmation_defers_an_order_a_later_sentence_prohibits():
    assert thinking_opening.shape_prompt_confirmation(
        "Restart the hub first. Do not restart the hub.") in thinking_opening._ACKS
    assert thinking_opening.shape_prompt_confirmation(
        "Restart the hub first. Then check the logs.") == "I'll restart the hub first."


def test_inferred_goal_keeps_source_and_destination():
    source = "Please copy test into staging for the demo"
    assert thinking_opening.finalize_prompt_plan("The goal is to copy staging into test.", source_text=source) is None
    assert thinking_opening.finalize_prompt_plan(
        "The goal is to copy test into staging.", source_text=source) == "The goal is to copy test into staging."


def test_prompt_confirmation_model_understands_the_distinction_or_defers(monkeypatch):
    import io
    import spoken_script

    prompt = (
        "What I want to improve is the voice thats comes right after prompt. "
        "so the confirmation voice on thinking, rn it does feel like a repeat of what you prompted "
        "not that it understooed what i asked"
    )
    assert thinking_opening.shape_prompt_confirmation(prompt) in thinking_opening._ACKS
    # Leave the negative clause in this request to the agent; a word match alone
    # cannot establish which side of the comparison the person prefers.
    assert thinking_opening.finalize_prompt_plan(
        "The confirmation should repeat the prompt.", source_text=prompt
    ) is None
    prompt = "The confirmation sounds like a repeat. I want the prompt and its meaning to come through."
    monkeypatch.setattr(spoken_script, "_opening_local_endpoint", lambda: ("http://127.0.0.1/api/chat", "local"))
    expected = "The confirmation should tell you how I understood the prompt."
    def fake_request(url, *, data, timeout):
        messages = json.loads(data)["messages"]
        assert messages[-1]["content"] == prompt
        return io.BytesIO(json.dumps({"message": {"content": expected}}).encode())

    # Use the production bounded cache; isolate the result from other tests.
    from collections import OrderedDict
    monkeypatch.setattr(spoken_script, "_OPENING_LLM_CACHE", OrderedDict())
    monkeypatch.setattr(spoken_script.summary_backend, "local_request", fake_request)
    assert spoken_script.shape_dynamic_prompt_plan(prompt, force_llm=True) == expected
    for fabricated, source in (
        ("Got it, checking mail right now.", "check mail"),
        ("I'll verify the email account settings.", "check mail"),
        ("Your email needs compatibility checks.", "check email"),
        ("The headset is already paired correctly.", "My headset won't connect."),
        ("Your battery should last four days.", "Check how long my battery lasts."),
        ("The microphone should use Bluetooth.", "Check my microphone."),
        ("The CSV export should be in production.", "I want the CSV export in staging, not production."),
        ("The app needs to deploy during the demo.", "Don't deploy the app during the demo."),
    ):
        assert thinking_opening.finalize_prompt_plan(fabricated, source_text=source) is None

    # Record calls: an exception raised here would be swallowed by the model fallback.
    model_calls = []
    monkeypatch.setattr(spoken_script.summary_backend, "local_request",
                        lambda *args, **kwargs: model_calls.append((args, kwargs)))
    sensitive = "Use the wallet, but don't send the recovery phrase BLUEBIRD-TEST-42."
    assert spoken_script.shape_dynamic_prompt_plan(sensitive, force_llm=True) in thinking_opening._ACKS
    assert model_calls == []
    assert not any("BLUEBIRD" in str(key) for key in spoken_script._OPENING_LLM_CACHE)


def test_instant_prompt_confirmations_and_mid_run_voice_followups(tmp_path):
    db, con, now = _make_t3_db(
        tmp_path,
        user_msgs=[
            ("u1", dict(createdBy="user", creationSource="web", text="Fix Mac app voice switching clickability"))
        ],
        reasoning=None,
    )
    reader = inbox_t3.Reader(db)
    try:
        rows, issues = reader.poll()
        assert not issues and len(rows) == 1
        first_rev = rows[0]["revision"]
        # Within the 4.5s grace window, public_openings waits for real model commentary/thinking.
        assert reader.public_openings(["t1"], now) == {}
        # Once the grace window elapses with no reasoning yet, the faithful prompt confirmation fires.
        openings = reader.public_openings(["t1"], now + 5.0)
        assert openings["t1"]["revision"] == first_rev
        assert openings["t1"]["text"] in thinking_opening._ACKS
        assert not openings["t1"]["text"].lower().startswith("starting on")

        # A still-fresh opening for the previous request must not consume the
        # follow-up's chance to speak while both share the running provider turn.
        con.execute(
            "INSERT INTO orchestration_v2_projection_turn_items VALUES "
            "(NULL, 't1', 'r1', 'n1', 'pt1', 'turn1', NULL, 'reasoning', 'completed', ?, ?)",
            (_stamp(now), json.dumps(dict(startedAt=_stamp(now), streaming=False,
                                         text="I'll compare routing decisions across the two devices."))),
        )
        later = now + 3
        con.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?, 't1', 'r1', 'n1', 'user', 0, ?, ?, ?)",
            (
                "m-followup",
                _stamp(later),
                _stamp(later),
                json.dumps(
                    dict(
                        createdBy="agent",
                        creationSource="mcp",
                        text="[voice] How can it pick the thread auto too?",
                    )
                ),
            ),
        )
        con.commit()
        rows2, _ = reader.poll()
        assert rows2[0]["revision"] != first_rev
        assert abs(rows2[0]["phase_at"] - later) < 1.0
        assert reader.public_openings(["t1"], later + 0.5) == {}
        openings2 = reader.public_openings(["t1"], later + 5.0)
        assert openings2["t1"]["revision"] == rows2[0]["revision"]
        assert openings2["t1"]["text"] in thinking_opening._ACKS
        assert not openings2["t1"]["text"].lower().startswith("starting on")
    finally:
        reader.close()
        con.close()


def test_iso_activity_times_are_used_and_malformed_times_are_ignored(tmp_path):
    recent = [
        dict(origin="laptop", thread="audio", text="Numeric", at=NOW - 20),
        dict(origin="laptop", thread="audio", text="Latest", at=_stamp(NOW - 10)),
        dict(origin="laptop", thread="audio", text="Malformed", at="not a time"),
    ]
    sends = [
        dict(kind="sent", to="laptop", thread="audio", text="Valid", logged=_stamp(NOW - 5)),
        dict(kind="sent", to="laptop", thread="audio", text="Malformed", logged="NaN"),
    ]
    (tmp_path / "talkback.jsonl").write_text("\n".join(map(json.dumps, sends)) + "\n")
    spoken = smart_router.recent_spoken_by_thread(recent)[("laptop", "audio")]
    assert [(item["text"], item["at"]) for item in spoken] == [("Latest", NOW - 10), ("Numeric", NOW - 20)]
    assert [item["at"] for item in smart_router.owner_recent_sends(tmp_path)] == [NOW - 5]
    result = smart_router.suggest("continue", [
        _session("invalid", "Other", at="broken"),
        _session("audio", "Audio", at=_stamp(NOW - 100)),
    ], now=NOW, hub_recent=recent, root=tmp_path, allow_llm=False)
    assert result["verdict"] == "send"
