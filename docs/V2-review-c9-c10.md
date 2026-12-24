# Review of C9 and C10 (GPT Sol, 2026-12-25)

The orchestrator sends this to a builder (Claude Opus, in its own git worktree). [V2-progress.md](V2-progress.md) says where the build stands.

---

You are the builder fixing the findings of the second-model review of C9 (routines and notes) and C10 (`scout stop`) in Online Scout, a local-first web agent in Python.

- **Reviewed:** range `5771bc6..ae1586c`, merged in `e5a82a9`, by GPT Sol at high effort.
- **Brief:** [V2-brief-c9-c10.md](V2-brief-c9-c10.md).
- The reviewer reproduced every finding offline. Fix each one, and add a test that fails before your fix and passes after it.
- If you judge a finding wrong, say why in your report and leave it unfixed.
- Do the work yourself and start no subagents.

## Findings

1. **High: SIGTERM can reach a reused pid** (`scout/stop.py`, about line 405).
   - What happens: the final identity check runs before the escalation message is printed and `kill` is called. The reviewer changed the faked process start time during that print, and the kill still went to the replacement process.
   - Fix: escalate through an OS-backed handle tied to the original process (on Linux, a pidfd; elsewhere, check identity again just before `kill`, with nothing in between). When identity cannot be verified, keep the stop cooperative.
2. **High: a desktop can open after the task stopped** (`scout/resilience.py` `run_watched`, about line 310; `scout/agent.py` `desktop_open`, about line 1427).
   - What happens: a fake `desktop_open` blocked inside `d.start`; the stop wait expired, and then the worker was released. The task had already saved `stopped`, but the worker attached a desktop that cleanup had missed, and it stayed open.
   - Fix: cancel queued calls, and make an in-flight start dispose of any desktop it creates after the stop.
3. **High: a stopped transcript can keep a routine's raw parameters** (`scout/agent.py`, about lines 2683 and 3028).
   - What happens: a planner turn called `desktop_open` and `run_playbook` together. The stop came after the first call, and the unstarted routine's literal `file_name` stayed in `task.json`.
   - Fix: build the redacted transcript for the whole batch of calls before any save, and keep the executable arguments in memory only.
4. **High: a typed value can enter a learnt routine through an element's label** (`scout/computer/loop.py`, about line 153; `scout/computer/routines.py`, about line 284).
   - What happens: the fake backend echoed typed text as the label of the next control. The literal reached `desktop-trace.yaml`, and the proposal made from two matching traces.
   - Fix: keep the turn's typed values in memory before input, and never use a label that holds one as a learnt selector. When a selector depends on a typed value, make that step a `model` step.
5. **Medium: stopping a sub-agent's task can signal the parent** (`scout/agent.py`, about line 1801; `scout/stop.py`, about line 411).
   - What happens: a sub-agent's `run.json` carries the parent's pid, and sub-agents only watch the flag their parent gives them. With a live child record, `scout stop <child-id>` escalated to SIGTERM against the shared parent pid.
   - Fix: refuse a child id and name the parent task, or route the stop through the parent's part controller. Refusing is simpler; pick one.
6. **Medium: SIGTERM during fan-out leaves the active parts running** (`scout/agent.py` `_fan_out`, about line 1944).
   - What happens: the parent recorded `stopped`, while the child kept its `running` record, its `run.json` and an unset stop flag.
   - Fix: one unwind path, used by both file requests and SIGTERM, that stops every active part.
7. **Medium: SIGTERM during startup can leave a kept desktop open** (`scout/agent.py`, about line 2651).
   - What happens: desktop reattachment runs before the `try` that handles `Stopped`. The exception escaped, the desktop stayed open, and the record stayed `running` after `run.json` was removed.
   - Fix: cover reattachment with the same stop handler and cleanup as the main loop.
8. **Medium: stop-file cleanup can lose a fresh request, and a timestamp tie can admit an old one** (`scout/stop.py`, about line 228).
   - What happens: a current request that replaced an old file between `clear_stale`'s read and its unlink was deleted. Separately, a prior request from the same process was accepted when its rounded timestamp equalled the new run's start.
   - Fix: give each run a unique id in `run.json`, write it into the stop request, and ignore mismatched files. Coordinate the deletion with the writers, for example under a lock or by rename.
9. **Medium: a routine's shortcut can go to the wrong focused element** (`scout/computer/routines.py`, about lines 437 and 474).
   - What happens: with `File name` focused when the routine started and focus then moved to `New`, the replayed shortcut for `File name` posted ctrl+s and reported success. The routine checked focus against a cached observation.
   - Fix: check the expected element against the live focus just before the shortcut is posted, and hand back if it differs.
10. **Medium: notes reach the planner outside their target** (`scout/notes.py`, about line 98; `scout/browser/agent_tools.py`, about line 918).
    - What happens: a browser window titled `Example page - Mail` received the Mail app's note. A closed browser page still received the `example.org` note, through the cached URL.
    - Fix: match app notes by the app's identity (its app name), never by a title's ending; match site notes by a page that is open now.
11. **Low: a missing process start time gives a false stop confirmation** (`scout/stop.py`, about line 363).
    - What happens: with `run.json`'s `started` null and a live pid, `request_stop` returned success at once, while liveness still said the run was alive.
    - Fix: keep waiting for the cooperative stop, and say that SIGTERM is unavailable because the process's identity cannot be verified.

The reviewer's test notes:
- Rename the reused-pid test in `tests/test_v2_c10.py` (about line 254) to say what it covers (the pid belongs to another process before `scout stop` starts), and add a case where ownership changes after the final check.
- Use event barriers for SIGTERM during fan-out and during desktop startup.
- Have the fake desktop echo a typed value into a later control's label.

## Hard rules

- Work only in your own checkout. No push, no PR.
- No new Python dependency. Tests offline.
- Do not edit `.env`. No machine names, addresses, users or keys in any file.
- Every gate stays. Old records load.
- Commit early: a WIP commit after each finding or two, at least every 30 minutes.

## When you are done

- The full suite passes: `SCOUT_TEST_SLOW=2 .venv/bin/python -m pytest -q`, or `/Users/gandalf/Documents/online-scout/.venv/bin/python` if your worktree has no `.venv`. About 16 minutes.
- AGENTS.md rows are updated where the behaviour changed: `scout/stop.py`, `scout/notes.py`, `scout/computer/routines.py`.
- Report: the branch, the last commit, the test count, and one line per finding (fixed, how; or not fixed, why).
