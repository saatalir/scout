# Version 2, Stage 5 — builder brief for N10 (plug-and-play models)

The orchestrator sends this brief to a builder (Claude Opus, in its own git worktree). [V2-progress.md](V2-progress.md) says where the build stands.

---

You are the builder for package N10 of Version 2 in Online Scout, a local-first web agent in Python. An orchestrator checks your diff and merges it (a second model's review comes later, so make your tests show every claim). Do the work yourself; start no subagents.

## Why

The user's doctrine (2026-12-23): **Scout accepts any model, plug and play.** The models on the engine host change often (three in two days), sometimes behind a gateway that lists many models and loads one on request (each entry has `active: true/false` and its own port). Today Scout treats a model other than `STRATA_MODEL` as a problem: the startup check names it with the setting that would use it and never switches (N9's `served_hint`), and `STRATA_MODEL=auto` takes the first listed model, which behind such a gateway may be an unloaded one and trigger a swap. N10 makes Scout adapt instead, without weakening a safety gate.

## Read first

`AGENTS.md` (§3 rules 1 and 2, §5, §7 `STRATA_MODEL`, `SCOUT_VISION_COORDS`, `SCOUT_MAX_TOKENS`); `scout/config.py`, `scout/llm.py`, `scout/startup.py` (`ask_models`, `served_hint`, `token_budget`), `scout/doctor.py` (the model probes), `scout/budgets.py` (the ceiling, already learnt per model), `scout/strata_info.py` and `evals/strata_pin.json` (X4), `scout/vision_coords.py` and `scout/vision.py` (`coords_for`), `scout/computer/loop.py` (`reads_images`), `scout/engine.py` (N8: slots from the fingerprint).

## Hard rules

Work only in your own checkout; no push, no PR; no new dependency; tests offline (a fake OpenAI server on 127.0.0.1, as `tests/mock_server.py`); do not edit `.env`; no machine data in files; do not change existing tasks in `evals/tasks/tasks.yaml`; rule 1 stays (code asks for roles, never model names); rule 2 stays (never below 512 tokens); every safety gate stays and never depends on which model runs. Commit early: a WIP commit after each part, at least every 30 minutes.

## What to build

- **Picking the model** (`scout/models.py`, one ordered table `PICK_RULES`, the first that applies decides): the configured `STRATA_MODEL` when the server serves it; else, behind a gateway that marks one entry active, that one; else the only model listed; else the model the last passed gate was measured on, if listed; else the first listed, with a note. A named model that is not served is no longer a stop: Scout uses the pick for that run (in this process only, never written to `.env`) and says once what it used and why, with the setting that makes it permanent. `STRATA_MODEL=auto` follows the same table. A server that lists nothing is still a stop, with its cause and fix (N9). The roles (`planner`, `browser`, `vision`, `extractor`) keep pointing at whatever was picked; with LiteLLM the template still decides.
- **What the model can do**, probed once per model id and cached in `$SCOUT_HOME/models.json` (locked, atomic; a changed fingerprint or model id probes again): tool calling (one tiny call), image input (C6's `reads_images`, moved here), the vision position convention (`SCOUT_VISION_COORDS` unset: ask the model to point at a known spot of a small generated image in each `CONVENTIONS` entry and keep the one it answers right; set: the setting wins), the context length and output limit (`budgets` already learns them: reuse, never a second way), whether it reasons before answering (a reply with reasoning content), and the slots (N8). Each probe is one entry in a table `ABILITIES` with a fallback when it fails (no tools: Scout cannot run, said with the cause; no images: the vision role describes frames, as C6 does). `scout doctor` shows the picked model and its abilities; `python -m scout models` lists what the server serves (active marked) and what Scout knows of each.
- **The pin** (`evals/strata_pin.json`) records which model and engine the last passed gate was measured on. It is never a gate: the startup check and the doctor say "measured on X, running Y" as a note. The eval runner writes the pin of the model it measured, per model (keep a pin per model id, so switching back to a measured model finds its results), and the gate report names the model.
- **Gateways that swap models on request**: Scout never asks for an unloaded model on its own when a loaded one will do (the pick above), and never alternates between two models in one run (every role uses the one pick); when the picked model goes away mid-run, the next turn picks again with a note (a model-timeout pause if nothing is served), and the abilities of the new one are probed before its first turn.

## Tests

Each pick rule (a named model served; not served behind a gateway with an active one; one model; the pin's model; none listed: a stop); the abilities probed once and cached, again after a fingerprint change, each fallback; the vision convention chosen by the probe and the setting winning over it; the pin as a note; the model changing mid-run; a run never names two models; old `.env` values (`STRATA_MODEL` set to a served model) behave as before.

## Built to be extended

Tables for the pick rules and the abilities. AGENTS.md §5 rows: "Add a rule for picking the model", "Probe another model ability". Update AGENTS.md §1 (the model line says Scout runs whatever model the engine serves; the one the gates were last measured on is in `evals/strata_pin.json`), rule 1's wording if needed, §7 (`STRATA_MODEL`'s meaning), `docs/SETUP.md`, `docs/STRATA.md` if it describes the pin, `docs/V2.md` (a new N10 row in Stage 5, **Built**).

## Report back

Branch, worktree path, commits, pytest line; what you built and where; decisions beyond this brief; deviations; anything unfinished; what you verified by running it.
