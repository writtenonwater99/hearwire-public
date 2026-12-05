"""Desktop thread control, photo sending, and native approval powers."""
import base64
from email.message import Message
import hashlib
import io
import json
import time
from types import SimpleNamespace
from unittest.mock import Mock
import uuid

import pytest

import approvals
import device_scope
import hub
import hub_store as store
import relay_writes
import t3_controls
import t3_media
import t3_remote
import talkback
import windows_acl
from test_approvals import APP, COMMAND, RELAY_KEY, create as create_approval, take as take_approval
from test_delivery_receipts import KEY, request as http_request, running
from test_desktop_scope import tray
from test_hub import api, json_reply, legacy_hub
from test_t3_remote import MCP, REQUEST, THREAD


JPEG_ONE = base64.b64encode(b"\xff\xd8\xff\xe0one\xff\xd9").decode("ascii")
JPEG_TWO = base64.b64encode(b"\xff\xd8\xff\xe0two\xff\xd9").decode("ascii")


@pytest.fixture
def desktop_t3(tray, api, monkeypatch):
    clients = {"laptop": MCP(), "mac": MCP()}
    sessions = [
        dict(origin=origin, thread=THREAD, t3=True, title="Same name", online=True)
        for origin in clients
    ]
    monkeypatch.setattr(api.hub, "live_sessions", lambda: api.hub.cards.sessions(sessions))
    monkeypatch.setattr(
        api.hub.inbox,
        "find",
        lambda origin, tid: {"t3": True, "origin": origin, "thread": tid}
        if origin in clients and tid == THREAD
        else None,
    )
    features = [
        "access", "answer", "archive", "detail", "digest", "interrupt",
        "list", "listen", "organize", "photo", "photo_group", "questions",
        "queue", "rename", "restart", "search", "steer",
    ]
    monkeypatch.setattr(api.hub, "catalog", lambda origin: {"t3Remote": {"features": features}} if origin in clients else None)
    settings = {"t3_phone_mcp_write": True}
    monkeypatch.setattr(t3_remote, "local_settings", lambda: settings)
    monkeypatch.setattr(device_scope, "settings", lambda: settings)
    monkeypatch.setattr(t3_remote, "tools_available", lambda _: t3_remote.PHOTO_TOOLS | set(t3_remote.FEATURES.values()))

    calls = []

    def command(origin, kind, fields, **kwargs):
        assert kind == t3_controls.KIND
        calls.append((origin, fields))
        if fields.get("op") == "photo":
            return {"status": "ok", "data": {"ok": True}}
        if fields.get("op") in ("listen", "listen_state"):
            return {"status": "ok", "data": {"ok": True, "listen": fields.get("listen", "auto")}}
        if fields.get("op") == "digest":
            return {"status": "ok", "data": {"count": 0, "threads": []}}
        if fields.get("op") == "speak_digest":
            return {"status": "ok", "data": {"ok": True}}
        monkeypatch.setattr(t3_remote, "client", lambda: clients[origin])
        monkeypatch.setattr(t3_remote, "photo_connection", lambda _: (clients[origin], "approval-required"))
        req = dict(fields, to=origin, id=uuid.uuid4().hex, at=time.time(), kind=kind)
        result = talkback.handle(req, origin)
        assert relay_writes.reply_data(req, result["data"])
        return result

    monkeypatch.setattr(api.hub, "command", command)
    return SimpleNamespace(tray=tray, api=api, settings=settings, clients=clients, calls=calls)


def _setup_mcp_photo_session(service, origin, thread):
    service.cards.register(origin, dict(thread=thread, title="Editor", agent="codex"))
    with service.cards.transaction() as db:
        db.execute(
            "INSERT INTO photo_receivers VALUES (?,?,?,?,?)",
            (origin, thread, "proof-hash", time.time() + 120, 4),
        )


