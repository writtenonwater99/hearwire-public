"""Reply-path latency bench: synthetic Stop events through the real hook, a stub engine and a null sink.

    python -B tools/perf/latency_bench.py --route local --count 200 --output base.json
    python -B tools/perf/latency_bench.py --route loopback-hub --count 200 --output cand.json
    python -B tools/perf/compare.py base.json cand.json

Each event belongs to one of five length classes (xs, s, m, l, xl) and runs the real
hook/speak.py in a fresh temporary home (no audio device, no SSH, no model). Stages:

    hook_started       the bench starts the hook process (TTFA clock starts)
    forwarded          the hook's job is published in the local spool
    hub_dispatched     loopback-hub only: the job, appended to a temporary hub's events.jsonl the
                       way a relay forward lands, is yielded by the hub's real follow() tail
    speaker_picked     the stub speaker takes the job
    first_synth_chunk  the stub engine yields its first chunk (fixed --synth-first-ms delay)
    first_task_write   the first non-silent sample reaches the null sink (TTFA ends)
    finished           the last sample reaches the null sink

Output JSON is text-free: stage names, length classes, millisecond numbers and counts only.
A line that never reaches the sink within --timeout is counted in "lost".

--shaper fixed|timeout|failure sets voice_shaper=adaptive and replaces the summarizer with a
stub (fixed delay, a timeout-length delay, or an immediate failure); the hook then falls back
to the reply as written, as it does when a real backend fails.
"""
import argparse
from contextlib import ExitStack, closing
import json
import math
import os
from pathlib import Path
import platform
import random
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "core"), str(ROOT / "hook")]

import numpy as np  # noqa: E402

from voice_timing import (STAGE_FIRST_SYNTH_CHUNK, STAGE_FIRST_WORD_WRITE, STAGE_FINISHED,  # noqa: E402
                          STAGE_FORWARDED, STAGE_HOOK_STARTED, STAGE_HUB_DISPATCHED, STAGE_PICKED)

SR = 24000
# Length classes: (name, target characters). Synthetic sentences; never a real reply.
CLASSES = (("xs", 40), ("s", 120), ("m", 400), ("l", 1200), ("xl", 3000))
WORDS = ("build", "check", "passed", "release", "package", "settings", "machine", "branch",
         "update", "review", "change", "result", "folder", "module", "report", "status")
QUANTILES = (50, 95, 99)

SHAPER_STUB = r"""
import os, sys, time
sys.path.insert(0, os.environ["BENCH_CORE"])
try:
    import summary_backend
except ImportError:
    summary_backend = None
if summary_backend is not None:
    def summarize(prompt, mode, settings, *, model, timeout, log, source=None):
        kind = os.environ.get("BENCH_SHAPER", "fixed")
        if kind == "fixed":
            time.sleep(float(os.environ.get("BENCH_SHAPER_MS", "300")) / 1000)
        elif kind == "timeout":
            time.sleep(min(float(timeout or 0), 30.0))
        log("summarizer: bench-stub " + kind)
        return ""
    summary_backend.summarize = summarize
"""


def text_for(chars, rng):
    sentences, total = [], 0
    while total < chars:
        words = [rng.choice(WORDS) for _ in range(rng.randint(5, 12))]
        sentence = " ".join(words).capitalize() + "."
        sentences.append(sentence)
        total += len(sentence) + 1
    return " ".join(sentences)


def percentile(values, q):
    values = sorted(values)
    if not values:
        return None
    rank = (len(values) - 1) * q / 100
    low, high = math.floor(rank), math.ceil(rank)
    return values[low] + (values[high] - values[low]) * (rank - low)


def summary(values):
    if not values:
        return dict(n=0)
    result = dict(n=len(values), mean=statistics.fmean(values), min=min(values), max=max(values))
    result.update({f"p{q}": percentile(values, q) for q in QUANTILES})
    return {key: round(value, 3) if isinstance(value, float) else value for key, value in result.items()}


