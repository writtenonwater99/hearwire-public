"""Pull-only talk-back and speech for bound MCP sessions."""
from contextlib import closing
import json
import os
import sqlite3
import time
import uuid

import hub_store as store
import hub_audit
import router_language
import talkback


INBOX_MAX = 256
MESSAGE_TTL = 3600


def _connect(root):
    # SQLite serializes claims against simultaneous microphone, tap and pull requests.
    path = root / "mcp-inbox.sqlite3"
    fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
    os.close(fd)
    db = sqlite3.connect(path)
    db.execute("PRAGMA secure_delete=ON")
    db.execute("""CREATE TABLE IF NOT EXISTS messages (
        id TEXT PRIMARY KEY, at REAL, origin TEXT, thread TEXT, text TEXT, via TEXT
    )""")
    return db


def _prune(db, now):
    db.execute("DELETE FROM messages WHERE at < ?", (now - MESSAGE_TTL,))


def _queue(root, origin, thread, text, via, device=None, *, conversation_db=None):
    key, now = uuid.uuid4().hex, time.time()
    with closing(_connect(root)) as db, db:
        if conversation_db is not None:
            # Both owner input and its inbox entry commit in one SQLite transaction.
            db.execute("ATTACH DATABASE ? AS transcript", (str(conversation_db),))
        db.execute("BEGIN IMMEDIATE")
        _prune(db, now)
        if db.execute("SELECT count(*) FROM messages").fetchone()[0] >= INBOX_MAX:
            return None
        db.execute("INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?)", (key, now, origin, thread, text, via))
        if conversation_db is not None and db.execute(
                "SELECT 1 FROM transcript.cooperative_sessions WHERE origin=? AND thread=?", (origin, thread)).fetchone():
            from rich_cards import record_message
            record_message(db, origin, thread, key, "user", text, at=now)
        if device:
            hub_audit.delivery(root, key, device, dict(origin=origin, thread=thread), text,
                               via="mcp", verdict="queued")
    return key


def pull(root, origin, thread):
    if not (root / "mcp-inbox.sqlite3").is_file():
        return {"messages": []}
    with closing(_connect(root)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        _prune(db, time.time())
        rows = db.execute(
            "SELECT id, at, text, via FROM messages WHERE origin=? AND thread=? ORDER BY at, id LIMIT 20",
            (origin, thread),
        ).fetchall()
        messages = []
        budget = 60 * 1024
        for key, at, text, via in rows:
            item = dict(id=key, at=store.iso(at), text=text, via=via)
            budget -= len(json.dumps(item, ensure_ascii=True)) + 2
            if budget < 0:
                break
            messages.append(item)
        db.executemany("DELETE FROM messages WHERE id=?", [(item["id"],) for item in messages])
    return {"messages": messages}


def tell(handler, target, obj):
    text = obj.get("text")
    if (not isinstance(text, str) or router_language.has_controls(text)
            or not 0 < len(text.strip()) <= talkback.TEXT_MAX):
        raise ValueError("expected text")
    text.encode("utf8")
    if target.get("managed"):
        import managed_sessions
        import rich_cards
        try:
            return managed_sessions.queue_text(handler, target, text.strip())
        except rich_cards.CardError as exc:
            return handler.reply({"code": exc.code}, exc.status)
    key = _queue(handler.hub.root, target["origin"], target["thread"], text.strip(),
                 "text" if obj.get("via") == "text" else "voice", device=handler.device,
                 conversation_db=handler.hub.cards.path if target.get("conversation") else None)
    if key is None:
        return handler.reply({"code": "busy", "error": "MCP inbox is full"}, 429)
    if target.get("conversation"):
        handler.hub.cards.changed(target["origin"], target["thread"], key)
    return handler.reply(dict(id=key, status="queued", detail="Waiting for the agent to call inbox",
                              target=talkback.label(target)), 202)


def speak(hub, origin, obj):
    thread, text, card = obj.get("thread"), obj.get("text"), obj.get("card")
    if (set(obj) - {"thread", "text", "card"} or not isinstance(thread, str)
            or not store.THREAD.fullmatch(thread) or not isinstance(text, str)
            or router_language.has_controls(text) or not text.strip() or len(text.encode("utf8")) > 16384
            or (card is not None and (not isinstance(card, str) or not store.GROUP_ID.fullmatch(card)))):
        raise ValueError("invalid speech request")
    target = next((s for s in hub.live_sessions() if (s["origin"], s["thread"]) == (origin, thread)), None)
    if not target:
        raise ValueError("session is unavailable")
    event = dict(version=1, kind="speak", text=text, agent=target.get("agent", "generic"),
                 project=target.get("title", ""), _mcp=True, _origin=origin, _thread=thread,
                 _reply_line=uuid.uuid4().hex)
    if card is not None:
        event["_mcp_card"] = card
    elif target.get("conversation"):
        from rich_cards import record_message
        with hub.cards.transaction() as db:
            if db.execute("SELECT 1 FROM cooperative_sessions WHERE origin=? AND thread=?", (origin, thread)).fetchone():
                record_message(db, origin, thread, event["_reply_line"], "assistant", text)
        hub.cards.changed(origin, thread, event["_reply_line"])
    queued = not hub.snapshot(False)["muted"]
    if queued:
        store.append_event(hub.root, event)
    return {"queued": queued}


def playback_metadata(event):
    """Version-1 events arriving from the relay can acknowledge completed speech."""
    if not os.environ.get("HEARWIRE_FROM_RELAY") or event.get("_mcp") is not True:
        return {}, {}
    origin, thread = event.get("_origin"), event.get("_thread")
    if not all(isinstance(value, str) and pattern.fullmatch(value)
               for value, pattern in ((origin, store.ID), (thread, store.THREAD))):
        return {}, {}
    line = event.get("_reply_line")
    if not isinstance(line, str) or not store.GROUP_ID.fullmatch(line):
        return {}, {}
    who = {"session": thread}
    meta = dict(reply_line=line, reply_origin=origin, reply_stage="final")
    card = event.get("_mcp_card")
    if isinstance(card, str) and store.GROUP_ID.fullmatch(card):
        meta["_mcp_card"] = card
    return who, meta