def test_unauthorized_desktop_refused_on_t3_cards_and_approvals(desktop_t3, monkeypatch):
    tray = desktop_t3.tray
    settings = desktop_t3.settings
    mcp_thread = "mcp:" + "b" * 32
    _setup_mcp_photo_session(tray.hub, "laptop", mcp_thread)

    # Even with desktop_cross_machine set, missing t3_desktop_devices must keep everything forbidden.
    settings["desktop_cross_machine"] = ["laptop"]

    for route, payload in (
        ("/v1/t3/photo", dict(origin="laptop", thread=THREAD, image=JPEG_ONE, attempt=str(uuid.uuid4()), confirmed=True)),
        ("/v1/cards/photo", dict(origin="laptop", thread=mcp_thread, image=JPEG_ONE, attempt=str(uuid.uuid4()), confirmed=True)),
        ("/v1/t3/action", dict(origin="laptop", thread=THREAD, action="queue", text="Check status", confirmed=True)),
        ("/v1/t3/action", dict(origin="mac", thread=THREAD, action="queue", text="Check status", confirmed=True)),
    ):
        resp = tray("POST", route, payload)
        assert json_reply(resp, 403)["code"] == "forbidden"

    assert json_reply(tray("GET", APP), 403)["code"] == "forbidden"
    assert json_reply(tray("GET", f"{APP}/{'a' * 32}"), 403)["code"] == "forbidden"
    assert json_reply(tray("POST", f"{APP}/{'a' * 32}/answer", {"decision": "deny"}), 403)["code"] == "forbidden"
    assert desktop_t3.calls == []


def test_authorized_desktop_thread_access_photos_and_actions(desktop_t3):
    tray = desktop_t3.tray
    settings = desktop_t3.settings
    settings["t3_desktop_devices"] = ["laptop"]

    # Own origin ready; cross-origin still blocked without desktop_cross_machine.
    own_access = json_reply(tray("GET", f"/v1/thread/access?origin=laptop&thread={THREAD}"))
    assert own_access["photos"] == dict(state="ready", maxCount=t3_media.MAX_PHOTOS, maxTotalBytes=t3_media.MAX_IMAGE)
    assert own_access["answer"] == {"state": "ready"}
    assert json_reply(tray("GET", f"/v1/t3/access?origin=laptop&thread={THREAD}"))["photo"] is True
    assert json_reply(tray("GET", f"/v1/thread/access?origin=mac&thread={THREAD}"), 403)["code"] == "forbidden"
    assert json_reply(
        tray("POST", "/v1/t3/photo", dict(origin="mac", thread=THREAD, image=JPEG_ONE, attempt=str(uuid.uuid4()), confirmed=True)),
        403,
    )["code"] == "forbidden"

    # Opt into cross-machine access as well.
    settings["desktop_cross_machine"] = ["laptop"]

    for origin in ("laptop", "mac"):
        snap = json_reply(tray("GET", f"/v1/thread/access?origin={origin}&thread={THREAD}"))
        assert snap["photos"] == dict(state="ready", maxCount=t3_media.MAX_PHOTOS, maxTotalBytes=t3_media.MAX_IMAGE)
        assert snap["answer"] == {"state": "ready"}

        t3_snap = json_reply(tray("GET", f"/v1/t3/access?origin={origin}&thread={THREAD}"))
        assert t3_snap["photo"] is True and t3_snap["answer"] is True

        # Single JPEG and multi-photo batch on /v1/t3/photo.
        assert json_reply(tray("POST", "/v1/t3/photo", dict(
            origin=origin, thread=THREAD, image=JPEG_ONE, text="one", attempt=str(uuid.uuid4()), confirmed=True,
        ))) == {"ok": True}
        assert json_reply(tray("POST", "/v1/t3/photo", dict(
            origin=origin, thread=THREAD, images=[JPEG_ONE, JPEG_TWO], text="batch",
            attempt=str(uuid.uuid4()), confirmed=True,
        ))) == {"ok": True}

        # All T3 thread mutation actions succeed on own and cross-machine origins.
        for payload in (
            dict(origin=origin, thread=THREAD, action="answer", requestId=REQUEST, answers={"plan": ["Continue"]}, confirmed=True),
            dict(origin=origin, thread=THREAD, action="queue", text="Queued follow-up", confirmed=True),
            dict(origin=origin, thread=THREAD, action="steer", text="Steer now", confirmed=True),
            dict(origin=origin, thread=THREAD, action="interrupt", confirmed=True),
            dict(origin=origin, thread=THREAD, action="restart", text="Restart cleanly", confirmed=True),
            dict(origin=origin, thread=THREAD, action="rename", text="Renamed thread", confirmed=True),
            dict(origin=origin, thread=THREAD, action="archive", confirmed=True),
        ):
            assert json_reply(tray("POST", "/v1/t3/action", payload)) == {"ok": True}

        desktop_t3.clients[origin].info["archived"] = True
        assert json_reply(tray("POST", "/v1/t3/action", dict(
            origin=origin, thread=THREAD, action="unarchive", confirmed=True,
        ))) == {"ok": True}
        desktop_t3.clients[origin].info["archived"] = False

    # Listen and digest remain own-origin only even when desktop_cross_machine + t3_desktop_devices are set.
    assert json_reply(tray("GET", f"/v1/t3/listen?origin=laptop&thread={THREAD}"))["listen"] == "auto"
    assert json_reply(tray("POST", "/v1/t3/listen", dict(origin="laptop", thread=THREAD, listen="off", confirmed=True)))["ok"] is True
    assert json_reply(tray("GET", "/v1/t3/digest?origin=laptop"))["count"] == 0
    assert json_reply(tray("POST", "/v1/t3/digest", dict(origin="laptop", confirmed=True))) == {"ok": True}

    assert json_reply(tray("GET", f"/v1/t3/listen?origin=mac&thread={THREAD}"), 403)["code"] == "forbidden"
    assert json_reply(tray("POST", "/v1/t3/listen", dict(origin="mac", thread=THREAD, listen="off", confirmed=True)), 403)["code"] == "forbidden"
    assert json_reply(tray("GET", "/v1/t3/digest?origin=mac"), 403)["code"] == "forbidden"
    assert json_reply(tray("POST", "/v1/t3/digest", dict(origin="mac", confirmed=True)), 403)["code"] == "forbidden"

    # Cross-machine catalog exposes thread control features, not listen/digest.
    mac_cat = json_reply(tray("GET", "/v1/machines/mac/catalog"))["t3Remote"]["features"]
    assert {"queue", "steer", "answer", "photo", "photo_group", "organize", "rename"} <= set(mac_cat)
    assert "listen" not in mac_cat and "digest" not in mac_cat


