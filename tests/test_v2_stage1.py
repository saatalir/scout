"""Version 2, Stage 1 (docs/V2.md §4): Q1 flags and the startup check, Q2 pause reasons, Q3 liveness,
Q4 logs and scratch. Offline: no network, no model server, no VM."""

from __future__ import annotations

import socket

import httpx
import pytest

import scout.agent
import scout.cli
from scout import startup
from scout.config import Settings
from scout.task import TaskRecord


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("SCOUT_LIBRARY_DIR", str(tmp_path / "library"))
    monkeypatch.setenv("SCOUT_TASKS_DIR", str(tmp_path / "tasks"))


class StubScout:
    """Stands in for the agent in CLI tests: records that it ran and with what."""
    made: list[dict] = []

    def __init__(self, rec, **kw):
        StubScout.made.append({"id": rec.id, "tor": rec.tor, **kw})
        self.rec = rec

    def run(self):
        self.rec.status = "done"
        self.rec.save()
        return self.rec


@pytest.fixture
def stub_scout(monkeypatch):
    StubScout.made = []
    monkeypatch.setattr(scout.agent, "Scout", StubScout)
    return StubScout


def settings(**kw) -> Settings:
    base = dict(strata_base_url="http://model.invalid/v1", strata_api_key="sk-secret-123", strata_model="the-model",
                router="direct", litellm_base_url="http://proxy.invalid/v1", litellm_api_key="sk-proxy-456",
                request_timeout=30.0)
    return Settings(**{**base, **kw})


def models_client(ids: list[str] | None = None, status: int = 200, message: str = "no") -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/models")
        if status != 200:
            return httpx.Response(status, json={"error": {"message": message}})
        return httpx.Response(200, json={"object": "list", "data": [{"id": i, "object": "model"} for i in ids or []]})
    return httpx.Client(transport=httpx.MockTransport(handler))


def closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]           # closed again when the socket is: connecting is refused


# -- Q1: flags on resume -----------------------------------------------------------------------------------

def paused_task(tor: bool = False, approvals: str | None = "ask") -> TaskRecord:
    rec = TaskRecord.create("find hydrogen papers", tor=tor)
    rec.status, rec.approvals = "paused", approvals
    rec.save()
    return rec


def test_resume_with_matching_flags_runs_with_a_note(stub_scout, capsys):
    rec = paused_task(tor=False, approvals="ask")
    assert scout.cli.main(["resume", rec.id, "--no-tor", "--approvals", "ask"]) == 0
    out = capsys.readouterr().out
    assert "--no-tor ignored" in out and "Tor off" in out
    assert "--approvals ask ignored" in out
    assert len(stub_scout.made) == 1 and stub_scout.made[0]["approvals"].mode == "ask"


def test_resume_with_a_conflicting_tor_flag_exits_before_anything(stub_scout, capsys):
    rec = paused_task(tor=False)
    before = (rec.dir / "task.json").read_bytes()
    assert scout.cli.main(["resume", rec.id, "--tor"]) == 2
    err = capsys.readouterr().err
    assert "--tor conflicts" in err and "Tor off" in err
    assert stub_scout.made == []
    assert (rec.dir / "task.json").read_bytes() == before          # nothing written


def test_resume_with_a_conflicting_approvals_flag_exits(stub_scout, capsys):
    rec = paused_task(tor=True, approvals="deny")
    assert scout.cli.main(["resume", rec.id, "--tor", "--approvals", "auto"]) == 2
    err = capsys.readouterr().err
    assert "--approvals auto conflicts" in err and "approvals deny" in err
    assert stub_scout.made == []


def test_resume_uses_the_stored_approval_mode(stub_scout, monkeypatch):
    rec = paused_task(approvals="deny")
    monkeypatch.setenv("SCOUT_APPROVALS", "auto")            # the environment no longer decides for this task
    assert scout.cli.main(["resume", rec.id]) == 0
    assert stub_scout.made[0]["approvals"].mode == "deny"


def test_the_setting_never_changes_a_task_already_started(stub_scout, monkeypatch, capsys):
    """S4 (the user's decision of 2026-12-22): a task's own mode decides on every run; the setting changes nothing
    for it, tighter or looser. (Stage 1 used the stricter of the two.)"""
    rec = paused_task(approvals="auto")
    monkeypatch.setenv("SCOUT_APPROVALS", "deny")           # the user changed the setting after the task started
    assert scout.cli.main(["resume", rec.id]) == 0
    assert stub_scout.made[0]["approvals"].mode == "auto"
    assert "stricter" not in capsys.readouterr().out
    assert TaskRecord.load(rec.id).approvals == "auto"      # the record keeps the task's own mode
    monkeypatch.setenv("SCOUT_APPROVALS", "ask")
    assert scout.cli.main(["resume", rec.id, "--approvals", "auto"]) == 0     # equal to the record: ignored
    assert stub_scout.made[1]["approvals"].mode == "auto"
    rec = paused_task(approvals="deny")
    monkeypatch.setenv("SCOUT_APPROVALS", "auto")           # loosening the setting does not loosen the task either
    assert scout.cli.main(["resume", rec.id]) == 0
    assert stub_scout.made[2]["approvals"].mode == "deny"


def test_the_stricter_rule_is_gone():
    import scout.approvals
    assert not hasattr(scout.approvals, "stricter")


@pytest.mark.parametrize("extra", [["--session", "bogus"], ["--session", "1h", "--until", "someday"],
                                   ["--session", "1h", "--max-sessions", "0"]])
def test_a_bad_campaign_value_leaves_no_record(stub_scout, extra):
    assert scout.cli.main(["run", "--no-tor", *extra, "q"]) == 2
    assert TaskRecord.list_ids() == [] and stub_scout.made == []


def test_run_stores_the_approval_mode(stub_scout):
    assert scout.cli.main(["run", "--no-tor", "--approvals", "deny", "q"]) == 0
    rec = TaskRecord.load(TaskRecord.list_ids()[-1])
    assert rec.approvals == "deny" and rec.tor is False


def test_old_records_load_and_take_the_flag(stub_scout):
    rec = paused_task(approvals=None)
    raw = (rec.dir / "task.json").read_text().replace('"approvals": null,', "")
    (rec.dir / "task.json").write_text(raw)                  # a record written before the field existed
    assert TaskRecord.load(rec.id).approvals is None
    assert scout.cli.main(["resume", rec.id, "--approvals", "deny"]) == 0
    assert TaskRecord.load(rec.id).approvals == "deny"


