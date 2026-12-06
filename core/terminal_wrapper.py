"""Opt-in terminal wrapper. The local keyboard controls speech and staged Tell drafts.

Ctrl-] inserts the displayed draft only at a locally verified, echoing Unix
line editor. The operator checks the prompt first and submits manually. Other
terminals display the draft for retyping. Ctrl-^ speaks the latest plain line.
"""
if __name__ == "__main__":  # run by path from core/: hook/ and desktop/ live at the checkout root
    import sys as _sys
    from os.path import abspath as _abspath, dirname as _dirname
    if _dirname(_dirname(_abspath(__file__))) not in _sys.path:
        _sys.path.insert(1, _dirname(_dirname(_abspath(__file__))))
import codecs
import contextlib
import json
import os
from pathlib import Path
import queue
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid

from terminal_pty import UnixPTY, WindowsPTY
from router_language import has_controls

SESSION = re.compile(r"pty-[0-9a-f]{32}")
LEASE = 15
DRAFT_TTL = 60
SPEAK_KEY = b"\x1e"
PASTE_KEY = b"\x1d"


def _path(session):
    return Path.home() / ".hearwire" / "terminal" / (session + ".db")


def _open(path, *, timeout=1):
    return sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=timeout)


MARK_WAIT = .25     # the wrapper's own writes last milliseconds; a wedged mailbox must not stall the hook


def mark_native_output(session, *, final):
    """A start is only a hint that an asynchronous final hook might follow."""
    if not SESSION.fullmatch(session):
        return
    path = _path(session)
    deadline = time.monotonic() + MARK_WAIT
    # Retry brief heartbeat contention ourselves. SQLite's busy timeout can
    # exceed the hook's wait budget on Windows.
    while time.monotonic() < deadline:
        try:
            with contextlib.closing(_open(path, timeout=0)) as db, db:
                db.execute("UPDATE mailbox SET native_output=MAX(native_output, ?)", (2 if final else 1,))
            return
        except sqlite3.Error as exc:
            if (getattr(exc, "sqlite_errorcode", 0) & 0xff) != sqlite3.SQLITE_BUSY:
                return  # An asynchronous hook can run after the mailbox has closed.
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(.01, remaining))


def _has_native_final(db, agent):
    state = db.execute("SELECT native_output FROM mailbox").fetchone()[0]
    if not state and agent.casefold() != "claude":
        return False
    # Claude's installed Stop hook runs asynchronously. Give it a short window
    # after process exit, then read the line if the hook was absent or failed.
    deadline = time.monotonic() + 1
    while state < 2 and time.monotonic() < deadline:
        time.sleep(.05)
        state = db.execute("SELECT native_output FROM mailbox").fetchone()[0]
    return state == 2


def _plain(text):
    return (isinstance(text, str) and 0 < len(text) <= 4000 and not has_controls(text)
            and text.isprintable() and bool(text.strip()))


_ACCEPTS_DRAFT = "heartbeat BETWEEN ? AND ? AND (draft IS NULL OR received < ?)"


def draft_available(session):
    if not isinstance(session, str) or not SESSION.fullmatch(session):
        return False
    now = time.time()
    try:
        with contextlib.closing(_open(_path(session))) as db:
            return db.execute("SELECT 1 FROM mailbox WHERE " + _ACCEPTS_DRAFT,
                              (now - LEASE, now + 1, now - DRAFT_TTL)).fetchone() is not None
    except sqlite3.Error:
        return False


def deliver(session, text):
    """Stage one printable draft on its origin machine. True means staged."""
    if not isinstance(session, str) or not SESSION.fullmatch(session) or not _plain(text):
        return False, "invalid terminal session or draft (one printable line required)"
    now = time.time()
    try:
        with contextlib.closing(_open(_path(session))) as db, db:
            changed = db.execute("UPDATE mailbox SET draft=?, received=? WHERE " + _ACCEPTS_DRAFT,
                                 (text, now, now - LEASE, now + 1, now - DRAFT_TTL)).rowcount
    except sqlite3.Error:
        changed = 0
    if changed:
        return True, "staged for local review in the terminal"
    return False, "terminal unavailable or another draft awaits local review"


