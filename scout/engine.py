"""V2 N8: the engine budget. One engine (the model server Strata runs) answers a few requests at once (its slots);
the improvement backlog's P0.1, P0.3 and P0.5 came from runs that sent it more than that: the latency grew from 45 s
to 600 s, fixed time budgets killed tasks that were making progress, and resumes started at once raced each other.

- **Slots.** Every model call of every run and sub-agent on this machine takes one of the engine's slots first
  (`EngineLLM`, the run's model client: every role, sub-agents and vision too). The slots are a file lock in
  `$SCOUT_HOME/engine.json` (`engine.lock`, flock; never in the repository): a ticket per waiting call, granted in
  turn, the run served least recently first (`Engine._grant`: two runs share the slots evenly, whatever their
  sub-agents), in the order asked within a run. How many: `SCOUT_ENGINE_SLOTS` (a number), else what the Strata
  fingerprint reported at the startup check (`report_slots`, from /props `total_slots`), else `DEFAULT_SLOTS`. A
  ticket of a process that is gone (pid and start time, as Q3) is dropped by whoever looks next. A call that waits
  longer than `SCOUT_ENGINE_WAIT` raises `EngineBusy`: the run pauses as for a model timeout (status waiting, pause
  reason model-timeout), never a crash.
- **Runs.** A run is on the engine while it runs (`Engine.admit`); a resume that would race the runs already on it
  (as many as the slots) queues (FIFO) until one ends, at most `SCOUT_ENGINE_QUEUE` seconds; unattended it is then
  skipped and tried next time.
- **The wall budget and the fan-out** (`Stretch`, `fan_out`, used by the agent): the time a run loses to the engine
  (waiting for a slot, turns slower than `REFERENCE_TURN_SECONDS`, the waits after a timed-out turn) is added to its
  time budget, never past its cap (`--task-minutes`, else `STRETCH_MAX` times the budget); and the number of
  sub-agents run at once follows the measured turn latency (`fan_out`).
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import threading
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

from . import liveness

FILE, LOCK = "engine.json", "engine.lock"
RELEASE_PREFIX = ".engine-release-"
DEFAULT_SLOTS = 1              # no slot count known: one call at a time (the safe side; the engine queues the rest)
REFERENCE_TURN_SECONDS = 45.0  # the planner turn the time budgets were set for (45 min, 40 steps); slower is lost time
STRETCH_MAX = 2.0              # without --task-minutes, the budget stretches to at most this many times itself
SUB_PARALLEL_MAX = 4           # the most sub-agents at once, however fast the engine
SUB_PARALLEL_DEFAULT = 2       # before any turn was measured
POLL_FIRST, POLL_MAX = 0.01, 0.25   # a waiting call looks again after this, growing to at most this
ALIVE_SECONDS = 2.0            # another process's liveness (a `ps`) is asked again after this
SERVED_KEPT = 200              # runs remembered for fairness
LOCK_POLL = 0.005              # a timed wait for the file's lock looks again after this
CLEANUP_SECONDS = 0.0          # after a timeout, diagnostics and cleanup try the lock without waiting


class EngineBusy(Exception):
    """A model call, or a resume, waited for the engine longer than its setting allows."""

    def __init__(self, message: str, waited: float):
        super().__init__(message)
        self.waited = waited


class _LockBusy(Exception):
    """The engine file's lock was not free before the deadline (another process holds it, maybe stuck)."""


# -- the settings ---------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Setting:
    name: str                         # the environment variable
    default: str
    parse: Callable[[str], Any]       # ValueError with what is accepted
    meaning: str


def _slots(text: str) -> int | None:
    t = text.strip().lower()
    if t in ("", "auto"):
        return None
    if not t.isdigit() or not 1 <= int(t) <= 64:
        raise ValueError("auto, or a whole number from 1 to 64")
    return int(t)


def _seconds(low: float, high: float) -> Callable[[str], float]:
    def parse(text: str) -> float:
        try:
            value = float(text)
        except ValueError:
            raise ValueError(f"a number of seconds from {low:g} to {high:g}") from None
        if not low <= value <= high:
            raise ValueError(f"a number of seconds from {low:g} to {high:g}")
        return value
    return parse


