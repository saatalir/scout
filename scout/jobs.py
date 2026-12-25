"""V2 N7: the job supervisor. `python -m scout job start <run arguments…>`, `job list`, `job stop <job>`.

The improvement backlog's P0.6 and P0.10: a run must not depend on the shell (or the agent session) that launched
it, and a background job must not outlive what it was given. A job is a run (or a resume) that Scout starts
detached, in its own session (`start_new_session`), and watches:

- **Its record.** `$SCOUT_HOME/jobs/<job>.json` (never in the repository; locked, atomic, 0600): the command, the
  supervisor's pid and process start time (Q3: a reused pid is never taken for it), every attempt's pid, start time,
  exit and how it ended, the task the run made, the limits, the state. Its log: `$SCOUT_HOME/jobs/<job>.log`.
- **Its limits** (`LIMITS`, one table: the hard deadline, the cap on attempts, the backoff and its cap, the grace).
  A run that died before the deadline (`ENDINGS`: the record still says running, or an outage paused it) is started
  again as `resume <task> --unattended` (never a second new task), after a backoff that doubles up to its cap, until
  the attempts are used; each run is told the time left before the deadline (`run_limit_minutes`), so it writes its
  report before it. A run that ended done, failed, stopped, short (step-cap, wall) or waiting for a person is
  never started again: the job ends with it.
- **At the deadline**, and on `job stop`: the run is asked to stop through C10's stop file (scout/stop.py, the same
  clean stop as `scout stop`); after the grace, its whole process tree is killed (SIGTERM, then SIGKILL): every
  process seen under it while it ran (`Tree`: pid and start time, so a reused pid is never killed), its process
  group, and what is under it now.

Rule 18: a job is started only by the person's own `job start`. Scout never starts one: the agent has no tool for it,
a job's runs are marked (`JOB_ENV`) and `job start` inside one is refused, and a job's attempts are all within the
one job the person started.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

from . import liveness

JOB_ENV = "SCOUT_JOB"            # set in a job's supervisor and runs: the job id (a run notes its task; no job in a job)
FOLDER = "jobs"
POLL_SECONDS = 1.0               # how often the supervisor looks at its run, the stop flag and the deadline
KILL_WAIT_SECONDS = 5.0          # after SIGTERM to the tree, how long before SIGKILL
STOP_WAIT_SECONDS = 30.0         # `job stop`: after the tree is ended, how long it waits for the supervisor to finish
COMMANDS = ("run", "resume")     # what a job may run
PROGRAM = (sys.executable, "-m", "scout")   # what an attempt runs (a test gives its own: start(program=…))


class JobError(Exception):
    """A job command that cannot be done: the cause and what to do."""


# -- the limits -----------------------------------------------------------------------------------------------------

_DURATION = re.compile(r"^(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+(?:\.\d+)?)s)?$")
MAX_SECONDS = 7 * 24 * 3600


def parse_duration(text: str) -> float:
    """Seconds from '3h', '90m', '1h30m', '45s', '2d', or a bare number of seconds; ValueError with the form."""
    t = str(text or "").strip().lower()
    try:
        seconds = float(t) if re.fullmatch(r"\d+(?:\.\d+)?", t) else None
    except ValueError:
        seconds = None
    if seconds is None:
        m = _DURATION.match(t)
        if not t or not m or not any(m.groups()):
            raise ValueError(f"{text!r}: use a form like 3h, 90m, 1h30m or 45s")
        d, h, mi, s = m.groups()
        seconds = int(d or 0) * 86400 + int(h or 0) * 3600 + int(mi or 0) * 60 + float(s or 0)
    if not 0 < seconds <= MAX_SECONDS:
        raise ValueError(f"{text!r}: must be more than 0 and at most 7 days")
    return seconds


def _count(text: str) -> float:
    t = str(text or "").strip()
    if not t.isdigit() or not 1 <= int(t) <= 50:
        raise ValueError(f"{text!r}: a whole number from 1 to 50")
    return float(int(t))


def _grace(text: str) -> float:
    seconds = parse_duration(text)
    if seconds > 3600:
        raise ValueError(f"{text!r}: at most 1h")
    return seconds


@dataclass(frozen=True)
class Limit:
    name: str                       # the field in the job record's "limits"
    flag: str                       # the option of `job start`
    default: str
    parse: Callable[[str], float]   # ValueError with what is accepted
    meaning: str


LIMITS: tuple[Limit, ...] = (
    Limit("deadline", "--deadline", "3h", parse_duration,
          "the hard deadline, from the job's start: the run is stopped (C10's stop), then its whole process tree is "
          "killed; no attempt starts after it"),
    Limit("attempts", "--attempts", "3", _count, "at most this many runs, the first included"),
    Limit("backoff", "--backoff", "1m", parse_duration, "the wait before the second attempt; doubled for each next one"),
    Limit("backoff_cap", "--backoff-cap", "15m", parse_duration, "the longest wait between two attempts"),
    Limit("grace", "--grace", "60s", _grace,
          "at the deadline or on `job stop`: how long the run has to stop cleanly before its tree is killed"),
)
LIMIT_NAMES = tuple(x.name for x in LIMITS)


def limits_from(given: dict[str, str | None]) -> dict[str, float]:
    """The job's limits: each given value (by name) or the default, parsed; ValueError naming the flag."""
    out: dict[str, float] = {}
    for lim in LIMITS:
        raw = given.get(lim.name)
        try:
            out[lim.name] = lim.parse(lim.default if raw is None else raw)
        except ValueError as e:
            raise ValueError(f"{lim.flag} {e}") from None
    return out


