import base64
from argparse import Namespace
import hashlib
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time

import pytest

import hub
import hub_store as store
from speaker_verification import SpeakerVerification, VerificationUnavailable
from hook import remote_relay

from suite_support import WAIT_TIMEOUT, wait_until


def json_reply(response, status=200):
    with response:
        assert response.status == status
        assert response.getheader("Content-Type") == "application/json"
        return json.load(response)


@pytest.fixture
def legacy_hub(tmp_path):
    registry = [
        dict(id="laptop", name="Windows laptop", aliases=["windows"], platform="windows"),
        dict(id="mac", name="MacBook", aliases=["macbook"], platform="macos"),
        dict(id="phone", name="iPhone", aliases=["iphone"], platform="ios"),
    ]
    store.write(tmp_path / "devices.json", json.dumps(registry))
    return tmp_path


@pytest.fixture
def api(legacy_hub, tmp_path):
    service = hub.Hub(tmp_path, verification=SpeakerVerification(tmp_path))
    store.write(tmp_path / "tokens.json", json.dumps({hashlib.sha256(b"secret").hexdigest(): {"name":"test","device":"phone"}}))
    with ThreadingHTTPServer(("127.0.0.1", 0), hub.Handler) as server:
        server.hub = service
        threads = [threading.Thread(target=f, daemon=True) for f in (service.run, server.serve_forever)]
        for thread in threads:
            thread.start()
        def request(method, route, data=None, token="secret", content_type=None, extra_headers=None):
            conn = HTTPConnection(*server.server_address, timeout=WAIT_TIMEOUT)
            headers = {"Authorization": "Bearer " + token} if token else {}
            if content_type:
                headers["Content-Type"] = content_type
            if extra_headers:
                headers.update(extra_headers)
            body = data if isinstance(data, bytes) else json.dumps(data) if data is not None else None
            conn.request(method, route, body, headers)
            return conn.getresponse()
        request.hub = service
        yield request
        service.stop.set()
        server.shutdown()
        for thread in threads:
            thread.join(WAIT_TIMEOUT)


@pytest.mark.parametrize("token,code", [(None,401), ("bad",401), ("secret",200)])
def test_auth(api, token, code):
    assert api("GET", "/v1/state", token=token).status == code


def test_agent_setup_requires_pairing_and_current_explicit_consent(api, monkeypatch):
    entry = dict(id="gemini", name="Gemini CLI", abilities=dict(hear="hook", tell=None, start=None),
                 state="needs setup", setup=dict(revision="r1", changes=["Add AfterAgent hook"]))
    monkeypatch.setattr(api.hub, "catalog", lambda origin: dict(found=[entry], observed=time.time())
                        if origin == "laptop" else None)
    jobs = []

    def command(origin, kind, fields):
        jobs.append((origin, kind, fields))
        return dict(status="ok", data=dict(entry, state="ready", setup=None))

    monkeypatch.setattr(api.hub, "command", command)
    path = "/v1/agents/setup"
    body = dict(origin="laptop", agent="gemini", revision="r1", approved=True)
    assert api("POST", path, body, token=None).status == 401
    assert api("POST", path, dict(body, approved=False)).status == 400
    assert api("POST", path, dict(body, revision="stale")).status == 409
    assert api("POST", path, dict(body, path="hooks.json")).status == 400
    assert api("POST", path, dict(body, agent="../gemini")).status == 400
    assert not jobs
    result = api("POST", path, body)
    assert result.status == 200
    assert json.load(result)["agent"]["state"] == "ready"
    assert jobs == [("laptop", "agent_setup", dict(agent="gemini", revision="r1", approved=True))]


@pytest.mark.parametrize("name", ["../tokens.json", "%2e%2e%2ftokens.json", "x.m4a", "a"*32+".m4a/.."])
def test_audio_traversal(api, name):
    assert api("GET", "/v1/audio/" + name).status == 404


def test_audio_part_expiry(api, tmp_path):
    name = "b" * 32 + "-p2.m4a"
    path = tmp_path / "audio" / name
    path.write_bytes(b"clip")
    assert api("GET", "/v1/audio/" + name).read() == b"clip"
    expired = time.time() - 3601
    os.utime(path, (expired, expired))
    assert api("GET", "/v1/audio/" + name).status == 404
    hub.Hub(tmp_path).tick()
    assert not path.exists()


def test_switch_mute(api, tmp_path):
    def post(path, obj):
        response = api("POST", "/v1/"+path, obj)
        assert response.status == 200
        return json.load(response)
    assert api("POST", "/v1/speaker", {"id":"absent"}).status == 400
    assert post("speaker", {"id":"mac"})["speaker"] == "mac"
    assert post("mute", {"muted":True})["muted"]
    assert post("speaker", {"id":"phone"})["muted"]
    assert (tmp_path / "muted").read_text().strip() == "phone"
    assert (tmp_path / "speaker").read_text().strip() == "muted"
    assert not post("mute", {"muted":False})["muted"]
    assert (tmp_path / "speaker").read_text().strip() == "phone"
    assert not (tmp_path / "muted").exists()


def test_match(legacy_hub, tmp_path):
    assert store.control(tmp_path, "switch", "my WINDOWS lapTop") == 0
    for words in ("laptop mac", "nowhere"):
        assert store.control(tmp_path, "switch", words) == 2


def test_sse_stop(api, tmp_path):
    with api("GET", "/v1/events") as response:
        def event():
            kind = response.readline().strip()
            data = json.loads(response.readline()[6:])
            assert response.readline() == f"id: {data['sequence']}\n".encode()
            assert response.readline() == b"\n"
            return kind, data
        kind, state = event()
        assert kind == b"event: state" and "recent" not in state and state["you"] == "phone"
        store.append_event(tmp_path, dict(hook_event_name="Stop", last_assistant_message="Hello",
                                          cwd=r"C:\work\Project"))
        kind, line = event()
        assert kind == b"event: line"
        assert (line["project"], line["text"], line["audio"]) == ("Project", "Hello", None)
        state = json.load(api("GET", "/v1/state"))
        assert state["event_sequence"] >= line.pop("sequence")
        assert state["recent"][-1] == line


