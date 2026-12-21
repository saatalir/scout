# Online Scout — Version 2 build progress

The orchestrator keeps this file current on `v2` and pushes it whenever it changes. The plan is [V2.md](V2.md); its State column changes only when a package is merged.

**If the build is stopped and started again:** read this file, then `git log v2`, then the builder's branch named below, and carry on from the next step. A package that already has commits is not started again unless the commits are unusable; if they are, say so here.

Last updated: 2026-12-21.

## State: running again (2026-12-21)

The user said to continue on 2026-12-21, and asked that everything be built modular and extensible so cases can be added later: the briefs now ask for one table or registry per varying part and an AGENTS.md §5 row per extension point. The approval question below was not answered; the build goes on with the stricter rule that is on the branch (the safer of the two), and R6 follows it. It can still be changed.

Group 1 (Q1–Q4) is merged into `v2` (`fa4c0d7`, 574 tests pass) and pushed. The Q9 builder is running on its own branch from `v2` (brief: [V2-brief-q9.md](V2-brief-q9.md)). The group 2 (Q5–Q8) builder is running on `t3/v2-stage1-q5-q8-download-report-checks`, from `v2` at `07e8b00`.

**Open question for the user (approval mode on resume).** Q1 makes `resume` compare `--approvals` with the record, so the record now stores the mode a task started with. The builder made the record the only source on resume. Then a task started under `auto` keeps approving its own actions after the user tightens `SCOUT_APPROVALS`, and AGENTS.md rule 18 says a scheduled session follows `SCOUT_APPROVALS`. The fix commit (`6a4ae4b`) therefore uses, on each resumed run, the stricter of the record's mode and the current `SCOUT_APPROVALS` (deny over ask over auto) and prints a note. The catch: a task started with `run --approvals auto` while `SCOUT_APPROVALS=ask` goes back to `ask` on resume, as in Version 1; to resume it under `auto` the setting must allow `auto` too. The other choice is that the record alone decides. The user has not answered; on 2026-12-21 the build continued with the stricter rule.

## Stage 1, group 1: Q1–Q4 (run control) — merged into `v2` on 2026-12-21 (`fa4c0d7`)

