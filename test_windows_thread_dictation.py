"""Windows thread dictation: a frozen voice take driven through the existing Talk flow.

Milestone 2 gives a person in an authorized thread an explicit way to dictate to
that thread. The capture, review and send reuse the ordinary tap-to-talk
machinery in ``desktop.windows.talk``, but the transcript is uploaded to the
hub's verbatim ``/v1/thread/dictate`` path (never a routing suggestion) and the
draft is bound to exactly the frozen ``(backend, origin, thread)``, so opening a
same-titled sibling, replacing the pairing, or a lost response can never
redirect, auto-send or erase the typed draft.

These checks drive the *same* ``Talk`` methods the tray page and app call, with a
fake backend, mic, scheduler and transport — no ``tkinter``, ``thread_pages``,
real audio device or restricted native module is loaded, so the Smart App Control
restriction on this host is respected.
"""
import json
from concurrent.futures import Future
from unittest.mock import Mock

import pytest

from desktop.windows.backend import BackendError, RemoteBackend
from desktop.windows.capture import FRAME_BYTES
from desktop.windows.talk import Talk


class Inline:
    """A synchronous executor: the production UI thread drives Talk.tick manually."""

    def submit(self, fn, *args, **kwargs):
        result = Future()
        try:
            result.set_result(fn(*args, **kwargs))
        except Exception as exc:
            result.set_exception(exc)
        return result

    def shutdown(self, wait=False):
        pass


def _card(origin, thread, *, name="Work", agent="Codex", machine="Desk", route="t3"):
    return dict(origin=origin, thread=thread, name=name, agent=agent, machine=machine,
                route=route, online=True, via="voice")


class DictateDesk:
    """A fake backend + capture surface for one dictation take.

    ``dictate`` records every upload with its frozen ``(origin, thread)`` and
    returns a scripted transcript; ``tell`` records the delivered target and text.
    """

    def __init__(self, *, check_recipient=None, push_enabled=True):
        self.time = 0
        self.log = []
        self.alive, self.busy = True, False
        self.current_echo = None
        self.confirmed = None
        self.dictate_result = dict(origin="pc", thread="thread",
                                   transcript="Check the totals", language="en",
                                   verification="pass", uncertain=False)
        self.dictate_calls = []
        self.tell_calls = []
        self._check_recipient = check_recipient
        self._push_enabled = push_enabled
        self.talk = Talk(self, device="pc", speaker_status=lambda: (self.alive, self.busy),
                         notice=lambda text: self.log.append(("notice", text)),
                         echo=self.echo, recording=lambda active: self.log.append(("icon", active)),
                         consent=False, clock=lambda: self.time, wall=lambda: 1000 + self.time,
                         mic=self.mic, beep=lambda on: self.log.append(("cue", on)),
                         executor=Inline(), check_recipient=self.check_recipient)

    # --- backend surface ---------------------------------------------------
    @property
    def push_enabled(self):
        return self._push_enabled

    def listening(self, on):
        self.log.append(("hold", on))

    def dictate(self, wav, origin, thread, **options):
        self.dictate_calls.append((wav, origin, thread))
        return dict(self.dictate_result)

    def tell(self, target, message, language=None, *, confirmed=False, **options):
        self.confirmed = confirmed
        self.tell_calls.append((target, message))
        return {"status": "delivered", "id": "delivery-1",
                "target": f"{target['origin']}/{target['thread']}"}

    def check_recipient(self, backend, target):
        if self._check_recipient is not None:
            return self._check_recipient(backend, target)
        return True

    def echo(self, result, automatic=False):
        self.current_echo = result, automatic

    # --- capture surface ---------------------------------------------------
    def mic(self):
        self.log.append(("open",))
        return self

    def drain(self):
        return [bytes(FRAME_BYTES)]

    def close(self):
        self.log.append(("close",))

    def tick(self, when, held=False):
        self.time = when
        self.talk.tick(held)