SETTINGS: tuple[Setting, ...] = (
    Setting("SCOUT_ENGINE_SLOTS", "auto", _slots,
            "how many model calls the engine answers at once: auto = what Strata's fingerprint reported at the "
            "startup check, else 1; a number for a server that reports none (LiteLLM) or to leave room for others"),
    Setting("SCOUT_ENGINE_WAIT", "900", _seconds(1, 86400),
            "how long one model call may wait for a slot; then the run pauses as for a model timeout"),
    Setting("SCOUT_ENGINE_QUEUE", "3600", _seconds(0, 7 * 86400),
            "how long a resume waits in the engine's queue while other runs use every slot; then it is skipped "
            "(unattended) or refused"),
)


def setting(name: str) -> Any:
    """A setting's value (the environment, else its default); ValueError naming the variable and the fix."""
    s = next(x for x in SETTINGS if x.name == name)
    raw = os.environ.get(name, "")
    try:
        return s.parse(raw if raw.strip() else s.default)
    except ValueError as e:
        raise ValueError(f"{name}={raw[:20]!r}. Fix: set it to {e} (or leave it empty: {s.default})") from None


def settings_problem() -> str | None:
    """The first setting that cannot be read, with its fix (the CLI checks before a run starts)."""
    for s in SETTINGS:
        try:
            setting(s.name)
        except ValueError as e:
            return str(e)
    return None


# -- the shared state -----------------------------------------------------------------------------------------------

_alive_cache: dict[tuple[int, str], tuple[bool, float]] = {}
_counter = iter(range(1, 1 << 62))
_counter_lock = threading.Lock()

# The threads of this process waiting in the engine's queue for a slot, and since when (time.monotonic()). A
# sub-agent waiting there is not stalled: Q7's stall watch asks `queued` before it gives a part up.
_queued: dict[int, float] = {}
_queued_lock = threading.Lock()
# The time-limit pool carries the submitting part's context into a tool worker.
current_part: ContextVar[Any] = ContextVar("engine_part", default=None)
_waiting_parts: dict[int, Any] = {}


def part_queued(part: Any) -> bool:
    with _queued_lock:
        return any(owner is part for owner in _waiting_parts.values())


def queued(thread: int | None) -> float | None:
    """Since when (time.monotonic()) the thread has been waiting for an engine slot; None when it is not waiting."""
    if thread is None:
        return None
    with _queued_lock:
        return _queued.get(thread)


def _next() -> int:
    with _counter_lock:
        return next(_counter)


# Tickets of this process given up (EngineBusy) that could not be taken out of the file then (its lock was not
# free): never alive, so whoever holds the lock next drops them.
_abandoned: set[str] = set()


def _own() -> dict:
    return {"pid": os.getpid(), "started": liveness.own_start(), "host": liveness.host()}


def _entry_alive(e: dict) -> bool:
    """A ticket's process (and, in this process, its thread) is still there. Another host's: kept (unknown)."""
    if e.get("host") != liveness.host():
        return True
    # Unclaimed grants and waiting tickets expire even in a different process if cleanup found the lock busy.
    if isinstance(e.get("expires"), (int, float)) and time.time() >= e["expires"]:
        return False
    if e.get("id") in _abandoned:
        return False
    pid = e.get("pid")
    if pid == os.getpid():
        # this pid, but another process if it started at another time (a dead run's ticket, its pid reused by us)
        mine, theirs = liveness.own_start(), " ".join(str(e.get("started") or "").split())
        if mine and theirs and theirs != mine:
            return False
        thread = e.get("thread")
        return thread is None or any(t.ident == thread for t in threading.enumerate())
    if not liveness.pid_exists(pid):
        return False
    key = (pid, str(e.get("started")))
    hit = _alive_cache.get(key)
    now = time.monotonic()
    if hit is not None and now - hit[1] < ALIVE_SECONDS:
        return hit[0]
    alive = liveness.alive({"pid": pid, "started": e.get("started"), "host": e.get("host")}) is not False
    _alive_cache[key] = (alive, now)
    return alive


