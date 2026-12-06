"""Audit real adapter subprocesses through atomic publication and speaker pickup."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time

import psutil

from run import ROOT, environment, machine
from stress_suite import LOAD, measure_load


ADAPTERS = ("opencode", "claude", "codex", "gemini", "aider", "event", "say")
TAG = re.compile(r"delivery-(\d{5})")
AUDIT = """
import json, os
from pathlib import Path
import sys

_replace = os.replace
base = Path(os.environ["HEARWIRE_DIR"])

def log(event, name, detail=None):
    with (base / "audit" / str(os.getpid())).open("a", encoding="utf8") as stream:
        stream.write(json.dumps([event, name, detail]) + "\\n")

def replace(source, destination, *args, **kwargs):
    path = Path(destination)
    if path.parent != base / "spool":
        return _replace(source, destination, *args, **kwargs)
    try:
        result = _replace(source, destination, *args, **kwargs)
    except OSError as exc:
        log("publish_error", path.name, repr(exc))
        raise
    log("published", path.name)
    return result

os.replace = replace
if not os.environ.get("HEARWIRE_FROM_RELAY"):
    log("started", str(sys.argv[0]))
"""

DRIVER = """
import { setTimeout as wait } from 'node:timers/promises';
import plugin from './plugin.mjs';
const [count, interval] = process.argv.slice(2).map(Number);
const location = { directory: process.cwd() };
await new Promise(resolve => plugin.setup({ location, event: { async *subscribe() {
  for (let i = 0; i < count; i++) {
    const tag = 'delivery-' + String(i).padStart(5, '0');
    yield {type: 'session.text.ended', location, data: {text: 'Reply ' + tag, sessionID: tag}};
    await wait(interval);
  }
  resolve();
} } }));
"""


def command(root, adapter, index):
    tag = f"delivery-{index:05d}"
    text = "Reply " + tag
    if adapter in ("claude", "codex"):
        script = "speak.py" if adapter == "claude" else "codex.py"
        return [root / "hook" / script], dict(hook_event_name="Stop", session_id=tag,
                                               last_assistant_message=text, cwd=str(root))
    if adapter in ("gemini", "aider"):
        return [root / "hook/agent_voice.py", adapter], dict(hook_event_name="AfterAgent",
                                                           prompt_response=text, cwd=str(root))
    if adapter == "event":
        return [root / "hearwire.py", "event"], dict(version=1, text=text, project="perf")
    return [root / "hearwire.py", "say", text], None


def produce(base, env, adapter, count, concurrency, interval):
    if adapter == "opencode":
        from agent_adapters.opencode import contents

        node = shutil.which("node")
        if not node:
            raise RuntimeError("Node.js is required for OpenCode")
        (base / "plugin.mjs").write_bytes(contents(ROOT, None))
        (base / "driver.mjs").write_text(DRIVER, encoding="utf8")
        subprocess.run([node, str(base / "driver.mjs"), str(count), str(interval)],
                       cwd=ROOT, env=env, check=True, timeout=600)
        return []

    def one(index):
        argv, data = command(ROOT, adapter, index)
        result = subprocess.run([sys.executable, "-B", *map(str, argv)], cwd=ROOT, env=env,
                                input=json.dumps(data).encode() if data is not None else b"",
                                capture_output=True, timeout=90)
        if result.returncode:
            return (index, result.returncode, result.stderr.decode(errors="replace"))
        return None

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        return [failure for failure in pool.map(one, range(count)) if failure]


def sample(base, adapter, count, concurrency, interval):
    import speaker
    from hook.file_wake import open_watch

    env = environment(base)
    (base / "audit").mkdir()
    probe = base / "sitecustomize.py"
    probe.write_text(AUDIT, encoding="utf8")
    env["PYTHONPATH"] = str(base)
    (Path(env["HOME"]) / ".hearwire/.sessions-sweep").touch()
    heartbeat = base / "heartbeat"
    heartbeat.touch()
    future = time.time() + 1800
    os.utime(heartbeat, (future, future))
    spool = base / "spool"
    spool.mkdir()
    speaker.SPOOL = str(spool)
    speaker.LOG = str(base / "speaker.log")
    received = []
    reader = speaker.SpoolReader()
    producers_done = threading.Event()
    stop = threading.Event()

    def drain(wait):
        while not stop.is_set():
            names = speaker._pending()
            reader.refresh(names)
            name, job = reader.take_next(names)
            if job:
                received.append((name, job["text"]))
            elif producers_done.is_set() and not names:
                return
            else:
                wait(min(.75, reader.retry_delay(names)))

    start = time.perf_counter()
    with ExitStack() as lifetime:
        wait = open_watch((spool,), lifetime)
        worker = threading.Thread(target=drain, args=(wait or stop.wait,))
        worker.start()
        try:
            failures = produce(base, env, adapter, count, concurrency, interval)
        finally:
            live_picked = len(received)
            producers_done.set()
            worker.join(timeout=30)
            if worker.is_alive():
                stop.set()
                worker.join()
    audit = [json.loads(line) for item in (base / "audit").iterdir()
             for line in item.read_text(encoding="utf8").splitlines()]
    published = [name for kind, name, _ in audit if kind == "published"]
    log = Path(speaker.LOG)
    identities = Counter(name if adapter == "aider" and text == "Aider is ready." else
                         (match.group(1) if (match := TAG.search(text)) else text)
                         for name, text in received)
    names = {name for name, _ in received}
    expected = {f"{i:05d}" for i in range(count)} if adapter != "aider" else names
    return dict(sent=count, started=sum(kind == "started" for kind, _, _ in audit),
                published=len(published), unique_published=len(set(published)), picked=len(received),
                unique_picked=len(identities), picked_while_producing=live_picked,
                filesystem_notifications=wait is not None, failures=failures,
                publish_errors=[(name, detail) for kind, name, detail in audit if kind == "publish_error"],
                speaker_log=log.read_text(encoding="utf8", errors="replace").splitlines() if log.exists() else [],
                published_but_not_picked=sorted(set(published) - names),
                picked_without_publication=sorted(names - set(published)),
                missing=sorted(expected - identities.keys()), unexpected=sorted(identities.keys() - expected),
                duplicate=sorted(item for item, n in identities.items() if n > 1), remaining=speaker._pending(),
                seconds=time.perf_counter() - start)


@contextmanager
def cpu_load(base, enabled):
    process = psutil.Process()
    cores = process.cpu_affinity() if hasattr(process, "cpu_affinity") else range(psutil.cpu_count())
    stop = base / "stop-load"
    workers = []
    try:
        if enabled:
            for core in cores:
                command = [sys.executable, "-B", "-c", LOAD, str(stop), str(core), "background"]
                workers.append(subprocess.Popen(command))
        yield len(workers)
        if any(worker.poll() is not None for worker in workers):
            raise RuntimeError("A CPU load worker exited early")
    finally:
        stop.touch()
        for worker in workers:
            try:
                worker.wait(timeout=10)
            except subprocess.TimeoutExpired:
                worker.kill()
                worker.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--adapter", choices=ADAPTERS, nargs="+", default=ADAPTERS)
    parser.add_argument("--count", type=int, default=500)
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--interval-ms", type=int, default=25)
    parser.add_argument("--load", action="store_true", help="run one background CPU worker per logical core")
    parser.add_argument("--output", type=Path, default=ROOT / "tools/perf/spool-results.json")
    args = parser.parse_args()
    if min(args.count, args.concurrency) < 1 or args.interval_ms < 0 or args.count > 100000:
        parser.error("use 1–100000 jobs, positive concurrency, and a nonnegative interval")
    measured = {}
    results = dict(machine=machine(), count=args.count, concurrency=args.concurrency,
                   opencode_interval_ms=args.interval_ms, adapters=measured)
    sys.dont_write_bytecode = True
    with tempfile.TemporaryDirectory(prefix="hearwire-spool-load-") as load_dir:
        with cpu_load(Path(load_dir), args.load) as workers:
            results["load_workers"] = workers
            for adapter in args.adapter:
                readings = []
                done = threading.Event()
                monitor = threading.Thread(target=measure_load, args=(done, readings))
                monitor.start()
                try:
                    with tempfile.TemporaryDirectory(prefix="hearwire-spool-check-") as directory:
                        row = sample(Path(directory), adapter, args.count, args.concurrency, args.interval_ms)
                finally:
                    done.set()
                    monitor.join()
                row["cpu_samples"] = len(readings)
                if readings:
                    row["cpu_median"] = statistics.median(map(statistics.mean, readings))
                    row["cpu_per_core_medians"] = [statistics.median(core) for core in zip(*readings)]
                measured[adapter] = row
                print(adapter, row, flush=True)
                args.output.write_text(json.dumps(results, indent=2) + "\n", encoding="utf8")
    count_fields = ("started", "published", "unique_published", "picked", "unique_picked")
    error_fields = ("failures", "publish_errors", "missing", "unexpected", "duplicate",
                    "published_but_not_picked", "picked_without_publication", "remaining")
    return int(any(any(row[field] != args.count for field in count_fields)
                   or any(row[field] for field in error_fields) for row in measured.values()))


if __name__ == "__main__":
    sys.exit(main())
