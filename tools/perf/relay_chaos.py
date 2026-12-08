#!/usr/bin/env python3
"""Relay liveness chaos run: no network, no SSH, POSIX only (T0-2).

It runs the real legacy hub shell (remote_relay.TAIL) behind two stand-ins for OpenSSH:

  client  -> fake-ssh -> fake-sshd -> sh -c TAIL   (beat, reader, dog)

fake-sshd behaves like sshd for a session without a pty: it starts the shell in a new session,
forwards its stdout and stderr, and on disconnect it exits WITHOUT signalling the shell, so the
shell must notice on its own. The client is the relay's loop in miniature: the real BeatWatchdog
and reconnect_delay, a beat on stderr, events on stdout.

Scenarios: kill-client, kill-shell, kill-beat, freeze-beat, stall-sshd (a silent network drop:
sshd never notices, so the next connection's lease must reap the old one).

For each scenario it reports offline detection (fault -> client sees the connection end),
reconnect (connection end -> first beat on the new connection) and the processes left in the old
shell's session after it settles (0 orphans, and no `tail -n 0 -F`).

  python tools/perf/relay_chaos.py                    # real timing: 5 s beats, 12 s stale
  python tools/perf/relay_chaos.py --scale 0.2        # 1 s beats, 0.4 s dog, 2.4 s stale
  python tools/perf/relay_chaos.py --shell bash --json

--scale shortens only the shell's two sleep intervals (5 s beat, 2 s dog) and the client's stale
bound by the same factor; the command is otherwise byte for byte the shipped one.
"""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

HERE = Path(__file__).resolve()
ROOT = HERE.parents[2]
SCENARIOS = ("kill-client", "kill-shell", "kill-beat", "freeze-beat", "stall-sshd")
DEVICE = "chaos-desk"
BEAT_S = 5.0
DOG_S = 2.0
RECONNECT_LIMIT_S = 1.0


# ---------------------------------------------------------------- stand-ins (no repo imports)

def _pump(source, sink, on_fail):
    try:
        for chunk in iter(lambda: source.readline(), b""):
            sink.write(chunk)
            sink.flush()
    except (OSError, ValueError):
        on_fail()


def fake_sshd(run):
    """sshd for one no-pty session: start the shell, forward its output, exit on disconnect."""
    command = (Path(run) / "command.sh").read_text()
    shell = (Path(run) / "shell").read_text().strip()
    env = dict(os.environ, **json.loads((Path(run) / "env.json").read_text()))
    child = subprocess.Popen([shell, "-c", command], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, start_new_session=True, env=env)
    (Path(run) / f"sshd-{os.getpid()}.json").write_text(json.dumps(dict(sshd=os.getpid(), shell=child.pid)))
    gone = lambda: os._exit(255)      # like sshd: the shell is left running, its pipes close with us
    out = threading.Thread(target=_pump, args=(child.stdout, sys.stdout.buffer, gone), daemon=True)
    err = threading.Thread(target=_pump, args=(child.stderr, sys.stderr.buffer, gone), daemon=True)
    out.start()
    err.start()
    threading.Thread(target=lambda: (sys.stdin.buffer.read(), gone()), daemon=True).start()
    # sshd reaps its child as soon as it exits (SIGCHLD). An unreaped zombie would still answer
    # kill -0 and tail --pid, which real sshd never leaves behind.
    waiter = threading.Thread(target=child.wait, daemon=True)
    waiter.start()
    out.join()
    err.join()
    waiter.join()
    os._exit(child.returncode)


def fake_ssh(run):
    """The local ssh client: its own process, so killing it is a disconnect, not a server kill."""
    server = subprocess.Popen([sys.executable, str(HERE), "--fake-sshd", run], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    gone = lambda: os._exit(255)
    out = threading.Thread(target=_pump, args=(server.stdout, sys.stdout.buffer, gone), daemon=True)
    err = threading.Thread(target=_pump, args=(server.stderr, sys.stderr.buffer, gone), daemon=True)
    out.start()
    err.start()
    out.join()
    err.join()
    os._exit(server.wait())


# ---------------------------------------------------------------- client (the relay loop in miniature)

def _repo_imports():
    for path in (ROOT / "hook", ROOT / "core", ROOT):
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))


