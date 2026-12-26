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


def test_unstarted_arguments_are_absent_from_every_snapshot(monkeypatch):
    rec = TaskRecord.create("Anonymous catalog", tor=False)
    batch = [filing(1), call("save_to_library", title="Later", notes="private-note-fixture",
                             url="https://example.invalid/?access_token=fixture-value")]
    snapshots = []
    real_save = TaskRecord.save

    def capture(record):
        real_save(record)
        snapshots.append((record.dir / "task.json").read_text())

    monkeypatch.setattr(TaskRecord, "save", capture)
    llm = FakeLLM([batch, "Partial inventory."])
    result = Scout(rec, llm=llm, client_factory=mock_client, verify=False, max_steps=1).run()
    assert result.files and snapshots
    assert any(json.loads(s)["files"] and not json.loads(s)["steps"] for s in snapshots)
    for data in [*snapshots, json.dumps(llm.seen)]:
        assert "private-note-fixture" not in data and "fixture-value" not in data
    turn = next(m for m in result.messages if m.get("tool_calls"))
    assert json.loads(turn["tool_calls"][0]["function"]["arguments"])["title"] == "Example 1"
    assert turn["tool_calls"][1]["function"]["arguments"] == "{}"


def test_reconcile_siblings_before_applying_the_cap():
    from scout.library import Item, save_item

    parent = TaskRecord.create("Parent", tor=False)
    worker = TaskRecord.create("Worker", tor=False)
    for n in range(deferred.MAX_CANDIDATES):
        deferred.record(parent.state, "save_to_library", {"doi": f"10.1234/eg.{n}"})
    filed, _ = save_item(Item(title="Example 2", doi="10.1234/eg.2"), task_id=parent.id)
    parent.files = [str(filed)]
    other, _ = save_item(Item(title="Example 3", doi="10.1234/eg.3"), task_id=parent.id)
    worker.files = [str(other)]
    # Entries from either side may already be filed. They must not count as overflow.
    for n in (2, 101, 102):
        deferred.record(worker.state, "save_to_library", {"doi": f"10.1234/eg.{n}"})
    unchanged = json.dumps(worker.state)
    scout = Scout(parent, llm=FakeLLM([]), client_factory=mock_client, verify=False)
    scout._merge(worker)
    assert deferred.counts(parent.state) == (deferred.MAX_CANDIDATES, 0)
    assert {e["doi"] for e in deferred.entries(parent.state)}.issuperset({"10.1234/eg.101", "10.1234/eg.102"})
    assert json.dumps(worker.state) == unchanged


@pytest.mark.parametrize("body", ["- a list", "broken: [unfinished", "42"])
def test_corrupt_front_matter_does_not_discard_candidates(tmp_path, body):
    path = tmp_path / "example.md"
    path.write_text(f"---\n{body}\n---\n")
    state = {}
    deferred.record(state, "save_to_library", {"title": "Keep this"})
    assert not deferred.prune_filed(state, [str(path)])
    assert deferred.counts(state) == (1, 0)


@pytest.mark.parametrize("title", ["/private/example data/report", "Results ~/private/file", r"C:\private\file"])
def test_local_paths_in_titles_stay_out_of_candidates(title):
    state = {}
    deferred.record(state, "save_to_library", {"title": title, "doi": "10.1234/public"})
    [item] = deferred.entries(state)
    assert "title" not in item and item["doi"] == "10.1234/public"


@pytest.mark.parametrize("tool", ["save_to_library", "download_file"])
@pytest.mark.parametrize("title_only", [True, False])
def test_existing_url_reconciles_file_request_only_if_attachment_exists(monkeypatch, tool, title_only):
    from scout import agent

    rec = TaskRecord.create("Check a known URL", tor=False)
    scout = Scout(rec, llm=FakeLLM([]), client_factory=mock_client, verify=False)
    args = {"title": "Known item", "doi": "10.1234/file", "url": "https://example.invalid/item"}
    stored = {"path": "known.md", "doi": args["doi"], "title": args["title"]}
    if title_only:
        del args["doi"]
    if tool == "download_file":
        args["expected_title"] = args.pop("title")
    deferred.record(rec.state, tool, args)
    assert deferred.has_any(rec.state)
    monkeypatch.setattr(agent, "find_existing", lambda **kw: stored)
    monkeypatch.setattr(scout, "_missing_proof", lambda *a: {})
    if tool == "download_file":
        assert scout.call(object(), tool, args)["already_in_library"]
        assert deferred.has_any(rec.state)
    stored["file"] = "file.pdf"
    absent = scout.call(object(), tool, args)
    assert absent["already_in_library"] and not absent["has_file"] and "missing" in absent["error"]
    assert "objective is done" not in absent["note"]
    assert deferred.has_any(rec.state)
    folder = agent.library_dir()
    folder.mkdir(exist_ok=True, parents=True)
    (folder / "file.pdf").write_bytes(b"fixture")
    present = scout.call(object(), tool, args)
    assert present["already_in_library"] and present["has_file"] and "objective is done" in present["note"]
    assert not deferred.has_any(rec.state)