def test_follow_rotation(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_bytes(b"old\n")
    follower = hub.follow(path, threading.Event())
    try:
        assert next(follower) is None
        with path.open("ab") as f:
            f.write(b"new")
        assert next(follower) is None
        with path.open("ab") as f:
            f.write(b"\n")
        assert next(follower) == b"new\n"
        if os.name != "nt":  # POSIX hub permits renaming open files
            path.rename(path.with_suffix(".old"))
            path.write_bytes(b"rotated\n")
            assert next(follower) is None
            assert next(follower) == b"rotated\n"
    finally:
        follower.close()


def test_heartbeat_command():
    cmd = remote_relay.TAIL
    assert f"touch seen/{remote_relay.ME}" in cmd and "sleep 5" in cmd
    assert f"echo {remote_relay.RELAY_BEAT} >&2" in cmd
    assert "trap" in cmd and "tail -n 0 -F events.jsonl" in cmd
    assert "\n" not in cmd
    assert "\r" not in cmd


def test_phone_render(tmp_path, monkeypatch):
    np = pytest.importorskip("numpy", exc_type=ImportError)
    import phone
    import speaker

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    key = "a"*32
    [(jobs, final)] = phone.jobs_for(dict(hook_event_name="Stop", _source="codex", _spooled_at=time.time(),
                               session_id="t", cwd="/project", last_assistant_message="Build passed."), key)
    assert final
    assert [job["line_id"] for job in jobs] == [key]
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        try:
            import imageio_ffmpeg
            ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        except ImportError:
            pass
    if ffmpeg:
        monkeypatch.setattr(phone.shutil, "which", lambda _: ffmpeg)
    else:
        def fake(argv, **kwargs):
            assert kwargs["input"]
            if "-c:a" in argv:
                assert argv[argv.index("-c:a")+1] == "aac"
                Path(argv[-1]).write_bytes(b"ftyp")
            return subprocess.CompletedProcess(argv, 0, stderr=b'{"input_i":"-20", "input_tp":"-6"}')
        monkeypatch.setattr(subprocess, "run", fake)
    monkeypatch.setattr(speaker.Speaker, "_load_pocket", lambda self: setattr(self, "engine", "pocket"))
    def synth(self, text):
        yield np.ones(2400, np.float32) * .1
    monkeypatch.setattr(speaker.Speaker, "_synth_stream", synth)
    monkeypatch.setattr(speaker, "log", lambda _: None)
    engine = speaker.Speaker(headless=True)
    dest = tmp_path / (key + ".m4a")
    phone.render(engine, jobs[0], dest, None)
    assert engine.last_session == jobs[0]["session"]
    assert b"ftyp" in dest.read_bytes()[:16]
    if ffmpeg:
        decoded = subprocess.run([ffmpeg, "-i", str(dest), "-f", "null", "-"], capture_output=True, check=True)
        assert b"24000 Hz, mono" in decoded.stderr


def test_ready_phone_line(legacy_hub, tmp_path):
    service = hub.Hub(tmp_path)
    store.change(tmp_path, "switch", "phone")
    service.accept(dict(hook_event_name="Stop", last_assistant_message="code"))
    assert not service.recent
    path, line, _ = service.pending[0]
    (tmp_path / "audio" / (line["id"]+".m4a")).write_bytes(b"clip")
    store.write(path.with_suffix(".done"), json.dumps("spoken"))
    service.tick()
    assert service.recent[-1] == dict(line, audio=f"/v1/audio/{line['id']}.m4a", text="spoken")



@pytest.mark.parametrize("fail", [False, True])
def test_progressive_groups(legacy_hub, tmp_path, monkeypatch, fail):
    phone = pytest.importorskip("phone", exc_type=ImportError)
    import speakability
    from types import SimpleNamespace

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    service = hub.Hub(tmp_path)
    with store.locked(tmp_path):
        store.register(tmp_path, "studio-ipad", "Studio iPad", "ios", "tablet", "app")
    store.change(tmp_path, "switch", "studio-ipad")
    event = dict(hook_event_name="Stop", session_id="s", cwd="/Project", _spooled_at=time.time(),
                 last_assistant_message="The latest build passed all of the checks. " * 35)
    service.accept(event)
    service.accept(dict(event, last_assistant_message="Second group."))
    (path, line, _), (second, other, _) = service.pending
    config = tmp_path / "config.local.json"
    config.write_text(json.dumps({"summary": "local", "summary_model": "test"}))
    monkeypatch.setenv("HEARWIRE_CONFIG", str(config))
    started, release = threading.Event(), threading.Event()
    original = subprocess.run

    def slow_summary(argv, **kwargs):
        if "--summarize" not in argv:
            kwargs["timeout"] = WAIT_TIMEOUT
            return original(argv, **kwargs)
        started.set()
        assert release.wait(WAIT_TIMEOUT)
        if fail:
            raise subprocess.TimeoutExpired(argv, 45)
        spool = Path(kwargs["env"]["HEARWIRE_DIR"]) / "spool"
        store.write(spool / "tail.json", json.dumps(dict(line_id=line["id"], text="Summary.", kind="say")))

    monkeypatch.setattr(subprocess, "run", slow_summary)
    monkeypatch.setattr(phone, "render", lambda engine, job, dest, filters: dest.write_bytes(b"clip"))
    engine = SimpleNamespace(c={}, _pieces=lambda text, kind, lang: [text], spk=speakability)
    service.changed()
    with service.subscribe() as client:
        client.get()
        worker = threading.Thread(target=phone.render_group, args=(engine, tmp_path, path))
        worker.start()
        try:
            assert started.wait(WAIT_TIMEOUT)
            def part_ready():
                service.tick()
                return not client.empty()
            wait_until(part_ready)
            first = client.get_nowait()[1]
            assert first["group"] == line["id"] and first["part"] == 0 and not first["final"]
            assert len(first["text"]) <= 85
            phone.render_group(engine, tmp_path, second)
            service.tick()
            assert all(item["group"] == line["id"] for item in service.recent)
        finally:
            release.set()
            worker.join(WAIT_TIMEOUT)
            assert not worker.is_alive()
        service.tick()
        items = [first] + [item for event, item in client.queue if event == "line"]
    assert items[-1]["group"] == other["id"]
    parts = items[:-1]
    assert all(p["device"] == "studio-ipad" for p in parts)
    assert [p["part"] for p in parts] == list(range(len(parts)))
    assert [p["final"] for p in parts] == [False] * (len(parts) - 1) + [True]
    assert all(p["id"] == f"{line['id']}-p{i}" for i, p in enumerate(parts))
    assert all(p["audio"] == f"/v1/audio/{p['id']}.m4a" for p in (parts[:-1] if fail else parts))
    assert parts[-1]["audio"] is None if fail else parts[-1]["text"].endswith("Summary.")
    assert len(parts[-1]["text"]) > 300
    assert list(service.recent) == [parts[-1], items[-1]]


def test_clip_ids():
    group = "a" * 32
    assert all(store.LINE_ID.fullmatch(group + suffix) for suffix in ("", "-p0", "-p123"))
    assert all(not store.LINE_ID.fullmatch(group + suffix) for suffix in ("/../x", "-p1/..", "-p-1", "-p01"))


def test_pair_list_and_revoke(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    config = Namespace(error="", host="", settings={"hub_url":"https://hub.example:8443"}, directory=str(tmp_path))
    args = Namespace(cmd="hub", action="pair", name="Travel Phone", show_token=True)
    assert hub.cli(args, config) == 0
    captured = capsys.readouterr()
    link = captured.out.splitlines()[0]
    query = hub.parse_qs(hub.urlsplit(link).query)
    assert query["url"] == [config.settings["hub_url"]]
    token, = query["token"]
    assert captured.out.count(token) == 1
    assert "Keep it private" in captured.err and token not in captured.err
    assert token not in (tmp_path / "tokens.json").read_text()
    assert hub.authorized(tmp_path, "Bearer " + token)["device"] == "travel-phone"
    device, = store.state(tmp_path)["devices"]
    assert (device["id"], device["form"], device["transport"]) == ("travel-phone", "phone", "app")
    args.action = "tokens"
    assert hub.cli(args, config) == 0
    assert "Travel Phone" in capsys.readouterr().out
    args.action = "revoke"
    assert hub.cli(args, config) == 0
    assert not hub.authorized(tmp_path, "Bearer " + token)
    assert store.state(tmp_path)["devices"] == []


def test_audio_expiry(api, tmp_path):
    key = "b"*32
    path = tmp_path / "audio" / (key + ".m4a")
    path.write_bytes(b"test audio")
    route = "/v1/audio/" + path.name
    assert api("GET", route).read() == b"test audio"
    old = time.time() - 3601
    os.utime(path, (old, old))
    assert api("GET", route).status == 404
    hub.Hub(tmp_path).tick()
    assert not path.exists()


def test_forward_to_muted_hub(tmp_path, ssh_python):
    from hook import speak
    shell = shutil.which("sh")
    if not shell and os.name == "nt":
        shell = str(Path(os.environ["ProgramFiles"]) / "Git/usr/bin/sh.exe")
    if not shell or not Path(shell).is_file():
        pytest.skip("POSIX shell unavailable")
    directory = tmp_path / "hub"
    directory.mkdir()
    (directory / "speaker").write_text("muted")
    command = speak.ssh_spool.command('hub', 'forward', 'laptop')
    env = dict(os.environ, PATH=str(Path(shell).parent) + os.pathsep + os.environ["PATH"])
    result = subprocess.run([shell, "-c", command], cwd=tmp_path, input=b'{"origin":"laptop","thread":"t-1","at":1}\n{"example":1}\n',
                            capture_output=True, env=env)
    assert result.returncode == 0, result.stderr
    assert result.stdout == b"muted"
    assert json.loads((directory / "events.jsonl").read_bytes()) == {"example":1}
    assert json.loads((directory / "sessions.jsonl").read_bytes())["thread"] == "t-1"


def test_device_presence_is_specific_to_client(api, tmp_path):
    entries = hub.tokens(tmp_path)
    entries[hashlib.sha256(b"desktop").hexdigest()] = {"name": "Desk", "device": "mac"}
    store.write(tmp_path / "tokens.json", json.dumps(entries))
    (tmp_path / "seen/phone").touch()  # legacy renderer heartbeat
    def devices():
        return {d["id"]: d["online"] for d in store.state(tmp_path)["devices"]}
    assert devices()["phone"] is False
    with api("GET", "/v1/state", token="desktop") as response:
        assert response.status == 200 and json.load(response)["you"] == "mac"
    assert devices()["mac"] and not devices()["phone"]
    with api("GET", "/v1/events", token="secret") as stream:
        assert stream.readline().startswith(b"event: state")
        assert devices()["phone"]
    old = time.time() - 91
    os.utime(tmp_path / "clients/mac", (old, old))
    assert devices()["mac"] is False


@pytest.mark.parametrize("form", ["laptop", "desktop"])
def test_desktop_pair_reuses_relay_and_does_not_report_presumed_presence(api, tmp_path, capsys, monkeypatch, form):
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    config = Namespace(error="", host="", settings={}, directory=str(tmp_path))
    args = Namespace(cmd="hub", action="pair", name="Tray", form=form, device="mac", show_token=True)
    with pytest.raises(ValueError, match="existing relay"):
        hub.cli(Namespace(**dict(vars(args), device="phone")), config)
    original = store.records(tmp_path)
    assert hub.cli(args, config) == 0
    captured = capsys.readouterr()
    assert "This device gets full control of your agents." in captured.err
    link = captured.out.splitlines()[0]
    token, = hub.parse_qs(hub.urlsplit(link).query)["token"]
    with api("GET", "/v1/state", token=token) as response:
        assert json.load(response)["you"] == "mac"
    with api("GET", "/v1/events", token=token) as stream:
        assert stream.readline().startswith(b"event: state")
        state = json.loads(stream.readline()[6:])
        assert state["you"] == "mac"
        assert next(d for d in state["devices"] if d["id"] == "mac")["online"] is not True
    assert not (tmp_path / "clients" / "mac").exists()
    assert hub.cli(Namespace(cmd="hub", action="revoke", name="Tray"), config) == 0
    assert store.records(tmp_path) == original
    assert not hub.authorized(tmp_path, "Bearer " + token)


def test_remote_controls_use_configured_directory(tmp_path, monkeypatch, capsys):
    import shlex
    config = Namespace(error="", host="hub", directory=".voice-spool", device="mac")
    run = subprocess.run
    def fake_ssh(argv, input):
        assert argv[:-1] == [*remote_relay.SSH, "hub"]
        args = shlex.split(argv[-1].split('exec "$py" ')[1])
        assert args[:2] == ["-", ".voice-spool"]
        return run([sys.executable, *args], input=input,
                   env=dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path)))
    monkeypatch.setattr(subprocess, "run", fake_ssh)
    root = tmp_path / ".voice-spool"
    store.initialize(root)
    for key in ("laptop", "mac"):
        store.control(root, "register", json.dumps([key, key, "linux", "laptop"]))
    for cmd in ("devices", "switch", "mute", "unmute"):
        assert hub.cli(Namespace(cmd=cmd, here=True, words=[]), config) == 0
        current = store.state(tmp_path / ".voice-spool")
        assert current["speaker"] == ("laptop" if cmd == "devices" else "mac")
        assert current["muted"] == (cmd == "mute")


