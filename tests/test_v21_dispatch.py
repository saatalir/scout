"""Offline checks at dispatch and at the approval gates inside a running tool."""

import json
from types import SimpleNamespace

import pytest

from scout import agent
from scout.approvals import ApprovalPolicy
from scout.resilience import Deadline
from scout.task import TaskRecord
from test_phase1 import call
from test_v21_budgets import assert_tool_adjacency, make_scout, save_call
from test_v2_c6_c8 import Desk, act, el, scout as desktop_scout


def scripted(batch, *, steps=10, ask=None, rec=None):
    rec = rec or TaskRecord.create("Dispatch within budget", tor=False)
    scout, _ = make_scout(rec, [batch, [call("finish", report="[partial]")]], max_steps=steps, ask_approval=ask)
    clock = SimpleNamespace(now=0)
    scout.deadline = Deadline(60, clock=lambda: clock.now)
    return scout, clock


def mock_submits(scout, *actions):
    submitted = []

    def submit(name, args, *, approve):
        for action in actions:
            if not approve(action):
                return {"decision": "denied"}
            submitted.append(action)
        return {"decision": "approved"}

    scout._browser = SimpleNamespace(call=submit, view=None, page=None, close=lambda: None)
    return submitted


@pytest.mark.parametrize("steps,actions,allowed", [
    (1, ["Send"], []),
    (2, ["Send"], ["Send"]),
    (2, ["Send", "Confirm"], ["Send"]),
    (3, ["Send", "Confirm"], ["Send", "Confirm"]),
])
def test_internal_approvals_leave_a_step_for_the_outer_call(steps, actions, allowed):
    asked = []
    batch = [call("click_submit", element_id="e1"), save_call(1)]
    scout, _ = scripted(batch, steps=steps, ask=lambda summary: asked.append(summary) or True)
    submitted = mock_submits(scout, *actions)
    rec = scout.run()
    assert asked == submitted == allowed
    assert [a["action"] for a in rec.state.get("approvals", [])] == allowed
    assert [s.tool for s in rec.steps] == ["request_approval"] * len(allowed) + ["click_submit"]
    assert rec.steps[-1].call_id == batch[0].id
    assert rec.pause_reason == "step-cap" and not rec.files
    replies = assert_tool_adjacency(rec.messages, [c.id for c in batch])
    assert replies[batch[1].id].startswith("NOT RUN:")


def test_auto_approval_with_one_step_left_on_resume_is_refused():
    rec = TaskRecord.create("Resume a submit", tor=False)
    rec.log("browser_read", {}, True, "read")
    scout, _ = scripted([call("click_submit")], steps=2, rec=TaskRecord.load(rec.id))
    scout.approvals = ApprovalPolicy("auto")
    submitted = mock_submits(scout, "Send")
    out = scout.run()
    assert not submitted and not out.state.get("approvals")
    assert [s.tool for s in out.steps] == ["browser_read", "click_submit"]


def test_enough_steps_do_not_override_a_denial():
    scout, _ = scripted([call("click_submit")], steps=2, ask=lambda summary: False)
    submitted = mock_submits(scout, "Send")
    rec = scout.run()
    assert not submitted and not rec.state["approvals"][0]["approved"]
    assert [s.tool for s in rec.steps] == ["request_approval", "click_submit"]


def test_explicit_approval_uses_only_one_step():
    asked = []
    batch = [call("request_approval", action_summary="Send"), call("click_submit")]
    scout, _ = scripted(batch, steps=1, ask=lambda summary: asked.append(summary) or True)
    submitted = mock_submits(scout, "Send")
    rec = scout.run()
    assert asked == ["Send"] and not submitted
    assert [s.tool for s in rec.steps] == ["request_approval"]
    replies = assert_tool_adjacency(rec.messages, [c.id for c in batch])
    assert json.loads(replies[batch[0].id])["decision"] == "approved"
    assert replies[batch[1].id].startswith("NOT RUN:")


@pytest.mark.parametrize("explicit", [False, True])
def test_human_answer_at_deadline_is_audited_but_cannot_authorize_action(explicit):
    def approve(summary):
        clock.now = 60
        return True

    batch = [call("request_approval" if explicit else "click_submit", action_summary="Send"),
             call("click_submit", element_id="e2"), save_call(2)]
    scout, clock = scripted(batch, ask=approve)
    submitted = mock_submits(scout, "Send")
    rec = TaskRecord.load(scout.run().id)
    assert not submitted and rec.pending_approval is None and rec.pause_reason == "wall"
    assert [s.tool for s in rec.steps] == (["request_approval"] if explicit else ["request_approval", "click_submit"])
    decision, = rec.state["approvals"]
    assert decision["approved"] and decision["by"] == "human" and decision["class"]
    replies = assert_tool_adjacency(rec.messages, [c.id for c in batch])
    assert all(replies[c.id].startswith("NOT RUN:") for c in batch[1:])
    assert rec.state["deferred_candidates"]["count"] == 1


