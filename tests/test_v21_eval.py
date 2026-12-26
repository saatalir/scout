"""Offline checks for the comparison runner. Use real record saves, reloads and scoring."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from evals import phase_tasks as pt
from scout import agent, llm, strata_info
from scout.task import Step, TaskRecord

G4 = ["--phase", "4", "--phase-only"]


@pytest.fixture
def offline(monkeypatch):
    class Model:
        def __init__(self):
            self.answered = {}

        def model_for(self, role):
            return "alias"

    pins = []
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setattr(llm, "LLM", Model)
    monkeypatch.setattr(pt, "_strata", lambda: ({"model": "alias"}, "test"))
    monkeypatch.setattr(strata_info, "save_pin", lambda fp, **kw: pins.append(kw["model"]))
    monkeypatch.setattr(agent, "Scout", lambda *a, **kw: pytest.fail("unexpected Scout startup"))
    return pins


@pytest.mark.parametrize("args", [[], ["--phase-only"], ["--phase", "4"], ["--phase", "7", "--phase-only"]])
def test_team_refuses_other_selections_before_startup(args, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(llm, "LLM", lambda: pytest.fail("unexpected model startup"))
    with pytest.raises(SystemExit) as exc:
        pt.main(["--team", "--out", str(tmp_path), *args])
    assert exc.value.code == 2 and "--team requires" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


def test_an_abbreviation_cannot_enable_the_experiment(tmp_path, offline):
    with pytest.raises(SystemExit) as exc:
        pt.main([*G4, "--te", "--out", str(tmp_path)])
    assert exc.value.code == 2 and not list(tmp_path.iterdir())


def rows(folder):
    return [json.loads(line) for line in (folder / "results.jsonl").read_text().splitlines()]


def test_same_repeats_checks_and_model_only_control_pins(tmp_path, monkeypatch, offline):
    task = dict(id="sample", phase=4, objective="Compare", rigor="thorough", tor=True, allow_partial=True,
                checks={"report_contains": {"all": ["evidence"]}, "max_steps": 34})
    monkeypatch.setattr(pt, "load_tasks", lambda: [task, dict(task, phase=3, id="earlier")])
    seen = []

    class Run:
        def __init__(self, rec, llm, max_steps, ask_approval):
            self.rec = rec
            seen.append((rec.state.copy(), rec.tor, rec.approvals, max_steps, ask_approval("test")))
            llm.answered["measured"] = llm.answered.get("measured", 0) + 1

        def run(self):
            rec = self.rec
            rec.status, rec.report = "partial", "evidence"
            rec.log("research_subtasks", {}, False, '{"error": "refused"}')
            rec.log("research_subtasks", {}, True, '{"parts": []}')
            rec.log("research_subtasks", {}, False, '{"parts": [], "error": "every part failed"}')
            for n in (agent.SUB_STEPS, agent.SUB_STEPS + 1):
                child = TaskRecord.create(f"part {n}")
                child.state["parent"] = rec.id
                child.steps = [Step(i, "search", {}, True, "") for i in range(n)]
                child.save()
            rec.state["deferred_candidates"] = {"items": [{"title": "pending"}], "count": 1, "dropped": 7}
            rec.save()
            return rec

    monkeypatch.setattr(agent, "Scout", Run)
    args = [*G4, "--out", str(tmp_path), "--repeats", "3"]
    assert pt.main([*args, "--team"]) == 0
    assert offline == []
    team = next(tmp_path.glob("*-team-comparison"))
    assert pt.main(args) == 0
    assert offline == ["measured"]
    control, = set(tmp_path.iterdir()) - {team}
    assert seen == [({"team_mode": True, "rigor": "thorough"}, True, "ask", 44, True)] * 3 + [
        ({"rigor": "thorough"}, True, "ask", 44, True)] * 3
    assert len(rows(team)) == len(rows(control)) == 3
    for i, (experiment, normal) in enumerate(zip(rows(team), rows(control)), 1):
        assert experiment.pop("experiment") == pt.TEAM_LABEL
        for row in (experiment, normal):
            assert row["repeat"] == i and row["model"] == "measured" and row["status"] == "partial"
            assert Path(row.pop("record")).parent.name == f"tasks-{i}"
            row.pop("seconds")
        assert experiment == normal and "experiment" not in normal
    summary = (team / "summary.md").read_text()
    assert pt.TEAM_LABEL in summary and "measured" in summary and (team / "strata.json").exists()
    assert "Parent fan-outs **6**" in summary and "Child records **6**" in summary
    assert f"over SUB_STEPS ({agent.SUB_STEPS}) **3**" in summary
    assert "Deferred candidates on parents **3**" in summary and "Total elapsed" in summary
    assert "team" not in (control / "summary.md").read_text()


def test_first_snapshot_interruption_and_campaign_use_one_team_record(monkeypatch, offline):
    saved, runs = [], []
    save = TaskRecord.save

    def snapshot(rec):
        saved.append(rec.state.get("team_mode"))
        save(rec)

    class Run:
        def __init__(self, rec, notify=None, session_minutes=None, **kw):
            self.rec, self.notify = rec, notify
            runs.append((rec.id, rec.state.get("team_mode"), len(rec.steps), session_minutes))

        def run(self):
            self.rec.log("search", {}, True, "")
            if self.notify:
                self.notify("[1] search")
            self.rec.status = "paused" if len(self.rec.steps) == 2 else "done"
            self.rec.save()
            return self.rec

    monkeypatch.setattr(TaskRecord, "save", snapshot)
    monkeypatch.setattr(agent, "Scout", Run)
    task = dict(id="campaign", phase=4, objective="Test", interrupt_after=1, sessions={"minutes": 10, "n": 3})
    result = pt.run_one(task, None, team=True)
    assert result.passed and all(saved)
    tid = Path(result.record).name
    assert runs == [(tid, True, 0, None), (tid, True, 1, 10), (tid, True, 2, 10)]


def test_skips_are_not_observations(tmp_path, offline):
    assert pt.main([*G4, "--team", "--skip-needs", "browser", "--out", str(tmp_path)]) == 1
    summary = next(tmp_path.glob("*/summary.md")).read_text()
    assert pt.TEAM_LABEL in summary and "No tasks ran" in summary and "| skip |" in summary
    assert not offline


def test_missing_data_and_deferred_items_cannot_pass_a_library_check(tmp_path, monkeypatch, offline):
    class Run:
        def __init__(self, rec, **kw):
            self.rec = rec

        def run(self):
            self.rec.status = "done"
            self.rec.state["deferred_candidates"] = {"items": [{"title": "pending"}], "count": 1, "dropped": 7}
            self.rec.save()
            return self.rec

    monkeypatch.setattr(agent, "Scout", Run)
    task = dict(id="sample", phase=4, objective="Test", checks={"min_items": {"n": 1}})
    monkeypatch.setattr(pt, "load_tasks", lambda: [task])
    assert pt.main([*G4, "--team", "--out", str(tmp_path)]) == 1
    folder = next(tmp_path.glob("*-team-comparison"))
    summary = (folder / "summary.md").read_text()
    assert "No parent fan-out observed" in summary and "min_items" in summary
    assert not rows(folder)[0]["passed"]

    root = folder / "tasks"
    parent = next(root.iterdir())
    (parent / "task.json").write_text("{")
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "task.json").write_text(json.dumps({"id": "link", "state": {"parent": parent.name}, "steps": []}))
    (root / "link").symlink_to(outside, target_is_directory=True)
    result = pt.Outcome("sample", 4, record=str(parent), seconds=1.5)
    partial = " ".join(pt._team_summary([result], 1, folder))
    assert "Partial observations" in partial and "unknown" in partial and "1.5 s" in partial
    assert "Child records **0**" in partial


def test_summaries_distinguish_empty_buckets_from_corrupt_ones(tmp_path):
    parent = tmp_path / "tasks" / "sample"
    parent.mkdir(parents=True)
    state = {"team_mode": True}
    result = pt.Outcome("sample", 4, record=str(parent))
    for value, expected in [(None, "0"), ("truncated", "unknown"), ({"count": 9}, "unknown"),
                            ({"items": [], "count": False}, "unknown")]:
        if value is not None:
            state["deferred_candidates"] = value
        (parent / "task.json").write_text(json.dumps({"id": "sample", "state": state, "steps": []}))
        summary = " ".join(pt._team_summary([result], 1, tmp_path))
        assert f"Deferred candidates on parents **{expected}**" in summary
        assert ("Partial observations" in summary) == (expected == "unknown")


def test_each_fanout_parent_needs_its_own_child_observation(tmp_path):
    outcomes = []
    for name in ("alpha", "beta", "worker"):
        folder = tmp_path / "tasks" / name
        folder.mkdir(parents=True)
        if name == "worker":
            state = {"parent": "alpha"}
            steps = []
        else:
            outcomes.append(pt.Outcome(name, 4, record=str(folder)))
            state = {"team_mode": True}
            steps = [{"tool": "research_subtasks", "ok": True}]
        (folder / "task.json").write_text(json.dumps({"id": name, "state": state, "steps": steps}))
    summary = " ".join(pt._team_summary(outcomes, 1, tmp_path))
    assert "Parent fan-outs **2**" in summary and "Child records **1**" in summary
    assert "Partial observations" in summary


@pytest.mark.parametrize("short", [
    '{"parts": [', '{"parts": [{"task_id":"left"},{"task_id":17}]}', '{"parts": [{"task_id":"  "}]}',
])
def test_missing_named_child_is_visible_even_with_another_child_present(tmp_path, short):
    parent = tmp_path / "tasks" / "sample"
    parent.mkdir(parents=True)
    reply = json.dumps({"parts": [{"task_id": "left"}, {"task_id": "right"}]})
    record = {"id": "sample", "state": {"team_mode": True},
              "steps": [{"tool": "research_subtasks", "ok": True, "summary": short, "call_id": "q"}],
              "messages": [{"role": "tool", "tool_call_id": "q", "content": reply}]}
    (parent / "task.json").write_text(json.dumps(record))
    o = pt.Outcome("sample", 4, record=str(parent))
    for name in ("left", "right"):
        folder = parent.parent / name
        folder.mkdir()
        (folder / "task.json").write_text(json.dumps({"id": name, "state": {"parent": "sample"}, "steps": []}))
        summary = " ".join(pt._team_summary([o], 1, tmp_path))
        assert ("Partial observations" in summary) == (name == "left")


def test_six_long_replies_do_not_hide_missing_records(tmp_path):
    from scout.agent import _short, _step_summary
    from scout.task import new_task_id

    parent = tmp_path / "tasks" / "sample"
    parent.mkdir(parents=True)
    ids = [new_task_id(f"Worker {i} " + "x" * 50) for i in range(6)]
    result = {"parts": [{"task_id": name, "summary": "x" * 1500} for name in ids], "team": {}}
    step = {"tool": "research_subtasks", "ok": True, "call_id": "q"}
    record = {"id": "sample", "state": {"team_mode": True}, "steps": [step],
              "messages": [{"role": "tool", "tool_call_id": "q", "content": _short(result)}]}
    outcome = pt.Outcome("sample", 4, record=str(parent))
    for name in ids[:-1]:
        folder = parent.parent / name
        folder.mkdir()
        (folder / "task.json").write_text(json.dumps({"id": name, "state": {"parent": "sample"}, "steps": []}))
    for summary in (_short(result, 500), _step_summary("research_subtasks", result)):
        step["summary"] = summary[:500]
        (parent / "task.json").write_text(json.dumps(record))
        assert "Partial observations" in " ".join(pt._team_summary([outcome], 1, tmp_path))
    folder = parent.parent / ids[-1]
    folder.mkdir()
    (folder / "task.json").write_text(json.dumps({"id": ids[-1], "state": {"parent": "sample"}, "steps": []}))
    assert "Partial observations" not in " ".join(pt._team_summary([outcome], 1, tmp_path))


def test_invalid_worker_directory_cannot_count_as_a_child(tmp_path):
    parent = tmp_path / "tasks" / "sample"
    child = parent.parent / "  "
    parent.mkdir(parents=True)
    child.mkdir()
    content = {"id": "sample", "state": {"team_mode": True},
               "steps": [{"tool": "research_subtasks", "ok": True, "summary": '{"parts":[]}'}]}
    (parent / "task.json").write_text(json.dumps(content))
    (child / "task.json").write_text(json.dumps({"id": child.name, "state": {"parent": "sample"}, "steps": []}))
    summary = " ".join(pt._team_summary([pt.Outcome("sample", 4, record=str(parent))], 1, tmp_path))
    assert "Child records **0**" in summary and "Partial observations" in summary
