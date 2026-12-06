"""Bounded transactional outbox for the hub's append-only managed reply voice events."""
from contextlib import closing, contextmanager
import hashlib
import json
import os
import sqlite3
import time

import hub_store as store
from hub_retention import EVENT_GRACE_S
from router_language import strip_controls

TTL = EVENT_GRACE_S
MAX_PENDING = 256
SCAN_BYTES = 512 * 1024
# Another connection holds the ledger lock exclusively while it commits. Wait that out.
PRECHECK_WAIT_S = 1


def schema(db):
    oldest = time.time() - TTL
    db.execute("""CREATE TABLE IF NOT EXISTS managed_voice(
        line TEXT PRIMARY KEY, origin TEXT, thread TEXT, turn TEXT, at REAL,
        generation TEXT, dev TEXT, ino TEXT, offset INTEGER)""")
    db.execute("""CREATE TABLE IF NOT EXISTS managed_voice_state(
        line TEXT PRIMARY KEY, origin TEXT, thread TEXT, message TEXT, state TEXT,
        UNIQUE(origin,thread,message))""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS managed_voice_forget AFTER DELETE ON conversation_messages
        BEGIN DELETE FROM managed_voice_state WHERE origin=OLD.origin AND thread=OLD.thread AND message=OLD.id;
        END""")
    db.execute("""UPDATE managed_voice_state SET state='unconfirmed'
        WHERE line IN (SELECT line FROM managed_voice WHERE at <= ?)""", (oldest,))
    db.execute("DELETE FROM managed_voice WHERE at <= ?", (oldest,))


def generation(root):
    try:
        return (root / ".voice-generation").read_text(encoding="ascii")
    except FileNotFoundError:
        return ""


def stage(db, root, origin, thread, turn, text, now):
    from rich_cards import require

    if not strip_controls(text).strip():
        return
    line = hashlib.sha256(f"managed-voice\0{origin}\0{thread}\0{turn}".encode()).hexdigest()[:32]
    with store.locked(root):
        muted = (root / "muted").exists()
        epoch = generation(root)
    db.execute("INSERT INTO managed_voice_state VALUES(?,?,?,?,?)",
               (line, origin, thread, "managed-reply-" + turn, "muted" if muted else "pending"))
    if muted:
        return
    require(db.execute("SELECT count(*) FROM managed_voice").fetchone()[0] < MAX_PENDING, 503, "busy")
    db.execute("INSERT INTO managed_voice(line,origin,thread,turn,at,generation) VALUES(?,?,?,?,?,?)",
               (line, origin, thread, turn, now, epoch))


def _marker(line):
    return b'{"_managed_voice":"' + line.encode("ascii") + b'","_reply_line":"' + line.encode("ascii") + b'",'


def _seen(stream, row):
    """Return seen, missing, or uncertain. Only inspect bytes appended since the reservation."""
    info = os.fstat(stream.fileno())
    offset = row["offset"]
    if (str(info.st_dev), str(info.st_ino)) != (row["dev"], row["ino"]) or info.st_size < offset:
        return "uncertain"
    if info.st_size == offset:
        return "missing"
    marker = _marker(row["line"])
    stream.seek(offset)
    data = stream.read(min(info.st_size - offset, SCAN_BYTES))
    # A valid record ends in a newline. A crash after a short write may have
    # left the exact marker and a truncated body in the final fragment.
    for record in data.split(b"\n")[:-1]:
        if record.startswith(marker):
            try:
                event = json.loads(record)
            except (ValueError, RecursionError):
                continue
            if (event.get("kind") == "speak" and event.get("_spooled_at") == row["at"] and
                    event.get("_thread") == row["thread"] and event.get("_origin") == row["origin"]):
                return "seen"
    return "missing" if len(data) == info.st_size - offset else "uncertain"


def _append(stream, event):
    wire = json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
    store.write_event_record(stream, wire)
    os.fsync(stream.fileno())


