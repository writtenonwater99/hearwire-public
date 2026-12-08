"""Unrestricted SSH admission. The remote program needs only the Python standard library."""
import json
import os
from pathlib import Path
import sys
import time


def ordinary_reply(event):
    return (event.get('hook_event_name') in ('Stop', 'MessageDisplay')
            or event.get('version') == 1 and event.get('kind', 'speak') == 'speak')


def bound_reply(event, selected, muted, transport):
    if selected is None:
        kind, target = 'PolicyReply', 'policy'
    elif muted or transport not in ('app', 'ssh', 'local'):
        kind, target = 'CaptionReply', 'muted' if muted else 'unassigned'
    else:
        kind = 'AppReply' if transport == 'app' else 'DesktopReply'
        target = selected
    return dict(hook_event_name=kind, to=target, speech=event,
                _spooled_at=event.get('_spooled_at', time.time()))


COMPATIBILITY_ERRORS = ('upgrade or reconnect the selected desktop relay', 'upgrade or start the hub reply consumer',
                        'spool needs Python or POSIX flock', 'shell spool needs a POSIX flock-compatible host',
                        'Python required to verify inactive speech policy', 'invalid spool speaker',
                        'Python required to check registered device transport')


class IncompatibleSpool(ValueError):
    pass


def consumer_ready(root, target=None):
    if target is not None and (not target or not target.isascii() or not (target[0].isalnum() or target[0] == '_')
                               or not all(c.isalnum() or c in '._-' for c in target)):
        return False
    marker = root / '.bound-hub-v1' if target is None else root / 'bound-followers-v1' / target
    try:
        return marker.is_file() and -5 <= time.time() - marker.stat().st_mtime < 60
    except OSError:
        return False


def require_consumer(root, record):
    desktop = record['hook_event_name'] == 'DesktopReply'
    if not consumer_ready(root, record['to'] if desktop else None):
        raise IncompatibleSpool('upgrade or reconnect the selected desktop relay' if desktop
                                else 'upgrade or start the hub reply consumer')


def input_record(required=True):
    raw = sys.stdin.buffer.readline(1024 * 1024 + 1)
    if not required and raw in (b'', b'\n', b'\r\n'):
        return None
    if len(raw) > 1024 * 1024 or not raw.endswith(b'\n'):
        raise ValueError('incomplete or oversized input')
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError('expected an object')
    return value


def append(path, value):
    record = (json.dumps(value, ensure_ascii=True, separators=(',', ':')) + '\n').encode('ascii')
    # The SSH command sets umask 077 before starting this process.
    with open(path, 'a+b', buffering=0) as stream:
        write_event_record(stream, record)


def admit(root, operation, origin):
    if operation != 'forward':
        event = input_record()
        with locked(root):
            if operation == 'policy' and not (root / 'policy-active').is_file():
                return 3
            append(root / 'events.jsonl', event)
        return 0

    session = input_record(required=False)
    event = input_record()
    offer = input_record(required=False)
    with locked(root):
        if session:
            append(root / 'sessions.jsonl', session)
        try:
            owner = (root / 'speaker').read_text(encoding='utf8').strip()
        except FileNotFoundError:
            owner = ''
        muted = owner == 'muted' or (root / 'muted').exists()
        policy = (root / 'policy-active').is_file()
        unready = False
        if not policy and (root / 'speech-policy.json').exists():
            try:
                with (root / 'speech-policy.json').open('rb') as src:
                    settings = json.loads(src.read(1048577))
                unready = not isinstance(settings, dict) or any(
                    v for k, v in settings.items() if k != 'follow_grace_seconds')
            except (OSError, ValueError):
                unready = True
        selected = '-' if owner in ('', 'unassigned', 'muted') else str(int(owner == origin))
        print('hearwire-state', int(muted), int(policy or unready), selected, file=sys.stderr)
        if unready:
            print('policy', end='')
            return 0
        if not policy and not muted and owner == origin:
            if offer and ('_reply_line' in offer or (root / 'wake-monitor').is_file()):
                append(root / 'events.jsonl', offer)
            elif event.get('_reply_line'):
                raise ValueError('missing playback offer')
            prefs = root / 'voice-preferences' / 'settings.json'
            if not prefs.parent.is_symlink() and not prefs.is_symlink() and prefs.is_file():
                try:
                    with prefs.open('rb') as src:
                        raw = src.read(32769)
                    if len(raw) <= 32768:
                        print('hearwire-voices', json.dumps(json.loads(raw)), file=sys.stderr)
                except (OSError, ValueError):
                    pass
            print(':local-offer', end='')
            return 0
        if ordinary_reply(event):
            transport = None
            registry = root / 'devices.json'
            if not policy and not muted and registry.is_file():
                devices = json.loads(registry.read_bytes())
                transport = next((d['transport'] for d in devices if d['id'] == owner), None)
            elif not policy and not muted and owner not in ('', 'unassigned'):
                # Legacy desktop-only spools have a speaker pointer and no registry.
                transport = 'ssh'
            event = bound_reply(dict(event, _origin=origin), None if policy else owner, muted, transport)
            require_consumer(root, event)
        elif not (owner or policy or muted):
            return 3
        append(root / 'events.jsonl', event)
        print('policy' if policy else 'muted' if muted else owner or 'unassigned', end='')
        return 0


