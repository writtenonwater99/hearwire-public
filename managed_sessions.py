"""Hub-side inbox for an explicitly hosted, single-provider phone conversation."""
import base64
import hashlib
import hmac
import json
import re
import sqlite3
import time
import uuid

import hub_audit
import managed_voice
import rich_cards as rc
import talkback

LEASE = 25
PROOF = re.compile(r"[a-zA-Z0-9_-]{43}")
ITEM = re.compile(r"[a-f0-9]{32}")


def tables(db):
    managed_voice.schema(db)
    db.execute("""CREATE TABLE IF NOT EXISTS managed_sessions (
        origin TEXT, thread TEXT, proof TEXT, until REAL, claim TEXT, last TEXT,
        last_digest TEXT, PRIMARY KEY(origin,thread))""")
    if "last_digest" not in {r[1] for r in db.execute("PRAGMA table_info(managed_sessions)")}:
        db.execute("ALTER TABLE managed_sessions ADD COLUMN last_digest TEXT")
    db.execute("""CREATE TABLE IF NOT EXISTS managed_inputs (
        id TEXT PRIMARY KEY, origin TEXT, thread TEXT, text TEXT, at REAL)""")
    db.execute("DELETE FROM managed_inputs WHERE at < ?", (time.time() - rc.DAY,))
    db.execute("""DELETE FROM managed_sessions WHERE until < ? AND NOT EXISTS(
        SELECT 1 FROM sessions s WHERE s.origin=managed_sessions.origin AND s.thread=managed_sessions.thread)""",
               (time.time() - rc.DAY,))


def queue_text(handler, target, text):
    cards = handler.hub.cards
    origin, thread = target["origin"], target["thread"]
    now, key = time.time(), uuid.uuid4().hex
    with cards.transaction() as db:
        row = db.execute("SELECT until FROM managed_sessions WHERE origin=? AND thread=?", (origin, thread)).fetchone()
        rc.require(row and row["until"] > now, 409, "receiver_unavailable")
        rc.require(db.execute("SELECT count(*) FROM managed_inputs").fetchone()[0] < 256, 429, "capacity")
        db.execute("INSERT INTO managed_inputs VALUES(?,?,?,?,?)", (key, origin, thread, text, now))
        rc.record_message(db, origin, thread, "managed-user-" + key, "user", text, at=now)
        hub_audit.delivery(handler.hub.root, key, handler.device, target, text, via="mcp", verdict="queued")
    cards.changed(origin, thread, key)
    return handler.reply(dict(id=key, status="queued", target=talkback.label(target)), 202)


