# Version 2, Stage 2, group A — builder brief for S2 and S1

The orchestrator sends this brief to the builder (Claude Opus, in its own git worktree) for packages S2 (vault) and S1 (site profiles). The brief is kept here in case the build is paused; [V2-progress.md](V2-progress.md) says where the build stands. The message that sends it names the path of the main checkout, the commit of `v2` to start from and the number of tests passing there. Paths stay out of the repository (AGENTS.md rule 7).

The brief settles, conservatively, the points the package rows leave open. The builder records each one it relies on in its commit messages. The reviewer (Gemini Neon) gets the commit range, the S1 and S2 rows of [V2.md](V2.md), AGENTS.md §3 and these decisions, but not the builder's conclusions.

---

You are the builder for one group of work packages in Online Scout, a local-first web agent written in Python. Build packages S2 (vault) and S1 (site profiles) of Version 2, Stage 2, in that order. Another model will review your diff afterwards, and an orchestrator will merge it. So leave the work committed on your branch and report back precisely. Do the work yourself; start no subagents.

**Start here**

1. Your working directory should be a git worktree of the repository. It should start from the `v2` branch at the commit named in the message that sent you this brief. Check with `git log --oneline -1`, and check that `docs/V2.md` shows Q1–Q9 as Merged. If either check fails, stop and report it; do not try to fix the checkout yourself.
2. Read `AGENTS.md` fully. Then read `docs/V2.md` §2, §3 and the Stage 2 table in §4. The S1 and S2 rows are your specification, and their Acceptance column is what your tests must show. S3 (`sign_in`) comes next, in another group: build what it will call, but do not build it.
3. Read the code you will touch before you change it:
   - `scout/browser/config.py`: profiles, `load_browser_config`, `where`.
   - `scout/browser/hosts.py`: `start_profile`, `helper_start_args`, local profiles, temporary profiles.
   - `scout/browser/session.py`.
   - `scout/browser/agent_tools.py`: `BrowserRunner`, `browser_open`.
   - `deploy/browser-vm/scout-browser`: how a profile's data directory is chosen on the VM.
   - `scout/agent.py`: how a task picks its profile; the Tor choice.
   - `scout/cli.py`: subcommands; `FIXED_PER_TASK`.
   - `scout/task.py`.
   - `scout/independence.py`: `registrable_domain`.
   - `config/browsers.yaml`.
   - Their tests: `tests/test_v2_stage1.py` holds the Q1–Q4 tests, including the `FIXED_PER_TASK` ones, and `tests/browser_fixtures.py` serves pages to the local headless Chromium.

**Hard rules**

- Work only inside your own checkout. Never edit, stash, reset or commit in the main checkout. You may use its virtualenv, read-only, to run tests.
- Do not push, do not open a pull request, do not change remotes.
- **Dependencies:** two new ones are already installed in that virtualenv and listed in `pyproject.toml`: `cryptography` and `keyring`. Use them, and add no others. The one-time codes (RFC 6238) take a few lines of the standard library.
- **No network in tests:** tests must not need the network, the model server or the browser VM. A test server binds to `127.0.0.1` on a free port.
- **Never touch the user's real secrets:**
  - Tests must never touch the user's real OS keyring, vault file or home folder. Use a fake keyring backend and temporary paths, for example by setting `SCOUT_HOME`, and make the default impossible to reach by accident from a test.
  - `tests/conftest.py` should guard this for the whole suite.
- Do not change the checks of existing eval tasks in `evals/tasks/tasks.yaml` (invariant 13).
- **Old records:** old task records must keep loading and resuming, so every new record field needs a default.
- **Invariants:** every invariant in AGENTS.md §3 applies as written. In particular:
  - Passwords are still never typed by `browser_type` or the vision tools. The vault stores them; only S3 will enter them.
  - Tor is never left. A site profile that does not route through Tor is never used by a task whose Tor choice is on.
  - The VM's ports stay on `127.0.0.1`.
- **No personal data in files:** do not put machine names, addresses, users, keys or real site credentials into any file (rule 7). Do not read or edit `.env`.
- **Stay in scope:** S2 and S1 only. Note bugs outside your scope in your report and leave them.

**Running the tests**, from your checkout root:

    <main checkout>/.venv/bin/python -c "import scout; print(scout.__file__)"
    <main checkout>/.venv/bin/python -m pytest -q

The first command must print a path inside your checkout, not the main one. If it prints the main checkout, fix how you invoke Python; do not reinstall anything into that virtualenv. All existing tests must still pass, plus yours. The full suite takes about 4 minutes.

**What to build**: follow the S2 and S1 rows. The points the rows leave open are decided below. Record each decision you rely on in the commit message of its package.

