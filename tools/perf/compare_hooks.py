"""Alternate before/after subprocesses with separate temp homes and bytecode caches."""
import argparse
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile

from hooks import event
from run import ROOT, distribution, environment, ms


def snapshot(base, ref):
    if base.exists():
        raise ValueError("expected an empty snapshot destination")
    archive = subprocess.check_output(["git", "archive", "--format=zip", ref], cwd=ROOT)
    with zipfile.ZipFile(io.BytesIO(archive)) as files:
        files.extractall(base)


def compare(base, args):
    prior, after = base / "prior", base / "after"
    snapshot(prior, args.before)
    shutil.copytree(prior, after)
    for path in args.files:
        if not (ROOT / path).resolve().is_relative_to(ROOT) or not (after / path).is_file():
            raise ValueError(f"expected a file in both checkout revisions: {path}")
        shutil.copyfile(ROOT / path, after / path)

    data = {}
    for hook in ("codex/Stop", "codex/PermissionRequest", "claude/UserPromptSubmit"):
        agent, name = hook.split("/")
        payload = json.dumps(event(name)).encode()
        script = "codex.py" if agent == "codex" else "speak.py"
        states = {}
        for label, checkout in (("prior", prior), ("after", after)):
            root = base / f"{agent}-{name}-{label}"
            root.mkdir()
            env = environment(root)
            (Path(env["HOME"]) / ".hearwire/.sessions-sweep").touch()
            states[label] = (root, checkout, env)

        def run(label, cold, prime=False, imports=False):
            root, checkout, env = states[label]
            env = dict(env)
            if prime:
                env.pop("PYTHONDONTWRITEBYTECODE")
            (root / "heartbeat").touch()
            command = [sys.executable, "-X", f"pycache_prefix={root / ('cold' if cold else 'warm')}"]
            if imports:
                command.extend(("-X", "importtime"))
            start = time.perf_counter()
            proc = subprocess.run([*command, str(checkout / "hook" / script)], cwd=checkout, env=env,
                                  input=payload, capture_output=True, check=True, timeout=10)
            if proc.stdout:
                raise AssertionError("unexpected hook stdout")
            if imports:
                return sum(int(line.partition(b"|")[0].split()[-1]) for line in proc.stderr.splitlines()
                           if line.startswith(b"import time:") and b"self" not in line) / 1000
            return ms(start)

        for label in states:
            run(label, False, prime=True)
        record = {}
        for metric in ("cold", "warm", "imports"):
            samples = {key: [] for key in states}
            for index in range(args.samples):
                order = list(states) if index % 2 == 0 else list(reversed(states))
                for label in order:
                    samples[label].append(run(label, metric == "cold", imports=metric == "imports"))
            record[metric] = {label: distribution(values) for label, values in samples.items()}
        data[hook] = record
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before", help="git ref to compare against current checkout")
    parser.add_argument("files", nargs="+", help="tracked candidate files to overlay")
    parser.add_argument("--samples", type=int, default=12)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("sample count must be positive")
    with tempfile.TemporaryDirectory(prefix="hearwire-perf-ab-") as temp:
        print(json.dumps(compare(Path(temp), args), indent=2))


if __name__ == "__main__":
    main()