class NullSink:
    """Records when the first non-silent and the last sample are handed over; plays nothing."""

    def __init__(self):
        self.first_voiced = self.last = None
        self.samples = 0

    def write(self, block):
        now = time.perf_counter()
        if self.first_voiced is None and np.any(np.abs(block) > 1e-3):
            self.first_voiced = now
        self.last = now
        self.samples += len(block)


def stub_synth(text, first_ms, chunk_chars=160, per_chunk_ms=2.0):
    """A deterministic engine: a fixed first-chunk delay, then cheap chunks; 60 ms of audio per 10 chars."""
    time.sleep(first_ms / 1000)
    pieces = [text[i:i + chunk_chars] for i in range(0, len(text), chunk_chars)] or [""]
    for index, piece in enumerate(pieces):
        if index:
            time.sleep(per_chunk_ms / 1000)
        seconds = max(0.06, len(piece) * 0.006)
        t = np.arange(int(SR * seconds), dtype=np.float32) / SR
        tone = 0.2 * np.sin(2 * np.pi * 220 * t).astype(np.float32)
        lead = np.zeros(int(SR * 0.01), dtype=np.float32) if index == 0 else np.zeros(0, dtype=np.float32)
        yield np.concatenate([lead, tone])


def environment(base, route, shaper, shaper_ms):
    home = base / "home"
    for folder in ("AppData/Roaming", "AppData/Local", ".cache", ".hearwire/tts-state", ".config", "run"):
        (home / folder).mkdir(parents=True, exist_ok=True)
    scratch = base / "tmp"
    scratch.mkdir(exist_ok=True)
    settings = dict(device="bench", local_speaker=True)
    if shaper != "none":
        settings.update(voice_shaper="adaptive", summary="local", summary_model="bench-stub")
    config = base / "settings.json"
    config.write_text(json.dumps(settings), encoding="utf8")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(
        ("HEARWIRE_", "T3CODE_", "CLAUDE_", "CODEX_", "OPENCODE_", "HF_", "HUGGINGFACE_", "PYTHON", "UV_"))
        and k.upper() not in {"BASH_ENV", "ENV", "SSH_AUTH_SOCK", "SSH_ORIGINAL_COMMAND"}}
    env.update(HOME=str(home), USERPROFILE=str(home), APPDATA=str(home / "AppData/Roaming"),
               LOCALAPPDATA=str(home / "AppData/Local"), XDG_CACHE_HOME=str(home / ".cache"),
               XDG_CONFIG_HOME=str(home / ".config"), XDG_RUNTIME_DIR=str(home / "run"),
               TMP=str(scratch), TEMP=str(scratch), TMPDIR=str(scratch),
               HEARWIRE_CONFIG=str(config), HEARWIRE_DIR=str(base), HEARWIRE_DISCOVERY_HOME=str(home),
               T3CODE_HOME=str(home / ".t3"), HTTP_PROXY="http://127.0.0.1:1",
               HTTPS_PROXY="http://127.0.0.1:1", NO_PROXY="localhost,127.0.0.1", PYTHONDONTWRITEBYTECODE="1")
    if shaper != "none":
        stub = base / "shaper-stub"
        stub.mkdir(exist_ok=True)
        (stub / "sitecustomize.py").write_text(SHAPER_STUB, encoding="utf8")
        env.update(PYTHONPATH=str(stub), BENCH_CORE=str(ROOT / "core"), BENCH_SHAPER=shaper,
                   BENCH_SHAPER_MS=str(shaper_ms))
    return env


def keep_speaker_alive(base, stop):
    # A fresh heartbeat stands for a running speaker, so the hook never launches a real one.
    beat = base / "heartbeat"
    while not stop.is_set():
        beat.touch()
        stop.wait(1.0)