def client(run, stale_s):
    _repo_imports()
    from desktop_control import RELAY_BEAT, RELAY_PLAYBACK, BeatWatchdog
    from remote_relay import RECONNECT_FIRST_S, reconnect_delay

    lock = threading.Lock()

    def emit(kind, **fields):
        with lock:
            sys.stdout.write(json.dumps(dict(kind=kind, at=time.monotonic(), **fields)) + "\n")
            sys.stdout.flush()

    backoff = RECONNECT_FIRST_S
    while True:
        started = time.monotonic()
        p = subprocess.Popen([sys.executable, str(HERE), "--fake-ssh", run], stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        emit("connect", ssh=p.pid)

        def on_stale(age, p=p):
            emit("stale", age=age, ssh=p.pid)
            p.kill()

        dog = BeatWatchdog(on_stale, stale_s)

        def beats(p=p, dog=dog):
            first = True
            for line in p.stderr:
                if line.decode(errors="replace").rstrip() in (RELAY_BEAT, RELAY_PLAYBACK):
                    dog.beat()
                    if first:
                        emit("beat", ssh=p.pid)
                        first = False

        reader = threading.Thread(target=beats, daemon=True)
        reader.start()
        with dog:
            for _ in p.stdout:
                pass
        rc = p.wait()
        reader.join(2)
        emit("ended", ssh=p.pid, rc=rc, watchdog=dog.fired)
        delay, backoff = reconnect_delay(backoff, time.monotonic() - started)
        time.sleep(delay)


# ---------------------------------------------------------------- orchestrator

def processes():
    """[(pid, ppid, pgid, state, args)] from ps; works on Linux and macOS."""
    out = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,pgid=,stat=,args="], capture_output=True, text=True,
                         check=True).stdout
    rows = []
    for line in out.splitlines():
        parts = line.split(None, 4)
        if len(parts) >= 4:
            rows.append((int(parts[0]), int(parts[1]), int(parts[2]), parts[3], parts[4] if len(parts) > 4 else ""))
    return rows


def session_members(leader):
    """Live processes in the shell's process group (sshd starts the shell with setsid)."""
    return [r for r in processes() if r[2] == leader and not r[3].startswith("Z")]


def orphan_tails(members):
    return [r for r in members if r[4].split()[:1] == ["tail"] and "-F" in r[4].split()]


