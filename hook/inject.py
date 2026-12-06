#!/usr/bin/env python3
"""inbox/ -> the tmux pane running Claude Code or Codex (WSL side). Stdlib only.

listener.py (Windows) drops one JSON per utterance into VOICE_DIR/inbox. This
watches that directory and types the text into a tmux pane, optionally pressing
Enter. It is the only half that knows what a session is; listener.py is the only
half that knows what a microphone is.

tmux is the injection path because it is the one that works: the desktop app has
no text-injection surface at all, and OS-level SendKeys types into whatever window
happens to be focused -- fine until you alt-tab mid-sentence. `hook/voice-claude`
sets up that tmux session (Claude or Codex plus this, pinned) for exactly that case.

Run it in any WSL tab (it outlives individual Claude sessions):
    python3 hook/inject.py run
Pick a target explicitly when more than one Claude/Codex is open:
    python3 hook/inject.py panes
    python3 hook/inject.py pin %3
Config (VOICE_DIR/config.json): inject_auto_submit, inject_target, inject_poll_ms.
"""
import json
import os
import subprocess
import sys
import time

if not __package__:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "core"))
import router_language

if __package__:
    from .auxiliary_log import append_log
else:
    from auxiliary_log import append_log

VOICE_DIR = os.environ.get("HEARWIRE_DIR") or os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))
INBOX = os.path.join(VOICE_DIR, "inbox")
UNDELIVERED = os.path.join(INBOX, "undelivered")
CONFIG = os.path.join(VOICE_DIR, "config.json")
PIN = os.path.expanduser("~/.hearwire/voice-target")
LOG = os.path.join(VOICE_DIR, "hearwire-input.log")

DEFAULTS = dict(inject_auto_submit=False, inject_target=None, inject_poll_ms=150)
DELIVERY_GRACE_S = 120      # no pane for this long -> park the text rather than spin on it
UNDELIVERED_MAX = 200       # cap the parked-utterance pile; oldest first


def cfg():
    c = dict(DEFAULTS)
    try:
        with open(CONFIG, encoding="utf-8") as f:
            c.update({k: v for k, v in json.load(f).items() if k in DEFAULTS})
    except Exception:
        pass
    return c


def log(msg):
    line = time.strftime("%H:%M:%S ") + msg
    append_log(LOG, line)
    print(line, flush=True)


def _tmux(*args, timeout=5):
    return subprocess.run(["tmux", *args], capture_output=True, text=True, timeout=timeout)


AGENT_COMMANDS = {"claude", "claude-code", "codex"}


def foreground_agent(pane):
    """Check the current command immediately before sending keys, including Enter."""
    try:
        probe = _tmux("display-message", "-p", "-t", pane, "#{pane_current_command}")
        return probe.returncode == 0 and probe.stdout.strip().lower() in AGENT_COMMANDS
    except (OSError, subprocess.SubprocessError):
        return False


