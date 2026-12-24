"""V2 N8: the engine budget. Offline: a fake slow model; the engine's slots are a file in the test's own SCOUT_HOME;
the processes here are ones this test starts and waits for."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import scout.agent
import scout.resilience
import scout.cli
from scout import doctor, engine as engines
from scout.agent import Scout
from scout.resilience import Deadline, RetryPolicy
from scout.task import TaskRecord
from test_phase1 import FakeLLM, call, mock_client
from test_v2_stage1 import StubScout, stored
from timing import SLOW, wait_for

ROOT = Path(__file__).resolve().parents[1]
STARTUP_CHECK = scout.cli.startup_check          # the real one (conftest replaces it in every test)


@pytest.fixture(autouse=True)
def one_slot(monkeypatch):
    monkeypatch.setenv("SCOUT_ENGINE_SLOTS", "1")


class Slow:
    """A fake model that takes `seconds` per call and counts how many calls are in flight at once."""

    def __init__(self, seconds: float = 0.05, script: list | None = None):
        self.seconds, self.script = seconds, list(script or [])
        self.now = self.peak = self.calls = 0
        self.lock = threading.Lock()
        self.order: list[str] = []

    def chat(self, role, messages, **kw):
        with self.lock:
            self.now += 1
            self.calls += 1
            self.peak = max(self.peak, self.now)
        try:
            time.sleep(self.seconds)
            turn = self.next_turn(messages)
            msg = SimpleNamespace(content="", tool_calls=turn)
            return SimpleNamespace(message=msg, text="", tool_calls=list(turn))
        finally:
            with self.lock:
                self.now -= 1

    def next_turn(self, messages):
        with self.lock:
            return self.script.pop(0) if self.script else [call("finish", report="done")]


def shared(e: engines.Engine) -> dict:
    """The engine's shared file as it is now ({} before anything wrote it)."""
    try:
        return json.loads((e.folder / engines.FILE).read_text())
    except FileNotFoundError:
        return {"waiting": [], "holders": [], "runs": [], "queue": []}


