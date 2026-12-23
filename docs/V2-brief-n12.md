# Version 2, Stage 5 — builder brief for N12 (the no-progress guard)

The orchestrator sends this brief to a builder (Claude Opus, in its own git worktree). [V2-progress.md](V2-progress.md) says where the build stands.

---

You are the builder for package N12 of Version 2 in Online Scout, a local-first web agent in Python. An orchestrator checks your diff and merges it (a second model's review comes later, so make your tests show every claim). Do the work yourself; start no subagents.

## Why (the records of 2026-12-23)

On the model `nemochonk`, G1–G3 passed at 92 %, but two lookup tasks ran far over their 12-step limit, and the records show the same cause, not a long context (both stayed under 80,000 characters):

- **r04** (the 3 most-cited RAG works since 2020 in OpenAlex), 23 steps: `search_papers` sorted by citations answered in steps 1–2; the model "remembered" that one paper must be first, and spent steps 3–16 looking for it (by title, author and arXiv id) and building OpenAlex URLs by hand, opened six times in the browser, before saving and finishing.
- **r05** (the EU hydrogen strategy page), 39 steps: the right page was read in steps 2 and 5; the model "remembered" electrolyser targets the page does not state, and spent steps 6–36 on 25 web searches with ever narrower phrases (many with no results), six guessed URLs (404) and finally a 429, then saved the pages from step 5 and finished "partial".

The model trusts its memory over its sources and keeps searching for a remembered answer. R4 (a third identical call is refused) does not catch it: no two calls were identical. N12 catches it in code, whatever the model.

## Read first

`AGENTS.md` (§3 rules 12, 14, 15; §5); `scout/agent.py` (the run loop, `_handle_calls`, R4's `_signature` and `st["calls"]`, `_nudge`, the step cap and `finish`), `scout/sufficiency.py` (RG3/RG4: the search log, saturation at `thorough`), `scout/evidence.py`, `scout/route_notes.py` (N3: dead paths), `scout/tools/locations.py` (F2's `Refusals`), `scout/leads.py` (N4), `scout/budgets.py`, and the two records named above if the orchestrator gives you their path (otherwise build the fakes from the description).

## Hard rules

Work only in your own checkout; no push, no PR; no new dependency; tests offline (`FakeLLM`, `mock_client`, local servers); do not edit `.env`; no machine data in files; do not change existing tasks in `evals/tasks/tasks.yaml` (adding one is fine); every gate stays; old task records must load. Another builder (N11, API recipes) works on `scout/agent.py` at the same time: keep your changes there small and in their own functions. Commit early: a WIP commit after each part, at least every 30 minutes.

## What to build

- **What a step added** (`scout/progress.py`): after each tool call, code records what was new in this task: pages read (by final URL, normalised), search results (by URL), papers (by DOI, arXiv id, else normalised title), library items, files, evidence, leads closed, and, on the desktop, a changed screen. One table `NOVELTY` of what counts per tool (a read of a page already read, a search whose results were all seen before, a search with no results, a 404, a refused call and an identical result add nothing). A step that adds nothing is a stale step.
- **The guard** (one table `GUARD_RULES`, first match decides, each with its threshold as a named constant and its message):
  - after a few stale steps in a row (say 4): a nudge to the model, said once: what it has already found, that the last steps found nothing new, and to report what the sources say (naming where it differs from what it expected) or to try a clearly different source;
  - after more stale steps (say 8 in a row, or a share of the task's steps): the model is told to finish now with what it has; the next turn offers only `finish` (and `hand_to_human`), and the task ends with what was found, marked partial where it is short, its open targets as leads (N4);
  - guessed URLs: after 2 URLs on one host that the task never saw as a link, a search result or a redirect (by any tool) answered 404 or 410, further unseen URLs on that host are refused for the task with "use the site's links or its search", and N3 records the dead paths; a 429 stops calls to that host for its `Retry-After` (N3's spacing), never by sleeping in the tool;
  - near-duplicate searches: a search whose words (lower case, stop words and `site:`/quotes removed) are a subset or near copy of one already made in the task, and whose earlier results were all seen, counts as stale even before it runs, and its answer says so.
- **Where it does not apply**: a step that waits for a person, a download that resumes (F1's partial counts as progress), a sub-agent's own steps count in the sub-agent, a campaign session starts its counts afresh but keeps the seen sets, `thorough` rigor keeps RG3/RG4's own rules first (the guard's finish never cuts a thoroughness rule short: it says what is missing instead).
- **The prompt**: one sentence in `SYSTEM`: when a source disagrees with what you expected or remember, report what the source says and name the difference; do not search for your own answer. (It changes the prompt the gates were measured with: G5 measures it.)
- **The record**: each stale step and each guard action is in the step log and the trace (`trace.event`), and `scout show` counts them; nothing else changes in the record's shape.

## Tests

Replays shaped like r04 and r05 with `FakeLLM` (searches that return what was seen, a page read again, guessed URLs that 404, a 429): the nudge comes at the threshold, once; the finish comes after; the task ends with what it found, partial, its open targets as leads; guessed URLs refused after two 404s on a host, a linked URL on the same host still allowed; a 429 stops that host for its time; a resuming download, a hand-off and a thorough task's rules are not cut short; a normal task with progress every few steps (G1–G3's shapes) is never nudged; the prompt sentence is present.

## Built to be extended

`NOVELTY` and `GUARD_RULES` as tables. AGENTS.md §5 rows: "Count another kind of progress", "Add a no-progress rule".

## Docs

AGENTS.md (map, §5), `docs/SETUP.md` (what the guard does and its thresholds), `docs/V2.md`: N12 to **Built** with a short note.

## Report back

Branch, worktree path, commits, pytest line; what you built and where; decisions beyond this brief; deviations; anything unfinished; what you verified by running it.
