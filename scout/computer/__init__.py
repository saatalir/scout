"""V2 Stage 3 — computer use, ported from Freefall's design (https://github.com/walidboulanouar/freefall, MIT
licence; see LICENSES/freefall-MIT.txt).

- `commands.py` (C1): command lines → typed commands; the verb table and the limits.
- `keys.py` (C1): key names, aliases and their per-platform names.
- `events.py` (C2): a command → planned OS events (pure); the screenshot ↔ screen mapping; the held state.
- `backend.py` (C2): the `Backend` seam (a new desktop is one class), the executor that always lets go, the dry run.
- `fake.py` (C2): the in-memory backend for tests.

Not wired to the agent yet (C6).
"""
