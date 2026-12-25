"""V2 N7: a stand-in for `python -m scout run/resume` in a job, for tests/test_v2_n7.py. It needs no model and no
browser. It acts as a real run does where the supervisor looks: it makes (or loads) a task record, notes the task for
its job, keeps run.json while it runs (Q3), honours C10's stop file, and ends with the record the plan says.

The plan: the JSON file named by FAKE_RUN_PLAN, a list with one entry per attempt (the last one repeats):
  status, pause_reason   the record's end (status "running" = the run dies with its record still saying running)
  exit                   the process's exit code (default 0)
  sleep                  how long it runs (seconds; default 0)
  children               processes to start under it that sleep ("child": its own child; "escape": one in its own
                         session, whose parent then leaves it: it is reparented away from the run)
  obey_stop              read the stop file while it runs and end as stopped (default true)
  stubborn               ignore SIGTERM (the tree must be killed with SIGKILL)
Every invocation appends its argv to FAKE_RUN_CALLS (one JSON line), and every child's pid to FAKE_RUN_PIDS.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scout import cli, jobs, liveness, stop  # noqa: E402
from scout.task import TaskRecord  # noqa: E402

SLEEPER = "import time\nwhile True: time.sleep(1)\n"


def _plan() -> dict:
    plan = json.loads(Path(os.environ["FAKE_RUN_PLAN"]).read_text())
    calls = Path(os.environ["FAKE_RUN_CALLS"])
    n = len(calls.read_text().splitlines()) if calls.exists() else 0
    with open(calls, "a") as f:
        f.write(json.dumps(sys.argv[1:]) + "\n")
    return plan[min(n, len(plan) - 1)]


def _pids(pid: int) -> None:
    with open(os.environ["FAKE_RUN_PIDS"], "a") as f:
        f.write(f"{pid}\n")


def _children(kinds: list[str]) -> None:
    for kind in kinds:
        if kind == "child":
            _pids(subprocess.Popen([sys.executable, "-c", SLEEPER], stdin=subprocess.DEVNULL).pid)
        elif kind == "escape":
            # a middle process starts a sleeper in its own session and leaves: the sleeper's parent is no longer
            # the run; only the supervisor's record of what it saw under the run still names it
            code = ("import subprocess, sys\n"
                    f"p = subprocess.Popen([sys.executable, '-c', {SLEEPER!r}], start_new_session=True,"
                    " stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                    "print(p.pid, flush=True)\n"
                    "import time; time.sleep(2)\n")        # seen under the run for a while, then it leaves
            middle = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
            _pids(int(middle.stdout.readline().strip()))


def main() -> int:
    plan = _plan()
    if plan.get("real_cli"):
        # Exercise the detached child's actual initialisation and resume paths, with no external services.
        import scout.agent

        class OfflineScout:
            def __init__(self, rec, approvals, **kwargs):
                self.rec = rec
                rec.state["offline_mode"] = approvals.mode

            def run(self):
                self.rec.status = "done"
                self.rec.save()
                return self.rec

        cli.startup_check = lambda: None
        scout.agent.Scout = OfflineScout
        if plan.get("interrupt"):
            note = jobs.note_task

            def interrupt(task_id):
                note(task_id)
                os._exit(1)

            jobs.note_task = interrupt
        return cli.main(sys.argv[1:])
    a = cli.parse_args(sys.argv[1:])                 # the arguments as the real command line reads them
    if plan.get("stubborn"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if a.cmd == "run":
        rec = TaskRecord.create(a.objective, routes=["direct"])
        jobs.note_task(rec.id)
    else:
        rec = TaskRecord.load(a.task_id)
    if plan.get("kill_before_save"):
        _children(plan["children"])
        os.kill(os.getpid(), signal.SIGKILL)
    rec.status, rec.pause_reason = "running", None
    rec.save()
    with liveness.running(rec.dir):
        watcher = stop.Watcher.for_run(rec.dir)
        _children(plan.get("children") or [])
        end = time.monotonic() + float(plan.get("sleep") or 0)
        while time.monotonic() < end:
            req = watcher.check("between-steps") if plan.get("obey_stop", True) else None
            if req is not None:
                rec.status, rec.pause_reason = "stopped", "stopped"
                rec.state["stopped"] = {"who": req.who, "reason": req.reason, "at": req.at}
                rec.save()
                watcher.consume()
                return 0
            time.sleep(0.05)
        rec.status, rec.pause_reason = plan.get("status", "done"), plan.get("pause_reason")
        rec.save()
    return int(plan.get("exit", 0))


if __name__ == "__main__":
    raise SystemExit(main())
