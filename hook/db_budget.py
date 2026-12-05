"""One 50 ms SQLite budget shared by all reads in an agent hook event."""
from contextlib import closing, contextmanager
from contextvars import ContextVar
import os
import sqlite3
import time


_active = ContextVar("hook_db_budget", default=None)
# On Windows a single nonblocking SQLite VFS attempt can itself take ~31 ms
# under an exclusive file lock. Leave room for the next attempt and its pause.
_RETRY_HEADROOM = .036 if os.name == "nt" else .004


class Budget:
    def __init__(self):
        self.deadline = None
        self.blocked = False
        self.identity = {}

    def remaining(self):
        now = time.perf_counter()
        if self.deadline is None:
            self.deadline = now + .05
        remaining = self.deadline - now
        if remaining <= 0:
            self.blocked = True
        return 0 if self.blocked else remaining

    def expired(self):
        return not self.remaining()


def busy(exc):
    return getattr(exc, "sqlite_errorcode", 0) & 0xff in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


class _HookConnection(sqlite3.Connection):
    def execute(self, sql, parameters=()):
        while True:
            if self.budget.expired():
                raise sqlite3.OperationalError("hook database time budget exceeded")
            try:
                return super().execute(sql, parameters)
            except sqlite3.OperationalError as exc:
                remaining = self.budget.remaining()
                if not busy(exc):
                    raise
                if remaining <= _RETRY_HEADROOM:
                    self.budget.blocked = True
                    raise
                # SQLite's busy timer can overshoot on Windows. Retry within the
                # shared deadline instead of giving every connection its own wait.
                time.sleep(.004)


@contextmanager
def event(log):
    budget = Budget()
    token = _active.set(budget)
    try:
        yield
    finally:
        _active.reset(token)
        if budget.blocked:
            log("hook database busy or time budget exceeded")


def blocked():
    budget = _active.get()
    return budget is not None and budget.blocked


def note_error(exc):
    budget = _active.get()
    if budget is not None and busy(exc):
        budget.blocked = True


def read_identity(uri, sql, arg):
    """Retain exact source IDs and titles already read during this hook event.

    The origin may spend longer than the SQLite budget waiting for the hub to
    select its speaker. Reuse a successful read without opening the DB again.
    Each new hook event starts fresh, so renames don't require invalidation.
    """
    budget = _active.get()
    key = (uri, sql, arg)
    if budget is not None and key in budget.identity:
        return budget.identity[key]
    with closing(connect(uri)) as con:
        row = con.execute(sql, (arg,)).fetchone()
    value = row[0] if row and isinstance(row[0], str) else None
    if budget is not None and value:
        budget.identity[key] = value
    return value


def connect(uri):
    budget = _active.get()
    if budget is None:
        return sqlite3.connect(uri, uri=True, timeout=.2)
    if budget.expired():
        raise sqlite3.OperationalError("hook database time budget exceeded")
    connection = sqlite3.connect(uri, uri=True, timeout=0, factory=_HookConnection)
    connection.budget = budget
    connection.set_progress_handler(budget.expired, 100)
    return connection