@dataclass
class Grant:
    waited: float                       # seconds this call waited for its slot
    slots: int
    nested: bool = False                # the thread already held a slot (a call inside a call): none taken


@dataclass
class CallStats:
    waited: float = 0.0
    held: float = 0.0


class Engine:
    """The engine's slots and runs, shared by every process on this machine through one locked file."""

    def __init__(self, folder: Path | None = None, *, sleep: Callable[[float], Any] = time.sleep):
        self._folder = folder
        self.sleep = sleep
        self._local = threading.local()

    # -- the file --------------------------------------------------------------------------------------------------
    @property
    def folder(self) -> Path:
        if self._folder is not None:
            return self._folder
        from .config import scout_home
        return scout_home()

    @staticmethod
    def _lock(fd: int, deadline: float | None) -> None:
        """The file's lock; with a deadline (time.monotonic()), _LockBusy once it passes (one try at least)."""
        if deadline is None:
            fcntl.flock(fd, fcntl.LOCK_EX)
            return
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise _LockBusy() from None
                time.sleep(min(LOCK_POLL, left))

    @contextmanager
    def _state(self, deadline: float | None = None) -> Iterator[dict]:
        """The shared state, under the file's lock. `deadline` (time.monotonic()): _LockBusy when the lock is not
        free by then, so a process stuck holding it never stretches a wait past its setting."""
        folder = self.folder
        folder.mkdir(parents=True, exist_ok=True)
        with open(folder / LOCK, "a+") as f:
            self._lock(f.fileno(), deadline)
            try:
                try:
                    state = json.loads((folder / FILE).read_text())
                    if not isinstance(state, dict):
                        state = {}
                except (OSError, json.JSONDecodeError):
                    state = {}               # none yet, or damaged: rebuilt by whoever holds a slot now
                for k in ("holders", "waiting", "runs", "queue"):
                    if not isinstance(state.get(k), list):
                        state[k] = []
                if not isinstance(state.get("served"), dict):
                    state["served"] = {}
                before = json.dumps(state, sort_keys=True)
                # A completed call can report its release without waiting for this lock. Consume only
                # markers seen before pruning, and remove them only after the state is committed.
                releases = {p.name.removeprefix(RELEASE_PREFIX): p
                            for p in folder.glob(RELEASE_PREFIX + "[0-9a-f]" * 32) if p.is_file()}
                if releases:
                    state["holders"] = [e for e in state["holders"]
                                        if isinstance(e, dict) and str(e.get("id")) not in releases]
                self._prune(state)
                yield state
                if json.dumps(state, sort_keys=True) != before:
                    tmp = folder / f".{FILE}.{os.getpid()}.{threading.get_ident()}.tmp"
                    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "w") as out:
                        json.dump(state, out)
                    os.replace(tmp, folder / FILE)
                for marker in releases.values():
                    marker.unlink(missing_ok=True)
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)

    @staticmethod
    def _prune(state: dict) -> None:
        for k in ("holders", "waiting", "runs", "queue"):
            state[k] = [e for e in state[k] if isinstance(e, dict) and _entry_alive(e)]

    # -- how many ----------------------------------------------------------------------------------------------------
    # One capacity for every process (finding N8-8): a ticket or run taken with SCOUT_ENGINE_SLOTS set carries it
    # (`set`), and while any such entry is live the smallest of them is the capacity for everyone; otherwise the
    # setting of the process asking, else what the fingerprint reported, else DEFAULT_SLOTS. A run whose own
    # setting differs from the capacity in use is refused before it starts (`conflict`).
    @staticmethod
    def _pins(state: dict) -> list[int]:
        return [e["set"] for k in ("holders", "waiting", "runs", "queue") for e in state[k]
                if isinstance(e.get("set"), int) and not isinstance(e.get("set"), bool) and 1 <= e["set"] <= 64]

    @staticmethod
    def _auto(state: dict) -> int:
        reported = (state.get("reported") or {}).get("slots")
        if isinstance(reported, int) and not isinstance(reported, bool) and 1 <= reported <= 64:
            return reported
        return DEFAULT_SLOTS

    def slots(self, state: dict | None = None) -> int:
        if state is None:
            with self._state() as st:
                return self.slots(st)
        pins = self._pins(state)
        if pins:
            return min(pins)
        if any(state[k] for k in ("holders", "waiting", "runs", "queue")):
            return self._auto(state)
        return setting("SCOUT_ENGINE_SLOTS") or self._auto(state)

    def conflict(self) -> str | None:
        """This process's SCOUT_ENGINE_SLOTS against the capacity the runs on the engine use now: the problem and the
        fix when they differ (the CLI refuses the run), else None."""
        given = setting("SCOUT_ENGINE_SLOTS")
        if given is None:
            return None
        try:
            with self._state(time.monotonic() + setting("SCOUT_ENGINE_WAIT")) as st:
                return self._conflict(st, given)
        except _LockBusy:
            return "engine.lock stayed busy through SCOUT_ENGINE_WAIT. Try again when the engine is free."

    def _conflict(self, st: dict, given: int | None) -> str | None:
        live = st["holders"] + st["waiting"] + st["runs"] + st["queue"]
        if given is None or not live:
            return None
        in_use = self.slots(st)
        on = sorted({str(e.get("task") or e.get("run") or "?") for e in live})
        if given == in_use:
            return None
        return (f"SCOUT_ENGINE_SLOTS={given}, but the engine is in use with {in_use} slot(s) (by {', '.join(on)}). "
                f"Fix: set SCOUT_ENGINE_SLOTS={in_use} (or leave it empty when it was reported), or wait until those "
                "runs end")

    @staticmethod
    def _pin(entry: dict) -> dict:
        given = setting("SCOUT_ENGINE_SLOTS")
        return {**entry, "set": given} if given is not None else entry

    def report_slots(self, n: Any) -> None:
        """What the Strata fingerprint says (`total_slots`), for every process on this machine."""
        if isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= 64:
            with self._state() as st:
                st["reported"] = {"slots": n, "at": round(time.time(), 3)}

    def in_flight(self) -> int:
        with self._state() as st:
            return len(st["holders"])

    # -- slots -------------------------------------------------------------------------------------------------------
    @staticmethod
    def _claim(state: dict, ticket: dict) -> bool:
        for holder in state["holders"]:
            if holder.get("id") == ticket["id"]:
                holder.pop("expires", None)  # a call in progress has no queue deadline
                return True
        return False

    def _grant(self, state: dict) -> None:
        """Free slots go to the waiting tickets, the run served least recently first, then the earliest ticket."""
        free = self.slots(state) - len(state["holders"])
        served = state["served"]
        while free > 0 and state["waiting"]:
            pick = min(state["waiting"], key=lambda e: (served.get(e.get("run") or "", -1), e.get("seq", 0)))
            state["waiting"].remove(pick)
            state["holders"].append({**pick, "granted": round(time.time(), 3)})
            state["seq"] = int(state.get("seq") or 0) + 1
            served[pick.get("run") or ""] = state["seq"]
            free -= 1
        if len(served) > SERVED_KEPT:
            for k in sorted(served, key=served.get)[:len(served) - SERVED_KEPT]:
                del served[k]

    @contextmanager
    def slot(self, run: str, *, wait: float | None = None) -> Iterator[Grant]:
        """Hold one of the engine's slots for the block (one model call). A call made while this thread holds one
        takes none. EngineBusy after `wait` seconds (default SCOUT_ENGINE_WAIT)."""
        depth = getattr(self._local, "depth", 0)
        if depth:
            self._local.depth = depth + 1
            try:
                yield Grant(0.0, 0, nested=True)
            finally:
                self._local.depth -= 1
            return
        limit = setting("SCOUT_ENGINE_WAIT") if wait is None else wait
        ticket = self._pin({**_own(), "thread": threading.get_ident(), "run": str(run or ""),
                            "id": uuid.uuid4().hex, "asked": round(time.time(), 3)})
        t0 = time.monotonic()
        deadline = t0 + limit                   # one absolute deadline: the file's lock, every grant (finding N8-10)
        if limit > 0:
            ticket["expires"] = time.time() + limit
        try:
            with self._state(deadline) as st:
                if limit > 0 and time.monotonic() >= deadline:
                    raise _LockBusy()
                # Repeat the CLI check inside the lock. A different process may have started since preflight.
                problem = self._conflict(st, ticket.get("set"))
                if problem:
                    raise EngineBusy(problem, time.monotonic() - t0)
                st["seq"] = int(st.get("seq") or 0) + 1
                ticket["seq"] = st["seq"]
                st["waiting"].append(ticket)
                self._grant(st)
                granted = self._claim(st, ticket)
                slots = self.slots(st)
        except _LockBusy:
            waited = time.monotonic() - t0
            raise EngineBusy(self._busy_text(waited), waited) from None
        at_once = granted                       # no wait at all: nothing lost (the file's own lock is not a wait)
        poll = POLL_FIRST
        me = threading.get_ident()
        try:
            if not granted:
                with _queued_lock:
                    _queued[me] = t0
                    _waiting_parts[me] = current_part.get()
            while not granted:
                waited = time.monotonic() - t0
                if waited >= limit:
                    raise EngineBusy(self._busy_text(waited), waited)
                self.sleep(min(poll, max(0.0, limit - waited)))
                poll = min(POLL_MAX, poll * 1.5)
                try:
                    with self._state(deadline) as st:
                        if time.monotonic() > deadline:
                            continue                     # the wait is over: no grant now (raised above)
                        if not any(e.get("id") == ticket["id"] for e in st["waiting"] + st["holders"]):
                            st["waiting"].append(ticket)     # dropped (a damaged file was rebuilt): asked again
                        self._grant(st)
                        granted = self._claim(st, ticket)
                        slots = self.slots(st)
                except _LockBusy:
                    continue                             # the deadline passed waiting for the lock: raised above
        except BaseException:
            self._give_back(ticket["id"])
            raise
        finally:
            with _queued_lock:
                _queued.pop(me, None)
                _waiting_parts.pop(me, None)
        self._local.depth = 1
        try:
            yield Grant(0.0 if at_once else time.monotonic() - t0, slots)
        finally:
            self._local.depth = 0
            try:
                self._drop(ticket["id"], time.monotonic() + CLEANUP_SECONDS)
            except _LockBusy:
                # A claimed slot has no expiry. Other processes must see its release while we are still alive.
                (self.folder / f"{RELEASE_PREFIX}{ticket['id']}").touch(mode=0o600)

    def _drop(self, ticket_id: str, deadline: float) -> None:
        with self._state(deadline) as st:
            st["waiting"] = [e for e in st["waiting"] if e.get("id") != ticket_id]
            st["holders"] = [e for e in st["holders"] if e.get("id") != ticket_id]
            self._grant(st)

    def _give_back(self, ticket_id: str) -> None:
        """Take a ticket back after EngineBusy or an interruption, waiting at most CLEANUP_SECONDS for the lock: a
        ticket left in the file is marked abandoned, never alive, and dropped by whoever holds the lock next."""
        _abandoned.add(ticket_id)
        try:
            self._drop(ticket_id, time.monotonic() + CLEANUP_SECONDS)
        except _LockBusy:
            pass

    def _busy_text(self, waited: float) -> str:
        try:
            with self._state(time.monotonic() + CLEANUP_SECONDS) as st:
                runs = sorted({e.get("run") or "?" for e in st["holders"]})
                slots = self.slots(st)
        except _LockBusy:
            return (f"the engine was busy for {waited:.0f} s (its file's lock, {self.folder / LOCK}, was held by "
                    "another process all that time); SCOUT_ENGINE_WAIT is how long a call waits")
        return (f"the engine was busy for {waited:.0f} s ({slots} slot(s), held by {', '.join(runs) or 'nobody now'}); "
                "SCOUT_ENGINE_WAIT is how long a call waits")

    # -- runs --------------------------------------------------------------------------------------------------------
    @contextmanager
    def admit(self, task: str, *, queue: bool, wait: float | None = None,
              say: Callable[[str], Any] = lambda line: None) -> Iterator[None]:
        """The run of `task` is on the engine for the block. `queue` (a resume): while as many runs as the slots are
        on it, wait in turn, at most `wait` seconds (default SCOUT_ENGINE_QUEUE); EngineBusy then."""
        limit = setting("SCOUT_ENGINE_QUEUE") if wait is None else wait
        ticket = self._pin({**_own(), "task": str(task), "id": f"run-{os.getpid()}-{_next()}",
                            "asked": round(time.time(), 3)})
        t0 = time.monotonic()
        deadline = t0 + limit                   # one absolute deadline: the file's lock, every admission (N8-10)
        told = False
        on: list = []
        slots = DEFAULT_SLOTS
        try:
            while True:
                try:
                    with self._state(deadline) as st:
                        if limit > 0 and time.monotonic() >= deadline:
                            raise _LockBusy()
                        problem = self._conflict(st, ticket.get("set"))
                        if problem:
                            raise EngineBusy(problem, time.monotonic() - t0)
                        mine = [e for e in st["queue"] if e.get("id") == ticket["id"]]
                        first = not st["queue"] or (st["queue"][0].get("id") == ticket["id"])
                        if not queue or (len(st["runs"]) < self.slots(st) and first):
                            st["queue"] = [e for e in st["queue"] if e.get("id") != ticket["id"]]
                            st["runs"].append({**ticket, "admitted": round(time.time(), 3)})
                            break
                        if not mine:
                            st["queue"].append({**ticket, "expires": time.time() + max(0, deadline - time.monotonic())})
                        ahead = [e.get("task") for e in st["queue"]][:[e.get("id") for e in st["queue"]].index(
                            ticket["id"])]
                        on = [e.get("task") for e in st["runs"]]
                        slots = self.slots(st)
                except _LockBusy:              # the deadline passed while another process held the file's lock
                    waited = time.monotonic() - t0
                    raise EngineBusy(f"the engine's file lock ({self.folder / LOCK}) was held by another process for "
                                     f"{waited:.0f} s; SCOUT_ENGINE_QUEUE is how long a resume waits", waited) from None
                if not told:
                    say(f"Task {task}: queued for the engine ({slots} slot(s); on it: {', '.join(on) or '-'}"
                        + (f"; ahead: {', '.join(ahead)}" if ahead else "") + f"); waits up to {limit / 60:.0f} min")
                    told = True
                waited = time.monotonic() - t0
                if waited >= limit:
                    raise EngineBusy(f"other runs used the engine's {slots} slot(s) for {waited / 60:.0f} min "
                                     f"(on it: {', '.join(on) or '-'}); SCOUT_ENGINE_QUEUE is how long a resume "
                                     "waits", waited)
                self.sleep(min(POLL_MAX * 4, max(0.0, limit - waited)))
        except BaseException:
            _abandoned.add(ticket["id"])
            try:
                with self._state(time.monotonic() + CLEANUP_SECONDS) as st:
                    st["queue"] = [e for e in st["queue"] if e.get("id") != ticket["id"]]
            except _LockBusy:
                pass                            # abandoned: never alive, dropped by whoever holds the lock next
            raise
        if told:
            say(f"Task {task}: the engine has room now (after {time.monotonic() - t0:.0f} s)")
        try:
            yield
        finally:
            with self._state() as st:
                st["runs"] = [e for e in st["runs"] if e.get("id") != ticket["id"]]

    # -- what a thread's last call cost --------------------------------------------------------------------------------
    def note_call(self, stats: CallStats) -> None:
        self._local.last = stats

    def last_call(self) -> CallStats:
        """The waiting and holding time of this thread's last model call through the engine."""
        return getattr(self._local, "last", None) or CallStats()


