"""V2 N5: `python -m scout complete <id>`. A task that ended short (its step cap or its time budget) continues as a new
task that holds only what is missing: the targets without an outcome (N6: those not filed and not proven absent),
the open leads (N4), or, for a task without targets or leads, the parts its report marked not done. It carries the
denial hints (Q8: `hints.carry`) and the route log (`CARRIED_STATE`: the hosts that refused, so they are not asked
again), keeps the old task's values fixed per task (the Tor choice, the approval mode, the site profile, the desktop,
the rigor), and names what the old task filed so it is never fetched again. The two tasks name each other in their
records: `state["completes"]` in the new one, `state["completed_by"]` in the old one.

Then the new task runs as `resume` runs it (the same startup check, liveness, lock and gates); `--create-only`
makes the record and stops.
"""

from __future__ import annotations

import copy
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import hints
from . import leads as ledger
from . import targets as contract
from .library import read_front_matter
from .task import TaskRecord, task_lock


@dataclass(frozen=True)
class Completable:
    """A way a task ends short that `complete` continues (its pause reason, Q2)."""
    pause_reason: str
    meaning: str


COMPLETABLE: tuple[Completable, ...] = (
    Completable("step-cap", "the task used its steps (--max-steps)"),
    Completable("wall", "the task used its time budget"),
)

NOT_COMPLETABLE: dict[str, str] = {           # a status or pause reason -> what to do instead
    "done": "it is done: nothing is missing",
    "running": "it is running (or its run died): see `python -m scout status {id}`",
    "waiting": "it waits for the model server: `python -m scout resume {id}` continues it",
    "needs_human": "it waits for a person (a hand-off): `python -m scout handoffs {id}`, then resume it",
    "paused": "it is paused: `python -m scout resume {id}` continues it",
    "stopped": "it was stopped: `python -m scout resume {id}` continues it",
    "no-progress": ("its last steps found nothing new (V2 N12): the sources it found do not say more; start a new "
                    "task with a source to read, or rephrase what to look for"),
    "handoff": "it waits for a person (a hand-off): `python -m scout handoffs {id}`, then resume it",
    "model-timeout": "it waits for the model server: `python -m scout resume {id}` continues it",
}

# Parts of the old task's state the new one starts with: the route log. One entry per part (N1's route verdicts
# join here).
CARRIED_STATE: dict[str, str] = {
    "refusing_hosts": "F2: hosts that refused files in the task (not asked again after REFUSALS_BEFORE_SKIP)",
}
NOT_DONE = re.compile(r"\[(not done|partial)\]", re.I)
MAX_LINES = 20


class CompleteError(ValueError):
    """A task that `complete` cannot continue: why, and what to do instead."""


def _filed(rec: Any) -> list[str]:
    out = []
    for f in rec.files:
        try:
            m = read_front_matter(Path(f))
        except OSError:
            continue
        ident = m.get("doi") or m.get("arxiv") or m.get("source_url") or ""
        out.append(f"{m.get('title') or Path(f).stem}" + (f" ({ident})" if ident else ""))
    return out


def missing(old: Any) -> dict:
    """What `complete` carries: the targets with no outcome yet (not filed, not proven absent), the open leads,
    and (without either) the report's lines marked not done or partial."""
    ledger.refresh(old)
    outs = {o["target"]: o for o in contract.outcomes(old)}
    tgts = [t for t in old.targets if not (outs[t["id"]]["outcome"] == "filed"
                                           or outs[t["id"]].get("negative") == "absent")]
    open_leads = ledger.open_ones(old)
    lines = []
    if not old.targets:
        lines = [ln.strip(" -*\t") for ln in (old.report or "").splitlines() if NOT_DONE.search(ln)][:MAX_LINES]
    return {"targets": tgts, "leads": open_leads, "not_done": lines, "outcomes": outs}


def check(old: Any) -> None:
    """CompleteError unless `old` ended short in a way COMPLETABLE names, is not live and was not completed yet."""
    from . import liveness
    kind, detail = liveness.classify(old)
    if kind in (liveness.LIVE, liveness.UNKNOWN):
        raise CompleteError(f"task {old.id} cannot be completed now: {detail}")
    done = old.state.get("completed_by") or []
    if done:
        raise CompleteError(f"task {old.id} was already completed by task {done[-1]}: complete or resume that one "
                            f"(`python -m scout complete {done[-1]}`)")
    ok = {c.pause_reason for c in COMPLETABLE}
    if old.status not in ("partial", "failed") or old.pause_reason not in ok:
        why = NOT_COMPLETABLE.get(old.pause_reason or "") or NOT_COMPLETABLE.get(old.status) or (
            f"it ended {old.status} without running out of steps or time")
        raise CompleteError(f"task {old.id} did not end short ({old.status}"
                            + (f", {old.pause_reason}" if old.pause_reason else "") + f"): {why.format(id=old.id)}. "
                            "`complete` continues a task that used its steps or its time ("
                            + ", ".join(c.pause_reason for c in COMPLETABLE) + ")")


