import json
from pathlib import Path
import sys

NAME = "OpenCode"
HEAR = "OpenCode V2 completed assistant text parts"
FILENAME = "plugins/hearwire.js"
READY_DETAILS = {"detail": "Plugin installed for OpenCode V2. For older releases, use hearwire run opencode."}
SHUTDOWN_COMMENT = b"        // Keep the child referenced so graceful shutdown lets it finish forwarding the reply.\n"


def directory(home, env):
    return Path(env.get("OPENCODE_CONFIG_DIR") or Path(env.get("XDG_CONFIG_HOME") or home / ".config") / "opencode")


def command(root):
    return [sys.executable, str(root / "hook" / "agent_voice.py"), "opencode"]


def description(root):
    return "subscribe to completed assistant text parts and send them to " + json.dumps(command(root))


def contents(root, before):
    template = (root / "hook" / "opencode.js").read_text(encoding="utf8")
    expected = template.replace("/* HEARWIRE_ARGV */ []", json.dumps(command(root))).encode("utf8")
    previous = expected.replace(SHUTDOWN_COMMENT, b"        child.unref();\n", 1)
    if before is not None and before not in (expected, previous):
        raise ValueError("Existing plugin differs. Review it manually.")
    return expected
