"""Approval is not permission to post input after the task or the tool ends."""

from __future__ import annotations

import asyncio
import threading
from contextvars import Context
from types import SimpleNamespace

import pytest

from scout import input_guard, resilience, signin
from scout.approvals import ApprovalPolicy
from scout.browser.agent_tools import BrowserRunner
from scout.browser.page import Element, PageView
from scout.computer.backend import Executor
from scout.computer.loop import ComputerSession
from scout.task import TaskRecord
from test_phase1 import call
from test_v21_dispatch import scripted
from test_v2_c6_c8 import ICON, Desk, Model, act, scout as desktop_scout, tool_results


def browser(scout, on_count):
    """Real browser loop, approval and dispatch, with only the page and its locator faked."""
    runner = scout._browser = BrowserRunner("fake")
    runner.view = PageView("https://example.org", "Form", [Element("e1", "button", "Send")])
    posted = []

    async def count():
        on_count()
        return 1

    async def post(**kwargs):
        posted.append(kwargs)
        raise AssertionError("late input")

    loc = SimpleNamespace(count=count, click=post, select_option=post)
    runner.page = SimpleNamespace(url=runner.view.url, is_closed=lambda: False, locator=lambda selector: loc)
    runner._facts = lambda eid: {}
    return runner, posted


browser.starts_no_browser = True


@pytest.mark.parametrize("name,mode", [
    ("click_submit", "ask"), ("click_submit", "auto"), ("browser_download", "auto"),
    ("browser_click", "auto"), ("browser_select", "auto"),
])
def test_locator_wait_consumes_wall_budget(name, mode):
    action = call(name, element_id="e1", option="Express")
    scout, clock = scripted([action], ask=lambda summary: True)
    scout.approvals = ApprovalPolicy(mode)
    runner, posted = browser(scout, lambda: setattr(clock, "now", 60))
    if name != "click_submit":  # even in auto mode payment controls need the person
        runner.view.elements[0].name = "Payment"
    rec = TaskRecord.load(scout.run().id)
    assert rec.pause_reason == "wall" and not posted
    assert not runner.actions and not runner.accept_confirms
    decision, = rec.state["approvals"]
    assert decision["approved"] and decision["by"] == ("auto" if name == "click_submit" and mode == "auto" else "human")
    reply, = tool_results(rec)
    assert "budget" in reply["error"] and "denied" not in str(reply)


@pytest.mark.parametrize("answer", [True, False])
def test_late_answer_on_resume_is_not_confused_with_execution(answer):
    def ask(summary):
        clock.now = 60
        return answer

    prior = TaskRecord.create("Submit the form", tor=False)
    prior.log("browser_read", {}, True, "read")
    scout, clock = scripted([call("click_submit", element_id="e1")], ask=ask, rec=TaskRecord.load(prior.id))
    runner, posted = browser(scout, lambda: pytest.fail("the action should never start"))
    rec = TaskRecord.load(scout.run().id)
    assert not posted and not runner.actions and rec.pending_approval is None
    decision, = rec.state["approvals"]
    assert decision["by"] == "human" and decision["approved"] is answer
    reply, = tool_results(rec)
    if answer:
        assert "budget" in reply["error"] and "did not approve" not in str(reply)
        assert not rec.denial_hints
    else:
        assert reply["decision"] == "denied" and rec.denial_hints


@pytest.mark.parametrize("cause", ["stop", "tool"])
def test_stop_or_tool_timeout_on_browser_loop(cause, monkeypatch):
    scout, _ = scripted([], ask=lambda summary: True)
    scout.stop = threading.Event()
    expired = threading.Event()
    monkeypatch.setattr(resilience, "tool_remaining", lambda: 0 if expired.is_set() else 60)
    runner, posted = browser(scout, scout.stop.set if cause == "stop" else expired.set)
    try:
        out = scout.call(None, "click_submit", {"element_id": "e1"})
        assert not posted and cause in out["error"].lower()
        assert scout.rec.state["approvals"][0]["approved"]
    finally:
        runner.close()


