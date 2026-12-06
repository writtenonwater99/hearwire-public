"""Repeat the default suite while one background CPU worker runs per logical core."""
import argparse
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import threading
import time

import psutil

from hooks import guarded_test_env
from run import ROOT, environment


LOAD = """
import hashlib, os, sys
import psutil
proc = psutil.Process()
if hasattr(proc, 'cpu_affinity'):
    proc.cpu_affinity([int(sys.argv[2])])
if sys.argv[3] == 'background':
    if os.name == 'nt':
        proc.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
    else:
        proc.nice(5)
while not os.path.exists(sys.argv[1]):
    hashlib.pbkdf2_hmac('sha256', b'test load', b'hearwire', 150000)
"""


def measure_load(stop, samples):
    psutil.cpu_percent(percpu=True)
    while not stop.wait(1):
        samples.append(psutil.cpu_percent(percpu=True))


def stress(base, runs, priority):
    stop = base / "stop-load"
    cpus = psutil.cpu_count() or 1
    self_process = psutil.Process()
    cores = self_process.cpu_affinity() if hasattr(self_process, "cpu_affinity") else list(range(cpus))
    processes = []
    monitor = None
    done = threading.Event()
    try:
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        for core in cores:
            processes.append(subprocess.Popen([sys.executable, "-B", "-c", LOAD, str(stop), str(core), priority],
                                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                               creationflags=flags))
        for index in range(1, runs + 1):
            print(f"Loaded suite {index}/{runs} with {len(cores)} CPU workers at {priority} priority", flush=True)
            run_dir = base / f"suite-{index}"
            run_dir.mkdir()
            env = environment(run_dir)
            env.update(PYTHONPATH=guarded_test_env(run_dir)["PYTHONPATH"])
            samples = []
            done.clear()
            monitor = threading.Thread(target=measure_load, args=(done, samples))
            monitor.start()
            start = time.perf_counter()
            proc = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
                                  cwd=ROOT, env=env, capture_output=True, text=True,
                                  errors="replace", timeout=1200)
            done.set()
            monitor.join()
            elapsed = time.perf_counter() - start
            if any(child.poll() is not None for child in processes):
                raise RuntimeError("a CPU load worker exited before the suite finished")
            summary = proc.stdout.rstrip().splitlines()[-1] if proc.stdout.strip() else ""
            medians = [statistics.median(samples[i][core] for i in range(len(samples))) for core in range(cpus)]
            print(summary, flush=True)
            print(f"CPU median {statistics.median(map(statistics.mean, samples)):.1f}%, "
                  f"per-core medians {min(medians):.1f}–{max(medians):.1f}%", flush=True)
            yield dict(run=index, returncode=proc.returncode, wall_seconds=elapsed, summary=summary,
                       cpu_median=statistics.median(map(statistics.mean, samples)),
                       cpu_per_core_medians=medians, cpu_samples=len(samples),
                       output=proc.stdout, errors=proc.stderr)
    finally:
        done.set()
        if monitor is not None:
            monitor.join()
        stop.touch()
        for child in processes:
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                for descendant in psutil.Process(child.pid).children(recursive=True):
                    descendant.kill()
                child.kill()
                child.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--normal-priority", action="store_true", help="run load at the same priority as the suite")
    parser.add_argument("--output", type=Path, default=ROOT / "tools/perf/stress-results.json")
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be positive")
    priority = "normal" if args.normal_priority else "background"
    results = dict(head=subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
                   logical_cpus=psutil.cpu_count(), load_priority=priority, runs=[])
    with tempfile.TemporaryDirectory(prefix="hearwire-stress-") as directory:
        for result in stress(Path(directory), args.runs, priority):
            results["runs"].append(result)
            args.output.write_text(json.dumps(results, indent=2) + "\n", encoding="utf8")
    return int(any(run["returncode"] for run in results["runs"]))


if __name__ == "__main__":
    sys.exit(main())
