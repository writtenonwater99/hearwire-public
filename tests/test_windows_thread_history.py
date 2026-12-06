"""Full-history browsing regressions: per-selection paging state, origin picker
eligibility, delegated native thread ids, and the Recents/history merge contract.

These checks exercise only the GUI-free model and scoped backend. No tray widget,
audio device, provider or network is loaded, so the Smart App Control restriction
on this host is respected. The state machine under test (``threads.HistoryBrowser``)
is the exact one ``App.load_thread_history`` drives, so the stale-reply and
per-selection rules proven here are the ones the tray uses.
"""
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

import hub_store as store
from desktop.windows import backend, threads
from desktop.windows.backend import RemoteBackend


# --- merge contract: mutate an owned list, never a throwaway ---

def test_merge_history_mutates_and_returns_the_same_list():
    owned = [{"origin": "desk", "thread": "t-1"}]
    page = [{"origin": "desk", "thread": "t-2"}]
    result = threads.merge_history(owned, page)
    assert result is owned
    assert [r["thread"] for r in owned] == ["t-1", "t-2"]


def test_merge_history_drops_duplicate_identities():
    owned = [{"origin": "desk", "thread": "t-1"}, {"origin": "mac", "thread": "t-1"}]
    page = [{"origin": "desk", "thread": "t-1"}, {"origin": "desk", "thread": "t-2"}]
    threads.merge_history(owned, page)
    assert [(r["origin"], r["thread"]) for r in owned] == [
        ("desk", "t-1"), ("mac", "t-1"), ("desk", "t-2")]


def test_combine_rows_keeps_recents_untouched_and_appends_history():
    recents = [{"origin": "desk", "thread": "t-1", "name": "Recent"}]
    history = [{"origin": "desk", "thread": "t-1", "name": "Recent"},
               {"origin": "desk", "thread": "t-2", "name": "Older"}]
    combined = threads.combine_rows(recents, history)
    assert [r["thread"] for r in combined] == ["t-1", "t-2"]
    # Recents was not mutated by the append, so a later archive-filter change can
    # never leak history rows back into the recents list.
    assert [r["thread"] for r in recents] == ["t-1"]


def test_combine_rows_with_empty_recents_still_returns_history():
    history = [{"origin": "desk", "thread": "t-9", "name": "Older"}]
    combined = threads.combine_rows(None, history)
    assert [(r["origin"], r["thread"]) for r in combined] == [("desk", "t-9")]


# --- origin picker eligibility: permitted set, independent of start ---

def test_history_origins_includes_read_only_machines_and_puts_own_first():
    machines = [
        {"origin": "mac", "name": "Mac", "agents": 0},      # read-only, still browsable
        {"origin": "lab", "name": "Lab", "agents": 1},
        {"origin": "desk", "name": "Desk", "agents": 2},
        "not-a-machine",
        {"origin": "", "agents": 3},
    ]
    assert [m["origin"] for m in threads.history_origins(machines, "mac")] == ["mac", "desk", "lab"]
    assert [m["origin"] for m in threads.history_origins(machines, "desk")] == ["desk", "lab", "mac"]


def test_history_origins_drops_malformed_rows():
    machines = [{"origin": "desk", "agents": 0}, {"name": "no origin"}, None]
    assert [m["origin"] for m in threads.history_origins(machines, "desk")] == ["desk"]


# --- per-(origin, filter) paging state machine ---

def _page(origin="desk", threads=(), *, archived="active", next_cursor=None, has_more=False):
    return {"origin": origin, "archived": archived, "threads": list(threads),
            "nextCursor": next_cursor, "hasMore": has_more}


def _history_row(thread, title, *, agent="codex"):
    return {"thread": thread, "title": title, "project": "p", "agent": agent, "model": "m",
            "at": 1, "phase": "needs", "archived": False, "settled": False, "pinned": False,
            "parent": None, "snoozed_until": None}


def test_history_browser_pages_per_origin_and_filter_without_mixing():
    browser = threads.HistoryBrowser()
    snap = browser.snapshot("desk", "active")
    browser.begin(snap)
    assert browser.accept(snap, _page("desk", [_history_row("t-1", "Active desk")],
                                      next_cursor="c1", has_more=True))
    # The same origin under a different filter is a separate, empty traversal.
    assert browser.rows("desk", "archived") == []
    # A different origin under the same filter is also separate.
    assert browser.rows("mac", "active") == []

    archived_snap = browser.snapshot("desk", "archived")
    browser.begin(archived_snap)
    assert browser.accept(archived_snap, _page("desk", [_history_row("t-2", "Archived desk")],
                                               archived="archived", has_more=False))
    # Neither selection leaked rows into the other.
    assert [r["thread"] for r in browser.rows("desk", "active")] == ["t-1"]
    assert [r["thread"] for r in browser.rows("desk", "archived")] == ["t-2"]


