"""CLI entry point kept separate from the hook and speech command."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import uuid


def _provider_command(executable, provider, binding_path, resume, *, thread_cards=False):
    from mcp_server import MANAGED_CARD_TOOLS
    # Pass a binding exclusively to this MCP server. The provider may start other
    # MCP servers or child processes; none needs an inherited binding variable.
    server = {"command": sys.executable, "args": [str((Path(__file__).resolve().parents[1] / "hearwire.py")),
                                                  "mcp", "serve", "--binding", str(binding_path)]}
    # A fresh name also keeps another server's remembered tool decisions separate.
    name = "hearwire_" + binding_path.stem.removeprefix("session-")[-12:]
    cards = MANAGED_CARD_TOOLS if thread_cards else ()
    if provider == "claude":
        config = json.dumps({"mcpServers": {name: server}}, ensure_ascii=False)
        allowed = ["--allowedTools", ",".join(f"mcp__{name}__{tool}" for tool in cards)] if cards else []
        return [executable, "--mcp-config", config, *allowed] + (["--resume", resume] if resume else [])
    prefix = f"mcp_servers.{name}."
    command = [executable, "--no-daemon", "-c", prefix + "command=" + json.dumps(server["command"], ensure_ascii=False),
               "-c", prefix + "args=" + json.dumps(server["args"], ensure_ascii=False)]
    for tool in cards:
        command.extend(["-c", prefix + f'tools.{tool}.approval_mode="approve"'])
    if cards:
        command.extend(["-c", prefix + "tool_timeout_sec=290"])
    return command + (["resume", resume] if resume else [])


def _launch(argv):
    parser = argparse.ArgumentParser(prog="hearwire mcp launch",
        description="Open one standalone agent with a private Hearwire conversation on an enrolled origin.")
    parser.add_argument("provider", choices=("codex", "claude"))
    parser.add_argument("--title", required=True, help="Name to show on the phone")
    parser.add_argument("--artifacts", required=True, type=Path, help="Absolute directory of images available to share")
    parser.add_argument("--resume", type=uuid.UUID, metavar="UUID",
                        help="Resume this native provider session with a fresh phone conversation")
    args = parser.parse_args(argv)
    # Batch wrappers invoke cmd.exe and reinterpret paths as shell text. The
    # official native Windows binaries accept the argument vector directly.
    executable = shutil.which(args.provider + (".exe" if os.name == "nt" else ""))
    if not executable:
        parser.exit(1, f"Cannot find the {args.provider} executable on PATH.\n")
    from mcp_backend import create_binding
    from conversation_grants import selected

    try:
        path = create_binding(args.title, args.provider, args.artifacts, selected(Path.home() / ".hearwire" / "mcp-relay.json"),
                              conversation_only=True)
    except (KeyError, OSError, TypeError, ValueError):
        parser.exit(1, "Check the private origin relay enrollment, session name, and absolute artifacts directory.\n")
    env = os.environ.copy()
    env.pop("HEARWIRE_MCP_BINDING", None)
    try:
        command = _provider_command(executable, args.provider, path, str(args.resume) if args.resume else None)
        if args.resume:
            print("Continuing the native session in a new Hearwire conversation. Previous phone drafts stay in their original conversation.",
                  file=sys.stderr)
        return subprocess.run(command, env=env).returncode
    except OSError:
        parser.exit(1, f"Could not start {args.provider}.\n")
    finally:
        path.unlink(missing_ok=True)


def cli(argv):
    if argv and argv[0] == "enrollment":
        from conversation_grants import cli as enrollment
        return enrollment(argv[1:])
    if argv and argv[0] == "host":
        from managed_host import cli as host
        return host(argv[1:])
    if argv and argv[0] == "launch":
        return _launch(argv[1:])
    if argv and argv[0] == "bind":
        parser = argparse.ArgumentParser(prog="hearwire mcp bind",
            description="Create an eight-hour binding for one agent session on this enrolled origin.")
        parser.add_argument("--title", required=True)
        parser.add_argument("--agent", required=True)
        parser.add_argument("--artifacts", required=True, type=Path, help="Existing directory of images explicitly shared with this session")
        parser.add_argument("--conversation-only", action="store_true",
                            help="Bind an ordinary conversation using the dedicated conversation enrollment")
        args = parser.parse_args(argv[1:])
        from mcp_backend import create_binding

        try:
            credentials = Path.home() / ".hearwire" / "mcp-relay.json"
            if args.conversation_only:
                from conversation_grants import LOCAL
                credentials = credentials.with_name(LOCAL)
            path = create_binding(args.title, args.agent, args.artifacts, credentials,
                                  conversation_only=args.conversation_only)
        except (KeyError, OSError, TypeError, ValueError):
            parser.exit(1, "Check the private origin relay enrollment, session name, and absolute artifacts directory.\n")
        print(path)
        print("For this agent session only, start hearwire mcp serve --binding with the printed path.", file=sys.stderr)
        return 0
    if argv and argv[0] == "install":
        from mcp_install import cli as install

        invoked = Path(sys.argv[0])
        if sys.platform == "win32" and invoked.name.lower() == "hearwire.py" and invoked.is_file():
            return install(argv[1:], str(Path(sys.executable).resolve()), prefix_args=("-B", str(invoked.resolve())))
        executable = invoked if invoked.name.lower() in {"hearwire", "hearwire.exe"} else shutil.which("hearwire")
        if not executable:
            print("Run mcp install using the installed hearwire executable.", file=sys.stderr)
            return 1
        return install(argv[1:], str(Path(executable).resolve()))
    parser = argparse.ArgumentParser(prog="hearwire mcp",
        epilog="Use enrollment --help for private conversation access, host --help for phone-driven conversations, launch --help for a provider terminal, or bind --help for another MCP client.")
    parser.add_argument("command", nargs="?", default="serve", choices=["serve"])
    parser.add_argument("--binding", default=os.environ.get("HEARWIRE_MCP_BINDING"))
    args = parser.parse_args(argv)
    from mcp_backend import load
    from mcp_server import serve

    backend = load(args.binding, Path.home() / ".hearwire" / "mcp-relay.json")
    serve(backend, sys.stdin.buffer, sys.stdout.buffer)
    return 0
