from contextlib import contextmanager
from email.message import Message
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

import hub
from desktop.windows.backend import RemoteBackend
from speech_input import session_names, session_prompt


def test_thread_names_prioritize_target_then_activity_and_keep_both_caps():
    rows = [dict(origin="desk", thread=f"t:{i:02}", title=f"Alphabet {i:02}" * 8, at=i) for i in range(34)]
    rows += [dict(origin="desk", thread="t:selected", nick="Zebra", title="Zebra planning", at=0),
             dict(origin="desk", thread="t:recent", nick="Zebra", title="Newest", at=40)]
    target = ("desk", "t:selected")
    names = session_names(rows, target)
    assert len(names) == len(set(names)) == 30
    assert names[:4] == ["Zebra", "Zebra planning", "Newest", rows[33]["title"]]
    assert names == session_names(reversed(rows), target)
    prompt = session_prompt("en", names)
    assert len(prompt) == 160 and "Zebra, Zebra planning, Newest" in prompt
    assert session_prompt("en", list("1234567")).endswith("1, 2, 3, 4, 5, 6.")


def test_thread_dictation_prompts_for_addressed_visible_thread(monkeypatch):
    rows = [dict(origin="pc", thread="t:new", title="Recent", at=2),
            dict(origin="pc", thread="t:target", title="Zebra", at=1),
            dict(origin="other", thread="t:target", title="Private", at=3)]
    monkeypatch.delenv("HEARWIRE_CAPTURE_TIMING", raising=False)
    handler = Mock(device="pc", device_form="desktop", control_only=False,
                   path="/v1/thread/dictate?origin=pc&thread=t:target", headers={"Content-Type": "audio/wav"})
    handler.hub.live_sessions.return_value = rows
    handler.transcribe_clip.return_value = None
    monkeypatch.setattr(hub.device_scope, "settings", dict)
    monkeypatch.setattr(hub.rich_cards, "read_bounded", lambda *_: b"wav")
    hub.Handler.thread_dictate(handler)
    handler.hub.live_sessions.assert_called_once_with()
    handler.transcribe_clip.assert_called_once_with(b"wav", "wav", ("Zebra", "Recent"), None, timing=False)


def test_tray_upload_hints_through_the_utterance_route_are_scoped_and_do_not_bind_recipient(tmp_path, monkeypatch):
    rows = [dict(origin="pc", thread="t:new", title="Recent", at=2, t3=True),
            dict(origin="pc", thread="t:target", title="Zebra", at=1, t3=True),
            dict(origin="other", thread="t:private", title="Private", at=3, t3=True)]
    (tmp_path / "render").mkdir()
    service = Mock(root=tmp_path, language="en", auto_send_voice=False,
                   stt_voice_policy=lambda: {"auto_send_voice": False, "cooldown_seconds": 2.0})
    service.live_sessions.return_value = rows
    service.verification.verify_pcm.return_value = "off"
    service.stt.transcribe_for_review.return_value = ("Tell Recent to run tests", "en", False)
    monkeypatch.setattr(hub.device_scope, "settings", dict)
    monkeypatch.setattr(hub.rich_cards, "for_upload", lambda *_: None)
    monkeypatch.setattr(hub, "_decode", lambda path: path.read_bytes())
    backend = RemoteBackend("http://127.0.0.1:3790", "fixture")

    @contextmanager
    def response(path, body, content_type, **_kwargs):
        handler = object.__new__(hub.Handler)
        handler.server = SimpleNamespace(hub=service)
        handler.command, handler.path = "POST", path
        handler.headers = Message()
        handler.headers["Content-Type"] = content_type
        handler.headers["Content-Length"] = str(len(body))
        handler.rfile, handler.wfile = BytesIO(body), BytesIO()
        handler.connection = Mock()
        handler.device, handler.device_form, handler.control_only = "pc", "desktop", True
        handler.authenticate = lambda: True
        handler.send_response = Mock()
        handler.send_header = handler.end_headers = Mock()
        handler.skip_or_suggest = lambda text, sessions, target, allow_skip, **_kw: hub.talkback.suggest(
            text, sessions, now=3, reply_target=target)
        handler.dispatch_request()
        yield SimpleNamespace(status=handler.send_response.call_args.args[0],
                              read=BytesIO(handler.wfile.getvalue()).read)

    backend._response = response
    result = backend.utterance(b"wav", hint_target=("pc", "t:target"))
    assert result["candidates"][0]["thread"] == "t:new"
    service.stt.transcribe_for_review.assert_called_with(b"wav", ["Zebra", "Recent"], None)
    backend.utterance(b"wav", hint_target=("other", "t:private"))
    service.stt.transcribe_for_review.assert_called_with(b"wav", ["Recent", "Zebra"], None)
