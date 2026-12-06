"""Short-lived, pairing-bound acknowledgments for opt-in app writes."""

from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import stat
import time

import hub_store as store
from settings_lock import settings_lock


HEADER = "Idempotency-Key"
BASE = "/v1/delivery-receipts"
KEY = re.compile(r"[0-9a-f]{32}")
TTL_S = 900
PAIR_LIMIT = 256
TOTAL_LIMIT = 4096
MAX_DB_BYTES = 8 * 1024 * 1024
HUB_PORT = 3790
ARTIFACT_SUFFIXES = ("-journal", "-wal", "-shm", "")
STAGING_SUFFIXES = (".init-journal", ".init")
UNKNOWN = {"outcome": "unknown"}
UNCERTAIN = {"start_pending", "start_uncertain", "relay_timeout", "machine_timeout", "machine_failed", "photo_unconfirmed",
             "answer_unconfirmed", "tell_unconfirmed"}
# Only controlled protocol words can become durable. An error or detail from an adapter may contain text.
CODES = set("""
    answer_unconfirmed tell_unconfirmed photo_unconfirmed photo_prepare_failed photo_runtime thread_runtime write_refused
    access_unavailable unverified_session question_changed question_closed
    already_resolved authentication_required bad_answer bad_signature body_too_large busy card_closed
    closed confirmation_required device_auth_required disabled expired forbidden invalid_input invalid_trigger
    invalid_wake_request language_unavailable machine_failed machine_timeout machine_unavailable no_agent
    no_hearwire_project not_enabled not_found rate_limited relay_timeout reply_target_unavailable
    risky snapshot_changed stale_card stale_catalog start_pending start_uncertain unavailable unknown_card
    unsupported unsupported_media upload_timeout verification_unavailable voice_refused wake_busy
    wake_confirmation_required wake_playback_active wake_ticket_expired wake_ticket_invalid wake_ticket_mismatch wake_ticket_required
    wake_ticket_reused wake_ticket_used
    window_unavailable adapter_failed
""".split())
STATES = {"answered", "denied", "approve_pending", "approved"}
# Speech-command results that are known to have done nothing. Any other result
# that is not "ok" may have acted, so its receipt says the outcome is unknown.
SPEECH_REFUSALS = {
    "unavailable": "unavailable",
    "empty": "unavailable",
    "disabled": "unavailable",
    "confirmation_required": "refused",
}


