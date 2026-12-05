"""Foreground standalone conversation host. The hub claims each turn before native dispatch."""
import argparse
import base64
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import stat
import sys
import threading
import time
import uuid

from mcp_backend import _binding, _private_json, enrollment_fingerprint
from mcp_cli import _provider_command
from mcp_server import ToolError
from mcp_transport import Transport
from settings_lock import settings_lock


class Unconfirmed(Exception):
    pass


def _private_file(path):
    if os.name == "nt":
        from windows_acl import create_private_file
        return create_private_file(path, owner_only=True)
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb")


def _check_path(path, directory):
    from delivery_receipts import Ledger
    if any(p.is_symlink() or p.is_junction() for p in (path, *path.parents)):
        raise ValueError("Unexpected linked conversation state path.")
    info = path.lstat()
    if directory and not stat.S_ISDIR(info.st_mode) or not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
        raise ValueError("Unexpected conversation state file type.")
    Ledger.check_private(path, info, directory=directory)


def state_dir(credentials, key, create):
    folder = credentials.parent / ("managed-" + key)
    if any(p.is_symlink() or p.is_junction() for p in folder.parents):
        raise ValueError("Unexpected linked conversation state path.")
    if create:
        if os.name == "nt":
            from windows_acl import create_private_directory
            create_private_directory(folder, owner_only=True)
        else:
            folder.mkdir(mode=0o700)
    _check_path(folder, True)
    return folder


def binding_file(folder, binding):
    path = folder / ("session-" + binding["thread"][4:] + ".json")
    # A killed previous host can leave its expired binding. Its contents must
    # match this owner-only session before replacing it under the instance lock.
    if path.exists():
        old = _private_json(path, credentials=False)
        if old.get("thread") != binding["thread"] or not old.get("managed"):
            raise ValueError("Unexpected previous session binding.")
        path.unlink()
    with _private_file(path) as output:
        output.write(json.dumps(binding).encode())
    return path


def initialize(db, provider, title, project, artifacts, authority, thread):
    with db:
        db.execute("""CREATE TABLE host (provider TEXT, title TEXT, project TEXT, artifacts TEXT, authority TEXT,
            thread TEXT, proof TEXT, native TEXT, first INTEGER, turn TEXT, reply TEXT)""")
        native = str(uuid.uuid4()) if provider == "claude" else None
        db.execute("INSERT INTO host VALUES(?,?,?,?,?,?,?,?,1,NULL,NULL)",
                   (provider, title, str(project), str(artifacts), authority, thread, secrets.token_urlsafe(32), native))


@contextmanager
def heartbeat(open_session):
    stopped = threading.Event()
    def renew():
        while not stopped.wait(8):
            try:
                open_session()
            except ToolError:
                pass  # The authoritative lease expires if connectivity is lost.
    worker = threading.Thread(target=renew, daemon=True)
    worker.start()
    try:
        yield
    finally:
        stopped.set()
        worker.join(5)


def host_loop(db, transport, command, expires, *, recover=None, poll=2, run_turn=None, once=False):
    from managed_provider import TurnError
    if run_turn is None:
        from managed_provider import run_turn
    host = db.execute("SELECT * FROM host").fetchone()
    if host["turn"] == "retired":
        raise Unconfirmed("This host closed after an unconfirmed first turn. Start a new managed conversation.")
    scope = dict(thread=host["thread"], proof=host["proof"])
    def request(op, **fields):
        delay = 1
        while True:
            try:
                return transport.request("POST", "managed", dict(scope, op=op, **fields))
            except ToolError as exc:
                if exc.code != "unavailable" or once or op == "close" or time.time() + delay >= expires:
                    raise
                if delay == 1:
                    print("Lost the hub connection. Reconnecting to the same conversation.", file=sys.stderr)
                time.sleep(delay)
                delay = min(15, delay * 2)
    def open_session():
        return request("open", title=host["title"], agent=host["provider"])
    def renew():
        # A short heartbeat must stop with its native turn, even during a disconnection.
        return transport.request("POST", "managed", dict(scope, op="open", title=host["title"], agent=host["provider"]))
    opened = open_session()
    try:
        if opened.get("status") != "ready":
            raise ValueError("Hub does not support a managed phone conversation.")
        if recover and host["turn"] != "ack:" + recover:
            matches = opened.get("claimed") == recover or (
                host["turn"] == recover and opened.get("cleared") == recover)
            if (not matches or host["turn"] not in (None, recover)
                    or host["reply"] is not None):
                raise ValueError("Recovery ID does not match the outstanding unconfirmed turn.")
            with db:
                db.execute("UPDATE host SET turn=?", ("ack:" + recover,))
        pending_ack = db.execute("SELECT turn FROM host").fetchone()[0]
        if pending_ack and pending_ack.startswith("ack:"):
            # Without a confirmed native session there is no safe resume target.
            request("finish", id=pending_ack[4:], outcome="unconfirmed", text="")
            if host["first"]:
                with db:
                    db.execute("UPDATE host SET turn='retired'")
                raise Unconfirmed("First turn was unconfirmed. Start a new managed conversation.")
            with db:
                db.execute("UPDATE host SET turn=NULL")
        while time.time() < expires:
            host = db.execute("SELECT * FROM host").fetchone()
            if host["reply"] is not None:
                ack = request("finish", id=host["turn"], outcome="replied", text=host["reply"])
                if ack.get("status") not in ("recorded", "cleared"):
                    raise ValueError("Missing reply receipt.")
                with db:
                    db.execute("UPDATE host SET turn=NULL,reply=NULL")
                if once:
                    return
                continue
            if host["turn"]:
                raise Unconfirmed("Check the original provider session. Outstanding turn: " + host["turn"])
            item = request("next")
            if item.get("status") == "waiting":
                if once:
                    return
                time.sleep(poll)
                continue
            ident = item.get("id")
            if not isinstance(ident, str) or len(ident) != 32 or uuid.UUID(ident).hex != ident:
                raise ValueError("Hub returned an invalid managed turn.")
            if item.get("status") == "claimed":
                raise Unconfirmed("Check the original provider session. Outstanding turn: " + ident)
            if item.get("status") != "turn":
                raise ValueError("Hub returned an unexpected managed turn.")
            with db:
                db.execute("UPDATE host SET turn=?", (ident,))
            try:
                images = [base64.b64decode(i, validate=True) for i in item["images"]]
                with heartbeat(renew):
                    native, reply = run_turn(host["provider"], session_id=host["native"], cwd=host["project"],
                                            text=item["text"], images=images, first=bool(host["first"]), mcp_command=command)
                if not isinstance(reply, str) or not reply.strip():
                    raise ValueError("No final reply")
                # The hub accepts at most 16 KiB of UTF-8. Preserve the boundary
                # visibly when a provider returns a longer completion.
                if len(reply.encode("utf8")) > 16000:
                    reply = reply.encode("utf8")[:15996].decode("utf8", "ignore") + "…"
                with db:
                    db.execute("UPDATE host SET native=?,first=0,reply=?", (native, reply))
            except (KeyError, TypeError, ValueError, TurnError) as exc:
                raise Unconfirmed("Check the original provider session. Outstanding turn: " + ident) from exc
    finally:
        try:
            request("close")
        except ToolError:
            pass


