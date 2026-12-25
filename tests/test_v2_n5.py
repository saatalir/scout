"""V2 N5: `scout complete <id>`. A task that ended short continues as a new task holding only what is missing (the
targets without an outcome, the open leads), the route log and the denial hints, linked to the old task both ways;
it starts from the outcome difference and never repeats what was filed."""

from __future__ import annotations

import pytest

import scout.agent
import scout.cli
from scout import complete, hints, leads, liveness, targets
from scout.agent import Scout
from scout.task import TaskRecord
from test_phase1 import FakeLLM, call
from test_v2_n6 import GET_DATA, SAVE_ATTENTION, Hosts, mock, run_with_targets


def short_task(tmp_path, hosts=None):
    """A task with three targets that used its two steps: one filed, one an outage, one not tried."""
    rec, _ = run_with_targets(tmp_path, [[SAVE_ATTENTION], [GET_DATA], "out of steps"], hosts, max_steps=2)
    assert rec.status == "partial" and rec.pause_reason == "step-cap"
    hints.record(rec, tool="vision_click", gate="captcha", refused="click the image grid",
                 url="https://shop.example/x")
    rec.state["refusing_hosts"] = {"pub.example": {"count": 2, "why": ["HTTP 403"]}}
    rec.save()
    return TaskRecord.load(rec.id)


def test_the_new_task_holds_only_what_is_missing_linked_both_ways(tmp_path):
    old = short_task(tmp_path)
    new = complete.make(old.id)
    assert [t["id"] for t in new.targets] == ["data", "report"]                 # not the one filed
    assert sorted(ld["reason"] for ld in new.leads) == ["not-tried", "outage"]
    assert all(ld["from_task"] == old.id and ld["from_lead"] for ld in new.leads)
    assert [ld["id"] for ld in new.leads] == ["l1", "l2"]
    assert new.denial_hints and new.denial_hints[0]["from_task"] == old.id      # Q8's carry
    assert new.state["hints_from"] == [old.id]
    assert new.state["refusing_hosts"] == old.state["refusing_hosts"]           # the route log
    assert new.state["completes"] == old.id and TaskRecord.load(old.id).state["completed_by"] == [new.id]
    assert new.tor == old.tor and new.approvals == old.approvals and new.status == "paused"
    missing_part, filed_part = new.objective.split("Already filed by task", 1)
    assert "target data" in missing_part and "target report" in missing_part
    assert "attention" not in missing_part and "Attention Is All You Need" in filed_part


def test_the_new_task_runs_from_the_difference_and_never_repeats_what_was_filed(tmp_path):
    hosts = Hosts()
    old = short_task(tmp_path, hosts)
    new = complete.make(old.id)
    hosts.files_up, hosts.asked = True, []
    llm = FakeLLM([[GET_DATA], [call("save_to_library", url="https://files.example/data.csv", title="Yearly values",
                                     expected_kind="csv")],
                   [call("finish", report="data filed; the report was not found")],
                   [call("finish", report="data filed; the report was not found")]])
    done = Scout(TaskRecord.load(new.id), llm=llm, client_factory=mock(hosts)).run()
    first = str(llm.seen[0])
    assert "This task has a target list" in first and '"id": "data"' in first and '"id": "attention"' not in first
    assert "refused these actions" in first                                    # the hints, before the first turn
    assert not any("arxiv.org" in u for u in hosts.asked)                       # what was filed is not fetched again
    by = {o["target"]: o for o in targets.outcomes(done)}
    assert set(by) == {"data", "report"}
    assert by["data"]["outcome"] == "filed" and by["report"]["outcome"] == "lead"
    carried = [ld for ld in done.leads if ld.get("from_lead")]
    assert next(ld for ld in carried if ld["reason"] == "outage")["status"] == "closed"    # filed: closed


def test_complete_refuses_what_did_not_end_short(tmp_path):
    rec = TaskRecord.create("x", tor=False)
    for status, reason, words in [("done", None, "nothing is missing"), ("waiting", "model-timeout", "resume"),
                                  ("needs_human", "handoff", "handoffs"), ("stopped", "stopped", "resume"),
                                  ("paused", "approval", "resume")]:
        rec.status, rec.pause_reason = status, reason
        rec.save()
        with pytest.raises(complete.CompleteError, match=words):
            complete.make(rec.id)
    rec.status, rec.pause_reason = "partial", "wall"
    rec.save()
    with pytest.raises(complete.CompleteError, match="nothing is known to be missing"):
        complete.make(rec.id)
    with liveness.running(rec.dir):
        with pytest.raises(complete.CompleteError, match="cannot be completed now"):
            complete.make(rec.id)
    assert TaskRecord.list_ids() == [rec.id]                                    # nothing was made


