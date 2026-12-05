"""Milestone-1 corrections: scoped send gating, unresolved-attempt reconciliation,
reviewed thread start, and the recents/delivery contracts.

These checks exercise only the GUI-free thread model and scoped backend. No tray
widget, audio device, real provider or network is loaded, so the Smart App Control
restriction on this host is respected.
"""
import hashlib
from unittest.mock import Mock

import pytest

from desktop.windows import backend, threads
from desktop.windows.backend import DeliveryReply, RemoteBackend, StartRefused

KEY = "0123456789abcdef0123456789abcdef"


def _receipt(key, outcome, *, origin="laptop", thread="t-1", route="tell", code=""):
    return {"outcome": outcome, "code": code, "route": route, "origin": origin, "thread": thread,
            "keySha256": hashlib.sha256(key.encode("ascii")).hexdigest()}


# --- deliver_text: distinct outcomes and transport failure folding ---

def test_deliver_text_folds_transport_errors_into_unknown():
    fake = Mock()
    fake.tell = Mock(side_effect=backend.BackendError("connection lost"))
    outcome = threads.deliver_text(fake, {"origin": "laptop", "thread": "t-1", "via": "text"}, "hi",
                                   receipt_key=KEY)
    assert outcome.status == "unknown"
    assert fake.tell.called


def test_deliver_text_distinguishes_delivered_queued_and_refused():
    for status, http in (("delivered", 200), ("queued", 202)):
        fake = Mock()
        fake.tell = Mock(return_value=DeliveryReply(
            {"status": status, "id": "x", "target": "laptop/t-1"}, http))
        outcome = threads.deliver_text(fake, {"origin": "laptop", "thread": "t-1", "via": "text"}, "hi",
                                       receipt_key=None)
        assert outcome.status == status
    fake = Mock()
    fake.tell = Mock(return_value={"status": "refused", "code": "forbidden"})
    assert threads.deliver_text(fake, {"origin": "laptop", "thread": "t-1", "via": "text"}, "hi",
                                receipt_key=None).status == "refused"


# --- Composer: unresolved attempt reconciliation and idempotency key reuse ---

def test_repeat_activation_reconciles_unresolved_attempt_without_resending(monkeypatch):
    monkeypatch.setattr(threads, "token_hex", lambda n: KEY)
    drafts = threads.ThreadDrafts()
    pending = threads.PendingSends()
    fake = Mock()
    fake.tell = Mock(return_value={"status": "unknown"})
    fake.delivery_receipt = Mock(side_effect=backend.BackendError("timeout"))
    composer = threads.Composer(fake, "laptop", "t-1", drafts=drafts, receipts=True, pending=pending)
    composer.edit("draft")
    assert composer.send().status == "unknown"
    assert drafts.text("laptop", "t-1") == "draft"
    assert fake.tell.call_count == 1

    # Navigate away and back: a fresh composer shares the drafts and pending keys.
    fake.delivery_receipt = Mock(return_value=_receipt(KEY, "delivered"))
    again = threads.Composer(fake, "laptop", "t-1", drafts=drafts, receipts=True, pending=pending)
    assert again.send().status == "delivered"
    assert fake.tell.call_count == 1                       # no second send
    assert drafts.text("laptop", "t-1") == ""              # reconciled and cleared


def test_refused_send_clears_pending_so_a_retry_is_new(monkeypatch):
    monkeypatch.setattr(threads, "token_hex", lambda n: KEY)
    drafts = threads.ThreadDrafts()
    pending = threads.PendingSends()
    fake = Mock()
    fake.tell = Mock(return_value={"status": "refused", "code": "forbidden"})
    composer = threads.Composer(fake, "laptop", "t-1", drafts=drafts, receipts=True, pending=pending)
    composer.edit("draft")
    assert composer.send().status == "refused"
    assert pending.get("laptop", "t-1") is None            # a corrected retry re-attempts
    assert drafts.text("laptop", "t-1") == "draft"


def test_empty_send_is_refused_without_touching_the_hub():
    fake = Mock()
    composer = threads.Composer(fake, "laptop", "t-1", receipts=True)
    outcome = composer.send()
    assert outcome.status == "refused" and outcome.code == "empty"
    assert not fake.tell.called


def test_pending_sends_clears_only_the_matching_revision():
    pending = threads.PendingSends()
    pending.set("laptop", "t-1", 3, KEY)
    assert not pending.clear("laptop", "t-1", 2)
    assert pending.get("laptop", "t-1") == (3, KEY)
    assert pending.clear("laptop", "t-1", 3)
    assert pending.get("laptop", "t-1") is None


# --- recents: real card shapes, local filtering, malformed rows dropped ---