def hammer(llm, threads: int, calls: int, run_of=lambda i: f"run-{i}") -> None:
    def work(i: int) -> None:
        wrapped = engines.EngineLLM(llm, run_of(i))
        for _ in range(calls):
            wrapped.chat("planner", [])
    ts = [threading.Thread(target=work, args=(i,)) for i in range(threads)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(60 * SLOW)


# -- the tables and settings ----------------------------------------------------------------------------------------

def test_the_settings_table_is_well_formed_and_a_bad_value_names_its_fix(monkeypatch):
    for s in engines.SETTINGS:
        assert s.name.startswith("SCOUT_ENGINE_") and s.meaning
        s.parse(s.default)
    monkeypatch.setenv("SCOUT_ENGINE_SLOTS", "lots")
    assert "SCOUT_ENGINE_SLOTS" in engines.settings_problem() and "auto" in engines.settings_problem()
    monkeypatch.setenv("SCOUT_ENGINE_SLOTS", "0")
    assert engines.settings_problem()
    monkeypatch.setenv("SCOUT_ENGINE_SLOTS", "auto")
    monkeypatch.setenv("SCOUT_ENGINE_WAIT", "-3")
    assert "SCOUT_ENGINE_WAIT" in engines.settings_problem()


def test_run_refuses_a_bad_engine_setting_before_anything_is_made(monkeypatch, capsys):
    StubScout.made = []
    monkeypatch.setattr(scout.agent, "Scout", StubScout)
    monkeypatch.setenv("SCOUT_ENGINE_QUEUE", "soon")
    assert scout.cli.main(["run", "x", "--no-tor"]) == 2
    assert "SCOUT_ENGINE_QUEUE" in capsys.readouterr().err and TaskRecord.list_ids() == [] and not StubScout.made


def test_the_slots_are_the_setting_else_the_fingerprint_s_else_one(monkeypatch):
    e = engines.Engine()
    monkeypatch.setenv("SCOUT_ENGINE_SLOTS", "auto")
    assert e.slots() == engines.DEFAULT_SLOTS == 1
    e.report_slots(3)
    assert e.slots() == 3 and engines.Engine().slots() == 3          # every process reads the shared file
    monkeypatch.setenv("SCOUT_ENGINE_SLOTS", "2")
    assert e.slots() == 2
    e.report_slots("many")                                            # nothing the fingerprint cannot mean
    monkeypatch.setenv("SCOUT_ENGINE_SLOTS", "")
    assert e.slots() == 3


def test_the_startup_check_reports_the_fingerprint_s_slots(monkeypatch):
    seen = {}
    monkeypatch.setattr(doctor, "startup", lambda: doctor.StartupReport(slots=4))
    import scout.startup as startup
    monkeypatch.setattr(startup, "token_budget", lambda listing=None: SimpleNamespace(problem=None, note="fine"))
    monkeypatch.setattr(engines.Engine, "report_slots", lambda self, n: seen.setdefault("slots", n))
    assert STARTUP_CHECK() is None and seen == {"slots": 4}


def test_the_strata_pin_probe_keeps_the_fingerprint_for_the_startup_report(monkeypatch):
    ctx = doctor.Context()
    ctx.cache["fingerprint"] = {"slots": 2, "model": "m"}
    monkeypatch.setattr(doctor, "PROBES", ())
    assert doctor.startup(ctx).slots == 2


# -- the slots ------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("slots", [1, 2])
def test_no_more_calls_in_flight_than_the_slots(monkeypatch, slots):
    monkeypatch.setenv("SCOUT_ENGINE_SLOTS", str(slots))
    llm = Slow(0.03)
    hammer(llm, threads=5, calls=4)
    assert llm.calls == 20 and llm.peak == slots
    assert engines.engine().in_flight() == 0


CHILD = r"""
import json, sys, time
from types import SimpleNamespace
from scout import engine
out, n = sys.argv[1], int(sys.argv[2])
class Slow:
    def chat(self, role, messages, **kw):
        t0 = time.time(); time.sleep(0.05); t1 = time.time()
        with open(out, "a") as f:
            f.write(json.dumps([t0, t1]) + "\n")
        return SimpleNamespace(message=None)
llm = engine.EngineLLM(Slow(), sys.argv[3])
for _ in range(n):
    llm.chat("planner", [])
"""


def test_runs_in_other_processes_share_the_same_slots(tmp_path):
    out = tmp_path / "calls.jsonl"
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    procs = [subprocess.Popen([sys.executable, "-c", CHILD, str(out), "6", f"proc-{i}"], cwd=ROOT, env=env)
             for i in range(3)]
    for p in procs:
        assert p.wait(60 * SLOW) == 0
    spans = sorted(json.loads(x) for x in out.read_text().splitlines())
    assert len(spans) == 18
    for (a0, a1), (b0, b1) in zip(spans, spans[1:]):
        assert b0 >= a1 - 0.005, (a0, a1, b0, b1)                    # one slot: never two calls at once


def test_two_runs_share_the_slots_fairly_whatever_their_sub_agents():
    llm = Slow(0.01)
    grants: list[str] = []
    real = engines.EngineLLM.chat

    def recording(self, role, messages, *a, **kw):
        with self._engine.slot(self._run):
            grants.append(self._run)
            return self._inner.chat(role, messages, *a, **kw)
    engines.EngineLLM.chat = recording
    try:
        # run A has three parts calling at once, run B one: by arrival, A would get 3 of every 4 slots
        hammer(llm, threads=4, calls=12, run_of=lambda i: "A" if i < 3 else "B")
    finally:
        engines.EngineLLM.chat = real
    window = grants[:24]                                   # while both runs ask
    assert window.count("B") >= 10, window                 # about half, not a quarter


def test_the_run_served_least_recently_goes_first():
    e = engines.engine()
    order: list[str] = []
    release = threading.Event()

    def hold():
        with e.slot("A"):
            release.wait(10)

    def ask(run):
        with e.slot(run):
            order.append(run)

    holder = threading.Thread(target=hold)
    holder.start()
    wait_for(lambda: e.in_flight() == 1, 5 * SLOW)
    waiters = []
    for run in ("A", "A", "B"):                             # B asks last
        t = threading.Thread(target=ask, args=(run,))
        t.start()
        waiters.append(t)
        n = len(waiters)
        wait_for(lambda n=n: len(shared(e)["waiting"]) == n, 5 * SLOW)
    release.set()
    for t in [holder, *waiters]:
        t.join(10 * SLOW)
    assert order == ["B", "A", "A"]                          # A was just served; B never


def test_a_call_inside_a_call_takes_no_second_slot():
    inner = Slow(0.0)

    class Outer:
        def chat(self, role, messages, **kw):
            return wrapped_inner.chat(role, messages)        # e.g. a retry inside the client
    wrapped_inner = engines.EngineLLM(inner, "A")
    done = []
    t = threading.Thread(target=lambda: done.append(engines.EngineLLM(Outer(), "A").chat("planner", [])))
    t.start()
    t.join(5 * SLOW)
    assert done and inner.calls == 1                         # one slot: no deadlock


def test_a_ticket_of_a_process_that_is_gone_is_dropped(tmp_path):
    e = engines.engine()
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    from scout import liveness
    with e._state() as st:
        st["holders"].append({"pid": dead.pid, "started": "Mon Jan  1 00:00:00 2001", "host": liveness.host(),
                              "run": "gone", "id": "x", "seq": 1})
    with e.slot("me", wait=2):
        assert e.in_flight() == 1


def test_a_call_that_waits_too_long_raises_engine_busy_and_leaves_no_ticket():
    e = engines.engine()
    release = threading.Event()
    holder_done = threading.Event()

    def hold():
        with e.slot("other"):
            release.wait(10)
        holder_done.set()
    t = threading.Thread(target=hold)
    t.start()
    wait_for(lambda: e.in_flight() == 1, 5 * SLOW)
    with pytest.raises(engines.EngineBusy, match="SCOUT_ENGINE_WAIT"):
        with e.slot("me", wait=0.2):
            pass
    assert shared(e)["waiting"] == []
    release.set()
    t.join(5 * SLOW)
    assert holder_done.is_set() and e.in_flight() == 0


def test_a_run_that_gets_no_slot_pauses_as_a_model_timeout_never_a_crash(monkeypatch):
    monkeypatch.setenv("SCOUT_ENGINE_WAIT", "1")
    e = engines.engine()
    release = threading.Event()

    def hold():
        with e.slot("another task"):
            release.wait(30)
    t = threading.Thread(target=hold)
    t.start()
    wait_for(lambda: e.in_flight() == 1, 5 * SLOW)
    try:
        rec = TaskRecord.create("find hydrogen papers", tor=False)
        rec = Scout(rec, llm=FakeLLM([[call("finish", report="x")]]), client_factory=mock_client).run()
    finally:
        release.set()
        t.join(5 * SLOW)
    assert rec.status == "waiting" and rec.pause_reason == "model-timeout"
    assert "engine was busy" in rec.report and f"scout resume {rec.id}" in rec.report


# -- the agent ------------------------------------------------------------------------------------------------------

def test_every_model_call_of_a_run_and_its_sub_agents_goes_through_one_engine_client():
    rec = TaskRecord.create("x", tor=False)
    s = Scout(rec, llm=FakeLLM([]), client_factory=mock_client)
    assert isinstance(engines.find(s.llm), engines.EngineLLM) and engines.find(s.llm).inner.__class__ is FakeLLM
    child = TaskRecord.create("part", tor=False)
    child.state["parent"] = rec.id
    sub = Scout(child, llm=s.llm, client_factory=mock_client)
    assert engines.find(sub.llm) is engines.find(s.llm)       # never two slots for one call
    assert engines.find(s.llm)._run == rec.id


class Conversations(Slow):
    """A slow fake model serving a parent and its parts: the script is chosen by how the objective starts."""

    def __init__(self, scripts: dict[str, list]):
        super().__init__(0.02)
        self.scripts = {k: list(v) for k, v in scripts.items()}

    def next_turn(self, messages):
        key = next(k for k in self.scripts if messages[1]["content"].startswith(k))
        with self.lock:
            return self.scripts[key].pop(0) if self.scripts[key] else [call("finish", report="…")]


def test_parts_with_one_slot_finish_and_never_call_at_once():
    from test_subagents import client, save
    router = Conversations({
        "Survey hydrogen": [[call("research_subtasks", subtasks=["salt cavern storage sites",
                                                                  "LOHC hydrogen carrier options"])],
                            [call("finish", report="[done] 2 parts")]],
        "salt cavern storage sites\n": [save("Salt cavern storage", "10.1/salt"), [call("finish", report="ok")]],
        "LOHC hydrogen carrier options\n": [save("LOHC review", "10.1/lohc"), [call("finish", report="ok")]],
    })
    rec = TaskRecord.create("Survey hydrogen storage: salt caverns, LOHC.", tor=False)
    rec = Scout(rec, llm=router, client_factory=client,
                model_policy=RetryPolicy(attempts=2, base=0, sleep=lambda s: None)).run()
    assert rec.status == "done" and len(rec.files) == 2
    assert router.peak == 1


def slow_scout(seconds: float, script: list, **kw):
    rec = TaskRecord.create("find hydrogen papers", tor=False)
    s = Scout(rec, llm=Slow(seconds, script), client_factory=mock_client, **kw)
    s._stretch.reference = 0.01                         # every turn slower than this is time lost to the engine
    return s


SCRIPT = [[call("search_papers", query="hydrogen", source="openalex")]] * 3 + [[call("finish", report="done")]]


def test_a_slow_engine_extends_the_budget_within_the_cap():
    s = slow_scout(0.1, list(SCRIPT), task_minutes=10)
    assert s.deadline.seconds == 600 and s.deadline.cap == 600 * engines.STRETCH_MAX
    rec = s.run()
    assert rec.status == "done"
    assert 600 + 4 * 0.05 < s.deadline.seconds <= s.deadline.cap
    assert rec.state.get("engine_stretched")
    from scout import trace
    events = [e for e in trace.read(rec.dir) if e.get("kind") == "engine"]
    assert events and all(e["added"] <= e["lost"] + 1e-6 for e in events)


def test_the_stretch_never_passes_the_cap():
    s = slow_scout(0.1, list(SCRIPT), task_minutes=10)
    s.deadline.cap = 600.2
    s.run()
    assert s.deadline.seconds == pytest.approx(600.2)


def test_the_person_s_task_minutes_is_the_budget_and_never_stretches():
    s = slow_scout(0.1, list(SCRIPT), task_cap_minutes=20)
    assert s.deadline.seconds == s.deadline.cap == 1200
    s.run()
    assert s.deadline.seconds == 1200


def test_a_campaign_session_s_box_never_stretches():
    s = slow_scout(0.05, list(SCRIPT), session_minutes=30)
    assert s.deadline.seconds == s.deadline.cap == 1800


def test_waiting_for_a_slot_counts_as_time_lost():
    e = engines.engine()
    release = threading.Event()

    def hold():
        with e.slot("another task"):
            release.wait(10)
    t = threading.Thread(target=hold)
    t.start()
    wait_for(lambda: e.in_flight() == 1, 5 * SLOW)
    threading.Timer(0.5, release.set).start()
    s = slow_scout(0.0, [[call("finish", report="done")]], task_minutes=10)
    s._stretch.reference = 1000.0                       # only the wait counts here
    s.run()
    t.join(5 * SLOW)
    assert s.deadline.seconds >= 600 + 0.4


def test_the_deadline_extends_only_within_its_cap():
    d = Deadline(100)
    assert d.extend(50) == 0 and d.seconds == 100       # no cap: never grows
    d.cap = 130
    assert d.extend(20) == 20 and d.extend(20) == 10 and d.seconds == 130 and d.extend(5) == 0


@pytest.mark.parametrize("slots,turn,tool,parts", [
    (1, None, None, 2),          # nothing measured yet
    (8, 0.5, None, 2),           # no tool step measured yet
    (1, 60.0, 0.0, 1),           # a slow engine, nothing to do in between: one at a time
    (1, 30.0, 15.0, 2),
    (1, 10.0, 30.0, 4),          # a fast engine and long tools: more parts keep the slot busy
    (2, 30.0, 30.0, 4),
    (1, 5.0, 300.0, engines.SUB_PARALLEL_MAX),
])
def test_the_fan_out_follows_the_measured_turn_latency(slots, turn, tool, parts):
    assert engines.fan_out(slots, turn, tool) == parts


def test_the_agent_s_fan_out_uses_its_own_measurements(monkeypatch):
    s = slow_scout(0.0, [])
    assert s._parallel() == 2
    s._stretch.turn(engines.CallStats(waited=0.0, held=10.0))
    s._stretch.tool(30.0)
    assert s._parallel() == 4
    s._stretch.turn_seconds = [120.0] * 8                 # the engine got slow
    assert s._parallel() == 1


# -- runs: a resume queues ------------------------------------------------------------------------------------------

def test_a_resume_queues_while_the_runs_on_the_engine_use_every_slot():
    e = engines.engine()
    said: list[str] = []
    order: list[str] = []
    a_done = threading.Event()

    def run_a():
        with e.admit("A", queue=False):
            a_done.wait(10)

    def resume(task):
        with e.admit(task, queue=True, say=said.append):
            order.append(task)

    ta = threading.Thread(target=run_a)
    ta.start()
    wait_for(lambda: any(x.get("task") == "A" for x in shared(e)["runs"]),
             5 * SLOW)
    tb = threading.Thread(target=resume, args=("B",))
    tb.start()
    wait_for(lambda: any("queued for the engine" in x for x in said), 5 * SLOW)
    tc = threading.Thread(target=resume, args=("C",))
    tc.start()
    wait_for(lambda: len(shared(e)["queue"]) == 2, 5 * SLOW)
    assert order == []
    a_done.set()
    for t in (ta, tb, tc):
        t.join(10 * SLOW)
    assert order == ["B", "C"]                               # in turn
    assert shared(e)["runs"] == []


def test_a_new_run_is_never_queued_and_a_queue_wait_has_a_limit():
    e = engines.engine()
    with e.admit("A", queue=False):
        with e.admit("B", queue=False):                     # `run`: the person started it now
            with pytest.raises(engines.EngineBusy, match="SCOUT_ENGINE_QUEUE"):
                with e.admit("C", queue=True, wait=0.2):
                    pass
    assert shared(e)["queue"] == []


def test_the_cli_queues_a_resume_and_skips_it_unattended_when_the_engine_stays_busy(monkeypatch, capsys):
    StubScout.made = []
    monkeypatch.setattr(scout.agent, "Scout", StubScout)
    monkeypatch.setenv("SCOUT_ENGINE_QUEUE", "0")
    rec = stored("waiting", "model-timeout")
    with engines.engine().admit("someone else's task", queue=False):
        assert scout.cli.main(["resume", rec.id, "--unattended"]) == 0
        assert "engine stayed busy" in capsys.readouterr().out and not StubScout.made
        assert scout.cli.main(["resume", rec.id]) == 1
        assert "SCOUT_ENGINE_QUEUE" in capsys.readouterr().err
        assert scout.cli.main(["run", "a new task", "--no-tor"]) == 0      # a new run is not queued
    assert TaskRecord.load(rec.id).status == "waiting"
    assert scout.cli.main(["resume", rec.id]) == 0 and StubScout.made[-1]["id"] == rec.id
    assert StubScout.made[-1]["task_cap_minutes"] is None


def test_task_minutes_reaches_the_run_as_its_cap(monkeypatch):
    StubScout.made = []
    monkeypatch.setattr(scout.agent, "Scout", StubScout)
    assert scout.cli.main(["run", "x", "--no-tor", "--task-minutes", "25"]) == 0
    assert StubScout.made[-1]["task_cap_minutes"] == 25
    with pytest.raises(SystemExit):
        scout.cli.main(["run", "x", "--no-tor", "--task-minutes", "0"])


def test_the_report_check_gets_more_time_on_a_slow_engine(monkeypatch):
    """Live, G4 on 2026-12-24: on a model whose planner turns took twice the reference, a thorough report over 46
    items ran past the fixed 900 s check and was never verified (no findings table). The limit now stretches with
    the run's measured turn latency, as the task's own budget does, within STRETCH_MAX."""
    s = Scout(TaskRecord.create("x", tor=False), llm=FakeLLM([]), client_factory=mock_client)
    s.rigor = "thorough"
    base = scout.agent.REPORT_CHECK_SECONDS["thorough"]
    assert s._report_check_seconds() == base                              # nothing measured yet
    s._stretch.turn_seconds = [engines.REFERENCE_TURN_SECONDS / 2] * 4     # a fast engine: never less
    assert s._report_check_seconds() == base
    s._stretch.turn_seconds = [engines.REFERENCE_TURN_SECONDS * 1.5] * 4
    assert s._report_check_seconds() == pytest.approx(base * 1.5)
    s._stretch.turn_seconds = [engines.REFERENCE_TURN_SECONDS * 10] * 4    # at most STRETCH_MAX
    assert s._report_check_seconds() == pytest.approx(base * engines.STRETCH_MAX)
    seen = []
    real = scout.resilience.wait_for
    monkeypatch.setattr(scout.resilience, "wait_for", lambda fut, seconds: seen.append(seconds) or real(fut, 30))
    monkeypatch.setattr("scout.verify.corroborate_report", lambda *a, **k: SimpleNamespace(
        claims=[], sources=[], unchecked=0, error=None))
    s._check_report("A report.")
    assert seen == [pytest.approx(base * engines.STRETCH_MAX)]


def test_a_report_check_that_ran_out_of_time_is_waited_for_again_never_run_twice(monkeypatch):
    """Live, G4 on 2026-12-24: at thorough the report is checked before the finish (RG3) and again for the
    verification; the second check started from zero while the first still ran. Now it waits for the first."""
    s = Scout(TaskRecord.create("x", tor=False), llm=FakeLLM([]), client_factory=mock_client)
    s.rigor = "thorough"
    release, runs = threading.Event(), []

    def slow(*a, **k):
        runs.append(1)
        release.wait(30)
        return SimpleNamespace(claims=[{"claim": "c"}], sources=[], unchecked=0, error=None)
    monkeypatch.setattr("scout.verify.corroborate_report", slow)
    monkeypatch.setattr(s, "_report_check_seconds", lambda: 0.2)
    first = s._check_report("The report.")
    assert first.error == "DeadlineExceeded" and s._pending_check is not None
    release.set()
    second = s._check_report("The report.")
    assert len(runs) == 1 and not getattr(second, "error", None) and second.claims == [{"claim": "c"}]
    assert s._pending_check is None and s.rec.state["corroboration"]["claims"] == [{"claim": "c"}]
    # another report is checked afresh
    monkeypatch.setattr("scout.verify.corroborate_report", lambda *a, **k: SimpleNamespace(
        claims=[], sources=[], unchecked=0, error=None))
    assert not getattr(s._check_report("Another report."), "error", None)