# --------------------------------------------------------------------------- #
# Backend: the verbatim /v1/thread/dictate path                                #
# --------------------------------------------------------------------------- #

class _FakeResponse:
    def __init__(self, status, payload):
        self.status = status
        self.payload = payload

    def read(self, _n):
        return self.payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def _dictate_client(status=200, payload=None):
    client = RemoteBackend("https://hub.test", "fixture")
    seen = {}
    payload = (json.dumps(payload).encode() if payload is not None
               else b'{"origin":"laptop","thread":"t-1","transcript":"hi",'
                    b'"language":"en","verification":"pass","uncertain":false}')

    def response(path, body, content_type, **options):
        seen.update(path=path, body=body, content_type=content_type, options=options)
        return _FakeResponse(status, payload)

    client._response = response
    return client, seen


def test_backend_dictate_posts_wav_to_the_scoped_verbatim_path():
    client, seen = _dictate_client()
    result = client.dictate(b"RIFFxxxx", "laptop", "t-1")
    assert seen["path"] == "/v1/thread/dictate?origin=laptop&thread=t-1"
    assert seen["content_type"] == "audio/wav"
    assert seen["body"] == b"RIFFxxxx"
    assert result["transcript"] == "hi"


def test_backend_dictate_rejects_invalid_identity():
    client, _ = _dictate_client()
    for origin, thread in [("", "t-1"), ("laptop", ""), ("../bad", "t-1"), ("laptop", "bad thread")]:
        with pytest.raises(BackendError):
            client.dictate(b"RIFFxxxx", origin, thread)


def test_backend_dictate_refuses_a_mismatched_identity():
    client, _ = _dictate_client(payload={"origin": "mac", "thread": "t-9", "transcript": "hi"})
    with pytest.raises(BackendError, match="different thread"):
        client.dictate(b"RIFFxxxx", "laptop", "t-1")


def test_backend_dictate_folds_an_unavailable_thread_into_a_refusal():
    client, _ = _dictate_client(status=404, payload={"error": "gone", "code": "reply_target_unavailable"})
    assert client.dictate(b"RIFFxxxx", "laptop", "t-1") == {
        "status": "refused", "code": "reply_target_unavailable"}


# --------------------------------------------------------------------------- #
# Talk: capture -> verbatim dictate -> explicit review -> frozen send           #
# --------------------------------------------------------------------------- #

def test_dictation_captures_uploads_and_reviews_a_single_frozen_recipient():
    desk = DictateDesk()
    card = _card("pc", "thread")
    assert desk.talk.dictate("pc", "thread", card) is True
    assert desk.talk.capture.target == ("pc", "thread")
    assert desk.talk.capture.dictation is card
    desk.tick(1)
    assert ("open",) in desk.log
    desk.talk.tap()                      # stop -> upload -> suggest -> review
    result, automatic = desk.current_echo
    assert automatic is False            # dictation always waits for explicit review
    assert result["verdict"] == "send" and result["message"] == "Check the totals"
    assert result["candidates"] == [card]
    assert desk.dictate_calls[0][0][:4] == b"RIFF"
    assert desk.dictate_calls[0][1:] == ("pc", "thread")
    assert not desk.tell_calls           # nothing is sent before the explicit Send
    desk.talk.send()
    assert desk.confirmed is True
    assert [(target["origin"], target["thread"], target["via"]) for target, _ in desk.tell_calls] == [
        ("pc", "thread", "voice")]
    assert [text for _, text in desk.tell_calls] == ["Check the totals"]


def test_dictation_is_frozen_to_the_requested_thread_not_a_same_titled_sibling():
    desk = DictateDesk()
    card_a = _card("pc", "t-1", name="Refactor the auth flow")
    card_b = _card("pc", "t-2", name="Refactor the auth flow")
    desk.talk.dictate("pc", "t-1", card_a)
    desk.tick(1)
    desk.talk.tap()
    result, _ = desk.current_echo
    assert result["candidates"] == [card_a]      # not the same-titled sibling
    assert desk.dictate_calls[0][2] == "t-1"
    desk.talk.send()
    assert [(target["thread"], text) for target, text in desk.tell_calls] == [("t-1", "Check the totals")]


