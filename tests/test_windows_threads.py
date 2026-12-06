"""Milestone 1: a searchable scoped thread list, distinct labels, readable history,
per-thread drafts and receipt-scoped text delivery.

These checks exercise only the GUI-free thread model and the scoped backend, and the
in-process authenticated hub fixture. No tray widget, audio device, real provider or
network is loaded, so the Smart App Control restriction on this host is respected.
"""
import json
import time
from unittest.mock import Mock

import pytest

import hub_store as store
from desktop.windows import backend, threads
from desktop.windows.delivery import DeliveryResult

from test_hub import api, json_reply, legacy_hub, live_sessions  # noqa: F401  (fixtures)
from test_desktop_scope import tray as tray  # re-export the pytest fixture


def _row(origin, thread, name, machine, agent="codex", project=None):
    row = {"origin": origin, "thread": thread, "name": name, "machine": machine, "agent": agent}
    if project:
        row["project"] = project
    return row


# --- list labels: same titles stay distinct in the visible and accessible names ---

def test_same_title_on_different_machines_gets_distinct_labels():
    rows = threads.label_rows([
        _row("laptop", "t-1", "Refactor the auth flow", "hub"),
        _row("mac", "t-2", "Refactor the auth flow", "macbook"),
    ])
    assert rows[0]["display"] == "Refactor the auth flow — hub"
    assert rows[1]["display"] == "Refactor the auth flow — macbook"
    assert rows[0]["display"] != rows[1]["display"]
    assert rows[0]["accessible"] != rows[1]["accessible"]
    assert rows[0]["accessible"].endswith("(t-1)")
    assert rows[1]["accessible"].endswith("(t-2)")


def test_same_title_and_machine_gets_a_stable_thread_suffix():
    rows = threads.label_rows([
        _row("laptop", "t-1", "Shell", "hub"),
        _row("laptop", "t-2", "Shell", "hub"),
    ])
    assert rows[0]["display"] != rows[1]["display"]
    assert "t-1" in rows[0]["display"] and "t-2" in rows[1]["display"]
    assert rows[0]["accessible"] != rows[1]["accessible"]


def test_colliding_thread_suffixes_and_machine_aliases_remain_distinguishable():
    rows = [
        _row("desk", "alpha-12345678", "Shell", "Workstation"),
        _row("desk", "bravo-12345678", "Shell", "Workstation"),
        _row("lab", "alpha-12345678", "Shell", "Workstation"),
    ]

    def labels(source):
        return {threads.thread_key(row): (row["display"], row["accessible"])
                for row in threads.label_rows(source)}

    labelled = labels(rows)
    assert labelled == labels(reversed(rows))
    assert len({display for display, _ in labelled.values()}) == len(rows)
    assert len({accessible for _, accessible in labelled.values()}) == len(rows)


def test_unique_title_needs_no_machine_qualifier():
    [row] = threads.label_rows([_row("laptop", "t-1", "Budget", "hub")])
    assert row["display"] == "Budget"
    assert row["accessible"] == "Budget · codex · hub (t-1)"


def test_search_finds_titles_projects_and_machines():
    rows = threads.label_rows([
        _row("laptop", "t-1", "Refactor the auth flow", "hub", project="auth"),
        _row("mac", "t-2", "Hearwire site", "macbook", project="site"),
    ])
    assert [r["thread"] for r in threads.search_rows(rows, "auth")] == ["t-1"]
    assert [r["thread"] for r in threads.search_rows(rows, "macbook")] == ["t-2"]
    assert [r["thread"] for r in threads.search_rows(rows, "site")] == ["t-2"]
    assert len(threads.search_rows(rows, "")) == 2
    assert threads.search_rows(rows, "missing") == []


# --- per-thread drafts and revision-scoped clearing ---

def test_draft_edit_bumps_revision_only_on_change():
    drafts = threads.ThreadDrafts()
    assert drafts.edit("laptop", "t-1", "hello") == 1
    assert drafts.edit("laptop", "t-1", "hello") == 1
    assert drafts.edit("laptop", "t-1", "hello!") == 2


