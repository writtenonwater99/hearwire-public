"""CLI entry points for discovery, setup, terminal sessions and updates."""
import argparse
import sys

import t3_adapter


COMMANDS = ("agents", "run", "update")


def arguments(commands):
    agents = commands.add_parser("agents", help="Find agents and review hook setup")
    setup = agents.add_subparsers(dest="action").add_parser("setup", help="Review and install an agent hook")
    setup.add_argument("name", help="Agent id from hearwire agents")
    run = commands.add_parser("run", help="Run an agent in a Hearwire terminal")
    run.add_argument("command", nargs=argparse.REMAINDER)
    update = commands.add_parser("update", help="Fast-forward this checkout from its Git upstream")
    update.add_argument("--check", action="store_true",
                        help="Only report whether hearwire.com publishes a newer release; "
                             "changes nothing and never runs Git")


def _setup(entries, name):
    from agent_adapters import setup

    entry = next((item for item in entries if name.casefold() == item["id"].casefold()), None)
    if not entry:
        raise ValueError("agent was not found; run hearwire agents to see available ids")
    plan = entry.get("setup")
    if entry["state"] != "needs setup" or not plan:
        print(f"{entry['name']} [{entry['id']}] — {entry['state']}")
        if entry.get("detail"):
            print(entry["detail"])
        return 0 if entry["state"] == "ready" else 1
    print(f"Changes for {entry['name']}:")
    for change in plan["changes"]:
        print(f"  {change}")
    if not sys.stdin.isatty():
        raise ValueError("run this command in a terminal to review and approve these changes")
    try:
        approved = input("Apply these changes? [y/N] ").strip().casefold() in {"y", "yes"}
    except EOFError:
        approved = False
    if not approved:
        print("Setup cancelled.")
        return 0
    result = setup(entry["id"], plan["revision"])
    print(f"{result['name']} — {result['state']}")
    if result.get("detail"):
        print(result["detail"])
    return 0


def cli(args, root, routing):
    if args.cmd == "run":
        from terminal_wrapper import run

        command = args.command[1:] if args.command[:1] == ["--"] else args.command
        if not command:
            raise ValueError("usage: hearwire run <command> [arguments ...]")
        return run(command)
    if args.cmd == "update" and getattr(args, "check", False):
        from app_updates import cli_check

        return cli_check()
    if args.cmd == "update":
        from hearwire_update import update

        return update(root, routing.settings, remote_hub=routing.host)

    from agent_adapters import discover

    entries = discover()
    t3 = t3_adapter.discover(routing.settings)
    if t3:
        entries.append(t3)
    if args.action == "setup":
        return _setup(entries, args.name)
    if not entries:
        print("No supported agent installations were detected.")
        print("If your tool can emit a finished reply, pipe it to hearwire say --agent NAME. "
              "For an installed Ollama model, use hearwire agent --model MODEL.")
    for entry in entries:
        abilities = " · ".join(f"{label.title()}: {entry['abilities'].get(label) or '—'}"
                               for label in ("hear", "tell", "start"))
        print(f"{entry['name']} [{entry['id']}] — {entry['state']} · {abilities}")
        if entry.get("detail"):
            print(f"  {entry['detail']}")
    return 0