def test_older_hub_without_voice_policy_requires_manual_review():
    desk = DictateDesk()
    desk.talk.dictate("pc", "thread", _card("pc", "thread"))
    desk.tick(1)
    desk.talk.tap()
    result, automatic = desk.current_echo
    assert automatic is False
    assert result["auto_send_voice"] is False
    desk.tick(3)
    desk.tick(4)                          # past any countdown window
    assert not desk.tell_calls             # explicit review is mandatory


def test_dictation_refusal_shows_a_notice_and_never_sends():
    desk = DictateDesk()
    desk.dictate_result = {"status": "refused", "code": "thread_unavailable"}
    desk.talk.dictate("pc", "thread", _card("pc", "thread"))
    desk.tick(1)
    desk.talk.tap()
    assert desk.current_echo is None
    assert desk.talk.draft is None
    assert not desk.tell_calls
    assert ("notice", "This thread cannot receive dictation right now.") in desk.log


def test_empty_dictation_reports_no_speech_and_never_drafts():
    desk = DictateDesk()
    desk.dictate_result = dict(origin="pc", thread="thread", transcript="   ",
                               language="en", verification="pass", uncertain=False)
    desk.talk.dictate("pc", "thread", _card("pc", "thread"))
    desk.tick(1)
    desk.talk.tap()
    assert desk.current_echo is None
    assert desk.talk.draft is None
    assert ("notice", "No speech to send.") in desk.log


def test_recipient_change_stops_capture_without_upload_or_send():
    desk = DictateDesk(check_recipient=lambda backend, target: False)
    desk.talk.dictate("pc", "thread", _card("pc", "thread"))
    assert desk.talk.capture is None and desk.talk.draft is None
    assert ("open",) in desk.log
    assert ("notice", "This thread cannot receive dictation from this PC.") in desk.log
    assert not desk.dictate_calls and not desk.tell_calls


