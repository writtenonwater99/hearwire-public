import json
import re

from install_user import hook_command

NAME = "Aider"
HEAR = "Readiness notification"
FILENAME = ".aider.conf.yml"
DETECT_DIRECTORY = False


def directory(home, env):
    return home


def command():
    return hook_command("agent_voice.py", shell="cmd") + " aider"


def description(root):
    return "enable notifications and set notifications-command to " + command()


def contents(root, before=None):
    block = ("notifications: true\nnotifications-command: " + json.dumps(command()) + "\n").encode()
    if not before:
        return block
    prefix = before.removesuffix(block)
    if prefix != before and prefix and not prefix.endswith(b"\n"):
        raise ValueError("Review the Aider notification block.")
    for line in prefix.decode("utf-8-sig").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        # Accept ordinary top-level settings only. Do not reinterpret YAML documents,
        # aliases, quoted/multiline values, or an existing notification preference.
        match = re.fullmatch(r"([A-Za-z][A-Za-z0-9_-]*): [A-Za-z0-9./_-]+(?: +#.*)? *", line)
        if not match or match[1].replace("_", "-") in ("notifications", "notifications-command"):
            raise ValueError("Review existing Aider settings.")
    if prefix != before:
        return before
    return before + (b"" if before.endswith(b"\n") else b"\n") + block
