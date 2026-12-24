# Review of C4, the desktop helper (GPT Sol, 2026-12-25)

The orchestrator sends this to a builder (Claude Opus, in its own git worktree). [V2-progress.md](V2-progress.md) says where the build stands.

---

You are the builder fixing the findings of the second-model review of C4 in Online Scout, a local-first web agent in Python. C4 is:
- `deploy/desktop/desk-helper`: the helper inside the desktop container, with its X11 and AT-SPI classes;
- `scout/computer/desktop_backend.py`: the wire and its reconnects;
- `scout/desktop.py`: the image build and the desktop's start.

Review details:
- **Reviewed:** range `c7f6a7b..3daf0e4`, merged in `1183f7f`, by GPT Sol at high effort.
- **Brief:** [V2-brief-c4.md](V2-brief-c4.md).
- The reviewer reproduced every finding offline, with local subprocesses or fakes (`tests/fake_desk.py`, `tests/fake_desk_helper.py`).
- Fix each one, with a test that fails before your fix and passes after it.
- If you judge a finding wrong, say why in your report and leave it unfixed.
- Do the work yourself and start no subagents.

**`desk-helper` is part of the desktop image.** Its sha256 is in the image label (`IMAGE_FILES`), so any change to it rebuilds the image on the next desktop start, which is intended. Keep it one stdlib-plus-system-packages file.

## Findings

1. **High: an element can become a password field after the check** (`desk-helper`, about line 846).
   - What happens: a fake entry changed to the password role in `GrabFocus`. The helper read the new role, inserted the text anyway, and returned `ax-insert`.
   - Fix: check the role and the target again after focusing, just before inserting. Do the same for the focused element before falling back to keyboard input.
2. **High: an accessibility timeout can hide a focused password field from the gate** (`desk-helper`, about line 515).
   - What happens: with a password field focused, the driver refused `type "sample"` on a complete table. When only that field's `info()` call timed out, the helper returned the rest of the table with `partial=None`, and the driver posted the text.
   - Fix: a failed read marks the table incomplete (`partial` says why). The gate (`scout/computer/gate.py`) treats a missing focus, or a missing hit, in an incomplete table as unknown: fail closed.
3. **High: password metadata can carry the field's contents into the model's listing** (`desk-helper`, about line 425).
   - What happens: a fake password field exposed its value as its description, with an empty name. The helper skipped `Text.get_text` but copied the description into `name`, and C6's listing showed it.
   - Fix: for a password role, make no name or description call; emit a fixed label with the role, bounds and state.
4. **Medium: a press can activate a control twice after a lost reply** (`desk-helper`, about line 837).
   - What happens: a fake `DoAction` applied the click and then raised `TimeoutError`; the helper followed with an XTest click at the same control and returned success.
   - Fix: fall back to the pointer only when accessibility is unavailable or definitely declined. For an ambiguous result, report it as such and read the screen again.
5. **Medium: a first-use image build can open a desktop after `desktop_open` timed out** (`scout/desktop.py`, about line 239; `scout/agent.py`, about line 3050).
   - What happens: the tool times out after four minutes by default, while a first build takes 5–15. The runner timed out while `self._desktop` was empty; when the build finished, the worker ran `desktop-stop` and `desktop-start` and attached the desktop after the caller had moved on.
   - Fix: a build-aware deadline for the start, a check for cancellation before creating or registering the container, and cleanup of any container made after cancellation.
   - Note: C9/C10's fix builder works on the same kind of problem in `run_watched` (finding 2 of [V2-review-c9-c10.md](V2-review-c9-c10.md)). Keep your change in `scout/desktop.py` and the desktop tool's path, so the two merge cleanly.
6. **Medium: a reconnect can change a chord while the driver reports success** (`desktop_backend.py`, about line 347).
   - What happens: `hold ctrl` then `press a`, with the helper killed after the second line's screen read. The reconnect released ctrl, the backend sent plain `a`, and the turn reported success.
   - Fix: the connection's generation goes to the driver, which ends the turn before sending input if the connection changed after the gate's read.
