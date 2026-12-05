from urllib.parse import urlencode

import pytest

import rich_cards as rc
from test_rich_cards import api, THREAD


def test_legacy_bound_sessions_and_private_tool_inputs_stay_out_of_conversation(api):
    session = dict(thread=THREAD, title="Shared title", agent="codex")
    dest = dict(origin="desk", thread=THREAD)
    thread = "thread?" + urlencode(dest)
    assert api("POST", "relay/session", session, "relay")[0] == 200
    assert api("POST", "tell", dict(dest, text="Legacy owner input", via="text", confirmed=True))[0] == 202
    assert api("POST", "relay/speak", dict(thread=THREAD, text="Legacy speech"), "relay")[0] == 200
    assert api("GET", thread)[1]["messages"] == []
    assert api("POST", "relay/session", session, "relay", **{"X-Hearwire-Conversation": "1"})[0] == 200
    wrong_role = dict(thread=THREAD, id="spoof", content=dict(type="text", role="user", text="invented"))
    assert api("POST", "relay/cards", wrong_role, "relay")[0] == 400
    assert api("POST", "relay/speak", dict(thread=THREAD, secret="canary", text="do not retain"), "relay")[0] == 400
    assert api("POST", "relay/speak", dict(thread=THREAD, text="different origin"), "relay2")[0] != 200
    assert api("GET", thread)[1]["messages"] == []
    assert api("POST", "tell", dict(dest, text="Real owner input", via="text", confirmed=True))[0] == 202
    assert [m["text"] for m in api("GET", thread)[1]["messages"]] == ["Real owner input"]


def test_managed_transcript_idempotence_retention_and_bounds(tmp_path, monkeypatch):
    cards = rc.Cards(tmp_path, lambda *_: None)
    now = 100000
    monkeypatch.setattr(rc.time, "time", lambda: now)
    monkeypatch.setattr(rc, "MAX_THREAD_TEXT", 2)
    monkeypatch.setattr(rc, "MAX_TEXT_ROWS", 3)
    with cards.transaction() as db:
        for origin, texts in (("one", ["first", "second", "third"]), ("two", ["fourth", "fifth"])):
            for i, text in enumerate(texts):
                rc.record_message(db, origin, THREAD, "msg-" + str(i), "assistant", text)
        rc.record_message(db, "one", THREAD, "msg-2", "assistant", "third")
        with pytest.raises(rc.CardError, match="id_conflict"):
            rc.record_message(db, "one", THREAD, "msg-2", "user", "altered")
        with pytest.raises(rc.CardError):
            rc.record_message(db, "one", THREAD, "msg-secret", "secret", "private tool data")
        assert [r[0] for r in db.execute("SELECT text FROM conversation_messages ORDER BY rowid")] == [
            "third", "fourth", "fifth"]
    now += rc.TEXT_TTL
    with cards.transaction() as db:
        assert db.execute("SELECT count(*) FROM conversation_messages").fetchone()[0] == 0
