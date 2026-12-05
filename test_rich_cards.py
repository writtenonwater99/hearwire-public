from concurrent.futures import ThreadPoolExecutor
from email.message import Message
import hashlib
import io
import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import hub
import rich_cards as rc


THREAD = "mcp:" + "a" * 32
CID = "b" * 32
BLOCK = dict(type="ask", question="Which color?", options=["Red", "Blue"])


@pytest.fixture
def api(tmp_path, monkeypatch):
    service = hub.Hub(tmp_path, render_phone=False, verification=Mock())
    hub.store.write(tmp_path / "speaker", "phone")
    service.changed()
    monkeypatch.setattr(hub, "_decode", lambda path: object())
    service.verification.verify_pcm.return_value = "off"
    service.transcribe = Mock(return_value=("two", "en"))
    service.stt.transcribe_pcm = service.transcribe
    digest = lambda token: hashlib.sha256(token.encode()).hexdigest()
    hub.store.write(tmp_path / "tokens.json", json.dumps({
        digest("app"): {"device": "phone"}, digest("other-app"): {"device": "tablet"}}))
    hub.store.write(tmp_path / "rich-relays.json", json.dumps({
        digest("relay"): {"origin": "desk"}, digest("relay2"): {"origin": "other"}}))

    def request(method, path, data=None, token="app", mime="application/json", **headers):
        h = object.__new__(hub.Handler)
        h.server = SimpleNamespace(hub=service)
        h.path, h.command = "/v1/" + path, method
        h.headers = Message()
        for k, v in headers.items():
            h.headers[k] = v
        h.headers["Authorization"] = "Bearer " + token
        h.headers["Content-Type"] = mime
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        h.headers["Content-Length"] = str(len(body))
        h.connection, h.rfile = Mock(), io.BytesIO(body)
        result = []
        h.reply = lambda obj, status=200, content_type=None: result.append((status, obj))
        getattr(h, "do_" + method)()
        assert len(result) == 1
        return result[0]
    request.hub = service
    return request


def register(api, thread=THREAD, token="relay"):
    return api("POST", "relay/session", dict(thread=thread, title="Editor", agent="test"), token)


def publish(api, block=BLOCK, cid=CID):
    return api("POST", "relay/cards", dict(thread=THREAD, content=block, id=cid), "relay")


def test_wire_permissions_and_projection(api):
    assert register(api, token="app")[0] == 401
    assert register(api, thread="native")[0] == 400
    assert register(api)[0] == 200
    assert api("POST", "relay/previews", {}, "relay")[0] == 422
    assert api("GET", "relay/inbox?thread="+THREAD, token="relay2")[0] == 404
    with api.hub.subscribe() as q:
        q.get_nowait()
        assert publish(api) == (201, dict(id=CID, state="pending"))
        assert q.get_nowait() == ("thread.changed", dict(id=CID, origin="desk", thread=THREAD))
        assert publish(api)[1]["state"] == "pending"
        assert q.empty()
    qstr = "?origin=desk&thread=" + THREAD
    item = api("GET", "thread"+qstr)[1]
    assert item["session"]["readable"] and item["session"]["route"] == "mcp"
    msg, = item["messages"]
    assert msg["text"] == BLOCK["question"]
    assert api("GET", "cards"+qstr)[1] == dict(pending=[msg], cards=[msg])
    assert api("GET", "relay/cards/"+CID, token="app")[0] == 401
    assert api("GET", "relay/cards/"+CID, token="relay2")[0] == 404
    assert api("GET", "cards/"+CID, token="relay")[0] == 401
    assert api("POST", "relay/cards/"+CID+"/cancel", {}, "relay2")[0] == 404
    assert api("POST", "cards/"+CID+"/answer", dict(index=True, requestId="x"))[0] == 400
    assert api("POST", "cards/"+CID+"/answer", dict(index=0, requestId="x"), mime="text/plain")[0] == 415
    assert api("DELETE", "cards"+qstr)[0] == 200
    assert api("GET", "cards/"+CID)[0] == 404


def test_first_answer_atomic_and_durable(api):
    register(api)
    publish(api)
    def answer(i):
        return api("POST", "cards/"+CID+"/answer", dict(index=i, requestId=str(i)))
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(answer, [0, 1]))
    assert sorted(status for status, _ in results) == [200, 409]
    winner = next(obj for status, obj in results if status == 200)
    assert answer(winner["index"]) == (200, winner)
    assert rc.state(rc.Cards(api.hub.root, Mock()).lookup(CID)) == winner
    assert api("POST", "relay/cards/"+CID+"/cancel", {}, "relay")[0] == 409