def test_history_browser_accept_advances_cursor_and_sets_exhausted():
    browser = threads.HistoryBrowser()
    snap = browser.snapshot("desk", "active")
    browser.begin(snap)
    assert browser.accept(snap, _page("desk", [_history_row("t-1", "A")],
                                      next_cursor="c1", has_more=True))
    assert browser.state("desk", "active")["cursor"] == "c1"
    assert not browser.exhausted("desk", "active")

    second = browser.snapshot("desk", "active")          # cursor is now "c1"
    assert second["cursor"] == "c1"
    browser.begin(second)
    assert browser.accept(second, _page("desk", [_history_row("t-2", "B")],
                                        next_cursor=None, has_more=False))
    assert browser.exhausted("desk", "active")
    assert [r["thread"] for r in browser.rows("desk", "active")] == ["t-1", "t-2"]


def test_history_browser_rejects_a_foreign_origin_page():
    browser = threads.HistoryBrowser()
    snap = browser.snapshot("desk", "active")
    browser.begin(snap)
    assert not browser.accept(snap, _page("mac", [_history_row("t-1", "A")]))
    assert browser.rows("desk", "active") == []
    assert browser.state("desk", "active")["cursor"] is None
    assert "different history view" in browser.error("desk", "active")


def test_history_browser_rejects_a_foreign_filter_page():
    browser = threads.HistoryBrowser()
    snap = browser.snapshot("desk", "active")
    browser.begin(snap)
    assert not browser.accept(snap, _page("desk", [_history_row("t-1", "A")], archived="all"))
    assert browser.rows("desk", "active") == []
    assert "different history view" in browser.error("desk", "active")


def test_history_browser_rejects_a_malformed_page_without_losing_rows():
    browser = threads.HistoryBrowser()
    first = browser.snapshot("desk", "active")
    browser.begin(first)
    assert browser.accept(first, _page("desk", [_history_row("t-1", "A")], next_cursor="c1", has_more=True))
    second = browser.snapshot("desk", "active")
    browser.begin(second)
    assert not browser.accept(second, {"origin": "desk", "archived": "active"})  # missing threads
    assert [r["thread"] for r in browser.rows("desk", "active")] == ["t-1"]
    assert browser.state("desk", "active")["cursor"] == "c1"      # resume the same page


def test_history_browser_failure_keeps_partial_results_and_cursor():
    browser = threads.HistoryBrowser()
    first = browser.snapshot("desk", "active")
    browser.begin(first)
    assert browser.accept(first, _page("desk", [_history_row("t-1", "A")], next_cursor="c1", has_more=True))
    second = browser.snapshot("desk", "active")
    browser.begin(second)
    browser.fail(second, "That machine is offline or did not answer in time.")
    assert [r["thread"] for r in browser.rows("desk", "active")] == ["t-1"]
    assert browser.state("desk", "active")["cursor"] == "c1"
    assert browser.state("desk", "active")["loading"] is False
    assert browser.error("desk", "active") == "That machine is offline or did not answer in time."


def test_history_browser_abandon_clears_loading_without_dropping_rows():
    browser = threads.HistoryBrowser()
    snap = browser.snapshot("desk", "active")
    browser.begin(snap)
    browser.abandon()
    assert browser.loading("desk", "active") is False


# --- delegated native thread ids: Backend.thread accepts the wider grammar ---

DELEGATED = "thread:delegated-task:command%3Amcp%3Axyz"


def test_native_thread_grammar_covers_delegated_ids_but_thread_does_not():
    assert store.NATIVE_THREAD.fullmatch(DELEGATED)
    assert not store.THREAD.fullmatch(DELEGATED)


def test_backend_thread_accepts_a_delegated_id_and_round_trips_the_query_once():
    client = RemoteBackend("https://hub.test", "fixture")
    client._json = Mock(return_value={"session": {"origin": "desk", "thread": DELEGATED}, "messages": []})
    client.thread("desk", DELEGATED)
    path = client._json.call_args[0][0]
    # Exactly one layer of URL decoding returns the listed id: the literal "%3A"
    # segments must survive a single parse_qs, not be decoded twice into ":".
    decoded = parse_qs(urlsplit(path).query)
    assert decoded["thread"][0] == DELEGATED
    assert decoded["origin"][0] == "desk"
    assert decoded["limit"][0] == "30" and decoded["turns"][0] == "1"
    # The wire form percent-encodes the id's own "%" into "%25" exactly once.
    assert "thread%3Adelegated-task%3Acommand%253Amcp%253Axyz" in path


def test_backend_thread_rejects_a_non_native_thread_id():
    client = RemoteBackend("https://hub.test", "fixture")
    for thread in ("", "bad thread", "a" * 300, "!not-a-thread"):
        with pytest.raises(backend.BackendError):
            client.thread("desk", thread)


