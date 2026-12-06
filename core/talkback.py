"""Talk-back: route a message to a live agent session and deliver it there. Stdlib only.

The router is deterministic. It never rewrites the message, never picks a default session and
never sends without exactly one target. Delivery happens on the machine the session runs on:
a T3 Code thread through `t3 thread send`, or a terminal agent through its tmux pane.

    hearwire sessions [--all]
    hearwire tell budget codex -- run the tests
    hearwire tell "tell the budget app codex to run the tests"
    hearwire tell -- merge it            (no address: the session that spoke last, within 2 minutes)
"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid

from delivery_result import DeliveryResult
import hub_store as store
import router_language as localized
import t3_adapter
from t3_text import clean as t3_display_text

LIVE_S = 12 * 3600        # a session counts as live this long after its last event
REPLY_S = 120             # an empty address means the session that spoke within this window
MAX_AGE_S = 60            # an inbox message older than this is never delivered
TEXT_MAX = 4000
PTY_THREAD = re.compile(r"pty-[a-f0-9]{32}")
STOP_WORDS = {"the", "my", "a", "an", "on", "in", "at", "to", "for", "session", "thread", "agent",
              "chat", "please", "hey", "one", "running", "with"}
SPLITS = [re.compile(r"^\s*(?:tell|ask)\s+(?P<a>.+?)\s+(?:to|that)\s+(?P<m>.+)$", re.I | re.S),
          re.compile(r"^\s*(?:tell|ask)\s+(?P<a>[^:,]+?)\s*[:,]\s*(?P<m>.+)$", re.I | re.S),
          re.compile(r"^\s*(?P<a>[^:\n]{1,60}?)\s*:\s*(?P<m>.+)$", re.S)]
WAKE = localized.WAKE
PREFIX = {"typed": "[hearwire] ", "voice": "[voice] "}
AGENTS = {"claude": "Claude", "codex": "Codex"}


def words(text):
    return localized.words(text)


def split(utterance, sessions=()):
    """(address, message). No recognised pattern: the whole utterance is the message."""
    utterance = WAKE.sub("", utterance, count=1)
    chinese = localized.chinese_address(utterance, sessions)
    if chinese is not None:
        return chinese
    for pattern in localized.SPLITS + SPLITS:
        m = pattern.match(utterance)
        if m and m["m"].strip():
            return m["a"].strip(), m["m"].strip()
    return "", utterance.strip()


def terms(session):
    found = set()
    for key in ("agent", "title", "nick", "project", "origin", "origin_name"):
        found.update(words(session.get(key)))
    for alias in session.get("aliases") or []:
        found.update(words(alias))
    return found


def _hit(word, vocabulary):
    if len(word) >= 2 and re.fullmatch(f"[{localized.CJK}]+", word):
        return any(word in term for term in vocabulary)
    return word in vocabulary or (len(word) >= 3 and any(t.startswith(word) for t in vocabulary))


def route(address, sessions, now=None):
    """(verdict, candidates). verdict is send (one candidate), tie, none or ask (no address and
    nobody spoke recently)."""
    now = time.time() if now is None else now
    live = sorted((s for s in sessions if now - s.get("at", 0) <= LIVE_S), key=lambda s: -s.get("at", 0))
    wanted = [w for w in words(address) if w not in STOP_WORDS and w not in localized.STOP_WORDS]
    if not wanted and address.strip():
        return "none", []
    if not wanted:
        recent = [s for s in live if now - s.get("at", 0) <= REPLY_S]
        return ("send", recent[:1]) if recent else ("ask", live[:5])
    full = [s for s in live if all(_hit(w, terms(s)) for w in wanted)]
    if len(full) == 1:
        return "send", full
    if full:
        return "tie", full
    scored = [(sum(_hit(w, terms(s)) for w in wanted), s) for s in live]
    return "none", [s for n, s in sorted(scored, key=lambda x: -x[0]) if n][:5]


SKIP_WORDS = {"skip", "skip it", "skip that", "stop", "stop talking", "be quiet", "quiet", "shush", "next",
              "hush", "enough", "okay stop", "ok stop"}


def is_skip(utterance):
    """A spoken "skip" on its own (punctuation and a leading wake word ignored)."""
    text = " ".join(words(WAKE.sub("", utterance or "", count=1)))
    return text in SKIP_WORDS or text in localized.SKIP


def skip_result(text):
    return dict(transcript=text, address="", message="", verdict="skip", risky=False,
                candidates=[], sessions=[], echo=None)


def risky(message, language=None):
    """Check every supported language even when STT omits or misidentifies it."""
    return localized.risky(message)


def label(session):
    name = session.get("nick") or session.get("title") or session.get("project") or "untitled"
    agent = AGENTS.get(session.get("agent"), session.get("agent") or "agent")
    return f"{name} ({agent} on {session.get('origin_name') or session.get('origin')})"


def card(session, now=None):
    """A session as the phone app shows it."""
    now = time.time() if now is None else now
    return dict(origin=session["origin"], thread=session["thread"], label=label(session),
                name=session.get("nick") or session.get("title") or session.get("project") or "untitled",
                agent=AGENTS.get(session.get("agent"), session.get("agent") or "agent"),
                machine=session.get("origin_name") or session["origin"], ago=int(max(0, now - session.get("at", 0))),
                route=route_kind(session), online=session.get("online"),
                readable=bool(session.get("t3") or session.get("transcript") or route_kind(session) == "local"),
                last=session.get("last"))


def suggest(utterance, sessions, now=None, reply_target=None):
    """What the router makes of one utterance. Nothing is sent: the app shows this and the user
    confirms (or the 2 s auto-send fires) with POST /v1/tell."""
    now = time.time() if now is None else now
    if reply_target is None:
        address, message = split(utterance, sessions)
        verdict, found = route(address, sessions, now) if message else ("empty", [])
    else:
        address, message = "", WAKE.sub("", utterance, count=1).strip()
        verdict, found = ("send", [reply_target]) if message else ("empty", [])
    if verdict == "send" and not route_kind(found[0]):
        verdict = "unroutable"
    live = [s for s in sessions if now - s.get("at", 0) <= LIVE_S]
    return dict(transcript=utterance, address=address, message=message, verdict=verdict,
                risky=risky(message) if message else False, candidates=[card(s, now) for s in found],
                sessions=[card(s, now) for s in live[:12]],
                echo=f"To {label(found[0])}: {message}" if verdict == "send" else None)


def record_for(target, message, via="typed", address="", candidates=1):
    """An inbox record for one confirmed message."""
    return dict(id=uuid.uuid4().hex, at=time.time(), to=target["origin"], thread=target["thread"],
                t3=bool(target.get("t3")), tmux=target.get("tmux") or "", text=message, via=via,
                target=label(target), address=address, candidates=candidates, ownerAuthored=True)


def route_kind(session):
    if session.get("mcp"):
        return "mcp"
    if str(session.get("thread", "")).startswith("local:"):
        return "local"
    if PTY_THREAD.fullmatch(session.get("thread") or ""):
        return "pty"
    return "t3" if session.get("t3") else "tmux" if session.get("tmux") else None


def _ago(seconds, tr):
    seconds = max(0, int(seconds))
    duration = (f"{seconds} s" if seconds < 90 else f"{seconds // 60} min" if seconds < 5400
                else f"{seconds // 3600} h")
    return tr("sessions_ago", duration=duration)


def listing(sessions, now=None, tr=None):
    if tr is None:
        from locales import translator
        tr = translator({"ui_lang": "en"})
    now = time.time() if now is None else now
    lines = []
    for i, s in enumerate(sessions, 1):
        how = route_kind(s) or tr("sessions_no_route")
        online = tr("sessions_offline") if s.get("online") is False else ""
        lines.append(f"{i:>2}. {label(s)}  {_ago(now - s.get('at', 0), tr)}  [{how}{online}]")
    return lines


# -- delivery (runs on the session's own machine) -------------------------------------------

_t3_query = t3_adapter.query


def hub_session(event, machine, now=None):
    """A session record for an event written on the main itself by a hook that does not register
    sessions (the pre-Hearwire voice-spool hooks), or None. Events forwarded by Hearwire hooks
    carry _origin and are registered by their own machine."""
    if "_origin" in event or event.get("version") == 1 or event.get("hook_event_name") not in (
            "Stop", "Notification", "PermissionRequest"):
        return None
    thread, t3 = event.get("_thread"), True
    if not (isinstance(thread, str) and thread):
        sid = event.get("session_id")
        if not (isinstance(sid, str) and sid):
            return None
        thread = _t3_query("SELECT thread_id FROM orchestration_v2_projection_provider_threads "
                           "WHERE json_extract(payload_json, '$.nativeThreadRef.nativeId') = ?", sid)
        thread, t3 = (thread, True) if thread else (sid, False)
    if not store.THREAD.fullmatch(thread):
        return None
    if thread.startswith("local:"):
        t3 = False
    title = event.get("_title") or (_t3_query("SELECT title FROM orchestration_v2_projection_threads "
                                               "WHERE thread_id = ?", thread) if t3 else None) or ""
    record = dict(origin=machine, agent=event.get("_source") or "claude", thread=thread, t3=t3,
                  title=" ".join(str(title).split())[:120], nick=str(event.get("_nick") or "")[:40],
                  at=round(time.time() if now is None else now, 1))
    cwd = event.get("cwd")
    if isinstance(cwd, str) and cwd.strip("/\\"):
        record["project"] = re.split(r"[\\/]", cwd.rstrip("/\\"))[-1][:120]
    if t3:
        for key in ("agent", "title", "nick", "project"):
            if key in record:
                record[key] = t3_display_text(record[key], 120)
    last = event.get("last_assistant_message")
    if isinstance(last, str) and last.strip():
        record["finished"] = True
    if not t3 and isinstance(event.get("transcript_path"), str):
        record["transcript"] = event["transcript_path"][:500]
    return record


def deliver(record) -> DeliveryResult:
    """Deliver to the selected local session. T3 receives the message on stdin."""
    text = PREFIX.get(record.get("via"), PREFIX["typed"]) + record["text"]
    thread = record.get("thread", "")
    if PTY_THREAD.fullmatch(thread):
        from terminal_wrapper import deliver as terminal_deliver

        if localized.has_controls(text):
            return DeliveryResult("failed", "control characters in terminal message")
        ok, detail = terminal_deliver(thread, text)
        return DeliveryResult("delivered" if ok else "failed", detail)
    if thread.startswith("local:"):
        import localchat
        if not localchat.ID.fullmatch(thread) or not localchat.thread(thread):
            return DeliveryResult("failed", "no such local chat on this machine")
        localchat.worker(speak_reply).submit(thread, record["text"])   # the model needs no [voice] tag
        return DeliveryResult("delivered")
    try:
        if record.get("t3"):
            if localized.has_controls(text):
                return DeliveryResult("failed", "control characters in terminal message")
            from t3_controls import owner_tell
            return owner_tell(thread, text, record.get("id") or uuid.uuid4().hex,
                              from_phone=bool(record.get("mic")), track_owner=record.get("ownerAuthored") is True)
        pane = record.get("tmux") or ""
        if pane:
            if not store.PANE.fullmatch(pane):
                return DeliveryResult("failed", "invalid tmux pane")
            # Keep legacy multiline drafts flattened, without hiding other controls in split().
            text = text.translate(str.maketrans("\r\n\t", "   "))
            if localized.has_controls(text):
                return DeliveryResult("failed", "control characters in terminal message")
            flat = " ".join(text.split())
            from hook.inject import bound_foreground_agent, foreground_agent
            for args in (["-l", "--", flat], ["Enter"]):
                if record.get("mic") and not bound_foreground_agent(pane, thread):
                    return DeliveryResult("failed", "Cannot verify this terminal still owns the selected thread. Open a bound agent session to send.")
                if not record.get("mic") and not foreground_agent(pane):
                    return DeliveryResult("failed", "tmux pane has no active agent")
                r = subprocess.run(["tmux", "send-keys", "-t", pane, *args], capture_output=True, timeout=10)
                if r.returncode:
                    return DeliveryResult("failed", r.stderr.decode("utf-8", "replace").strip()[-300:])
            return DeliveryResult("delivered")
    except (OSError, subprocess.SubprocessError) as exc:
        return DeliveryResult("failed", str(exc)[-300:])
    return DeliveryResult("failed", "this session has no delivery route")


READ_MAX = 40              # messages per thread read
MESSAGE_MAX = 4000         # characters per message sent to the app
COPY_MAX = 64000           # characters for one explicit copy request
# A Codex rollout's "user" items also carry injected context, not things the user typed.
INJECTED = ("<environment_context", "<user_instructions", "<permissions", "<turn_aborted", "# AGENTS.md")


def _clip(text, max_chars=MESSAGE_MAX):
    text = str(text or "").strip()
    return text if len(text) <= max_chars else text[:max_chars - 1] + "…"


def _text_parts(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(p.get("text", "") for p in content
                         if isinstance(p, dict) and isinstance(p.get("text"), str)
                         and p.get("type") in ("text", "input_text", "output_text"))
    return ""


def transcript_messages(path, limit=READ_MAX, *, agent=None, thread=None, copy_reply=False):
    """[{role, text}] from a Claude Code or Codex transcript (JSONL) on this machine, newest last.
    Tool calls, tool results and injected context are left out: the app shows the conversation."""
    from hook.inbox_hook import transcript_tail

    tail = transcript_tail(path, agent, thread)
    if tail is None:
        return None
    out = []
    for raw in tail.splitlines():
        try:
            item = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(item, dict):
            continue
        role, text = None, ""
        if item.get("type") in ("user", "assistant") and isinstance(item.get("message"), dict):   # Claude Code
            content = item["message"].get("content")
            if item["type"] == "user" and isinstance(content, list) and any(
                    isinstance(p, dict) and p.get("type") == "tool_result" for p in content):
                continue
            role, text = item["type"], _text_parts(content)
        elif item.get("type") == "response_item" and isinstance(item.get("payload"), dict):     # Codex
            p = item["payload"]
            if p.get("type") == "message" and p.get("role") in ("user", "assistant"):
                role, text = p["role"], _text_parts(p.get("content"))
        if role and text.strip() and not (role == "user" and text.lstrip().startswith(INJECTED)):
            if not copy_reply or role == "assistant":
                out.append(dict(role=role, text=_clip(text, COPY_MAX if copy_reply else MESSAGE_MAX)))
    return out[-(1 if copy_reply else limit):]


def read_thread(record):
    """(ok, data) for one thread read request, on the session's own machine."""
    limit = max(1, min(int(record.get("limit") or 30), READ_MAX))
    copy_reply = record.get("copy_reply") is True
    thread = record.get("thread", "")
    if thread.startswith("local:"):
        import localchat
        info = localchat.ID.fullmatch(thread) and localchat.thread(thread)
        if not info:
            return False, "no such local chat on this machine"
        return True, dict(status=None, title=info["title"], messages=localchat.messages(thread, limit))
    try:
        if record.get("t3"):
            if copy_reply:
                return t3_adapter.read(thread, limit, lambda text: _clip(text, COPY_MAX), copy_reply=True)
            options = {key: True for key in ("media", "turns", "message_identity") if record.get(key) is True}
            ok, data = t3_adapter.read(thread, limit, _clip, **options)
            if (ok and record.get("t3") is True and record.get("private") is True
                    and options.get("turns") and record.get("historySubagents") is True):
                from t3_controls import query_subagents
                runs = {m["run"] for m in data["messages"] if m.get("run")}
                if runs:
                    children = query_subagents(thread, runs=runs)
                    if children is not None:
                        data["subagents"] = children
            if ok and record.get('expandable') is True and record.get('private') is True:
                t3_adapter.mark_expandable(record['to'], thread, data['messages'])
            return ok, data
        path = record.get("transcript") or ""
        if path:
            messages = transcript_messages(path, limit, agent=record.get("agent"), thread=thread, copy_reply=copy_reply)
            if messages is None:
                return False, "the transcript is gone"
            return True, dict(status=None, title=None, messages=messages)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return False, str(exc)[-300:]
    return False, "this session has no readable history"


