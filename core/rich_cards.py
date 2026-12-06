"""Owner-local rich thread sidecar. Relay credentials are SHA256(bearer) -> {"origin": id}."""
from contextlib import closing, contextmanager
from datetime import datetime
import base64
import hashlib
import io
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from urllib.parse import parse_qs, urlsplit

import hub_store as store
import device_scope
import hub_auth
import hub_audit
from hub_http import BodyError, read_bounded
import router_language
import talkback
from conversation_grants import check_thread

DAY = 86400
MIB = 1024 * 1024
IMAGE_LIMIT = 10 * MIB
PIXELS = 24_000_000
DECODER_SLOT = threading.BoundedSemaphore(1)
ASK_TTL = 300
MAX_CARDS = 4096
MAX_SESSIONS = 1024
TEXT_TTL = 3600
MAX_TEXT_ROWS = 1024
MAX_THREAD_TEXT = 128
SYNTHETIC = re.compile(r'mcp:[a-f0-9]{32}')


class CardError(ValueError):
    def __init__(self, status, code):
        super().__init__(code)
        self.status = status
        self.code = code


def require(condition, status=400, code="invalid_input"):
    if not condition:
        raise CardError(status, code)


def ident(value, pattern=store.ID):
    require(isinstance(value, str) and pattern.fullmatch(value))
    return value


def string(value, length):
    require(isinstance(value, str) and value.strip() and len(value) <= length
            and not router_language.has_controls(value.replace("\n", ""))
            and all(c.isprintable() or c == "\n" for c in value))
    return value.strip()


def keys(obj, allowed, required=()):
    require(isinstance(obj, dict) and set(obj) <= set(allowed) and set(required) <= set(obj))


def record_message(db, origin, thread, message_id, role, text, *, at=None):
    """Commit owner input or a final agent reply alongside the operation that establishes its authorship."""
    ident(origin)
    ident(thread, SYNTHETIC)
    ident(message_id)
    require(role in ("user", "assistant") and isinstance(text, str) and text.strip()
            and len(text.encode("utf8")) <= 16384)
    existing = db.execute("SELECT role,text FROM conversation_messages WHERE origin=? AND thread=? AND id=?",
                          (origin, thread, message_id)).fetchone()
    if existing:
        require(tuple(existing) == (role, text), 409, "id_conflict")
        return
    db.execute("INSERT INTO conversation_messages VALUES(?,?,?,?,?,?)",
               (origin, thread, message_id, role, text, time.time() if at is None else at))
    db.execute("""DELETE FROM conversation_messages WHERE rowid IN
        (SELECT rowid FROM conversation_messages WHERE origin=? AND thread=?
         ORDER BY at DESC,rowid DESC LIMIT -1 OFFSET ?)""", (origin, thread, MAX_THREAD_TEXT))
    db.execute("""DELETE FROM conversation_messages WHERE rowid IN
        (SELECT rowid FROM conversation_messages ORDER BY at DESC,rowid DESC LIMIT -1 OFFSET ?)""",
               (MAX_TEXT_ROWS,))


class EncodedImage(io.BytesIO):
    def write(self, data):
        require(self.tell() + len(data) <= IMAGE_LIMIT, 400, "image_too_large")
        return super().write(data)


def image_decoder():
    try:
        from PIL import Image, ImageOps
        return Image, ImageOps
    except ImportError:
        raise CardError(503, "image_decoder_unavailable") from None


def sanitize(raw, mime):
    require(mime in ("image/png", "image/jpeg") and 0 < len(raw) <= IMAGE_LIMIT)
    Image, ImageOps = image_decoder()
    fmt = "PNG" if mime == "image/png" else "JPEG"
    try:
        with Image.open(io.BytesIO(raw), formats=[fmt]) as im:
            w, h = im.size
            require(0 < w*h <= PIXELS and getattr(im, "n_frames", 1) == 1)
            im.verify()
        with Image.open(io.BytesIO(raw), formats=[fmt]) as im:
            oriented = ImageOps.exif_transpose(im)
            clean = oriented.convert("RGBA" if fmt == "PNG" else "RGB")
            clean.info.clear()
            out = EncodedImage()
            clean.save(out, format=fmt)
            require(out.tell() <= IMAGE_LIMIT)
            return out.getvalue(), clean.width, clean.height
    except Exception as exc:
        raise CardError(400, "invalid_image") from exc


