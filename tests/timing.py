"""How long tests wait: one place, scaled for a loaded machine.

Tests share this machine with other test runs, evals and browsers. A test that waits for something (a local
browser's request, a page's script, a server's first answer) waits for the condition, with a generous deadline,
never a fixed sleep that happens to be long enough on an idle machine. `TEST_BROWSER_TIMEOUT` is the one named
limit; `SCOUT_TEST_SLOW` (a factor, default 1; e.g. 2 on a heavily loaded machine) scales it and every deadline
here. Through tests/conftest.py it also sets the floor of the time limits Scout's own code gives the local browser
(a browser's start, signin's fill and load) and scales the others (signin's settle time, the browser tools'
navigation). Nothing a test checks changes: only how long it is willing to wait for it.
"""

from __future__ import annotations

import os
import time
from typing import Callable, TypeVar

T = TypeVar("T")


def _slow() -> float:
    raw = os.environ.get("SCOUT_TEST_SLOW", "").strip()
    try:
        return max(1.0, float(raw)) if raw else 1.0
    except ValueError:
        raise RuntimeError(f"SCOUT_TEST_SLOW={raw!r} is not a number: set a factor such as 2, or unset it") from None


SLOW = _slow()
TEST_BROWSER_TIMEOUT = 30.0 * SLOW      # seconds: the most a test waits for something the local browser does
QUIET_FACTOR = SLOW                     # a "nothing more happens" wait is scaled the same way


def wait_for(cond: Callable[[], T], timeout: float = TEST_BROWSER_TIMEOUT, interval: float = 0.05,
             what: str = "the condition") -> T:
    """Poll `cond` until it returns something truthy (returned), or fail the test after `timeout` seconds."""
    deadline = time.monotonic() + timeout
    while True:
        value = cond()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"{what} did not hold within {timeout:.0f} s (SCOUT_TEST_SLOW scales this)")
        time.sleep(interval)


def quiet(seconds: float) -> None:
    """Wait for something NOT to happen (a request that must never arrive): there is no condition to wait for,
    so the wait is a fixed time, scaled by SCOUT_TEST_SLOW. Wait for every positive condition first (wait_for)."""
    time.sleep(seconds * QUIET_FACTOR)
