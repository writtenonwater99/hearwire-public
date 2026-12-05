"""Consent-based, surgical user configuration edits for Hearwire MCP."""
import argparse
import json
import os
from pathlib import Path
import re
import sys
import install_paths
from settings_lock import settings_lock
import tomllib


class Conflict(ValueError):
    pass


def _pairs(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise Conflict("Duplicate configuration keys.")
    return obj


DECODER = json.JSONDecoder(object_pairs_hook=_pairs)
# Match strings first, so comment markers inside strings survive.
TOKENS = re.compile(r'"(?:\\.|[^"\\])*"|//[^\r\n]*|/\*[\s\S]*?\*/')
TRAILING = re.compile(r'"(?:\\.|[^"\\])*"|,(?=\s*[}\]])')


def _mask(source):
    def hide(match):
        token = match.group()
        if token.startswith('"'):
            return token
        return re.sub(r'[^\r\n]', ' ', token)
    return TRAILING.sub(hide, TOKENS.sub(hide, source))


def _skip(text, pos):
    while pos < len(text) and text[pos].isspace():
        pos += 1
    return pos


def _members(text, start):
    """Offsets for each immediate member of a validated JSON object."""
    if text[start] != "{":
        raise Conflict("Expected a server configuration object.")
    fields = {}
    pos = _skip(text, start + 1)
    while text[pos] != "}":
        key, end = DECODER.raw_decode(text, pos)
        value = _skip(text, _skip(text, end) + 1)
        _, end = DECODER.raw_decode(text, value)
        fields[key] = (pos, value, end)
        pos = _skip(text, end)
        if text[pos] == ",":
            pos = _skip(text, pos + 1)
    return fields


def _json_edit(source, keys, entry, remove):
    text = _mask(source)
    obj = json.loads(text, object_pairs_hook=_pairs)
    pos = _skip(text, 0)
    for index, key in enumerate(keys):
        fields = _members(text, pos)
        if key not in fields:
            if remove:
                return source
            nested = entry
            for child in reversed(keys[index + 1:]):
                nested = {child: nested}
            addition = json.dumps(key) + ": " + json.dumps(nested)
            return source[:pos + 1] + "\n  " + addition + ("," if fields else "") + source[pos + 1:]
        start, pos, end = fields[key]
        obj = obj[key]
    if obj != entry:
        raise Conflict("The hearwire entry belongs to a different configuration.")
    if not remove:
        return source
    if any(not match.group().startswith('"') for match in TOKENS.finditer(source, start, end)):
        raise Conflict("Cannot safely remove an annotated entry.")
    # A final trailing comma may have been masked.
    comments_masked = TOKENS.sub(lambda m: m.group() if m.group().startswith('"')
                                 else ' ' * len(m.group()), source)
    after = _skip(comments_masked, end)
    if comments_masked[after] == ",":
        return source[:start] + source[end:after] + source[after + 1:]
    before = start - 1
    while text[before].isspace():
        before -= 1
    if text[before] == ",":
        return source[:before] + source[before + 1:start] + source[end:]
    return source[:start] + source[end:]


def _toml_edit(source, entry, remove):
    config = tomllib.loads(source)
    servers = config.get("mcp_servers", {})
    if not isinstance(servers, dict):
        raise Conflict("Expected an MCP server table.")
    if "hearwire" not in servers:
        if remove:
            return source
        new = (source + ("\n" if source and not source.endswith("\n") else "")
               + "[mcp_servers.hearwire]\ncommand = " + json.dumps(entry["command"], ensure_ascii=False)
               + '\nargs = ["mcp", "serve"]\n')
        tomllib.loads(new)
        return new
    if servers["hearwire"] != entry:
        raise Conflict("The hearwire entry belongs to a different configuration.")
    if not remove:
        return source
    # Delete only the three simple lines we own. Validate the entire resulting
    # tree before writing, including configs with multiline strings or dotted keys.
    lines = source.splitlines(keepends=True)
    inside = False
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("["):
            inside = stripped == "[mcp_servers.hearwire]"
            if inside:
                lines[index] = ""
        elif inside and re.match(r"^(command|args)\s*=", stripped):
            if "#" in stripped:
                raise Conflict("Cannot safely remove an annotated TOML entry.")
            lines[index] = ""
    new = "".join(lines)
    del servers["hearwire"]
    actual = tomllib.loads(new)
    if not servers and "mcp_servers" not in actual:
        config.pop("mcp_servers", None)
    if actual != config:
        raise Conflict("Cannot safely remove this TOML representation.")
    return new


def _path(agent):
    home = Path.home()
    if agent == "claude":
        return home / ".claude.json"
    if agent == "cursor":
        return home / ".cursor" / "mcp.json"
    if agent == "codex":
        return Path(os.getenv("CODEX_HOME", home / ".codex")) / "config.toml"
    directory = Path(os.getenv("XDG_CONFIG_HOME", home / ".config")) / "opencode"
    candidates = [directory / name for name in ("opencode.json", "opencode.jsonc")]
    existing = [path for path in candidates if install_paths.inspect(path)]
    if len(existing) > 1:
        raise Conflict("Ambiguous OpenCode configuration.")
    return existing[0] if existing else candidates[0]


def _read(path):
    try:
        with install_paths.read(path) as stream:
            data = stream.read(8 * 1024 * 1024 + 1)
    except FileNotFoundError:
        return None
    if len(data) > 8 * 1024 * 1024:
        raise Conflict("Configuration exceeds size limit.")
    return data


def _commit(path, before, after):
    install_paths.make_directory(path.parent)
    # Serialize concurrent Hearwire installs. Recheck the observed file after
    # acquiring the lock to detect edits since the diff.
    with settings_lock(path):
        _replace(path, before, after)


def _replace(path, before, after):
    with install_paths.staged_file(path, replace=before is not None) as stream:
        stream.write(after)
        stream.flush()
        os.fsync(stream.fileno())
        if _read(path) != before:
            raise Conflict("Configuration changed. Preview the edit again.")


def cli(argv, executable, *, prefix_args=()):
    parser = argparse.ArgumentParser(prog="hearwire mcp install")
    clients = ("claude", "codex", "cursor", "opencode")
    parser.add_argument("client", nargs="?", choices=clients)
    parser.add_argument("--agent", choices=clients)
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--uninstall", action="store_true")
    args = parser.parse_args(argv)
    if bool(args.client) == bool(args.agent):
        parser.error("Specify one client, positionally or with --agent.")
    args.agent = args.agent or args.client
    try:
        if not Path(executable).is_absolute():
            raise Conflict("An absolute Hearwire executable is required.")
        path = _path(args.agent)
        before = _read(path)
        is_toml = args.agent == "codex"
        source = before.decode("utf-8-sig") if before is not None else ("" if is_toml else "{}\n")
        serve_args = [*prefix_args, "mcp", "serve"]
        entry = {"command": str(executable), "args": serve_args}
        keys = ["mcpServers", "hearwire"]
        if args.agent == "claude":
            entry["type"] = "stdio"
        if is_toml:
            keys = ["mcp_servers", "hearwire"]
            new = _toml_edit(source, entry, args.uninstall)
        else:
            if args.agent == "claude":
                json.loads(source, object_pairs_hook=_pairs)
            if args.agent == "opencode":
                entry = {"type": "local", "command": [str(executable), *serve_args]}
                config = json.loads(_mask(source), object_pairs_hook=_pairs)
                if not isinstance(config, dict) or not isinstance(config.get("mcp", {}), dict):
                    raise Conflict("Unrecognized OpenCode configuration.")
                keys = ["mcp", "hearwire"]
                if "servers" in config.get("mcp", {}):
                    group = config["mcp"]
                    if (set(group) != {"servers"} or not isinstance(group["servers"], dict)
                            or any(not isinstance(v, dict) for v in group["servers"].values())):
                        raise Conflict("Ambiguous OpenCode servers entry.")
                    keys.insert(1, "servers")
            new = _json_edit(source, keys, entry, args.uninstall)
            json.loads(_mask(new), object_pairs_hook=_pairs)
        if source == new:
            print("No change.")
            return 0
        print(("- " if args.uninstall else "+ ") + ".".join(keys) + " = " + json.dumps(entry))
        consent = args.yes
        if not args.dry_run and not consent and sys.stdin.isatty():
            try:
                consent = input("Apply this edit? Type yes to confirm: ").strip().casefold() == "yes"
            except EOFError:
                consent = False
        if consent and not args.dry_run:
            encoding = "utf-8-sig" if before and before.startswith(b"\xef\xbb\xbf") else "utf-8"
            _commit(path, before, new.encode(encoding))
        else:
            print("Preview only. Apply with --yes.")
        return 0
    except (Conflict, install_paths.Problem) as exc:
        print(str(exc), file=sys.stderr)
    except (OSError, ValueError, TypeError, RecursionError, IndexError):
        print("Cannot safely read or edit this configuration.", file=sys.stderr)
    return 1
