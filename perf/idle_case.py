"""OS process accounting for a temporary, unattended loopback deployment."""
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

from audio import configure, stage_assets, write_config
from hooks import wait_for
from run import ROOT


def worker(role, base, marker):
    def ready():
        scratch = marker.with_suffix(".tmp")
        scratch.write_text(str(os.getpid()), encoding="ascii")
        scratch.replace(marker)

    if role == "hub":
        import hub
        from hub_case import start_server

        instance = hub.Hub(base / "hub", render_phone=False)
        with start_server(instance, hub.HubServer):
            ready()
            instance.run()
    elif role == "renderer":
        import phone
        import speaker

        configure(speaker, base)
        original = speaker.Speaker

        def engine(**kwargs):
            instance = original(**kwargs)
            ready()
            return instance

        speaker.Speaker = engine
        phone.main()
    elif role.startswith("broker-"):
        import hub_store
        import relay_broker

        root = Path.home() / ".hearwire"
        hub_store.initialize(root)
        ready()
        relay_broker.tail(root, "bench", "tail-" + role.partition("-")[2])
    elif role == "listener":
        import numpy as np
        import listener

        configure(listener, base)

        class SilentInput:
            def __init__(self, callback, blocksize, samplerate, **_):
                self.callback = callback
                self.frame = np.zeros((blocksize, 1), dtype=np.float32)
                self.interval = blocksize / samplerate
                self.stop = threading.Event()

            def __enter__(self):
                def capture():
                    while not self.stop.wait(self.interval):
                        self.callback(self.frame, len(self.frame), None, None)
                self.thread = threading.Thread(target=capture)
                self.thread.start()
                ready()
                return self

            def __exit__(self, *_):
                self.stop.set()
                self.thread.join()

        sys.modules["sounddevice"] = SimpleNamespace(InputStream=SilentInput)
        listener.start_heartbeat()
        listener.Listener().run()


def counters(process):
    values = process.as_dict(attrs=["memory_info", "cpu_times", "num_ctx_switches", "num_threads"])
    if hasattr(process, "io_counters"):
        values["io"] = process.io_counters()
    return values


def measure(base, args):
    import psutil

    staged = stage_assets(base, args.assets)
    write_config(base, "kokoro")
    roles = ["hub", "broker-events", "broker-inbox"]
    unavailable = {}
    if {"kokoro-v1.0.onnx", "voices-v1.0.bin"} <= staged.keys():
        roles.append("renderer")
    else:
        unavailable["renderer"] = "stage pinned Kokoro assets"
    if (Path.home() / ".hearwire/packs/small.en/tokenizer.json").is_file():
        roles.append("listener")
    else:
        unavailable["listener"] = "stage pinned small.en model"
    children = {}
    result = {}
    try:
        for role in roles:
            marker = base / (role + ".pid")
            with (base / (role + ".err")).open("wb") as stderr:
                children[role] = subprocess.Popen(
                    [sys.executable, "-B", __file__, role, str(base), str(marker)], cwd=ROOT,
                    stdout=subprocess.DEVNULL, stderr=stderr, stdin=subprocess.PIPE,
                    env=dict(os.environ, PYTHONPATH=str(ROOT)))
        processes = {}
        for role, child in children.items():
            marker = base / (role + ".pid")
            wait_for(lambda: marker.exists() or child.poll() is not None, seconds=90)
            if child.poll() is not None:
                unavailable[role] = (base / (role + ".err")).read_text(encoding="utf8", errors="replace")[-1400:]
            else:
                processes[role] = psutil.Process(int(marker.read_text(encoding="ascii")))
        time.sleep(2)  # let warmed backend threads settle before the idle window
        before = {role: counters(proc) for role, proc in processes.items()}
        start = time.perf_counter()
        time.sleep(args.idle_seconds)
        seconds = time.perf_counter() - start
        for role, proc in processes.items():
            current, old = counters(proc), before[role]
            result[role] = dict(seconds=seconds, rss_bytes=current["memory_info"].rss,
                                threads=current["num_threads"],
                                one_core_cpu_percent=(sum(current["cpu_times"][:2]) -
                                                      sum(old["cpu_times"][:2])) * 100 / seconds,
                                context_switches_per_minute=(sum(current["num_ctx_switches"]) -
                                                             sum(old["num_ctx_switches"])) * 60 / seconds)
            if "io" in current:
                result[role].update(io_write_calls_per_minute=(current["io"].write_count - old["io"].write_count) *
                                    60 / seconds, io_write_bytes_per_minute=(current["io"].write_bytes -
                                                                            old["io"].write_bytes) * 60 / seconds)
    finally:
        for role, child in children.items():
            marker = base / (role + ".pid")
            if marker.exists() and marker.stat().st_size:
                try:
                    psutil.Process(int(marker.read_text(encoding="ascii"))).terminate()
                except psutil.NoSuchProcess:
                    pass
            try:
                for descendant in psutil.Process(child.pid).children(recursive=True):
                    descendant.terminate()
            except psutil.NoSuchProcess:
                pass
            child.terminate()
            child.wait(timeout=5)
            child.stdin.close()
    result["unavailable"] = unavailable
    return result


if __name__ == "__main__":
    role, base, marker = sys.argv[1:]
    worker(role, Path(base), Path(marker))
