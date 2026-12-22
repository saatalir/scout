# Version 2, Stage 2, group C — builder brief for S3

This is the brief the orchestrator sends to the builder (Claude Opus, in its own git worktree) for package S3 (`sign_in`). It is kept here so it is not lost while the build is paused; see [V2-progress.md](V2-progress.md) for where the build stands. The message that sends it names the main checkout's path, the commit of `v2` to start from (after groups A and B are merged) and the number of tests passing there. Paths stay out of the repository (AGENTS.md rule 7).

The points the package row leaves open are decided here, conservatively. The builder records each one it relies on in its commit messages. The reviewer (Gemini Neon) gets the commit range, the S3 row of [V2.md](V2.md), AGENTS.md §3 and these decisions, not the builder's conclusions.

---

You are the builder for one work package in Online Scout, a local-first web agent written in Python: package S3 (`sign_in`) of Version 2, Stage 2. Another model will review your diff afterwards, and an orchestrator will merge it, so leave the work committed on your branch and report back precisely. Do the work yourself; start no subagents.

**Start here**

1. Check your checkout before anything else. It should be a git worktree of the repository, started from the `v2` branch at the commit named in the message that sent you this brief:
   - `git log --oneline -1` shows that commit;
   - `docs/V2.md` shows S1, S2, S4 and S6 as Merged.

   If either check fails, stop and report it; do not try to fix the checkout yourself.
2. Read `AGENTS.md` fully, then `docs/V2.md` §2, §3 and the Stage 2 table in §4. The S3 row is your specification, and its Acceptance column is what your tests must show. Rule 5 changes with S3: only the `sign_in` tool enters a password, from the vault, on the vault entry's own domain; the model never sees it; `browser_type` and the vision tools still refuse password fields.
3. Read the code you will build on before changing it:
   - `scout/vault.py` (S2): entries, the lookup by URL, the one-time codes.
   - `scout/sitematch.py` (the one rule for which site a URL belongs to), `scout/site_profiles.py` (S1: `move_for`, `add`, `slot_problem`) and `Scout._site_move` / `BrowserRunner.switch` in the agent.
   - `scout/approvals.py` (S4): the action classes, the `sign-in` class, `Action`.
   - `scout/hints.py`: `GATES`.
   - `scout/agent.py`: `_browser_call`, `_deny`, the hand-off contract of S6, `TOOLS`, `SYSTEM`.
   - `scout/browser/agent_tools.py`: `BrowserRunner`, the password refusal in `browser_type`, screenshots.
   - `scout/browser/page.py`: the snapshot never reads password values.
   - `scout/vision.py`: screenshots, the password gate.
   - `scout/evidence.py`, `scout/trace.py`.
   - Their tests: `tests/test_v2_stage2a.py` and `tests/test_v2_stage2b.py` hold the Stage 2 tests so far; `tests/browser_fixtures.py` serves pages to the local headless Chromium.

**Hard rules**

- Work only inside your own checkout. Never edit, stash, reset or commit in the main checkout. You may use its virtualenv, read-only, to run tests.
- Do not push, do not open a pull request, do not change remotes.
- No new dependencies. `cryptography` and `keyring` are already there.
- Tests must not need the network, the model server or the browser VM. A test server binds to `127.0.0.1` on a free port. Tests never touch the user's real keyring, vault or home folder. The suite's guard from S2 stays in force.
- Do not change the checks of existing eval tasks in `evals/tasks/tasks.yaml` (invariant 13).
- Old task records must keep loading and resuming: every new record field needs a default.
- Every invariant in AGENTS.md §3 applies as written, with rule 5 as S3 changes it. In particular, CAPTCHAs and bot checks are never solved: a CAPTCHA on a sign-in page ends in a hand-off. Tor is never left, and nothing is typed by the model into a password field.
- Do not put machine names, addresses, users, keys or real credentials into any file (rule 7), and do not read or edit `.env`. Test credentials are made up and obviously fake.
- Stay in scope: S3 only. Sign-up is S5, the next package. Note bugs outside your scope in your report and leave them.

**Running the tests**, from your checkout root:

    <main checkout>/.venv/bin/python -c "import scout; print(scout.__file__)"
    <main checkout>/.venv/bin/python -m pytest -q

The first command must print a path inside your checkout, not the main one. All existing tests must still pass, plus yours.

**What to build**: follow the S3 row. The points it leaves open are decided below. Record each decision you rely on in your commit message.

**The tool**

- `sign_in(site?)`: a browser tool for the agent.
  - `site` is a vault entry's name. When it is missing, the entry is the one `vault.entry_for_url(page URL)` returns (the most specific match).
  - The tool works only in the browser, never on the desktop.
  - The model gets back only `{signed_in: true}`, or `{signed_in: false, reason, next}`. It never gets the user name, the password, the one-time code, the field contents or the entry's notes.

**The domain check, in code, before anything is typed**

- The page's real URL (after redirects) must match one of the entry's domains by `scout/sitematch.py`'s rule (`url_matches`: http(s), no backslash or user name in the authority, the host is the stored domain or a subdomain of it). Never use `independence.registrable_domain` for this: it collapses unknown public suffixes (the reason sitematch exists).
- The form's effective action URL (the submitter's `formaction`, else the form's `action`, read with `getAttribute` as S4's `FORM_FACTS_JS` does), when it has one, must match a domain of the entry too.
- A sign-in form inside a frame counts only when the frame's own URL passes the same check.
- A look-alike domain, another site, `http:` on a site that has `https:` in the entry, or a form that posts elsewhere: refused. Nothing is typed, and the refusal is a new Q8 gate (`sign-in-domain`) in `GATES`.
- An `http:` page is refused unless the host is a loopback address, so the tests can run.