@contextlib.contextmanager
def _mailbox(session):
    path = _path(session)
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    try:
        with contextlib.closing(_open(path)) as db:
            db.execute("PRAGMA secure_delete=ON")
            db.execute("CREATE TABLE mailbox (heartbeat REAL, draft TEXT, received REAL, native_output INTEGER DEFAULT 0)")
            db.execute("INSERT INTO mailbox (heartbeat, received) VALUES (?, 0)", (time.time(),))
            db.commit()
            yield db
    finally:
        path.unlink(missing_ok=True)


# Allow only presentation sequences seen in ordinary line output. An OSC title
# or other control string may span lines. A partial/unknown escape excludes the
# entire capture. Never attempt to reconstruct text from a screen-oriented TUI.
_STYLE = re.compile(r"\x1b\[(?:[0-9;]*m|\?(?:25|9001|1004)[hl]|2J|H|K)")
_TITLE = re.compile(r"\x1b\]0;[^\x00-\x1f\x7f]*?(?:\x07|\x1b\\)")


def _last_line(raw):
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return ""
    cleaned = _STYLE.sub("", _TITLE.sub("", text)).replace("\r\n", "\n")
    if has_controls(cleaned.replace("\n", "")) or any(
            not (line.isprintable() or not line) for line in cleaned.split("\n")):
        return ""
    lines = cleaned.strip().split("\n")
    last = lines[-1].strip()
    return last if 0 < len(last) <= 500 and any(c.isalpha() for c in last) else ""


def _event(session, agent, text=""):
    event = dict(session_id=session, _source=agent, _title=Path.cwd().name, cwd=os.getcwd(),
                 hook_event_name="Stop" if text else "SessionStart")
    if text:
        event["last_assistant_message"] = text
    env = os.environ.copy()
    for key in ("TMUX_PANE", "T3CODE_THREAD_ID", "HEARWIRE_FROM_RELAY"):
        env.pop(key, None)
    try:
        subprocess.run([sys.executable, __file__, "--hook"], input=json.dumps(event).encode(),
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env, timeout=10,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=True)
    except (OSError, subprocess.SubprocessError):
        _notice("Hearwire could not process the session event.")


@contextlib.contextmanager
def _keyboard():
    if not sys.stdin.isatty():
        yield lambda: b""
        return
    if os.name == "nt":
        import ctypes as c
        import msvcrt
        from ctypes import wintypes as w
        k = c.windll.kernel32
        with contextlib.ExitStack() as restore:
            for stream, output in ((sys.stdin, False), (sys.stdout, True)):
                if not stream.isatty():
                    continue
                handle = w.HANDLE(msvcrt.get_osfhandle(stream.fileno()))
                old = w.DWORD()
                if not k.GetConsoleMode(handle, c.byref(old)):
                    raise c.WinError()
                mode = old.value | 5 if output else (old.value & ~7) | 0x0200
                if not k.SetConsoleMode(handle, mode):
                    raise c.WinError()
                restore.callback(k.SetConsoleMode, handle, old.value)
            source = w.HANDLE(msvcrt.get_osfhandle(sys.stdin.fileno()))
            chunks = queue.Queue(maxsize=8)
            stop = threading.Event()

            def pump():
                # ReadConsoleW in VT input mode preserves arrow/function keys.
                buffer = (c.c_uint16 * 1024)()
                count = w.DWORD()
                decoder = codecs.getincrementaldecoder("utf-16-le")("replace")
                while not stop.is_set():
                    if not k.ReadConsoleW(source, buffer, len(buffer), c.byref(count), None):
                        break
                    data = decoder.decode(bytes(buffer)[:count.value * 2]).encode()
                    while not stop.is_set():
                        try:
                            chunks.put(data, timeout=.05)
                            break
                        except queue.Full:
                            pass

            def read():
                try:
                    return chunks.get_nowait()
                except queue.Empty:
                    return b""

            thread = threading.Thread(target=pump, daemon=True)
            thread.start()
            k.OpenThread.restype = w.HANDLE
            thread_handle = w.HANDLE(k.OpenThread(0x0001, False, thread.native_id))
            try:
                yield read
            finally:
                stop.set()
                if thread_handle:
                    # A read may begin while cancellation is in flight.
                    while thread.is_alive():
                        k.CancelSynchronousIo(thread_handle)
                        thread.join(.05)
                    k.CloseHandle(thread_handle)
        return
    import select
    import termios
    import tty
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        yield lambda: os.read(fd, 8192) if select.select([fd], [], [], 0)[0] else b""
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def _notice(text):
    print("\r\n[Hearwire] " + text, file=sys.stderr, flush=True)


