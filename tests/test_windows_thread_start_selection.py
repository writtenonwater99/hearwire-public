"""Remote New Thread selection and the proposed full-history client contract.

These checks exercise only the GUI-free model and scoped backend — the machine
picker's eligibility, the catalog's full option list, an explicit selection
binding the start to the chosen origin, the just-started session card, and the
proposed paginated history page shape the client will consume once the hub worker
locks the route. No tray widget, audio device, provider or network is loaded.
"""
from unittest.mock import Mock

import pytest

from desktop.windows import backend, threads
from desktop.windows.backend import (HistoryOffline, HistoryUnavailable, HistoryUnsupported,
                                     RemoteBackend)


# --- machine eligibility for the picker ---

def test_machine_label_falls_back_to_origin():
    assert threads.machine_label({"name": "Mac Studio", "origin": "mac"}) == "Mac Studio"
    assert threads.machine_label({"origin": "mac"}) == "mac"
    assert threads.machine_label(None) == ""


def test_startable_machines_drops_zero_agent_machines_and_puts_own_first():
    machines = [
        {"origin": "mac", "name": "Mac", "agents": 0},
        {"origin": "lab", "name": "Lab", "agents": 1},
        {"origin": "desk", "name": "Desk", "agents": 2},
        "not-a-machine",
        {"origin": "", "agents": 3},
    ]
    assert [m["origin"] for m in threads.startable_machines(machines, "mac")] == ["desk", "lab"]
    assert [m["origin"] for m in threads.startable_machines(machines, "desk")] == ["desk", "lab"]


# --- full catalog option list for the pickers ---

def _catalog(agents, *, t3_models=None, features=("start",)):
    return {"rev": "r1", "projects": [{"id": "p", "name": "Proj"}], "agents": agents,
            "t3Remote": ({"features": list(features), "models": t3_models or []}
                         if t3_models is not None else None)}


def test_catalog_options_lists_every_eligible_model_for_a_t3_agent():
    catalog = _catalog(
        [{"instance": "codex", "name": "Codex", "models": [{"id": "m1"}, {"id": "m2"}, {"id": "m3"}]}],
        t3_models=[{"instance": "codex", "id": "m1"}, {"instance": "codex", "id": "m3"}])
    options = threads.catalog_options(catalog)
    assert [(a["instance"], m["id"]) for _p, a, m in options] == [("codex", "m1"), ("codex", "m3")]


def test_catalog_options_puts_the_local_recent_model_first():
    catalog = {"rev": "r1", "projects": [{"id": "chat", "name": "Chat"}],
               "agents": [{"runtime": "local", "instance": "local",
                           "models": [{"id": "a"}, {"id": "b", "recent": True}, {"id": "c"}]}]}
    assert [m["id"] for _p, _a, m in threads.catalog_options(catalog)] == ["b", "a", "c"]


def test_catalog_options_empty_when_t3_has_no_start():
    catalog = _catalog(
        [{"instance": "codex", "name": "Codex", "models": [{"id": "m"}]}],
        t3_models=[{"instance": "codex", "id": "m"}], features=("listen",))
    assert threads.catalog_options(catalog) == []


def test_catalog_options_offers_every_project():
    catalog = dict(
        rev="r1",
        projects=[{"id": "p1", "name": "Core"}, {"id": "p2", "name": "Voice rig"}],
        agents=[{"instance": "codex", "name": "Codex", "models": [{"id": "m"}]}],
        t3Remote={"features": ["start"], "models": [{"instance": "codex", "id": "m"}]})
    options = threads.catalog_options(catalog)
    assert [(p["id"], a["instance"], m["id"]) for p, a, m in options] == [
        ("p1", "codex", "m"), ("p2", "codex", "m")]


