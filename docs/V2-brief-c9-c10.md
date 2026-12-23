# Version 2, Stage 3, group 5 — builder brief for C10 (stop) and C9 (routines and notes)

The orchestrator sends this brief to a builder (Claude Opus, in its own git worktree). [V2-progress.md](V2-progress.md) says where the build stands.

---

You are the builder for packages C10 and C9 of Version 2, Stage 3, in Online Scout, a local-first web agent in Python. An orchestrator checks your diff and merges it (a second model's review comes later, so make your tests show every claim). Do the work yourself; start no subagents.

## Read first

1. `AGENTS.md`; `docs/V2.md` §3, §5 and the C9 and C10 rows (your specification).
2. `scout/liveness.py` (Q3: `run.json`, `scout status`), `scout/task.py`, `scout/cli.py`, `scout/agent.py` (the run loop, `_close_desktop`, the end of a run, sub-agents), `scout/subtasks.py` (a part's stop flag).
3. `scout/computer/` (the driver, `Executor.stop`, letting go), `scout/computer/loop.py` (the turn record C9 learns from), `scout/promote.py` and `scout/playbooks.py` (D4: traces become proposed playbooks), `scout/hints.py`.
4. Freefall, MIT, https://github.com/walidboulanouar/freefall at `67d3757`: `safety/killswitch.py`, `act/interrupt.py`, `tasks/routines.py`, `app_notes.py`. Clone it outside your checkout, read it, never run it. Port the design with credit lines.

## Hard rules

- Work only in your own checkout; from the main checkout use only the virtualenv. No push, no PR. Do not edit `.env`. No machine data in files. No new Python dependency.
- Tests are offline: no network, no VM, no model server.
- Every gate stays (AGENTS.md §3). Scout never schedules itself (rule 18).
- Commit early: a usage limit can stop you at any time. A WIP commit after each part, at least every 30 minutes.

## C10: `scout stop <id>`

- `python -m scout stop <id> [--reason "…"]` ends a live run from outside, on this machine. It finds the run by `run.json` (Q3: pid and process start time, so a reused pid is never signalled) and asks it to stop through a file the run watches (`<task dir>/stop.json`: who, when, why). It never kills a process outright. After a grace period (a named constant) it may send SIGTERM to that exact process, and says so. A run on another host is refused with what to do there.
- The run sees the request between steps, and while a desktop turn runs: the driver's `Executor.stop` is set, so held keys and buttons are let go at once. A model call in flight is not waited for beyond its own timeout.
- Then the run ends cleanly: the desktop is closed (D1; a desktop kept for a hand-off is closed too), sub-agents are stopped through their stop flags, the record is saved with status `stopped` and a new pause reason `stopped` (`PAUSE_REASONS`) that says who stopped it and why. `resume` may continue a stopped task (it is not finished), and `scout status` shows it.
- A stop request for a task that is not running is refused with its status. A stop file left over from an earlier run never stops a new one (compare its time with the run's start).
- Tests: a stop during a held key (the fake backend reports nothing held after), during a model call, during sub-agents; the record's final state; a reused pid; a stale stop file; another host.

## C9: routines and notes

- **Routines.** A desktop flow that succeeded twice becomes a proposed playbook (D4's path: `playbooks/proposed/`, inactive, git-ignored, for the person to review). Learn from the C6 turn records: keep each acting line's verb with the element's role and name, never coordinates; typed values always become parameters; a line that was refused or failed is not part of the flow. Two flows are the same when their steps match by verb, role and name. A proposed desktop playbook runs through `computer_act`'s path (the driver and every gate), finds each element by role and name in the current table, and hands back to the model when one is missing or differs. Promotion is never automatic: `scout promote` lists proposals as today.
- **Notes.** `python -m scout notes add <app or site> "…"`, `notes list`, `notes remove`: one plain line per note, kept in `$SCOUT_HOME/notes.yaml` (never in the repository). A note is sent to the model only while that app (the desktop's window in front) or site (the browser's page, by `scout/sitematch.py`'s rule) is the target, inside the marked block for untrusted text, flattened to one line, with prompt-like markup removed (Freefall's `app_notes.py`). A note never changes a gate.
- Tests: promotion from two traces (and none from one, or from two that differ); typed values become parameters; a proposed playbook replayed through the driver on the fake backend, and handing back when an element is missing; a note with prompt-like markup is flattened; a note for another app is not sent.

## Built to be extended

Tables for the stop file's fields, the ways a run checks for a stop, and the note targets (app, site). AGENTS.md §5 rows: "Add a place where a run checks for a stop", "Add a kind of note target".

## Docs

AGENTS.md (map, §4 for `scout stop` and `scout notes`, §5), `docs/SETUP.md`, `docs/V2.md`: C9 and C10 to **Built** with a short note each.

## Report back

Branch, worktree path, commits, pytest line; what you built and where; the Freefall files read and what came from each; decisions beyond this brief; deviations; anything unfinished; what you verified by running it and what you did not.