def cli(argv):
    parser = argparse.ArgumentParser(prog="hearwire mcp host", description="Host an enrolled standalone phone conversation in this terminal.")
    parser.add_argument("provider", nargs="?", choices=("codex", "claude"))
    parser.add_argument("--title")
    parser.add_argument("--artifacts", type=Path)
    parser.add_argument("--allow-thread-cards", action="store_true",
                        help="Allow only ordinary questions, shared images and HTML previews without a second provider prompt, for this host run.")
    parser.add_argument("--continue", dest="previous", type=uuid.UUID, metavar="HOST_ID")
    parser.add_argument("--acknowledge-uncertain", metavar="TURN_ID")
    args = parser.parse_args(argv)
    if args.previous:
        if args.provider or args.title or args.artifacts:
            parser.error("A continued host uses its saved provider, project and artifacts.")
    elif not (args.provider and args.title and args.artifacts) or args.acknowledge_uncertain:
        parser.error("A new host needs a provider, --title and --artifacts.")
    credentials = Path.home() / ".hearwire" / "mcp-relay.json"
    try:
        from conversation_grants import LOCAL, selected, session_id
        enrollment_path = selected(credentials) if not args.previous else None
        if args.allow_thread_cards and enrollment_path is not None and enrollment_path.name != LOCAL:
            parser.error("--allow-thread-cards requires a conversation-only enrollment")
        initial = _private_json(enrollment_path) if enrollment_path else None
        key = args.previous.hex if args.previous else session_id(enrollment_path, initial["token"])
        thread = "mcp:" + key
        expires = time.time() + 8*3600
        if not args.previous:
            _binding(dict(thread=thread, title=args.title, agent=args.provider, artifacts=str(args.artifacts), expires=expires))
        folder = state_dir(credentials, key, not args.previous)
        with settings_lock(folder / "host"):
            state = folder / "state.sqlite"
            if not args.previous:
                _private_file(state).close()
            _check_path(state, False)
            with closing(sqlite3.connect(state)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA synchronous=FULL")
                db.execute("PRAGMA secure_delete=ON")
                previous = db.execute("SELECT authority FROM host").fetchone()[0] if args.previous else None
                if args.previous:
                    enrollment_path = selected(credentials, previous)
                if args.allow_thread_cards and enrollment_path.name != LOCAL:
                    raise ValueError("Thread cards require a conversation-only enrollment.")
                creds = _private_json(enrollment_path) if args.previous else initial
                if set(creds) != {"url", "token"}:
                    raise ValueError("Invalid origin enrollment.")
                transport = Transport(creds["url"], creds["token"])
                authority = enrollment_fingerprint(creds)
                if not args.previous:
                    initialize(db, args.provider, args.title, Path.cwd().resolve(), args.artifacts, authority, thread)
                host = db.execute("SELECT * FROM host").fetchone()
                if host["authority"] != authority or host["thread"] != thread:
                    raise ValueError("The origin enrollment changed.")
                provider = host["provider"]
                executable = shutil.which(provider + (".exe" if os.name == "nt" else ""))
                if not executable or not Path(host["project"]).is_dir():
                    raise ValueError("Provider executable or saved project is unavailable.")
                binding = dict(thread=thread, title=host["title"], agent=provider, artifacts=host["artifacts"],
                               expires=expires, managed=True, conversation_only=True, enrollment=authority)
                _binding(binding)
                path = binding_file(folder, binding)
                try:
                    command = _provider_command(executable, provider, path, None, thread_cards=args.allow_thread_cards)
                    print(f"Hosting {host['title']}. To reopen this conversation, run hearwire mcp host --continue {key}", flush=True)
                    host_loop(db, transport, command, expires, recover=args.acknowledge_uncertain)
                finally:
                    path.unlink(missing_ok=True)
    except Unconfirmed as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except (KeyError, OSError, TypeError, ValueError, sqlite3.Error, ToolError):
        print("Cannot open the managed conversation. Check the enrolled hub, saved host, project and supported provider CLI.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0