class Cards:
    def __init__(self, root, emit):
        self.folder = root / "rich"
        self.path = self.folder / "cards.sqlite"
        self.emit = emit
        self.voice = os.environ.get("HEARWIRE_CARD_VOICE") == "1"
        self.capture = None
        self.ask_windows = {}
        self.voice_holds = {}

    def voice_confirmation(self, card, index, *, until=None):
        now = time.monotonic()
        self.voice_holds = {key: expires for key, expires in self.voice_holds.items() if expires > now}
        key = card, index
        if until is not None:
            self.voice_holds[key] = until
        return key in self.voice_holds

    @contextmanager
    def transaction(self, timeout=5):
        store.make_directory(self.folder)
        if os.name == "posix":
            self.folder.chmod(0o700)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        with closing(sqlite3.connect(self.path, timeout=timeout)) as db:
            db.row_factory = sqlite3.Row
            with db:
                db.execute("PRAGMA secure_delete=ON")
                db.execute("BEGIN IMMEDIATE")
                db.execute("""CREATE TABLE IF NOT EXISTS sessions
                    (origin TEXT, thread TEXT, title TEXT, agent TEXT, at REAL, PRIMARY KEY(origin,thread))""")
                db.execute("""CREATE TABLE IF NOT EXISTS cooperative_sessions
                    (origin TEXT, thread TEXT, PRIMARY KEY(origin,thread))""")
                db.execute("""CREATE TABLE IF NOT EXISTS conversation_owners
                    (origin TEXT, thread TEXT, grant_id TEXT, PRIMARY KEY(origin,thread))""")
                db.execute("""CREATE TABLE IF NOT EXISTS conversation_messages
                    (origin TEXT, thread TEXT, id TEXT, role TEXT, text TEXT, at REAL,
                     PRIMARY KEY(origin,thread,id))""")
                db.execute("CREATE INDEX IF NOT EXISTS conversation_expiry ON conversation_messages(at)")
                db.execute("""CREATE TABLE IF NOT EXISTS cards (id TEXT PRIMARY KEY, origin TEXT, thread TEXT,
                    anchor TEXT, content TEXT, state TEXT, choice INTEGER, at REAL, request TEXT)""")
                db.execute("""CREATE TABLE IF NOT EXISTS assets (id TEXT PRIMARY KEY, origin TEXT, thread TEXT,
                    mime TEXT, width INTEGER, height INTEGER, data BLOB, at REAL, card TEXT)""")
                db.execute("""CREATE TABLE IF NOT EXISTS photo_receivers (
                    origin TEXT, thread TEXT, proof TEXT, until REAL, PRIMARY KEY(origin,thread))""")
                if "batch" not in {r[1] for r in db.execute("PRAGMA table_info(photo_receivers)")}:
                    db.execute("ALTER TABLE photo_receivers ADD COLUMN batch INTEGER DEFAULT 1")
                from managed_sessions import tables
                tables(db)
                db.execute("DELETE FROM photo_receivers WHERE until<=?", (time.time(),))
                now = time.time()
                db.execute("DELETE FROM conversation_messages WHERE at<=?", (now-TEXT_TTL,))
                db.execute("DELETE FROM cards WHERE at<=?", (now-DAY,))
                db.execute("DELETE FROM assets WHERE at<=? OR (card IS NULL AND at<=?)", (now-DAY, now-300))
                db.execute("DELETE FROM sessions WHERE at<=?", (now-DAY,))
                db.execute("""DELETE FROM cooperative_sessions WHERE NOT EXISTS
                    (SELECT 1 FROM sessions s WHERE s.origin=cooperative_sessions.origin
                     AND s.thread=cooperative_sessions.thread)""")
                db.execute("""DELETE FROM conversation_owners WHERE NOT EXISTS
                    (SELECT 1 FROM sessions s WHERE s.origin=conversation_owners.origin
                     AND s.thread=conversation_owners.thread)""")
                db.execute("UPDATE cards SET state='expired' WHERE state='pending' AND at<=?", (now-ASK_TTL,))
                yield db

    @contextmanager
    def snapshot(self, timeout=0.25):
        """A read-only view for the playback-receipt path: no BEGIN IMMEDIATE, no schema writes.

        Expiry is applied in each query instead of by the sweep that transaction() runs."""
        uri = self.path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=timeout)) as db:
            db.row_factory = sqlite3.Row
            yield db

    def prune(self):
        if self.path.exists():
            try:
                with self.transaction(timeout=0):
                    pass
            except sqlite3.OperationalError:
                # Requests also enforce expiry. A busy database can be swept on the next tick.
                pass

    def register(self, origin, obj, *, conversation=False, authority=None):
        keys(obj, ("thread", "title", "agent"))
        thread = ident(obj.get("thread"), SYNTHETIC)
        title, agent = string(obj.get("title"), 160), string(obj.get("agent"), 80)
        with self.transaction() as db:
            check_thread(db, authority, origin, thread, create=True)
            require(not db.execute("SELECT 1 FROM managed_sessions WHERE origin=? AND thread=?", (origin, thread)).fetchone(),
                    409, "id_conflict")
            if not db.execute("SELECT 1 FROM sessions WHERE origin=? AND thread=?", (origin, thread)).fetchone():
                require(db.execute("SELECT count(*) FROM sessions").fetchone()[0] < MAX_SESSIONS, 429, "capacity")
            db.execute("INSERT OR REPLACE INTO sessions VALUES(?,?,?,?,?)", (origin, thread, title, agent, time.time()))
            if conversation:
                db.execute("INSERT OR IGNORE INTO cooperative_sessions VALUES(?,?)", (origin, thread))
            else:
                db.execute("DELETE FROM cooperative_sessions WHERE origin=? AND thread=?", (origin, thread))
        return {"ok": True}

    def sessions(self, native, *, readonly=False):
        if not self.path.exists():
            return native
        seen = {(s["origin"], s["thread"]) for s in native}
        now = time.time()
        with (self.snapshot() if readonly else self.transaction()) as db:
            return native + [dict(row, mcp=True) for row in db.execute(
                """SELECT s.*, CASE WHEN p.until>? THEN p.until END AS photo_until,
                          CASE WHEN p.until>? THEN p.batch END AS photo_batch,
                          c.thread IS NOT NULL AS conversation, m.thread IS NOT NULL AS managed, m.until AS managed_until,
                          m.claim IS NOT NULL AS managed_claimed
                   FROM sessions s LEFT JOIN photo_receivers p ON s.origin=p.origin AND s.thread=p.thread
                   LEFT JOIN cooperative_sessions c ON s.origin=c.origin AND s.thread=c.thread
                   LEFT JOIN managed_sessions m ON s.origin=m.origin AND s.thread=m.thread
                   WHERE s.at>? ORDER BY s.at DESC""", (now, now, now - DAY))
                             if (row["origin"], row["thread"]) not in seen]

    @staticmethod
    def registered(db, origin, thread):
        require(db.execute("SELECT 1 FROM sessions WHERE origin=? AND thread=?", (origin, thread)).fetchone(),
                404, "unknown_session")

    def upload(self, origin, thread, raw, mime, *, authority=None):
        thread = ident(thread, store.THREAD)
        require(DECODER_SLOT.acquire(blocking=False), 429, "busy")
        try:
            data, w, h = sanitize(raw, mime)
        finally:
            DECODER_SLOT.release()
        asset = uuid.uuid4().hex
        with self.transaction() as db:
            check_thread(db, authority, origin, thread)
            self.registered(db, origin, thread)
            size, count = db.execute("SELECT coalesce(sum(length(data)),0),count(*) FROM assets").fetchone()
            require(size + len(data) <= 256*MIB and count < MAX_CARDS, 429, "capacity")
            db.execute("INSERT INTO assets VALUES(?,?,?,?,?,?,?,?,NULL)",
                       (asset, origin, thread, mime, w, h, data, time.time()))
        return dict(asset=asset, width=w, height=h)

    def block(self, db, origin, thread, cid, b):
        require(isinstance(b, dict))
        kind = b.get("type")
        if kind == "ask":
            keys(b, ("type", "question", "options"))
            opts = b.get("options")
            require(isinstance(opts, list) and 2 <= len(opts) <= 8)
            opts = [string(o, 80) for o in opts]
            normalized = {normalize(o) for o in opts}
            require("" not in normalized and len(normalized) == len(opts))
            return dict(type=kind, question=string(b.get("question"), 500), options=opts)
        if kind == "image":
            keys(b, ("type", "asset", "alt", "width", "height"))
            asset = ident(b.get("asset"))
            row = db.execute("SELECT width,height,card FROM assets WHERE id=? AND origin=? AND thread=?",
                             (asset, origin, thread)).fetchone()
            require(row and row["card"] in (None, cid), 404, "unknown_asset")
            db.execute("UPDATE assets SET card=?, at=? WHERE id=? AND card IS NULL", (cid, time.time(), asset))
            return dict(type=kind, asset=asset, alt=string(b.get("alt", "Image"), 500),
                        width=row["width"], height=row["height"])
        if kind == "html":
            keys(b, ("type", "html"))
            html = b.get("html")
            require(isinstance(html, str) and html.strip() and len(html.encode("utf8")) <= 12000)
            return dict(type=kind, bytes=base64.b64encode(html.encode("utf8")).decode("ascii"))
        if kind == "link":
            return link_block(self.folder.parent, origin, thread, b)
        raise CardError(400, "unsupported_card")

    def publish(self, origin, obj, *, authority=None):
        keys(obj, ("thread", "id", "anchor", "content"))
        thread, cid = ident(obj.get("thread"), store.THREAD), ident(obj.get("id"))
        anchor = obj.get("anchor")
        if anchor is not None:
            anchor = string(anchor, 200)
        with self.transaction() as db:
            check_thread(db, authority, origin, thread)
            self.registered(db, origin, thread)
            old = db.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
            if old:
                require((origin, thread) == (old["origin"], old["thread"]), 409, "id_conflict")
            block = self.block(db, origin, thread, cid, obj.get("content"))
            if old:
                require(block == json.loads(old["content"]) and old["anchor"] == anchor, 409, "id_conflict")
                return state(old)
            require(db.execute("SELECT count(*) FROM cards").fetchone()[0] < MAX_CARDS, 429, "capacity")
            status = "pending" if block["type"] == "ask" else "published"
            db.execute("INSERT INTO cards VALUES(?,?,?,?,?,?,NULL,?,NULL)",
                       (cid, origin, thread, anchor, json.dumps(block), status, time.time()))
        self.changed(origin, thread, cid)
        return dict(id=cid, state=status)

    def changed(self, origin, thread, cid):
        self.emit("thread.changed", dict(origin=origin, thread=thread, id=cid))

    def lookup(self, cid, origin=None, *, authority=None, readonly=False):
        if readonly:
            # Playback receipts only read the ask; expiry matches transaction()'s sweep.
            require(self.path.exists(), 404, "unknown_card")
            now = time.time()
            with self.snapshot() as db:
                row = dict(self.row(db, cid, origin))
            require(row["at"] > now - DAY, 404, "unknown_card")
            if row["state"] == "pending" and row["at"] <= now - ASK_TTL:
                row["state"] = "expired"
            return row
        with self.transaction() as db:
            row = self.row(db, cid, origin)
            check_thread(db, authority, row["origin"], row["thread"])
            return dict(row)

    @staticmethod
    def row(db, cid, origin=None):
        row = db.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
        require(row and (origin is None or row["origin"] == origin), 404, "unknown_card")
        return row

    def resolve(self, cid, *, cancel_origin=None, index=None, request=None, capture=None, device=None, observed=None,
                authority=None):
        with self.transaction() as db:
            row = self.row(db, cid, cancel_origin)
            check_thread(db, authority, row["origin"], row["thread"])
            block = json.loads(row["content"])
            require(block["type"] == "ask")
            if snapshot := capture or observed:
                require((row["origin"], row["thread"], row["at"]) == snapshot, 409, "stale_card")
            if cancel_origin:
                if row["state"] == "cancelled":
                    return state(row)
                status = "cancelled"
            else:
                require(type(index) is int and 0 <= index < len(block["options"]))
                if request and row["request"] == request and row["choice"] == index:
                    return state(row)
                status = "answered"
            require(row["state"] == "pending", 409, "card_closed")
            db.execute("UPDATE cards SET state=?, choice=?, request=? WHERE id=?", (status, index, request, cid))
            result = state(self.row(db, cid))
            if status == "answered" and device:
                hub_audit.delivery(self.folder.parent, uuid.uuid4().hex, device, row, result["answer"],
                                   via="mcp_voice" if capture else "mcp_tap", verdict="card_answered")
        self.changed(row["origin"], row["thread"], cid)
        return result

    def history(self, origin, thread, pending=False):
        if not self.path.exists():
            return []
        with self.transaction() as db:
            return [dict(r) for r in db.execute(
                "SELECT * FROM cards WHERE origin=? AND thread=? ORDER BY at,id", (origin, thread))
                    if not pending or r["state"] == "pending"]

    def conversation(self, origin, thread, limit):
        # Read both kinds under the same snapshot. Limit in SQL before decoding any media.
        with self.transaction() as db:
            rows = db.execute("""SELECT id,at,content,state,choice,NULL AS role,NULL AS text,NULL AS speech FROM cards
                WHERE origin=? AND thread=? UNION ALL
                SELECT m.id,m.at,NULL,NULL,NULL,m.role,m.text,v.state FROM conversation_messages m
                LEFT JOIN managed_voice_state v ON (v.origin,v.thread,v.message)=(m.origin,m.thread,m.id)
                WHERE m.origin=? AND m.thread=?
                ORDER BY at DESC,id DESC LIMIT ?""", (origin, thread, origin, thread, limit)).fetchall()
        result = []
        for row in reversed(rows):
            if row["role"]:
                item = dict(id=row["id"], role=row["role"], text=row["text"], createdAt=store.iso(row["at"]))
                if row["speech"]:
                    item["speechDelivery"] = row["speech"]
            else:
                item = message(row)
            result.append(item)
        return result

    def queue_photo(self, origin, thread, attempt, photos, caption):
        """Commit the ordered assets and one message in the receiver's transaction."""
        require(DECODER_SLOT.acquire(blocking=False), 429, "busy")
        try:
            clean = [sanitize(raw, "image/jpeg") for raw in photos]
        finally:
            DECODER_SLOT.release()
        size = sum(len(data) for data, _, _ in clean)
        require(size <= 144 * 1024, 400, "image_too_large")
        cid = hashlib.sha256(f"photo/{origin}/{thread}/{attempt}".encode()).hexdigest()[:32]
        with self.transaction() as db:
            self.registered(db, origin, thread)
            old = db.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
            if old:
                require((old["origin"], old["thread"]) == (origin, thread) and old["state"] in ("photo_queued", "photo_taken"),
                        409, "id_conflict")
                content = json.loads(old["content"])
                require(content.get("caption") == caption and self.photo_assets(db, old, content) == [p[0] for p in clean],
                        409, "id_conflict")
                return {"ok": True, "status": old["state"]}
            receiver = db.execute("SELECT proof,batch FROM photo_receivers WHERE origin=? AND thread=?",
                                  (origin, thread)).fetchone()
            require(receiver, 409, "receiver_unavailable")
            require(len(clean) <= receiver["batch"], 409, "unsupported")
            require(db.execute("SELECT count(*) FROM cards").fetchone()[0] < MAX_CARDS, 429, "capacity")
            total = db.execute("SELECT coalesce(sum(length(data)),0) FROM assets").fetchone()[0]
            require(total + size <= 256*MIB, 429, "capacity")
            blocks = []
            now = time.time()
            for data, width, height in clean:
                asset = uuid.uuid4().hex
                blocks.append(dict(type="image", asset=asset, width=width, height=height, alt=f"Photo {len(blocks)+1}"))
                db.execute("INSERT INTO assets VALUES(?,?,?,?,?,?,?,?,?)",
                           (asset, origin, thread, "image/jpeg", width, height, data, now, cid))
            content = dict(blocks[0], caption=caption) if len(blocks) == 1 else dict(type="photos", blocks=blocks, caption=caption)
            db.execute("INSERT INTO cards VALUES(?,?,?,NULL,?,'photo_queued',NULL,?,?)",
                       (cid, origin, thread, json.dumps(content), now, receiver["proof"]))
        self.changed(origin, thread, cid)
        return {"ok": True, "status": "photo_queued"}

    @staticmethod
    def photo_assets(db, row, content):
        blobs = dict(db.execute("SELECT id,data FROM assets WHERE card=? AND origin=? AND thread=?",
                                (row["id"], row["origin"], row["thread"])))
        return [blobs[b["asset"]] for b in content.get("blocks", [content])]

    def receive_photo(self, origin, obj, batch=1, *, authority=None):
        keys(obj, ("thread", "proof", "until"), ("thread", "proof", "until"))
        thread = ident(obj["thread"], SYNTHETIC)
        proof = hashlib.sha256(ident(obj["proof"], re.compile(r"[A-Za-z0-9_-]{43}")).encode()).hexdigest()
        now, until = time.time(), obj["until"]
        require(type(until) in (float, int) and now < until <= now + DAY)
        with self.transaction() as db:
            check_thread(db, authority, origin, thread)
            self.registered(db, origin, thread)
            require(not db.execute("SELECT 1 FROM managed_sessions WHERE origin=? AND thread=?", (origin, thread)).fetchone(),
                    403, "forbidden")
            image_decoder()
            existing = db.execute("SELECT proof FROM photo_receivers WHERE origin=? AND thread=?", (origin, thread)).fetchone()
            require(not existing or existing[0] == proof, 403, "forbidden")
            db.execute("INSERT OR REPLACE INTO photo_receivers(origin,thread,proof,until,batch) VALUES(?,?,?,?,?)",
                       (origin, thread, proof, min(until, now+600), batch))
            row = db.execute("""SELECT * FROM cards WHERE origin=? AND thread=? AND request=? AND state='photo_queued'
                                ORDER BY at,id LIMIT 1""", (origin, thread, proof)).fetchone()
            if not row:
                return {"status": "waiting"}
            content = json.loads(row["content"])
            images = self.photo_assets(db, row, content)
            require(len(images) <= batch, 409, "unsupported")
            result = dict(id=row["id"], caption=content["caption"])
            encoded = [base64.b64encode(data).decode("ascii") for data in images]
            if len(encoded) == 1:
                result["image"] = encoded[0]
            else:
                result["images"] = encoded
            db.execute("UPDATE cards SET state='photo_taken' WHERE id=?", (row["id"],))
        self.changed(origin, thread, row["id"])
        return result

    def delete(self, origin, thread):
        with self.transaction() as db:
            for table in ("cards", "assets", "photo_receivers", "conversation_messages", "managed_inputs", "managed_voice"):
                db.execute(f"DELETE FROM {table} WHERE origin=? AND thread=?", (origin, thread))
            db.execute("""UPDATE managed_sessions SET last=coalesce(claim,last),last_digest='cleared',claim=NULL
                          WHERE origin=? AND thread=?""", (origin, thread))
        self.changed(origin, thread, None)
        return {"ok": True}

    def asset(self, asset, origin=None):
        with self.transaction() as db:
            row = db.execute("SELECT data,mime,origin FROM assets WHERE id=? AND card IS NOT NULL", (asset,)).fetchone()
            require(row, 404, "unknown_asset")
            require(origin is None or row["origin"] == origin, 403, "forbidden")
            return row["data"], row["mime"]


