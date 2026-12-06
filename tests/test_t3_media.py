import base64
from contextlib import closing
import json
import sqlite3
import uuid

import pytest

import t3_controls
import t3_media
import t3_relay_schema
import relay_writes


@pytest.mark.parametrize("tool_name", ["t3-code.html_render", "mcp__t3-code__html_render"])
def test_bound_projection(tmp_path, monkeypatch, tool_name):
    origin = tmp_path / "userdata"
    assets = origin / "attachments"
    assets.mkdir(parents=True)
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path))
    tid = "t3:fixture"
    own = "t3-fixture-" + str(uuid.uuid4())
    html = own + "-html"
    (assets / (html + ".html")).write_text("<button>Shared</button>")
    (assets / (own + ".png")).write_bytes(b"fixture")
    with closing(sqlite3.connect(origin / "statev2.sqlite")) as con:
        con.executescript("""
        CREATE TABLE orchestration_v2_projection_messages(message_id,role,created_at,payload_json,thread_id);
        CREATE TABLE orchestration_v2_projection_turn_items(turn_item_id,updated_at,payload_json,thread_id,type,status,ordinal);
        """)
        con.execute("INSERT INTO orchestration_v2_projection_messages VALUES(?,?,?,?,?)",
                    ("m1", "assistant", "1", json.dumps(dict(text="caption", attachments=[
                        dict(type="image", id=own, mimeType="image/png")])), tid))
        con.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES(?,?,?,?,?,?,?)",
                    ("m", "4", json.dumps({"messageId": "m1"}), tid, "assistant_message", "completed", 1))
        render = dict(htmlRender=dict(attachmentId=html))
        if tool_name == "mcp__t3-code__html_render":
            render["htmlRender"]["title"] = "Bella · deep violet portrait"
        output = dict(toolName=tool_name, output=render if tool_name == "t3-code.html_render" else dict(structuredContent=render))
        con.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES(?,?,?,?,?,?,?)",
                    ("p1", "2", json.dumps(output), tid, "dynamic_tool", "completed", 2))
        if tool_name == "mcp__t3-code__html_render":
            con.execute("ALTER TABLE orchestration_v2_projection_turn_items ADD COLUMN run_id TEXT")
            con.execute("UPDATE orchestration_v2_projection_turn_items SET run_id=?", ("run:fixture:1",))
        con.commit()
    rows = t3_media.history(tid, 10, str)
    assert [m["id"] for m in rows] == ["m1", "p1"]
    assert all("run" not in row for row in rows)
    linked = t3_media.history(tid, 10, str, turns=True)
    if tool_name == "mcp__t3-code__html_render":
        assert linked == [dict(row, run="run:fixture:1") for row in rows]
    else:
        assert linked == rows
    assert relay_writes.reply_data(dict(kind="read", t3=True, media=True, turns=True), dict(messages=linked))
    assert rows[1]["content"][0].get("name") == render["htmlRender"].get("title")
    assert relay_writes.reply_data(dict(kind="read", t3=True, media=True), dict(messages=rows))
    assert [base64.b64decode(m["content"][0]["bytes"]) for m in rows] == [b"fixture", b"<button>Shared</button>"]
    assert t3_media.shared_block(assets, tid, own, "image/png", 1)["ref"] == own
    part = t3_media.part(tid, own, 2)
    assert base64.b64decode(part["data"]) == b"xture"
    req = dict(op="attachment", thread=tid, ref=own, offset=2)
    assert t3_relay_schema.t3_reply(req, part)
    assert not t3_relay_schema.t3_reply(dict(req, ref=html), part)
    assert base64.b64decode(t3_media.part(tid, html, 8)["data"]) == b"Shared</button>"
    assert t3_media.part("wrong", html, 0) == {"code": "not_found"}
    assert t3_media.part("wrong", own, 0) == {"code": "not_found"}
    assert t3_media.part(tid, own, 4000) == {"code": "not_found"}
    assert not t3_media.history("wrong", 10, str)
    assert not t3_media.shared_block(assets, "another", html, "text/html", 100)
    assert not t3_media.shared_block(assets, tid, "../../outside", "image/png", 100)


