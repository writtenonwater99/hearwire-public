"""Spool publication remains atomic and ordered when the wall clock repeats."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from suite_support import WAIT_TIMEOUT


@pytest.mark.parametrize("producers", [1, 4])
def test_rapid_enqueues_keep_all_jobs_in_order(tmp_path, producers):
    program = """
import sys
import speaker
speaker.SPOOL = sys.argv[1]
speaker.time.time_ns = lambda: 1800000000000000000
for sequence in range(int(sys.argv[3])):
    speaker.enqueue(f"{sys.argv[2]}:{sequence}")
"""
    root = Path(__file__).resolve().parents[1]
    count = 200 // producers
    with ExitStack() as stack:
        children = [
            stack.enter_context(subprocess.Popen(
                [sys.executable, "-B", "-c", program, str(tmp_path), str(producer), str(count)],
                cwd=root, env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1")))
            for producer in range(producers)
        ]
        for child in children:
            assert child.wait(timeout=WAIT_TIMEOUT) == 0
    jobs = [json.loads(path.read_text(encoding="utf8"))["text"] for path in sorted(tmp_path.iterdir())]
    assert len(jobs) == 200
    for producer in range(producers):
        assert [job for job in jobs if job.startswith(f"{producer}:")] == [
            f"{producer}:{index}" for index in range(count)]
