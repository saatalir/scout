# Online Scout — Version 2 build progress

The orchestrator keeps this file current on `v2` and pushes it whenever it changes. The plan is [V2.md](V2.md); its State column changes only when a package is merged.

**If the build is stopped and started again:** read this file, then `git log v2`, then the builder's branch named below, and carry on from the next step. A package that already has commits is not started again unless the commits are unusable; if they are, say so here.

Last updated: 2026-12-16.

## Stage 1, group 1: Q1–Q4 (run control) — in hand

| Package | Built (on the builder's branch) | Reviewed | Merged into `v2` |
| --- | --- | --- | --- |
| Q1 Flags and startup check | Yes, `19417a7` | Yes; fixes in hand | No |
| Q2 Pause reasons | Yes, `d56598a` | Yes; fixes in hand | No |
| Q3 Liveness | Yes, `a64756b` | Yes; fixes in hand | No |
| Q4 Logs and scratch | Yes, `ec8c912` | Yes; fixes in hand | No |

- **Builder:** Claude Opus, on branch `t3/v2-stage1-q1-q4-builder`, started from `v2` at `5bc40d0`. Finished; last commit `ec8c912`; 536 tests pass there (493 existing, 43 new in `tests/test_v2_stage1.py`). Nothing is pushed. Worktrees are listed by `git worktree list` (paths stay out of the repository, AGENTS.md rule 7).
- **Reviewer:** Gemini Neon reviewed `5bc40d0..ec8c912` and reported 13 findings (F1–F13). It ran the suite (536 passed) and changed nothing.
- **Baseline:** 493 tests pass on `v2` at `5bc40d0`.
- **Fixes:** applied by the orchestrator as one commit on top of `ec8c912`, on the builder's branch, in the builder's worktree (never in the main checkout): `6a4ae4b`. Each fix has a test that fails without it; 560 tests pass on the branch.
- **Second review:** Gemini Neon, running, on branch `t3/v2-stage1-q1-q4-fixes-review` (it commits nothing). It reviews `ec8c912..6a4ae4b` as new code and checks each fix below.

Findings and what was decided (each checked against the code):

| Id | Finding | Decision |
| --- | --- | --- |
| F1 | Q2: a timed-out model turn is retried by the outage policy and again by the new loop in `_model_turn`, so the attempts multiply (up to 4 rounds of the policy); a closing turn retries after the time box | **Real.** Timeouts are taken out of the outage policy: one schedule (30, 60, 120 s). After the deadline a research turn is not retried and a closing turn once. |
| F2 | Q1: the startup check prints the server's error text, which can contain the key; the test's fake server never echoes it | **Real.** The configured keys are removed from the message; the test echoes the key. |
| F3 | Q2: `pending_approval` is not cleared when a task runs again, so a later Ctrl-C or `--fix` reports `approval` wrongly | **Real.** Cleared with `pause_reason` when the task runs again. |
| F4 | Q3: `ps … lstart=` prints local time, so two environments with different `TZ` disagree about the same process | **Real, low** (the daylight-saving part of the finding is wrong: the same instant prints the same). `TZ=UTC` for the `ps` call. |
| F5 | Q3: a live sub-agent has no `run.json`: `status` and `list` call it dead, `--fix` would change it (the orchestrator's O1) | **Real.** A sub-agent run writes `run.json` in its own folder. |
| F6 | Q1: `resume --unattended` writes the approval mode, rigor and campaign settings before it decides to skip (the orchestrator's O3) | **Real for the approval mode** (it is taken from the setting, so a skipped run fixed it for the task). The checks that need no model come first, and the mode is written only when the run starts. `--rigor` and the campaign values given on the command line are still kept with a campaign's skip note, as in Version 1 (an existing test relies on it). |
| F7 | A bad `--session`, `--until` or `--max-sessions` on `run` is found after the record is made, leaving a `running` record with 0 steps; the log file stays open on early exits | **Real** (older than Q1–Q4, small). Validated before the record is made; the log is closed on every exit. |
| F8 | Q3: a damaged `run.json` with pid 0, a negative pid or `true` counts as live | **Real, low.** Refused. |
| F9 | Q3: `resume` runs a task whose `run.json` is from another host, while `--fix` refuses it | **Real, low.** `resume` refuses and says what to do; `--unattended` skips. |
| F10 | Q1: any bad value in `.env` is blamed on `SCOUT_ROUTER` | **Real, low.** The message names the variable. |
| F11 | Q3: `classify` fails on a damaged `steps_at_start` | **Real, low.** Read defensively. |
| F12 | Q4: no test for `resume --log` | **Real.** Test added. |
| F13 | `--unattended` on a terminal still asks for approvals; the startup check leaves its client open | **First part rejected:** that is Version 1 behaviour, it is documented (approvals are denied without a terminal), and at a terminal a person is there to answer; outside Q1–Q4. **Second part done:** the client is closed. |
| O2 | Orchestrator, Q1: `resume` takes the approval mode from the record alone, so a task started under `auto` keeps `auto` after `SCOUT_APPROVALS` was tightened; rule 18 says a scheduled session follows `SCOUT_APPROVALS` | **Decided:** the record keeps the mode fixed at the start (the Q1 row), and a run uses the stricter of the record and the current `SCOUT_APPROVALS` (deny over ask over auto), with a note. A flag on `resume` still cannot change the record. For the user to confirm. |
| O4 | Orchestrator, Q4: a temporary local profile gets `TMPDIR` inside the task folder; on Linux Chromium aborts when its socket path under `TMPDIR` is over 108 bytes (read from Chromium's source, not run on Linux) | **Real on Linux.** `TMPDIR` is set only where the path fits; SETUP.md says so. |

- **Next step:** when the second review reports, settle its findings (small fixes go on the same branch), run the full suite, merge `t3/v2-stage1-q1-q4-builder` into `v2` with a merge commit, push, then start the group 2 builder from the new `v2`.

## Stage 1, group 2: Q5–Q8 (integrity and hints) — not started

Starts from `v2` after group 1 is merged. One builder, then one review, as for group 1.

Points the package rows leave open, decided for the builder brief (the builder records them in its commit messages):

- **Q5.** Checks on the body go into `verify_bytes`, so every way a file arrives passes them; checks on the HTTP answer go into `download_file`. A body is refused when `expected_kind`, the `Content-Type` or the file extension names a type known from its first bytes (PDF, ZIP, gzip) and the body is something else; `application/octet-stream` claims nothing. A PDF must start with `%PDF-` at byte 0 and have `%%EOF` in its last 1024 bytes. `Content-Length` must equal the bytes received on the wire. A `206` to a request without a range is refused. One small ranged-request primitive for F1: accepted only with status 206, `Content-Range: bytes start-end/total` exactly (digits only), the range asked (or the end of the file when the range reaches past it), the known total, and a body of exactly that length; a `200` is reported as its own outcome. No chunk loop (that is F1). Nothing site-specific.
- **Q6.** An inventory is built in code from `rec.files`, the library index and the files on disk (present, hash unchanged). One extractor call lists what the report says was saved and which edition it names; code decides whether each claim is true. An edition passes only when it is found in text extracted from that item's file; the agent's notes and the catalogue fields are never evidence for it. A failed claim is handled like an unsupported claim today. The check never blocks finishing when it fails itself.
- **Q7.** One function repairs what is unambiguous (a JSON-encoded string, numbered lines, objects with one text field, numbering, whitespace, duplicates) and refuses the rest with a reason (not text, empty, under 3 words, over 1,000 characters, more than 6). Fewer than 2 valid questions: nothing fans out. A part with no progress for `SUB_STALL_SECONDS` (default 600) is reported as `stalled`, the other parts go on, and its record does not stay `running`.
- **Q8.** A gate denial is a refusal by a safety gate in code (approval denied, password field, CAPTCHA or bot check, cookie accept, the desktop with Tor on, an unverified file at `save_to_library`). Each becomes one hint in the record: what, why, what would unlock it. The unlock names only what the person can do or set, never a way around a gate. A resumed run and a campaign session are told the hints once; two functions for N5 render the hints and carry them into a new record. `scout show` prints them.

## Stage 2 and later

Not started. Stage 2 is the first stage that changes invariants: the user decides when it begins.
