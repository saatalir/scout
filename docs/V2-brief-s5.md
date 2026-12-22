# Version 2, Stage 2, group D — builder brief for S5

This is the brief the orchestrator sends to the builder (Claude Opus, in its own git worktree) for package S5 (sign-up). It is kept here in case the build is paused; [V2-progress.md](V2-progress.md) records where the build stands. The message that sends it names three things: the main checkout's path, the `v2` commit to start from (after S3 is merged), and the number of tests passing there. Paths stay out of the repository (AGENTS.md rule 7).

The points the package row leaves open are decided here, conservatively. The builder records each one it relies on in its commit messages. The reviewer (Gemini Neon) gets the commit range, the S5 row of [V2.md](V2.md), AGENTS.md §3 and these decisions. It does not get the builder's conclusions.

---

You are the builder for one work package of Version 2, Stage 2, in Online Scout, a local-first web agent written in Python. The package is S5 (sign-up). Another model will review your diff afterwards, and an orchestrator will merge it. Leave the work committed on your branch and report back precisely. Do the work yourself; start no subagents.

**Start here**

1. Check that your working directory is a git worktree of the repository, started from the `v2` branch at the commit named in the message that sent you this brief:
   - `git log --oneline -1` shows that commit.
   - `docs/V2.md` shows S1–S4 and S6 as Merged.

   If either check fails, stop and report it; do not try to fix the checkout yourself.
2. Read `AGENTS.md` fully, then `docs/V2.md` §2, §3 (the rules that do not change: no account churning) and the Stage 2 table in §4. The S5 row is your specification, and its Acceptance column is what your tests must show.
3. Read the code you build on before changing it:
   - `scout/vault.py` (S2);
   - the site profiles (S1);
   - the `sign_in` tool (S3, `scout/signin.py` and `Scout._sign_in` / `_sign_in_profile` / `_signed` / `_hand_over` in `scout/agent.py`): its domain check (`url_problem`, at every step: page, frames, form target), field finding (`FIELD_RULES`, `SUBMIT_RULES`), outcome rules (`OUTCOME_RULES`), masking (`data-scout-secret`, `secret_masks` / `masked_screenshot` in `scout/browser/agent_tools.py`) and attempt limit; reuse these, do not copy them;
   - `scout/approvals.py` (S4);
   - the hand-off contract (S6);
   - `scout/hints.py`;
   - `scout/net.py`, including `http_client(tor)` (rule 10);
   - `scout/agent.py`;
   - their tests.

**Hard rules**

