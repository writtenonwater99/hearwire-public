"""Origin-side T3 attachment writes and canonical paired-web thread links."""
import base64
import http.client
import json
import os
import stat
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import unquote


# A private inbox record must fit the bounded relay queue, including base64 framing.
MAX_IMAGE = 72 * 1024
MAX_PHOTOS = 4


def environment(link, thread):
    if not isinstance(link, str):
        return None
    match = re.fullmatch(r"https://app\.t3\.codes/threads/([a-f0-9-]{36})/([^/?#]+)", link)
    if not match:
        match = re.fullmatch(r"\[[^\n]*\]\(t3-thread://v2/([a-f0-9-]{36})/([^/?#)]+)\)", link)
    if match and unquote(match[2]) == thread and valid_uuid(match[1]):
        return match[1]


def valid_uuid(value):
    return isinstance(value, str) and bool(re.fullmatch("[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value))


def photo_bytes(encoded):
    if not isinstance(encoded, str) or not 0 < len(encoded) <= MAX_IMAGE * 4 // 3:
        raise ValueError("Image exceeds relay limit")
    data = base64.b64decode(encoded, validate=True)
    if not data.startswith(b"\xff\xd8\xff") or not data.endswith(b"\xff\xd9"):
        raise ValueError("Expected JPEG")
    return data


def photo_batch(record):
    if "images" not in record:
        return [photo_bytes(record.get("image"))]
    encoded = record["images"]
    if ("image" in record or not isinstance(encoded, list) or not 2 <= len(encoded) <= MAX_PHOTOS
            or not all(isinstance(item, str) for item in encoded)
            or sum(map(len, encoded)) > 4 * (MAX_IMAGE // 3 + MAX_PHOTOS)):
        raise ValueError("Invalid photo group")
    batch = [photo_bytes(item) for item in encoded]
    if sum(map(len, batch)) > MAX_IMAGE:
        raise ValueError("Photo group exceeds relay limit")
    return batch


def claim(key):
    # Persist before calling the non-idempotent send, including across relay restarts.
    directory = Path.home() / ".hearwire"
    directory.mkdir(mode=0o700, exist_ok=True)
    with sqlite3.connect(directory / "photo-attempts.sqlite") as db:
        db.execute("CREATE TABLE IF NOT EXISTS attempts (id TEXT PRIMARY KEY, at REAL)")
        db.execute("DELETE FROM attempts WHERE at < ?", (time.time() - 7 * 86400,))
        return db.execute("INSERT OR IGNORE INTO attempts VALUES (?,?)", (key, time.time())).rowcount == 1


def release(key):
    with sqlite3.connect(Path.home() / ".hearwire" / "photo-attempts.sqlite") as db:
        db.execute("DELETE FROM attempts WHERE id=?", (key,))


def send_photo(client, thread, record):
    import t3_peer
    import t3_remote

    photos = photo_batch(record)
    # A previous send may already be in the thread. Reserve before staging
    # anything so a failed repeat upload cannot turn that into a refusal.
    attempt = record["attempt"]
    if not claim(attempt):
        return {"code": "photo_unconfirmed"}
    prepared = []
    tickets = []

    def discard_all():
        for ident in tickets:
            discard_upload(client, ident)

    try:
        for i, data in enumerate(photos, 1):
            name = "Photo.jpg" if len(photos) == 1 else f"Photo {i}.jpg"
            meta = dict(type="image", name=name, mimeType="image/jpeg", sizeBytes=len(data))
            ticket = client.call("t3_attachment_prepare_upload", upload=meta)
            ident = ticket.get("attachmentId")
            if not isinstance(ident, str) or not ident or ident in tickets:
                raise ValueError("Invalid attachment")
            tickets.append(ident)
            path = ticket.get("relativeUrl")
            if not isinstance(path, str) or not re.fullmatch(r"/api/attachments/upload/[A-Za-z0-9_.-]{1,8192}", path):
                raise ValueError("Invalid upload ticket")
            conn = http.client.HTTPConnection("127.0.0.1", client.port, timeout=8)
            try:
                t3_peer.connect_verified(conn, client.port)
                conn.request("POST", path, data, {"Content-Type": "image/jpeg"})
                if conn.getresponse().status not in (200, 201, 204):
                    raise ValueError("Upload failed")
            finally:
                conn.close()
            prepared.append(dict(meta, id=ident))
    except (OSError, ValueError, http.client.HTTPException):
        discard_all()
        release(attempt)  # The native thread write has not been called.
        return {"code": "photo_prepare_failed"}
    try:
        result = client.call("t3_thread_send_attachments", threadId=thread, attachments=prepared,
                             message=record.get("text", ""))
    except t3_remote.Refused:
        release(attempt)
        discard_all()
        return {"code": "write_refused"}
    except (OSError, http.client.HTTPException, t3_remote.RemoteError):
        return {"code": "photo_unconfirmed"}
    if (not isinstance(result, dict) or result.get("threadId") != thread
            or not isinstance(result.get("messageId"), str) or not result["messageId"]):
        return {"code": "photo_unconfirmed"}
    from hook import quiet
    from t3_adapter import NATIVE_ID
    if NATIVE_ID.fullmatch(result["messageId"]):
        quiet.mark_phone_message(result["messageId"])
    return {"ok": True}


def discard_upload(client, ident):
    try:
        client.call("t3_attachment_discard", attachmentId=ident)
    except (OSError, ValueError, http.client.HTTPException):
        pass


def shared_block(root, thread, ident, mime, remaining, *, offset=None):
    """Resolve only a server-assigned attachment in the selected thread's T3 attachment store."""
    extensions = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif",
                  "image/webp": ".webp", "text/html": ".html"}
    if not isinstance(ident, str) or mime not in extensions:
        return None
    prefix = re.sub(r"[^A-Za-z0-9_-]", "-", thread)
    suffix = "-html" if mime == "text/html" else ""
    if not re.fullmatch(re.escape(prefix) + r"-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}" + suffix, ident):
        return None
    block = {"type": "html" if suffix else "image"}
    path = root / (ident + extensions[mime])
    try:
        if path.resolve(strict=True) != path or not path.is_file():
            return block
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(opened, path.lstat()):
                return block
            size = opened.st_size
            if not 0 < size <= 10 * 1024 * 1024:
                return block
            if offset is None and block["type"] == "image":
                block.update(ref=ident, size=size)
            if offset is None and size > remaining:
                return dict(block, ref=ident, size=size)
            if offset is not None:
                if not 0 <= offset < size:
                    return None
                stream.seek(offset)
                data = stream.read(min(remaining, size - offset))
            else:
                data = stream.read(remaining + 1)
        if 0 < len(data) <= remaining:
            block["bytes"] = base64.b64encode(data).decode("ascii")
    except (ValueError, OSError):
        pass
    return block


# The editor's context ID is temporary. The persisted attachment and its displayed
# filename belong to this message. An ordinary Markdown URL never authorizes a read.
CONTEXT_IMAGE = re.compile(r"!\[([^\[\]\n]{1,200})\]\(t3-context://v1/image/[A-Za-z0-9_-]{1,128}\)")
MARKDOWN_TOKEN = re.compile(r"\\.|`+|!\[")


def attachment_caption(body, blocks):
    names = [re.sub(r"[\[\]\\\s]+", " ", b["name"]).strip() for b in blocks
             if b.get("type") == "image" and b.get("name")]
    if not names or "](t3-context://v1/image/" not in body:
        return body
    original_count = len(names)
    result = []
    fence = ""
    ticks = ""
    for line in body.splitlines(keepends=True):
        marker = re.match(r" {0,3}(`{3,}|~{3,})(.*)", line)
        if marker and (not fence or (marker[1].startswith(fence) and not marker[2].strip())):
            fence = "" if fence else marker[1]
            result.append(line)
            continue
        if fence or line.startswith(("    ", "\t")):
            result.append(line)
            continue
        parts = []
        pos = 0
        for token in MARKDOWN_TOKEN.finditer(line):
            if token.start() < pos:
                continue
            if token[0].startswith("`"):
                if not ticks or ticks == token[0]:
                    ticks = "" if ticks else token[0]
            elif token[0] == "![" and not ticks:
                ref = CONTEXT_IMAGE.match(line, token.start())
                if ref and ref[1] in names:
                    names.remove(ref[1])
                    parts.append(line[pos:ref.start()])
                    pos = ref.end()
        rest = "".join(parts) + line[pos:]
        if not pos or rest.strip():
            result.append(rest.lstrip(" \t") if pos and not parts[0].strip() else rest)
    return "".join(result).rstrip("\n") if len(names) < original_count else body


# History and chunk reads must recognize the same completed T3 render.
_RENDER_PATH_SQL = """
    CASE WHEN t.type='dynamic_tool' AND t.status='completed' THEN
        CASE json_extract(t.payload_json,'$.toolName')
            WHEN 't3-code.html_render' THEN '$.output.htmlRender'
            WHEN 'mcp__t3-code__html_render' THEN '$.output.structuredContent.htmlRender'
        END
    END
"""
_RENDER_ATTACHMENT_SQL = f"json_extract(t.payload_json, ({_RENDER_PATH_SQL}) || '.attachmentId')"


def history(thread, limit, clip, *, turns=False):
    """Read the user-visible messages and explicitly rendered artifacts in native sequence."""
    import t3_adapter
    from t3_text import clean
    from contextlib import closing

    try:
        con = t3_adapter._db()
        if con is None:
            return None
        with closing(con):
            run_column = "NULL"
            if turns:
                columns = con.execute("PRAGMA table_info(orchestration_v2_projection_turn_items)")
                if any(column[1] == "run_id" for column in columns):
                    run_column = "t.run_id"
            rows = con.execute(f"""
                SELECT coalesce(m.message_id,t.turn_item_id), coalesce(m.role,'assistant'),
                       coalesce(m.created_at,t.updated_at), substr(json_extract(m.payload_json,'$.text'),1,64000),
                       json_extract(m.payload_json,'$.attachments'), {_RENDER_ATTACHMENT_SQL} AS render_attachment,
                       json_extract(t.payload_json, ({_RENDER_PATH_SQL}) || '.title'), {run_column}
                FROM orchestration_v2_projection_turn_items t
                LEFT JOIN orchestration_v2_projection_messages m ON m.thread_id=t.thread_id
                    AND m.message_id=json_extract(t.payload_json,'$.messageId')
                    AND t.type IN ('user_message','assistant_message')
                WHERE t.thread_id=? AND (m.role IN ('user','assistant') OR typeof(render_attachment)='text')
                ORDER BY t.ordinal DESC,t.turn_item_id DESC LIMIT ?
            """, (thread, limit)).fetchall()
        remaining = 320 * 1024
        result = []
        root = t3_adapter.t3_home().absolute() / "userdata" / "attachments"
        for mid, role, stamp, body, attachments, artifact, title, run in rows:
            text = clean(t3_adapter.visible_text(body), 64000, multiline=True)
            item = dict(id=mid, role=role, text=text, createdAt=stamp)
            if isinstance(run, str) and t3_adapter.NATIVE_ID.fullmatch(run):
                item["run"] = run
            refs = [(artifact, "text/html", title, None)] if artifact else [
                (a.get("id"), a.get("mimeType"), a.get("name"), a.get("sizeBytes")) for a in json.loads(attachments or "[]")[:6]
                if isinstance(a, dict) and a.get("type") == "image"]
            blocks = []
            for ident, mime, name, declared_size in refs:
                block = shared_block(root, thread, ident, mime, remaining)
                if block is None and mime != "text/html":
                    block = {"type": "image"}
                if block:
                    if block["type"] == "image" and type(declared_size) is int and 0 < declared_size <= 2**31:
                        block.setdefault("size", declared_size)
                    if isinstance(name, str) and name.strip():
                        block["name"] = clean(name, 255)
                    remaining -= len(base64.b64decode(block.get("bytes", "")))
                    blocks.append(block)
            if blocks:
                item["content"] = blocks
            item["text"] = clip(attachment_caption(text, blocks))
            if text or blocks:
                result.append(item)
        return list(reversed(result)) if result else None
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return None


def part(thread, ref, offset):
    """Recheck that the source published this exact asset to the requested thread."""
    from contextlib import closing
    import t3_adapter

    con = t3_adapter._db()
    if con is None:
        return {"code": "not_found"}
    with closing(con):
        row = con.execute(f"""
            SELECT json_extract(a.value,'$.mimeType') FROM orchestration_v2_projection_messages m,
                json_each(m.payload_json,'$.attachments') a
            WHERE m.thread_id=? AND m.role IN ('user','assistant') AND json_extract(a.value,'$.type')='image'
              AND json_extract(a.value,'$.id')=?
            UNION ALL
            SELECT 'text/html' FROM orchestration_v2_projection_turn_items t
            WHERE t.thread_id=? AND ({_RENDER_ATTACHMENT_SQL})=?
            LIMIT 1
        """, (thread, ref, thread, ref)).fetchone()
    root = t3_adapter.t3_home().absolute() / "userdata" / "attachments"
    block = shared_block(root, thread, ref, row[0], 192 * 1024, offset=offset) if row else None
    if not block or "bytes" not in block:
        return {"code": "not_found"}
    return dict(thread=thread, ref=ref, offset=offset, data=block["bytes"])


def augment_read(result, info, thread, limit, clip, *, turns=False):
    if info.get("threadId") == thread:
        result["messages"] = history(thread, limit, clip, turns=turns) or result["messages"]
        env = environment(info.get("link"), thread)
        if env:
            result["environmentId"] = env
    return result