def test_thread_composer_recovers_and_reviews_delayed_dictation_for_original_thread(monkeypatch):
    import runpy
    import sys
    from hashlib import sha256
    from types import SimpleNamespace
    from desktop.windows import threads

    # Construct the real composer and invoke its bound button and write trace.
    # Only widget creation and scheduling are substituted.
    widgets = Mock()
    widgets.Button.side_effect = lambda parent, **options: Mock(invoke=options['command'])
    variable = Mock(side_effect=lambda **options: Mock(get=Mock(return_value=options['value'])))
    with monkeypatch.context() as patched:
        patched.setitem(sys.modules, 'tkinter', SimpleNamespace(ttk=widgets, StringVar=variable))
        ComposerRow = runpy.run_module('desktop.windows.thread_pages')['ComposerRow']

        app, _, _ = _hybrid_app(monkeypatch)
        del app.full_recipient, app.thread_identity
        desk = DictateDesk()
        app.talk, app.backend = desk.talk, desk
        app.state = desk.talk.state = {'delivery_receipts': True}
        app.thread_drafts, app.thread_sends = threads.ThreadDrafts(), threads.PendingSends()
        app.stop_preview = app.stop_recipient_watch = app.dismiss = Mock()
        app.root.hotkeys = {}
        app.tray.passive = False
        app.submit = lambda pool, work, done, fail: done(work())
        desk.thread_access = Mock(return_value={'text': {'state': 'ready'}})
        app.restore_hidden = Mock()
        review = Mock()
        review.actions.return_value = {'Cancel': Mock(), 'Send': Mock()}
        app.dialog = Mock(return_value=review)
        desk.talk.echo = app.echo
        work = Mock()
        desk.talk.io = work
        a = _card('pc', 'alpha-shared-suffix')
        b = _card('pc', 'bravo-shared-suffix')

        def open_composer(card):
            app.enter_page('thread')
            dialog = Mock(px=lambda size: size)
            app.windows['thread'] = dialog.window
            return ComposerRow(dialog, app, card['origin'], card['thread'], session=card)

        def type_text(row, text):
            row.draft_value.get.return_value = text
            row.draft_value.trace_add.call_args.args[1]()

        def record(row):
            future = Future()
            work.submit.return_value = future
            row.dictate_button.invoke()
            row.dictate_button.invoke()
            assert desk.talk.pending_dictation
            return future

        def finish_upload(future):
            fn, *args = work.submit.call_args.args
            future.set_result(fn(*args))
            desk.tick(desk.time)

        row_a = open_composer(a)
        type_text(row_a, 'first draft')
        failed = record(row_a)
        desk.dictate_result = {}
        row_b = open_composer(b)
        type_text(row_b, 'notes for B')
        finish_upload(failed)
        assert 'Nothing was sent' in desk.log[-1][1]
        assert desk.talk.pending is desk.talk.draft is None
        assert not desk.tell_calls

        row_a = open_composer(a)
        assert row_a.presenter.text == 'first draft'
        late = record(row_a)
        type_text(row_a, 'newer typing for A')
        revision = row_a.presenter.revision
        app.enter_page('threads')
        row_b = open_composer(b)
        assert row_b.presenter.text == 'notes for B'
        desk.dictate_result = dict(origin='pc', thread=a['thread'], transcript='Check the totals')
        desk.time = 54
        finish_upload(late)
        desk.tick(56)  # The original upload deadline has passed; review is still open.
        assert desk.talk.draft and not desk.tell_calls
        visible = [call.args[0] for call in review.text.call_args_list]
        assert app.full_recipient(a) in visible and app.full_recipient(b) not in visible
        review.reading_surface.assert_called_once_with('Check the totals')
        assert [call[1:] for call in desk.dictate_calls] == [('pc', a['thread'])] * 2

        desk.tell = Mock(side_effect=TimeoutError)
        desk.delivery_receipt = Mock(side_effect=lambda key: {
            'keySha256': sha256(key.encode('ascii')).hexdigest(), 'route': 'tell',
            'origin': 'pc', 'thread': a['thread'], 'outcome': 'delivered'})
        desk.talk.io = Inline()
        buttons = dict(review.actions.call_args.args)
        buttons['Send']()
        desk.tick(57)
        target, message, _ = desk.tell.call_args.args
        assert (target['origin'], target['thread'], message) == ('pc', a['thread'], 'Check the totals')
        assert desk.tell.call_count == 1 and desk.tell.call_args.kwargs['confirmed']
        desk.delivery_receipt.assert_called_once_with(desk.tell.call_args.kwargs['receipt_key'])
        assert ('notice', 'Message delivered.') in desk.log
        assert (row_a.presenter.text, row_a.presenter.revision) == ('newer typing for A', revision)
        assert row_b.presenter.text == 'notes for B'


def test_unavailable_backend_never_starts_capture():
    desk = DictateDesk(push_enabled=False)
    assert desk.talk.dictate("pc", "thread", _card("pc", "thread")) is False
    assert desk.talk.capture is None
    assert ("notice", "Pair with a hub to use dictation.") in desk.log
    assert not any(row[0] == "open" for row in desk.log)


def test_a_busy_take_blocks_a_second_dictation():
    desk = DictateDesk()
    assert desk.talk.dictate("pc", "thread", _card("pc", "thread")) is True
    assert desk.talk.dictate("pc", "thread", _card("pc", "thread")) is False
    assert len(desk.dictate_calls) == 0


# --------------------------------------------------------------------------- #
# Navigation and pairing: zero sends, late callbacks dropped                    #
# --------------------------------------------------------------------------- #

def test_cancel_during_dictation_sends_nothing():
    desk = DictateDesk()
    desk.talk.dictate("pc", "thread", _card("pc", "thread"))
    desk.tick(1)
    desk.talk.cancel()                    # navigate away / close the thread
    assert desk.talk.capture is None
    assert desk.talk.draft is None
    assert not desk.tell_calls


