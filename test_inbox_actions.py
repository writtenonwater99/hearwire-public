import json
import subprocess

import pytest

import hub_store as store
import talkback


def command(**fields):
    return dict({"id": "a" * 32, "to": "mac", "at": 100, "thread": "mcp:launch:ab",
                 "t3": True, "action": "settle"}, **fields)


@pytest.mark.parametrize("fields", [{}, {"action": "snooze"}, {"action": "snooze", "until": 180.5}])
def test_machine_fallback(tmp_path, monkeypatch, fields):
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected CLI invocation"))
    record = command(**fields)
    assert store.read(tmp_path, record, kind="inbox_manage", wait=0)["status"] == "queued"
    queued = json.loads((tmp_path / "inbox.jsonl").read_text())
    assert talkback.handle(queued, "other", now=100) is None
    assert talkback.handle(queued, "mac", now=116)["status"] == "expired"
    assert talkback.handle(queued, "mac", now=100) == {
        "id": record["id"], "kind": "reply", "status": "ok", "data": {"applied": False}}
    assert not (tmp_path / "talkback.jsonl").exists()


@pytest.mark.parametrize("fields", [
    {"action": "approve"}, {"action": []}, {"thread": "--help"}, {"thread": "a&b"},
    {"thread": None}, {"t3": 1}, {"t3": False}, {"until": 120},
    {"action": "snooze", "until": True}, {"action": "snooze", "until": "123"},
    {"action": "snooze", "until": float("nan")}, {"action": "snooze", "until": float("inf")},
])
def test_invalid_management_request(fields):
    reply = talkback.handle(command(kind="inbox_manage", **fields), "mac", now=100)
    assert reply["status"] == "failed"
    assert "data" not in reply
