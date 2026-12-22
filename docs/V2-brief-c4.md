# Version 2, Stage 3, group 3 — builder brief for C4 (the desktop helper on the VM)

The orchestrator sends this brief to the builder (Claude Opus, in its own git worktree). The message that sends it names the main checkout, the commit of `v2` to start from and the number of tests passing there. [V2-progress.md](V2-progress.md) says where the build stands.

---

You are the builder for package C4 of Version 2, Stage 3, in Online Scout, a local-first web agent in Python. C4 lets Scout see and act on the disposable desktop: a container on the browser VM. Another model reviews your diff and an orchestrator merges it. Do the work yourself; start no subagents.

## Read first

1. `AGENTS.md`; `docs/V2.md` §2, §3, §5 and the C4 row (your specification) and C6 row (your caller).
2. `scout/computer/`: `backend.py` (the seam you implement, `disposable`), `events.py`, `keys.py`, `driver.py`, `capture.py`, `gate.py`, `fake.py`.
3. `scout/desktop.py`, `deploy/desktop/`, the desktop parts of `deploy/browser-vm/scout-browser` and `setup.sh`, `scout/browser/hosts.py`, `tests/fake_ssh.py`, the desktop tests.
4. Freefall's Linux client, MIT, https://github.com/walidboulanouar/freefall at `67d3757`: `clients/linux/src/atspi.rs`, `ax.rs`, `input.rs`, `x11.rs`, `windows.rs`, `pixels.rs`. Clone it outside your checkout, read it, never run it. Port the design into Scout's Python with credit lines.

## Hard rules

- Work only in your own checkout; from the main checkout use only the virtualenv. No push, no PR, no change to remotes. Do not read or edit `.env`. No machine data in files.
- No new Python dependency on the workstation. Inside the image, Debian packages are fine; keep them few and say what each is for.
- Tests are offline: no network, VM, display or podman. **Do not touch the real VM.** The orchestrator does the live check.
- The desktop keeps every isolation flag it has (rootless, no capabilities, read-only root, no route to the VM's loopback, view on `127.0.0.1` only) and is removed when the task ends (AGENTS.md rule 16). The helper listens on no TCP port.
- Every ssh call uses `hosts.SSH_OPTS` with the target after `--`.
- A password field's text is never read, inside the container either: it must not leave the accessibility call.
- Commit early: a usage limit can stop you at any time. WIP commits as you go, one commit at the end.

## What to build

**The helper inside the container** (`deploy/desktop/desk-helper`, Python from Debian, standard library plus the Debian packages for X11 and AT-SPI).
- One process per task connection, started by `podman exec -i <container> desk-helper` over Scout's ssh connection. It speaks one JSON object per line on stdin and stdout: a request with an id, one answer with the same id. A version in the first answer. Standard error is for logs, and never holds typed text or field values.
- **No `sudo` is needed on the VM to install or update it.** Everything new lives in the image, which the Scout user builds with rootless podman. `scout/desktop.py` can tell which image is there (a label holding a hash of `deploy/desktop/`) and, when it is missing or old, rebuild it: copy the folder over ssh, `podman build` as the Scout user, then go on. Say what is happening and how long it takes; a failed build names the cause and the fix. `scout doctor`'s `desktop` probe reports an old or missing image as "will be built on first use" (only that probe; nothing else in `scout/doctor.py`).
- **Operations**, one table: capture (PNG with filter None or Sub, and a cheap change signal from XDamage or a hash, so an unchanged screen costs almost nothing), elements, post events (XTest), act on an element, open, held, release all, windows (title, app, focused).
- **Elements** over AT-SPI: id, role, name, value, enabled, focused, password flag, rectangle in screenshot pixels; only what is visible on the screen; limits and time bounds as in Freefall (`elements.py`, `ax.rs`), so a huge page or a stuck app returns a partial table that says so, never hangs. The browser in the image starts with accessibility on, so web pages have elements too.
- **Act on an element**: find it again, check with `Element.same` semantics that it has not changed, then press, type or focus through accessibility, falling back to the pointer. Changed or gone: refused.
- **Held keys and buttons** are let go when the connection ends for any reason, including a killed ssh.
- **Files a person needs**: the screenshot and downloads paths already in `scout/desktop.py` keep working.

**The backend** (`scout/computer/desktop_backend.py`): `VMDesktopBackend(Backend)`, `platform = "linux"`, `disposable = True`, over one long-lived ssh process per task. Timeouts per call; a lost connection is reconnected once, after which every held key is known to be up; an answer that does not match its request is dropped. Failures name the cause and the fix (no podman, image missing, container gone, helper version different, accessibility bus missing).

**Varied setups.** Works when accessibility is not available (screenshots and raw input still work, and the backend says elements are missing, so the gate treats focus as unknown); on arm64 and x86-64; with another geometry than 1280×800; the VM has 2 cores and 8 GB, so the helper stays small.

**Tor.** As today: with the task's Tor choice on, the desktop is not opened.

## Tests

- The helper's operations against a fake X11 and a scripted accessibility bus (import the helper as a module; keep its OS calls behind two small classes).
- The backend against the helper run as a local subprocess with those fakes, through `tests/fake_ssh.py` where ssh matters: every method, timeouts, a killed connection with a held key, a helper of another version, a password field whose text never appears anywhere on the wire.
- The whole path: `parse` → `driver` → `VMDesktopBackend` → helper with fakes.
- The image: a check that the Containerfile copies everything the label's hash covers; a missing or old image triggers one build; a build failure is reported.
- A small GTK fixture app (`deploy/desktop/fixture_app.py`, not installed in the image by default) and `scripts/desktop_check.py`, for the orchestrator's live check: start a desktop, open the fixture, list elements, click by element and by coordinates, type, check the password field is flagged and its text absent, hold and release a key, kill the connection with a key held, capture timing, close.

## Built to be extended

One table of operations in the helper. AGENTS.md §5 rows: "Add a desktop helper operation", "Change what is in the desktop image".

## Docs

AGENTS.md (map, §4 for the live check), `docs/SETUP.md` (the desktop: how the image is built and updated without `sudo`), `docs/V2.md`: C4 to **Built** with a short note.

## Report back

Branch, worktree path, commit, pytest line; what you built and where; the Freefall files read and what came from each; the size the image should have and the time a build should take, if you can estimate them from the package list; decisions beyond this brief; deviations; anything unfinished; what you verified by running it and what you did not.
