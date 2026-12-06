from pathlib import Path

from install_user import AGENTS

NAME = "Claude Code"
HEAR = "Claude Code hooks"
FILENAME, SCRIPT, EVENTS = AGENTS["claude"]


def directory(home, env):
    return Path(env.get("CLAUDE_CONFIG_DIR") or home / ".claude")
