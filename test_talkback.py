import json
import threading
import time
import types

import pytest
from suite_support import WAIT_TIMEOUT, wait_until

import hub_store as store
import talkback

NOW = 1_800_000_000.0


def session(thread, title, agent="claude", origin="laptop", at=NOW - 600, **extra):
    return dict(origin=origin, origin_name={"laptop": "Windows laptop", "mac": "MacBook"}.get(origin, origin),
                thread=thread, title=title, agent=agent, at=at, t3=True, **extra)


SESSIONS = [session("t-1", "budget-app", "codex"), session("t-2", "budget-app", "claude", "mac"),
            session("t-3", "Hearwire site", "claude"), session("t-old", "archive", at=NOW - 13 * 3600)]


@pytest.mark.parametrize("utterance, address, message", [
    ("tell the budget app codex to run the tests", "the budget app codex", "run the tests"),
    ("ask hearwire site to check the links", "hearwire site", "check the links"),
    ("Budget Codex: ship it", "Budget Codex", "ship it"),
    ("tell codex, run the tests", "codex", "run the tests"),
    ("merge it", "", "merge it"),
    ("Hearwire, tell hearwire site to redeploy", "hearwire site", "redeploy"),
])
def test_split(utterance, address, message):
    assert talkback.split(utterance) == (address, message)


def test_route_picks_the_one_session_every_word_matches():
    verdict, found = talkback.route("the budget app codex", SESSIONS, NOW)
    assert verdict == "send" and found[0]["thread"] == "t-1"
    verdict, found = talkback.route("budget on the mac", SESSIONS, NOW)
    assert verdict == "send" and found[0]["thread"] == "t-2"
    assert talkback.route("hearw", SESSIONS, NOW)[1][0]["thread"] == "t-3"    # word prefixes count


def test_route_asks_instead_of_guessing():
    verdict, found = talkback.route("budget", SESSIONS, NOW)
    assert verdict == "tie" and {s["thread"] for s in found} == {"t-1", "t-2"}
    verdict, found = talkback.route("payroll", SESSIONS, NOW)
    assert verdict == "none" and found == []
    assert talkback.route("archive", SESSIONS, NOW)[0] == "none"           # not live any more
    assert talkback.route("", SESSIONS, NOW)[0] == "ask"                   # nobody spoke recently


def test_empty_address_replies_to_the_session_that_just_spoke():
    recent = SESSIONS + [session("t-4", "dashboard", at=NOW - 30)]
    verdict, found = talkback.route("", recent, NOW)
    assert verdict == "send" and found[0]["thread"] == "t-4"


def test_risky_messages_need_confirmation():
    assert talkback.risky("delete the old backups") and talkback.risky("force push it")
    assert talkback.risky("Yes.") and talkback.risky("approve")
    assert not talkback.risky("run the tests") and talkback.risky("yes, but only the unit tests first")
    assert talkback.risky("merge it")


@pytest.mark.parametrize("text", [
    "Can you confirm the change after the tests finish?",
    "Can you uninstall that before the tests start?",
    "Promote it",
    "Promote it unless the new tests finish first",
    "Show the repoρt for 予算",
])
def test_uncertain_or_actionable_text_needs_confirmation(text):
    assert talkback.risky(text)


@pytest.mark.parametrize("control, replacement", [
    ("\u2028", " "), ("\u2029", " "), ("\x85", " "), ("\x9f", ""), ("\ud800", ""),
])
def test_mcp_and_terminal_share_control_definition(control, replacement):
    import mcp_server
    import router_language
    import terminal_wrapper

    message = f"Read{control}this"
    assert not mcp_server._valid_args("speak", {"text": message})
    assert not terminal_wrapper._plain(message)
    assert router_language.strip_controls(message) == f"Read{replacement}this"