_ENGINE: Engine | None = None
_ENGINE_LOCK = threading.Lock()


def engine() -> Engine:
    """This process's view of the engine (SCOUT_HOME is read when the file is used, so a test's own folder holds)."""
    global _ENGINE
    with _ENGINE_LOCK:
        if _ENGINE is None:
            _ENGINE = Engine()
        return _ENGINE


# -- the model client -----------------------------------------------------------------------------------------------

class EngineLLM:
    """A run's model client: every call holds one of the engine's slots while it runs. Everything else is the wrapped
    client's (as redact.ScrubbingLLM)."""

    def __init__(self, inner: Any, run: str, eng: Engine | None = None, *, wait: float | None = None) -> None:
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "_run", run)
        object.__setattr__(self, "_engine", eng or engine())
        object.__setattr__(self, "_wait", wait)        # how long a call waits for a slot (None: SCOUT_ENGINE_WAIT)

    @property
    def inner(self) -> Any:
        return self._inner

    @property
    def engine(self) -> Engine:
        return self._engine

    def chat(self, role: str, messages: list, *args: Any, **kw: Any) -> Any:
        with self._engine.slot(self._run, wait=self._wait) as grant:
            t0 = time.monotonic()
            try:
                return self._inner.chat(role, messages, *args, **kw)
            finally:
                if not grant.nested:
                    self._engine.note_call(CallStats(grant.waited, time.monotonic() - t0))

    def switch_from(self, sent: str, cause: BaseException | None = None) -> str:
        # Preparation lost its candidate between calls. Take the slot before the switch lock, as chat does.
        with self._engine.slot(self._run, wait=self._wait):
            return self._inner.switch_from(sent, cause)

    def __getattr__(self, name: str) -> Any:
        return getattr(object.__getattribute__(self, "_inner"), name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._inner, name, value)

    def __repr__(self) -> str:
        return f"EngineLLM({self._inner!r})"


