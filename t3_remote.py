"""Owner-authorized T3 MCP transport and the phone Start policy."""

import http.client
import hashlib
import json
import os
import re
import time
from threading import Lock

import hub_store as store
from router_language import has_controls
import t3_adapter
import t3_peer
from hook import routing
from t3_credentials import configuration
from t3_text import clean

MODES = ("approval-required", "auto-accept-edits", "auto", "full-access")
FEATURES = {
    "detail": "t3_thread_read", "search": "t3_thread_search",
    "questions": "t3_pending_request", "answer": "t3_pending_request",
    "start": "t3_thread_launch", "queue": "t3_thread_send", "steer": "t3_thread_send",
    "restart": "t3_thread_send", "interrupt": "t3_thread_interrupt",
    "organize": "t3_thread_organize", "rename": "t3_thread_update",
}
PHOTO_TOOLS = {"t3_attachment_prepare_upload", "t3_thread_send_attachments", "t3_thread_read"}
READ_FEATURES = ("detail", "list", "search", "questions")
CONFIRMED = ("interrupt", "restart", "archive")
MAX_RESPONSE = 512 * 1024
REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,119}")


class RemoteError(ValueError):
    pass


def local_settings():
    return routing.load(os.environ.get("HEARWIRE_CONFIG"))[0]


def ceiling(settings):
    mode = settings.get("t3_phone_runtime_mode", MODES[0])
    return mode if mode in MODES else MODES[0]


def valid(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def entries(value, limit):
    return [item for item in value[:limit] if isinstance(item, dict)] if isinstance(value, list) else []


class Refused(RemoteError):
    """A typed rejection from the server before a thread action was applied."""


def grant_ceiling(connection, maximum):
    mode = connection.call("orchestrator_capabilities").get("runtimeMode")
    return MODES[min(MODES.index(maximum), MODES.index(mode))] if mode in MODES else None


class Client:
    def __init__(self, port, token):
        self.port = port
        self.token = token
        self.session = None
        self.version = "2025-03-26"
        self.deadline = time.monotonic() + 10
        self.sequence = 0

    def rpc(self, method, params=None, *, notification=False):
        packet = dict(jsonrpc="2.0", method=method)
        self.sequence += 1
        if not notification:
            packet["id"] = self.sequence
        if params is not None:
            packet["params"] = params
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise RemoteError("T3 request timed out")
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=remaining)
        headers = {"Authorization": "Bearer " + self.token, "Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": self.version}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        sent = False
        launch = method == "tools/call" and params.get("name") == "t3_thread_launch"
        result = None
        try:
            t3_peer.connect_verified(connection, self.port)
            sent = True
            connection.request("POST", "/mcp", json.dumps(packet).encode(), headers)
            with connection.getresponse() as response:
                if notification and response.status in (200, 202, 204):
                    return None
                if response.status != 200:
                    if not launch and response.status in (401, 403):
                        raise Refused("T3 denied access")
                    if launch and response.status in (400, 401, 403, 404):
                        sent = False
                    raise RemoteError("T3 MCP session unavailable")
                session = response.getheader("Mcp-Session-Id")
                if session and re.fullmatch(r"[!-~]{1,256}", session):
                    self.session = session
                if response.headers.get_content_type() == "text/event-stream":
                    # Read only through our result. A persistent stream can stay open after it.
                    size = 0
                    data = []
                    while time.monotonic() < self.deadline and size <= MAX_RESPONSE:
                        line = response.readline(MAX_RESPONSE + 1 - size)
                        if not line:
                            break
                        size += len(line)
                        if line.startswith(b"data:"):
                            data.append(line[5:].lstrip())
                        elif not line.strip() and data:
                            result = json.loads(b"".join(data))
                            if isinstance(result, dict) and result.get("id") == self.sequence:
                                break
                            data.clear()
                    else:
                        raise RemoteError("T3 response exceeded its budget")
                    if not data:
                        raise RemoteError("T3 response was missing")
                else:
                    raw = response.read(MAX_RESPONSE + 1)
                    if len(raw) > MAX_RESPONSE:
                        raise RemoteError("T3 response exceeded its budget")
                    result = json.loads(raw)
        except Refused:
            raise
        except (OSError, http.client.HTTPException, ValueError, RecursionError) as exc:
            detail = (store.START_UNCERTAIN if launch and sent else str(exc) if isinstance(exc, RemoteError)
                      else "T3 MCP request failed")
            raise RemoteError(detail) from None
        finally:
            connection.close()
        if not isinstance(result, dict) or result.get("id") != self.sequence:
            raise RemoteError(store.START_UNCERTAIN if launch else "Invalid T3 result")
        if "error" in result:
            raise RemoteError("T3 MCP request was refused")
        result = result.get("result")
        if not isinstance(result, dict):
            raise RemoteError(store.START_UNCERTAIN if launch else "Invalid T3 result")
        return result

    def connect(self):
        response = self.rpc("initialize", {"protocolVersion": self.version, "capabilities": {},
                                           "clientInfo": {"name": "hearwire", "version": "1"}})
        version = response.get("protocolVersion")
        if version not in ("2025-03-26", "2025-06-18", "2025-11-25"):
            raise RemoteError("Unsupported MCP version")
        self.version = version
        self.rpc("notifications/initialized", notification=True)
        return self

    def call(self, name, **args):
        result = self.rpc("tools/call", {"name": name, "arguments": args})
        failed = result.get("isError") is True
        payload = result.get("structuredContent")
        if not isinstance(payload, dict):
            blocks = entries(result.get("content"), 2)
            try:
                payload = json.loads(blocks[0]["text"])
            except (ValueError, IndexError, TypeError, KeyError, RecursionError):
                raise RemoteError(store.START_UNCERTAIN if name == "t3_thread_launch" else "Invalid T3 tool result") from None
        if not isinstance(payload, dict):
            raise RemoteError(store.START_UNCERTAIN if name == "t3_thread_launch" else "Invalid T3 tool result")
        if payload.get("code") == "invalid_request" and name == "t3_pending_request":
            detail = payload.get("message")
            if isinstance(detail, str) and detail.startswith(("The user-input request was already answered.", "The user-input request is no longer pending (")):
                raise Refused("already_resolved")
        if payload.get("code") in ("capability_denied", "runtime_mode_escalation_denied", "thread_not_sendable",
                                   "thread_not_found", "thread_credential_required", "invalid_request", "forbidden", "unauthorized", "access_denied", "permission_denied",
                                   "runtime_mode_exceeded", "request_not_found", "not_found", "already_resolved", "expired"):
            raise Refused(payload["code"])
        if failed or "code" in payload:
            raise RemoteError("T3 refused the operation")
        return payload


