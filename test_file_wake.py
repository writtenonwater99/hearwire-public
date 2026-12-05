from contextlib import ExitStack
import threading

import pytest

from hook.file_wake import open_watch

from suite_support import WAIT_TIMEOUT


def test_atomic_spool_publication_wakes_a_native_wait(tmp_path):
    with ExitStack() as lifetime:
        source = tmp_path / "input.tmp"
        source.write_text("queued", encoding="utf8")
        wait = open_watch((tmp_path,), lifetime)
        if wait is None:
            pytest.skip("native directory notifications unavailable")
        started = threading.Event()
        notified = threading.Event()

        def listen():
            started.set()
            wait(2 * WAIT_TIMEOUT)
            notified.set()

        # Monitor the final rename, with the fully written temp file already in place.
        thread = threading.Thread(target=listen)
        thread.start()
        assert started.wait(WAIT_TIMEOUT)
        source.replace(tmp_path / "0-1-test.json")
        thread.join(WAIT_TIMEOUT)
        assert notified.is_set()