def state(row):
    result = dict(id=row["id"], state=row["state"])
    if row["choice"] is not None:
        result.update(index=row["choice"], answer=json.loads(row["content"])["options"][row["choice"]])
    return result


def message(row):
    block = json.loads(row["content"])
    if block["type"] == "ask":
        block.update(state=row["state"], expiresAt=store.iso(row["at"]+ASK_TTL))
        if row["choice"] is not None:
            block["index"] = row["choice"]
    if row["state"] in ("photo_queued", "photo_taken"):
        return dict(id=row["id"], role="user", createdAt=store.iso(row["at"]), text=block.pop("caption"), content=block.get("blocks", [block]))
    return dict(id=row["id"], role="assistant", createdAt=store.iso(row["at"]), content=[block],
                text=block.get("question") or block.get("alt") or block.get("label"))


def session_card(target, now=None):
    card = talkback.card(target, now)
    if target.get("mcp"):
        card.update(readable=True, route="mcp", rich_only=True)
        if target.get("managed"):
            active = (target.get("managed_until") or 0) > time.time()
            if target.get("managed_claimed"):
                state = "running" if active else "unconfirmed"
            else:
                state = "idle" if active else "offline"
            card.update(online=active, managedState=state)
        if (target.get("photo_until") or 0) > time.time():
            card["photoDelivery"] = "inbox"
            card["photoLimit"] = target.get("photo_batch") or 1
    return card


