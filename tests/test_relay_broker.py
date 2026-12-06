"""Offline forced-command boundary checks. All disk state is disposable."""
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time

import pytest

import relay_broker as broker

from suite_support import WAIT_TIMEOUT, wait_until


def invocation(root, command):
    return dict(args=[sys.executable, "-I", "-S", str(Path(broker.__file__).resolve().parents[1] / "relay_broker.py"),
                      "--root", str(root), "--origin", "desktop"],
                env=dict(os.environ, SSH_ORIGINAL_COMMAND=command),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)


@pytest.mark.parametrize("command", [
    "", "exec tail", "hearwire-relay-v1 tokens", "hearwire-relay-v1  ping",
    "hearwire-relay-v1 ping ", "hearwire-relay-v1 ping\n", "hearwire-relay-v1 ping peer",
])
def test_denied_command_discloses_nothing(tmp_path, command):
    p = subprocess.run(**invocation(tmp_path, command), input=b"", timeout=WAIT_TIMEOUT)
    assert p.returncode and not p.stdout
    assert json.loads(p.stderr) == {"ok": False, "error": "request rejected"}
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("body", [
    b"{} {}", b"[]", b'{"bad":NaN}', b'{"bad":1e999}', b'{"x":1,"x":2}',
    b" " * (broker.LIMIT + 1), b'"\xff"',
])
def test_rejects_invalid_document_before_dispatch(body):
    with pytest.raises(ValueError):
        broker.document(body)


@pytest.mark.parametrize("body", [b"[]", b" " * (broker.LIMIT + 1)])
def test_bad_write_does_not_mark_origin_ready(tmp_path, body):
    p = subprocess.run(**invocation(tmp_path, "hearwire-relay-v1 register"), input=body, timeout=WAIT_TIMEOUT)
    assert p.returncode and not list(tmp_path.iterdir())


def test_forced_broker_refuses_to_answer_for_a_peer(tmp_path):
    key = "f" * 32
    inbox = tmp_path / "inbox.jsonl"
    record = dict(kind="read", id=key, to="other", thread="test-thread", at=time.time())
    inbox.write_text(json.dumps(record) + "\n", encoding="ascii")
    body = json.dumps(dict(id=key, kind="reply", status="ok", data={"messages": []})).encode()
    denied = subprocess.run(**invocation(tmp_path, "hearwire-relay-v1 reply"), input=body, timeout=WAIT_TIMEOUT)
    assert denied.returncode and not denied.stdout
    assert not (tmp_path / "replies").exists()
    assert json.loads(inbox.read_bytes()) == record
    record.update(to="desktop", at=time.time())
    inbox.write_text(json.dumps(record) + "\n", encoding="ascii")
    subprocess.run(**invocation(tmp_path, "hearwire-relay-v1 reply"), input=body, timeout=WAIT_TIMEOUT, check=True)
    assert json.loads((tmp_path / "replies" / (key + ".json")).read_bytes())["origin"] == "desktop"


def test_forced_broker_refuses_a_forged_event_origin(tmp_path):
    event = {"version": 1, "text": "hello", "_origin": "peer"}
    args = invocation(tmp_path, "hearwire-relay-v1 forward")
    body = json.dumps(dict(session=None, event=event)).encode()
    denied = subprocess.run(**args, input=body, timeout=WAIT_TIMEOUT)
    assert denied.returncode and not denied.stdout
    assert not (tmp_path / "events.jsonl").exists()
    (tmp_path / '.bound-hub-v1').touch()
    event["_origin"] = "desktop"
    body = json.dumps(dict(session=None, event=event)).encode()
    subprocess.run(**args, input=body, timeout=WAIT_TIMEOUT, check=True)
    record = json.loads((tmp_path / 'events.jsonl').read_bytes())
    assert (record['to'], record['speech']['_origin']) == ('unassigned', 'desktop')


def test_inspect_cannot_list_peers_or_read_secrets(tmp_path):
    (tmp_path / "tokens.json").write_text('{"secret":"redacted"}')
    (tmp_path / "seen").mkdir()
    (tmp_path / "seen" / "peer").touch()
    p = subprocess.run(**invocation(tmp_path, "hearwire-relay-v1 inspect"), input=b"", timeout=WAIT_TIMEOUT, check=True)
    assert json.loads(p.stdout) == dict(ok=True, protocol=1, origin="desktop",
                                        health=dict(events=False, inbox=False, online=False))
    assert not (tmp_path / "relay-ready").exists()


