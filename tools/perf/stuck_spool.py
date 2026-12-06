"""Measure Windows speaker queue idle CPU with a real exclusive spool handle."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

import psutil

from audio import configure
from hooks import wait_for
from idle_case import counters
from run import ROOT, distribution, environment, machine


STATES = ("on", "off", "muted")
JOB = "1-0-held.json"


def worker(base, state):
    import speaker

    configure(speaker, base)
    if state == "off":
        Path(speaker.OFF).touch()
    if state == "muted":
        import hearwire
        import hub_store

        root = Path.home() / hearwire.routing.directory
        hub_store.initialize(root)
        hub_store.change(root, "mute")
        if hearwire.speak.enqueue("Synthetic muted probe", start_speaker=False) is not None:
            raise AssertionError("mute did not suppress enqueue")

    attempts = 0
    remove, terminate = os.remove, os._exit

    def counted_remove(path, *args, **kwargs):
        nonlocal attempts
        if os.fsdecode(path) == str(base / "spool" / JOB):
            attempts += 1
        return remove(path, *args, **kwargs)

    def record_and_exit(code):
        (base / "attempts").write_text(str(attempts), encoding="ascii")
        terminate(code)

    def unexpected_job(*_):
        raise AssertionError("the locked job reached playback")

    os.remove, os._exit = counted_remove, record_and_exit
    voice = object.__new__(speaker.Speaker)
    voice.c = speaker.cfg()
    voice.spool_reader = speaker.SpoolReader()
    voice.duck = SimpleNamespace(release=lambda **options: None, retry_repair=lambda: None)
    voice._close = lambda: None
    voice.speak = unexpected_job
    speaker.start_heartbeat()
    voice.run()


def measure(base, seconds, repeats):
    from windows_acl import create_private_file

    with ExitStack() as stack:
        cases = {}
        for state in STATES:
            local = base / state
            local.mkdir()
            env = environment(local)
            spool = local / "spool"
            spool.mkdir()
            held = stack.enter_context(create_private_file(spool / JOB, owner_only=True))
            held.write(b'{"text":"blocked spool benchmark"}')
            held.flush()
            child = subprocess.Popen([sys.executable, "-B", __file__, "--worker", str(local), state],
                                     cwd=ROOT, env=env)
            stack.callback(stop_worker, local, child)
            cases[state] = (local, child)

        processes = {}
        for state, (local, child) in cases.items():
            pidfile = local / "speaker.pid"
            wait_for(lambda: (pidfile.exists() and pidfile.stat().st_size) or child.poll() is not None,
                     seconds=90)
            if child.poll() is not None:
                raise RuntimeError(f"{state} speaker exited during startup")
            processes[state] = psutil.Process(int(pidfile.read_text(encoding="ascii")))
        time.sleep(4)  # Let the bounded retry sequence finish before sampling idle.
        samples = {state: [] for state in cases}
        for _ in range(repeats):
            before = {state: counters(proc) for state, proc in processes.items()}
            start = time.perf_counter()
            time.sleep(seconds)
            elapsed = time.perf_counter() - start
            for state, proc in processes.items():
                new = counters(proc)
                old = before[state]
                samples[state].append(dict(seconds=elapsed, cpu_percent=(
                    sum(new["cpu_times"][:2]) - sum(old["cpu_times"][:2])) * 100 / elapsed,
                    context_switches_per_second=(sum(new["num_ctx_switches"]) -
                                                 sum(old["num_ctx_switches"])) / elapsed))
        result = {}
        for state, (local, child) in cases.items():
            stop_worker(local, child)
            log = (local / "hearwire-speaker.log").read_text(encoding="utf8")
            if "speak: ERROR" in log or not (local / "spool" / JOB).is_file():
                raise AssertionError(f"{state} did not retain the exclusive spool entry")
            result[state] = dict(samples=samples[state],
                                 cpu_percent=distribution([s["cpu_percent"] for s in samples[state]]),
                                 median_switches_per_second=statistics.median(
                                     s["context_switches_per_second"] for s in samples[state]),
                                 removal_attempts=int((local / "attempts").read_text(encoding="ascii")))
        return result


def stop_worker(base, child):
    if child.poll() is None:
        (base / "stop").touch()
        try:
            child.wait(timeout=30)
        except subprocess.TimeoutExpired:
            for process in psutil.Process(child.pid).children(recursive=True):
                try:
                    process.kill()
                except psutil.NoSuchProcess:
                    pass
            child.kill()
            child.wait()
            raise
    if child.returncode:
        raise RuntimeError(f"speaker exited with {child.returncode}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=float, default=10)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--output", type=Path, default=ROOT / "tools/perf/stuck-spool-results.json")
    args = parser.parse_args()
    if os.name != "nt" or min(args.seconds, args.repeats) <= 0:
        parser.error("requires Windows and positive sample duration and count")
    with tempfile.TemporaryDirectory(prefix="hearwire-stuck-spool-") as directory:
        results = dict(machine=machine(), states=measure(Path(directory), args.seconds, args.repeats))
    args.output.write_text(json.dumps(results, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        worker(Path(sys.argv[2]), sys.argv[3])
    else:
        main()