@pytest.mark.parametrize("mode,command", [("ask", "press #40"), ("auto", "click 250 400")])
def test_desktop_screen_recheck_cannot_outlive_task(monkeypatch, mode, command):
    desk = Desk(ICON)
    script = [[call("desktop_open", url="https://example.org")], act(command)]
    model = Model(script, extractor=lambda messages: '{"risk": "irreversible"}')
    clock = SimpleNamespace(now=0)
    agent, _, asked = desktop_scout([], [desk], mode=mode, model=model)
    agent.deadline = resilience.Deadline(60, clock=lambda: clock.now)
    check = ComputerSession._check_screen
    checks = []

    def delayed(session, situation):
        result = check(session, situation)
        checks.append(result)
        if len(checks) == 2:
            clock.now = 60
        return result

    monkeypatch.setattr(ComputerSession, "_check_screen", delayed)
    rec = TaskRecord.load(agent.run().id)
    assert len(checks) == 2 and rec.pause_reason == "wall"
    assert not desk.acted and not desk.posted
    decision, = rec.state["approvals"]
    assert decision["approved"] and decision["by"] == ("human" if mode == "ask" else "auto")
    assert bool(asked) == (mode == "ask")
    assert "budget" in tool_results(rec)[1]["lines"][0]


def test_desktop_final_element_read_preserves_cleanup(monkeypatch):
    desk = Desk(ICON)
    script = [[call("desktop_open", url="https://example.org")], act("hold shift", "press #40", "press enter")]
    agent, _, _ = desktop_scout(script, [desk], mode="ask")
    now = [0]
    agent.deadline = resilience.Deadline(60, clock=lambda: now[0])
    current = Executor._current

    def delayed(executor):
        table = current(executor)
        now[0] = 60
        return table

    monkeypatch.setattr(Executor, "_current", delayed)
    rec = agent.run()
    assert rec.pause_reason == "wall" and not desk.acted
    assert desk.state.empty and desk.released == [["shift"]]
    result = tool_results(rec)[1]
    assert "budget" in result["lines"][1] and "skipped" in result["lines"][2]
    assert rec.state["approvals"][-1]["approved"]


@pytest.mark.parametrize("late", [True, False])
def test_confirmation_uses_approved_calls_budget_even_in_listener_context(late):
    scout, clock = scripted([], ask=lambda summary: True)
    runner, _ = browser(scout, lambda: None)
    answered = []

    async def accept():
        answered.append("accepted")

    async def dismiss():
        answered.append("dismissed")

    async def act_with_dialog(eid, action):
        clock.now = 60 if late else 59
        dialog = SimpleNamespace(type="confirm", message="Continue?", accept=accept, dismiss=dismiss)
        await asyncio.create_task(runner._on_dialog(dialog), context=Context())
        return {}

    runner._act = act_with_dialog
    try:
        scout.call(None, "click_submit", {"element_id": "e1"})
        assert answered == ["dismissed" if late else "accepted"]
        assert not runner.accept_confirms
    finally:
        runner.close()


@pytest.mark.parametrize("late", ["fill", "submit"])
def test_sign_in_checks_after_live_work_and_still_clears_fields(late):
    scout, clock = scripted([])
    runner, _ = browser(scout, lambda: None)
    entry = SimpleNamespace(site="example", domains=["example.org"], password="dummy")
    login = signin.SignIn(runner, entry, scout._gate)
    login._facts = lambda target: {}
    field = signin.Field("p", "password", "", (), (0, 0))
    fills = []

    async def fill(text, **kwargs):
        fills.append(text)

    async def evaluate(script):
        if late == "fill":
            clock.now = 60
        return True

    async def checked(*args, **kwargs):
        if fills:
            clock.now = 60
        return SimpleNamespace(evaluate=evaluate, fill=fill), None

    login._checked = checked
    try:
        with input_guard.watching(scout._input_problem), pytest.raises(signin.Stop, match="budget"):
            login._step(signin.Survey(url=runner.page.url), signin.Picked(password=field))
        assert not login.submitted
        assert fills == ([] if late == "fill" else ["dummy", ""])
    finally:
        runner.close()


