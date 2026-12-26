# V2.1 Opt-in Research-Team Coordination

Online Scout's V2.1 research-team coordination (`scout/team.py`) adds optional, bounded, task-scoped coordination across parallel research sub-agents spawned by `research_subtasks`.

## 1. Opt-in Contract & Legacy Behavior

- **Opt-in flag:** Set `rec.state["team_mode"] = True` (strict boolean `True`) on the parent `TaskRecord` before running a fan-out. (CLI exposure is owned separately.)
- **Legacy default:** When `rec.state.get("team_mode")` is absent or not `True`, Scout preserves its existing tools, prompts, `_fan_out` behavior, hooks, and task-record schema untouched. No `team_work` tool is offered, no `team_board` state is created, and ordinary quick/standard/thorough tasks behave identically.
- **Tool scoping:**
  - The parent retains `research_subtasks` and is never offered `team_work`.
  - The dynamic tool `team_work` is reserved in `scout.agent.RESERVED_TOOLS` (cannot be shadowed by registered research tools) and is offered **only** to active child researchers inside a live, opted-in `TeamSession`.
  - Standalone resumed child records outside an active parent team never receive or execute `team_work`.
  - When a child's no-progress guard enters finishing mode, `team_work` is automatically removed from offered tools.

## 2. Architecture & Lifecycle

### Parent-owned state and in-memory synchronization

- **Persistent state:** The parent owns serializable, bounded `rec.state["team_board"]` (schema version `1`), persisted atomically via `TaskRecord.save()` under the parent's `_files_lock` and `TeamSession._persist_lock` (strictly ordered locks, never holding the board condition lock during disk I/O).
- **In-memory synchronization:** Each `research_subtasks` fan-out in team mode creates a `TeamSession` holding a `threading.Condition(threading.RLock())`, active concurrency slot holders, planned/recruited start queues, wait/wake specifications, and reacquire queues.
- **Live context between turns:** `Scout._prompt_messages()` appends an ephemeral, read-only, sanitized snapshot via `team.prompt_message()` / `team.for_model(state)` wrapped in explicit untrusted-data markers (`<<<TEAM BOARD: ...>>> ... <<<END OF TEAM BOARD>>>`). Old board snapshots are never appended to persisted `rec.messages`.
- **Automatic in-flight discoveries:** In addition to explicit `team_work(action="post" | "update" | "gap")` calls, successful `save_to_library` calls by active team researchers record a compact `saved` finding on the board before the worker calls `finish` (without altering library filing, evidence, or verification).

### Read-only sanitized view: `team.for_model(state: dict) -> dict`

`scout.team.for_model(state)` is a read-only, side-effect-free projection suitable for both CLI display and planner prompts:

- Returns `{}` when `state` has no `team_board`.
- Never mutates `state` or `state["team_board"]`.
- Filters out expired claims, replaces arbitrary URLs with opaque references (`ref:<12-hex>`), strips prompt-like markers, and enforces `MAX_MODEL_VIEW_CHARS` (`3500` chars) while preserving core status, active claims, and `notice`.

### `team_work` Tool Actions

| Action | Purpose | Key parameters |
| --- | --- | --- |
| `status` | Read current sanitized `for_model` board view | — |
| `update` | Record short in-flight progress status | `detail` |
| `post` | Share a discovery before worker finish | `summary`, `source_id` (DOI/arXiv/opaque `ref:`), `kind` (`discovery`\|`saved`\|`lead`\|`note`) |
| `gap` | Record an open gap or source conflict, or resolve one | `kind` (`gap`\|`conflict`), `topic`, `detail`, `source_ids` (up to 4), or `resolve_id` |
| `claim` | Atomically claim a source/retrieval work key (or explicit independent check) | `target`, `kind` (`source`\|`retrieval`\|`topic`\|`verify`), `label`, `ttl_seconds`, `independent_check` |
| `release` | Atomically release a claim owned by this worker | `target`, `outcome` (`done`\|`abandoned`\|`blocked`) |
| `recruit` | Queue a bounded, distinct follow-up question at the parent | `question`, optional short `handoff` |
| `wait` | Event-based bounded wait releasing active capacity (0 engine slots held) | `wait_for` (`board`\|`part`\|`claim`\|`any`), `target`, `since_rev`, `seconds`, `detail` |
| `retire` | Release all active claims early before calling `finish` (normal `finish` also retires automatically) | `detail` |

### Scheduler: Recruitment, Concurrency, Wait/Wake, and Retirement

