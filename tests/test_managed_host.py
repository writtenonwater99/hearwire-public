import base64
import io
import sqlite3
import time
import uuid
import json

import pytest

from managed_host import Unconfirmed, host_loop, initialize
from mcp_server import ToolError
from test_rich_cards import api, THREAD


class Transport:
    def __init__(self, api, token="relay"):
        self.api, self.token = api, token
        self.drop = None

    def request(self, method, route, obj):
        status, result = self.api(method, "relay/" + route, obj, self.token)
        if self.drop == obj["op"]:
            self.drop = None
            raise ToolError("unavailable", "Lost response")
        if status != 200:
            raise ToolError(result["code"], "Refused")
        return result


@pytest.fixture
def db(tmp_path):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    initialize(db, "codex", "Budget", tmp_path, tmp_path, "fixture", THREAD)
    yield db
    db.close()


def request(api, db, op, token="relay", **fields):
    proof = db.execute("SELECT proof FROM host").fetchone()[0]
    if op == "open":
        fields.update(agent="codex", title="Budget")
    return api("POST", "relay/managed", dict(thread=THREAD, proof=proof, op=op, **fields), token)


def tell(api, text):
    return api("POST", "tell", dict(thread=THREAD, origin="desk", via="text", text=text, confirmed=True))


def tick(db, transport, native, recover=None):
    return host_loop(db, transport, ["codex"], time.time()+15, run_turn=native, once=True, recover=recover)


def history(api):
    return [(m["role"], m["text"]) for m in api("GET", "thread?origin=desk&thread=" + THREAD)[1]["messages"]]


def test_managed_phone_text_then_ordered_images_resume_same_native_session(api, db):
    assert request(api, db, "open")[0] == 200
    assert tell(api, "What is next?")[0] == 202
    received = []
    expected = str(uuid.uuid4())
    def native(provider, **turn):
        received.append(turn)
        return expected, "Bring the pictures." if turn["first"] else "Green then red."
    tick(db, Transport(api), native)
    assert received[0]["first"] and received[0]["session_id"] is None and received[0]["text"] == "What is next?"
    assert history(api) == [("user", "What is next?"), ("assistant", "Bring the pictures.")]
    assert tell(api, "After closed")[0] == 409
    assert request(api, db, "open")[0] == 200
    Image = pytest.importorskip("PIL.Image")
    images = []
    for color, width in (("green", 21), ("red", 16)):
        out = io.BytesIO()
        Image.new("RGB", (width, 14), color).save(out, "JPEG")
        images.append(base64.b64encode(out.getvalue()).decode())
    obj = dict(thread=THREAD, origin="desk", images=images, text="Count both", confirmed=True, attempt=str(uuid.uuid4()))
    assert api("POST", "cards/photo", obj)[0] == 202
    tick(db, Transport(api), native)
    assert received[1]["first"] is False and received[1]["session_id"] == expected
    assert received[1]["text"] == "Count both"
    assert [Image.open(io.BytesIO(b)).width for b in received[1]["images"]] == [21, 16]
    assert history(api)[-2:] == [("user", "Count both"), ("assistant", "Green then red.")]
    assert api("POST", "cards/photo", dict(obj, attempt=str(uuid.uuid4())))[0] == 409


def test_lost_final_ack_reuses_recorded_reply_without_resubmitting_or_speaking_twice(api, db):
    request(api, db, "open")
    tell(api, "Photo ideas?")
    transport = Transport(api)
    transport.drop = "finish"
    calls = []
    def native(provider, **turn):
        calls.append(turn)
        return str(uuid.uuid4()), "Try a landscape."
    with pytest.raises(ToolError):
        tick(db, transport, native)
    tick(db, transport, native)
    assert len(calls) == 1
    assert history(api) == [("user", "Photo ideas?"), ("assistant", "Try a landscape.")]
    assert (api.hub.root / "events.jsonl").read_text(encoding="utf8").count("Try a landscape.") == 1


