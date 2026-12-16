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


def models_client(ids: list[str] | None = None, status: int = 200) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/models")
        if status != 200:
            return httpx.Response(status, json={"error": {"message": "no"}})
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


def test_check_names_a_wrong_model_and_the_fix():
    p = startup.model_server_problem(settings(), http_client=models_client(["other"]))
    assert "STRATA_MODEL='the-model'" in p and "other" in p and ".env" in p
    assert "http://model.invalid/v1/models" in p


def test_check_through_litellm_wants_the_planner_role():
    s = settings(router="litellm")
    assert startup.model_server_problem(s, http_client=models_client(["planner", "browser"])) is None
    p = startup.model_server_problem(s, http_client=models_client(["the-model"]))
    assert "planner" in p and "http://proxy.invalid/v1/models" in p


def test_check_never_prints_the_key():
    p = startup.model_server_problem(settings(), http_client=models_client(status=401))
    assert "STRATA_API_KEY" in p and "sk-secret-123" not in p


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


def test_run_with_a_wrong_model_exits_and_leaves_no_record(stub_scout, monkeypatch, capsys):
    monkeypatch.setattr(scout.cli, "startup_check", lambda: startup.model_server_problem(
        settings(strata_model="wrong"), http_client=models_client(["the-model"])))
    assert scout.cli.main(["run", "--no-tor", "find something"]) == 1
    assert "STRATA_MODEL='wrong'" in capsys.readouterr().err
    assert TaskRecord.list_ids() == []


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
    policy = RetryPolicy(attempts=2, base=0, cap=0, max_elapsed=10, sleep=sleeps.append)
    llm = Fake(script)
    rec = kw.pop("rec", None) or TaskRecord.create("Find papers on hydrogen.", tor=False)
    return Scout(rec, llm=llm, client_factory=mock_client, model_policy=policy, **kw), llm


FINISH = [call("finish", report="Nothing to report.")]


def test_a_timed_out_turn_is_retried_in_place_with_growing_waits():
    notes, sleeps = [], []
    s, llm = agent([timeout_error()] * 2 + [timeout_error()] * 2 + [FINISH], sleeps=sleeps, notify=notes.append)
    rec = s.run()
    assert rec.status == "done" and rec.pause_reason is None
    assert [w for w in sleeps if w] == [30, 60]                 # policy: 2 attempts per try; waits grow
    assert any("timed out" in n and "retry 1 of 3" in n for n in notes)


def test_a_model_that_keeps_timing_out_pauses_with_model_timeout():
    sleeps = []
    s, llm = agent([timeout_error()] * 20, sleeps=sleeps)
    rec = s.run()
    assert rec.status == "waiting" and rec.pause_reason == "model-timeout"
    assert [w for w in sleeps if w] == [30, 60, 120]            # growing backoff, then pause
    assert len(llm.calls) == 8                                  # (1 + 3 retries) x 2 policy attempts
    assert TaskRecord.load(rec.id).pause_reason == "model-timeout"


def test_an_unreachable_model_pauses_with_model_timeout():
    err = openai.APIConnectionError(request=httpx.Request("POST", "http://model.invalid/v1"))
    rec = agent([err] * 5)[0].run()
    assert rec.status == "waiting" and rec.pause_reason == "model-timeout"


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
