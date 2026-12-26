"""Resilience primitives (docs/ROADMAP.md §1): retry policy, error classification,
circuit breakers, deadlines.

R1  No failure on the first error: transient errors (timeouts, connection
    failures, 408/425/429/5xx) are retried with exponential backoff and jitter,
    honouring Retry-After; permanent ones (other 4xx, bad input) fail at once.
R3  Bounded effort: every retry loop has a cap on attempts *and* on elapsed
    time; Deadline carries a wall-clock budget through a task.

RetryTransport puts R1 under every HTTP request made through scout.net, so no
tool can forget it. A per-host CircuitBreaker stops hammering a host that keeps
failing: after `threshold` consecutive transient failures it opens for
`cooldown` seconds (calls fail fast with CircuitOpen), then lets one trial
through (half-open) and closes again on success.
"""

from __future__ import annotations

import contextvars
import email.utils
import os
import random
import threading
import time
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from typing import Any, Callable, TypeVar

import httpx

T = TypeVar("T")

TRANSIENT_STATUS = {408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524}


class PermanentError(Exception):
    """Do not retry: the request itself is wrong (or forbidden)."""


class CircuitOpen(Exception):
    """A host failed too often recently; calls fail fast until its cooldown ends."""


class DeadlineExceeded(Exception):
    """The time budget for this work ran out."""


# -- classification -----------------------------------------------------------------

def is_transient(exc: BaseException) -> bool:
    """True when retrying the same call later can succeed."""
    if isinstance(exc, (PermanentError, CircuitOpen, DeadlineExceeded)):
        return False
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in TRANSIENT_STATUS
    if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)):
        return True
    try:                                    # the OpenAI client (model calls)
        import openai
        if isinstance(exc, (openai.APITimeoutError, openai.APIConnectionError, openai.RateLimitError,
                            openai.InternalServerError)):
            return True
        if isinstance(exc, openai.APIStatusError):
            return exc.status_code in TRANSIENT_STATUS
    except ImportError:  # pragma: no cover
        pass
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return True
    return False


def retry_after_seconds(headers: Any, now: float | None = None) -> float | None:
    """Seconds from a Retry-After header (delta-seconds or HTTP date); None if absent or unreadable."""
    value = headers.get("retry-after") if headers is not None else None
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value).timestamp()
    except (TypeError, ValueError):
        return None
    return max(0.0, when - (now if now is not None else time.time()))


def _retry_after_of(exc: BaseException) -> float | None:
    resp = getattr(exc, "response", None)
    return retry_after_seconds(getattr(resp, "headers", None)) if resp is not None else None


# -- retry policy -------------------------------------------------------------------

