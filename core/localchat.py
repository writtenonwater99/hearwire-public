"""Local chat: a plain conversation with a local Ollama model that Bella reads out. Stdlib only.

No tools, no shell, no file access: the model only ever sees the system prompt and the chat. It
gives a machine with no T3 and no subscription a complete path: speak or type a message, hear the
reply. Threads live in owner-only SQLite at ~/.hearwire/localchat.sqlite.

    hearwire agent --model qwen3:8b              talk in the terminal; Bella speaks each reply
    hearwire agent --model qwen3:8b --thread local:1a2b3c4d5e6f   continue a chat
    hearwire agent --list                        recent local chats

The phone starts one as agent "Local chat" (talkback.start_thread), and tell/read reach it by its
thread id like any other session.
"""
import json
import os
from pathlib import Path
import queue
import re
import sqlite3
import sys
import threading
import time
import urllib.error
import uuid
from weakref import WeakValueDictionary

from summary_backend import local_model, local_request

DB = Path(os.environ.get("HEARWIRE_LOCALCHAT_DB") or Path.home() / ".hearwire" / "localchat.sqlite")
URL = "http://127.0.0.1:11434"
ID = re.compile(r"local:[0-9a-f]{12}")
CONTEXT_TOKENS = 8192        # what we assume the model holds; Ollama's default context is smaller
REPLY_TOKENS = 1024          # kept free for the answer
CHARS_PER_TOKEN = 3.5        # a conservative estimate; we never call a tokenizer
TIMEOUT_S = 240
MAX_THREADS = 100
MAX_TURNS = 2048
TEXT_MAX = 16384
SYSTEM = ("You are a helpful assistant in a voice-first chat. Your reply is read aloud, so answer "
          "in plain sentences: no tables, no code unless asked, no markdown headings. Be clear and "
          "brief. You have no tools and cannot see the user's files or screen.")
THINK = re.compile(r"<think>.*?</think>\s*|^.*?</think>\s*", re.S)
_locks = WeakValueDictionary()
_locks_guard = threading.Lock()


def connect(path=None):
    path = Path(path or DB)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
    con = sqlite3.connect(str(path), timeout=5)
    con.execute("PRAGMA secure_delete = ON")
    con.executescript(
        "CREATE TABLE IF NOT EXISTS threads (id TEXT PRIMARY KEY, model TEXT NOT NULL, project TEXT, "
        "title TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL);"
        "CREATE TABLE IF NOT EXISTS turns (n INTEGER PRIMARY KEY AUTOINCREMENT, thread TEXT NOT NULL, "
        "role TEXT NOT NULL, text TEXT NOT NULL, status TEXT NOT NULL, at REAL NOT NULL);"
        "CREATE INDEX IF NOT EXISTS turns_thread ON turns(thread, n);")
    if con.execute("PRAGMA user_version").fetchone()[0] == 0:
        with con:
            con.execute("BEGIN IMMEDIATE")
            _prune(con)
            con.execute("UPDATE turns SET text = substr(text,1,?) WHERE length(text) > ?", (TEXT_MAX, TEXT_MAX))
            con.execute("UPDATE threads SET model = substr(model,1,256), project = substr(project,1,512) "
                        "WHERE length(model) > 256 OR length(project) > 512")
            con.execute("PRAGMA user_version = 1")
        if con.execute("PRAGMA freelist_count").fetchone()[0]:
            con.execute("VACUUM")
    return con


def _prune(con):
    con.execute("DELETE FROM threads WHERE id IN (SELECT id FROM threads "
                "ORDER BY updated DESC, rowid DESC LIMIT -1 OFFSET ?)", (MAX_THREADS,))
    con.execute("DELETE FROM turns WHERE thread NOT IN (SELECT id FROM threads)")
    _trim_turns(con)


def _trim_turns(con):
    con.execute("DELETE FROM turns WHERE n <= (SELECT n FROM turns ORDER BY n DESC LIMIT 1 OFFSET ?)",
                (MAX_TURNS,))


def delete(tid, path=None):
    """Delete a single chat and its turns in one transaction."""
    with connect(path) as con:
        count = con.execute("DELETE FROM threads WHERE id = ?", (tid,)).rowcount
        con.execute("DELETE FROM turns WHERE thread = ?", (tid,))
    return bool(count)


def clear(path=None):
    """Delete all local chats and return the number of threads removed."""
    with connect(path) as con:
        return _clear_history(con)


def _clear_history(con):
    count = con.execute("DELETE FROM threads").rowcount
    con.execute("DELETE FROM turns")
    return count


