# Version 2, Stage 1, group 2 — builder brief for Q5–Q8

This is the brief the orchestrator sends to the builder (Claude Opus, in its own git worktree) for packages Q5–Q8. It is kept here so it is not lost while the build is paused; see [V2-progress.md](V2-progress.md) for where the build stands.

Before sending it, fill in three things:

- `<main checkout>`: the absolute path of the main checkout on the machine (paths stay out of the repository, AGENTS.md rule 7);
- `{{V2_HEAD}}`: the commit of `v2` the builder starts from (after group 1 is merged);
- `{{TEST_COUNT}}`: the number of tests that pass there.

The points the package rows leave open are decided in the brief, conservatively. The builder records each one it relies on in its commit messages. The reviewer (Gemini Neon) gets the commit range, the Q5–Q8 rows of [V2.md](V2.md), AGENTS.md §3 and these decisions, not the builder's conclusions.

---

You are the builder for one group of work packages in Online Scout, a local-first web agent written in Python. Build packages Q5, Q6, Q7 and Q8 of Version 2, Stage 1. Another model will review your diff afterwards, and an orchestrator will merge it, so leave the work committed on your branch and report back precisely. Do the work yourself; start no subagents.

**Start here**

1. Your working directory should be a git worktree of the repository, started from the `v2` branch at commit {{V2_HEAD}}. Check with `git log --oneline -1` and that `docs/V2.md` exists and shows Q1–Q4 as Merged. If not, stop and report that; do not try to fix the checkout yourself.
2. Read `AGENTS.md` fully. Then read `docs/V2.md` §3 and the Stage 1 table in §4. The Q5–Q8 rows are your specification and their Acceptance column is what your tests must show.
3. Read the code you will touch before changing it: `scout/tools/web.py` (`download_file`, `verify_bytes`, `sniff_kind`, `pdf_text`), `scout/verify.py` (`verify_report`, `corroborate_report`, `gather_sources`), `scout/library.py`, `scout/agent.py` (`_download`, `_register`, `_save`, `_check_report`, the finish branch of `_handle_calls`, `_final_report`, `_run_sub`, `_subtasks`, `_gate`, `_approval`, `_desktop_call`, `_web_search`, `run`), `scout/approvals.py`, the gates in `scout/browser/agent_tools.py` and `scout/vision.py`, `scout/campaign.py` (`compacted`), `scout/resilience.py` (`run_with_time_limit`, `Deadline`), and their tests (`tests/test_phase1.py` has `FakeLLM` and `mock_client`; `tests/test_verify.py`; `tests/test_subagents.py`; `tests/test_v2_stage1.py` holds the Q1–Q4 tests).

**Hard rules**

- Work only inside your own checkout. Never edit, stash, reset or commit in `<main checkout>` (the main checkout). The one thing you may use from there is its virtualenv, read-only, to run tests.
- Do not push, do not open a pull request, do not change remotes.
- No new dependencies.
- Tests must not need the network, the model server or the browser VM. A test server binds to `127.0.0.1` on a free port.
- Do not change the checks of existing eval tasks in `evals/tasks/tasks.yaml` (invariant 13).
- Old task records must keep loading and resuming: every new record field needs a default. Do not rename existing statuses.
- Every invariant in AGENTS.md §3 applies as written. In particular: tool HTTP goes through the client passed in (rule 10); no ad-hoc retry loops in tools (rule 15); nothing reaches the library unverified (rule 11); a check or a hint never weakens a gate (rules 4, 5, 14, 16).
- Nothing site-specific: the download checks are general HTTP and file-format checks. No host names, mirrors or site rules in code, tests or docs.
- Do not put machine names, addresses, users or keys into any file (rule 7), and do not read or edit `.env`.
- Stay in scope: Q5–Q8 only. The resumable chunked download is package F1 (a later stage): Q5 builds the checks it will use, not the download loop. `scout complete` is package N5: Q8 builds what it will call. Note bugs outside your scope in your report and leave them.

**Running the tests**, from your checkout root:

    <main checkout>/.venv/bin/python -c "import scout; print(scout.__file__)"
    <main checkout>/.venv/bin/python -m pytest -q

The first command must print a path inside your checkout, not the main one. If it prints the main checkout, fix how you invoke Python; do not reinstall anything into that virtualenv. All {{TEST_COUNT}} existing tests must still pass, plus yours. The full suite takes about 4 minutes.

**What to build**: follow the Q5–Q8 rows. Points the rows leave open are decided here, conservatively. Record each decision you rely on in the commit message of its package.