CONFIG = Path(os.environ.get("HEARWIRE_CONFIG") or Path(__file__).resolve().parents[1] / "config.local.json")
AGENT_KIND = {"claudeAgent": "claude", "codex": "codex"}
LOCAL = "local"            # the catalog's "Local chat" agent: localchat.py, not T3
SPEAK = Path(__file__).resolve().parents[1] / "hook" / "speak.py"
OUTCOME = re.compile(r"hearwire-outcome (delivered:[A-Za-z0-9_][A-Za-z0-9_.:-]{0,63}|local|silent:[a-z0-9-]{1,40})")


def speak_reply(reply):
    """Hand a finished reply to the hook path exactly as an agent's Stop hook would: the same
    mute, summary, name announcement, session registration and forwarding to the speaking device.
    reply: {thread, title, text, source}. Never calls Bella directly.

    Returns speak.py's outcome ("delivered:<device>", "local" or "silent:<reason>"), "unknown"
    when it reported none, or False when it could not run."""
    thread = reply["thread"]
    event = dict(hook_event_name="Stop", session_id=re.sub(r"[^A-Za-z0-9-]", "-", thread)[:64],
                 last_assistant_message=reply["text"], _thread=thread, _title=reply.get("title") or "",
                 _source=reply.get("source") or "t3")
    env = {k: v for k, v in os.environ.items() if k not in ("HEARWIRE_FROM_RELAY", "T3CODE_THREAD_ID")}
    env["HEARWIRE_DEFERRED"] = "1"           # already off the agent's path: forward inline
    env["HEARWIRE_REPORT_OUTCOME"] = "1"     # one final "hearwire-outcome ..." stdout line
    try:
        result = subprocess.run([sys.executable, str(SPEAK)], input=json.dumps(event).encode("utf-8"), env=env,
                                capture_output=True, timeout=60,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return False
    out = getattr(result, "stdout", None) or b""
    for line in reversed(out.decode("utf-8", "replace").splitlines() if isinstance(out, bytes) else []):
        found = OUTCOME.fullmatch(line.strip())
        if found:
            return found[1]
    return "unknown"


def apply_summary(record, *, acknowledge=None):
    """Stage the summary config and, for a remote request, publish it after relay acceptance."""
    import catalog
    mode, model = record.get("mode"), record.get("model")
    if mode not in ("cloud", "claude", "local", "off"):
        return False, "mode must be cloud, local or off"
    if mode == "local" and model not in [m["id"] for m in catalog.ollama_models()]:
        return False, "that local model is not installed on this machine"
    try:
        settings = json.loads(CONFIG.read_text(encoding="utf-8-sig")) if CONFIG.exists() else {}
        if not isinstance(settings, dict):
            raise ValueError("config.local.json is not an object")
    except (OSError, ValueError) as exc:
        return False, f"config unreadable: {exc}"[:200]
    mode = store.summary_mode(mode)
    settings["summary"] = mode
    if mode == "local":
        settings["summary_model"] = model
        from summary_backend import LOCAL_URL, loopback_url
        try:
            settings["summary_url"] = loopback_url(settings.get("summary_url", LOCAL_URL))
        except ValueError:
            settings["summary_url"] = LOCAL_URL
    from install_user import Problem, backup_settings

    result = dict(mode=mode, model=model if mode == "local" else None)
    try:
        if CONFIG.exists():
            backup_settings(CONFIG)
        if acknowledge is None:
            store.write(CONFIG, json.dumps(settings, indent=4))
        else:
            store.write(CONFIG, json.dumps(settings, indent=4), before_replace=lambda: acknowledge(result))
    except (OSError, ValueError, Problem) as exc:
        return False, f"config could not be saved: {exc}"[:200]
    return True, result


def start_thread(record):
    """Start a T3 thread with the chosen agent and model. The message goes on stdin; every
    argument is a validated id."""
    import catalog
    project, instance, model = record.get("project"), record.get("instance"), record.get("model")
    message = record.get("message")
    if not all(isinstance(v, str) and catalog.SLUG.fullmatch(v) for v in (project, instance, model)):
        return False, "invalid project, agent or model"
    if not isinstance(message, str) or not message.strip() or len(message) > 16384:
        return False, "the first message is empty or too long"
    if instance == LOCAL:
        import localchat
        if model not in [m["id"] for m in catalog.ollama_models()]:
            return False, "that local model is not installed on this machine"
        thread = localchat.create(model, project, title=message)
        localchat.worker(speak_reply).submit(thread, message.strip())
        return True, dict(thread=thread)
    return t3_adapter.start(project, instance, model, message)


def handle(record, me, now=None, *, acknowledge_summary=None):
    """The receiving side for one inbox record: (result dict) or None when it is not for us."""
    now = time.time() if now is None else now
    if not isinstance(record, dict) or record.get("to") != me:
        return None
    import agent_setup
    import t3_controls
    import t3_remote

    start = start_thread if record.get("instance") == LOCAL else t3_remote.start
    commands = {"read": read_thread, "thread_text": t3_adapter.read_selected, "summary": apply_summary, "start": start, "t3_start": t3_remote.start,
                agent_setup.KIND: agent_setup.receive, t3_controls.KIND: t3_controls.receive}
    if record.get("kind") == "inbox_manage":
        from inbox_actions import manage
        commands["inbox_manage"] = manage
    if record.get("kind") == "privacy_purge":
        from privacy_api import receive
        commands["privacy_purge"] = receive
    if record.get("kind") == "thread_access":
        from thread_access import probe
        commands["thread_access"] = probe
    reading = record.get("kind") in commands
    if not reading and not isinstance(record.get("text"), str):
        return None
    if not -30 <= now - float(record.get("at", 0)) <= (15 if reading else MAX_AGE_S):
        return dict(id=record.get("id"), kind="reply" if reading else "result", status="expired",
                    detail="too old; not handled")
    if reading:
        if record["kind"] == "summary" and acknowledge_summary is not None:
            ok, data = apply_summary(record, acknowledge=acknowledge_summary)
        else:
            ok, data = commands[record["kind"]](record)
        return dict(id=record.get("id"), kind="reply", status="ok" if ok else "failed",
                    **({"data": data} if ok else {"detail": data}))
    result = deliver(record)
    reply = dict(id=record.get("id"), status=result.status, detail=result.detail)
    if record.get("deliveryFacts") is True and result.code:
        reply["code"] = result.code
    return reply


# -- talking to Hearwire (the main) ----------------------------------------------------------

def _hub(routing, action, payload="", timeout=40):
    """Run one hub_store action on the main and return its stdout."""
    if routing.host:
        from relay_client import require_owner
        require_owner(routing)
        from remote_relay import SSH
        r = subprocess.run([*SSH, routing.host, store.remote_command(routing.directory, action, payload)],
                           input=Path(store.__file__).read_bytes(), capture_output=True, timeout=timeout)
        if r.returncode:
            raise OSError(r.stderr.decode("utf-8", "replace").strip() or f"hub exited {r.returncode}")
        return r.stdout.decode("utf-8", "replace")
    root = Path.home() / routing.directory
    store.initialize(root)
    return json.dumps(store.talk(root, action, payload))


def fetch(routing):
    return json.loads(_hub(routing, "sessions") or "[]")


def send(routing, target, message, via="typed", address="", candidates=1):
    record = record_for(target, message, via, address, candidates)
    if target["origin"] == routing.device:      # our own session: no round trip through the main
        result = handle(record, routing.device) or dict(id=record["id"], status="failed", detail="not routable")
        try:
            _hub(routing, "log", json.dumps(dict(record, **{"result": result})))
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        return result
    return json.loads(_hub(routing, "send", json.dumps(record), timeout=60) or "{}")


def cli(argv, routing):
    """hearwire sessions / hearwire tell. Exit 0 sent, 2 needs a choice, 3 needs --confirm, 1 failed."""
    from locales import translator
    tr = translator(getattr(routing, "settings", {}))
    if routing.error:
        print(f"hearwire: {routing.error}", file=sys.stderr)
        return 1
    command, rest = argv[0], argv[1:]
    flags = {a for a in rest[:rest.index("--")] if a.startswith("--")} if "--" in rest else {a for a in rest if a.startswith("--")}
    sessions = fetch(routing)
    now = time.time()
    if command == "sessions":
        shown = sessions if "--all" in flags else [s for s in sessions if now - s.get("at", 0) <= LIVE_S]
        print("\n".join(listing(shown, now, tr)) or tr("sessions_empty"))
        return 0
    if any(localized.has_controls(arg) for arg in rest):
        print("hearwire: control characters in terminal message", file=sys.stderr)
        return 1
    if "--" in rest:
        cut = rest.index("--")
        address = " ".join(a for a in rest[:cut] if not a.startswith("--"))
        message = " ".join(rest[cut + 1:]).strip()
    else:
        address, message = split(" ".join(a for a in rest if not a.startswith("--")), sessions)
    if not message or len(message) > TEXT_MAX:
        print("hearwire: " + tr("tell_message", limit=TEXT_MAX), file=sys.stderr)
        return 1
    verdict, found = route(address, sessions, now)
    if verdict == "ask":
        print(tr("tell_ask"))
        print("\n".join(listing(found, now, tr)) or tr("sessions_none"))
        return 2
    if verdict == "none":
        print(tr("tell_none", address=address) + (tr("tell_closest") if found else ""))
        print("\n".join(listing(found or [s for s in sessions if now - s.get("at", 0) <= LIVE_S][:5], now, tr)))
        return 2
    if verdict == "tie":
        print(tr("tell_tie", address=address, count=len(found)))
        print("\n".join(listing(found, now, tr)))
        return 2
    target = found[0]
    if not route_kind(target):
        print(tr("tell_unroutable", target=label(target)))
        return 2
    print(tr("tell_to", target=label(target), message=message))
    if risky(message) and "--confirm" not in flags:
        print(tr("tell_risky"))
        return 3
    if "--dry-run" in flags:
        return 0
    result = send(routing, target, message, address=address, candidates=len(found))
    status = result.get("status")
    if status == "delivered":
        print(tr("tell_done"))
        return 0
    if status == "queued":
        if not result.get("unanswered", not result.get("detail")):
            print(result.get("detail") or "Queued.")
            return 0
        print(tr("tell_queued", machine=target.get("origin_name") or target["origin"]))
        return 1
    print(tr("tell_failed", target=label(target), detail=result.get("detail") or status))
    return 1
