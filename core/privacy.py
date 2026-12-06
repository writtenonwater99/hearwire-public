"""Process-wide telemetry opt-out for third-party ML libraries.

Imported before huggingface_hub, pocket_tts, faster_whisper, or onnxruntime so
upstream libraries honor Hearwire's zero-telemetry contract even when invoked
through third-party wrappers.
"""
import os
from pathlib import Path
import stat
import time

LOG_NAMES = ("speaker", "spoken", "hook", "relay", "input", "listener", "bgfx", "tap")
OLD_LOG_S = 7 * 86400
CATEGORIES = ("kept_audio", "spoken_log", "events", "sessions", "inbox", "local_chat", "quiet_digest", "old_logs",
              "delivery_receipts")


def _reparse(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _storage(roots, now):
    """Enumerate only Hearwire's regular recording and log files."""
    for root in dict.fromkeys(Path(root).resolve() for root in roots):
        audio = root / "inbox" / "audio"
        try:
            if not any(_reparse(p.lstat()) for p in (audio.parent, audio)):
                for path in audio.glob("*.wav"):
                    yield "audio", path
        except FileNotFoundError:
            pass
        for name in LOG_NAMES:
            for suffix in (".log", ".log.old"):
                path = root / f"hearwire-{name}{suffix}"
                try:
                    if path.lstat().st_mtime < now - OLD_LOG_S:
                        yield "old_logs", path
                except FileNotFoundError:
                    pass


def storage_files(roots, *, now=None):
    files = {"audio": {}, "old_logs": {}}
    for kind, path in _storage(roots, time.time() if now is None else now):
        try:
            info = path.lstat()
            if stat.S_ISREG(info.st_mode) and not _reparse(info):
                files[kind][path] = info.st_size
        except FileNotFoundError:
            continue
    return files


def storage_report(files):
    return {kind: {"count": len(paths), "bytes": sum(paths.values())} for kind, paths in files.items()}


def regular(path, root):
    """Refuse symlinks, junctions and hard links in the fixed purge inventory."""
    try:
        if not path.is_relative_to(root):
            return None
        current = path.parent
        while current != root.parent:
            info = current.lstat()
            if _reparse(info) or not stat.S_ISDIR(info.st_mode):
                return None
            current = current.parent
        info = path.lstat()
        if not _reparse(info) and stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            return info
    except FileNotFoundError:
        pass
    return None


def local_roots():
    checkout = Path(__file__).resolve().parents[1]
    return checkout, Path(os.environ.get("HEARWIRE_DIR") or checkout), Path.home() / ".hearwire"


def inventory(roots, selected, *, hub_root=None):
    roots = tuple(dict.fromkeys(Path(os.path.abspath(root)) for root in roots))
    files = {category: {} for category in selected}
    legacy = storage_files(roots)

    def add(category, root, paths, action="unlink"):
        if category not in files:
            return
        for path in paths:
            if (info := regular(path, root)) and info.st_size:
                files[category][path] = (info, root, action)

    for root in roots:
        add("kept_audio", root, (path for path in legacy["audio"] if path.is_relative_to(root)))
        spoken = {root / ("hearwire-spoken" + suffix) for suffix in (".log", ".log.old")}
        add("spoken_log", root, spoken)
        add("old_logs", root, (path for path in legacy["old_logs"] if path.is_relative_to(root) and path not in spoken))
        digest = root / "tts-quiet-digest"
        add("quiet_digest", root, (path for path in digest.glob("*")
                                    if len(path.name) == 64 and all(c in "0123456789abcdef" for c in path.name)))
    if hub_root is not None:
        root = hub_root.absolute()
        add("kept_audio", root, (root / "audio").glob("*.m4a"))
        add("events", root, (root / "events.jsonl",), "events")
        add("events", root, root.glob(".events-retired-*"))
        add("sessions", root, (root / "sessions.jsonl", root / "sessions.compacting"))
        add("inbox", root, (root / "thread-registry").glob("*.json"))
    return files


def remove_files(files, current):
    """Shared deletion for the local CLI and confirmed phone requests."""
    from hub_retention import rotate_events

    report = {category: dict(count=0, bytes=0, failed=0) for category in files}
    for category, paths in files.items():
        for path in paths.keys() & current[category].keys():
            expected, root, action = current[category][path]
            try:
                info = regular(path, root)
                if not info or not os.path.samestat(info, expected):
                    continue
                if action == "events":
                    rotate_events(path)
                else:
                    path.unlink()
                report[category]["count"] += 1
                report[category]["bytes"] += info.st_size
            except FileNotFoundError:
                continue
            except OSError:
                report[category]["failed"] += 1
    return report


def selected_storage(selected, *, remove=False, hub_root=None):
    from contextlib import nullcontext
    import hub_store
    import localchat

    roots = local_roots()
    with hub_store.locked(hub_root) if hub_root is not None else nullcontext():
        files = inventory(roots, selected, hub_root=hub_root)
        if remove:
            if hub_root is not None and "events" in selected:
                hub_store.invalidate_pending_voice(hub_root)
            report = remove_files(files, inventory(roots, selected, hub_root=hub_root))
        else:
            report = storage_report({key: {path: info.st_size for path, (info, _, _) in rows.items()}
                                     for key, rows in files.items()})
    if "local_chat" in selected:
        try:
            path = localchat.DB.absolute()
            if regular(path, path.parent):
                report["local_chat"] = localchat.history_usage(path, remove=remove)
        except (OSError, localchat.sqlite3.Error):
            if not remove:
                raise
            report["local_chat"]["failed"] += 1
    if "delivery_receipts" in selected and hub_root is not None:
        report["delivery_receipts"] = receipt_storage(hub_root, remove=remove)
    return report


def receipt_storage(hub_root, *, remove=False):
    import sqlite3

    from delivery_receipts import Ledger

    try:
        return Ledger(hub_root).storage(remove=remove) if hub_root is not None else {"count": 0, "bytes": 0}
    except (OSError, sqlite3.Error) as exc:
        if not remove:
            raise OSError("Delivery receipt storage is unavailable") from exc
        return {"count": 0, "bytes": 0, "failed": 1}


def summary_disclosure():
    return ("Summaries default to off, local summaries use loopback only, and opting into cloud summaries "
            "sends eligible reply excerpts to Anthropic.")


def arguments(commands):
    command = commands.add_parser("privacy", help="inspect and remove retained local data")
    command.add_subparsers(dest="privacy_action").add_parser(
        "purge", help="remove retained microphone recordings, logs idle over seven days, and delivery receipts")


def storage_line(report):
    audio, logs = report["audio"], report["old_logs"]
    return (f"Retained microphone audio: {audio['count']} file(s), {audio['bytes']} bytes. "
            f"Logs idle over seven days: {logs['count']} file(s), {logs['bytes']} bytes.")


def report(roots, hub_root=None):
    print(storage_line(storage_report(storage_files(roots))))
    print(f"Retained delivery receipts: {receipt_storage(hub_root)['count']}.")
    return 0


def purge(roots, hub_root=None):
    files = storage_files(roots)
    print(storage_line(storage_report(files)))
    receipts = receipt_storage(hub_root)
    if hub_root is not None:
        print(f"Retained delivery receipts: {receipts['count']}.")
    if not any(files.values()) and not receipts["count"]:
        return 0
    try:
        consent = input("Type PURGE to delete these files: ")
    except EOFError:
        consent = ""
    if consent != "PURGE":
        print("Purge cancelled.")
        return 0
    # Skip files outside the refreshed inventory, such as a log that became active.
    current = storage_files(roots)
    verified = {key: {} for key in current}
    for kind, paths in current.items():
        for path in paths:
            root = path.parent.parent.parent if kind == "audio" else path.parent
            if (info := regular(path, root)) is not None:
                verified[kind][path] = (info, root, "unlink")
    report = remove_files(files, verified)
    removed = sum(row["count"] for row in report.values())
    failures = sum(row["failed"] for row in report.values())
    if receipts["count"]:
        cleared = receipt_storage(hub_root, remove=True)
        print(f"Removed {cleared['count']} delivery receipt(s).")
        failures += cleared["failed"]
    print(f"Removed {removed} file(s).")
    if failures:
        print(f"Could not remove {failures} file(s).")
    return int(bool(failures))


def disable_telemetry():
    """Set standard opt-out environment switches without overriding explicit user values."""
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
    os.environ.setdefault("DO_NOT_TRACK", "1")


def disable_onnx_telemetry(ort=None):
    """Best-effort disable of ONNX Runtime's native telemetry hook."""
    try:
        if ort is None:
            import onnxruntime as ort
        fn = getattr(ort, "disable_telemetry_events", None)
        if callable(fn):
            fn()
    except Exception:
        pass


disable_telemetry()
