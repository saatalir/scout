# V2 C3/C5: second fix round (decisions of 2026-12-22)

The second review (of `5dafafb`) confirmed the new driver and found the gaps below. Every decision here is made; the finding ids (N1–N24) are the review's. Work on `v2` with `5dafafb` merged in.

**The user's doctrine:** the fewest approvals, Scout decides low-level choices itself; payments, identity documents, passwords, CAPTCHAs and cookie accepts stay hard. The table of 64 ordinary actions must still never ask.

**What the gate promises, and what it does not.** What is judged must be what is acted on: that is a guarantee, and it is structural (the driver and the executor). Reading shell text is a best effort: a determined spelling always gets past patterns. On the VM the guarantee is the container (no capabilities, disposable); on a person's own desktop it is `unchecked-command` plus the table of destructive commands. Say this in the module's docstring, and do not chase further spellings.

## 1. The driver and the executor (structural)

| Id | Decision |
| --- | --- |
| N1 | `c.Move` leaves `REUSES_TABLE`: only lines that post no input stay there. |
| N2 | After a person was asked and said yes, read the situation and the facts again and judge again. Run the line only when the answer is the same: the same rule and class, the same action, the same elements under every press site (`Element.same`) and the same focus. Otherwise refuse it: "the screen changed while waiting for the approval; look again". The person is not asked a second time for the same line. |
| N3 | Letting go records the move back in `held`, and the pointer is forgotten at the end of every turn. `hold mouse` or `release mouse` with no known pointer is refused with "move first" (never judged as an unknown target that `auto` would approve). |
| N4 | A line counts as run only once `before` let it through. An error in the facts, the judge or the approval callback fails that line, lets go, and never reaches `gate.ran`. |
| N5 | When the element table cannot be read, every line that presses, types or puts a key down is refused ("the element table could not be read; look again"), in every mode. The driver reads the table a second time before it says so. `unknown-target` stays for a readable table. |
| N6 | The executor's own password check reads the held keys for `press` too. |
| N13 | Time spent waiting for the person does not count against the turn's time limit. |
| N18 | A `Crop` carries the capture's mapping, so `mappings(crop)` judges the pixels the click lands on. |
| N22 | `release mouse` of a held button is an acting line (a CAPTCHA reported after the hold stops it). Document the drag and the double click as one line that cannot be checked half way. |

## 2. The gate's rules

| Id | Decision |
| --- | --- |
| N7 | `says_password` drops the harmless phrases first and then reads what is left, as `risky_name` does. |
| N8 | One helper walks typed text and gives each line a Return submits, with whether it is known. `_r_shell`, `_line_unchecked` and `TypedLine.after` all use it. |
| N9 | In a shell place, `hold` of a key that enters text or a line, and shift with a character that is not a letter, are refused as `typed-tab` is: no hint, "use type". Shift is read from all keys down. |
| N10 | `rm` and `chmod -R`: a command also ends at `$(`, a backquote and brackets, so each one is read; paths are normalised (`..`, a trailing `/*` counts as its folder, `~user`, `/home/x/…` and `/Users/x/…` as `~/…`). Stay linear. |
| — | `disk-erase` also covers the other destroying verbs of `diskutil` (`zeroDisk`, `partitionDisk`, `secureErase`, `apfs delete…`), `wipefs` and `blkdiscard`. |
| — | **New: destructive commands on a desktop that is not disposable ask the person** (a table `DESTRUCTIVE_COMMANDS`, one entry each, and an S4 class of its own, `destructive-command`, with the rules of `unchecked-command`). Entries: `rm -r` of anything but a regenerated folder (a small table: `build`, `dist`, `node_modules`, `__pycache__`, `.pytest_cache`, `.venv`, `target`, …) or something under `/tmp`; `find … -delete` or `-exec rm`; `git clean -f`, `git reset --hard`, a forced `git push`; `truncate`, `shred`, `mv … /dev/null`, `crontab -r`, `chmod 000`; `kill -9 -1`, `shutdown`, `reboot`, `halt`, `poweroff`. A plain `rm file` and `> file` stay ordinary. On a disposable desktop none of them asks. |
| N11 | Turkish `ode` alone is no payment word ("ODE solver", "Ode to Joy"): only in phrases. Check the other new languages' short words against English the same way. |
| N12 | A document's or a terminal's title is no form field in `page_facts`. |
| N14 | The size limit in `around` does not apply to a dialog, an alert or a banner. |
| N15 | "Show password" and "Reveal password" leave `NOT_RISKY`; pressing one is refused by the `password` gate (it would put the password on the screen the model sees). "Hide password", "Forgot password" and password rules stay harmless. `passwords()` and the press check use `says_password` for text fields. Typing counts as entering text whatever is held. |
| N19 | Add the wordings to `RISKY_WORDS`: move to trash or bin, deactivate, close account, revoke, purge, destroy. "Remove filter" is harmless. |
| N20 | Address bars named "Search with … or enter address" are search fields. In a terminal `ctrl+w` is ordinary and `ctrl+o` is a Return. A middle button released on a terminal is a paste, like a middle click. A terminal's typed line is kept by the app, not by the element's id. How a text area's Return is judged is left to C4 and C12. |
| N21 | Card and identity field words for the seven languages. |

## 3. Capture

| Id | Decision |
| --- | --- |
| N16 | Only the last grab and the last frame sent keep decoded pixels; the ring keeps the PNG and what it needs to describe the frame. Test the ring's memory with `tracemalloc` at a size the suite can afford, and give the 4K figure in the commit message. |
| N17 | The caret rule applies while settling only, and `frame()` reports every change against the frame sent. A blinking block cursor (the same small area going back and forth between two pictures) does not stop the settling. |
| N23, N24 | Check the band width before reuse; refuse a cut `IEND` and an unfinished zlib stream. |

## 4. Tests and tidying

- Fix the weak tests the review names: the line after a Return reset through `gate.ran`; the unreadable table under `ApprovalPolicy("auto")`; a hover that opens a menu; documents titled "Credit card statement 2026.odt" and "Passport renewal.odt"; `monkeypatch.setenv`.
- Test that keys and buttons are let go through the driver when the facts, the judge or the approval callback raises, and on stop and on timeout.
- Each finding fixed gets a test that fails on `5dafafb`.
- Remove `_SEGMENT` and the redundant `re.sub`; bring the package docstring up to date.
- AGENTS.md: the map rows, §5 rows for `DESTRUCTIVE_COMMANDS` and the regenerated folders, and rule 5 (the new class).