# -- Q1: the startup check ---------------------------------------------------------------------------------

def test_check_passes_when_the_model_is_listed():
    assert startup.model_server_problem(settings(), http_client=models_client(["other", "the-model"])) is None
    assert startup.model_server_problem(settings(strata_model="auto"), http_client=models_client(["x"])) is None


def test_a_model_that_is_not_served_is_no_stop_and_an_empty_server_is():
    """V2 N10: a STRATA_MODEL the server does not serve is no longer a problem (the run uses the pick); a server
    that lists nothing still is, with the URL and the fix."""
    assert startup.model_server_problem(settings(), http_client=models_client(["other"])) is None
    a = startup.ask_models(settings(), http_client=models_client(["other"]))
    assert a.kind == "picked" and a.pick.model == "other" and a.pick.rule == "only"
    assert "STRATA_MODEL=other" in a.pick.note()
    p = startup.model_server_problem(settings(), http_client=models_client([]))
    assert "lists no models" in p and "http://model.invalid/v1/models" in p and "STRATA_BASE_URL" in p


def test_check_through_litellm_wants_the_planner_role():
    s = settings(router="litellm")
    assert startup.model_server_problem(s, http_client=models_client(["planner", "browser"])) is None
    p = startup.model_server_problem(s, http_client=models_client(["the-model"]))
    assert "planner" in p and "http://proxy.invalid/v1/models" in p


def test_check_never_prints_the_key():
    p = startup.model_server_problem(settings(), http_client=models_client(status=401))
    assert "STRATA_API_KEY" in p and "sk-secret-123" not in p


@pytest.mark.parametrize("router, key, var", [("direct", "sk-secret-123", "STRATA_API_KEY"),
                                              ("litellm", "sk-proxy-456", "LITELLM_API_KEY")])
def test_check_removes_a_key_the_server_echoes(router, key, var):
    echo = models_client(status=401, message=f"Incorrect API key provided: {key}. Check it.")
    p = startup.model_server_problem(settings(router=router), http_client=echo)
    assert var in p and "Incorrect API key provided" in p          # the cause is still shown
    assert key not in p and "[key removed]" in p


def test_check_names_the_variable_that_could_not_be_read(monkeypatch):
    monkeypatch.setenv("SCOUT_ROUTER", "direct")
    monkeypatch.setenv("SCOUT_REQUEST_TIMEOUT", "soon")
    p = startup.model_server_problem()
    assert "SCOUT_REQUEST_TIMEOUT" in p and "SCOUT_ROUTER" not in p
    monkeypatch.setenv("SCOUT_REQUEST_TIMEOUT", "30")
    monkeypatch.setenv("SCOUT_ROUTER", "sideways")
    assert "Fix SCOUT_ROUTER in .env" in startup.model_server_problem()
    monkeypatch.setenv("SCOUT_ROUTER", "direct")
    monkeypatch.setenv("SCOUT_VISION_COORDS", "sideways")
    assert "Fix SCOUT_VISION_COORDS in .env" in startup.model_server_problem()


def test_check_dead_url_names_the_variable():
    p = startup.model_server_problem(settings(strata_base_url=f"http://127.0.0.1:{closed_port()}/v1"), timeout=5)
    assert "did not answer" in p and "STRATA_BASE_URL" in p


def real_check(monkeypatch, **env):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("SCOUT_ROUTER", "direct")
    monkeypatch.setattr(scout.cli, "startup_check", lambda: startup.model_server_problem(timeout=5))


def test_run_with_a_dead_url_exits_and_leaves_no_record(stub_scout, monkeypatch, capsys):
    real_check(monkeypatch, STRATA_BASE_URL=f"http://127.0.0.1:{closed_port()}/v1", STRATA_MODEL="m")
    assert scout.cli.main(["run", "--no-tor", "find something"]) == 1
    assert "startup check failed" in capsys.readouterr().err
    assert TaskRecord.list_ids() == [] and stub_scout.made == []


def test_run_on_a_server_that_lists_no_model_exits_and_leaves_no_record(stub_scout, monkeypatch, capsys):
    monkeypatch.setattr(scout.cli, "startup_check", lambda: startup.model_server_problem(
        settings(strata_model="wrong"), http_client=models_client([])))
    assert scout.cli.main(["run", "--no-tor", "find something"]) == 1
    assert "lists no models" in capsys.readouterr().err
    assert TaskRecord.list_ids() == []


def test_run_with_a_model_that_is_not_served_starts(stub_scout, monkeypatch):
    """V2 N10: plug and play: another model served is used, the run starts."""
    monkeypatch.setattr(scout.cli, "startup_check", lambda: startup.model_server_problem(
        settings(strata_model="wrong"), http_client=models_client(["the-model"])))
    assert scout.cli.main(["run", "--no-tor", "find something"]) == 0
    assert len(TaskRecord.list_ids()) == 1


@pytest.mark.parametrize("extra", [[], ["--unattended"]])
def test_resume_with_a_failed_check_keeps_the_status(stub_scout, monkeypatch, extra):
    rec = paused_task()
    rec.status = "waiting"
    rec.save()
    before = (rec.dir / "task.json").read_bytes()
    real_check(monkeypatch, STRATA_BASE_URL=f"http://127.0.0.1:{closed_port()}/v1", STRATA_MODEL="m")
    assert scout.cli.main(["resume", rec.id, *extra]) == 1
    assert (rec.dir / "task.json").read_bytes() == before and TaskRecord.load(rec.id).status == "waiting"
    assert stub_scout.made == []


# -- Q2: pause reasons -------------------------------------------------------------------------------------

import openai  # noqa: E402
from contextlib import contextmanager  # noqa: E402

from scout.agent import Scout  # noqa: E402
from scout.resilience import RetryPolicy  # noqa: E402
from test_agent_resilience import Fake  # noqa: E402
from test_phase1 import call, mock_client  # noqa: E402


def timeout_error() -> Exception:
    return openai.APITimeoutError(request=httpx.Request("POST", "http://model.invalid/v1/chat/completions"))