def objective(old: Any, m: dict) -> str:
    """The new task's objective: the old one, then only what is missing, then what was filed (never again)."""
    parts = [f"Complete task {old.id}, which ended short ({old.pause_reason}). Its objective was: "
             f"{old.objective.strip()}", "", "Only this is still missing:"]
    for t in m["targets"]:
        o = m["outcomes"][t["id"]]
        parts.append(f"- target {contract.shown(t)}: {o['detail']}")
    for ld in m["leads"]:
        if not (ld.get("target") and any(t["id"] == ld["target"] for t in m["targets"])):
            parts.append(f"- lead {ledger.describe(ld)}")
    for line in m["not_done"]:
        parts.append(f"- {line}")
    filed = _filed(old)
    if filed:
        parts += ["", f"Already filed by task {old.id} (do not get these again; they are in the library):"]
        parts += [f"- {f}" for f in filed[:40]]
    return "\n".join(parts)


def make(old_id: str, *, now: float | None = None) -> TaskRecord:
    """The new task, saved (status paused): what is missing, the hints and the route log, linked both ways. The old
    record is changed only by its link, under its lock, read again inside it."""
    now = time.time() if now is None else now
    old = TaskRecord.load(old_id)
    check(old)
    m = missing(old)
    if not (m["targets"] or m["leads"] or m["not_done"]):
        raise CompleteError(f"task {old.id}: nothing is known to be missing (every target has an outcome, no lead is "
                            f"open and its report marks no part not done). `python -m scout resume {old.id}` "
                            "continues it as it is")
    new = TaskRecord.create(objective(old, m), routes=list(old.routes) if old.routes else None,
                            tor=None if old.routes else old.tor)          # N1: the same routes, in order
    new.route_verdicts = copy.deepcopy(old.route_verdicts)                 # N1: they expire on their own
    new.approvals, new.slot, new.desktop, new.app = old.approvals, old.slot, old.desktop, old.app
    new.vpn_region = old.vpn_region                                         # N2: the same exit country
    for k in ("rigor",):
        if old.state.get(k):
            new.state[k] = old.state[k]
    new.targets = copy.deepcopy(m["targets"])
    for ld in m["leads"]:
        c = copy.deepcopy(ld)
        c.update({"id": f"l{len(new.leads) + 1}", "from_task": old.id, "from_lead": ld["id"]})
        new.leads.append(c)
    hints.carry(old, new)
    for key in CARRIED_STATE:
        if old.state.get(key):
            new.state[key] = copy.deepcopy(old.state[key])
    new.state["completes"] = old.id
    new.state["completes_at"] = round(now, 3)
    new.status = "paused"
    new.save()
    with task_lock(old.dir):
        fresh = TaskRecord.load(old.id)
        try:
            check(fresh)
        except CompleteError:
            import shutil
            shutil.rmtree(new.dir, ignore_errors=True)     # another `complete` (or a run) came first: nothing made
            raise
        fresh.state.setdefault("completed_by", []).append(new.id)
        fresh.save()
    return new


def cmd_complete(a: Any) -> int:
    """`python -m scout complete <id> [--create-only] [--max-steps N] [--rigor …] [--log FILE]`."""
    try:
        new = make(a.task_id)
    except FileNotFoundError:
        print(f"error: no task {a.task_id!r}", file=sys.stderr)
        return 2
    except CompleteError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(f"Task {new.id} completes task {a.task_id}: {len(new.targets)} target(s), {len(new.leads)} lead(s), "
          f"{len(new.denial_hints)} denial hint(s) carried.")
    if a.create_only:
        print(f"Run it with `python -m scout resume {new.id}`.")
        return 0
    from .cli import main
    argv = ["resume", new.id, "--max-steps", str(a.max_steps)]
    if a.rigor:
        argv += ["--rigor", a.rigor]
    if a.log:
        argv += ["--log", a.log]
    return main(argv)
