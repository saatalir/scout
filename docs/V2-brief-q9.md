# Version 2, Stage 1 — builder brief for Q9 (vision coordinates)

This is the brief the orchestrator sends to the builder (Claude Opus, in its own git worktree) for package Q9. It is kept here so it is not lost if the build stops; see [V2-progress.md](V2-progress.md) for where the build stands. Q9 touches only the vision module, its setting and the eval suites, so it is built beside group 1 or 2, on its own branch from `v2`.

Before sending it, fill in `<main checkout>` (the absolute path of the main checkout; paths stay out of the repository, AGENTS.md rule 7), `{{V2_HEAD}}` and `{{TEST_COUNT}}`.

The points the package row leaves open are decided in the brief, conservatively. The builder records each one it relies on in its commit messages.

---

You are the builder for one work package in Online Scout, a local-first web agent written in Python. Build package Q9 of Version 2, Stage 1. Another model will review your diff afterwards, and an orchestrator will merge it, so leave the work committed on your branch and report back precisely. Do the work yourself; start no subagents.

**Start here**

1. Your working directory should be a git worktree of the repository, started from the `v2` branch at commit {{V2_HEAD}}. Check with `git log --oneline -1` and that `docs/V2.md` has a Q9 row. If not, stop and report that; do not try to fix the checkout yourself.
2. Read `AGENTS.md` fully. Then read `docs/V2.md` §3, the Q9 row in §4 (its Acceptance column is what your tests must show), the C8 row (it will build on what you make) and §7 question 4.
3. Read the code before changing it: `scout/vision.py` (`locate`, `look`, `VisionTools.click`, `.type`, `_password_on_screen`, the `Screen` protocol and its `at()`), `scout/desktop.py` (`DesktopScreen`), the browser screen that implements `at()`, `scout/config.py`, `evals/suites/vision.py`, `evals/suites/extraction.py`, `evals/suites/speed.py`, `evals/core.py`, `evals/run.py`, and the tests that cover them (`grep -rl vision tests/`; the eval smoke tests run every suite against `tests/mock_server.py`).

**Hard rules**

- Work only inside your own checkout. Never edit, stash, reset or commit in `<main checkout>`. The one thing you may use from there is its virtualenv, read-only, to run tests.
- Do not push, do not open a pull request, do not change remotes. No new dependencies.
- Tests must not need the network, the model server or the browser VM. **Do not run the evals against a model server**; the eval suites are exercised only by the offline smoke tests against the mock server. The engine check in the Acceptance column is run later by the user, not by you.
- Do not change `evals/tasks/tasks.yaml` (invariant 13) or `evals/thresholds.yaml`.
- Every invariant in AGENTS.md §3 applies. In particular rule 2 (no `max_tokens` under 512 for calls that need an answer) and rule 16 (vision keeps every gate: a submit goes through approval, passwords are never typed, CAPTCHAs never solved). A coordinate change must never make a gate check look at a different point from the one clicked.
- Do not put machine names, addresses, users or keys into any file (rule 7), and do not read or edit `.env`.
- Stay in scope: Q9 only. The crop-and-refine of small targets is package C8: do not build it, but keep the conversion reusable so C8 can locate on a crop and map the point back (a function from a grid point and an image size to pixels, and back, with no hidden state). Note bugs outside your scope in your report and leave them.

**Running the tests**, from your checkout root:

    <main checkout>/.venv/bin/python -c "import scout; print(scout.__file__)"
    <main checkout>/.venv/bin/python -m pytest -q

The first command must print a path inside your checkout. If it prints the main checkout, fix how you invoke Python; do not reinstall anything. All {{TEST_COUNT}} existing tests must still pass, plus yours. The full suite takes about 4 minutes.

**What to build**: follow the Q9 row. Decided here:

