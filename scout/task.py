"""The task record: everything Scout knows about one task, saved after every step.

A task can be paused (at an approval gate, or by the human) and resumed later
from its record. Layout under SCOUT_TASKS_DIR (default ./tasks, git-ignored):

    tasks/<task id>/task.json      this record
    tasks/<task id>/downloads/     files fetched for the task, before they go to the library
    tasks/<task id>/scratch/       temporary files of the task's tools (Q4): never the system temp folder
"""

from __future__ import annotations

import fcntl
import itertools
import json
import os
import secrets
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, ClassVar, Iterator

from dotenv import load_dotenv

from .config import ROOT

STATUSES = ("running", "paused", "done", "partial", "failed", "needs_human", "waiting", "stopped")
# partial: budget ran out or parts could not be done; the report says which. waiting: the model was
# unreachable; `scout resume <id>` continues where it stopped. stopped (C10): ended from outside by `scout stop <id>`;
# not finished: `scout resume <id>` continues it.
PAUSE_REASONS = ("model-timeout", "handoff", "step-cap", "wall", "approval", "session-end", "stopped", "route-down",
                 "no-progress")
# Q2: why a task stopped short of finishing. model-timeout: the model did not answer (status waiting); handoff: a
# person must act (needs_human); step-cap / wall: the step or time budget ran out (partial or failed, with an honest
# report); approval: stopped while an action waited at the approval gate (paused); session-end: a campaign session's
# time box ended (paused); stopped: `scout stop <id>` ended the run (status stopped; `state["stopped"]` says who, when
# and why); route-down (V2 N1): no route the task lists could be used (Tor alone: Tor is down; status waiting; resume
# when it is back, never on another route); no-progress (V2 N12): the no-progress guard asked for the finish because
# the last steps found nothing new, and the report says a part is short (status partial; scout/progress.py). None
# while running and after a normal finish.


_TMP_COUNTER = itertools.count(1)
LOCK_FILE = ".task.lock"


@contextmanager
def task_lock(folder: Path) -> Iterator[None]:
    """S6: an advisory lock on one task (`<task dir>/.task.lock`, fcntl.flock), held by whoever checks or changes
    the task's record from outside its run (`scout handoffs`, `scout resume`'s hand-off check). Blocks until free.
    Advisory: a run does not take it; it is kept out by the liveness check made inside the lock."""
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / LOCK_FILE, "a+") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def tasks_dir() -> Path:
    if os.environ.get("PYTEST_CURRENT_TEST") and not os.getenv("SCOUT_TASKS_DIR"):
        raise RuntimeError("SCOUT_TASKS_DIR is not set in a test: tests never write into the checkout's own folder "
                           "(tests/conftest.py sets it to a temporary folder)")
    load_dotenv(ROOT / ".env", override=False)
    return Path(os.getenv("SCOUT_TASKS_DIR") or ROOT / "tasks").expanduser()


def new_task_id(objective: str) -> str:
    words = "".join(c if c.isalnum() else " " for c in objective.lower()).split()
    slug = "-".join(w for w in words if w.isascii())[:32].strip("-") or "task"
    return f"{time.strftime('%Y%m%d-%H%M%S')}-{slug}-{secrets.token_hex(2)}"


@dataclass
class Step:
    n: int
    tool: str
    args: dict
    ok: bool
    summary: str                   # what the tool returned, shortened
    seconds: float = 0.0
    at: float = field(default_factory=time.time)
    call_id: str | None = None     # the model's tool-call id: lets a resumed task tell which calls ran (R5)