def request(handler, origin, obj):
    cards = handler.hub.cards
    op = obj.get("op")
    required = {"open": ("agent","title"), "next": (), "finish": ("id","text","outcome"), "close": ()}
    rc.require(isinstance(op, str) and op in required)
    fields = ("op", "thread", "proof", *required[op])
    rc.keys(obj, fields, fields)
    thread = rc.ident(obj["thread"], rc.SYNTHETIC)
    proof = hashlib.sha256(rc.ident(obj["proof"], PROOF).encode()).hexdigest()
    key = (origin, thread)
    now = time.time()
    changed = None
    drain_speech = False
    authority = getattr(handler, "conversation_authority", None)
    if authority and op == "open":
        rc.require(not any(s.get("origin") == origin and s.get("thread") == thread
                           for s in rc.store.sessions(handler.hub.root)), 403, "forbidden")
    with cards.transaction() as db:
        rc.check_thread(db, authority, origin, thread, create=op == "open")
        row = db.execute("SELECT * FROM managed_sessions WHERE origin=? AND thread=?", key).fetchone()
        if not row:
            rc.require(op == "open", 404, "unknown_session")
            rc.require(not db.execute("SELECT 1 FROM sessions WHERE origin=? AND thread=?", key).fetchone(),
                       409, "id_conflict")
            rc.require(db.execute("SELECT count(*) FROM sessions").fetchone()[0] < rc.MAX_SESSIONS, 429, "capacity")
            db.execute("INSERT INTO managed_sessions(origin,thread,proof,until) VALUES(?,?,?,0)", (*key, proof))
        else:
            rc.require(hmac.compare_digest(row["proof"], proof), 403, "forbidden")
        if op == "open":
            rc.require(obj["agent"] in ("codex","claude"))
            title = rc.string(obj["title"], 120)
            db.execute("INSERT OR REPLACE INTO sessions VALUES(?,?,?,?,?)", (*key, title, obj["agent"], now))
            if not row or row["until"] <= now:
                changed = thread[4:]
        if op in ("open", "next"):
            # Recheck decoder availability without advertising photo support for text-only installs.
            try:
                rc.image_decoder()
            except rc.CardError:
                db.execute("DELETE FROM photo_receivers WHERE origin=? AND thread=?", key)
            else:
                from t3_media import MAX_PHOTOS
                db.execute("INSERT OR REPLACE INTO photo_receivers(origin,thread,proof,until,batch) VALUES(?,?,?,?,?)",
                           (*key, proof, now+LEASE, MAX_PHOTOS))
            db.execute("UPDATE managed_sessions SET until=? WHERE origin=? AND thread=?", (now+LEASE, *key))
        if op == "next":
            if row["claim"]:
                return {"status": "claimed", "id": row["claim"]}
            result = _take(db, cards, key, proof)
            changed = result.get("id")
        elif op == "finish":
            ident = rc.ident(obj["id"], ITEM)
            outcome = obj["outcome"]
            rc.require(outcome in ("replied", "unconfirmed"))
            rc.require(row["claim"] == ident or (not row["claim"] and row["last"] == ident), 409, "stale_turn")
            if row["last"] == ident and row["last_digest"] == "cleared":
                return {"status": "cleared"}
            digest = hashlib.sha256(json.dumps([outcome, obj["text"]], ensure_ascii=False).encode()).hexdigest()
            if row["last"] == ident:
                rc.require(digest == row["last_digest"], 409, "id_conflict")
                return {"status": "recorded"}
            if outcome == "replied":
                reply = obj["text"]
                rc.require(isinstance(reply, str) and reply.strip() and len(reply.encode("utf8")) <= 16384)
                if row["claim"] == ident:
                    rc.record_message(db, origin, thread, "managed-reply-" + ident, "assistant", reply)
                    managed_voice.stage(db, handler.hub.root, origin, thread, ident, reply, now)
                    drain_speech = True
            else:
                rc.require(obj["text"] == "")
            db.execute("UPDATE managed_sessions SET claim=NULL,last=?,last_digest=? WHERE origin=? AND thread=?", (ident, digest, *key))
            changed, result = ident, {"status": "recorded"}
        elif op == "close":
            db.execute("UPDATE managed_sessions SET until=0 WHERE origin=? AND thread=?", key)
            db.execute("DELETE FROM photo_receivers WHERE origin=? AND thread=?", key)
            if row["until"] > now:
                changed = thread[4:]
            result = {"status": "closed"}
        else:
            result = {"status": "ready", "claimed": row["claim"] if row else None}
            if row and row["last_digest"] == "cleared":
                result["cleared"] = row["last"]
    if changed:
        cards.changed(origin, thread, changed)
    if drain_speech:
        try:
            managed_voice.drain(handler.hub, limit=1)
        except (OSError, sqlite3.Error):
            pass  # The finish is committed. The hub tick drains the staged speech within a second.
    return result


def _take(db, cards, key, proof):
    candidate = db.execute(
        """SELECT id,at,0 AS photo FROM managed_inputs WHERE origin=? AND thread=?
        UNION ALL SELECT id,at,1 FROM cards WHERE origin=? AND thread=? AND state='photo_queued' AND request=?
        ORDER BY at,id LIMIT 1""", (*key, *key, proof)).fetchone()
    if not candidate:
        return {"status": "waiting"}
    ident = candidate["id"]
    if candidate["photo"]:
        row = db.execute("SELECT * FROM cards WHERE id=?", (ident,)).fetchone()
        block = json.loads(row["content"])
        text = block["caption"]
        images = [base64.b64encode(data).decode("ascii") for data in cards.photo_assets(db, row, block)]
        db.execute("UPDATE cards SET state='photo_taken' WHERE id=?", (ident,))
    else:
        text = db.execute("SELECT text FROM managed_inputs WHERE id=?", (ident,)).fetchone()[0]
        images = []
        db.execute("DELETE FROM managed_inputs WHERE id=?", (ident,))
    # This claim commits before the response. A dropped reply, process crash or
    # restart returns only the claim ID, never the same prompt a second time.
    db.execute("UPDATE managed_sessions SET claim=? WHERE origin=? AND thread=?", (ident, *key))
    return {"status": "turn", "id": ident, "text": text, "images": images}