- **Bounded parent-queued recruitment:** Workers cannot call `research_subtasks` or launch nested fan-outs. `team_work(action="recruit")` validates the follow-up question with `scout.subtasks` repair/refusal rules, rejects duplicates (normalized equality or word-set Jaccard overlap `>= 0.85`), rejects requests once the fan-out reaches `MAX_PARTS = 6` total parts (planned + recruited) or when parent time is exhausted, and queues accepted recruits at the parent **behind** queued planned parts so planned work is never silently dropped or starved.
- **Dynamic concurrency:** On every scheduler tick, the parent re-evaluates `Scout._parallel()` and clamps concurrency to `[1, engines.SUB_PARALLEL_MAX]` (`1..4`). If capacity increases mid-fanout, queued or reacquiring parts start promptly; if capacity decreases, no new slot is granted until active holders drop below the new bound.
- **Event-based wait/wake & capacity release:**
  - `team_work(action="wait")` runs in the worker's own thread (outside the model client and outside `resilience._POOL`), holding **zero engine slots**.
  - Before parking, it checks for immediate satisfaction (`since_rev`, terminal part, free claim) and checks for deadlock (no remaining peers -> `no_peers`; all remaining peers also waiting -> wakes team with `deadlock_avoided`).
  - While parked in `waiting`, the worker releases its active concurrency slot so queued parts can start even when `parallel == 1`.
  - Waking occurs via `threading.Condition` signals on matching substantive updates, claim release/expiry, peer completion/stall, deadlock avoidance, parent stop, worker deadline, or bounded timeout — with no busy loop.
  - Before returning to the worker's next step or model turn, the worker safely reacquires an active concurrency slot in FIFO `reacquire_queue` order (respecting the current `parallel` bound).
- **Retirement, stall, stop, and resume:**
  - Normal `finish`, error exit, retry transition, explicit `retire`, stall give-up (`sub_stall_seconds`), and parent stop (`scout stop` / `SIGTERM`) all release every claim owned by the part and wake waiting peers.
  - Waiting and reacquiring parts are parked (not falsely flagged stalled while waiting for running peers or capacity), while active running parts remain strictly subject to `sub_stall_seconds`.
  - When parent time expires (`_sub_minutes() is None`) or parent stops, remaining queued parts are explicitly drained and reported as `unserved`.
  - On parent resume (`Scout.run()`), `team.release_stale()` releases any leftover active leases from an interrupted run (`stale_release` revision), marks interrupted `running`/`waiting`/`retiring` parts as `stale` and `queued` parts as `unserved`, clears `active_run_id`, and preserves prior findings/gaps.

## 3. State Schema (`rec.state["team_board"]`, Version 1)

| Field | Type | Description |
| --- | --- | --- |
| `version` | `int` | Schema version (`1`). |
| `fanout` | `int` | Monotonic fan-out sequence number within this task. |
| `next_part` | `int` | Monotonic counter generating synthetic part IDs (`p1`, `p2`, ...). |
| `next_finding` | `int` | Monotonic counter generating finding IDs (`f1`, `f2`, ...). |
| `next_gap` | `int` | Monotonic counter generating gap/conflict IDs (`g1`, `g2`, ...). |
| `next_recruit` | `int` | Monotonic counter generating recruit audit IDs (`r1`, `r2`, ...). |
| `revision` | `int` | Monotonic integer revision bumped on every board mutation. |
| `active_run_id` | `str \| None` | Run nonce while a fan-out is live; `None` when closed/idle. Used to detect stale leases on restart. |
| `updated_at` | `float` | Unix timestamp (rounded to ms) of last mutation. |
| `parts` | `dict[str, dict]` | Map keyed by synthetic `part_id` (`p1`..). Each entry holds `part_id`, `n`, `fanout`, `question`, `origin` (`planned`\|`recruited`), `parent_part_id`, `handoff`, `status` (`queued`\|`running`\|`waiting`\|`retiring`\|`done`\|`partial`\|`failed`\|`stalled`\|`stopped`\|`unserved`\|`stale`), `detail`, `waiting_for`, `task_id`, `saved`, `steps`, `updated_at`, `run_id`. |
| `findings` | `list[dict]` | Bounded list of discoveries: `id`, `part_id`, `source_id`, `summary`, `kind` (`discovery`\|`saved`\|`lead`\|`note`), `rev`, `at`. |
| `gaps` | `list[dict]` | Bounded list of gaps/conflicts: `id`, `part_id`, `kind` (`gap`\|`conflict`), `topic`, `detail`, `source_ids`, `status` (`open`\|`resolved`), `resolved_by`, `rev`, `at`. |
| `claims` | `dict[str, dict]` | Active leases keyed **only** by hash (`c:<16-hex>`), never raw text. Each entry holds `key`, `label`, `kind`, `owner`, `run_id`, `independent_check`, `claimed_at`, `expires_at`, `rev`. |
| `recruits` | `list[dict]` | Bounded audit log of recruit requests: `id`, `by_part_id`, `question`, `handoff`, `status` (`queued`\|`started`\|`done`\|`partial`\|`failed`\|`stalled`\|`stopped`\|`refused`\|`unserved`\|`stale`), `assigned_part_id`, `reason`, `rev`, `at`. |
| `revisions` | `list[dict]` | Bounded append-only revision trail tail: `rev`, `at`, `part_id`, `op`, `target`, `summary`. |
| `revisions_dropped` | `int` | Count of oldest revision entries pruned to stay within limits. |
| `findings_dropped` | `int` | Count of oldest findings pruned to stay within limits. |
| `gaps_dropped` | `int` | Count of oldest gaps pruned to stay within limits. |