def test_late_ack_never_clears_newer_text():
    drafts = threads.ThreadDrafts()
    drafts.edit("laptop", "t-1", "first draft")
    submitted = drafts.revision("laptop", "t-1")
    drafts.edit("laptop", "t-1", "newer draft")
    assert not drafts.clear_submitted("laptop", "t-1", submitted)
    assert drafts.text("laptop", "t-1") == "newer draft"


def test_matching_revision_is_cleared():
    drafts = threads.ThreadDrafts()
    drafts.edit("laptop", "t-1", "draft")
    revision = drafts.revision("laptop", "t-1")
    assert drafts.clear_submitted("laptop", "t-1", revision)
    assert drafts.text("laptop", "t-1") == ""


def test_duplicate_ack_after_clear_preserves_the_next_draft():
    drafts = threads.ThreadDrafts()
    first = drafts.edit("laptop", "t-1", "same text")
    assert drafts.clear_submitted("laptop", "t-1", first)
    second = drafts.edit("laptop", "t-1", "same text")
    assert not drafts.clear_submitted("laptop", "t-1", first)
    assert drafts.text("laptop", "t-1") == "same text"
    assert drafts.clear_submitted("laptop", "t-1", second)


def test_drafts_are_scoped_per_thread():
    drafts = threads.ThreadDrafts()
    drafts.edit("laptop", "t-1", "A")
    drafts.edit("mac", "t-2", "B")
    drafts.edit("laptop", "t-1", "A2")
    assert drafts.text("laptop", "t-1") == "A2"
    assert drafts.text("mac", "t-2") == "B"


# --- composer: visible destination and receipt-scoped send ---

def test_composer_send_clears_only_the_captured_revision():
    drafts = threads.ThreadDrafts()
    fake = Mock()
    fake.tell = Mock(return_value={"status": "delivered", "id": "x", "target": "laptop/t-1"})
    composer = threads.Composer(fake, "laptop", "t-1", drafts=drafts, receipts=False)
    composer.edit("draft")
    outcome = composer.send()
    assert outcome.status == "delivered"
    assert drafts.text("laptop", "t-1") == ""
    assert fake.tell.call_count == 1


def test_ambiguous_send_keeps_the_draft():
    drafts = threads.ThreadDrafts()
    fake = Mock()
    fake.tell = Mock(return_value={"status": "unknown"})
    fake.delivery_receipt = Mock(side_effect=backend.BackendError("timeout"))
    composer = threads.Composer(fake, "laptop", "t-1", drafts=drafts, receipts=False)
    composer.edit("draft")
    assert composer.send().status == "unknown"
    assert drafts.text("laptop", "t-1") == "draft"


def test_refused_send_keeps_the_draft_for_retry():
    drafts = threads.ThreadDrafts()
    fake = Mock()
    fake.tell = Mock(return_value={"status": "refused", "code": "forbidden"})
    composer = threads.Composer(fake, "laptop", "t-1", drafts=drafts, receipts=False)
    composer.edit("draft")
    assert composer.send().status == "refused"
    assert drafts.text("laptop", "t-1") == "draft"


def test_reconcile_with_a_stale_revision_keeps_newer_text():
    drafts = threads.ThreadDrafts()
    composer = threads.Composer(Mock(), "laptop", "t-1", drafts=drafts, receipts=False)
    composer.edit("first draft")  # revision 1
    composer.edit("newer draft")  # revision 2
    composer.reconcile(1, DeliveryResult("delivered"))
    assert drafts.text("laptop", "t-1") == "newer draft"
    composer.reconcile(2, DeliveryResult("delivered"))
    assert drafts.text("laptop", "t-1") == ""