def test_session_rows_drops_malformed_cards():
    cards = [
        {"origin": "laptop", "thread": "t-1", "name": "Budget"},
        {"origin": "", "thread": "t-2"},                      # empty origin
        {"thread": "t-3"},                                    # missing origin
        "not-a-card",
    ]
    assert [r["thread"] for r in threads.session_rows(cards)] == ["t-1"]


def test_search_rows_uses_only_known_card_fields():
    card = dict(origin="laptop", thread="t-1", label="Refactor auth", name="Refactor auth",
                agent="codex", machine="hub", ago=30, route="t3", online=True,
                readable=True, last=None)
    [row] = threads.label_rows([card])
    # Known fields match.
    assert threads.search_rows([row], "auth") == [row]
    assert threads.search_rows([row], "hub") == [row]
    assert threads.search_rows([row], "codex") == [row]
    # A project value the adapter omits is not searched.
    assert threads.search_rows([row], "not-in-any-field") == []
    assert threads.search_rows([row], "") == [row]


# --- thread start: reviewed selection, capability, confirmation, refusal reasons ---

def _catalog(**kw):
    return dict(rev="r1", projects=[{"id": "p", "name": "Hearwire"}],
                agents=[{"instance": "codex", "name": "Codex", "models": [{"id": "m", "name": "Model"}]}], **kw)


def test_catalog_choice_prefers_a_start_capable_t3_model():
    catalog = _catalog(t3Remote={"features": ["start"], "models": [{"instance": "codex", "id": "m"}]})
    project, agent, model = threads.catalog_choice(catalog)
    assert (project["id"], agent["instance"], model["id"]) == ("p", "codex", "m")


def test_catalog_choice_rejects_a_t3_machine_without_start():
    catalog = _catalog(t3Remote={"features": ["listen"], "models": [{"instance": "codex", "id": "m"}]})
    with pytest.raises(backend.BackendError, match="cannot start"):
        threads.catalog_choice(catalog)


def test_catalog_without_t3_capabilities_offers_only_the_local_agent():
    catalog = _catalog()
    with pytest.raises(backend.BackendError, match="cannot start"):
        threads.catalog_choice(catalog)

    catalog["agents"].append({"instance": "local", "runtime": "local",
                              "models": [{"id": "local-model"}]})
    _, agent, model = threads.catalog_choice(catalog)
    assert (agent["instance"], model["id"]) == ("local", "local-model")


def test_catalog_choice_falls_back_to_local_agent():
    catalog = dict(rev="r1", projects=[{"id": "chat", "name": "Chat"}],
                   agents=[{"instance": "local", "runtime": "local",
                            "models": [{"id": "qwen3:8b", "name": "Qwen3 8B", "recent": True}]}])
    project, agent, model = threads.catalog_choice(catalog)
    assert (project["id"], agent["instance"], model["id"]) == ("chat", "local", "qwen3:8b")


def test_start_request_adds_the_users_confirmation():
    catalog = _catalog(t3Remote={"features": ["start"], "models": [{"instance": "codex", "id": "m"}]})
    fields = threads.start_request(catalog, "laptop", "go")
    assert fields["confirmed"] is True
    assert fields["instance"] == "codex"


def test_start_payload_for_local_chat_without_t3():
    catalog = _catalog()
    catalog["agents"] = [{"runtime": "local", "instance": "local", "models": [{"id": "m"}]}]
    assert threads.start_payload(catalog, "laptop", "go") == dict(
        origin="laptop", catalogRev="r1", project="p", instance="local", model="m",
        message="go", title="go")


# --- StartAttempt: single scoped start with duplicate/lost-response handling ---

def test_start_attempt_created_and_replayed():
    fake = Mock()
    fake.start_thread = Mock(return_value={"origin": "laptop", "thread": "mcp:new"})
    attempt = threads.StartAttempt(fake, {"origin": "laptop", "message": "go"})
    assert attempt.start() == ("created", {"origin": "laptop", "thread": "mcp:new"})

    fake.start_thread = Mock(return_value={"origin": "laptop", "thread": "mcp:new", "replayed": True})
    assert attempt.start() == ("created", {"origin": "laptop", "thread": "mcp:new", "replayed": True})


def test_start_attempt_preserves_refusal_reason():
    fake = Mock()
    fake.start_thread = Mock(side_effect=StartRefused("stale_catalog", "catalog changed"))
    attempt = threads.StartAttempt(fake, {"origin": "laptop", "message": "go"})
    kind, message = attempt.start()
    assert kind == "refused" and "catalog" in message


def test_start_attempt_lost_response_reconciles_through_receipt():
    fake = Mock()
    fake.start_thread = Mock(side_effect=backend.BackendError("connection lost"))
    fake.delivery_receipt = Mock(return_value=_receipt(KEY, "delivered", route="start"))
    attempt = threads.StartAttempt(fake, {"origin": "laptop", "message": "go"}, key=KEY)
    kind, created = attempt.start()
    assert kind == "created" and created["replayed"] is True and created["thread"] == "t-1"


