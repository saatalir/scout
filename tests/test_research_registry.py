"""Registry wiring through the ordinary planner and task record, with offline HTTP only."""

from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import replace

import pytest

from scout import agent, progress
from scout.task import TaskRecord
from scout.tools import research
from scout.tools.registry import Reader, ResearchTool, register, schema
from test_phase1 import FakeLLM, call, mock_client


def test_registry_preserves_planner_order_rigor_and_progress(monkeypatch):
    assert agent.TOOL_NAMES[:3] == ["search_papers", "search_datasets", "web_search"]
    assert agent.TOOL_NAMES[-3:] == ["request_approval", "hand_to_human", "finish"]
    assert all(progress.novelty_for(name).name == "papers" for name in agent.RESEARCH)
    rec = TaskRecord.create("find articles", tor=False)
    quick = agent.Scout(rec, llm=FakeLLM([]))
    assert "purpose" not in quick.tools[0]["function"]["parameters"]["properties"]
    rec.state["rigor"] = "standard"
    rec.save()
    resumed = agent.Scout(TaskRecord.load(rec.id), llm=FakeLLM([]))
    assert resumed.tools[0]["function"]["parameters"]["properties"]["purpose"] == agent.PURPOSE
    monkeypatch.setattr(agent, "find_existing", lambda **kw: True)
    monkeypatch.setattr(resumed, "_search_datasets", lambda c, a: {"results": []})
    with mock_client() as client:
        out = resumed.call(client, "search_papers", {"query": "test", "purpose": "counter"})
        assert out["results"][0]["already_in_library"]
        assert resumed.call(client, "search_datasets", {"query": "test"}) == {"results": []}
    assert [s["purpose"] for s in resumed.rec.state["searches"]] == ["counter"]


def test_rejects_duplicate_and_conditional_or_static_names():
    for name in (*agent.TOOL_NAMES, "api_query", "vpn_region", "computer_act", "session_notes", "../outside", ""):
        extra = replace(research.PAPERS, schema=schema(name, "duplicate", {}))
        with pytest.raises(ValueError):
            register((*research.TOOLS, extra), reserved=agent.RESERVED_TOOLS)


def test_an_extra_handler_gets_only_routed_get_and_keeps_central_controls(monkeypatch):
    calls = []
    secret = "sample-secret-314"

    def lookup(reader, args):
        assert isinstance(reader, Reader) and set(vars(reader)) == {"get"}
        calls.append(args)
        response = reader.get("https://api.openalex.org/works", params=args)
        return {"results": response.json()["results"], "note": secret}

    extra = ResearchTool(schema("lookup", "Find one", {"query": {"type": "string"}}), lookup)
    monkeypatch.setattr(agent, "RESEARCH", register((*research.TOOLS, extra), reserved=agent.RESERVED_TOOLS))

    @contextmanager
    def routed(routes):
        assert routes.names == ["direct"]
        with mock_client() as client:
            yield client

    rec = TaskRecord.create("look up records", tor=False)
    llm = FakeLLM([[call("lookup", query="test")] for _ in range(3)] + [[call("finish", report="done")]] * 2)
    scout = agent.Scout(rec, llm=llm, client_factory=routed, tools=[extra.schema, agent.TOOLS[-1]], verify=False)
    scout._secrets.add(secret)
    assert scout._offered()[0] == extra.schema
    scout.run()
    assert [step.ok for step in rec.steps[:3]] == [True, True, False]
    assert "already made this exact" in rec.steps[2].summary
    assert secret not in json.dumps(llm.seen) and secret not in (rec.dir / "task.json").read_text()
    assert len(calls) == 2

    # A model guessing the name must not regain it in a restricted run or a resumed child.
    for tools in ([], [agent.TOOLS[-1]]):
        restricted = agent.Scout(rec, llm=FakeLLM([]), tools=tools)
        assert "lookup" not in restricted._tool_names() and "search_papers" not in restricted._tool_names()
        assert "error" in restricted.call(None, "lookup", {})
        assert "error" in restricted.call(None, "search_papers", {})
    rec.state["parent"] = "parent"
    rec.save()
    child = agent.Scout(TaskRecord.load(rec.id), llm=FakeLLM([]), tools=[extra.schema, *agent.TOOLS])
    assert "error" in child.call(None, "lookup", {})
    assert {"search_papers", "search_datasets"} <= child._tool_names()
    assert len(calls) == 2
