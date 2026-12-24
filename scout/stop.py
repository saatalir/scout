"""V2 C10: `scout stop <id>`, ending a live run from outside, on this machine.

Ported in design from Freefall's kill switch (`safety/killswitch.py`, `act/interrupt.py`, MIT, walidboulanouar/
freefall at 67d3757): one stop flag, set once, with the reason it was set, that every part of the run reads.
Freefall's flag is set by Esc pressed twice; Scout's by a file the run watches, and on a person's own desktop by Esc
pressed twice too (V2 C11: `Watcher.trigger`, CHECKS "person-keys").

How it works:

- `scout stop <id>` finds the run by its `run.json` (Q3, `scout/liveness.py`: pid and the process's start time, so a
  reused pid is never taken for the run). A run on another host is refused with what to do there; a task that is not
  running is refused with its status. Then it writes `<task dir>/stop.json` (`FIELDS`: who, when, why, and the run it
  is for) and waits for the run to end. It never kills a process outright: after `GRACE_SECONDS` (`--grace`) it may
  send SIGTERM to that exact process (its pid and start time checked again just before), and says so. The run turns
  SIGTERM into the same clean stop (`terminate_handler`).
- The run reads the file at every place in `CHECKS`: between steps, around each model call and its waits, while a
  tool runs (a desktop turn's `Executor.stop` is set, so held keys and buttons are let go at once), and while
  sub-agents run (each part's stop flag is set). A model call in flight is waited for at most its own timeout, and
  never retried after a stop.
- A stop file written before the run started (`Request.at` against the run's start) never stops it: a run removes
  such a file when it starts (`Watcher.clear_stale`). A file that cannot be read counts as a request when it was
  written after the run started (the safe side), and is ignored otherwise.
- The run ends cleanly (`Scout._stopped`): the desktop is closed (a desktop kept for a hand-off too), sub-agents are
  stopped through their stop flags, and the record is saved with status `stopped` and pause reason `stopped`
  (`task.PAUSE_REASONS`), `state["stopped"]` saying who stopped it, when and why. `resume` continues it.
"""

from __future__ import annotations

import getpass
import json
import os
import signal
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import liveness

FILE = "stop.json"
GRACE_SECONDS = 60.0        # how long `scout stop` waits for the run to end before it may send SIGTERM
POLL_SECONDS = 0.25         # how often a waiting run (a tool, a sub-agent, a backoff) looks at the stop file
STOP_WAIT_SECONDS = 15.0    # after a stop, how long the run still waits for the tool in flight (a desktop turn
                            # letting go) before it stops waiting for it
CLI_POLL_SECONDS = 0.2      # how often `scout stop` looks whether the run has ended


class StopError(Exception):
    """A stop request that cannot be made: the cause and what to do."""


class Stopped(BaseException):
    """Raised in a run that was asked to stop. A BaseException, so no `except Exception` on the way (a tool, a
    retry) keeps the run going; `Scout.run` catches it and ends the task as stopped."""

    def __init__(self, request: "Request", where: str):
        super().__init__(f"stopped by {request.who} ({where}): {request.reason}")
        self.request, self.where = request, where


# -- the stop file --------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Field:
    name: str
    meaning: str
    valid: Callable[[Any], bool]
    required: bool = True


def _text(v: Any) -> bool:
    return isinstance(v, str) and 0 < len(v) <= 500


def _number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) != float("inf")


def _pid(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


FIELDS: tuple[Field, ...] = (
    Field("who", "who asked: the user name of the `scout stop` process, or what sent the stop", _text),
    Field("at", "when, seconds since the epoch: a file older than the run's start never stops it", _number),
    Field("reason", "why (--reason), shown in the record and the report", _text),
    Field("by_pid", "the pid of the `scout stop` process that wrote it", _pid, required=False),
    Field("host", "the host it was written on (the run's own: a run on another host is never stopped from here)",
          _text, required=False),
    Field("run_pid", "the pid of the run it is for (from run.json): another run never takes it", _pid,
          required=False),
    Field("run_started", "that run's process start time (from run.json)", _text, required=False),
)
FIELD_NAMES = tuple(f.name for f in FIELDS)
DEFAULT_REASON = "asked with scout stop"
UNREADABLE = "a stop file that could not be read"


@dataclass(frozen=True)
class Request:
    who: str
    at: float
    reason: str
    by_pid: int | None = None
    host: str | None = None
    run_pid: int | None = None
    run_started: str | None = None

    def for_record(self) -> dict:
        return {k: v for k, v in ((f.name, getattr(self, f.name)) for f in FIELDS) if v is not None}

    def when(self) -> str:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.at))