def test_caps_expiry_and_unknown_blocks(api, monkeypatch):
    register(api)
    assert publish(api, {"type": "secret"})[0] == 400
    assert publish(api, dict(BLOCK, options=["Red", "red."]))[0] == 400
    assert publish(api)[0] == 201
    monkeypatch.setattr(rc, "MAX_CARDS", 1)
    assert publish(api, cid="x")[0] == 429
    now = rc.time.time()
    monkeypatch.setattr(rc.time, "time", lambda: now+301)
    assert api("GET", "cards/"+CID)[1]["state"] == "expired"
    monkeypatch.setattr(rc.time, "time", lambda: now+rc.DAY+1)
    assert api("GET", "cards/"+CID)[0] == 404


def test_asset_binding_and_delete(api, monkeypatch):
    register(api)
    monkeypatch.setattr(rc, "sanitize", lambda raw, mime: (b"clean", 3, 4))
    code, asset = api("POST", "relay/assets", b"raw", "relay", "image/png", **{"X-Hearwire-Thread": THREAD})
    assert code == 201
    asset_id = asset["asset"]
    assert api("GET", "assets/"+asset_id)[0] == 404
    second = "mcp:"+"c"*32
    register(api, second)
    obj = dict(id=CID, thread=second, content=dict(type="image", asset=asset_id))
    assert api("POST", "relay/cards", obj, "relay")[0] == 404
    assert publish(api, obj["content"])[0] == 201
    assert api("GET", "assets/"+asset_id) == (200, b"clean")
    api("DELETE", "cards?origin=desk&thread="+THREAD)
    assert api("GET", "assets/"+asset_id)[0] == 404


def test_missing_decoder_and_size(monkeypatch):
    monkeypatch.setitem(sys.modules, "PIL", None)
    with pytest.raises(rc.CardError, match="image_decoder_unavailable"):
        rc.sanitize(b"png", "image/png")
    with pytest.raises(rc.CardError, match="invalid_input"):
        rc.sanitize(bytes(rc.IMAGE_LIMIT+1), "image/jpeg")


def test_decode_and_strip_metadata():
    Image = pytest.importorskip("PIL.Image")
    from PIL.PngImagePlugin import PngInfo
    data = io.BytesIO()
    info = PngInfo()
    info.add_text("Private", "home")
    Image.new("RGB", (8, 6)).save(data, format="PNG", pnginfo=info)
    raw, w, h = rc.sanitize(data.getvalue(), "image/png")
    assert (w, h) == (8, 6)
    with Image.open(io.BytesIO(raw)) as img:
        assert not img.info


def test_playback_capture_and_verification(api):
    register(api)
    publish(api)
    h = api.hub
    h.auto_send_voice = True
    voice = lambda: api("POST", "utterance?card="+CID, b"wav", mime="audio/wav")
    assert voice()[0] == 409
    h.cards.voice = True
    assert h.complete_playback(h.last_owner[0], "1"*32, "desk", THREAD)
    assert voice()[0] == 409
    assert h.complete_playback(h.last_owner[0], "2"*32, "desk", THREAD, CID)
    assert api("POST", "utterance?card="+CID, b"wav", token="other-app", mime="audio/wav")[0] == 409
    h.verification.verify_pcm.return_value = "borderline"
    assert voice()[1]["verdict"] == "card_retry"
    h.verification.verify_pcm.return_value = "reject"
    assert voice()[1]["verification"] == "reject"
    h.verification.verify_pcm.return_value = "pass"
    h.transcribe.return_value = ("maybe two", "en")
    result = voice()[1]
    assert result["verdict"] == "card_retry" and not result["message"] and not result["candidates"]
    h.transcribe.return_value = ("Blue.", "en")
    assert voice()[1]["verdict"] == "card_answered"
    assert h.cards.lookup(CID)["choice"] == 1
    entries = [json.loads(line) for line in (h.root / "talkback.jsonl").read_text().splitlines()]
    assert [(item["thread"], item["text"], item["mic"], item["verdict"]) for item in entries
            if item.get("via") == "mcp_voice"] == [
        (THREAD, "", "phone", "card_retry"),
        (THREAD, "", "phone", "card_retry"),
        (THREAD, "Blue", "phone", "card_answered"),
    ]
    assert voice()[0] == 409