def test_replaced_metadata_cannot_reuse_old_file_cache(tmp_path):
    import os
    item = tmp_path / "paper.md"
    item.write_text("---\ntitle: First\n---\n")
    stamp = item.stat()
    cache = {}
    assert deferred.load_filed_meta([str(item)], cache=cache)[0]["title"] == "First"
    new = tmp_path / "replacement.md"
    new.write_text("---\ntitle: Other\n---\n")
    os.utime(new, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    new.replace(item)
    assert item.stat().st_size == stamp.st_size and item.stat().st_mtime_ns == stamp.st_mtime_ns
    assert deferred.load_filed_meta([str(item)], cache=cache)[0]["title"] == "Other"


def test_malformed_desktop_routine_cannot_leak_through_an_earlier_checkpoint(monkeypatch):
    from scout import playbooks

    rec = TaskRecord.create("Routine example", tor=False)
    routine = playbooks.Playbook("fixture", kind="desktop", params={"file_name": {}})
    monkeypatch.setattr(playbooks, "find_playbook", lambda name: routine)
    batch = [filing(55), call("run_playbook", playbook="fixture", params=["private-token"], extra="private-extra")]
    snapshots = []
    real_save = TaskRecord.save

    def capture(record):
        real_save(record)
        snapshots.append((record.dir / "task.json").read_text())

    monkeypatch.setattr(TaskRecord, "save", capture)
    llm = FakeLLM([batch, "Partial inventory."])
    Scout(rec, llm=llm, client_factory=mock_client, verify=False, max_steps=1).run()
    assert any(json.loads(s)["files"] and not json.loads(s)["steps"] for s in snapshots)
    for data in [*snapshots, json.dumps(llm.seen)]:
        assert "private-token" not in data and "private-extra" not in data


@pytest.mark.parametrize("legacy", [False, True])
def test_finish_checkpoint_and_repaired_replies_preserve_call_order(monkeypatch, legacy):
    rec = TaskRecord.create("Catalog", tor=False)
    batch = [filing(1), call("finish", report="Finished catalog."), filing(2)]
    checkpoints = []
    original = TaskRecord.log

    def checkpoint(record, tool, *a, **kw):
        step = original(record, tool, *a, **kw)
        if tool == "finish":
            checkpoints.append(TaskRecord.load(record.id))
        return step

    monkeypatch.setattr(TaskRecord, "log", checkpoint)
    Scout(rec, llm=FakeLLM([batch]), client_factory=mock_client, verify=False).run()
    [saved] = checkpoints
    assert saved.status == "done" and saved.steps[-1].call_id == batch[1].id
    turn = next(i for i, m in enumerate(saved.messages) if m.get("tool_calls"))
    block = saved.messages[turn + 1:turn + 4]
    assert [r["tool_call_id"] for r in block] == [c.id for c in batch]
    assert block[1]["content"] == "ok" and block[2]["content"].startswith("NOT RUN")
    # Also recover snapshots that have an audited step but no matching tool reply.
    saved.messages.pop(turn + 2)
    if legacy:
        saved.steps[-1].call_id = None
        saved.messages.pop(turn + 2)
        saved.save()
        saved = TaskRecord.load(saved.id)
    Scout(saved, llm=FakeLLM([]), client_factory=mock_client, verify=False)._repair_transcript()
    repaired = saved.messages[turn + 1:turn + 4]
    assert [r["tool_call_id"] for r in repaired] == [c.id for c in batch]
    assert "Finished catalog." in repaired[1]["content"] and "NOT RUN" not in repaired[1]["content"]
    assert block[0] == repaired[0] and repaired[2]["content"].startswith("NOT RUN")
    if not legacy:
        assert block[2] == repaired[2]


def test_cached_metadata_requires_a_real_attachment_to_close_a_file_request(tmp_path):
    item = tmp_path / "item.md"
    file = tmp_path / "attachment.pdf"
    state, cache = {}, {}
    deferred.record(state, "download_file", {"doi": "10.1234/attachment"})
    for field in ("true", "item.md", "attachment.pdf"):
        item.write_text(f"---\ndoi: 10.1234/attachment\nfile: {field}\n---\n")
        assert deferred.prune_filed(state, [str(item)], cache=cache) == 0
    file.symlink_to(item)
    assert deferred.prune_filed(state, [str(item)], cache=cache) == 0
    file.unlink()
    file.touch()
    assert deferred.prune_filed(state, [str(item)], cache=cache) == 0
    file.write_bytes(b"fixture")
    assert deferred.prune_filed(state, [str(item)], cache=cache) == 1
    file.unlink()
    deferred.record(state, "download_file", {"doi": "10.1234/attachment"})
    assert deferred.prune_filed(state, [str(item)], cache=cache) == 0


def test_linked_identifiers_coalesce_and_repeat_overflow_is_counted_once():
    state = {}
    doi = {"doi": "10.1234/link"}
    arxiv = {"arxiv": "2401.12345"}
    deferred.record(state, "save_to_library", doi)
    deferred.record(state, "download_file", arxiv)
    deferred.record(state, "save_to_library", {**doi, **arxiv})
    [item] = deferred.entries(state)
    assert item["doi"] == doi["doi"] and item["arxiv"] == arxiv["arxiv"] and item["needs_file"]
    for _ in range(2):
        deferred.record(state, "save_to_library", {"title": "Another paper"}, limit=1)
    assert deferred.counts(state) == (1, 1)
    assert "Another paper" not in json.dumps(state)


def test_common_arxiv_id_does_not_merge_conflicting_dois():
    state = {}
    common = {"arxiv": "2401.12345"}
    first = {**common, "doi": "10.1234/first"}
    second = {**common, "doi": "10.1234/second"}
    deferred.record(state, "save_to_library", first)
    deferred.record(state, "download_file", second)
    deferred.record(state, "save_to_library", common)
    a, b = deferred.entries(state)
    assert not deferred.needs_file(a) and deferred.needs_file(b)
    assert deferred.mark_filed(state, **first, has_file=True) == 1
    assert deferred.entries(state) == [b]


def test_enriched_overflow_deduplicates_across_reload_and_siblings():
    first = {"arxiv": "2401.12345"}
    second = {**first, "doi": "10.1234/paper"}
    state, child = {}, {}
    for bucket, ids in ((state, first), (child, second)):
        deferred.record(bucket, "save_to_library", {"title": "Original"}, limit=1)
        deferred.record(bucket, "download_file", ids, limit=1)
    state = json.loads(json.dumps(state))
    deferred.record(state, "download_file", second, limit=1)
    assert deferred.counts(state) == (1, 1)
    deferred.merge(state, child, limit=1)
    assert deferred.counts(state) == (1, 1)
    deferred.record(state, "download_file", {"doi": "10.1234/paper"}, limit=1)
    assert deferred.counts(state) == (1, 1)
    assert first["arxiv"] not in json.dumps(state) and second["doi"] not in json.dumps(state)


def test_recover_legacy_finish_after_a_challenge():
    rec = TaskRecord.create("Survey", tor=False)
    rec.messages = [
        {"role": "assistant", "tool_calls": [
            {"id": key, "function": {"name": "finish"}} for key in ("first", "second", "third")]},
        {"role": "tool", "tool_call_id": "first", "content": "Not finished yet. Check sources."},
    ]
    rec.status, rec.report = "done", "Completed review."
    rec.log("finish", {}, True, rec.report)
    loaded = TaskRecord.load(rec.id)
    Scout(loaded, llm=FakeLLM([]), client_factory=mock_client, verify=False)._repair_transcript()
    assert [r["tool_call_id"] for r in loaded.messages[1:]] == ["first", "second", "third"]
    assert rec.report in loaded.messages[2]["content"]
    assert loaded.messages[3]["content"].startswith("NOT RUN")


def test_legacy_overflow_digest_matches_enriched_retry():
    import hashlib

    state = {}
    deferred.record(state, "save_to_library", {"title": "Original"}, limit=1)
    old = hashlib.sha256(b"2401.12345").hexdigest()[:24]
    state["deferred_candidates"].update(dropped=1, recent_drops=[old])
    for ids in ({"arxiv": "2401.12345", "doi": "10.1234/linked"}, {"doi": "10.1234/linked"}):
        state = json.loads(json.dumps(state))
        deferred.record(state, "download_file", ids, limit=1)
        assert deferred.counts(state) == (1, 1)