def test_photo_once_even_if_no_ack(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    attempt = str(uuid.uuid4())
    image = base64.b64encode(b"\xff\xd8\xffhello\xff\xd9").decode()
    body = dict(thread="fixture", image=image, text="", attempt=attempt)
    assert t3_controls.request_fields("photo", body)["image"] == image
    class Unavailable:
        def call(self, name, **kwargs):
            assert name == "t3_attachment_prepare_upload"
            raise OSError("no ack")
    for _ in range(2):
        assert t3_media.send_photo(Unavailable(), "fixture", body) == {"code": "photo_prepare_failed"}
    with pytest.raises(ValueError):
        t3_controls.request_fields("photo", dict(body, image="invalid"))
    assert t3_relay_schema.t3_reply(dict(op="photo"), dict(ok=True))
    assert not t3_relay_schema.t3_reply(dict(op="photo"), dict(ok=False))


def test_environment_matches_exact_thread():
    env = str(uuid.uuid4())
    url = f"https://app.t3.codes/threads/{env}/t3%3Afixture"
    assert t3_media.environment(url, "t3:fixture") == env
    assert t3_media.environment(url, "other") is None
    assert t3_media.environment(url.replace("app.t3.codes", "attacker.example"), "t3:fixture") is None


def test_second_tap_during_upload_never_stages_a_second_copy(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    entered, finish = Event(), Event()
    calls = []

    class HoldingClient:
        def call(self, operation, **fields):
            assert operation == "t3_attachment_prepare_upload"
            calls.append(operation)
            entered.set()
            assert finish.wait(5)
            raise OSError("upload unavailable before thread write")

    record = dict(attempt=str(uuid.uuid4()), image="/9j/2Q==")
    client = HoldingClient()
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(t3_media.send_photo, client, "fixture", record)
        try:
            assert entered.wait(5)
            assert t3_media.send_photo(client, "fixture", record) == {"code": "photo_unconfirmed"}
        finally:
            finish.set()
        assert first.result() == {"code": "photo_prepare_failed"}
    assert len(calls) == 1
    assert t3_media.send_photo(client, "fixture", record) == {"code": "photo_prepare_failed"}
    assert len(calls) == 2


@pytest.mark.parametrize("reply", ["disconnect", {}, {"threadId": "different", "messageId": "m"}])
def test_no_resend_after_lost_t3_ack(tmp_path, monkeypatch, reply):
    import t3_peer
    from types import SimpleNamespace

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    calls = []
    image = b"\xff\xd8\xfffixture\xff\xd9"
    ticket = dict(relativeUrl="/api/attachments/upload/test-ticket", attachmentId="fixture-attachment")
    def call(name, **params):
        calls.append(name)
        if name == "t3_attachment_prepare_upload":
            assert params["upload"]["sizeBytes"] == len(image)
            return ticket
        if name == "t3_attachment_discard":
            return {}
        assert name == "t3_thread_send_attachments"
        assert params["threadId"] == "fixture"
        assert params["attachments"][0]["id"] == ticket["attachmentId"] and params["message"] == ""
        if reply == "disconnect":
            raise OSError("lost reply after send")
        return reply
    def post(verb, path, data, headers):
        assert verb == "POST" and path == ticket["relativeUrl"] and data == image
        assert "Authorization" not in headers
    conn = SimpleNamespace(request=post, getresponse=lambda: SimpleNamespace(status=204), close=lambda: None)
    monkeypatch.setattr(t3_media.http.client, "HTTPConnection", lambda *args, **kwargs: conn)
    monkeypatch.setattr(t3_peer, "connect_verified", lambda connection, port: None)
    record = dict(image=base64.b64encode(image).decode(), attempt=str(uuid.uuid4()))
    client = SimpleNamespace(call=call, port=3783)
    assert t3_media.send_photo(client, "fixture", record) == {"code": "photo_unconfirmed"}
    assert t3_media.send_photo(client, "fixture", record) == {"code": "photo_unconfirmed"}
    assert calls == ["t3_attachment_prepare_upload", "t3_thread_send_attachments"]


def test_other_origin_cannot_resolve_photo_or_shared_asset():
    from types import SimpleNamespace
    service = SimpleNamespace(catalog=lambda _: {"t3Remote": {"features": ["photo"]}},
                              inbox=SimpleNamespace(find=lambda o, t: None),
                              live_sessions=lambda: [dict(origin="source", thread="fixture", t3=True)],
                              borderline_hold=lambda _: False)
    handler = SimpleNamespace(device="phone", device_form="phone", hub=service,
                              reply=lambda value, status=200: (status, value))
    handler.path = "/v1/t3/attachment?origin=other&thread=fixture&offset=0&ref=image"
    assert t3_controls.handle(handler, "GET")[0] == 404
    handler.path = "/v1/t3/photo"
    handler.body = lambda _: dict(origin="other", thread="fixture", text="", image="/9j/2Q==", attempt=str(uuid.uuid4()))
    assert t3_controls.handle(handler, "POST")[0] == 404


def test_photo_enrollment_is_separate_from_thread_controls(tmp_path, monkeypatch):
    import t3_credentials as credentials
    import t3_remote as remote

    monkeypatch.setattr(credentials, "path", lambda: tmp_path / "private" / "t3-mcp.json")
    monkeypatch.delenv(credentials.PORT, raising=False)
    monkeypatch.delenv(credentials.TOKEN, raising=False)
    settings = {"t3_phone_runtime_mode": "full-access"}
    credentials.save(3773, "fixture-photo-grant-" * 3, photo_only=True)
    photo, ceiling = remote.photo_connection(settings)
    assert photo.port == 3773 and ceiling == "approval-required"
    assert not remote.may_write(settings) and remote.client() is None and remote.legacy_allowed(settings)
    assert remote.photo_connection(dict(settings, t3_phone_mcp_write=False))[0] is None
    credentials.save(3773, "read-only-control-grant-" * 3)
    assert remote.photo_connection(settings)[0] is None


def test_portrait_gallery_reconciles_only_present_editor_images(tmp_path, monkeypatch):
    import t3_adapter
    home = tmp_path / "userdata"
    assets = home / "attachments"
    assets.mkdir(parents=True)
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path))
    tid = "windows:four"
    names = [f"IMG_{1081+i}.png" for i in range(4)]
    markers = [f"![{name}](t3-context://v1/image/{uuid.uuid4()})" for name in names]
    meta = []
    for i, name in enumerate(names):
        ident = "windows-four-" + str(uuid.uuid4())
        (assets / (ident + ".png")).write_bytes(bytes([i]) * 140000)
        meta.append(dict(type="image", name=name, id=ident, mimeType="image/png"))
    caption = "Review **these screenshots**. See [notes](https://example.org)."
    with sqlite3.connect(home / "statev2.sqlite") as db:
        db.execute("CREATE TABLE orchestration_v2_projection_messages(message_id,role,created_at,payload_json,thread_id)")
        db.execute("CREATE TABLE orchestration_v2_projection_turn_items(turn_item_id,updated_at,payload_json,thread_id,type,status,ordinal)")
        db.execute("INSERT INTO orchestration_v2_projection_messages VALUES(?,?,?,?,?)",
                   ("m", "user", "now", json.dumps(dict(text="\n".join(markers + [caption]), attachments=meta)), tid))
        db.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES(?,?,?,?,?,?,?)",
                   ("item", "now", '{"messageId":"m"}', tid, "user_message", "completed", 1))
    for _ in range(2):
        row, = t3_media.history(tid, 5, str)
        assert row["text"] == caption and row["id"] == "m"
        assert [b["name"] for b in row["content"]] == names
        for i, b in enumerate(row["content"]):
            assert b["size"] == 140000 and b["ref"] == meta[i]["id"]
            data = b.get("bytes") or t3_media.part(tid, b["ref"], 0)["data"]
            assert base64.b64decode(data) == bytes([i]) * b["size"]
    blocks = row["content"]
    for literal in ["`"+markers[0]+"`", "\\"+markers[0], "~~~\n"+markers[0]+"\n~~~", "    "+markers[0]]:
        assert t3_media.attachment_caption(literal, blocks) == literal
    assert t3_media.attachment_caption(markers[0].replace(names[0], "missing.png"), blocks).startswith("![missing.png]")
    (assets / (meta[2]["id"] + ".png")).unlink()
    row, = t3_media.history(tid, 5, str)
    assert row["content"][2] == {"type": "image", "name": names[2]} and row["text"] == caption