@pytest.mark.parametrize("control", ["\x7f", "\x85", "\u2028", "\u2029", "\ud800"])
def test_mcp_tell_rejects_controls_even_with_confirmation(api, control):
    import mcp_inbox

    register(api)
    payload = dict(origin="desk", thread=THREAD, text=f"show{control} status", confirmed=True)
    with pytest.raises(ValueError, match="expected text"):
        mcp_inbox.tell(SimpleNamespace(hub=api.hub, device="phone"), payload, payload)
    assert api("POST", "tell", payload)[0] == 400
    assert api("GET", "relay/inbox?thread=" + THREAD, token="relay") == (200, {"messages": []})


def test_numbered_risky_voice_option_needs_explicit_confirmation(api):
    register(api)
    publish(api, dict(BLOCK, options=["Red", "Delete the draft"]))
    service = api.hub
    service.auto_send_voice = True
    service.cards.voice = True
    assert service.complete_playback(service.last_owner[0], "2"*32, "desk", THREAD, CID)
    status, result = api("POST", "utterance?card="+CID, b"wav", mime="audio/wav")
    assert (status, result["verdict"], result["risky"], result["index"]) == (200, "card_retry", True, 1)
    path = "cards/" + CID + "/answer"
    answer = dict(index=1, requestId="3"*32)
    assert api("POST", path, dict(answer, confirmed=1)) == (
        409, dict(error="confirmation_required", code="confirmation_required"))
    assert service.cards.lookup(CID)["state"] == "pending"
    status, result = api("POST", path, dict(answer, confirmed=True))
    assert status == 200 and result["answer"] == "Delete the draft"


@pytest.mark.parametrize("decline", ["Cancel", "No", "Abort", "Cancelar", "Abortar", "取消", "いいえ"])
@pytest.mark.parametrize("auto_send_voice", [False, True])
def test_explicit_voice_declines_can_answer_risky_question(api, decline, auto_send_voice):
    register(api)
    publish(api, dict(BLOCK, question="Delete these drafts?", options=["Red", decline]))
    service = api.hub
    service.auto_send_voice = auto_send_voice
    service.cards.voice = True
    assert service.complete_playback(service.last_owner[0], "2"*32, "desk", THREAD, CID)
    code, result = api("POST", "utterance?card="+CID, b"wav", mime="audio/wav")
    assert (code, result["verdict"], result["index"]) == (
        200, "card_answered" if auto_send_voice else "card_retry", 1)
    if not auto_send_voice:
        assert result["risky"] is True and service.cards.lookup(CID)["state"] == "pending"


def test_capture_invalidated_during_stt(api):
    register(api)
    publish(api)
    h = api.hub
    h.cards.voice = True
    h.reply_windows.update(dict(enabled=True, window_s=6))
    h.complete_playback(h.last_owner[0], "1"*32, "desk", THREAD, CID)
    window = h.reply_windows.window[1]["id"]
    code, claim = api("POST", "reply-window/claim", {"window_id": window})
    assert code == 200 and claim["card"] == CID
    def transcribe(*args):
        h.complete_playback(h.last_owner[0], "2"*32, "desk", THREAD)
        return "two", "en"
    h.transcribe.side_effect = transcribe
    code, result = api("POST", "utterance?reply_to="+THREAD+"&window_id="+window, b"wav", mime="audio/wav")
    assert code == 409 and result["code"] == "stale_card"
    assert h.cards.lookup(CID)["state"] == "pending"


def test_device_can_release_its_reply_claim_while_voice_card_is_transcribing(api):
    register(api)
    publish(api)
    h = api.hub
    h.auto_send_voice = h.cards.voice = True
    h.reply_windows.update(dict(enabled=True, window_s=6))
    h.complete_playback(h.last_owner[0], "1"*32, "desk", THREAD, CID)
    window = h.reply_windows.window[1]["id"]
    assert h.reply_windows.claim(window, "phone")

    def transcribe(*_args):
        assert api("POST", "reply-window/cancel", {"window_id": window}) == (200, {"ok": True})
        return "two", "en"

    h.transcribe.side_effect = transcribe
    code, result = api("POST", "utterance?reply_to="+THREAD+"&window_id="+window, b"wav", mime="audio/wav")
    assert code == 409 and result["code"] == "stale_card"
    assert h.cards.lookup(CID)["state"] == "pending"
    assert not h.reply_windows.uploads


@pytest.mark.parametrize(("device", "form"), [("tablet", "phone"), ("other", "laptop")])
def test_cancel_cannot_release_another_devices_or_foreign_origins_claim(api, device, form):
    import time

    service = api.hub
    key = "c" * 32
    owner = "phone" if device == "tablet" else device
    claim = (time.monotonic() + 60, owner, "desk", THREAD, False)
    service.reply_windows.claims[key] = claim
    path = service.root / "tokens.json"
    tokens = json.loads(path.read_text())
    tokens[hashlib.sha256(b"restricted").hexdigest()] = {"device": device, "form": form}
    hub.store.write(path, json.dumps(tokens))
    code, reply = api("POST", "reply-window/cancel", {"window_id": key}, token="restricted")
    assert code == 409 and reply["code"] == "window_unavailable"
    assert service.reply_windows.claims[key] == claim


