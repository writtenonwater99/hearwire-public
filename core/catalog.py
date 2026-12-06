"""What this machine can start: T3 projects, agents and models, local Ollama models, and the
long-reply summary setting. Stdlib only. Read-only on T3 (alpha: any failure becomes an issue,
never an exception), loopback-only for Ollama, and nothing here leaves the user's own network.

    catalog.build(settings) -> {"projects": [...], "agents": [...], "summary": {...}, "issues": [...]}
"""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import time
from summary_backend import local_model, local_request

import t3_adapter

SLUG = t3_adapter.SLUG
PRETTY = [(re.compile(r"^claude-(opus|sonnet|haiku|fable)-(\d+)-(\d+)$"), lambda m: f"{m[1].title()} {m[2]}.{m[3]}"),
          (re.compile(r"^claude-(opus|sonnet|haiku|fable)-(\d+)$"), lambda m: f"{m[1].title()} {m[2]}"),
          (re.compile(r"^gpt-(\d+(?:\.\d+)?)-(\w+)$"), lambda m: f"GPT-{m[1]} {m[2].title()}")]


def agent_ids(data):
    """The identity fields in a machine catalog, excluding display and model names."""
    remote = data.get("t3Remote")
    models = remote.get("models") if isinstance(remote, dict) else None
    for rows, field in ((data.get("found"), "id"), (data.get("agents"), "instance"), (models, "instance")):
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict) and isinstance(row.get(field), str):
                    yield row[field]


def pretty(model):
    for pattern, fn in PRETTY:
        m = pattern.match(model)
        if m:
            return fn(m)
    if ":" in model:                                   # ollama tag: qwen3:8b -> Qwen3 8B
        name, tag = model.split(":", 1)
        return f"{name[:1].upper()}{name[1:]} {tag.upper()}"
    return model


def installed(command):
    """Is this CLI on PATH or in a usual install folder? Services (launchd, Task Scheduler) often run
    with a short PATH, so look where installers put it too."""
    if shutil.which(command):
        return True
    home = Path.home()
    folders = [home / ".local" / "bin", home / ".claude" / "local", home / ".npm-global" / "bin",
               home / ".bun" / "bin", Path("/opt/homebrew/bin"), Path("/usr/local/bin")]
    if os.name == "nt":
        folders += [Path(os.environ.get("APPDATA", home)) / "npm", home / ".local" / "bin"]
    names = [command + ext for ext in ("", ".exe", ".cmd")] if os.name == "nt" else [command]
    return any((folder / name).is_file() for folder in folders for name in names)


def ollama_models(url="http://127.0.0.1:11434", timeout=2.0):
    """Installed local models, loopback only, no proxies. [] when Ollama is not running."""
    try:
        with local_request(url.rstrip("/") + "/api/tags", timeout=timeout) as response:
            data = json.loads(response.read(1_048_576))
    except (OSError, ValueError):
        return []
    out = []
    for m in data.get("models") or []:
        name = m.get("name") if isinstance(m, dict) else None
        if isinstance(name, str) and SLUG.fullmatch(name) and local_model(name):
            out.append(dict(id=name, name=pretty(name), execution="local", accelerator=None,
                            size=m.get("size") if isinstance(m.get("size"), int) else None))
    return out


def build(settings):
    issues = []
    projects, agents = t3_adapter.catalog(issues, installed=installed, pretty=pretty)
    t3_projects = bool(projects)
    local = [] if settings.get("catalog_probe_ollama") is False else ollama_models()
    mode = settings.get("summary") or "off"
    summary = dict(mode=mode, model=settings.get("summary_model") if mode == "local" else None,
                   local_models=[m["id"] for m in local])
    t3 = bool(projects or agents)
    if local:      # Local chat: a plain conversation with an Ollama model (localchat.py), T3 or not
        agents = agents + [dict(runtime="local", instance="local", name="Local chat",
                                models=[dict(id=m["id"], name=m["name"], recent=False, execution="local")
                                        for m in local])]
        if not projects:
            projects = [dict(id="chat", name="Chat", hint="chat")]
    from agent_adapters import discover

    found = discover()
    t3_entry = t3_adapter.discover(settings, t3)
    if t3_entry:
        found.append(t3_entry)
    from wake import grant

    out = dict(found=found, projects=projects, agents=agents, local=local, summary=summary, issues=issues, t3=t3,
               wake_word=grant(Path(__file__).resolve().parents[1]) is not None)
    import t3_remote
    remote = t3_remote.discover([agent for agent in agents if agent["runtime"] == "t3"] if t3_projects else ())
    if remote:
        out["t3Remote"] = remote
        if remote.get("startVia") == "mcp":
            instances = {}
            for model in remote["models"]:
                instance = model["instance"]
                entry = instances.setdefault(instance, dict(instance=instance, runtime="t3",
                                                            name=t3_adapter.NAMES.get(instance, instance), models=[]))
                entry["models"].append(dict(id=model["id"], name=pretty(model["id"]), execution="cloud"))
            out["agents"] = list(instances.values()) + [agent for agent in agents if agent["runtime"] == "local"]
    if t3_entry:
        t3_entry["abilities"]["start"] = remote.get("startVia") if remote else None
    out["rev"] = hashlib.sha256(json.dumps(out, sort_keys=True).encode()).hexdigest()[:12]
    out["observed"] = round(time.time())
    return out
