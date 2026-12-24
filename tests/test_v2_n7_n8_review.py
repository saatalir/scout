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