# The shell fallback shares the POSIX store's flock and repairs an incomplete tail
# before appending. All user payloads stay on stdin. Exit 4 is a pre-speech refusal.
SHELL_ADMIT = r'''
refuse() { printf '%s' "$1"; exit 4; }
command -v flock >/dev/null || refuse 'spool needs Python or POSIX flock'
case $(uname -s) in Linux|Darwin|*BSD) ;; *) refuse 'shell spool needs a POSIX flock-compatible host';; esac
exec 9>>.lock || exit 1
flock -x 9 || exit 1
cr=$(printf '\r')
read_line() { IFS= read -r value || exit 1; value=${value%"$cr"}; }
append() {
    if [ -s "$1" ]; then
        # Append a sentinel before substitution so the shell preserves the last LF.
        last=$(tail -c 1 "$1" && printf x) || exit 1
        [ "$last" = "$(printf '\nx')" ] || printf '!\n' >>"$1" || exit 1
    fi
    printf '%s\n' "$2" >>"$1" || exit 1
}
fresh() { [ -f "$1" ] && [ -n "$(find "$1" -mmin -1 -print)" ]; }
case $op in
receipt|policy)
    [ "$op" != policy ] || [ -f policy-active ] || exit 3
    read_line; [ -n "$value" ] || exit 1; append events.jsonl "$value"; exit 0;;
esac
read_line; session=$value; read_line; event=$value; read_line; offer=$value
[ -n "$event" ] || exit 1
owner=''; if [ -f speaker ]; then owner=$(cat speaker) || exit 1; owner=${owner%"$cr"}; fi
muted=0; policy=0; selected=0
[ "$owner" != muted ] && [ ! -e muted ] || muted=1
[ ! -f policy-active ] || policy=1
[ "$owner" != "$origin" ] || selected=1
case $owner in ''|muted|unassigned) selected=-;; esac
if [ "$policy" = 0 ] && [ -e speech-policy.json ]; then refuse 'Python required to verify inactive speech policy'; fi
printf 'hearwire-state %s %s %s\n' "$muted" "$policy" "$selected" >&2
[ -z "$session" ] || append sessions.jsonl "$session"
if [ "$muted$policy$selected" = 001 ]; then
    case $offer in *'"_reply_line":'*) append events.jsonl "$offer";;
        ?*) [ ! -f wake-monitor ] || append events.jsonl "$offer";; esac
    v=voice-preferences/settings.json
    if [ -f "$v" ] && [ ! -L "$v" ] && [ ! -L voice-preferences ]; then
        voices=$(head -c 32768 "$v" | tr -d '\r\n'); printf 'hearwire-voices %s\n' "$voices" >&2
    fi
    printf :local-offer; exit 0
fi
if [ "$bound" = 1 ]; then
    if [ "$policy" = 1 ]; then kind=PolicyReply; to=policy
    elif [ "$muted" = 1 ]; then kind=CaptionReply; to=muted
    else case $owner in
        ''|unassigned) kind=CaptionReply; to=unassigned;;
        [!a-zA-Z0-9_]*|*[!a-zA-Z0-9_.-]*) refuse 'invalid spool speaker';;
        *) [ ! -e devices.json ] || refuse 'Python required to check registered device transport'
           kind=DesktopReply; to=$owner;;
    esac; fi
    if [ "$kind" = DesktopReply ]; then fresh "bound-followers-v1/$to" || refuse 'upgrade or reconnect the selected desktop relay'
    else fresh .bound-hub-v1 || refuse 'upgrade or start the hub reply consumer'; fi
    event=$(printf '{"hook_event_name":"%s","to":"%s","_spooled_at":%s,"speech":%s}' "$kind" "$to" "$at" "$event")
elif [ -z "$owner" ] && [ "$muted$policy" = 00 ]; then
    exit 3
fi
append events.jsonl "$event"; printf '%s' "${owner:-unassigned}"
'''