def projection(hub, target, native, limit):
    if target.get("mcp"):
        return hub.cards.conversation(target["origin"], target["thread"], limit)
    rows = hub.cards.history(target["origin"], target["thread"])
    if not rows:
        return native[-limit:]
    anchors = {m.get("id") for m in native if m.get("id")}
    entries = []
    anchored = {}
    for row in rows:
        item = message(row)
        if row["anchor"] in anchors:
            anchored.setdefault(row["anchor"], []).append(item)
        else:
            entries.append((row["at"], item))
    # Native T3 order is its turn-item ordinal. Timestamps can tie or move backwards.
    entries.sort(key=lambda e: e[0])
    index = 0
    out = []
    for m in native:
        stamp = m.get("createdAt") or m.get("at")
        try:
            at = float(stamp) if isinstance(stamp, (float, int)) else datetime.fromisoformat(stamp).timestamp()
        except (ValueError, TypeError, OverflowError):
            at = 0
        while index < len(entries) and entries[index][0] <= at:
            out.append(entries[index][1])
            index += 1
        out.append(m)
        out.extend(anchored.get(m.get("id"), []))
    out.extend(item for _, item in entries[index:])
    return out[-limit:]

def normalize(text):
    return " ".join(text.casefold().split()).rstrip(".!?").strip()


