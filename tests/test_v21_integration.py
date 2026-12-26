"""Integration boundaries between real task records, team dispatch and the inbox."""
import json
from collections import Counter
from unittest.mock import Mock

import pytest

from scout import agent, cli, liveness, routes
from scout.task import TaskRecord
from test_phase1 import FakeLLM, call, mock_client


@pytest.mark.parametrize("team_mode", [False, True])
def test_resumed_worker_cannot_dispatch_parent_tools(team_mode):
    rec = TaskRecord.create("Worker", routes=["tor"])
    rec.state.update(parent="fixture", team_mode=team_mode)
    rec.approvals = "deny"
    rec.save()
    llm = FakeLLM([
        [call("research_subtasks", subtasks=["One topic", "Second topic"]),
         call("hand_to_human", reason="fixture"), call("request_approval", action_summary="fixture")],
        [call("finish", report="Partial work.")], [call("finish", report="Partial work.")],
    ])
    worker = agent.Scout(TaskRecord.load(rec.id), llm=llm, client_factory=mock_client, verify=False)
    worker._subtasks = Mock(return_value={})
    worker._hand_over = Mock()
    worker._approval = Mock(return_value={})
    out = worker.run()
    for fn in (worker._subtasks, worker._hand_over, worker._approval):
        fn.assert_not_called()
    assert not out.handoffs
    assert [(s.tool, s.ok) for s in out.steps[:3]] == [
        ("research_subtasks", False), ("hand_to_human", False), ("request_approval", False)]


@pytest.mark.parametrize("team_mode", [False, True])
def test_one_slot_cli_fanout_preserves_unfiled_candidates(team_mode, monkeypatch, capsys):
    monkeypatch.setenv("SCOUT_ENGINE_SLOTS", "1")
    monkeypatch.setattr(cli, "startup_check", lambda: None)
    monkeypatch.setattr(routes, "start_check", lambda rec: routes.choose(rec, {"tor": None}))
    turns = Counter()
    offers = {}

    class Planner:
        def chat(self, role, messages, **kw):
            who = messages[1]["content"].split()[0]
            turns[who] += 1
            if turns[who] == 1:
                offers[who] = {tool["function"]["name"] for tool in kw["tools"]}
            if who == "Parent":
                turn = ([call("research_subtasks", subtasks=["One topic", "Two topic"])]
                        if turns[who] == 1 else [call("finish", report="Partial work.")])
            elif turns[who] == 1:
                turn = [call("save_to_library", title=f"Test article {who} {i}", kind="paper",
                             source="crossref", doi=f"10.1234/qa.{who}{i}") for i in range(18)]
            else:
                turn = "Item inventory"
            return FakeLLM([turn]).chat(role, messages, **kw)

    init = agent.Scout.__init__
    planner = Planner()

    def offline(self, *args, **kw):
        kw.update(llm=planner, client_factory=mock_client, verify=False)
        init(self, *args, **kw)

    monkeypatch.setattr(agent.Scout, "__init__", offline)
    flags = ["--team"] if team_mode else []
    assert cli.main(["run", *flags, "--routes", "tor", "--approvals", "deny",
                     "--max-steps", "5", "Parent catalog"]) == 0
    capsys.readouterr()
    records = [TaskRecord.load(id_) for id_ in TaskRecord.list_ids()]
    [parent] = [r for r in records if not r.state.get("parent")]
    children = [r for r in records if r.state.get("parent") == parent.id]
    assert len(parent.steps) == 2 and len(children) == 2
    assert [len(r.steps) for r in children] == [15, 15]
    assert all(r.approvals == "deny" and r.routes == ["tor"] for r in records)
    assert all(("team_work" in offers[k]) == team_mode for k in ("One", "Two"))
    assert "team_work" not in offers["Parent"]
    assert cli.main(["team", parent.id, "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["team_mode"] is team_mode and bool(status["board"]) == team_mode
    assert status["liveness"] == liveness.FINISHED
    assert status["unverified_deferred_candidates"] == 6
    assert cli.main(["library", "manifest", "--task", parent.id, "--json"]) == 0
    manifest = json.loads(capsys.readouterr().out)
    assert len(manifest["items"]) == len(parent.files) == 30
    assert not manifest["issues"]