@pytest.mark.parametrize("changed", [
    {"route": "tell"},
    {"keySha256": "0" * 64},
    {"origin": "sibling-machine"},
])
def test_lost_start_response_requires_a_matching_receipt(changed):
    fake = Mock()
    fake.start_thread.side_effect = backend.BackendError("connection lost")
    receipt = _receipt(KEY, "delivered", route="start")
    fake.delivery_receipt.return_value = {**receipt, **changed}
    attempt = threads.StartAttempt(fake, {"origin": "laptop", "message": "go"}, key=KEY)

    assert attempt.start() == ("unknown", None)
    fake.start_thread.assert_called_once()
    fake.delivery_receipt.assert_called_once_with(KEY)


def test_start_attempt_unresolved_is_reported_unknown():
    fake = Mock()
    fake.start_thread = Mock(side_effect=backend.BackendError("connection lost"))
    fake.delivery_receipt = Mock(side_effect=backend.BackendError("timeout"))
    attempt = threads.StartAttempt(fake, {"origin": "laptop", "message": "go"}, key=KEY)
    assert attempt.start() == ("unknown", None)


# --- backend start contract ---

def test_backend_start_response_fresh_and_replayed():
    destination = {"origin": "laptop", "thread": "mcp:new"}
    receipt = _receipt(KEY, "delivered", route="start", **destination)
    fresh = dict(destination, receipt=receipt)
    assert RemoteBackend._start_response(201, fresh, KEY, "laptop") == fresh
    replay = {"replayed": True, "receipt": receipt}
    assert RemoteBackend._start_response(201, replay, KEY, "laptop") == dict(destination, replayed=True)


@pytest.mark.parametrize("change", [{"route": "tell"}, {"keySha256": "0" * 64}, {"origin": "other"}])
def test_backend_replay_requires_bound_start_receipt(change):
    receipt = _receipt(KEY, "delivered", route="start")
    replay = {"replayed": True, "receipt": {**receipt, **change}}
    with pytest.raises(backend.BackendError) as error:
        RemoteBackend._start_response(201, replay, KEY, "laptop")
    assert not isinstance(error.value, StartRefused)


def test_backend_start_response_inflight_replay_is_unconfirmed_not_refused():
    # A replay whose original start hasn't finished has no thread yet; it is an
    # unconfirmed BackendError, not a structured refusal.
    with pytest.raises(backend.BackendError) as error:
        RemoteBackend._start_response(409, {"replayed": True, "receipt": {"outcome": "unknown"}}, KEY, "laptop")
    assert not isinstance(error.value, StartRefused)


def test_backend_start_response_preserves_structured_refusals():
    with pytest.raises(StartRefused) as caught:
        RemoteBackend._start_response(409, {"error": "refresh the machine catalog", "code": "stale_catalog"}, KEY, "laptop")
    assert caught.value.code == "stale_catalog"
    with pytest.raises(StartRefused) as caught:
        RemoteBackend._start_response(404, {"error": "unknown machine", "code": "not_found"}, KEY, "laptop")
    assert caught.value.code == "not_found"


def test_backend_start_thread_legacy_path_still_posts_via_json():
    client = RemoteBackend("https://hub.test", "fixture")
    client._json = Mock(return_value={"origin": "laptop", "thread": "mcp:new"})
    fields = {"origin": "laptop", "message": "go"}
    assert client.start_thread(fields) == {"origin": "laptop", "thread": "mcp:new"}
    client._json.assert_called_once_with("/v1/threads", fields)


# --- access gate and transcript body ---

def test_thread_can_receive_reads_the_access_snapshot():
    fake = Mock()
    fake.thread_access = Mock(return_value={"text": {"state": "ready"}})
    assert threads.thread_can_receive(fake, "laptop", "t-1")
    fake.thread_access = Mock(return_value={"text": {"state": "unsupported"}})
    assert not threads.thread_can_receive(fake, "laptop", "t-1")


def test_transcript_body_renders_readable_history():
    fake = Mock()
    fake.thread = Mock(return_value={"session": {"origin": "laptop", "thread": "t-1"},
                                     "messages": [{"role": "user", "text": "hi"},
                                                  {"role": "assistant", "text": "hello"}]})
    assert threads.transcript_body(fake, "laptop", "t-1") == "user: hi\n\nassistant: hello"


def test_transcript_body_empty_history_is_explicit():
    fake = Mock()
    fake.thread = Mock(return_value={"session": {"origin": "laptop", "thread": "t-1"}, "messages": []})
    assert threads.transcript_body(fake, "laptop", "t-1") == "No messages yet."
