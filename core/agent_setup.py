"""Review and dispatch an approved, machine-local hook setup."""
import re
import time

import hub_store as store

KIND = "agent_setup"
ID = re.compile(r"[a-z][a-z0-9-]{0,39}")
REVISION = re.compile(r"[A-Za-z0-9_-]{1,128}")


def fields(agent, revision):
    if not isinstance(agent, str) or not ID.fullmatch(agent):
        raise ValueError("expected an agent id")
    if not isinstance(revision, str) or not REVISION.fullmatch(revision):
        raise ValueError("expected a setup revision")
    return dict(agent=agent, revision=revision)


def receive(record):
    from agent_adapters import setup

    try:
        data = fields(record.get("agent"), record.get("revision"))
        if record.get("approved") is not True:
            raise ValueError("setup requires explicit approval")
        return True, setup(data["agent"], data["revision"])
    except (OSError, ValueError) as exc:
        return False, str(exc)[:500]


def post(handler):
    try:
        obj = handler.body(limit=4096)
        if set(obj) != {"origin", "agent", "revision", "approved"} or obj["approved"] is not True:
            raise ValueError("expected origin, agent, revision and explicit approval")
        origin = obj["origin"]
        if not isinstance(origin, str) or not store.ID.fullmatch(origin):
            raise ValueError("expected a machine id")
        data = fields(obj["agent"], obj["revision"])
    except (ValueError, TypeError) as exc:
        return handler.reply(dict(error=str(exc), code="invalid_input"), 400)

    hub = handler.hub
    catalog = hub.catalog(origin)
    if not catalog:
        return handler.reply(dict(error="unknown machine", code="not_found"), 404)
    if origin != hub.machine and time.time() - (catalog.get("observed") or 0) > 180:
        return handler.reply(dict(error="machine catalog is stale; check the relay and refresh",
                                  code="stale_catalog"), 409)
    entry = next((entry for entry in catalog.get("found", []) if entry.get("id") == data["agent"]), None)
    plan = entry and entry.get("setup")
    if not plan or plan.get("revision") != data["revision"] or entry.get("state") != "needs setup":
        return handler.reply(dict(error="setup plan changed; refresh the machine catalog",
                                  code="stale_setup"), 409)
    answer = hub.command(origin, KIND, dict(data, approved=True))
    if answer.get("status") != "ok":
        return handler.command_error(answer)
    if origin == hub.machine:
        hub.own_catalog = (0, None)
    return handler.reply(dict(origin=origin, agent=answer["data"]))