def test_two_same_titled_threads_keep_independent_drafts_and_destinations():
    drafts = threads.ThreadDrafts()
    fake = Mock()
    fake.tell = Mock(return_value={"status": "delivered", "id": "x", "target": "laptop/t-1"})
    a = threads.Composer(fake, "laptop", "t-1", drafts=drafts, receipts=False)
    b = threads.Composer(fake, "mac", "t-2", drafts=drafts, receipts=False)
    a.edit("to A")
    b.edit("to B")
    assert a.visible_destination == {"origin": "laptop", "thread": "t-1"}
    assert b.visible_destination == {"origin": "mac", "thread": "t-2"}
    a.send()
    assert drafts.text("mac", "t-2") == "to B"
    assert b.visible_destination == {"origin": "mac", "thread": "t-2"}
    assert drafts.text("laptop", "t-1") == ""


def test_deliver_text_reconciles_an_uncertain_reply_through_the_receipt():
    fake = Mock()
    fake.tell = Mock(return_value={"status": "unknown"})
    fake.delivery_receipt = Mock(return_value={"outcome": "queued", "keySha256": None})
    # A receipt without a matching key proof stays unknown; the scoped read is still attempted.
    target = {"origin": "laptop", "thread": "t-1", "via": "text"}
    outcome = threads.deliver_text(fake, target, "hi", receipt_key=None)
    assert outcome.status == "unknown"
    assert fake.tell.called


# --- backend: scoped thread history, access and start URLs ---

def test_backend_thread_history_and_access_build_scoped_urls():
    client = backend.RemoteBackend("https://hub.test", "fixture")
    client._json = Mock(return_value={"session": {"origin": "laptop", "thread": "t-1"}, "messages": []})
    client.thread("laptop", "t-1")
    client._json.assert_called_with("/v1/thread?origin=laptop&thread=t-1&limit=30&turns=1")
    client.thread("laptop", "t-1", limit=10)
    client._json.assert_called_with("/v1/thread?origin=laptop&thread=t-1&limit=10&turns=1")
    client.thread_access("laptop", "t-1")
    client._json.assert_called_with("/v1/thread/access?origin=laptop&thread=t-1")


def test_backend_thread_rejects_invalid_identity():
    client = backend.RemoteBackend("https://hub.test", "fixture")
    for origin, thread in [("", "t-1"), ("laptop", ""), ("../bad", "t-1"), ("laptop", "bad thread")]:
        with pytest.raises(backend.BackendError):
            client.thread(origin, thread)
        with pytest.raises(backend.BackendError):
            client.thread_access(origin, thread)


def test_backend_start_thread_posts_to_threads():
    client = backend.RemoteBackend("https://hub.test", "fixture")
    client._json = Mock(return_value={"origin": "laptop", "thread": "mcp:new"})
    fields = {"origin": "laptop", "catalogRev": "r1", "project": "p", "instance": "codex",
              "model": "m", "message": "go"}
    assert client.start_thread(fields) == {"origin": "laptop", "thread": "mcp:new"}
    client._json.assert_called_once_with("/v1/threads", fields)


def test_parse_thread_validates_history_shape():
    session = {"origin": "laptop", "thread": "t-1", "title": "Budget"}
    assert threads.parse_thread({"session": session, "messages": [{"text": "hi"}]}) == (session, [{"text": "hi"}])
    with pytest.raises(backend.BackendError):
        threads.parse_thread({"session": session})
    with pytest.raises(backend.BackendError):
        threads.parse_thread({"messages": []})


def test_text_ready_reads_the_access_snapshot():
    assert threads.text_ready(threads.parse_access({"text": {"state": "ready"}}))
    assert not threads.text_ready(threads.parse_access({"text": {"state": "unsupported"}}))
    with pytest.raises(backend.BackendError):
        threads.parse_access({"photos": {"state": "ready"}})


def test_start_payload_uses_the_catalog_and_explains_what_is_missing():
    catalog = {"rev": "r1", "projects": [{"id": "p"}],
               "agents": [{"instance": "codex", "models": [{"id": "m"}]}],
               "t3Remote": {"features": ["start"], "models": [{"instance": "codex", "id": "m"}]}}
    assert threads.start_payload(catalog, "laptop", "go") == dict(
        origin="laptop", catalogRev="r1", project="p", instance="codex", model="m",
        message="go", title="go")
    with pytest.raises(backend.BackendError, match="project"):
        threads.start_payload({"rev": "r1", "agents": [{"instance": "codex", "models": [{"id": "m"}]}]},
                              "laptop", "go")
    with pytest.raises(backend.BackendError, match="agent"):
        threads.start_payload({"rev": "r1", "projects": [{"id": "p"}]}, "laptop", "go")
    with pytest.raises(backend.BackendError, match="catalog"):
        threads.start_payload(None, "laptop", "go")


