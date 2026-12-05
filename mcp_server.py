"""Hearwire MCP over newline-delimited UTF-8 JSON. serve takes binary streams.

Backend methods return public JSON objects and accept keyword arguments matching
the advertised schemas. ask, show_image and share_link also receive invocation_id
(a connection-scoped opaque string). ask receives cancel (threading.Event) and
progress(number). backend.bound, if present, is a boolean or zero-argument probe. ToolError carries public
codes only on the wire. The backend owns binding, authorization and output projection.
"""
import hashlib
import json
import math
import re
import threading
import time
import uuid

from router_language import has_controls

MAX_LINE = 256 * 1024
VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")


class ToolError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def _string(limit):
    return {"type": "string", "minLength": 1, "maxLength": limit}


MANAGED_CARD_TOOLS = ("ask", "share_preview", "show_image")
FIELDS = {
    "speak": {"text": _string(4096)},
    "inbox": {},
    "ask": {"question": _string(500), "options": {
        "type": "array", "minItems": 2, "maxItems": 8,
        "uniqueItems": True, "items": _string(80)}},
    "receive_photo": {},
    "share_preview": {"html": _string(12000)},
    "show_image": {"path": _string(4096)},
    "share_link": {"url": _string(4096)},
    "request_secret": {"label": _string(120), "reason": _string(500)},
}
DESCRIPTIONS = {
    "speak": "Speak a line through Hearwire.",
    "inbox": "Read messages for this session.",
    "ask": "Ask an ordinary multiple-choice question. Never request credentials or permissions.",
    "receive_photo": "Open this session’s photo inbox for ten minutes and receive its next queued message with its ordered images and optional caption. Call again to collect later arrivals.",
    "share_preview": "Share a self-contained interactive HTML mockup in this Hearwire thread. External resources are blocked.",
    "show_image": "Show a project image in this thread.",
    "share_link": "Share a link in this thread.",
    "request_secret": "Ask the owner to enter a credential in Hearwire. Returns a short-lived private file path. Use T3's native tool when available.",
}


def _valid_string(value, limit):
    return (isinstance(value, str) and 0 < len(value) <= limit and value.strip()
            and not has_controls(value))


def _valid_args(name, args):
    if not isinstance(args, dict) or args.keys() != FIELDS[name].keys():
        return False
    for key, value in args.items():
        if key == "options":
            if not (isinstance(value, list) and 2 <= len(value) <= 8
                    and all(_valid_string(v, 80) for v in value)
                    and len(set(v.strip().casefold() for v in value)) == len(value)):
                return False
        elif name == "share_preview":
            try:
                size = len(value.encode("utf8")) if isinstance(value, str) else 0
            except UnicodeEncodeError:
                return False
            if not 0 < size <= 12000 or not value.strip():
                return False
        elif not _valid_string(value, FIELDS[name][key]["maxLength"]):
            return False
    return True


def _object(pairs):
    result = dict(pairs)
    if len(pairs) != len(result):
        raise ValueError("duplicate key")
    return result


def _bad_number(_):
    raise ValueError("invalid number")


def _id(value):
    return type(value) is int or bool(_valid_string(value, 256))


def _content(value, error=False):
    message = json.dumps(value, ensure_ascii=True, allow_nan=False)
    if len(message) > MAX_LINE // 4:
        raise ValueError("result too large")
    return {"content": [{"type": "text", "text": message}],
            "structuredContent": value, "isError": error}