def test_vision_key_late_yes_reports_budget():
    def ask(summary):
        clock.now = 60
        return True

    scout, clock = scripted([call("vision_key", key="enter")], ask=ask)
    runner, _ = browser(scout, lambda: None)
    keys = []
    runner.screen = lambda: SimpleNamespace(name="screen", shot=lambda: b"", focused=lambda: None,
                                             state=lambda: {}, key=keys.append)
    rec = scout.run()
    reply, = tool_results(rec)
    assert not keys and rec.state["approvals"][0]["approved"]
    assert "budget" in reply["error"] and "did not approve" not in str(reply)


def test_local_accessibility_rechecks_the_clock_after_backend_lookup(monkeypatch):
    from scout.computer.local_x11 import LocalX11Backend
    from test_v2_c11 import local_scout

    now = [0]
    lookup = LocalX11Backend._lookup

    def late(self, element):
        found = lookup(self, element)
        now[0] = 60
        return found

    monkeypatch.setattr(LocalX11Backend, "_lookup", late)
    scout, made, _, _ = local_scout([[call("desktop_open")], act("press #1")], monkeypatch=monkeypatch)
    scout.deadline = resilience.Deadline(60, clock=lambda: now[0])
    rec = scout.run()
    assert now[0] == 60 and rec.pause_reason == "wall"
    assert not made["bus"].log["acted"]
    assert "budget" in str(tool_results(rec)[1])


@pytest.mark.parametrize("late", [True, False])
def test_browser_actionability_wait_is_bounded_and_checked_before_click(late):
    scout, clock = scripted([], ask=lambda summary: True)
    clock.now = 59
    attempts = []

    async def click(*, timeout, trial=False):
        attempts.append((trial, timeout))
        if trial:
            clock.now = 60 if late else 59.5

    with input_guard.watching(scout._input_problem, scout.deadline.remaining):
        if late:
            with pytest.raises(input_guard.Stopped, match="budget"):
                asyncio.run(input_guard.click(SimpleNamespace(click=click)))
            assert attempts == [(True, 1000)]
        else:
            asyncio.run(input_guard.click(SimpleNamespace(click=click)))
            assert attempts == [(True, 1000), (False, 500)]


def test_stop_during_pending_question_save_suppresses_prompt(monkeypatch):
    asked = []
    scout, _ = scripted([], ask=lambda summary: asked.append(summary) or True)
    scout.stop = threading.Event()
    save = scout.rec.save

    def stop_after_saving():
        save()
        if scout.rec.pending_approval:
            scout.stop.set()

    monkeypatch.setattr(scout.rec, "save", stop_after_saving)
    with pytest.raises(input_guard.Stopped, match="stopped"):
        scout._gate("Send")
    assert not asked and scout.rec.pending_approval is None


@pytest.mark.parametrize("resumed", [False, True])
def test_delayed_answer_after_tool_timeout_cannot_overwrite_a_resumed_record(resumed):
    from scout import trace

    waiting, answer, done = threading.Event(), threading.Event(), threading.Event()

    def ask(summary):
        waiting.set()
        assert answer.wait(8)
        return True

    scout, _ = scripted([call("click_submit")], steps=2, ask=ask)
    scout.tool_seconds = 0.25
    posted = []

    def submit(name, args, *, approve):
        try:
            if approve("Send now"):
                posted.append(name)
        finally:
            done.set()

    scout._browser = SimpleNamespace(call=submit, actions=[], view=None, page=None, close=lambda: None)
    try:
        rec = scout.run()
        assert waiting.is_set() and not done.is_set()
        if resumed:
            current = TaskRecord.load(rec.id)
            current.pending_approval = "A later question"
            current.save()
    finally:
        answer.set()
    assert done.wait(5)
    assert not posted
    saved = TaskRecord.load(rec.id)
    assert any(e["kind"] == "late_approval" and e["approved"] for e in trace.read(saved.dir))
    if resumed:
        assert saved.pending_approval == "A later question" and not saved.state.get("approvals")
    else:
        decision, = saved.state["approvals"]
        assert decision["approved"] and decision["late"] and saved.pending_approval is None