def test_authorized_desktop_cards_photo_own_and_cross_machine(desktop_t3):
    tray = desktop_t3.tray
    settings = desktop_t3.settings
    settings["t3_desktop_devices"] = ["laptop"]

    Image = pytest.importorskip("PIL.Image")
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(buf, "JPEG")
    valid_jpeg = base64.b64encode(buf.getvalue()).decode("ascii")

    own_thread = "mcp:" + "c" * 32
    mac_thread = "mcp:" + "d" * 32
    _setup_mcp_photo_session(tray.hub, "laptop", own_thread)
    _setup_mcp_photo_session(tray.hub, "mac", mac_thread)

    # Cross-origin blocked without desktop_cross_machine.
    assert json_reply(tray("POST", "/v1/cards/photo", dict(
        origin="mac", thread=mac_thread, image=valid_jpeg, text="Blocked",
        attempt=str(uuid.uuid4()), confirmed=True,
    )), 403)["code"] == "forbidden"

    settings["desktop_cross_machine"] = ["laptop"]
    for origin, mcp_thread in (("laptop", own_thread), ("mac", mac_thread)):
        access = json_reply(tray("GET", f"/v1/thread/access?origin={origin}&thread={mcp_thread}"))
        assert access["photos"] == dict(state="ready", maxCount=4, maxTotalBytes=t3_media.MAX_IMAGE)

        assert tray("POST", "/v1/cards/photo", dict(
            origin=origin, thread=mcp_thread, image=valid_jpeg,
            text="Single screenshot", attempt=str(uuid.uuid4()), confirmed=True,
        )).status == 202
        assert tray("POST", "/v1/cards/photo", dict(
            origin=origin, thread=mcp_thread, images=[valid_jpeg, valid_jpeg],
            text="Batch screenshots", attempt=str(uuid.uuid4()), confirmed=True,
        )).status == 202


