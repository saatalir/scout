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


def test_a_pid_that_belongs_to_another_process_before_scout_stop_starts_is_never_signalled(capsys):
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


def test_a_pid_that_changes_owner_after_the_grace_period_is_never_signalled(monkeypatch):
    proc, _ = _process()
    try:
        rec = TaskRecord.create("Find the paper.", tor=False)
        _run_json(rec, pid=proc.pid, started=liveness.process_start(proc.pid))
        sent: list[tuple[int, int]] = []

        def say(line: str) -> None:                 # the pid goes to another process while the escalation is said
            if "sending SIGTERM" in line:
                monkeypatch.setattr(liveness, "process_start", lambda pid: "Mon Jan  1 00:00:00 2001")
        out = stop.request_stop(rec, grace=0, say=say, sleep=lambda s: None, kill=lambda p, sig: sent.append((p, sig)))
        assert sent == [] and not out.signalled and proc.poll() is None
    finally:
        proc.kill()


def test_sigterm_goes_through_a_handle_on_the_process_so_a_later_owner_of_the_pid_is_never_reached(monkeypatch):
    proc, _ = _process()
    try:
        info = {"pid": proc.pid, "started": liveness.process_start(proc.pid), "host": liveness.host()}
        killed: list = []
        real_kill = os.kill
        monkeypatch.setattr(stop.os, "kill", lambda pid, sig: real_kill(pid, 0) if sig == 0 else killed.append(sig))
        order: list[str] = []
        real_same = stop._same_run
        monkeypatch.setattr(stop, "_same_run", lambda i: order.append("checked") or real_same(i))

        def opener(pid):
            order.append("opened")
            return os.open(os.devnull, os.O_RDONLY)

        def held_process_ended(fd, sig):            # the owner changed after the final check: the handle's process
            order.append("sent")                    # is gone, so the signal reaches nothing
            raise ProcessLookupError
        assert stop.terminate(info, pidfd_open=opener, pidfd_send=held_process_ended) == stop.GONE
        assert order == ["opened", "checked", "sent"] and killed == [] and proc.poll() is None
        assert stop.terminate({**info, "started": None}, pidfd_open=opener) == stop.UNVERIFIED
    finally:
        proc.kill()


@pytest.mark.skipif(not hasattr(os, "pidfd_open"), reason="pidfds are Linux's")
def test_on_linux_sigterm_goes_through_a_pidfd():
    proc, reaper = _process()
    try:
        info = {"pid": proc.pid, "started": liveness.process_start(proc.pid), "host": liveness.host()}
        assert stop.terminate(info) == stop.SENT
        reaper.join(5)
        assert proc.returncode == -signal.SIGTERM
    finally:
        if proc.poll() is None:
            proc.kill()


def test_a_run_whose_start_time_was_not_recorded_is_waited_for_never_signalled_and_never_said_stopped():
    proc, _ = _process()
    try:
        rec = TaskRecord.create("Find the paper.", tor=False)
        _run_json(rec, pid=proc.pid, started=None)
        lines: list[str] = []
        sent: list = []
        out = stop.request_stop(rec, grace=0.3 * SLOW, say=lines.append, kill=lambda *a: sent.append(a))
        assert not out.stopped and not out.signalled and sent == [] and proc.poll() is None
        text = " ".join(lines)
        assert "SIGTERM is not available" in text and "cannot be verified" in text and "stopped." not in text
    finally:
        proc.kill()


def test_stopping_a_sub_agent_s_task_is_refused_and_names_its_parent(capsys):
    proc, _ = _process()
    try:
        parent = TaskRecord.create("Survey hydrogen storage.", tor=False)
        child = TaskRecord.create("One part.", tor=False)
        child.state["parent"] = parent.id
        child.save()
        _run_json(child, pid=proc.pid, started=liveness.process_start(proc.pid))    # the parent's process
        assert cli.main(["stop", child.id, "--grace", "0"]) == 1
        err = capsys.readouterr().err
        assert f"part (a sub-agent) of task {parent.id}" in err and f"python -m scout stop {parent.id}" in err
        assert not (child.dir / stop.FILE).exists() and proc.poll() is None
    finally:
        proc.kill()