def parse(raw: Any) -> Request:
    """A stop file's content as a Request; ValueError naming the field when it is not one."""
    if not isinstance(raw, dict):
        raise ValueError("the stop file is not a JSON object")
    values: dict[str, Any] = {}
    for f in FIELDS:
        v = raw.get(f.name)
        if v is None:
            if f.required:
                raise ValueError(f"the stop file has no {f.name!r}")
            continue
        if not f.valid(v):
            raise ValueError(f"the stop file's {f.name!r} is not valid ({str(v)[:60]!r})")
        values[f.name] = v
    return Request(**values)


def who() -> str:
    try:
        name = getpass.getuser()
    except Exception:  # noqa: BLE001 - no user name: say what asked
        name = ""
    return f"{name or 'someone'} (scout stop)"


def write(folder: Path, *, who: str, reason: str, run: dict | None = None, at: float | None = None) -> Request:
    """Write the stop file atomically. `run` is the run.json it is for."""
    run = run or {}
    req = Request(who=who[:500] or "someone", at=round(time.time() if at is None else at, 3),
                  reason=(reason or DEFAULT_REASON)[:500], by_pid=os.getpid(), host=liveness.host(),
                  run_pid=run.get("pid") if _pid(run.get("pid")) else None,
                  run_started=str(run["started"]) if run.get("started") else None)
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / f"{FILE}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        tmp.write_text(json.dumps(req.for_record(), ensure_ascii=False, indent=1))
        os.replace(tmp, folder / FILE)
    finally:
        tmp.unlink(missing_ok=True)
    return req


def read(folder: Path) -> tuple[Request | None, float | None]:
    """(the request, the file's mtime); (None, mtime) for a file that cannot be read; (None, None) for none."""
    path = folder / FILE
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None, None
    try:
        return parse(json.loads(path.read_text())), mtime
    except (OSError, ValueError):
        return None, mtime


# -- the ways a run checks for a stop -------------------------------------------------------------------------------

@dataclass(frozen=True)
class Check:
    name: str
    where: str
    how: str


CHECKS: tuple[Check, ...] = (
    Check("between-steps", "Scout.run's loop and _handle_calls, before each model turn and each tool call",
          "the stop file is read; a request raises Stopped"),
    Check("model-call", "Scout._model_turn, before and after each model call, and in its retry waits",
          "a call in flight is waited for at most its own timeout and never retried after a stop; the waits between "
          "retries end at once"),
    Check("tool", "Scout._run_tool, while a tool runs in its thread",
          "the stop file is read every POLL_SECONDS; on a request the desktop turn's Executor.stop is set (held keys "
          "and buttons are let go), and the tool is waited for at most STOP_WAIT_SECONDS more"),
    Check("sub-agents", "Scout._fan_out, while parts run",
          "every part's stop flag is set (each stops at its next model turn or tool call), its record written stopped"),
    Check("signal", "terminate_handler, installed by the CLI for the run",
          "SIGTERM (sent by `scout stop` only after GRACE_SECONDS) raises Stopped in the run's main thread"),
    Check("person-keys", "the input monitor on a person's own desktop (V2 C11, scout/computer/person.py)",
          "Escape pressed twice within person.ESC_SECONDS triggers the watcher at once (who: the person at the "
          "keyboard): the desktop turn lets go and the run ends stopped at its next check"),
)
CHECK_NAMES = tuple(c.name for c in CHECKS)