@dataclass
class TaskRecord:
    id: str
    objective: str
    routes: list[str] | None = None    # V2 N1: the routes the task may use, in order (scout/routes.py); fixed per
                                       # task; None: not decided yet. An older record's `tor` loads as tor / direct.
    status: str = "running"
    plan: list[str] = field(default_factory=list)
    steps: list[Step] = field(default_factory=list)
    files: list[str] = field(default_factory=list)       # library items this task saved (paths to their .md)
    failures: list[str] = field(default_factory=list)    # what did not work, so it is not retried blindly
    pending_approval: str | None = None                  # the action waiting at a gate
    approvals: str | None = None                         # who approves (ask/auto/deny), fixed when the task starts
    slot: str | None = None                              # V2 S1: the site profile picked with --slot (fixed per task)
    vpn_region: str | None = None                        # V2 N2: the vpn route's region (scout/vpn.py REGION_RULES),
                                                         # fixed when the route first opens; None: not chosen yet
    desktop: str | None = None                           # V2 C11: vm (the VM's disposable one) or local (the person's
                                                         # own, --desktop local); fixed per task; None: vm
    app: str | None = None                               # V2 C11: the app a local desktop is bound to (--app)
    pause_reason: str | None = None                      # Q2: one of PAUSE_REASONS when the task stopped short
    denial_hints: list[dict] = field(default_factory=list)   # Q8: what safety gates refused (scout/hints.py)
    handoffs: list[dict] = field(default_factory=list)       # S6: hand-offs to a person (scout/handoffs.py)
    leads: list[dict] = field(default_factory=list)          # V2 N4: what the task wanted and did not get yet, why,
                                                             # and when to retry (scout/leads.py)
    targets: list[dict] = field(default_factory=list)        # V2 N6: the target list (`run --targets`), each target
                                                             # one outcome in the report (scout/targets.py)
    route_verdicts: list[dict] = field(default_factory=list)  # N1: per host and route, worked or failed, with the
                                                              # evidence and a time limit (routes.Verdicts)
    report: str = ""
    messages: list[dict] = field(default_factory=list)   # model conversation, for resuming
    state: dict = field(default_factory=dict)            # loop bookkeeping (call counts, challenges), survives resume
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)
    # Q4: called with (record, step) after each logged step (the CLI's --log). Not a field: never saved.
    on_step: ClassVar[Callable[[Any, Step], None] | None] = None

    # -- the Tor choice, read from the routes (V2 N1) ---------------------------------------------------------
    @property
    def tor(self) -> bool | None:
        """Whether the task's browser goes through Tor (its browser route, scout/routes.py), as every gate that
        asked "Tor on?" before V2 N1 reads it. None: no routes chosen. With no browser route, True unless the task
        lists direct (the stricter reading: nothing that can only go directly is used)."""
        if self.routes is None:
            return None
        from .routes import DIRECT, TOR, browser_route
        route = browser_route(self)
        return route == TOR if route else DIRECT not in self.routes

    @tor.setter
    def tor(self, value: bool | None) -> None:
        """The old Tor answer as routes: True = tor, False = direct, None = not decided."""
        self.routes = None if value is None else (["tor"] if value else ["direct"])

    # -- paths ---------------------------------------------------------------
    @property
    def dir(self) -> Path:
        return tasks_dir() / self.id

    @property
    def downloads(self) -> Path:
        d = self.dir / "downloads"
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def scratch(self) -> Path:
        """Q4: the task's own folder for temporary files (browser profiles, partial downloads)."""
        d = self.dir / "scratch"
        d.mkdir(parents=True, exist_ok=True)
        return d

    # -- lifecycle -------------------------------------------------------------
    @classmethod
    def create(cls, objective: str, tor: bool | None = None, routes: list[str] | None = None) -> "TaskRecord":
        rec = cls.new(objective, tor, routes)
        rec.save()
        return rec

    @classmethod
    def new(cls, objective: str, tor: bool | None = None, routes: list[str] | None = None) -> "TaskRecord":
        """Build a record in memory so callers can set all fixed choices before publishing it."""
        rec = cls(id=new_task_id(objective), objective=objective.strip(),
                  routes=list(routes) if routes is not None else None)
        if routes is None and tor is not None:
            rec.tor = tor
        return rec

    def log(self, tool: str, args: dict, ok: bool, summary: str, seconds: float = 0.0,
            call_id: str | None = None) -> Step:
        step = Step(n=len(self.steps) + 1, tool=tool, args=args, ok=ok, summary=summary[:500],
                    seconds=round(seconds, 2), call_id=call_id)
        self.steps.append(step)
        if not ok:
            self.failures.append(f"{tool}({json.dumps(args, ensure_ascii=False)[:200]}): {summary[:200]}")
        self.save()
        if self.on_step is not None:
            try:
                self.on_step(self, step)
            except Exception:  # noqa: BLE001 - a log line never fails a task
                pass
        return step

    def write_lock(self) -> threading.Lock:
        """Serialize a worker's state changes with snapshots. Release before calling save or freeze."""
        # Not a field (never saved). dict.setdefault is atomic, so two threads get the same lock.
        return self.__dict__.setdefault("_save_lock", threading.Lock())

    def save(self) -> None:
        with self.write_lock():                        # Q7: one writer at a time for this record object
            if self.__dict__.get("_frozen"):
                return                            # given up by its parent (a stalled part): it writes nothing more
            for refusal in (self.state.get("refusing_hosts") or {}).values():
                if isinstance(refusal, dict):
                    refusal.setdefault("at", self.updated)  # legacy observations keep their original age
            self.updated = time.time()
            # S3: the secrets sign_in used in this task never reach the file, nor stay in memory (scout/redact.py)
            # Free text only (scrub_record): never the id, the status, a key, a path or a tool name; incremental.
            from .tools.locations import migrate_state
            migrate_state(self.state)
            from .redact import of_record
            secrets = of_record(self)
            if secrets is not None:
                from .tools.locations import Refusals
                hosts = self.state.get("api_blocked") or {}
                for host in list(hosts):
                    if secrets.contains(host):
                        hosts[Refusals.hidden(host)] = hosts.pop(host)
                secrets.scrub_record(self)
            self.dir.mkdir(parents=True, exist_ok=True)
            # A temporary name of this writer's own (two processes or threads never share one), then atomic.
            tmp = self.dir / f"task.json.{os.getpid()}.{threading.get_ident()}.{next(_TMP_COUNTER)}.tmp"
            try:
                tmp.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=1))
                os.replace(tmp, self.dir / "task.json")   # atomic: a crash never leaves half a record
            finally:
                tmp.unlink(missing_ok=True)

    def freeze(self) -> None:
        """Q7: this record object writes nothing more. Waits for a save in progress, so the file on disk is whole
        and final for this object; whoever froze it may then load the record and write it from another object."""
        with self.write_lock():
            self.__dict__["_frozen"] = True

    @classmethod
    def load(cls, task_id: str) -> "TaskRecord":
        return cls.from_dict(json.loads((tasks_dir() / task_id / "task.json").read_text()))

    @classmethod
    def from_dict(cls, data: dict) -> "TaskRecord":
        """Decode a saved snapshot, including the version before route lists."""
        raw = data.copy()
        raw["steps"] = [Step(**s) for s in raw.get("steps", [])]
        tor = raw.pop("tor", None)                 # V2 N1: a record made before routes: its Tor choice
        rec = cls(**raw)
        from .tools.locations import migrate_state
        migrate_state(rec.state)
        if rec.routes is None and tor is not None:
            rec.tor = bool(tor)
        return rec

    @staticmethod
    def list_ids() -> list[str]:
        d = tasks_dir()
        return sorted(p.name for p in d.iterdir() if (p / "task.json").exists()) if d.exists() else []
