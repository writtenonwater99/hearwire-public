"""Time the actual hook scripts and isolated database and transport scenarios."""
import contextlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time

from run import ROOT, distribution, ms


REPLY = "The build completed and all checks passed."

# Child (including deferred children) only. Replaces the SSH transport, while leaving
# Python startup, file spooling, detached launch and real broker validation in place.
TRANSPORT = r"""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

_run = subprocess.run

def local_only(*args, **kwargs):
    argv = args[0] if args else kwargs.get("args")
    if not isinstance(argv, (list, tuple)) or not argv or Path(argv[0]).stem.lower() != "ssh":
        return _run(*args, **kwargs)
    profile = os.environ.get("PERF_TRANSPORT", "")
    if not profile:
        raise RuntimeError("benchmark blocked SSH")
    input_data = kwargs["input"]
    mark = Path(os.environ["HEARWIRE_DIR"]) / "transport.jsonl"
    start = time.perf_counter()
    if profile == "slow":
        time.sleep(.45)
    elif profile == "unreachable":
        raise ConnectionRefusedError("synthetic unreachable hub")
    if argv[-1] == "hearwire-relay-v1 forward":
        response = _run([sys.executable, "-B", os.environ["PERF_BROKER"], "--root",
                         os.environ["PERF_RELAY_ROOT"], "--origin", "bench"],
                        input=input_data, capture_output=True, check=True,
                        env=dict(os.environ, SSH_ORIGINAL_COMMAND=argv[-1]))
    elif profile == "legacy-shell":
        response = _run([os.environ["PERF_BASH"], "-c", argv[-1]], input=input_data,
                        cwd=os.environ["HOME"], encoding="utf-8", capture_output=True)
    elif profile in {"slow", "mock"}:
        response = subprocess.CompletedProcess(argv, 0, "receiver", "hearwire-state 0 0 0")
    else:
        raise RuntimeError("benchmark blocked SSH")
    with mark.open("a", encoding="utf8") as log:
        log.write(json.dumps(dict(ms=(time.perf_counter() - start) * 1000, profile=profile)) + "\n")
    return response

subprocess.run = local_only
"""


def guarded_test_env(base):
    stub = base / "transport"
    stub.mkdir(exist_ok=True)
    (stub / "sitecustomize.py").write_text(TRANSPORT, encoding="utf8")
    return dict(os.environ, PYTHONPATH=str(stub))


def event(name, **fields):
    return dict(hook_event_name=name, session_id="perf-session", last_assistant_message=REPLY,
                prompt="Please continue.", cwd=str(ROOT), notification_type="permission_prompt",
                tool_name="Bash", tool_input={"command": "echo perf"}, **fields)


def trial(script, payload, env, *, extra=(), options=(), allow_stdout=False):
    command = [sys.executable, *options, str(ROOT / script), *extra]
    start = time.perf_counter()
    run = subprocess.run(command, cwd=ROOT, input=json.dumps(payload).encode(), capture_output=True,
                         env=env, timeout=15, check=True)
    elapsed = ms(start)
    if run.stdout and not allow_stdout:
        raise AssertionError(f"unexpected hook stdout in {script}")
    return elapsed, run


