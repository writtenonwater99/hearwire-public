"""Speech policy commands for paired clients and the owner CLI."""
import json
from pathlib import Path
import subprocess
import time

import hub_store as store
import speech_policy as policy

SETTINGS = "/v1/settings/speech-policy"
RULES = "/v1/rules"
TEST = "/v1/rules/test"
ACTIVITY = "/v1/activity"
POST = {RULES, TEST, ACTIVITY}


def machine_settings():
    from hook import routing

    return routing.load()[0]


def client_event(event, data, device):
    if event == "state":
        return dict(data, you=device)
    if event == "line" and data.get("policy") and device != data["device"]:
        return {**{key: value for key, value in data.items() if key != "playback_ack"}, "audio": None}
    return data


def client_state(state, device):
    return dict(state, you=device, recent=[client_event("line", line, device) for line in state["recent"]])


def can_play(hub, line):
    if line.get("policy"):
        return not hub.last_owner[1] and any(
            device["id"] == line["device"] and device["online"] is not False
            for device in hub.last_devices)
    return hub.last_owner == (line["device"], False) and not (hub.root / "policy-active").exists()


def settings(handler):
    try:
        if handler.command == "PUT":
            result = policy.update(handler.hub.root, handler.body(128 * 1024))
        else:
            result = policy.load(handler.hub.root)
        return handler.reply(result)
    except (ValueError, TypeError) as exc:
        return handler.talkback_error(400, "invalid_input", str(exc))
    except OSError:
        return handler.talkback_error(503, "policy_unavailable", "speech policy settings are unavailable")


def rules(handler):
    try:
        return handler.reply(policy.load(handler.hub.root)["rules"])
    except (ValueError, OSError):
        return handler.talkback_error(503, "policy_unavailable", "speech policy settings are unavailable")


def post(handler):
    hub = handler.hub
    try:
        obj = handler.body(128 * 1024)
        if handler.path == RULES and obj.keys() == {"add"}:
            result = policy.edit_rules(hub.root, "add", obj["add"])
        elif handler.path == RULES and obj.keys() == {"remove"}:
            result = policy.edit_rules(hub.root, "remove", obj["remove"])
        elif handler.path == TEST:
            with hub.lock:
                result = hub.policy.preview(obj, hub.snapshot(False))
        elif handler.path == ACTIVITY and not obj:
            import time

            with hub.lock:
                found = hub.policy.signal(handler.device, hub.snapshot(False), activity=time.time(), source="app")
            if not found:
                return handler.talkback_error(400, "invalid_input", "expected a paired app device")
            store.client_poll(hub.root, handler.device)
            result = {"ok": True}
        else:
            raise ValueError("unexpected policy fields")
        return handler.reply(result)
    except (ValueError, TypeError) as exc:
        return handler.talkback_error(400, "invalid_input", str(exc))
    except OSError:
        return handler.talkback_error(503, "policy_unavailable", "speech policy settings are unavailable")


def team_status(hub, origin):
    """A short answer based on reported activity, without reading any messages."""
    rows = {(r["origin"], r["thread"]): r for r in hub.inbox.recent_activity(origin)}
    now = time.time()
    for session in hub.cards.sessions([]):
        if (session.get("managed_claimed") and (session.get("managed_until") or 0) > now
                and (origin is None or session["origin"] == origin)):
            rows.setdefault((session["origin"], session["thread"]),
                            dict(session, machine=session["origin"], phase="working"))
    phrases = {"needs": "is waiting for input", "working": "has an open turn", "finished": "finished a turn"}
    priority = {phase: i for i, phase in enumerate(phrases)}
    ordered = sorted(rows.values(), key=lambda r: (priority[r["phase"]], -r["at"], r["origin"], r["thread"]))
    if not ordered:
        return "I have no recent thread activity to report."
    sentences = []
    for row in ordered[:3]:
        agent = row["agent"] or "An agent"
        agent = {"codex": "Codex", "claude": "Claude", "claudeagent": "Claude"}.get(agent.casefold(), agent)
        name = row["title"][:48].strip()
        sentence = f"{agent[:24]} on {row['machine'][:36]} {phrases[row['phase']]}"
        sentences.append(sentence + (f" in {name.rstrip('.')}." if name else "."))
    if len(ordered) > 3:
        extra = len(ordered) - 3
        sentences.append(f"{extra} other {'thread has' if extra == 1 else 'threads have'} updates.")
    return "".join(c if c.isprintable() else " " for c in " ".join(sentences))


def is_team_query(text):
    import talkback

    words = " ".join(talkback.words(talkback.WAKE.sub("", text, count=1)))
    return words in ("what s everyone working on", "what is everyone working on", "whats everyone working on",
                     "what are my agents working on", "what are my agents doing")