def _operate(command, session, db, read_key):
    agent = Path(command[0]).stem[:120]
    size = shutil.get_terminal_size()
    child = (WindowsPTY if os.name == "nt" else UnixPTY)(command, size, session)
    captured = bytearray()
    overflow = False
    ended = threading.Event()
    display_error = []
    stream = sys.stdout.buffer

    def drain():
        nonlocal overflow
        try:
            while chunk := child.read():
                if not overflow:
                    if len(captured) + len(chunk) <= 65536:
                        captured.extend(chunk)
                    else:
                        overflow = True
                        captured.clear()
                if not display_error:
                    try:
                        stream.write(chunk)
                        stream.flush()
                    except OSError as exc:
                        # Continue draining while ClosePseudoConsole flushes.
                        display_error.append(exc)
        except OSError as exc:
            display_error.append(exc)
        finally:
            ended.set()

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    try:
        _event(session, agent)
        _notice("Tell arrives here for local review. Ctrl-^ speaks a plain output line.")
        next_poll = next_lease = 0
        draft = None
        seen = None
        interacted = False
        while (status := child.poll()) is None:
            if display_error:
                raise display_error[0]
            now = time.time()
            if now >= next_poll:
                new_size = shutil.get_terminal_size()
                if new_size != size:
                    size = new_size
                    child.resize(size)
                if now >= next_lease:
                    with db:
                        db.execute("UPDATE mailbox SET heartbeat=?, draft=CASE WHEN received < ? "
                                   "THEN NULL ELSE draft END", (now, now - DRAFT_TTL))
                    next_lease = now + 3
                draft, stamp = db.execute("SELECT draft, received FROM mailbox").fetchone()
                if draft and stamp >= now - DRAFT_TTL and stamp != seen:
                    seen = stamp
                    _notice("Tell draft: " + draft)
                    if child.paste_safe(draft.encode()):
                        _notice("At an ordinary text prompt, press Ctrl-] to insert. Submit manually.")
                    else:
                        _notice("Retype at an ordinary text prompt if desired.")
                next_poll = now + .2
            key = read_key()
            if key:
                interacted = True
                if key == SPEAK_KEY:
                    line = _last_line(bytes(captured))
                    if line:
                        _event(session, agent, line)
                elif key == PASTE_KEY:
                    if draft and seen is not None and now - DRAFT_TTL <= seen <= now and child.paste_safe(draft.encode()):
                        with db:
                            take = db.execute("UPDATE mailbox SET draft=NULL WHERE received=? AND draft=?",
                                              (seen, draft)).rowcount
                        if take:
                            child.write(draft.encode())
                            draft = None
                else:
                    child.write(key)
            else:
                time.sleep(.01)
        if os.name == "nt":
            child.finish()
        if ended.wait(1) and not display_error and status == 0 and not interacted and not overflow:
            line = _last_line(bytes(captured))
            if line and not _has_native_final(db, agent):
                _event(session, agent, line)
        return status if status >= 0 else 128 - status
    finally:
        child.close()
        reader.join(timeout=1)


def run(command):
    """Run an explicit argument vector in a local PTY and return its exit code."""
    if not isinstance(command, (tuple, list)) or not command or not all(
            isinstance(arg, str) and "\x00" not in arg for arg in command) or not command[0]:
        raise ValueError("pass an executable and its arguments")
    session = "pty-" + uuid.uuid4().hex
    with _mailbox(session) as db, _keyboard() as read_key:
        return _operate(command, session, db, read_key)


def _hook():
    # Reuse the hook's registry, deferred relay and final-reply queue. Supply
    # this executable's agent identity for standalone voice selection.
    from hearwire import speak

    os.umask(0o077)
    event = speak.read_event()
    if not SESSION.fullmatch(event.get("session_id", "")):
        return
    final = event.get("hook_event_name") == "Stop"
    if final and (os.environ.get(speak.GUARD_ENV) or os.path.exists(speak.OFF)
                  or speak._muted(event["session_id"])):
        return
    if speak.defer(event, __file__) or speak.forward_if_owned_elsewhere(event):
        return
    if final:
        speak._speak_final(event, event["_source"])


if __name__ == "__main__" and sys.argv[1:2] in (["--hook"], ["--event"]):
    _hook()