def option_index(text, options):
    word = normalize(text)
    numbers = "one two three four five six seven eight".split()
    matches = [i for i, opt in enumerate(options)
               if word in (normalize(opt), str(i+1), numbers[i], f"option {i+1}", "option "+numbers[i])]
    return matches[0] if word and len(matches) == 1 else None


def note_playback(hub, card_id, origin, thread, device):
    cards = hub.cards
    cards.capture = None
    if not cards.voice or not card_id:
        return
    at = None
    try:
        row = cards.lookup(ident(card_id), origin, readonly=True)
        if row["thread"] == thread and row["state"] == "pending":
            at = row["at"]
    except CardError:
        pass
    # A closed ask still consumes audio from its playback window.
    cards.capture = (card_id, origin, thread, at, uuid.uuid4().hex,
                     time.monotonic()+60, hub.reply_windows.generation, device)


def bind_window(cards, window):
    now = time.monotonic()
    cards.ask_windows = {k: v for k, v in cards.ask_windows.items() if v[0] > now}
    if cards.capture and window:
        cards.ask_windows[window["id"]] = (now + 75, cards.capture)


def for_upload(hub, device, window, explicit=None):
    with hub.lock:
        hub.changed()
        if window:
            require(explicit is None)
            capture = hub.cards.ask_windows.get(window, (None, None))[1]
            require(capture is None or capture[7] == device, 409, "window_unavailable")
            return capture
        if explicit is None:
            return None
        require(len(explicit) == 1)
        cid = ident(explicit[0])
        capture = hub.cards.capture
        require(capture and capture[0] == cid and capture[5] > time.monotonic()
                and capture[6] == hub.reply_windows.generation and capture[7] == device, 409, "stale_card")
        return capture