@pytest.fixture
def approval_desktop_env(tmp_path, monkeypatch):
    monkeypatch.setattr(windows_acl, "check_open_file", lambda path, stream: path.is_relative_to(tmp_path))
    monkeypatch.setattr(approvals, "DENY_GRACE", 0)
    service = hub.Hub(tmp_path, render_phone=False, verification=Mock())
    settings = {}
    monkeypatch.setattr(t3_remote, "local_settings", lambda: settings)
    monkeypatch.setattr(device_scope, "settings", lambda: settings)

    def registry(name, values):
        store.write(tmp_path / name, json.dumps({
            hashlib.sha256(token.encode()).hexdigest(): entry for token, entry in values.items()
        }), private=True)

    registry("tokens.json", {
        "owner": {"device": "phone", "form": "phone"},
        "desk-token": {"device": "desk", "form": "desktop"},
    })
    registry("rich-relays.json", {
        "desk": {"origin": "desk"},
        "peer": {"origin": "peer"},
    })

    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    private = ec.generate_private_key(ec.SECP256R1())
    public = private.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    store.write(tmp_path / approvals.ENROLLMENT, json.dumps({
        "device": "phone", "public_key": base64.b64encode(public).decode(),
    }), private=True)

    config = dict(
        phone_approvals=True,
        decision_transport="isolated",
        activation="e" * 32,
        relay_keys={"desk": RELAY_KEY, "peer": "b" * 64},
    )

    def save(**overrides):
        config.update(overrides)
        store.write(tmp_path / approvals.POLICY, json.dumps(config), private=True)

    save()

    def request(method, route, data=None, *, token="owner", media="application/json", headers=()):
        handler = object.__new__(hub.Handler)
        handler.server = SimpleNamespace(hub=service)
        handler.path, handler.command = route, method
        handler.headers = Message()
        for k, v in headers:
            handler.headers[k] = v
        handler.headers["Authorization"] = "Bearer " + token
        handler.headers["Content-Type"] = media
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        handler.headers["Content-Length"] = str(len(raw))
        handler.connection, handler.rfile = Mock(), io.BytesIO(raw)
        handler.reply = Mock()
        getattr(handler, "do_" + method)()
        handler.reply.assert_called_once()
        args = handler.reply.call_args.args
        return (args[1] if len(args) > 1 else 200), args[0]

    request.hub = service
    request.save = save
    request.settings = settings
    request.root = tmp_path
    return request


def test_desktop_approvals_visibility_deny_approve_and_origin_scoping(approval_desktop_env):
    req = approval_desktop_env
    own_item = create_approval(req, COMMAND, token="desk")
    peer_item = create_approval(req, COMMAND, token="peer")

    # 1. Desktop not in t3_desktop_devices is refused with 403 forbidden.
    assert req("GET", APP, token="desk-token") == (403, {"error": "forbidden", "code": "forbidden"})
    assert req("GET", f"{APP}/{own_item['id']}", token="desk-token") == (403, {"error": "forbidden", "code": "forbidden"})
    assert req("POST", f"{APP}/{own_item['id']}/answer", {"decision": "deny"}, token="desk-token") == (
        403, {"error": "forbidden", "code": "forbidden"},
    )

    # 2. Authorize desktop in t3_desktop_devices (own origin only, desktop_approvals off).
    req.settings["t3_desktop_devices"] = ["desk"]
    status, listing = req("GET", APP, token="desk-token")
    assert status == 200
    assert listing["enabled"] is True and listing["desktop_approve"] is False
    assert [row["id"] for row in listing["requests"]] == [own_item["id"]]

    # Phone schema stays untouched (no desktop_approve key).
    p_status, phone_listing = req("GET", APP, token="owner")
    assert p_status == 200 and set(phone_listing) == {"enabled", "requests"}
    assert {row["id"] for row in phone_listing["requests"]} == {own_item["id"], peer_item["id"]}

    # Detail works on own origin, blocked on cross-origin without desktop_cross_machine.
    assert req("GET", f"{APP}/{own_item['id']}", token="desk-token")[0] == 200
    assert req("GET", f"{APP}/{peer_item['id']}", token="desk-token") == (403, {"error": "forbidden", "code": "forbidden"})
    assert req("POST", f"{APP}/{peer_item['id']}/answer", {"decision": "deny"}, token="desk-token") == (
        403, {"error": "forbidden", "code": "forbidden"},
    )

    # Voice and settings endpoints remain refused for desktop even when authorized.
    assert req("POST", f"{APP}/{own_item['id']}/voice", b"RIFF", token="desk-token", media="audio/wav")[0] == 403
    assert req("POST", f"{APP}/settings", {"phone_approvals": False}, token="desk-token")[0] == 403

    # Approve is refused without desktop_approvals=True; deny is always allowed.
    assert req("POST", f"{APP}/{own_item['id']}/answer", {"decision": "approve", "confirmed": True}, token="desk-token") == (
        403, {"error": "device_auth_required", "code": "device_auth_required"},
    )
    assert req("POST", f"{APP}/{own_item['id']}/answer", {"decision": "deny"}, token="desk-token") == (
        200, {"id": own_item["id"], "state": "denied"},
    )
    assert take_approval(req, own_item, token="desk")[1]["state"] == "denied"

    # 3. Enable desktop_approvals=True + desktop_cross_machine=["desk"].
    req.save(desktop_approvals=True)
    req.settings["desktop_cross_machine"] = ["desk"]
    status, listing = req("GET", APP, token="desk-token")
    assert status == 200 and listing["enabled"] is True and listing["desktop_approve"] is True
    assert [row["id"] for row in listing["requests"]] == [peer_item["id"]]
    assert req("GET", f"{APP}/{peer_item['id']}", token="desk-token")[0] == 200

    # Approve requires confirmed=True.
    assert req("POST", f"{APP}/{peer_item['id']}/answer", {"decision": "approve"}, token="desk-token") == (
        403, {"error": "device_auth_required", "code": "device_auth_required"},
    )
    assert req("POST", f"{APP}/{peer_item['id']}/answer", {"decision": "approve", "confirmed": True}, token="desk-token") == (
        200, {"id": peer_item["id"], "state": "approve_pending"},
    )
    assert take_approval(req, peer_item, token="peer")[1]["state"] == "approved"

    # 4. Phone caller still requires P-256 signature even when desktop_approvals=True.
    phone_item = create_approval(req, COMMAND, token="desk")
    assert req("POST", f"{APP}/{phone_item['id']}/answer", {"decision": "approve", "confirmed": True}, token="owner") == (
        403, {"error": "device_auth_required", "code": "device_auth_required"},
    )


