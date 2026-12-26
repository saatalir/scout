"""V2.1 CLI. No model, VM or detached process."""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest

from scout import agent, cli, deferred, jobs, liveness
from scout.task import TaskRecord


@pytest.fixture
def runs(monkeypatch):
    seen = []

    class StubScout:
        def __init__(self, rec, **kwargs):
            self.rec = rec
            assert TaskRecord.load(rec.id).state.get("team_mode") == rec.state.get("team_mode")
            seen.append(rec)

        def run(self):
            self.rec.status = "paused"
            self.rec.save()
            return self.rec

    monkeypatch.setattr(agent, "Scout", StubScout)
    monkeypatch.setenv("SCOUT_DESKTOP", "vm")
    return seen


@pytest.mark.parametrize("team", [False, True])
def test_mode_fixed_on_run_and_shown_only_for_team_tasks(team, runs, capsys):
    flags = ["--team"] if team else []
    assert cli.main(["run", *flags, "--tor", "--approvals", "deny", "compare sources"]) == 0
    rec = runs[0]
    assert cli.main(["resume", rec.id]) == 0
    assert len(runs) == 2
    for run in runs:
        assert run.id == rec.id and run.routes == ["tor"] and run.approvals == "deny"
        assert ("team_mode" in run.state) == team
        assert run.state.get("team_mode", False) is team
    capsys.readouterr()
    assert cli.main(["show", rec.id]) == 0
    assert ("Team mode on" in capsys.readouterr().out) == team
    with pytest.raises(SystemExit) as exc:
        cli.parse_args(["resume", rec.id, "--team"])
    assert exc.value.code == 2


def test_job_publishes_saved_mode_and_restarts_from_record(monkeypatch, runs):
    job = {}

    def start(command, limits):
        job.update(command=command, limits=limits, id=jobs.new_id(), deadline_at=100)
        return job

    def published(task_id):
        assert TaskRecord.load(task_id).state["team_mode"] is True
        job["task"] = task_id

    monkeypatch.setattr(jobs, "start", start)
    monkeypatch.setattr(jobs, "note_task", published)
    assert cli.main(["job", "start", "run", "--team", "--tor", "--approvals", "deny", "compare"]) == 0
    assert "--team" in job["command"] and jobs.resume_argv(job) is None
    assert cli.main(job["command"]) == 0
    restart = jobs.resume_argv(job)
    assert restart[:3] == ["resume", job["task"], "--unattended"] and "--team" not in restart
    assert cli.main(restart) == 0
    assert len(runs) == 2 and runs[-1].id == job["task"]
    assert runs[-1].state["team_mode"] is True
    assert runs[-1].routes == ["tor"] and runs[-1].approvals == "deny"