def history_usage(path, *, remove=False):
    from contextlib import closing

    with closing(connect(path) if remove else sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)) as con:
        with con:
            con.execute("BEGIN IMMEDIATE" if remove else "BEGIN")
            threads, metadata = con.execute(
                "SELECT count(*), coalesce(sum(length(CAST(id || model || coalesce(project,'') || title AS BLOB))), 0) "
                "FROM threads").fetchone()
            turns, text = con.execute(
                "SELECT count(*), coalesce(sum(length(CAST(thread || role || text || status AS BLOB))), 0) "
                "FROM turns").fetchone()
            if remove:
                _clear_history(con)
    return dict(count=threads + turns, bytes=metadata + text, **({"failed": 0} if remove else {}))


def create(model, project=None, title="", path=None):
    tid = "local:" + uuid.uuid4().hex[:12]
    now = time.time()
    with connect(path) as con:
        con.execute("INSERT INTO threads VALUES (?,?,?,?,?,?)",
                    (tid, str(model)[:256], str(project)[:512] if project is not None else None, " ".join(str(title).split())[:60] or "Local chat", now, now))
        _prune(con)
    return tid


def thread(tid, path=None):
    with connect(path) as con:
        row = con.execute("SELECT id, model, project, title FROM threads WHERE id = ?", (tid,)).fetchone()
    return dict(zip(("id", "model", "project", "title"), row)) if row else None


def threads(path=None, limit=20):
    with connect(path) as con:
        rows = con.execute("SELECT id, model, title, updated FROM threads ORDER BY updated DESC LIMIT ?",
                           (limit,)).fetchall()
    return [dict(zip(("id", "model", "title", "updated"), r)) for r in rows]


def messages(tid, limit=30, path=None):
    """The chat as the phone reads it: user and assistant turns, oldest first."""
    with connect(path) as con:
        rows = con.execute("SELECT role, text FROM turns WHERE thread = ? AND status = 'done' "
                           "ORDER BY n DESC LIMIT ?", (tid, limit)).fetchall()
    return [dict(role=r, text=t) for r, t in reversed(rows)]


def recover(path=None):
    """After a restart, a question still waiting for its answer is marked interrupted, never
    silently asked again."""
    with connect(path) as con:
        con.execute("UPDATE turns SET status = 'interrupted' WHERE status = 'pending'")


def fit(turns, budget_chars):
    """The newest complete exchanges that fit, oldest first. The current question always stays."""
    kept, size = [], 0
    for turn in reversed(turns):
        size += len(turn["content"]) + 16
        if kept and size > budget_chars:
            break
        kept.insert(0, turn)
    while kept and kept[0]["role"] != "user":   # never start mid-exchange
        kept.pop(0)
    return kept


def strip_reasoning(text):
    return THINK.sub("", text or "").strip()


def complete(model, chat, url=URL, timeout=TIMEOUT_S):
    """One answer from Ollama's OpenAI-compatible endpoint on loopback, no proxies."""
    if not local_model(model):
        raise ValueError("select an installed local Ollama model")
    body = json.dumps(dict(model=model, messages=chat, stream=False,
                           options=dict(num_ctx=CONTEXT_TOKENS))).encode()
    with local_request(url.rstrip("/") + "/v1/chat/completions", data=body, timeout=timeout) as response:
        data = json.loads(response.read(4_194_304))
    return data["choices"][0]["message"]["content"] or ""


def _lock(tid):
    with _locks_guard:
        lock = _locks.get(tid)
        if lock is None:
            lock = threading.Lock()
            _locks[tid] = lock
        return lock