def agent(script, *, sleeps=None, **kw):
    sleeps = sleeps if sleeps is not None else []
    policy = RetryPolicy(attempts=kw.pop("attempts", 2), base=0, cap=0, max_elapsed=600, sleep=sleeps.append)
    llm = Fake(script)
    rec = kw.pop("rec", None) or TaskRecord.create("Find papers on hydrogen.", tor=False)
    return Scout(rec, llm=llm, client_factory=mock_client, model_policy=policy, **kw), llm


FINISH = [call("finish", report="Nothing to report.")]


def test_a_timed_out_turn_is_retried_in_place_with_growing_waits():
    notes, sleeps = [], []
    s, llm = agent([timeout_error()] * 2 + [FINISH], sleeps=sleeps, notify=notes.append)
    rec = s.run()
    assert rec.status == "done" and rec.pause_reason is None
    assert sleeps == [30, 60] and len(llm.calls) == 3           # the waits grow; no other retry is added
    assert any("timed out" in n and "retry 1 of 3" in n for n in notes)


@pytest.mark.parametrize("attempts", [2, 12])
def test_a_model_that_keeps_timing_out_pauses_with_model_timeout(attempts):
    sleeps = []
    s, llm = agent([timeout_error()] * 60, sleeps=sleeps, attempts=attempts)
    rec = s.run()
    assert rec.status == "waiting" and rec.pause_reason == "model-timeout"
    assert sleeps == [30, 60, 120]                              # growing backoff, then pause
    assert len(llm.calls) == 4                                  # 1 + 3 retries: the outage policy does not multiply them
    assert TaskRecord.load(rec.id).pause_reason == "model-timeout"


def test_after_the_deadline_only_a_closing_turn_is_retried_and_only_once():
    from scout.resilience import Deadline
    sleeps = []
    s, llm = agent([timeout_error()] * 10, sleeps=sleeps, task_minutes=1e-6)     # the time box is already used
    rec = s.run()
    assert rec.pause_reason == "wall" and rec.status in ("partial", "failed")
    assert sleeps == [30] and len(llm.calls) == 2               # the closing report: one retry
    now, sleeps = [0.0], []
    s, llm = agent([timeout_error()] * 10, sleeps=sleeps)
    s.deadline = Deadline(60, clock=lambda: now[0])
    chat = llm.chat

    def slow(*a, **kw):
        now[0] += 120                                           # the turn itself runs past the time box
        return chat(*a, **kw)
    llm.chat = slow
    rec = s.run()
    assert (rec.status, rec.pause_reason) == ("waiting", "model-timeout")
    assert sleeps == [] and len(llm.calls) == 1                 # a research turn past the time box: not retried


def test_an_unreachable_model_pauses_with_model_timeout():
    err = openai.APIConnectionError(request=httpx.Request("POST", "http://model.invalid/v1"))
    rec = agent([err] * 5)[0].run()
    assert rec.status == "waiting" and rec.pause_reason == "model-timeout"


def test_an_engine_with_no_model_loaded_409_pauses_with_model_timeout_and_never_crashes():
    """The live OpenAlex run of 2026-12-24: the gateway's lease on the model ran out and every call answered 409."""
    resp = httpx.Response(409, request=httpx.Request("POST", "http://model.invalid/v1/chat/completions"))
    err = openai.ConflictError("Error code: 409", response=resp, body=None)
    rec = agent([err] * 50)[0].run()
    assert rec.status == "waiting" and rec.pause_reason == "model-timeout" and "resume" in rec.report
    from scout import agent as ag
    from scout.resilience import is_transient
    assert ag._outage(err) and not is_transient(err)          # an outage for the model only, not for websites


def test_handoff_step_cap_and_wall_are_written():
    rec = agent([[call("hand_to_human", reason="A sign-in is needed.")]])[0].run()
    assert (rec.status, rec.pause_reason) == ("needs_human", "handoff")
    rec = agent([[call("search_papers", query="h2", source="crossref")], FINISH], max_steps=1)[0].run()
    assert rec.pause_reason == "step-cap" and rec.status in ("partial", "failed")
    rec = agent([FINISH, FINISH], task_minutes=1e-6)[0].run()
    assert rec.pause_reason == "wall" and rec.status in ("partial", "failed")


def test_session_end_is_written():
    rec = agent([[call("search_papers", query="h2", source="crossref")],
                 [call("session_notes", notes="Searched once.")]], max_steps=1, session_minutes=30)[0].run()
    assert (rec.status, rec.pause_reason) == ("paused", "session-end")


def test_an_interrupt_at_the_approval_gate_pauses_with_approval():
    def interrupted(summary):
        raise KeyboardInterrupt
    s, _ = agent([[call("request_approval", action_summary="Submit the form")]], ask_approval=interrupted)
    with pytest.raises(KeyboardInterrupt):
        s.run()
    rec = TaskRecord.load(s.rec.id)
    assert (rec.status, rec.pause_reason) == ("paused", "approval") and rec.pending_approval == "Submit the form"


def test_an_approval_left_pending_is_cleared_when_the_task_runs_again():
    def interrupted(summary):
        raise KeyboardInterrupt
    s, _ = agent([[call("request_approval", action_summary="Submit the form")]], ask_approval=interrupted)
    with pytest.raises(KeyboardInterrupt):
        s.run()
    assert TaskRecord.load(s.rec.id).pending_approval == "Submit the form"
    s2, llm = agent([], rec=TaskRecord.load(s.rec.id))

    def interrupt(*a, **kw):                                    # Ctrl-C later, away from any approval gate
        raise KeyboardInterrupt
    llm.chat = interrupt
    with pytest.raises(KeyboardInterrupt):
        s2.run()
    rec = TaskRecord.load(s.rec.id)
    assert rec.pending_approval is None and rec.pause_reason is None and rec.status == "running"


def test_the_reason_is_cleared_when_the_task_runs_again():
    rec = agent([timeout_error()] * 20)[0].run()
    assert rec.pause_reason == "model-timeout"
    s, llm = agent([FINISH], rec=TaskRecord.load(rec.id))
    seen, chat = [], llm.chat
    llm.chat = lambda *a, **kw: seen.append(TaskRecord.load(rec.id).pause_reason) or chat(*a, **kw)
    rec = s.run()
    assert seen == [None]                                       # on disk, before the first model turn
    assert rec.status == "done" and rec.pause_reason is None


