"""Read-only local discovery. setup() applies exactly one externally approved plan."""
import hashlib
from importlib import import_module
import json
import os
from pathlib import Path
from pkgutil import iter_modules
import shutil
import install_paths
from settings_lock import settings_lock

import install_user
ADAPTERS = {name: import_module(f".{name}", __name__)
            for _, name, is_package in iter_modules(__path__) if not is_package and not name.startswith("_")}
ROOT = Path(__file__).resolve().parents[2]
_GEMINI_PLACEHOLDERS = ("$GEMINI_PROJECT_DIR", "$GEMINI_CWD", "$GEMINI_PLANS_DIR", "$GEMINI_SESSION_ID",
                        "$CLAUDE_PROJECT_DIR")


def _path(agent, home, env):
    adapter = ADAPTERS[agent]
    return adapter.directory(home, env) / adapter.FILENAME


def _unique(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise ValueError("Duplicate JSON key. Review the file manually.")
        data[key] = value
    return data


def _command(agent, script):
    if agent == "gemini" and any(
        token in path for token in _GEMINI_PLACEHOLDERS
        for path in (install_user.PY, str(install_user.ROOT / "hook" / script))
    ):
        raise install_user.HookPathProblem("Gemini CLI expands hook placeholders before running the shell. "
                                           "Use a checkout and Python path without those placeholders.")
    return install_user.hook_command(script, shell={"claude": "bash", "codex": "codex", "gemini": "powershell"}[agent])


def _json_hooks(agent, adapter, before):
    data = {} if before is None else json.loads(before.decode("utf-8-sig"), object_pairs_hook=_unique)
    if not isinstance(data, dict) or data.get("disableAllHooks") or data.get("hooksConfig", {}).get("enabled") is False:
        raise ValueError("Review disabled hooks or invalid settings.")
    hooks = data.setdefault("hooks", {})
    changed = False
    command = _command(agent, adapter.SCRIPT)
    default_timeout = 10000 if agent == "gemini" else 10
    for event, options in adapter.EVENTS.items():
        handler = dict(type="command", command=command, timeout=options.get("timeout", default_timeout))
        if install_user.WINDOWS and agent == "claude":
            handler["shell"] = "bash"
        legacy = {key: value for key, value in handler.items() if key != "shell"}
        if options.get("async"):
            handler["async"] = True
        known_handlers = (handler, legacy)
        if "timeout" in options:
            known_handlers += (dict(handler, timeout=default_timeout),)
        group = {key: value for key, value in options.items() if key not in ("async", "timeout")}
        groups = hooks.setdefault(event, [])
        if not isinstance(groups, list):
            raise ValueError("Unexpected hook groups.")
        present = False
        for existing in groups[:]:
            entries = existing["hooks"]
            if not isinstance(entries, list):
                raise ValueError("Unexpected hook entries.")
            for index, entry in enumerate(entries):
                cmd = entry.get("command", "")
                matching_group = all(existing.get(k) == v for k, v in group.items()) and (
                    existing.get("matcher") in (None, "", "*", group.get("matcher"))
                )
                if matching_group and entry == handler:
                    present = True
                elif (matching_group and agent in ("claude", "codex")
                      and install_user._ours(entry, adapter.SCRIPT)
                      and dict(entry, command=command) in known_handlers):
                    entries[index] = handler
                    present = changed = True
                elif (agent == "claude" and event in install_user.CLAUDE_COMPLETION_EVENTS
                      and existing.get("matcher") in (None, "", "*")
                      and install_user._ours(entry, adapter.SCRIPT) and dict(entry, command=command) == handler):
                    # Move only the old Hearwire handler into its narrower group.
                    # Leave any other commands' original matcher in force.
                    entries.pop(index)
                    if not entries:
                        groups.remove(existing)
                    changed = True
                    break
                elif (adapter.SCRIPT in str(cmd) and "/hook/" in str(cmd).replace(chr(92), "/")
                      or install_user._hook_script(entry).endswith("/hook/" + adapter.SCRIPT)):
                    raise ValueError("Conflicting hook command. Review the existing Hearwire entry.")
        if not present:
            groups.append(dict(group, hooks=[handler]))
            changed = True
    return ((json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode() if changed else before)


def _read(path):
    if not path.is_absolute():
        raise ValueError("Expected an absolute settings path to a regular file.")
    try:
        with install_paths.read(path) as stream:
            data = stream.read(4 * 1024 * 1024 + 1)
    except FileNotFoundError:
        return None
    if len(data) > 4 * 1024 * 1024:
        raise ValueError("Settings file exceeds the inspection limit.")
    return data


def _inspect(agent, path):
    adapter = ADAPTERS[agent]
    abilities = dict(hear=adapter.HEAR, tell="stage a draft in a wrapped terminal", start="hearwire run " + agent)
    entry = dict(id=agent, name=adapter.NAME, abilities=abilities, state="needs setup", setup=None)
    try:
        before = _read(path)
        if not Path(install_user.PY).is_file():
            raise ValueError("The hook's Python executable is missing.")
        if hasattr(adapter, "EVENTS"):
            if not (ROOT / "hook" / adapter.SCRIPT).is_file():
                raise ValueError("The checkout hook script is missing.")
            after = _json_hooks(agent, adapter, before)
        else:
            if not (ROOT / "hook/agent_voice.py").is_file():
                raise ValueError("The checkout hook script is missing.")
            after = adapter.contents(ROOT, before)
        if after == before:
            if hasattr(adapter, "hook_status"):
                entry["trust"], entry["detail"] = adapter.hook_status(
                    path, before, _command(agent, adapter.SCRIPT), _read)
                if entry["trust"] == "trusted":
                    entry["state"] = "ready"
            else:
                entry["state"] = "ready"
                entry.update(getattr(adapter, "READY_DETAILS", {}))
        else:
            digest = hashlib.sha256()
            for part in (agent.encode(), str(path).encode(), b"new" if before is None else b"existing", before or b"", after):
                digest.update(len(part).to_bytes(8, "big") + part)
            script = getattr(adapter, "SCRIPT", "agent_voice.py")
            digest.update((ROOT / "hook" / script).read_bytes())
            description = ("Back up and merge hooks into " if before is not None else "Create ") + str(path)
            if hasattr(adapter, "EVENTS"):
                description += " (" + ", ".join(adapter.EVENTS) + " -> " + _command(agent, adapter.SCRIPT) + ")"
            elif hasattr(adapter, "description"):
                description += " (" + adapter.description(ROOT) + ")"
            else:
                description += " (" + adapter.HEAR + ")"
            entry["setup"] = dict(changes=[description], revision=digest.hexdigest())
        return entry, before, after
    except install_user.HookPathProblem as exc:
        entry["detail"] = f"{adapter.NAME} setup skipped. {exc} Use hearwire run {agent} for manual speech."
        return entry, None, None
    except (ValueError, OSError, AttributeError, KeyError, TypeError, RecursionError):
        entry["detail"] = f"Review the hook script and settings at {path}. Use hearwire run {agent} for manual speech."
        return entry, None, None


def _context(home):
    if home is None:
        home = os.environ.get("HEARWIRE_DISCOVERY_HOME")
    return (Path.home(), os.environ) if home is None else (Path(home), {})


def _executable(agent, home, env):
    found = shutil.which(agent)
    if found:
        return found
    folders = [home / ".local/bin", home / ".claude/local", home / ".npm-global/bin",
               home / ".bun/bin", home / ".opencode/bin", home / "bin"]
    if env is os.environ and os.name != "nt":
        folders += [Path("/opt/homebrew/bin"), Path("/usr/local/bin")]
    names = [agent]
    if os.name == "nt":
        folders += [Path(env.get("APPDATA") or home / "AppData/Roaming") / "npm",
                    Path(env.get("LOCALAPPDATA") or home / "AppData/Local") / "Microsoft/WinGet/Links"]
        names = [agent + suffix for suffix in (".exe", ".cmd", ".bat", "")]
    for folder in folders:
        for name in names:
            path = folder / name
            if path.is_file() and os.access(path, os.X_OK):
                return str(path)
    return None


def _detected(adapter, home, env, path, executable):
    return bool(executable or path.exists() or
                (getattr(adapter, "DETECT_DIRECTORY", True) and adapter.directory(home, env).is_dir()))


def _entry(agent, path, executable):
    entry = _inspect(agent, path)[0]
    if not executable:
        entry["abilities"].update(tell=None, start=None)
        entry["detail"] = ("Found configuration only. The CLI executable was not detected. "
                           + entry.get("detail", "")).rstrip()
    elif Path(executable).suffix.lower() in {".cmd", ".bat"}:
        entry["abilities"]["start"] = "local wrapper with an explicit command interpreter"
    return entry


def discover(*, home=None):
    home, env = _context(home)
    entries = []
    for agent, adapter in ADAPTERS.items():
        path = _path(agent, home, env)
        executable = _executable(agent, home, env)
        if _detected(adapter, home, env, path, executable):
            entries.append(_entry(agent, path, executable))
    apps = [
        ("cursor", "Cursor", "Cursor.app", [home / ".cursor", home / "Applications/Cursor.app",
                              home / "AppData/Local/Programs/cursor/Cursor.exe"],
         "No automatic desktop reply hook. To let the agent speak explicitly, review hearwire mcp install cursor."),
        ("claude-desktop", "Claude Desktop chat", "Claude.app", [home / "Library/Application Support/Claude",
                                              home / "AppData/Roaming/Claude", home / "Applications/Claude.app"],
         "Chat has no automatic reply hook. For a local session in the Code tab, check the Claude Code hooks "
         "and test a reply in that session. Remote sessions need integration on their host."),
    ]
    for agent, name, bundle, paths, detail in apps:
        if (env is os.environ and os.sys.platform == "darwin" and (Path("/Applications") / bundle).is_dir()
                or any(path.exists() for path in paths) or agent == "cursor" and shutil.which("cursor")):
            entries.append(dict(id=agent, name=name, state="unsupported", abilities=dict(hear=None, tell=None, start=None),
                                detail=detail, setup=None))
    return entries


def setup(agent_id, revision, *, home=None):
    """The caller must obtain consent for the changes returned by discover()."""
    home, env = _context(home)
    if not isinstance(agent_id, str) or agent_id not in ADAPTERS:
        raise ValueError("Unknown or unsupported adapter.")
    path = _path(agent_id, home, env)
    def reviewed():
        entry, before, after = _inspect(agent_id, path)
        plan = entry["setup"]
        if (not _detected(ADAPTERS[agent_id], home, env, path, _executable(agent_id, home, env))
                or not plan or plan["revision"] != revision):
            raise ValueError("Setup plan changed. Discover and review again.")
        return before, after

    reviewed()
    install_paths.make_directory(path.parent)
    with settings_lock(path):
        before, after = reviewed()
        with install_paths.staged_file(path, replace=before is not None) as stream:
            stream.write(after)
            if _read(path) != before:
                raise ValueError("Settings changed. Discover and review again.")
            if before is not None:
                install_user.backup_settings(path)
                if _read(path) != before:
                    raise ValueError("Settings changed. Discover and review again.")
    return _entry(agent_id, path, _executable(agent_id, home, env))


def health(*, home=None):
    for entry in discover(home=home):
        status = {"ready": "ok", "unsupported": "skip", "needs setup": "warn"}[entry["state"]]
        if entry["setup"]:
            fix = dict(kind="command", commands=["hearwire agents setup " + entry["id"]],
                       needs=["user_click"], explain="Review the change and approve it in your terminal.")
        elif status == "warn":
            fix = dict(kind="ask_user", commands=[], needs=["user_click"],
                       explain=entry.get("detail", "Review the hook settings."))
        else:
            fix = dict(kind="none", commands=[], needs=[], explain="")
        yield dict(id="agent." + entry["id"], status=status, summary=entry["name"] + " integration",
                   detail=entry.get("detail", entry["state"]), fix=fix)
