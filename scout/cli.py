"""Command line: run, resume, show and list tasks.

    python -m scout run "Find 5 recent papers on hydrogen blending and download 2 PDFs"
    python -m scout run --tor "…"        # Tor on for this task (--no-tor: off)
    python -m scout run --routes tor,direct "…"   # the routes this task may use, in order (V2 N1)
    python -m scout run --where local "…"  # browsers on this machine, not the VM
    python -m scout list
    python -m scout library manifest --json [--task <task id>]   # inspect the inbox offline
    python -m scout show <task id>
    python -m scout run --team "…"        # coordinated research for this task, including resumes
    python -m scout team <task id> [--json]   # read the saved board and count unverified candidates
    python -m scout resume <task id>
    python -m scout run --rigor thorough --session 2h "…"   # a campaign: sessions of 2 hours (RG8)
    python -m scout resume <task id> --session 2h          # the next session, from compacted notes (RG9)
    python -m scout schedule <task id> --daily 09:00 --session 2h   # a session every day (RG10)
    python -m scout schedule --list | --remove <task id>
    python -m scout status [<task id>]       # live, finished, died on launch, died mid-step, unknown (Q3)
    python -m scout status --live            # exit 0 when a run is live on this host (use it, not pgrep)
    python -m scout status <task id> --fix   # a stale `running` record becomes `paused`
    python -m scout vault add <site> --domain example.com --user me [--otp]   # asks for the password (S2)
    python -m scout vault list | remove <site>
    python -m scout vault add MAIL --domain mail.example.org --user you@example.org --mailbox-imap imap.example.org
                                             # your own mailbox for sign-ups (S5, SCOUT_SIGNUP_MAILBOX=own)
    python -m scout signups list | remove <site>   # the sign-up register: one account per site (S5)
    python -m scout signups mail <site>      # the address and the messages' site links of a sign-up's mailbox
    python -m scout profile add <name> --site example.com [--base research]   # a site profile (S1)
    python -m scout profile list | remove <name>
    python -m scout run --slot <name> "…"     # the task uses that site profile (fixed per task)
    python -m scout handoffs [<task id>]     # check the drop folders, then list the open hand-offs (S6)
    python -m scout doctor [--json] [--tor | --task <id>]   # what moved, with the exact fix (V2 N9)
    python -m scout run --targets targets.yaml "…"   # one outcome per target in the report (V2 N6)
    python -m scout leads [<task id>] [--open]       # what tasks wanted and did not get yet, and why (V2 N4)
    python -m scout retry-leads <task id> --automatable [--early]   # replay outages and rate limits (V2 N4)
    python -m scout complete <task id> [--create-only]   # a task that ran out of steps or time continues (V2 N5)
    python -m scout routes show [host] | forget <host>       # what earlier tasks learned about hosts (V2 N3)
    python -m scout recipes list | show <site> | forget <site>   # the API recipes Scout verified, per site (V2 N11)
    python -m scout models [--json] | --forget <id>          # what the server serves, what Scout knows of each (N10)

Routes (V2 N1, scout/routes.py): SCOUT_ROUTES lists the routes a task may use, in order (tor, vpn, direct); else
SCOUT_TOR's short form: "on" = tor, "off" = direct, "prefer" = tor,direct, "ask" asks once at the start of the task
which routes. --routes LIST (or --tor = tor, --no-tor = direct) overrides. The routes and the approval mode are
stored in the record: on `resume`, --routes/--tor/--no-tor/--approvals equal to the record are ignored with a note,
a different value exits with status 2.
A task's approval mode decides from its first run to its last (S4): SCOUT_APPROVALS (default auto) is only the
default for a new task; a resumed run uses the record's mode.
Before the first step, run and resume check that the model server answers and lists a model (Q1): STRATA_MODEL
when it serves it, else the one scout/models.py picks for this run, with a note (V2 N10); its abilities are probed
once per model. Then the other startup probes of scout/doctor.py (N9: the pin, the browser host), whose problems are
notes. --where overrides SCOUT_WHERE for this task. Approval
gates ask on the terminal; without a terminal every approval that needs the person is denied.

A schedule is only ever installed by the user's own `schedule` command; Scout never
schedules itself. Scheduled sessions run `resume --unattended`: a session is skipped
(and tried next time) when the task is finished, waits for a person, is already
running, or the model or the browser host does not answer.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from contextlib import ExitStack
from dataclasses import dataclass, field
from typing import Any, Callable

from .browser import load_browser_config
from .config import ROOT
from .library import library_dir
from .task import TaskRecord


def _yes(prompt: str) -> bool:
    if not sys.stdin.isatty():
        return False
    return input(prompt).strip().lower() in ("y", "yes", "on")


ROUTES_QUESTION = ("Routes for this task, in the order to try them (tor, vpn, direct; on = tor, off = direct, "
                   "prefer = tor,direct) [off]: ")


def decide_tor(flag: Any) -> Any:
    """V2 N1 (rule 3): the routes of a task: the flag (--routes, --tor, --no-tor) when given, else the setting
    (SCOUT_ROUTES, else SCOUT_TOR's short form), else asked once on the terminal ("which routes"). Returns the
    route list (callers read the answer through routes.normalise, so the old Tor bool still reads)."""
    from . import routes as routing
    if flag is not None:
        return routing.normalise(flag)
    chosen = routing.setting()
    if chosen is not None:
        return chosen
    if not sys.stdin.isatty():
        raise SystemExit("SCOUT_TOR=ask: pass --routes, --tor or --no-tor (no terminal to ask on).")
    while True:
        answer = input(ROUTES_QUESTION).strip().lower()
        if answer in ("", "n", "no"):
            return [routing.DIRECT]
        if answer in ("y", "yes"):
            return [routing.TOR]
        try:
            got = routing.parse(answer, source="the answer")
        except routing.RouteError as e:
            print(f"  {e}")
            continue
        if got:
            return got


def _routes_of(answer: Any) -> list[str]:
    from . import routes as routing
    return routing.normalise(answer) or []


def _browser_goes_tor(routes: list[str]):
    """Allowed browser routes for --slot, retaining the single-route interface."""
    from . import routes as routing
    if len(routes) > 1:
        return routes
    first = next((n for n in routes if routing.ROUTES[n].browser), None)
    return first if first else routing.DIRECT not in routes


def _browser_way_of(rec: Any):
    """For --slot on resume: the way the task's browser goes (V2 N2: for the vpn with its region once the record
    has one, "vpn:<slug>"; a bare "vpn" before that); else its route, or the old Tor bool."""
    from . import routes as routing
    if routing.VPN not in (rec.routes or ()):
        return _browser_goes_tor(rec.routes) if rec.routes else rec.tor
    from . import vpn
    try:
        region = vpn.setting() or rec.vpn_region
    except routing.RouteUnavailable:
        region = rec.vpn_region
    way = f"vpn:{vpn.slug(region)}" if region else routing.VPN
    return [way if r == routing.VPN else r for r in rec.routes] if len(rec.routes) > 1 else way


# What the startup check found beyond its problem (V2 N13): `unattended` is set by the run before it is called; a
# `vm_pause` (the browser VM needs a rebuild, which a task's startup never does) pauses the task route-down.
_startup: dict[str, Any] = {"unattended": False, "vm_pause": None}


def startup_check() -> str | None:
    """Q1 and V2 N9: the drift probes marked for startup (scout/doctor.py): the settings, the model server (an
    alternate the user listed in STRATA_BASE_URL_ALTERNATES when it moved), its key, a model it serves (V2 N10: the
    pick of scout/models.py when STRATA_MODEL is not served, set for this process) and that model's abilities stop
    the run when they fail; the pin, the browser host (SCOUT_VM_HOST_ALTERNATES likewise) and its helper are notes.
    Then the answer budget (scout/budgets.py: the value that works is printed, once). None when fine. Tests replace
    this function; the eval runner builds Scout directly and does not go through it."""
    from . import doctor, vms
    from .startup import token_budget
    report = doctor.startup()
    _startup["vm_pause"] = None
    vm = vms.at_startup(report, unattended=_startup["unattended"])      # V2 N13: N9's VM probes failed: repairs
    report.notes.extend(vm.notes)
    _startup["vm_pause"] = vm.pause
    if report.slots is not None:                      # V2 N8: the engine's slots, for every run on this machine
        from . import engine
        engine.engine().report_slots(report.slots)
    for note in report.notes:
        print(f"note: {note}", file=sys.stderr)
    if report.problem:
        return report.problem
    budget = token_budget(listing=report.listing)
    if budget.problem:
        return budget.problem
    print(f"note: {budget.note}", file=sys.stderr)
    return None


@dataclass(frozen=True)
class FixedPerTask:
    """A value fixed once per task and stored in its record, which `resume` also accepts as a flag (Q1). To fix
    another value per task, add an entry to FIXED_PER_TASK (the record field and the argparse dest share a name)."""
    field: str
    flag: Callable[[Any], str]        # the flag as written, e.g. "--no-tor"
    shown: Callable[[Any], str]       # the value as named in a message, e.g. "Tor off"
    missing: str                      # what an older record without the value lacks
    why: str                          # why it cannot change on resume


FIXED_PER_TASK: tuple[FixedPerTask, ...] = (
    FixedPerTask("routes", lambda v: _routes_mod().flag(v), lambda v: _routes_mod().shown(v),
                 "route choice (Tor)", "The routes (the Tor choice) are chosen once per task"),
    FixedPerTask("approvals", lambda v: f"--approvals {v}", lambda v: f"approvals {v}",
                 "stored approval mode", "The approval mode is fixed per task"),
    FixedPerTask("slot", lambda v: f"--slot {v}", lambda v: f"the site profile {v}",
                 "site profile (slot)", "The site profile is fixed per task"),
    FixedPerTask("desktop", lambda v: f"--desktop {v}", lambda v: f"the {v} desktop",
                 "desktop choice", "The desktop (the VM's or your own) is fixed per task"),
    FixedPerTask("app", lambda v: f"--app {v}", lambda v: f"the app {v}",
                 "app for the local desktop", "The app a local desktop is bound to is fixed per task"),
)

DESKTOPS = ("vm", "local")


def _routes_mod():
    from . import routes
    return routes


def _route_flags(a) -> str | None:
    """V2 N1: --routes and its short forms --tor/--no-tor become `a.routes` (a list, or None). An error message
    when they disagree or a name is unknown."""
    if not hasattr(a, "routes"):
        return None
    try:
        a.routes = _routes_mod().from_flags(a.routes, getattr(a, "tor", None))
    except _routes_mod().RouteError as e:
        return f"error: {e}"
    return None


def desktop_setting() -> str:
    """V2 C11/C12: SCOUT_DESKTOP, the desktop of a new task (vm: the VM's disposable one; local: your own, by platform:
    an X11 session on Linux, your Mac on macOS);
    `run --desktop` overrides it. ValueError with the fix for anything else."""
    raw = (os.environ.get("SCOUT_DESKTOP") or "vm").strip().lower()
    if raw not in DESKTOPS:
        raise ValueError(f"SCOUT_DESKTOP is {raw[:20]!r}. Fix: set it to vm or local (empty: vm)")
    return raw


def _slot_refused(slot: str | None, tor) -> bool:
    """V2 S1: a --slot must name a site profile whose route matches the task's browser route (rule 3; `tor`: a route
    name, or the old Tor bool). Prints the error and returns True when it is refused."""
    if not slot:
        return False
    from . import site_profiles
    from .config import HomeError
    try:
        cfg = load_browser_config()
        if isinstance(tor, list):
            actual = site_profiles.profile_route(cfg, slot) if slot in cfg.profiles else None
            tor = next((way for way in tor if way.split(":")[0] == actual), tor[0])
        problem = site_profiles.slot_problem(cfg, slot, tor)
    except (ValueError, OSError, HomeError) as e:      # a broken site-profiles file, or one inside the repository
        problem = str(e)
    if problem:
        print(f"error: --slot {slot}: {problem}", file=sys.stderr)
    return bool(problem)


@dataclass
class ResumeFlags:
    errors: list[str] = field(default_factory=list)     # conflicts: the run exits before anything happens
    notes: list[str] = field(default_factory=list)      # flags equal to the record, printed at once
    takes: dict[str, Any] = field(default_factory=dict)  # values for a record that has none, applied when the run starts
    take_notes: list[str] = field(default_factory=list)  # ... and their notes, printed then


def _resume_flags(rec: TaskRecord, a) -> ResumeFlags:
    """Q1: --tor/--no-tor and --approvals on resume. A value equal to the record is ignored with a note; a
    different one is an error naming the record's value (these are fixed per task). A record that never got a
    value (made before it was stored) takes the flag, but only when the run starts: this changes nothing on the
    record, so a run that is refused or skipped afterwards fixes nothing for the task."""
    out = ResumeFlags()
    for f in FIXED_PER_TASK:
        given, stored = getattr(a, f.field, None), getattr(rec, f.field, None)
        if given is None:
            continue
        if stored is None:
            out.takes[f.field] = given
            out.take_notes.append(f"note: this task had no {f.missing}; {f.flag(given)} sets it: {f.shown(given)}.")
        elif stored == given:
            out.notes.append(f"note: {f.flag(given)} ignored: task {rec.id} already has {f.shown(stored)}.")
        else:
            out.errors.append(f"error: {f.flag(given)} conflicts with task {rec.id}: its record has "
                              f"{f.shown(stored)}. {f.why}; start a new task to change it.")
    return out


def _approve(summary: str) -> bool:
    print(f"\n  APPROVAL NEEDED: {summary}")
    ok = _yes("  Approve? [y/N] ")
    print(f"  -> {'approved' if ok else 'denied'}\n")
    return ok


def _print_result(rec: TaskRecord) -> None:
    why = f" (pause reason: {rec.pause_reason})" if rec.pause_reason else ""
    print(f"\nTask {rec.id}: {rec.status}{why} after {len(rec.steps)} steps. Routes: "
          f"{', '.join(rec.routes or ()) or 'none chosen'}.")
    if rec.files:
        print(f"Saved to {library_dir()}:")
        for f in rec.files:
            print(f"  - {f}")
    if rec.report:
        print("\n" + rec.report)


def _campaign_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--session", metavar="LENGTH",
                   help="run as a campaign session of this length (2h, 90m, 1h30m): it ends paused with progress notes")
    p.add_argument("--until", metavar="YYYY-MM-DD", help="campaign: no session after this date")
    p.add_argument("--max-sessions", type=int, metavar="N", help="campaign: end after N sessions")


def _team_snapshot(task_id: str) -> tuple[TaskRecord, str]:
    """Read both snapshots in the same task directory without following substituted links."""
    import stat
    from . import liveness
    from .task import tasks_dir

    def snapshot(name: str) -> dict:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        with os.fdopen(fd, encoding="utf-8") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("not a regular snapshot")
            value = json.load(stream)
            if not isinstance(value, dict):
                raise ValueError("not an object")
            return value

    folder = os.open(tasks_dir() / task_id, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        rec = TaskRecord.from_dict(snapshot("task.json"))
        try:
            run = snapshot(liveness.FILE)
        except FileNotFoundError:
            run = None
        except (ValueError, RecursionError):
            return rec, liveness.UNKNOWN
        return rec, liveness.classify_snapshot(rec, run)[0]
    finally:
        os.close(folder)


def _team(a) -> int:
    """Read the parent record only. Board entries describe saved work, even after the run has died."""
    from .schedule import TASK_ID_RE

    if not TASK_ID_RE.fullmatch(a.task_id):
        print("error: use a task id from `python -m scout list`", file=sys.stderr)
        return 2
    try:
        rec, kind = _team_snapshot(a.task_id)
    except FileNotFoundError:
        print(f"error: no task {a.task_id!r}", file=sys.stderr)
        return 2
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        print(f"error: cannot read task {a.task_id!r}. Check its saved record.", file=sys.stderr)
        return 1
    if rec.id != a.task_id:
        print("error: the saved task id differs from the requested id", file=sys.stderr)
        return 2
    if not isinstance(rec.state, dict):
        print("error: check the saved task state", file=sys.stderr)
        return 1
    parent = rec.state.get("parent")
    if parent:
        ref = parent if isinstance(parent, str) and TASK_ID_RE.fullmatch(parent) else "the parent task ID"
        print(f"error: this task is a worker. Use {ref} to inspect its team.", file=sys.stderr)
        return 2
    enabled = rec.state.get("team_mode") is True
    board = {}
    if enabled:
        from .team import for_model
        board = for_model(rec.state)
    bucket = rec.state.get("deferred_candidates", {"items": []})
    candidates = bucket.get("items") if isinstance(bucket, dict) else None
    if (not isinstance(candidates, list) or not all(isinstance(item, dict) for item in candidates)
            or type(bucket.get("count", 0)) is not int or bucket.get("count", len(candidates)) != len(candidates)):
        print("error: check the deferred candidates in the saved task record", file=sys.stderr)
        return 1
    count = len(candidates)
    if a.json:
        print(json.dumps({"task_id": rec.id, "team_mode": enabled, "liveness": kind,
                          "board": board, "unverified_deferred_candidates": count}))
    else:
        print(f"Task {rec.id} | Team mode {'on' if enabled else 'off'} | Parent run {kind}")
        print(f"Unverified deferred candidates: {count}")
        if enabled:
            print("Saved board:", json.dumps(board, indent=2))
    return 0


def _status(a) -> int:
    """Q3: is a task's run live? `status <id>`, `status` (every task that is running or has a run.json),
    `status --live` (exit 0 when a run is live on this host), `status <id> --fix` (a stale `running` record)."""
    import time
    from . import liveness, trace
    if a.fix and not a.task_id:
        print("error: --fix needs a task id", file=sys.stderr)
        return 2
    try:
        ids = [a.task_id] if a.task_id else TaskRecord.list_ids()
        recs = [TaskRecord.load(i) for i in ids]
    except FileNotFoundError:
        print(f"error: no task {a.task_id!r}", file=sys.stderr)
        return 2
    rows = []
    for r in recs:
        if a.task_id or r.status == "running" or (r.dir / liveness.FILE).exists():
            rows.append((r, *liveness.classify(r)))
    if a.live:
        live = [r.id for r, kind, _ in rows if kind == liveness.LIVE]
        for tid in live:
            print(tid)
        return 0 if live else 1
    if a.fix:
        r, kind, detail = rows[0]
        if kind in (liveness.LIVE, liveness.UNKNOWN):
            print(f"error: not fixed: task {r.id} is {kind} ({detail})", file=sys.stderr)
            return 1
        if r.status != "running":
            liveness.remove(r.dir, force=True)            # a stale run.json, if any
            print(f"{r.id}  nothing to fix: {detail}")
            return 0
        reason = "approval" if r.pending_approval else None
        why = f"status --fix: the record said running but the run {kind} ({detail})"
        r.status, r.pause_reason = "paused", reason
        r.state.setdefault("status_fixes", []).append({"at": round(time.time(), 3), "was": "running",
                                                       "now": "paused", "why": why})
        r.save()
        trace.event(r.dir, "fix", was="running", now="paused", pause_reason=reason, why=why)
        liveness.remove(r.dir, force=True)
        print(f"{r.id}  fixed: running -> paused ({kind}). Continue with `python -m scout resume {r.id}`.")
        return 0
    for r, kind, detail in rows:
        print(f"{r.id}  {kind}  ({detail})")
    if not rows:
        print("No task is running.")
    return 0


def _stop(a) -> int:
    """C10: ask a live run on this machine to stop (scout/stop.py): its stop file, then SIGTERM to that exact process
    only after the grace period."""
    from . import stop
    try:
        rec = TaskRecord.load(a.task_id)
    except FileNotFoundError:
        print(f"error: no task {a.task_id!r}", file=sys.stderr)
        return 2
    if a.grace is not None and not (0 <= a.grace <= 3600):
        print("error: --grace must be between 0 and 3600 seconds", file=sys.stderr)
        return 2
    try:
        out = stop.request_stop(rec, reason=a.reason, grace=stop.GRACE_SECONDS if a.grace is None else a.grace,
                                say=print)
    except stop.StopError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if out.stopped:
        try:
            r = TaskRecord.load(rec.id)
            line = f"{r.id}  {r.status}" + (f" ({r.pause_reason})" if r.pause_reason else "")
            print(line + (f". Continue with `python -m scout resume {r.id}`." if r.status == "stopped" else ""))
        except (OSError, ValueError):
            pass
    return 0 if out.stopped else 1


def _notes(a) -> int:
    """V2 C9: the person's notes for an app or a site (scout/notes.py), in $SCOUT_HOME/notes.yaml."""
    from . import notes
    from .config import HomeError
    kind = "app" if getattr(a, "app", False) else "site" if getattr(a, "site", False) else None
    try:
        if a.notes_cmd == "add":
            note, n = notes.add(a.target, a.note, kind)
            print(f"Added a note for {note.kind} {note.name} ({n} of at most {notes.MAX_PER_TARGET}). It is sent to "
                  f"the model only while {'that app is in front on the desktop' if note.kind == 'app' else 'the browser is on that site'}.")
            return 0
        if a.notes_cmd == "list":
            found = notes.load()
            if not found:
                print("No notes. Add one with: python -m scout notes add <app or site> \"…\"")
            for (k, name), group in notes.grouped(found).items():
                print(f"{k} {name}:")
                for i, n in enumerate(group, 1):
                    print(f"  {i}. {n.text}")
            return 0
        gone = notes.remove(a.target, kind, a.index)
        if not gone:
            print(f"No notes for {a.target}.")
            return 1
        print(f"Removed {len(gone)} note(s) for {gone[0].kind} {gone[0].name}.")
        return 0
    except (notes.NotesError, HomeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


def _routes_cmd(a) -> int:
    """V2 N3: `routes show [host]` / `routes forget <host>`: the route notes in SCOUT_HOME (scout/route_notes.py)."""
    from . import route_notes
    from .config import HomeError
    try:
        if a.routes_cmd == "forget":
            gone = route_notes.forget(a.host)
            if not gone:
                print(f"No route notes for {route_notes.host_key(a.host) or a.host}.")
                return 1
            print(f"Forgot {len(gone)} route note(s) for {gone[0].host}.")
            return 0
        notes = route_notes.load()
        if a.host:
            want = route_notes.host_key(a.host)
            notes = [n for n in notes if n.host == want]
        by_host: dict[str, list] = {}
        for n in sorted(notes, key=lambda n: n.at, reverse=True):
            by_host.setdefault(n.host, []).append(n)
        for host, mine in sorted(by_host.items()):
            print(host)
            for n in mine:
                print(f"  {route_notes.describe(n)}")
        print(f"{sum(map(len, by_host.values()))} route note(s) for {len(by_host)} host(s) in {route_notes.path()}.")
        return 0
    except (route_notes.RouteNotesError, HomeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


def _recipes_cmd(a) -> int:
    """V2 N11: `recipes list | show <site> | forget <site>`: the API recipes in SCOUT_HOME (scout/api_recipes.py)."""
    from . import api_recipes
    from .config import HomeError
    try:
        if a.recipes_cmd == "forget":
            gone = api_recipes.forget(a.site)
            if not gone:
                print(f"No API recipes for {api_recipes.site_key(a.site) or a.site}.")
                return 1
            print(f"Forgot {len(gone)} API recipe(s) for {gone[0].site}.")
            return 0
        kept = api_recipes.load()
        if a.recipes_cmd == "show":
            mine = [k for k in kept if api_recipes.site_key(a.site) in
                    (k.site, api_recipes.site_key(str(k.recipe.get("page") or "")))]
            if not mine:
                print(f"No API recipes for {api_recipes.site_key(a.site) or a.site}.")
                return 1
            for k in mine:
                print(api_recipes.describe_kept(k))
                print(json.dumps(k.recipe, indent=1, ensure_ascii=False))
            return 0
        by_site: dict[str, list] = {}
        for k in kept:
            by_site.setdefault(k.site, []).append(k)
        for site, mine in sorted(by_site.items()):
            print(site)
            for k in mine:
                print(f"  {api_recipes.describe_kept(k)}")
        print(f"{len(kept)} API recipe(s) for {len(by_site)} site(s) in {api_recipes.path()}.")
        return 0
    except (api_recipes.StoreError, HomeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


def _doctor(a) -> int:
    """V2 N9: every drift probe (scout/doctor.py), one line each (or --json); exit 0 when none fails. Nothing is
    changed: not .env, not known_hosts, not the Tor choice."""
    import json
    from . import doctor
    tor = a.tor
    task_routes, task_rec = None, None
    if a.task:
        try:
            rec = TaskRecord.load(a.task)
        except FileNotFoundError:
            print(f"error: no task {a.task!r}", file=sys.stderr)
            return 2
        listed = (_routes_mod().TOR in rec.routes) if rec.routes is not None else None   # N1: Tor among them
        if tor is not None and listed is not None and tor != listed:
            print(f"error: --{'' if tor else 'no-'}tor conflicts with task {rec.id}: its Tor choice is "
                  f"{'on' if rec.tor else 'off'}", file=sys.stderr)
            return 2
        tor = listed if tor is None else tor
        task_routes = list(rec.routes) if rec.routes is not None else None      # N2: the vpn probe reads them
        task_rec = rec
        if a.desktop is None and rec.desktop:
            a.desktop = rec.desktop
    results = doctor.run(doctor.Context(tor=tor, desktop=a.desktop, routes=task_routes, task=task_rec,
                                        vpn_region=getattr(a, "region", None)))
    if a.json:
        print(json.dumps(doctor.as_json(results), indent=1))
    else:
        print("Scout doctor: what Scout depends on, and what moved\n")
        for p, r in results:
            print(doctor.line(p, r))
        fails = sum(r.status == doctor.FAIL for _, r in results)
        warns = sum(r.status == doctor.WARN for _, r in results)
        print("\n" + (f"{fails} failed, {warns} warning(s)." if fails or warns else "Nothing moved: every check passed."))
    return 1 if any(r.status == doctor.FAIL for _, r in results) else 0


def _print_drops(events: list[dict]) -> None:
    for e in events:
        if e["ok"]:
            print(f"{e['handoff']}: {e['file']} passed verification and was filed as {e.get('item')}"
                  + (f" ({e['note']})" if e.get("note") else "") + "; the hand-off is closed.")
        else:
            print(f"{e['handoff']}: {e['file']} refused: {e['reason']}"
                  + (f" (moved to {e['moved_to']})" if e.get("moved_to") else "") + "; the hand-off stays open.")


def _handoffs(a) -> int:
    """S6: check the drop folders of open hand-offs (never of a task running live), then list those still open."""
    from . import handoffs
    from .task import tasks_dir
    only = None                                       # a hand-off id (<task id>-h<n>): that hand-off alone
    try:
        ids = [a.task_id] if a.task_id else TaskRecord.list_ids()
        if a.task_id and not (tasks_dir() / a.task_id / "task.json").exists():
            m = re.fullmatch(r"(.+)-h\d+", a.task_id)
            if m and (tasks_dir() / m.group(1) / "task.json").exists():
                ids, only = [m.group(1)], a.task_id
        recs = [TaskRecord.load(i) for i in ids]
    except FileNotFoundError:
        print(f"error: no task or hand-off {a.task_id!r} in {tasks_dir()}", file=sys.stderr)
        return 2
    if only and not any(h.get("id") == only for h in recs[0].handoffs):
        print(f"error: task {recs[0].id} has no hand-off {only!r}", file=sys.stderr)
        return 2
    if a.release_desktop:
        if not only:
            print("error: --release-desktop needs one hand-off id", file=sys.stderr)
            return 2
        why = handoffs.release_desktop(recs[0], only)
        print(why or f"Released the desktop for {only}.")
        return 1 if why else 0
    shown = 0
    for r in recs:
        if not handoffs.open_ones(r) and not handoffs._closed_desktop(r):
            continue
        events, why = handoffs.check_task(r)
        if why:
            print(f"note: {why}" + ("" if events else "; its record is left alone."))
        _print_drops(events)
        if events and r.status == "paused" and not handoffs.open_ones(r):
            print(f"Task {r.id} no longer waits for a person: continue with `python -m scout resume {r.id}`.")
        for h in handoffs.open_ones(r):
            if only and h.get("id") != only:
                continue
            shown += 1
            print(f"\nTask {r.id} ({r.status}): {r.objective[:80]}")
            print("\n".join(handoffs.describe(h)))
    if only and not shown:                            # the hand-off asked for is closed: say how
        print("\n".join(handoffs.describe(next(h for h in recs[0].handoffs if h.get("id") == only))))
    print(f"\n{shown} open hand-off(s)." if shown else "No open hand-offs.")
    return 0


def _is_campaign(rec: TaskRecord, session: int | None) -> bool:
    return bool(session or rec.state.get("campaign", {}).get("session_minutes"))


def _live_why(rec: TaskRecord) -> str | None:
    """Q3: why this task cannot be run now (it runs live, or its last run cannot be checked from here); None: it can."""
    from . import liveness
    kind, detail = liveness.classify(rec)
    if kind == liveness.LIVE:
        return f"it is already running ({detail})"
    if kind == liveness.UNKNOWN:
        return (f"its last run cannot be checked from here: {detail}. If that run has ended, remove "
                f"{rec.dir / liveness.FILE} and resume again")
    return None


def _not_now(rec: TaskRecord, why: str, unattended: bool) -> int:
    """A resume that must not run the task now (it is live, or its record could not be checked): unattended it is
    skipped (and tried next time); by hand it is an error."""
    why = why.removeprefix(f"task {rec.id} ").removeprefix(f"task {rec.id}: ")
    if unattended:
        print(f"Task {rec.id}: skipped: {why}")
        return 0
    print(f"error: task {rec.id}: {why}", file=sys.stderr)
    return 1


def _note_skip(rec: TaskRecord, why: str, given: Callable[[TaskRecord], None] | None = None, *,
               held: bool = False) -> None:
    """A campaign keeps why a session was skipped (docs/RIGOR.md), with the settings given on the command line. The
    note is written on the record as it is on disk now, under the task's lock (R4; `held`: the caller holds it), and
    never over a run that is live: a hand-off closed meanwhile stays closed."""
    from . import campaign, liveness
    from .task import task_lock

    def write() -> None:
        try:
            fresh = TaskRecord.load(rec.id)
        except (OSError, ValueError):
            return
        if liveness.classify(fresh)[0] in (liveness.LIVE, liveness.UNKNOWN):
            return
        if given is not None:
            given(fresh)
        campaign.skip(fresh.state, why)
        fresh.save()
    if held:
        write()
    else:
        with task_lock(rec.dir):
            write()


def _skip(rec: TaskRecord, why: str, session: int | None, given: Callable[[TaskRecord], None] | None = None, *,
          held: bool = False) -> int:
    """An unattended run that does not start: it is tried again next time. A campaign keeps the reason in its
    record (docs/RIGOR.md), with the settings given on the command line; a plain task's record is not touched.
    Called before the campaign session lock is released (R10)."""
    if _is_campaign(rec, session):
        _note_skip(rec, why, given, held=held)
        print(f"Task {rec.id}: session skipped: {why}")
    else:
        print(f"Task {rec.id}: skipped: {why}")
    return 0


def _schedule(a) -> int:
    from . import campaign
    from .schedule import ScheduleError, Scheduler, parse_time
    from .task import tasks_dir
    sched = Scheduler(log_dir=lambda tid: tasks_dir() / tid)    # the job's log next to its task record
    try:
        if a.list:
            jobs = sched.list()
            for j in jobs:
                print(f"{j.task_id}  daily {j.hour:02d}:{j.minute:02d}  {' '.join(j.command[3:])}  ({j.where})")
            print(f"{len(jobs)} schedule(s).")
            return 0
        if not a.task_id:
            print("error: give a task id (or --list)", file=sys.stderr)
            return 2
        if a.remove:
            print("removed" if sched.remove(a.task_id) else "no schedule for that task")
            return 0
        if not a.daily or not a.session:
            print("error: --daily HH:MM and --session LENGTH are required", file=sys.stderr)
            return 2
        rec = TaskRecord.load(a.task_id)
        if rec.routes is None:
            print("error: the task has no Tor choice (no routes); run it once by hand first", file=sys.stderr)
            return 2
        hour, minute = parse_time(a.daily)
        campaign.configure(rec.state, minutes=campaign.parse_duration(a.session), until=a.until,
                           max_sessions=a.max_sessions)
        job = sched.install(a.task_id, hour, minute, a.session)
    except (ValueError, ScheduleError, FileNotFoundError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    rec.save()
    print(f"scheduled: {a.task_id} daily at {hour:02d}:{minute:02d}, sessions of {a.session} ({job.where}). "
          f"Remove it with: python -m scout schedule --remove {a.task_id}")
    return 0


def _vault(a) -> int:
    """V2 S2: `vault add / list / remove`. Secrets are read with getpass only (never from the command line or the
    environment) and never printed; `list` prints site names and domains, nothing else."""
    import getpass
    from . import vault as v
    from .config import HomeError
    try:
        store = v.Vault()
        if a.vault_cmd == "list":
            sites = store.sites()
            entries = store.entries()
            for site, domains in sites:
                e = entries[site]
                marks = (["your mailbox"] if e.is_mailbox else []) + ([f"sign-up {e.signup}"] if e.signup else [])
                print(f"{site}  {', '.join(domains)}" + (f"  ({'; '.join(marks)})" if marks else ""))
            print(f"{len(sites)} site(s) in the vault.")
            return 0
        if a.vault_cmd == "remove":
            if store.remove(a.site):
                print(f"removed {a.site} from the vault")
                return 0
            print(f"error: the vault has no site {a.site!r}", file=sys.stderr)
            return 1
        if a.mailbox_address and not a.mailbox_imap:
            print("error: --mailbox-address marks your own mailbox only together with --mailbox-imap HOST[:PORT]; "
                  "nothing was stored", file=sys.stderr)
            return 1
        mail = {"imap": a.mailbox_imap, "address": a.mailbox_address} if a.mailbox_imap else None
        v.make_entry(a.site, domains=a.domain, username=a.user, password="-", mail=mail)   # before any secret
        exists = store.get(a.site) is not None
        if exists and not a.replace and not _yes(f"The vault already has {a.site}. Replace it? [y/N] "):
            print(f"error: not replaced: the vault already has {a.site} (pass --replace to replace it without "
                  "asking)", file=sys.stderr)
            return 1
        password = getpass.getpass(f"Password for {a.site}: ")
        if password != getpass.getpass("The password again: "):
            print("error: the two passwords differ; nothing was stored", file=sys.stderr)
            return 1
        seed = getpass.getpass("One-time-code seed (base32, as the site shows it): ") if a.otp else None
        entry = v.make_entry(a.site, domains=a.domain, username=a.user, password=password, otp_seed=seed,
                             notes=a.notes or "", mail=mail)
        replaced = store.add(entry, replace=exists or a.replace)
    except (v.VaultError, HomeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(f"{'replaced' if replaced else 'added'} {a.site} in the vault {store.path}: domains "
          f"{', '.join(entry.domains)} (and their subdomains); user name, password"
          + (", one-time-code seed" if entry.otp_seed else "") + (", notes" if entry.notes else "")
          + ("; marked as your mailbox for sign-ups (SCOUT_SIGNUP_MAILBOX=own)" if entry.is_mailbox else "") + ".")
    return 0


def _signups(a) -> int:
    """V2 S5: the sign-up register (one entry per site; Scout never clears it) and a sign-up's mailbox."""
    from . import signup, vault as v
    from .config import HomeError
    from .net import TorUnavailable
    try:
        reg = signup.Register()
        if a.signups_cmd == "list":
            rows = reg.entries()
            for domain, e in sorted(rows.items()):
                again = "may sign up again" if signup.clean_failure(e) else "no second sign-up"
                print(f"{domain}  {e.get('outcome', '?')}  {signup._day(e.get('at'))}  vault entry "
                      f"{e.get('entry') or '-'}  ({again})" + (f"\n    {e['reason']}" if e.get("reason") else ""))
            print(f"{len(rows)} site(s) in the sign-up register {reg.path}.")
            return 0
        if a.signups_cmd == "remove":
            gone = reg.remove(a.site)
            if not gone:
                print(f"error: the sign-up register has no entry for {a.site!r}", file=sys.stderr)
                return 1
            print(f"removed {', '.join(gone)} from the sign-up register. Scout may sign up there again. A vault entry "
                  "for the site, if any, still stops it: remove it too (python -m scout vault remove SITE) only when "
                  "the site has no account.")
            return 0
        # mail: the mailbox of the account sign_up made for the site
        try:
            found = reg.find(signup.sitematch.normalize_domain(a.site))
        except signup.sitematch.SiteError:                 # not a domain: a vault entry's name
            found = None
        name = (found[1].get("entry") if found else None) or a.site
        e = v.Vault().get(name)
        if e is None or not e.mail.get("provider"):
            print(f"error: no account made by sign_up for {a.site!r} in the vault", file=sys.stderr)
            return 1
        box = signup.Mailbox.from_dict(e.mail)
        tor = bool(a.tor)
        provider = signup.provider_for(box.provider, tor=tor, remember=lambda value, kind: None, store=v.Vault())
        from .net import http_client
        print(f"mailbox: {box.provider}, address {box.address}")
        with http_client(tor) as client:
            ids = provider.list_ids(client, box)
            for mid in ids:
                msg = provider.read(client, box, mid)
                links = [u for u, _ in signup.links_in(msg) if any(signup.sitematch.url_matches(u, d) for d in e.domains)]
                print(f"- from {msg.sender or '?'}: {msg.subject or '(no subject)'}")
                for u in links:
                    print(f"    {u}")
        print(f"{len(ids)} message(s).")
        return 0
    except TorUnavailable as e:
        print(f"error: Tor is not reachable, so the mailbox was not read (never directly instead): {e}. Fix: check "
              "the Tor host (python scripts/browser_check.py --tor --search test), or run without --tor if the mailbox may be "
              "read directly", file=sys.stderr)
        return 1
    except (signup.SignUpError, v.VaultError, HomeError, signup.sitematch.SiteError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


def _profile(a) -> int:
    """V2 S1: `profile add / list / remove`. Site profiles are personal: kept under SCOUT_HOME, never in the
    repository."""
    from . import site_profiles as sp
    from .browser.config import ConfigError
    from .config import HomeError
    try:
        if a.profile_cmd == "list":
            cfg = load_browser_config()
            rows = sp.site_profiles(cfg)
            for p in sorted(rows, key=lambda p: p.name):
                route = {"tor": "Tor", "vpn": "vpn"}.get(sp.profile_route(cfg, p.name), "direct")
                print(f"{p.name}  {', '.join(p.sites)}  (base {p.base}, {route}, {p.host.name} port {p.port})")
            print(f"{len(rows)} site profile(s) in {sp.profiles_file()}.")
            return 0
        if a.profile_cmd == "remove":
            removed, where = sp.remove(a.name)
            print(f"removed the site profile {removed.name}. Its browser data was not deleted: {where}. A browser "
                  "still running for it keeps running until it is stopped.")
            return 0
        made = sp.add(a.name, a.site, base=a.base)
        cfg = load_browser_config()
        route = sp._route(sp.profile_route(cfg, made.name))
        print(f"added the site profile {made.name} for {', '.join(made.sites)}: a copy of {made.base} on port "
              f"{made.port}, going {route}; its data: {sp.where_data_is(cfg, made)}. A task opening these sites "
              f"moves to it; `--slot {made.name}` picks it for a whole task.")
        return 0
    except (sp.SiteProfileError, ConfigError, HomeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


def _fetch(a: argparse.Namespace) -> int:
    """`scout fetch`: the resumable download of download_file (scout/tools/fetch.py), with no time limit; through
    scout.net.http_client and the Tor choice (rule 10). Interrupted, the bytes so far wait for the next run."""
    from pathlib import Path
    import httpx
    from . import net
    from .tools import fetch, web
    try:
        fetch.normalise_sha256(a.sha256)
    except ValueError as e:
        print(f"error: --sha256: {e}", file=sys.stderr)
        return 2
    try:
        routes = _routes_of(decide_tor(a.routes))
    except net.routes_mod.RouteError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    out = Path(a.out).expanduser()
    try:
        with net.http_client(routes) as c:
            d = fetch.fetch(c, a.url, out, state_dir=out / ".scout-fetch", sha256=a.sha256,
                            expected_kind=a.kind, expected_title=a.title)
    except KeyboardInterrupt:
        print("\nInterrupted: the bytes so far are kept; run the same command again to continue.", file=sys.stderr)
        return 130
    except (httpx.HTTPError, net.TorUnavailable, net.routes_mod.RouteUnavailable) as e:
        print(f"FAIL {type(e).__name__}: {e}")
        return 1
    print(fetch.summary(d))
    if isinstance(d, web.Download) and not d.verified and d.path:
        Path(d.path).unlink(missing_ok=True)         # an unverified file is not kept
    return 0 if isinstance(d, web.Download) and d.verified else 1


def _minutes(text: str) -> float:
    """--task-minutes: a number of minutes, more than 0 and at most a day."""
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number of minutes") from None
    if not 0 < value <= 24 * 60:
        raise argparse.ArgumentTypeError(f"{text!r}: more than 0 and at most 1440 (a day)")
    return value


def _job_parsers(sub: Any) -> None:
    """V2 N7: `job start / list / stop`, and the supervisor's own entry (`job _supervise`, started by `job start`)."""
    from . import jobs
    job = sub.add_parser("job", help="run a task detached, with a hard deadline and a cap on restarts (V2 N7)")
    jsub = job.add_subparsers(dest="job_cmd", required=True, metavar="{start,list,stop}")
    st = jsub.add_parser("start", help="start `run …` or `resume …` detached, in its own session: it outlives this "
                                       "shell, is started again if it dies (within the limits), and is stopped and "
                                       "its process tree killed at the deadline")
    for lim in jobs.LIMITS:
        st.add_argument(lim.flag, dest=f"job_{lim.name}", metavar="VALUE",
                        help=f"{lim.meaning} (default {lim.default})")
    st.add_argument("command", nargs=argparse.REMAINDER,
                    help="the run's arguments, as for `python -m scout`: run \"objective\" … or resume <task> …")
    jsub.add_parser("list", help="every job: its state, attempts, task and deadline")
    js = jsub.add_parser("stop", help="stop a job: no attempt starts again, its run is stopped (as scout stop) and "
                                      "its process tree killed")
    js.add_argument("job_id")
    js.add_argument("--reason", default=None, help="why (kept in the job's record and the task's)")
    js.add_argument("--grace", type=float, default=None, metavar="SECONDS",
                    help="how long the run has to stop cleanly before its tree is killed (default: the job's)")
    sv = jsub.add_parser("_supervise", help=argparse.SUPPRESS)
    sv.add_argument("job_id")


def _load_env() -> None:
    """The settings in .env, as a run reads them (never overriding what the environment already says)."""
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env", override=False)


def _job_command(command: list[str]) -> list[str]:
    """A job's command, checked as `main` would read it, before anything starts (P0.9: a bad flag found at once, not
    by a restart). JobError with the fix. The settings are read with .env loaded first, as the job's detached run
    will read them (it inherits them): a value only in .env is checked here too. A new task's approval mode is
    written into the command (`--approvals`, from the setting when not given), so every attempt and restart of the
    job carries the mode the person had when they started it."""
    from . import jobs
    from . import routes as routing
    from .approvals import setting as approvals_setting
    _load_env()
    cmd = list(command)
    if cmd[:1] == ["--"]:
        cmd = cmd[1:]
    if not cmd or cmd[0] not in jobs.COMMANDS:
        raise jobs.JobError(f"a job runs {' or '.join(jobs.COMMANDS)}: `python -m scout job start [--deadline 3h] "
                            "run \"objective\" --routes direct …` or `… resume <task>`")
    try:
        parsed = parse_args(cmd)
    except SystemExit:
        raise jobs.JobError(f"the job's command is not valid (see above): `python -m scout {' '.join(cmd)}`") from None
    problem = _route_flags(parsed)
    if problem:
        raise jobs.JobError(problem.removeprefix("error: "))
    if cmd[0] == "run" and parsed.routes is None:
        try:
            chosen = routing.setting()
        except routing.RouteError as e:
            raise jobs.JobError(str(e)) from None
        if chosen is None:            # rule 3: never defaulted; a job has no terminal to ask on
            raise jobs.JobError("SCOUT_TOR=ask, and a job has no terminal to ask which routes: give --routes (or "
                                "--tor / --no-tor) in the job's command")
    try:
        desktop = parsed.desktop or (desktop_setting() if cmd[0] == "run" else None)
    except ValueError as e:
        raise jobs.JobError(str(e)) from None
    if desktop == "local":            # C11, rule 18: Scout acts on your own desktop only while you can see it
        raise jobs.JobError("a job runs with no one watching, and Scout acts on your own desktop (--desktop local) "
                            "only while you can see it and take over: run that task by hand")
    if cmd[0] == "run" and parsed.approvals is None:
        try:
            cmd += ["--approvals", approvals_setting()]   # finding N7-1: fixed now, never the environment's later
        except ValueError as e:
            raise jobs.JobError(str(e)) from None
    if cmd[0] == "resume" and not parsed.unattended:
        cmd.append("--unattended")    # no terminal: a task waiting for a person is skipped, never resumed
    return cmd


def _job_limit() -> float | None:
    """V2 N7: in a job's run, the minutes left before the job's deadline (the run's hard limit); else None."""
    from . import jobs
    return jobs.run_limit_minutes()


def _job(a: Any) -> int:
    from . import jobs
    from .stop import who
    try:
        if a.job_cmd == "_supervise":
            return jobs.supervise(a.job_id)
        if a.job_cmd == "list":
            found = jobs.rows()
            for job in found:
                print(jobs.describe(job))
            if not found:
                print(f"No jobs in {jobs.jobs_dir()}.")
            return 0
        if a.job_cmd == "stop":
            job = jobs.stop_job(a.job_id, reason=a.reason or "asked with job stop", who=who().replace(
                "(scout stop)", "(job stop)"), grace=a.grace, say=print)
            print(f"Job {job['id']}: {job.get('state')} ({job.get('reason')})")
            return 0
        cmd = _job_command(a.command)
        limits = jobs.limits_from({lim.name: getattr(a, f"job_{lim.name}") for lim in jobs.LIMITS})
        job = jobs.start(cmd, limits)
    except (jobs.JobError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    lim = job["limits"]
    print(f"Job {job['id']} started (supervisor pid {(job.get('supervisor') or {}).get('pid')}): "
          f"{' '.join(cmd)}")
    print(f"  deadline {time.strftime('%Y-%m-%d %H:%M', time.localtime(job['deadline_at']))}, at most "
          f"{int(lim['attempts'])} attempt(s), backoff {lim['backoff']:g} s doubling to {lim['backoff_cap']:g} s")
    print(f"  log: {jobs.log_path(job['id'])}")
    print(f"  `python -m scout job list` shows it; `python -m scout job stop {job['id']}` stops it.")
    return 0


def _ledger_parsers(sub: Any) -> None:
    """V2 N4, N5: the lead ledger's commands (scout/leads.py) and `complete` (scout/complete.py)."""
    led = sub.add_parser("leads", help="what tasks wanted and did not get yet: why, the evidence, when to retry (N4)")
    led.add_argument("task_id", nargs="?")
    led.add_argument("--open", action="store_true", help="only the open leads")
    rl = sub.add_parser("retry-leads", help="replay a task's leads that a later time can fix (outages, rate limits)")
    rl.add_argument("task_id")
    rl.add_argument("--automatable", action="store_true", required=True,
                    help="required: only leads a later time can fix are replayed (never a CAPTCHA, a sign-in, a "
                         "paywall, a hand-off or a proven absence)")
    rl.add_argument("--early", action="store_true", help="also the leads whose retry time has not come yet")
    cpl = sub.add_parser("complete", help="continue a task that used its steps or time as a new task holding only "
                                          "what is missing (N5)")
    cpl.add_argument("task_id")
    cpl.add_argument("--create-only", action="store_true", help="make the new task's record; run it with resume")
    cpl.add_argument("--max-steps", type=int, default=40)
    cpl.add_argument("--rigor", choices=["quick", "standard", "thorough"], default=None,
                     help="default: the old task's level")
    cpl.add_argument("--log", metavar="FILE", help="append one line per step to FILE")


def _show_ledger(r: TaskRecord) -> None:
    """`scout show`: the task's targets with their outcomes now (N6) and its leads (N4)."""
    from . import leads, targets
    if r.targets:
        print(f"\nTargets ({len(r.targets)}), outcomes from the record now:")
        print("\n".join(targets.for_show(r)))
    if r.leads:
        print(f"\nLeads ({sum(ld.get('status') == 'open' for ld in r.leads)} open of {len(r.leads)}):")
        print("\n".join(leads.for_show(r.leads)))
    links = [f"completes {r.state['completes']}"] if r.state.get("completes") else []
    links += [f"completed by {t}" for t in r.state.get("completed_by") or []]
    if links:
        print("\nLinked tasks: " + "; ".join(links))


def _run_targets(a: Any) -> list[dict] | None | bool:
    """V2 N6: `run --targets`: the checked target list, None without one, False (printed) when it is refused."""
    if getattr(a, "targets", None) is None:
        return None
    from .targets import TargetsError, load
    try:
        return load(a.targets)
    except TargetsError as e:
        print(f"error: --targets: {e}", file=sys.stderr)
        return False


def _ledger(a: Any) -> int | None:
    """The commands of _ledger_parsers; None for any other command."""
    from . import complete, leads
    return {"leads": leads.cmd_leads, "retry-leads": leads.cmd_retry,
            "complete": complete.cmd_complete}.get(a.cmd, lambda a: None)(a)


def build_parser() -> argparse.ArgumentParser:
    """Every command's arguments (`main` parses with it; V2 N7: a job's command is checked with it first)."""
    ap = argparse.ArgumentParser(prog="scout", description="Online Scout: a local-first web research agent.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    where_help = "where the browsers run (default: SCOUT_WHERE, else vm)"
    rigor_help = ("how thoroughly to research: quick (concrete lookups), standard (sources kept, confidence shown), "
                  "thorough (corroboration and sufficiency checked before finishing); default: SCOUT_RIGOR, else quick")
    log_help = "append one line per step to FILE, flushed as it is written (task.json stays the record)"
    library = sub.add_parser("library", help="inspect the local inbox offline")
    manifest = library.add_subparsers(dest="library_cmd", required=True).add_parser(
        "manifest", help="read the index and check attachment hashes without changing the inbox")
    manifest.add_argument("--task", metavar="ID", help="only items originally filed under this task")
    manifest.add_argument("--json", action="store_true", help="emit the versioned manifest")
    run = sub.add_parser("run", help="run a new task")
    run.add_argument("objective")
    run.add_argument("--team", action="store_true",
                     help="coordinate research workers on a shared board (off by default, kept on resume)")
    g = run.add_mutually_exclusive_group()
    g.add_argument("--tor", dest="tor", action="store_true", default=None)
    g.add_argument("--no-tor", dest="tor", action="store_false")
    routes_help = ("the routes this task may use, in order (tor, vpn, direct; or on, off, prefer); fixed per task; "
                   "--tor = tor, --no-tor = direct (default: SCOUT_ROUTES, else SCOUT_TOR; ask: asked)")
    run.add_argument("--routes", metavar="LIST", default=None, help=routes_help)
    run.add_argument("--max-steps", type=int, default=40)
    task_minutes_help = ("this run's time budget in minutes, your cap: it never stretches (without it, Scout's own "
                         "budget, 45 or 90 at thorough, grows with time lost to a slow or busy engine, up to twice: "
                         "V2 N8); per run, not fixed per task")
    run.add_argument("--task-minutes", type=_minutes, metavar="MINUTES", default=None, help=task_minutes_help)
    run.add_argument("--approvals", choices=["ask", "auto", "deny"],
                     help="who approves irreversible actions, for this task's every run (default: SCOUT_APPROVALS, "
                          "else auto); payments and identity documents always ask the person")
    run.add_argument("--where", choices=["vm", "local"], default=None, help=where_help)
    run.add_argument("--rigor", choices=["quick", "standard", "thorough"], default=None, help=rigor_help)
    run.add_argument("--log", metavar="FILE", help=log_help)
    slot_help = "use this site profile (python -m scout profile list) for the whole task; fixed per task"
    run.add_argument("--slot", metavar="PROFILE", help=slot_help)
    desktop_help = ("the task's desktop: vm (the VM's disposable one) or local (your own: an X11 session on Linux, "
                    "your Mac on macOS; bound to one app); default: SCOUT_DESKTOP, else vm; fixed per task")
    app_help = "with --desktop local: the app Scout is bound to (its name, e.g. gedit, TextEdit); fixed per task"
    run.add_argument("--desktop", choices=list(DESKTOPS), default=None, help=desktop_help)
    run.add_argument("--app", metavar="NAME", help=app_help)
    run.add_argument("--targets", metavar="FILE.yaml", help="a target list (id, citation, pages, notes per target): "
                     "the report gives each one outcome, filed, lead or negative (V2 N6); fixed per task")
    _campaign_args(run)
    res = sub.add_parser("resume", help="continue a paused or unfinished task")
    res.add_argument("task_id")
    res.add_argument("--max-steps", type=int, default=40)
    res.add_argument("--task-minutes", type=_minutes, metavar="MINUTES", default=None, help=task_minutes_help)
    rg = res.add_mutually_exclusive_group()
    rg.add_argument("--tor", dest="tor", action="store_true", default=None,
                    help="must match the task's record (the Tor choice is made once per task)")
    rg.add_argument("--no-tor", dest="tor", action="store_false")
    res.add_argument("--routes", metavar="LIST", default=None,
                     help="must match the task's record (the routes are chosen once per task)")
    res.add_argument("--approvals", choices=["ask", "auto", "deny"],
                     help="must match the task's record (the approval mode is fixed when the task starts)")
    res.add_argument("--where", choices=["vm", "local"], default=None, help=where_help)
    res.add_argument("--log", metavar="FILE", help=log_help)
    res.add_argument("--slot", metavar="PROFILE", help="must match the task's record (the site profile is fixed per task)")
    res.add_argument("--desktop", choices=list(DESKTOPS), default=None,
                     help="must match the task's record (the desktop is fixed per task)")
    res.add_argument("--app", metavar="NAME", help="must match the task's record (the app is fixed per task)")
    res.add_argument("--rigor", choices=["quick", "standard", "thorough"], default=None,
                     help="change the task's rigor level (default: keep the one it started with)")
    _campaign_args(res)
    res.add_argument("--unattended", action="store_true",
                     help="for schedules: skip (and try next time) instead of running when the task cannot go on")
    sch = sub.add_parser("schedule", help="run a campaign's sessions every day (installed only by this command)")
    sch.add_argument("task_id", nargs="?")
    sch.add_argument("--daily", metavar="HH:MM")
    sch.add_argument("--session", metavar="LENGTH")
    sch.add_argument("--until", metavar="YYYY-MM-DD")
    sch.add_argument("--max-sessions", type=int, metavar="N")
    sch.add_argument("--list", action="store_true")
    sch.add_argument("--remove", action="store_true")
    st = sub.add_parser("status", help="is a task's run live, finished or dead? (Q3)")
    st.add_argument("task_id", nargs="?")
    st.add_argument("--live", action="store_true", help="exit 0 when a run is live on this host (prints the ids)")
    st.add_argument("--fix", action="store_true", help="correct a stale `running` record so it can be resumed")
    stp = sub.add_parser("stop", help="end a live run of a task on this machine, cleanly (V2 C10)")
    stp.add_argument("task_id")
    stp.add_argument("--reason", help="why: kept in the task's record and shown in its report")
    stp.add_argument("--grace", type=float, default=None, metavar="SECONDS",
                     help="how long to wait for the run to end before sending it SIGTERM (default 60)")
    nts = sub.add_parser("notes", help="your notes for an app or a site, sent to the model only while it is the "
                                       "target (V2 C9)")
    nsub = nts.add_subparsers(dest="notes_cmd", required=True)
    for name, helptext in (("add", "add one plain line for an app or a site"),
                           ("remove", "remove an app's or a site's notes (all, or --index N)")):
        np_ = nsub.add_parser(name, help=helptext)
        np_.add_argument("target", help="an app's name (Text Editor) or a site's domain (example.org)")
        if name == "add":
            np_.add_argument("note", help="the note: one line, at most 200 characters")
        else:
            np_.add_argument("--index", type=int, help="only the N-th note (from notes list)")
        ng = np_.add_mutually_exclusive_group()
        ng.add_argument("--app", action="store_true", help="it is an app (default: a domain is a site, else an app)")
        ng.add_argument("--site", action="store_true", help="it is a site's domain")
    nsub.add_parser("list", help="every note, by app and site")
    fch = sub.add_parser("fetch", help="download one file, resumable and verified: the code of download_file (V2 F1)")
    fch.add_argument("url")
    fch.add_argument("--sha256", help="the hash the source publishes for the file: it must match")
    fch.add_argument("--out", metavar="DIR", default=".", help="where the file goes (default: this folder); the "
                                                               "bytes of an unfinished download wait in DIR/.scout-fetch/")
    fch.add_argument("--kind", choices=["pdf", "zip", "csv", "json", "any"], help="the kind of file expected")
    fch.add_argument("--title", help="for a PDF: the title expected in its first pages")
    fg = fch.add_mutually_exclusive_group()
    fg.add_argument("--tor", dest="tor", action="store_true", default=None)
    fg.add_argument("--no-tor", dest="tor", action="store_false")
    fch.add_argument("--routes", metavar="LIST", default=None, help="the routes to use, in order (V2 N1)")
    hof = sub.add_parser("handoffs", help="check the drop folders of open hand-offs, then list them (S6)")
    hof.add_argument("--release-desktop", action="store_true", help="remove the desktop kept for one hand-off id")
    hof.add_argument("task_id", nargs="?", help="a task id, or a hand-off id (<task id>-h<n>)")
    show = sub.add_parser("show", help="print a task record")
    show.add_argument("task_id")
    team = sub.add_parser("team", help="inspect the saved research board and unverified candidate count offline")
    team.add_argument("task_id")
    team.add_argument("--json", action="store_true", help="emit the saved snapshot and parent run liveness as JSON")
    sub.add_parser("list", help="list tasks")
    vau = sub.add_parser("vault", help="site credentials for sign-in, in an encrypted file (V2 S2)")
    vsub = vau.add_subparsers(dest="vault_cmd", required=True)
    vadd = vsub.add_parser("add", help="add a site (asks for the password; never pass a secret as an argument)")
    vadd.add_argument("site")
    vadd.add_argument("--domain", action="append", required=True,
                      help="a domain the credentials belong to, e.g. login.example.com (repeat for more); pages on it "
                           "and its subdomains match")
    vadd.add_argument("--user", required=True, help="the user name or e-mail address to sign in with")
    vadd.add_argument("--notes", help="free text kept with the entry (never printed by list)")
    vadd.add_argument("--otp", action="store_true", help="also ask for the site's one-time-code seed (base32)")
    vadd.add_argument("--replace", action="store_true", help="replace an existing entry without asking")
    vadd.add_argument("--mailbox-imap", metavar="HOST[:PORT]",
                      help="mark this entry as your own mailbox for sign-ups (SCOUT_SIGNUP_MAILBOX=own): its IMAP "
                           "server, TLS (port 993 by default); the user name and password are the mailbox's")
    vadd.add_argument("--mailbox-address", help="the mailbox's e-mail address, when the user name is not it")
    vsub.add_parser("list", help="site names and their domains")
    vrm = vsub.add_parser("remove", help="remove a site")
    vrm.add_argument("site")
    sgn = sub.add_parser("signups", help="the sign-up register: one account per site, never cleared by Scout (V2 S5)")
    ssub = sgn.add_subparsers(dest="signups_cmd", required=True)
    ssub.add_parser("list", help="every site Scout signed up on (or tried), its outcome and date")
    srm = ssub.add_parser("remove", help="remove a site's entry (only when the site has no account from Scout)")
    srm.add_argument("site", help="the site's domain, or its vault entry's name")
    sml = ssub.add_parser("mail", help="the address of a sign-up's mailbox and its messages' links on the site")
    sml.add_argument("site", help="the site's domain, or its vault entry's name")
    sml.add_argument("--tor", action="store_true", help="read the mailbox through Tor")
    prf = sub.add_parser("profile", help="site profiles: a persistent browser profile per site you sign in to (V2 S1)")
    psub = prf.add_subparsers(dest="profile_cmd", required=True)
    padd = psub.add_parser("add", help="add a site profile")
    padd.add_argument("name")
    padd.add_argument("--site", action="append", required=True,
                      help="a domain it is for, e.g. example.com (its subdomains too); repeat for more")
    padd.add_argument("--base", help="the profile it copies (default: the non-Tor profile of the current where); "
                                     "a Tor profile makes it go through Tor")
    psub.add_parser("list", help="site profiles, their sites, base and port")
    prm = psub.add_parser("remove", help="remove a site profile (its browser data is kept; the path is printed)")
    prm.add_argument("name")
    doc = sub.add_parser("doctor", help="find what moved (model server, browser host, keys, Tor, vault) and say the "
                                        "fix (V2 N9); exit 0 when nothing fails")
    doc.add_argument("--json", action="store_true", help="the same results as JSON, for agents")
    dg = doc.add_mutually_exclusive_group()
    dg.add_argument("--tor", dest="tor", action="store_true", default=None, help="also check the Tor route")
    dg.add_argument("--no-tor", dest="tor", action="store_false", help="skip the Tor route")
    doc.add_argument("--task", metavar="ID", help="check for this task: its Tor choice, its routes and vpn region")
    doc.add_argument("--region", metavar="NAME", default=None,
                     help="V2 N2: the vpn region to check (default: the one Scout's rules choose)")
    doc.add_argument("--where", choices=["vm", "local"], default=None, help=where_help)
    doc.add_argument("--desktop", choices=list(DESKTOPS), default=None,
                     help="also check your own desktop (local): on Linux the X11 session, accessibility, the input "
                          "monitor; on macOS the PyObjC extra and the three permissions")
    vmp = sub.add_parser("vm", help="the VMs Scout manages itself (config/vms.yaml): drift, repairs, rebuilds (V2 N13)")
    vsb = vmp.add_subparsers(dest="vm_cmd", required=True)
    vst = vsb.add_parser("status", help="every check of a declared VM: OK, DRIFT or UNKNOWN, the evidence, the repair")
    vst.add_argument("name", nargs="?", help="one VM of config/vms.yaml (default: every one)")
    vst.add_argument("--json", action="store_true", help="the same as JSON, for agents")
    vrp = vsb.add_parser("repair", help="repair the drift found, in order (each repair idempotent; never under a live "
                                        "task: it waits)")
    vrp.add_argument("name", nargs="?", help="one VM of config/vms.yaml (default: every one)")
    vrp.add_argument("--dry-run", action="store_true", help="say what would be done, change nothing")
    vrp.add_argument("--json", action="store_true", help="the same as JSON, for agents")
    vrb = vsb.add_parser("rebuild", help="a fresh OS disk from the pinned image, the same data disk (never under a "
                                         "live task)")
    vrb.add_argument("name", help="one VM of config/vms.yaml")
    vrb.add_argument("--json", action="store_true", help="the same as JSON, for agents")
    mdl = sub.add_parser("models", help="what the model server serves (active marked), the model a run would use "
                                        "and why, and what Scout knows each can do (V2 N10)")
    mdl.add_argument("--json", action="store_true", help="the same as JSON, for agents")
    mdl.add_argument("--forget", metavar="ID", help="forget what Scout knows of this model (it is probed again "
                                                    "before its next run); asks the server nothing")
    rts = sub.add_parser("routes", help="route notes: what Scout learned about hosts in earlier tasks (V2 N3)")
    rsub = rts.add_subparsers(dest="routes_cmd", required=True)
    rsh = rsub.add_parser("show", help="the notes, by host, with their confidence and age")
    rsh.add_argument("host", nargs="?", help="only this host (or a URL on it)")
    rfg = rsub.add_parser("forget", help="remove a host's notes")
    rfg.add_argument("host")
    rcp = sub.add_parser("recipes", help="API recipes: the JSON APIs behind pages Scout verified, per site (V2 N11)")
    rcsub = rcp.add_subparsers(dest="recipes_cmd", required=True)
    rcsub.add_parser("list", help="every recipe, by site, with its confidence and the tasks it worked in")
    rcs = rcsub.add_parser("show", help="a site's recipes in full (the template: endpoint, parameters, fields)")
    rcs.add_argument("site", help="the site (a host, or a URL on it)")
    rcf = rcsub.add_parser("forget", help="remove a site's recipes (they are learnt anew from its pages)")
    rcf.add_argument("site")
    pro = sub.add_parser("promote", help="propose playbooks from flows that succeeded at least --min times (D4)")
    pro.add_argument("--min", type=int, default=2, dest="min_runs")
    _ledger_parsers(sub)
    _job_parsers(sub)
    return ap


def parse_args(argv: list[str]) -> argparse.Namespace:
    """`argv` read as `main` reads it (SystemExit with argparse's message when it is not valid)."""
    ap = build_parser()
    a = ap.parse_args(argv)
    # Retain historical abbreviations, but never start a team from an abbreviated flag.
    if a.cmd == "run" and a.team and "--team" not in argv[:argv.index("--") if "--" in argv else None]:
        ap.error("spell out --team to opt in to coordinated research")
    return a


def main(argv: list[str] | None = None) -> int:
    a = parse_args(sys.argv[1:] if argv is None else argv)

    # Set right after parsing: everything below may load the browser config.
    if getattr(a, "where", None):
        os.environ["SCOUT_WHERE"] = a.where
    bad_routes = _route_flags(a)                       # V2 N1: --routes, --tor, --no-tor as one list
    if bad_routes:
        print(bad_routes, file=sys.stderr)
        return 2

    if a.cmd == "library":
        from .manifest import library_manifest
        result = library_manifest(task_id=a.task)
        if a.json:
            print(json.dumps(result))
        else:
            print(f"{len(result['items'])} items, {len(result['issues'])} issues")
            for issue in result["issues"]:
                print(f"index line {issue['line'] or '-'}: {issue['reason']}")
        return 1 if result["issues"] else 0

    if a.cmd == "team":
        return _team(a)

    if a.cmd == "job":                                 # V2 N7
        return _job(a)

    done = _ledger(a)                                  # V2 N4, N5
    if done is not None:
        return done

    if a.cmd == "promote":
        from . import promote
        paths = promote.promote(min_runs=a.min_runs)
        for p in paths:
            print(f"proposed: {p}")
        print(f"{len(paths)} proposal(s)." + (" Review each, then move it up into the playbooks folder to activate it."
                                               if paths else " No flow has enough successful runs yet."))
        return 0

    if a.cmd == "schedule":
        return _schedule(a)

    if a.cmd == "vault":
        return _vault(a)

    if a.cmd == "profile":
        return _profile(a)

    if a.cmd == "signups":
        return _signups(a)

    if a.cmd == "status":
        return _status(a)

    if a.cmd == "doctor":
        return _doctor(a)

    if a.cmd == "routes":
        return _routes_cmd(a)

    if a.cmd == "recipes":
        return _recipes_cmd(a)

    if a.cmd == "vm":                                  # V2 N13
        from .vms import cmd_vm
        return cmd_vm(a)

    if a.cmd == "models":                              # V2 N10
        from .models import cmd_models
        return cmd_models(a)

    if a.cmd == "stop":
        return _stop(a)

    if a.cmd == "notes":
        return _notes(a)

    if a.cmd == "handoffs":
        return _handoffs(a)

    if a.cmd == "fetch":
        return _fetch(a)

    if a.cmd == "list":
        from . import liveness
        for tid in TaskRecord.list_ids():
            r = TaskRecord.load(tid)
            mark = ""
            if r.status == "running":                    # Q3: a record that says running with no live process
                kind, _ = liveness.classify(r)
                mark = "" if kind == liveness.LIVE else f"  [{kind}: no live process]" if kind != liveness.UNKNOWN \
                    else "  [other host: cannot check]"
            n_open = sum(h.get("status") == "open" for h in r.handoffs)
            if n_open:
                mark += f"  [{n_open} open hand-off{'s' if n_open != 1 else ''}]"
            print(f"{tid}  {r.status:<11}  {len(r.steps):>3} steps  {r.objective[:60]}{mark}")
        return 0
    if a.cmd == "show":
        r = TaskRecord.load(a.task_id)
        for s in r.steps:
            print(f"[{s.n:>2}] {s.tool:<16} {'ok ' if s.ok else 'ERR'} {s.seconds:>5.1f}s  {s.summary[:110]}")
        _print_result(r)
        if r.state.get("team_mode") is True:
            print(f"Team mode on | Saved board: python -m scout team {r.id}")
        if r.handoffs:                                     # S6
            from .handoffs import describe
            print(f"\nHand-offs ({len(r.handoffs)}):")
            print("\n".join(line for h in r.handoffs for line in describe(h)))
        if r.denial_hints:                                 # Q8
            from .hints import for_show
            print(f"\nRefused by safety gates ({len(r.denial_hints)}):")
            print("\n".join(for_show(r.denial_hints)))
        _show_ledger(r)                                    # V2 N4, N6
        from .deferred import for_show as deferred_lines
        deferred_out = deferred_lines(r.state)             # V2.1: unfiled candidates skipped at a budget stop
        if deferred_out:
            print("\n" + "\n".join(deferred_out))
        from .progress import for_show as progress_lines
        guard = progress_lines(r.state)                    # V2 N12: stale steps and the guard's actions
        if guard:
            print("\n" + "\n".join(guard))
        from . import trace
        t = trace.summary(trace.read(r.dir))
        if t["model_turns"] or t["tool_calls"]:
            tools = ", ".join(f"{k} {v['seconds']:.0f}s/{v['calls']}" for k, v in list(t["per_tool"].items())[:6])
            print(f"\nTime: model {t['model_seconds']:.0f}s over {t['model_turns']} turns "
                  f"({t['prompt_tokens']} prompt, {t['completion_tokens']} completion tokens); tools "
                  f"{t['tool_seconds']:.0f}s over {t['tool_calls']} calls ({tools}). Events: {r.dir / trace.FILE}")
        return 0

    from .agent import Scout     # imported late: the model client is not needed for list/show
    from .evidence import normalize_rigor
    _load_env()
    # A new task takes --rigor, else SCOUT_RIGOR, else quick; a resumed one keeps its level unless --rigor is given.
    level = a.rigor or (os.environ.get("SCOUT_RIGOR") if a.cmd == "run" else None)
    try:
        rigor = normalize_rigor(level) if (level or a.cmd == "run") else None
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    from . import campaign, liveness
    from .approvals import ApprovalPolicy, retired_payments_note, setting
    unattended = getattr(a, "unattended", False)
    # Campaign settings are checked before a record is made or changed: a bad value leaves nothing behind.
    try:
        session = campaign.parse_duration(a.session) if a.session else None
        campaign_given = bool(session or a.until or a.max_sessions is not None)
        if campaign_given:
            campaign.configure({}, minutes=session, until=a.until, max_sessions=a.max_sessions)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    from . import engine as engines
    bad_engine = engines.settings_problem()           # V2 N8: before anything is made
    if not bad_engine:
        try:
            bad_engine = engines.engine().conflict()  # one capacity for every run on the engine (review N8-8)
        except OSError as e:
            bad_engine = f"the engine's file in SCOUT_HOME cannot be used: {e}"
    if bad_engine:
        print(f"error: {bad_engine}", file=sys.stderr)
        return 2
    targets = _run_targets(a)                         # V2 N6: checked before anything is made
    if targets is False:
        return 2

    def given_settings(rec: TaskRecord) -> None:
        """--rigor and the campaign values, as given on the command line: set on the record in memory, and kept
        by whatever is saved next (also a campaign's skip note, as before Version 2)."""
        if rigor:
            rec.state["rigor"] = rigor
        if campaign_given:
            campaign.configure(rec.state, minutes=session, until=a.until, max_sessions=a.max_sessions)

    from .signup import retired_domains_note
    retired = "\n".join(n for n in (retired_payments_note(), retired_domains_note()) if n)
    if retired and a.cmd != "resume":
        print(retired)
    from . import handoffs
    from .task import task_lock
    rec, flags = None, None
    locked = False                                    # the campaign session lock, once this process holds it
    steplog = None
    on_engine = ExitStack()                           # V2 N8: the run's place on the engine, held to its end
    admitted = False
    # R10: one try/finally from the campaign session lock to the end, so the lock is released on every path (an
    # early return, an error, Ctrl-C in the startup check), and only after a skip note is written.
    try:
        if a.cmd == "resume":
            try:
                rec = TaskRecord.load(a.task_id)
            except FileNotFoundError:
                from .task import tasks_dir
                print(f"error: no task {a.task_id!r} in {tasks_dir()}", file=sys.stderr)
                return 2
            flags = _resume_flags(rec, a)
            if flags.errors:                          # before anything else happens: nothing is written
                for e in flags.errors:
                    print(e, file=sys.stderr)
                return 2
            if retired:                               # the task is there and its flags are valid
                print(retired)
            for n in flags.notes:
                print(n)
            why = _live_why(rec)
            if why:                                   # Q3: never two runs of one task
                return _not_now(rec, why, unattended)
            # A campaign session owns the task before anything else of the run (its lock), so the hand-off check
            # below never works on a task another session is about to run.
            minutes = session or rec.state.get("campaign", {}).get("session_minutes")
            if minutes:
                if not campaign.acquire_lock(rec.dir):
                    if unattended:
                        return _skip(rec, "another session of this task is running", minutes, given_settings)
                    print(f"error: another session of task {rec.id} is running", file=sys.stderr)
                    return 1
                locked = True
            # S6: files a person dropped for this task's hand-offs, checked under the task's lock (check_task reads
            # the record again inside it and refreshes `rec`); a task whose last hand-off closes this way is paused,
            # so even an unattended run may carry on. A task that runs live meanwhile stops this resume.
            drops, why = handoffs.check_task(rec)
            _print_drops(drops)
            if why:
                return _not_now(rec, why, unattended)
            given_settings(rec)
            if unattended:
                # Q2 and rule 18: unattended, a task goes on after a model-timeout pause and never after a hand-off.
                # Decided before the model server is asked and before anything is written for this run; the desktop
                # is the one this run would use (a record without one takes --desktop: C11 #6).
                why = campaign.blocked_reason(rec, desktop=flags.takes.get("desktop"))
                if why:
                    return _skip(rec, why, session, given_settings)
        try:
            # S4: a task's own mode decides, from its first run to its last. A new task: --approvals, else the
            # setting (SCOUT_APPROVALS, default auto). A resumed one: its record's mode and nothing else; a record
            # made before the mode was stored takes the flag, else the current setting.
            if rec is None:
                task_mode = a.approvals or setting()
            else:
                task_mode = rec.approvals or flags.takes.get("approvals") or setting()
            policy = ApprovalPolicy.from_env(task_mode)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        # V2 C11: the desktop (the VM's, or the person's own bound to one app), fixed per task; the startup probes
        # check the local one when it is this task's (SCOUT_DESKTOP, in this process only)
        try:
            if rec is None:
                desktop = a.desktop or desktop_setting()
                app = a.app
            else:
                desktop = rec.desktop or flags.takes.get("desktop") or "vm"
                app = rec.app or flags.takes.get("app")
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        if app is not None and (desktop != "local" or not app.strip()):
            print("error: --app names the app of your own desktop: it needs --desktop local (and a name)",
                  file=sys.stderr)
            return 2
        from . import jobs
        if desktop == "local" and os.environ.get(jobs.JOB_ENV):   # C11, rule 18: checked again in the job's run
            print("error: this run is a job's (no one watching), and Scout acts on your own desktop (--desktop "
                  "local) only while you can see it and take over: run that task by hand", file=sys.stderr)
            return 2
        os.environ["SCOUT_DESKTOP"] = desktop
        if rec is not None:
            # V2 N8 (review 11): a resume queues for the engine before the startup check, whose probes take slots:
            # a busy engine is a wait in the queue, never a failed startup check
            try:
                on_engine.enter_context(engines.engine().admit(rec.id, queue=True, say=print))
                admitted = True
            except engines.EngineBusy as e:
                if unattended:
                    return _skip(rec, f"the engine stayed busy: {e}", session, given_settings)
                print(f"error: task {rec.id}: the engine stayed busy: {e}. Fix: resume it later, or raise "
                      "SCOUT_ENGINE_QUEUE", file=sys.stderr)
                return 1
        # Q1: the model server must answer before the first step; for `run` before the record exists.
        _startup["unattended"], _startup["vm_pause"] = bool(unattended), None
        problem = startup_check()
        if problem:
            if rec is not None and unattended and _is_campaign(rec, session):
                _note_skip(rec, f"startup check failed: {problem}", given_settings)    # the record says why
            print(f"error: startup check failed: {problem}", file=sys.stderr)
            return 1
        if a.log:                                     # Q4: opened before the record is made, so a bad path leaves none
            from .steplog import StepLog
            try:
                steplog = StepLog(a.log)
            except OSError as e:
                print(f"error: cannot open the log file {a.log}: {e}", file=sys.stderr)
                return 2
        if rec is None:
            try:
                routes = _routes_of(decide_tor(a.routes))
            except _routes_mod().RouteError as e:
                print(f"error: {e}", file=sys.stderr)
                return 2
            if _slot_refused(a.slot, _browser_goes_tor(routes)):   # S1: before the record exists
                return 2
            rec = TaskRecord.new(a.objective, routes=routes)
            rec.slot = a.slot
            rec.desktop, rec.app = desktop, app
            rec.targets = targets or []
            rec.approvals = task_mode
            if a.team:
                rec.state["team_mode"] = True
            given_settings(rec)
            rec.save()                                # the values fixed per task are on disk before a job can
            jobs.note_task(rec.id)                    # resume it (V2 N7: its restarts resume this task)
        # a campaign task keeps its session length: a plain `resume` runs its next session
        minutes = session or rec.state.get("campaign", {}).get("session_minutes")
        if minutes:
            if not locked:
                if not campaign.acquire_lock(rec.dir):
                    if unattended:
                        return _skip(rec, "another session of this task is running", minutes, given_settings)
                    print(f"error: another session of task {rec.id} is running", file=sys.stderr)
                    return 1
                locked = True
            if unattended:
                why = campaign.preflight(rec)
                if why:
                    return _skip(rec, why, minutes, given_settings)
        # An older record with no Tor choice and no flag is asked now (rule 3): a question on the terminal, so before
        # the task's lock is taken; the answer is applied to the record read again under it.
        tor_asked = None
        if flags is not None and rec.routes is None and "routes" not in flags.takes:
            try:
                tor_asked = _routes_of(decide_tor(None))
            except _routes_mod().RouteError as e:
                print(f"error: {e}", file=sys.stderr)
                return 2
        with ExitStack() as live:
            # V2 N8: the run is on the engine while it runs; a resume that would race the runs already on it queues
            try:
                if not admitted:                      # a new task: on the engine now (a run never queues)
                    live.enter_context(engines.engine().admit(rec.id, queue=a.cmd == "resume", say=print))
            except engines.EngineBusy as e:
                if unattended:
                    return _skip(rec, f"the engine stayed busy: {e}", session, given_settings)
                print(f"error: task {rec.id}: the engine stayed busy: {e}. Fix: resume it later, or raise "
                      "SCOUT_ENGINE_QUEUE", file=sys.stderr)
                return 1
            # R4: the move to live holds the task's lock, the lock `scout handoffs` holds for its whole check. Inside
            # it: liveness asked again, the record read again from disk (a hand-off another process closed while this
            # resume asked the model server or the person stays closed), this task's hand-off check (the inner one:
            # the lock is held), the settings, flags and approval mode applied, the record saved and run.json
            # written. A check that comes after sees the run live and leaves the record alone.
            with task_lock(rec.dir):
                if flags is not None:
                    try:
                        fresh = TaskRecord.load(rec.id)
                    except (OSError, ValueError) as e:
                        print(f"error: task {rec.id}: its record could not be read: {e}", file=sys.stderr)
                        return 1
                    why = _live_why(fresh)
                    if why:
                        return _not_now(fresh, why, unattended)
                    # S7: another process may have fixed the task's values meanwhile (a run of an older record that
                    # took --approvals or the setting): the flags are checked again against the record on disk, and a
                    # mode it holds decides; it is never overwritten.
                    again = _resume_flags(fresh, a)
                    if again.errors:
                        for e in again.errors:
                            print(e, file=sys.stderr)
                        return 2
                    if fresh.approvals:
                        task_mode = fresh.approvals
                        try:
                            policy = ApprovalPolicy.from_env(task_mode)
                        except ValueError as e:
                            print(f"error: {e}", file=sys.stderr)
                            return 2
                    drops, why = handoffs.check_locked(fresh)
                    _print_drops(drops)
                    if why:
                        return _not_now(fresh, why, unattended)
                    given_settings(fresh)
                    if unattended:
                        why = campaign.blocked_reason(fresh, desktop=again.takes.get("desktop"))
                        if why:
                            return _skip(fresh, why, session, given_settings, held=True)
                    # The run starts: only now are the values fixed per task written. A record without them takes the
                    # flags (or, for the approval mode, the setting), so a run that was skipped fixed nothing.
                    for name, value in flags.takes.items():
                        if getattr(fresh, name, None) is None:
                            setattr(fresh, name, value)
                    if fresh.routes is None and tor_asked is not None:
                        fresh.routes = tor_asked
                    if _slot_refused(fresh.slot, _browser_way_of(fresh)):   # S1: the slot (N2: with its region)
                        return 2                               # nothing written, no note says it was taken
                    for n in flags.take_notes:
                        print(n)
                    rec = fresh
                rec.approvals = task_mode
                rec.save()
                from .vms import VmError
                try:
                    live.enter_context(liveness.running(rec.dir, steps=len(rec.steps)))
                except VmError as e:
                    _startup["vm_pause"] = str(e)
            print(f"Task {rec.id} ({_routes_mod().shown(rec.routes)}, rigor {rec.state.get('rigor', 'quick')})")
            print(f"Approvals: {policy.mode}" + {
                "auto": " (Scout approves; payments and identity documents still ask the person)",
                "ask": " (the person approves)", "deny": " (dry run)"}[policy.mode])
            if _startup.get("vm_pause"):                  # V2 N13: a rebuild is needed; never from a task's startup
                rec.status, rec.pause_reason = "waiting", "route-down"
                rec.report = (f"Paused: {_startup['vm_pause']}; then `python -m scout resume {rec.id}`.")
                rec.save()
                _print_result(rec)
                return 1
            if steplog is not None:
                rec.on_step = steplog                     # Q4: one flushed line per step
            from . import stop
            try:
                with stop.terminate_as_stop(rec.dir):        # C10: SIGTERM ends the run as a stop, cleanly
                    rec = Scout(rec, ask_approval=_approve, notify=lambda m: print("  " + m), max_steps=a.max_steps,
                                approvals=policy, session_minutes=minutes,
                                task_cap_minutes=a.task_minutes, hard_limit_minutes=_job_limit()).run()
            except KeyboardInterrupt:
                print(f"\nInterrupted. Task {rec.id}: see `python -m scout status {rec.id}`; continue with "
                      f"`python -m scout resume {rec.id}`.", file=sys.stderr)
                return 130
    finally:
        if locked and rec is not None:
            campaign.release_lock(rec.dir)
        if steplog is not None:
            steplog.close()
        on_engine.close()
    _print_result(rec)
    return 0 if rec.status in ("done", "paused", "stopped") else 1


if __name__ == "__main__":
    raise SystemExit(main())