def test_team_uses_only_saved_projection_and_count_for_stale_task(monkeypatch, capsys):
    rec = TaskRecord.create("compare")
    rec.report = "private report"
    rec.state.update(team_mode=True, private="private state",
                     deferred_candidates={"items": [{"title": "private candidate"}], "count": 1, "dropped": 0})
    rec.save()  # running with no run.json
    before = (rec.dir / "task.json").read_bytes()
    board = {"notes": ["saved note\x1b[2J"]}

    def for_model(state):
        assert state == rec.state
        return board

    monkeypatch.setitem(sys.modules, "scout.team", SimpleNamespace(for_model=for_model))
    assert cli.main(["team", rec.id, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "task_id": rec.id, "team_mode": True, "liveness": liveness.DIED_ON_LAUNCH,
        "board": board, "unverified_deferred_candidates": 1,
    }
    assert cli.main(["team", rec.id]) == 0
    out = capsys.readouterr().out
    assert "Team mode on" in out and "Unverified deferred candidates: 1" in out
    assert liveness.DIED_ON_LAUNCH in out and "saved note" in out
    assert "private" not in out and "\x1b" not in out
    assert (rec.dir / "task.json").read_bytes() == before
    assert list(rec.dir.iterdir()) == [rec.dir / "task.json"]


def test_legacy_and_standard_records_need_no_board(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "scout.team", None)
    rec = TaskRecord.create("ordinary")
    rec.status = "done"
    for count in (0, 2):
        if count:
            rec.state["deferred_candidates"] = {"items": [{"title": "private"}] * count,
                                                 "count": count, "dropped": 3}
        rec.save()
        assert cli.main(["team", rec.id, "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == {
            "task_id": rec.id, "team_mode": False, "liveness": liveness.FINISHED,
            "board": {}, "unverified_deferred_candidates": count,
        }


@pytest.mark.parametrize("bucket", [{"items": "private", "count": 99}, {"items": [], "count": False}])
def test_corrupt_candidate_bucket_is_not_a_count(capsys, bucket):
    rec = TaskRecord.create("compare")
    rec.state["deferred_candidates"] = bucket
    rec.save()
    assert cli.main(["team", rec.id, "--json"]) == 1
    output = capsys.readouterr()
    assert not output.out and "private" not in output.err


def test_team_needs_a_task_id(capsys):
    for task_id in ("missing", "../outside"):
        assert cli.main(["team", task_id, "--json"]) == 2
        output = capsys.readouterr()
        assert not output.out and "error" in output.err
    assert not TaskRecord.list_ids()


def test_unreadable_record_does_not_expose_contents(capsys):
    rec = TaskRecord.create("compare")
    (rec.dir / "task.json").write_text('{"private": "broken"}')
    assert cli.main(["team", rec.id, "--json"]) == 1
    output = capsys.readouterr()
    assert not output.out and "private" not in output.err


def test_new_team_before_first_assignment_with_integrated_board(capsys):
    rec = TaskRecord.create("compare")
    rec.state.update(team_mode=True, private="private state")
    deferred.record(rec.state, "save_to_library", {"title": "private candidate"})
    rec.save()
    assert cli.main(["team", rec.id, "--json"]) == 0
    output = capsys.readouterr().out
    assert "private" not in output
    snapshot = json.loads(output)
    assert isinstance(snapshot["board"], dict) and snapshot["unverified_deferred_candidates"] == 1


def test_first_saved_snapshot_keeps_team_and_operator_decisions(monkeypatch, runs):
    save = TaskRecord.save
    saved = []

    def interrupted(rec):
        save(rec)
        saved.append(TaskRecord.load(rec.id))
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(TaskRecord, "save", interrupted)
        with pytest.raises(KeyboardInterrupt):
            cli.main(["run", "--team", "--tor", "--approvals", "deny", "survey"])
    first = saved[0]
    assert first.state["team_mode"] is True and first.approvals == "deny" and first.routes == ["tor"]
    monkeypatch.setenv("SCOUT_APPROVALS", "auto")
    assert cli.main(["resume", first.id]) == 0
    assert runs[-1].approvals == "deny" and runs[-1].state["team_mode"] is True


def test_team_opt_in_needs_an_exact_flag():
    for args in (["run", "--tea", "compare"], ["run", "--tea", "--", "--team"]):
        with pytest.raises(SystemExit):
            cli.parse_args(args)
    assert not cli.parse_args(["run", "--", "--team"]).team


def test_team_rejects_worker_id_and_reports_only_parent(capsys):
    rec = TaskRecord.create("worker")
    rec.state.update(parent="demo-parent", private="private content")
    rec.save()
    assert cli.main(["team", rec.id, "--json"]) == 2
    out = capsys.readouterr()
    assert not out.out and "demo-parent" in out.err and "private" not in out.err


@pytest.mark.parametrize("filename", ["task.json", "run.json"])
def test_team_refuses_links_outside_saved_task(tmp_path, capsys, filename):
    rec = TaskRecord.create("test")
    path = rec.dir / filename
    outside = tmp_path / "outside"
    outside.write_bytes((rec.dir / "task.json").read_bytes())
    path.unlink(missing_ok=True)
    path.symlink_to(outside)
    assert cli.main(["team", rec.id, "--json"]) == 1
    assert not capsys.readouterr().out


def test_unknown_liveness_from_corrupt_run_json(capsys):
    rec = TaskRecord.create("test")
    (rec.dir / "run.json").write_bytes(b"\xff")
    assert cli.main(["team", rec.id, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["liveness"] == liveness.UNKNOWN


@pytest.mark.parametrize("stamp", [[], "", "not a process start", "Mon Dec 26 10:11:12 2026"])
def test_malformed_start_cannot_prove_liveness(capsys, stamp):
    import os
    rec = TaskRecord.create("uncertain")
    run = rec.dir / "run.json"
    run.write_text(json.dumps({"host": liveness.host(), "pid": os.getpid(), "started": stamp}))
    assert cli.main(["team", rec.id, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["liveness"] == liveness.UNKNOWN
    run.write_text(json.dumps({"host": liveness.host(), "pid": 0, "steps_at_start": float("inf")}))
    assert liveness.classify(rec)[0] == liveness.DIED_ON_LAUNCH


def test_ps_uses_english_names_even_if_the_reader_uses_another_locale(monkeypatch):
    def no_local_parsing(*args, **kwargs):
        raise AssertionError("The host locale can differ from ps")

    monkeypatch.setattr(liveness.time, "strptime", no_local_parsing)
    monkeypatch.setattr(liveness, "pid_exists", lambda pid: True)
    stamp = "Sat Dec 26 10:11:12 2026"
    monkeypatch.setattr(liveness, "process_start", lambda pid: stamp)
    info = {"host": liveness.host(), "pid": 42, "started": stamp}
    assert liveness.classify_snapshot(TaskRecord.create("Reading a timestamp"), info)[0] == liveness.LIVE