def test_cancel_after_review_drops_the_draft_without_sending():
    desk = DictateDesk()
    desk.talk.dictate("pc", "thread", _card("pc", "thread"))
    desk.tick(1)
    desk.talk.tap()
    assert desk.talk.draft is not None
    desk.talk.cancel()                    # the review is abandoned, not sent
    assert desk.talk.draft is None
    assert not desk.tell_calls


def test_upload_result_from_a_replaced_backend_is_dropped():
    desk = DictateDesk()
    future = Future()
    future.set_result({"verdict": "send", "message": "stale", "candidates": []})
    replacement = object()
    assert desk.talk.upload_result(future, replacement) is None


def test_dictation_result_is_bound_to_the_paired_backend():
    desk = DictateDesk()
    desk.talk.dictate("pc", "thread", _card("pc", "thread"))
    desk.tick(1)
    desk.talk.tap()
    # The single candidate is the frozen card, and its delivery identity is the
    # frozen origin/thread regardless of any other session state.
    result, _ = desk.current_echo
    assert result["candidates"][0]["origin"] == "pc"
    assert result["candidates"][0]["thread"] == "thread"
    assert result["dictated"] is True


# --------------------------------------------------------------------------- #
# App glue: the frozen card and the access gate                                 #
# --------------------------------------------------------------------------- #

def _hybrid_app(monkeypatch):
    from desktop.windows import app as module

    app = module.App.__new__(module.App)
    app.backend = Mock(push_enabled=True)
    app.reachable = True
    app.suspended = False
    app.thread_recents = []
    app.windows = {}
    app.tray = Mock()
    app.root = Mock()
    app.schedule_tick = Mock()
    app.notice = Mock()
    app.talk_available = Mock(return_value=True)
    app.wake = None
    app.full_recipient = Mock(return_value="To Codex · Work")
    app.thread_identity = Mock(return_value="Codex · Work")
    app.show_push = Mock()
    app.submit = Mock()
    app.readers = object()
    talk = Mock()
    talk.capture = None
    talk.pending = talk.draft = talk.delivering = None
    talk.dictate = Mock(return_value=True)
    app.talk = talk
    return app, module, talk


def test_dictation_card_freezes_identity_over_display_fields(monkeypatch):
    app, _module, _talk = _hybrid_app(monkeypatch)
    app.thread_recents = [dict(origin="pc", thread="t-1", name="Refactor", agent="Codex",
                               machine="Desk", route="t3", online=True)]
    card = app.dictation_card("pc", "t-1")
    assert card["origin"] == "pc" and card["thread"] == "t-1"
    assert card["via"] == "voice" and card["route"] == "t3" and card["online"] is True
    assert card["name"] == "Refactor" and card["agent"] == "Codex"
    # Each take is a fresh card: mutating one never leaks into another.
    first = app.dictation_card("pc", "t-1")
    first["thread"] = "t-2"
    assert app.dictation_card("pc", "t-1")["thread"] == "t-1"


@pytest.mark.parametrize("ready", [False, True])
def test_dictate_opens_with_a_frozen_card_and_defers_the_access_check(monkeypatch, ready):
    app, module, talk = _hybrid_app(monkeypatch)
    allowed = Mock(return_value=ready)
    monkeypatch.setattr(module.threads, "thread_can_receive", allowed)
    app.dictate_to_thread("pc", "thread", alive=lambda: True)
    talk.dictate.assert_called_once()
    origin, thread, card = talk.dictate.call_args.args
    assert (origin, thread) == ("pc", "thread")
    assert card["origin"] == "pc" and card["thread"] == "thread" and card["via"] == "voice"
    allowed.assert_not_called()
    check = talk.dictate.call_args.kwargs["recipient_check"]
    assert check(app.backend, card) is ready
    allowed.assert_called_once_with(app.backend, "pc", "thread")