def test_a_request_naming_another_run_never_stops_this_one_even_at_the_same_moment(tmp_path):
    folder = tmp_path / "t"
    folder.mkdir()
    same = {"pid": os.getpid(), "started": "Mon Jan  1 00:00:00 2024"}
    w = stop.Watcher(folder, started=1000.0, run={**same, "run_id": "new"})
    stop.write(folder, who="tester", reason="for the run before", run={**same, "run_id": "old"}, at=1000.0)
    assert w.check("between-steps") is None                 # the same process, the same rounded time: another run
    w.clear_stale()
    assert not (folder / stop.FILE).exists()
    stop.write(folder, who="tester", reason="for this run", run={**same, "run_id": "new"}, at=999.0)
    w.clear_stale()                                         # named for this run: kept, whatever its time
    req = stop.Watcher(folder, started=1000.0, run={**same, "run_id": "new"}).check("between-steps")
    assert req is not None and req.reason == "for this run"


def test_a_request_written_while_a_stale_file_is_cleared_is_kept(tmp_path, monkeypatch):
    folder = tmp_path / "t"
    folder.mkdir()
    run = {"pid": os.getpid(), "started": "x", "run_id": "now"}
    stop.write(folder, who="tester", reason="an old one", run={**run, "run_id": "before"})
    w = stop.Watcher(folder, started=time.time(), run=run)
    real_read = stop.read
    writer: list[threading.Thread] = []

    def read_then_a_new_request(f):
        got = real_read(f)
        if not writer:                              # between clear_stale's read and its unlink
            t = threading.Thread(target=stop.write, args=(folder,),
                                 kwargs={"who": "tester", "reason": "the current one", "run": run})
            writer.append(t)
            t.start()
            t.join(0.3 * SLOW)                      # with the lock it waits; without, it replaces the file now
        return got
    monkeypatch.setattr(stop, "read", read_then_a_new_request)
    w.clear_stale()
    writer[0].join(10)
    monkeypatch.setattr(stop, "read", real_read)
    req, _ = stop.read(folder)
    assert req is not None and req.reason == "the current one"


def test_a_stop_between_two_calls_of_a_turn_leaves_no_raw_routine_value_in_the_record(tmp_path, monkeypatch):
    import yaml
    from test_v2_c6_c8 import TYPED, everything_recorded
    from test_v2_c9 import ROUTINE
    monkeypatch.setenv("SCOUT_PLAYBOOKS_DIR", str(tmp_path))
    (tmp_path / "save-notes.yaml").write_text(yaml.safe_dump(ROUTINE))
    script = [[call("desktop_open", url="https://example.org/app"),
               call("run_playbook", playbook="save-notes", params={"file_name": TYPED})],
              [call("finish", report="never reached")]]
    s, _, _ = scout(script, [Desk(NEW, NAME, SAVE)])
    made = s.desktop_factory

    def stops_when_started(name):                    # the stop arrives while the turn's first call runs
        d = made(name)
        start = d.start
        d.start = lambda url: (stop.write(s.rec.dir, who="tester", reason="enough for today"), start(url))[1]
        return d
    s.desktop_factory = stops_when_started
    rec = s.run()
    _stopped_ok(rec)
    assert TYPED not in (rec.dir / "task.json").read_text() and TYPED not in everything_recorded(rec)
    [turn] = [m for m in rec.messages if m.get("role") == "assistant" and len(m.get("tool_calls") or []) == 2]
    assert json.loads(turn["tool_calls"][1]["function"]["arguments"])["params"] == {"file_name": "(21 chars)"}


def test_a_desktop_that_comes_up_after_the_run_stopped_waiting_for_it_is_removed(monkeypatch):
    monkeypatch.setattr(stop, "STOP_WAIT_SECONDS", 0.2)
    release = threading.Event()
    script = [[call("desktop_open", url="https://example.org/app")], [call("finish", report="never reached")]]
    s, _, _ = scout(script, [Desk(NEW, NAME, SAVE)])
    made = s.desktop_factory
    started: list = []

    def blocks_in_start(name):                       # the stop comes while the desktop starts, and outlasts the wait
        d = made(name)
        start = d.start

        def slow(url):
            stop.write(s.rec.dir, who="tester", reason="enough for today")
            started.append(d)
            release.wait(30)
            return start(url)
        d.start = slow
        return d
    s.desktop_factory = blocks_in_start
    rec = s.run()
    _stopped_ok(rec)
    assert not started[0].stopped                    # still starting when the task was saved stopped
    release.set()                                    # the worker comes back with a desktop
    wait_for(lambda: started[0].stopped, what="the late desktop to be removed")
    assert s._desktop is None and s._computer is None
    assert TaskRecord.load(rec.id).status == "stopped" and "desktop" not in TaskRecord.load(rec.id).state