def client():
    return credential_client(configuration())


def credential_client(credentials):
    credentials = credentials or {}
    port, token = credentials.get("HEARWIRE_T3_MCP_PORT", ""), credentials.get("HEARWIRE_T3_MCP_TOKEN", "")
    if not re.fullmatch(r"[0-9]{1,5}", port) or not 0 < int(port) <= 65535:
        return None
    if not re.fullmatch(r"[!-~]{24,4096}", token):
        return None
    return Client(int(port), token)


def photo_connection(settings):
    """A controls grant keeps its original local restrictions. A separate photo enrollment
    never changes Tell/Start discovery and is capped at Supervised on every send."""
    if configuration() is not None:
        return (client() if may_write(settings) else None), ceiling(settings)
    if settings.get("t3_phone_mcp_write") is False:
        return None, MODES[0]
    return credential_client(configuration(photo_only=True)), MODES[0]


def may_write(settings):
    # This setting is local and deliberately absent from every remote settings endpoint.
    return settings.get("t3_phone_mcp_write") is True


def tools_available(connection):
    names = set()
    cursor = None
    for _ in range(5):
        page = connection.rpc("tools/list", {"cursor": cursor} if cursor else {})
        names.update(row.get("name") for row in entries(page.get("tools"), 250)
                     if isinstance(row.get("name"), str))
        cursor = page.get("nextCursor")
        if not isinstance(cursor, str) or not cursor:
            break
    return names