# -- how a run ended: whether the job starts it again -----------------------------------------------------------------

@dataclass(frozen=True)
class Outcome:
    """What the supervisor knows when an attempt's process has ended."""
    exit: int | None                # the process's exit code (negative: the signal that ended it)
    status: str | None              # the task record's status (None: no task, or its record cannot be read)
    pause_reason: str | None
    live_elsewhere: bool = False    # another process runs the task now (a person resumed it by hand)


@dataclass(frozen=True)
class Ending:
    name: str
    meaning: str
    applies: Callable[[Outcome], bool]
    restart: bool                   # the job starts the run again (as a resume), within its limits
    state: str                      # the job's state when it does not


SHORT = ("step-cap", "wall", "session-end")
OUTAGES = ("model-timeout", "route-down")
PERSON = ("handoff", "approval")

ENDINGS: tuple[Ending, ...] = (
    Ending("bad-command", "the command was refused (exit 2: a bad argument or flag); running it again changes nothing",
           lambda o: o.exit == 2, False, "failed"),
    Ending("done", "the task is done", lambda o: o.status == "done", False, "done"),
    Ending("stopped", "the task was stopped (scout stop, job stop, or SIGTERM)", lambda o: o.status == "stopped",
           False, "stopped"),
    Ending("person", "the task waits for a person (a hand-off, an approval): never started again by a job",
           lambda o: o.status == "needs_human" or o.pause_reason in PERSON, False, "waiting-person"),
    Ending("live-elsewhere", "another process runs the task now", lambda o: o.live_elsewhere, False, "ended"),
    Ending("ended-short", "the task used its steps or its time (`python -m scout complete <task>` continues it)",
           lambda o: o.pause_reason in SHORT, False, "ended-short"),
    Ending("failed", "the task failed", lambda o: o.status == "failed", False, "failed"),
    Ending("outage", "the run paused for an outage (the model, every listed route): a later attempt may get through",
           lambda o: o.status == "waiting" and o.pause_reason in OUTAGES, True, "gave-up"),
    Ending("died", "the run died: its record still says running, or it made none (a crash, a kill, a failed start)",
           lambda o: o.status in (None, "running"), True, "gave-up"),
    Ending("other", "any other end (partial, paused): the job ends with it", lambda o: True, False, "ended"),
)
ENDING_NAMES = tuple(e.name for e in ENDINGS)


def judge(o: Outcome) -> Ending:
    return next(e for e in ENDINGS if e.applies(o))


ACTIVE = ("starting", "running", "backoff", "stopping")
STATES = {
    "starting": "the supervisor is starting",
    "running": "a run of the job is running",
    "backoff": "waiting before the next attempt",
    "stopping": "asked to stop (job stop or the deadline): the run is being ended",
    "done": "the task is done",
    "failed": "the task failed, or the command was refused",
    "stopped": "stopped by job stop, or the task was stopped",
    "deadline": "the deadline came: the run was stopped and its process tree killed",
    "gave-up": "every attempt was used, and the last run died or paused for an outage",
    "waiting-person": "the task waits for a person: do what it asked, then resume it",
    "ended-short": "the task used its steps or time: `python -m scout complete <task>` continues it",
    "ended": "the job ended with its run (see the reason)",
    "supervisor-gone": "the job's supervisor is no longer running (shown by job list; its record says it was active)",
}


# -- the record -----------------------------------------------------------------------------------------------------

def jobs_dir(create: bool = True) -> Path:
    from .config import scout_home
    folder = scout_home(create=create) / FOLDER
    if create and not folder.exists():
        folder.mkdir(parents=True, mode=0o700, exist_ok=True)
        os.chmod(folder, 0o700)
    return folder


