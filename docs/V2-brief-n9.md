# Version 2 — builder brief for N9 (environment drift)

The orchestrator sends this brief to the builder (Claude Opus, in its own git worktree) for package N9. It is kept here in case the build is paused; [V2-progress.md](V2-progress.md) says where the build stands. The message that sends it names three values: the path of the main checkout, the `v2` commit to start from, and the number of tests passing there.

Why it exists: the user said on 2026-12-22 that Scout is agentic first and runs on varied setups and machines, so it must account for them. That same day the environment drifted in six ways:

- The Strata endpoint moved host and port.
- The served model changed.
- The browser VM was reinstalled and renamed, which gave it a new host key.
- This machine's Scout key was not authorized on the new VM.
- The VM's Tailscale was logged out.
- Helper agents on the GPU host pointed at dead model ports.

All the while `.env` still named the old values. Each problem was found and fixed by hand. N9 makes Scout find them and say the exact fix.

---

You are the builder for package N9 of Online Scout, a local-first web agent written in Python. Another model will review your diff afterwards, and an orchestrator will merge it, so leave the work committed on your branch and report back precisely. Do the work yourself; start no subagents.

**Start here**
1. Check that your working directory is a git worktree on `v2` at the commit named in the message (`git log --oneline -1`). If it is not, stop and report.
2. Read:
   - `AGENTS.md`, all of it.
   - `docs/V2.md`: §2, the N9 row in §4, and §7.
   - `docs/V2-progress.md`, the paragraph "Environment drift".