## 4. Limits & Constants (`scout/team.py`)

| Constant | Value | Meaning |
| --- | --- | --- |
| `SCHEMA_VERSION` | `1` | `rec.state["team_board"]` schema version |
| `MAX_PARTS` | `6` (`subtasks.MAX_PARTS`) | Maximum total parts per fan-out (planned + recruited combined) |
| `MAX_CONCURRENCY` | `4` (`engines.SUB_PARALLEL_MAX`) | Hard upper bound on concurrently active team workers |
| `MAX_BOARD_PARTS` | `24` | Max stored part entries retained across multiple fan-outs in one task |
| `MAX_FINDINGS` | `40` | Max findings stored on the board |
| `MAX_GAPS` | `30` | Max gaps/conflicts stored on the board |
| `MAX_ACTIVE_CLAIMS` | `32` | Max simultaneous active claim leases |
| `MAX_INDEPENDENT_CHECKS` | `2` | Max concurrent explicit `independent_check` claims per base key |
| `MAX_RECRUITS_LOG` | `24` | Max recruit request audit entries stored |
| `MAX_REVISIONS` | `80` | Max revision trail entries retained |
| `MAX_SOURCE_IDS_PER_GAP` | `4` | Max source IDs attached to one gap or conflict |
| `MAX_QUESTION_CHARS` | `300` | Max question length stored in board summaries |
| `MAX_HANDOFF_CHARS` | `300` | Max short handoff length for a recruited part |
| `MAX_DETAIL_CHARS` | `240` | Max length of status/gap/wait/recruit detail strings |
| `MAX_SUMMARY_CHARS` | `280` | Max length of one finding summary |
| `MAX_TOPIC_CHARS` | `120` | Max length of one gap/conflict topic |
| `MAX_LABEL_CHARS` | `100` | Max length of one claim label |
| `MAX_SOURCE_ID_CHARS` | `120` | Max length of a normalized source ID |
| `MAX_CLAIM_KEY_CHARS` | `120` | Max length of a normalized claim key |
| `MAX_REV_TARGET_CHARS` | `80` | Max length of a revision target tag |
| `MAX_REV_SUMMARY_CHARS` | `160` | Max length of a revision one-line summary |
| `MAX_BOARD_BYTES` | `32,768` (32 KiB) | Hard serialized UTF-8 byte bound for `rec.state["team_board"]` |
| `MAX_MODEL_VIEW_CHARS` | `3,500` | Hard compact JSON char cap for `for_model(state)` |
| `MODEL_RECENT_REVISIONS` | `10` | Revision tail count shown in `for_model(state)` |
| `MODEL_MAX_FINDINGS` | `12` | Latest findings count shown in `for_model(state)` |
| `MODEL_MAX_GAPS` | `10` | Gaps/conflicts count shown in `for_model(state)` |
| `DEFAULT_CLAIM_TTL_SECONDS` | `180.0` | Default claim lease duration |
| `MIN_CLAIM_TTL_SECONDS` | `5.0` | Minimum claim lease duration |
| `MAX_CLAIM_TTL_SECONDS` | `600.0` | Maximum claim lease duration |
| `DEFAULT_WAIT_SECONDS` | `20.0` | Default bounded wait duration |
| `MIN_WAIT_SECONDS` | `0.05` | Minimum bounded wait duration |
| `MAX_WAIT_SECONDS` | `120.0` | Maximum bounded wait duration |
| `WAIT_DEADLINE_RESERVE` | `15.0` | Worker deadline reserve preserved when clamping wait duration |
| `RECRUIT_DUP_OVERLAP` | `0.85` | Meaningful-word Jaccard overlap threshold for duplicate recruit rejection |