| Package | Built (on the builder's branch) | Reviewed | Merged into `v2` |
| --- | --- | --- | --- |
| Q1 Flags and startup check | Yes, `19417a7`; first-round fixes in `6a4ae4b` | Three times; all findings fixed (`6a4ae4b`, `093de63`, `b66e35e`) | Yes, `fa4c0d7` |
| Q2 Pause reasons | Yes, `d56598a`; first-round fixes in `6a4ae4b` | Three times; all findings fixed (`6a4ae4b`, `093de63`, `b66e35e`) | Yes, `fa4c0d7` |
| Q3 Liveness | Yes, `a64756b`; first-round fixes in `6a4ae4b` | Three times; all findings fixed (`6a4ae4b`, `093de63`, `b66e35e`) | Yes, `fa4c0d7` |
| Q4 Logs and scratch | Yes, `ec8c912`; first-round fixes in `6a4ae4b` | Three times; all findings fixed (`6a4ae4b`, `093de63`, `b66e35e`) | Yes, `fa4c0d7` |

- **Builder:** Claude Opus, on branch `t3/v2-stage1-q1-q4-builder`, started from `v2` at `5bc40d0`. Finished; its last commit is `ec8c912`, and the branch now ends at the fix commit `6a4ae4b`. At `ec8c912` 536 tests pass there (493 existing, 43 new in `tests/test_v2_stage1.py`). Nothing is pushed. Worktrees are listed by `git worktree list` (paths stay out of the repository, AGENTS.md rule 7).
- **Reviewer:** Gemini Neon reviewed `5bc40d0..ec8c912` and reported 13 findings (F1–F13). It ran the suite (536 passed) and changed nothing.
- **Baseline:** 493 tests pass on `v2` at `5bc40d0`.
- **Fixes, first round:** applied by the orchestrator as one commit on top of `ec8c912`, on the builder's branch, in the builder's worktree (never in the main checkout): `6a4ae4b`. 560 tests pass on the branch. Every new test fails on the unfixed code, but three fixes have no test of their own (R3 below); the commit message's "each fix has a test that fails without it" is too strong.
- **Second review:** Gemini Neon reviewed `ec8c912..6a4ae4b` on branch `t3/review-v2-q1-q4-fixes` (it committed nothing) and ran the suite (560 passed). Of the first-round items it found F2–F5, F8–F12, O2 and O4 fixed, F1 and F6 partly fixed (R1, R2), F7 and F13 fixed but partly untested (R3), and the rejection in F13 defensible. It judged that the new wording of rules 5 and 18 does not weaken them. Its new findings are R1–R6 below.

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

Second-round findings (each checked against the code at `6a4ae4b`; all fixed in `093de63` as planned, R6 with the stricter rule):

| Id | Finding | Decision |
| --- | --- | --- |
| R1 | Q2, medium: the model client is built with `max_retries=1` (`scout/llm.py`, from Version 1), so the SDK repeats every timed-out request once before `_model_turn` sees it. The 30/60/120 s schedule then sends 8 requests where 4 are meant and takes twice as long; a research turn past the deadline sends 2 | **Real.** Planned: a planner turn asks the client for no retry of its own (`LLM.chat(max_retries=0)` through `with_options`); the other roles keep the one retry, since nothing else retries them. A test through a real `LLM` whose transport times out. |
| R2 | Q1, medium: `_resume_flags` sets `rec.approvals` (and `rec.tor`) in memory from a flag when the record has none, before the skip checks. A skipped unattended campaign then saves that mode with its skip note, and the "sets it to …" note is printed for runs that never start | **Real.** Planned: `_resume_flags` changes nothing; a value taken from a flag is applied, and its note printed, when the run starts. An unattended task with no Tor choice stays skipped (it must be run once by hand, as `schedule` already says). |
| R3 | Medium: no test for three first-round fixes (the startup check closing its client; the log file closed on early exits; `start_local` actually using `browser_tmpdir_fits`), none for the stricter approval rule under `--unattended`, none for a skipped unattended campaign whose record has no mode | **Real.** Planned: add the five tests. |
| R4 | Low: `_without_keys` removes keys in set order; when one key is the start of the other, the rest of the longer one can stay visible | **Real.** Planned: longest key first. |
| R5 | Low: `pending_approval` is not cleared when a campaign ends inside `_begin_session` (the task returns before the line that clears it) | **Real.** Planned: clear it before `_begin_session`. |
| R6 | Improvement: `Scout(record)` called without a policy takes `SCOUT_APPROVALS` alone and ignores a stricter mode in the record (the command line always passes one) | **Open with the approval question above.** Planned once the user has answered: the record bounds a direct caller too. |
| — | Wording: rule 5 now says "a run never approves more than the setting allows now"; `run --approvals` may set a new task's own mode | **Real.** Planned: "a resumed run". |

- **Third review:** Gemini Neon reviewed `6a4ae4b..093de63` (572 passed) and found R1–R6 and the wording fixed, with no high or medium findings. Its small findings were fixed by the orchestrator in `b66e35e`: the "is stricter" note is printed only when the run starts, after the notes of flags taken then (low); the AGENTS.md §5 row names the flag on `run` and `resume` (improvement); tests close their clients and server (improvement). It also found an older bug: an attended `resume` of a record with no Tor choice and no flag saved the approval mode and then failed to start. Now the Tor question is asked first (rule 3), before anything is written. 574 tests pass on the branch and on the merge.
- **Merged** into `v2` with a merge commit, `fa4c0d7`, and pushed. The State of Q1–Q4 in V2.md is Merged.

## Stage 1, group 2: Q5–Q8 (integrity and hints) — built; review running; not merged (branch `t3/v2-stage1-q5-q8-download-report-checks`, from `07e8b00`)

- **Builder:** Claude Opus, one commit per package: `b9fe1cc` Q5 (download gate, `fetch_range`), `14bfb03` Q6 (`scout/filecheck.py`), `b240e67` Q7 (`scout/subtasks.py`, stall timeout), `feafbbb` Q8 (`scout/hints.py`). 644 tests pass there (574 + 70). Deviations it reported: Q6 skips its model call when the report names nothing saved (a word list), and may run up to 60 s past `_check_report`'s limit; no ZIP trailer check. It changed inputs of three existing test files (questions of 3 words or more for Q7; one test now reads planner calls only); their checks are unchanged.
- **Orchestrator's own note:** the brief's "fewer than 3 words" refusal rejects ordinary two-word sub-topics ("salt caverns"); to be relaxed to fewer than 2 words with the review fixes.
- **Review** of `07e8b00..feafbbb` by Gemini Neon is running.

Starts from `v2` after group 1's merge, with 574 tests passing there. One builder, then one review, as for group 1.

The builder brief is written and kept in [V2-brief-q5-q8.md](V2-brief-q5-q8.md), with the points the package rows leave open already decided (the builder records them in its commit messages). Three things are filled in before it is sent: the path of the main checkout, the commit of `v2` it starts from, and the number of tests passing there.

In short: Q5 puts the body checks into `verify_bytes` and the HTTP checks into `download_file`, with one small ranged-request primitive for F1 and no chunk loop; Q6 lets one extractor call list what a report says was saved while code decides from the record, the library and the file's own text; Q7 repairs or refuses sub-task payloads in one function and reports a part with no progress for 600 s as `stalled`; Q8 records each gate denial as a hint (what, why, what would unlock it) and shows the hints to a resumed run and to a new task that carries them.

## Stage 1, Q9 (vision coordinates) — built, reviewed four times, fixed four times; fifth review running; not merged

Branch `t3/v2-q9-vision-coords`, from `v2` at `7abb66e` (brief: [V2-brief-q9.md](V2-brief-q9.md)).

- **Builder:** Claude Opus, one commit, `d523def` (528 tests pass there: 493 + 35). A conventions table in the new `scout/vision_coords.py`, the setting `SCOUT_VISION_COORDS` (grid by default), the element check `labels_agree`, the eval through `vision.locate`/`vision.look`, two small-target cases kept out of the gate score (`CaseResult.gated`), every eval `max_tokens` ≥ 512.
- **Review (Gemini Neon, `7abb66e..d523def`, 528 passed):** two high findings, both real and both caused by putting the element check before the gates: a pre-filled password's value could appear in the mismatch message (the browser's element-at-point read input values), and a "Reject all" answer that landed on "Accept all" passed the cookie gate (it read only the model's label, and the label rule let the two agree). Medium: a filled input was named by its value (false mismatches); `labels_agree` too loose ("Go"/"Google", two-word opposites) and too strict on hyphens; JSON true/false taken as coordinates. Low: `<int>` fixed in the prompt; a CAPTCHA named only by the model got a retry hint. Test gaps. All real; all fixed by the orchestrator in `5baf05c` (the "at least half the words" rule kept, an `OPPOSITES` table added). 546 tests pass there.
- **Orchestrator's own finding:** once Q9 meets group 1, the startup check would name `SCOUT_REQUEST_TIMEOUT` for a bad `SCOUT_VISION_COORDS` (it looks only for `SCOUT_ROUTER` in the error). To fix in the merge.
- **Re-review** (Gemini Neon, `d523def..5baf05c`, 546 passed): most fixed; a new high finding, real: the cookie and approval gates read only the element's first name, so a button named "Continue" for screen readers that shows "Accept all cookies" or "Place order" was clicked ungated. Medium: opposite pairs missing (submit/cancel, refuse/accept, create/delete, …) and no negation check ("Do not consent" / "Consent"); bare in/out and on/off gave false refusals. Low: a masked test, an untested placeholder, a wasted vision call, an editable area named by its content. All real; fixed by the orchestrator in `60e05fe` (every gate reads every name; opposite actions as word groups, phrase pairs and one-sided negation; typing never presses a button at the point). 560 tests pass there.
- **Third review** (Gemini Neon, `5baf05c..60e05fe`, 560 passed): two high findings, real: `vision_type` clicks the point before typing, and pressed a non-form button or (on the desktop) any button ungated; the approval summary showed only the element's first name. Medium: opposite words held by one label ("Decline consent" / "Consent"), cookie context split across names, an empty `img alt` hiding the real one. Fixed by the orchestrator in `892e76e`, with a change of approach: the label check stays a heuristic that only refuses, and the gates no longer depend on it (`vision_type` clicks only where the browser reports a field; every gate reads every name; an approval lists them). 568 tests pass there.
- **Pre-existing gaps found by the reviews, outside Q9, recorded for a later package (the computer-use stage, C-packages):** `vision_key` with Enter on a focused button outside a form, and Space on any focused button, are not gated by the submit words or the cookie gate; a planner-written `action_summary` is shown as written (the element's names are now appended).
- **Fourth review** (Gemini Neon, `60e05fe..892e76e`, 568 passed): one high finding, real: `vision_type` with no target typed into a focused submit or cookie button (a space or line break presses it). Medium: the "consent" accept word added in `892e76e` refused consent-management and decline controls. Low: a shortened label ("Cancel" for "Cancel order") read as its opposite; vision_type's approval did not list the element's names. Fixed by the orchestrator in `fc3853a` (also: a line break typed into a form field is approved first, as Enter is). 575 tests pass there.
- **More pre-existing gaps recorded for the later package:** a password field inside an iframe is not recognised (the element at the point is the iframe); clicking a `<label for>` of a submit button submits it while the label is not seen as submit-like; cookie accepts in other languages and "Enable cookies" are not caught by the vision cookie gate.
- **Fifth review** of `892e76e..fc3853a` by Gemini Neon is running.
- **Left for the user:** the engine check (the vision suite over 3 repeats under `grid`); the orchestrator runs nothing against the model server.

## Stage 2 and later

Not started. Stage 2 is the first stage that changes invariants: the user decides when it begins.