def bound_foreground_agent(pane, thread):
    """A phone targets a thread. A pane number and executable name survive session switches.

    Linux and WSL can additionally attest a native foreground process with a single open,
    writable session transcript. Other hosts and older or multiplexed CLIs fail closed.
    The local keyboard and unaddressed local injection keep their existing checks.
    """
    from hook.inbox_hook import transcript_path
    from pathlib import Path
    import stat

    try:
        probe = _tmux("display-message", "-p", "-t", pane, "#{pane_pid}", timeout=2)
        shell = probe.stdout.strip()
        if probe.returncode or not shell.isdecimal():
            return False
        proc = Path("/proc")
        shell_fields = (proc / shell / "stat").read_text().rsplit(")", 1)[1].split()
        group = shell_fields[5]  # Linux stat's tpgid (field 8), the tty's foreground process group.
        if not group.isdecimal() or int(group) <= 1 or int(shell_fields[4]) <= 0:
            return False
        leader = proc / group
        agent = (leader / "exe").resolve(strict=True).name
        if agent not in ("codex", "claude"):
            return False
        fields = (leader / "stat").read_text().rsplit(")", 1)[1].split()
        if fields[2] != group or fields[5] != group or fields[4] != shell_fields[4]:
            return False
        root = ((Path(os.getenv("CODEX_HOME") or Path.home() / ".codex") / "sessions") if agent == "codex"
                else (Path(os.getenv("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"))
        matched = False
        for descriptor in (leader / "fd").iterdir():
            raw = os.readlink(descriptor)
            path = Path(raw)
            if path.suffix != ".jsonl" or not path.is_relative_to(root):
                continue
            info = (leader / "fdinfo" / descriptor.name).read_text().splitlines()
            flags = next(row.split()[1] for row in info if row.startswith("flags:"))
            if int(flags, 8) & os.O_ACCMODE == os.O_RDONLY:
                continue
            if not transcript_path(raw, agent, thread):
                return False
            opened, named = descriptor.stat(), path.stat()
            if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or not os.path.samestat(opened, named):
                return False
            matched = True
        return matched
    except (OSError, ValueError, IndexError, StopIteration, subprocess.SubprocessError):
        return False


def panes():
    """Every pane, newest-active first, with a guess at which is Claude Code."""
    fmt = "#{pane_id}\t#{pane_current_command}\t#{window_name}\t#{pane_active}\t#{window_activity}"
    r = _tmux("list-panes", "-a", "-F", fmt)
    if r.returncode != 0:
        return []
    out = []
    for line in r.stdout.strip().splitlines():
        parts = line.split("\t")
        if len(parts) < 5:
            continue
        pid, cmd, win, active, activity = parts[:5]
        out.append(dict(id=pid, cmd=cmd, window=win, active=active == "1",
                        activity=int(activity or 0),
                        claude=cmd.lower() in AGENT_COMMANDS))
    out.sort(key=lambda p: (p["claude"], p["activity"]), reverse=True)
    return out


def target(c):
    """Pinned pane wins, then config, then the most recently active claude pane."""
    live = panes()
    pin = _read(PIN)
    if pin:
        if any(p["id"] == pin for p in live):
            return pin
        log(f"target {pin} is gone; falling back to auto-detect")
        try:
            os.remove(PIN)          # clear it now, so a dead pin doesn't spam this every poll
        except OSError:
            pass
    elif c["inject_target"]:
        if any(p["id"] == c["inject_target"] for p in live):
            return c["inject_target"]
        log(f"target {c['inject_target']} is gone; falling back to auto-detect")
    for p in live:
        if p["claude"]:
            return p["id"]
    return None


def _read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return None


def cap_undelivered():
    """Keep at most UNDELIVERED_MAX files in inbox/undelivered, oldest first.
    A pile there means nothing has been listening for a while; that should be
    noticed, not left to grow forever."""
    try:
        names = [f for f in os.listdir(UNDELIVERED) if f.endswith(".json")]
    except OSError:
        return
    if len(names) <= UNDELIVERED_MAX:
        return
    entries = []
    for n in names:
        p = os.path.join(UNDELIVERED, n)
        try:
            entries.append((os.path.getmtime(p), p))
        except OSError:
            continue
    entries.sort()
    for _, p in entries[:len(entries) - UNDELIVERED_MAX]:
        try:
            os.remove(p)
        except OSError:
            pass


def send(pane, text, submit):
    """-l sends the text literally, so a transcript containing 'Enter' or ';'
    is typed rather than interpreted as key names."""
    safe_text = router_language.strip_controls(text).strip()
    submit = submit and not router_language.has_controls(text) and not router_language.risky(safe_text)
    if not safe_text or not foreground_agent(pane):
        return False
    r = _tmux("send-keys", "-t", pane, "-l", "--", safe_text)
    if r.returncode != 0:
        log(f"send failed for {pane}: tmux exit {r.returncode}")
        return False
    if submit:
        time.sleep(0.05)       # the TUI needs the paste to land before the newline
        if not foreground_agent(pane):
            return False
        r = _tmux("send-keys", "-t", pane, "Enter")
        if r.returncode != 0:
            log(f"submit failed for {pane}: tmux exit {r.returncode}")
            return False
    return True


def run():
    c = cfg()
    os.makedirs(INBOX, mode=0o700, exist_ok=True)
    poll = c["inject_poll_ms"] / 1000
    log(f"inject: watching {INBOX}  auto_submit={c['inject_auto_submit']}")
    first_failure = {}
    while True:
        try:
            names = sorted(f for f in os.listdir(INBOX) if f.endswith(".json"))
        except OSError:
            names = []
        for name in names:
            path = os.path.join(INBOX, name)
            try:
                with open(path, encoding="utf-8") as f:
                    job = json.load(f)
            except Exception:
                continue                       # still being written; next pass gets it
            text = job.get("text")
            if not isinstance(text, str) or not router_language.strip_controls(text).strip():
                os.remove(path)
                continue
            pane = target(c)
            if pane and send(pane, text, c["inject_auto_submit"]):
                os.remove(path)
                first_failure.pop(name, None)
                log(f"-> {pane}: {len(text)} chars")
                continue
            t0 = first_failure.setdefault(name, time.time())
            if time.time() - t0 > DELIVERY_GRACE_S:
                os.makedirs(UNDELIVERED, mode=0o700, exist_ok=True)
                os.replace(path, os.path.join(UNDELIVERED, name))
                cap_undelivered()
                first_failure.pop(name, None)
                log(f"parked (no claude pane for {DELIVERY_GRACE_S}s): {len(text)} chars")
            break                              # keep order: do not skip past a stuck utterance
        time.sleep(poll)


def main(argv):
    if hasattr(os, "umask"):
        os.umask(0o077)
    cmd = argv[1] if len(argv) > 1 else "run"
    if cmd == "run":
        try:
            run()
        except KeyboardInterrupt:
            print()
        return 0
    if cmd == "panes":
        cur = target(cfg())
        for p in panes():
            print(f"{'*' if p['id'] == cur else ' '} {p['id']:<6} {p['cmd']:<12} "
                  f"{p['window']}{'  <- claude?' if p['claude'] else ''}")
        print(f"\n* = current target. Pin one: python3 hook/inject.py pin <pane_id>")
        return 0
    if cmd == "pin":
        if len(argv) < 3:
            print("usage: inject.py pin %3   (or 'pin auto' to clear)")
            return 2
        if argv[2] == "auto":
            try:
                os.remove(PIN)
            except OSError:
                pass
            print("target: auto-detect")
            return 0
        with open(PIN, "w") as f:
            f.write(argv[2])
        print("pinned", argv[2])
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv) or 0)