def offered_models(capabilities, maximum):
    server_mode = capabilities.get("runtimeMode")
    if server_mode not in MODES:
        return []
    modes = MODES[:min(MODES.index(server_mode), MODES.index(maximum)) + 1]
    out = []
    for provider in entries(capabilities.get("providers"), 64):
        instance = provider.get("providerInstanceId")
        provider_modes = provider.get("runtimeModes")
        if (not valid(t3_adapter.SLUG, instance) or not isinstance(provider_modes, list)
                or provider.get("canRunChildTask") is not True or provider.get("constraints") != []):
            continue
        allowed = [mode for mode in modes if mode in provider_modes]
        if not allowed:
            continue
        for model in entries(provider.get("models"), 80):
            if not valid(t3_adapter.SLUG, model.get("id")):
                continue
            options = []
            for option in entries(model.get("options"), 16):
                values = option.get("values")
                if valid(t3_adapter.SLUG, option.get("id")) and isinstance(values, list):
                    values = [v for v in values[:32] if type(v) is bool or valid(t3_adapter.SLUG, v)]
                    if values:
                        options.append(dict(id=option["id"], values=values))
            out.append(dict(instance=instance, id=model["id"], options=options, runtimeModes=allowed))
    return out[:256]


_discovery_lock = Lock()
_discovery = (None, None)


def discover_mcp(connection, settings):
    features, models = set(), []
    try:
        connection.connect()
        tools = tools_available(connection)
        features.update(feature for feature, tool in FEATURES.items()
                        if tool in tools and (feature in READ_FEATURES or may_write(settings)))
        if may_write(settings) and PHOTO_TOOLS <= tools:
            features.add("photo")
        if "start" in features and "orchestrator_capabilities" in tools:
            models = offered_models(connection.call("orchestrator_capabilities"), ceiling(settings))
    except RemoteError:
        pass
    return features, models


def cached_discovery(connection, settings):
    global _discovery
    if not isinstance(connection, Client):
        return discover_mcp(connection, settings)
    marker = t3_peer.runtime(connection.port)
    if marker is None or not t3_peer.verified_process(marker[0]):
        return set(), []
    folder = t3_adapter.t3_home() / "userdata"
    stamps = []
    for name in ("settings.json", "model-manifest.json"):
        try:
            info = (folder / name).stat()
            stamps.append((info.st_mtime_ns, info.st_size))
        except OSError:
            stamps.append(None)
    key = (str(folder), marker, connection.port, hashlib.sha256(connection.token.encode()).digest(),
           ceiling(settings), may_write(settings), tuple(stamps))
    with _discovery_lock:
        if _discovery[0] != key:
            _discovery = (key, discover_mcp(connection, settings))
        features, models = _discovery[1]
        return features.copy(), models


def discover(legacy_agents=()):
    settings = local_settings()
    # The inventory reads the projection DB directly (not via the MCP list tool), so it
    # is offered whenever the projection exists, independent of any OAuth grant.
    features = ({"listen", "digest", "list"}
                if t3_adapter.t3_home().joinpath("userdata/statev2.sqlite").is_file() else set())
    models = []
    start_via = None
    connection = client()
    if connection:
        mcp_features, models = cached_discovery(connection, settings)
        features.update(mcp_features)
    if connection is None:
        photo, _ = photo_connection(settings)
        if photo:
            try:
                if PHOTO_TOOLS <= tools_available(photo.connect()):
                    features.add("photo")
            except RemoteError:
                pass
    if not models:
        features.discard("start")
        if legacy_allowed(settings) and t3_adapter.command():
            features.add("access")
            models = [dict(instance=agent["instance"], id=model["id"], options=[], runtimeModes=[MODES[-1]])
                      for agent in legacy_agents for model in agent["models"]][:256]
            if models:
                features.add("start")
                start_via = "cli"
    else:
        start_via = "mcp"
    if "photo" in features:
        features.add("photo_group")
    if features & {"answer", "photo", "queue"}:
        features.add("access")
    if not features:
        return None
    result = dict(features=sorted(features), runtimeModes=[m for m in MODES if any(m in x["runtimeModes"] for x in models)],
                  models=models)
    if start_via:
        result.update(startVia=start_via, startRuntimeMode=result["runtimeModes"][0])
    return result


def legacy_allowed(settings):
    return ceiling(settings) == MODES[-1] and configuration() is None


def start_diagnostic():
    import catalog

    projects, agents = t3_adapter.catalog([], installed=catalog.installed, pretty=catalog.pretty)
    info = discover(agents if projects else ())
    if info and info.get("startVia") == "cli":
        return "warn", "CLI", "Phone-started T3 threads run with full access."
    if info and info.get("startVia") == "mcp" and projects:
        return "ok", f"MCP ({info['startRuntimeMode']} default)", ""
    return "skip", "Unavailable", "Check the local T3 grant, permission mode, projects and providers."