def opencode_plugin(base, env, count):
    node = shutil.which("node")
    if not node:
        return dict(unavailable="Node.js absent")
    from agent_adapters.opencode import contents

    (base / "plugin.mjs").write_bytes(contents(ROOT, None))
    driver = base / "driver.mjs"
    driver.write_text("""
const start = process.hrtime.bigint();
const { default: plugin } = await import('./plugin.mjs');
const imported = Number(process.hrtime.bigint() - start) / 1e6;
const dispatch = [];
const location = { directory: process.cwd() };
const ready = new Promise(resolve => {
  plugin.setup({ location, event: { async *subscribe() {
    for (let i = 0; i < Number(process.argv[2]); i++) {
      const begin = process.hrtime.bigint();
      yield { type: 'session.text.ended', location, data: {text: 'The build passed.', sessionID: 'opencode-perf'} };
      dispatch.push(Number(process.hrtime.bigint() - begin) / 1e6);
      await new Promise(done => setTimeout(done, 120));
    }
    resolve();
  } } });
});
await ready;
console.log(JSON.stringify({ imported, dispatch }));
""", encoding="utf8")
    start = time.perf_counter()
    old = len(list((base / "spool").glob("*.json")))
    output = subprocess.check_output([node, str(driver), str(count)], cwd=ROOT, env=env, timeout=30)
    wall = ms(start)
    wait_for(lambda: len(list((base / "spool").glob("*.json"))) >= old + count, seconds=8)
    data = json.loads(output)
    return dict(node_module_import_ms=data["imported"], plugin_dispatch_ms=distribution(data["dispatch"]),
                whole_driver_with_pacing_ms=wall)


def git_bash():
    if sys.platform != "win32":
        return shutil.which("bash")
    git = shutil.which("git")
    path = Path(git).parents[1] / "bin/bash.exe" if git else None
    return str(path) if path and path.is_file() else None


def configured_shells(base, env, count):
    from install_user import hook_command

    if sys.platform != "win32":
        return dict(unavailable="Windows-specific command wrappers")
    bash = git_bash()
    powershell = shutil.which("powershell.exe")
    result = {}
    for label, prefix, script, name, noop in (
        ("codex_stop", [powershell, "-NoProfile", "-NonInteractive", "-Command"],
         "codex.py", "Stop", "exit"),
        ("claude_prompt", [bash, "-c"], "speak.py", "UserPromptSubmit", "true"),
    ):
        if not prefix[0]:
            result[label] = dict(unavailable="host shell absent")
            continue
        direct = []
        wrapped = []
        shell_only = []
        for index in range(count):
            (base / "heartbeat").touch()
            payload = event(name)
            payload["session_id"] = f"perf-shell-{label}-{index}"
            direct.append(trial("hook/" + script, payload, env)[0])
            spool = base / "spool"
            before = len(list(spool.glob("*.json"))) if name == "Stop" else None
            for command, measurements in ((hook_command(script), wrapped), (noop, shell_only)):
                start = time.perf_counter()
                completed = subprocess.run([*prefix, command], input=json.dumps(payload).encode(),
                                           env=env, cwd=ROOT, capture_output=True, check=True, timeout=15)
                measurements.append(ms(start))
                if completed.stdout:
                    raise AssertionError(f"unexpected stdout via {label} wrapper")
            if before is not None and len(list(spool.glob("*.json"))) != before + 1:
                raise AssertionError(f"{label} wrapper did not spool the hook's reply")
        result[label] = dict(direct_ms=distribution(direct), with_shell_ms=distribution(wrapped),
                             shell_only_ms=distribution(shell_only))
    return result


def approval_latency(base, env, count):
    """Real native worker, fail-closed test against a port refusing or stalling TLS."""
    path = Path.home() / ".hearwire/mcp-relay.json"
    Path(env["HEARWIRE_CONFIG"]).write_text(
        '{"device":"bench","phone_approvals":true}', encoding="utf8")
    result = {}
    for mode in ("refused", "tls_stall"):
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            raw = json.dumps(dict(url=f"https://127.0.0.1:{server.getsockname()[1]}",
                                  token="perf-test-token-" * 3)).encode()
            path.unlink(missing_ok=True)
            if os.name == "nt":
                from windows_acl import create_private_file
                with create_private_file(path) as stream:
                    stream.write(raw)
            else:
                with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
                    stream.write(raw)
            peers = []
            stop = threading.Event()

            def accept():
                while not stop.is_set():
                    try:
                        peer, _ = server.accept()
                    except (TimeoutError, OSError):
                        continue
                    peers.append(peer)

            if mode == "tls_stall":
                server.listen(8)
                server.settimeout(.1)
                thread = threading.Thread(target=accept)
                thread.start()
            try:
                for hook, name in (("codex.py", "PermissionRequest"), ("speak.py", "Notification")):
                    samples = []
                    for _ in range(count):
                        (base / "heartbeat").touch()
                        samples.append(trial(f"hook/{hook}", event(name), env)[0])
                    result[f"{hook}/{mode}"] = distribution(samples)
                if mode == "tls_stall":
                    wait_for(lambda: len(peers) == 2 * count, seconds=3)
                    result["accepted_tls_connections"] = len(peers)
            finally:
                stop.set()
                if mode == "tls_stall":
                    thread.join()
                    for peer in peers:
                        peer.close()
    return result


