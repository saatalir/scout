"""V2 C10: `scout stop <id>`: a live run ended from outside, cleanly. Offline: the fake model, the fake desktop and
backend (scout/computer/fake.py), child processes this test starts and stops itself."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

from scout import campaign, cli, liveness, trace
from scout import stop
from scout.agent import Scout
from scout.computer import events as ev
from scout.computer.capture import CaptureSettings
from scout.resilience import RetryPolicy
from scout.task import PAUSE_REASONS, STATUSES, TaskRecord
from test_phase1 import FakeLLM, call, mock_client
from test_v2_c6_c8 import NAME, NEW, SAVE, Desk, FakeDesktop, Model, act, scout
from test_v2_stage1b import Parts, Q1, Q2, mock, wake_abandoned_parts
from timing import SLOW, wait_for

ROOT = Path(__file__).resolve().parents[1]
# capture settings that settle at once; the executor's waits are real (a stop must end them early)
REAL_WAITS = {"settings": CaptureSettings(quiet_ms=0, settle_ms=0), "clock": lambda: 0.0}


def _stopped_ok(rec: TaskRecord, who: str = "tester", reason: str = "enough for today") -> dict:
    assert rec.status == "stopped" and rec.pause_reason == "stopped", rec.report
    info = rec.state["stopped"]
    assert info["who"] == who and info["reason"] == reason and info["where"] in stop.CHECK_NAMES
    assert rec.report.startswith(f"Stopped by {who} at ") and f"scout resume {rec.id}" in rec.report
    assert not (rec.dir / stop.FILE).exists()                  # consumed: the record keeps what it said
    on_disk = TaskRecord.load(rec.id)
    assert on_disk.status == "stopped" and on_disk.state["stopped"]["who"] == who
    assert any(e.get("kind") == "stop" and e.get("who") == who for e in trace.read(rec.dir))
    return info


# -- the run's side --------------------------------------------------------------------------------------------

def test_a_stop_during_a_held_key_lets_go_at_once_closes_the_desktop_and_records_who():
    desk = Desk(NEW, NAME, SAVE)
    folder: list[Path] = []
    # the stop arrives while `hold shift` is down and the turn waits 8 s
    desk.then("post", lambda b: stop.write(folder[0], who="tester", reason="enough for today"))
    script = [[call("desktop_open", url="https://example.org/app")],
              act("hold shift", "wait 8000", "press #1"),
              [call("finish", report="never reached")]]
    s, model, _ = scout(script, [desk])
    s.computer_options = dict(REAL_WAITS)
    folder.append(s.rec.dir)
    t0 = time.monotonic()
    rec = s.run()
    assert time.monotonic() - t0 < 6 * SLOW                    # the 8 s wait ended at the stop
    info = _stopped_ok(rec)
    assert info["where"] in ("tool", "between-steps")
    assert any(isinstance(e, ev.KeyDown) and e.key == "shift" for e in desk.posted)
    assert desk.state.names() == []                            # the fake reports nothing held
    assert any(isinstance(e, ev.KeyUp) and e.key == "shift" for e in desk.posted)   # let go
    assert ("press", NEW.id, None) not in desk.acted           # the line after the wait never ran
    assert FakeDesktop.made[0].stopped and desk.closed         # the desktop is removed
    assert model.script == [[call("finish", report="never reached")]]   # no model turn after the stop
    turn = rec.state["desktop_turns"][-1]
    assert [r["status"] for r in turn["results"]] == ["done", "stopped", "skipped"]


def test_a_stop_during_a_model_call_is_seen_when_it_returns_and_nothing_more_runs():
    rec = TaskRecord.create("Find the paper.", tor=False)

    class Slow(FakeLLM):
        def chat(self, role, messages, **kw):
            stop.write(rec.dir, who="tester", reason="enough for today")   # arrives while the call is in flight
            return super().chat(role, messages, **kw)
    llm = Slow([[call("search_papers", query="attention", source="arxiv")], [call("finish", report="x")]])
    out = Scout(rec, llm=llm, client_factory=mock_client).run()
    info = _stopped_ok(out)
    assert info["where"] == "model-call" and out.steps == []   # its tool call never ran
    assert len(llm.seen) == 1


def test_a_model_call_that_times_out_after_a_stop_is_not_retried_and_the_wait_between_retries_ends_at_a_stop():
    rec = TaskRecord.create("Find the paper.", tor=False)
    calls: list[float] = []

    class TimesOut:
        def chat(self, role, messages, **kw):
            calls.append(time.monotonic())
            if len(calls) == 1:                        # the stop comes during the 30 s wait before the retry
                threading.Timer(0.3, lambda: stop.write(rec.dir, who="tester", reason="enough for today")).start()
            raise httpx.ReadTimeout("the model took too long")
    t0 = time.monotonic()
    out = Scout(rec, llm=TimesOut(), client_factory=mock_client, model_policy=RetryPolicy(attempts=2, base=0)).run()
    assert time.monotonic() - t0 < 10 * SLOW                   # not the 30 s backoff
    assert len(calls) == 1                                     # never retried after the stop
    assert _stopped_ok(out)["where"] == "model-call"


def test_sub_agents_are_stopped_through_their_flags_and_their_records_say_so():
    llm = Parts({"Survey": [[call("research_subtasks", subtasks=[Q1, Q2])], [call("finish", report="x")]],
                 Q1: ["HANG"], Q2: ["HANG"]})
    parent = TaskRecord.create("Survey hydrogen storage.", tor=False)

    def stop_when_both_run():
        wait_for(lambda: len(llm.started) == 3, what="both parts to start")
        stop.write(parent.dir, who="tester", reason="enough for today")
    threading.Thread(target=stop_when_both_run, daemon=True).start()
    t0 = time.monotonic()
    rec = Scout(parent, llm=llm, client_factory=mock, sub_stall_seconds=600,
                model_policy=RetryPolicy(attempts=2, base=0, sleep=lambda s: None)).run()
    assert time.monotonic() - t0 < 15 * SLOW
    assert _stopped_ok(rec)["where"] == "sub-agents"
    children = [TaskRecord.load(i) for i in TaskRecord.list_ids() if i != parent.id]
    assert len(children) == 2
    for child in children:
        assert child.status == "stopped" and child.pause_reason == "stopped"
        assert child.state["stopped"]["parent"] == parent.id and child.state["stopped"]["who"] == "tester"
        assert not (child.dir / liveness.FILE).exists()
    # the cut-short call is answered as such: a resumed run neither repeats it blindly nor believes it all ran
    tool = [m for m in rec.messages if m.get("role") == "tool"]
    assert len(tool) == 1 and tool[0]["content"].startswith("STOPPED: the task was stopped")
    assert rec.messages[-1]["content"].startswith("[Scout] The task was stopped from outside by tester")
    events = {c.id: (c.dir / "events.jsonl").read_text() for c in children}
    wake_abandoned_parts(llm)                                  # the parts wake up later: they write nothing more
    for child in children:
        assert (child.dir / "events.jsonl").read_text() == events[child.id]
        assert TaskRecord.load(child.id).status == "stopped"


def test_a_stop_file_left_from_an_earlier_run_never_stops_a_new_one():
    rec = TaskRecord.create("Find the paper.", tor=False)
    stop.write(rec.dir, who="tester", reason="an old one", at=time.time() - 100)
    llm = FakeLLM([[call("finish", report="[done] nothing to find")]])
    out = Scout(rec, llm=llm, client_factory=mock_client).run()
    assert out.status == "done" and "stopped" not in out.state
    assert not (rec.dir / stop.FILE).exists()                  # removed when the run started


def test_a_stop_file_for_another_run_or_one_that_cannot_be_read_from_before_is_ignored(tmp_path):
    folder = tmp_path / "t"
    folder.mkdir()
    w = stop.Watcher(folder, started=time.time(), run={"pid": 4242, "started": "Mon Jan  1 00:00:00 2024"})
    stop.write(folder, who="tester", reason="for another run", run={"pid": 4343, "started": "x"})
    assert w.check("between-steps") is None
    (folder / stop.FILE).write_text("{not json")
    old = time.time() - 100
    os.utime(folder / stop.FILE, (old, old))
    assert w.check("between-steps") is None                    # unreadable and older than the run: ignored
    os.utime(folder / stop.FILE, None)                         # unreadable and written after it started: a stop
    req = w.check("between-steps")
    assert req is not None and req.reason == stop.UNREADABLE and w.event.is_set()
    with pytest.raises(ValueError):
        w.check("somewhere-else")                              # every check is one of stop.CHECKS


def test_resume_continues_a_stopped_task_and_an_unattended_one_skips_it():
    rec = TaskRecord.create("Find the paper.", tor=False)

    class Stops(FakeLLM):
        def chat(self, role, messages, **kw):
            stop.write(rec.dir, who="tester", reason="enough for today")
            return super().chat(role, messages, **kw)
    first = Scout(rec, llm=Stops([[call("finish", report="x")]]), client_factory=mock_client).run()
    assert first.status == "stopped"
    assert "stopped by tester" in campaign.blocked_reason(first)
    assert liveness.classify(first)[0] == liveness.FINISHED and "stopped" in liveness.classify(first)[1]
    again = Scout(TaskRecord.load(rec.id), llm=FakeLLM([[call("finish", report="[done] it is done")]]),
                  client_factory=mock_client).run()
    assert again.status == "done" and again.pause_reason is None


def test_sigterm_ends_a_run_as_a_stop_with_the_stop_file_s_who():
    if threading.current_thread() is not threading.main_thread():
        pytest.skip("signals reach the main thread only")
    rec = TaskRecord.create("Find the paper.", tor=False)

    class Killed(FakeLLM):
        def chat(self, role, messages, **kw):
            # what `scout stop` does after its grace period: the file first, then SIGTERM
            stop.write(rec.dir, who="tester", reason="enough for today", at=time.time() - 50)
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(5)                                      # the signal interrupts the call in flight
            return super().chat(role, messages, **kw)
    t0 = time.monotonic()
    before = signal.getsignal(signal.SIGTERM)
    with stop.terminate_as_stop(rec.dir):
        out = Scout(rec, llm=Killed([[call("finish", report="x")]]), client_factory=mock_client).run()
    assert time.monotonic() - t0 < 4
    assert out.status == "stopped" and out.state["stopped"]["where"] == "signal"
    assert out.state["stopped"]["who"] == "tester" and out.state["stopped"]["reason"].startswith("SIGTERM")
    assert signal.getsignal(signal.SIGTERM) == before         # the handler is put back


def test_the_statuses_and_the_tables():
    assert "stopped" in STATUSES and "stopped" in PAUSE_REASONS
    assert stop.CHECK_NAMES == ("between-steps", "model-call", "tool", "sub-agents", "signal", "person-keys")
    code = (ROOT / "scout" / "agent.py").read_text() + (ROOT / "scout" / "stop.py").read_text()
    for name in stop.CHECK_NAMES:                              # every check is made somewhere
        assert f'"{name}"' in code.split("CHECKS: tuple")[0] + code.split("CHECK_NAMES =")[1], name
    req = stop.write(Path(os.environ["SCOUT_TASKS_DIR"]) / "x", who="tester", reason="why", run={"pid": 7,
                                                                                               "started": "s"})
    assert stop.parse(json.loads((Path(os.environ["SCOUT_TASKS_DIR"]) / "x" / stop.FILE).read_text())) == req
    assert set(req.for_record()) <= set(stop.FIELD_NAMES)
    with pytest.raises(ValueError, match="'at'"):
        stop.parse({"who": "x", "reason": "y", "at": "soon"})
    with pytest.raises(ValueError, match="'who'"):
        stop.parse({"at": 1.0, "reason": "y"})


# -- `scout stop <id>` -----------------------------------------------------------------------------------------

def _run_json(rec: TaskRecord, **info) -> None:
    rec.dir.mkdir(parents=True, exist_ok=True)
    (rec.dir / liveness.FILE).write_text(json.dumps({"pid": os.getpid(), "started": liveness.own_start(),
                                                     "host": liveness.host(), "command": ["x"],
                                                     "steps_at_start": 0, "written": time.time(), **info}))


def test_stop_refuses_a_task_that_is_not_running_with_its_status(capsys):
    rec = TaskRecord.create("Find the paper.", tor=False)
    rec.status = "done"
    rec.save()
    assert cli.main(["stop", rec.id]) == 1
    err = capsys.readouterr().err
    assert "is not running: finished (status done)" in err
    assert not (rec.dir / stop.FILE).exists()
    assert cli.main(["stop", "no-such-task"]) == 2


def test_stop_refuses_a_run_on_another_host_with_what_to_do_there(capsys):
    rec = TaskRecord.create("Find the paper.", tor=False)
    _run_json(rec, host="elsewhere")
    assert cli.main(["stop", rec.id]) == 1
    err = capsys.readouterr().err
    assert "runs on another host (elsewhere)" in err and f"python -m scout stop {rec.id}" in err
    assert not (rec.dir / stop.FILE).exists()


def _process():
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    wait_for(lambda: liveness.process_start(proc.pid) is not None, what="the child process to start")
    reaper = threading.Thread(target=proc.wait, daemon=True)  # a process that ended is reaped (not a zombie)
    reaper.start()
    return proc, reaper


def test_a_reused_pid_is_never_signalled(capsys):
    proc, _ = _process()
    try:
        rec = TaskRecord.create("Find the paper.", tor=False)
        _run_json(rec, pid=proc.pid, started="Mon Jan  1 00:00:00 2001")      # the pid is another process's now
        assert cli.main(["stop", rec.id, "--grace", "0"]) == 1
        assert "is not running: died" in capsys.readouterr().err
        assert proc.poll() is None                                          # untouched
        assert not (rec.dir / stop.FILE).exists()
    finally:
        proc.kill()


def test_after_the_grace_period_sigterm_goes_to_that_exact_process_and_says_so(capsys):
    proc, reaper = _process()                                   # a "run" that never reads its stop file
    try:
        rec = TaskRecord.create("Find the paper.", tor=False)
        _run_json(rec, pid=proc.pid, started=liveness.process_start(proc.pid))
        assert cli.main(["stop", rec.id, "--grace", str(0.5 * SLOW), "--reason", "enough for today"]) == 0
        out = capsys.readouterr().out
        assert f"sending SIGTERM to pid {proc.pid}" in out and "stopped (after SIGTERM)" in out
        reaper.join(5)
        assert proc.returncode == -signal.SIGTERM
        req = stop.parse(json.loads((rec.dir / stop.FILE).read_text()))
        assert req.reason == "enough for today" and req.run_pid == proc.pid
    finally:
        if proc.poll() is None:
            proc.kill()


def test_scout_stop_ends_a_live_run_cleanly(capsys):
    rec = TaskRecord.create("Find the paper.", tor=False)

    class Waits(FakeLLM):                                       # a long step: until the stop file is there
        def chat(self, role, messages, **kw):
            wait_for(lambda: (rec.dir / stop.FILE).exists(), what="the stop file")
            return super().chat(role, messages, **kw)
    done: list[TaskRecord] = []

    def run():
        with liveness.running(rec.dir):
            done.append(Scout(rec, llm=Waits([[call("finish", report="x")]]), client_factory=mock_client).run())
    t = threading.Thread(target=run, name="scout-test-run")
    t.start()
    try:
        wait_for(lambda: (rec.dir / liveness.FILE).exists(), what="run.json")
        assert cli.main(["stop", rec.id, "--reason", "enough for today"]) == 0
    finally:
        t.join(30)
    out = capsys.readouterr().out
    assert "Asked task" in out and f"Task {rec.id} stopped." in out and "SIGTERM" not in out
    assert f"{rec.id}  stopped (stopped). Continue with" in out
    rec = done[0]
    assert rec.status == "stopped" and rec.state["stopped"]["reason"] == "enough for today"
    assert rec.state["stopped"]["who"].endswith("(scout stop)")
    assert not (rec.dir / liveness.FILE).exists()
