# Review of the C3/C5 second fix round (GPT Sol, 2026-12-25)

The orchestrator sends this to a builder (Claude Opus, in its own git worktree). [V2-progress.md](V2-progress.md) says where the build stands.

---

You are the builder fixing the findings of the second-model review of the C3 gate (`scout/computer/gate.py`, `scout/computer/driver.py`, `scout/computer/backend.py`) and C5 capture (`scout/computer/capture.py`) in Online Scout, a local-first web agent in Python.

- **Reviewed:** range `5dafafb..b2e0bfe`, merged in `841c44b`, checked at `v2`'s tip, by GPT Sol at high effort.
- **Briefs:** [V2-brief-c3-c5.md](V2-brief-c3-c5.md), [V2-brief-c3-c5-fixes2.md](V2-brief-c3-c5-fixes2.md).
- The reviewer reproduced every finding with fake backends, synthetic PNGs, or harmless commands in a local bash. Fix each one, with a test that fails before your fix and passes after it.
- If you judge a finding wrong, say why in your report and leave it unfixed.
- Do the work yourself and start no subagents.

## Findings

1. **High: cleanup can deliver a mouse release the person refused** (`backend.py`, about line 514).
   - What happens: the mouse was held on an ordinary control, the control under the pointer then became "Pay now", and the person declined the release. The driver reported `refused`, but the fake backend still got `MouseUp` at the same point during cleanup.
   - Fix: a refused release must never be delivered on top of the target. Either offer a split hold only when the backend can cancel it without activating the target (moving the pointer off the target before letting go, or a cancel the backend supports), or refuse a split hold over a control that needs approval.
2. **High: a window title change loses the pending terminal command** (`gate.py`, about line 1159; `loop.py`, about line 200).
   - What happens: the desktop loop passes the window *title* as `Facts.app`. With the same focused terminal and a title change between typing and Return, the driver posted Return without asking for a command it had tracked as destructive.
   - Fix: key the typed line by a stable identity of the input surface (the app's own name, never its title, and the element), and treat a missing or changed identity as unknown.
3. **High: the command splitter drops the hard refusal for a braced home folder** (`gate.py`, about line 134).
   - What happens: the new splitter breaks `${HOME}` at its braces before the paths are normalised. The same recursive home deletion matched `rm-root` at `5dafafb` and has no hard denial at `841c44b`.
   - Fix: keep parameter expansions (`${…}`, `$(…)` handled as before) as whole words when finding command boundaries.
4. **Medium: ctrl+O leaves a history entry that the gate treats as an empty line** (`gate.py`, about line 1351).
   - What happens: bash runs the selected entry and loads the next one at the prompt (verified with two harmless `echo` commands). In the fake driver, approving ctrl+O let the following Return run without a second check.
   - Fix: after ctrl+O the pending line is unknown.
5. **Medium: `release all` misses the tracking of a middle-button paste** (`gate.py`, about line 1777).
   - What happens: with middle held and the pointer moved onto a terminal, the backend got a middle release and the next Return ran without asking. `Gate.ran` reads the command's `button`, which `release all` has none of.
   - Fix: make the affected terminal line unknown from the held-button snapshot and the release location.
6. **Medium: a standard git option can hide a destructive subcommand** (`gate.py`, about line 606).
   - What happens: `--git-dir` with a separate value made the classifier read the directory as the subcommand. `git --git-dir X reset --hard` ran without asking, while `--git-dir=X` asked.
   - Fix: skip git's global options that take a separate value (`-C`, `-c`, `--git-dir`, `--work-tree`, `--namespace` …) before classifying the subcommand.
7. **Medium: a nested panel hides the cookie consent context** (`gate.py`, about line 1079).
   - What happens: a full-window cookie dialog's OK button was refused, but wrapping the same button in a normal "Actions" panel made it `allowed`: the smallest enclosing panel wins and hides the dialog's text.
   - Fix: include the enclosing dialog or banner when judging the cookie context.
8. **Medium: `xargs rm -rf` must ask on a person's own desktop** (`gate.py`, about line 570).
   - What happens: it was allowed in all three modes, because the destructive classifier stops at `xargs`.
   - Fix: read the command that xargs runs, and treat its input-supplied operands as unknown, so the line asks. Check that `find -exec`, `env`, `nice` and `sudo` in front of a command are read the same way.
9. **Low: `echo 'rm -rf ~'` is a false positive** (`gate.py`, about line 142).
   - What happens: refused in all modes, because the hard-denial scan finds `rm` anywhere in the segment, quoted echo data included.
   - Fix: tell literal arguments from command positions, and keep checking executable substitutions (`$(…)`, backquotes, `bash -c '…'`, `eval`).
10. **Low: the fetched-script regex can take quadratic time** (`gate.py`, about line 125).
    - What happens: on repeated incomplete substitution text it took 1.24, 4.58 and 17.87 ms at 1,000, 2,000 and 4,000 characters.
    - Fix: scan substitution boundaries once, and add this input family to `test_the_deny_check_is_linear_and_fast_on_any_line`.
11. **Low: cursor settling depends on PNG encoding** (`capture.py`, about line 737).
    - What happens: an 8×16 cursor alternating between two pixel states settled when the PNG bytes repeated, but timed out when each frame carried a different `tEXt` chunk. Separately, a capture region that moved could be mistaken for a blink.
    - Fix: compare decoded pixel states, and require the capture mapping to stay the same.

Settled, no change: `rm -rf ~/proj` refused in every mode is intended (an immediate child of a home folder).

Improvements:
- When a home folder's child is the reason for a refusal, the denial says "an immediate child of the home directory".
- `capture.py`'s opening description says that the caret exception applies during settling.

## Hard rules

- Work only in your own checkout. No push, no PR.
- No new Python dependency. Tests offline.
- Every existing gate test keeps passing: the Freefall parity cases, and `test_about_sixty_ordinary_desktop_actions_run_without_a_question_in_auto_and_ask_mode`.
- Regexes stay linear: 4,000 characters in under 50 ms.
- Commit early: a WIP commit after each finding or two.

## When you are done

- The full suite passes: `SCOUT_TEST_SLOW=2 .venv/bin/python -m pytest -q`, or `/Users/gandalf/Documents/online-scout/.venv/bin/python` if your worktree has no `.venv`.
- AGENTS.md's gate and capture rows are updated where the behaviour changed.
- Report: the branch, the last commit, the test count, and one line per finding.