@pytest.mark.parametrize("fail_second", [True, False])
def test_group_prepares_all_before_one_native_send(tmp_path, monkeypatch, fail_second):
    from types import SimpleNamespace
    import t3_peer
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    photos = [b"\xff\xd8\xff" + bytes([n]) + b"\xff\xd9" for n in (1, 2)]
    record = dict(images=[base64.b64encode(p).decode() for p in photos], attempt=str(uuid.uuid4()), text="pair")
    prepared, posted, sent, discarded = [], [], [], []
    def call(tool, **params):
        if tool == "t3_attachment_prepare_upload":
            prepared.append(params["upload"]["name"])
            key = str(len(prepared))
            return dict(relativeUrl="/api/attachments/upload/" + key, attachmentId=key)
        if tool == "t3_attachment_discard":
            discarded.append(params["attachmentId"])
            return {}
        assert tool == "t3_thread_send_attachments"
        sent.append(params)
        return dict(threadId="fixture", messageId="m")
    conn = SimpleNamespace(request=lambda method, path, data, headers: posted.append(data),
                           getresponse=lambda: SimpleNamespace(status=500 if fail_second and len(posted) == 2 else 201),
                           close=lambda: None)
    monkeypatch.setattr(t3_media.http.client, "HTTPConnection", lambda *a, **k: conn)
    monkeypatch.setattr(t3_peer, "connect_verified", lambda *a: None)
    client = SimpleNamespace(call=call, port=3773)
    result = t3_media.send_photo(client, "fixture", record)
    assert prepared == ["Photo 1.jpg", "Photo 2.jpg"] and posted == photos
    if fail_second:
        assert result == {"code": "photo_prepare_failed"} and not sent and discarded == ["1", "2"]
    else:
        assert result == {"ok": True} and len(sent) == 1 and sent[0]["message"] == "pair"
        assert [a["id"] for a in sent[0]["attachments"]] == ["1", "2"]
    for invalid in (dict(record, image=record["images"][0]), dict(record, images=[]), dict(record, images=record["images"]*3)):
        with pytest.raises(ValueError):
            t3_media.photo_batch(invalid)