def local_command(hub, text, allow=True, *, origin=None, global_talk=False):
    from policy_hub import command_name

    command = "team_status" if global_talk and is_team_query(text) else command_name(text)
    if not command:
        return None
    result = dict(transcript=text, address="", message="", verdict="speech_command", risky=False,
                  candidates=[], sessions=[], echo=None, command=command, status="confirmation_required")
    with hub.lock:
        if command == "team_status":
            if allow:
                from policy_hub import say

                state = hub.snapshot(False)
                result["statusText"] = team_status(hub, origin)
                # Preserve the summary's scope on line and replay surfaces. A global
                # report spans origins and cannot belong to any one scoped desktop.
                event = dict(say(result["statusText"]), _origin=origin, priority="routine")
                settings = hub.policy.settings()
                decision = hub.policy.decision(settings, state, event)
                result["status"] = "unavailable"
                if decision["targets"]:
                    if policy.active(settings):
                        hub.policy.dispatch(event, state, settings, decision)
                    else:
                        # Ordinary v1 speech follows the selected speaker, including
                        # on restricted SSH brokers with policy envelopes disabled.
                        store.append_event(hub.root, event)
                    result["status"] = "ok"
        else:
            if not hub.policy.settings()["replay"]:
                return None
            if allow:
                result["status"] = hub.policy.replay(command, hub.snapshot(False), origin=origin)
    return result


def arguments(commands):
    rules = commands.add_parser("rules", help="manage the hub's speech routing rules")
    action = rules.add_subparsers(dest="action", required=True)
    action.add_parser("list")
    action.add_parser("add").add_argument("value", help="rule as a JSON object")
    action.add_parser("remove").add_argument("value", metavar="ID")
    action.add_parser("test").add_argument("value", help="sample speech event as a JSON object")
    commands.add_parser("repeat", help="repeat the last line played")
    commands.add_parser("say-more", help="read the omitted portion of the last reply")
    updates = commands.add_parser("key-updates", help="choose a hub thread for spoken progress")
    choices = updates.add_subparsers(dest="action", required=True)
    choices.add_parser("status", help="show the followed thread and recently reported thread IDs")
    follow = choices.add_parser("follow", help="hear key updates for this exact thread")
    follow.add_argument("origin", metavar="ORIGIN")
    follow.add_argument("thread", metavar="THREAD")
    choices.add_parser("off", help="return to results only")


def execute(root, action, value=None):
    """Shared between local and SSH CLI operations. No app token is needed over SSH."""
    if action == "list":
        return policy.load(root)["rules"]
    if action == "key-updates-status":
        from inbox import read_snapshot

        recent = {}
        for path in (root / "thread-registry").glob("*.json"):
            if not store.ID.fullmatch(path.stem):
                continue
            try:
                threads, _, _ = read_snapshot(path, path.stem, include_milestones=False)
            except (OSError, ValueError):
                continue
            recent.update(threads)
        rows = sorted(recent.values(), key=lambda r: (-r["at"], r["origin"], r["thread"]))
        return dict(following=policy.load_key_updates(root), recent_threads=[
            {k: row[k] for k in ("origin", "thread", "title", "agent")} for row in rows[:40]])
    if action in ("key-updates-follow", "key-updates-off"):
        selected = value if action == "key-updates-follow" else None
        return dict(following=policy.set_key_updates(root, selected))
    if action in ("add", "remove"):
        return policy.edit_rules(root, action, value)["rules"]
    if action == "test":
        if not isinstance(value, dict):
            raise ValueError("expected a sample speech event object")
        return policy.route(policy.load(root), store.inspect(root), value)
    if action in ("repeat", "more"):
        if not policy.load(root)["replay"]:
            raise ValueError("speech replay is disabled")
        store.append_event(root, dict(hook_event_name="PolicyCommand", command=action))
        return {"queued": True}
    raise ValueError("unknown speech policy action")


def cli(args, routing):
    if routing.error:
        raise ValueError(routing.error)
    if args.cmd == "key-updates":
        action = "key-updates-" + args.action
        value = {"origin": args.origin, "thread": args.thread} if args.action == "follow" else None
    else:
        action = args.action if args.cmd == "rules" else ("repeat" if args.cmd == "repeat" else "more")
        raw = getattr(args, "value", None)
        value = json.loads(raw) if action in ("add", "test") else raw
    if routing.host:
        from relay_client import require_owner
        require_owner(routing)
        from hook.remote_relay import SSH

        # As with the existing device CLI, send the checked-out implementation over SSH.
        # Never interpolate the rule body into a remote shell command.
        directory = Path(__file__).resolve().parent
        source = "import sys, types\nfrom pathlib import Path\nimport json\n"
        modules = ["hub_store", "speech_policy", "policy_commands"]
        if action == "key-updates-status":
            modules.insert(1, "inbox")
        for name in modules:
            module = (directory / (name + ".py")).read_text(encoding="utf-8-sig")
            source += (f"m = types.ModuleType({name!r}); sys.modules[{name!r}] = m\n"
                       f"exec(compile({module!r}, {name!r}, 'exec'), m.__dict__)\n")
        source += """
try:
    value = m.execute(Path.home() / sys.argv[1], *json.loads(sys.argv[3]))
    print(json.dumps(value))
except (OSError, ValueError) as exc:
    sys.exit(str(exc))
"""
        command = store.remote_command(routing.directory, "speech-policy", json.dumps([action, value]))
        return subprocess.run([*SSH, routing.host, command], input=source.encode("utf8"), timeout=20).returncode
    root = Path.home() / routing.directory
    store.initialize(root)
    print(json.dumps(execute(root, action, value)))
    return 0