def test_sessions_keep_the_latest_record_per_thread(tmp_path, monkeypatch):
    monkeypatch.setattr(store.time, "time", lambda: 50)
    store.initialize(tmp_path)
    store.register(tmp_path, "laptop", "Windows laptop", "windows", "laptop", "ssh")
    lines = [dict(origin="laptop", thread="t-1", at=1, title="old"), dict(origin="laptop", thread="t-1", at=2, title="new"),
             dict(origin="mac", thread="t-1", at=3, title="other machine"), dict(origin="bad id!", thread="x", at=4),
             dict(origin="laptop", thread="t-2", at=5, tmux="%3; rm -rf /")]
    (tmp_path / "sessions.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines) + "not json\n")
    found = store.sessions(tmp_path)
    assert [(s["origin"], s["thread"]) for s in found] == [("laptop", "t-2"), ("mac", "t-1"), ("laptop", "t-1")]
    assert found[2]["title"] == "new" and found[2]["origin_name"] == "Windows laptop" and found[2]["online"]
    assert "tmux" not in found[0]


def test_sessions_file_is_compacted(tmp_path, monkeypatch):
    store.initialize(tmp_path)
    monkeypatch.setattr(store.time, "time", lambda: 50)
    monkeypatch.setattr(store, "SESSIONS_MAX", 200)
    (tmp_path / "sessions.jsonl").write_text(
        "".join(json.dumps(dict(origin="laptop", thread="t-1", at=i)) + "\n" for i in range(50)))
    assert store.sessions(tmp_path)[0]["at"] == 49
    assert len((tmp_path / "sessions.jsonl").read_text().splitlines()) == 1


def message(**extra):
    return dict(dict(id="a" * 32, at=time.time(), to="mac", thread="t-2", t3=True, text="run the tests",
                     via="typed", target="budget-app"), **extra)


def test_send_waits_for_the_receivers_result(tmp_path, monkeypatch):
    store.initialize(tmp_path)
    monkeypatch.setattr(store, "SEND_WAIT_S", WAIT_TIMEOUT)

    def receiver():
        inbox = tmp_path / "inbox.jsonl"
        wait_until(lambda: inbox.exists() and inbox.stat().st_size)
        record = json.loads(inbox.read_text().splitlines()[-1])
        store.talk(tmp_path, "result", json.dumps(dict(id=record["id"], status="delivered", detail="")))
    threading.Thread(target=receiver).start()
    assert store.talk(tmp_path, "send", json.dumps(message()))["status"] == "delivered"
    kinds = [json.loads(x)["kind"] for x in (tmp_path / "talkback.jsonl").read_text().splitlines()]
    assert kinds == ["sent", "result"]


def test_send_reports_queued_and_rejects_bad_records(tmp_path, monkeypatch):
    store.initialize(tmp_path)
    monkeypatch.setattr(store, "SEND_WAIT_S", .3)
    assert store.talk(tmp_path, "send", json.dumps(message())) == {
        "id": "a" * 32, "status": "queued", "detail": "", "unanswered": True}
    for bad in (dict(to="no spaces allowed"), dict(thread="a b"), dict(text=""), dict(tmux="%1;x"), dict(id="short")):
        with pytest.raises(ValueError):
            store.talk(tmp_path, "send", json.dumps(message(**bad)))


def test_inbox_restarts_when_it_grows(tmp_path, monkeypatch):
    store.initialize(tmp_path)
    monkeypatch.setattr(store, "SEND_WAIT_S", 0)
    monkeypatch.setattr(store, "INBOX_MAX", 300)
    for i in range(5):
        store.talk(tmp_path, "send", json.dumps(message(id=f"{i:032x}")))
    assert len((tmp_path / "inbox.jsonl").read_text().splitlines()) < 5


def test_handle_ignores_other_machines_and_expires_old_messages(monkeypatch):
    monkeypatch.setattr(talkback, "deliver", lambda record: talkback.DeliveryResult("delivered"))
    assert talkback.handle(message(), "laptop") is None
    assert talkback.handle(message(at=time.time() - 120), "mac")["status"] == "expired"
    assert talkback.handle(message(), "mac")["status"] == "delivered"


def test_agent_setup_inbox_rechecks_machine_consent_and_revision(monkeypatch):
    import agent_adapters

    calls = []
    monkeypatch.setattr(agent_adapters, "setup", lambda agent, revision: calls.append((agent, revision))
                        or dict(id=agent, state="ready"))
    record = dict(kind="agent_setup", id="a" * 32, to="mac", at=100, agent="gemini", revision="rev")
    assert talkback.handle(record, "laptop", now=105) is None
    assert talkback.handle(dict(record, approved=True), "mac", now=121)["status"] == "expired"
    assert talkback.handle(record, "mac", now=105)["status"] == "failed"
    assert not calls
    result = talkback.handle(dict(record, approved=True), "mac", now=105)
    assert (result["kind"], result["status"], result["data"]["id"]) == ("reply", "ok", "gemini")
    assert calls == [("gemini", "rev")]


def test_wrapper_route_delivers_to_mailbox_instead_of_tmux(monkeypatch):
    import terminal_wrapper

    calls = []
    monkeypatch.setattr(terminal_wrapper, "deliver", lambda thread, text: calls.append((thread, text))
                        or (True, "staged"))
    thread = "pty-" + "a" * 32
    record = message(thread=thread, tmux="%1", t3=False, text="Inspect totals")
    assert talkback.route_kind(record) == "pty"
    assert talkback.deliver(record) == talkback.DeliveryResult("delivered", "staged")
    assert calls == [(thread, "[hearwire] Inspect totals")]
    assert talkback.deliver(dict(record, text="Inspect\r\ntotals\x7f")).status == "failed"
    assert len(calls) == 1


def test_t3_delivery_sends_the_text_on_stdin(monkeypatch, tmp_path):
    import t3_remote

    cli = tmp_path / "t3.exe"
    cli.write_text("")
    monkeypatch.setenv("T3CODE_CLI_PATH", str(cli))
    monkeypatch.setattr(t3_remote, "configuration", lambda: None)
    monkeypatch.setattr(t3_remote, "local_settings", lambda: {"t3_phone_runtime_mode": "full-access"})
    calls = []

    def run(argv, input=None, **kw):
        calls.append((argv, input))
        stdout = (b"Options: --json" if argv[-1] == "--help"
                  else b'{"threadId":"t-2","delivery":"started"}')
        return types.SimpleNamespace(returncode=0, stdout=stdout, stderr=b"")
    monkeypatch.setattr(talkback.subprocess, "run", run)
    text = 'say "hi" & echo %PATH%'
    assert talkback.deliver(message(text=text)) == talkback.DeliveryResult("delivered", "Sent.")
    assert calls == [
        ([str(cli), "thread", "send", "--help"], None),
        ([str(cli), "thread", "send", "t-2", "-", "--json"], ("[hearwire] " + text).encode()),
    ]
    assert talkback.deliver(message(thread="-rf")) == talkback.DeliveryResult("failed", "invalid T3 thread id")


def test_tmux_delivery_types_one_line_then_enter(monkeypatch):
    calls = []
    monkeypatch.setattr(talkback.subprocess, "run",
                        lambda argv, **kw: calls.append(argv) or types.SimpleNamespace(returncode=0, stdout="codex", stderr=b""))
    assert talkback.deliver(message(t3=False, tmux="%4", text="two\nlines", via="voice")).status == "delivered"
    probe = ["tmux", "display-message", "-p", "-t", "%4", "#{pane_current_command}"]
    assert calls == [probe, ["tmux", "send-keys", "-t", "%4", "-l", "--", "[voice] two lines"],
                     probe, ["tmux", "send-keys", "-t", "%4", "Enter"]]
    assert talkback.deliver(message(t3=False, tmux="")) == talkback.DeliveryResult("failed", "this session has no delivery route")


def standalone(tmp_path):
    store.initialize(tmp_path)
    store.register(tmp_path, "laptop", "Windows laptop", "windows", "laptop", "ssh")
    now = time.time()
    rows = [dict(origin="laptop", thread="t-1", at=now - 60, title="budget-app", agent="codex", t3=True),
            dict(origin="laptop", thread="t-2", at=now - 60, title="Hearwire site", agent="claude"),
            dict(origin="laptop", thread="t-3", at=now - 60, title="budget-api", agent="claude", t3=True)]
    (tmp_path / "sessions.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    return types.SimpleNamespace(error="", host="", directory=str(tmp_path), device="laptop", settings={})


def test_tell_on_a_single_machine_delivers_and_logs(tmp_path, monkeypatch, capsys):
    routing = standalone(tmp_path)
    sent = []
    monkeypatch.setattr(talkback, "deliver", lambda record: sent.append(record) or talkback.DeliveryResult("delivered"))
    assert talkback.cli(["tell", "budget", "codex", "--", "run", "the", "tests"], routing) == 0
    assert sent[0]["thread"] == "t-1" and sent[0]["text"] == "run the tests"
    out = capsys.readouterr().out
    assert "To budget-app (Codex on Windows laptop): run the tests" in out and "Delivered." in out
    assert json.loads((tmp_path / "talkback.jsonl").read_text())["result"]["status"] == "delivered"


def test_cli_reports_an_acknowledged_queue_without_a_relay_warning(tmp_path, monkeypatch, capsys):
    routing = standalone(tmp_path)
    monkeypatch.setattr(talkback, "deliver", lambda record: talkback.DeliveryResult("queued", "Queued."))
    assert talkback.cli(["tell", "budget", "codex", "--", "run", "the", "tests"], routing) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "Queued."
    assert json.loads((tmp_path / "talkback.jsonl").read_text())["result"]["status"] == "queued"


@pytest.mark.parametrize("fields,expected", [
    ({"detail": "", "unanswered": True}, 1), ({"detail": "native detail", "unanswered": True}, 1),
    ({"detail": "", "unanswered": False}, 0), ({"detail": ""}, 1), ({"detail": "Queued."}, 0),
])
def test_cli_uses_unanswered_with_an_older_hub_fallback(tmp_path, monkeypatch, capsys, fields, expected):
    routing = standalone(tmp_path)
    monkeypatch.setattr(talkback, "send", lambda *_args, **_kwargs: {"status": "queued", **fields})
    assert talkback.cli(["tell", "budget", "codex", "--", "run", "the", "tests"], routing) == expected
    line = capsys.readouterr().out.splitlines()[-1]
    assert (line == "Queued.") is (expected == 0)


def test_tell_exit_codes(tmp_path, monkeypatch, capsys):
    routing = standalone(tmp_path)
    monkeypatch.setattr(talkback, "deliver", lambda record: pytest.fail("must not send"))
    assert talkback.cli(["tell", "budget", "--", "status?"], routing) == 2            # two budget sessions
    assert talkback.cli(["tell", "nothing", "--", "status?"], routing) == 2
    assert talkback.cli(["tell", "hearwire", "--", "status?"], routing) == 2          # no route (not T3, no tmux)
    assert talkback.cli(["tell", "budget api: delete the branch"], routing) == 3      # needs --confirm
    assert talkback.cli(["tell", "--dry-run", "budget api: hi"], routing) == 0
    out = capsys.readouterr().out
    assert "Which one?" in out and "can't take messages yet" in out and "--confirm" in out
    assert talkback.cli(["sessions"], routing) == 0
    assert "budget-api (Claude on Windows laptop)" in capsys.readouterr().out


def test_transcript_messages_keep_only_the_conversation(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    claude = tmp_path / "projects" / "claude.jsonl"
    claude.parent.mkdir()
    rows = [dict(type="user", message=dict(role="user", content="make the hero shorter")),
            dict(type="assistant", message=dict(role="assistant", content=[dict(type="tool_use", name="Edit")])),
            dict(type="user", message=dict(role="user", content=[dict(type="tool_result", content="ok")])),
            dict(type="assistant", message=dict(role="assistant", content=[dict(type="text", text="Done. It fits now.")]))]
    claude.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n", encoding="utf-8")
    assert talkback.transcript_messages(str(claude), agent="claude", thread="claude") == [dict(role="user", text="make the hero shorter"),
                                                         dict(role="assistant", text="Done. It fits now.")]
    codex = tmp_path / "sessions" / "rollout-date-abc.jsonl"
    codex.parent.mkdir()
    rows = [dict(type="response_item", payload=dict(type="message", role="user",
                                                    content=[dict(type="input_text", text="<environment_context>x")])),
            dict(type="response_item", payload=dict(type="message", role="user",
                                                    content=[dict(type="input_text", text="run the tests")])),
            dict(type="response_item", payload=dict(type="function_call", name="shell")),
            dict(type="response_item", payload=dict(type="message", role="assistant",
                                                    content=[dict(type="output_text", text="All 12 pass.")]))]
    codex.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    assert talkback.transcript_messages(str(codex), agent="codex", thread="abc", limit=1) == [dict(role="assistant", text="All 12 pass.")]
    assert talkback.transcript_messages(str(tmp_path / "gone.jsonl"), agent="claude", thread="gone") is None


def test_t3_thread_read_uses_t3_thread_show(monkeypatch, tmp_path):
    cli = tmp_path / "t3.exe"
    cli.write_text("")
    monkeypatch.setenv("T3CODE_CLI_PATH", str(cli))
    shown = dict(thread=dict(status="idle", title="Budget app"),
                 messages=[dict(role="user", text="run the tests"), dict(role="assistant", text="All pass.")])
    calls = []
    monkeypatch.setattr(talkback.subprocess, "run", lambda argv, **k: calls.append(argv) or
                        types.SimpleNamespace(returncode=0, stdout=json.dumps(shown).encode(), stderr=b""))
    reply = talkback.handle(dict(message(), kind="read", text=None, limit=5), "mac")
    assert reply["kind"] == "reply" and reply["status"] == "ok"
    assert reply["data"] == dict(status="idle", title="Budget app", messages=shown["messages"])
    assert calls[0][1:] == ["thread", "show", "t-2", "--json", "--messages", "5"]


def test_t3_copy_keeps_the_latest_assistant_reply_at_the_copy_limit(monkeypatch):
    text = "a" * (talkback.COPY_MAX + 1)
    shown = dict(messages=[dict(role="assistant", text="old"), dict(role="assistant", text=text),
                           dict(role="user", text="new prompt")])
    monkeypatch.setattr(talkback.t3_adapter, "command", lambda: ["t3"])
    monkeypatch.setattr(talkback.subprocess, "run", lambda *args, **kw:
                        types.SimpleNamespace(returncode=0, stdout=json.dumps(shown).encode()))
    ok, data = talkback.read_thread(dict(thread="t-2", t3=True, copy_reply=True))
    assert ok
    assert data["messages"] == [dict(role="assistant", text=talkback._clip(text, talkback.COPY_MAX))]


def test_hub_read_waits_for_the_machines_reply(tmp_path):
    store.initialize(tmp_path)
    record = dict(id="c" * 32, at=time.time(), to="mac", thread="t-2", t3=True, limit=5)

    def machine():
        inbox = tmp_path / "inbox.jsonl"
        wait_until(lambda: inbox.exists() and inbox.stat().st_size)
        sent = json.loads(inbox.read_text().splitlines()[-1])
        assert sent["kind"] == "read"
        (tmp_path / "replies" / (sent["id"] + ".json")).write_text(json.dumps(dict(id=sent["id"], status="ok", data={"messages": []})))
    threading.Thread(target=machine).start()
    assert store.read(tmp_path, record, wait=WAIT_TIMEOUT)["status"] == "ok"
    assert not list((tmp_path / "replies").glob("*.json"))
    assert store.read(tmp_path, dict(record, id="d" * 32), wait=.2)["status"] == "queued"
    with pytest.raises(ValueError):
        store.read(tmp_path, dict(record, thread="a b"), wait=0)


def test_session_cards_scrub_legacy_last_line(tmp_path):
    store.initialize(tmp_path)
    (tmp_path / "sessions.jsonl").write_text(json.dumps(dict(origin="laptop", thread="t-1", at=time.time(), last="x" * 500)) + "\n")
    found = store.sessions(tmp_path)
    assert "last" not in found[0] and found[0]["finished"]
    assert "xxx" not in (tmp_path / "sessions.jsonl").read_text()


def test_skip_words():
    assert talkback.is_skip("Skip.") and talkback.is_skip("Hearwire, stop") and talkback.is_skip("be quiet")
    assert not talkback.is_skip("skip the failing test") and not talkback.is_skip("tell codex to stop")


@pytest.mark.parametrize("utterance,expected", [
    ("Dile a la sesión café Claudio que revises Café.py", "revises Café.py"),
    ("カフェクロードにFoo.py を直してと伝えて。", "Foo.py を直して"),
    ("カフェクロードに次の手順って言って", "次の手順"),
    ("告诉咖啡克劳德运行Test.py", "运行Test.py"),
    ("咖啡克劳德：检查 README.md", "检查 README.md"),
])
def test_localized_route_preserves_payload(utterance, expected):
    sessions = [session("1", "会话咖啡厅", nick="カフェ", aliases=["Cafe"]),
                session("2", "other", at=NOW)]
    result = talkback.suggest(utterance, sessions, NOW)
    assert result["verdict"] == "send" and result["candidates"][0]["thread"] == "1"
    assert result["message"] == expected


@pytest.mark.parametrize("text", ["¿Sí?", "cancela y borra todo", "好的。", "请删除备份", "承認。", "deployして"])
def test_localized_confirmation(text):
    assert talkback.risky(text)


@pytest.mark.parametrize("command", ["¡Cállate!", "跳过。", "ハーワイヤー、止めて！"])
def test_localized_skip(command):
    assert talkback.is_skip(command)
    assert not talkback.is_skip(command + " test")


def test_localized_heard_as_preserves_neighbors():
    import listener
    table = {"誤名": "正名", "códec": "Codex"}
    assert listener.apply_heard_as("请问誤名和 CÓDEC，códecs 呢？", table) == "请问正名和 Codex，códecs 呢？"
    assert listener.normalise("¿Qué pasó?") == "qué pasó"

def test_unspaced_chinese_named_session_with_qualifier():
    sessions = [session("a", "预算", "codex"), session("b", "预算", "claude")]
    result = talkback.suggest("告诉预算克劳德运行测试", sessions, NOW)
    assert result["candidates"][0]["thread"] == "b" and result["message"] == "运行测试"
    result = talkback.suggest("告诉不存在的会话运行测试", sessions, NOW)
    assert result["verdict"] == "empty"


@pytest.mark.parametrize("private", [False, True])
def test_read_checks_agent_root_and_session_for_all_registries(tmp_path, monkeypatch, private):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    path = tmp_path / "projects" / "abc.jsonl"
    path.parent.mkdir()
    path.write_text(json.dumps(dict(type="assistant", message=dict(content="hello"))))
    record = dict(transcript=str(path), agent="claude", thread="abc", private=private)
    assert talkback.read_thread(record)[1]["messages"] == [dict(role="assistant", text="hello")]
    for change in (dict(agent="codex"), dict(agent=None), dict(thread="other"), dict(transcript=str(tmp_path))):
        assert not talkback.read_thread(dict(record, **change))[0]


@pytest.mark.parametrize("text", ["Please go ahead", "Yes, do it.", "truncating", "sí, adelante", "por supuesto",
                                  "borrando el archivo", "好的，执行", "可以，继续", "はいお願いします", "進めて"])
def test_risk_without_language_hint(text):
    assert talkback.risky(text)
    assert talkback.risky(text, language="en")


@pytest.mark.parametrize("text", ["ye\x85s", "y\u20ddes", "de acuerdo hazlo", "可以的", "オーケーです",
                                  "run it", "execute it", "hazlo", "git clean -fdx", "erase", "nuke"])
def test_approval_and_destructive_command_variants(text):
    assert talkback.risky(text)


def test_transcript_tail_is_bounded(tmp_path, monkeypatch):
    from hook.inbox_hook import transcript_tail

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    path = tmp_path / "sessions" / "abc.jsonl"
    path.parent.mkdir()
    path.write_bytes(b"A" + b"B" * 4_000_000)
    assert transcript_tail(str(path), "codex", "abc") == b"B" * 4_000_000


@pytest.mark.parametrize("raw", [r"\\server\share\abc.jsonl", r"\\?\C:\projects\abc.jsonl",
                                 "//server/share/abc.jsonl", "relative/abc.jsonl"])
def test_nonlocal_transcript_names_fail_before_filesystem_access(raw, monkeypatch):
    from hook import inbox_hook

    monkeypatch.setattr(inbox_hook.Path, "lstat", lambda *_: pytest.fail("unexpected filesystem access"))
    assert inbox_hook.transcript_path(raw, "claude", "abc") is None


def test_transcript_gate_rejects_reparse_ancestor(tmp_path, monkeypatch):
    from hook import inbox_hook

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    parent = tmp_path / "sessions"
    parent.mkdir()
    path = parent / "abc.jsonl"
    path.touch()
    original = inbox_hook.Path.lstat

    def attributes(component):
        info = original(component)
        if component == parent:
            return types.SimpleNamespace(st_mode=info.st_mode,
                                         st_file_attributes=inbox_hook.stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return info

    monkeypatch.setattr(inbox_hook.Path, "lstat", attributes)
    assert inbox_hook.transcript_path(str(path), "codex", "abc") is None


@pytest.mark.parametrize("stdout, expected", [
    (b"noise\nhearwire-outcome delivered:mac\n", "delivered:mac"),
    (b"hearwire-outcome local\r\n", "local"),
    (b"hearwire-outcome silent:relay-outdated\n", "silent:relay-outdated"),
    (b"hearwire-outcome silent:Spoken text\n", "unknown"),     # not the machine-readable shape
    (b"", "unknown"),
])
def test_speak_reply_returns_the_hooks_outcome(monkeypatch, stdout, expected):
    seen = []

    def run(argv, input=None, env=None, **kwargs):
        seen.append(env)
        return types.SimpleNamespace(returncode=0, stdout=stdout, stderr=b"")

    monkeypatch.setattr(talkback.subprocess, "run", run)
    reply = dict(thread="t-1", title="budget-app", text="Done.", source="grok")
    assert talkback.speak_reply(reply) == expected
    assert seen[0]["HEARWIRE_REPORT_OUTCOME"] == "1" and seen[0]["HEARWIRE_DEFERRED"] == "1"


def test_speak_reply_is_false_when_the_hook_cannot_run(monkeypatch):
    def timeout(*args, **kwargs):
        raise talkback.subprocess.TimeoutExpired("speak.py", 60)

    monkeypatch.setattr(talkback.subprocess, "run", timeout)
    assert talkback.speak_reply(dict(thread="t-1", text="Done.")) is False