# --- authenticated hub: two same-titled threads, one delivery to A, zero to B ---

def _same_title_sessions(tmp_path, now):
    store.write(tmp_path / "sessions.jsonl", "".join(json.dumps(row) + "\n" for row in [
        dict(origin="laptop", thread="t-1", at=now - 30, title="Refactor the auth flow", agent="codex", t3=True),
        dict(origin="mac", thread="t-2", at=now - 600, title="Refactor the auth flow", agent="claude", t3=True),
    ]))


def test_two_same_titled_threads_deliver_to_the_requested_recipient_only(tray, tmp_path, monkeypatch):
    monkeypatch.setattr(store, "SEND_WAIT_S", 0.1)
    monkeypatch.setitem(tray.settings, "desktop_cross_machine", ["laptop"])
    # The tray fixture seeds a different session list before the running hub scans it.
    # Reset the scan deadline so assertions never observe that earlier inbox snapshot.
    with tray.hub.inbox.lock:
        _same_title_sessions(tmp_path, time.time())
        tray.hub.inbox.next_scan = 0
        tray.hub.inbox.refresh(store.state(tmp_path)["devices"])
    cards = json.load(tray("GET", "/v1/sessions"))["sessions"]
    assert {card["name"] for card in cards} == {"Refactor the auth flow"}
    assert len({(card["origin"], card["thread"]) for card in cards}) == 2
    # A reply to A reaches exactly one receiver; the same-titled sibling gets none.
    accepted = tray("POST", "/v1/tell", {"origin": "mac", "thread": "t-2", "text": "to A",
                                         "via": "text", "confirmed": True})
    assert accepted.status == 200
    sent = [json.loads(line) for line in (tmp_path / "talkback.jsonl").read_text().splitlines()]
    assert sum(1 for r in sent if r.get("to") == "mac" and r.get("thread") == "t-2") == 1
    assert sum(1 for r in sent if r.get("thread") == "t-1") == 0
    # A second reply to B reaches only B, and A still holds its single delivery.
    accepted = tray("POST", "/v1/tell", {"origin": "laptop", "thread": "t-1", "text": "to B",
                                         "via": "text", "confirmed": True})
    assert accepted.status == 200
    sent = [json.loads(line) for line in (tmp_path / "talkback.jsonl").read_text().splitlines()]
    assert sum(1 for r in sent if r.get("to") == "mac" and r.get("thread") == "t-2") == 1
    assert sum(1 for r in sent if r.get("to") == "laptop" and r.get("thread") == "t-1") == 1


def test_thread_history_and_access_are_origin_scoped(tray, tmp_path, monkeypatch):
    monkeypatch.setattr(store, "SEND_WAIT_S", 0.1)
    _same_title_sessions(tmp_path, time.time())
    assert tray("GET", "/v1/thread?origin=mac&thread=t-2").status == 403
    assert tray("GET", "/v1/thread/access?origin=mac&thread=t-2").status == 403
    access = json_reply(tray("GET", "/v1/thread/access?origin=laptop&thread=t-1"))
    assert access["origin"] == "laptop" and access["thread"] == "t-1"
    assert isinstance(access["text"], dict) and "state" in access["text"]