class Spool:
    """New job files in the bench spool, woken by file events where the platform has them."""

    def __init__(self, folder, lifetime):
        from file_wake import open_watch

        self.folder = folder
        folder.mkdir(parents=True, exist_ok=True)
        self.seen = set(p.name for p in folder.glob("*.json"))
        self.wait = open_watch((folder,), lifetime)

    def next_job(self, deadline):
        while True:
            fresh = sorted(p for p in self.folder.glob("*.json") if p.name not in self.seen)
            if fresh:
                self.seen.add(fresh[0].name)
                return fresh[0], time.perf_counter()
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                return None, None
            if self.wait is None:
                time.sleep(min(0.005, remaining))
            else:
                self.wait(min(0.05, remaining))


class LoopbackHub:
    """A temporary hub root; jobs are appended to events.jsonl and read back through hub.follow()."""

    def __init__(self, base):
        import hub
        import hub_store

        self.root = base / "hub"
        self.root.mkdir()
        hub_store.initialize(self.root)
        self.store = hub_store
        self.stop = threading.Event()
        self.records = hub.follow(self.root / "events.jsonl", self.stop)
        next(self.records)
        self.arrivals = []
        self.ready = threading.Condition()
        self.thread = threading.Thread(target=self._tail, name="bench-hub-tail", daemon=True)
        self.thread.start()

    def _tail(self):
        for raw in self.records:
            if raw:
                stamp = time.perf_counter()
                with self.ready:
                    self.arrivals.append((raw, stamp))
                    self.ready.notify_all()
            if self.stop.is_set():
                return

    def forward(self, event, deadline):
        with self.ready:
            self.arrivals.clear()
        self.store.append_event(self.root, event)
        with self.ready:
            while not self.arrivals:
                remaining = deadline - time.perf_counter()
                if remaining <= 0:
                    return None
                self.ready.wait(remaining)
            return self.arrivals.pop(0)[1]

    def close(self):
        self.stop.set()                  # follow() checks stop after each bounded idle wait
        self.thread.join(5)
        if not self.thread.is_alive():
            self.records.close()


def run_one(index, cls, chars, rng, base, env, spool, hub, args):
    session = f"bench-{index:05d}"
    payload = dict(hook_event_name="Stop", session_id=session, last_assistant_message=text_for(chars, rng),
                   cwd=str(base), stop_hook_active=False)
    stages = {}
    start = time.perf_counter()
    stages[STAGE_HOOK_STARTED] = 0.0
    run = subprocess.run([sys.executable, "-B", str(ROOT / "hook/speak.py")], input=json.dumps(payload).encode(),
                         capture_output=True, env=env, cwd=str(base), timeout=args.timeout)
    hook_exit = time.perf_counter()
    deadline = hook_exit + args.timeout
    path, published = spool.next_job(deadline)
    if path is None:
        return dict(length=cls, lost=True, hook_rc=run.returncode)
    stages[STAGE_FORWARDED] = (published - start) * 1000
    try:
        job = json.loads(path.read_text(encoding="utf8"))
    except (OSError, ValueError):
        return dict(length=cls, lost=True, hook_rc=run.returncode)
    finally:
        path.unlink(missing_ok=True)
    if hub is not None:
        arrived = hub.forward(dict(hook_event_name="Stop", session_id=session, _bench=index), deadline)
        if arrived is None:
            return dict(length=cls, lost=True, hook_rc=run.returncode)
        stages[STAGE_HUB_DISPATCHED] = (arrived - start) * 1000
    stages[STAGE_PICKED] = (time.perf_counter() - start) * 1000
    sink = NullSink()
    with closing(stub_synth(str(job.get("text") or ""), args.synth_first_ms)) as chunks:
        for n, block in enumerate(chunks):
            if n == 0:
                stages[STAGE_FIRST_SYNTH_CHUNK] = (time.perf_counter() - start) * 1000
            sink.write(block)
    if sink.first_voiced is None:
        return dict(length=cls, lost=True, hook_rc=run.returncode)
    stages[STAGE_FIRST_WORD_WRITE] = (sink.first_voiced - start) * 1000
    stages[STAGE_FINISHED] = (sink.last - start) * 1000
    return dict(length=cls, lost=False, hook_rc=run.returncode, hook_exit_ms=(hook_exit - start) * 1000,
                stages={k: round(v, 3) for k, v in stages.items()})