def send_report(ssh, directory, operation, data, timeout):
    import subprocess
    result = subprocess.run([*ssh, command(directory, operation)], input=data, capture_output=True, timeout=timeout)
    if result.returncode == 4:
        reason = result.stdout.decode('ascii', 'replace').strip()
        if reason in COMPATIBILITY_ERRORS:
            raise IncompatibleSpool(reason)
    if result.returncode:
        raise OSError(f'{operation} spool append failed (exit {result.returncode})')


def command(directory, operation, origin='', *, bound=True, stamp=None):
    # A hub may have just a spool, with no installed Hearwire modules. Ship the
    # exact store primitives used locally; stdin remains the legacy JSONL wire.
    import inspect
    import shlex
    import hub_store

    parts = ['import json, os, sys, threading, time', 'from pathlib import Path',
             'from contextlib import contextmanager', 'LOCK = threading.RLock()']
    parts.extend(inspect.getsource(item) for item in (hub_store.locked, hub_store.write_event_record,
                 ordinary_reply, bound_reply, IncompatibleSpool,
                 consumer_ready, require_consumer, input_record, append, admit))
    parts.append('try: sys.exit(admit(Path.cwd(), *sys.argv[1:]))\n'
                 'except IncompatibleSpool as exc: print(str(exc), end=""); sys.exit(4)')
    # Keep the complete command below the Git-for-Windows sh -c argument limit.
    import base64
    import zlib
    source = base64.b64encode(zlib.compress('\n'.join(parts).encode())).decode('ascii')
    program = f'import base64,zlib; exec(zlib.decompress(base64.b64decode({source!r})))'
    at = time.time() if operation == 'forward' and stamp is None else float(stamp or 0)
    return (f'umask 077; cd {shlex.quote(directory)} || exit 3; '
            'py=python3; command -v "$py" >/dev/null || py="$HOME/hearwire/.venv/bin/python"; '
            + 'if command -v "$py" >/dev/null; then exec "$py" -I -B -c ' + shlex.quote(program)
            + ' ' + shlex.join([operation, origin]) + '; fi; '
            + f'op={shlex.quote(operation)}; origin={shlex.quote(origin)}; bound={int(bound)}; at={at}; ' + SHELL_ADMIT)