def stored(status: str, reason: str | None) -> TaskRecord:
    rec = TaskRecord.create("find hydrogen papers", tor=False)
    rec.status, rec.pause_reason, rec.approvals = status, reason, "ask"
    rec.save()
    return rec


def test_unattended_resumes_a_model_timeout_but_never_a_handoff(stub_scout, capsys):
    waiting = stored("waiting", "model-timeout")
    assert scout.cli.main(["resume", waiting.id, "--unattended"]) == 0
    assert [m["id"] for m in stub_scout.made] == [waiting.id]
    handed = stored("needs_human", "handoff")
    assert scout.cli.main(["resume", handed.id, "--unattended"]) == 0
    assert [m["id"] for m in stub_scout.made] == [waiting.id]           # not run
    assert "waits for a person" in capsys.readouterr().out
    assert TaskRecord.load(handed.id).status == "needs_human" and "campaign" not in TaskRecord.load(handed.id).state


def campaign_task(status: str = "paused", reason: str | None = "session-end") -> TaskRecord:
    from scout import campaign
    rec = stored(status, reason)
    campaign.configure(rec.state, minutes=30)
    rec.save()
    return rec


def test_a_skipped_unattended_run_writes_nothing(stub_scout, monkeypatch, capsys):
    rec = stored("needs_human", "handoff")
    rec.approvals = None                                        # a record from before the mode was stored
    rec.save()
    before = (rec.dir / "task.json").read_bytes()
    monkeypatch.setattr(scout.cli, "startup_check", lambda: "the model server did not answer")
    assert scout.cli.main(["resume", rec.id, "--unattended", "--rigor", "thorough", "--log",
                           str(rec.dir / "run.log")]) == 0      # skipped before the model server is asked
    assert "waits for a person" in capsys.readouterr().out
    assert (rec.dir / "task.json").read_bytes() == before and not (rec.dir / "run.log").exists()
    assert stub_scout.made == []


def test_an_unattended_campaign_records_why_it_was_skipped(stub_scout, monkeypatch):
    handed = campaign_task("needs_human", "handoff")
    assert scout.cli.main(["resume", handed.id, "--unattended"]) == 0
    after = TaskRecord.load(handed.id)
    assert "waits for a person" in after.state["campaign"]["skipped"][-1]["reason"] and after.status == "needs_human"
    paused = campaign_task()
    monkeypatch.setattr(scout.cli, "startup_check", lambda: "the model server did not answer")
    assert scout.cli.main(["resume", paused.id, "--unattended"]) == 1
    after = TaskRecord.load(paused.id)
    assert after.status == "paused" and after.pause_reason == "session-end"
    assert "startup check failed" in after.state["campaign"]["skipped"][-1]["reason"]
    assert stub_scout.made == []


def test_show_prints_the_reason(capsys):
    rec = stored("waiting", "model-timeout")
    assert scout.cli.main(["show", rec.id]) == 0
    assert "waiting (pause reason: model-timeout)" in capsys.readouterr().out


# -- Q3: liveness ------------------------------------------------------------------------------------------

import json  # noqa: E402
import os  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402

from scout import liveness  # noqa: E402


def running_task(steps: int = 0) -> TaskRecord:
    rec = TaskRecord.create("find hydrogen papers", tor=False)
    rec.approvals = "ask"
    for i in range(steps):
        rec.log("search_papers", {"query": f"q{i}"}, True, "ok")
    rec.status = "running"
    rec.save()
    return rec


def dead_pid() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def put_run(rec: TaskRecord, **changes) -> None:
    info = liveness.write(rec.dir, steps=0)
    info.update(changes)
    (rec.dir / liveness.FILE).write_text(json.dumps(info))


def test_process_start_reads_ps():
    assert liveness.process_start(os.getpid())
    assert liveness.process_start(dead_pid()) is None


def test_a_live_pid_is_live(capsys):
    rec = running_task(steps=1)
    put_run(rec)                                        # this test process: alive, same start time
    assert liveness.classify(rec)[0] == "live"
    assert scout.cli.main(["status", "--live"]) == 0
    assert capsys.readouterr().out.split() == [rec.id]


def test_the_start_time_is_shown_in_local_time_and_compared_as_recorded(monkeypatch):
    """The start is read in UTC (the same text from a shell, cron and launchd); `scout status` showed it as is,
    two hours behind in UTC+2. It is now shown in local time; the comparison still uses the recorded text."""
    import time as _t
    from scout import liveness
    monkeypatch.setenv("TZ", "Europe/Athens")
    _t.tzset()
    try:
        assert liveness.shown_start("Thu Dec 24 16:43:05 2026") == "2026-12-24 18:43:05 EET"
        assert liveness.shown_start("Thu  Dec 24 16:43:05 2026") == "2026-12-24 18:43:05 EET"   # ps pads days
        assert liveness.shown_start("not a time") == "not a time" and liveness.shown_start(None) == "?"
    finally:
        monkeypatch.delenv("TZ")
        _t.tzset()


def test_a_dead_pid_with_steps_died_mid_step(capsys):
    rec = running_task(steps=2)
    put_run(rec, pid=dead_pid())
    assert liveness.classify(rec)[0] == "died mid-step"
    assert scout.cli.main(["status", "--live"]) == 1
    assert scout.cli.main(["status", rec.id]) == 0
    assert "died mid-step" in capsys.readouterr().out


def test_a_reused_pid_is_not_live():
    rec = running_task(steps=1)
    put_run(rec, started="Mon Jan  1 00:00:00 2001")    # our pid, but a process that started at another time
    assert liveness.alive(liveness.read(rec.dir)) is False
    assert liveness.classify(rec)[0] == "died mid-step"


def test_a_record_with_no_steps_died_on_launch():
    rec = running_task(steps=0)
    put_run(rec, pid=dead_pid())
    assert liveness.classify(rec)[0] == "died on launch"
    (rec.dir / liveness.FILE).unlink()                  # an older run that left no run.json
    assert liveness.classify(rec)[0] == "died on launch"


def test_a_resumed_run_that_made_no_new_step_died_on_launch():
    rec = running_task(steps=3)
    put_run(rec, pid=dead_pid(), steps_at_start=3)
    assert liveness.classify(rec)[0] == "died on launch"


