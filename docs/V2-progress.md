# Online Scout — Version 2 build progress

The orchestrator keeps this file current on `v2` and pushes it whenever it changes. The plan is [V2.md](V2.md); its State column changes only when a package is merged.

**If the build is stopped and started again:** read this file, then `git log v2`, then the builder's branch named below, and carry on from the next step. A package that already has commits is not started again unless the commits are unusable; if they are, say so here.

Last updated: 2026-12-16.

## Stage 1, group 1: Q1–Q4 (run control) — in hand

| Package | Built (on the builder's branch) | Reviewed | Merged into `v2` |
| --- | --- | --- | --- |
| Q1 Flags and startup check | Yes, `19417a7` | In review | No |
| Q2 Pause reasons | Yes, `d56598a` | In review | No |
| Q3 Liveness | Yes, `a64756b` | In review | No |
| Q4 Logs and scratch | Yes, `ec8c912` | In review | No |

- **Builder:** Claude Opus, on branch `t3/v2-stage1-q1-q4-builder`, started from `v2` at `5bc40d0`. Finished; last commit `ec8c912`. It reports 536 tests passing on its branch (493 existing, 43 new in `tests/test_v2_stage1.py`). Nothing is pushed. Its worktree is listed by `git worktree list` (paths stay out of the repository, AGENTS.md rule 7).
- **Reviewer:** Gemini Neon, running, on branch `t3/v2-stage1-q1-q4-review` (it commits nothing). It reviews `5bc40d0..ec8c912` against the Q1–Q4 rows of V2.md and AGENTS.md §3, and edits nothing.
- **Baseline:** 493 tests pass on `v2` at `5bc40d0`.
- **Open review findings:** the reviewer has not reported yet. The orchestrator's own reading of `5bc40d0..ec8c912` found these, to be settled together with the review:
  - **O1 (Q3, real).** A sub-agent's record says `running` and has no `run.json` (it runs inside its parent's process), so `status` and `list` call it dead while the parent is live, and `status <child> --fix` would change a live record. Planned fix: a record with `state["parent"]` takes its liveness from the parent's `run.json`.
  - **O2 (Q1, decision needed).** `resume` now takes the approval mode from the record alone. AGENTS.md rule 18 says a scheduled session runs with approvals per `SCOUT_APPROVALS`. A task started under `auto` would keep `auto` after the user tightened `SCOUT_APPROVALS`. Planned: the stricter of the record's mode and the current `SCOUT_APPROVALS` applies (deny over ask over auto), with a note; a flag on `resume` still cannot change the record.
  - **O3 (Q1, real, small).** Under `--unattended` the startup check runs before the checks that need no model (finished, hand-off, campaign ended), and a campaign session whose model server is down no longer records its skip reason (docs/RIGOR.md says it does). Planned fix: blocked checks first; a campaign records the skip; the exit status stays non-zero.
  - **O4 (Q4, real on Linux, read from Chromium's source, not run).** A temporary local profile started for a task gets `TMPDIR` inside the task folder. On Linux Chromium puts its singleton socket under `TMPDIR` and aborts when the path is longer than 108 bytes, which a task folder always is; macOS allows long paths, which is why the tests pass here. Planned fix: set `TMPDIR` only where the path fits (macOS; short paths), and say so in SETUP.md.
- **Things the builder reported outside the rows**, to be judged with the review: `resume` now uses the approval mode stored in the record; a failed startup check under `--unattended` exits 1 where a campaign used to record a skip and exit 0; `resume` refuses a task whose run is live.
- **Next step:** when the reviewer reports, check each finding against the code, fix the small real ones on a fix branch or send the larger ones back to a builder, get a fresh review after substantive fixes, run the full suite, merge into `v2` with a merge commit, and push.

## Stage 1, group 2: Q5–Q8 (integrity and hints) — not started

Starts from `v2` after group 1 is merged. One builder, then one review, as for group 1.

Points the package rows leave open, decided for the builder brief (the builder records them in its commit messages):

- **Q5.** Checks on the body go into `verify_bytes`, so every way a file arrives passes them; checks on the HTTP answer go into `download_file`. A body is refused when `expected_kind`, the `Content-Type` or the file extension names a type known from its first bytes (PDF, ZIP, gzip) and the body is something else; `application/octet-stream` claims nothing. A PDF must start with `%PDF-` at byte 0 and have `%%EOF` in its last 1024 bytes. `Content-Length` must equal the bytes received on the wire. A `206` to a request without a range is refused. One small ranged-request primitive for F1: accepted only with status 206, `Content-Range: bytes start-end/total` exactly (digits only), the range asked (or the end of the file when the range reaches past it), the known total, and a body of exactly that length; a `200` is reported as its own outcome. No chunk loop (that is F1). Nothing site-specific.
- **Q6.** An inventory is built in code from `rec.files`, the library index and the files on disk (present, hash unchanged). One extractor call lists what the report says was saved and which edition it names; code decides whether each claim is true. An edition passes only when it is found in text extracted from that item's file; the agent's notes and the catalogue fields are never evidence for it. A failed claim is handled like an unsupported claim today. The check never blocks finishing when it fails itself.
- **Q7.** One function repairs what is unambiguous (a JSON-encoded string, numbered lines, objects with one text field, numbering, whitespace, duplicates) and refuses the rest with a reason (not text, empty, under 3 words, over 1,000 characters, more than 6). Fewer than 2 valid questions: nothing fans out. A part with no progress for `SUB_STALL_SECONDS` (default 600) is reported as `stalled`, the other parts go on, and its record does not stay `running`.
- **Q8.** A gate denial is a refusal by a safety gate in code (approval denied, password field, CAPTCHA or bot check, cookie accept, the desktop with Tor on, an unverified file at `save_to_library`). Each becomes one hint in the record: what, why, what would unlock it. The unlock names only what the person can do or set, never a way around a gate. A resumed run and a campaign session are told the hints once; two functions for N5 render the hints and carry them into a new record. `scout show` prints them.

## Stage 2 and later

Not started. Stage 2 is the first stage that changes invariants: the user decides when it begins.