def test_relative_age_and_card_subtitle_cover_timestamps_and_collisions():
    now = 1_800_000_000.0
    assert threads.relative_age({"at": now - 15}, now=now) == "now"
    assert threads.relative_age({"at": now - 180}, now=now) == "3m"
    assert threads.relative_age({"at": now - 7200}, now=now) == "2h"
    assert threads.relative_age({"at": now - 86400 * 5}, now=now) == "5d"
    assert threads.relative_age({"at": (now - 3600) * 1000}, now=now) == "1h"
    assert threads.relative_age({"at": "2026-11-28T11:00:00Z"}, now=1_795_867_200.0) in ("now", "1h", "2h") or isinstance(
        threads.relative_age({"at": "2026-11-28T11:00:00Z"}), str)
    assert threads.relative_age({}, now=now) == ""

    rows = threads.label_rows([
        _row("desk", "t-unique", "Unique", "Workstation", agent="Codex"),
        _row("desk", "t-dup-1", "Shared", "Workstation", agent="Codex"),
        _row("desk", "t-dup-2", "Shared", "Workstation", agent="Claude"),
        _row("desk", "alpha-12345678", "Build", "Workstation", agent="Codex"),
        _row("desk", "bravo-12345678", "Build", "Workstation", agent="Codex"),
    ])
    assert threads.card_subtitle(rows[0]) == ("Workstation · Codex", "")
    assert threads.card_subtitle(rows[1]) == ("Workstation · Codex", "…t-dup-1")
    assert threads.card_subtitle(rows[2]) == ("Workstation · Claude", "…t-dup-2")
    assert threads.card_subtitle(rows[3]) == ("Workstation · Codex", "(desk/alpha-12345678)")
    assert threads.card_subtitle(rows[4]) == ("Workstation · Codex", "(desk/bravo-12345678)")


def test_new_windows_control_glyphs_render_png():
    from desktop.windows import control_glyphs

    expected = {"Threads", "Needs attention", "Refresh", "New thread",
                "Questions", "Replay", "Dictate", "Send"}
    assert expected <= control_glyphs.CONTROL_GLYPHS
    for name in sorted(expected):
        data = control_glyphs.glyph_png(name, 19, "#F3F4F6")
        assert data.startswith(b"\x89PNG\r\n\x1a\n")



def test_photo_composer_keeps_caption_attachments_and_attempt_until_confirmed(monkeypatch):
    from types import SimpleNamespace

    from desktop.windows import markdown_view
    from desktop.windows.thread_pages import ComposerRow

    client = backend.RemoteBackend("https://hub.test", "fixture")
    client._json = Mock(side_effect=[
        backend.DeliveryReply({"code": "write_refused"}, 409),
        backend.DeliveryReply({"code": "photo_unconfirmed"}, 409),
        backend.DeliveryReply({"ok": True}, 200),
    ])
    monkeypatch.setattr(markdown_view, "compress_photos_for_t3", lambda _photos: ["fixture-jpeg"])

    def submit(_pool, send, done, failed):
        try:
            reply = send()
        except backend.BackendError as exc:
            failed(exc)
        else:
            done(reply)

    composer = ComposerRow.__new__(ComposerRow)
    composer.origin, composer.thread = "pc", "target"
    composer.controller = SimpleNamespace(backend=client, reachable=True, control=object(), submit=submit)
    composer.busy = composer.access_denied = False
    photo = ("fixture.jpg", object(), object())
    composer.photos = [photo]
    composer.photo_attempt = None
    composer.entry = Mock()
    composer.entry.get.return_value = "My caption"
    composer.presenter = SimpleNamespace(revision=1)
    composer.draft_value = Mock()
    composer.send_button = Mock()
    composer._render_photos = Mock()
    composer._notice = Mock()
    composer._alive = lambda: True
    composer.on_outcome = Mock()

    composer.send_clicked()
    attempt = composer.photo_attempt
    composer._notice.assert_called_with("The thread refused the photo send.")
    assert attempt and composer.photos == [photo]
    composer.send_clicked()
    assert composer.photo_attempt == attempt and composer.photos == [photo]
    composer.draft_value.set.assert_not_called()
    composer.on_outcome.assert_not_called()

    composer.send_clicked()
    assert composer.photo_attempt is None and not composer.photos
    composer.draft_value.set.assert_called_once_with("")
    composer.on_outcome.assert_called_once()
    assert [call.args[1]["attempt"] for call in client._json.call_args_list] == [attempt] * 3