def cold_warm(script, payload, env, pycache, n, *, extra=()):
    # Isolate bytecode state. Cold here means fresh interpreter and no .pyc files.
    cold = [trial(script, payload, env, extra=extra, options=("-B", "-X", f"pycache_prefix={pycache}/empty"))[0]
            for _ in range(n)]
    warm_options = ("-X", f"pycache_prefix={pycache}/warm")
    prime = dict(env)
    prime.pop("PYTHONDONTWRITEBYTECODE")
    trial(script, payload, prime, extra=extra, options=warm_options)
    warm = [trial(script, payload, env, extra=extra, options=warm_options)[0] for _ in range(n)]
    traces = []
    for _ in range(min(n, 5)):
        _, run = trial(script, payload, env, extra=extra, options=(*warm_options, "-X", "importtime"))
        imports = [(int(m[1]), int(m[2]), m[3].strip()) for line in run.stderr.decode(errors="replace").splitlines()
                   if (m := re.match(r"import time:\s+(\d+)\s+\|\s+(\d+)\s+\|(.*)", line))]
        traces.append(imports)
    return dict(no_bytecode_ms=distribution(cold), cached_bytecode_ms=distribution(warm),
                import_self_total_ms=distribution([sum(row[0] for row in trace) / 1000 for trace in traces]),
                largest_imports_us=sorted(traces[-1], reverse=True)[:15])