def test_picker_options_dedupes_projects_agents_and_models():
    catalog = dict(
        rev="r1",
        projects=[{"id": "p1", "name": "Core"}, {"id": "p2", "name": "Voice rig"}],
        agents=[{"instance": "codex", "name": "Codex", "models": [{"id": "m1"}, {"id": "m2"}]}],
        t3Remote={"features": ["start"],
                  "models": [{"instance": "codex", "id": "m1"}, {"instance": "codex", "id": "m2"}]})
    projects, agents, models_by_agent = threads.picker_options(threads.catalog_options(catalog))
    assert [p["id"] for p in projects] == ["p1", "p2"]
    assert [a["instance"] for a in agents] == ["codex"]
    assert [m["id"] for m in models_by_agent["codex"]] == ["m1", "m2"]


def test_find_option_returns_a_canonical_triple_or_none():
    catalog = _catalog(
        [{"instance": "codex", "name": "Codex", "models": [{"id": "m1"}, {"id": "m2"}]}],
        t3_models=[{"instance": "codex", "id": "m1"}, {"instance": "codex", "id": "m2"}])
    options = threads.catalog_options(catalog)
    project, agent, model = threads.find_option(options, "p", "codex", "m2")
    assert (project["id"], agent["instance"], model["id"]) == ("p", "codex", "m2")
    assert threads.find_option(options, "p", "codex", "missing") is None


# --- an explicit selection binds the start to the chosen origin ---

def test_start_payload_uses_an_explicit_selection():
    catalog = _catalog(
        [{"instance": "codex", "name": "Codex", "models": [{"id": "m1"}, {"id": "m2"}]}],
        t3_models=[{"instance": "codex", "id": "m1"}, {"instance": "codex", "id": "m2"}])
    selection = threads.catalog_options(catalog)[1]                 # the second model
    fields = threads.start_payload(catalog, "mac", "go", selection=selection)
    assert (fields["origin"], fields["instance"], fields["model"]) == ("mac", "codex", "m2")
    assert fields["catalogRev"] == "r1" and fields["title"] == "go"


def test_start_request_confirms_the_explicit_selection():
    catalog = _catalog(
        [{"instance": "codex", "name": "Codex", "models": [{"id": "m"}]}],
        t3_models=[{"instance": "codex", "id": "m"}])
    selection = threads.catalog_choice(catalog)
    fields = threads.start_request(catalog, "mac", "go", selection=selection)
    assert fields["confirmed"] is True and fields["origin"] == "mac"


def test_started_session_carries_the_title_agent_and_machine():
    session = threads.started_session({"origin": "desk", "thread": "mcp:new"},
                                      message="Verify the totals", agent="Codex", machine="Desk")
    assert (session["origin"], session["thread"]) == ("desk", "mcp:new")
    assert session["name"] == "Verify the totals"
    assert session["agent"] == "Codex" and session["machine"] == "Desk"


# --- full-history client contract (hub worker's route) ---

def _page(origin="desk", threads=(), *, archived="active", next_cursor=None, has_more=False):
    return {"origin": origin, "archived": archived, "threads": list(threads),
            "nextCursor": next_cursor, "hasMore": has_more}


def _history_row(thread, title, *, agent="codex"):
    return {"thread": thread, "title": title, "project": "p", "agent": agent, "model": "m",
            "at": 1, "phase": "needs", "archived": False, "settled": False, "pinned": False,
            "parent": None, "snoozed_until": None}


def test_history_rows_uses_the_response_origin_and_row_thread():
    payload = _page("desk", [_history_row("t-1", "Shell"), _history_row("t-2", "Shell")])
    rows = threads.history_rows(payload)
    assert [(r["origin"], r["thread"]) for r in rows] == [("desk", "t-1"), ("desk", "t-2")]
    assert len({r["display"] for r in rows}) == 2          # same title still disambiguates
    assert threads.history_next(payload) is None
    assert threads.history_has_more(payload) is False
    assert threads.history_origin(payload) == "desk"
    assert threads.history_filter(payload) == "active"


def test_history_rows_rejects_a_foreign_shape():
    with pytest.raises(backend.BackendError):
        threads.history_rows({})
    with pytest.raises(backend.BackendError):
        threads.history_rows({"threads": []})              # missing origin
    with pytest.raises(backend.BackendError):
        threads.history_rows({"origin": "desk", "threads": "not-a-list"})
    assert threads.history_rows(_page("desk", [])) == []