def _reserve(cards, root):
    with cards.transaction() as db:
        row = db.execute("""SELECT * FROM managed_voice
            ORDER BY offset IS NULL,at,rowid LIMIT 1""").fetchone()
        if row is None:
            return None
        if row["offset"] is None:
            with store.locked(root):
                info = (root / "events.jsonl").stat()
                db.execute("UPDATE managed_voice SET dev=?,ino=?,offset=? WHERE line=?",
                           (str(info.st_dev), str(info.st_ino), info.st_size, row["line"]))
        return row["line"]


def drain(hub, limit=4):
    if not hub.cards.path.is_file():
        return
    with closing(sqlite3.connect(hub.cards.path.absolute().as_uri() + "?mode=ro", uri=True, timeout=PRECHECK_WAIT_S)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='managed_voice'").fetchone():
            return
        if not db.execute("SELECT 1 FROM managed_voice LIMIT 1").fetchone():
            return
    root = hub.root
    for _ in range(limit):
        # Commit the offset BEFORE appending. Concurrent drainers contend on the
        # same oldest row. Only one can hold its SQLite write transaction.
        line = _reserve(hub.cards, root)
        if line is None:
            return
        with hub.cards.transaction() as db:
            row = db.execute("""SELECT v.*,m.text,s.title,s.agent FROM managed_voice v
                LEFT JOIN conversation_messages m ON m.origin=v.origin AND m.thread=v.thread
                    AND m.id='managed-reply-' || v.turn
                LEFT JOIN sessions s ON s.origin=v.origin AND s.thread=v.thread
                WHERE v.line=?""", (line,)).fetchone()
            if row is None or row["offset"] is None:
                continue  # A clear, another drainer, or a rotation won.
            with store.locked(root):
                outcome = "suppressed"
                if (row["text"] and row["at"] > time.time()-TTL and not (root / "muted").exists()
                        and generation(root) == row["generation"]):
                    with store.open_event_append(root / "events.jsonl") as writer:
                        state = _seen(writer, row)
                        if state == "missing":
                            event = dict(_managed_voice=line, _reply_line=line, version=1, kind="speak",
                                         text=strip_controls(row["text"]), agent=row["agent"] or "generic",
                                         project=row["title"] or "", _mcp=True, _origin=row["origin"],
                                         _thread=row["thread"], _spooled_at=row["at"])
                            _append(writer, event)
                            outcome = "queued"
                        elif state == "seen":
                            os.fsync(writer.fileno())
                            outcome = "queued"
                        else:
                            outcome = "unconfirmed"
                    # An externally replaced/truncated spool cannot prove absence.
                    # Retire this intent without replay; the turn transcript survives.
                db.execute("DELETE FROM managed_voice WHERE line=?", (line,))
                db.execute("UPDATE managed_voice_state SET state=? WHERE line=?", (outcome, line))
        hub.cards.changed(row["origin"], row["thread"], row["turn"])


@contextmanager
def rotation_guard(root):
    """Use the same DB-then-spool lock order as a dispatcher before retiring a spool."""
    ledger = root / "rich" / "cards.sqlite"
    db = None
    try:
        if ledger.is_file():
            db = sqlite3.connect(ledger.absolute().as_uri() + "?mode=rw", uri=True, timeout=.25)
            db.row_factory = sqlite3.Row
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='managed_voice'").fetchone():
                db.execute("BEGIN IMMEDIATE")
    except (OSError, sqlite3.Error):
        if db is not None:
            db.close()
        db = None  # Retention wins over an unavailable ledger.
    try:
        yield db
    finally:
        if db is not None:
            db.close()


def before_rotation(db, path, now):
    """Settle or release durable reservations before discarding the old inode."""
    if db is None or not db.in_transaction:
        return
    with path.open("rb") as stream:
        for row in db.execute("SELECT * FROM managed_voice WHERE offset IS NOT NULL").fetchall():
            state = _seen(stream, row)
            if state == "missing" and row["at"] > now-TTL:
                db.execute("UPDATE managed_voice SET dev=NULL,ino=NULL,offset=NULL WHERE line=?", (row["line"],))
            else:
                db.execute("DELETE FROM managed_voice WHERE line=?", (row["line"],))
                db.execute("UPDATE managed_voice_state SET state=? WHERE line=?",
                           ("queued" if state == "seen" else "unconfirmed", row["line"]))
    db.commit()
