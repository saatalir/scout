# Online Scout — Version 2 build progress

The orchestrator keeps this file current on `v2` and pushes it whenever it changes. The plan is [V2.md](V2.md); its State column changes only when a package is merged.

**If the build is stopped and started again:** read this file, then `git log v2`, then the builder's branch named below, and carry on from the next step. A package that already has commits is not started again unless the commits are unusable; if they are, say so here.

Last updated: 2026-12-22 (Stage 2 started).

## State: Stage 2 under way (started 2026-12-22)

Stage 1 (Q1–Q9) is merged into `v2` and pushed: group 1 (Q1–Q4) in `fa4c0d7`, Q9 in `ec8d5d6`, group 2 (Q5–Q8) in `5f703f1`; 803 tests pass on `v2`.

On 2026-12-22 the user said to start Stage 2 (Strata comes later) and decided the approval question: **each task decides** (a task's own mode applies on every run; the stricter rule goes), and they want **fewer approvals and less strict modes in general**. Recorded in V2.md §2 and §3; it is built in S4.

**Dependencies added** (2026-12-22, by the orchestrator, for S2's encrypted vault and OS keyring as V2.md §2 decided): `cryptography` and `keyring`, in `pyproject.toml` and installed into the virtualenv (`uv pip install`).

**Groups of Stage 2** (V2.md §6 order S2 → S1 → S3 → S4 → S6 → S5; S4's policy part and S6 do not need the vault, so they run beside it):

| Group | Packages | Brief | Builder branch | State |
| --- | --- | --- | --- | --- |
| A | S2 vault, S1 site profiles | [V2-brief-s1-s2.md](V2-brief-s1-s2.md) | `t3/stage2-vault-site-profiles` (from `c92dd5f`); builder done: `a086053` S2, `45df26f` S1, 862 tests | **Merged** `3e5f5b3` (978 tests) |
| B | S4 approvals (with the user's decision), S6 hand-off contract | [V2-brief-s4-s6.md](V2-brief-s4-s6.md) | `t3/s4-approvals-s6-handoff` (from `c92dd5f`); builder done: `ee0b19b` S4, `b78c4e0` S6, 882 tests | **Merged** (1263 tests) |
| C | S3 `sign_in` | [V2-brief-s3.md](V2-brief-s3.md) | `t3/v2-s3-sign-in-builder` (from `9f9faf3`); builder done: `9b3aa14`, 1299 tests | Fixes `25169b4` on `t3/v2-s3-review-fixes` (1322 tests); in re-review |
| D | S5 sign-up | [V2-brief-s5.md](V2-brief-s5.md) (drafted; checked against S3 before it is sent) | — | Waits for C |

Each group: one builder (Claude Opus, own worktree), a review by Gemini Neon, fixes, a fresh review after substantive fixes, the full suite, a merge commit into `v2`, push.

On 2026-12-22 the user said to go through S3 and S5 without stopping, and that they will start Strata at some point so the engine checks (Q9's vision suite, V0) can run beside the build. The orchestrator runs nothing against the model server until the user says it is up.

**Left for the user (unchanged):** the engine check of Q9 (`python -m evals.run --suites vision --repeats 3`) and the rest of V0 on the engine; open question 2 of V2.md §7 (which sites go on the sign-up list; S5 builds the mechanism with `SCOUT_SIGNUP_DOMAINS` empty by default); S5's live check of the mailbox provider. Recorded gaps for later packages are below, under Q9 and group 2.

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

## Stage 1, group 2: Q5–Q8 (integrity and hints) — merged into `v2` on 2026-12-22 (`5f703f1`) (branch `t3/v2-stage1-q5-q8-download-report-checks`, from `07e8b00`)

- **Builder:** Claude Opus, one commit per package: `b9fe1cc` Q5 (download gate, `fetch_range`), `14bfb03` Q6 (`scout/filecheck.py`), `b240e67` Q7 (`scout/subtasks.py`, stall timeout), `feafbbb` Q8 (`scout/hints.py`). 644 tests pass there (574 + 70). Deviations it reported: Q6 skips its model call when the report names nothing saved (a word list), and may run up to 60 s past `_check_report`'s limit; no ZIP trailer check. It changed inputs of three existing test files (questions of 3 words or more for Q7; one test now reads planner calls only); their checks are unchanged.
- **Orchestrator's own note:** the brief's "fewer than 3 words" refusal rejects ordinary two-word sub-topics ("salt caverns"); to be relaxed to fewer than 2 words with the review fixes.
- **Review** (Gemini Neon, `07e8b00..feafbbb`, 644 passed): Q6 high, both real: edition numbers read from ordinary text ("Published 9 May", a printer's key on the next line, "Figure 9E"), so a wrong edition could pass; the word-list shortcut skipped the claim check for reports worded otherwise. Medium: the claim check got a second full time limit on a budget-ended task, and a misleading send-back note (Q6); the stall timeout could cut a part waiting on the model's retry schedule (Q7). Low: races at the stall boundary, an empty first text field (Q7); file types spread over four tables, capitals in `expected_kind`, an undecodable body raising (Q5); hints without a site (Q8). All fixed by the orchestrator in `65d00e2`, with the 2-word minimum for sub-task questions. A task that saved anything is now always checked; one that saved nothing is checked when its report has any of a wider, accent-folded set of words (always asking would rework the scripted turns of 17 unrelated tests). Left and recorded: the claim check's 60 s floor; the shared 8-worker pool of `run_with_time_limit` (older). 661 tests pass.
- **Re-review** (Gemini Neon, `feafbbb..65d00e2`, 661 passed): Q6 high, real: `pdf_text` flattens a PDF into one line, so the edition check's line rules did not hold on real files. Medium: edition forms missed in several languages and cases, two false positives; a hint took the browser's page as its site for a search's bot check. Low: a part given up during a timed-out turn still slept; `saved_claims` recorded when nothing was asked. Fixed by the orchestrator in `97243a8` (679 tests pass).
- **Third review** (Gemini Neon, `65d00e2..97243a8`, 679 passed): one high finding, real and older than Q8: while the desktop was the screen, the approval gate used the browser's last page as the site, so under `SCOUT_APPROVALS=auto` an allowlisted browser domain could approve a desktop action. Medium: claim side of the edition check not folded like the file side; no-break spaces; "9e" false positives in contents pages and labels. Fixed by the orchestrator in `582f583` (700 tests pass) and merged without a fourth review: the gate fix is one line with a test, the rest narrows a heuristic.
- **Merged** with a merge commit, `5f703f1`. Conflicts with Q9 in `scout/vision.py` were resolved by keeping both (Q9's gate order, Q8's denial hints, also at the refusals Q9 added). 803 tests pass on the merge.
- **Recorded for later:** the claim check's 60 s floor past `_check_report`'s limit; the shared 8-worker pool of `run_with_time_limit` (hung tools hold workers; older); a bare "2e." in prose can read as an edition; `pdf_candidates` downloads a failed binary twice; SETUP.md §13's "not built yet" list is stale.

Starts from `v2` after group 1's merge, with 574 tests passing there. One builder, then one review, as for group 1.

The builder brief is written and kept in [V2-brief-q5-q8.md](V2-brief-q5-q8.md), with the points the package rows leave open already decided (the builder records them in its commit messages). Three things are filled in before it is sent: the path of the main checkout, the commit of `v2` it starts from, and the number of tests passing there.

In short: Q5 puts the body checks into `verify_bytes` and the HTTP checks into `download_file`, with one small ranged-request primitive for F1 and no chunk loop; Q6 lets one extractor call list what a report says was saved while code decides from the record, the library and the file's own text; Q7 repairs or refuses sub-task payloads in one function and reports a part with no progress for 600 s as `stalled`; Q8 records each gate denial as a hint (what, why, what would unlock it) and shows the hints to a resumed run and to a new task that carries them.

## Stage 1, Q9 (vision coordinates) — merged into `v2` on 2026-12-21 (`ec8d5d6`)

Branch `t3/v2-q9-vision-coords`, from `v2` at `7abb66e` (brief: [V2-brief-q9.md](V2-brief-q9.md)).

- **Builder:** Claude Opus, one commit, `d523def` (528 tests pass there: 493 + 35). A conventions table in the new `scout/vision_coords.py`, the setting `SCOUT_VISION_COORDS` (grid by default), the element check `labels_agree`, the eval through `vision.locate`/`vision.look`, two small-target cases kept out of the gate score (`CaseResult.gated`), every eval `max_tokens` ≥ 512.
- **Review (Gemini Neon, `7abb66e..d523def`, 528 passed):** two high findings, both real and both caused by putting the element check before the gates: a pre-filled password's value could appear in the mismatch message (the browser's element-at-point read input values), and a "Reject all" answer that landed on "Accept all" passed the cookie gate (it read only the model's label, and the label rule let the two agree). Medium: a filled input was named by its value (false mismatches); `labels_agree` too loose ("Go"/"Google", two-word opposites) and too strict on hyphens; JSON true/false taken as coordinates. Low: `<int>` fixed in the prompt; a CAPTCHA named only by the model got a retry hint. Test gaps. All real; all fixed by the orchestrator in `5baf05c` (the "at least half the words" rule kept, an `OPPOSITES` table added). 546 tests pass there.
- **Orchestrator's own finding:** once Q9 meets group 1, the startup check would name `SCOUT_REQUEST_TIMEOUT` for a bad `SCOUT_VISION_COORDS` (it looks only for `SCOUT_ROUTER` in the error). To fix in the merge.
- **Re-review** (Gemini Neon, `d523def..5baf05c`, 546 passed): most fixed; a new high finding, real: the cookie and approval gates read only the element's first name, so a button named "Continue" for screen readers that shows "Accept all cookies" or "Place order" was clicked ungated. Medium: opposite pairs missing (submit/cancel, refuse/accept, create/delete, …) and no negation check ("Do not consent" / "Consent"); bare in/out and on/off gave false refusals. Low: a masked test, an untested placeholder, a wasted vision call, an editable area named by its content. All real; fixed by the orchestrator in `60e05fe` (every gate reads every name; opposite actions as word groups, phrase pairs and one-sided negation; typing never presses a button at the point). 560 tests pass there.
- **Third review** (Gemini Neon, `5baf05c..60e05fe`, 560 passed): two high findings, real: `vision_type` clicks the point before typing, and pressed a non-form button or (on the desktop) any button ungated; the approval summary showed only the element's first name. Medium: opposite words held by one label ("Decline consent" / "Consent"), cookie context split across names, an empty `img alt` hiding the real one. Fixed by the orchestrator in `892e76e`, with a change of approach: the label check stays a heuristic that only refuses, and the gates no longer depend on it (`vision_type` clicks only where the browser reports a field; every gate reads every name; an approval lists them). 568 tests pass there.
- **Pre-existing gaps found by the reviews, outside Q9, recorded for a later package (the computer-use stage, C-packages):** `vision_key` with Enter on a focused button outside a form, and Space on any focused button, are not gated by the submit words or the cookie gate; a planner-written `action_summary` is shown as written (the element's names are now appended).
- **Fourth review** (Gemini Neon, `60e05fe..892e76e`, 568 passed): one high finding, real: `vision_type` with no target typed into a focused submit or cookie button (a space or line break presses it). Medium: the "consent" accept word added in `892e76e` refused consent-management and decline controls. Low: a shortened label ("Cancel" for "Cancel order") read as its opposite; vision_type's approval did not list the element's names. Fixed by the orchestrator in `fc3853a` (also: a line break typed into a form field is approved first, as Enter is). 575 tests pass there.
- **More pre-existing gaps recorded for the later package:** a password field inside an iframe is not recognised (the element at the point is the iframe); clicking a `<label for>` of a submit button submits it while the label is not seen as submit-like; cookie accepts in other languages and "Enable cookies" are not caught by the vision cookie gate.
- **Fifth review** (Gemini Neon, `892e76e..fc3853a`, 575 passed): no high finding. Medium: affirmative consent wordings ("Consent to all cookies", "Yes, I consent") passed the cookie gate; a focused element that does not say whether it is a field skipped the submit and line-break gates. Fixed by the orchestrator in `e7f02a3` (585 tests pass).
- **Sixth review** (Gemini Neon, `fc3853a..e7f02a3`, 585 passed): no high finding. Medium: on the desktop, with no label from the model, a described consent target ("the blue Consent button") passed the cookie gate. Low: a few more consent wordings; a known non-field clicked before typing was refused. Fixed by the orchestrator in `65d8c95` (596 tests pass) and merged without a seventh review: the fixes are narrow and each has a test.
- **Merged** with a merge commit, `ec8d5d6`; with the merge the startup check names `SCOUT_VISION_COORDS` when that setting is bad (the orchestrator's own finding). 677 tests passed on the merge.
- **Left for the user:** the engine check (the vision suite over 3 repeats under `grid`); the orchestrator runs nothing against the model server.

## Stage 2

See the State section above; each group gets its own section here when it starts.

### Group A: S2 vault, S1 site profiles

- **Builder** (Claude Opus): `a086053` S2 (`scout/vault.py`: AES-256-GCM file, `KEY_SOURCES` env then OS keyring, fails closed, `Entry` masks secrets, `entry_for_url`, `otp_now`; `SCOUT_HOME`), `45df26f` S1 (`scout/site_profiles.py`: `$SCOUT_HOME/site-profiles.yaml` merged into the browser config, `move_for`, `--slot` through `FIXED_PER_TASK`, gate `site-profile-tor`). 862 tests pass.
- **Review** (Gemini Neon, `c92dd5f..45df26f`, 862 passed), each checked by the orchestrator:

| Id | Finding | Decision |
| --- | --- | --- |
| F1 | High: URL parsing: `https://evil.net\@example.com/` and `javascript:`/`mailto:`/`file:` URLs matched `example.com`; `a:b` passed as a domain | **Real** (verified). Only http(s), no backslash or userinfo in the authority |
| F2 | High: matching by registrable domain collapses unknown public suffixes (`mybank.com.uy` and `evil.com.uy` → `com.uy`; `blogspot.co.uk`); for credentials that is the unsafe direction | **Real** (verified). Design change: a stored domain is the host the user typed; a URL matches it or its subdomains; bare public suffixes refused |
| F3 | Medium: Unicode domains refused (IDNA conversion unreachable) | **Real.** IDNA-encode before matching |
| F4 | Medium: malformed vault keys accepted (base64 decoder skips garbage) | **Real.** Strict canonical format |
| F5 | Medium: the Tor hint tells the user to add a second profile for the same site, which `profile add` refuses | **Real.** Uniqueness per (site, route); a move prefers the profile of the task's route |
| F6 | Medium: `site-profiles.yaml` entries not validated (a name could put browser data inside the repository; negative port; errors not `ConfigError`) | **Real.** Validated on load |
| F7 | Medium: sub-agents lose the parent's `--slot` when the parent's browser is not open yet | **Real.** Inherit the slot |
| F8 | Medium: switching with an open session and keeping the user's tabs (rule 9) untested | **Real.** Test added |
| F9 | Low: the moved-to profile is not used on resume | **Real.** Used when it still exists and its route matches |
| F10 | Low: read-only vault calls create `SCOUT_HOME` and a lock file; `.env`'s key not loaded on that path | **Real.** Created only on write; tests never load `.env` there |
| F11 | Low: an empty `--otp` answer stores no seed silently | **Real.** An error |
| F12 | Low: a site profile's parent folder not 0700 when made by `start_local` | **Real** |
| F13 | Improvements: note before a refused `--slot`; malformed decrypted JSON; a transient keyring read error could lead to a key overwrite; campaign preflight ignores `--slot`; test gaps | **All taken** |

- **Fixes:** a Claude Opus fix builder, `4e24bb1` on `t3/stage2a-review-fixes` (953 tests): `scout/sitematch.py` holds the one matching rule; a subdomain may have its own vault entry or site profile (the most specific match wins).
- **Re-review** (Gemini Neon, `45df26f..4e24bb1`, 953 passed): F2, F4, F5, F7–F12 fixed; F1, F3, F6, F13 partly. New: R1 high, real: Python's idna codec (IDNA 2003) maps `straße.de` to `strasse.de`, another registered domain (browsers keep `xn--strae-oqa.de`); R2 medium, real: a host holding a fullwidth backslash, `%2f`, a space or a NUL still matched; R3–R6 low (entry field types, trailing newline in names, a vault at an explicit path, falsy `profiles`). Fixed by the orchestrator in `1cb53d6`: deviation characters refused (the person gives the `xn--` form), every host label checked after encoding, the rest as proposed; 25 new tests fail on `4e24bb1`; 978 pass.
- **Merged** with a merge commit, `3e5f5b3`, without a third review: the second-round fixes only refuse more (fail closed) and each has a test. 978 tests pass on the merge.

### Group B: S4 approvals, S6 hand-off contract

- **Builder** (Claude Opus): `ee0b19b` S4 (`ACTION_CLASSES` payment → identity → sign-in → no-change → irreversible; default `auto`; the record's mode alone on every run; `SCOUT_AUTO_APPROVE_PAYMENTS` retired; eval records set to `ask` in `evals/phase_tasks.py` so G1–G4 stay comparable, no check changed), `b78c4e0` S6 (`scout/handoffs.py`: structured hand-offs with ids, drop folders, verified filing, `scout handoffs`). 882 tests pass.
- **Review** (Gemini Neon, `c92dd5f..b78c4e0`, 882 passed), each checked by the orchestrator:

| Id | Finding | Decision |
| --- | --- | --- |
| F1 | High: in `auto` (now the default) a payment form clicked through vision was auto-approved (vision passes no form facts); a non-form "Complete payment" / "Verify your identity" button was clicked with no gate at all | **Real.** Vision passes the form's names and fields; any click whose texts read as payment or identity goes to the person, through one shared helper |
| F2 | High: payment, identity and change words missed `card_number`, `cardNumber`, `cc-name`, PayPal, amounts, other languages ("Jetzt bezahlen", "Personalausweis"), `/api/delete_account` | **Real.** One normaliser (camelCase, separators, accents) and wider word tables per language |
| F3 | High: `no-change` taken from DOM defaults: an SPA form with no method (DOM says get), `formmethod=post` in a search form, a cross-origin action, a `type=button`, a `javascript:` action; a cross-origin POST passed the domain limit | **Real.** `no-change` only with an explicit GET method attribute, a real submitter, no script, same host; the domain limit checks the action URL too |
| F4 | High: `scout handoffs` and `resume` (or two `handoffs`) could overwrite a live record or reopen a closed hand-off; fixed temporary file name in `TaskRecord.save` | **Real.** A per-task lock, reload inside it, save only on change; unique temporary names |
| F5 | Medium: a valid `.epub` (and other zip-based files) refused when the hand-off names that kind | **Real** |
| F6 | Medium: `safe_name` cut the extension off names over 120 characters (older, in `web.py`) | **Real** |
| F7 | Medium: two hand-offs on the same page URL deduplicated into one library item | **Real.** The hand-off URL goes in its own field when it would collide |
| F8–F11 | Low: `h["drop"]` KeyError; `request_approval` without the page URL; clobberable form properties; symlink and malformed `expected_file` edge cases | **Real**, fixed |
| F12–F14 | Improvements: note order, resume nudge wording, hand-off id in `scout handoffs`, test gaps | **Taken** |

- **Fixes:** a Claude Opus fix builder, `bfada9e` on `t3/stage2b-review-fixes` (969 tests). Judgement calls to check: a field (checkbox, radio, text box, dropdown) is judged by its own names only, not its form's (a "Mushrooms" box in an order form is not a payment); a gate-denied click now stops a playbook; the page snapshot reads forms through the prototypes (a control named `method` broke it).
- **Re-review** (Gemini Neon, `b78c4e0..bfada9e`, 969 passed): F5–F14 fixed; F1–F4 partly. New, each checked and real: R1 high, `browser_download` clicked a payment or identity button with no gate; R2 high, the form's field list was cut at 80 strings, so a card field at the end of a long form was missed; R3 high, image alt and `aria-labelledby` names missed, and **an input's `value` attribute was read (a password's too: rule 5)**; R4 high, `resume` and `scout handoffs` still race (the move to live does not hold the task lock); R5 high, Space ungated on the desktop and a line break in a payment form's editable area; R6–R9 medium (vision drops the form's action URL; no-change on a state-changing action path, a DOM-property handler, another port or scheme, a logout; more payment wordings; scripted fields and switches treated as passive); R10–R12 low.
- **Orchestrator's decision:** the word lists will never be complete (the Q9 lesson), so a structural backstop is added: a page that has a card or identity field anywhere, or a payment provider's frame, sends every committing click, submit, Enter, Space or line break on it to the person; passive field input stays free. The word fixes go in too. Delegated to a fix builder: `bf48bdc` on `t3/stage2b-review-fixes-2` (1037 tests).
- **Third review** (Gemini Neon, `bfada9e..bf48bdc`, 1037 passed): R1, R2, R4, R5–R8, R10–R12 fixed; R0, R3, R9 partly. Verified OK: no password value reaches an Action, the record, events or evidence; resume and `scout handoffs` no longer overwrite each other or run a task twice; newsletter, search, date-of-birth-only, comment and CV forms raise no approval. New, each checked: S1 high, a body-focused key press on a payment page had no page facts (auto-approved); S2 high, a payment frame reached by a redirect or nested in another frame was missed (Playwright's frame list has it); S3–S5 medium (ids in shadow roots and frames, a scripted `<select>` submitting ungated, editable-area text inside labels); S6–S7 low; W1 medium false positive ("Document number" search pages and plain document uploads read as identity pages; the user wants fewer approvals); W2 low. All narrow: delegated to a fix builder, `deffea4` on `t3/stage2b-review-fixes-3` (1078 tests). It reported one false positive left: a form field named "order" (a sort control) made a search a payment; fixed by the orchestrator in `306eca1` (a bare "order" no longer counts in a field's own descriptor; with a committing verb, in the summary, the element's names or the form's action it still does).
- **Merged** with a merge commit, without a fourth review: the third round's fixes are narrow and each has a test that fails without it. Conflicts with group A in `.env.example`, `AGENTS.md`, `scout/cli.py`, `scout/hints.py` resolved by keeping both (the slot check now runs inside resume's task lock). 1263 tests pass on the merge.

### Group C: S3 `sign_in`

- **Builder** (Claude Opus): `9b3aa14` (`scout/signin.py`: domain check with `sitematch` at every step, `FIELD_RULES`, `SUBMIT_RULES`, `OUTCOME_RULES`, `STEP_LIMIT` 4, `ATTEMPT_LIMIT` 1; secret fields masked in every screenshot; the submit as `Action(kind="sign-in")`; a CAPTCHA or a code step without a seed hands off). 1299 tests pass.
- **Review** (Gemini Neon, `9f9faf3..9b3aa14`, 1299 passed), each checked by the orchestrator, all real:

| Id | Finding | Decision |
| --- | --- | --- |
| F1 | High: the site was checked at the survey, not at the moment of typing or submitting: a user-name input handler that changes the form's action, or navigates to another site whose fields carry the same predictable tags, received the password (shown live) | Re-check page, frame and live form target right before each fill and press; tags carry a random nonce |
| F2 | High: a GET sign-in form put the password into the page URL, which the record keeps | Only an explicit POST form is filled |
| F3 | High: a sign-in frame on a payment page saw only its own frame's fields, so the sign-in was approved | Page facts from every frame |
| F4 | High: page facts that could not be read let the sign-in through | Refused (fail closed) |
| F5 | Medium: user names and codes re-rendered without autocomplete, or echoed by the site, reached snapshots, screenshots, messages and evidence | **Structural:** every secret used in a task (in memory only) is scrubbed at the choke points of everything recorded or shown to the model; field hiding widened on sign-in pages |
| F6–F8 | Medium: a rejected code with unknown wording read as success (and a dead outcome rule); a failed submit did not count toward the attempt limit; two password fields outside a form passed | Fixed as proposed |
| F9–F11, I1, I2 | Low and improvements: a duplicate hint, a multi-domain entry, test gaps, one old refusal text | Taken |
- **Fixes:** a Claude Opus fix builder, `25169b4` on `t3/v2-s3-review-fixes` (1322 tests): `scout/redact.py` (the per-task scrubber, in memory only; choke points `TaskRecord.save`, `trace.event`, `evidence.add`, the step log, tool results, messages before each model turn, `notify`, the approval question; re-armed from the vault on resume), a request guard during the sign-in, checks at the moment of each fill and press. On `9b3aa14` the reviewer's probes 4a and 4b delivered the password to the other site; with the fixes they do not. Left open by design: a script on the entry's own domain can read a filled value; a password printed as page text shows in screenshot pixels; the stricter success rule ends an account page with a field named like "code" as "could not confirm".
- **Re-review:** Gemini Neon, `9b3aa14..25169b4`, running.