class Watcher:
    """One run's view of its stop file. `started` is the run's start (run.json's `written`, else now): a request
    written before it is stale. `check(where)` is cheap (a stat; the file is read only when it changed) and returns
    the request, or None. Callbacks added with `on_stop` are called once, on the first request seen (a desktop
    turn's Executor.stop)."""

    def __init__(self, folder: Path, *, started: float | None = None, run: dict | None = None):
        self.folder = folder
        self.run = run or {}
        self.started = started if started is not None else time.time()
        self.request: Request | None = None
        self.where: str | None = None
        self.event = threading.Event()
        self._seen: tuple[float, int] | None = None
        self._callbacks: list[Callable[[Request], Any]] = []
        self._lock = threading.Lock()

    @classmethod
    def for_run(cls, folder: Path) -> "Watcher":
        """The watcher of the run in this process: its start is the run.json this process wrote, else now."""
        info = liveness.read(folder)
        if info and info.get("pid") == os.getpid() and info.get("host") == liveness.host() \
                and _number(info.get("written")):
            return cls(folder, started=float(info["written"]), run=info)
        return cls(folder)

    def clear_stale(self) -> None:
        """Remove a stop file written before this run started (an earlier run's)."""
        req, mtime = read(self.folder)
        if mtime is None:
            return
        at = req.at if req is not None else mtime
        if at < self.started:
            try:
                (self.folder / FILE).unlink()
            except OSError:
                pass

    def _for_this_run(self, req: Request | None, mtime: float) -> Request | None:
        if req is None:                         # unreadable: a request only when written after the run started
            return Request(who="unknown", at=mtime, reason=UNREADABLE) if mtime >= self.started else None
        if req.at < self.started:
            return None
        if req.run_pid is not None and self.run.get("pid") is not None and req.run_pid != self.run.get("pid"):
            return None
        if req.run_started and self.run.get("started") and \
                " ".join(req.run_started.split()) != " ".join(str(self.run["started"]).split()):
            return None
        return req

    def check(self, where: str) -> Request | None:
        if where not in CHECK_NAMES:
            raise ValueError(f"unknown stop check {where!r}: add it to stop.CHECKS")
        if self.request is not None:
            return self.request
        try:
            st = (self.folder / FILE).stat()
        except OSError:
            return None
        key = (st.st_mtime, st.st_size)
        if key == self._seen:
            return None
        self._seen = key
        req, mtime = read(self.folder)
        if mtime is None:
            return None
        found = self._for_this_run(req, mtime)
        if found is not None:
            self.trigger(found, where)
        return self.request

    def trigger(self, req: Request, where: str) -> None:
        with self._lock:
            if self.request is not None:
                return
            self.request, self.where = req, where
            callbacks = list(self._callbacks)
        self.event.set()
        for cb in callbacks:
            try:
                cb(req)
            except Exception:  # noqa: BLE001 - a callback never keeps the stop from happening
                pass

    def on_stop(self, cb: Callable[[Request], Any]) -> None:
        with self._lock:
            self._callbacks.append(cb)
            done = self.request
        if done is not None:
            try:
                cb(done)
            except Exception:  # noqa: BLE001
                pass

    def wait(self, seconds: float, where: str) -> Request | None:
        """Wait up to `seconds`, looking at the stop file every POLL_SECONDS; the request if one came."""
        end = time.monotonic() + max(0.0, seconds)
        while True:
            req = self.check(where)
            if req is not None:
                return req
            left = end - time.monotonic()
            if left <= 0:
                return None
            self.event.wait(min(POLL_SECONDS, left))

    def consume(self) -> None:
        """The run handled the request: the file goes (the record keeps what it said)."""
        try:
            (self.folder / FILE).unlink()
        except OSError:
            pass


# -- SIGTERM: the grace period's fallback ---------------------------------------------------------------------------

def terminate_handler(folder: Path) -> Callable[[int, Any], None]:
    """A SIGTERM handler for a run: the first SIGTERM raises Stopped (the run ends cleanly, as for the file); later
    ones while it ends are ignored. Who: the stop file's, when there is one for this run."""
    fired: list[bool] = []

    def handle(signum: int, frame: Any) -> None:
        if fired:
            return
        fired.append(True)
        req, _ = read(folder)
        reason = f"SIGTERM after the grace period ({req.reason})" if req else "SIGTERM"
        raise Stopped(Request(who=req.who if req else "a signal (SIGTERM)", at=round(time.time(), 3),
                              reason=reason[:500]), "signal")

    return handle


class terminate_as_stop:
    """Context manager: SIGTERM ends the run as a stop while the block runs (main thread only; elsewhere a no-op)."""

    def __init__(self, folder: Path):
        self.folder = folder
        self.old: Any = None
        self.installed = False

    def __enter__(self) -> "terminate_as_stop":
        if threading.current_thread() is threading.main_thread():
            self.old = signal.signal(signal.SIGTERM, terminate_handler(self.folder))
            self.installed = True
        return self

    def __exit__(self, *exc: Any) -> None:
        if self.installed:
            signal.signal(signal.SIGTERM, self.old if self.old is not None else signal.SIG_DFL)


