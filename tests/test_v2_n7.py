"""V2 N7: the job supervisor (`python -m scout job start / list / stop`). Offline: the jobs run tests/fake_job_run.py
in place of `python -m scout` (no model, no browser); every process here is one this test starts, and the fixture
ends whatever a job left running."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

import scout.agent
from scout import cli, jobs, liveness
from scout.task import TaskRecord
from test_v2_stage1 import StubScout
from timing import SLOW, wait_for

ROOT = Path(__file__).resolve().parents[1]
FAKE = [sys.executable, str(ROOT / "tests" / "fake_job_run.py")]
QUICK = {"deadline": 120.0, "attempts": 3.0, "backoff": 0.1, "backoff_cap": 0.2, "grace": 2.0}


@pytest.fixture
def plan(tmp_path, monkeypatch):
    """Write the fake run's plan; the job's runs inherit the variables."""
    calls, pids = tmp_path / "calls.jsonl", tmp_path / "pids.txt"
    monkeypatch.setenv("FAKE_RUN_CALLS", str(calls))
    monkeypatch.setenv("FAKE_RUN_PIDS", str(pids))
    monkeypatch.delenv(jobs.JOB_ENV, raising=False)

    def write(*entries: dict) -> Path:
        path = tmp_path / "plan.json"
        path.write_text(json.dumps(list(entries)))
        monkeypatch.setenv("FAKE_RUN_PLAN", str(path))
        return path
    write.calls = lambda: [json.loads(x) for x in calls.read_text().splitlines()] if calls.exists() else []
    write.pids = lambda: [int(x) for x in pids.read_text().split()] if pids.exists() else []
    yield write
    _end_every_job()
    for pid in write.pids():
        _kill(pid)


def _kill(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def _end_every_job() -> None:
    """Whatever a test's jobs left running (a failed test): the supervisor and every process its runs had."""
    for job in jobs.rows():
        sup = job.get("supervisor") or {}
        if jobs._alive(sup.get("pid"), sup.get("started")):
            _kill(int(sup["pid"]))
        for a in job.get("attempts") or []:
            jobs.Tree(a.get("pid"), a.get("started"), a.get("tree")).kill(wait=0.5)


def start(command: list[str], **limits: float) -> dict:
    return jobs.start(command, {**QUICK, **limits}, program=FAKE, poll=0.05, kill_wait=1.0)


def final(job_id: str, seconds: float = 30) -> dict:
    wait_for(lambda: jobs.load(job_id)["state"] not in jobs.ACTIVE, seconds * SLOW, what=f"job {job_id} to end")
    return jobs.load(job_id)


def gone(pid: int) -> bool:
    return not liveness.pid_exists(pid) or _zombie(pid)