def voice_reply(handler, capture, transcript, verification, *, auto_send_voice):
    hub = handler.hub
    result = dict(talkback.suggest("", []), verdict="card_retry", verification=verification, card=capture[0])
    with hub.lock:
        hub.changed()
        try:
            require(hub.cards.capture == capture and capture[5] > time.monotonic()
                    and capture[6] == hub.reply_windows.generation and capture[7] == handler.device, 409, "stale_card")
            row = hub.cards.lookup(capture[0], capture[1])
            require(row["state"] == "pending" and row["at"] == capture[3], 409, "stale_card")
            content = json.loads(row["content"])
            options = content["options"]
            index = option_index(transcript, options)
            if index is not None:
                option = options[index]
                risky_question = not router_language.is_decline(option) and talkback.risky(content["question"])
                if (not auto_send_voice or verification == "borderline" or talkback.risky(transcript)
                        or talkback.risky(option) or risky_question):
                    hub.cards.voice_confirmation(capture[0], index, until=time.monotonic() + ASK_TTL)
                    result.update(risky=True, index=index)
                elif verification in ("off", "pass"):
                    hub.cards.resolve(capture[0], index=index, capture=capture[1:4], device=handler.device)
                    result.update(verdict="card_answered", index=index)
            if result["verdict"] == "card_retry":
                hub_audit.delivery(hub.root, uuid.uuid4().hex, handler.device, row, "",
                                   via="mcp_voice", verdict="card_retry")
        except CardError as exc:
            return handler.reply(dict(error=exc.code, code=exc.code), exc.status)
    return handler.reply(result)


