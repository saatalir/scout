"""Last check before sending input, separate from the decision to approve it.

The tool worker and its asyncio browser calls share a context. A delayed call
therefore checks its own tool deadline, even if a later tool is already running.
Standalone browser and desktop callers have no enclosing task budget.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Iterator

from . import resilience

_remaining: ContextVar[Callable[[], float] | None] = ContextVar("input_remaining", default=None)
_check: ContextVar[Callable[[], str | None] | None] = ContextVar("input_check", default=None)


class Stopped(Exception):
    """The task or tool ended before input could be sent."""


@contextmanager
def watching(check: Callable[[], str | None], remaining: Callable[[], float] | None = None) -> Iterator[None]:
    token = _check.set(check)
    budget = _remaining.set(remaining)
    try:
        yield
    finally:
        _remaining.reset(budget)
        _check.reset(token)


def problem() -> str | None:
    check = _check.get()
    return check() if check else None


def check() -> None:
    if why := problem():
        raise Stopped(why)


def timeout_ms(maximum: int) -> int:
    """Bound Playwright's own readiness wait. A timeout of zero would disable its limit."""
    check()
    remaining = _remaining.get()
    if remaining is None:
        return maximum
    ms = int(min(maximum, 1000 * min(remaining(), resilience.tool_remaining())))
    if ms < 1:
        raise Stopped("Input cancelled because the remaining budget is under one millisecond.")
    return ms


async def click(locator: Any, maximum: int = 15000) -> None:
    """Wait for actionability without clicking, recheck, then bound any further wait."""
    if _remaining.get() is not None:
        await locator.click(trial=True, timeout=timeout_ms(maximum))
    await locator.click(timeout=timeout_ms(maximum))
