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