def bench(args):
    rng = random.Random(args.seed)
    plan = [CLASSES[i % len(CLASSES)] for i in range(args.count)]
    rng.shuffle(plan)
    base = Path(tempfile.mkdtemp(prefix="hearwire-latency-"))
    stop = threading.Event()
    results = []
    try:
        env = environment(base, args.route, args.shaper, args.shaper_ms)
        beat = threading.Thread(target=keep_speaker_alive, args=(base, stop), daemon=True)
        (base / "heartbeat").touch()
        beat.start()
        with ExitStack() as lifetime:
            spool = Spool(base / "spool", lifetime)
            hub = LoopbackHub(base) if args.route == "loopback-hub" else None
            if hub is not None:
                lifetime.callback(hub.close)
            for index, (cls, chars) in enumerate(plan):
                results.append(run_one(index, cls, chars, rng, base, env, spool, hub, args))
    finally:
        stop.set()
        if not args.keep:
            shutil.rmtree(base, ignore_errors=True)
    return results


def report(results, args):
    done = [r for r in results if not r["lost"]]
    stages = sorted({stage for r in done for stage in r["stages"]},
                    key=lambda s: statistics.fmean(r["stages"][s] for r in done if s in r["stages"]))
    by_class = {}
    for cls, _ in CLASSES:
        rows = [r for r in done if r["length"] == cls]
        by_class[cls] = dict(ttfa_ms=summary([r["stages"][STAGE_FIRST_WORD_WRITE] for r in rows]),
                             lost=sum(1 for r in results if r["length"] == cls and r["lost"]))
    return dict(
        v=1, tool="latency_bench", route=args.route, shaper=args.shaper, count=len(results),
        lost=sum(1 for r in results if r["lost"]), hook_failures=sum(1 for r in results if r.get("hook_rc")),
        synth_first_ms=args.synth_first_ms, seed=args.seed,
        machine=dict(os=platform.platform(), python=platform.python_version()),
        ttfa_ms=summary([r["stages"][STAGE_FIRST_WORD_WRITE] for r in done]),
        stages_ms={stage: summary([r["stages"][stage] for r in done if stage in r["stages"]]) for stage in stages},
        hook_exit_ms=summary([r["hook_exit_ms"] for r in done]),
        by_length=by_class,
        samples=dict(ttfa_ms=[r["stages"][STAGE_FIRST_WORD_WRITE] for r in done]),
    )


def parse(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--route", choices=("local", "loopback-hub"), default="local")
    parser.add_argument("--count", type=int, default=200)
    parser.add_argument("--shaper", choices=("none", "fixed", "timeout", "failure"), default="none")
    parser.add_argument("--shaper-ms", type=float, default=300.0, help="stub shaper delay for --shaper fixed")
    parser.add_argument("--synth-first-ms", type=float, default=40.0, help="stub engine first-chunk delay")
    parser.add_argument("--timeout", type=float, default=15.0, help="seconds before a line counts as lost")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--keep", action="store_true", help="keep the temporary home for inspection")
    args = parser.parse_args(argv)
    if args.count < 1:
        parser.error("--count must be at least 1")
    return args


def main(argv=None):
    args = parse(argv)
    result = report(bench(args), args)
    text = json.dumps(result, indent=2)
    if args.output:
        args.output.write_text(text + "\n", encoding="utf8")
    print(text if not args.output else json.dumps({k: result[k] for k in ("route", "count", "lost", "ttfa_ms")}))
    return 1 if result["lost"] else 0


if __name__ == "__main__":
    sys.exit(main())