# -- Connection sharing for the unrestricted forward (opt-in: ssh_control_master) -----------------
# A forward pays a full SSH handshake per event (150-400 ms). With ssh_control_master true in
# config.local.json (or HEARWIRE_SSH_CONTROL_MASTER=1), forwards ride a shared master connection held
# for CONTROL_PERSIST_S seconds. Forwards themselves never become the master (ControlMaster=no): an
# OpenSSH master forked by a forward keeps the caller's stderr pipe open on some versions, which would
# hold subprocess.run until its timeout. A separate detached `ssh ... true` with ControlMaster=auto and
# no pipes starts the master instead. Never on Windows (its OpenSSH has no multiplexing), and never on
# the restricted path, whose ControlMaster=no is deliberate (relay_client.ISOLATION).
CONTROL_FLAG, CONTROL_ENV = 'ssh_control_master', 'HEARWIRE_SSH_CONTROL_MASTER'
CONTROL_PERSIST_S = 120
CONTROL_SOCKET = '%C'     # hash of host, port, user: short and fixed-length (OpenSSH 6.7+)
_SOCKET_PATH_MAX = 100    # sun_path is 104 bytes on macOS; ssh adds a temporary suffix while binding
# Fatal option errors OpenSSH prints before it connects. A mux error after a session opened is NOT
# here: the hub may already hold the reply, and a retry could speak it twice.
_CONTROL_REJECTED = ('ControlPath', 'ControlMaster', 'ControlPersist', 'percent_expand', 'unknown key',
                     'Bad configuration option', 'command-line line')


def control_enabled(settings, env=None, platform=None):
    env = os.environ if env is None else env
    if (platform or sys.platform) == 'win32':
        return False
    raw = str(env.get(CONTROL_ENV) or '').strip().lower()
    if raw in ('1', 'true', 'yes', 'on'):
        return True
    if raw in ('0', 'false', 'no', 'off'):
        return False
    return isinstance(settings, dict) and settings.get(CONTROL_FLAG) is True


def control_dir(home=None):
    """A private (0700, owned, not a link) socket directory, or None if it cannot be made so."""
    import stat
    base = Path(home) if home else Path.home()
    path = base / '.hearwire' / 'ssh-mux'
    try:
        os.makedirs(path.parent, mode=0o700, exist_ok=True)
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
        info = os.lstat(path)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            return None
        if stat.S_IMODE(info.st_mode) & 0o077:
            os.chmod(path, 0o700)
            if stat.S_IMODE(os.lstat(path).st_mode) & 0o077:
                return None
    except (OSError, AttributeError):
        return None
    if len(str(path)) + 1 + 40 + 20 > _SOCKET_PATH_MAX:
        return None
    return path


def control_options(settings, env=None, platform=None, home=None):
    """ssh -o options for a forward that uses a shared connection when one is up, else []."""
    if not control_enabled(settings, env, platform):
        return []
    path = control_dir(home)
    if path is None:
        return []
    return ['-o', 'ControlMaster=no', '-o', f'ControlPath={path / CONTROL_SOCKET}']


def control_rejected(result):
    """True when ssh refused the sharing options before connecting (so nothing reached the hub)."""
    if getattr(result, 'returncode', None) != 255 or (getattr(result, 'stdout', '') or '').strip():
        return False
    err = getattr(result, 'stderr', '') or ''
    return 'hearwire-state ' not in err and any(word in err for word in _CONTROL_REJECTED)


def warm_control_master(base, host, settings, detach, log=lambda _: None, env=None, platform=None, home=None):
    """Start the shared master in the background when none is up. One starter per CONTROL_PERSIST_S/4
    (an O_EXCL marker), detached with no pipes; it runs `true` on the hub and stays CONTROL_PERSIST_S
    seconds after the last forward. False when nothing was started."""
    if not control_enabled(settings, env, platform):
        return False
    path = control_dir(home)
    if path is None:
        return False
    marker = path / '.starting'
    try:
        try:
            if time.time() - os.lstat(marker).st_mtime < CONTROL_PERSIST_S / 4:
                return False
            os.unlink(marker)
        except FileNotFoundError:
            pass
        os.close(os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except OSError:
        return False
    try:
        detach([*base, '-o', 'ControlMaster=auto', '-o', f'ControlPath={path / CONTROL_SOCKET}',
                '-o', f'ControlPersist={CONTROL_PERSIST_S}', host, 'true'])
        return True
    except Exception as exc:
        log(f'forward: ssh connection sharing not started ({type(exc).__name__})')
        return False