def test_another_host_is_unknown_and_named():
    rec = running_task(steps=1)
    put_run(rec, host="elsewhere-test")
    kind, detail = liveness.classify(rec)
    assert kind == "unknown" and "elsewhere-test" in detail
    assert scout.cli.main(["status", rec.id, "--fix"]) == 1          # cannot be checked: not fixed
    assert TaskRecord.load(rec.id).status == "running"


def test_the_start_time_does_not_depend_on_the_time_zone(monkeypatch):
    rec = running_task(steps=1)
    monkeypatch.setattr(liveness, "_own_start", {})
    monkeypatch.setenv("TZ", "UTC")
    put_run(rec)                                        # written by a job whose environment has one zone ...
    monkeypatch.setenv("TZ", "Pacific/Auckland")
    assert liveness.alive(liveness.read(rec.dir)) is True          # ... and read from a shell that has another
    assert liveness.classify(rec)[0] == "live"


@pytest.mark.parametrize("pid", [0, -1, True, "12", None])
def test_a_damaged_pid_is_not_live(pid):
    rec = running_task(steps=1)
    put_run(rec, pid=pid, started=None)
    assert liveness.pid_exists(pid) is False and liveness.process_start(pid) is None
    assert liveness.alive(liveness.read(rec.dir)) is False
    assert liveness.classify(rec)[0] == "died mid-step"


def test_a_damaged_step_count_does_not_break_status(capsys):
    rec = running_task(steps=2)
    put_run(rec, pid=dead_pid(), steps_at_start=None)
    assert liveness.classify(rec)[0] == "died mid-step"
    put_run(rec, pid=dead_pid(), steps_at_start="many")
    assert scout.cli.main(["status", rec.id]) == 0 and scout.cli.main(["list"]) == 0
    assert "died mid-step" in capsys.readouterr().out


def test_a_sub_agent_is_live_while_its_parent_runs_it():
    from test_subagents import Router, client, save
    seen = []

    class Watching(Router):
        def chat(self, role, messages, **kw):
            for tid in TaskRecord.list_ids():
                r = TaskRecord.load(tid)
                if r.state.get("parent") and r.status == "running":
                    seen.append(liveness.classify(r)[0])
            return super().chat(role, messages, **kw)

    router = Watching({
        "Survey hydrogen": [[call("research_subtasks", subtasks=["salt cavern storage sites", "LOHC hydrogen carrier options"])],
                            [call("finish", report="[done] 2 parts")]],
        "salt cavern storage sites\n": [save("Salt cavern storage", "10.1/salt"), [call("finish", report="saved 10.1/salt")]],
        "LOHC hydrogen carrier options\n": [save("LOHC carriers", "10.1/lohc"), [call("finish", report="saved 10.1/lohc")]],
    })
    parent = TaskRecord.create("Survey hydrogen storage: salt caverns, LOHC.", tor=False)
    Scout(parent, llm=router, client_factory=client,
          model_policy=RetryPolicy(attempts=2, base=0, sleep=lambda s: None)).run()
    assert seen and set(seen) == {"live"}               # never "died": status and list do not call a live part dead
    children = [r for r in map(TaskRecord.load, TaskRecord.list_ids()) if r.state.get("parent") == parent.id]
    assert len(children) == 2 and not any((c.dir / liveness.FILE).exists() for c in children)


def test_finished_and_the_listing(capsys):
    done = running_task(steps=1)
    done.status = "done"
    done.save()
    stale = running_task(steps=1)
    assert liveness.classify(done)[0] == "finished"
    assert scout.cli.main(["list"]) == 0
    lines = {line.split()[0]: line for line in capsys.readouterr().out.splitlines()}
    assert "no live process" in lines[stale.id] and "no live process" not in lines[done.id]
    assert scout.cli.main(["status"]) == 0                           # only running tasks or ones with run.json
    out = capsys.readouterr().out
    assert stale.id in out and done.id not in out


def test_fix_corrects_a_stale_record_and_refuses_a_live_one(capsys):
    rec = running_task(steps=2)
    put_run(rec)
    assert scout.cli.main(["status", rec.id, "--fix"]) == 1          # live: refused
    assert TaskRecord.load(rec.id).status == "running"
    put_run(rec, pid=dead_pid())
    rec.pending_approval = "Submit the form"
    rec.save()
    assert scout.cli.main(["status", rec.id, "--fix"]) == 0
    fixed = TaskRecord.load(rec.id)
    assert (fixed.status, fixed.pause_reason) == ("paused", "approval")
    assert "died mid-step" in fixed.state["status_fixes"][-1]["why"]
    assert not (rec.dir / liveness.FILE).exists()
    from scout import trace
    assert any(e["kind"] == "fix" for e in trace.read(rec.dir))


def test_a_run_writes_run_json_and_removes_it(stub_scout, monkeypatch):
    seen = []

    class Watching(StubScout):
        def run(self):
            seen.append(liveness.read(self.rec.dir))
            return super().run()

    monkeypatch.setattr(scout.agent, "Scout", Watching)
    assert scout.cli.main(["run", "--no-tor", "q"]) == 0
    rec = TaskRecord.load(TaskRecord.list_ids()[-1])
    info = seen[0]
    assert info["pid"] == os.getpid() and info["started"] and info["host"] == liveness.host() and info["command"]
    assert not (rec.dir / liveness.FILE).exists()


@pytest.mark.parametrize("exc", [RuntimeError("boom"), KeyboardInterrupt()])
def test_run_json_is_removed_on_an_exception_and_ctrl_c(stub_scout, monkeypatch, exc):
    class Failing(StubScout):
        def run(self):
            assert (self.rec.dir / liveness.FILE).exists()
            raise exc

    monkeypatch.setattr(scout.agent, "Scout", Failing)
    if isinstance(exc, KeyboardInterrupt):
        assert scout.cli.main(["run", "--no-tor", "q"]) == 130
    else:
        with pytest.raises(RuntimeError):
            scout.cli.main(["run", "--no-tor", "q"])
    rec = TaskRecord.load(TaskRecord.list_ids()[-1])
    assert not (rec.dir / liveness.FILE).exists()