def test_cancel_of_plain_bound_upload_stops_routing_after_transcription(api):
    register(api)
    service = api.hub
    service.reply_windows.update(dict(enabled=True, window_s=6))
    assert service.complete_playback("phone", "1" * 32, "desk", THREAD)
    window = service.reply_windows.window[1]["id"]
    code, claim = api("POST", "reply-window/claim", {"window_id": window})
    assert code == 200 and "card" not in claim

    def transcribe(*_args):
        assert api("POST", "reply-window/cancel", {"window_id": window}) == (200, {"ok": True})
        return "two", "en", False

    service.stt.transcribe_for_review = Mock(side_effect=transcribe)
    code, reply = api("POST", f"utterance?reply_to={THREAD}&window_id={window}", b"wav", mime="audio/wav")
    assert code == 409 and reply["code"] == "window_unavailable"
    assert not service.reply_windows.uploads


def test_ambiguous_number_is_not_an_answer():
    assert rc.option_index("two", ["two", "blue"]) is None
    assert rc.option_index("option 2", ["two", "blue"]) == 1

def test_external_links_require_operator_allowlist(api, monkeypatch):
    register(api)
    link = {"type": "link", "kind": "external", "url": "https://example.com/help"}
    monkeypatch.delenv("HEARWIRE_EXTERNAL_HOSTS", raising=False)
    assert publish(api, link)[0] == 400
    monkeypatch.setenv("HEARWIRE_EXTERNAL_HOSTS", "example.com")
    assert publish(api, link)[0] == 201
    assert api("GET", "cards/"+CID)[1]["message"]["text"] == "example.com"
    assert publish(api, dict(link, url="https://127.0.0.1"), "new")[0] == 400


def test_projection_anchor_and_limit(api):
    register(api)
    publish(api)
    obj = dict(id="second", thread=THREAD, anchor="native", content=BLOCK)
    assert api("POST", "relay/cards", obj, "relay")[0] == 201
    native = [dict(id="native", text="native line", role="user")]
    items = rc.projection(api.hub, dict(origin="desk", thread=THREAD), native, limit=2)
    assert [m["id"] for m in items] == ["second", CID]


def test_disabled_ask_never_arms_a_generic_window(api):
    register(api)
    publish(api)
    h = api.hub
    h.cards.voice = False
    h.reply_windows.update(dict(enabled=True, window_s=6))
    assert h.complete_playback(h.last_owner[0], "1"*32, "desk", THREAD, CID)
    assert h.reply_windows.window is None
    code, _ = api("POST", "utterance?card="+CID, b"wav", mime="audio/wav")
    assert code == 409
    assert not h.transcribe.called


def test_unattached_expires_after_five_minutes(api, monkeypatch):
    register(api)
    monkeypatch.setattr(rc, "sanitize", lambda raw, mime: (raw, 1, 1))
    asset = api.hub.cards.upload("desk", THREAD, b"bytes", "image/png")["asset"]
    now = rc.time.time()
    monkeypatch.setattr(rc.time, "time", lambda: now+301)
    assert publish(api, dict(type="image", asset=asset))[0] == 404