def test_desktop_approvals_standalone_without_phone_enrollment_and_revocation(approval_desktop_env):
    req = approval_desktop_env
    req.settings["t3_desktop_devices"] = ["desk"]
    (req.root / approvals.ENROLLMENT).unlink()
    req.save(phone_approvals=False, desktop_approvals=True)

    item = create_approval(req, COMMAND, token="desk")
    # Phone cannot see or approve standalone desktop approvals.
    assert req("GET", APP, token="owner") == (200, {"enabled": False, "requests": []})
    assert req("GET", f"{APP}/{item['id']}", token="owner")[0] == 404

    # Desktop sees and approves it.
    status, listing = req("GET", APP, token="desk-token")
    assert status == 200 and listing["enabled"] is True and listing["desktop_approve"] is True
    assert [row["id"] for row in listing["requests"]] == [item["id"]]
    assert req("POST", f"{APP}/{item['id']}/answer", {"decision": "approve", "confirmed": True}, token="desk-token") == (
        200, {"id": item["id"], "state": "approve_pending"},
    )

    # Disabling desktop_approvals before take() closes the pending desktop approval.
    req.save(desktop_approvals=False)
    assert take_approval(req, item, token="desk")[0] in (403, 409)

    # When completely disabled, desktop gets enabled=False and desktop_approve=False.
    assert req("GET", APP, token="desk-token") == (200, {"enabled": False, "desktop_approve": False, "requests": []})


def test_desktop_idempotency_receipts_for_cross_machine_actions_and_approvals(approval_desktop_env):
    req = approval_desktop_env
    req.settings["t3_desktop_devices"] = ["desk"]
    req.settings["desktop_cross_machine"] = ["desk"]
    req.save(desktop_approvals=True)

    peer_item = create_approval(req, COMMAND, token="peer")
    with running(req.hub) as server:
        path = f"{APP}/{peer_item['id']}/answer"
        body = {"decision": "approve", "confirmed": True}
        status, first = http_request(server, "POST", path, body, token="desk-token", key=KEY)
        assert status == 200 and first["state"] == "approve_pending"
        assert first["receipt"]["outcome"] == "settled" and first["receipt"]["origin"] == "peer"
        # Replay succeeds while authorized.
        status, replay = http_request(server, "POST", path, body, token="desk-token", key=KEY)
        assert status == 200 and replay["replayed"] is True and replay["receipt"] == first["receipt"]
        # Lookup hides receipt if cross-machine permission is revoked.
        req.settings["desktop_cross_machine"] = []
        status, hidden = http_request(server, "GET", f"/v1/delivery-receipts/{KEY}", token="desk-token")
        assert status == 200 and hidden["outcome"] == "unknown"


