"""Fail-safe ceilings for test coordination, independent of product timeouts."""
import time

WAIT_TIMEOUT = 60


def wait_until(condition, *, timeout=WAIT_TIMEOUT, interval=.01):
    deadline = time.monotonic() + timeout
    while True:
        if result := condition():
            return result
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError(f"condition was not met within {timeout} seconds")
        time.sleep(min(interval, remaining))