3. Read the code you build on:
   - `scout/startup.py` (Q1's startup check and the token-budget probe).
   - `scout/cli.py` (`startup_check`, the commands).
   - `scout/strata_info.py` and `evals/strata_pin.json` (the fingerprint and pin, X4).
   - `scripts/check_connection.py` and `scripts/browser_check.py` (the layered checks).
   - `scout/browser/hosts.py` (SSH to the VM, `run_helper`, `helper_start_args`).
   - `scout/browser/config.py`.
   - `scout/net.py` (the Tor tunnel).
   - `scout/budgets.py` (the server-info lookups).
   - `deploy/browser-vm/scout-browser` (the helper; it has a version you can compare).
   - `scout/config.py`.

**Hard rules**
- Work only inside your own checkout. Never edit, stash, reset or commit in the main checkout. You may use its virtualenv, read-only, to run tests.
- Do not push, do not open a pull request, do not change remotes.
- No new dependencies.
- Tests must not need the network, the model server or the VM. Use fakes: a local HTTP server on 127.0.0.1, and `tests/fake_ssh.py` for ssh.
- Never weaken a safety rule to get past drift:
  - Never accept a changed host key automatically. Show the old and new fingerprints and the exact command for the person to run after checking.
  - Never change the Tor choice, never fall back to direct.
  - Never use a model other than the pinned one silently.
  - Rules 3, 8, 10 and 14 of AGENTS.md §3 hold.
- Do not put machine names, addresses, users or keys into any file (rule 7), and do not read or edit `.env`.
- Stay in scope: N9 only. Another builder works on `scout/computer/` (C3 and C5); stay out of it.

**Running the tests**, from your checkout root:

    <main checkout>/.venv/bin/python -c "import scout; print(scout.__file__)"
    <main checkout>/.venv/bin/python -m pytest -q

The first command must print a path inside your checkout. All existing tests must still pass, plus yours. Local-Chromium tests flake under load; rerun a failure alone before treating it as real. Do not kill other processes.

**What to build**

- **`scout doctor`.** A new command that runs a table of probes (`PROBES`), one entry each.
  - Each entry has: a name, what it needs, a small function that returns OK, WARN or FAIL with the cause, and the exact fix (what to set in `.env`, or what to run, and where).
  - Output is one line per probe, in order, as the repository's checks already print (AGENTS.md §6). Exit 0 when nothing FAILs.
  - `--json` gives the same results for agents.
  - The startup check of `run` and `resume` (Q1) runs the subset it needs, so a run that cannot start says the cause and the fix before the first step.
- **The probes**, at least these:
  - The model server answers at `STRATA_BASE_URL`; when it does not, the fix names the variable. If a model is served but it is not `STRATA_MODEL`, the probe says which model is served and that `STRATA_MODEL=<served>` would use it. It never switches by itself, and it says that a pinned gate (`evals/strata_pin.json`) was measured on another model.
  - The fingerprint against the pin: which fields changed (model, context, slots, template). That is a WARN, not a FAIL, for a run; the eval runner already refuses to call a gate passed on another Strata.
  - The API key is accepted (401 means a wrong or missing key, and the fix names the variable).
  - The browser host:
    - DNS or Tailscale name resolves.
    - SSH reaches it in batch mode with Scout's key.
    - "Permission denied (publickey)": the fix is to add the shown public key to the VM's `authorized_keys`, with the exact command.
    - A changed host key: show the expected and the presented fingerprints. The fix is to verify out of band, then `ssh-keygen -R <host>` and reconnect. Never done automatically.
    - The helper is installed and its version matches the repository's `deploy/browser-vm/scout-browser`; on a mismatch the fix is the `setup.sh` command.
  - Tor:
    - When the task's or the setting's Tor choice is on, the tunnel and the VM's tor answer.
    - When it is not, the probe is skipped and says so.
  - The local profile pair when `SCOUT_WHERE=local`, and the desktop image when the desktop is used: only what can be checked without starting heavy things.
  - `SCOUT_HOME` and the vault: present or not; the key source readable. Never read a secret.
- **Hints from the error text.** A probe that fails reads the error for known causes, through one table (`CAUSES`: a pattern, then the cause and the fix). Examples:
  - "Connection refused" on the port: the server is not running, or listens elsewhere.
  - "Host key verification failed".
  - Tailscale "Logged out" or "offline, last seen" (from `tailscale status` when the tailscale command exists).
  - "No route to host".
  - A 404 "model not loaded".

  A new cause is one table entry.
- **Safe fallbacks only.** The user may list alternatives, and Scout tries them in order:
  - `STRATA_BASE_URL_ALTERNATES` (comma list) for the model server.
  - `SCOUT_VM_HOST_ALTERNATES` for the browser host.

  The first that answers and passes the same checks is used for that run, and the run says which one. A host-key mismatch is never an alternative: it stops. Nothing changes routing, Tor or keys.

  Both variables are empty by default. Document them in `.env.example`.
- **Varied setups.**
  - A machine without the `tailscale` command, without `ssh-keygen`, or on Linux instead of macOS still runs every probe it can and says which it skipped and why.
  - Probes have short timeouts, so `scout doctor` finishes in seconds when a host is down.
- **Tests:** one per probe and per cause, using fakes:
  - A fake server on 127.0.0.1 that serves another model.
  - One that returns 401.
  - A closed port.
  - `fake_ssh.py` scripted to say "Host key verification failed", "Permission denied (publickey)", and a helper of another version.
  - A missing `tailscale` command.
  - The alternates tried in order.
  - A host-key mismatch never using an alternate.

  For every case, check that the cause and the exact fix are named, and that nothing unsafe is done automatically.

**Built to be extended.** `PROBES` and `CAUSES` are tables, each with one entry per case. Add AGENTS.md §5 rows "Add a drift probe" and "Recognise another failure cause".

**Docs**
- `AGENTS.md`: the map entry, §4 (add `python -m scout doctor`), §5 rows, §7 rows for the alternates.
- `docs/SETUP.md`: a section "When something moved", listing what `scout doctor` reports and what to do for each case.
- `.env.example`.
- `docs/V2.md`: set N9 to **Built** with a short note. Edit no other part of it.

**Commit**: one commit, after running the full suite.

**Report back:**
- Branch name and worktree path.
- Commit.
- What you built and where.
- The final pytest line.
- Every decision beyond the ones above.
- Deviations.
- Anything unfinished.
- Bugs noticed outside scope.

Say plainly what you verified by running it and what you did not.