**The site profile**

- Before typing, the session moves to the entry's site profile (`site_profiles.move_for` and `Scout._site_move`, with `BrowserRunner.switch`), so the sign-in persists for later tasks. If the move closed the page, the sign-in page is opened again in the site profile before anything else.
- No site profile for the entry: one is created for it with `site_profiles.add(name, entry.domains, base=the base of the task's route)` (name derived from the entry's site name, made valid and unique), and the record notes it. The user put the site in the vault, so they want it signed in.
- The Tor rules of S1 hold (`move_for` prefers the profile of the task's route; gate `site-profile-tor`): a Tor task never moves to a non-Tor profile, and a created profile is based on the task's route. When it would have to, the sign-in is refused with the reason, and the Tor choice is never changed.

**Finding the fields, in code**

- Rules, in one ordered table:
  - The user-name field: `autocomplete=username` or `email`, `type=email`, then names, ids and labels saying user, email, login or account.
  - The password field: `type=password`; with several, the one in the same form as the user-name field.
  - The submit control: the form's submit button.
- Multi-step sign-ins (user name, then Next, then password) are followed, up to a small fixed number of steps.
- A one-time-code step is recognised by `autocomplete=one-time-code` or names and labels such as otp, code, 2fa or verification. It is filled from `vault.otp_now(entry)` when the entry has a seed. Otherwise the step ends in a structured S6 hand-off ("enter the code sent to you").
- A page with a CAPTCHA or bot check (reuse the existing detection) ends in a hand-off before anything is typed, or as soon as one appears.

**Typing and submitting**

- Values are filled by code: Playwright `fill` on the located element. They go through no agent tool and into no log.
- The submit goes through the S4 policy (`scout/approvals.py`) as an `Action` with `kind="sign-in"`, built like `BrowserRunner._action` builds one (the element's names, the form's and the page's facts), so the classes before `sign-in` in `ACTION_CLASSES` (payment, identity, including a payment or identity page) still send it to the person; an ordinary sign-in is approved in every mode. Record the decision as every decision is recorded. Never read a field's value to build the Action (the S4 rule: only a button's caption).

**Did it work**

- Rules, in one table:
  - **Success:** the password field is gone and no error text shows, or the page moved to another path on the same site, with no password field.
  - **Failure:** the password field is still there with error text, or error text such as "incorrect", "invalid" or "wrong password" shows.
  - **Unclear:** anything else counts as a failure, with reason "could not confirm the sign-in".

**A failure ends; it never loops**

- After one failed attempt on a site, a second `sign_in` for that site in the same task is refused with the first reason. The limit is a named constant, 1.
- The failure is a Q8 hint (gate `sign-in-failed`) whose unlock text says the person checks the vault entry (`scout vault add <site> --replace`) or signs in by hand-off.

**The secret never leaves the vault and the page**

- The typed values never enter:
  - the record (`task.json`, messages, steps, state);
  - `events.jsonl`;
  - the evidence files;
  - a page snapshot;
  - a screenshot;
  - a hand-off text;
  - an exception message.
- **Screenshots:** every screenshot taken while a password or one-time-code field is on the page masks it (Playwright `mask=`). That covers the browser screenshot tool and the vision screen.
- Make the masking a property of the screenshot functions, not of `sign_in`, so a later screenshot of the same page is masked too.
- The record keeps only the site name, the outcome and the reason.
- `browser_type`, `vision_type` and the playbook type step still refuse password fields, with a pointer to `sign_in`.

**Prompts**

- The system prompt and the `hand_to_human` description say: for a site in the vault use `sign_in`; otherwise hand the sign-in to a person.
- Keep the prompt change short.

**Tests on a local sign-in site**

- Serve the site from `127.0.0.1` in the tests: a one-step form, a two-step form, a form with a one-time-code step, a page with a CAPTCHA, and a wrong-password answer.
- Map made-up domains to it with Chromium's `--host-resolver-rules` or an equivalent, so the domain check runs on real names such as `example.test` and a look-alike `examp1e.test`.
- The S3 acceptance:
  - Success: the session cookie is set, and a later task under the same site profile is signed in.
  - The look-alike domain is refused before anything is typed.
  - The record, `events.jsonl`, the evidence and the screenshots hold no secret. Scan the files for a distinctive made-up password and code. For screenshots, assert the mask was applied to the password field.
  - A wrong password ends with a reason, and a second attempt is refused without typing.
  - A CAPTCHA ends in a hand-off.
  - A one-time code from the seed is accepted.

**Built to be extended.** Keep these in one named table each, with one small function reading each:

- the field-finding rules;
- the success and failure rules;
- the attempt limit;
- the step limit.

Add a row to AGENTS.md §5 for each: "Recognise another sign-in form" and "Recognise another sign-in outcome".

**Docs**

- AGENTS.md: rule 5 as S3 changes it, the map entry, §5.
- `docs/SETUP.md`: how signing in works, and what the person sees.
- `docs/V2.md`: set S3's State to **Built** with a short note. Edit no other part of it.

**Commit**: one commit, in the style of the existing history. Run the full suite first.

**Report back:**

- your branch name and worktree path;
- your commits;
- what you built and where;
- the final pytest line;
- every decision beyond the ones above;
- deviations and why;
- anything unfinished;
- bugs you noticed outside your scope.

Say plainly what you verified by running it and what you did not.
