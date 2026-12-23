"""V2 Stage 3 — computer use, ported from Freefall's design (https://github.com/walidboulanouar/freefall, MIT
licence; see LICENSES/freefall-MIT.txt).

- `commands.py` (C1): command lines → typed commands; the verb table and the limits.
- `keys.py` (C1): key names, aliases and their per-platform names.
- `events.py` (C2): a command → planned OS events (pure); the screenshot ↔ screen mapping; the held state.
- `backend.py` (C2): the `Backend` seam (a new desktop is one class), the executor that always lets go, the dry run.
- `fake.py` (C2): the in-memory backend for tests.
- `gate.py` (C3): each line judged just before it runs, on the screen read then: denied, asked through S4's
  approval policy, or allowed (`GATE_RULES`; dangerous shell text, destructive commands, passwords, CAPTCHAs,
  cookie accepts, payments).
- `driver.py` (C3): the one way a turn runs: read, judge, run, one line at a time; a line the person approved is
  judged again before it runs.
- `capture.py` (C5): frames for the model only when the screen changed and settled, at full resolution; `inspect`
  crops; the ring keeps PNGs, not decoded pixels.
- `desktop_backend.py` (C4): the VM desktop container's backend, through `deploy/desktop/desk-helper` over ssh.
- `loop.py` (C6): `computer_act`'s loop on an open desktop: parse, drive, settle, the results, the element table
  as untrusted data, the frame; the agent wires it (`scout/agent.py`).
- `prompt.py` (C6): the planner's desktop section (the grammar from the verb table, a section per platform) and
  `plain`, untrusted text as one flat line.
- `recording.py` (C6): password fields masked in saved frames; the optional desktop recording (SCOUT_DESKTOP_RECORD).
- `questions.py` (C7): the typed questions (step_done, needs_replan, risk), asked of the extractor role as JSON.
- `target.py` (C8): described targets: the element table first, else the vision role twice (the frame, a crop).
"""