def test_desktop_idempotency_receipts_for_cross_machine_t3_action_and_photo(desktop_t3):
    tray = desktop_t3.tray
    settings = desktop_t3.settings
    settings["t3_desktop_devices"] = ["laptop"]
    settings["desktop_cross_machine"] = ["laptop"]
    key_action = "1" * 32
    key_photo = "2" * 32

    with running(tray.hub) as server:
        action_body = dict(origin="mac", thread=THREAD, action="queue", text="Remote follow-up", confirmed=True)
        status, first = http_request(server, "POST", "/v1/t3/action", action_body, token="tray", key=key_action)
        assert status == 200 and first["ok"] is True
        assert first["receipt"]["outcome"] == "queued" and first["receipt"]["origin"] == "mac"
        status, replay = http_request(server, "POST", "/v1/t3/action", action_body, token="tray", key=key_action)
        assert status == 200 and replay["replayed"] is True and replay["receipt"] == first["receipt"]

        photo_body = dict(origin="mac", thread=THREAD, image=JPEG_ONE, text="Photo", attempt=str(uuid.uuid4()), confirmed=True)
        status, first_photo = http_request(server, "POST", "/v1/t3/photo", photo_body, token="tray", key=key_photo)
        assert status == 200 and first_photo["ok"] is True
        assert first_photo["receipt"]["outcome"] == "settled" and first_photo["receipt"]["origin"] == "mac"
        status, replay_photo = http_request(server, "POST", "/v1/t3/photo", photo_body, token="tray", key=key_photo)
        assert status == 200 and replay_photo["replayed"] is True and replay_photo["receipt"] == first_photo["receipt"]

        # Revoking t3_desktop_devices hides both receipts from lookup.
        settings["t3_desktop_devices"] = []
        assert http_request(server, "GET", f"/v1/delivery-receipts/{key_action}", token="tray")[1]["outcome"] == "unknown"
        assert http_request(server, "GET", f"/v1/delivery-receipts/{key_photo}", token="tray")[1]["outcome"] == "unknown"


def test_desktop_approval_sse_scoping_and_phone_disable_rotation(approval_desktop_env):
    import queue

    req = approval_desktop_env
    phone_q, desk_q, unauth_desk_q = queue.Queue(maxsize=8), queue.Queue(maxsize=8), queue.Queue(maxsize=8)
    req.hub.clients[phone_q] = "phone"
    req.hub.clients[desk_q] = "desk"
    req.hub.control_clients.add(desk_q)
    req.hub.clients[unauth_desk_q] = "other-desk"
    req.hub.control_clients.add(unauth_desk_q)

    req.settings["t3_desktop_devices"] = ["desk"]
    req.settings["desktop_cross_machine"] = []

    # Own-origin approval reaches both phone and authorized desktop without leaking _scope_origin.
    own_item = create_approval(req, COMMAND, token="desk")
    ev_phone, payload_phone = phone_q.get_nowait()
    ev_desk, payload_desk = desk_q.get_nowait()
    assert ev_phone == ev_desk == "approval"
    assert payload_phone == payload_desk == {"id": own_item["id"], "state": "pending"}
    assert unauth_desk_q.empty()

    # Cross-origin approval is blocked from desktop SSE until desktop_cross_machine permits it.
    peer_item = create_approval(req, COMMAND, token="peer")
    assert phone_q.get_nowait()[1]["id"] == peer_item["id"]
    assert desk_q.empty()

    req.settings["desktop_cross_machine"] = ["desk"]
    peer_item2 = create_approval(req, COMMAND, token="peer")
    assert desk_q.get_nowait()[1] == {"id": peer_item2["id"], "state": "pending"}

    # Disabling phone approvals while desktop_approvals is True rotates activation instead of breaking with 503.
    req.save(desktop_approvals=True)
    assert req("POST", "/v1/approvals/settings", {"phone_approvals": False}, token="owner")[0] == 200
    status, listing = req("GET", APP, token="desk-token")
    assert status == 200 and listing["enabled"] is True and listing["desktop_approve"] is True
    ok, _ = approvals.doctor_status(req.root)
    assert ok is True