def serve(backend, stdin, stdout):
    """Serve one trusted launcher connection until EOF. Returns 0."""
    generation = uuid.uuid4().bytes
    state = "new"
    pending = {}
    lock = threading.RLock()
    closed = threading.Event()

    def send(**payload):
        line = json.dumps({"jsonrpc": "2.0", **payload}, separators=(",", ":"))
        with lock:
            if not closed.is_set():
                stdout.write((line + "\n").encode("ascii"))
                stdout.flush()

    def error(rid, code, message):
        send(id=rid, error={"code": code, "message": message})

    def bound():
        try:
            probe = getattr(backend, "bound", True)
            return (probe() if callable(probe) else probe) is True
        except Exception:
            return False

    def call(rid, name, args, token, cancel):
        def progress(number):
            if (token is not None and not cancel.is_set() and type(number) in (float, int)
                    and math.isfinite(number)):
                send(method="notifications/progress", params={"progressToken": token, "progress": number})

        try:
            if not bound():
                raise ToolError("unbound_session", "Session is unbound")
            if not getattr(backend, "offers", lambda _: True)(name):
                raise ToolError("unsupported_runtime", "This operation is handled by the conversation host.")
            if name in ("ask", "share_link", "show_image", "share_preview"):
                invocation = hashlib.sha256(generation + json.dumps(rid).encode("ascii")).hexdigest()
                args = dict(args, invocation_id=invocation)
            if name == "ask":
                args.update(cancel=cancel, progress=progress)
            if name == "request_secret":
                args.update(cancel=cancel)
            value = getattr(backend, name)(**args)
            if not isinstance(value, dict):
                raise ValueError("invalid result")
            if name == "receive_photo" and ("image" in value or "images" in value):
                images = [value.pop("image")] if "image" in value else value.pop("images")
                if (not isinstance(images, list) or not 1 <= len(images) <= 4 or "images" in value
                        or not all(isinstance(i, str) and re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", i) for i in images)
                        or sum(map(len, images)) > 192 * 1024 + 16):
                    raise ValueError("Invalid image response")
                result = _content(value)
                result["content"].extend({"type": "image", "mimeType": "image/jpeg", "data": i} for i in images)
            else:
                result = _content(value)
        except ToolError as exc:
            code = exc.code if isinstance(exc.code, str) and re.fullmatch("[a-z_]{1,48}", exc.code) else "unavailable"
            result = _content({"code": code}, True)
        except Exception:
            result = _content({"code": "unavailable"}, True)
        with lock:
            try:
                if not cancel.is_set():
                    send(id=rid, result=result)
            except (OSError, ValueError):
                closed.set()
            finally:
                pending.pop(rid, None)

    try:
        while not closed.is_set():
            line = stdin.readline(MAX_LINE + 1)
            if not line:
                break
            if len(line) > MAX_LINE:
                while line and not line.endswith(b"\n"):
                    line = stdin.readline(MAX_LINE + 1)
                error(None, -32700, "Frame too large")
                continue
            try:
                msg = json.loads(line.decode("utf-8"), object_pairs_hook=_object,
                                 parse_constant=_bad_number)
            except (ValueError, RecursionError):
                error(None, -32700, "Parse error")
                continue
            if not (isinstance(msg, dict) and msg.get("jsonrpc") == "2.0"
                    and isinstance(msg.get("method"), str)):
                error(None, -32600, "Invalid request")
                continue
            rid = msg.get("id")
            method = msg["method"]
            params = msg.get("params", {})
            if "id" not in msg:
                if method == "notifications/initialized" and state == "initializing":
                    state = "ready"
                    connected = getattr(backend, "client_connected", None)
                    if connected:
                        threading.Thread(target=connected, daemon=True).start()
                if method == "notifications/cancelled" and isinstance(params, dict) and _id(params.get("requestId")):
                    with lock:
                        active = pending.get(params["requestId"])
                        if active:
                            active[0].set()
                continue
            if not _id(rid):
                error(None, -32600, "Invalid request id")
                continue
            if not isinstance(params, dict):
                error(rid, -32602, "Invalid parameters")
                continue
            with lock:
                if rid in pending:
                    error(rid, -32600, "Request id in use")
                    continue
            if method == "ping":
                send(id=rid, result={})
            elif method == "initialize" and state == "new":
                version = params.get("protocolVersion")
                if not isinstance(version, str):
                    error(rid, -32602, "Missing protocol version")
                    continue
                state = "initializing"
                send(id=rid, result={"protocolVersion": version if version in VERSIONS else VERSIONS[0],
                                     "capabilities": {"tools": {}},
                                     "serverInfo": {"name": "hearwire", "version": "1"}})
            elif state != "ready":
                error(rid, -32002, "Initialize session first")
            elif method == "tools/list":
                send(id=rid, result={"tools": [
                    {"name": name, "description": DESCRIPTIONS[name],
                     "inputSchema": {"type": "object", "properties": fields,
                                     "required": list(fields), "additionalProperties": False}}
                    for name, fields in (FIELDS.items() if bound() else ())
                    if getattr(backend, "offers", lambda _: True)(name)
                    if name != "request_secret" or getattr(backend, "secret_tool_available", True)]})
            elif method == "tools/call":
                name = params.get("name")
                args = params.get("arguments", {})
                meta = params.get("_meta", {})
                if not isinstance(name, str) or name not in FIELDS:
                    error(rid, -32602, "Unknown tool")
                    continue
                if (params.keys() - {"name", "arguments", "_meta"} or not isinstance(meta, dict)
                        or not _valid_args(name, args)):
                    send(id=rid, result=_content({"code": "invalid_input"}, True))
                    continue
                token = meta.get("progressToken")
                if token is not None and not _id(token):
                    error(rid, -32602, "Invalid progress token")
                    continue
                cancel = threading.Event()
                worker = threading.Thread(target=call, args=(rid, name, args, token, cancel), daemon=True)
                with lock:
                    if len(pending) >= 8:
                        send(id=rid, result=_content({"code": "busy"}, True))
                        continue
                    pending[rid] = (cancel, worker, name)
                    worker.start()
            else:
                error(rid, -32601, "Method not found")
    finally:
        with lock:
            active = list(pending.values())
            for cancel, _, name in active:
                if name in ("ask", "request_secret"):
                    cancel.set()
        deadline = time.monotonic() + 1
        for _, worker, _ in active:
            worker.join(max(0, deadline - time.monotonic()))
        closed.set()
    return 0