def test_resume_refuses_a_live_run(stub_scout, capsys):
    rec = running_task(steps=1)
    put_run(rec)
    assert scout.cli.main(["resume", rec.id]) == 1
    assert scout.cli.main(["resume", rec.id, "--unattended"]) == 0
    assert stub_scout.made == [] and "already running" in capsys.readouterr().out


def test_resume_refuses_a_run_on_another_host(stub_scout, capsys):
    rec = running_task(steps=1)
    put_run(rec, host="elsewhere-test")
    assert scout.cli.main(["resume", rec.id]) == 1
    err = capsys.readouterr().err
    assert "elsewhere-test" in err and "run.json" in err           # which host, and what to do if that run is gone
    assert scout.cli.main(["resume", rec.id, "--unattended"]) == 0
    assert stub_scout.made == [] and "skipped" in capsys.readouterr().out
    assert liveness.read(rec.dir)["host"] == "elsewhere-test"      # the other host's run.json is left alone


# -- Q4: logs and scratch ----------------------------------------------------------------------------------

import tempfile  # noqa: E402
from pathlib import Path  # noqa: E402

from scout.steplog import StepLog  # noqa: E402


def test_a_log_line_is_on_disk_before_the_next_step(monkeypatch, tmp_path):
    log = tmp_path / "logs" / "run.log"
    seen = []

    class Watched(Fake):
        def chat(self, role, messages, **kw):
            seen.append(log.read_text().splitlines() if log.exists() else [])
            return super().chat(role, messages, **kw)

    script = [[call("search_papers", query="hydrogen", source="crossref")],
              [call("search_papers", query="hydrogen storage", source="crossref")], FINISH]

    def scout_factory(rec, **kw):
        kw.pop("ask_approval", None)
        return Scout(rec, llm=Watched(script), client_factory=mock_client,
                     model_policy=RetryPolicy(attempts=1, sleep=lambda s: None), **kw)

    monkeypatch.setattr(scout.agent, "Scout", scout_factory)
    assert scout.cli.main(["run", "--no-tor", "--log", str(log), "find hydrogen papers"]) == 0
    assert [len(s) for s in seen] == [0, 1, 2]                # each model turn sees every earlier step's line
    lines = log.read_text().splitlines()
    assert len(lines) == 3 and "[1] search_papers ok" in lines[0] and "[3] finish ok" in lines[2]
    rec = TaskRecord.load(TaskRecord.list_ids()[-1])
    assert rec.id in lines[0] and "on_step" not in (rec.dir / "task.json").read_text()


def test_resume_appends_to_the_log(monkeypatch, tmp_path):
    log = tmp_path / "run.log"
    log.write_text("earlier\n")
    rec = paused_task()

    def scout_factory(rec, **kw):
        kw.pop("ask_approval", None)
        return Scout(rec, llm=Fake([[call("search_papers", query="hydrogen", source="crossref")], FINISH]),
                     client_factory=mock_client, model_policy=RetryPolicy(attempts=1, sleep=lambda s: None), **kw)

    monkeypatch.setattr(scout.agent, "Scout", scout_factory)
    assert scout.cli.main(["resume", rec.id, "--log", str(log)]) == 0
    lines = log.read_text().splitlines()
    assert lines[0] == "earlier" and len(lines) == 3
    assert "[1] search_papers ok" in lines[1] and "[2] finish ok" in lines[2] and rec.id in lines[1]


def test_the_log_appends_and_never_fails_a_task(tmp_path):
    rec = TaskRecord.create("q", tor=False)
    path = tmp_path / "a.log"
    path.write_text("earlier\n")
    rec.on_step = StepLog(path)
    rec.log("fetch_page", {"url": "https://x.test"}, False, "HTTP 404\nnot found")
    assert path.read_text().splitlines()[1].endswith("-> HTTP 404 not found")

    def broken(r, s):
        raise OSError("disk full")
    rec.on_step = broken
    rec.log("fetch_page", {"url": "https://x.test"}, True, "ok")       # the step is still recorded
    assert len(TaskRecord.load(rec.id).steps) == 2


def test_a_bad_log_path_leaves_no_record(stub_scout, tmp_path):
    (tmp_path / "file").write_text("")
    assert scout.cli.main(["run", "--no-tor", "--log", str(tmp_path / "file" / "x.log"), "q"]) == 2
    assert TaskRecord.list_ids() == []


def test_the_browser_temp_folder_is_set_only_where_its_socket_path_fits(monkeypatch):
    from scout.browser import hosts
    deep = Path("/home/someone/online-scout/tasks/20261216-212950-find-papers-on-hydrogen-1a2b/scratch/"
                "scout-local-test-abcd1234")
    monkeypatch.setattr(sys, "platform", "linux")
    assert hosts.browser_tmpdir_fits(deep) is False     # Chromium would abort: its socket path is over 108 bytes
    assert hosts.browser_tmpdir_fits(Path("/tmp/scout-x-abcd1234")) is True
    monkeypatch.setattr(sys, "platform", "darwin")
    assert hosts.browser_tmpdir_fits(deep) is True      # macOS builds allow the long path


def test_the_record_owns_a_scratch_folder():
    rec = TaskRecord.create("q", tor=False)
    assert rec.scratch == rec.dir / "scratch" and rec.scratch.is_dir()


def test_web_search_gets_the_scratch_folder(monkeypatch):
    import scout.tools.search as search
    opened = []

    class FakeOpen:
        def __init__(self, profile, cfg, **kw):
            opened.append(kw)

        async def __aenter__(self):
            return type("S", (), {"live_view": None})()

        async def __aexit__(self, *exc):
            return False

    async def fake_search_with(session, query, settings, want=None):
        return search.SearchOutcome(query=query, results=[], attempts=[])
    monkeypatch.setattr(search, "open_browser", FakeOpen)
    monkeypatch.setattr(search, "search_with", fake_search_with)
    s, _ = agent([[call("web_search", query="hydrogen")], FINISH])
    s.web_search_fn = None
    rec = s.run()
    assert opened == [{"scratch_dir": rec.dir / "scratch"}]