def link_block(root, origin, thread, block):
    import mcp_preview
    keys(block, ("type", "kind", "label", "url"))
    require(block.get("kind") == "external", 400, "unsupported_link")
    hosts = os.environ.get("HEARWIRE_EXTERNAL_HOSTS", "").split(",")
    info = mcp_preview.classify_url(string(block.get("url"), 2048), allow_external=bool(any(h.strip() for h in hosts)),
                                    external_hosts=[h.strip() for h in hosts if h.strip()])
    require(info["kind"] == "external" and urlsplit(info["url"]).hostname in {h.strip() for h in hosts})
    return dict(type="link", kind="external", label=string(block.get("label", urlsplit(info["url"]).hostname), 253), url=info["url"])


def relay_origin(handler, *, conversation_route=False):
    header = handler.headers.get("Authorization", "")
    scheme, _, token = header.partition(" ")
    try:
        require(scheme.lower() == "bearer" and token, 401, "unauthorized")
        digest = hashlib.sha256(token.encode()).hexdigest()
        root = handler.hub.root
        handler.conversation_authority = None
        entry = hub_auth.match(store.token_registry(root / "rich-relays.json"), digest)
        if conversation_route and not entry:
            from conversation_grants import REGISTRY, GRANT
            entry = hub_auth.match(store.token_registry(root / REGISTRY), digest)
            if entry:
                handler.conversation_authority = (ident(entry.get("grant"), GRANT), digest[:12])
        require(entry and not hub_auth.match(store.token_registry(root / "tokens.json"), digest), 401, "unauthorized")
        return ident(entry["origin"])
    except (CardError, OSError, TypeError, ValueError, KeyError, RecursionError):
        hub_audit.note_preauth_refusal(handler)
        raise CardError(401, "unauthorized") from None


def query_value(query, name, pattern):
    require(len(query.get(name, [])) == 1)
    return ident(query[name][0], pattern)


def rich_body(h, limit=20000):
    require(h.headers.get("Content-Type", "").partition(";")[0].strip().lower() == "application/json",
            415, "unsupported_media")
    obj = json.loads(read_bounded(h, limit).decode("utf8"))
    require(isinstance(obj, dict))
    return obj


def relay_request(h, path, origin, query):
    import mcp_inbox
    cards = h.hub.cards
    authority = getattr(h, "conversation_authority", None)
    def owned(thread):
        if authority:
            with cards.transaction() as db:
                check_thread(db, authority, origin, thread)
        return thread
    if h.command == "POST":
        if path == "/v1/relay/managed":
            from managed_sessions import request
            return h.reply(request(h, origin, rich_body(h, limit=100000)))
        if path == "/v1/relay/photo-inbox":
            from t3_media import MAX_PHOTOS
            batch = MAX_PHOTOS if h.headers.get("X-Hearwire-Photo-Group") == "1" else 1
            obj = rich_body(h)
            return h.reply(cards.receive_photo(origin, obj, batch, authority=authority))
        if path == "/v1/relay/previews":
            raise CardError(422, "unsupported_runtime")
        if path == "/v1/relay/session":
            obj = rich_body(h)
            if authority:
                require(not any(s.get("origin") == origin and s.get("thread") == obj.get("thread")
                                for s in store.sessions(h.hub.root)), 403, "forbidden")
            return h.reply(cards.register(origin, obj, conversation=bool(authority) or h.headers.get("X-Hearwire-Conversation") == "1",
                                          authority=authority))
        if path == "/v1/relay/speak":
            obj = rich_body(h)
            owned(obj.get("thread"))
            if obj.get("card") is not None:
                row = cards.lookup(ident(obj["card"]), origin)
                require(row["thread"] == obj.get("thread") and row["state"] == "pending", 409, "stale_card")
                block = json.loads(row["content"])
                # Speak exactly the question and options that the receipt can answer.
                obj["text"] = block["question"] + " " + " ".join(
                    f"{i}. {option}." for i, option in enumerate(block["options"], 1))
            return h.reply(mcp_inbox.speak(h.hub, origin, obj))
        if path == "/v1/relay/cards":
            obj = rich_body(h)
            return h.reply(cards.publish(origin, obj, authority=authority), 201)
        if path == "/v1/relay/assets":
            require(h.headers.get("Content-Type") in ("image/jpeg", "image/png"), 415, "unsupported_media")
            thread = owned(h.headers.get("X-Hearwire-Thread"))
            raw = read_bounded(h, IMAGE_LIMIT)
            return h.reply(cards.upload(origin, thread, raw,
                                        h.headers.get("Content-Type"), authority=authority), 201)
        match = re.fullmatch(r"/v1/relay/cards/([^/]+)/cancel", path)
        if match:
            keys(rich_body(h), ())
            return h.reply(cards.resolve(ident(match[1]), cancel_origin=origin, authority=authority))
    if h.command == "GET":
        if path == "/v1/relay/inbox":
            thread = query_value(query, "thread", SYNTHETIC)
            with cards.transaction() as db:
                check_thread(db, authority, origin, thread)
                cards.registered(db, origin, thread)
            return h.reply(mcp_inbox.pull(h.hub.root, origin, thread))
        match = re.fullmatch(r"/v1/relay/cards/([^/]+)", path)
        if match:
            row = cards.lookup(ident(match[1]), origin, authority=authority)
            return h.reply(state(row))
    raise CardError(404, "not_found")