def test_auxiliary_read_endpoints_keep_the_stricter_thread_grammar():
    # /v1/thread/access, /v1/t3/detail, /v1/inbox/lines and /v1/cards each still
    # require store.THREAD on the server (thread_access.py, t3_controls.py
    # request_fields, inbox_api.target_for, rich_cards.dispatch), so a delegated
    # native id is refused there while /v1/thread accepts it.
    client = RemoteBackend("https://hub.test", "fixture")
    client._json = Mock(return_value={"text": {"state": "ready"}})
    with pytest.raises(backend.BackendError):
        client.thread_access("desk", DELEGATED)
    with pytest.raises(backend.BackendError):
        client.t3_detail("desk", DELEGATED)
    with pytest.raises(backend.BackendError):
        client.thread_lines("desk", DELEGATED)
    with pytest.raises(backend.BackendError):
        client.thread_questions("desk", DELEGATED)
    client._json.assert_not_called()


# --- archive filter: the picker must send the lowercase wire value ---

def test_archive_filters_map_display_labels_to_lowercase_wire_values():
    assert [label for label, _ in threads.ARCHIVE_FILTERS] == ["Active", "Archived", "All"]
    assert [value for _, value in threads.ARCHIVE_FILTERS] == ["active", "archived", "all"]
    client = RemoteBackend("https://hub.test", "fixture")
    # Every wire value builds a valid request; the display label does not.
    for _, value in threads.ARCHIVE_FILTERS:
        client._json = Mock(return_value=_page("desk", [], archived=value))
        client.history("desk", archived=value)
        client._json.assert_called_once()
    with pytest.raises(backend.BackendError):
        # The regression: the UI used to pass "Active" and get "Invalid history filter".
        client.history("desk", archived="Active")


def test_combine_rows_relabels_cross_page_duplicate_titles_distinctly():
    # The Neon replay's page-1 / page-2 duplicate case: same origin, same title,
    # two different thread ids. Labelled in isolation they'd both be bare
    # "Refactor the auth flow"; re-labelled together they stay distinguishable.
    recents = [{"origin": "desk-win", "thread": "t-old-p1-dup", "name": "Refactor the auth flow",
                "agent": "codex", "machine": None}]
    history = [{"origin": "desk-win", "thread": "t-old-p2-dup", "name": "Refactor the auth flow",
                "agent": "codex", "machine": None}]
    combined = threads.combine_rows(recents, history)
    assert [(r["origin"], r["thread"]) for r in combined] == [
        ("desk-win", "t-old-p1-dup"), ("desk-win", "t-old-p2-dup")]
    assert len({r["display"] for r in combined}) == 2
    assert len({r["accessible"] for r in combined}) == 2
    # The distinguishing tail is a short machine+suffix qualifier (not the long
    # full-destination form), so it stays readable at a narrow width.
    assert all(r["qualifier"] for r in combined)
    assert all("(" not in r["qualifier"] for r in combined)


def test_start_response_naming_another_machine_never_opens_a_thread():
    # A fresh /v1/threads reply whose origin differs from the requested origin is
    # rejected, so the create page cannot open a thread on the wrong machine.
    foreign = {"origin": "mac-studio", "thread": "mcp:new"}
    with pytest.raises(backend.BackendError):
        RemoteBackend._start_response(201, foreign, "0123456789abcdef" * 2, "desk-win")


def test_combine_rows_relabels_cross_origin_duplicate_titles_distinctly():
    recents = [{"origin": "desk-win", "thread": "t-1", "name": "Shell", "agent": "codex",
                "machine": "Workstation-Win"}]
    history = [{"origin": "mac-studio", "thread": "t-2", "name": "Shell", "agent": "claude",
                "machine": None}]
    combined = threads.combine_rows(recents, history)
    assert len({r["display"] for r in combined}) == 2
    assert len({r["accessible"] for r in combined}) == 2


def test_history_rows_preserves_explicit_subagent_bool_for_phone_started_mcp_launch():
    payload = {
        "origin": "desk-win",
        "threads": [
            {"thread": "user-1", "title": "User", "at": 10},
            {"thread": "mcp:launch:phone", "title": "Phone Start", "subagent": False, "at": 9},
            {"thread": "mcp:launch:delegate", "title": "Delegate", "subagent": True, "parent": "user-1", "at": 8},
            {"thread": "mcp:helper", "title": "Helper", "subagent": True, "at": 7},
        ],
    }
    cards = threads.history_rows(payload)
    pinned, regular, hidden = threads.partition_rows(cards, show_subagents=False)
    assert [c["thread"] for c in regular] == ["user-1", "mcp:launch:phone"]
    assert hidden == 2
