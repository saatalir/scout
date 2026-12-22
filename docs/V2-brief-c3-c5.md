# Version 2, Stage 3, group 2 — builder brief for C3 and C5

The orchestrator sends this brief to the builder (Claude Opus, working in its own git worktree) for two packages:

- **C3:** the gate.
- **C5:** capture.

It lives here so it survives a pause; [V2-progress.md](V2-progress.md) says where the build stands. The message that sends it names three things: the path of the main checkout, the commit of `v2` to start from, and the number of tests passing there.

---

You are the builder for packages C3 and C5 of Version 2, Stage 3, the port of Freefall's computer-use design into Online Scout, a local-first web agent written in Python. Another model will review your diff, and an orchestrator will merge it. Leave the work committed on your branch and report back precisely. Do the work yourself; start no subagents.

## Start here

1. **Check your checkout.** Your working directory should be a git worktree on `v2`, at the commit named in the message that sent you this brief. Check it with `git log --oneline -1`. If the commit is wrong, stop and report; do not fix the checkout yourself.
2. **Read the project rules and the plan:**
   - `AGENTS.md`, all of it.
   - `docs/V2.md` §2 (the user's decisions), §3 and §5.
   - The Stage 3 table in §4. The C3 and C5 rows are your specification, and their Acceptance column is what your tests must show.
   - `docs/V2-brief-c1-c2.md`, which describes C1 and C2, now merged.
3. **Read the code you build on:**
   - `scout/computer/` (C1 and C2): commands, keys, events, backend, fake.
   - `scout/approvals.py` (S4): `Action`, `ACTION_CLASSES`, `needs_person`, `page_kinds`, `classify`, `ApprovalPolicy.decide`. The decision always goes through this policy.
   - `scout/hints.py`: `GATES`.
   - `scout/vision.py`: its gates, the Q9 element check, and the CAPTCHA, password and cookie refusals.
   - `scout/vision_coords.py`.
   - `scout/signin.py`, for the rule that only `sign_in` fills a password.
4. **Read Freefall's design.** It is public and MIT-licensed: https://github.com/walidboulanouar/freefall (C1/C2 read commit `67d3757`). Clone it into a temporary folder outside your checkout and read it there; never run it. The parts that matter:
   - `safety/gate.py`, and the gate test cases in `clients/brain/gate/` (C3's parity tests use them).
   - `capture/gate.py` and `capture/ring.py`.
   - The mapping code that C2 ported.

   Port the design into Scout's own Python, with credit lines in the files.

## Hard rules

- **Where you work:** only inside your own checkout. Never edit, stash, reset or commit in the main checkout; you may use its virtualenv, read-only, to run tests.
- **No publishing:** do not push, do not open a pull request, do not change remotes.
- **No new dependencies.** For images use what is already installed, such as Playwright's screenshots or PIL if it is present. Check before you rely on a library.
- **Tests stay offline.** They need no network, model server, VM or display, and nothing posts real OS events.
- **Every invariant in AGENTS.md §3 applies.** C3 never weakens the approval policy: it classifies and refuses before anything runs, then hands the decision to `ApprovalPolicy`. These are hard limits in every mode:
  - A password field is reached only by `sign_in`.
  - A CAPTCHA is never solved.
  - Cookie accepts are refused, as in the vision tools.
- **No machine data in files** (rule 7). Do not read or edit `.env`.
- **Scope: C3 and C5 only.**
  - C4 (the desktop helper) and C6 (`computer_act`) come later. Build what they will call.
  - Stay out of `scout/startup.py` and `scout/cli.py`'s startup paths; another builder works on N9 there.

## Running the tests

Run these from your checkout root:

    <main checkout>/.venv/bin/python -c "import scout; print(scout.__file__)"
    <main checkout>/.venv/bin/python -m pytest -q

The first command must print a path inside your checkout. All existing tests must still pass, plus yours.

Local-Chromium tests flake under load, because other sessions run tests and evals here. Rerun a failure alone before treating it as real. Do not kill other processes.

## What to build

### C3: the gate (`scout/computer/gate.py`)

- **What it judges.** Each parsed command line, given the current element table and the frame's facts, gets exactly one of three answers before anything runs:
  - **denied**, with a reason and a Q8 gate;
  - **needs approval**, as an S4 `Action` handed to `ApprovalPolicy.decide`;
  - **allowed**.
- **The rules live in one ordered table** (`GATE_RULES`): one entry per rule, each with a small function and a reason, the first match deciding. A new rule is one entry. The rules:
  - **Denied, in every mode:**
    - a fetched script piped to a shell, or destructive shell text typed into a terminal: `curl … | sh`, `rm -rf /`, `mkfs`, `dd of=/dev/…`, fork bombs, `chmod -R 777 /`, and the like, ported from Freefall's cases, normalised for spacing and quoting;
    - typing into or acting on a password field, through any command (only `sign_in` fills one);
    - any action on an element or frame recognised as a CAPTCHA or bot check (reuse the vision tools' detection);
    - a cookie accept (reuse the vision tools' cookie rule).
  - **Needs approval,** through S4's classes:
    - send, delete, pay, credentials, sign;
    - pressing Return or Enter, or typing a line break, in a message box (Freefall: Return in a message box counts as send);
    - any payment or identity action, or anything on a payment or identity page by S4's `page_kinds` from the element table.

    The payment and identity classes ask the person in every mode; the rest follow the task's own mode (auto, ask, deny).
  - **Allowed:** everything else. Moving, scrolling, reading, waiting and inspecting never need approval (the user's doctrine: fewer approvals).
- **Fail closed.** When the gate cannot tell — an element table it cannot read, a focused element whose kind is unknown at the moment of a key press, or a line break — what was decided before for the vision tools holds: Enter, Space and line breaks with an unknown focus need approval.
- **Recording.** Every decision is recorded with its class, and every denial becomes a Q8 hint through the tool's `on_denial` hook. Add `GATES` entries in `scout/hints.py` for the new denials (`shell-danger`, for example), with unlock texts that name only what the person can do.
- **Tests:**
  - parity with Freefall's published gate cases (port them as a parametrised table);
  - each class under each approval mode;
  - the fail-closed cases;
  - a password field is denied through every verb;
  - a CAPTCHA is denied;
  - payment on a payment page asks in auto mode.

### C5: capture (`scout/computer/capture.py`)

- **Frames only when the screen changed.** A cheap change test on the raw frame (a downscaled hash or a tile diff, as in Freefall's capture gate) skips unchanged frames, and a "settled" check waits for a short quiet period before a frame is sent.
- **A small frame ring** in memory (Freefall's `ring.py`), never written to disk.
- **Maximum image quality, by the user's decision (V2.md §7 question 4).** The frame sent to the model is the full screen at full resolution by default. One setting `SCOUT_COMPUTER_FRAME` (`full` by default, or a maximum width in pixels) lets a slower engine take less. The engine's own image cap is a Strata setting, outside this repository: document it in `docs/SETUP.md`, do not change the engine.
- **`inspect X Y W H`** (the C1 command) returns a zoomed crop at full resolution around the region, in the model's coordinate convention. Bounds are clipped to the frame, and an empty or outside region is refused.
- **Pixel mapping** between screenshot and screen reuses C2's `Mapping`, with a round-trip test.
- **Varied setups.** Capture goes through the `Backend` seam (C2), so the VM container, local X11, macOS and Wayland each plug in their own capture. A backend that cannot capture fails with the cause and the fix.
- **Tests:**
  - unchanged frames are skipped;
  - a changed frame is sent after it settles;
  - `inspect` bounds are clipped or refused;
  - the mapping round-trips;
  - the setting is honoured;
  - a bad setting value is refused with the fix named.

## Built to be extended

Keep each of these as one table: gate rules, dangerous shell patterns, and the capture settings. Add AGENTS.md §5 rows "Add a computer-use gate rule" and "Change how frames are captured".

## Tests and docs

- Tests go in a new `tests/test_v2_c3_c5.py`.
- AGENTS.md: map entries for the new modules.
- `docs/SETUP.md`: the frame setting, and the engine's image cap with how to raise it on Strata.
- `docs/V2.md`: set C3 and C5 to **Built**, with a short note; edit no other part of it.

## Commits

One per package, C3 first. Run the full suite before each.

## Report back

- your branch name and worktree path;
- your commits;
- per package, what you built and where;
- the final pytest line;
- the Freefall files you read and what you ported from each;
- every decision you made beyond the ones above;
- deviations from this brief, and why;
- anything unfinished;
- bugs you noticed outside your scope.

Say plainly what you verified by running it and what you did not.
