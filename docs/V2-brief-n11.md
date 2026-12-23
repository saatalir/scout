# Version 2, Stage 5 — builder brief for N11 (API recipes)

The orchestrator sends this brief to a builder (Claude Opus, in its own git worktree). [V2-progress.md](V2-progress.md) says where the build stands.

---

You are the builder for package N11 of Version 2 in Online Scout, a local-first web agent in Python. An orchestrator checks your diff and merges it (a second model's review comes later, so make your tests show every claim). Do the work yourself; start no subagents.

## Why

Many pages Scout reads (library catalogues, dataset portals, publisher and journal search pages, pages that build themselves in the browser) load their data from a JSON API behind the page. Scout scrapes the rendered page and clicks through pagination and sort controls instead, which costs steps: on 2026-12-23 the model `nemochonk` ran over its 12-step limit on r04 (the most-cited paper: sorting) and r05 (a policy page). Reading the API behind the page takes one or two steps, and the data comes structured.

The idea comes from [reverse-api-engineer](https://github.com/kalil0321/reverse-api-engineer) (MIT, at the version current on 2026-12-23): record a page's network traffic, then have a model write a client for its API. Port the idea, never its code or its dependencies, and make it safer: **Scout learns a declarative recipe, never code**, checks it in code, verifies it against what the page showed, and replays it on the task's routes. Read its README for the idea; never install or run it. Credit it in the module docstring.

## Read first

`AGENTS.md` (§3 rules 4, 5, 9, 10, 11, 12, 14, 15; §5); `scout/browser/agent_tools.py` and `scout/browser/session.py` (the browser tools, CDP, Scout's own pages: `BrowserRunner._is_own`, the request guard's CDP Fetch interception), `scout/browser/page.py`, `scout/signin.py` (`RequestGuard`: secrets never leave to another site), `scout/redact.py` (the scrubber), `scout/net.py` and `scout/routes.py` (N1: the task's routes, `http_client`), `scout/route_notes.py` (N3: notes across tasks, decaying confidence), `scout/playbooks.py` and `scout/promote.py` (a flow that succeeded twice is proposed), `scout/tools/web.py`, `scout/leads.py` (N4), `scout/agent.py` (the tools), `scout/approvals.py` (S4: a GET that changes nothing).

## Hard rules

Work only in your own checkout; no push, no PR; no new dependency (no HAR library, no Node, no MCP); tests offline (a fake site on 127.0.0.1 whose page loads its data from a JSON API, port 0); do not edit `.env`; no machine data in files; nothing site-specific ships (no recipe for a named site in the repository: recipes are learnt and kept in `$SCOUT_HOME`); do not change existing tasks in `evals/tasks/tasks.yaml` (adding a new one is fine). Every gate stays. Commit early: a WIP commit after each part, at least every 30 minutes.

## What to build

- **Capture** (`scout/api_recipes.py` with a small browser part): while Scout's browser shows a page, the requests of Scout's own pages that return JSON (by Content-Type and a successful parse) are kept for that page in memory: method, URL, the request's query and body fields, the response's status and a bounded sample of its JSON (named limits on count and size). Never the user's tabs. At capture, every header is dropped but `Accept` and `Content-Type`; cookies, `Authorization`, tokens in the URL or body that look like credentials (a table of names, as S3's), and anything the task's scrubber knows are removed or the request is not kept. Nothing captured is written anywhere until it is a verified recipe, and then only its template.
- **A recipe is data, never code**: endpoint (scheme, host, path template), method (GET only by default; a POST only when its body is plain search fields and S4's no-change rules would pass a form like it), parameters (each named, typed, with what it means: query, page, page size, sort, filter, and the value seen), and where the results are in the JSON (a path such as `results[*]`, the fields that map to title, URL, date, identifiers, count, next page). One table of the parameter kinds and one of result-field kinds. The model proposes a recipe from the captured requests and the task's goal (a typed question to the extractor role, as C7's: JSON, validated; a malformed answer means no recipe); code checks every field against the capture (the host and path were seen, the parameters exist, the result path resolves in the sample).
- **Verify before trusting**: a recipe is used only when replaying it with the values seen returns what the page itself showed (the same items, by title or identifier, on the visible page: `page.py`'s view), and one change of a parameter (the next page, another sort) returns a well-formed different answer. A recipe that fails is dropped with its reason.
- **Replay**: a tool `api_query(recipe or site, parameters)` gives the model the structured results. Calls go through `scout.net.http_client` on the task's routes (rule 10), only for endpoints that answered without credentials. A page whose API needs the session (it failed without the captured cookies) is called from inside Scout's own page with the page's own `fetch` (the request leaves from the browser, on its route; no cookie or token ever leaves the browser or reaches a record), and only on the same origin as the page. A bot check, a CAPTCHA, a 401/403 or a rate limit means the recipe is not used for that host for the task (F2's refusal rules, N3's notes), never worked around (rule 4). Spacing between calls follows N3's notes and `Retry-After`.
- **Remember**: verified recipes are kept per site in `$SCOUT_HOME/api-recipes.json` (locked, atomic, 0600), with the date verified, the successes and a confidence that decays (N3's way); a recipe that succeeded in two tasks is offered to the planner when the site comes up (flattened, inside the untrusted-text block); one that fails is verified again or dropped and learnt anew. `python -m scout recipes list / show <site> / forget <site>`.
- **Downloads and the library**: a result's file goes through the usual download and verification path (F1–F4); a recipe never files anything itself. A recipe's results that the report uses count as evidence (RG1) with their URL.

## Tests

A fake site whose listing page fills itself from `/api/search?q=&page=&sort=` (and one that needs a same-origin session, and one that answers 403 to Scout's client): the capture keeps the JSON calls and drops cookies, `Authorization` and token-looking fields; a recipe is proposed, checked and verified against the visible page; a malformed or invented recipe (a host or parameter never seen) is refused; replay through `http_client` on the task's routes (Tor alone never direct); the session case goes through the page's own `fetch`, same origin only, and nothing secret appears in the record, the events or the messages (S3's test style); a 403, a CAPTCHA page or a 429 stops the recipe for that host; recipes kept across tasks, offered after two successes, decayed, forgotten; a new eval task (a new id, its own phase tag) that needs the sorted or paginated data of a page and must finish in few steps.

## Built to be extended

Tables for the parameter kinds, the result-field kinds, the credential names dropped at capture, and the reasons a recipe is not used. AGENTS.md §5 rows: "Recognise another API parameter or result field", "Drop another kind of credential at capture".

## Docs

AGENTS.md (map, §4 for `scout recipes`, §5, §7 if a setting is added), `docs/SETUP.md`, `docs/V2.md`: N11 to **Built** with a short note.

## Report back

Branch, worktree path, commits, pytest line; what you built and where; what came from reverse-api-engineer's design; decisions beyond this brief; deviations; anything unfinished; what you verified by running it; the steps for the orchestrator's live check on two or three real sites.