@pytest.mark.browser                    # its browser task comes from a helper imported under another name
def test_a_browser_task_writes_temporary_files_only_in_its_folder(monkeypatch):
    """A local temporary browser profile and a browser download: every temporary file is inside the task folder."""
    from playwright.async_api._generated import Download
    from test_browser_more import new, scout as browser_scout
    temp_dirs, saved = [], []
    real_mkdtemp, real_save_as = tempfile.mkdtemp, Download.save_as

    def mkdtemp(*a, **kw):
        path = real_mkdtemp(*a, **kw)
        temp_dirs.append(Path(path))
        return path

    async def save_as(self, path):
        saved.append(Path(path))
        return await real_save_as(self, path)

    monkeypatch.setattr(tempfile, "mkdtemp", mkdtemp)
    monkeypatch.setattr(Download, "save_as", save_as)
    rec = new()
    rec = browser_scout(rec, [
        [call("browser_open", url="https://members.test/files")],
        lambda m: [call("browser_download", element_id=__import__("test_browser_tools").eid(m, "Download annual report"),
                        expected_kind="pdf", expected_title="Annual Report 2025")],
        [call("finish", report="[done]")]]).run()
    assert rec.steps[1].ok
    task_dir = rec.dir.resolve()
    assert temp_dirs and all(task_dir in d.resolve().parents for d in temp_dirs)
    assert saved and all(p.parent.resolve() == (rec.dir / "scratch").resolve() for p in saved)
    assert not any((rec.dir / "scratch").iterdir())             # the temporary profile is removed with the browser


# -- Third round (R1-R6): the review of the first-round fixes ---------------------------------------------

import asyncio  # noqa: E402