def test_bound_photo_inbox_and_thread_preview(api):
    import base64
    import time
    import uuid

    image = pytest.importorskip("PIL.Image")
    buf = io.BytesIO()
    image.new("RGB", (8, 6), "orange").save(buf, "JPEG")
    register(api)
    body = dict(origin="desk", thread=THREAD, attempt=str(uuid.uuid4()), text="Counter",
                image=base64.b64encode(buf.getvalue()).decode(), confirmed=True)
    proof = dict(thread=THREAD, proof="a" * 43, until=time.time() + 120)
    inbox = "relay/photo-inbox"
    assert api("POST", "cards/photo", body)[0] == 409
    assert api("POST", inbox, proof, "app")[0] == 401
    assert api("POST", inbox, proof, "relay2")[0] == 404
    assert api("POST", inbox, proof, "relay") == (200, {"status": "waiting"})
    assert api("POST", "cards/photo", dict(body, origin="other"))[0] == 404
    assert api("POST", "cards/photo", body) == (202, {"ok": True, "status": "photo_queued"})
    assert api("POST", "cards/photo", dict(body, text="Different"))[0] == 409
    assert api("POST", inbox, dict(proof, proof="b" * 43), "relay")[0] == 403
    status, result = api("POST", inbox, proof, "relay")
    assert status == 200 and result["caption"] == "Counter"
    with image.open(io.BytesIO(base64.b64decode(result["image"], validate=True))) as delivered:
        assert delivered.size == (8, 6)
    assert api("POST", "cards/photo", body) == (202, {"ok": True, "status": "photo_taken"})
    assert api("POST", inbox, proof, "relay") == (200, {"status": "waiting"})
    html = "<button onclick='this.textContent=1'>0</button>"
    assert publish(api, dict(type="html", html=html))[0] == 201
    item = api("GET", "thread?origin=desk&thread=" + THREAD)[1]
    photo, preview = item["messages"]
    assert photo["role"] == "user" and photo["text"] == "Counter"
    assert base64.b64decode(preview["content"][0]["bytes"]).decode() == html
    assert item["session"]["photoDelivery"] == "inbox"
    with api.hub.cards.transaction() as db:
        db.execute("UPDATE photo_receivers SET until=0")
    assert api("POST", "cards/photo", dict(body, attempt=str(uuid.uuid4())))[0] == 409
    assert api("POST", "cards/photo", body)[1]["status"] == "photo_taken"


def test_scoped_question_answer(api):
    register(api)
    publish(api)
    answer = dict(index=1, requestId="attempt", origin="desk", thread=THREAD, confirmed=True)
    path = "cards/" + CID + "/answer"
    for wrong in [dict(origin="other"), dict(thread="mcp:" + "f" * 32)]:
        assert api("POST", path, dict(answer, **wrong))[0] == 404
    with pytest.raises(rc.CardError, match="stale_card"):
        api.hub.cards.resolve(CID, index=1, request="attempt", observed=("desk", THREAD, 0))
    assert api("GET", "cards/" + CID)[1]["state"] == "pending"
    assert api("POST", path, answer)[1]["answer"] == "Blue"
    assert api("POST", path, answer)[1]["state"] == "answered"
    assert api("POST", path, dict(answer, requestId="changed", index=0))[0] == 409


def test_photo_receiver_requires_hub_decoder(api, monkeypatch):
    import time

    register(api)
    monkeypatch.setitem(sys.modules, "PIL", None)
    result = api("POST", "relay/photo-inbox", dict(thread=THREAD, proof="a" * 43, until=time.time()+100), "relay")
    assert result[0] == 503 and result[1]["code"] == "image_decoder_unavailable"
    assert "photoDelivery" not in api("GET", "thread?origin=desk&thread=" + THREAD)[1]["session"]


def test_grouped_photo_inbox_is_one_ordered_bound_message(api):
    import base64
    import time
    import uuid
    Image = pytest.importorskip("PIL.Image")
    encoded = []
    for width in (17, 23):
        buf = io.BytesIO()
        Image.new("RGB", (width, 9), "green").save(buf, "JPEG")
        encoded.append(base64.b64encode(buf.getvalue()).decode())
    register(api)
    proof = dict(thread=THREAD, proof="z" * 43, until=time.time() + 120)
    headers = {"X-Hearwire-Photo-Group": "1"}
    body = dict(origin="desk", thread=THREAD, text="Two colors", confirmed=True, images=encoded, attempt=str(uuid.uuid4()))
    path = "relay/photo-inbox"
    assert api("POST", path, proof, "relay")[0] == 200
    assert api("POST", "cards/photo", body)[0] == 409
    assert api("POST", path, proof, "relay", **headers)[0] == 200
    assert api("POST", "cards/photo", body) == (202, {"ok": True, "status": "photo_queued"})
    assert api("POST", "cards/photo", dict(body, images=encoded[::-1]))[0] == 409
    assert api("POST", path, proof, "relay2", **headers)[0] == 404
    assert api("POST", path, proof, "relay")[0] == 409
    status, result = api("POST", path, proof, "relay", **headers)
    assert status == 200 and result["caption"] == "Two colors"
    assert [Image.open(io.BytesIO(base64.b64decode(x))).width for x in result["images"]] == [17, 23]
    thread = api("GET", "thread?origin=desk&thread=" + THREAD)[1]
    msg, = thread["messages"]
    assert msg["text"] == "Two colors" and [x["width"] for x in msg["content"]] == [17, 23]
    assert thread["session"]["photoLimit"] == 4
    assert api("POST", path, proof, "relay", **headers)[1] == {"status": "waiting"}
