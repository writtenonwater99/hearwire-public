from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import hub
from stt import SpeechToText
from test_windows_talk import FakeDesk, hybrid_app


@pytest.mark.parametrize("uncertain", [True, False])
def test_hub_draft_exposes_uncertainty_without_changing_voice_policy(tmp_path, monkeypatch, uncertain):
    (tmp_path / "render").mkdir()
    pcm = object()
    decoder = SpeechToText()
    model = Mock()
    model.transcribe.return_value = ([SimpleNamespace(
        text="Check tests", avg_logprob=-1.5 if uncertain else -.2, no_speech_prob=.1)], None)
    decoder._models["en"] = model
    handler = Mock(path="/v1/utterance?language=en", headers={"Content-Type": "audio/wav"}, device="pc")
    handler.hub.root = tmp_path
    handler.hub.stt = decoder
    handler.hub.verification.verify_pcm.return_value = "pass"
    handler.hub.auto_send_voice = True
    handler.hub.voice_cooldown_seconds = 0
    handler.hub.stt_voice_policy.side_effect = lambda: hub.Hub.stt_voice_policy(handler.hub)
    handler.skip_or_suggest.return_value = dict(verdict="send", risky=False, message="Check tests")
    handler.transcribe_clip.side_effect = lambda *a, **kw: hub.Handler.transcribe_clip(handler, *a, **kw)
    monkeypatch.setattr(hub, "_decode", lambda _: pcm)
    monkeypatch.setattr(hub.device_scope, "sessions", lambda _: [])
    monkeypatch.setattr(hub.rich_cards, "for_upload", lambda *_: None)
    monkeypatch.setattr(hub.rich_cards, "read_bounded", lambda *_: b"wav")
    monkeypatch.setattr("router_language.read_heard_as", dict)
    hub.Handler.utterance(handler)
    result = handler.reply.call_args.args[0]
    assert result["uncertain"] is uncertain
    assert result["verification"] == "pass" and result["auto_send_voice"] and not result["risky"]
    model.transcribe.assert_called_once()
    assert model.transcribe.call_args.kwargs["language"] == "en"


def test_tray_review_shows_uncertainty(monkeypatch):
    desk = FakeDesk()
    app = hybrid_app(desk, monkeypatch)
    app.root.hotkeys = {}
    app.dialog = Mock()
    review = app.dialog.return_value
    review.actions.return_value = {"Cancel": Mock(), "Send": Mock()}
    app.dismiss = Mock()
    app.echo(dict(desk.result, uncertain=True))
    assert "may have been misheard" in review.boxed.call_args.args[0]


def test_uncertain_tray_draft_requires_explicit_send_with_auto_send_enabled():
    desk = FakeDesk()
    desk.talk._suggest(dict(desk.result, uncertain=True), None, 30, 0)
    result, automatic = desk.current_echo
    assert result["uncertain"] and result["auto_send_voice"] and not automatic
    desk.tick(3)
    desk.talk.send(confirmed=False)
    assert not any(row[0] == "tell" for row in desk.log)
    desk.talk.send()
    assert desk.confirmed is True