def test_a_call_still_queued_when_the_run_stops_never_starts(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from scout import resilience
    pool = ThreadPoolExecutor(max_workers=1)
    monkeypatch.setattr(resilience, "_POOL", pool)
    busy, ran = threading.Event(), []
    pool.submit(busy.wait, 30)                       # the only worker is busy: the next call queues
    with pytest.raises(resilience.StopWaiting, match="never ran"):
        resilience.run_watched(lambda: ran.append(1), (), None, poll=0.01, stopped=lambda: True, linger=5)
    with pytest.raises(resilience.DeadlineExceeded):
        resilience.run_with_time_limit(lambda: ran.append(2), 0.05)
    busy.set()
    pool.shutdown(wait=True)
    assert ran == []


def test_sigterm_during_the_fan_out_stops_every_active_part():
    if threading.current_thread() is not threading.main_thread():
        pytest.skip("signals reach the main thread only")
    llm = Parts({"Survey": [[call("research_subtasks", subtasks=[Q1, Q2])], [call("finish", report="x")]],
                 Q1: ["HANG"], Q2: ["HANG"]})
    parent = TaskRecord.create("Survey hydrogen storage.", tor=False)
    both = threading.Event()

    def sigterm_when_both_run():
        wait_for(lambda: len(llm.started) == 3, what="both parts to start")
        both.set()
        os.kill(os.getpid(), signal.SIGTERM)
    threading.Thread(target=sigterm_when_both_run, daemon=True).start()
    with stop.terminate_as_stop(parent.dir):
        rec = Scout(parent, llm=llm, client_factory=mock, sub_stall_seconds=600,
                    model_policy=RetryPolicy(attempts=2, base=0, sleep=lambda s: None)).run()
    assert both.is_set()
    assert rec.status == "stopped" and rec.state["stopped"]["where"] == "signal"
    children = [TaskRecord.load(i) for i in TaskRecord.list_ids() if i != parent.id]
    assert len(children) == 2
    for child in children:
        assert child.status == "stopped" and child.state["stopped"]["parent"] == parent.id
        assert not (child.dir / liveness.FILE).exists()
    wake_abandoned_parts(llm)
    assert all(TaskRecord.load(c.id).status == "stopped" for c in children)


def test_sigterm_while_a_kept_desktop_is_found_again_closes_it_and_records_the_stop():
    if threading.current_thread() is not threading.main_thread():
        pytest.skip("signals reach the main thread only")
    from test_v2_c6_c8 import FAST, _client
    from scout.approvals import ApprovalPolicy
    s, _, _ = scout([[call("desktop_open", url="https://example.org/app")],
                     [call("hand_to_human", reason="Sign in on the desktop's app")]], [Desk(NEW)])
    rec = s.run()
    assert rec.status == "needs_human" and rec.state["desktop"]["kept_for"]
    barrier = threading.Event()

    class Killed(FakeDesktop):
        def adopt_kept(self, kept):                 # SIGTERM arrives while the kept desktop is being found again
            super().adopt_kept(kept)
            os.kill(os.getpid(), signal.SIGTERM)
            barrier.wait(5)                          # the signal interrupts this wait
    FakeDesktop.made = []
    s2 = Scout(TaskRecord.load(rec.id), llm=Model([[call("finish", report="never reached")]]), client_factory=_client,
               ask_approval=lambda x: True, approvals=ApprovalPolicy("auto"), verify=False,
               model_policy=RetryPolicy(attempts=2, base=0, sleep=lambda s: None),
               desktop_factory=lambda name: Killed(name, Desk(NEW)), computer_backend=lambda d: d.backend,
               computer_options=FAST)
    t0 = time.monotonic()
    with liveness.running(rec.dir), stop.terminate_as_stop(rec.dir):
        out = s2.run()
    assert time.monotonic() - t0 < 4 and not barrier.is_set()
    assert out.status == "stopped" and out.state["stopped"]["where"] == "signal"
    assert FakeDesktop.made[0].stopped                       # the kept desktop is removed: a stop closes it too
    on_disk = TaskRecord.load(rec.id)
    assert on_disk.status == "stopped" and not (rec.dir / liveness.FILE).exists()