def valid_workspace(obj):
    if obj == {"type": "root"}:
        return True
    return (isinstance(obj, dict) and {"type", "baseRef"} <= obj.keys() <= {"type", "baseRef", "branch"}
            and obj["type"] == "worktree" and valid(REF, obj["baseRef"])
            and ".." not in obj["baseRef"] and "//" not in obj["baseRef"]
            and ("branch" not in obj or valid(REF, obj["branch"]) and ".." not in obj["branch"]
                 and "//" not in obj["branch"]))


def launch_arguments(record, model, maximum):
    mode = record.get("runtimeMode")
    allowed = model["runtimeModes"]
    if mode is None:
        mode = next((m for m in MODES if m in allowed), None)
    if mode not in allowed or mode not in MODES[:MODES.index(maximum) + 1]:
        raise RemoteError("Runtime mode exceeds the local phone limit or is unavailable")
    options = record.get("options", [])
    if not isinstance(options, list) or len(options) > 16:
        raise RemoteError("Invalid model options")
    offered = {item["id"]: item["values"] for item in model["options"]}
    seen = set()
    for item in options:
        if not isinstance(item, dict) or set(item) != {"id", "value"}:
            raise RemoteError("Invalid model option")
        key, value = item["id"], item["value"]
        if not isinstance(key, str) or key in seen or not any(
                type(value) is type(v) and value == v for v in offered.get(key, [])):
            raise RemoteError("Unavailable model option")
        seen.add(key)
    workspace = record.get("workspace", {"type": "root"})
    if not valid_workspace(workspace):
        raise RemoteError("Invalid workspace")
    return dict(runtimeMode=mode, modelSelection=dict(instanceId=model["instance"], model=model["id"], options=options),
                workspaceStrategy=workspace)


def requires_confirmation(text, action, confirmed):
    from talkback import risky

    return confirmed is not True and (action in CONFIRMED or bool(text and risky(text)))


def start(record):
    from hook import quiet

    settings = local_settings()
    connection = client()
    try:
        if not all(valid(t3_adapter.SLUG, record.get(key)) for key in ("project", "instance", "model")):
            raise RemoteError("Invalid project, provider or model")
        message = record.get("message")
        if (not isinstance(message, str) or not message.strip() or has_controls(message.replace("\n", ""))
                or len(message.encode()) > 16384):
            raise RemoteError("Invalid Start message")
        if requires_confirmation(message, "start", record.get("confirmed")):
            raise RemoteError("confirmation_required")
        if connection is None and legacy_allowed(settings) and record.get("startVia") in (None, "cli"):
            if (record.get("runtimeMode") not in (None, MODES[-1]) or record.get("options", []) != []
                    or record.get("workspace", {"type": "root"}) != {"type": "root"}):
                raise RemoteError("t3_start_unsupported")
            ok, result = t3_adapter.start(record["project"], record["instance"], record["model"], message)
            if ok:
                quiet.mark_phone_thread(result["thread"])
            return ok, result
        if not connection or not may_write(settings) or record.get("startVia") == "cli":
            raise RemoteError("t3_start_unsupported")
        connection.connect()
        models = offered_models(connection.call("orchestrator_capabilities"), ceiling(settings))
        model = next((m for m in models if (m["instance"], m["id"]) == (record["instance"], record["model"])), None)
        if model is None:
            raise RemoteError("Model is unavailable on the owning machine")
        fields = launch_arguments(record, model, ceiling(settings))
        title = clean(record.get("title") or message.strip().splitlines()[0], 160).strip() or "Hearwire"
        # A deterministic request id dedupes a recovered Start at T3 even when the hub's
        # retry hold has expired: the same intent re-uses the same clientRequestId, so a
        # lost reply cannot seed a duplicate thread after the 300 s hold lapses.
        result = connection.call("t3_thread_launch", **fields, projectId=record["project"], title=title,
                                 message=message, clientRequestId=record.get("client_request_id", record["id"]))
        thread = result.get("threadId")
        if not valid(store.THREAD, thread):
            raise RemoteError(store.START_UNCERTAIN)
        quiet.mark_phone_thread(thread)
        return True, {"thread": thread}
    except RemoteError as exc:
        return False, str(exc)