def build_command(hub, scale):
    _repo_imports()
    import routing

    saved = routing.directory, routing.device
    routing.directory, routing.device = str(hub), DEVICE
    try:
        spec = importlib.util.spec_from_file_location("relay_chaos_tail", ROOT / "hook" / "remote_relay.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        command = module.TAIL
    finally:
        routing.directory, routing.device = saved
    if scale != 1:
        for old, new in (("sleep 5 >/dev/null", f"sleep {BEAT_S * scale:g} >/dev/null"),
                         ("while sleep 2 >/dev/null", f"while sleep {DOG_S * scale:g} >/dev/null")):
            if command.count(old) != 1:
                raise SystemExit(f"cannot scale the shell: {old!r} not found once")
            command = command.replace(old, new)
    return command


class Run:
    def __init__(self, base, shell, scale, stale_s, no_tail_pid=False):
        self.dir = Path(tempfile.mkdtemp(prefix="relay-chaos-", dir=base))
        self.hub = self.dir / "hub"
        (self.dir / "command.sh").write_text(build_command(self.hub, scale))
        (self.dir / "shell").write_text(shell)
        # The shell skips GNU tail --pid under POSIXLY_CORRECT: the macOS/BSD parent-check path.
        (self.dir / "env.json").write_text(json.dumps(dict(POSIXLY_CORRECT="1") if no_tail_pid else {}))
        self.events = []
        self.cond = threading.Condition()
        self.client = None
        self.stale_s = stale_s
        self.spawned = []

    def start_client(self):
        self.client = subprocess.Popen([sys.executable, str(HERE), "--client", str(self.dir), "--stale-s",
                                        str(self.stale_s)], stdout=subprocess.PIPE, text=True,
                                       start_new_session=True)
        threading.Thread(target=self._read, args=(self.client,), daemon=True).start()

    def _read(self, proc):
        for line in proc.stdout:
            with self.cond:
                self.events.append(json.loads(line))
                self.cond.notify_all()

    def wait_event(self, kind, after, timeout):
        deadline = time.monotonic() + timeout
        with self.cond:
            while True:
                for event in self.events:
                    if event["kind"] == kind and event["at"] >= after:
                        return event
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                self.cond.wait(left)

    def connections(self):
        found = []
        for path in self.dir.glob("sshd-*.json"):
            try:
                found.append(json.loads(path.read_text()))
            except ValueError:
                pass
        return found

    def connection(self, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            live = [c for c in self.connections() if session_members(c["shell"])]
            if live:
                return max(live, key=lambda c: c["shell"])
            time.sleep(0.05)
        raise RuntimeError("no connection came up")

    def beat_pid(self, shell, scale, timeout=10):
        """The beat subshell: the parent of the shell's `sleep <beat>`."""
        wanted = ["sleep", f"{BEAT_S * scale:g}"]
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for pid, ppid, _, _, args in session_members(shell):
                if args.split() == wanted:
                    return ppid
            time.sleep(0.02)
        raise RuntimeError("no beat subshell found")

    def close(self):
        for proc in [self.client] + self.spawned:
            if proc and proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
        for conn in self.connections():
            for pid in (conn["sshd"],):
                try:
                    os.kill(pid, signal.SIGCONT)
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
            try:
                os.killpg(conn["shell"], signal.SIGCONT)
                os.killpg(conn["shell"], signal.SIGKILL)
            except OSError:
                pass
        shutil.rmtree(self.dir, ignore_errors=True)


def settle(leader, limit):
    """Seconds until the old shell's process group is empty, or None; and what was left."""
    start = time.monotonic()
    while True:
        left = session_members(leader)
        if not left:
            return time.monotonic() - start, []
        if time.monotonic() - start > limit:
            return None, left
        time.sleep(0.05)


def scenario(name, base, shell, scale, stale_s, no_tail_pid=False):
    run = Run(base, shell, scale, stale_s, no_tail_pid)
    result = dict(scenario=name, shell=shell, scale=scale, stale_s=round(stale_s, 3), tail_pid=not no_tail_pid)
    beat_s, dog_s = BEAT_S * scale, DOG_S * scale
    # Worst case: one beat interval to notice, one dog round, the 8-round freeze window, slack.
    settle_limit = stale_s + beat_s + 10 * dog_s + 3
    try:
        run.start_client()
        first = run.wait_event("beat", 0, 15)
        if not first:
            raise RuntimeError("client never saw a beat")
        conn = run.connection()
        leader = conn["shell"]
        result["connected_in_s"] = round(first["at"] - run.events[0]["at"], 3)
        time.sleep(min(beat_s, 1.0))
        fault_at = time.monotonic()
        if name == "kill-client":
            os.kill(run.client.pid, signal.SIGKILL)   # its ssh child lives on until a write fails
        elif name == "kill-shell":
            os.kill(leader, signal.SIGKILL)
        elif name == "kill-beat":
            os.kill(run.beat_pid(leader, scale), signal.SIGKILL)
        elif name == "freeze-beat":
            os.kill(run.beat_pid(leader, scale), signal.SIGSTOP)
        elif name == "stall-sshd":
            os.kill(conn["sshd"], signal.SIGSTOP)
        if name != "kill-client":
            ended = run.wait_event("ended", fault_at, stale_s + beat_s + 10)
            if ended is None:
                result["detected_s"] = None
            else:
                result["detected_s"] = round(ended["at"] - fault_at, 3)
                result["by_watchdog"] = ended["watchdog"]
                again = run.wait_event("beat", ended["at"], 10)
                result["reconnect_s"] = round(again["at"] - ended["at"], 3) if again else None
        took, left = settle(leader, settle_limit)
        result["old_session_gone_s"] = None if took is None else round(took, 3)
        result["orphans"] = len(left)
        result["orphan_tails"] = len(orphan_tails(left))
        result["leftover"] = [r[4][:80] for r in left]
        if name != "kill-client":
            # The new connection must still be the only live one.
            live = [c for c in run.connections() if session_members(c["shell"])]
            result["live_connections"] = len(live)
    finally:
        run.close()
    ok = result.get("orphans") == 0 and result.get("orphan_tails") == 0
    if name != "kill-client":
        ok = (ok and result.get("detected_s") is not None and result["detected_s"] <= stale_s + 0.5
              and result.get("reconnect_s") is not None and result["reconnect_s"] <= RECONNECT_LIMIT_S
              and result.get("live_connections") == 1)
    result["ok"] = bool(ok)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--fake-ssh", metavar="RUN")
    parser.add_argument("--fake-sshd", metavar="RUN")
    parser.add_argument("--client", metavar="RUN")
    parser.add_argument("--stale-s", type=float, default=None)
    parser.add_argument("--scale", type=float, default=1.0, help="shell sleep and stale-bound factor")
    parser.add_argument("--shell", default="sh")
    parser.add_argument("--scenario", action="append", choices=SCENARIOS)
    parser.add_argument("--no-tail-pid", action="store_true", help="exercise the non-GNU tail path")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.fake_sshd:
        return fake_sshd(args.fake_sshd)
    if args.fake_ssh:
        return fake_ssh(args.fake_ssh)
    if args.client:
        return client(args.client, args.stale_s)
    if os.name == "nt":
        raise SystemExit("relay_chaos needs a POSIX shell and ps")
    shell = shutil.which(args.shell) or raise_missing(args.shell)
    stale_s = args.stale_s if args.stale_s is not None else 12.0 * args.scale
    base = Path(tempfile.mkdtemp(prefix="relay-chaos-"))
    results = []
    try:
        for name in args.scenario or SCENARIOS:
            results.append(scenario(name, str(base), shell, args.scale, stale_s, args.no_tail_pid))
            if not args.json:
                print(json.dumps(results[-1]), flush=True)
    finally:
        shutil.rmtree(base, ignore_errors=True)
    if args.json:
        print(json.dumps(results, indent=2))
    return 0 if all(r["ok"] for r in results) else 1


def raise_missing(name):
    raise SystemExit(f"shell {name!r} not found")


if __name__ == "__main__":
    sys.exit(main())
