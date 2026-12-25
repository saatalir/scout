"""V2 N7 and N8: the second model's review (GPT Sol, 2026-12-25), one test (or a few) per finding. Offline: the jobs
run tests/fake_job_run.py in place of `python -m scout`, the engine is its file in the test's own SCOUT_HOME."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import scout.agent
from scout import campaign, cli, engine as engines, jobs, liveness, stop
from scout.task import TaskRecord
from test_v2_n7 import FAKE, QUICK, final, gone, plan, start  # noqa: F401 - the fixture
from test_v2_n10 import pin, probing, server_env  # noqa: F401 - fixtures
from test_v2_stage1 import StubScout
from timing import SLOW, wait_for

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def stub_scout(monkeypatch):
    StubScout.made = []
    monkeypatch.setattr(scout.agent, "Scout", StubScout)
    return StubScout


def a_job(**fields) -> dict:
    job = {"id": jobs.new_id(), "command": ["run", "x"], "state": "running", "task": None, "attempts": [],
           "deadline_at": time.time() + 3600, "limits": dict(QUICK), "kill_wait": 1.0, "host": liveness.host(),
           "supervisor": None, "stop": None, **fields}
    with jobs._locked(job["id"]):
        jobs._write(job)
    return job


# -- 1: a restart never takes the approval mode from the environment ----------------------------------------------------

def test_a_new_task_stores_its_fixed_values_before_its_job_can_resume_it(monkeypatch, stub_scout):
    monkeypatch.setenv(jobs.JOB_ENV, a_job()["id"])
    seen: dict = {}

    def interrupted(task_id: str) -> None:            # the run is interrupted right after the job learns the task
        rec = TaskRecord.load(task_id)
        seen.update(approvals=rec.approvals, desktop=rec.desktop)
        raise KeyboardInterrupt
    monkeypatch.setattr(jobs, "note_task", interrupted)
    with pytest.raises(KeyboardInterrupt):
        cli.main(["run", "x", "--no-tor", "--approvals", "deny"])
    assert seen == {"approvals": "deny", "desktop": "vm"}
    assert not stub_scout.made


def test_job_start_fixes_a_new_task_s_approval_mode_and_a_restart_carries_it(monkeypatch, stub_scout):
    started = []
    monkeypatch.setattr(jobs, "start", lambda cmd, lim: started.append(cmd) or
                        {"id": "job-x", "limits": lim, "deadline_at": time.time(), "supervisor": {}})
    monkeypatch.setattr(jobs, "log_path", lambda job_id: Path("/nonexistent/x.log"))
    monkeypatch.setenv("SCOUT_APPROVALS", "deny")
    assert cli.main(["job", "start", "run", "x", "--no-tor"]) == 0
    assert started[-1][-2:] == ["--approvals", "deny"]          # the mode the person had at job start
    # a record whose first run was interrupted before it stored the mode: the restart gives it, the environment no
    rec = TaskRecord.create("x", routes=["direct"])
    assert rec.approvals is None
    argv = jobs.resume_argv({"task": rec.id, "command": started[-1]})
    assert argv[argv.index("--approvals") + 1] == "deny"
    monkeypatch.setenv("SCOUT_APPROVALS", "auto")
    assert cli.main(argv) == 0
    assert stub_scout.made[-1]["approvals"].mode == "deny"
    assert TaskRecord.load(rec.id).approvals == "deny"


# -- 2: a job never runs on the person's own desktop, even when only .env says so ---------------------------------------

def test_job_start_reads_env_before_it_checks_the_desktop(monkeypatch, tmp_path, capsys):
    (tmp_path / ".env").write_text("SCOUT_DESKTOP=local\n")
    monkeypatch.setenv("SCOUT_DESKTOP", "x")
    monkeypatch.delenv("SCOUT_DESKTOP")                       # unset now, restored (unset) after the test
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    started = []
    monkeypatch.setattr(jobs, "start", lambda *a, **k: started.append(a) or {})
    assert cli.main(["job", "start", "run", "x", "--no-tor"]) == 2
    assert "your own desktop" in capsys.readouterr().err and not started


def test_a_job_s_run_refuses_the_person_s_own_desktop_itself(monkeypatch, stub_scout, capsys):
    monkeypatch.setenv(jobs.JOB_ENV, a_job()["id"])
    assert cli.main(["run", "x", "--no-tor", "--desktop", "local", "--app", "gedit"]) == 2
    assert "your own desktop" in capsys.readouterr().err
    assert not stub_scout.made and TaskRecord.list_ids() == []


# -- 3: job stop never touches another host's processes -------------------------------------------------------------

def test_job_stop_refuses_a_job_of_another_host_before_it_writes_or_signals(monkeypatch):
    signalled, killed = [], []
    monkeypatch.setattr(jobs, "_signal", lambda pid, sig: signalled.append(pid))
    monkeypatch.setattr(jobs.Tree, "kill", lambda self, **k: killed.append(self.root) or [])
    me = liveness.own_start()
    job = a_job(host="another-machine", supervisor={"pid": os.getpid(), "started": me, "host": "another-machine"},
                attempts=[{"n": 1, "pid": os.getpid(), "started": me, "ended_at": None, "tree": [[os.getpid(), me]]}])
    with pytest.raises(jobs.JobError, match="another host"):
        jobs.stop_job(job["id"], reason="x", who="tester", wait=0.1)
    assert jobs.load(job["id"])["stop"] is None and not signalled and not killed
    jobs.end_run(jobs.load(job["id"]), job["attempts"][0], reason="x", who="t", grace=0)   # the shared path too
    assert not signalled and not killed


# -- 4: a crashed attempt's processes never outlive it ---------------------------------------------------------------

def test_a_crashed_attempt_s_children_are_ended_before_the_next_attempt_and_the_job_s_end(plan):
    plan({"status": "running", "exit": 1, "sleep": 0.5, "children": ["child"]})
    job = final(start(["run", "x", "--no-tor"], attempts=2.0)["id"])
    assert job["state"] == "gave-up" and len(plan.pids()) == 2, job
    for pid in plan.pids():
        wait_for(lambda pid=pid: gone(pid), 10 * SLOW, what=f"the crashed attempt's child {pid} to be ended")
    assert "died; ended what was left of its process tree" in jobs.log_path(job["id"]).read_text()


def test_a_tree_takes_the_dead_root_s_group_only_once_the_root_is_gone():
    procs = {50: jobs.Proc(50, 1, 40, "a"), 51: jobs.Proc(51, 1, 41, "b"), 40: jobs.Proc(40, 1, 40, "r")}
    t = jobs.Tree(40, "r")
    assert t.look_group(procs) is False and t.seen == {}     # the root is still there: its look decides
    del procs[40]
    assert t.look_group(procs) is True and t.seen == {50: "a"}


# -- 5: a job's stop is bound to the run it is for ------------------------------------------------------------------

def test_a_job_s_stop_never_reaches_a_run_started_since(monkeypatch):
    rec = TaskRecord.create("x", routes=["direct"])
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        wait_for(lambda: liveness.process_start(sleeper.pid), 10 * SLOW, what="the sleeper's start time")
        started = liveness.process_start(sleeper.pid)
        attempt = {"pid": sleeper.pid, "started": started, "tree": [[sleeper.pid, started]], "ended_at": None}
        job = a_job(task=rec.id, attempts=[attempt])
        theirs = {"pid": sleeper.pid, "started": started, "host": liveness.host(), "run_id": "the-attempt-s-run"}
        replacement = {"pid": os.getpid(), "started": liveness.own_start(), "host": liveness.host(),
                       "written": time.time(), "run_id": "a-person-s-resume"}
        reads = []

        def read(folder):                 # the attempt's run.json once, then a person's resume has replaced it
            reads.append(folder)
            return dict(theirs) if len(reads) == 1 else dict(replacement)
        monkeypatch.setattr(liveness, "read", read)
        jobs.end_run(job, attempt, reason="the deadline", who="the job", grace=0)
        req, _ = stop.read(rec.dir)
        assert req is None or req.run_id == "the-attempt-s-run"   # never one naming the replacement
        assert len(reads) >= 2
    finally:
        sleeper.kill()
        sleeper.wait()


def test_request_stop_with_an_expected_run_refuses_another(monkeypatch):
    rec = TaskRecord.create("x", routes=["direct"])
    with liveness.running(rec.dir):
        with pytest.raises(stop.StopError, match="no longer the task's run"):
            stop.request_stop(rec, wait=False, expect={"pid": os.getpid(), "started": "Mon Jan  1 00:00:00 2001"})
        assert stop.read(rec.dir) == (None, None)
        info = liveness.read(rec.dir)
        with pytest.raises(stop.StopError, match="no longer the task's run"):   # same process, another run
            stop.request_stop(rec, wait=False, expect={**jobs.run_identity(info), "run_id": "an-earlier-run"})
        assert stop.read(rec.dir) == (None, None)
        expect = jobs.run_identity(info)
        assert expect["run_id"] == info["run_id"] and expect["pid"] == os.getpid()
        stop.request_stop(rec, wait=False, expect=expect)
        assert stop.read(rec.dir)[0].run_id == info["run_id"]


# -- 6: an unattended resume never answers a pending approval --------------------------------------------------------

def test_an_approval_pause_waits_for_a_person(stub_scout, capsys):
    rec = TaskRecord.create("apply", routes=["direct"])
    rec.status, rec.pause_reason, rec.approvals = "paused", "approval", "ask"
    rec.save()
    assert "approval" in campaign.blocked_reason(rec)
    assert cli.main(["resume", rec.id, "--unattended"]) == 0      # skipped, tried next time
    assert not stub_scout.made


# -- 7: an option before the task id ---------------------------------------------------------------------------------

def test_a_resume_job_records_the_task_id_even_after_an_option(plan):
    rec = TaskRecord.create("an old task", routes=["direct"])
    rec.status, rec.pause_reason = "waiting", "model-timeout"
    rec.save()
    plan({"status": "done"})
    job = start(["resume", "--max-steps", "7", rec.id])
    assert job["task"] == rec.id
    job = final(job["id"])
    assert job["state"] == "done" and len(job["attempts"]) == 1, job
    assert TaskRecord.load(rec.id).status == "done"


# -- 8: one capacity for every process on the engine ------------------------------------------------------------------

def test_two_processes_with_different_slot_settings_share_one_capacity(tmp_path, monkeypatch):
    monkeypatch.setenv("SCOUT_ENGINE_SLOTS", "1")
    one = engines.Engine(tmp_path)
    with one.slot("run-a"):
        monkeypatch.setenv("SCOUT_ENGINE_SLOTS", "2")         # another process, set otherwise
        two = engines.Engine(tmp_path)
        assert two.slots() == 1
        with pytest.raises(engines.EngineBusy):
            with two.slot("run-b", wait=0.2):
                pass
        assert "SCOUT_ENGINE_SLOTS=1" in two.conflict()
        assert one.in_flight() == 1
    assert two.conflict() is None                               # nothing on the engine: any setting goes
    with two.slot("run-b"):
        monkeypatch.setenv("SCOUT_ENGINE_SLOTS", "1")
        with pytest.raises(engines.EngineBusy):                 # the one-slot process never makes it two
            with one.slot("run-a", wait=0.2):
                pass


def test_a_run_whose_slot_setting_conflicts_with_the_engine_in_use_is_refused(monkeypatch, stub_scout, capsys):
    monkeypatch.setenv("SCOUT_ENGINE_SLOTS", "1")
    with engines.engine().slot("another run"):
        monkeypatch.setenv("SCOUT_ENGINE_SLOTS", "3")
        assert cli.main(["run", "x", "--no-tor"]) == 2
    assert "SCOUT_ENGINE_SLOTS=1" in capsys.readouterr().err and not stub_scout.made


# -- 9: a dead run's ticket under this process's pid -----------------------------------------------------------------

def test_a_ticket_with_this_pid_and_another_start_time_is_a_dead_run_s(tmp_path, monkeypatch):
    monkeypatch.setenv("SCOUT_ENGINE_SLOTS", "1")
    eng = engines.Engine(tmp_path)
    with eng._state() as st:
        st["runs"].append({"pid": os.getpid(), "started": "Mon Jan  1 00:00:00 2001", "host": liveness.host(),
                           "task": "a dead run", "id": "run-old"})
        st["holders"].append({"pid": os.getpid(), "started": "Mon Jan  1 00:00:00 2001", "host": liveness.host(),
                              "thread": threading.get_ident(), "run": "a dead run", "id": "old-1"})
    with eng.admit("t", queue=True, wait=0.5):
        with eng.slot("t", wait=0.5) as grant:
            assert grant.slots == 1
    with eng._state() as st:
        assert not st["runs"] and not st["holders"]


# -- 10: a stuck holder of the file's lock never stretches a wait ------------------------------------------------------

@pytest.mark.parametrize("what", ["slot", "admit"])
def test_the_wait_is_bounded_while_another_process_holds_the_file_lock(tmp_path, monkeypatch, what):
    monkeypatch.setenv("SCOUT_ENGINE_SLOTS", "1")
    eng = engines.Engine(tmp_path)
    eng.in_flight()                                             # the files exist
    held, release = threading.Event(), threading.Event()

    def stuck():
        with open(tmp_path / engines.LOCK, "a+") as f:          # its own open file: another holder to flock
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            held.set()
            release.wait(10)
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    t = threading.Thread(target=stuck, daemon=True)
    t.start()
    held.wait(5)
    t0 = time.monotonic()
    try:
        with pytest.raises(engines.EngineBusy):
            if what == "slot":
                with eng.slot("run-a", wait=0.05):
                    pass
            else:
                with eng.admit("t", queue=True, wait=0.05):
                    pass
        assert time.monotonic() - t0 < 0.05 + engines.CLEANUP_SECONDS + 0.5 * SLOW
    finally:
        release.set()
        t.join(5)
    assert eng.in_flight() == 0
    with eng._state() as st:
        assert not st["waiting"] and not st["queue"] and not st["runs"]


# -- 11: a busy engine at startup is a wait, never a failed startup check -----------------------------------------------

def test_a_resume_queues_for_the_engine_before_the_startup_check(monkeypatch, stub_scout):
    rec = TaskRecord.create("x", routes=["direct"])
    rec.status, rec.pause_reason, rec.approvals = "waiting", "model-timeout", "ask"
    rec.save()
    on_engine = []

    def check():
        with engines.engine()._state() as st:
            on_engine.append([e.get("task") for e in st["runs"]])
    monkeypatch.setattr(cli, "startup_check", check)
    assert cli.main(["resume", rec.id]) == 0
    assert on_engine == [[rec.id]]                              # admitted first, then the probes
    with engines.engine()._state() as st:
        assert st["runs"] == []                                 # and off the engine at the end


def test_an_engine_that_stays_busy_gives_the_probes_their_fallbacks_after_one_wait(monkeypatch, tmp_path):
    from scout import models
    monkeypatch.setattr(models, "probe", models.real_probe)
    monkeypatch.setenv("SCOUT_ENGINE_SLOTS", "1")
    eng = engines.Engine(tmp_path)
    calls = []

    class Model:
        def chat(self, *a, **k):
            calls.append(1)
            raise AssertionError("no call while the engine is busy")
    with engines.Engine(tmp_path).slot("another run"):            # another process's view of the same engine
        t0 = time.monotonic()
        ab = models.probe(engines.EngineLLM(Model(), "startup check", eng, wait=0.2), "m")
        assert time.monotonic() - t0 < 0.2 + 1.5 * SLOW               # one wait, not one per ability
    assert not calls and ab.problem is None
    assert ab.sources["tools"].startswith("fallback: EngineBusy")
    assert models.cached("m") is None                                 # asked again next time


def test_abilities_the_cache_holds_take_no_slot(monkeypatch, tmp_path):
    from scout import models
    monkeypatch.setattr(models, "probe", models.real_probe)
    monkeypatch.setattr(models, "coords_set", lambda: True)          # the coords probe is skipped, as with the setting
    models._store("m", {"abilities": {n: {"value": v} for n, v in
                                      (("tools", True), ("images", True), ("reasons", False))}})
    monkeypatch.setenv("SCOUT_ENGINE_SLOTS", "1")
    eng = engines.Engine(tmp_path)
    with engines.Engine(tmp_path).slot("another run"):            # another process's view of the same engine
        t0 = time.monotonic()
        ab = models.probe(engines.EngineLLM(object(), "startup check", eng, wait=5.0), "m")
        assert time.monotonic() - t0 < 1.0 * SLOW
    assert ab.values["tools"] is True and ab.sources["tools"] == "cached"


def test_the_startup_abilities_probe_waits_for_the_engine_only_for_a_call_it_makes(monkeypatch, server_env, pin,
                                                                                   probing):
    from scout import doctor, models
    from test_v2_n10 import GOOD, Gateway, model_results
    gw = Gateway({"wanted": dict(GOOD)})
    assert model_results(gw)["abilities"].status == "OK"              # probed once, and cached
    asked = len(gw.asked)
    monkeypatch.setattr(doctor, "ABILITY_SECONDS", 0.3)
    monkeypatch.setenv("SCOUT_ENGINE_SLOTS", "1")
    with engines.Engine().slot("another run"):                       # the only slot, held by another run
        t0 = time.monotonic()
        r = model_results(gw)["abilities"]
        assert r.status == "OK" and time.monotonic() - t0 < 3 * SLOW and len(gw.asked) == asked   # the cache
        models.forget("wanted")
        r = model_results(gw)["abilities"]
        assert r.status == "WARN" and "EngineBusy" in r.detail       # a busy engine: the fallbacks, not a FAIL
    assert len(gw.asked) == asked



# -- 12: no cap calculation passes the budget asked for ---------------------------------------------------------------

def test_a_session_within_a_smaller_task_cap_takes_the_smaller(monkeypatch):
    from scout.agent import Scout
    from test_phase1 import FakeLLM, mock_client
    s = Scout(TaskRecord.create("x", tor=False), llm=FakeLLM([]), client_factory=mock_client, session_minutes=60,
              task_cap_minutes=5)
    assert s.deadline.seconds == s.deadline.cap == 300
    s = Scout(TaskRecord.create("y", tor=False), llm=FakeLLM([]), client_factory=mock_client, session_minutes=10,
              task_cap_minutes=50)
    assert s.deadline.seconds == s.deadline.cap == 600


def test_a_job_s_run_gets_no_more_than_the_time_left(monkeypatch):
    job = a_job(deadline_at=time.time() + 9 + 60 + 5, limits={**QUICK, "grace": 60.0}, kill_wait=5.0)
    monkeypatch.setenv(jobs.JOB_ENV, job["id"])
    assert 0 < jobs.run_limit_minutes() * 60 <= 9
    jobs.update(job["id"], lambda j: j.__setitem__("deadline_at", time.time() + 10))
    assert jobs.run_limit_minutes() == 0


def test_a_run_with_no_time_left_ends_short_and_never_crashes():
    from scout.agent import Scout
    from test_phase1 import FakeLLM, mock_client
    rec = Scout(TaskRecord.create("x", tor=False), llm=FakeLLM([]), client_factory=mock_client,
                hard_limit_minutes=0.0).run()
    assert rec.pause_reason == "wall" and rec.status != "running"     # out of time: the job's ended-short
    assert jobs.judge(jobs.Outcome(1, rec.status, rec.pause_reason)).name == "ended-short"


# -- 13: a check that never returns never keeps the process alive ------------------------------------------------------

def test_a_call_abandoned_after_its_time_limit_never_keeps_the_process_alive(tmp_path):
    code = ("import threading\n"
            "from scout import resilience\n"
            "f = resilience.start(threading.Event().wait)\n"          # a report check that never returns
            "try:\n"
            "    resilience.wait_for(f, 0.1)\n"
            "except resilience.DeadlineExceeded:\n"
            "    print('gave up waiting', flush=True)\n"
            "try:\n"
            "    resilience.run_with_time_limit(threading.Event().wait, 0.1)\n"
            "except resilience.DeadlineExceeded:\n"
            "    print('and again', flush=True)\n")
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=30 * SLOW,
                         env={**os.environ, "PYTHONPATH": str(ROOT)})
    assert out.returncode == 0 and out.stdout.split("\n")[:2] == ["gave up waiting", "and again"], out


def test_the_daemon_pool_is_bounded_and_runs_queued_work_in_turn():
    from scout import resilience
    pool = resilience.DaemonPool(2)
    hold = threading.Event()
    hung = [pool.submit(hold.wait, 30) for _ in range(3)]       # two run, one waits for a worker
    wait_for(lambda: hung[0].running() and hung[1].running(), 5 * SLOW, what="two workers busy")
    assert not hung[2].running() and len(pool._threads) == 2
    later = pool.submit(lambda: 7)
    assert later.cancel() or later.result(1) == 7
    hold.set()
    assert all(f.result(5 * SLOW) is True for f in hung)
    assert pool.submit(lambda x: x * 2, 21).result(5) == 42
    with pytest.raises(ZeroDivisionError):
        pool.submit(lambda: 1 / 0).result(5)
    assert all(t.daemon for t in pool._threads) and len(pool._threads) == 2


def test_detached_cli_recovers_the_task_after_initialisation(plan, monkeypatch):
    plan({"real_cli": True, "interrupt": True}, {"real_cli": True})
    monkeypatch.setenv("SCOUT_APPROVALS", "auto")
    command = cli._job_command(["run", "offline", "--no-tor", "--desktop", "vm", "--approvals", "deny"])
    job = final(start(command)["id"])
    assert job["state"] == "done", jobs.log_path(job["id"]).read_text()
    rec = TaskRecord.load(job["task"])
    assert rec.approvals == rec.state["offline_mode"] == "deny"
    assert rec.desktop == "vm" and rec.routes == ["direct"]
    assert plan.calls()[1][:2] == ["resume", rec.id]


def test_override_cannot_race_an_automatic_capacity(tmp_path, monkeypatch):
    eng = engines.Engine(tmp_path)
    monkeypatch.setenv("SCOUT_ENGINE_SLOTS", "auto")
    eng.report_slots(2)
    with eng.admit("existing", queue=False):
        monkeypatch.setenv("SCOUT_ENGINE_SLOTS", "3")
        assert eng.slots() == 2
        for request in (eng.admit("late", queue=False), eng.slot("late")):
            with pytest.raises(engines.EngineBusy, match="SCOUT_ENGINE_SLOTS=2"):
                with request:
                    pytest.fail("conflicting override admitted")


def test_tool_worker_queue_wait_belongs_only_to_its_part(tmp_path, monkeypatch):
    from scout import resilience
    monkeypatch.setenv("SCOUT_ENGINE_SLOTS", "1")
    eng = engines.Engine(tmp_path)
    part, other = object(), object()

    def tool():
        with eng.slot("part"):
            return True

    with eng.slot("another"):
        token = engines.current_part.set(part)
        try:
            future = resilience.start(tool)
        finally:
            engines.current_part.reset(token)
        wait_for(lambda: engines.part_queued(part), 5 * SLOW, what="the tool worker to queue")
        assert not engines.part_queued(other)
    assert future.result(5 * SLOW) and not engines.part_queued(part)


def test_release_returns_while_locked_and_another_process_can_reclaim_the_slot(tmp_path, monkeypatch):
    monkeypatch.setenv("SCOUT_ENGINE_SLOTS", "1")
    eng = engines.Engine(tmp_path)
    entered, finish, returned, retire = (threading.Event() for _ in range(4))

    def call():
        with eng.slot("first"):
            entered.set()
            finish.wait(10 * SLOW)
        returned.set()
        retire.wait(20 * SLOW)  # its thread and process must both still be live when the next call asks

    worker = threading.Thread(target=call)
    worker.start()
    try:
        assert entered.wait(5 * SLOW)
        with open(tmp_path / engines.LOCK, "a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            finish.set()
            assert returned.wait(2 * SLOW)
        subprocess.run([sys.executable, "-c", """
from pathlib import Path
import sys
from scout.engine import Engine
with Engine(Path(sys.argv[1])).slot("second", wait=1):
    pass
""", str(tmp_path)], check=True, timeout=10 * SLOW)
        assert not list(tmp_path.glob(".engine-release-*"))
    finally:
        finish.set()
        retire.set()
        worker.join(5 * SLOW)


def test_killed_retry_leaving_the_previous_outage_cleans_its_children(plan):
    plan({"status": "waiting", "pause_reason": "model-timeout"},
         {"kill_before_save": True, "children": ["child"]}, {"status": "done"})
    job = final(start(["run", "x", "--no-tor"])["id"])
    assert [a["ending"] for a in job["attempts"]] == ["outage", "outage", "done"]
    assert job["attempts"][1]["exit"] < 0
    child, = plan.pids()
    wait_for(lambda: gone(child), 10 * SLOW, what="the killed retry's child to exit")
    log = jobs.log_path(job["id"]).read_text()
    assert log.index("attempt 2 outage; ended") < log.index("attempt 3:")