def test_ping_only_marks_fixed_origin(tmp_path):
    p = subprocess.run(**invocation(tmp_path, "hearwire-relay-v1 ping"),
                       input=b'{"origin":"peer"}', timeout=WAIT_TIMEOUT, check=True)
    assert json.loads(p.stdout) == dict(ok=True, protocol=1, origin="desktop")
    folder = tmp_path / "relay-ready"
    assert list(folder.iterdir()) == [folder / "desktop.json"]
    evidence = json.loads((folder / "desktop.json").read_bytes())
    assert evidence == dict(protocol=1, origin="desktop", at=evidence["at"])
    assert 0 <= time.time() - evidence["at"] < 30
    if os.name == "posix":
        assert (folder / "desktop.json").stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("kind", ["PlaybackComplete", "PolicyPlayed", "PolicyDevice", "Register", "unknown"])
def test_selected_machine_cannot_read_non_speech(tmp_path, kind):
    (tmp_path / "speaker").write_text("desktop")
    assert broker.event_line(tmp_path, "desktop", dict(version=1, text="private", hook_event_name=kind)) is None


def test_event_visibility(tmp_path):
    (tmp_path / "speaker").write_text("peer")
    speech = dict(hook_event_name="Stop", last_assistant_message="example")
    assert broker.event_line(tmp_path, "desktop", speech) is None
    assert broker.event_line(tmp_path, "peer", dict(speech, private=True, _origin="desktop")) is None
    (tmp_path / "policy-active").touch()
    assert broker.event_line(tmp_path, "peer", speech) is None
    policy = dict(hook_event_name="PolicySpeech", speech=speech, targets=["peer"])
    assert broker.event_line(tmp_path, "desktop", policy) is None
    assert broker.event_line(tmp_path, "desktop", dict(policy, targets="desktop")) is None
    assert "peer" not in broker.event_line(tmp_path, "desktop", dict(policy, targets=["peer", "desktop"]))
    ctl = dict(hook_event_name="Control", control="hold", skip="private-thread")
    assert broker.event_line(tmp_path, "desktop", dict(ctl, to="peer")) is None
    assert "private-thread" not in broker.event_line(tmp_path, "desktop", ctl)
    (tmp_path / "muted").touch()
    assert broker.event_line(tmp_path, "peer", policy) is None


def test_progress_cancellation_reaches_only_prior_speaker_even_after_mute(tmp_path):
    now = time.time()
    end = dict(hook_event_name="PolicyProgressEnd", progress_key="a"*32, targets=["peer","mac"],
               _spooled_at=now, text="ignored private data")
    item = dict(hook_event_name="PolicyProgress", targets=["peer"], speech=dict(version=1, text="Checking."))
    (tmp_path / "speaker").write_text("mac")
    assert broker.event_line(tmp_path, "peer", item) is None
    (tmp_path / "speaker").write_text("peer")
    assert broker.event_line(tmp_path, "peer", item).startswith("peer ")
    assert broker.event_line(tmp_path, "mac", item) is None
    (tmp_path / "policy-active").touch()
    assert broker.event_line(tmp_path, "peer", item)
    assert broker.event_line(tmp_path, "mac", item) is None
    (tmp_path / "muted").touch()
    assert broker.event_line(tmp_path, "peer", item) is None
    (tmp_path / "policy-active").unlink()
    _, raw = broker.event_line(tmp_path, "peer", end).split(" ", 1)
    assert json.loads(raw) == dict(hook_event_name="PolicyProgressEnd", targets=["peer"],
                                   progress_key="a"*32, _spooled_at=now)
    assert broker.event_line(tmp_path, "desk", end) is None


def test_inbox_drops_foreign_and_stale_records():
    assert broker.inbox_line("desktop", dict(to="peer", at=time.time())) is None
    assert broker.inbox_line("desktop", dict(to="desktop", at=time.time() - 100)) is None
    assert broker.inbox_line("desktop", dict(to="desktop", at="invalid")) is None


def test_broker_drops_skip_after_two_seconds_in_the_hub_queue(tmp_path, monkeypatch):
    (tmp_path / "speaker").write_text("desktop")
    monkeypatch.setattr(broker.time, "time", lambda: 100.0)
    skip = dict(hook_event_name="Control", control="skip", _spooled_at=98.5)
    owner, line = broker.event_line(tmp_path, "desktop", skip).split(" ", 1)
    assert owner == "desktop" and json.loads(line) == skip
    assert broker.event_line(tmp_path, "desktop", dict(skip, _spooled_at=98.0)) is None