# -- `scout stop <id>` ----------------------------------------------------------------------------------------------

@dataclass
class Outcome:
    stopped: bool               # the run ended
    signalled: bool             # SIGTERM was sent
    lines: list[str]


def _same_run(info: dict) -> bool:
    """The process of run.json is still the one that wrote it (pid and start time, Q3)."""
    return liveness.alive(info) is True and bool(info.get("started"))


def same_run(info: dict | None, expect: dict) -> bool:
    """run.json names the run `expect` describes: every key `expect` gives (a pid, a start time; V2 N7's jobs pass
    what jobs.run_identity copies) is the same, whitespace in text aside."""
    if not info:
        return False

    def norm(v: Any) -> Any:
        return " ".join(v.split()) if isinstance(v, str) else v
    return all(norm(info.get(k)) == norm(v) for k, v in expect.items())


def request_stop(rec: Any, *, reason: str | None = None, who_: str | None = None, grace: float = GRACE_SECONDS,
                 wait: bool = True, say: Callable[[str], Any] = lambda line: None,
                 sleep: Callable[[float], Any] = time.sleep, kill: Callable[[int, int], Any] = os.kill,
                 expect: dict | None = None) -> Outcome:
    """Ask the live run of `rec` to stop; StopError when there is none here. Waits up to `grace` for it to end, then
    sends SIGTERM to that exact process (checked again just before) and waits as long again. `expect` (a job's
    stop): the run it is for; a run.json that names another run is refused, and the request written names the run
    expected, so a run started since never takes it."""
    info = liveness.read(rec.dir)
    if expect is not None and not same_run(info, expect):
        raise StopError(f"task {rec.id}: the run to stop (pid {expect.get('pid')}) is no longer the task's run; "
                        "another run is not stopped")
    kind, detail = liveness.classify(rec)
    if kind == liveness.UNKNOWN:
        raise StopError(f"task {rec.id} runs on another host ({(info or {}).get('host')}): stop it there with "
                        f"`python -m scout stop {rec.id}`")
    if kind != liveness.LIVE or info is None:
        extra = (f"; `python -m scout status {rec.id} --fix` corrects the record" if kind in
                 (liveness.DIED_ON_LAUNCH, liveness.DIED_MID_STEP) else "")
        raise StopError(f"task {rec.id} is not running: {kind} ({detail}){extra}")
    req = write(rec.dir, who=who_ or who(), reason=reason or DEFAULT_REASON, run=info)
    say(f"Asked task {rec.id} to stop (pid {info.get('pid')}); it stops at its next check.")
    if not wait:
        return Outcome(False, False, [])

    def ended() -> bool:
        now = liveness.read(rec.dir)
        if now is None or now.get("pid") != info.get("pid") or now.get("started") != info.get("started"):
            return True                         # run.json removed (or another run's now): this run has ended
        return not _same_run(info)

    def wait_up_to(seconds: float) -> bool:
        end = time.monotonic() + max(0.0, seconds)
        while True:
            if ended():
                return True
            if time.monotonic() >= end:
                return False
            sleep(min(CLI_POLL_SECONDS, max(0.0, end - time.monotonic())))

    if wait_up_to(grace):
        say(f"Task {rec.id} stopped.")
        return Outcome(True, False, [])
    if not _same_run(info):                     # it ended just now, or its pid is another process's now
        say(f"Task {rec.id} stopped.")
        return Outcome(True, False, [])
    say(f"Task {rec.id} did not stop within {grace:g} s: sending SIGTERM to pid {info['pid']} (the run ends as "
        "stopped, the same way).")
    try:
        kill(int(info["pid"]), signal.SIGTERM)
    except ProcessLookupError:
        say(f"Task {rec.id} stopped.")
        return Outcome(True, False, [])
    except OSError as e:
        raise StopError(f"could not send SIGTERM to pid {info['pid']}: {e}") from None
    if wait_up_to(grace):
        say(f"Task {rec.id} stopped (after SIGTERM).")
        return Outcome(True, True, [])
    say(f"Task {rec.id} still runs after SIGTERM; see `python -m scout status {rec.id}`.")
    return Outcome(False, True, [])