- Work only inside your own checkout. Never edit, stash, reset or commit in the main checkout. You may use its virtualenv, read-only, to run tests.
- Do not push, do not open a pull request, do not change remotes.
- No new dependencies.
- **Tests** must not need the network, the model server or the browser VM, and must never touch the user's real keyring, vault or home folder.
- **The mailbox provider:** do not call its real API at any time, in tests or by hand. Implement it from its public documentation (mail.tm: `https://docs.mail.tm`). You may read that page; do not create accounts. The live check is a script the user runs later.
- Do not change the checks of existing eval tasks (invariant 13).
- **Old records** must keep loading: every new field needs a default.
- **Invariants:** every invariant in AGENTS.md §3 applies. In particular:
  - CAPTCHAs are never solved: a CAPTCHA on a sign-up page ends in a hand-off.
  - All HTTP goes through `scout.net.http_client(tor)`, the mailbox API included. With Tor on it leaves through Tor or not at all.
  - No account churning: one account per site, never a second account to get around a limit or a ban.
  - Nothing site-specific ships: no site names, rules or domains in code, tests or docs. Tests use made-up names under `.localhost` (always loopback, RFC 6761; mapped with `--host-resolver-rules` as S3's tests do), so the plain-http-only-on-loopback rule holds.
- **Personal data:** do not put machine names, addresses, users, keys or real credentials into any file (rule 7), and do not read or edit `.env`.
- **Scope:** S5 only. Note bugs outside your scope in your report and leave them.

**Running the tests**, from your checkout root:

    <main checkout>/.venv/bin/python -c "import scout; print(scout.__file__)"
    <main checkout>/.venv/bin/python -m pytest -q

The first command must print a path inside your checkout. All existing tests must still pass, plus yours.

**What to build**: follow the S5 row. The points it leaves open are decided below. Record each decision you rely on in your commit message.

- **The tool.** `sign_up(site)` is a browser tool. `site` is a domain.
  - **Where it may sign up.** Only when the page's URL matches a domain in `SCOUT_SIGNUP_DOMAINS` (`sitematch.url_matches`: the domain or its subdomains), which is empty by default, so nothing is allowed until the user lists sites. Use the same domain check as `sign_in`: the page, the form's action and the frame.
  - **Refusals.** A domain off the list is refused before anything is typed. Every refusal is a Q8 gate with its unlock text, for example "the user adds the site to `SCOUT_SIGNUP_DOMAINS`".
  - **What the model gets back.** Only `{signed_up: true}` or `{signed_up: false, reason, next}`. It never gets the address, the password, the mailbox's token or the link.
- **One account per site.** This is in code and persistent, in a small register in `$SCOUT_HOME` beside the vault, one entry per site domain (as `sitematch.normalize_domain` writes it; a page matches an entry by `sitematch`'s rule) with its outcome and date. Each of these is refused, with the reason:
  - a site that already has a vault entry ("use `sign_in`");
  - a site with an earlier sign-up of any outcome other than a clean failure before submitting;
  - a site that rejected the address, limited or banned the account.

  The register is never cleared by Scout. The user removes an entry by command, `scout signups list/remove <site>`.
- **The mailbox, behind one interface.**
  - Providers live in a table, one entry each, with the same small set of operations: create an address, wait for a message, read a message.
  - **First provider, `mailtm`:** the mail.tm HTTP API (list domains, create an account, get a token, list and read messages) through `http_client(tor)`.
  - **Second provider, `own`:** the user's own mailbox when the vault names one (a vault entry the user marks as the mailbox).
    - Through IMAP over TLS with the standard library.
    - Only when the task's Tor choice is off. IMAP cannot go through `http_client`, so with Tor on `own` is refused with the reason, never used directly.
  - **Choosing:** `SCOUT_SIGNUP_MAILBOX` picks `mailtm` (default) or `own`.
  - **Waiting for mail:** waiting for the confirmation message is polling with a deadline, a named constant of 5 minutes, at a fixed interval. It is not a retry of a failed call, so rule 15 does not apply. HTTP errors are retried by the transport as usual.
- **The credentials.**
  - The password is generated in code (`secrets`, long, mixed).
  - Before the form is submitted, the new account's credentials (address, password, mailbox credentials) go into the vault as an entry for the site, marked `pending`. A crash after submitting then cannot lose them.
  - After confirmation the mark is cleared. After a refusal by the site the entry stays, marked `failed`, so the register and the vault agree and nothing registers again.
  - Typed values follow S3's rules: filled by code, never in any record, log, evidence, snapshot or screenshot (masked).
- **The form.** Fill it in code using S3's field rules, plus a table for sign-up fields: email, user name, password, password confirmation.
  - **Required fields Scout cannot fill truthfully** (name, birth date, phone, address, anything else) end in a structured S6 hand-off before anything is submitted. Scout never invents personal data.
  - **Sites that ask for payment details or an identity document** stay with the user: the S4 classes `payment` and `identity` already make them ask. Here they end in a hand-off before submitting.
  - **A terms checkbox** is ticked only if the user allowed it with `SCOUT_SIGNUP_ACCEPT_TERMS=yes`. Otherwise it is a hand-off.
  - **Approval:** the submit is an S4 action class `sign-up`, added to the table. It behaves like `irreversible`: `auto` approves it within the domain limit, `ask` asks, `deny` denies.
- **The confirmation link.**
  - It is read from the mailbox. Only an http(s) link that matches one of the site's domains (`sitematch.url_matches`) is opened, in the browser, under the site's profile (create one as S3 does).
  - Other links are ignored, and none is followed outside the site.
  - No message before the deadline: the outcome is `unconfirmed`, recorded in the register, with a hand-off naming the mailbox.
- **Outcomes, each recorded in the register and the record:**
  - `confirmed` (then a `sign_in` follows if the site needs one);
  - `rejected-address`;
  - `captcha` (hand-off);
  - `needs-person` (hand-off, with the fields asked);
  - `unconfirmed`;
  - `failed` (with the reason).
- **Live check.** Add `scripts/mailbox_check.py`, run by the user, never by tests. It creates one throwaway mail.tm address, reads its inbox, deletes it, and prints one OK/FAIL line per layer. Do not run it.
- **Tests:**
  - A local sign-up site on made-up domains, as in S3, and a fake mailbox provider registered in the table. The fake serves the mail.tm API shape from `127.0.0.1`, so the real provider class is tested against it.
  - A full sign-up: the entry is in the vault, the link is followed, the account works with `sign_in`.
  - A domain off the list is refused.
  - A second sign-up on the same site is refused.
  - A rejected address ends in a hand-off and is recorded.
  - A CAPTCHA ends in a hand-off.
  - A required birth-date field ends in a hand-off before submitting.
  - A link to another domain in the mail is not opened.
  - `own` is refused with Tor on.
  - No secret appears in the record, events, evidence or screenshots.

**Varied setups (the user, 2026-12-22: Scout is agentic first).** Scout runs on many machines: a mailbox provider that is down, renamed, rate-limited or answers in another shape; a site whose sign-up form moved; a vault entry or register written by an older Scout. Each such case ends with the cause and the exact fix in the result and the record (never a silent failure, never a retry loop), and old register and vault files keep loading. Never weaken a safety rule to get past one.

**Built to be extended.** Keep each of these in one named table, with one small function reading it:
- the mailbox providers (a new provider is one class and one entry);
- the sign-up field rules;
- the outcomes.

Add AGENTS.md §5 rows: "Add a mailbox provider", "Recognise another sign-up field".

**Docs:**
- AGENTS.md: the map, §5, §7 for the new variables.
- `.env.example`.
- `docs/SETUP.md`: sign-up, the allowlist, the register, the live check.
- `docs/V2.md`: set S5's State to **Built** with a short note. Edit no other part.

**Commit:** one, in the style of the existing history. Run the full suite first.

**Report back:**
- your branch name and worktree path;
- your commits;
- what you built and where;
- the final pytest line;
- every decision beyond the ones above;
- deviations from the brief and why;
- anything unfinished;
- bugs noticed outside scope.

Say plainly what you verified by running it and what you did not.
