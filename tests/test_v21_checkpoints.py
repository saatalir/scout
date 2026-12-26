"""Interruption and retry boundaries in a V2.1 action batch."""

from __future__ import annotations

import json

import pytest

from scout import campaign, deferred
from scout.agent import Scout
from scout.subtasks import Part
from scout.task import TaskRecord
from test_phase1 import FakeLLM, call, mock_client


def filing(n):
    return call("save_to_library", title=f"Example {n}", doi=f"10.1234/eg.{n}", kind="paper", source="crossref")


@pytest.mark.parametrize("session", [False, True])
def test_closing_turn_cannot_lose_a_batch(session):
    rec = TaskRecord.create("Catalog", tor=False)
    if session:
        campaign.configure(rec.state, minutes=5, max_sessions=3)
    batch = [filing(1), filing(2)]
    observed = []

    class Capture(FakeLLM):
        def chat(self, role, messages, **kw):
            if self.seen:
                observed.append(TaskRecord.load(rec.id))
            return super().chat(role, messages, **kw)

    notes = [call("session_notes", notes="Progress"), call("session_notes", notes="ignored second note")]
    llm = Capture([batch, notes if session else "Report"])
    Scout(rec, llm=llm, client_factory=mock_client, max_steps=1, session_minutes=5 if session else None,
          verify=False).run()
    first = observed[0]
    assert [c["doi"] for c in deferred.entries(first.state)] == ["10.1234/eg.2"]
    assert [m["tool_call_id"] for m in first.messages if m["role"] == "tool"] == [x.id for x in batch]
    if session:
        msgs = TaskRecord.load(rec.id).messages
        assert [m["tool_call_id"] for m in msgs if m["role"] == "tool"] == [x.id for x in batch + notes]
        assert "ignored second note" not in json.dumps(msgs)


def test_failed_attempt_carries_candidates_into_retry(monkeypatch):
    parent = TaskRecord.create("Survey", routes=["tor"])
    parent.approvals = "deny"
    scout = Scout(parent, llm=FakeLLM([]), client_factory=mock_client)
    attempts = []

    def attempt(sub):
        child = sub.rec
        attempts.append(child.id)
        assert TaskRecord.load(child.id).approvals == "deny"
        assert child.routes == ["tor"]
        if len(attempts) == 1:
            deferred.record(child.state, "save_to_library", {"doi": "10.1234/first"})
            child.status = "failed"
        else:
            child.status = "done"
        child.save()
        return child

    monkeypatch.setattr(Scout, "run", attempt)
    part = Part(1, "Source review")
    part.result = scout._run_sub(part)
    assert len(attempts) == 2 and attempts[0] != attempts[1]
    result = scout._merge_part(part)
    assert result["status"] == "done" and result["saved"] == 0
    assert [x["doi"] for x in deferred.entries(parent.state)] == ["10.1234/first"]