def test_lost_claim_requires_explicit_reconciliation_and_never_replays(api, db):
    request(api, db, "open")
    tell(api, "Read this once")
    transport = Transport(api)
    transport.drop = "next"
    never = lambda *a, **kw: pytest.fail("Duplicate dispatch")
    with pytest.raises(ToolError):
        tick(db, transport, never)
    with pytest.raises(Unconfirmed, match="Outstanding turn"):
        tick(db, transport, never)
    claimed = request(api, db, "open")[1]["claimed"]
    with pytest.raises(Unconfirmed, match="First turn"):
        tick(db, transport, never, recover=claimed)
    with pytest.raises(Unconfirmed, match="closed"):
        tick(db, transport, never)
    assert history(api) == [("user", "Read this once")]


def test_wrong_origin_proof_phone_and_expired_host_cannot_dispatch(api, db, monkeypatch):
    request(api, db, "open")
    assert request(api, db, "next", token="relay2")[0] == 404
    assert request(api, db, "next", token="app")[0] == 401
    assert api("POST", "relay/managed", dict(op="next", thread=THREAD, proof="b"*43), "relay")[0] == 403
    assert api("POST", "relay/photo-inbox", dict(thread=THREAD, until=time.time()+5, proof="b"*43), "relay")[0] == 403
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now+40)
    assert tell(api, "Expired")[0] == 409


def test_clear_retires_inflight_claim_without_republishing_deleted_content(api, db):
    request(api, db, "open")
    for line in ("First","Second"):
        tell(api, line)
    received = request(api, db, "next")[1]
    assert api("DELETE", "cards?origin=desk&thread="+THREAD)[0] == 200
    assert request(api, db, "finish", id=received["id"], outcome="replied", text="Old reply") == (200, {"status": "cleared"})
    assert request(api, db, "next")[1] == {"status": "waiting"}
    assert history(api) == []


def test_reconcile_a_cleared_interrupted_turn_in_an_established_native_session(api, db):
    native = str(uuid.uuid4())
    request(api, db, "open")
    tell(api, "Start")
    tick(db, Transport(api), lambda *args, **kwargs: (native, "Started"))
    request(api, db, "open")
    tell(api, "Interrupted")
    ident = request(api, db, "next")[1]["id"]
    with db:
        db.execute("UPDATE host SET turn=?", (ident,))
    assert api("DELETE", "cards?origin=desk&thread=" + THREAD)[0] == 200
    with pytest.raises(ValueError):
        tick(db, Transport(api), None, recover=uuid.uuid4().hex)
    tick(db, Transport(api), lambda *args, **kwargs: pytest.fail("Replayed cleared turn"), recover=ident)
    assert history(api) == []
    request(api, db, "open")
    tell(api, "Continue")
    def resumed(provider, **turn):
        assert turn["session_id"] == native and turn["first"] is False
        return native, "Continued"
    tick(db, Transport(api), resumed)
    assert history(api) == [("user", "Continue"), ("assistant", "Continued")]


def test_credential_bound_cli_creates_and_reopens_one_private_host(tmp_path, monkeypatch):
    import managed_host as mh
    folder = tmp_path / ".hearwire"
    folder.mkdir()
    creds = folder / "mcp-relay.json"
    with mh._private_file(creds) as stream:
        stream.write(json.dumps({"url": "http://127.0.0.1:9", "token": "f"*43}).encode())
    monkeypatch.setattr(mh.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(mh.shutil, "which", lambda name: str(tmp_path / "standalone-cli"))
    monkeypatch.chdir(tmp_path)
    identities = []
    def run(db, transport, cmd, expires, *, recover=None):
        row = db.execute("SELECT * FROM host").fetchone()
        identities.append((row["thread"], row["native"], row["project"], row["proof"]))
        assert row["provider"] == "claude" and row["project"] == str(tmp_path)
        binding = next((folder / ("managed-" + row["thread"][4:])).glob("session-*.json"))
        assert json.loads(binding.read_text())["managed"] is True
        assert row["proof"] not in binding.read_text()
    monkeypatch.setattr(mh, "host_loop", run)
    assert mh.cli(["claude","--title","Budget","--artifacts",str(tmp_path)]) == 0
    ident = identities[0][0][4:]
    assert not list((folder / ("managed-" + ident)).glob("session-*.json"))
    assert mh.cli(["--continue", ident]) == 0
    assert identities[0] == identities[1]
    creds.unlink()
    with mh._private_file(creds) as stream:
        stream.write(json.dumps({"url": "http://127.0.0.1:9", "token": "g"*43}).encode())
    assert mh.cli(["--continue", ident]) == 1 and len(identities) == 2