S2, vault (`scout/vault.py`).
- **Scout's own folder.** Add one setting, `SCOUT_HOME` (default `~/.online-scout`, created with mode 0700). It holds personal files that must never be inside the repository: the vault and (S1) the site profiles. `SCOUT_VAULT_FILE` (default `$SCOUT_HOME/vault`) overrides the vault's path.
- **Encryption.**
  - AES-256-GCM (`cryptography`'s `AESGCM`) with a random 32-byte key and a fresh 12-byte nonce on every write.
  - The file is a small versioned header plus the ciphertext. The header is the associated data, so tampering with it fails too.
  - Writes are atomic (temporary file, fsync, rename) with mode 0600.
  - Two processes writing at once must not lose an entry: lock around read-modify-write.
- **The key.**
  - **Sources:** one ordered table of key sources, each a small function: first `SCOUT_VAULT_KEY` (the key as URL-safe base64, for a host with no keyring), then the OS keyring through `keyring` (fixed service and account names, as constants).
  - **Creation:** the first `vault add` with no vault file creates the key in the first writable source.
  - **Fail closed:**
    - If a vault file exists and no source has a key, stop with an error that says how to supply it. Never make a new key that would orphan the file.
    - A wrong key or a damaged file stops with a clear error, reads nothing and writes nothing.
- **Entries.**
  - One entry per site name, with these fields: `domains` (registrable domains, at least one), `username`, `password`, optional `otp_seed` (base32), `notes`.
  - A dataclass whose `repr` and `str` mask every secret (password, seed). No method returns a secret inside a message or an exception.
  - API for S3:
    - `entry_for_url(url)` matches the URL's registrable domain (`independence.registrable_domain`) exactly against an entry's domains, so a look-alike never matches.
    - `otp_now(entry)` computes the current one-time code in code.
  - Test the TOTP against the RFC 6238 test vectors.
- **Commands.**
  - `scout vault add <site> --domain D [--domain D2 …] --user U [--notes …] [--otp]` reads the password with `getpass`, twice, and the seed with `getpass` when `--otp` is given. Never accept a secret on the command line or from the environment.
  - `scout vault list` prints site names and their domains only.
  - `scout vault remove <site>`.
  - Adding an existing site asks before replacing it; `--replace` skips the question.
- **Tests:**
  - A round trip.
  - A wrong key fails closed, and a tampered file fails closed.
  - A missing key with an existing file fails without writing.
  - `list` shows no user name, password, seed or notes.
  - Look-alike domains do not match.
  - No secret appears in stdout, stderr, the task record, `events.jsonl` or an exception message after `add`, `list`, `remove` and an API lookup inside a task.

S1, site profiles.
- **Commands.** `scout profile add <name> --site <domain> [--site D2 …] [--base <profile>]`, `scout profile list`, `scout profile remove <name>`.
- **Storage.** Site profiles live in `$SCOUT_HOME/site-profiles.yaml` (`SCOUT_SITE_PROFILES_FILE` overrides it), never in `config/browsers.yaml`: the sites a person signs in to are personal.
- **What a site profile is.**
  - A copy of a base profile with its own persistent data directory and its own port. The port must be unique among all profiles on that host.
  - The base defaults to the non-Tor profile of the current `where` pair. A site profile based on a Tor profile routes through Tor.
  - `load_browser_config()` merges the site profiles in, so `start_profile`, the VM helper and `open_browser` work unchanged.
  - Find out how the VM helper picks a data directory. If it needs a change for a per-profile directory, make it in `deploy/browser-vm/scout-browser`, stdlib only, and keep ports on `127.0.0.1`.
- **Removing.** `remove` deletes the entry. It deletes no browser data: it prints where the data is.
- **When a task uses one.**
  - **By hand:** `--slot <profile>` on `run` and `resume` picks one. It is a value fixed per task, added through `FIXED_PER_TASK` (the AGENTS.md §5 row "Fix another value per task"), with a record field that defaults to none.
  - **Automatically (what S3 will rely on):** when a task with no slot opens a URL whose registrable domain belongs to a site profile, the browser session moves to that profile. Scout's tabs in the other profile are closed (rule 9: the user's tabs are left alone), and the record notes the move.
  - **Tor:**
    - A task whose Tor choice is on never moves to a non-Tor site profile. It stays where it is, and the tool result says why.
    - A `--slot` that contradicts the Tor choice is refused at start.
    - The Tor choice is never changed.
  - **Not here:** sub-agents do not move (they use the parent's choice of profile). The desktop is untouched.
- **Tests, with the local headless Chromium:**
  - A cookie set by a page served from `127.0.0.1` in one task, under a site profile, is present in the next task under the same profile.
  - Two site profiles do not share cookies.
  - A Tor task does not move to a non-Tor site profile.
  - `--slot` is fixed per task: equal is a note, different is an error.
  - The data directories are created under `SCOUT_HOME` and never inside the repository.

**Built to be extended.** Keep each part that varies in one named table or registry, one entry per case, and the logic that reads them in one small function:
- The key sources (S2). A new source, for example a password manager, is one function and one entry.
- The vault entry's fields (S2). A new field has a default, so old vault files load.
- What makes a task move to a site profile (S1). It is one function.

Do not build a plugin system or anything beyond this. Add a row to AGENTS.md §5 ("Making common changes") for each of these extension points.

**Tests and docs.**
- **Tests:** offline tests for each Acceptance column, in a new `tests/test_v2_stage2a.py`.
- **AGENTS.md:** map entries for the new modules, and §7 rows for the new variables.
- **`.env.example`:** placeholders for the new variables.
- **`docs/SETUP.md`:** a section on the vault (how to add a site; where the key lives; what to do on a host with no keyring) and on site profiles.
- **`docs/V2.md`:** set the State of S1 and S2 to **Built**, with a short note. Edit no other part of `docs/V2.md`.

**Commits:** one per package, S2 first, in the style of the existing history (look at `git log --oneline -15`). Run the full suite before each commit.

**Report back:**
- Your branch name and worktree path.
- Your commits (hashes and subjects).
- Per package, what you built and where.
- The final pytest line.
- Every decision you made beyond the ones above.
- Deviations from the specification, and why.
- Anything unfinished.
- Bugs you noticed outside your scope.

Say plainly what you verified by running it and what you did not.