- **The setting.** `SCOUT_VISION_COORDS`: `grid` (the default) or `pixels`. Read once with the other settings; an unknown value is an error that names the variable and the allowed values. Add it to `.env.example` (placeholder comment) and the AGENTS.md §7 table. `locate` takes the convention as an argument (default from the setting), so tests and evals choose it explicitly.
- **Conventions as a table.** Keep each convention in one place: a small registry keyed by name, each entry giving the sentence the prompt uses to ask for a position, the valid range check, and the conversion to screenshot pixels (and back, for the password question and for C8). Adding a convention later (for example 0–1 fractions) must be one new entry and nothing else. Add a row to AGENTS.md §5 ("Making common changes") saying so.
- **`grid`.** The prompt asks for the centre on a 0–1000 grid on both axes (0,0 top left, 1000,1000 bottom right) and does not state the pixel size. Code converts: `px = round(x * (w - 1) / 1000)`, same for y. A value below 0 or above 1000 on either axis, or not a number, is a miss that names the answer.
- **`pixels`.** Today's behaviour, unchanged: the prompt states the size, the answer is read as pixels, outside the screenshot is a miss.
- **Element check.** After conversion, when the screen's `at(x, y)` returns an element with a label and the model's answer carries a non-empty `label`, compare them: lower-case, collapse whitespace, drop punctuation; they agree when either contains the other, or when at least half of the words of the shorter one occur in the longer. If they disagree, it is a miss: nothing is clicked or typed, and the result names both labels and the point. When either label is missing, no check is made (today's behaviour). Keep the comparison one named function, so a better rule can replace it later. The check runs before every gate check that already uses the point, and never instead of one.
- **Password question.** `_password_on_screen` describes the field's position in the same convention the model answered in (for `grid`, the pixel point converted back to the grid), so the question and the answer refer to the same place.
- **The eval.** `evals/suites/vision.py` calls `vision.locate` and `vision.look` themselves: one prompt, one parser, one token budget (`LOOK_TOKENS`, which must be ≥ 512). A point case passes when the converted point is inside the target box (the existing tolerance); the suite runs under the convention of the setting and records it in each result's `extra`, and no longer accepts "either convention". Text cases go through `look`. Keep the case names and targets of the existing cases unchanged, so results stay comparable.
- **Small targets.** Add two point cases on small targets (an element of 16 px or less on a side, in a new fixture page in the suite's fixture folder). Mark them so they are reported in their own line and left out of the suite's gate score until V2.md §7 question 4 is decided. Say in your report how the runner keeps them out of the score.
- **Token budgets.** No eval suite sets `max_tokens` under 512: `extraction.py` goes from 500 to 512, and the speed suite's cases (400 and 60) go to 512 too (its prefill numbers come from time to first token, so they do not change; say so in the commit). Add a test that reads every suite and fails on a `max_tokens` value under 512, so a later suite cannot bring one back.
- **Tests** (offline; a fake vision `llm` returning fixed answers): a grid answer and a pixel answer each convert correctly under their setting; a value outside the range is a miss; a label mismatch does not click and names both labels; a missing label skips the check; the password question uses the convention; a bad `SCOUT_VISION_COORDS` is refused; the token-budget test; the vision suite against the mock server still runs. Put them in `tests/test_v2_q9.py` unless an existing file is clearly the right home.

**Docs**: the AGENTS.md map entry for `scout/vision.py` if it changes, the §5 row, the §7 row; behaviour in `docs/SETUP.md` (what the setting means and when to switch it to `pixels`); `docs/PHASE3.md` if it describes the coordinate convention. Set the State of Q9 in `docs/V2.md` to **Built** with a short note. Do not edit any other part of `docs/V2.md`.

**Commits**: one or two, in the style of the existing history (`git log --oneline -15`). Run the full suite before each.

**Report back**: branch name and worktree path; commits (hashes and subjects); what you built and where; the final pytest line; every decision you made beyond the ones above; deviations from the specification and why; anything unfinished; bugs noticed outside scope. Say plainly what you verified by running it and what you did not.
