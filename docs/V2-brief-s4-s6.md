# Version 2, Stage 2, group B — builder brief for S4 and S6

The orchestrator sends this brief to the builder (Claude Opus, in its own git worktree) for packages S4 (approvals) and S6 (hand-off contract). It is kept here in case the build is paused; [V2-progress.md](V2-progress.md) says where the build stands. The message that sends it names three things: the main checkout's path, the commit of `v2` to start from, and the number of tests passing there. Paths stay out of the repository (AGENTS.md rule 7).

**The user's decision (2026-12-22).** It changes S4.

- Each task decides its own approval mode. On resume, the record's mode alone applies; Stage 1's "stricter of the record and the current `SCOUT_APPROVALS`" rule goes.
- The user wants fewer approvals and less strict modes in general.

The orchestrator reads that as:

- `auto` is the default, as S4 already says.
- Actions that change nothing need no approval in any mode.
- Payments and identity documents still ask in every mode (the user's decision of 2026-12-16 in V2.md §2).

The hard limits do not change: no CAPTCHA solving, no passwords typed by the model, no leaving Tor.

The brief settles, conservatively, the points the package rows leave open. The builder records each decision it relies on in its commit messages. The reviewer (Gemini Neon) gets the commit range, the S4 and S6 rows of [V2.md](V2.md), AGENTS.md §3 and these decisions, but not the builder's conclusions.

---

You are the builder for one group of work packages in Online Scout, a local-first web agent written in Python. Build packages S4 (approvals) and S6 (hand-off contract) of Version 2, Stage 2, in that order. Another model will review your diff afterwards, and an orchestrator will merge it. So leave the work committed on your branch and report back precisely. Do the work yourself; start no subagents.

**Start here**

1. Your working directory should be a git worktree of the repository, started from the `v2` branch at the commit named in the message that sent you this brief. Check two things:
   - `git log --oneline -1` shows that commit.
   - `docs/V2.md` shows Q1–Q9 as Merged.

   If either is wrong, stop and report it; do not try to fix the checkout yourself.
2. Read `AGENTS.md` fully, then `docs/V2.md` §2, §3 and the Stage 2 table in §4. The S4 and S6 rows are your specification, and their Acceptance column is what your tests must show. Another builder is building S1 and S2 (site profiles, vault) at the same time, and S3 (`sign_in`) comes after both groups. Do not build either.
3. Read the code you will touch before changing it:
   - `scout/approvals.py`.
   - `scout/agent.py`: `_policy_for`, `_approval`, `_deny`, `_browser_call`, `_vision_call`, `_desktop_call`, the `hand_to_human` branch of `_handle_calls`, `run`.
   - `scout/cli.py`: `run`, `resume`, `FIXED_PER_TASK`, `_resume_flags`, the approval notes, `show`, `list`.
   - `scout/browser/agent_tools.py`: `click_submit` and its `approve` callback.
   - `scout/vision.py`: every `self.approve(...)` call.
   - `scout/playbooks.py`: the submit step.
   - `scout/hints.py`: `GATES`.
   - `scout/campaign.py`: `blocked_reason`.
   - `scout/task.py`.
   - `scout/library.py`, `scout/tools/web.py` (`verify_bytes`), `scout/filecheck.py` (the edition check), `scout/liveness.py`.
   - Their tests: `tests/test_v2_stage1.py` and `tests/test_v2_stage1b.py` hold the Stage 1 tests, and `tests/test_phase2.py`/`tests/test_phase3.py` (or whichever files hold them) the approval-gate tests.

**Hard rules**

- Work only inside your own checkout. Never edit, stash, reset or commit in the main checkout. The one thing you may use from there is its virtualenv, read-only, to run tests.
- Do not push, do not open a pull request, do not change remotes.
- No new dependencies.
- Tests must not need the network, the model server or the browser VM. A test server binds to `127.0.0.1` on a free port.
- Do not change the checks of existing eval tasks in `evals/tasks/tasks.yaml` (invariant 13).
- Old task records must keep loading and resuming: every new record field needs a default. Do not rename existing statuses.
- Every invariant in AGENTS.md §3 applies as written, except rules 5 and 18, which change as described below. The other gates never weaken:
  - passwords and CAPTCHAs are hard limits in every mode;
  - the cookie gate;
  - Tor;
  - nothing reaches the library unverified.
- Do not put machine names, addresses, users or keys into any file (rule 7), and do not read or edit `.env`.
- Stay in scope: S4 and S6 only. Note bugs outside your scope in your report and leave them.

**Running the tests**, from your checkout root:

    <main checkout>/.venv/bin/python -c "import scout; print(scout.__file__)"
    <main checkout>/.venv/bin/python -m pytest -q

The first command must print a path inside your checkout, not the main one. If it prints the main checkout, fix how you invoke Python; do not reinstall anything into that virtualenv. All existing tests must still pass, plus yours. Where an existing test asserts the old rules (the default `ask`, the stricter rule, the payments switch), change it to assert the new rule and say so in your commit message. Never weaken a test of a hard limit. The full suite takes about 4 minutes.

**What to build**: follow the S4 and S6 rows. Points the rows leave open are decided here. Record each decision you rely on in the commit message of its package.

S4, approvals.
- **The mode.**
  - `SCOUT_APPROVALS` defaults to `auto`.
  - It is only the default for a new task. `run --approvals` sets a task's own mode, and the record keeps it (Q1).
  - A resumed run, attended or unattended, uses the record's mode and nothing else. Remove the stricter rule and its note everywhere (`stricter()` in `scout/approvals.py`, `_policy_for` in `scout/agent.py`, the note in `scout/cli.py`).
  - A record with no mode (one made before Q1) takes the current setting when the run starts, as today.
  - `resume --approvals` still has to match the record (Q1's `FIXED_PER_TASK` rule).
  - `ask` with no terminal still denies.
  - **AGENTS.md:** update rules 5 and 18 and the §7 row to say that a task's own mode decides, from its first run to its last.
- **Action classes.** Put them in one ordered table in `scout/approvals.py` (`ACTION_CLASSES`).
  - **What each entry holds:** a name, a small function that recognises the action, and what happens under each mode.
  - **What a class is decided from:** an `Action` the callers pass to the policy. It holds the summary, the page URL, every name of the element (Q9 gives several) and, where the caller knows them, facts about the form (its method, whether it is a search form, the input types it holds).
  - **The callers:** extend the `approve` callback of `click_submit`, the vision tools and the playbook submit step so they pass what they know. A caller that knows nothing passes the summary and URL.
  - **Order:** the first class that matches decides.
  - **The classes:**
    1. **`payment`:** pay, buy, checkout, order, subscribe and pay, donate, billing, card numbers, in any of the action's texts.
       - It asks the person in every mode. In `deny` mode it is denied, and with no terminal it is denied.
       - `SCOUT_AUTO_APPROVE_PAYMENTS` is retired. If it is set, `run` and `resume` print a one-line note that it no longer has any effect.
    2. **`identity`:** an identity document or an identity check — passport, identity card, driving licence, national insurance or social security number, a selfie or a "verify your identity" step.
       - It asks the person in every mode, exactly as `payment` does.
    3. **`sign-in`:** signing in on a site whose vault entry matches. The caller declares it: S3's `sign_in` tool will pass `Action(kind="sign-in")` after its own domain check.
       - It needs no approval in any mode. In `deny` mode it is still allowed: a sign-in is not irreversible.
       - Add the class and its rule with a test. Nothing calls it yet.
    4. **`no-change`:** an action that changes nothing on the site — a form whose method is GET, or a search form (`role=search`, an `input type=search`), where no name of the element or of the form says send, post, delete, apply, submit an order, publish, register, confirm or the like.
       - It needs no approval in any mode, `deny` included: it is not irreversible.
       - Unknown facts never make an action `no-change`. Only a positive GET or search form with none of those words does.
    5. **`irreversible`:** everything else, as today, following the mode:
       - `auto` approves it, limited by `SCOUT_AUTO_APPROVE_DOMAINS` (empty means any site);
       - `ask` asks;
       - `deny` denies.
- **Records and hints.**
  - Every decision is recorded as today, with its class.
  - The Q8 gates and their unlock texts in `scout/hints.py` change to match: a payment or identity action needs the person, attended; the deny mode needs a new task, since a task keeps its mode; the domain limit is unchanged.
  - Remove the gates that no longer exist.
- **Tests: each class under each mode (the S4 acceptance).** Through the policy, and through at least `click_submit` on a local page:
  - a GET search form submits with no approval asked in `ask` and in `deny`;
  - a POST form with "Delete account" is approved in `auto`, asked in `ask`, denied in `deny`;
  - a "Place order" is asked even in `auto`;
  - the resume rule.

S6, hand-off contract.
- **The hand-off.**
  - `hand_to_human` takes optional structured fields beside `reason`, listed in one table so a field is easy to add:
    - `url` (filled from the browser when missing);
    - `steps` (the click path, a list of short strings);
    - `price` (text);
    - `expected_file` (kind, title, identifier such as a DOI, arXiv id or ISBN, and edition, each optional).
  - Each hand-off gets an id (`<task id>-h<n>`) and is kept in a new record field `handoffs` (default empty) with its status (open or closed), when it was made and closed, how it was closed, and what was saved.
  - The task's report shows all of it.
- **Where the person drops a file.**
  - When a hand-off expects a file, it gets a drop folder, `<library inbox>/human-drop/<hand-off id>/`, created at once and named in the report and in `scout handoffs`.
  - A file placed directly in `human-drop/` whose name begins with the hand-off id counts too.
  - The folder name comes from Scout's own id. The person's file name is never used in a path without being made safe (`web.safe_name`).
- **Checking dropped files.**
  - When:
    - `scout handoffs` checks the drop folders of open hand-offs, then lists those still open (task, id, reason, URL, steps, price, expected file, drop folder);
    - `resume` of a task checks its own hand-offs before the first turn.
  - There is no watcher in the background: Scout never schedules itself.
  - If the task is running live (Q3 `liveness`), `scout handoffs` leaves its record alone and says so.
- **A dropped file that passes.**
  - The tests are the same as a download's: `verify_bytes` with the expected kind and title. When an edition is named, the edition check of Q6 runs against the file's own text.
  - The file is saved through `library.save_item` (deduplicated, front-matter contract unchanged), so it leaves the drop folder.
  - It is added to the task's items, and the hand-off is closed as `file`.
  - If no other hand-off of the task is open, the task goes from `needs_human` to `paused`, with no pause reason, so a resume carries on. The next run is told once, before its first turn, which file arrived. An unattended campaign then no longer skips it (`blocked_reason`).
- **A dropped file that fails.**
  - It moves to `human-drop/<hand-off id>/refused/`, never deleted, with a short `.reason.txt` beside it.
  - The hand-off stays open, and the reason is recorded in the hand-off and printed.
- **Hand-offs that expect no file**, such as a sign-in or a CAPTCHA, are closed by a person's `resume`, as today, and are marked closed as `resume`.
- **How a hand-off closes:** `file` and `resume` are entries in one table, so another way of closing is one entry.
- **Tests:**
  - a dropped correct PDF is verified, filed, closes its hand-off, and the task becomes resumable;
  - a wrong file (HTML under a `.pdf` name, or the wrong title) is refused, moved to `refused/`, and the hand-off stays open;
  - a hand-off with two open entries stays `needs_human` until both are closed;
  - `scout handoffs` lists the open hand-offs and leaves a live task alone;
  - old records with no `handoffs` load.

**Built to be extended.** Keep each part that varies in one named table, one entry per case, and keep the logic that reads them in one small function:

- the action classes (S4); a new class is one entry;
- the hand-off fields (S6);
- the ways a hand-off closes (S6).

Do not build a plugin system or anything beyond this. Add a row to AGENTS.md §5 ("Making common changes") for each of these extension points.

**Tests and docs.**
- Offline tests for each Acceptance column, in a new `tests/test_v2_stage2b.py`.
- Keep the docs current:
  - AGENTS.md: rules 5 and 18, the map entries, and the §7 rows for `SCOUT_APPROVALS` and `SCOUT_AUTO_APPROVE_PAYMENTS`;
  - `docs/SETUP.md`: approvals and hand-offs;
  - `.env.example`;
  - `docs/V2.md`: set the State of S4 and S6 to **Built**, with a short note. Edit no other part of `docs/V2.md`.

**Commits**: one per package, S4 first, in the style of the existing history (look at `git log --oneline -15`). Run the full suite before each.

**Report back:**
- branch name and worktree path;
- commits (hashes and subjects);
- per package, what you built and where;
- the final pytest line;
- every existing test you changed and why;
- every decision you made beyond the ones above;
- deviations from the specification and why;
- anything unfinished;
- bugs noticed outside scope.

Say plainly what you verified by running it and what you did not.