def test_history_next_and_has_more():
    payload = _page("desk", [_history_row("t-1", "A")], next_cursor="page-2", has_more=True)
    assert threads.history_next(payload) == "page-2"
    assert threads.history_has_more(payload) is True
    assert threads.history_next(_page("desk", [], next_cursor=None)) is None
    assert threads.history_next({"threads": [], "nextCursor": 5}) is None
    assert threads.history_has_more(_page("desk", [])) is False


def test_history_rows_ignores_rows_without_a_thread_id():
    payload = _page("desk", [_history_row("t-1", "A"), {"title": "no thread id"}])
    assert [r["thread"] for r in threads.history_rows(payload)] == ["t-1"]


def test_second_page_then_open_the_older_result_keeps_identity():
    page_one = threads.history_rows(_page("desk", [_history_row("t-1", "Oldest"), _history_row("t-2", "Newer")], next_cursor="c1"))
    page_two = threads.history_rows(_page("desk", [_history_row("t-2", "Newer"), _history_row("t-3", "Oldest-2")]))
    merged = threads.merge_history(list(page_one), page_two)
    assert [(r["origin"], r["thread"]) for r in merged] == [("desk", "t-1"), ("desk", "t-2"), ("desk", "t-3")]
    # Opening the older result resolves to its own (origin, thread) identity, not its title.
    assert threads.thread_key(merged[2]) == ("desk", "t-3")


# --- backend: machine list and the full-history route ---

def test_backend_machines_builds_the_scoped_url():
    client = RemoteBackend("https://hub.test", "fixture")
    client._json = Mock(return_value={"machines": [{"origin": "desk", "agents": 1}]})
    assert client.machines() == [{"origin": "desk", "agents": 1}]
    client._json.assert_called_once_with("/v1/machines")


def test_backend_machines_rejects_a_non_list():
    client = RemoteBackend("https://hub.test", "fixture")
    client._json = Mock(return_value={"machines": "nope"})
    with pytest.raises(backend.BackendError):
        client.machines()


def test_backend_history_builds_the_route_with_origin_filter_limit_and_cursor():
    client = RemoteBackend("https://hub.test", "fixture")
    client._json = Mock(return_value=_page("desk", []))
    client.history("desk", cursor="c1", archived="all", limit=100)
    client._json.assert_called_once_with("/v1/threads?origin=desk&archived=all&limit=100&cursor=c1")


def test_backend_history_defaults_to_active_and_caps_the_limit():
    client = RemoteBackend("https://hub.test", "fixture")
    client._json = Mock(return_value=_page("desk", []))
    client.history("desk", limit=500)
    client._json.assert_called_once_with("/v1/threads?origin=desk&archived=active&limit=100")


def test_backend_history_maps_errors_to_distinct_states():
    client = RemoteBackend("https://hub.test", "fixture")
    client._json = Mock(side_effect=backend.BackendError("Hub request failed (HTTP 404)."))
    with pytest.raises(HistoryUnavailable):
        client.history("desk")
    client._json = Mock(side_effect=backend.BackendError("Hub request failed (HTTP 504)."))
    with pytest.raises(HistoryOffline):
        client.history("desk")
    client._json = Mock(side_effect=backend.BackendError("Hub request failed (HTTP 502)."))
    with pytest.raises(HistoryOffline):
        client.history("desk")
    client._json = Mock(side_effect=backend.BackendError("Hub request failed (HTTP 503)."))
    with pytest.raises(HistoryOffline):
        client.history("desk")
    client._json = Mock(side_effect=backend.BackendError("Hub request failed (HTTP 409)."))
    with pytest.raises(HistoryUnsupported):
        client.history("desk")
    client._json = Mock(side_effect=backend.ScopeError("This PC is limited to its own machine."))
    with pytest.raises(backend.ScopeError):
        client.history("desk")


def test_backend_history_rejects_invalid_identity_and_filter():
    client = RemoteBackend("https://hub.test", "fixture")
    with pytest.raises(backend.BackendError):
        client.history("")
    with pytest.raises(backend.BackendError):
        client.history("desk", archived="bogus")
