# Version 2, Stage 3, group 7 — builder brief for C12 (a person's own Mac)

The orchestrator sends this brief to a builder (Claude Opus, in its own git worktree). [V2-progress.md](V2-progress.md) says where the build stands.

---

You are the builder for package C12 of Version 2, Stage 3, in Online Scout, a local-first web agent in Python. C11 let Scout use a person's own Linux desktop, bound to one app, with the person's input pausing it and Escape twice stopping it. C12 does the same on macOS. An orchestrator checks your diff and merges it (a second model's review comes later, so make your tests show every claim). Do the work yourself; start no subagents.

## Read first

1. `AGENTS.md` (§3 rules 5, 16 and 18); `docs/V2.md` the C11 and C12 rows; `docs/V2-brief-c11.md` and what C11 built: `scout/computer/binding.py` and `scout/computer/person.py` (platform-neutral: reuse them), `scout/computer/local_x11.py` (the shape your backend follows), `tests/fake_local.py`, `tests/test_v2_c11.py`.
2. `scout/computer/backend.py`, `keys.py` (the `mac` names), `driver.py`, `loop.py`, `gate.py`; `scout/doctor.py`; `scout/cli.py` (`--desktop`, `--app`).
3. Freefall, MIT, https://github.com/walidboulanouar/freefall at `67d3757`: `act/quartz.py`, `act/ax.py`, `capture/backends.py`, the macOS parts of `act/interrupt.py` and `safety/`. Clone it outside your checkout, read it, never run it. Port the design with credit lines.

## Hard rules

- Work only in your own checkout. No push, no PR. Do not edit `.env`. No machine data in files.
- **No new required dependency.** The macOS libraries (PyObjC: `pyobjc-framework-Quartz`, `-ApplicationServices`, `-Cocoa`) are an optional install extra (`pip install -e '.[mac]'` or the equivalent for this project's packaging; read how dependencies are declared here), imported only when this backend is used; their absence is a clear error with the install command. Do not install them into the shared virtualenv.
- Tests are offline and must pass on any machine: fake the OS layer behind small classes, as C11 did. **Never post real input events, never capture the real screen, never install an event tap on this machine** (it is the person's own Mac, and a builder must not touch it).
- Every gate stays. This desktop is never `disposable`.
- Commit early: a WIP commit after each part, at least every 30 minutes.

## What to build

- **`scout/computer/local_mac.py`, `LocalMacBackend`** (`platform = "mac"`, `disposable = False`) over small OS classes:
  - capture with Quartz (`CGWindowListCreateImage` or ScreenCaptureKit where available), only the bound app's windows, the rest blacked out (C11's `mask_rgb` and the binding rules); PNG rows with filter None or Sub;
  - the element table from the Accessibility API (`AXUIElement`, the bound app's pid only): role, name, value, enabled, focused, rectangle in capture pixels (mind the Retina scale: `Mapping.scale`), `AXSecureTextField` as a password field whose value is never read;
  - acting by element (`AXPress`, `AXFocused`, setting `AXValue` for text) by default; real Quartz events (`CGEventPost`) only with `SCOUT_COMPUTER_DRIVE=yes`, tagged so the monitor knows they are Scout's own;
  - bound to one app by pid and process start time (C11's `binding.py`), failing closed when it is gone or not in front;
  - the person's input through a **listen-only** event tap (`CGEventTapCreate` with `kCGEventTapOptionListenOnly`) feeding C11's `PersonMonitor`: their input pauses Scout, idle resumes, Escape twice stops the run (C10).
- **Permissions.** macOS asks for three: Accessibility, Screen Recording, Input Monitoring. `scout doctor --desktop local` on macOS reports each (granted, missing) with the exact place in System Settings to grant it, for the app that runs Scout (Terminal, iTerm, the IDE). Without all three, Scout does not use the desktop (fail closed) and says which is missing. Never prompt in a loop.
- **`--desktop local` picks the backend by platform** (Linux: C11's, macOS: yours); one table, so Windows or Wayland is one more entry later.
- **The prompt section** for macOS (`scout/computer/prompt.py`'s platform table): ⌘ shortcuts, the menu bar, Spotlight is not used (it starts other apps: refused by the binding anyway).
- A live-check script for the person, `scripts/mac_desktop_check.py`, like `scripts/local_desktop_check.py`, against a fixture app: TextEdit is fine (it ships with macOS), or a tiny fixture of your own if you can make one without new dependencies. It must ask before it acts and say what it will do.

## Tests

The OS layer faked: capture masked to the bound app; the element table (a secure text field flagged, its value absent); acting by element, and refused without `SCOUT_COMPUTER_DRIVE` when it needs real events; the binding (another app in front, a reused pid, the app gone); the monitor through the tap (the person's input pauses, Scout's tagged events do not, Escape twice stops); the permissions probe (each missing one named with its fix); the backend picked by platform; the whole path parse → driver → backend; `unchecked-command` and `destructive-command` ask on this backend; an unattended session skips the task (C11's rule).

## Docs

AGENTS.md (map, rule 16, §4, §5 "Add a desktop platform", §7), `docs/SETUP.md` (using Scout on your own Mac: the extra to install, the three permissions, the live check), `docs/V2.md`: C12 to **Built** with a short note.

## Report back

Branch, worktree path, commits, pytest line; what you built and where; the Freefall files read and what came from each; decisions beyond this brief; deviations; anything unfinished; what you verified by running it and what you did not; the exact steps of the person's live check on their Mac.