def timing_out_llm(requests: list):
    """A real LLM whose HTTP transport times out every request and counts them."""
    from openai import OpenAI
    from scout.llm import LLM

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        raise httpx.ReadTimeout("slow model", request=request)
    llm = LLM(settings())
    llm.client.close()
    llm.client = OpenAI(base_url="http://model.invalid/v1", api_key="k", timeout=1, max_retries=1,
                        http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    return llm


def test_the_client_retries_once_unless_the_caller_retries_itself():
    requests = []
    llm = timing_out_llm(requests)
    with pytest.raises(openai.APITimeoutError):
        llm.chat("planner", [{"role": "user", "content": "hi"}])
    chats = lambda: [p for p in requests if p.endswith("/chat/completions")]     # noqa: E731 - not the info GETs
    assert len(chats()) == 2                                    # the client's own retry, for roles nobody else retries
    requests.clear()
    with pytest.raises(openai.APITimeoutError):
        llm.chat("planner", [{"role": "user", "content": "hi"}], max_retries=0)
    assert len(chats()) == 1


def test_a_timed_out_turn_sends_one_request_per_attempt(monkeypatch):
    """R1: through a real LLM, the 30/60/120 s schedule sends 4 requests, not 8."""
    monkeypatch.setattr(openai._base_client.SyncAPIClient, "_sleep_for_retry", lambda *a, **kw: None, raising=False)
    requests, sleeps = [], []
    policy = RetryPolicy(attempts=2, base=0, cap=0, max_elapsed=600, sleep=sleeps.append)
    rec = TaskRecord.create("Find papers on hydrogen.", tor=False)
    rec = Scout(rec, llm=timing_out_llm(requests), client_factory=mock_client, model_policy=policy).run()
    assert (rec.status, rec.pause_reason) == ("waiting", "model-timeout")
    chats = [p for p in requests if p.endswith("/chat/completions")]       # not the budget's one-time info GETs
    assert sleeps == [30, 60, 120] and len(chats) == 4


def test_a_key_that_begins_another_leaves_nothing_of_the_longer_one():
    """R4: the longer key is removed first."""
    s = settings(strata_api_key="sk-abcd", litellm_api_key="sk-abcd-EFGH-tail")
    assert startup._without_keys("got sk-abcd-EFGH-tail and sk-abcd", s) == "got [key removed] and [key removed]"


def test_the_startup_check_closes_its_client(monkeypatch):
    """R3: the client the check makes itself is closed after an answer and after an error."""
    import json as _json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Models(BaseHTTPRequestHandler):
        def do_GET(self):
            body = _json.dumps({"object": "list", "data": [{"id": "the-model", "object": "model"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    server = HTTPServer(("127.0.0.1", 0), Models)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    closed = []
    close = openai.OpenAI.close
    monkeypatch.setattr(openai.OpenAI, "close", lambda self: closed.append(1) or close(self))
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/v1"
        assert startup.model_server_problem(settings(strata_base_url=url), timeout=5) is None
        dead = f"http://127.0.0.1:{closed_port()}/v1"
        assert startup.model_server_problem(settings(strata_base_url=dead), timeout=5) is not None
    finally:
        server.shutdown()
        server.server_close()
    assert len(closed) == 2


class ClosingLog:
    closed: list[str] = []

    def __init__(self, path):
        self.path = path

    def __call__(self, rec, step):
        pass

    def close(self):
        ClosingLog.closed.append(str(self.path))


def test_the_log_is_closed_when_a_run_ends_early(stub_scout, monkeypatch, tmp_path, capsys):
    """R3: a busy lock (attended) and a failed preflight (unattended) end the run after the log was opened."""
    from scout import campaign
    import scout.steplog
    ClosingLog.closed = []
    monkeypatch.setattr(scout.steplog, "StepLog", ClosingLog)
    busy = campaign_task()
    assert campaign.acquire_lock(busy.dir)
    try:
        assert scout.cli.main(["resume", busy.id, "--log", str(tmp_path / "a.log")]) == 1
    finally:
        campaign.release_lock(busy.dir)
    monkeypatch.setattr(campaign, "preflight", lambda rec, **kw: "the browser host did not answer")
    assert scout.cli.main(["resume", campaign_task().id, "--unattended", "--log", str(tmp_path / "b.log")]) == 0
    # A busy campaign session now stops the resume before the log is opened (S6 review F4: the session lock is
    # taken before the hand-off check), so a.log is never opened; b.log was opened and is closed.
    assert ClosingLog.closed == [str(tmp_path / "b.log")] and not (tmp_path / "a.log").exists()
    assert stub_scout.made == []


@pytest.mark.parametrize("fits", [True, False])
def test_a_local_browser_gets_its_temp_folder_only_where_it_fits(monkeypatch, tmp_path, fits):
    """R3: start_local uses browser_tmpdir_fits; the browser is never really started."""
    from scout.browser import hosts
    from scout.browser.config import Host, Profile
    seen = {}

    async def launch(*args, env=None, **kw):
        seen["env"] = env
        raise RuntimeError("not started in this test")
    monkeypatch.setattr(hosts, "local_binary", lambda *a: "chromium")
    monkeypatch.setattr(hosts.asyncio, "create_subprocess_exec", launch)
    monkeypatch.setattr(hosts, "browser_tmpdir_fits", lambda d: fits)
    monkeypatch.delenv("TMPDIR", raising=False)
    profile = Profile("local-test", Host("local", "local"), browser="chromium", stop_on_exit=True)
    with pytest.raises(RuntimeError):
        asyncio.run(hosts.start_local(profile, temp_root=tmp_path / "scratch"))
    tmpdir = seen["env"].get("TMPDIR")
    assert (tmpdir is not None and tmpdir.startswith(str(tmp_path / "scratch"))) if fits else tmpdir is None


def test_unattended_runs_use_the_tasks_own_mode_too(stub_scout, monkeypatch, capsys):
    """S4: unattended or not, the record's mode alone applies (Stage 1: the stricter of record and setting)."""
    rec = stored("paused", None)
    rec.approvals = "auto"
    rec.save()
    monkeypatch.setenv("SCOUT_APPROVALS", "deny")
    assert scout.cli.main(["resume", rec.id, "--unattended"]) == 0
    assert stub_scout.made[0]["approvals"].mode == "auto" and "stricter" not in capsys.readouterr().out
    assert TaskRecord.load(rec.id).approvals == "auto"


def test_a_skipped_unattended_campaign_takes_no_value_from_a_flag(stub_scout, capsys):
    """R2: the flags are taken only when the run starts; a skip note fixes nothing for the task."""
    rec = campaign_task("needs_human", "handoff")
    rec.approvals = None
    rec.save()
    assert scout.cli.main(["resume", rec.id, "--unattended", "--approvals", "auto"]) == 0
    after = TaskRecord.load(rec.id)
    assert after.approvals is None and "waits for a person" in after.state["campaign"]["skipped"][-1]["reason"]
    assert "sets it" not in capsys.readouterr().out and stub_scout.made == []


def test_an_unattended_task_without_a_tor_choice_stays_skipped(stub_scout, capsys):
    rec = stored("paused", None)
    rec.tor = None
    rec.save()
    assert scout.cli.main(["resume", rec.id, "--unattended", "--tor"]) == 0
    assert TaskRecord.load(rec.id).tor is None and stub_scout.made == []
    assert "Tor choice was never made" in capsys.readouterr().out
    assert scout.cli.main(["resume", rec.id, "--tor"]) == 0           # by hand, the flag sets it when the run starts
    assert TaskRecord.load(rec.id).tor is True and "sets it: Tor on" in capsys.readouterr().out


def test_an_approval_left_pending_is_cleared_when_the_campaign_ends_at_session_start():
    """R5: a campaign that ends inside _begin_session still clears pending_approval."""
    from scout import campaign
    rec = TaskRecord.create("Find papers on hydrogen.", tor=False)
    campaign.configure(rec.state, minutes=30, max_sessions=1)
    campaign.start_session(rec.state, files=[], steps=0, minutes=30)
    campaign.end_session(rec.state, files=[], steps=0, ended_by="time", notes="done one")
    rec.status, rec.pause_reason, rec.pending_approval = "paused", "approval", "Submit the form"
    rec.save()
    s, _ = agent([FINISH], rec=TaskRecord.load(rec.id), session_minutes=30)
    out = s.run()
    assert out.state["campaign"].get("ended")
    assert TaskRecord.load(rec.id).pending_approval is None


def test_a_direct_caller_uses_the_records_mode(monkeypatch):
    """R6, S4: Scout(record) without a policy uses the record's mode; a record without one, the setting."""
    monkeypatch.setenv("SCOUT_APPROVALS", "auto")
    rec = TaskRecord.create("q", tor=False)
    rec.approvals = "deny"
    assert Scout(rec, llm=Fake([]), client_factory=mock_client).approvals.mode == "deny"
    rec.approvals = None
    assert Scout(rec, llm=Fake([]), client_factory=mock_client).approvals.mode == "auto"
    monkeypatch.setenv("SCOUT_APPROVALS", "ask")
    rec.approvals = "auto"
    assert Scout(rec, llm=Fake([]), client_factory=mock_client).approvals.mode == "auto"   # Stage 1: ask


def test_a_record_without_a_mode_takes_the_flag_only_when_the_run_starts(stub_scout, monkeypatch, capsys):
    """Q1, S4: the flag is taken when the run starts, and that run uses it (Stage 1: the stricter of it and the
    setting, with a note)."""
    rec = paused_task(approvals=None)
    monkeypatch.setenv("SCOUT_APPROVALS", "deny")
    monkeypatch.setattr(scout.cli, "startup_check", lambda: "the model server did not answer")
    assert scout.cli.main(["resume", rec.id, "--approvals", "auto"]) == 1
    assert "sets it" not in capsys.readouterr().out and TaskRecord.load(rec.id).approvals is None
    monkeypatch.setattr(scout.cli, "startup_check", lambda: None)
    assert scout.cli.main(["resume", rec.id, "--approvals", "auto"]) == 0
    out = capsys.readouterr().out
    assert "sets it: approvals auto" in out and "stricter" not in out
    assert stub_scout.made[0]["approvals"].mode == "auto" and TaskRecord.load(rec.id).approvals == "auto"


def test_an_older_record_without_a_tor_choice_asks_before_anything_is_written(stub_scout, monkeypatch):
    rec = paused_task()
    rec.tor = None
    rec.save()
    before = (rec.dir / "task.json").read_bytes()

    def no_terminal(flag):
        raise SystemExit("SCOUT_TOR=ask: pass --tor or --no-tor (no terminal to ask on).")
    monkeypatch.setattr(scout.cli, "decide_tor", no_terminal)
    with pytest.raises(SystemExit):
        scout.cli.main(["resume", rec.id])
    assert (rec.dir / "task.json").read_bytes() == before and stub_scout.made == []
    monkeypatch.setattr(scout.cli, "decide_tor", lambda flag: True)
    assert scout.cli.main(["resume", rec.id]) == 0
    assert TaskRecord.load(rec.id).tor is True and stub_scout.made[0]["tor"] is True
