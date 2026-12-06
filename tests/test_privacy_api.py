"""Privacy purge consent, data boundaries and the hub-to-relay envelope."""

import hashlib
import json
import os
import time

import pytest

import device_scope
import hub_retention
import hub_store as store
import localchat
import privacy
import privacy_api as api_module
import relay_broker
import relay_writes
import talkback
from test_hub import api, json_reply, legacy_hub

BASE = api_module.BASE


@pytest.fixture
def purge_api(api, tmp_path, monkeypatch):
    local = tmp_path / "local-media"
    local.mkdir()
    monkeypatch.setattr(privacy, "local_roots", lambda: (local,))
    monkeypatch.setattr(localchat, "DB", local / "localchat.sqlite")
    monkeypatch.setattr(hub_retention, "sweep", lambda *_: None)
    # The tests plant a placeholder sessions file. Any background compaction would empty it
    # between planting and the preview (seen once on a hosted Ubuntu runner).
    monkeypatch.setattr(store, "compact_sessions", lambda root: {})
    entries = store.token_registry(tmp_path / "tokens.json")
    for token, device, form in (("tablet", "tablet", "tablet"), ("tray", "laptop", "laptop"),
                                ("server", "hub", "server")):
        entries[hashlib.sha256(token.encode()).hexdigest()] = dict(name=device, device=device, form=form)
    store.write(tmp_path / "tokens.json", json.dumps(entries), private=True)
    monkeypatch.setattr(device_scope, "settings", lambda: {"desktop_cross_machine": ["laptop"]})
    store.write(tmp_path / "rich-relays.json", json.dumps({hashlib.sha256(b"relay").hexdigest(): {"origin": "laptop"}}),
                private=True)
    return api, local