@dataclass
class RetryPolicy:
    attempts: int = 4                  # total tries, including the first
    base: float = 1.0                  # first backoff (seconds)
    cap: float = 30.0                  # largest single wait
    max_elapsed: float = 120.0         # give up when this much time has passed
    jitter: float = 0.3                # +-30 % randomisation, so parallel clients do not retry in lockstep
    max_retry_after: float = 120.0     # never wait longer than this for a server's Retry-After
    sleep: Callable[[float], None] = field(default=time.sleep, repr=False)
    clock: Callable[[], float] = field(default=time.monotonic, repr=False)

    def backoff(self, attempt: int, retry_after: float | None = None) -> float:
        if retry_after is not None:
            return min(retry_after, self.max_retry_after)
        wait = min(self.cap, self.base * (2 ** (attempt - 1)))
        return max(0.0, wait * (1 + random.uniform(-self.jitter, self.jitter)))

    def call(self, fn: Callable[..., T], *args: Any, on_retry: Callable[[int, BaseException, float], None] | None = None,
             classify: Callable[[BaseException], bool] = is_transient, **kwargs: Any) -> T:
        start = self.clock()
        for attempt in range(1, self.attempts + 1):
            try:
                return fn(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001
                if not classify(exc) or attempt == self.attempts:
                    raise
                wait = self.backoff(attempt, _retry_after_of(exc))
                if self.clock() - start + wait > self.max_elapsed:
                    raise
                if on_retry:
                    on_retry(attempt, exc, wait)
                self.sleep(wait)
        raise AssertionError("unreachable")  # pragma: no cover


# -- circuit breaker ------------------------------------------------------------------

@dataclass
class CircuitBreaker:
    threshold: int = 5
    cooldown: float = 60.0
    clock: Callable[[], float] = field(default=time.monotonic, repr=False)
    failures: int = 0
    opened_at: float | None = None

    @property
    def state(self) -> str:
        if self.opened_at is None:
            return "closed"
        return "half-open" if self.clock() - self.opened_at >= self.cooldown else "open"

    def before(self, key: str = "") -> None:
        if self.state == "open":
            left = self.cooldown - (self.clock() - (self.opened_at or 0))
            raise CircuitOpen(f"{key or 'host'} failed {self.failures} times in a row; retry in {left:.0f}s")

    def success(self) -> None:
        self.failures, self.opened_at = 0, None

    def failure(self) -> None:
        self.failures += 1
        if self.failures >= self.threshold or self.state == "half-open":
            self.opened_at = self.clock()


class Breakers:
    """One breaker per key (a host), shared across threads."""

    def __init__(self, threshold: int = 5, cooldown: float = 60.0, clock: Callable[[], float] = time.monotonic):
        self._lock = threading.Lock()
        self._by_key: dict[str, CircuitBreaker] = {}
        self.threshold, self.cooldown, self.clock = threshold, cooldown, clock

    def get(self, key: str) -> CircuitBreaker:
        with self._lock:
            if key not in self._by_key:
                self._by_key[key] = CircuitBreaker(self.threshold, self.cooldown, self.clock)
            return self._by_key[key]


BREAKERS = Breakers()


# -- HTTP: retries under every request ------------------------------------------------------

class RetryTransport(httpx.BaseTransport):
    """Wraps a transport: retries transient failures with backoff, honours Retry-After, breaks per host.

    Retries cover connecting, sending and the response status. A failure while
    *reading a streamed body* surfaces to the caller (download_file retries
    the whole download for that).
    """

    def __init__(self, inner: httpx.BaseTransport, policy: RetryPolicy | None = None,
                 breakers: Breakers | None = None, on_retry: Callable[[str], None] | None = None):
        self.inner = inner
        self.policy = policy or RetryPolicy()
        self.breakers = breakers or BREAKERS
        self.on_retry = on_retry

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        # Fault injection for resilience evals: SCOUT_CHAOS_DOWN="api.openalex.org,…" makes those hosts unreachable.
        if host in {h.strip() for h in os.environ.get("SCOUT_CHAOS_DOWN", "").split(",") if h.strip()}:
            raise httpx.ConnectError(f"chaos: {host} is marked down (SCOUT_CHAOS_DOWN)", request=request)
        from .routes import SAFE_METHODS
        once = request.method not in SAFE_METHODS or request.extensions.get("scout_once")
        breaker = self.breakers.get(host)
        start = self.policy.clock()
        deadline = request.extensions.get("scout_deadline")

        def can_retry(wait: float) -> bool:
            return (attempt < self.policy.attempts and self.policy.clock() - start + wait <= self.policy.max_elapsed
                    and (deadline is None or wait < deadline.remaining()))
        # The breaker guards a host across *separate* requests; it is checked before the first try only,
        # so it never cuts short the retry budget of the request already in progress.
        breaker.before(host)
        for attempt in range(1, self.policy.attempts + 1):
            try:
                response = self.inner.handle_request(request)
            except Exception as exc:  # noqa: BLE001
                if once or not is_transient(exc):
                    raise
                breaker.failure()
                wait = self.policy.backoff(attempt)
                if not can_retry(wait):
                    raise
                self._note(f"{host}: {type(exc).__name__}; retry {attempt} in {wait:.1f}s")
                self.policy.sleep(wait)
                continue
            if (once or response.status_code == 429 or response.headers.get("cf-mitigated", "").lower() == "challenge"
                    or "retry-after" in response.headers):
                return response
            if response.status_code in TRANSIENT_STATUS:
                breaker.failure()
                wait = self.policy.backoff(attempt, retry_after_seconds(response.headers))
                if not can_retry(wait):
                    return response                     # the caller sees the real status
                response.close()
                self._note(f"{host}: HTTP {response.status_code}; retry {attempt} in {wait:.1f}s")
                self.policy.sleep(wait)
                continue
            breaker.success()
            return response
        raise AssertionError("unreachable")  # pragma: no cover

    def _note(self, msg: str) -> None:
        if self.on_retry:
            self.on_retry(msg)

    def close(self) -> None:
        self.inner.close()


# -- deadlines and time limits --------------------------------------------------------------

@dataclass
class Deadline:
    seconds: float | None                     # None = no limit
    clock: Callable[[], float] = field(default=time.monotonic, repr=False)
    started: float = field(default=0.0)
    cap: float | None = None                  # V2 N8: the most `extend` may grow `seconds` to (None: never grows)

    def __post_init__(self) -> None:
        self.started = self.clock()

    def extend(self, seconds: float) -> float:
        """V2 N8: grow the budget by `seconds` (time lost to the engine), never past `cap`; returns what was added."""
        if self.seconds is None or self.cap is None or seconds <= 0:
            return 0.0
        added = max(0.0, min(seconds, self.cap - self.seconds))
        self.seconds += added
        return added

    def remaining(self) -> float:
        return float("inf") if self.seconds is None else self.seconds - (self.clock() - self.started)

    @property
    def expired(self) -> bool:
        return self.remaining() <= 0

    def fraction_used(self) -> float:
        if self.seconds is None:
            return 0.0
        if self.seconds <= 0:                   # no time at all (a job's run with nothing left): all of it used
            return 1.0
        return min(1.0, (self.clock() - self.started) / self.seconds)

    def check(self, what: str = "task") -> None:
        if self.expired:
            raise DeadlineExceeded(f"{what} time budget of {self.seconds:.0f}s used up")


class DaemonPool:
    """A thread pool whose workers are daemon threads (V2 N8 review 13): a call abandoned after its time limit that
    never returns never keeps the process from exiting, as ThreadPoolExecutor's workers (joined at exit) would. At
    most `max_workers` threads, started as work needs them; more work waits in the queue (bounded: hung calls never
    pile up threads). A queued call whose future was cancelled never runs."""

    def __init__(self, max_workers: int, thread_name_prefix: str = "scout-limit"):
        import queue
        self._queue: Any = queue.SimpleQueue()
        self._max, self._prefix = max(1, int(max_workers)), thread_name_prefix
        self._lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self._idle = 0
        self._pending = 0

    def submit(self, fn: Callable[..., T], *args: Any, **kwargs: Any) -> Future:
        future: Future = Future()
        with self._lock:
            if self._pending >= 2 * self._max:
                future.set_exception(DeadlineExceeded("the time-limit pool and its queue are full"))
                return future
            self._pending += 1
            if self._pending > self._idle and len(self._threads) < self._max:
                t = threading.Thread(target=self._work, name=f"{self._prefix}_{len(self._threads)}", daemon=True)
                self._threads.append(t)
                t.start()
        self._queue.put((future, contextvars.copy_context(), fn, args, kwargs))
        return future

    def _work(self) -> None:
        while True:
            with self._lock:
                self._idle += 1
            future, context, fn, args, kwargs = self._queue.get()
            with self._lock:
                self._idle -= 1
                self._pending -= 1
            if not future.set_running_or_notify_cancel():
                continue
            try:
                result = context.run(fn, *args, **kwargs)
            except BaseException as e:  # noqa: BLE001 - the caller's future.result() raises it
                future.set_exception(e)
            else:
                future.set_result(result)
                del result
            del future, context, fn, args, kwargs


_POOL: Any = DaemonPool(max_workers=8, thread_name_prefix="scout-limit")


def run_with_time_limit(fn: Callable[..., T], seconds: float | None, *args: Any, **kwargs: Any) -> T:
    """Run fn, but stop waiting after `seconds` (DeadlineExceeded).

    Python cannot kill a thread: on timeout the call keeps running in the
    background and its result is discarded. Use it around calls that have their
    own (longer) timeouts, so the agent moves on instead of waiting.
    """
    if seconds is None:
        return fn(*args, **kwargs)
    future = _POOL.submit(fn, *args, **kwargs)
    try:
        return future.result(timeout=seconds)
    except FutureTimeout:
        future.cancel()                         # still queued: it never starts later
        raise DeadlineExceeded(f"step did not finish within {seconds:.0f}s") from None


def start(fn: Callable[..., T], *args: Any, **kwargs: Any) -> Future:
    """fn in the time-limit pool, for a caller that may wait for it in more than one go (`wait_for`)."""
    return _POOL.submit(fn, *args, **kwargs)


def wait_for(future: Future, seconds: float) -> Any:
    """The result of a call `start` began, waiting at most `seconds` now; DeadlineExceeded leaves it running, so a
    later wait_for can take its result."""
    try:
        return future.result(timeout=seconds)
    except FutureTimeout:
        raise DeadlineExceeded(f"step did not finish within {seconds:.0f}s") from None


class StopWaiting(DeadlineExceeded):
    """C10: the run was asked to stop and stopped waiting for a step still running (its result is discarded)."""


class PublicationPending(DeadlineExceeded):
    """The caller stopped waiting while the library was publishing. The outcome is still unknown."""


# A watched save and its caller race for this one decision. Cancellation wins until the
# library is ready to publish. After that cancellation cannot undo a write.
@dataclass
class _Publication:
    gate: Future
    stopped: Callable[[], bool]
    lock: threading.Lock


_commit: contextvars.ContextVar[_Publication | None] = contextvars.ContextVar("commit", default=None)
_tool_end: contextvars.ContextVar[float | None] = contextvars.ContextVar("tool_end", default=None)


def tool_remaining() -> float:
    end = _tool_end.get()
    return float("inf") if end is None else max(0.0, end - time.monotonic())


def begin_commit() -> None:
    publication = _commit.get()
    if publication is None:
        return
    # A parent freezes a stalled worker under this same lock. Check the flag here,
    # even during the stop grace period and between the caller's polling intervals.
    # Release the lock before I/O. Once running, the durable recovery protocol owns the write.
    with publication.lock:
        if publication.stopped() or not tool_remaining() or not publication.gate.set_running_or_notify_cancel():
            raise DeadlineExceeded("the step ended before publication")


def committed(result: dict) -> None:
    """The durable answer, available if optional proof work outlives the step."""
    publication = _commit.get()
    if publication is not None and publication.gate.running():
        publication.gate.set_result(result)


def run_watched(fn: Callable[..., T], args: tuple, seconds: float | None, *, poll: float,
                stopped: Callable[[], bool], linger: float, filing: bool = False,
                start_by: Deadline | None = None, commit_lock: threading.Lock | None = None) -> T:
    """run_with_time_limit that also looks every `poll` seconds whether the run was asked to stop (`stopped()`,
    which may also tell the step to end: a desktop turn's Executor.stop). Once it was, the step gets `linger` seconds
    more to return (a desktop turn letting go of what it holds); then StopWaiting. `seconds` None: no time limit.
    A call still queued for a worker when the run stops, or when the limit passes, is cancelled: it never starts
    later (a step that already started must clean up after itself: `Scout._adopt_desktop`)."""
    import time as _time
    end = None if seconds is None else _time.monotonic() + seconds
    gate = Future() if filing else None
    publication = _Publication(gate, stopped, commit_lock or threading.Lock()) if filing else None

    def work():
        token = _commit.set(publication)
        clock_token = _tool_end.set(end)
        try:
            return fn(*args)
        finally:
            _tool_end.reset(clock_token)
            _commit.reset(token)

    future = _POOL.submit(work)
    asked_at = None
    while True:
        if asked_at is None and stopped():
            asked_at = _time.monotonic()
            if future.cancel():                 # never started: nothing to wait for
                raise StopWaiting("the run was asked to stop before this step started; it never ran")
        limits = [x for x in (end, None if asked_at is None else asked_at + linger) if x is not None]
        left = min(limits) - _time.monotonic() if limits else None
        # Wall time bounds admission to the worker pool. Do not truncate an
        # in-flight tool's cleanup, or turn a queue timeout into an attempted step.
        if start_by is not None and not future.running() and not future.done():
            queued = start_by.remaining()
            if queued <= 0:
                if future.cancel():
                    raise DeadlineExceeded("the task deadline passed before this step started")
            else:
                left = queued if left is None else min(left, queued)
        if left is not None and left <= 0:
            if gate is not None and not gate.cancel():
                if gate.done():
                    return gate.result()
                if future.done():
                    return future.result()
                reason = "Stop requested" if asked_at is not None else "Step deadline reached"
                raise PublicationPending(f"{reason} during publication. The save may still complete. "
                                         "Check the library before retrying or reporting the outcome.")
            future.cancel()
            if asked_at is not None:
                raise StopWaiting(f"the run was asked to stop; stopped waiting for this step after {linger:g}s")
            raise DeadlineExceeded(f"step did not finish within {seconds:.0f}s")
        try:
            return future.result(timeout=poll if left is None else min(poll, left))
        except FutureTimeout:
            continue
