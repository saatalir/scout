# AGENTS.md — working in this repository

This file is for coding agents. It gives you the facts you need to change this repository safely. For setting up the machines, read [docs/SETUP.md](docs/SETUP.md). For the model server (Strata: launch, publishing on the tailnet, API key), read [docs/STRATA.md](docs/STRATA.md).

## 1. What this is

**Online Scout** is a local-first web agent.

| Component | What it is |
| --- | --- |
| Model | One self-hosted model, `qwen3.8-flash-next-unsloth-ud-q4_k_xl`, served by Strata (OpenAI-compatible `/v1`). It reasons before answering. |
| Browsers | Brave on a Linux VM, driven over CDP through an SSH tunnel. |
| Search | Through those browsers, with no API keys: DuckDuckGo → Brave Search → Google. |
| Tor | A user choice; by default Scout asks first (`SCOUT_TOR=ask`). |

**Phase status:**

- Phase 0 (model feasibility) is done.
- The browser layer is done and verified live. Phase 3 (vision, desktop, playbook promotion): **the gate passed** (97 % over 3 repeats, 2026-11-18); see [docs/PHASE3.md](docs/PHASE3.md). Phase 2 (browser tier): **the gate passed** (96 % over 3 repeats, 2026-11-18); see [docs/PHASE2.md](docs/PHASE2.md).
- Phase 1 (Research Scout): **the gate passed** (96 % over 3 repeats, 2026-11-18); the real library inbox (LIB) is deferred until the user wants it (set `SCOUT_LIBRARY_DIR`). Agent loop, task record, tier 1 APIs, fetch/download, library hand-off, CLI, the fixed task eval set, the resilience layer, parallel sub-agents and claim verification are built. The plan for everything left is [docs/ROADMAP.md](docs/ROADMAP.md); Phase 1 detail is in [docs/PHASE1.md](docs/PHASE1.md); the browser tier (Phase 2) in [docs/PHASE2.md](docs/PHASE2.md).
- Rigor for open-ended research (RG1–RG10: evidence, corroboration, thoroughness rules, campaigns, schedules): **gate G4 passed** (95 % over 3 repeats, 2026-11-25); `quick` stays the default level; see [docs/RIGOR.md](docs/RIGOR.md).
- **Version 2** (sign-in, computer use ported from Freefall, the sweep's fixes) is planned in [docs/V2.md](docs/V2.md) and built on the `v2` branch. Until a V2 package lands, the invariants below apply as written; V2.md §3 lists the ones that will change.
- **Core theme: resilience.** Scout must try hard to complete its mission, within safety. The principles R1–R8 are in ROADMAP §1.

## 2. Repository map

| Path | Responsibility | Key symbols |
| --- | --- | --- |
| `scout/config.py` | Settings from `.env` | `load_settings()`, `Settings`, `ROOT` |
| `scout/llm.py` | Role-based model client | `LLM.chat(role, messages, tools=…, max_tokens=…) -> ChatResult` (`.text`, `.tool_calls`, `.raw`) |
| `scout/browser/config.py` | Browser hosts, profiles, search settings (incl. `where`: vm or local profile pair); `${VAR:-default}` expansion | `load_browser_config()`, `parse_browser_config()`, `expand_env()`, `Host`, `Profile`, `SearchConfig`, `ConfigError` |
| `scout/browser/hosts.py` | Starting browsers: local, or over SSH via the VM helper plus a tunnel | `start_profile()`, `run_helper()`, `helper_start_args()`, `Endpoint`, `BrowserHostError` |
| `scout/browser/session.py` | CDP attach; closes only Scout's own tabs on exit | `open_browser(profile, cfg)` (async context manager) → `BrowserSession` |
| `scout/tools/search.py` | Engines, fallback, Tor choice | `web_search()`, `search_with()`, `resolve_tor()`, `TorChoiceRequired`, `ENGINES`, `SearchOutcome` |
| `scout/tools/scrub.py` | Removes location and session data from captured HTML | `scrub_html()` |
| `scout/agent.py` | Orchestrator: planner loop over the tools; approval gate; hand-off to a human | `Scout(record, llm=, ask_approval=).run()`, `TOOLS`, `SYSTEM`, `run_task()` |
| `scout/handoffs.py` | S6: the hand-off contract. `hand_to_human`'s structured fields (`FIELDS`: url, steps, price, expected_file) and the ways a hand-off closes (`CLOSINGS`: file, resume) are tables; each hand-off (`<task id>-h<n>`) kept in `TaskRecord.handoffs`; a hand-off that expects a file gets `<library inbox>/human-drop/<id>/`; `check()` verifies a dropped file like a download (`web.verify_bytes`, the Q6 edition check), files it through `library.save_item` and closes the hand-off, or moves it to `refused/` with its reason; run by `scout handoffs` and `resume`, never for a live task, never in the background; `check_task()` holds the task's lock (`task.task_lock`) for the whole check, asks liveness again and reads the record again inside it, and saves only what changed; a hand-off's URL that is already another library item's `source_url` goes into `handoff_url` instead | `make()`, `check()`, `check_task()`, `close()`, `FIELDS`, `CLOSINGS`, `describe()` |
| `scout/steplog.py` | Q4: `--log FILE` on `run`/`resume`: one line per step, flushed (and fsynced) as the step is recorded, through `TaskRecord.on_step` (not saved) | `StepLog` |
| `scout/hints.py` | Q8: denial hints: every refusal by a safety gate in code becomes one hint in `TaskRecord.denial_hints` (when, step, tool, gate, what was refused, site, why, what would unlock it; identical hints once). `GATES` is the table of gates and their unlock texts (only what the person can do or set). A resumed run is told them once before its first turn; a campaign's compacted transcript carries them; `carry()` and `render()` are what `scout complete` (N5) will call; `scout show` prints them | `record()`, `GATES`, `render()`, `carry()`, `merge()`, `for_show()` |
| `scout/subtasks.py` | Q7: `research_subtasks` payloads normalised before fan-out (repairs in order, refusals with a reason, limits as constants); a part's controls (stop flag, progress, lock). The agent runs the parts in daemon threads, `SUB_PARALLEL` at a time, and gives up a part with no progress for `sub_stall_seconds` (default `SUB_STALL_SECONDS`, 600): its record is frozen, then written `failed`/`partial` by the parent, its run.json removed, its items kept | `normalise()`, `PAYLOAD_REPAIRS`, `ITEM_REPAIRS`, `TEXT_FIELDS`, `Part`, `PartStopped` |
| `scout/task.py` | Task record, saved atomically after every step (one writer at a time per record object; `freeze()` stops a given-up part's record from writing); pause/resume; `scratch/` is the task's folder for temporary files (Q4: temporary browser profiles, browser downloads in transit); `pause_reason` says why a task stopped short (Q2: model-timeout, handoff, step-cap, wall, approval, session-end); `approvals` stores the approval mode; `denial_hints` the gate refusals (Q8); `handoffs` the hand-offs to a person (S6); each save writes a temporary file of its own (pid, thread, counter) and replaces `task.json`; `task_lock()` is the per-task advisory lock (`<task dir>/.task.lock`, flock) for checks made from outside a run | `TaskRecord.create/load/log/save`, `.scratch`, `tasks_dir()`, `task_lock()`, `PAUSE_REASONS` |
| `scout/library.py` | Knowledge-library output contract and deduplication | `save_item(Item, task_id=, body=, file=)`, `find_existing()`, `read_front_matter()` |
| `scout/net.py` | HTTP client for tools; Tor on = SOCKS over an SSH tunnel to the VM's tor | `http_client(tor)`, `TorUnavailable` |
| `scout/tools/academic.py` | Tier 1: arXiv, OpenAlex, Crossref → one `Paper` shape | `search_papers(client, query, source, …)` |
| `scout/tools/web.py` | Tier 2: page → Markdown; downloads verified by type, size and PDF title; Q5: a body must be what the expected kind, the Content-Type and the names claim, a PDF must end with `%%EOF`, the bytes must equal `Content-Length`, a `206` is refused for a whole-file request; `fetch_range` checks one ranged answer exactly (F1 builds on it); an expected kind that is a container sub-type (epub, docx, odt…) is checked as its signature's kind (`signature_kind`), and `safe_name` keeps a name's own ending of that signature and its extension when it shortens a name | `fetch_page()`, `download_file()`, `verify_bytes()`, `fetch_range()`, `SIGNATURES`, `CLAIM_SOURCES`, `signature_kind()`, `safe_name()`, `pdf_text()` |
| `scout/approvals.py` | S4: approval policy. An `Action` (summary, URL, every name of the element, the form's facts, a class the caller declares) is classified by `ACTION_CLASSES`, one ordered table (payment, identity, sign-in, no-change, irreversible; the first match decides), and its class's rule for the task's mode (auto / ask / deny) decides: no approval, the person, Scout within `SCOUT_AUTO_APPROVE_DOMAINS` (the page and, when known, where the form submits), or denied. Every text is normalised first (`normalise`: camelCase split, `_ - / .` as spaces, accents folded); the words are tables per language (`PAYMENT_WORDS`, `IDENTITY_WORDS`, `CHANGE_WORDS`). `needs_person()` (payment or identity) is asked of every click by the browser and vision tools, submit-like or not. `no-change` needs every fact positively: the element is the form's submitter, an explicit GET method attribute, no script, known input types without password/file/textarea, the same host | `Action`, `FormFacts`, `ACTION_CLASSES`, `classify()`, `needs_person()`, `normalise()`, `ApprovalPolicy.from_env()`, `.decide()`, `setting()` |
| `scout/browser/page.py` | Page model: visible interactive elements with stable ids, labels, forms, banners; password values never read | `snapshot(page)`, `PageView.for_model()`, `locator_for()` |
| `scout/browser/consent.py` | B6: declines cookie/consent banners (13 platforms + label search, 10 languages); never accepts, never consent-or-pay; run by the page reader | `reject_consent()`, `is_reject_label()`, `banner_present()` |
| `scout/browser/agent_tools.py` | Browser tools for the agent (open, read, click, type, select, scroll, back, screenshot, download, click_submit) on one session per task; gates in code; `click_submit` reads the element's names and its form's facts from the live page (`FORM_FACTS_JS` over `FORM_JS`: attributes through `getAttribute` and the prototypes, so controls named `method` or `action` cannot stand in for them; never a value) for the approval gate (S4); `browser_click` sends a click whose texts speak of paying or of an identity document through the gate too (a field such as a checkbox is judged by its own names, not its form's; `is_field()`); follows new tabs and popups; declines confirm dialogs except in an approved click_submit; downloads are caught from the browser, never fetched by Playwright's request API (it would bypass the VM and Tor); a remote browser saves them on the VM (set over CDP) and Scout copies them back over SSH | `BROWSER_TOOLS`, `BrowserRunner` |
| `scout/playbooks.py`, `playbooks/*.yaml` | B5: known site flows as YAML steps (open, type, select, check, click, submit, expect, wait, fuzzy); elements found by label; run through the same browser tools and gates; a failed or fuzzy step hands the page back to the model; traces of successful runs (`trace.yaml` in the task folder) | `run_playbook()`, `matching()`, `find_element()`, `trace_from_actions()` |
| `scout/vision.py` | D2: vision loop on the current screen (browser page or desktop): look, click/type by description, keys, scroll; screenshot check after each action; submit approval, password, CAPTCHA and cookie-accept gates in code; positions asked in the `SCOUT_VISION_COORDS` convention and converted to pixels; a label that disagrees with every name of the element at the point is a miss, checked after the password and CAPTCHA refusals and before the cookie and approval gates, which read every name of the element (V2 Q9); the approval gate is also told the enclosing form's names and fields (`AT_POINT_JS`), and any click, Enter or Space whose texts speak of paying or of an identity document goes through it (S4) | `VisionTools`, `VISION_TOOLS`, `Screen`, `look()`, `locate()`, `coords_for()`, `labels_agree()`, `OPPOSITE_GROUPS` |
| `scout/vision_coords.py` | V2 Q9: the position conventions of the vision role (`grid` 0–1000, `pixels`), one entry each: the prompt sentence, the range check, the conversion to pixels and back (pure functions of a point and an image size, for C8's crops) | `CONVENTIONS`, `Convention`, `convention()`, `to_pixels()`, `from_pixels()` |
| `scout/desktop.py`, `deploy/desktop/` | D1: disposable desktop on the VM (rootless podman, image `scout-desktop`), driven via `scout-browser desktop-*` over SSH; no Tor route (refused when Tor is on); downloads copied out and verified on close | `Desktop`, `DesktopScreen`, `DESKTOP_TOOLS` |
| `scout/promote.py` | D4: traces of a flow that succeeded ≥ 2 times → proposed playbook in `playbooks/proposed/` (inactive, git-ignored) for review; typed values always become params | `promote()`, `propose()`, `flow_key()` |
| `scout/resilience.py` | R1/R3 primitives: transient vs permanent errors, `RetryPolicy`, `Retry-After`, per-host `CircuitBreaker`, `RetryTransport` (under all tool HTTP), `Deadline`, `run_with_time_limit`, `SCOUT_CHAOS_DOWN` fault injection | `is_transient()`, `RetryPolicy.call()`, `RetryTransport` |
| `scout/verify.py` | Claims in the report checked against saved sources (extractor role); at rigor standard/thorough, every supporting source per claim, independence and confidence computed in code (RG2, RG5) | `verify_report()`, `corroborate_report()`, `confidence()`, `findings_table()` |
| `scout/filecheck.py` | Q6: what the report says was saved, downloaded or filed: the extractor role only lists the claims; code checks each against the inventory (the record's items, their files on disk and hashes, the library index) and an edition against the file's own text, never against notes or the report; at every rigor level, after `_check_report`, within its time limit | `check_report_files()`, `inventory()`, `record_flags()`, `CLAIM_CHECKS`, `editions_in()`, `edition_number()` |
| `scout/evidence.py` | RG1: pages read kept as evidence in the task folder (`evidence/<n>.md`, indexed in the record) at rigor standard/thorough; rigor levels | `add()`, `text_of()`, `merge()`, `normalize_rigor()` |
| `scout/sufficiency.py` | RG3/RG4: thoroughness rules checked in code before a `thorough` task may finish (sites, counter-search, saturation, corroboration); search log | `log_search()`, `process_misses()`, `corroboration_misses()`, `summary()` |
| `scout/independence.py` | RG6: same site (registrable domain; the DOI or arXiv id behind a resolver link) or near-copy texts = one source; undercounting is safe | `registrable_domain()`, `source_key()`, `near_duplicate()`, `independent_groups()`, `count_independent()` |
| `scout/campaign.py` | RG8/RG9: campaigns: sessions with a time box, progress notes, end conditions (finish, two empty sessions, `until`, `max_sessions`), compaction into a fresh transcript, the per-task session lock, the unattended preflight | `start_session()`, `end_session()`, `ended_reason()`, `compacted()`, `preflight()` |
| `scout/schedule.py` | RG10: daily schedules for a campaign (per-user launchd agent on macOS, a crontab line on Linux); installed only by `scout schedule` | `Scheduler.install/remove/list`, `parse_time()` |
| `scout/trace.py` | X2: `events.jsonl` per task (model turns with time and tokens, tool calls, notes, run ends); `scout show` prints where the time went | `event()`, `read()`, `summary()` |
| `scout/strata_info.py`, `evals/strata_pin.json` | X4: Strata fingerprint (model, context, slots, sampling, chat template hash, optional `STRATA_VERSION`) recorded with eval results; a passed gate pins it; `check_connection.py` warns when the server no longer matches | `current()`, `fingerprint_id()`, `differences()`, `save_pin()` |
| `scripts/delegate.py` | Strata writes code from a spec in `docs/delegation/`; tests run sandboxed; Claude reviews and merges | `start/check/merge/drop <name>` |
| `scout/cli.py` | `python -m scout run/resume/show/list/promote/handoffs`; asks the Tor question and approvals on the terminal; `resume --tor/--no-tor/--approvals` must match the record (Q1) | `main()`, `startup_check()` |
| `scout/liveness.py` | Q3: `run.json` in the task folder while a run is alive (pid, process start time from `ps -p <pid> -o lstart=`, host, command); a reused pid (start time differs) is not live; another host is unknown; a sub-agent writes its own while its parent's process runs it; `scout status [<id>] [--live] [--fix]` | `running()`, `classify()`, `alive()`, `process_start()` |
| `scout/startup.py` | Q1: before the first step of `run`/`resume`, the model server answers and lists `STRATA_MODEL` (LiteLLM: the role `planner`); else the cause and the `.env` fix, with the configured keys removed from any server text. The CLI calls it through `cli.startup_check`, which tests replace (`tests/conftest.py`) | `model_server_problem()` |
| `evals/tasks/tasks.yaml`, `evals/phase_tasks.py` | The fixed task eval set (20 tasks for G1–G3, phase-tagged; r11–r13 test resilience; phase 4: o01–o06 open-ended at `thorough` and the campaign c01, gate G4) and its runner/checks | `python -m evals.phase_tasks`; G4: `--phase 4 --phase-only` |
| `deploy/browser-vm/scout-browser` | Helper on the VM (stdlib-only Python); one JSON object per call | `start`, `stop`, `status`, `desktop-start/shot/act/files/fetch/stop/list` |
| `deploy/browser-vm/setup.sh` | Idempotent VM setup (root) | — |
| `config/browsers.yaml` | Hosts, profiles (`research`, `research-tor`, `local-test`), search and Tor settings | — |
| `scripts/check_connection.py` | Workstation → Strata layered check | — |
| `scripts/browser_check.py` | Browser layered check; `--search`, `--capture`, `--tor`/`--no-tor` | — |
| `evals/` | Phase 0 eval gate: `run.py`, `core.py`, `suites/*.py`, `thresholds.yaml` | `python -m evals.run` |
| `tests/` | Offline tests; `fake_ssh.py` stands in for ssh; `mock_server.py` is a fake OpenAI server; `browser_fixtures.py` serves misbehaving pages to the local browser | `pytest` |

## 3. Invariants — do not break these

1. **Agents ask for roles, never model names.** Call `LLM.chat("planner" | "browser" | "vision" | "extractor", …)`. Model choice lives only in `.env` (`STRATA_MODEL`, pinned) or the LiteLLM template.
2. **Do not set `max_tokens` below 512** for calls that need an answer. The model reasons first and can return an empty answer with `finish_reason=length`. Treat an empty answer as an error.
3. **Tor is the user's choice.** When `SCOUT_TOR=ask`, ask the user once per task ("search through Tor: on or off?") and pass `tor=True/False` to every `web_search` call in that task. Never default it silently and never catch `TorChoiceRequired` just to continue without Tor.
4. **Never bypass bot checks.** A blocked engine is skipped. If every engine is blocked, return `needs_human` with the live-view URL. Do not add CAPTCHA solving, stealth plugins or fingerprint spoofing to get past blocks.
5. **Irreversible actions go through the approval gate** (`click_submit`, the vision tools, `request_approval` → `scout/approvals.py`). Who approves is the task's own approval mode, fixed when it starts (`run --approvals`, else `SCOUT_APPROVALS`, default `auto`) and kept in its record from its first run to its last; the setting never changes a task already started. `auto`: Scout approves and records it, limited by `SCOUT_AUTO_APPROVE_DOMAINS`; `ask`: the person; `deny`: a dry run. What the action is decides before the mode (`ACTION_CLASSES`): **payments and identity documents always ask the person**, in every mode (denied in `deny` mode and with no terminal), whatever is clicked (a submit, a plain button, a vision click, Enter or Space) and in any language the word tables know; an action that changes nothing (the submit button of a form with an explicit `method="get"`, no script, no password, file or text area, submitting to the page's own host, whose names say nothing like send or delete: every fact known from the page, never a default) and a sign-in on a vaulted site need no approval in any mode. Every decision is recorded with its class. Never bypass the gate in code. **Passwords and CAPTCHAs are hard limits in every mode:** `browser_type` refuses password fields; sign-ins use persistent browser profiles or `hand_to_human`.
6. **DevTools, VNC, noVNC and Tor ports bind to `127.0.0.1` on the VM.** Reach them only through SSH tunnels or `tailscale serve`. Never bind them to `0.0.0.0`.
7. **No personal or machine data in the repository.** Hostnames, the tailnet, users, IP addresses, keys and locations belong in `.env` (git-ignored). `config/browsers.yaml` uses `${VAR:-default}` placeholders. Captured pages go through `scrub_html` (`browser_check.py --capture` does this), and `test_fixtures_are_scrubbed` enforces it.
8. **Scout's SSH key is used with `-i <key> -o IdentitiesOnly=yes -o BatchMode=yes`.** Never add password prompts or interactive SSH to Scout's code paths.
9. **`open_browser` must leave the user's tabs alone.** It closes only pages Scout opened. Remote browsers keep running (`stop_on_exit: false`) so sign-ins persist.
10. **All tool HTTP goes through `scout.net.http_client(tor)`.** Never create an `httpx.Client` in a tool: with Tor on, every request (APIs included) must leave through Tor, and `TorUnavailable` must stop the task, never fall back to direct.
11. **Nothing reaches the library unverified.** `save_to_library` refuses a download whose verification failed; saves are deduplicated by DOI, arXiv id, URL and file hash (`scout/library.py`). Keep the front-matter contract fields stable: the library's ingestion depends on them.
12. **The task record is the source of truth.** Every tool call is logged with `TaskRecord.log`; a task must be resumable from `task.json` alone.
13. **Do not change a task's checks in `evals/tasks/tasks.yaml`** once results exist for it; add a new task instead, so runs stay comparable.
14. **Resilience never overrides safety.** Retries and fallbacks must not bypass a CAPTCHA, skip an approval gate, enter credentials or downgrade Tor to direct. If a safety condition blocks the path, report it or hand off.
15. **External calls are retried centrally.** HTTP: automatically, by `RetryTransport` in `scout.net`. Model: `Scout._model_turn`. Do not add ad-hoc retry loops in tools; add fallbacks (other sources or locations) instead, and report what was tried.
16. **Vision and the desktop keep every gate.** Vision clicks that submit go through the approval gate; passwords are never typed and CAPTCHAs never solved on any screen; the desktop container keeps its isolation flags (no capabilities, read-only, no host loopback, view on 127.0.0.1) and is removed when the task ends.
17. **A coding agent works only in its own git worktree, and nothing merges unreviewed.** Changed on 2026-12-16 for the Version 2 build ([docs/V2.md](docs/V2.md) §1): a builder agent with tools works on its own branch in a separate worktree, never in the main checkout; a second model reviews the diff; the orchestrator runs `pytest` and merges. The older rule (no tools at all) came from an opencode `--auto` run that escaped its policy once (ROADMAP §2). `scripts/delegate.py` stays the way to delegate to Strata: the model returns files, tests run under `sandbox-exec`.
18. **Scout never schedules itself.** Schedules exist only through the user's own `python -m scout schedule` command. A scheduled session (`resume --unattended`) keeps every gate: the Tor choice from the record, the approval mode from the record (`ask`, and a payment or identity action in any mode, without a terminal denies), and a task waiting for a person is skipped, never resumed as if the hand-off were done (a hand-off whose expected file was dropped and passed verification is done: S6 closes it, and the task is no longer waiting).

## 4. Commands

```bash
source .venv/bin/activate
pytest -q                                              # offline; must pass before any commit
python scripts/check_connection.py                     # needs Strata
python scripts/browser_check.py research               # needs the browser VM
python scripts/browser_check.py --no-tor --search "q"  # live search, Tor off (--tor: on)
python scripts/browser_check.py research --capture     # refresh tests/fixtures/search/*_live.html (scrubbed)
python -m evals.run --repeats 3                        # the model gate, ~15 min
python -m scout status --live                          # exit 0 when a Scout run is live here (not pgrep)
python -m scout status <id> [--fix]                    # live / finished / died / unknown; --fix a stale record
python -m scout handoffs [<id>]                        # check the hand-offs' drop folders, list the open ones (S6)
```

**Which commands need the network:**

| Needs | Commands |
| --- | --- |
| Nothing (offline) | `pytest`. It uses a local headless Chromium (`playwright install chromium`), `tests/fake_ssh.py` and `tests/mock_server.py`. |
| Strata | `check_connection.py`, `evals.run` |
| The browser VM | `browser_check.py` |

## 5. Making common changes

| Change | Where | Then |
| --- | --- | --- |
| An engine returns 0 results without being blocked | Its `RESULTS` selector or `extract()` in `scout/tools/search.py` | Run `--capture`, then `pytest` (the `test_live_capture_*` tests use the new pages) |
| Add a search engine | A class with `name`, `url()`, `prepare()`, `blocked()`, `extract()`; register it in `ENGINES`; add its name to `ENGINES` in `scout/browser/config.py` | Add a synthetic `<engine>_results.html` and a live capture; extend the tests |
| Add a browser profile | `profiles:` in `config/browsers.yaml`, with a unique port per host | Run `browser_check.py <profile>` |
| Add a profile setting | `Profile` + `parse_browser_config()` in `scout/browser/config.py`; `helper_start_args()` in `hosts.py`; the argument in `deploy/browser-vm/scout-browser` | Rerun `setup.sh` on the VM (it reinstalls the helper); run `pytest` |
| Add a machine-specific value | `.env.example` (placeholder) + `.env` (real), referenced as `${VAR:-default}` | Never hard-code the value |
| Add an agent tool | Schema in `TOOLS` + a branch in `Scout.call()` in `scout/agent.py`; HTTP via the client passed in | Tests with `FakeLLM` and `mock_client` in `tests/test_phase1.py` |
| Fix another value per task (like the Tor choice or the approval mode) | A field with a default in `TaskRecord` (`scout/task.py`); the flag on both `run` and `resume` in `scout/cli.py`, its argparse dest named like the field; an entry in `FIXED_PER_TASK` there | `resume` then accepts the flag: equal is a note, different an error, missing taken when the run starts; extend `tests/test_v2_stage1.py` |
| Add a pause reason | `PAUSE_REASONS` in `scout/task.py` (with its comment); written where the task stops; `campaign.blocked_reason()` if an unattended run must skip it | `show` prints it; a test that the reason is written |
| Recognise another file type in downloads (Q5) | One `Signature` in `SIGNATURES` (`scout/tools/web.py`): its first bytes, its trailer if the format has one, the Content-Types and the name endings that claim it (the first ending names a saved file). Nothing else. Another place a claim comes from: one function in `CLAIM_SOURCES` | A test in `tests/test_v2_stage1b.py`: a wrong body under the new claim is refused |
| Check another kind of claim about saved items (Q6) | One function `(claim, holding) -> problem or None` in `scout/filecheck.py`, listed in `CLAIM_CHECKS`; a field it needs goes into `PROMPT`'s item shape. Another way an edition is written: `ORDINAL_WORDS`, `EDITION_WORD` or `EDITION_PATTERNS` there | A test with `test_verify.Fake` in `tests/test_v2_stage1b.py` |
| Accept another shape of sub-task payload (Q7) | A small repair function in `PAYLOAD_REPAIRS` (the whole payload) or `ITEM_REPAIRS` (one item) in `scout/subtasks.py`, in the right place of the order; another text field: `TEXT_FIELDS`; the limits are `MIN_WORDS`, `MAX_CHARS`, `MAX_PARTS`, `MIN_PARTS`, `SUB_STALL_SECONDS` | A parametrised case in `tests/test_v2_stage1b.py` |
| Add a safety gate, or record a refusal that is not recorded yet (Q8) | One `Gate` (why, what unlocks it: only what the person can do or set) in `GATES` in `scout/hints.py`, and one call where it refuses: `Scout._deny(gate, refused, url=)` in the agent, or the tool's `on_denial` hook (`BrowserRunner._denied`, `VisionTools._denied`). Never record a typed value | A test that the refusal appears in the record, in `tests/test_v2_stage1b.py` |
| Add an academic source | A `search_<source>()` returning `Paper` in `scout/tools/academic.py`; add it to `SOURCES` | A mock response in `tests/test_phase1.py` |
| Add an eval case | `evals/suites/<suite>.py` | Run `pytest` (smoke tests run every suite against the mock server), then `evals.run --suites <suite>` |
| Change a gate threshold | `evals/thresholds.yaml` | Record the reason in the commit message |
| Add a vision coordinate convention (e.g. 0–1 fractions) | One `Convention` entry in `CONVENTIONS` in `scout/vision_coords.py`; nothing else (the setting, the prompt, the password question and the eval read the table) | A conversion test in `tests/test_v2_q9.py`; then `evals.run --suites vision` with `SCOUT_VISION_COORDS=<name>` |
| The element check is too loose or too strict | `labels_agree()` in `scout/vision.py` (one function); opposite actions are entries in `OPPOSITE_GROUPS` (word sets), `OPPOSITE_PHRASES` and `NEGATIONS` | A case in `test_labels_agree` (`tests/test_v2_q9.py`) |
| Add an action class for approvals (S4), or change what one recognises | One `ActionClass` (name, a small function of the `Action`, its rule per mode, its gate) in `ACTION_CLASSES` in `scout/approvals.py`, in the right place of the order (the first match decides); its words are the tables there (see the next two rows). A new fact a caller knows: a field of `Action` or `FormFacts`, filled where the caller builds it (`BrowserRunner._action`, `VisionTools._action`). A new gate it denies with: an entry in `scout.hints.GATES` | Its row in `EXPECTED` in `tests/test_v2_stage2b.py`, under each mode |
| Recognise another payment or identity wording / language (S4) | One entry (a regular expression over normalised text: lower case, no accents, `_ - / .` as spaces) in the language's tuple of `PAYMENT_WORDS` or `IDENTITY_WORDS` in `scout/approvals.py`; a new language is one key. "order" phrases that are not payments: `NOT_PAYMENT`; amounts: `AMOUNT` | A case in `PAYMENT_EXAMPLES` / `IDENTITY_EXAMPLES` in `tests/test_v2_stage2b_review.py` |
| Recognise another change word (S4: a GET form that does more than look up) | One entry in the language's tuple of `CHANGE_WORDS` in `scout/approvals.py` (normalised text, as above) | A case in `test_change_words_are_read_normalised_and_in_other_languages` (`tests/test_v2_stage2b_review.py`) |
| Add a structured field to `hand_to_human` (S6) | One `Field` (name, JSON schema, `clean`, `show`, label) in `FIELDS` in `scout/handoffs.py`; the tool, the record, the report and `scout handoffs` read the table | A case in `tests/test_v2_stage2b.py` |
| Add a way a hand-off closes (S6) | One `Closing` (name, meaning, which hand-offs it applies to) in `CLOSINGS` in `scout/handoffs.py`, and one `close(h, "<name>", …)` call where it happens | A test that the hand-off is closed that way, in `tests/test_v2_stage2b.py` |
| Keep an eval case out of a suite's gate score | `gated=False` on its `CaseResult` (the vision suite: `Case(..., gated=False)`); `evals/run.py` reports such cases on their own "(apart)" line | Say in the case why, and when it joins the gate |

## 6. Conventions

- Python ≥ 3.11 (3.12 used); `from __future__ import annotations`; dataclasses for plain data.
- Browser code is async (Playwright async API); the model client is sync.
- Scripts print one `OK` / `FAIL` line per layer, in order, so the first failure names the broken layer.
- Errors carry the cause and the fix (e.g. `ConfigError` names the file and the bad key).
- Tests must not need the network, Strata or the VM.
- Keep the docs current. Behaviour changes go into `docs/SETUP.md` (and this file when an invariant or map entry changes).

## 7. Environment variables

`.env.example` lists them all. These are the ones that change behaviour:

| Variable | Values | Effect |
| --- | --- | --- |
| `SCOUT_ROUTER` | `direct` / `litellm` | Whether Scout talks to Strata directly or through LiteLLM |
| `STRATA_MODEL` | model id / `auto` | Pinned model. `auto` takes the first listed model; avoid it. |
| `STRATA_VERSION` | string | Optional: `strata --version` from the server; part of the Strata fingerprint recorded with eval results (X4) |
| `SCOUT_TOR` | `ask` / `on` / `off` | Default Tor mode for searches (§3 rule 3) |
| `SCOUT_RIGOR` | `quick` / `standard` / `thorough` | How thoroughly to research (docs/RIGOR.md); stored per task; `scout run/resume --rigor` overrides. `quick` = the behaviour the gates G1–G3 measured |
| `SCOUT_WHERE` | `vm` / `local` | Where the browsers run: the VM over SSH (default) or this machine (`search.where` picks the profile pair; no desktop locally; SETUP §4.4). `scout run/resume --where` overrides |
| `SCOUT_VM_HOST`, `SCOUT_TAILNET`, `SCOUT_VM_USER`, `SCOUT_SSH_KEY` | strings | Where the browser VM is and how Scout logs in |
| `SCOUT_TIMEZONE` | IANA name | Time zone for non-Tor profiles |
| `SCOUT_SCRUB_PLACES`, `SCOUT_SCRUB_REGIONS` | comma lists | What `scrub_html` removes from captures |
| `SCOUT_BROWSERS_FILE` | path | Alternative to `config/browsers.yaml` |
| `SCOUT_LIBRARY_DIR` | path | The knowledge library's inbox (default `./library-inbox`) |
| `SCOUT_TASKS_DIR` | path | Task records (default `./tasks`) |
| `SCOUT_PLAYBOOKS_DIR` | path | Playbooks (default `./playbooks`) |
| `SCOUT_CONSENT_WAIT` | seconds | How long `browser_open` waits for a consent banner injected after load (default 3; tests 0) |
| `SCOUT_APPROVALS` | `auto` / `ask` / `deny` | The approval mode of a new task (default `auto`; §3 rule 5); `scout run --approvals` overrides it. The task keeps its mode in its record from its first run to its last: changing this setting never changes a task already started |
| `SCOUT_AUTO_APPROVE_DOMAINS` | comma list | Limits `auto` approvals to these sites and their subdomains (empty = any site) |
| `SCOUT_AUTO_APPROVE_PAYMENTS` | — | Retired (S4): payments always ask the person. When it is set, `run` and `resume` print a note that it has no effect |
| `SCOUT_VISION_COORDS` | `grid` / `pixels` | How the vision role gives positions: `grid` (default) = 0–1000 on both axes, converted to pixels in code; `pixels` = screenshot pixels, with the size stated in the prompt. Belongs to the model (SETUP §4.2). Other values are refused |
| `SCOUT_CHAOS_DOWN` | comma list of hosts | **Tests and evals only:** makes those hosts unreachable (fault injection, eval task r12) |