def valid(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def path_for(root):
    root = Path(os.path.abspath(root))
    digest = hashlib.sha256(os.fsencode(os.path.normcase(root))).hexdigest()[:24]
    return root.parent / (".hearwire-receipts-" + digest) / "delivery.sqlite3"


def hub_instance(root):
    return settings_lock(root / ".hub-instance")


@contextmanager
def idle_hub(root):
    """Keep new hubs out and check the default port used by older hubs."""
    with hub_instance(root), closing(socket.socket()) as port:
        if os.name == "nt":
            port.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            port.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        port.bind(("127.0.0.1", HUB_PORT))
        port.listen(1)
        yield


def create_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS receipts (
        pairing BLOB, key BLOB, fingerprint BLOB, reservation BLOB, at REAL, expires REAL,
        route TEXT, identity TEXT, status INTEGER, result TEXT,
        PRIMARY KEY (pairing, key)) WITHOUT ROWID""")
    db.execute("CREATE INDEX IF NOT EXISTS receipt_expiry ON receipts(expires)")


def publish_database(staged, destination):
    if os.path.lexists(destination):
        raise FileExistsError(destination)
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        move = kernel.MoveFileExW
        move.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
        move.restype = wintypes.BOOL
        if not move(str(staged), str(destination), 0x8):  # MOVEFILE_WRITE_THROUGH
            raise ctypes.WinError(ctypes.get_last_error())
    else:
        os.link(staged, destination)
        try:
            staged.unlink()
            sync_publication(destination)
        except OSError:
            destination.unlink()  # No reservation has been allowed into this database yet.
            raise


def sync_publication(destination):
    for directory in (destination.parent, destination.parent.parent):
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def fingerprints(token, key, path, headers, raw):
    # Keyed with the bearer itself so the on-disk digests cannot verify guesses at message text.
    secret = token.encode()
    pair = hashlib.sha256(secret).digest()
    lookup = hmac.digest(secret, b"hearwire-receipt-key\0" + key.encode(), "sha256")
    context = json.dumps(["POST", path, headers.get_all("Content-Type", []),
                          headers.get_all("X-Hearwire-Device-Auth", [])], separators=(",", ":")).encode()
    digest = hmac.new(secret, b"hearwire-receipt-body\0" + context + b"\0", "sha256")
    digest.update(raw)
    return pair, lookup, digest.digest()


def key_sha256(key):
    """Public binding of the validated header, separate from the private ledger key."""
    return hashlib.sha256(key.encode("ascii")).hexdigest()


def action(path, obj, *, utterance_limit, voice_limit, wake_limit):
    """Receipt-safe action name and the existing maximum request size."""
    if path in ("/v1/t3/photo", "/v1/cards/photo"):
        return ("t3_photo" if path == "/v1/t3/photo" else "card_photo"), 110000
    if path in ("/v1/tell", "/v1/thread/message"):
        return "tell", 16384
    if path == "/v1/wake" and obj.get("op") not in ("prepare", "route", "state"):
        return "wake_tell", wake_limit
    if path in ("/v1/threads", "/v1/threads/help"):
        return "start", 20000
    if path == "/v1/t3/action" and obj.get("action") in (
            "answer", "queue", "steer", "restart", "interrupt", "archive", "unarchive", "rename"):
        return "t3_" + obj["action"], 16384
    if path == "/v1/utterance":
        return "utterance", utterance_limit
    for pattern, name, limit in (
        (rf"/v1/cards/{store.ID.pattern}/answer", "card_answer", 20000),
        (rf"/v1/approvals/{KEY.pattern}/answer", "approval_answer", 1024),
        (rf"/v1/approvals/{KEY.pattern}/voice", "approval_voice", voice_limit),
        (rf"/v1/secret-requests/{KEY.pattern}/answer", "secret_answer", 8192),
        (rf"/v1/secret-requests/{KEY.pattern}/deny", "secret_deny", 8192),
    ):
        if re.fullmatch(pattern, path):
            return name, limit
    return None


def status_fields(action_name, status, value):
    value = value if isinstance(value, dict) else {}
    if action_name == "tell" and 200 <= status < 300 and value.get("verdict") == "speech_command":
        command_status = value.get("status")
        if command_status == "ok":
            return {"outcome": "settled"}
        code = SPEECH_REFUSALS.get(command_status) if isinstance(command_status, str) else None
        return {"outcome": "refused", "code": code} if code else dict(UNKNOWN)
    code = next((value.get(key) for key in ("code", "error")
                 if isinstance(value.get(key), str) and value[key] in CODES), None)
    if status >= 500 or code in UNCERTAIN or (value.get("status") == "failed" and not code):
        return dict(UNKNOWN, **({"code": code} if code else {}))
    if status >= 400 or value.get("status") in ("failed", "expired") or value.get("ok") is False:
        return {"outcome": "refused", "code": code or (
            "expired" if value.get("status") == "expired" else {
                400: "invalid_input", 403: "forbidden", 404: "not_found", 410: "expired"
            }.get(status, "delivery_failed" if value.get("status") == "failed" else "refused"))}
    if action_name in ("tell", "wake_tell"):
        if value.get("unanswered") is True:
            return dict(UNKNOWN)
        outcome = value["status"] if value.get("status") in ("delivered", "queued") else "settled"
    elif action_name == "utterance":
        outcome = "settled" if value.get("verdict") == "card_answered" else "review"
    elif action_name == "t3_queue":
        outcome = "queued"
    elif action_name in ("start", "t3_steer", "t3_restart"):
        outcome = "delivered"
    else:
        outcome = "settled"
    result = {"outcome": outcome}
    if (action_name in ("tell", "wake_tell") and outcome == "delivered"
            and value.get("deliveryStage") == "staged"):
        result["deliveryStage"] = "staged"
    if isinstance(value.get("state"), str) and value["state"] in STATES:
        result["state"] = value["state"]
    if action_name in ("card_answer", "utterance") and type(value.get("index")) is int and 0 <= value["index"] <= 255:
        result["index"] = value["index"]
    if outcome in ("delivered", "queued") and valid(KEY, value.get("id")):
        result["deliveryId"] = value["id"]
    return result


def identity(origin=None, thread=None, request_id=None):
    return {key: value for key, pattern, value in (
        ("origin", store.ID, origin), ("thread", store.THREAD, thread),
        ("requestId", re.compile(r"[A-Za-z0-9_][A-Za-z0-9:._%/-]{0,255}"), request_id)
    ) if valid(pattern, value)}


def start_request_id(handler, origin):
    pending = getattr(handler, "_pending_receipt", None)
    if pending is None or pending.route != "start":
        return None
    # The ledger key is pairing-bound. Give the origin a separate identifier.
    binding = b"hearwire-t3-start\0" + origin.encode("ascii")
    return hmac.digest(pending.key, binding, "sha256")[:16].hex()


def note(handler, *, origin=None, thread=None, request_id=None):
    pending = getattr(handler, "_pending_receipt", None)
    if pending:
        pending.match.update(identity(origin, thread, request_id))


@dataclass
class Pending:
    pair: bytes
    key: bytes
    key_hash: str
    reservation: bytes
    route: str
    match: dict


@dataclass(frozen=True)
class Receipt:
    at: float
    route: str
    identity: dict
    status: int | None = None
    result: dict | None = None

    def public(self, key_hash):
        return dict(self.result or UNKNOWN, **self.identity, route=self.route, at=store.iso(self.at),
                    keySha256=key_hash)


class Ledger:
    def __init__(self, root, *, clock=time.time):
        self.root = Path(os.path.abspath(root))
        self.path = path_for(root)
        self.clock = clock
        self._checked = None

    @contextmanager
    def access(self, timeout=2):
        # SQLite locks transactions, but a separate stable lock is needed across
        # a quarantine rename and across Hub, doctor/purge, and uninstall processes.
        deadline = time.monotonic() + timeout
        with ExitStack() as guard:
            while True:
                try:
                    guard.enter_context(settings_lock(self.root / ".receipt-transactions"))
                    break
                except FileExistsError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise
                    time.sleep(min(.01, remaining))
            yield

    def ensure_private(self, create):
        folder = self.path.parent
        if create:
            try:
                if os.name == "nt":
                    from windows_acl import create_private_directory

                    create_private_directory(folder, owner_only=True)
                else:
                    folder.mkdir(mode=0o700)
            except FileExistsError:
                pass
        try:
            info = folder.lstat()
        except FileNotFoundError:
            if not create:
                return False
            raise
        if not stat.S_ISDIR(info.st_mode):
            raise OSError("Receipt directory is not private")
        self.check_private(folder, info, directory=True)
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            if not create:
                return False
            self.initialize()
            info = self.path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("Receipt file is not private")
        self.check_private(self.path, info, directory=False)
        return True

    def initialize(self):
        from install_paths import Problem, unlink

        if any(os.path.lexists(path) for path in self.artifacts(self.path.parent)[:-1]):
            raise OSError("Receipt database is missing but its journal files are present")
        journal, staged = self.staging(self.path.parent)
        try:
            for path in (journal, staged):
                unlink(path)  # A crashed initializer never stored any reservations here.
            if os.name == "nt":
                from windows_acl import create_private_file

                create_private_file(staged, owner_only=True).close()
            else:
                os.close(os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            try:
                with closing(sqlite3.connect(staged, timeout=0)) as db, db:
                    db.execute("PRAGMA synchronous=FULL")
                    db.execute("BEGIN IMMEDIATE")
                    create_schema(db)
                publish_database(staged, self.path)
            finally:
                for path in (journal, staged):
                    unlink(path)
        except Problem as exc:
            raise OSError("Unexpected receipt initialization path") from exc

    @staticmethod
    def check_private(path, info, *, directory):
        if os.name == "nt":
            from windows_acl import descriptor, private, regular

            try:
                regular(path)
                valid_acl = private(path, descriptor(path), directory=directory, owner_only=True)
            except ValueError:
                valid_acl = False
            if not valid_acl:
                raise OSError("Receipt storage is not owner-only")
        elif info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != (0o700 if directory else 0o600):
            raise OSError("Receipt storage is not owner-only")

    def permissions(self):
        """Report the on-disk mode without opening or creating the database."""
        latest = max((stamp for stamp, _ in self.quarantines()), default=None)
        history = {} if latest is None else {"quarantined_at": store.iso(latest / 1_000_000_000)}
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            return dict(present=False, mode=None, private=None, **history)
        except OSError:
            return dict(present=None, mode=None, private=False, **history)
        try:
            private = self.ensure_private(create=False)
        except OSError:
            private = False
        mode = ("owner-only ACL" if private else "ACL needs review") if os.name == "nt" else f"{stat.S_IMODE(info.st_mode):04o}"
        return dict(present=True, mode=mode, private=private, **history)

    def quarantines(self):
        folder = self.path.parent
        pattern = re.compile(re.escape(folder.name) + r"-corrupt-([0-9]{1,20})")
        for candidate in folder.parent.glob(folder.name + "-corrupt-*"):
            match = pattern.fullmatch(candidate.name)
            if match and 0 < int(match[1]) < 253402300799 * 1_000_000_000:
                yield int(match[1]), candidate

    def artifacts(self, folder):
        return [folder / (self.path.name + suffix) for suffix in ARTIFACT_SUFFIXES]

    def staging(self, folder):
        return [folder / (self.path.name + suffix) for suffix in STAGING_SUFFIXES]

    def recover_publication(self, folder):
        if os.name == "nt":
            return
        destination = folder / self.path.name
        _, staged = self.staging(folder)
        try:
            info = destination.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 2:
                return
            alias = staged.lstat()
        except FileNotFoundError:
            return
        if not os.path.samestat(info, alias):
            return
        # Only this specific link pair can be left by an interrupted publication.
        parent = folder.lstat()
        if not stat.S_ISDIR(parent.st_mode):
            raise OSError("Receipt directory is not private")
        self.check_private(folder, parent, directory=True)
        self.check_private(destination, info, directory=False)
        staged.unlink()
        sync_publication(destination)

    def inspect_artifacts(self, folder):
        from install_paths import Problem, inspect

        try:
            info = inspect(folder, "dir")
            if info is None:
                return []
            self.check_private(folder, info, directory=True)
            files = [(path, info) for path in self.artifacts(folder) + self.staging(folder)
                     if (info := inspect(path)) is not None]
        except Problem as exc:
            raise OSError("Unexpected receipt storage path") from exc
        for path, info in files:
            if path.name == self.path.name:
                self.check_private(path, info, directory=False)
        return files

    def remove_artifacts(self, folder):
        import install_paths as paths

        self.recover_publication(folder)
        for path, _ in self.inspect_artifacts(folder):
            paths.unlink(path)
        if folder.exists() and not any(folder.iterdir()):
            folder.rmdir()

    def uninstall(self):
        """Remove only receipt artifacts if no hub can be using this ledger."""
        if not os.path.lexists(self.path.parent) and not any(self.quarantines()):
            return True
        with ExitStack() as guard:
            try:
                guard.enter_context(idle_hub(self.root))
                guard.enter_context(self.access(timeout=0))
            except OSError:
                return False
            self.remove_artifacts(self.path.parent)
            for _, folder in self.quarantines():
                self.remove_artifacts(folder)
        return True

    def stamp(self):
        stamp = []
        for path in self.artifacts(self.path.parent):
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            stamp.append((path.name, info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns, info.st_mtime_ns))
        return tuple(stamp)

    def quarantine(self, stamp):
        now = self.clock()
        if (not stamp or any(item[-1] >= (now - TTL_S) * 1_000_000_000 for item in stamp)
                or self.stamp() != stamp):
            return False
        # Retain at most the newest corrupt ledger. Move the entire directory
        # atomically so a hot rollback journal cannot be applied to a new database.
        for _, archived in self.quarantines():
            self.remove_artifacts(archived)
            if archived.exists():
                raise OSError("Unexpected files in the archived receipt directory")
        folder = self.path.parent
        self.inspect_artifacts(folder)
        folder.rename(folder.with_name(f"{folder.name}-corrupt-{int(now * 1_000_000_000)}"))
        self._checked = None
        return True

    @contextmanager
    def transaction(self, *, create=False, timeout=2, synchronous="FULL"):
        if not create and not os.path.lexists(self.path.parent):
            yield None
            return
        with self.access(timeout), self._transaction(create, timeout, synchronous) as db:
            yield db

    @contextmanager
    def _transaction(self, create, timeout, synchronous):
        self.recover_publication(self.path.parent)
        if not self.ensure_private(create):
            yield None
            return
        before = self.stamp()
        with ExitStack() as setup:
            try:
                # SQLite considers a zero-byte file a new database. An existing
                # file could instead have lost reservations through truncation.
                if self.path.stat().st_size == 0:
                    raise CorruptLedger("Existing receipt ledger was truncated")
                db = setup.enter_context(self.connection(timeout, synchronous, before))
            except sqlite3.DatabaseError as exc:
                code = getattr(exc, "sqlite_errorcode", 0) & 0xff
                if not isinstance(exc, CorruptLedger) and code not in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
                    raise
                self._checked = None
                if not self.quarantine(before):
                    raise CorruptLedger("Receipt ledger is corrupt and may contain unexpired reservations") from exc
                if not create:
                    yield None
                    return
                self.ensure_private(create=True)
                db = setup.enter_context(self.connection(timeout, synchronous, self.stamp()))
            self._checked = None  # Reuse the stamp only after this transaction commits.
            yield db
        self._checked = self.stamp()

    @contextmanager
    def connection(self, timeout, synchronous, stamp):
        with closing(sqlite3.connect(self.path, timeout=timeout)) as db, db:
            db.execute("PRAGMA secure_delete=ON")
            db.execute(f"PRAGMA synchronous={synchronous}")
            page_size = db.execute("PRAGMA page_size").fetchone()[0]
            db.execute(f"PRAGMA max_page_count={MAX_DB_BYTES // page_size}")
            db.execute("BEGIN IMMEDIATE")
            if stamp != self._checked and db.execute("PRAGMA quick_check(1)").fetchall() != [("ok",)]:
                raise CorruptLedger("Receipt integrity check failed")
            create_schema(db)
            yield db

    @staticmethod
    def decode(row):
        at, route, match, status, result = row
        return Receipt(at, route, json.loads(match), status, json.loads(result) if result is not None else None)

    def reserve(self, pair, key, fingerprint, route, match):
        now = self.clock()
        with self.transaction(create=True) as db:
            db.execute("DELETE FROM receipts WHERE expires<=?", (now,))
            existing = db.execute("SELECT fingerprint,at,route,identity,status,result FROM receipts "
                                  "WHERE pairing=? AND key=?", (pair, key)).fetchone()
            if existing:
                return ("repeat" if hmac.compare_digest(existing[0], fingerprint) else "conflict",
                        self.decode(existing[1:]))
            if (db.execute("SELECT count(*) FROM receipts WHERE pairing=?", (pair,)).fetchone()[0] >= PAIR_LIMIT
                    or db.execute("SELECT count(*) FROM receipts").fetchone()[0] >= TOTAL_LIMIT):
                return "full", None
            reservation = secrets.token_bytes(16)
            db.execute("INSERT INTO receipts VALUES (?,?,?,?,?,?,?,?,NULL,NULL)",
                       (pair, key, fingerprint, reservation, now, now + TTL_S, route, json.dumps(match)))
            return "reserved", reservation

    def finish(self, pair, key, reservation, match, status, result):
        # The FULL reservation survives even if a crash loses this outcome.
        with self.transaction(synchronous="NORMAL") as db:
            if db is None:
                return None
            updated = db.execute("UPDATE receipts SET identity=?,status=?,result=? "
                                 "WHERE pairing=? AND key=? AND reservation=? AND expires>? RETURNING at,route",
                                 (json.dumps(match), status, json.dumps(result), pair, key, reservation, self.clock())
                                 ).fetchone()
            if updated:
                return Receipt(*updated, match, status, result)

    def get(self, pair, key):
        with self.transaction() as db:
            row = db.execute("SELECT at,route,identity,status,result FROM receipts "
                             "WHERE pairing=? AND key=? AND expires>?", (pair, key, self.clock())).fetchone() if db else None
            return self.decode(row) if row else None

    def prune(self):
        """Sweep expired rows without waiting. Return False if the next tick should retry."""
        try:
            with self.transaction(timeout=0) as db:
                if db is not None:
                    db.execute("DELETE FROM receipts WHERE expires<=?", (self.clock(),))
        except FileExistsError:
            return False
        except sqlite3.OperationalError as exc:
            if (getattr(exc, "sqlite_errorcode", 0) & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                return False
            raise
        return True

    def storage(self, *, remove=False):
        if not os.path.lexists(self.path.parent) and not any(self.quarantines()):
            return dict(count=0, bytes=0, **({"failed": 0} if remove else {}))
        failed = 0
        with self.access():
            try:
                with self._transaction(False, 2, "FULL") as db:
                    count = db.execute("SELECT count(*) FROM receipts").fetchone()[0] if db else 0
                    size = self.path.stat().st_size if db else 0
                    if remove and db:
                        db.execute("DELETE FROM receipts")
            except CorruptLedger:
                # Preview the unreadable active file without claiming its rows can be read.
                # A confirmed purge may still remove any older quarantine.
                count = 0 if remove else 1
                size = 0 if remove else sum(info.st_size for _, info in self.inspect_artifacts(self.path.parent))
                failed = int(remove)
            for _, folder in self.quarantines():
                count += 1  # Each unreadable ledger is one reportable artifact.
                size += sum(info.st_size for _, info in self.inspect_artifacts(folder))
                if remove:
                    self.remove_artifacts(folder)
        report = {"count": count, "bytes": size}
        return dict(report, failed=failed) if remove else report


class CorruptLedger(sqlite3.DatabaseError):
    pass