def test_registry_migration_preserves_owner_and_pair(legacy_hub):
    root = legacy_hub
    digest = hashlib.sha256(b"paired-before-upgrade").hexdigest()
    store.write(root / "tokens.json", json.dumps({digest: {"name": "Travel Phone", "created": "original"}}))
    store.write(root / "speaker", "muted\n")
    store.write(root / "muted", "mac\n")
    store.initialize(root)
    registry = store.records(root)
    store.initialize(root)
    assert store.records(root) == registry
    assert [d["id"] for d in registry] == ["laptop", "mac", "phone"]
    assert hub.authorized(root, "Bearer paired-before-upgrade") == dict(name="Travel Phone", created="original", device="phone")
    assert (root / "speaker").read_text() == "muted\n"
    assert (root / "muted").read_text() == "mac\n"


def test_self_registration_edits_and_form_words(tmp_path):
    root = tmp_path
    store.initialize(root)
    assert store.records(root) == []
    for key, form in [("mica", "desktop"), ("opal", "laptop")]:
        store.control(root, "register", json.dumps([key, key.title(), "linux", form]))
        assert (root / "seen" / key).exists()
    store.control(root, "rename", json.dumps(["opal", "Travel"]))
    store.control(root, "register", json.dumps(["opal", "Original", "macos", "laptop"]))
    device = store.records(root)[1]
    assert device["name"] == "Travel" and device["platform"] == "macos"
    store.control(root, "alias", json.dumps(["opal", "backpack"]))
    for words, expected in [("my laptop", "opal"), ("the desktop", "mica"), ("backpack", "opal")]:
        assert store.control(root, "switch", words) == 0
        assert store.state(root)["speaker"] == expected
    store.control(root, "forget", json.dumps(["opal"]))
    assert store.state(root)["speaker"] == "mica"
    assert store.control(root, "switch", "backpack") == 2


def test_app_line_keeps_device_and_personalized_state(tmp_path):
    service = hub.Hub(tmp_path)
    for key in ("kitchen", "office"):
        with store.locked(tmp_path):
            store.register(tmp_path, key, key.title(), "ios", "tablet", "app")
    with service.subscribe("kitchen") as first, service.subscribe("office") as second:
        assert first.get()[1]["you"] == "kitchen"
        assert second.get()[1]["you"] == "office"
        service.accept(dict(version=1, text="Hello"))
        path, line, _ = service.pending[0]
        assert json.loads(path.read_text())["device"] == "kitchen"
        store.write(path.with_suffix(".p0"), json.dumps(dict(text="こんにちは。", language="ja", final=True)))
        service.tick()
        for client, key in ((first, "kitchen"), (second, "office")):
            assert client.get()[1]["you"] == key
            kind, event = client.get()
            assert kind == "line" and event["device"] == "kitchen" and event["audio"]
            assert event["language"] == "ja"


def test_relay_registers_before_tailing(monkeypatch, tmp_path):
    from contextlib import nullcontext
    import shlex
    from types import SimpleNamespace

    monkeypatch.setattr(remote_relay, "HOST", "test-hub")
    monkeypatch.setattr(remote_relay, "ME", "writing-desk")
    monkeypatch.setattr(remote_relay.routing, "settings", dict(device_name="Writer's Desk", device_form="desktop"))
    monkeypatch.setattr(remote_relay, "log", lambda message: None)
    def register(argv, input, **kwargs):
        assert argv[:-1] == [*remote_relay.SSH, "test-hub"]
        assert input == Path(store.__file__).read_bytes()
        _, _, action, words = shlex.split(argv[-1].split('exec "$py" ')[1])
        assert action == "register"
        assert store.control(tmp_path, action, words) == 0
    def tail(argv, **kwargs):
        assert argv[-1] == remote_relay.TAIL
        assert store.records(tmp_path)[0]["name"] == "Writer's Desk"
        return nullcontext(SimpleNamespace(stdout=[], stderr=[], wait=lambda: 0))
    def presence(root, stream, *, peer):
        assert peer == ["test-hub", False, remote_relay.routing.directory]
        return nullcontext()
    monkeypatch.setattr(remote_relay, "relay_presence", presence)
    monkeypatch.setattr(remote_relay.subprocess, "run", register)
    monkeypatch.setattr(remote_relay.subprocess, "Popen", tail)
    assert remote_relay.relay_once() == 0


