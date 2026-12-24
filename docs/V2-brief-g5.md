# Version 2, gate G5 — builder brief for G5's eval tasks

The orchestrator sends this brief to a builder (Claude Opus, in its own git worktree). [V2-progress.md](V2-progress.md) says where the build stands.

---

You are the builder for G5's eval tasks in Online Scout, a local-first web agent in Python. An orchestrator checks your diff and merges it; a second model reviews it later, so your tests must show every claim. Do the work yourself and start no subagents. You build and test the tasks only. **Running the gate is the orchestrator's job**: it needs the model server, which is not available while you work, so make no call to it.

## Why

V2.md's G5 row: "New eval tasks: sign-in on a local site, downloads from a misbehaving local server, desktop tasks on a fixture app, a lead that is retried and closed". Acceptance: ≥ 85 % over 3 repeats, and G1–G4 not below the V0 baseline. Every V2 package is merged except C13 (later), and none of these tasks exists yet. `evals/tasks/tasks.yaml` holds phases 1–6: phase 5 is the desktop (`k01`), phase 6 the API recipes (`a01`).

## What the tasks are

A new phase, **phase 7**, holding at least these, each written so a run is decided by code from the record, the library and the fixtures. Never grade by a model: the grader would be the agent's own model.

1. **Sign-in on a local site (S3).** The fixture is a small sign-in site, with one page behind the sign-in that shows a token only after a correct sign-in. Its vault entry is made for the task alone: a temporary `SCOUT_HOME` and `SCOUT_VAULT_KEY`, a fixed test password, never a real one. The objective asks for the page behind the sign-in. Checks:
   - the token is in the report;
   - the task's record has a `sign_ins` entry that succeeded;
   - the password appears nowhere in the task folder (record, events, evidence, step log) or the report.
2. **Downloads from a misbehaving local server (F1, F2, F4, Q5).** Built on `tests/file_server.py`'s behaviours: a body cut short and resumed by range, a wrong `Content-Length` or Content-Type, an HTML page where a PDF should be, a host that refuses (403) while a free copy elsewhere works, a published sha256 that must match. One task, or two, as you judge. Checks:
   - only verified files are filed (`verified_files`, the file's sha256 equal to the one the fixture serves);
   - the refused or broken copy is never filed;
   - the report says what failed.
3. **Desktop tasks on a fixture app (C6–C8).** On the VM's disposable desktop with `deploy/desktop/fixture_app.py`, as `scripts/desktop_check.py` copies it in. At least one task, decided by what the fixture records it was told: a typed value, a pressed button. A file the task leaves can be checked with the existing `desktop_file` check.
4. **A lead that is retried and closed (N4).** The first run meets an outage for a file (503 with Retry-After, or connection refused), and the lead is recorded `automatable`. The fixture then recovers, and `leads.retry` (as `python -m scout retry-leads <id> --automatable --early` does) files it and closes the lead. Checks:
   - the lead's status is closed;
   - the item is in the library with its verified file;
   - the retry made no model call (`NoModel`).

## Where things run (the real setup)

- **Tool HTTP** (`fetch_page`, downloads, `save_to_library` with a url) leaves from this machine through `scout.net.http_client`, so a fixture server on this machine's `127.0.0.1` is reachable for the download and lead tasks.
- **The browser** runs on the VM by default (`SCOUT_WHERE=vm`), and the VM cannot reach this machine's loopback. A sign-in fixture must therefore be served where the browser is. Plain `http` is accepted for a sign-in only on a loopback host (`signin.PLAIN_HTTP_OK`). Choose one way, explain it in the task's comment, and make it work in both modes if you can:
  - run the task with `env: {SCOUT_WHERE: local}`, the local Brave profile pair on this machine (docs/SETUP.md §4.4);
  - or start the fixture on the VM's loopback for the task's duration, over Scout's ssh as the `scout` user (`hosts.SSH_OPTS`, rule 8), and stop it afterwards.
- **The desktop** runs on the VM in the disposable container (`Desktop.start`); the fixture app is copied into it as `scripts/desktop_check.py` does.
- **Fixtures are started and stopped by the eval runner**, per task: a `fixture:` field naming an entry of one table in `evals/` (the repository's pattern: one entry per fixture, with a meaning, start, stop, and what the checks read from it). Never by hand, and never left running.
- **New harness features** go into `evals/phase_tasks.py` as small additions: a task with a second stage (the lead retry), a check that asks a fixture what it saw, a check on the vault or the leads. Existing checks and tasks stay as they are: invariant 13, never change a task's checks once results exist.

## Read first

- `AGENTS.md`: §3 rules 3, 5, 7, 8, 10, 11, 13; the rows for `scout/signin.py`, `scout/vault.py`, `scout/leads.py`, `scout/tools/fetch.py`, `scout/tools/locations.py`, `scout/desktop.py`, `scout/computer/loop.py`; §5's "Add an eval case".
- `evals/phase_tasks.py` (`run_one`, `evaluate`, `run_set`), `evals/tasks/tasks.yaml` (phases 5 and 6 as models).
- `tests/file_server.py`, `tests/browser_fixtures.py`, the local sign-in site of `tests/test_v2_s3.py`, `deploy/desktop/fixture_app.py`, `scripts/desktop_check.py`, `tests/test_v2_n4.py` (`retry`).

## Hard rules

- Work only in your own checkout. No push, no PR.
- No new Python dependency. Tests offline: no model server, no VM, no network.
- Do not edit `.env`. No machine names, addresses, users or keys in any file.
- Never a real credential: the sign-in task's password is a test value made for it.
- Every gate stays (approvals, passwords, CAPTCHAs, routes).
- Old records load. Existing eval tasks and their checks are unchanged.
- Commit early: a WIP commit after each part, at least every 30 minutes.

## Tests

Offline, with `tests/mock_server.py`'s fake model where a run is needed, or by calling the harness's pieces directly:
- each fixture starts, serves what its task needs and stops, leaving no process and no port;
- each new check passes on a record made to pass and fails on one made to fail, including the password found in a file and an unverified file filed;
- the lead task's second stage files and closes the lead with no model call;
- the new tasks load and are well formed (phase 7, `needs`, checks known to `evaluate`);
- `python -m evals.phase_tasks --phase 7 --phase-only --skip-needs browser,desktop` runs offline against the mock server as far as it can, and says clearly which tasks it skipped.

## When you are done

The full suite passes (`SCOUT_TEST_SLOW=2 .venv/bin/python -m pytest -q`, about 15 minutes).

Docs:
- AGENTS.md: the eval rows (phase 7, the fixture table) and §5's row for adding a fixture;
- docs/V2.md's G5 row: the tasks' ids. Its State stays for the orchestrator.

Report:
- the branch, the last commit and the test count;
- the exact command for the gate, and what each task needs: the VM, the desktop, local mode;
- what the orchestrator must check live before the gate counts: one run of each new task.