def put(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_local_review_and_confirmation_clear_only_the_selected_data(purge_api):
    request, local = purge_api
    root = request.hub.root
    files = {
        "kept_audio": [put(local / "inbox/audio/a.wav", b"mic"), put(root / "audio/clip.m4a", b"speech")],
        "spoken_log": [put(local / "hearwire-spoken.log", b"spoken")],
        "quiet_digest": [put(local / "tts-quiet-digest" / ("a" * 64), b"digest")],
        "sessions": [put(root / "sessions.jsonl", b"session")],
        "events": [put(root / "events.jsonl", b"{}\n")],
        "inbox": [put(root / "thread-registry/laptop.json", b"{}")],
        "old_logs": [put(local / "hearwire-hook.log", b"old")],
    }
    os.utime(files["old_logs"][0], (1, 1))
    protected = [put(local / "t3-mcp.json", b"grant"), put(root / "thread-inbox.json", b"{}"),
                 put(local / "models/sample.bin", b"model"), put(local / "hearwire-speaker.log", b"active"),
                 put(root / "voiceprint.bin", b"voiceprint")]
    alias = local / "inbox/audio/protected.wav"
    os.link(protected[0], alias)
    chat = localchat.create("model", title="My chat")
    with localchat.connect() as con:
        con.execute("INSERT INTO turns (thread,role,text,status,at) VALUES (?,?,?,?,?)",
                    (chat, "assistant", "Top secret", "done", time.time()))

    discovery = json.load(request("GET", BASE, token="tablet"))
    assert discovery["origins"][0] is None and "laptop" in discovery["origins"]
    preview = request("POST", BASE + "/preview", {"origin": None, "categories": list(privacy.CATEGORIES)})
    assert preview.getheader("Cache-Control") == "no-store"
    review = json_reply(preview)
    assert set(review) == {"origin", "reviewId", "expiresIn", "categories"}
    assert review["origin"] is None and store.GROUP_ID.fullmatch(review["reviewId"])
    assert type(review["expiresIn"]) is int and review["expiresIn"] > 0
    assert review["categories"].keys() == set(privacy.CATEGORIES)
    for category in review["categories"].values():
        assert set(category) == {"count", "bytes"}
        assert all(type(value) is int and value >= 0 for value in category.values())
    for kind, paths in files.items():
        assert review["categories"][kind] == {"count": len(paths), "bytes": sum(p.stat().st_size for p in paths)}
    assert review["categories"]["local_chat"]["count"] == 2
    body = {"reviewId": review["reviewId"], "confirmed": True}
    for response, status, code in [
        (request("POST", BASE, body, token="tablet"), 404, "not_found"),
        (request("POST", BASE, dict(body, confirmed=1)), 409, "confirmation_required"),
    ]:
        assert json_reply(response, status) == {"code": code, "error": code}
    assert alias.exists() and localchat.messages(chat)
    removed = json_reply(request("POST", BASE, body))
    assert set(removed) == {"origin", "categories"} and removed["origin"] is None
    assert removed["categories"] == {k: dict(v, failed=0) for k, v in review["categories"].items()}
    assert not localchat.messages(chat) and localchat.thread(chat) is None
    assert all(p.exists() for p in protected) and alias.exists()
    assert not any(path.exists() and path.stat().st_size for paths in files.values() for path in paths)
    assert json.load(request("POST", BASE, body)) == removed
    audit = (root / "talkback.jsonl").read_text(encoding="utf-8")
    entries = [json.loads(row) for row in audit.splitlines()]
    assert [entry["outcome"] for entry in entries] == ["requested", "completed"]
    assert entries[1]["mic"] == "phone" and entries[1]["origin"] is None and "Top secret" not in audit


@pytest.mark.parametrize("token,status", [("relay", 401), ("tray", 403), ("server", 403)])
def test_privacy_rejects_other_token_forms(purge_api, token, status):
    request, _ = purge_api
    assert request("GET", BASE, token=token).status == status
    assert request("POST", BASE + "/preview", {}, token=token).status == status
    assert request("POST", BASE, {}, token=token).status == status


def test_remote_preview_and_purge_use_only_the_registered_origin(purge_api, monkeypatch):
    request, local = purge_api
    path = put(local / "hearwire-spoken.log", b"retained speech")
    calls = []

    def command(origin, kind, obj):
        calls.append((origin, kind, obj["remove"]))
        record = dict(obj, id="b" * 32, to=origin, at=time.time(), kind=kind)
        assert relay_broker.inbox_line("mac", record) is None
        assert talkback.handle(record, "mac") is None
        assert talkback.handle(dict(record, remove=True, confirmed=False), origin)["status"] == "failed"
        result = talkback.handle(json.loads(relay_broker.inbox_line(origin, record)), origin)
        assert relay_writes.reply_data(record, result["data"])
        assert not relay_writes.reply_data(record, {"events": {"count": 0, "bytes": 0}})
        return result

    monkeypatch.setattr(request.hub, "command", command)
    obj = dict(origin="missing", categories=["spoken_log"])
    assert json_reply(request("POST", BASE + "/preview", obj), 404) == {"code": "not_found", "error": "not_found"}
    invalid = dict(obj, origin="laptop", categories=["tokens"])
    assert json_reply(request("POST", BASE + "/preview", invalid), 400) == {
        "code": "invalid_input", "error": "invalid_input"}
    review = json.load(request("POST", BASE + "/preview", dict(obj, origin="laptop")))
    assert review["categories"]["spoken_log"] == {"count": 1, "bytes": 15} and path.exists()
    result = json.load(request("POST", BASE, {"reviewId": review["reviewId"], "confirmed": True}))
    assert result["origin"] == "laptop" and result["categories"]["spoken_log"]["count"] == 1
    assert not path.exists()
    assert calls == [("laptop", api_module.KIND, False), ("laptop", api_module.KIND, True)]


def test_privacy_review_busy_and_remote_errors(purge_api, monkeypatch):
    request, _ = purge_api
    preview = BASE + "/preview"
    assert json_reply(request("POST", BASE, {"reviewId": "invalid", "confirmed": True}), 400) == {
        "code": "invalid_input", "error": "invalid_input"}
    for reply, status, code in (
        ({"status": "queued"}, 504, "machine_timeout"),
        ({"status": "failed"}, 502, "machine_failed"),
    ):
        def command(_origin, _kind, fields):
            return reply if fields["remove"] else {
                "status": "ok", "data": {"spoken_log": {"count": 0, "bytes": 0}}}

        monkeypatch.setattr(request.hub, "command", lambda *_: reply)
        body = {"origin": "laptop", "categories": ["spoken_log"]}
        assert json_reply(request("POST", preview, body), status) == {"code": code, "error": code}
        monkeypatch.setattr(request.hub, "command", command)
        review = json_reply(request("POST", preview, body))
        data = {"reviewId": review["reviewId"], "confirmed": True}
        request.hub.purges.reviews[data["reviewId"]].running = True
        assert json_reply(request("POST", BASE, data), 409) == {"code": "purge_in_progress", "error": "purge_in_progress"}
        request.hub.purges.reviews[data["reviewId"]].running = False
        assert json_reply(request("POST", BASE, data), status) == {"code": code, "error": code}
    monkeypatch.setattr(api_module, "MAX_REVIEWS", 0)
    assert json_reply(request("POST", preview, dict(body, origin=None)), 409) == {
        "code": "purge_in_progress", "error": "purge_in_progress"}


def test_old_relay_privacy_review_can_omit_hub_only_receipts(purge_api, monkeypatch):
    request, local = purge_api
    spoken = put(local / "hearwire-spoken.log", b"fixture")
    selected = ["spoken_log", "delivery_receipts"]
    calls = []

    def legacy(origin, kind, fields):
        calls.append((origin, kind, fields["categories"], fields["remove"]))
        if "delivery_receipts" in fields["categories"]:
            return {"status": "failed", "detail": "privacy operation failed"}
        return {"status": "ok", "data": privacy.selected_storage(fields["categories"], remove=fields["remove"])}

    monkeypatch.setattr(request.hub, "command", legacy)
    unsupported = {"count": 0, "bytes": 0, "status": "not_supported"}
    receipt_only = {"origin": "mac", "categories": ["delivery_receipts"]}
    preview = json.load(request("POST", BASE + "/preview", receipt_only))
    assert preview["categories"] == {"delivery_receipts": unsupported} and not calls
    body = {"origin": "mac", "categories": selected}
    preview = json.load(request("POST", BASE + "/preview", body))
    assert preview["categories"] == {"delivery_receipts": unsupported, "spoken_log": {"count": 1, "bytes": 7}}
    removed = json.load(request("POST", BASE, {"reviewId": preview["reviewId"], "confirmed": True}))
    assert removed["categories"]["delivery_receipts"] == dict(unsupported, failed=0)
    assert removed["categories"]["spoken_log"] == {"count": 1, "bytes": 7, "failed": 0}
    assert calls == [("mac", api_module.KIND, ["spoken_log"], remove) for remove in (False, True)]
    assert not spoken.exists()
