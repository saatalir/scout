# Version 2, Stage 3, group 1 — builder brief for C1 and C2

The orchestrator sends this brief to the builder (Claude Opus, in its own git worktree) for packages C1 (command lines) and C2 (planned events and the backend seam). Keep it here so it survives a pause; [V2-progress.md](V2-progress.md) says where the build stands. The message that sends it names three things: the main checkout's path, the `v2` commit to start from, and the number of tests passing there. Paths stay out of the repository (AGENTS.md rule 7).

---

You are the builder for one group of work packages in Online Scout, a local-first web agent written in Python. Build packages C1 and C2 of Version 2, Stage 3, the port of Freefall's computer-use design. Another model will review your diff afterwards, and an orchestrator will merge it, so leave the work committed on your branch and report back precisely. Do the work yourself; start no subagents.

**Start here**

1. Check your working directory is a git worktree of the repository, on the `v2` branch at the commit named in the message that sent you this brief (`git log --oneline -1`). If not, stop and report; do not fix the checkout yourself.
2. Read the following:
   - `AGENTS.md` fully.
   - `docs/V2.md` §1, §3, §5 (the Freefall port table) and the Stage 3 table in §4. The C1 and C2 rows are your specification, and their Acceptance column is what your tests must show. C3–C12 come later; build what they will call, not them.
3. Read Freefall's design. [Freefall](https://github.com/walidboulanouar/freefall) is MIT-licensed. You may read its public repository: clone it into a temporary folder outside your checkout, or read it on the web. Do not run its binaries and do not add it as a dependency. The parts to port:
   - `src/freefall/commands.py` (the command grammar);
   - `act/keys.py` (key names);
   - `act/mapping.py` (coordinate mapping);
   - `act/events.py` (planned OS events);
   - `clients/core/src/backend.rs`, `plan.rs`, `fakes.rs` (the backend seam and fakes).

   Port the design into Scout's own Python. Do not copy code wholesale. Every ported file carries a credit line naming Freefall and its licence. The repository gains a licence notice for Freefall (for example `LICENSES/freefall-MIT.txt` with Freefall's MIT text, and a line in `README.md`).
4. Read the Scout code these packages sit next to:
   - `scout/vision_coords.py`: the coordinate conventions `grid` 0–1000 and `pixels`. C1 must use these, not a second implementation.
   - `scout/vision.py`;
   - `scout/desktop.py`;
   - `scout/approvals.py`: the `Action` class. C3 will feed it.
   - `scout/hints.py`.

**Hard rules**

- **Where you work:** only inside your own checkout. Never edit, stash, reset or commit in the main checkout. You may use its virtualenv, read-only, to run tests.
- **No publishing:** do not push, do not open a pull request, do not change remotes.
- **Dependencies:** none new.
- **Tests:**
  - They must not need the network, the model server, the browser VM or a display.
  - Nothing posts real OS events in tests: only the fake backend.
- **Invariants:** every invariant in AGENTS.md §3 applies.
  - Nothing in C1/C2 may weaken a gate. The gate is C3; C2's dry run and fake post nothing.
  - Passwords are never typed by these commands: `type` into a field the backend reports as a password field is refused at execution, and C3 will add the rule layer.
- **Personal and machine data:** do not put machine names, addresses, users or keys into any file (rule 7), and do not read or edit `.env`.
- **Scope:** C1 and C2 only. Note bugs outside your scope in your report and leave them.

**Running the tests**, from your checkout root:

    <main checkout>/.venv/bin/python -c "import scout; print(scout.__file__)"
    <main checkout>/.venv/bin/python -m pytest -q

The first command must print a path inside your checkout. All existing tests must still pass, plus yours. Other sessions run tests and evals on this machine, and a local-Chromium test can flake under load. Rerun a failure alone before you treat it as real. Do not kill other processes.

**What to build.** Follow the C1 and C2 rows. Where a row leaves a point open, it is decided below. Record each decision you rely on in the commit message of its package.

**C1: command lines (`scout/computer/commands.py`).**