def _zombie(pid: int) -> bool:
    out = subprocess.run(["ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True)
    return out.stdout.strip().startswith("Z")


# -- the tables -----------------------------------------------------------------------------------------------------

def test_the_tables_are_well_formed():
    assert len({x.name for x in jobs.LIMITS}) == len(jobs.LIMITS)
    for lim in jobs.LIMITS:
        assert lim.parse(lim.default) > 0 and lim.meaning and lim.flag.startswith("--")
    assert len(set(jobs.ENDING_NAMES)) == len(jobs.ENDINGS)
    assert jobs.ENDINGS[-1].applies(jobs.Outcome(None, "x", None))          # the last applies always
    for e in jobs.ENDINGS:
        assert e.meaning and (e.state in jobs.STATES)
    assert set(jobs.ACTIVE) <= set(jobs.STATES)


ENDING_CASES = [
    (jobs.Outcome(2, None, None), "bad-command", False),
    (jobs.Outcome(0, "done", None), "done", False),
    (jobs.Outcome(0, "stopped", "stopped"), "stopped", False),
    (jobs.Outcome(0, "needs_human", "handoff"), "person", False),
    (jobs.Outcome(0, "paused", "approval"), "person", False),
    (jobs.Outcome(1, "running", None, live_elsewhere=True), "live-elsewhere", False),
    (jobs.Outcome(0, "partial", "step-cap"), "ended-short", False),
    (jobs.Outcome(1, "failed", "wall"), "ended-short", False),
    (jobs.Outcome(1, "failed", None), "failed", False),
    (jobs.Outcome(1, "waiting", "model-timeout"), "outage", True),
    (jobs.Outcome(1, "waiting", "route-down"), "outage", True),
    (jobs.Outcome(1, "running", None), "died", True),
    (jobs.Outcome(-9, None, None), "died", True),
    (jobs.Outcome(0, "partial", None), "other", False),
]


@pytest.mark.parametrize("outcome,name,restart", ENDING_CASES)
def test_how_a_run_ended_decides_whether_it_is_started_again(outcome, name, restart):
    ending = jobs.judge(outcome)
    assert (ending.name, ending.restart) == (name, restart)


def test_every_ending_is_reachable():
    assert {name for _, name, _ in ENDING_CASES} == set(jobs.ENDING_NAMES)


def test_limits_are_parsed_and_a_bad_one_names_its_flag():
    got = jobs.limits_from({"deadline": "1h30m", "attempts": "5", "backoff": "30s"})
    assert got["deadline"] == 5400 and got["attempts"] == 5 and got["backoff"] == 30 and got["backoff_cap"] == 900
    for name, bad, flag in (("deadline", "8d", "--deadline"), ("attempts", "0", "--attempts"),
                            ("backoff", "soon", "--backoff"), ("grace", "2h", "--grace")):
        with pytest.raises(ValueError, match=flag):
            jobs.limits_from({name: bad})


# -- the supervisor -------------------------------------------------------------------------------------------------

def test_a_job_runs_its_command_detached_and_ends_with_it(plan):
    plan({"status": "done", "sleep": 0.2})
    job = start(["run", "find a thing", "--routes", "direct"])
    sup = job["supervisor"]
    assert sup and sup["pid"] != os.getpid() and os.getsid(sup["pid"]) == sup["pid"]   # its own session
    job = final(job["id"])
    assert job["state"] == "done" and len(job["attempts"]) == 1, job
    assert job["task"] and TaskRecord.load(job["task"]).status == "done"
    a = job["attempts"][0]
    assert a["exit"] == 0 and a["ending"] == "done" and a["started"]
    assert plan.calls()[0] == ["run", "find a thing", "--routes", "direct"]
    log = jobs.log_path(job["id"]).read_text()
    assert "attempt 1:" in log and "done:" in log
    assert oct(jobs._path(job["id"]).stat().st_mode & 0o777) == "0o600"


def test_the_job_outlives_its_launching_shell(plan):
    plan({"status": "done", "sleep": 1.5})
    code = ("import json, sys; from scout import jobs, liveness; "
            f"job = jobs.start(['run', 'x', '--no-tor'], {QUICK!r}, program={FAKE!r}, poll=0.05); "
            "print(job['id'], flush=True)")
    shell = subprocess.Popen(["/bin/sh", "-c", f"{sys.executable} -c \"{code}\"; sleep 60"], cwd=ROOT,
                             stdout=subprocess.PIPE, text=True, start_new_session=True,
                             env={**os.environ, "PYTHONPATH": str(ROOT)})
    job_id = shell.stdout.readline().strip()
    assert job_id.startswith("job-")
    os.killpg(shell.pid, signal.SIGKILL)               # the launching shell and its whole group are gone
    shell.wait()
    job = final(job_id)
    assert job["state"] == "done", job
    assert TaskRecord.load(job["task"]).status == "done"


def test_the_deadline_stops_the_run_through_c10_then_kills_its_whole_tree(plan):
    plan({"status": "done", "sleep": 600, "children": ["child", "escape"], "obey_stop": False, "stubborn": True})
    job = start(["run", "x", "--no-tor"], deadline=8.0 * SLOW, grace=1.0)
    wait_for(lambda: len(plan.pids()) == 2, 20 * SLOW, what="the run's children")
    run_pid = jobs.load(job["id"])["attempts"][0]["pid"]
    escaped = plan.pids()[1]
    wait_for(lambda: escaped in dict(jobs.load(job["id"])["attempts"][0]["tree"]), 10 * SLOW,
             what="the supervisor to see the escaped child")
    job = final(job["id"])
    assert job["state"] == "deadline", job
    task = TaskRecord.load(job["task"])
    stop_file = task.dir / "stop.json"
    assert stop_file.exists() and "job supervisor" in json.loads(stop_file.read_text())["who"]   # C10 asked first
    for pid in [run_pid, *plan.pids()]:
        wait_for(lambda pid=pid: gone(pid), 10 * SLOW, what=f"pid {pid} to be gone")
    assert "killed the run's process tree" in jobs.log_path(job["id"]).read_text()


def test_at_the_deadline_a_run_that_obeys_c10_ends_stopped_before_anything_is_killed(plan):
    plan({"status": "done", "sleep": 600})
    job = start(["run", "x", "--no-tor"], deadline=2.0, grace=20.0)
    job = final(job["id"])
    assert job["state"] == "deadline"
    rec = TaskRecord.load(job["task"])
    assert rec.status == "stopped" and "job supervisor" in rec.state["stopped"]["who"]
    assert job["attempts"][0]["exit"] == 0                     # it ended itself, cleanly


def test_attempts_stop_at_the_cap_and_restarts_resume_the_same_task(plan):
    plan({"status": "running", "exit": 1})                     # dies every time with its record saying running
    job = start(["run", "x", "--no-tor", "--max-steps", "7"], attempts=3.0)
    job = final(job["id"])
    assert job["state"] == "gave-up" and len(job["attempts"]) == 3, job
    calls = plan.calls()
    assert len(calls) == 3 and calls[0][0] == "run"
    for later in calls[1:]:
        assert later[:3] == ["resume", job["task"], "--unattended"] and "--max-steps" in later
        assert later[later.index("--max-steps") + 1] == "7"
    assert len(TaskRecord.list_ids()) == 1                    # never a second task


def test_backoff_doubles_up_to_its_cap(plan):
    plan({"status": "running", "exit": 1})
    job = final(start(["run", "x", "--no-tor"], attempts=3.0, backoff=0.4, backoff_cap=0.6)["id"])
    a = job["attempts"]
    gaps = [a[i + 1]["at"] - a[i]["ended_at"] for i in range(2)]
    assert gaps[0] >= 0.4 and gaps[1] >= 0.6 and gaps[1] < 0.6 + 5 * SLOW


def test_an_outage_is_started_again_and_the_job_ends_done(plan):
    plan({"status": "waiting", "pause_reason": "model-timeout", "exit": 1}, {"status": "done"})
    job = final(start(["run", "x", "--no-tor"])["id"])
    assert job["state"] == "done" and [a["ending"] for a in job["attempts"]] == ["outage", "done"]


@pytest.mark.parametrize("end,state", [({"status": "needs_human", "pause_reason": "handoff"}, "waiting-person"),
                                       ({"status": "paused", "pause_reason": "approval"}, "waiting-person"),
                                       ({"status": "failed"}, "failed"),
                                       ({"status": "partial", "pause_reason": "step-cap"}, "ended-short"),
                                       ({"status": "stopped", "pause_reason": "stopped"}, "stopped")])
def test_a_run_waiting_for_a_person_or_finished_is_never_started_again(plan, end, state):
    plan({**end, "exit": 1})
    job = final(start(["run", "x", "--no-tor"])["id"])
    assert job["state"] == state and len(job["attempts"]) == 1 and len(plan.calls()) == 1, job


def test_a_resume_job_resumes_its_task(plan):
    rec = TaskRecord.create("an old task", routes=["direct"])
    rec.status, rec.pause_reason = "waiting", "model-timeout"
    rec.save()
    plan({"status": "done"})
    job = final(start(["resume", rec.id])["id"])
    assert job["state"] == "done" and job["task"] == rec.id
    assert plan.calls()[0][:2] == ["resume", rec.id]


def test_job_stop_stops_the_run_through_c10_and_kills_its_tree(plan):
    plan({"status": "done", "sleep": 600, "children": ["child"]})
    job = start(["run", "x", "--no-tor"])
    wait_for(lambda: plan.pids() and jobs.load(job["id"]).get("task"), 20 * SLOW, what="the run to start")
    wait_for(lambda: liveness.read(TaskRecord.load(jobs.load(job["id"])["task"]).dir), 10 * SLOW, what="run.json")
    said: list[str] = []
    out = jobs.stop_job(job["id"], reason="enough", who="tester (job stop)", say=said.append)
    assert out["state"] == "stopped", out
    rec = TaskRecord.load(out["task"])
    assert rec.status == "stopped" and rec.state["stopped"]["who"] == "tester (job stop)"
    for pid in [out["attempts"][0]["pid"], *plan.pids()]:
        wait_for(lambda pid=pid: gone(pid), 10 * SLOW, what=f"pid {pid} to be gone")
    assert len(plan.calls()) == 1                           # never started again
    with pytest.raises(jobs.JobError, match="not active"):
        jobs.stop_job(job["id"], reason="again", who="tester")


def test_job_stop_works_when_the_supervisor_is_gone(plan):
    plan({"status": "done", "sleep": 600, "stubborn": True})
    job = start(["run", "x", "--no-tor"], grace=0.5)
    wait_for(lambda: jobs.load(job["id"])["attempts"], 20 * SLOW, what="the attempt")
    sup = jobs.load(job["id"])["supervisor"]
    os.kill(sup["pid"], signal.SIGKILL)
    wait_for(lambda: jobs.shown_state(jobs.load(job["id"])) == "supervisor-gone", 10 * SLOW, what="gone")
    assert "supervisor-gone" in jobs.describe(jobs.load(job["id"]))
    run_pid = jobs.load(job["id"])["attempts"][0]["pid"]
    out = jobs.stop_job(job["id"], reason="clean up", who="tester", wait=1.0)
    assert out["state"] == "stopped" and "supervisor was gone" in out["reason"]
    wait_for(lambda: gone(run_pid), 10 * SLOW, what="the run to be gone")


def test_sigterm_to_the_supervisor_ends_its_run_too(plan):
    plan({"status": "done", "sleep": 600})
    job = start(["run", "x", "--no-tor"], grace=10.0)
    wait_for(lambda: jobs.load(job["id"]).get("task") and liveness.read(TaskRecord.load(jobs.load(job["id"])["task"]).dir),
             20 * SLOW, what="the run")
    os.kill(jobs.load(job["id"])["supervisor"]["pid"], signal.SIGTERM)
    job = final(job["id"])
    assert job["state"] == "stopped" and TaskRecord.load(job["task"]).status == "stopped"


def test_a_tree_never_kills_a_reused_pid_or_this_process(monkeypatch):
    t = jobs.Tree(os.getpid(), "Mon Jan  1 00:00:00 2001", [[os.getpid(), "Mon Jan  1 00:00:00 2001"]])
    assert t.alive() == []                                  # the start time differs: not the process seen
    me = liveness.own_start()
    alone = {os.getpid(): jobs.Proc(os.getpid(), os.getppid(), os.getpgid(0), me)}
    monkeypatch.setattr(jobs, "snapshot", lambda: dict(alone))
    t = jobs.Tree(os.getpid(), me, [[os.getpid(), me]])
    assert t.kill(wait=0) == []                              # never this process


def test_a_root_that_does_not_lead_its_group_never_brings_the_group_in():
    procs = {10: jobs.Proc(10, 1, 10, "a"), 11: jobs.Proc(11, 10, 10, "b"), 12: jobs.Proc(12, 10, 10, "c"),
             20: jobs.Proc(20, 1, 20, "d"), 21: jobs.Proc(21, 20, 20, "e"), 30: jobs.Proc(30, 1, 20, "f")}
    assert jobs.under(11, procs) == {11}                    # its group is its parent's (a shell's)
    assert jobs.under(20, procs) == {20, 21, 30}            # a leader: its group too, even a process reparented


# -- the commands ---------------------------------------------------------------------------------------------------

def test_job_start_checks_the_command_before_anything_starts(capsys, monkeypatch):
    started = []
    monkeypatch.setattr(jobs, "start", lambda *a, **k: started.append(a) or {})
    assert cli.main(["job", "start", "run", "x", "--no-such-flag"]) == 2
    assert cli.main(["job", "start", "fetch", "https://example.org/a.pdf"]) == 2
    assert "a job runs run or resume" in capsys.readouterr().err
    assert cli.main(["job", "start", "--deadline", "soon", "run", "x", "--no-tor"]) == 2
    assert "--deadline" in capsys.readouterr().err
    assert cli.main(["job", "start", "run", "x", "--no-tor", "--desktop", "local", "--app", "gedit"]) == 2
    assert "your own desktop" in capsys.readouterr().err
    monkeypatch.setenv("SCOUT_ROUTES", "")
    monkeypatch.setenv("SCOUT_TOR", "ask")
    assert cli.main(["job", "start", "run", "x"]) == 2      # rule 3: no terminal to ask on
    assert "--routes" in capsys.readouterr().err
    assert not started


def test_a_job_never_starts_a_job(monkeypatch, capsys):
    monkeypatch.setenv(jobs.JOB_ENV, "job-20261223-101500-ab12")
    with pytest.raises(jobs.JobError, match="rule 18"):
        jobs.start(["run", "x", "--no-tor"], dict(QUICK), program=FAKE)
    assert cli.main(["job", "start", "run", "x", "--no-tor"]) == 2
    assert "rule 18" in capsys.readouterr().err
    assert jobs.list_ids() == []


def test_a_resume_job_runs_unattended_from_its_first_attempt(monkeypatch):
    started = []
    monkeypatch.setattr(jobs, "start", lambda cmd, lim: started.append(cmd) or
                        {"id": "job-x", "limits": lim, "deadline_at": time.time(), "supervisor": {}})
    monkeypatch.setattr(jobs, "log_path", lambda job_id: Path("/nonexistent/x.log"))
    assert cli.main(["job", "start", "resume", "t1"]) == 0
    assert started == [["resume", "t1", "--unattended"]]       # a task waiting for a person is skipped, not resumed


def test_job_start_and_list_through_the_command_line(plan, capsys, monkeypatch):
    plan({"status": "done"})
    real = jobs.start
    monkeypatch.setattr(jobs, "start", lambda cmd, lim: real(cmd, lim, program=FAKE, poll=0.05))
    assert cli.main(["job", "start", "--attempts", "2", "--", "run", "a thing", "--no-tor"]) == 0
    out = capsys.readouterr().out
    job_id = out.split()[1]
    assert "at most 2 attempt(s)" in out and f"job stop {job_id}" in out
    final(job_id)
    assert cli.main(["job", "list"]) == 0
    listed = capsys.readouterr().out
    assert job_id in listed and "done" in listed and "attempts 1/2" in listed


def test_a_run_in_a_job_notes_its_task(monkeypatch):
    job = {"id": jobs.new_id(), "command": ["run", "x"], "state": "running", "task": None, "attempts": []}
    with jobs._locked(job["id"]):
        jobs._write(job)
    monkeypatch.setenv(jobs.JOB_ENV, job["id"])
    jobs.note_task("t-1")
    jobs.note_task("t-2")                                   # the first task stays the job's
    assert jobs.load(job["id"])["task"] == "t-1"


def test_a_restart_carries_the_run_s_options():
    job = {"task": "t-9", "command": ["run", "x", "--no-tor", "--max-steps", "12", "--rigor", "standard",
                                      "--task-minutes", "200", "--slot", "s"]}
    argv = jobs.resume_argv(job)
    assert argv[:3] == ["resume", "t-9", "--unattended"] and "--no-tor" not in argv
    assert argv[argv.index("--slot") + 1] == "s"            # fixed per task: a note when the record has it (review 1)
    assert argv[argv.index("--task-minutes") + 1] == "200.0" and argv[argv.index("--rigor") + 1] == "standard"
    assert jobs.resume_argv({"task": None, "command": ["run", "x"]}) is None


def test_a_run_in_a_job_is_told_the_time_left_before_the_deadline(monkeypatch):
    assert jobs.run_limit_minutes() is None                       # not in a job
    job = {"id": jobs.new_id(), "command": ["run", "x"], "state": "running", "task": None, "attempts": [],
           "deadline_at": time.time() + 30 * 60, "limits": {"grace": 60.0}, "kill_wait": 5.0}
    with jobs._locked(job["id"]):
        jobs._write(job)
    monkeypatch.setenv(jobs.JOB_ENV, job["id"])
    left = jobs.run_limit_minutes()
    assert 28.5 < left < 29.0
    from scout.agent import Scout
    from test_phase1 import FakeLLM, mock_client
    rec = TaskRecord.create("x", tor=False)
    s = Scout(rec, llm=FakeLLM([]), client_factory=mock_client, hard_limit_minutes=left)
    assert s.deadline.seconds == s.deadline.cap == pytest.approx(left * 60)   # 45 min would pass the deadline
    s = Scout(TaskRecord.create("y", tor=False), llm=FakeLLM([]), client_factory=mock_client, hard_limit_minutes=120)
    assert s.deadline.seconds == 45 * 60 and s.deadline.cap == 90 * 60       # never lengthened
    StubScout.made = []
    monkeypatch.setattr(scout.agent, "Scout", StubScout)
    assert cli.main(["run", "x", "--no-tor"]) == 0
    assert 28 < StubScout.made[-1]["hard_limit_minutes"] < 29