def layers(llm: Any) -> Iterator[Any]:
    seen = 0
    while llm is not None and seen < 10:
        yield llm
        try:
            llm = object.__getattribute__(llm, "_inner")
        except AttributeError:
            return
        seen += 1


def find(llm: Any) -> EngineLLM | None:
    return next((x for x in layers(llm) if isinstance(x, EngineLLM)), None)


def wrap(llm: Any, run: str) -> Any:
    """`llm` taking the engine's slots for `run`; a client that already does (a sub-agent gets its parent's) is
    returned as it is, so no call ever asks for two slots."""
    return llm if find(llm) is not None else EngineLLM(llm, run)


# -- the wall budget and the fan-out ----------------------------------------------------------------------------------

@dataclass
class Stretch:
    """What a run lost to the engine, added to its time budget within its cap."""
    reference: float = REFERENCE_TURN_SECONDS
    lost: float = 0.0
    turns: int = 0
    turn_seconds: list[float] = field(default_factory=list)    # the last turns' latency (waiting included)
    tool_seconds: list[float] = field(default_factory=list)    # the last steps' tool time

    def turn(self, stats: CallStats, seconds: float | None = None) -> float:
        """One model call of the planner: its wait for a slot and its time beyond the reference are lost. Returns
        the seconds lost."""
        total = stats.waited + stats.held if seconds is None else seconds
        lost = stats.waited + max(0.0, total - stats.waited - self.reference)
        self.lost += lost
        self.turns += 1
        self.turn_seconds = (self.turn_seconds + [total])[-8:]
        return lost

    def wait(self, seconds: float) -> float:
        """A wait the engine caused (the backoff after a timed-out turn)."""
        self.lost += max(0.0, seconds)
        return max(0.0, seconds)

    def tool(self, seconds: float) -> None:
        self.tool_seconds = (self.tool_seconds + [max(0.0, seconds)])[-8:]

    def latency(self) -> float | None:
        return sum(self.turn_seconds) / len(self.turn_seconds) if self.turn_seconds else None


def fan_out(slots: int, turn: float | None, tool: float | None) -> int:
    """How many sub-agents at once: enough to keep the slots busy while parts run their tools (a part asks the
    engine for `turn` seconds, then works `tool` seconds without it: slots × (turn + tool) / turn, rounded), at least 1, at
    most SUB_PARALLEL_MAX. A slow (or crowded) engine gives fewer; before a turn and a tool step were measured,
    SUB_PARALLEL_DEFAULT, within the slots' room."""
    slots = max(1, int(slots))
    if not turn or turn <= 0 or tool is None:
        return max(1, min(SUB_PARALLEL_MAX, SUB_PARALLEL_DEFAULT, slots + 1))
    parts = slots * (turn + max(0.0, tool or 0.0)) / turn
    return max(1, min(SUB_PARALLEL_MAX, math.floor(parts + 0.5)))     # the nearest: a part more than half idle
                                                                        # would only wait for the slot