- **Lines:** one command per line, parsed into typed dataclasses. Unknown verbs and malformed lines are refused with a reason naming the line and what was expected, and nothing runs.
- **Verbs:** move, click, double, drag, scroll, type, press, hold, release, hold mouse, release mouse, wait, inspect, open, copy, `point "…"`, done, note, and the element forms `press #N`, `type #N "…"`, `focus #N`. Keep the verbs as one table, one entry per verb: its syntax, how it parses and what it produces. A new verb is then one entry.
- **Limits:** named constants in one place.
  - 6 lines a turn: a 7th line and beyond are refused, and the first 6 still parse.
  - `wait` ≤ 10 s.
  - `type` ≤ 2,000 characters.
  - The drag and scroll ranges Freefall uses.
- **Coordinates:** in the convention the model was asked in, read through `scout/vision_coords.py` (grid 0–1000, or screenshot pixels). They are converted to screen pixels only by C2/C5's mapping, never in the parser. Values out of range are refused, and booleans are never coordinates (the Q9 lesson).
- **Keys:** one table of key names and aliases.
  - It covers modifiers, function keys, arrows, named keys, and chords like `ctrl+shift+t`.
  - Platform names are one name with per-platform meaning: `cmd` on macOS is `super` on Linux, and `alt` is `option`.
  - An unknown key is refused with the nearest known names.
- **Strings:** quoted strings with escapes.
  - `type` text may hold a line break only as an explicit `\n`.
  - A line break in `type` is recorded as a submit-like action for C3, because Enter submits.
- **Varied setups:** the parser and key table are platform-neutral. Platform differences live in the key table's per-platform entries, so a new platform is entries in that table, not code.

**C2: planned events and the backend seam (`scout/computer/events.py`, `scout/computer/backend.py`, `scout/computer/fake.py`).**

- **Planning:** a command becomes a list of planned OS events: pointer move, button down and up, key down and up, text, scroll, wait, and element actions. This is a pure function of the command, the screen geometry and the coordinate convention, so it can be tested without a backend.
- **Mapping:** screenshot pixels and screen pixels are mapped for a known screenshot size and screen size (Retina-style scale factors included), and the mapping round-trips. C5 will reuse it.
- **The `Backend` interface:** one abstract interface with these operations:
  - capture a frame (bytes plus size);
  - list elements (id, role, name, value, enabled, rectangle, password flag; a password field's value is never read);
  - post planned events;
  - act on an element (press, type, focus), with a re-check that the element has not changed since the table was read;
  - open an app or URL;
  - report held keys and buttons;
  - release all.

  Every method that touches the OS takes a timeout and returns a result with an error, never raising past the seam. That is what lets C4, C11 and C12 plug in.
- **Release-all:** an executor runs planned events against a backend, keeps track of held keys and buttons, and always releases them on any error, timeout or stop. A held key must never stay down; test that the release happens on every failure path.
- **Dry run:** prints the planned events and posts nothing (the fake records zero posted events).
- **The fake backend:** in-memory screen, element table and event log, to be used by C3–C10's tests. It can be scripted to fail, time out, change an element between reading and acting, or report a password field.
- **Refusals at execution:**
  - `type` into an element the backend reports as a password field is refused, whatever the line says.
  - Acting on an element that changed since the table was read is refused with "the element changed; read the table again".

**Built to be extended.** One table for verbs, one for keys (with per-platform entries), and named limits. The `Backend` interface is the seam: a new desktop (VM container, local X11, macOS, Wayland) is one class. Add AGENTS.md §5 rows for "Add a computer-use command", "Add a key name or alias", and "Add a desktop backend".

**Tests and docs.**

- **Tests:** offline, for every verb, every limit and every rejection (C1), and every command against the fake, plus a dry run posting nothing (C2). Also test the release on every failure path and the mapping round trip. Put them in a new `tests/test_v2_c1_c2.py`.
- **AGENTS.md:** map entries for `scout/computer/`.
- **`docs/SETUP.md`:** a short note that `scout/computer/` exists and is not yet wired to the agent (C6).
- **`docs/V2.md`:** set C1 and C2 to **Built**, with a short note. Edit no other part of it.

**Commits:** one per package, C1 first, in the style of the existing history. Run the full suite before each.

**Report back:**

- your branch name and worktree path;
- your commits;
- per package, what you built and where;
- the final pytest line;
- the Freefall files you read and what you ported from each;
- every decision you made beyond the ones above;
- deviations and why;
- anything unfinished;
- bugs you noticed outside your scope.

Say plainly what you verified by running it and what you did not.