def t3_database(base):
    path = Path(os.environ["T3CODE_HOME"]) / "userdata/statev2.sqlite"
    path.parent.mkdir(parents=True)
    with contextlib.closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE orchestration_v2_projection_provider_threads(thread_id TEXT, payload_json TEXT);
            CREATE TABLE orchestration_v2_projection_threads(thread_id TEXT PRIMARY KEY, title TEXT);
            INSERT INTO orchestration_v2_projection_threads VALUES ('perf-thread', 'Benchmark thread');
        """)
        rows = [(f"thread-{i}", json.dumps({"nativeThreadRef": {"nativeId": f"session-{i}"}}))
                for i in range(4000)]
        rows.append(("perf-thread", json.dumps({"nativeThreadRef": {"nativeId": "perf-session"}})))
        db.executemany("INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?)", rows)
    return path


def wait_for(predicate, seconds=3):
    deadline = time.perf_counter() + seconds
    while not predicate():
        if time.perf_counter() > deadline:
            raise TimeoutError("isolated benchmark worker did not finish")
        time.sleep(.005)


def measure(base, args):
    # A present heartbeat and maintenance stamp represent an already running speaker
    # and avoid creating host services or launching a real audio backend.
    heartbeat = base / "heartbeat"
    heartbeat.touch()
    hub_root = Path.home() / ".hearwire"
    (hub_root / ".sessions-sweep").touch()
    collections = {}
    from install_user import AGENTS

    env = dict(os.environ)
    for agent, (_, filename, events) in AGENTS.items():
        for name, options in events.items():
            heartbeat.touch()
            payload = event(name, **({"agent_id": "perf-agent"} if name.startswith("Subagent") else {}))
            record = cold_warm(f"hook/{filename}", payload, env, base / "pycache", args.samples)
            record["agent_waits_for_exit"] = not options.get("async", False)
            collections[f"{agent}/{name}"] = record
    for agent, payload in (("gemini", event("AfterAgent", prompt_response=REPLY)),
                           ("opencode", event("session.text.ended", text=REPLY)),
                           ("aider", {})):
        heartbeat.touch()
        collections[agent] = cold_warm("hook/agent_voice.py", payload, env, base / "pycache",
                                      args.samples, extra=(agent,))
    heartbeat.touch()
    collections["opencode_plugin"] = opencode_plugin(base, env, min(args.samples, 8))
    collections["configured_windows_shells"] = configured_shells(base, env, args.samples)
    warm = ("-X", f"pycache_prefix={base / 'pycache/warm'}")
    script = "hook/codex.py"
    payload = event("Stop")
    t3 = t3_database(base)
    locks = {}
    n = min(args.samples, 5)
    heartbeat.touch()
    locks["t3_4001_rows_ms"] = distribution([trial(script, payload, env, options=warm)[0] for _ in range(n)])
    with contextlib.closing(sqlite3.connect(t3)) as db:
        db.execute("BEGIN EXCLUSIVE")
        heartbeat.touch()
        locked = []
        for _ in range(n):
            heartbeat.touch()
            locked.append(trial(script, payload, env, options=warm)[0])
        locks["t3_exclusive_lock_ms"] = distribution(locked)
        heartbeat.touch()
        _, profiled = trial(script, payload, env, options=(*warm, "-m", "cProfile", "-s", "cumulative"),
                            allow_stdout=True)
        locks["t3_exclusive_lock_cprofile"] = profiled.stdout.decode(errors="replace").splitlines()[:35]
    t3.unlink()
    inbox = hub_root / "tts-state/inbox-terminal.sqlite"
    with contextlib.closing(sqlite3.connect(inbox)) as db:
        db.execute("BEGIN IMMEDIATE")
        heartbeat.touch()
        locks["inbox_write_lock_ms"] = distribution([trial(script, payload, env, options=warm)[0] for _ in range(n)])
    collections["database"] = locks

    env = guarded_test_env(base)
    config = Path(env["HEARWIRE_CONFIG"])
    config.write_text('{"hub":"127.0.0.1","device":"bench","local_speaker":false}', encoding="utf8")
    network = {}
    log = base / "hearwire-hook.log"
    previous = log.read_text(encoding="utf8").count("synthetic unreachable hub") if log.exists() else 0
    marks = base / "transport.jsonl"
    for profile in ("slow", "unreachable"):
        for hook in ("speak.py", "codex.py"):
            samples = []
            for _ in range(n):
                samples.append(trial("hook/" + hook, payload, dict(env, PERF_TRANSPORT=profile), options=warm)[0])
                if profile == "slow":
                    wait_for(lambda: marks.exists() and len(marks.read_text().splitlines()) >= len(samples) +
                             (n if hook == "codex.py" else 0))
                else:
                    previous += 1
                    wait_for(lambda: log.read_text(encoding="utf8").count("synthetic unreachable hub") >= previous)
            network[f"{hook}/{profile}"] = distribution(samples)
    collections["deferred_hub"] = network

    # A synchronous worker invocation isolates body cost via cProfile from
    # process wall/import timings. The worker sees empty config and a fresh heartbeat.
    config.write_text('{"device":"bench"}', encoding="utf8")
    heartbeat.touch()
    _, profile = trial("hook/codex.py", payload, env, options=(*warm, "-m", "cProfile", "-s", "cumulative"),
                       allow_stdout=True)
    collections["codex_stop_cprofile"] = profile.stdout.decode(errors="replace").splitlines()[:45]
    collections["phone_approvals_opt_in"] = approval_latency(base, env, min(3, args.samples))
    return collections
