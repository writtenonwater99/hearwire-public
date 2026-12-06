"""Per-key Hearwire forced command. Install this module tree outside the writable hub."""
import json
import math
import os
from pathlib import Path
import select
import sys
import tempfile
import time


# -I excludes the working directory. Load the broker's trusted installed siblings.
CHECKOUT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(CHECKOUT / "core"), str(CHECKOUT)]
from ssh_spool import IncompatibleSpool
from relay_writes import checked, child, device, dispatch, hub_voices, InvalidRelayBody, store


LIMIT = 2 * 1024 * 1024
WRITES = ("forward", "register", "catalog", "registry", "result", "reply", "receipt", "policy")
COMMANDS = {"hearwire-relay-v1 " + verb: verb
            for verb in (*WRITES, "wake", "ping", "inspect", "tail-events", "tail-inbox")}
# An old forced command rejects this verb before it can append unbound speech.
COMMANDS['hearwire-relay-v1 forward-bound'] = 'forward'
SPEECH = ("Stop", "Notification", "MessageDisplay", "PermissionRequest")
TICKS = ("1 activity", "1 headphones", "1 activity headphones")


def invalid(*args):
    raise ValueError("invalid request")


def unique(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            invalid()
        obj[key] = value
    return obj


def finite(value):
    number = float(value)
    if not math.isfinite(number):
        invalid()
    return number


def document(raw):
    if len(raw) > LIMIT:
        invalid()
    obj = json.loads(raw.decode("utf8"), object_pairs_hook=unique,
                     parse_float=finite, parse_constant=invalid)
    if not isinstance(obj, dict):
        invalid()
    return obj


def ready(root, origin):
    destination = child(root, "relay-ready", origin + ".json")
    folder = destination.parent
    fd, tmp = tempfile.mkstemp(dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as f:
            json.dump(dict(protocol=1, origin=origin, at=time.time()), f)
        os.replace(tmp, destination)
    finally:
        Path(tmp).unlink(missing_ok=True)


def marker(path):
    try:
        with checked(path).open("rb") as f:
            value = f.read(256).decode("ascii", "replace")
        if value.endswith("\r\n") and store.native_windows_hub_path(path):
            return value.removesuffix("\r\n")
        return value.rstrip("\n")
    except FileNotFoundError:
        return ""


def speech(record):
    kind = record.get("hook_event_name")
    return kind in SPEECH or ("hook_event_name" not in record and type(record.get("version")) is int
                              and record["version"] == 1 and record.get("kind", "speak") in ("speak", "notify")
                              and isinstance(record.get("text"), str))


def voice_line(root):
    """The hub's voice picker choice, sent just before each event line.

    A speaker that receives it speaks relayed lines in the voice chosen on the hub.
    Older relay clients drop the unknown line. No preferences file means no line."""
    from voices import HUB_VOICES_LINE, wire_preferences

    shared = hub_voices(root)
    if shared is None:
        return None
    return HUB_VOICES_LINE + " " + json.dumps(wire_preferences(shared), ensure_ascii=True, separators=(",", ":"))


def event_line(root, origin, record):
    selected = marker(root / "speaker")
    if "to" in record and record["to"] != origin:
        return
    if record.get("private") and record.get("to", record.get("_origin")) != origin:
        return
    kind = record.get("hook_event_name")
    if kind == "PolicyProgressEnd":
        # Deliver revocation to its original target even after mute, a move, or disabling policy.
        key = record.get("progress_key")
        at = record.get("_spooled_at")
        if (isinstance(record.get("targets"), list) and origin in record["targets"]
                and isinstance(key, str) and store.GROUP_ID.fullmatch(key)
                and type(at) in (int, float) and time.time() - 90 <= at <= time.time() + 30):
            return "policy " + json.dumps(dict(hook_event_name=kind, progress_key=key, targets=[origin], _spooled_at=at))
        return
    if selected == "muted" or (root / "muted").exists():
        return
    policy = (root / "policy-active").exists()
    owner = "policy" if policy else ":policy" if selected == "policy" else selected
    if kind == 'DesktopReply':
        from ssh_spool import ordinary_reply

        payload = record.get('speech')
        if (policy or selected != origin or record.get('to') != origin
                or not isinstance(payload, dict) or not ordinary_reply(payload)):
            return
        record = dict(payload, to=origin, _spooled_at=record.get('_spooled_at'))
    elif kind in ("PolicySpeech", "PolicyProgress"):
        targets = record.get("targets")
        payload = record.get("speech")
        follow_origin = kind == "PolicySpeech" and record.get("follow_origin") is True
        if follow_origin:
            from ssh_spool import ordinary_reply

            at = record.get("_spooled_at")
            if (policy or not isinstance(payload, dict) or not ordinary_reply(payload)
                    or type(at) not in (int, float) or not time.time() - 90 <= at <= time.time() + 30):
                return
        if ((not policy and not follow_origin and (kind != "PolicyProgress" or selected != origin))
                or not isinstance(targets, list) or origin not in targets
                or not isinstance(payload, dict) or not speech(payload)):
            return
        record = dict(record, targets=[origin])
    elif kind == "Control":
        control = record.get("control")
        if control not in ("hold", "skip", "skip-line"):
            return
        if control in ("skip", "skip-line") and not store.skip_fresh(record.get("_spooled_at"), time.time()):
            return
        addressed_skip = control in ("skip", "skip-line") and record.get("to") == origin
        if not addressed_skip and not policy and selected != origin:
            return
        # Global controls affect every policy speaker. Reveal no thread id on a broadcast.
        fields = ["hook_event_name", "control", "on", "ttl", "_spooled_at"]
        if control == "skip" and "line" in record:
            return
        if control == "skip-line":
            line = record.get("line")
            if not addressed_skip or not isinstance(line, str) or not store.GROUP_ID.fullmatch(line):
                return
            fields.extend(("to", "line"))
        if record.get("to") == origin or (not policy and selected == origin):
            fields.append("skip")
        record = {k: record[k] for k in fields if k in record}
    elif policy or selected != origin or not speech(record):
        return
    return owner + " " + json.dumps(record)


def inbox_line(origin, record):
    if record.get("to") != origin:
        return
    at = record.get("at")
    age_limit = 15 if record.get("kind") in store.COMMANDS else 60
    if type(at) in (float, int) and time.time() - age_limit <= at <= time.time() + 30:
        return json.dumps(record)


class Follower:
    """Read a bounded chunk per poll. Carry incomplete lines only within one file."""
    def __init__(self, path):
        self.path = path
        self.file = None
        self.pending = b""
        self.discard = False
        self.open(fresh=True)

    def close(self):
        if self.file:
            self.file.close()
            self.file = None

    def open(self, fresh=False):
        self.close()
        self.pending = b""
        self.discard = False
        try:
            self.file = checked(self.path).open("rb", buffering=0)
        except FileNotFoundError:
            return
        if fresh and self.file.seek(0, os.SEEK_END):
            self.file.seek(-1, os.SEEK_END)
            self.discard = self.file.read(1) != b"\n"

    def _consume_block(self, block):
        parts = block.split(b"\n")
        lines = []
        for part in parts[:-1]:
            if not self.discard and len(self.pending) + len(part) <= LIMIT:
                lines.append(self.pending + part)
            self.pending = b""
            self.discard = False
        self.discard |= len(self.pending) + len(parts[-1]) > LIMIT
        self.pending = b"" if self.discard else self.pending + parts[-1]
        return lines

    def read(self):
        # Drain any unread complete lines on the currently open fd first so events.jsonl
        # rotation (prune_events) never drops records appended right before rename.
        if self.file is not None:
            block = self.file.read(65536)
            if block:
                return self._consume_block(block)
        try:
            info = checked(self.path).stat()
        except FileNotFoundError:
            self.close()
            return []
        if (self.file is None or not os.path.samestat(info, os.fstat(self.file.fileno()))
                or info.st_size < self.file.tell()):
            self.open()
        if self.file is None:
            return []
        block = self.file.read(65536)
        if not block:
            return []
        return self._consume_block(block)


def disconnected():
    # On the POSIX SSH server stdin stays open for the tail's lifetime. Any
    # readable byte (including EOF) ends the subscription, even on an idle hub.
    if os.name == "posix":
        return bool(select.select([sys.stdin], [], [], 0)[0])
    import ctypes
    import msvcrt
    handle = ctypes.c_void_p(msvcrt.get_osfhandle(sys.stdin.fileno()))
    available = ctypes.c_ulong()
    return (not ctypes.windll.kernel32.PeekNamedPipe(handle, None, 0, None,
                                                     ctypes.byref(available), None)
            or available.value > 0)


def emit(stream, line):
    data = memoryview((line + "\n").encode("ascii"))
    fd = stream.fileno()
    if os.name == "posix":
        os.set_blocking(fd, False)
    deadline = time.monotonic() + 10
    while data:
        if os.name == "posix":
            readable, writable, _ = select.select([sys.stdin], [fd], [], max(0, deadline - time.monotonic()))
            if readable or not writable or time.monotonic() >= deadline:
                raise BrokenPipeError
        data = data[os.write(fd, data):]


def tail(root, origin, verb):
    from contextlib import ExitStack
    from hook.file_wake import open_watch

    events = verb == "tail-events"
    stream = Follower(root / ("events.jsonl" if events else "inbox.jsonl"))
    with ExitStack() as lifetime:
        lifetime.callback(stream.close)
        wait = open_watch((stream.path,), lifetime, files=True)
        _tail(root, origin, events, stream, wait)


def _tail(root, origin, events, stream, wait):
    from wake_remote import monitoring

    beat = 0
    next_beat = 0
    while not disconnected():
        if events and time.monotonic() >= next_beat:
            child(root, "seen", origin).touch(mode=0o600)
            child(root, 'bound-followers-v1', origin).touch(mode=0o600)
            emit(sys.stderr, "hearwire-relay-beat")
            if monitoring(root):
                emit(sys.stderr, "hearwire-relay-beat playback-id-v1")
                emit(sys.stderr, "hearwire-wake-tick")
            if beat % 6 == 0:
                ready(root, origin)
                signals = marker(root / "policy-active")
                if signals in TICKS:
                    emit(sys.stderr, "hearwire-policy-tick " + signals[2:])
            beat += 1
            next_beat = time.monotonic() + 5
        for raw in stream.read():
            try:
                record = document(raw)
            except (ValueError, RecursionError):
                continue
            line = event_line(root, origin, record) if events else inbox_line(origin, record)
            if line:
                voices = voice_line(root) if events else None
                if voices:
                    emit(sys.stdout, voices)
                emit(sys.stdout, line)
        if wait is None:
            time.sleep(0.1)
        else:
            try:
                wait(.25)  # also recheck stdin EOF and tail rotation
            except OSError:
                wait = None


def local_speaker_id():
    try:
        config = json.loads((CHECKOUT / "config.local.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(config, dict) or not (config.get("hub_serve") and config.get("hub_local_speaker") is True):
        return None
    if speaker := config.get("device"):
        return speaker

    from hook.routing import default_device

    return default_device()


def main(args):
    os.umask(0o077)
    forward_started = False
    try:
        if len(args) != 4 or args[0] != "--root" or args[2] != "--origin":
            invalid()
        root, origin = Path(args[1]), args[3]
        if not root.is_absolute() or not device(origin):
            invalid()
        verb = COMMANDS.get(os.environ.get("SSH_ORIGINAL_COMMAND"))
        if verb is None:
            invalid()
        checked(root, directory=True)
        if origin == local_speaker_id():
            invalid()
        response = dict(ok=True, protocol=1, origin=origin)
        if verb in ("tail-events", "tail-inbox"):
            try:
                tail(root, origin, verb)
            except BrokenPipeError:
                pass
            return 0
        if verb in WRITES or verb == "wake":
            limit = LIMIT if verb != "wake" else 24_576
            if os.name == "posix":
                import signal
                signal.signal(signal.SIGALRM, invalid)
                signal.alarm(30)
            try:
                raw = sys.stdin.buffer.read(limit + 1)
                if len(raw) > limit:
                    invalid()
                body = document(raw)
            finally:
                if os.name == "posix":
                    signal.alarm(0)
            if verb == "wake":
                from wake_remote import ssh_dispatch

                try:
                    response["data"] = ssh_dispatch(root, origin, body)
                except ValueError as exc:
                    response["error"] = str(exc)
            else:
                forward_started = verb == "forward"
                try:
                    response = dispatch(root, origin, verb, body)
                except IncompatibleSpool as exc:
                    print(json.dumps(dict(ok=False, error=str(exc))), file=sys.stderr)
                    return 1
                except InvalidRelayBody:
                    if verb != "forward":
                        raise
                    print('{"ok":false,"error":"invalid relay body"}', file=sys.stderr)
                    return 1
        if verb == "ping" or (verb == "register" and response.get("ok") is True):
            ready(root, origin)
        if verb == "inspect":
            seen = root / "seen"
            checked(seen, directory=True)
            stamp = checked(seen / origin)
            try:
                online = time.time() - stamp.stat().st_mtime < 90
            except FileNotFoundError:
                online = False
            response["health"] = dict(events=os.access(checked(root / "events.jsonl"), os.W_OK),
                                      inbox=checked(root / "inbox.jsonl").is_file(), online=online)
        print(json.dumps(response, allow_nan=False), flush=True)
        return 0
    except Exception:
        # Older clients may resend a forward on the generic rejection.
        if forward_started:
            print('{"ok":false,"error":"forward failed"}', file=sys.stderr)
        else:
            print('{"ok":false,"error":"request rejected"}', file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