7. **Medium: the request timeout leaves out a blocked write** (`desktop_backend.py`, about line 168).
   - What happens: a 500 KB request with a 150 ms timeout succeeded after 372 ms, because the clock starts after `write()` and `flush()`.
   - Fix: one absolute deadline covering the connection, writes, reads and reconnects. Close the stream if it expires mid-write, so a partial request cannot corrupt the next one.
8. **Medium: one text event can outlive its input deadline** (`desk-helper`, about line 738).
   - What happens: with `Shift_L` down, one five-character text event took five simulated seconds against a two-second deadline. All five characters were typed, success was returned, and shift was left down.
   - Fix: check the deadline inside the text and scroll loops, and use the existing cleanup for an interrupted post when it expires.
9. **Medium: X11 key emulation loses a held shift and uses up spare keycodes** (`desk-helper`, about line 270).
   - What happens: typing `A` released an explicitly held shift. Separately, typing `λ` borrowed the only spare keycode, key-up took the ordinary path and left the mapping, and typing `Ω` then failed.
   - Fix: track the physical keycode, and who owns each synthetic modifier and temporary mapping, from key-down through key-up and cleanup.
10. **Medium: cleanup misses an interrupted wheel press** (`desk-helper`, about lines 328 and 906).
    - What happens: a scroll interrupted between wheel-down and wheel-up is not let go, because cleanup checks only buttons 1–3. With button 4's mask set, `release_all` reported nothing released.
    - Fix: track wheel presses in flight and release them; cover buttons 4–7.
11. **Medium: wide AT-SPI trees exceed the traversal limits** (`desk-helper`, about line 428).
    - What happens: one node with 10,000 children caused 10,000 child lookups before the 3,000-node limit applied.
    - Fix: enumerate apps and children lazily, checking the node and time budgets before each lookup.
12. **Medium: a capture retry drops the frame needed for `unchanged`** (`desktop_backend.py`, about lines 329 and 394).
    - What happens: the helper was killed on the next capture with the screen unchanged. The retry sent the old hash, the helper said `unchanged`, and the backend raised `KeyError: 'png_b64'`, because the reconnect had cleared the cached frame.
    - Fix: keep the matching frame for the retry, or clear `since` when retrying on a new connection.
13. **Medium: the image inspection and the desktop's start can pick different tags** (`scout/desktop.py`, about line 60; `deploy/browser-vm/scout-browser`, about line 188).
    - What happens: with `SCOUT_DESKTOP_IMAGE=custom-desktop` and a current default image, `ensure_image()` accepted `scout-desktop`, while the start refused the missing `custom-desktop`.
    - Fix: resolve the effective tag once and use it for inspection, build, the doctor and the start.
14. **Low: a build can label one set of bytes and package another** (`scout/desktop.py`, about line 169).
    - What happens: changing `desk-helper` between the hash and the tar read gave the old label on the new bytes.
    - Fix: read the inputs into one snapshot, and make both the label and the archive from it.

Test improvements:
- In the password test (`tests/test_v2_c4.py`, about line 438), keep the wire's reference before `bk.close()`: its stderr assertion currently checks an empty list.
- Extend the reconnect fake (`tests/fake_desk_helper.py`, about line 37) to apply an action, record it, and exit before replying.

Unverified (leave unless you can settle it offline): whether killing only the local ssh promptly ends the remote `podman exec` and lets go of held input before a reconnect.

## Hard rules

- Work only in your own checkout. No push, no PR.
- No new Python dependency. Tests offline.
- A password field's text is never read or logged.
- Every gate stays.
- Commit early: a WIP commit after each finding or two.

## When you are done

- The full suite passes: `SCOUT_TEST_SLOW=2 .venv/bin/python -m pytest -q`, or `/Users/gandalf/Documents/online-scout/.venv/bin/python` if your worktree has no `.venv`.
- AGENTS.md's rows for `deploy/desktop/desk-helper`, `scout/computer/desktop_backend.py` and `scout/desktop.py` are updated.
- Report: the branch, the last commit, the test count, one line per finding, and whether the image hash changed (it will, if `desk-helper` changed).
