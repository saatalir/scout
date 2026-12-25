# Rebuild or restore Online Scout

Use this guide on a fresh machine or after losing a development environment. The repository contains source, fixtures and configuration templates. Model weights, browser sessions, private keys, the credential vault, task history and library contents come from your own installation or backups.

## 1. Pick a starting point

| Goal | Required | Can stay offline |
| --- | --- | --- |
| Test the code | Python, development dependencies, Playwright Chromium for browser tests | Model service, browser VM, Tor, VPN |
| Run a local public-page trial | A compatible model, visible Brave, an authorized network route | Browser VM and hypervisor |
| Use an isolated browser or disposable desktop | Browser VM, matching helper, verified SSH access | Local desktop input |
| Restore existing work | The original task and library paths, private state and required key sources | Live services until the restore is checked |

Use a macOS or Linux checkout. Install Python 3.12 with venv support, Git and enough space for browser binaries and your workload. Linux may also need Chromium system libraries. The project requires Python 3.11 or newer. The dependency list in [pyproject.toml](../pyproject.toml) uses minimum versions. A new install can resolve newer packages.

## 2. Recreate the code environment

The public release branch is [main](https://github.com/stamatiskantiloros-sk/scout/tree/main). Use a Git clone for the full verification procedure. A ZIP download lacks the Git index used to inspect tracked files. For a fresh public checkout, start in a parent directory. If you already have the source, start at the virtual environment step. To reproduce a known release, check out its recorded revision in a new directory before installing dependencies.

```bash
git clone --branch main --single-branch https://github.com/stamatiskantiloros-sk/scout.git online-scout
cd online-scout
git rev-parse HEAD
git status --short
```

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
python -m pip check
python -m playwright install chromium
python -c 'import scout, sys; print(sys.executable, scout.__file__)'
python -m scout --help
```

The interpreter should be in this checkout's `.venv` and the module in this checkout's `scout` directory. Keep the checkout in place. Configuration, browser helpers and evaluation fixtures are located relative to it. On Linux, if Playwright reports missing system libraries, review `python -m playwright install-deps chromium` before running it with the required host privileges.

### Check the installation without a model

```bash
python -m pytest -q -m 'not browser'
python -m pytest -q
```

The full suite also starts local Chromium and loopback fixtures. Run from a normal user account in an environment that permits loopback sockets. If the short run passes and the full run fails, check browser binaries, platform libraries and local port restrictions first. Use `python -m pytest -q -x` to see the first failure. Record the revision, operating system, Python version, failing test and final test line. Keep raw logs private.

For a reproducible installation, store the output of `python -m pip freeze --exclude-editable` with your private build records, along with the exact source revision and platform. Review it for private URLs before sharing. On a matching platform, supply the saved package versions as constraints to the editable install. Rebuild the virtual environment when moving machines.

## 3. Configure a new installation

Create the settings file only if absent.

```bash
test -e .env || (umask 077 && cp .env.example .env)
chmod 600 .env
```

Edit the file locally. Real environment variables take precedence, so check the shell and service configuration if a change appears ineffective. Keep actual credentials out of commands, shell history and Git.

| Setting | Recommended first trial | What to verify |
| --- | --- | --- |
| `STRATA_BASE_URL` | Your endpoint ending in `/v1` | The workstation can reach the same endpoint used by Scout. |
| `STRATA_API_KEY` | Your service credential, or `none` for a server deliberately configured without authentication | Never paste it into a task. |
| `STRATA_MODEL` | Exact served model ID, or `auto` | A missing preferred model can trigger fallback. Check the ID actually selected. |
| `SCOUT_ROUTER` | `direct` | This selects the model client. Website routing is separate. |
| `SCOUT_WHERE` | `local` with Brave installed | Visible browser on the workstation. |
| `SCOUT_VM_MANAGE` | `off` | Avoid automatic VM maintenance during initial checks. Use `report` before considering `auto`. |
| `SCOUT_APPROVALS` | `ask` | The supplied default is `auto`. Override per task as needed. |
| `SCOUT_TOR` / `SCOUT_ROUTES` | `ask` / empty for interactive use | An explicit route list takes precedence. Give agents a preauthorized list. |
| `SCOUT_HOME` | Default `~/.online-scout` or a private absolute path outside the checkout | Private state and credentials. Use mode 0700. |
| `SCOUT_TASKS_DIR` / `SCOUT_LIBRARY_DIR` | Private, persistent directories | By default `tasks/` and `library-inbox/` under the checkout. Preserve both when moving. |

For a shared checkout, use distinct private directories for each operator. A custom task directory alone does not isolate a vault, profile or library. Never point a test installation at a production account.

## 4. Bring services up one at a time

1. **Model.** Follow [STRATA.md](STRATA.md) or supply an existing compatible server. Run `python -m scout models --json`. Confirm the selected model, then `python scripts/check_connection.py` for a live capability check. If listing works but actions fail, check tool calling, image support and request timeouts.
2. **Browser.** For the local path, run `python -m scout doctor --where local --no-tor`. For a VM, follow [the VM guide](../deploy/browser-vm/README.md). Verify SSH host identity out of band. Install the helper from the same revision and restart old VPN browser profiles before testing their new proxy flags.
3. **Small public task.** Run the [bounded example](../README.md#run-a-small-task) with a permitted route. Check the final task status, source URL and saved record. If it pauses, diagnose the reason before retrying.
4. **Optional capabilities.** Add Tor, VPN, vault entries or desktop permissions individually using [SETUP.md](SETUP.md). A working local browser does not prove that the VM, isolation, credentials or desktop are ready.

## 5. Restore private state without losing work

Before migrating, stop jobs and active tasks cleanly, check `python -m scout status` and record any open handoffs. A parked desktop may still contain files. Export those before replacing the VM. Do not copy a live database, browser profile or in-progress task tree and assume it is consistent.

| Asset | Restore and validate |
| --- | --- |
| Private configuration | Restore from a protected backup. Compare variable **names** with [the example](../.env.example). Recheck paths and host identity. |
| Scout home | Restore the whole directory with owner-only permissions, including vault, site profiles, registration state and VM recovery records. Check any separately configured file overrides. |
| Vault key | Restore access to the original OS keyring entry or securely provision the original key source. An encrypted vault alone cannot restore access. If opening fails, stop and preserve both copies. |
| Task and library directories | Restore together at their original paths where possible. Records can contain absolute file references. Check `list` and `show TASK_ID` and inspect the actual attachment before resuming. |
| Profiles, VM disks and SSH material | Restore separately on the correct host. Confirm owner, permissions, mounts, helper version and browser route. Never reuse an unknown disk or accept a changed host key blindly. |
| Playbooks and schedules | Review personal playbooks and list installed schedules with `python -m scout schedule --list`. Recreate only intended jobs on one host. |

Use a separate restore location first. Keep the original backup until a representative task and attachment have been checked. Run `python -m scout status TASK_ID` before resuming. A record from a different host can be **unknown**. Confirm that the old host is idle before investigating stale state. Avoid blanket deletion of locks, journals, pending transactions or partial downloads.

If VM recovery reports an unverified migration, preserve both copies and follow its recovery instructions. A clean reinstall of the CLI does not repair a damaged VM. If a library operation timed out during publication, inspect the index and item before submitting the same work again.

## Measure a live build

These commands consume model capacity, can contact external sites and can create test tasks, browser state and library items. Use a disposable evaluation environment. Run them only when the operator has allocated the model and authorized the relevant routes and fixtures.

```bash
python -m evals.run --repeats 3
python -m evals.phase_tasks --phase 3 --repeats 3
python -m evals.phase_tasks --phase 4 --phase-only --repeats 3
python -m evals.phase_tasks --phase 7 --phase-only --repeats 1
python -m evals.phase_tasks --phase 7 --phase-only --repeats 3
```

The first command checks model roles. Phase 3 includes the earlier task phases. Phase 4 alone measures the research and campaign cases. The single phase-7 run is a smoke test. It cannot qualify as G5. G5 needs all five tasks in each of at least three repeats, at least 85% overall, and separate G1–G4 results meeting the baseline. Check the [task definitions](../evals/tasks/tasks.yaml) and [thresholds](../evals/thresholds.yaml) for the installed revision.

Compare reports under `results/` by task ID and repeat. Keep model ID, serving configuration, revision, allowed routes, steps, elapsed time, verified outputs, skipped tasks and failure reasons together. Separate service outages and fixture failures from model errors. A stopped run is incomplete. Do not weaken checks to reproduce an earlier score. Inspect `git diff -- evals/strata_pin.json` after a live evaluation and review any fingerprint changes before publishing.

## When a rebuild fails

| Symptom | First check |
| --- | --- |
| Imports resolve elsewhere | Check the interpreter and module paths from step 2. |
| Startup exits without a task | Check model listing, endpoint, credential source and selected router. |
| Browser fails but HTTP works | Check Brave, the chosen profile, display and browser host. |
| VM refuses to start or repair | Check the configured domain, owner, lease, host key, mount facts and recovery journal. |
| Repeated timeouts | Compare queue wait with token generation, request timeout and job deadline. |
| A task stops early | Read `pause_reason`, open leads and denial hints. Use [the agent guide](AGENT_INTEGRATION.md#interpret-the-result) to choose the next action. |
