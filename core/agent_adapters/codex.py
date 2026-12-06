import hashlib
import json
from pathlib import Path
import tomllib

from install_user import AGENTS

NAME = "Codex"
HEAR = "Codex hooks after user review in /hooks"
FILENAME, SCRIPT, EVENTS = AGENTS["codex"]


def directory(home, env):
    return Path(env.get("CODEX_HOME") or home / ".codex")


def hook_status(path, raw, command, read):
    """Read user-level approval for the declarations that Hearwire installs."""
    config = tomllib.loads((read(path.with_name("config.toml")) or b"").decode("utf-8-sig"))
    features = config.get("features", {})
    if features.get("hooks", features.get("codex_hooks")) is False:
        return "disabled", "Review [features].hooks in Codex config.toml, then open /hooks."
    states = config.get("hooks", {}).get("state", {})
    definitions = json.loads(raw)["hooks"]
    for event, event_key in (("Stop", "stop"), ("PermissionRequest", "permission_request")):
        for group_idx, group in enumerate(definitions[event]):
            for index, handler in enumerate(group["hooks"]):
                if handler.get("command") != command or handler.get("type") != "command":
                    continue
                key = f"{path}:{event_key}:{group_idx}:{index}"
                saved = states.get(key, {})
                if saved.get("enabled") is False:
                    return "disabled", "Review the disabled Hearwire hook in Codex /hooks."
                # Current Codex fingerprints normalized declarations as sorted JSON.
                normalized = dict(handler, **{"async": handler.get("async", False)})
                identity = dict(event_name=event_key, hooks=[normalized])
                if event == "PermissionRequest" and group.get("matcher") is not None:
                    identity["matcher"] = group["matcher"]
                packed = json.dumps(identity, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
                if saved.get("trusted_hash") != "sha256:" + hashlib.sha256(packed).hexdigest():
                    return "review", "In Codex, open /hooks and review and trust the Hearwire hooks."
    return "trusted", "Codex user hook trust matches the installed declarations."
