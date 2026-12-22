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

Not wired to the agent yet (C6).
"""
