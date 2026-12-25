"""V2 N5: `python -m scout complete <id>`. A task that ended short (its step cap or its time budget) continues as a new
task that holds only what is missing: the targets without an outcome (N6: those not filed and not proven absent),
the open leads (N4), or, for a task without targets or leads, the parts its report marked not done. It carries the
denial hints (Q8: `hints.carry`) and the route log (`CARRIED_STATE`: the hosts that refused, so they are not asked
again), keeps the old task's values fixed per task (the Tor choice, the approval mode, the site profile, the desktop,
the rigor; the site profile its browser last moved to), and names what the old task filed so it is never fetched
again; an open lead whose thing is filed by now (by the task or in the library) is closed, not carried. The two tasks
name each other in their records: `state["completes"]` in the new one, `state["completed_by"]` in the old one. All of
it happens under the old task's lock, and the new record is published only whole and linked (`make`, `_recover`).

Then the new task runs as `resume` runs it (the same startup check, liveness, lock and gates); `--create-only`
makes the record and stops.
"""

from __future__ import annotations

import copy
import json
import os
import re
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from . import hints
from . import leads as ledger
from . import targets as contract
from .library import read_front_matter
from .task import TaskRecord, new_task_id, task_lock, tasks_dir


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

# Parts of the old task's state the new one starts with: the route log, and the site profile the browser last moved
# to (S1; the resume's checks see whether it can still be used: `Scout._resumed_profile`). One entry per part (N1's
# route verdicts join here).
CARRIED_STATE: dict[str, str] = {
    "refusing_hosts": "F2: hosts that refused files in the task (not asked again after REFUSALS_BEFORE_SKIP)",
    "browser_profile": "S1: the site profile the task's browser last moved to (a sign-in made there is at hand)",
}
STAGING = ".completing"            # inside the old task's folder: the new record before it is published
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


def _holding(old: Any, ld: dict, items: list, index: list) -> str | None:
    """The item a lead's thing is already filed as (one of the old task's items, or the library's), or None: judged
    by N6's matcher, never by the lead's URL alone."""
    for path, meta in items:
        if contract.matches(ld, meta):
            return Path(path).name
    known = contract._in_library(ld, index)
    return Path(str(known["path"])).name if known else None


def missing(old: Any) -> dict:
    """What `complete` carries: the targets with no outcome yet (not filed, not proven absent), the open leads whose
    thing is not filed by now (`filed_leads`: the others, with the item), and, only for a task with neither targets
    nor leads (no structured outcome), the report's lines marked not done or partial."""
    ledger.refresh(old)
    outs = {o["target"]: o for o in contract.outcomes(old)}
    tgts = [t for t in old.targets if not (outs[t["id"]]["outcome"] == "filed"
                                           or outs[t["id"]].get("negative") == "absent")]
    done_targets = {t["id"] for t in old.targets} - {t["id"] for t in tgts}
    items, index = contract._items(old), contract._library()
    open_leads, filed_leads = [], []
    for ld in ledger.open_ones(old):
        tied = ledger.targets_of(ld)
        item = _holding(old, ld, items, index)
        if item is None and tied and set(tied) <= done_targets:
            item = next((outs[t].get("item") for t in tied if outs[t].get("item")), None) or "its target's outcome"
        (filed_leads.append((ld, item)) if item else open_leads.append(ld))
    lines = []
    if not old.targets and not old.leads:
        lines = [ln.strip(" -*\t") for ln in (old.report or "").splitlines() if NOT_DONE.search(ln)][:MAX_LINES]
    return {"targets": tgts, "leads": open_leads, "not_done": lines, "outcomes": outs, "filed_leads": filed_leads}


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


def build(old: Any, m: dict, now: float) -> TaskRecord:
    """The new task, in memory only: every value it inherits is set before it is ever written (the routes and
    their verdicts, the approval mode, the site profile, the desktop, the app, the vpn region, the rigor), then
    what is missing, the hints, the carried state and the link to the old task."""
    obj = objective(old, m)
    new = TaskRecord(id=new_task_id(obj), objective=obj.strip(),
                     routes=list(old.routes) if old.routes is not None else None)   # N1: the same routes, in order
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
        if old.state.get(key) and not (key == "browser_profile" and old.slot):
            new.state[key] = copy.deepcopy(old.state[key])
    new.state["completes"] = old.id
    new.state["completes_at"] = round(now, 3)
    new.status = "paused"
    new.created = new.updated = now
    return new


def _write(rec: TaskRecord, folder: Path) -> None:
    """The record's task.json in `folder`, atomically (as TaskRecord.save writes it; a new record holds no secret)."""
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / "task.json.tmp"
    tmp.write_text(json.dumps(asdict(rec), ensure_ascii=False, indent=1))
    os.replace(tmp, folder / "task.json")


def _recover(old: TaskRecord) -> TaskRecord | None:
    """An earlier `complete` of this task that was interrupted (`state["completing"]`, written with the link): its
    new record is published if it is still staged, and returned; a record that was never staged whole is
    forgotten (the link taken back), so this `complete` makes it anew. Under the old task's lock."""
    pending = old.state.get("completing")
    if not pending:
        return None
    nid = str(pending.get("id") or "")
    staged, final = old.dir / STAGING / nid, tasks_dir() / nid
    if nid and not (final / "task.json").exists() and (staged / "task.json").exists():
        os.replace(staged, final)
    old.state.pop("completing", None)
    if nid and (final / "task.json").exists():
        old.save()
        return TaskRecord.load(nid)
    old.state["completed_by"] = [x for x in old.state.get("completed_by") or [] if x != nid]
    if not old.state["completed_by"]:
        old.state.pop("completed_by")
    old.save()
    return None


def make(old_id: str, *, now: float | None = None) -> TaskRecord:
    """The new task (status paused): what is missing, the hints and the route log, linked both ways. Everything
    happens under the old task's lock, on the record read inside it: the checks, what is missing, the new record
    (written whole into the old task's `.completing/` first), the link in the old record (one atomic save, with
    `completing` naming the new one), then the new record moved into place. Interrupted anywhere, the next
    `complete` finishes it or starts again (`_recover`): never two new tasks, never one that is not linked."""
    now = time.time() if now is None else now
    old = TaskRecord.load(old_id)
    with task_lock(old.dir):
        old = TaskRecord.load(old.id)
        done = _recover(old)
        if done is not None:
            return done
        check(old)
        m = missing(old)
        if not (m["targets"] or m["leads"] or m["not_done"]):
            raise CompleteError(f"task {old.id}: nothing is known to be missing (every target has an outcome, no "
                                f"lead is open and its report marks no part not done). `python -m scout resume "
                                f"{old.id}` continues it as it is")
        new = build(old, m, now)
        staged = old.dir / STAGING / new.id
        _write(new, staged)
        for ld, item in m["filed_leads"]:                  # N4: filed meanwhile, elsewhere: closed, not carried
            ledger.close(ld, "filed", item=item if item != "its target's outcome" else None, now=now)
        old.state.setdefault("completed_by", []).append(new.id)
        old.state["completing"] = {"id": new.id, "at": round(now, 3)}
        old.save()                                         # the link: from here on, _recover finishes it
        os.replace(staged, new.dir)
        old.state.pop("completing", None)
        old.save()
        try:
            (old.dir / STAGING).rmdir()
        except OSError:
            pass
    return TaskRecord.load(new.id)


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