def live_sessions(root):
    now = time.time()
    rows = [dict(origin="laptop", thread="t-1", at=now - 30, title="budget-app", agent="codex", t3=True),
            dict(origin="mac", thread="t-2", at=now - 600, title="Hearwire site", agent="claude", t3=True),
            dict(origin="mac", thread="t-3", at=now - 600, title="notes", agent="claude")]
    (root / "sessions.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_sessions_and_typed_route(api, tmp_path):
    live_sessions(tmp_path)
    cards = json.load(api("GET", "/v1/sessions"))["sessions"]
    assert [c["name"] for c in cards] == ["budget-app", "Hearwire site", "notes"]
    assert cards[0]["label"] == "budget-app (Codex on Windows laptop)" and cards[2]["route"] is None
    result = json.load(api("POST", "/v1/route", {"text": "tell hearwire site to check the links"}))
    assert result["verdict"] == "send" and result["message"] == "check the links"
    assert result["echo"] == "To Hearwire site (Claude on MacBook): check the links"
    assert json.load(api("POST", "/v1/route", {"text": "merge it"}))["candidates"][0]["thread"] == "t-1"
    assert json.load(api("POST", "/v1/route", {"text": "notes: hi"}))["verdict"] == "unroutable"
    assert json.load(api("POST", "/v1/route", {"text": "delete it"}))["risky"] is True
    heard = [json.loads(x) for x in (tmp_path / "talkback.jsonl").read_text().splitlines()]
    assert heard[0]["kind"] == "log" and heard[0]["mic"] == "phone" and "audio" not in heard[0]


def test_tell_sends_to_a_live_session_only(api, tmp_path, monkeypatch):
    live_sessions(tmp_path)
    api.hub.auto_send_voice = True
    monkeypatch.setattr(store, "SEND_WAIT_S", .2)
    reply = api("POST", "/v1/tell", {"origin": "laptop", "thread": "t-1", "text": "run the tests"})
    result = json_reply(reply)
    assert result["status"] == "queued" and result["detail"] == "" and result["unanswered"] is True
    sent = json.loads((tmp_path / "inbox.jsonl").read_text())
    assert (sent["to"], sent["thread"], sent["via"], sent["mic"], sent["text"]) == ("laptop", "t-1", "voice", "phone", "run the tests")
    assert json_reply(api("POST", "/v1/tell", {"origin": "laptop", "thread": "nope", "text": "show status"}),
                      404) == {"error": "that session is not live any more"}
    unroutable = json_reply(api("POST", "/v1/tell", {"origin": "mac", "thread": "t-3", "text": "show status"}), 409)
    assert unroutable.keys() == {"error"} and unroutable["error"].endswith(" can't take messages yet")
    assert json_reply(api("POST", "/v1/tell", {"origin": "laptop", "thread": "t-1", "text": "  "}),
                      400) == {"error": "expected text"}
    assert api("POST", "/v1/tell", {"origin": "laptop", "thread": "t-1", "text": "x"}, token="bad").status == 401


def test_voice_auto_send_is_hub_local_and_off_by_default(api, tmp_path, monkeypatch):
    live_sessions(tmp_path)
    assert api.hub.auto_send_voice is False
    monkeypatch.setattr(api.hub, "catalog", lambda origin: {"origin": origin, "auto_send_voice": True})
    calls = []
    def talk(*args):
        if args[1] == "send":
            calls.append(args)
        return {"status": "delivered"}

    monkeypatch.setattr(store, "talk", talk)
    path = "/v1/tell"
    body = dict(origin="laptop", thread="t-1", text="run the tests", via="voice", auto_send_voice=True)
    assert json.load(api("GET", "/v1/machines/laptop/catalog"))["auto_send_voice"] is False
    draft = json.load(api("POST", "/v1/route", {"text": body["text"]}))
    assert (draft["auto_send_voice"], draft["tripwire_risky"], draft["risky"]) == (False, False, True)
    response = api("POST", path, dict(body, confirmed=1))
    assert json_reply(response, 409) == {"ok": False, "error": "confirmation_required", "risky": False}
    assert not calls
    assert api("POST", path, dict(body, confirmed=True)).status == 200
    assert api("POST", path, dict(body, via="text")).status == 200
    api.hub.auto_send_voice = True
    assert json.load(api("GET", "/v1/machines/laptop/catalog"))["auto_send_voice"] is True
    assert api("POST", path, body).status == 200
    assert json_reply(api("POST", path, dict(body, text="restart the database")), 409) == {
        "ok": False, "error": "confirmation_required", "risky": True}
    assert len(calls) == 3


def test_utterance_is_transcribed_here_and_only_suggested(api, tmp_path, monkeypatch):
    live_sessions(tmp_path)
    seen = []

    pcm = object()
    def decode(path):
        seen.append(path.read_bytes())
        return pcm
    def transcribe(self, audio, names=(), language=None):
        assert audio is pcm
        seen.append(list(names))
        return "Tell the budget app Codex to run the tests.", language or "en", False
    monkeypatch.setattr(hub, "_decode", decode)
    monkeypatch.setattr(hub.SpeechToText, "transcribe_for_review", transcribe)
    monkeypatch.setattr(api.hub.verification, "verify_pcm", lambda audio: "off" if audio is pcm else "reject")
    result = json_reply(api("POST", "/v1/utterance", b"fake m4a", content_type="audio/mp4"))
    assert result["verdict"] == "send" and result["candidates"][0]["thread"] == "t-1"
    assert result["message"] == "run the tests."
    assert (result["auto_send_voice"], result["tripwire_risky"], result["risky"]) == (False, False, True)
    assert len(seen) == 2 and seen[0] == b"fake m4a" and "budget-app" in seen[1]
    assert not list((tmp_path / "render").glob("utterance-*"))          # the clip is not kept
    assert not (tmp_path / "inbox.jsonl").exists()                         # nothing sent without /v1/tell
    answer = json_reply(api("POST", "/v1/utterance", b"x", content_type="text/plain"), 400)
    assert isinstance(answer["error"], str)


def test_utterance_without_speech_to_text(api, tmp_path, monkeypatch):
    def missing(self, path, names=(), language=None):
        raise ImportError("faster_whisper")
    monkeypatch.setattr(hub, "_decode", lambda path: object())
    monkeypatch.setattr(hub.SpeechToText, "transcribe_for_review", missing)
    answer = json_reply(api("POST", "/v1/utterance", b"x", content_type="audio/wav"), 503)
    assert answer["code"] == "missing_dependency" and isinstance(answer["error"], str)


def active_session(root, origin, thread):
    session = dict(origin=origin, thread=thread, title="Build " + origin, t3=True, at=time.time())
    with (root / "sessions.jsonl").open("a", encoding="utf8") as records:
        records.write(json.dumps(session) + "\n")


def test_app_ack_waits_for_final_playback_and_binds_reply(api, tmp_path, monkeypatch):
    service = api.hub
    store.write(tmp_path / "speaker", "phone")
    service.changed()
    active_session(tmp_path, "mac", "same")
    active_session(tmp_path, "laptop", "same")
    entries = hub.tokens(tmp_path)
    entries[hashlib.sha256(b"other").hexdigest()] = {"name": "Other", "device": "other-phone"}
    store.write(tmp_path / "tokens.json", json.dumps(entries))
    assert json.load(api("GET", "/v1/settings/reply-window")) == dict(enabled=False, window_s=6)
    assert json_reply(api("POST", "/v1/settings/reply-window", dict(enabled=True, window_s=True)),
                      400)["code"] == "invalid_input"
    configured = json_reply(api("POST", "/v1/settings/reply-window", dict(enabled=True, window_s=6)))
    assert configured == dict(enabled=True, window_s=6) and configured["enabled"] is True
    assert json_reply(api("POST", "/v1/playback", {"line": "bad"}), 400)["code"] == "invalid_input"
    assert json_reply(api("POST", "/v1/reply-window/claim", {"window_id": "bad"}), 400)["code"] == "invalid_input"
    with service.subscribe("phone") as stream:
        assert stream.get_nowait()[0] == "state"
        service.accept(dict(hook_event_name="Stop", _origin="mac", _thread="same", last_assistant_message="Done"))
        render, _, _ = service.pending[0]
        store.write(render.with_suffix(".p0"), json.dumps(dict(text="Done", final=False)))
        service.tick()
        _, first = stream.get_nowait()
        assert not first.get("playback_ack")
        assert json_reply(api("POST", "/v1/playback", {"line": first["id"]}),
                          409)["code"] == "playback_unavailable"

        store.write(render.with_suffix(".p1"), json.dumps(dict(text="", final=True, complete=True)))
        service.tick()
        _, final = stream.get_nowait()
        assert final["final"] and final["audio"] is None and final["playback_ack"]
        assert stream.empty()
        assert api("POST", "/v1/playback", {"line": final["id"]}, token="other").status == 409
        playback = json_reply(api("POST", "/v1/playback", {"line": final["id"]}))
        assert playback.keys() == {"ok"} and playback["ok"] is True
        assert json_reply(api("POST", "/v1/playback", {"line": final["id"]}),
                          409)["code"] == "playback_unavailable"
        kind, spoken = stream.get_nowait()
        assert kind == "spoken" and spoken["title"] == "Build mac" and spoken["thread"] == "same"
        kind, window = stream.get_nowait()
        assert kind == "window" and window["window_s"] == 6
        claim = {"window_id": window["id"]}
        held = json_reply(api("POST", "/v1/reply-window/claim", claim))
        assert held == {"origin": "mac", "thread": "same", "upload_within_s": 60}
        assert json_reply(api("POST", "/v1/reply-window/claim", claim), 409)["code"] == "window_unavailable"
    monkeypatch.setattr(hub, "_decode", lambda path: object())
    monkeypatch.setattr(service.stt, "transcribe_for_review", lambda *_: ("Yes.", "en", False))
    stale = "/v1/utterance?reply_to=elsewhere&window_id=" + window["id"]
    assert api("POST", stale, b"fake", content_type="audio/wav").status == 409
    route = "/v1/utterance?reply_to=same&window_id=" + window["id"]
    assert api("POST", route, b"fake", token="other", content_type="audio/wav").status == 409
    result = json.load(api("POST", route, b"fake", content_type="audio/wav"))
    assert result["verdict"] == "send" and result["risky"]
    assert result["candidates"][0]["origin"] == "mac"
    assert api("POST", route, b"fake", content_type="audio/wav").status == 409


def test_desktop_receipt_and_mute_cancel_window(api, tmp_path):
    service = api.hub
    store.write(tmp_path / "speaker", "laptop")
    active_session(tmp_path, "mac", "build")
    assert api("POST", "/v1/settings/reply-window", dict(enabled=True, window_s=3)).status == 200
    event = dict(hook_event_name="PlaybackComplete", device="laptop", line="a"*32,
                 origin="mac", thread="build", _spooled_at=time.time())
    with service.subscribe("laptop") as stream:
        assert stream.get_nowait()[0] == "state"
        service.accept(dict(event, device="mac"))
        service.accept(dict(event, _spooled_at=time.time() - 20))
        assert stream.empty()
        service.accept(dict(hook_event_name="Stop", _origin="mac", _thread="build",
                            _reply_line=event["line"], last_assistant_message="Done"))
        assert stream.get_nowait()[0] == "line"
        service.accept(event)
        assert stream.get_nowait()[0] == "spoken"
        kind, window = stream.get_nowait()
        assert kind == "window" and window["device"] == "laptop"
        service.accept(event)
        assert stream.empty()
        assert api("POST", "/v1/mute", {"muted": True}).status == 200
        assert api("POST", "/v1/reply-window/claim", {"window_id": window["id"]}).status == 409


@pytest.mark.parametrize("tier,verdict,risky", [("pass", "send", False), ("borderline", "send", True),
                                               ("reject", "empty", False)])
def test_utterance_verification(api, tmp_path, monkeypatch, tier, verdict, risky):
    api.hub.auto_send_voice = True
    active_session(tmp_path, "mac", "build")
    seen = []
    monkeypatch.setattr(hub, "_decode", lambda path: object())
    monkeypatch.setattr(api.hub.verification, "verify_pcm", lambda audio: tier)
    monkeypatch.setattr(api.hub.stt, "transcribe_for_review",
                        lambda pcm, names, lang=None: (seen.append(pcm), ("Run the tests.", "en", False))[1])
    response = api("POST", "/v1/utterance", b"fake", content_type="audio/wav")
    result = json.load(response)
    assert (result["verification"], result["verdict"], result["risky"]) == (tier, verdict, risky)
    assert not list((tmp_path / "render").glob("utterance-*"))
    if tier == "reject":
        assert not seen
        audit = json.loads((tmp_path / "talkback.jsonl").read_text())
        assert audit["transcript"] == "" and audit["verdict"] == "rejected_speaker"


def test_voiceprint_endpoints(api, monkeypatch):
    assert json.load(api("GET", "/v1/voiceprint")) == {"enrolled": False}
    assert json_reply(api("POST", "/v1/voiceprint", dict(owner=["!", "!"], bella=["!", "!"])),
                      400)["code"] == "invalid_input"
    raw = [b"first", b"second"]
    clips = [base64.b64encode(clip).decode() for clip in raw]

    def enroll(owner, bella):
        assert owner == raw and bella == raw
        return {"enrolled": True}

    monkeypatch.setattr(api.hub.verification, "enroll", enroll)
    response = api("POST", "/v1/voiceprint", dict(owner=clips, bella=clips))
    enrolled = json_reply(response, 201)
    assert enrolled.keys() == {"enrolled"} and enrolled["enrolled"] is True
    for data in (None, {}, {"confirmed": 1}, {"confirmed": False}):
        response = api("DELETE", "/v1/voiceprint", data)
        assert json_reply(response, 409)["code"] == "confirmation_required"
    for data in (b"[]", b" " * 20000 + b'{"confirmed":true}'):
        assert json_reply(api("DELETE", "/v1/voiceprint", data), 400)["code"] == "invalid_input"
    deleted = json_reply(api("DELETE", "/v1/voiceprint", {"confirmed": True}))
    assert deleted.keys() == {"enrolled"} and deleted["enrolled"] is False

    def unavailable(*args):
        raise VerificationUnavailable()

    monkeypatch.setattr(hub, "_decode", lambda path: object())
    monkeypatch.setattr(api.hub.verification, "verify_pcm", unavailable)
    response = api("POST", "/v1/utterance", b"fake", content_type="audio/wav")
    assert json_reply(response, 503)["code"] == "verification_unavailable"

    def enrolment_fails(*clips):
        raise hub.InvalidEnrollment("synthetic bad enrolment")

    monkeypatch.setattr(api.hub.verification, "enroll", enrolment_fails)
    response = api("POST", "/v1/voiceprint", dict(owner=clips, bella=clips))
    assert json_reply(response, 422) == {"error": "synthetic bad enrolment", "code": "invalid_enrollment"}

    monkeypatch.setattr(api.hub.verification, "enroll", unavailable)
    monkeypatch.setattr(api.hub.verification, "delete", unavailable)
    response = api("POST", "/v1/voiceprint", dict(owner=clips, bella=clips))
    assert json_reply(response, 503)["code"] == "verification_unavailable"
    response = api("DELETE", "/v1/voiceprint", {"confirmed": True})
    assert json_reply(response, 503)["code"] == "verification_unavailable"


def test_voiceprint_mutations_are_audited(api, tmp_path, monkeypatch):
    verification = api.hub.verification
    monkeypatch.setattr(verification, "enroll", lambda *clips: {"enrolled": True})
    monkeypatch.setattr(verification, "delete", lambda: {"enrolled": False})
    clips = ["YQ==", "Yg=="]
    assert api("PUT", "/v1/voiceprint", {"owner": clips, "bella": clips}).status == 201
    assert api("DELETE", "/v1/voiceprint").status == 409
    assert api("DELETE", "/v1/voiceprint", {"confirmed": True}).status == 200
    entries = [json.loads(line) for line in (tmp_path / "talkback.jsonl").read_text().splitlines()]
    assert [(e["mic"], e["verdict"]) for e in entries] == [
        ("phone", "voiceprint_enrolled"), ("phone", "voiceprint_deleted"),
    ]
    assert all(set(e) == {"id", "mic", "verdict", "kind", "logged"} for e in entries)


def test_utterance_removes_controls_before_routing(api, tmp_path, monkeypatch):
    active_session(tmp_path, "mac", "build")
    monkeypatch.setattr(hub, "_decode", lambda path: object())
    monkeypatch.setattr(api.hub.stt, "transcribe_for_review",
                        lambda *_: ("de\x00lete\r\neverything\x7f\u2028in\u2029drafts\ud800", "en", False))
    result = json.load(api("POST", "/v1/utterance", b"fake", content_type="audio/wav"))
    assert result["risky"] is True
    assert result["transcript"] == result["message"] == "delete  everything in drafts"


def test_route_replay_honors_borderline_hold(api, monkeypatch):
    service = api.hub
    monkeypatch.setattr(service.policy, "settings", lambda: {"replay": True})
    calls = []
    monkeypatch.setattr(service.policy, "replay", lambda command, snapshot: calls.append(command) or "queued")
    service.borderline_hold("phone", start=True)
    result = json.load(api("POST", "/v1/route", {"text": "repeat that"}))
    assert (result["verdict"], result["status"], result["risky"]) == (
        "speech_command", "confirmation_required", True)
    assert calls == []


def test_borderline_hold_is_device_scoped_and_expires(api, tmp_path, monkeypatch):
    active_session(tmp_path, "mac", "build")
    store.write(tmp_path / "tokens.json", json.dumps({
        hashlib.sha256(b"secret").hexdigest(): {"device": "phone"},
        hashlib.sha256(b"second").hexdigest(): {"device": "tablet"},
    }))
    monkeypatch.setattr(hub, "_decode", lambda path: object())
    monkeypatch.setattr(api.hub.verification, "verify_pcm", lambda _: "borderline")
    monkeypatch.setattr(api.hub.stt, "transcribe_for_review", lambda *_: ("show status", "en", False))
    monkeypatch.setattr(store, "talk", lambda *args: {"status": "delivered"})
    result = json.load(api("POST", "/v1/utterance", b"fake", content_type="audio/wav"))
    assert result["risky"] is True
    payload = dict(origin="mac", thread="build", text="show the current status", via="text")
    assert api("POST", "/v1/tell", payload, token="second").status == 200
    assert api("POST", "/v1/tell", dict(payload, confirmed=True)).status == 200
    assert api("POST", "/v1/tell", payload).status == 409
    with api.hub.lock:
        api.hub.borderline_until["phone"] = time.monotonic() - 1
    assert api("POST", "/v1/tell", payload).status == 200


@pytest.mark.parametrize("path", ["/v1/state", "/v1/sessions", "/v1/audio/" + "a"*32 + ".m4a"])
def test_sensitive_hub_responses_are_not_cached(api, tmp_path, path):
    (tmp_path / "audio" / ("a"*32 + ".m4a")).write_bytes(b"test audio")
    response = api("GET", path)
    assert response.status == 200 and response.getheader("Cache-Control") == "no-store"


def test_render_admission_caps_pending_and_request_files(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    service = hub.Hub(tmp_path, verification=SpeakerVerification(tmp_path))

    def queue(origin):
        event = dict(_origin=origin, text="test line")
        service.render(event, service.line(event, "phone"))

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(queue, ["one"] * (hub.RENDER_MAX + 1)))
        assert len(service.pending) == len(list((tmp_path / "render").glob("*.json"))) == hub.RENDER_PER_ORIGIN
        list(pool.map(queue, (f"other-{index}" for index in range(hub.RENDER_MAX))))
    assert len(service.pending) == len(list((tmp_path / "render").glob("*.json"))) == hub.RENDER_MAX


def test_thread_read_endpoint(api, tmp_path, monkeypatch):
    live_sessions(tmp_path)
    asked = []

    run = "run:thread:t-1:ordinal:2"

    def read(root, record, wait=None):
        asked.append(record)
        message = dict(role="assistant", text="All pass.")
        if record.get("media") is True:
            message["content"] = [dict(type="html", name="Bella preview")]
        if record.get("turns") is True:
            message["run"] = run
        data = dict(status="idle", messages=[message])
        if record.get("historySubagents"):
            data["subagents"] = [dict(run=run, thread=None, title="Remote check", status="completed", provider="")]
        return dict(id=record["id"], kind="reply", status="ok", data=data)
    monkeypatch.setattr(store, "read", read)
    reply = api("GET", "/v1/thread?origin=laptop&thread=t-1&limit=500")
    body = json.load(reply)
    assert reply.status == 200 and body["messages"][0]["text"] == "All pass."
    assert body["session"]["name"] == "budget-app" and body["session"]["readable"] is True
    assert (asked[0]["to"], asked[0]["thread"], asked[0]["t3"], asked[0]["limit"]) == ("laptop", "t-1", True, 40)
    assert "turns" not in asked[0] and "run" not in body["messages"][0]

    linked = json_reply(api("GET", "/v1/thread?origin=laptop&thread=t-1&turns=1"))
    assert asked[-1]["private"] is True and asked[-1]["turns"] is True
    assert (asked[-1]["to"], asked[-1]["thread"]) == ("laptop", "t-1")
    assert linked["messages"] == [dict(body["messages"][0], run=run)]
    assert "subagents" not in body
    assert linked["subagents"] == [dict(run=run, thread=None, title="Remote check", status="completed", provider="")]
    rich = json_reply(api("GET", "/v1/thread?origin=laptop&thread=t-1&media=1&turns=1"))
    assert asked[-1]["private"] and asked[-1]["media"] and asked[-1]["turns"]
    assert rich["messages"] == [dict(linked["messages"][0], content=[dict(type="html", name="Bella preview")])]
    assert api("GET", "/v1/thread?origin=laptop&thread=gone").status == 404
    monkeypatch.setattr(store, "read", lambda root, record, wait=None: dict(status="queued"))
    assert api("GET", "/v1/thread?origin=laptop&thread=t-1").status == 504
    assert api("GET", "/v1/thread?origin=laptop&thread=t-1", token="bad").status == 401


def test_typed_tell_is_marked_as_typed(api, tmp_path, monkeypatch):
    live_sessions(tmp_path)
    monkeypatch.setattr(store, "SEND_WAIT_S", .1)
    api("POST", "/v1/tell", {"origin": "laptop", "thread": "t-1", "text": "hi", "via": "text"}).read()
    assert json.loads((tmp_path / "inbox.jsonl").read_text())["via"] == "typed"


def test_listening_and_skip_controls(api, tmp_path):
    def events():
        return [json.loads(x) for x in (tmp_path / "events.jsonl").read_text().splitlines()]
    for on in (True, False):
        body = {"on": on, "answered": {"origin": "laptop", "thread": "t-1"}}
        reply = json_reply(api("POST", "/v1/listening", body))
        assert reply.keys() == {"ok", "holding"}
        assert reply["ok"] is True and reply["holding"] is on
    assert json_reply(api("POST", "/v1/listening", {"on": "yes"}), 400) == {"error": "expected boolean on"}
    assert json_reply(api("POST", "/v1/skip", {})) == {"ok": True}
    got = [(e["control"], e.get("on"), e.get("skip")) for e in events() if e.get("hook_event_name") == "Control"]
    assert got == [("hold", True, None), ("hold", False, "t-1"), ("skip", None, None)]
    result = json.load(api("POST", "/v1/route", {"text": "Skip."}))
    assert result["verdict"] == "skip" and events()[-1]["control"] == "skip"


def test_main_registers_its_own_sessions_and_delivers_to_them(tmp_path, monkeypatch):
    store.write(tmp_path / "devices.json", json.dumps([]))
    service = hub.Hub(tmp_path, machine="hub")
    monkeypatch.setattr(hub.talkback, "_t3_query", lambda sql, arg: "t3-thread" if "provider_threads" in sql else "Hello")
    service.accept(dict(hook_event_name="Stop", session_id="codex-sess", _source="codex",
                        last_assistant_message="Hello! What can I help you with?", _spooled_at=time.time()))
    service.accept(dict(hook_event_name="Stop", session_id="x", _origin="laptop", _spooled_at=time.time()))
    rows = [json.loads(x) for x in (tmp_path / "sessions.jsonl").read_text().splitlines()]
    assert len(rows) == 1
    assert (rows[0]["origin"], rows[0]["thread"], rows[0]["t3"], rows[0]["title"], rows[0]["agent"]) == \
        ("hub", "t3-thread", True, "Hello", "codex")
    delivered = []
    monkeypatch.setattr(hub.talkback, "deliver",
                        lambda record: delivered.append(record["text"]) or hub.talkback.DeliveryResult("delivered", "Sent."))
    mine = dict(id="a" * 32, at=time.time(), to="hub", thread="t3-thread", t3=True, text="hi")
    other = dict(mine, id="b" * 32, to="laptop")
    service.deliver_local(iter([json.dumps(other).encode(), None, json.dumps(mine).encode(), json.dumps(mine).encode()]))
    assert delivered == ["hi"]
    result = json.loads((tmp_path / "talkback.jsonl").read_text().splitlines()[-1])
    assert (result["id"], result["status"], result["kind"]) == ("a" * 32, "delivered", "result")


def test_machines_catalog_summary_and_new_threads(api, tmp_path, monkeypatch):
    folder = tmp_path / "catalogs"
    folder.mkdir()
    cat = dict(origin="laptop", name="Windows laptop", observed=time.time(), rev="r1", t3=True,
               projects=[dict(id="p1", name="Budget app")], local=[],
               agents=[dict(instance="codex", name="Codex", models=[dict(id="gpt-6.2-astra")])],
               summary=dict(mode="claude", model=None))
    (folder / "laptop.json").write_text(json.dumps(cat))
    machines = json.load(api("GET", "/v1/machines"))["machines"]
    assert [(m["origin"], m["online"], m["agents"]) for m in machines] == [("laptop", True, 1)]
    assert json.load(api("GET", "/v1/machines/laptop/catalog"))["rev"] == "r1"
    assert api("GET", "/v1/machines/nobody/catalog").status == 404
    sent = []

    def command(root, record, wait=None, kind="read"):
        sent.append((kind, record))
        if kind == "summary":
            return dict(status="ok", data=dict(mode=record["mode"], model=record.get("model")))
        if kind == "start":
            return dict(status="ok", data=dict(thread="mcp:new"))
        return dict(status="ok", data=dict(messages=[dict(role="user", text="check totals"),
                                                     dict(role="assistant", text="Totals are off by a cent.")]))
    monkeypatch.setattr(store, "read", command)
    reply = api("PUT", "/v1/machines/laptop/summary", {"mode": "off"})
    assert reply.status == 200 and json.load(reply)["mode"] == "off"
    assert json.loads((folder / "laptop.json").read_text())["summary"]["mode"] == "off"
    reply = api("PUT", "/v1/machines/laptop/summary", {"mode": "cloud"})
    assert reply.status == 200 and json.load(reply)["mode"] == "cloud"
    assert api("PUT", "/v1/machines/laptop/summary", {"mode": "invalid"}).status == 400
    start = dict(origin="laptop", project="p1", instance="codex", model="gpt-6.2-astra",
                 message="Check the totals.", catalogRev="r1")
    reply = api("POST", "/v1/threads", start)
    body = json_reply(reply, 201)
    assert body["origin"] == body["session"]["origin"] == "laptop"
    assert body["thread"] == body["session"]["thread"] == "mcp:new"
    assert body["session"]["name"] == "Check the totals."
    assert sent[-1][0] == "start" and sent[-1][1]["message"] == "Check the totals."
    assert json_reply(api("POST", "/v1/threads", dict(start, model="gpt-9")), 409)["code"] == "stale_catalog"
    assert json_reply(api("POST", "/v1/threads", dict(start, message=" ")), 400)["code"] == "invalid_input"
    assert json_reply(api("POST", "/v1/threads", dict(start, origin="nobody")), 404)["code"] == "not_found"
    draft = json_reply(api("POST", "/v1/threads/handoff", {"origin": "laptop", "thread": "mcp:new"}))
    assert (draft["source"]["origin"], draft["source"]["thread"]) == ("laptop", "mcp:new")
    assert "Me: check totals" in draft["draft"] and "Agent: Totals are off by a cent." in draft["draft"]
    assert json_reply(api("POST", "/v1/threads/handoff", {"origin": "laptop", "thread": "missing"}),
                      404)["code"] == "not_found"
    reply = api("POST", "/v1/threads/help", {"origin": "laptop"})
    assert json_reply(reply, 409) == {"ok": False, "error": "no_hearwire_project"}
    cat["projects"][0]["name"] = "Hearwire"
    (folder / "laptop.json").write_text(json.dumps(cat))
    reply = api("POST", "/v1/threads/help", {"origin": "laptop", "problem": "Bella is silent"})
    body = json_reply(reply, 201)
    assert body["origin"] == body["session"]["origin"] == "laptop"
    assert body["thread"] == body["session"]["thread"] == "mcp:new"
    assert body["session"]["name"] == "Hearwire help"
    kind, sent_start = sent[-1]
    assert kind == "start" and sent_start["instance"] == "codex" and sent_start["project"] == "p1"
    assert sent_start["message"].startswith("Help me troubleshoot Hearwire") and "hearwire doctor --json" in sent_start["message"]
    assert sent_start["message"].endswith("What I noticed: Bella is silent")
    assert json_reply(api("POST", "/v1/threads/help", {"origin": "nobody"}), 404)["code"] == "not_found"
    cat["agents"] = [dict(runtime="local", instance="local", name="Local chat", models=[dict(id="qwen3:8b")])]
    (folder / "laptop.json").write_text(json.dumps(cat))
    reply = api("POST", "/v1/threads/help", {"origin": "laptop"})
    assert json_reply(reply, 409)["code"] == "no_agent"   # local chat cannot run commands


def test_language_api(api, monkeypatch):
    assert json.load(api("GET", "/v1/state"))["language"] == "en"
    route = json.load(api("POST", "/v1/route", {"text": "¿Sí?", "language": "es-MX"}))
    assert route["language"] == "es" and route["risky"]
    assert api("POST", "/v1/route", {"text": "skip", "language": "fr"}).status == 400
    assert api("POST", "/v1/utterance?language=fr", b"x", content_type="audio/wav").status == 400
    monkeypatch.setattr(hub, "_decode", lambda path: object())
    monkeypatch.setattr(hub.SpeechToText, "transcribe_for_review", lambda self, pcm, names, lang: ("停止", lang, False))
    response = api("POST", "/v1/utterance?language=zh-Hans", b"x", content_type="audio/wav")
    result = json.load(response)
    assert result["language"] == "zh" and result["verdict"] == "skip"


def test_stt_model_selection_and_detection(monkeypatch, tmp_path):
    import types
    import language_packs
    import speech_input

    monkeypatch.setitem(sys.modules, "faster_whisper", types.SimpleNamespace(
        WhisperModel=lambda model, **options: (model, options)))
    (tmp_path / "tokenizer.json").write_text("{}")
    monkeypatch.setattr(language_packs, "stt_model_path", lambda: tmp_path)
    monkeypatch.setattr(language_packs, "ROOT", tmp_path / "packs")
    english = tmp_path / "english"
    english.mkdir()
    monkeypatch.setitem(sys.modules, "faster_whisper.utils", types.SimpleNamespace(
        download_model=lambda name, local_files_only: str(english) if name == "small.en" and local_files_only else None))
    with pytest.raises(FileNotFoundError, match="lang add en"):
        speech_input.load_model("en")
    (english / "tokenizer.json").write_text("{}")
    for code in ("en", "es", "zh", "ja"):
        model, options = speech_input.load_model(code, device="cpu")
        assert model == str(english if code == "en" else tmp_path)
        assert options == dict(device="cpu", compute_type="int8", local_files_only=True)
    class Detector:
        def detect_language(self, audio):
            return "fr", .7, [("fr", .7), ("en", .2), ("zh", .1)]
    assert speech_input.clip_language(Detector(), [], "zh", True) == "en"
    assert speech_input.clip_language(None, [], "zh", False) == "zh"


def test_hub_reuses_turbo_and_returns_decoder_language(tmp_path, monkeypatch):
    import types

    service = hub.Hub(tmp_path, language="zh", stt_language_detection=True)
    loads, decodes = [], []

    class Model:
        def detect_language(self, audio):
            return "de", .8, [("de", .8), ("en", .15), ("zh", .05)]

        def transcribe(self, audio, **options):
            decodes.append(options["language"])
            return [types.SimpleNamespace(text="ok")], None

    def load(path, code):
        loads.append(code)
        return Model()

    monkeypatch.setattr(hub.speech_input, "model_path", lambda *args: tmp_path)
    monkeypatch.setattr(service.stt, "_load_model", load)
    monkeypatch.setattr(hub.router_language, "read_heard_as", lambda: {})
    import stt
    monkeypatch.setattr(stt, "_decode", lambda path: bytes(64000))
    for requested, expected in ((None, "en"), ("ja", "ja"), ("en", "en"), ("es", "es")):
        assert service.transcribe(tmp_path / "fixture", language=requested) == ("ok", expected)
    # both models stay loaded: the multilingual pack once, small.en once
    assert loads == ["zh", "en"] and decodes == ["en", "ja", "en", "es"]


def test_follow_origin_reaches_restricted_ssh_without_playing_on_selected_speaker(tmp_path):
    import relay_broker
    import relay_writes

    service = hub.Hub(tmp_path, machine="hub")
    with store.locked(tmp_path):
        for device in ("source", "selected", "listener"):
            store.register(tmp_path, device, device, "linux", "desktop", "ssh")
    (tmp_path / ".bound-hub-v1").touch()
    followers = tmp_path / "bound-followers-v1"
    followers.mkdir()
    for device in ("selected", "listener"):
        (followers / device).touch()
    store.change(tmp_path, "switch", "selected")
    service.note_reply_route("source", "t", "listener")
    event = dict(hook_event_name="Stop", session_id="t", _thread="t", last_assistant_message="Done.")
    result = relay_writes.dispatch(tmp_path, "source", "forward", dict(session=None, event=event))
    assert result["handled"] is True
    deferred = json.loads((tmp_path / "events.jsonl").read_bytes().splitlines()[-1])
    assert deferred["hook_event_name"] == relay_writes.FOLLOW_REPLY
    assert relay_broker.event_line(tmp_path, "selected", deferred) is None
    assert relay_broker.event_line(tmp_path, "listener", deferred) is None
    service.accept(deferred)
    addressed = json.loads((tmp_path / "events.jsonl").read_bytes().splitlines()[-1])
    assert relay_broker.event_line(tmp_path, "selected", addressed) is None
    wire = relay_broker.event_line(tmp_path, "listener", addressed)
    script, payload = remote_relay.decide(wire, time.time(), me="listener")
    assert script is not None and payload["last_assistant_message"] == "Done."


def test_failed_local_adapter_returns_sanitized_failure_and_worker_continues(tmp_path, monkeypatch):
    import relay_client

    service = hub.Hub(tmp_path, machine="hub")
    broken, good = "a" * 32, "b" * 32
    replies = tmp_path / "replies"
    store.make_directory(replies)

    def handle(record, machine):
        if record["id"] == broken:
            raise TypeError("private adapter payload")
        return dict(id=record["id"], kind="reply", status="ok")

    monkeypatch.setattr(hub.talkback, "handle", handle)
    monkeypatch.setattr(relay_client, "enabled", lambda: False)
    service.deliver_local(json.dumps(dict(id=key, kind="read", to="hub")) for key in (broken, good))
    assert json.loads((replies / (broken + ".json")).read_bytes()) == dict(
        id=broken, kind="reply", status="failed", detail="Local delivery failed")
    assert json.loads((replies / (good + ".json")).read_bytes())["status"] == "ok"


def test_subscribe_cleans_up_after_storage_failure(tmp_path, monkeypatch):
    service = hub.Hub(tmp_path)
    def broken_snapshot(*_):
        raise OSError("disk busy")

    monkeypatch.setattr(service, "snapshot", broken_snapshot)
    with pytest.raises(OSError), service.subscribe("desktop", control_only=True):
        pytest.fail("subscription should fail during setup")
    assert not service.clients and not service.control_clients


def test_tick_keeps_last_state_and_retries_storage(tmp_path, monkeypatch, capsys):
    service = hub.Hub(tmp_path)
    prior = service.last_state
    changed = service.changed
    sweeps = []
    inbox_states = []

    def broken():
        raise OSError("state disk busy")

    def sweep(*_):
        sweeps.append(time.monotonic())
        if len(sweeps) < 3:
            raise OSError("retention disk busy")

    monkeypatch.setattr(service, "changed", broken)
    monkeypatch.setattr(hub.hub_retention, "sweep", sweep)
    monkeypatch.setattr(service.inbox, "tick", lambda _emit, devices: inbox_states.append(devices))
    service.tick()
    service.tick()
    assert service.last_state is prior
    assert inbox_states == [prior["devices"]] * 2
    assert capsys.readouterr().err.count("disk busy") == 2
    monkeypatch.setattr(service, "changed", changed)
    service.tick()
    assert service.last_state is not prior
    assert len(sweeps) == 3 and service.next_prune > sweeps[-1]


@pytest.mark.parametrize("receipt", [False, True])
def test_approval_body_too_large_with_or_without_receipt(api, monkeypatch, receipt):
    monkeypatch.setattr(hub.approval_api.approvals, "settings", lambda _: {"phone_approvals": True})
    headers = {"Idempotency-Key": "a" * 32} if receipt else {}
    response = api("POST", "/v1/approvals/" + "b" * 32 + "/answer", b"x" * 1025,
                   content_type="application/json", extra_headers=headers)
    assert json_reply(response, 413)["code"] == "body_too_large"


def test_cli_read_rejects_malformed_thread_object(monkeypatch):
    from types import SimpleNamespace

    import t3_adapter

    monkeypatch.setattr(t3_adapter, "command", lambda: ["t3"])
    monkeypatch.setattr(t3_adapter, "run_cli",
                        lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stdout=b'{"thread": ["bad"]}'))
    assert t3_adapter.read("thread", 1, str) == (False, "T3 returned an invalid thread")


def test_relay_reply_lookup_skips_invalid_spool_lines(tmp_path):
    import relay_writes

    store.initialize(tmp_path)
    now = time.time()
    key = "a" * 32
    request = dict(kind="read", id=key, to="laptop", thread="t", at=now - 1)
    valid = (json.dumps(request) + "\n").encode()
    (tmp_path / "inbox.jsonl").write_bytes(valid + b'{"broken":\n[]\n\xff\n')
    found, _ = relay_writes._request(tmp_path, "laptop", "reply", key, now)
    assert found == request


def test_spool_append_invalidates_an_unterminated_json_record(tmp_path):
    path = tmp_path / "talkback.jsonl"
    path.write_bytes(b'{"partial": true}')
    with store.locked(tmp_path):
        store._append(path, {"complete": True}, store.TALK_LOG_MAX)
    old, new = path.read_bytes().splitlines()
    with pytest.raises(ValueError):
        json.loads(old)
    assert json.loads(new) == {"complete": True}
