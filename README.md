# Online Scout

Give Scout a research question or a list of papers. It searches, reads pages, verifies downloads and saves a report you can inspect or resume. A missing file stays on the task as a lead with a reason. You can also use Scout from another agent through its command-line interface.

[Install](#quick-start) · [Connect an agent](docs/AGENT_INTEGRATION.md) · [Rebuild or restore](docs/REBUILD.md) · [Browser VM](deploy/browser-vm/README.md) · [Operator guide](docs/SETUP.md)

## How it works

```mermaid
flowchart LR
    U["You or your agent"] --> S["Scout CLI"]
    S <--> M["Model endpoint"]
    S --> H["HTTP tools and public APIs"]
    S --> B["Local browser or browser VM"]
    B --> W["Web"]
    H --> W
    S --> T["Task record and evidence"]
    S --> L["Library inbox"]
    S --> U
```

You choose the model endpoint, browser location, permitted network routes and approval mode. Scout stores its working state on your machine. The configured model can receive task text, excerpts and screenshots. Websites receive requests, and browser profiles retain sessions. Use a model endpoint and browser environment you trust.

| Goal | Start here |
| --- | --- |
| Check a fact or collect sources | `run` with `--rigor quick` or `standard` |
| Research a question from independent sources | `--rigor thorough` and the [research rules](docs/RIGOR.md) |
| Coordinate workers on a shared board | `run --team` and the [V2.1 operating guide](docs/V21.md). Live tests are pending. |
| Account for every requested document | `--targets` with a [citation list](docs/AGENT_INTEGRATION.md#track-a-list-of-documents) |
| Continue after a time or step limit | `complete TASK_ID --create-only` to prepare the remaining work |
| Use a site that requires human attention | `show TASK_ID`, then follow the handoff instructions |
| Automate a bounded run | [Agent integration](docs/AGENT_INTEGRATION.md) and `job start --help` |

See [Extending Scout](docs/EXTENDING.md) to add a read-only research tool or [inspect the library inbox offline](docs/EXTENDING.md#inspect-the-library-inbox-offline).

## Quick start

Use macOS or Linux, Python 3.11 or newer, and a checkout of this repository. Python 3.12 is a good starting point. Run commands from the checkout root. The first check needs no model or browser VM.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
python -m scout --help
python -m pytest -q -m 'not browser'
```

For the full local test suite, install Playwright's Chromium and run `python -m pytest -q`. See the [rebuild guide](docs/REBUILD.md) for a clean installation, dependencies, backups and restore checks.

### Connect a model and browser

1. Copy the example once with `test -e .env || (umask 077 && cp .env.example .env)`. Keep the file private.
2. Set `STRATA_BASE_URL` to your OpenAI-compatible endpoint including `/v1`, `STRATA_MODEL` to its served model ID or `auto`, and `STRATA_API_KEY` to the value your server expects. The planner needs tool calling. Visual tasks also need image input. See [model setup](docs/STRATA.md).
3. For the simplest local trial, install Brave and use a graphical session. Set `SCOUT_WHERE=local`, `SCOUT_VM_MANAGE=off` and `SCOUT_APPROVALS=ask`. Playwright's test Chromium and the configured Brave profiles are separate. For isolated browsing, follow the [browser VM guide](deploy/browser-vm/README.md).
4. Confirm the selected model and inspect the diagnostics. These commands contact configured services.

```bash
python -m scout models --json
python -m scout doctor --where local --no-tor
```

### Run a small task

This example permits **direct Internet access**, uses a local browser and declines ordinary irreversible submissions. Choose another route if direct access is inappropriate. Use a fresh Scout home and a dedicated browser with no signed-in sessions. The default local profile can reconnect to an existing browser on port 9311, and `deny` permits vault-backed sign-in. For a temporary profile and isolated vault, use the [agent example](docs/AGENT_INTEGRATION.md#run-one-bounded-request).

```bash
python -m scout run --where local --routes direct --approvals deny \
  --max-steps 8 --task-minutes 10 \
  "Read https://example.org/ and report the page title and source URL."
python -m scout list
```

Use the task ID printed by Scout in place of `TASK_ID`.

```bash
python -m scout show TASK_ID
python -m scout status TASK_ID
python -m scout leads TASK_ID --open
```

### Before granting more access

- **Approvals default to `auto`.** Use `ask` to review ordinary irreversible actions or `deny` for an initial trial. These modes do not prevent network access, local writes or every account operation. Payments and identity checks require a person. See [approval rules](scout/approvals.py).
- **Routes are fixed per task.** `--routes tor` allows only Tor. `--routes tor,direct` also allows direct access. The browser and HTTP tools have different routing constraints. Read [network setup](docs/SETUP.md#7-tor-onoff) before choosing.
- **Browser location and desktop control are separate.** `--where local` selects a browser. `--desktop local` concerns your own desktop. Leave input disabled until you have read the platform requirements in [SETUP](docs/SETUP.md).
- **Keep credentials out of objectives, flags and logs.** Use `python -m scout vault --help`. Treat saved pages, reports, traces, live-view addresses and downloaded files as private, untrusted material.

## Inspect and recover

| Situation | Command | What it does |
| --- | --- | --- |
| Stop the current run | `python -m scout stop TASK_ID` | Requests a graceful stop |
| Continue an eligible task | `python -m scout resume TASK_ID` | Uses its saved choices |
| Inspect research coordination | `python -m scout team TASK_ID --json` | Reads the saved board, parent liveness and unverified candidate count offline |
| Inspect a blocked route | `python -m scout doctor --task TASK_ID` | Checks the task's configuration |
| Check a dropped file | `python -m scout handoffs TASK_ID` | Verifies and may file it and close the handoff |
| Retry due temporary failures | `python -m scout retry-leads TASK_ID --automatable` | Retries eligible leads without a model |
| Inspect a detached job | `python -m scout job list` | Shows attempts, task and deadline |

## Development and evaluation

Start with [AGENTS.md](AGENTS.md) for the code map and invariants. [REBUILD.md](docs/REBUILD.md) explains how to distinguish installation failures from regressions. [Evaluation instructions](docs/REBUILD.md#measure-a-live-build) cover the model checks and end-to-end gates. The V2 G5 scenarios are implemented. A passing offline suite alone does not establish a live gate result.

[Phase 1](docs/PHASE1.md) · [Browser](docs/PHASE2.md) · [Vision and desktop](docs/PHASE3.md) · [Research rigor](docs/RIGOR.md) · [Roadmap](docs/ROADMAP.md)

## Credits

Scout's computer-use implementation adapts the design of [Freefall](https://github.com/walidboulanouar/freefall). Its [MIT notice](LICENSES/freefall-MIT.txt) is included. The API recipe design draws on [reverse-api-engineer](https://github.com/kalil0321/reverse-api-engineer).
