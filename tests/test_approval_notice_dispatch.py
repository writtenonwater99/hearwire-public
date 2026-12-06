import json
import os
import time
from types import SimpleNamespace

import pytest

from hook import approval_hook
import hook_storage


def test_permission_notice_detaches_without_a_native_decision(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("HEARWIRE_FROM_RELAY", raising=False)
    monkeypatch.delenv("HEARWIRE_DEFERRED", raising=False)
    launched = []

    def detach(argv, *, stdin=None):
        if os.name == "nt":
            assert stdin is None and argv[-2] == "--notice"
            path = tmp_path / ".hearwire" / "approval-notices" / argv[-1]
            assert path.is_file()
            raw = approval_hook._read_notice_file(argv[-1])
            assert not path.exists()
        else:
            assert argv[-1] == "--notice"
            assert not list((tmp_path / ".hearwire").iterdir())
            raw = stdin.read()
        launched.append(json.loads(raw))

    speak = SimpleNamespace(
        routing=SimpleNamespace(settings={"phone_approvals": True}), DEFER_ENV="HEARWIRE_DEFERRED",
        FORWARD_ME="test", _thread_key=lambda event: ("session", False), detach=detach)
    event = dict(hook_event_name="Notification", notification_type="permission_prompt", session_id="session")
    assert approval_hook.handle(speak, event, "claude") is False
    payload, = launched
    assert payload["request"]["actionable"] is False
    assert capsys.readouterr().out == ""
    assert not any(path.is_file() for path in (tmp_path / ".hearwire").rglob("*"))


@pytest.mark.skipif(os.name != "nt", reason="POSIX notices are unnamed")
@pytest.mark.parametrize("entry", ["claude", "codex", "metadata"])
def test_hook_cleanup_removes_only_stale_approval_notices(monkeypatch, tmp_path, entry):
    import hearwire
    from hook import codex
    from windows_acl import create_private_file

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    speak = codex.speak if entry == "codex" else hearwire.speak
    monkeypatch.delenv(speak.GUARD_ENV, raising=False)
    monkeypatch.setattr(speak, "STATE", str(tmp_path / ".hearwire" / "tts-state"))
    monkeypatch.setattr(speak, "MUTE_DIR", str(tmp_path / "mute"))
    monkeypatch.setattr(speak, "NAMES_DIR", str(tmp_path / "names"))
    monkeypatch.setattr(speak.quiet, "LISTEN_DIR", str(tmp_path / "listen"))
    monkeypatch.setattr(speak, "read_event", lambda: None)
    directory = approval_hook._notice_directory()
    stale, fresh, unrelated = (directory / name for name in ("a" * 32, "b" * 32, "other"))
    now = time.time()
    for path in (stale, fresh, unrelated):
        with create_private_file(path, owner_only=True) as stream:
            stream.write(b"private")
    for path in (stale, unrelated):
        expired = now - hook_storage.NOTICE_MAX_AGE - 1
        os.utime(path, (expired, expired))
    (directory / ("c" * 32)).mkdir()
    if entry == "metadata":
        marker = directory / ".sweep"
        marker.touch()
        speak._prune_marks()
        assert stale.exists()
        os.utime(marker, (expired, expired))
        speak._prune_marks()
        assert marker.stat().st_mtime > expired
    else:
        (codex if entry == "codex" else speak).main()
    assert not stale.exists()
    assert fresh.read_bytes() == unrelated.read_bytes() == b"private"
    assert (directory / ("c" * 32)).is_dir()