def reply(tid, text, path=None, ask=complete, speak=None):
    """(ok, answer or error). Serialized per thread: a second message waits for the first answer."""
    info = thread(tid, path)
    if not info:
        return False, "no such local chat"
    text = str(text or "").strip()[:TEXT_MAX]
    if not text:
        return False, "empty message"
    with _lock(tid):
        with connect(path) as con:
            con.execute("BEGIN IMMEDIATE")
            if not con.execute("SELECT 1 FROM threads WHERE id = ?", (tid,)).fetchone():
                return False, "no such local chat"
            cur = con.execute("INSERT INTO turns (thread, role, text, status, at) VALUES (?,?,?,?,?)",
                              (tid, "user", text, "pending", time.time()))
            question = cur.lastrowid
            _trim_turns(con)
            rows = con.execute("SELECT role, text FROM turns WHERE thread = ? AND (status = 'done' OR n = ?) "
                               "ORDER BY n", (tid, question)).fetchall()
        history = [dict(role=r, content=t) for r, t in rows]
        budget = int((CONTEXT_TOKENS - REPLY_TOKENS) * CHARS_PER_TOKEN) - len(SYSTEM)
        answer, error = None, None
        for attempt in (budget, budget // 2):        # on overflow drop the oldest half once
            try:
                answer = strip_reasoning(ask(info["model"], [dict(role="system", content=SYSTEM)] + fit(history, attempt)))
                break
            except urllib.error.HTTPError as exc:
                error = "context_limit" if exc.code in (400, 413) else f"ollama said {exc.code}"
                if error != "context_limit":
                    break
            except (OSError, ValueError, KeyError, IndexError) as exc:
                error = f"local model unavailable: {exc}"[:200]
                break
        with connect(path) as con:
            if answer:
                if not con.execute("UPDATE turns SET status = 'done' WHERE n = ?", (question,)).rowcount:
                    return False, "local chat question removed"
                con.execute("INSERT INTO turns (thread, role, text, status, at) VALUES (?,?,?,?,?)",
                            (tid, "assistant", answer[:TEXT_MAX], "done", time.time()))
                _trim_turns(con)
                con.execute("UPDATE threads SET updated = ? WHERE id = ?", (time.time(), tid))
            else:
                con.execute("UPDATE turns SET status = 'failed' WHERE n = ?", (question,))
    if not answer:
        return False, error or "the model gave an empty answer"
    if speak:
        speak(dict(thread=tid, title=info["title"], text=answer, source="local"))
    return True, answer


class Worker:
    """One background queue per thread, so a phone message returns at once and is answered in order."""

    def __init__(self, speak, path=None):
        self.speak, self.path, self.queues = speak, path, {}
        self.guard = threading.Lock()
        recover(path)

    def submit(self, tid, text):
        with self.guard:
            q = self.queues.get(tid)
            if q is None:
                q = self.queues[tid] = queue.Queue()
                threading.Thread(target=self._run, args=(tid, q), name=f"local-{tid}", daemon=True).start()
        q.put(text)

    def _run(self, tid, q):
        while True:
            text = q.get()
            try:
                reply(tid, text, self.path, speak=self.speak)
            except Exception:
                pass


_worker = None


def worker(speak):
    global _worker
    if _worker is None:
        _worker = Worker(speak)
    return _worker


def cli(argv, tr=None):
    import argparse
    import talkback
    if tr is None:
        from locales import translator
        tr = translator({})
    p = argparse.ArgumentParser(prog="hearwire agent", description=tr("agent_desc"))
    p.add_argument("--model", help=tr("agent_model"))
    p.add_argument("--thread", help=tr("agent_thread"))
    p.add_argument("--quiet", action="store_true", help=tr("agent_quiet"))
    actions = p.add_mutually_exclusive_group()
    actions.add_argument("--delete", metavar="THREAD", help="Delete one local chat")
    actions.add_argument("--clear", action="store_true", help="Delete all local chats")
    actions.add_argument("--list", action="store_true", help=tr("agent_list"))
    args = p.parse_args(argv)
    if args.delete is not None:
        if not delete(args.delete):
            print(tr("agent_missing"), file=sys.stderr)
            return 2
        return 0
    if args.clear:
        print(f"Deleted {clear()} local chats.")
        return 0
    if args.list:
        for t in threads():
            print(f"{t['id']}  {t['model']:<14} {t['title']}")
        return 0
    if args.thread:
        if not ID.fullmatch(args.thread) or not thread(args.thread):
            print(tr("agent_missing"), file=sys.stderr)
            return 2
        tid = args.thread
    else:
        import catalog
        installed = [m["id"] for m in catalog.ollama_models()]
        if not installed:
            print(tr("agent_ollama"), file=sys.stderr)
            return 2
        model = args.model or installed[0]
        if model not in installed:
            print(tr("agent_model_missing", model=model, installed=", ".join(installed)), file=sys.stderr)
            return 2
        tid = None
    if not sys.stdout.isatty():
        sys.stdout.reconfigure(encoding="utf-8")     # piped on Windows: not the ANSI code page
    speak = None if args.quiet else talkback.speak_reply
    print(tr("agent_start", thread=" " + tid if tid else ""))
    while True:
        try:
            text = input("> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not text:
            return 0
        if tid is None:
            tid = create(model, title=text)
            print(f"({tid})")
        ok, answer = reply(tid, text, speak=speak)
        print(answer if ok else f"[{answer}]")