def app_request(h, path, query):
    cards = h.hub.cards
    if path == "/v1/cards/photo" and h.command == "POST":
        import t3_controls
        import t3_media
        obj = h.body(110000)
        keys(obj, ("origin", "thread", "text", "image", "images", "attempt", "confirmed"))
        origin, thread = ident(obj.get("origin")), ident(obj.get("thread"), SYNTHETIC)
        require(t3_controls.may_control(h, origin), 403, "forbidden")
        require(t3_media.valid_uuid(obj.get("attempt")))
        caption = obj.get("text", "")
        if caption:
            caption = string(caption, 4000)
        require(isinstance(caption, str))
        if obj.get("confirmed") is not True and (h.hub.borderline_hold(h.device) or talkback.risky(caption)):
            raise CardError(409, "confirmation_required")
        result = cards.queue_photo(origin, thread, obj["attempt"], t3_media.photo_batch(obj), caption)
        from delivery_receipts import note
        note(h, origin=origin, thread=thread)
        return h.reply(result, 202)
    if path == "/v1/cards" and h.command in ("GET", "DELETE"):
        origin = query_value(query, "origin", store.ID)
        thread = query_value(query, "thread", store.THREAD)
        require(device_scope.permits(h, origin), 403, "forbidden")
        if h.command == "DELETE":
            return h.reply(cards.delete(origin, thread))
        rows = cards.history(origin, thread)
        return h.reply(dict(cards=[message(r) for r in rows], pending=[message(r) for r in rows if r["state"] == "pending"]))
    match = re.fullmatch(r"/v1/cards/([^/]+)/answer", path)
    if match and h.command == "POST":
        obj = rich_body(h)
        keys(obj, ("index", "requestId", "confirmed", "origin", "thread"))
        cid, index, request = ident(match[1]), obj.get("index"), ident(obj.get("requestId"))
        with h.hub.lock:
            row = cards.lookup(cid)
            if "thread" in obj or "origin" in obj:
                require((row["origin"], row["thread"]) == (obj.get("origin"), obj.get("thread")), 404, "unknown_session")
            if device_scope.limit(h) is not None or getattr(h, "_pending_receipt", None) is not None:
                require(device_scope.permits(h, row["origin"]), 403, "forbidden")
                from delivery_receipts import note

                note(h, origin=row["origin"], thread=row["thread"], request_id=cid)
            if type(index) is int and cards.voice_confirmation(cid, index):
                require(obj.get("confirmed") is True, 409, "confirmation_required")
            result = cards.resolve(cid, index=index, request=request, device=h.device,
                                   observed=(row["origin"], row["thread"], row["at"]))
        return h.reply(result)
    match = re.fullmatch(r"/v1/cards/([^/]+)", path)
    if match and h.command == "GET":
        row = cards.lookup(ident(match[1]))
        require(device_scope.permits(h, row["origin"]), 403, "forbidden")
        return h.reply(dict(state(row), origin=row["origin"], thread=row["thread"], message=message(row)))
    match = re.fullmatch(r"/v1/assets/([^/]+)", path)
    if match and h.command == "GET":
        data, mime = cards.asset(ident(match[1]), device_scope.limit(h))
        return h.reply(data, content_type=mime)
    raise CardError(404, "not_found")


def dispatch(h):
    url = urlsplit(h.path)
    relay = url.path.startswith("/v1/relay/")
    if not relay and not (url.path == "/v1/cards" or url.path.startswith(("/v1/cards/", "/v1/assets/"))):
        return False
    try:
        query = parse_qs(url.query, keep_blank_values=True)
        if relay:
            origin = relay_origin(h, conversation_route=True)
            h.admit_authenticated()
            relay_request(h, url.path, origin, query)
        elif h.authenticate():
            app_request(h, url.path, query)
    except (CardError, BodyError) as exc:
        h.reply(dict(error=exc.code, code=exc.code), exc.status)
    except (TypeError, ValueError, RecursionError):
        h.reply(dict(error="invalid input", code="invalid_input"), 400)
    except (ImportError, OSError, sqlite3.Error):
        h.reply(dict(error="unavailable", code="unavailable"), 503)
    return True
