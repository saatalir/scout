# How research teams work

Use [the operating guide](V21.md) to start a task with `--team`. The setting belongs to
the parent task and survives a restart. It allows coordination when the planner calls
`research_subtasks`. The planner can still answer a question without splitting it.

## Example

Suppose two workers are comparing rainfall datasets. The first finds a release note
that disagrees with a publisher's coverage dates. It can post a conflict to the board
before finishing its own search. A worker that finishes early can take the conflict,
check the original publication and record what it found. If neither worker has enough
time, the parent can report the gap. A colleague's note alone cannot verify a date.

Only active workers can use `team_work`. These are sample arguments for three separate
calls by workers. The ID in the third call comes from the actual board.

```json
[
  {"action": "gap", "kind": "conflict", "topic": "First year of rainfall coverage", "detail": "The release note and catalog disagree."},
  {"action": "take_gap"},
  {"action": "gap", "resolve_id": "g1", "detail": "The catalog describes a later revision. Report each version separately."}
]
```

## Actions

| Action | Use | Arguments |
| --- | --- | --- |
| `status` | Read a compact board snapshot | None |
| `update` | Tell peers what you are working on | `detail` |
| `post` | Share a finding or lead | `summary`, `source_id`, `kind` |
| `gap` | Open a question or conflict | `topic`, `detail`, `kind`, up to four `source_ids` |
| `take_gap` | Take an open question within your remaining budget | Optional `gap_id`, `ttl_seconds` |
| `gap` | Record a resolution | `resolve_id`, `detail` |
| `claim` | Reserve a source or topic for investigation | `target`, `kind`, `label`, `ttl_seconds`, `independent_check` |
| `release` | Give up a source claim | `target`, `outcome` |
| `recruit` | Ask the parent to queue a distinct follow-up | `question`, optional `handoff` |
| `wait` | Yield capacity until a change or timeout | `wait_for`, `target`, `since_rev`, `seconds`, `detail` |
| `retire` | Release claims before returning a report | `detail`, then call `finish` |

Each worker can hold one open question. With no ID, Scout offers the oldest available
conflict first, then the oldest available gap. Repeating `take_gap` renews the lease.
The reply includes the assigned question, `gap_id` and a key such as `gap:g1`.
Resolve it with `gap` or release that key before switching. Only the owner can close a
leased gap. Leaving a gap unresolved allows a colleague to investigate it after release
or expiry. Workers can wait for a particular lease with `wait_for="claim"` and its key.

A source claim helps avoid duplicate retrieval. After a conflict, choose a different
source or wait for release. For deliberate independent verification use the JSON
boolean `independent_check: true`. Up to two independent checks can coexist per target.
The board holds up to 32 claims including gap assignments.
Scout refuses new claims sooner if keeping them would exceed the board's byte limit. Default ownership lasts 180 seconds and workers
can request between 5 and 600 seconds. A claim never confers approval to access a site.

## Capacity and recovery

- The parent schedules at most six parts per split, counting both planned and recruited
  parts. Planned work runs first. Duplicate requests, a full queue or insufficient time
  can prevent recruitment. Workers cannot start a second team themselves.
- Workers can pick up open gaps even when all six places are spoken for. The worker
  uses its existing step and time allowance. Unresolved questions stay visible for follow-up.
- The scheduler reevaluates engine capacity, with at most four active workers.
  A worker waiting for a board revision, part or claim yields capacity, including on
  a single-slot engine. Waiting uses no inference calls. The default wait is 20 seconds,
  capped at 120 seconds and further limited by the time left. A waking worker needs a
  slot before continuing. A wait can end early to avoid a deadlock or respond to a stop.
- Every coordination call consumes a step. Ordinary child attempts have 15 steps.
  Reserve enough to report findings. See [action budgets and deferred work](V21-BUDGETS.md).
- On resume, Scout releases stale claims, marks interrupted workers stale and marks queued
  work that never started as unserved. It does not reconnect to workers from a dead process.
  Check the parent and individual task records before repeating work.

## Reading the board

```sh
python -m scout team TASK_ID --json
python -m scout status TASK_ID
python -m scout show TASK_ID
```

Use the **parent** ID. The first command reads a saved snapshot offline. Check liveness
separately before assuming a listed worker is still running. All workers in one active
team coordinate inside the parent process. There is no cross-process message service.

[The team module](../scout/team.py) stores version 1 of `state.team_board` in the
parent record. `fanout`, `revision` and `active_run_id` identify its scheduling context.
`parts` links assignments to worker task IDs. `findings`, `gaps`, `claims` and
`recruits` describe work. `revisions` retains recent changes.

The stored board is limited to 32 KiB of compact UTF-8 JSON. It keeps up to 24 parts,
40 findings, 30 gaps, 24 recruitment entries and 80 revisions. Older history and display
text can be trimmed sooner to fit. The model and inspection command use a shorter
projection of up to 3,500 characters. Consult the task records, saved sources and
[library manifest](EXTENDING.md#inspect-the-library-inbox-offline) for evidence.

Keep notes short and use DOI, arXiv or opaque source identifiers. Keep credentials,
private URLs and personal information out of notes. A quoted URL parameter can hide
where a credential ends, so Scout drops the rest of that note or candidate title.
Scout scrubs known secrets and
presents notes and handoffs as untrusted data. Workers retain the parent's route and
approval choices. They cannot sign in, act on the desktop, approve an action, or
schedule new jobs.

For protocol changes, follow [Extending Scout](EXTENDING.md#extend-coordinated-research).
Run [the controlled comparison](V21-EVAL.md) before drawing conclusions about live
research quality or speed.
