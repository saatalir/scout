"""Last check before sending input, separate from the decision to approve it.

The tool worker and its asyncio browser calls share a context. A delayed call
therefore checks its own tool deadline, even if a later tool is already running.
Standalone browser and desktop callers have no enclosing task budget.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Callable, Iterator

_check: ContextVar[Callable[[], str | None] | None] = ContextVar("input_check", default=None)


class Stopped(Exception):
    """The task or tool ended before input could be sent."""


@contextmanager
def watching(check: Callable[[], str | None]) -> Iterator[None]:
    token = _check.set(check)
    try:
        yield
    finally:
        _check.reset(token)


def problem() -> str | None:
    check = _check.get()
    return check() if check else None


def check() -> None:
    if why := problem():
        raise Stopped(why)