def test_desktop_approval_at_deadline_never_posts_input():
    desk = Desk(el(24, "push button", "Buy now", (130, 40, 60, 30)))
    scout, _, _ = desktop_scout([[call("desktop_open", url="https://example.org/app")], act("press #24")], [desk])
    now = [0]
    scout.deadline = Deadline(60, clock=lambda: now[0])

    def approve(summary):
        now[0] = 60
        return True

    scout.ask_approval = approve
    rec = scout.run()
    assert rec.pause_reason == "wall" and not desk.acted
    assert any(d["by"] == "human" and d["approved"] for d in rec.state["approvals"])


@pytest.mark.parametrize("when", ["guard", "worker", "desktop", "subtasks", "cancelled"])
def test_expired_before_dispatch_skips_the_whole_tail(monkeypatch, when):
    first = {"guard": call("request_approval", action_summary="Send"), "worker": save_call(1),
             "desktop": call("computer_act", commands="press enter"), "subtasks": call("research_subtasks"),
             "cancelled": call("download_file", expected_title="Dataset", url="https://example.org/data")}[when]
    batch = [first, save_call(2)]
    scout, clock = scripted(batch)
    ran = []
    scout.call = lambda client, name, args: ran.append(name)
    if when == "guard":
        before = scout._guard_before

        def slow_guard(*args):
            pre = before(*args)
            clock.now = 61
            return pre

        scout._guard_before = slow_guard
        scout._run_tool = lambda *args: pytest.fail("an expired call reached the worker queue")
    elif when == "subtasks":
        run_tool = scout._run_tool

        def delayed(*args):
            clock.now = 60
            return run_tool(*args)

        scout._run_tool = delayed
    else:
        watched = agent.run_watched

        def queued(*args, **kwargs):
            clock.now = 60
            if when == "cancelled":
                raise agent.DeadlineExceeded("step timed out waiting for a worker")
            return watched(*args, **kwargs)

        monkeypatch.setattr(agent, "run_watched", queued)
    rec = TaskRecord.load(scout.run().id)
    assert not ran and not rec.steps and not rec.failures and not rec.state["calls"]
    assert rec.pause_reason == "wall"
    replies = assert_tool_adjacency(rec.messages, [c.id for c in batch])
    assert all(r.startswith("NOT RUN:") for r in replies.values())
    assert rec.state["deferred_candidates"]["count"] == (2 if when in ("worker", "cancelled") else 1)


def test_started_tool_timing_out_at_deadline_is_still_logged():
    batch = [save_call(1), save_call(2)]
    scout, clock = scripted(batch)

    def timeout(*args):
        clock.now = 60
        raise agent.DeadlineExceeded("tool already ran")

    scout.call = timeout
    rec = scout.run()
    assert len(rec.steps) == len(rec.failures) == 1
    assert rec.steps[0].call_id == batch[0].id and rec.pause_reason == "wall"
    assert [i["title"] for i in rec.state["deferred_candidates"]["items"]] == ["Paper 2"]


def test_expiration_reading_the_approval_site_does_not_ask_or_count():
    asked = []
    batch = [call("request_approval", action_summary="Send"), save_call(1)]
    scout, clock = scripted(batch, ask=lambda summary: asked.append(summary) or True)

    def current_url():
        clock.now = 60
        return "https://example.org/"

    scout._browser_page_url = current_url
    rec = TaskRecord.load(scout.run().id)
    assert not asked and not rec.steps and not rec.state["calls"] and rec.pending_approval is None
    replies = assert_tool_adjacency(rec.messages, [c.id for c in batch])
    assert all(r.startswith("NOT RUN:") for r in replies.values())


def test_second_call_expires_in_queue_and_leaves_prior_repeat_count_on_resume(monkeypatch):
    first, second = save_call(1), save_call(1)
    second.id += "-again"
    scout, clock = scripted([first, second])
    watched = agent.run_watched

    def queued(*args, **kwargs):
        if scout.rec.steps:
            clock.now = 60
        return watched(*args, **kwargs)

    monkeypatch.setattr(agent, "run_watched", queued)
    scout.call = lambda *args: {"partial": False}
    rec = TaskRecord.load(scout.run().id)
    assert len(rec.steps) == 1 and not rec.failures
    assert list(rec.state["calls"].values()) == [1]
    replies = assert_tool_adjacency(rec.messages, [first.id, second.id])
    assert replies[second.id].startswith("NOT RUN:")
    assert rec.state["deferred_candidates"]["count"] == 1

    resumed, _ = scripted([save_call(1)], rec=rec)
    out = resumed.run()
    assert len(out.files) == 1 and not out.failures