def test_a_task_is_completed_once(tmp_path):
    old = short_task(tmp_path)
    new = complete.make(old.id)
    with pytest.raises(complete.CompleteError, match=f"already completed by task {new.id}"):
        complete.make(old.id)
    assert len(TaskRecord.list_ids()) == 2


def test_without_targets_the_report_s_not_done_parts_are_carried():
    rec = TaskRecord.create("Find three datasets on X", tor=True)
    rec.status, rec.pause_reason = "partial", "wall"
    rec.report = "Checklist:\n- [done] dataset A\n- [not done] dataset B: the site was slow\n- [partial] dataset C"
    rec.save()
    new = complete.make(rec.id)
    assert "[not done] dataset B" in new.objective and "[partial] dataset C" in new.objective
    assert "[done] dataset A" not in new.objective and new.tor is True and not new.targets


def test_the_command_creates_and_runs_the_new_task(tmp_path, monkeypatch, capsys):
    old = short_task(tmp_path)
    ran = []

    class StubScout:
        def __init__(self, rec, **kw):
            ran.append(rec.id)
            self.rec = rec

        def run(self):
            self.rec.status = "done"
            self.rec.save()
            return self.rec
    monkeypatch.setattr(scout.agent, "Scout", StubScout)
    assert scout.cli.main(["complete", old.id]) == 0
    [new_id] = TaskRecord.load(old.id).state["completed_by"]
    assert ran == [new_id] and TaskRecord.load(new_id).status == "done"
    out = capsys.readouterr().out
    assert f"completes task {old.id}" in out
    assert scout.cli.main(["show", new_id]) == 0 and f"completes {old.id}" in capsys.readouterr().out
    assert scout.cli.main(["show", old.id]) == 0 and f"completed by {new_id}" in capsys.readouterr().out
    assert scout.cli.main(["complete", old.id]) == 2                            # once
    assert scout.cli.main(["complete", "no-such-task"]) == 2


def test_create_only_makes_the_record_and_runs_nothing(tmp_path, monkeypatch, capsys):
    old = short_task(tmp_path)
    monkeypatch.setattr(scout.agent, "Scout", lambda *a, **k: pytest.fail("nothing runs"))
    assert scout.cli.main(["complete", old.id, "--create-only"]) == 0
    [new_id] = TaskRecord.load(old.id).state["completed_by"]
    assert f"resume {new_id}" in capsys.readouterr().out and TaskRecord.load(new_id).status == "paused"


def test_the_tables_are_well_formed():
    from scout.task import PAUSE_REASONS
    assert {c.pause_reason for c in complete.COMPLETABLE} <= set(PAUSE_REASONS)
    assert "refusing_hosts" in complete.CARRIED_STATE
    assert leads.reason("not-tried") and not leads.reason("not-tried").automatable


def test_complete_keeps_the_tasks_routes_in_order_and_their_verdicts():
    # The orchestrator's link between N1 and N5 (2026-12-23): the new task gets the old one's routes, never only its
    # Tor choice (tor,direct must not become tor alone), and the verdicts it learnt (they expire on their own).
    from scout import complete as cmp
    from scout import leads as ledger
    old = TaskRecord.create("Find the dataset", routes=["tor", "direct"])
    old.route_verdicts = [{"host": "example.org", "route": "tor", "ok": False, "evidence": "403", "at": 1.0, "until": 1801.0}]
    old.leads = [{"id": "l1", "what": "the dataset", "url": "https://example.org/d.zip", "reason": "outage",
                  "status": "open", "attempts": 1, "retry_at": 0}]
    old.status, old.pause_reason = "partial", "step-cap"
    old.save()
    assert ledger.route_of(old) == "tor,direct"
    new = cmp.make(old.id)
    assert new.routes == ["tor", "direct"]
    assert new.route_verdicts == old.route_verdicts
    from scout.routes import Verdicts
    v = Verdicts(new.route_verdicts, clock=lambda: 1800)
    assert v.order(new.routes, "example.org") == ["direct", "tor"]
    v.clock = lambda: 1802
    assert v.order(new.routes, "example.org") == new.routes