def test_addressed_skip_reaches_prior_speaker_only_while_fresh(tmp_path, monkeypatch):
    (tmp_path / "speaker").write_text("new-speaker")
    monkeypatch.setattr(broker.time, "time", lambda: 100.0)
    skip = dict(hook_event_name="Control", control="skip", _spooled_at=99.0)
    addressed = dict(skip, to="old-speaker")

    _, payload = broker.event_line(tmp_path, "old-speaker", addressed).split(" ", 1)
    assert json.loads(payload) == skip
    assert broker.event_line(tmp_path, "new-speaker", addressed) is None
    assert broker.event_line(tmp_path, "old-speaker", dict(addressed, _spooled_at=98.0)) is None
    assert broker.event_line(tmp_path, "old-speaker", skip) is None
    assert broker.event_line(tmp_path, "new-speaker", skip) is not None
    assert broker.event_line(tmp_path, "new-speaker", dict(skip, line="a" * 32)) is None
    scoped = dict(addressed, control="skip-line", line="a" * 32)
    _, payload = broker.event_line(tmp_path, "old-speaker", scoped).split(" ", 1)
    assert json.loads(payload) == scoped
    assert broker.event_line(tmp_path, "new-speaker", scoped) is None
    assert broker.event_line(tmp_path, "old-speaker", dict(scoped, line=None)) is None
    assert broker.event_line(tmp_path, "old-speaker", dict(scoped, _spooled_at=98.0)) is None


def test_live_inbox_stream_sends_only_the_authenticated_recipient(tmp_path):
    inbox = tmp_path / "inbox.jsonl"
    inbox.touch()
    output = queue.Queue()
    with subprocess.Popen(**invocation(tmp_path, "hearwire-relay-v1 tail-inbox"), stdin=subprocess.PIPE) as p:
        def read_lines():
            for line in p.stdout:
                output.put(json.loads(line))
        reader = threading.Thread(target=read_lines, daemon=True)
        reader.start()
        try:
            deadline = time.monotonic() + WAIT_TIMEOUT
            while time.monotonic() < deadline:
                with inbox.open("ab", buffering=0) as spool:
                    stamp = time.time()
                    for recipient in ("peer", "desktop"):
                        spool.write((json.dumps(dict(to=recipient, at=stamp)) + "\n").encode())
                try:
                    assert output.get(timeout=0.15)["to"] == "desktop"
                    break
                except queue.Empty:
                    assert p.poll() is None
            else:
                pytest.fail("broker did not send the addressed record")
        finally:
            p.stdin.close()
            try:
                p.wait(timeout=WAIT_TIMEOUT)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=WAIT_TIMEOUT)
            reader.join(timeout=WAIT_TIMEOUT)
    assert all(record["to"] == "desktop" for record in list(output.queue))


def test_follower_skips_history_partial_and_oversize(tmp_path, monkeypatch):
    monkeypatch.setattr(broker, "LIMIT", 8)
    path = tmp_path / "inbox.jsonl"
    path.write_bytes(b"old\nhistory")
    stream = broker.Follower(path)
    try:
        with path.open("ab") as f:
            f.write(b"end\n123456789")
        assert stream.read() == []
        with path.open("ab") as f:
            f.write(b"0\nok\n")
        assert stream.read() == [b"ok"]
    finally:
        stream.close()


@pytest.mark.parametrize("verb", ["tail-inbox", "tail-events"])
def test_idle_tail_exits_on_eof(tmp_path, verb):
    p = subprocess.run(**invocation(tmp_path, "hearwire-relay-v1 " + verb), input=b"", timeout=WAIT_TIMEOUT)
    assert p.returncode == 0 and not p.stdout

def test_live_tail_closes_after_final_stdin_handle_closes(tmp_path):
    with subprocess.Popen(**invocation(tmp_path, "hearwire-relay-v1 tail-events"), stdin=subprocess.PIPE) as p:
        try:
            wait_until((tmp_path / "seen" / "desktop").exists)
            p.stdin.close()
            assert p.wait(timeout=WAIT_TIMEOUT) == 0
            assert p.stdout.read() == b""
            assert b"hearwire-relay-beat" in p.stderr.read()
        finally:
            if p.poll() is None:
                p.kill()


def test_follower_resumes_after_truncation(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_bytes(b"older spool text without newline")
    stream = broker.Follower(path)
    try:
        path.write_bytes(b"fresh\n")
        assert stream.read() == [b"fresh"]
    finally:
        stream.close()


@pytest.mark.skipif(os.name != "posix", reason="POSIX permits replacing an open spool")
def test_follower_discards_pending_fragment_on_rotation(tmp_path):
    path = tmp_path / "events.jsonl"
    path.touch()
    stream = broker.Follower(path)
    try:
        path.write_bytes(b"fragment")
        assert stream.read() == []
        replacement = tmp_path / "next"
        replacement.write_bytes(b"fresh\n")
        os.replace(replacement, path)
        assert stream.read() == [b"fresh"]
    finally:
        stream.close()