def _path(job_id: str) -> Path:
    if not re.fullmatch(r"job-[0-9]{8}-[0-9]{6}-[0-9a-f]{4}", str(job_id or "")):
        raise JobError(f"{str(job_id)[:60]!r} is not a job id (like job-20261223-101500-ab12): see "
                       "`python -m scout job list`")
    return jobs_dir() / f"{job_id}.json"


def log_path(job_id: str) -> Path:
    return _path(job_id).with_suffix(".log")


def new_id() -> str:
    return time.strftime("job-%Y%m%d-%H%M%S-") + secrets.token_hex(2)


@contextmanager
def _locked(job_id: str) -> Iterator[None]:
    lock = _path(job_id).with_suffix(".lock")
    with open(lock, "a+") as f:
        os.chmod(lock, 0o600)
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def load(job_id: str) -> dict:
    path = _path(job_id)
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        raise JobError(f"no job {job_id} in {jobs_dir()}: see `python -m scout job list`") from None
    except (OSError, json.JSONDecodeError) as e:
        raise JobError(f"job {job_id}: its record {path} cannot be read ({e})") from None
    if not isinstance(data, dict):
        raise JobError(f"job {job_id}: its record {path} is not a JSON object")
    return data


def _write(job: dict) -> None:
    path = _path(job["id"])
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(job, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def update(job_id: str, change: Callable[[dict], Any]) -> dict:
    """Read the record, change it, write it back, under the job's lock; returns the record as written."""
    with _locked(job_id):
        job = load(job_id)
        change(job)
        _write(job)
        return job


def list_ids() -> list[str]:
    try:
        return sorted(p.stem for p in jobs_dir().glob("job-*.json"))
    except OSError:
        return []


def note_task(task_id: str) -> None:
    """In a job's run (JOB_ENV set): the task the run made, so the job resumes it and never makes a second one."""
    job_id = os.environ.get(JOB_ENV, "")
    if not job_id:
        return
    try:
        update(job_id, lambda j: j.__setitem__("task", j.get("task") or task_id))
    except (JobError, OSError):
        pass                            # a run never fails for its job's record


def _say(job_id: str, line: str) -> None:
    """One line in the job's log (the supervisor's own lines are marked)."""
    try:
        with open(log_path(job_id), "a") as f:
            f.write(f"[job {time.strftime('%Y-%m-%d %H:%M:%S')}] {line}\n")
    except OSError:
        pass


# -- process trees ----------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Proc:
    pid: int
    ppid: int
    pgid: int
    started: str


def snapshot() -> dict[int, Proc]:
    """Every process of this machine: pid, parent, process group and start time (one `ps`, as Q3 reads it)."""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,pgid=,lstart="], capture_output=True, text=True,
                             timeout=15, env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
    except (OSError, subprocess.SubprocessError):
        return {}
    procs: dict[int, Proc] = {}
    for line in out.stdout.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        try:
            pid, ppid, pgid = int(parts[0]), int(parts[1]), int(parts[2])
        except ValueError:
            continue
        procs[pid] = Proc(pid, ppid, pgid, " ".join(parts[3:]))
    return procs


def under(root: int, procs: dict[int, Proc]) -> set[int]:
    """The root, everything below it by parent, and, when the root leads its own process group (an attempt is
    started in its own session), every process of that group. A root that does not lead its group never brings the
    group in: it would be its parent's (a shell's) and hold processes that are not the root's."""
    found = {root} if root in procs else set()
    if root in procs and procs[root].pgid == root and root > 1:
        found |= {p.pid for p in procs.values() if p.pgid == root}
    children: dict[int, list[int]] = {}
    for p in procs.values():
        children.setdefault(p.ppid, []).append(p.pid)
    todo = list(found)
    while todo:
        for c in children.get(todo.pop(), []):
            if c not in found:
                found.add(c)
                todo.append(c)
    return found


class Tree:
    """Every process seen under an attempt while it ran, by pid and start time: a process that left the tree (its
    parent ended, it made its own session) is still known, and a pid reused since is never taken for it."""

    def __init__(self, root: int, root_started: str | None, known: list | None = None):
        self.root, self.root_started = root, root_started
        self.seen: dict[int, str] = {}
        for item in known or []:
            if isinstance(item, (list, tuple)) and len(item) == 2 and isinstance(item[0], int) and item[0] > 1:
                self.seen[item[0]] = str(item[1])

    def look(self, procs: dict[int, Proc] | None = None) -> bool:
        """Add what is under the root now; True when something new was seen."""
        procs = snapshot() if procs is None else procs
        root = procs.get(self.root)
        if root is None or (self.root_started and root.started != self.root_started):
            ids: set[int] = set()
        else:
            ids = under(self.root, procs)
        new = False
        for pid in ids:
            if pid > 1 and pid not in self.seen:
                self.seen[pid] = procs[pid].started
                new = True
        return new

    def look_group(self, procs: dict[int, Proc] | None = None) -> bool:
        """Right after the root ended (its exit was just read): every process still in the root's own process group
        (an attempt leads its group). A pid is never reused while a group of that id has members, so these are the
        root's, also when no look saw them while it ran. True when something new was seen."""
        procs = snapshot() if procs is None else procs
        if self.root in procs or self.root <= 1:
            return False                    # the root is still there (or not one that leads a group): look() decides
        new = False
        for p in procs.values():
            if p.pgid == self.root and p.pid > 1 and p.pid not in self.seen:
                self.seen[p.pid] = p.started
                new = True
        return new

    def items(self) -> list[list]:
        return [[pid, started] for pid, started in sorted(self.seen.items())]

    def alive(self, procs: dict[int, Proc] | None = None) -> list[int]:
        """The pids of the tree still running as the processes seen (same start time)."""
        procs = snapshot() if procs is None else procs
        return [pid for pid, started in self.seen.items() if pid in procs and procs[pid].started == started]

    def kill(self, *, wait: float = KILL_WAIT_SECONDS, sleep: Callable[[float], Any] = time.sleep) -> list[int]:
        """SIGTERM to every process of the tree (and what is under the root now), SIGKILL to what is left after
        `wait`. Never this process or its ancestors, never pid 1. Returns the pids that were signalled."""
        mine = set(liveness_ancestors())
        procs = snapshot()
        self.look(procs)
        targets = [p for p in self.alive(procs) if p not in mine and p > 1]
        for pid in targets:
            _signal(pid, signal.SIGTERM)
        end = time.monotonic() + max(0.0, wait)
        while time.monotonic() < end:
            left = [p for p in self.alive() if p in targets]
            if not left:
                break
            sleep(min(0.1, max(0.0, end - time.monotonic())))
        for pid in [p for p in self.alive() if p in targets]:
            _signal(pid, signal.SIGKILL)
        return targets


def _signal(pid: int, sig: int) -> None:
    try:
        os.kill(pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def liveness_ancestors() -> list[int]:
    """This process and its ancestors: never killed with a tree."""
    procs = snapshot()
    out, pid = [], os.getpid()
    while pid > 1 and pid not in out:
        out.append(pid)
        pid = procs[pid].ppid if pid in procs else 1
    return out


def _alive(pid: Any, started: Any) -> bool:
    """The process with this pid is the one recorded (Q3: the start time must match)."""
    if not liveness._is_pid(pid):
        return False
    return liveness.alive({"pid": pid, "started": started, "host": liveness.host()}) is True


# -- starting a job -------------------------------------------------------------------------------------------------

def start(command: list[str], limits: dict[str, float], *, program: list[str] | None = None,
          cwd: str | None = None, env: dict[str, str] | None = None, poll: float = POLL_SECONDS,
          kill_wait: float = KILL_WAIT_SECONDS) -> dict:
    """Make the job's record and start its supervisor detached, in its own session; returns the record. The
    command is checked by the caller (cli: it parses like `run`/`resume`)."""
    if os.environ.get(JOB_ENV):
        raise JobError("a job never starts a job (AGENTS.md rule 18): run `python -m scout job start` yourself, "
                       "from your own shell")
    if not command or command[0] not in COMMANDS:
        raise JobError(f"a job runs {' or '.join(COMMANDS)}: give `job start [limits] run \"objective\" …` or "
                       "`job start [limits] resume <task> …`")
    missing = [n for n in LIMIT_NAMES if n not in limits]
    if missing:
        raise JobError(f"the job's limits lack {', '.join(missing)}")
    job_id = new_id()
    now = time.time()
    job = {"id": job_id, "command": list(command), "program": list(program or PROGRAM),
           "cwd": cwd or os.getcwd(), "created": round(now, 3), "deadline_at": round(now + limits["deadline"], 3),
           "limits": dict(limits), "state": "starting", "reason": "", "task": None,
           "supervisor": None, "attempts": [], "stop": None, "next_at": None, "host": liveness.host(),
           "poll": poll, "kill_wait": kill_wait}
    if command[0] == "resume":         # the task as the command line reads it (an option may come first)
        from . import cli
        try:
            job["task"] = cli.parse_args(list(command)).task_id
        except SystemExit:
            raise JobError(f"the job's command is not valid: `python -m scout {' '.join(command)}`") from None
    path = _path(job_id)
    with _locked(job_id):
        _write(job)
    log = open(path.with_suffix(".log"), "a")
    os.chmod(log.name, 0o600)
    from .config import ROOT
    child_env = {**os.environ, **(env or {}), JOB_ENV: job_id}
    child_env["PYTHONPATH"] = os.pathsep.join(p for p in (str(ROOT), child_env.get("PYTHONPATH", "")) if p)
    try:
        proc = subprocess.Popen([sys.executable, "-m", "scout", "job", "_supervise", job_id], cwd=job["cwd"],
                                env=child_env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                start_new_session=True, close_fds=True)
    except OSError as e:
        update(job_id, lambda j: j.update(state="failed", reason=f"the supervisor could not start: {e}"))
        raise JobError(f"job {job_id}: the supervisor could not start: {e}") from None
    finally:
        log.close()
    started = liveness.process_start(proc.pid)
    update(job_id, lambda j: j.__setitem__("supervisor", j.get("supervisor") or
                                           {"pid": proc.pid, "started": started, "host": liveness.host()}))
    return load(job_id)


# -- the supervisor -------------------------------------------------------------------------------------------------

class _Terminated(BaseException):
    """SIGTERM to the supervisor: it ends its run as for `job stop`."""


# what a restart carries over from the job's command: (argparse dest, option); the rest is fixed per task
CARRIED = (("max_steps", "--max-steps"), ("where", "--where"), ("log", "--log"), ("rigor", "--rigor"),
           ("task_minutes", "--task-minutes"), ("session", "--session"),
           # the values fixed per task, as the job's command gave them (`job start` writes a new task's approval
           # mode into it): equal to the record they are a note; a record whose first run was interrupted before it
           # stored them takes these, never the environment's (finding N7-1)
           ("approvals", "--approvals"), ("slot", "--slot"), ("desktop", "--desktop"))


def resume_argv(job: dict) -> list[str] | None:
    """A restart: `resume <task> --unattended` with the options CARRIED from the job's command; None when the job's
    run made no task (its own command again)."""
    task = job.get("task")
    if not task:
        return None
    from . import cli
    parsed = cli.parse_args(list(job["command"]))
    argv = ["resume", str(task), "--unattended"]
    for dest, flag in CARRIED:
        value = getattr(parsed, dest, None)
        if value is not None and value is not False:
            argv += [flag, str(value)]
    return argv


def run_limit_minutes() -> float | None:
    """In a job's run (JOB_ENV set): the minutes left before the job's deadline, less the grace and the kill wait,
    so the run writes its report before the job ends it (the CLI passes it to the run as a hard limit: it bounds
    the run's own budget and its stretch, and never lengthens it); 0 when nothing is left. None outside a job, or
    when the job's record cannot be read."""
    job_id = os.environ.get(JOB_ENV, "")
    if not job_id:
        return None
    try:
        job = load(job_id)
        left = float(job["deadline_at"]) - time.time() - float(job["limits"]["grace"]) \
            - float(job.get("kill_wait") or KILL_WAIT_SECONDS)
    except (JobError, KeyError, TypeError, ValueError, OSError):
        return None
    return max(0.0, left) / 60          # never more than is left (no floor: a floor would pass the deadline)


def outcome_of(job: dict, exit_code: int | None, pid: int) -> Outcome:
    from .task import TaskRecord
    task = job.get("task")
    if not task:
        return Outcome(exit_code, None, None)
    try:
        rec = TaskRecord.load(task)
    except Exception:  # noqa: BLE001 - no record (yet): the run made none
        return Outcome(exit_code, None, None)
    info = liveness.read(rec.dir)
    elsewhere = bool(info and info.get("pid") != pid and liveness.alive(info) is not False)
    return Outcome(exit_code, rec.status, rec.pause_reason, live_elsewhere=elsewhere)


class Supervisor:
    """One job's supervisor, in its own session: runs the attempts within the limits (see the module's text)."""

    def __init__(self, job_id: str, *, poll: float = POLL_SECONDS, sleep: Callable[[float], Any] = time.sleep):
        self.id, self.poll, self.sleep = job_id, poll, sleep
        self.proc: subprocess.Popen | None = None
        self.tree: Tree | None = None
        self.terminated = False

    def say(self, line: str) -> None:
        _say(self.id, line)

    def job(self) -> dict:
        return load(self.id)

    def set(self, **values: Any) -> dict:
        return update(self.id, lambda j: j.update(values))

    def finish(self, state: str, reason: str) -> dict:
        self.say(f"{state}: {reason}")
        return self.set(state=state, reason=reason, next_at=None)

    def stop_asked(self) -> dict | None:
        return self.job().get("stop")

    def run(self) -> dict:
        old = signal.signal(signal.SIGTERM, self._on_term) if threading.current_thread() is threading.main_thread() \
            else None
        try:
            me = {"pid": os.getpid(), "started": liveness.own_start(), "host": liveness.host()}
            self.set(supervisor=me, state="running")
            return self._loop()
        except _Terminated:
            self._end_attempt("the supervisor got SIGTERM", "a signal (SIGTERM) to the job's supervisor")
            return self.finish("stopped", "the supervisor got SIGTERM: the run was stopped and its tree killed")
        finally:
            if old is not None:
                signal.signal(signal.SIGTERM, old)

    def _on_term(self, signum: int, frame: Any) -> None:
        if not self.terminated:
            self.terminated = True
            raise _Terminated()

    def _loop(self) -> dict:
        while True:
            job = self.job()
            limits = job["limits"]
            if job.get("stop"):
                return self.finish("stopped", f"job stop by {job['stop'].get('who')}: {job['stop'].get('reason')}")
            left = job["deadline_at"] - time.time()
            if left <= 0:
                return self.finish("deadline", "the deadline came before the next attempt")
            n = len(job["attempts"]) + 1
            if n > limits["attempts"]:
                last = (job["attempts"][-1] if job["attempts"] else {}).get("ending") or "?"
                return self.finish("gave-up", f"{int(limits['attempts'])} attempt(s) used; the last ended: {last}")
            argv = job["command"] if n == 1 else (resume_argv(job) or job["command"])
            ending = self._attempt(n, list(argv))
            if ending is None:                       # ended by the deadline or job stop
                job = self.job()
                if job.get("stop"):
                    return self.finish("stopped", f"job stop by {job['stop'].get('who')}: the run was stopped and "
                                                  "its process tree killed")
                return self.finish("deadline", "the deadline came: the run was stopped (C10) and its process tree "
                                               "killed")
            if not ending.restart:
                return self.finish(ending.state, f"attempt {n}: {ending.name}: {ending.meaning}")
            if n >= limits["attempts"]:
                return self.finish("gave-up", f"{int(limits['attempts'])} attempt(s) used; the last ended: "
                                              f"{ending.name} ({ending.meaning})")
            wait = min(limits["backoff"] * 2 ** (n - 1), limits["backoff_cap"])
            job = self.job()
            if time.time() + wait >= job["deadline_at"]:
                return self.finish("deadline", f"attempt {n} ended ({ending.name}); the next one would start after "
                                               "the deadline")
            self.say(f"attempt {n} ended ({ending.name}); the next one in {wait:.0f} s")
            self.set(state="backoff", next_at=round(time.time() + wait, 3))
            end = time.monotonic() + wait
            while time.monotonic() < end:
                if self.stop_asked():
                    break
                self.sleep(min(self.poll, max(0.0, end - time.monotonic())))
            self.set(state="running", next_at=None)

    def _attempt(self, n: int, argv: list[str]) -> Ending | None:
        job = self.job()
        env = {**os.environ, JOB_ENV: self.id}
        from .config import ROOT
        env["PYTHONPATH"] = os.pathsep.join(p for p in (str(ROOT), env.get("PYTHONPATH", "")) if p)
        self.say(f"attempt {n}: {' '.join(argv)}")
        with open(log_path(self.id), "a") as log:
            self.proc = subprocess.Popen([*job["program"], *argv], cwd=job.get("cwd") or None, env=env,
                                         stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                         start_new_session=True, close_fds=True)
        started = liveness.process_start(self.proc.pid)
        self.tree = Tree(self.proc.pid, started)
        self.tree.look()
        entry = {"n": n, "argv": argv, "pid": self.proc.pid, "started": started, "at": round(time.time(), 3),
                 "ended_at": None, "exit": None, "ending": None, "tree": self.tree.items()}
        update(self.id, lambda j: j["attempts"].append(entry))
        ended_by_us = False
        while True:
            code = self.proc.poll()
            if code is not None:
                break
            if self.tree.look():
                items = self.tree.items()
                update(self.id, lambda j: j["attempts"][-1].__setitem__("tree", items))
            job = self.job()
            if job.get("stop"):
                self._end_attempt(f"job stop by {job['stop'].get('who')}: {job['stop'].get('reason')}",
                                  job["stop"].get("who") or "job stop")
                ended_by_us = True
                break
            if time.time() >= job["deadline_at"]:
                self.set(state="stopping")
                self._end_attempt("the job's deadline", f"the job supervisor ({self.id})")
                ended_by_us = True
                break
            self.sleep(self.poll)
        code = self.proc.wait()
        job = self.job()
        ending = None if ended_by_us else judge(outcome_of(job, code, self.proc.pid))
        if ending is not None and ending.restart:
            self._clean_up(n, ending.name)   # a killed retry can leave the preceding outage in task.json

        def done(j: dict) -> None:
            j["attempts"][-1].update(ended_at=round(time.time(), 3), exit=code,
                                     ending=ending.name if ending else "ended by the job", tree=self.tree.items())
        update(self.id, done)
        self.say(f"attempt {n} exited with {code}" + (f": {ending.name}" if ending else ""))
        return ending

    def _clean_up(self, n: int, reason: str) -> None:
        """A restartable attempt: whatever is left of its tree (seen under it while it ran, or still in its process
        group) is ended before the job starts it again or ends (finding N7-4)."""
        if self.tree is None:
            return
        procs = snapshot()
        self.tree.look_group(procs)
        if not self.tree.alive(procs):
            return
        killed = self.tree.kill(wait=float(self.job().get("kill_wait") or KILL_WAIT_SECONDS))
        if killed:
            self.say(f"attempt {n} {reason}; ended what was left of its process tree: {len(killed)} process(es)")

    def _end_attempt(self, reason: str, who: str) -> None:
        """C10's stop for the run, then its whole process tree killed (at the deadline, on job stop)."""
        if self.proc is None or self.tree is None:
            return
        job = self.job()
        end_run(job, job["attempts"][-1] if job["attempts"] else None, reason=reason, who=who,
                grace=job["limits"]["grace"], tree=self.tree, proc=self.proc, say=self.say)


# What names a run in run.json, for a stop request bound to it (finding N7-5): C10's own `run_id` (a fresh id per
# run), the pid and the process start time (Q3). `run_identity` copies every key named here that run.json has, and
# `stop.request_stop(expect=)` compares every key it is given; the request it writes names that run_id.
RUN_IDENTITY = ("run_id", "pid", "started")


def run_identity(info: dict | None) -> dict | None:
    """The identity of the run a run.json names (the keys of RUN_IDENTITY it has); None without a pid."""
    if not info or not liveness._is_pid(info.get("pid")):
        return None
    return {k: info[k] for k in RUN_IDENTITY if info.get(k) is not None}


def attempt_run(info: dict | None, pid: Any, tree: Tree) -> dict | None:
    """The identity of the run in run.json when that run is the attempt's (its pid, or a process seen under it with
    the same start time); None when run.json names another run, or none."""
    ident = run_identity(info)
    if ident is None:
        return None
    rpid, rstarted = ident["pid"], " ".join(str(ident.get("started") or "").split())
    if rpid == pid or rpid in tree.seen:
        seen = tree.seen.get(rpid)
        if seen and rstarted and " ".join(str(seen).split()) != rstarted:
            return None                 # the pid was reused: another process's run
        return ident
    return None


def end_run(job: dict, attempt: dict | None, *, reason: str, who: str, grace: float, tree: Tree | None = None,
            proc: subprocess.Popen | None = None, say: Callable[[str], Any] = lambda line: None) -> None:
    """Ask the attempt's run to stop through C10's stop file (when its task is live in it), wait up to `grace` for
    the process to end, then kill its whole tree. Used by the supervisor and by `job stop` (idempotent)."""
    if attempt is None or foreign_host(job):
        return                          # another host's pids are never looked at here (finding N7-3)
    pid, started = attempt.get("pid"), attempt.get("started")
    tree = tree or Tree(pid, started, attempt.get("tree"))
    running = (lambda: proc.poll() is None) if proc is not None else (lambda: _alive(pid, started))
    task = job.get("task")
    if task and running():
        from . import stop
        from .task import TaskRecord
        try:
            rec = TaskRecord.load(task)
            expect = attempt_run(liveness.read(rec.dir), pid, tree)
            if expect is not None:      # bound to that run: a run started since (a person's resume) is never asked
                stop.request_stop(rec, reason=reason[:500], who_=who[:500], wait=False, expect=expect)
                say(f"asked task {task} to stop (C10): {reason}")
        except Exception as e:  # noqa: BLE001 - the tree is killed whatever happens here
            say(f"could not ask task {task} to stop ({type(e).__name__}: {e}); its tree is killed")
    end = time.monotonic() + max(0.0, grace)
    while running() and time.monotonic() < end:
        tree.look()
        time.sleep(0.1)
    killed = tree.kill(wait=float(job.get("kill_wait") or KILL_WAIT_SECONDS))
    if killed:
        say(f"killed the run's process tree: {len(killed)} process(es)")
    if proc is not None:
        try:
            proc.wait(timeout=KILL_WAIT_SECONDS)
        except subprocess.TimeoutExpired:
            pass


def supervise(job_id: str) -> int:
    """`job _supervise <job>`: the supervisor's own entry (started by `job start`, detached)."""
    job = load(job_id)
    job = Supervisor(job_id, poll=float(job.get("poll") or POLL_SECONDS)).run()
    return 0 if job.get("state") in ("done",) else 1


# -- job list, job stop ---------------------------------------------------------------------------------------------

def shown_state(job: dict) -> str:
    """The job's state; an active one whose supervisor is gone is `supervisor-gone`."""
    state = job.get("state") or "?"
    if state in ACTIVE:
        sup = job.get("supervisor") or {}
        if sup.get("host") and sup.get("host") != liveness.host():
            return state
        if state != "starting" and not _alive(sup.get("pid"), sup.get("started")):
            return "supervisor-gone"
        if state == "starting" and time.time() - float(job.get("created") or 0) > 60 and \
                not _alive(sup.get("pid"), sup.get("started")):
            return "supervisor-gone"
    return state


def rows() -> list[dict]:
    out = []
    for jid in list_ids():
        try:
            out.append(load(jid))
        except JobError:
            continue
    return out


def describe(job: dict) -> str:
    state = shown_state(job)
    lim = job.get("limits") or {}
    n = len(job.get("attempts") or [])
    left = float(job.get("deadline_at") or 0) - time.time()
    when = f"deadline in {left / 60:.0f} min" if state in ACTIVE and left > 0 else \
        time.strftime("created %Y-%m-%d %H:%M", time.localtime(float(job.get("created") or 0)))
    task = job.get("task") or "-"
    cmd = " ".join(job.get("command") or [])
    line = (f"{job.get('id')}  {state:<15} attempts {n}/{int(lim.get('attempts') or 0)}  task {task}  {when}  "
            f"{cmd[:60]}")
    if job.get("reason") and state not in ACTIVE:
        line += f"\n    {job['reason']}"
    if state == "supervisor-gone":
        line += f"\n    `python -m scout job stop {job.get('id')}` ends its run, if one is still live"
    return line


def foreign_host(job: dict) -> str | None:
    """The other host a job (or its supervisor) runs on, when it is not this one; None for this host's (an older
    record without a host is this host's)."""
    here = liveness.host()
    for h in (job.get("host"), (job.get("supervisor") or {}).get("host")):
        if h and h != here:
            return str(h)
    return None


def stop_job(job_id: str, *, reason: str, who: str, grace: float | None = None,
             say: Callable[[str], Any] = lambda line: None, wait: float = STOP_WAIT_SECONDS) -> dict:
    """`job stop`: no attempt starts again; the live run is stopped through C10 and its tree killed (here, whatever
    the supervisor does); then the supervisor finishes the job (or, gone or stuck, the record is written here)."""
    job = load(job_id)
    elsewhere = foreign_host(job)
    if elsewhere:                       # finding N7-3: its pids are another machine's; nothing here is touched
        raise JobError(f"job {job_id} runs on another host ({elsewhere}): stop it there with "
                       f"`python -m scout job stop {job_id}`")
    state = shown_state(job)
    if state not in ACTIVE and state != "supervisor-gone":
        raise JobError(f"job {job_id} is not active: {state} ({job.get('reason') or STATES.get(state, '')})")
    request = {"who": who, "at": round(time.time(), 3), "reason": reason}
    job = update(job_id, lambda j: j.__setitem__("stop", j.get("stop") or request))
    attempt = job["attempts"][-1] if job.get("attempts") else None
    if attempt is not None and attempt.get("ended_at") is None:
        g = job["limits"]["grace"] if grace is None else grace
        say(f"Asked job {job_id} to stop; its run has {g:g} s to stop cleanly, then its process tree is killed.")
        end_run(job, attempt, reason=reason, who=who, grace=g, say=lambda line: _say(job_id, line))
    else:
        say(f"Asked job {job_id} to stop; no run is live, so none starts again.")
    sup = job.get("supervisor") or {}
    end = time.monotonic() + wait
    while time.monotonic() < end:
        job = load(job_id)
        if job.get("state") not in ACTIVE:
            return job
        if not _alive(sup.get("pid"), sup.get("started")):
            break
        time.sleep(0.1)
    if _alive(sup.get("pid"), sup.get("started")):        # stuck: SIGTERM to that exact process (pid, start)
        _signal(int(sup["pid"]), signal.SIGTERM)
        end = time.monotonic() + wait
        while time.monotonic() < end and _alive(sup.get("pid"), sup.get("started")):
            time.sleep(0.1)
    job = load(job_id)
    if job.get("state") in ACTIVE:
        job = update(job_id, lambda j: j.update(state="stopped", reason=f"job stop by {who}: {reason}"
                                                " (the supervisor was gone; the run's tree was ended here)"))
    return job