Q5, download gate.
- Checks on the body go into `verify_bytes`, so every way a file arrives (HTTP, the browser, the desktop) passes them. Checks on the HTTP answer go into `download_file`.
- What a body "claims" comes from three places: the caller's `expected_kind`, the response `Content-Type`, and the file extension (of the final URL, of `Content-Disposition`, of the `filename` asked for). When any of them names a file type Scout can recognise from its first bytes (PDF, ZIP and ZIP-based formats, gzip) and the body is something else (HTML, text, JSON, an unknown binary), the download is refused, and the problem names the claim and what the body is. `application/octet-stream` claims nothing. Text kinds (csv, json, text) keep today's rules.
- A PDF must start with `%PDF-` at byte 0 and must have `%%EOF` within its last 1024 bytes. Otherwise it is refused as cut off or not a PDF, before pypdf is asked.
- `Content-Length`, when the server sends one, must equal the bytes received on the wire (before content decoding; httpx counts them in `num_bytes_downloaded`). A body that is shorter or longer is refused with both numbers in the problem. If the HTTP client itself raises on a short body, the result must still be a refusal with a clear reason and no kept file.
- A `206` answer to a request that asked for no range is refused: a part is not the file.
- Ranged requests: add one small primitive that F1 will build on (for example `fetch_range(client, url, start, end, total=None)` in `scout/tools/web.py`). It sends `Range: bytes=start-end` and accepts the answer only when the status is 206, `Content-Range` matches `bytes <start>-<end>/<total>` exactly (digits only; no `*`; no other unit), the start is the one asked, the end is the one asked (or `total-1` when the range asked reaches past the end of the file, which HTTP allows), the total equals the one already known when the caller passes it, and the body is exactly `end-start+1` bytes. Everything else is refused with the header received in the reason. A `200` answer (the host ignores ranges) is reported as its own distinct outcome, so F1 can fall back to a whole-file GET. `download_file` gets no chunk loop.
- An unverified file is never kept (today's behaviour in `Scout._download` and `_register`): keep it so.
- Tests use a real local HTTP server (standard library, `127.0.0.1`, a free port) that serves: an HTML and a text error body under a `.pdf` URL and under `Content-Type: application/pdf`; tiny stub bodies; a PDF cut off before its trailer; a body shorter than its `Content-Length`; a `206` with the wrong range, with a `*` total, with the wrong body length; a `200` to a ranged request; and good answers that pass.

Q6, report check against files.
- The background: the report check once confirmed a wrong edition because it judged claims from text the agent itself had written (the notes in the library item). Whether something was saved, and which edition a file is, must be decided from the record, the library and the file's own text.
- Build an inventory in code for the task: every item in `rec.files` (front matter, whether its `file` exists on disk, whether the file's hash still equals the `sha256` recorded) plus what the library index knows (`find_existing`), since a report may truthfully say an item was already in the library.
- The claims: one call to the `extractor` role lists what the report says was saved, downloaded or filed, as JSON (title, identifier if given, whether a file is claimed, the edition words if the report names an edition). The model only lists what the report says. Code decides whether each claim is true.
- A claim fails when: no item of the task or of the library matches it (identifier first, then title); it claims a file and the matched item has none, or the file is missing on disk or its hash differs; it names an edition and the edition is not found in text extracted from that item's file (first pages; `pdf_text` with enough pages to reach the title and copyright pages). Edition matching is done in code: normalise ordinals and words ("9th", "ninth", "9e", "9/e", "edition 9"), then compare with the editions the file's text names. Found: pass. The file names a different edition: fail, and say which. The file names none, or has no extractable text: fail as "not confirmed by the file". The agent's notes, the catalogue fields and the report itself are never evidence for an edition.
- A failed claim is handled like an unsupported claim today: recorded in `rec.state["verification"]`, sent back to the planner once to fix the report (not to start new research), and named in the note when the task ends on its budget. It applies at every rigor level. Sub-agents still skip the check (`verify=False`): the parent checks the whole report.
- The check never blocks finishing when it fails itself (extractor error, unreadable JSON): it is recorded as not checked, as verification is today. The part that needs no model still runs: an item in `rec.files` whose file is missing or whose hash differs is flagged.
- Keep `_record_line` and the existing prompts unchanged, and keep the extra work small: one short extractor call (`think=False`, `max_tokens` ≥ 512), inside the existing time limit of `_check_report`.
- Tests with `FakeLLM`: a report claiming a file that is not there fails; an edition claim the file's text contradicts fails; an edition claim the file's text confirms passes; an item already in the library passes; an extractor failure blocks nothing.

Q7, sub-task payloads.
- Normalise before fan-out, in one function that returns the questions, what was repaired and what was refused with a reason. Repair what is unambiguous: `subtasks` given as a JSON-encoded string, as one string with numbered or bulleted lines, as objects with one text field (`question`, `subtask`, `task`, `query`, `objective`, `description`, `text`), nested one level; leading numbering and bullets; whitespace; exact duplicates (case and whitespace ignored). Refuse what is not: an item that is not text and has no text field, an empty item, a question too short to be one (fewer than 3 words), a question over 1,000 characters. More than 6 valid questions: keep the first 6 and list the rest as refused ("over the limit of 6"). Fewer than 2 valid questions: nothing fans out, and the error gives the reasons.
- The tool result tells the model what was repaired and refused, so it is also in the task record.
- Stall timeout: a part that shows no progress (no model turn finished, no step logged) for `SUB_STALL_SECONDS` (default 600; a constructor argument, so tests use a fraction of a second) ends as far as the parent is concerned. The parent stops waiting for it, reports the part as `stalled` with what it had done (steps, items saved, the last step), keeps the items it had saved, and goes on with the other parts, including parts not started yet. Python cannot kill a thread, so: the part gets a stop flag it checks before every model turn and tool call; whatever the abandoned thread does later must not change the parent's record; the part's own record must not stay `running` (it ends `failed`, or `partial` if it saved items, with a report that says it stalled); and two threads must never write the same record file at the same time.
- Since Q3 a part writes `run.json` in its own folder while the parent's process runs it (`liveness.running` in `_run_sub`). When the parent gives a stalled part up, that file is removed too, so `scout status` does not show the part as live.
- The stall timeout is longer than one healthy model turn or tool call by design. It does not replace the part's time budget (`SUB_MINUTES`) or the model-timeout retries of Q2.
- Tests: each malformed shape is repaired or refused with its reason; a part whose model call hangs ends as `stalled` within the timeout while the other part finishes, and the parent's result and record say so.

Q8, denial hints.
- A gate denial is a refusal made by a safety gate in code: an approval that was denied (by the person, by `deny` mode, by the payment rule, by the domain limit), a password field refused (`browser_type`, the vision tools), a CAPTCHA or bot check refused (the vision tools; a search that ended in `needs_human`), a cookie banner Scout would not accept, the desktop refused because Tor is on, and `save_to_library` refusing an unverified download. Find every such place and list them in your report. A tool-usage correction (for example `browser_click` pointing to `click_submit`) is not a denial.
- Each denial becomes one hint in the task record: when, the step, the tool, the gate, what was refused (the action summary; never a typed value), the site (registrable domain) if known, why, and what would unlock it. Identical hints are kept once. Old records load without the field.
- "What would unlock it" names only what the person can do or set: approve it when asked, a setting of the user (`SCOUT_APPROVALS`, `SCOUT_AUTO_APPROVE_DOMAINS`, `SCOUT_AUTO_APPROVE_PAYMENTS`, the Tor choice), or a hand-off to a person (a sign-in, a CAPTCHA). It never suggests a way around a gate, and the text shown to the model says these are not to be retried as they are.
- Shown to a resumed task: when a task with hints runs again, the model is told once per run, before its first turn, what was refused, why, and what would unlock it. A campaign session starts from a compacted transcript: the hints go into it too.
- Shown to a completion task: `scout complete` is package N5. Build the two things it will call: a function that renders a record's hints as text for a model, and a function that carries the hints of one record into a new record so that the new task's first turn sees them (and the new record says which task they came from). Test both through a real `Scout` run with `FakeLLM`.
- `scout show` prints the hints.
- Tests: a denied approval, a refused password field and a refused CAPTCHA each appear in the record; a resumed run and a new task carrying the hints both have them in the messages the model receives.

**Built to be extended.** The user wants to add cases later without rewriting logic. For each package, keep the parts that vary in one named table or registry, one entry per case, and the logic that reads them in one small function:
- Q5: the file signatures (kind → how its first bytes and, where it has one, its trailer are checked), and the claim sources (expected kind, Content-Type, extension). A new file type is one entry.
- Q6: the edition words and ordinals in one normaliser; each kind of claim (saved, file, edition) checked by its own function listed in one place, so a new claim kind is one function and one entry.
- Q7: the accepted text fields, the limits (3 words, 1,000 characters, 6 questions) and the stall timeout as named constants or constructor arguments; each repair a small function in one ordered list.
- Q8: one function records a denial, called by every gate; the gates and what unlocks each in one table keyed by gate. A new gate is one entry and one call.
Do not build a plugin system or anything beyond this. Add a row to AGENTS.md §5 ("Making common changes") for each of these extension points.

**Tests and docs**: offline tests for each Acceptance column, in a new `tests/test_v2_stage1b.py` unless an existing file is clearly the right home. Keep the docs current: the map and invariants text in `AGENTS.md` where a map entry changes, behaviour changes in `docs/SETUP.md` and `README.md`, and set the State of Q5–Q8 in `docs/V2.md` to **Built** with a short note. Do not edit any other part of `docs/V2.md`.

**Commits**: one per package, in the style of the existing history (look at `git log --oneline -15`). Run the full suite before each.

**Report back**: branch name and worktree path; commits (hashes and subjects); per package what you built and where; the final pytest line; every gate-denial place found for Q8; every decision you made beyond the ones above; deviations from the specification and why; anything unfinished; bugs noticed outside scope. Say plainly what you verified by running it and what you did not.
