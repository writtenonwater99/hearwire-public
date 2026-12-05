import json
import sqlite3
import types

import catalog
import talkback


def make_t3(home):
    d = home / "userdata"
    d.mkdir(parents=True)
    con = sqlite3.connect(str(d / "statev2.sqlite"))
    con.execute("CREATE TABLE projection_projects (project_id TEXT, title TEXT, workspace_root TEXT, "
                "deleted_at TEXT, archived_at TEXT, updated_at TEXT)")
    con.executemany("INSERT INTO projection_projects VALUES (?,?,?,?,?,?)", [
        ("p1", "Budget app", "/home/me/work/budget", None, None, "2026-11-20"),
        ("p2", "Old", "/x", "2026-01-01", None, "2026-01-01")])
    con.execute("CREATE TABLE orchestration_v2_projection_threads (provider_instance_id TEXT, payload_json TEXT, "
                "updated_at TEXT, deleted_at TEXT)")
    con.executemany("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?)", [
        ("codex", json.dumps({"modelSelection": {"model": "gpt-6.2-astra"}}), "2099-01-01T00:00:00", None),
        ("claudeAgent", json.dumps({"modelSelection": {"model": "claude-sonnet-5-5"}}), "2099-01-01T00:00:00", None),
        ("grok", json.dumps({"modelSelection": {"model": "grok-build"}}), "2000-01-01T00:00:00", None)])
    con.commit()
    con.close()
    (d / "model-manifest.json").write_text(json.dumps({"manifest": {"providers": {
        "codex": {"models": [{"slug": "gpt-6-luna"}, {"slug": "gpt-6.2-astra"}]},
        "antigravity": {"models": [{"slug": "gemini-4-carbon"}]}}}}))
    (d / "settings.json").write_text(json.dumps({"providerInstances": {
        "antigravity": {"driver": "antigravity", "enabled": True},
        "grok": {"driver": "grok", "enabled": False}}}))


def test_catalog_offers_only_recently_used_agents(tmp_path, monkeypatch):
    make_t3(tmp_path)
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path))
    monkeypatch.setattr(catalog, "ollama_models", lambda: [dict(id="qwen3:8b", name="Qwen3 8B", execution="local")])
    c = catalog.build({"summary": "local", "summary_model": "qwen3:8b"})
    assert [p["id"] for p in c["projects"]] == ["p1"] and c["projects"][0]["hint"] == "budget"
    agents = {a["instance"]: a for a in c["agents"]}
    assert set(agents) == {"codex", "claudeAgent", "antigravity", "local"}   # grok is off; antigravity set up, not run yet
    assert [m["id"] for m in agents["antigravity"]["models"]] == ["gemini-4-carbon"]
    assert agents["local"]["name"] == "Local chat" and agents["local"]["models"][0]["id"] == "qwen3:8b"
    assert [(m["id"], m["recent"]) for m in agents["codex"]["models"]] == [("gpt-6.2-astra", True), ("gpt-6-luna", False)]
    assert agents["claudeAgent"]["models"][0]["name"] == "Sonnet 5.5"
    assert c["summary"] == dict(mode="local", model="qwen3:8b", local_models=["qwen3:8b"]) and c["t3"]
    assert c["rev"] == catalog.build({"summary": "local", "summary_model": "qwen3:8b"})["rev"]


def test_no_t3_is_not_an_error(tmp_path, monkeypatch):
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path / "none"))
    monkeypatch.setattr(catalog, "ollama_models", lambda: [])
    c = catalog.build({})
    assert c["projects"] == [] and c["agents"] == [] and not c["t3"] and c["summary"]["mode"] == "off"


def test_pretty_names():
    assert catalog.pretty("claude-opus-5-5") == "Opus 5.5" and catalog.pretty("claude-fable-5") == "Fable 5"
    assert catalog.pretty("gpt-6.2-astra") == "GPT-6.2 Astra" and catalog.pretty("qwen3:8b") == "Qwen3 8B"


def test_summary_change_keeps_the_rest_of_the_config(tmp_path, monkeypatch):
    path = tmp_path / "config.local.json"
    path.write_text(json.dumps({"hub": "hub-ssh-alias", "device": "laptop"}))
    monkeypatch.setattr(talkback, "CONFIG", path)
    monkeypatch.setattr(catalog, "ollama_models", lambda: [dict(id="llama3.2:3b")])
    assert talkback.apply_summary(dict(mode="local", model="llama3.2:3b")) == (True, dict(mode="local", model="llama3.2:3b"))
    saved = json.loads(path.read_text())
    assert saved["hub"] == "hub-ssh-alias" and saved["summary"] == "local" and saved["summary_url"].startswith("http://127.0.0.1")
    assert talkback.apply_summary(dict(mode="local", model="not-installed"))[0] is False
    assert talkback.apply_summary(dict(mode="invalid"))[0] is False
    assert talkback.apply_summary(dict(mode="off")) == (True, dict(mode="off", model=None))


def test_start_thread_puts_the_message_on_stdin(tmp_path, monkeypatch):
    cli = tmp_path / "t3.exe"
    cli.write_text("")
    monkeypatch.setenv("T3CODE_CLI_PATH", str(cli))
    calls = []
    monkeypatch.setattr(talkback.subprocess, "run", lambda argv, input=None, **k: calls.append((argv, input)) or
                        types.SimpleNamespace(returncode=0, stdout=b'{"threadId":"mcp:abc","status":"started"}\n', stderr=b""))
    msg = 'check "totals" & 100% ^ done'
    assert talkback.start_thread(dict(project="p1", instance="codex", model="gpt-6.2-astra", message=msg)) == \
        (True, dict(thread="mcp:abc"))
    assert calls[0] == ([str(cli), "thread", "start", "p1", "-", "--provider", "codex", "--model", "gpt-6.2-astra",
                         "--json"], msg.encode())
    assert talkback.start_thread(dict(project="p1 & calc", instance="codex", model="m", message="x"))[0] is False
    assert talkback.start_thread(dict(project="p1", instance="codex", model="m", message="  "))[0] is False


def test_installed_built_in_agents_show_before_their_first_thread(tmp_path, monkeypatch):
    make_t3(tmp_path)
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path))
    monkeypatch.setattr(catalog, "ollama_models", lambda: [])
    con = sqlite3.connect(str(tmp_path / "userdata" / "statev2.sqlite"))
    con.execute("DELETE FROM orchestration_v2_projection_threads WHERE provider_instance_id = 'codex'")
    con.commit()
    con.close()
    monkeypatch.setattr(catalog, "installed", lambda command: command == "codex")
    agents = {a["instance"]: a for a in catalog.build({})["agents"]}
    assert [m["id"] for m in agents["codex"]["models"]] == ["gpt-6-luna", "gpt-6.2-astra"]
    settings = tmp_path / "userdata" / "settings.json"
    settings.write_text(json.dumps({"providerInstances": {"codex": {"driver": "codex", "enabled": False}}}))
    assert "codex" not in {a["instance"] for a in catalog.build({})["agents"]}     # switched off in T3
    monkeypatch.setattr(catalog, "installed", lambda command: False)
    settings.write_text("{}")
    assert "codex" not in {a["instance"] for a in catalog.build({})["agents"]}     # not installed
