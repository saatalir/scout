# Version 2, Stage 3, group 6 — builder brief for C11 (a person's own Linux desktop, X11)

The orchestrator sends this brief to a builder (Claude Opus, in its own git worktree). [V2-progress.md](V2-progress.md) says where the build stands.

---

You are the builder for package C11 of Version 2, Stage 3, in Online Scout, a local-first web agent in Python. Until now Scout used a desktop only in a disposable container on the VM. C11 lets it use a person's own Linux session (X11), which is a different risk: the person's files, accounts and other apps are there. An orchestrator checks your diff and merges it (a second model's review comes later, so make your tests show every claim). Do the work yourself; start no subagents.

## Read first

1. `AGENTS.md` (above all §3 rules 5 and 16); `docs/V2.md` §3 (rule 16's change) and the C11 and C12 rows.
2. `scout/computer/` as a whole: `backend.py` (`disposable` stays False for this backend), `gate.py` (`unchecked-command`, `destructive-command`: they ask the person on a desktop that is not disposable), `driver.py`, `loop.py`, `desktop_backend.py`, and `deploy/desktop/desk-helper` (the X11 and AT-SPI code you reuse); `scout/stop.py` (C10).
3. Freefall, MIT, https://github.com/walidboulanouar/freefall at `67d3757`: `clients/linux/src/privacy.rs` or `clients/core/src/privacy.rs`, `windows.rs`, `monitor.rs`, `act/interrupt.py`. Clone it outside your checkout, read it, never run it. Port the design with credit lines.

## Hard rules

- Work only in your own checkout. No push, no PR. Do not edit `.env`. No machine data in files. No new required Python dependency: the X11 and AT-SPI libraries are imported only when this backend is used, and their absence is a clear error with the fix (the Debian/Ubuntu packages to install).
- Tests are offline: no display, no bus. Fake the OS layer behind small classes, as C4 did.
- Every gate stays. This desktop is never `disposable`.
- Commit early: a WIP commit after each part, at least every 30 minutes.

## What to build

- **A local backend** (`scout/computer/local_x11.py`, `LocalX11Backend`), reusing desk-helper's X11 and AT-SPI classes (move them into a module both can import, or import the helper as a module: your choice, say why), run in-process or as a subprocess on this machine. `platform = "linux"`, `disposable = False`.
- **Bound to one app.** A session names the app it may use (`--app` on the task, or the window in front when the desktop opens, confirmed by the person). The binding is by process id and process start time (a reused pid never matches) and window: capture shows only that app's windows (everything else blacked out, or the capture refused when they overlap), the element table lists only that app's elements, and any event aimed outside its windows is refused. When the app cannot be found, has gone, or another app comes to the front, every acting line is refused (fail closed) until the person rebinds or the app is back in front.
- **Elements only by default.** By default the backend acts only through accessibility (press, focus, insert text on an element in the bound app). Real pointer and keyboard events need `SCOUT_COMPUTER_DRIVE=yes` (a new setting, default no); without it a line that needs them is refused with the fix.
- **The person comes first.** An input monitor (XInput2 or XRecord, listen only) sees the person's own keyboard and mouse: any input of theirs pauses the agent at once (held keys and buttons let go, the turn refused, the model told the person is working) until they have been idle for a named number of seconds; Escape pressed twice within a short time stops the run through C10's stop (pause reason `stopped`, who: the person at the keyboard). Scout's own posted events must not count as the person's (tag or track them).
- **Rule 16** in AGENTS.md: the local backends keep every gate and add these two.
- **Startup checks** in `scout doctor` (a probe that runs only when the local desktop is asked for): an X11 session (`DISPLAY`, not Wayland: then say C13 is later), the accessibility bus, the input monitor.

## Tests

The binding (another app's window refused; a reused pid refused; the app gone: fail closed; another app in front: fail closed); elements-only without `SCOUT_COMPUTER_DRIVE`; the monitor (the person's input pauses, Scout's own does not, idle resumes, Esc twice stops through C10 with held keys let go); the whole path parse → driver → backend on fakes; `unchecked-command` and `destructive-command` ask on this backend. A short script for the person's live check (`scripts/local_desktop_check.py`), like `desktop_check.py`.

## Built to be extended

The binding and the input monitor as small classes C12 (macOS) can reuse with its own OS layer: put what is platform-neutral (the pause and stop logic, the binding rules) apart from the X11 parts. AGENTS.md §5 rows: "Add a way to bind a session to an app", "Add a source of the person's input".

## Docs

AGENTS.md (map, rule 16, §5, §7 `SCOUT_COMPUTER_DRIVE`), `.env.example`, `docs/SETUP.md` (using Scout on your own Linux desktop: what it can and cannot do, the packages, the live check), `docs/V2.md`: C11 to **Built** with a short note.

## Report back

Branch, worktree path, commits, pytest line; what you built and where; the Freefall files read and what came from each; decisions beyond this brief; deviations; anything unfinished; what you verified by running it and what you did not; the exact steps of the person's live check.