## 5. What the User Sees

- **During a team fan-out:**
  - Parent notifications report `research_subtasks (team): <N> parts, <K> at a time`, plus existing `[sub N]` progress, stall, stop, and unserved notices.
  - Parent's `task.json` is updated safely in-flight with `state["team_board"]`, allowing external tools or CLI inspection via `scout.team.for_model(rec.state)` to display live part assignments, statuses, active claims, discoveries, open gaps/conflicts, recruit statuses, and the recent revision tail.
- **After a team fan-out:**
  - The parent's `research_subtasks` tool result includes each planned and recruited part (with `part_id`, `origin`, `status`, `saved`, `steps`, `summary`), explicit notes whenever parts ended `unserved`, `partial`, or `stalled`, and a compact `team` summary object with counts (`planned`, `recruited`, `done`, `partial`, `stalled`, `unserved`, `failed`, `findings`, `open_gaps`, plus part-ID lists for `partial_parts`, `stalled_parts`, `unserved_parts`).
  - On its synthesis turn, the parent receives the sanitized `for_model` view so its final report can synthesize discoveries and honestly report gaps, conflicts, partial, stalled, and unserved work.

## 6. Safety & Invariants

1. **Task-scoped isolation:** `team_board` exists strictly inside one parent `TaskRecord.state`. Nothing is written to `$SCOUT_HOME` or shared across tasks.
2. **Secret scrubbing with zero bypass:** Every text field passes through the parent task's `redact.Secrets` scrubber **before** entering the in-memory board, before siblings see it, and before persistence. All dynamic dict keys in `claims` are hashed (`c:<16-hex>`) and part keys are synthetic (`p1`..), so `TaskRecord.save()`'s `scrub_record()` also scrubs retroactively added secrets across every stored value.
3. **No arbitrary URLs or raw tool arguments:** DOI (`doi:...`) and arXiv (`arxiv:...`) identifiers are normalized cleanly; arbitrary URLs (`http(s)://`, `www.`, schemeless `host.tld/path`, etc.) are replaced with deterministic opaque hashes (`ref:<12-hex>`) in `source_id`/`claim` keys and `[url omitted]` in prose. Raw tool arguments are never stored on the board.
4. **Prompt-injection containment:** All board text and recruited handoffs are flattened to single plain lines with control chars, code fences, role/template tags, and delimiter spoofing stripped, and delivered inside marked data-only blocks (`BOARD_BEGIN`/`BOARD_END`, `HANDOFF_BEGIN`/`HANDOFF_END`). Free-text notes never trigger trusted actions, route changes, or safety bypasses.
5. **No evidence/library/verification alteration:** Board notes and findings are coordination metadata only — never treated as verified evidence (`scout/evidence.py`), never filed directly to the library (`scout/library.py`), and never bypass claim/file verification (`scout/verify.py`, `scout/filecheck.py`, `scout/proof.py`).
6. **Inherited guards & no untrusted escalation:** Recruited workers are spawned exclusively by the parent through `_run_sub` and inherit the parent's exact `routes`, `approvals`, `save_task_id`, `redact.Secrets`, browser `_guards`/`_secret_domains`, `SUB_EXCLUDED` tool restrictions (no `research_subtasks`, `request_approval`, `hand_to_human`, `sign_in`, `sign_up`, browser/desktop/vision/playbook/computer-use tools, or `vpn_region`), and parent stop/time controls. Scout never self-schedules tasks or jobs.
7. **Repeat-call safety:** Standard R4 identical-call limiting still applies to `team_work`, preventing workers from busy-polling identical `status` or `wait` calls.

## 7. Known Limitations

- **Opt-in wiring:** This module reads `rec.state["team_mode"] is True`; CLI flags and `scout show` formatting are integrated separately.
- **No live cross-process sharing:** Coordination occurs across threads inside one parent process during an active fan-out; after a crash or stop, in-flight leases are treated as stale and released on resume rather than reattached to dead threads.
- **Per-fan-out cap:** `MAX_PARTS = 6` bounds each `research_subtasks` fan-out (planned + recruited). If a parent starts with 6 planned parts, no additional recruits can be accepted in that fan-out.
- **Offline verification only:** All V2.1 team regressions run offline with scripted fake models and mock HTTP transports; live multi-part runs against Strata and external sources require separate live validation.
