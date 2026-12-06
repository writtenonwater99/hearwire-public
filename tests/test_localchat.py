import io
import json
import urllib.error

import localchat
import talkback


def test_a_three_turn_chat_keeps_context_and_speaks_each_answer(tmp_path):
    db = tmp_path / "chat.sqlite"
    seen, spoken = [], []

    def ask(model, chat):
        seen.append((model, [m["role"] for m in chat], chat[-1]["content"]))
        return f"<think>hmm</think>Answer {len(seen)}."
    tid = localchat.create("qwen3:8b", "p1", title="Plan  the\nweek", path=db)
    assert localchat.ID.fullmatch(tid) and localchat.thread(tid, db)["title"] == "Plan the week"
    for n, question in enumerate(["one", "two", "three"], 1):
        assert localchat.reply(tid, question, db, ask=ask, speak=spoken.append) == (True, f"Answer {n}.")
    assert seen[-1] == ("qwen3:8b", ["system", "user", "assistant", "user", "assistant", "user"], "three")
    assert [s["text"] for s in spoken] == ["Answer 1.", "Answer 2.", "Answer 3."]
    assert spoken[0]["thread"] == tid and spoken[0]["source"] == "local"
    assert [m["text"] for m in localchat.messages(tid, 2, db)] == ["three", "Answer 3."]
    assert [m["text"] for m in localchat.messages(tid, 30, db)] == ["one", "Answer 1.", "two", "Answer 2.", "three", "Answer 3."]


def test_context_keeps_the_newest_whole_exchanges():
    turns = [dict(role=r, content=c * 100) for r, c in
             [("user", "a"), ("assistant", "b"), ("user", "c"), ("assistant", "d"), ("user", "e")]]
    kept = localchat.fit(turns, 350)
    assert [t["content"][0] for t in kept] == ["c", "d", "e"]          # never starts on an answer
    assert [t["content"][0] for t in localchat.fit(turns, 10)] == ["e"]   # the question always stays


def test_overflow_retries_once_then_reports_context_limit(tmp_path):
    db = tmp_path / "chat.sqlite"
    tid = localchat.create("qwen3:4b", path=db)
    calls = []

    def full(model, chat):
        calls.append(len(chat))
        raise urllib.error.HTTPError("u", 400, "context", {}, io.BytesIO())
    assert localchat.reply(tid, "hi", db, ask=full) == (False, "context_limit")
    assert len(calls) == 2
    assert localchat.messages(tid, 10, db) == []          # a failed question is not history


def test_restart_marks_unanswered_questions_interrupted(tmp_path):
    db = tmp_path / "chat.sqlite"
    tid = localchat.create("m", path=db)
    with localchat.connect(db) as con:
        con.execute("INSERT INTO turns (thread, role, text, status, at) VALUES (?,?,?,?,?)", (tid, "user", "q", "pending", 0))
    localchat.recover(db)
    with localchat.connect(db) as con:
        assert con.execute("SELECT status FROM turns").fetchone()[0] == "interrupted"


def test_tell_and_read_reach_a_local_chat(tmp_path, monkeypatch):
    db = tmp_path / "chat.sqlite"
    monkeypatch.setattr(localchat, "DB", db)
    tid = localchat.create("qwen3:8b", title="Chat")
    submitted = []
    monkeypatch.setattr(localchat, "worker", lambda speak: type("W", (), {"submit": lambda self, t, x: submitted.append((t, x))})())
    result = talkback.deliver(dict(thread=tid, t3=True, text="how are you", via="voice"))
    assert result == talkback.DeliveryResult("delivered")
    assert submitted == [(tid, "how are you")]                 # no [voice] tag for the model
    assert talkback.deliver(dict(thread="local:000000000000", t3=True, text="x")).status == "failed"
    ok, data = talkback.read_thread(dict(thread=tid, t3=True))
    assert ok and data["title"] == "Chat" and data["messages"] == []


def test_start_a_local_chat_from_the_phone(tmp_path, monkeypatch):
    import catalog
    monkeypatch.setattr(localchat, "DB", tmp_path / "chat.sqlite")
    monkeypatch.setattr(catalog, "ollama_models", lambda: [dict(id="qwen3:8b")])
    submitted = []
    monkeypatch.setattr(localchat, "worker", lambda speak: type("W", (), {"submit": lambda self, t, x: submitted.append((t, x))})())
    ok, data = talkback.start_thread(dict(project="chat", instance="local", model="qwen3:8b", message=" Hello there "))
    assert ok and localchat.ID.fullmatch(data["thread"]) and submitted == [(data["thread"], "Hello there")]
    assert talkback.start_thread(dict(project="chat", instance="local", model="llama9", message="x"))[0] is False


def test_speak_reply_feeds_the_hook_path(monkeypatch):
    runs = []
    monkeypatch.setattr(talkback.subprocess, "run", lambda argv, input=None, env=None, **k: runs.append((argv, input, env)))
    monkeypatch.setenv("HEARWIRE_FROM_RELAY", "1")
    assert talkback.speak_reply(dict(thread="local:abc123abc123", title="Chat", text="Hi.", source="local"))
    argv, payload, env = runs[0]
    event = json.loads(payload)
    assert argv[-1].endswith("speak.py") and event["hook_event_name"] == "Stop"
    assert event["_thread"] == "local:abc123abc123" and event["session_id"] == "local-abc123abc123"
    assert event["last_assistant_message"] == "Hi." and event["_source"] == "local"
    assert "HEARWIRE_FROM_RELAY" not in env and env["HEARWIRE_DEFERRED"] == "1"
