"""V2.1 offline tests: strict per-action step/wall budgets, transient step count, and deferred candidates."""

from __future__ import annotations

import json
import sys
from contextlib import contextmanager
from types import SimpleNamespace

import httpx
import pytest

from scout import campaign, deferred, redact
from scout.agent import Scout
from scout.cli import main as cli_main
from scout.library import Item, save_item
from scout.resilience import Deadline, RetryPolicy
from scout.task import TaskRecord
from test_phase1 import call
from test_rigor import handler as rigor_handler
from test_verify import Fake, reply


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("SCOUT_LIBRARY_DIR", str(tmp_path / "library"))
    monkeypatch.setenv("SCOUT_TASKS_DIR", str(tmp_path / "tasks"))


class RecordingFake(Fake):
    """Fake planner recording messages, tools, and kwargs per call."""

    def __init__(self, planner, extractor=()):
        super().__init__(planner, list(extractor))
        self.seen: list[list[dict]] = []
        self.calls_kw: list[dict] = []

    def chat(self, role, messages, **kw):
        if role != "extractor":
            self.seen.append([json.loads(json.dumps(m)) for m in messages])
            self.calls_kw.append(dict(kw))
            out = self.planner.pop(0) if self.planner else "done"
            if isinstance(out, Exception):
                raise out
            if callable(out):
                return reply(out(messages))
            return reply(out)
        return super().chat(role, messages, **kw)


@contextmanager
def mock_client(_routes=None):
    with httpx.Client(transport=httpx.MockTransport(rigor_handler)) as c:
        yield c


def raw_call(name: str, raw_args: str, cid: str):
    return SimpleNamespace(id=cid, type="function", function=SimpleNamespace(name=name, arguments=raw_args))


def make_scout(rec, planner, *, max_steps=10, task_minutes=60, session_minutes=None, ask_approval=None, verify=False):
    llm = RecordingFake(planner)
    scout = Scout(
        rec,
        llm=llm,
        client_factory=mock_client,
        max_steps=max_steps,
        task_minutes=task_minutes,
        session_minutes=session_minutes,
        ask_approval=ask_approval or (lambda s: False),
        verify=verify,
        model_policy=RetryPolicy(attempts=1, base=0, sleep=lambda s: None),
    )
    return scout, llm


def save_call(n: int, **extra):
    return call(
        "save_to_library",
        title=f"Paper {n}",
        kind="paper",
        doi=f"10.1234/paper-{n}",
        source="crossref",
        **extra,
    )


def assert_tool_adjacency(messages: list[dict], expected_ids: list[str]) -> dict[str, str]:
    """Assert every tool_call_id has exactly one adjacent role=tool reply right after its assistant turn."""
    idx = next(i for i, m in enumerate(messages) if m.get("role") == "assistant" and m.get("tool_calls"))
    tc_ids = [tc["id"] for tc in messages[idx]["tool_calls"]]
    assert tc_ids == expected_ids
    block = messages[idx + 1 : idx + 1 + len(tc_ids)]
    assert len(block) == len(tc_ids)
    assert all(m.get("role") == "tool" for m in block)
    reply_ids = [m["tool_call_id"] for m in block]
    assert reply_ids == expected_ids
    # Ensure no duplicate tool message for the same call ID anywhere in transcript
    all_tool_ids = [m["tool_call_id"] for m in messages if m.get("role") == "tool"]
    assert len(all_tool_ids) == len(set(all_tool_ids))
    return {m["tool_call_id"]: m["content"] for m in block}


# -- 1. Multi-tool cap (2 -> 5) ------------------------------------------------------------------------

def test_multi_call_turn_enforces_step_cap_2_of_5():
    batch = [save_call(i) for i in range(1, 6)]
    rec = TaskRecord.create("Save five papers.", tor=False)
    scout, llm = make_scout(rec, [batch, [call("finish", report="[partial] saved 2 of 5")]], max_steps=2)
    out = scout.run()

    assert out.status == "partial"
    assert out.pause_reason == "step-cap"
    assert len(out.files) == 2
    assert len(out.steps) == 2

    replies = assert_tool_adjacency(out.messages, [c.id for c in batch])
    assert json.loads(replies[batch[0].id])["saved"] is True
    assert json.loads(replies[batch[1].id])["saved"] is True
    for skipped in batch[2:]:
        assert replies[skipped.id].startswith("NOT RUN:")
        assert "step cap" in replies[skipped.id].lower()
        assert "unfiled deferred candidate" in replies[skipped.id].lower()

    # The final-report nudge must come strictly AFTER all 5 tool replies (and any buffered user nudges).
    first_tool_idx = next(i for i, m in enumerate(out.messages) if m.get("role") == "assistant" and m.get("tool_calls"))
    trailing_users = [m for m in out.messages[first_tool_idx + 6 :] if m.get("role") == "user"]
    assert all(m.get("role") == "user" for m in out.messages[first_tool_idx + 6 :])
    assert any("No more tools" in m["content"] for m in trailing_users)

    # Deferred candidates: 3 kept, 0 dropped, never marked saved/verified.
    dc = out.state["deferred_candidates"]
    assert dc["count"] == 3 and dc["dropped"] == 0
    assert [i["title"] for i in dc["items"]] == ["Paper 3", "Paper 4", "Paper 5"]
    assert [i["doi"] for i in dc["items"]] == ["10.1234/paper-3", "10.1234/paper-4", "10.1234/paper-5"]
    assert all(i["status"] == "unfiled" and i["reason"] == "step-cap" for i in dc["items"])

    # Report shows deferred candidates clearly as unfiled / not saved or verified.
    assert "Deferred unfiled candidates (not saved or verified): 3 kept." in out.report
    assert "Paper 3" in out.report and "Paper 5" in out.report

    # Transient remaining step count was shown at the end of the regular turn, never in system or history,
    # and omitted on the final turn.
    assert "Budget:" not in llm.seen[0][0]["content"]
    assert "Budget: 2 steps remaining (0/2 used)." in llm.seen[0][-1]["content"]
    assert "Budget:" not in json.dumps(llm.seen[1])
    assert "Budget:" not in json.dumps(out.messages)


def test_finish_handoff_approval_and_subtasks_blocked_above_cap():
    asked = []
    batch = [
        save_call(1),
        call("finish", report="Should not run"),
        call("hand_to_human", reason="Should not hand off"),
        call("request_approval", action_summary="Should not ask"),
        call("research_subtasks", tasks=[{"question": "q1"}, {"question": "q2"}]),
    ]
    rec = TaskRecord.create("Test gated actions at cap.", tor=False)
    scout, llm = make_scout(
        rec,
        [batch, [call("finish", report="[partial] cap hit")]],
        max_steps=1,
        ask_approval=lambda s: asked.append(s) or True,
    )
    out = scout.run()

    assert out.status == "partial"
    assert out.pause_reason == "step-cap"
    assert len(out.steps) == 1 and out.steps[0].tool == "save_to_library"
    assert len(out.files) == 1
    assert not out.handoffs
    assert not asked
    assert not out.state.get("approvals")
    replies = assert_tool_adjacency(out.messages, [c.id for c in batch])
    for skipped in batch[1:]:
        assert replies[skipped.id].startswith("NOT RUN:")
    assert "deferred_candidates" not in out.state


def test_invalid_calls_before_and_after_cap():
    # Case A: invalid JSON after cap -> skipped cleanly, no crash, no deferred candidate, adjacent reply.
    batch_after = [
        save_call(1),
        raw_call("save_to_library", "{not valid json", "cid_bad_json"),
        raw_call("download_file", "[1, 2, 3]", "cid_non_dict"),
        raw_call("nonexistent_tool", '{"foo": "bar"}', "cid_unknown"),
        call("save_to_library", title="Paper 2", doi="10.1234/paper-2", extra_arg="must-not-appear"),
    ]
    rec = TaskRecord.create("Invalid calls after cap.", tor=False)
    scout, _ = make_scout(rec, [batch_after, [call("finish", report="[partial]")]], max_steps=1)
    out = scout.run()

    assert out.pause_reason == "step-cap"
    assert len(out.steps) == 1
    replies = assert_tool_adjacency(out.messages, [c.id for c in batch_after])
    assert replies["cid_bad_json"].startswith("NOT RUN:")
    assert replies["cid_non_dict"].startswith("NOT RUN:")
    assert replies["cid_unknown"].startswith("NOT RUN:")
    dc = out.state["deferred_candidates"]
    assert dc["count"] == 1 and dc["items"][0]["title"] == "Paper 2"
    assert "extra_arg" not in dc["items"][0] and "must-not-appear" not in json.dumps(dc)

    # Case B: invalid JSON before cap still answers with parse error and does not consume a step.
    batch_before = [
        raw_call("save_to_library", "{bad", "cid_pre_bad"),
        save_call(10),
        save_call(11),
    ]
    rec2 = TaskRecord.create("Invalid call before cap.", tor=False)
    scout2, _ = make_scout(rec2, [batch_before, [call("finish", report="[partial]")]], max_steps=1)
    out2 = scout2.run()
    assert len(out2.steps) == 1 and len(out2.files) == 1
    replies2 = assert_tool_adjacency(out2.messages, [c.id for c in batch_before])
    assert "could not parse arguments" in replies2["cid_pre_bad"]
    assert json.loads(replies2[batch_before[1].id])["saved"] is True
    assert replies2[batch_before[2].id].startswith("NOT RUN:")


# -- 2. Wall deadline expiration mid-batch -------------------------------------------------------------

def test_wall_expiration_mid_batch_stops_before_next_action():
    now = [0.0]
    batch = [
        save_call(1),
        save_call(2),
        call("download_file", url="https://example.org/file.pdf", expected_title="Dataset Two", arxiv="2401.12345"),
        call("finish", report="Should not run"),
    ]
    rec = TaskRecord.create("Wall cap mid batch.", tor=False)
    scout, _ = make_scout(rec, [batch, [call("finish", report="[partial] wall hit")]], max_steps=10)
    scout.deadline = Deadline(seconds=60.0, clock=lambda: now[0])

    orig_save = scout._save

    def slow_save(a, client=None):
        res = orig_save(a, client)
        now[0] = 61.0  # wall budget expires during the first already-started transaction
        return res

    scout._save = slow_save
    out = scout.run()

    assert out.status == "partial"
    assert out.pause_reason == "wall"
    assert len(out.steps) == 1 and len(out.files) == 1
    replies = assert_tool_adjacency(out.messages, [c.id for c in batch])
    assert json.loads(replies[batch[0].id])["saved"] is True
    for skipped in batch[1:]:
        assert replies[skipped.id].startswith("NOT RUN:")
        assert "time budget" in replies[skipped.id].lower()
    dc = out.state["deferred_candidates"]
    assert dc["count"] == 2 and dc["dropped"] == 0
    assert all(i["reason"] == "wall" and i["status"] == "unfiled" for i in dc["items"])
    assert "example.org" not in json.dumps(dc)
    assert dc["items"][1]["arxiv"] == "2401.12345"


# -- 3. Secrets, raw URLs, credentials, arbitrary args -------------------------------------------------

def test_deferred_sanitizes_urls_credentials_secrets_and_arbitrary_args():
    rec = TaskRecord.create("Secrets test.", tor=False)
    secrets = redact.attach(rec)
    secrets.add("SuperSecretPassword!99", "password")
    secrets.add("worker_99@example.invalid", "username")

    state: dict = {}
    deferred.record(
        state,
        "save_to_library",
        {
            "title": "Study https://user:pass@secret.example/private/path?token=abc sk-fixture12 SuperSecretPassword!99",
            "doi": "https://user:pass@doi.org/10.1234/bad?token=xyz",
            "arxiv": "https://arxiv.org/abs/2401.12345?secret=1",
            "url": "https://demo:fixture@internal.example/doc.pdf",
            "source_url": "https://internal.example/token=999",
            "notes": "private note with SuperSecretPassword!99",
            "arbitrary": "never-store-me",
            "kind": "paper",
        },
        reason="step-cap",
        scrub=secrets.scrub,
    )
    # Candidate with only a credentialed URL and no safe metadata must be dropped completely.
    assert deferred.record(
        state,
        "download_file",
        {"url": "https://demo:fixture@host.example/file.pdf?api_key=zzz"},
        reason="wall",
        scrub=secrets.scrub,
    ) is None
    # DOI containing registered secret must be rejected.
    assert deferred.record(
        state,
        "save_to_library",
        {"doi": "10.1234/SuperSecretPassword!99"},
        reason="step-cap",
        scrub=secrets.scrub,
    ) is None

    dump = json.dumps(state)
    for forbidden in (
        "SuperSecretPassword!99",
        "user:pass",
        "secret.example",
        "private/path",
        "sk-fixture12",
        "demo:fixture",
        "internal.example",
        "never-store-me",
        "private note",
        "api_key",
        "token=abc",
        "token=xyz",
    ):
        assert forbidden not in dump

    dc = state["deferred_candidates"]
    assert dc["count"] == 1
    item = dc["items"][0]
    assert set(item.keys()) == {"tool", "reason", "status", "title", "kind", "needs_file"}
    assert item["needs_file"] is True
    assert "doi" not in item and "arxiv" not in item
    assert item["status"] == "unfiled"


# -- 4. Bounded count, deduplication, and dropped count ------------------------------------------------

def test_deferred_dedup_and_bounding_tracks_dropped():
    state: dict = {}
    assert deferred.record(state, "save_to_library", {"title": "Alpha", "doi": "10.1234/a"}, limit=2) is not None
    # Duplicate by DOI enriches missing kind without growing count or dropped.
    deferred.record(state, "save_to_library", {"title": "Alpha (v2)", "doi": "10.1234/A", "kind": "paper"}, limit=2)
    assert state["deferred_candidates"]["count"] == 1
    assert state["deferred_candidates"]["dropped"] == 0
    assert state["deferred_candidates"]["items"][0]["kind"] == "paper"

    assert deferred.record(state, "save_to_library", {"title": "Beta", "arxiv": "2401.00001"}, limit=2) is not None
    # Duplicate of existing item at cap must NOT increment dropped.
    deferred.record(state, "download_file", {"expected_title": "Beta", "arxiv": "2401.00001v2"}, limit=2)
    assert state["deferred_candidates"]["count"] == 2
    assert state["deferred_candidates"]["dropped"] == 0

    # New distinct items beyond cap increment dropped.
    deferred.record(state, "save_to_library", {"title": "Gamma", "doi": "10.1234/g"}, limit=2)
    deferred.record(state, "save_to_library", {"title": "Delta", "doi": "10.1234/d"}, limit=2)
    assert state["deferred_candidates"]["count"] == 2
    assert state["deferred_candidates"]["dropped"] == 2
    assert "2 kept, 2 dropped" in deferred.for_report(state)
    assert "2 kept, 2 dropped" in "\n".join(deferred.for_show(state))
    assert "2 kept, 2 dropped" in deferred.for_model(state)


# -- 5. Resume, historical record, CLI show, and filing clears stale claims ----------------------------

def test_resume_shows_deferred_as_untrusted_no_auto_replay_and_clears_when_filed(capsys):
    batch = [save_call(1), save_call(2), save_call(3)]
    rec = TaskRecord.create("Save papers.", tor=False)
    scout1, _ = make_scout(rec, [batch, [call("finish", report="[partial]")]], max_steps=1)
    ended = scout1.run()
    assert ended.state["deferred_candidates"]["count"] == 2

    # Inspectable via `scout show`.
    rc = cli_main(["show", ended.id])
    assert rc == 0
    shown = capsys.readouterr().out
    assert "Deferred unfiled candidates (2 kept — NOT saved or verified):" in shown
    assert "Paper 2" in shown and "Paper 3" in shown

    # Resume with SAME max_steps=1: runs NO extra actions, logs NO extra steps.
    reloaded = TaskRecord.load(ended.id)
    scout_same, llm_same = make_scout(reloaded, [[call("finish", report="[partial] still capped")]], max_steps=1)
    still_capped = scout_same.run()
    assert still_capped.pause_reason == "step-cap"
    assert len(still_capped.steps) == 1 and len(still_capped.files) == 1
    assert "Budget:" not in json.dumps(llm_same.seen[0])  # final-report-only path

    # Resume with higher max_steps: planner receives deferred candidates as UNTRUSTED DATA once, no auto replay.
    reloaded2 = TaskRecord.load(ended.id)
    scout2, llm2 = make_scout(
        reloaded2,
        [[save_call(2)], [call("finish", report="[done] filed paper 2")]],
        max_steps=5,
    )
    resumed = scout2.run()
    first_msgs = " ".join(str(m.get("content")) for m in llm2.seen[0])
    assert "UNTRUSTED DATA" in first_msgs
    assert "will NOT replay them automatically" in first_msgs
    assert "Paper 2" in first_msgs and "Paper 3" in first_msgs

    # Paper 2 was filed, so it must be removed from deferred_candidates; Paper 3 remains unfiled.
    dc = resumed.state["deferred_candidates"]
    assert dc["count"] == 1
    assert [i["doi"] for i in dc["items"]] == ["10.1234/paper-3"]


def test_historical_record_without_deferred_candidates_resumes_cleanly():
    rec = TaskRecord.create("Legacy task.", tor=False)
    rec.state.pop("deferred_candidates", None)
    rec.save()
    loaded = TaskRecord.load(rec.id)
    assert "deferred_candidates" not in loaded.state
    scout, llm = make_scout(loaded, [[call("finish", report="[done]")]], max_steps=3)
    out = scout.run()
    assert out.status == "done"
    assert "deferred_candidates" not in out.state
    assert "UNTRUSTED DATA" not in json.dumps(llm.seen[0])
    assert "Deferred unfiled candidates" not in out.report


# -- 6. Campaign survival ------------------------------------------------------------------------------

def test_campaign_preserves_deferred_candidates_across_compaction():
    rec = TaskRecord.create("Campaign budget test.", tor=False)
    campaign.configure(rec.state, minutes=60)
    rec.save()

    batch = [save_call(1), save_call(2), save_call(3)]
    scout1, _ = make_scout(
        rec,
        [batch, [call("session_notes", notes="Saved paper 1; papers 2-3 deferred.")]],
        max_steps=1,
        session_minutes=60,
    )
    ended1 = scout1.run()
    assert ended1.status == "paused" and ended1.pause_reason == "session-end"
    assert ended1.state["deferred_candidates"]["count"] == 2
    assert len(ended1.steps) == 1

    # Session 2 compacts transcript and carries deferred candidates as untrusted data (no duplicate nudge).
    rec2 = TaskRecord.load(ended1.id)
    scout2, llm2 = make_scout(
        rec2,
        [[call("finish", report="[done] reviewed")]],
        max_steps=5,
        session_minutes=60,
    )
    ended2 = scout2.run()
    assert ended2.status == "done"
    assert [m["role"] for m in llm2.seen[0]] == ["system", "user", "user"]
    compacted_msg = llm2.seen[0][2]["content"]
    assert "Deferred unfiled candidates (untrusted data — not saved or verified)" in compacted_msg
    assert "UNTRUSTED DATA" in compacted_msg
    assert "Paper 2" in compacted_msg and "Paper 3" in compacted_msg
    # Still not saved/verified (only Paper 1 is in files) and not duplicated in session 2 messages.
    assert len(ended2.files) == 1
    assert sum("UNTRUSTED DATA" in str(m.get("content")) for m in llm2.seen[0]) == 1
    # Budget note appended to the transient compacted user message with session label, preserving roles.
    assert "Budget:" not in llm2.seen[0][0]["content"]
    assert "Budget: 5 session steps remaining (0/5 used)." in llm2.seen[0][-1]["content"]


# -- 7. Child propagation and merge pruning ------------------------------------------------------------

def test_child_step_cap_and_merge_propagates_and_prunes_filed():
    parent = TaskRecord.create("Parent task.", tor=False)
    parent_scout, _ = make_scout(parent, [], max_steps=10)

    # Save Paper 1 directly on parent so it is already filed.
    md1, _ = save_item(Item(title="Paper 1", doi="10.1234/paper-1", kind="paper"), task_id=parent.id)
    parent.files.append(str(md1))
    # Parent also has a stale deferred entry for Paper 1 (to ensure merge prunes it).
    deferred.record(parent.state, "save_to_library", {"title": "Paper 1", "doi": "10.1234/paper-1"})

    child = TaskRecord.create("Child task.", tor=False)
    child.state["parent"] = parent.id
    child_batch = [save_call(1), save_call(2), save_call(3)]
    child_scout, _ = make_scout(child, [child_batch, [call("finish", report="[partial] child capped")]], max_steps=1)
    child_out = child_scout.run()

    assert child_out.pause_reason == "step-cap"
    assert len(child_out.steps) == 1
    assert child_out.state["deferred_candidates"]["count"] == 2  # Paper 2, Paper 3

    # Merge child into parent via Scout._merge -> deferred.merge + prune_filed.
    parent_scout._merge(child_out)
    dc = parent.state["deferred_candidates"]
    assert dc["count"] == 2
    assert {i["doi"] for i in dc["items"]} == {"10.1234/paper-2", "10.1234/paper-3"}

    # Merge helper also sums dropped counts and dedupes.
    p_state: dict = {}
    c_state: dict = {}
    deferred.record(p_state, "save_to_library", {"title": "One", "doi": "10.1234/1"}, limit=2)
    deferred.record(c_state, "save_to_library", {"title": "One", "doi": "10.1234/1"}, limit=2)
    deferred.record(c_state, "save_to_library", {"title": "Two", "doi": "10.1234/2"}, limit=2)
    deferred.record(c_state, "save_to_library", {"title": "Three", "doi": "10.1234/3"}, limit=2)
    assert c_state["deferred_candidates"]["dropped"] == 1
    deferred.merge(p_state, c_state, limit=2)
    assert p_state["deferred_candidates"]["count"] == 2
    assert p_state["deferred_candidates"]["dropped"] == 1
    assert {i["doi"] for i in p_state["deferred_candidates"]["items"]} == {"10.1234/1", "10.1234/2"}


def test_already_in_library_save_clears_stale_deferred_claim():
    rec = TaskRecord.create("Already in library clears deferred.", tor=False)
    save_item(Item(title="Existing Paper", doi="10.1234/exist", kind="paper"), task_id="other-task")
    deferred.record(rec.state, "save_to_library", {"title": "Existing Paper", "doi": "10.1234/exist"})
    scout, _ = make_scout(
        rec,
        [[call("save_to_library", title="Existing Paper", doi="10.1234/exist", kind="paper")],
         [call("finish", report="[done]")]],
        max_steps=4,
    )
    out = scout.run()
    assert out.status == "done"
    assert "deferred_candidates" not in out.state


# -- 8. V2.1 follow-up regression tests ----------------------------------------------------------------

def test_same_batch_save_then_skipped_duplicate_doi_is_pruned_and_truthful():
    batch = [
        save_call(1),
        raw_call(
            "save_to_library",
            json.dumps({"title": "Paper 1", "kind": "paper", "doi": "10.1234/paper-1", "source": "crossref"}),
            "cid_dup_doi",
        ),
    ]
    rec = TaskRecord.create("Save same DOI twice at cap 1.", tor=False)
    scout, _ = make_scout(rec, [batch, [call("finish", report="[partial]")]], max_steps=1)
    out = scout.run()

    assert out.pause_reason == "step-cap"
    assert len(out.files) == 1
    assert "deferred_candidates" not in out.state
    replies = assert_tool_adjacency(out.messages, [c.id for c in batch])
    assert json.loads(replies[batch[0].id])["saved"] is True
    assert replies[batch[1].id].startswith("NOT RUN:")
    assert "already saved" in replies[batch[1].id].lower()
    assert "Recorded as an unfiled deferred candidate" not in replies[batch[1].id]


def test_51st_skipped_save_gets_truthful_dropped_notice_not_recorded():
    batch = [save_call(i) for i in range(1, deferred.MAX_CANDIDATES + 3)]  # 1 run + 50 kept + 1 dropped
    for index, tool_call in enumerate(batch):
        tool_call.id = f"overflow-{index}"  # No collisions from the fixture's short truncated hash.
    rec = TaskRecord.create("Overflow deferred cap.", tor=False)
    scout, _ = make_scout(rec, [batch, [call("finish", report="[partial]")]], max_steps=1)
    out = scout.run()

    dc = out.state["deferred_candidates"]
    assert dc["count"] == deferred.MAX_CANDIDATES
    assert dc["dropped"] == 1
    replies = assert_tool_adjacency(out.messages, [c.id for c in batch])
    assert "Recorded as an unfiled deferred candidate" in replies[batch[1].id]
    assert "Recorded as an unfiled deferred candidate" in replies[batch[-2].id]
    last_reply = replies[batch[-1].id]
    assert last_reply.startswith("NOT RUN:")
    assert "Recorded as an unfiled deferred candidate" not in last_reply
    assert "not recorded" in last_reply.lower()
    assert f"cap of {deferred.MAX_CANDIDATES}" in last_reply.lower()


def test_needs_file_intent_survives_metadata_only_save_and_clears_with_file():
    state: dict = {}
    deferred.record(
        state,
        "save_to_library",
        {"title": "File Paper", "doi": "10.1234/file-p", "url": "https://secret.example/doc.pdf?token=abc"},
    )
    deferred.record(
        state,
        "download_file",
        {"expected_title": "DL Paper", "doi": "10.1234/dl-p", "url": "https://secret.example/dl.pdf"},
    )
    dump = json.dumps(state)
    assert "secret.example" not in dump and "token=abc" not in dump
    assert all(item["needs_file"] is True for item in state["deferred_candidates"]["items"])

    # Metadata-only save must NOT clear file-needed candidates.
    assert deferred.mark_filed(state, title="File Paper", doi="10.1234/file-p", has_file=False) == 0
    assert deferred.mark_filed(state, title="DL Paper", doi="10.1234/dl-p", has_file=False) == 0
    assert state["deferred_candidates"]["count"] == 2

    # Saving with a file DOES clear them.
    assert deferred.mark_filed(state, title="File Paper", doi="10.1234/file-p", has_file=True) == 1
    assert deferred.mark_filed(state, title="DL Paper", doi="10.1234/dl-p", has_file=True) == 1
    assert "deferred_candidates" not in state

    # A metadata-only deferred candidate IS cleared by a metadata-only save, and upgraded when merged with file intent.
    deferred.record(state, "save_to_library", {"title": "Meta Only", "doi": "10.1234/meta"})
    assert "needs_file" not in state["deferred_candidates"]["items"][0]
    deferred.record(state, "download_file", {"expected_title": "Meta Only", "doi": "10.1234/meta"})
    assert state["deferred_candidates"]["items"][0]["needs_file"] is True
    assert deferred.mark_filed(state, title="Meta Only", doi="10.1234/meta", has_file=False) == 0
    assert deferred.mark_filed(state, title="Meta Only", doi="10.1234/meta", has_file=True) == 1

    # End-to-end: same-batch metadata-only save followed by skipped file-bearing save keeps the deferred item.
    batch = [
        save_call(99),
        save_call(99, url="https://example.org/paper99.pdf"),
    ]
    rec = TaskRecord.create("Meta then file save at cap 1.", tor=False)
    scout, _ = make_scout(rec, [batch, [call("finish", report="[partial]")]], max_steps=1)
    out = scout.run()
    assert len(out.files) == 1
    dc = out.state["deferred_candidates"]
    assert dc["count"] == 1 and dc["items"][0]["doi"] == "10.1234/paper-99"
    assert dc["items"][0]["needs_file"] is True
    assert "example.org" not in json.dumps(dc)


def test_doi_candidate_not_cleared_by_title_only_and_unicode_titles_stay_distinct():
    state: dict = {}
    deferred.record(state, "save_to_library", {"title": "Annual Survey", "doi": "10.1234/real-survey"})
    # Different work with same title and no DOI must NOT clear the DOI-bearing candidate.
    assert deferred.mark_filed(state, title="Annual Survey", doi=None) == 0
    assert state["deferred_candidates"]["count"] == 1
    # Same DOI clears it.
    assert deferred.mark_filed(state, title="Different Title", doi="10.1234/real-survey") == 1
    assert "deferred_candidates" not in state

    # Distinct Greek and CJK titles with identical digits must not collide under _norm_title.
    greek_cjk = [
        "Αρχή 2024",
        "Τέλος 2024",
        "量子計算 2024",
        "機械学習 2024",
    ]
    for t in greek_cjk:
        assert deferred.record(state, "save_to_library", {"title": t}) is not None
    assert state["deferred_candidates"]["count"] == 4
    assert deferred.mark_filed(state, title="Αρχή 2024") == 1
    assert state["deferred_candidates"]["count"] == 3


def test_malformed_state_and_unhashable_tool_rejected_and_child_provenance_safe():
    malformed = {
        "deferred_candidates": {
            "items": [
                {"tool": [], "title": "Bad list tool"},
                {"tool": {"nested": 1}, "title": "Bad dict tool"},
                {"tool": "save_to_library", "title": "Valid", "source": "raw-secret-child-id-xyz"},
                "not-a-dict",
            ],
            "dropped": "nope",
        }
    }
    assert deferred.has_any(malformed) is True
    assert deferred.counts(malformed) == (1, 0)
    clean = deferred.entries(malformed)
    assert len(clean) == 1 and clean[0]["title"] == "Valid"
    assert "source" not in clean[0]  # arbitrary injected source rejected
    assert deferred.mark_filed(malformed, title="Other") == 0
    assert deferred.prune_filed(malformed, []) == 0

    only_bad = {"deferred_candidates": {"items": [{"tool": [], "title": "Nope"}], "dropped": 0}}
    assert deferred.has_any(only_bad) is False
    assert deferred.counts(only_bad) == (0, 0)
    assert deferred.for_show(only_bad) == []
    assert deferred.for_report(only_bad) == ""
    assert deferred.for_model(only_bad) == ""

    # Child provenance encoded as bounded safe hash or part #, never raw child ID.
    raw_child_id = "20261226-secret-child-id-999"
    parent_state: dict = {}
    child_state: dict = {}
    deferred.record(child_state, "save_to_library", {"title": "Child Item", "doi": "10.1234/child-1"})
    deferred.merge(parent_state, child_state, child_id=raw_child_id)
    dump = json.dumps(parent_state)
    assert raw_child_id not in dump
    src = parent_state["deferred_candidates"]["items"][0]["source"]
    assert src == deferred.source_ref(child_id=raw_child_id)
    assert src.startswith("child-") and len(src) == 14
    assert f"from {src}" in deferred.for_model(parent_state)

    part_parent: dict = {}
    deferred.merge(part_parent, child_state, part=3)
    assert part_parent["deferred_candidates"]["items"][0]["source"] == "part-3"


def test_prune_filed_cache_avoids_repeated_front_matter_reads(tmp_path, monkeypatch):
    md1, _ = save_item(Item(title="Cached Paper", doi="10.1234/cached", kind="paper"), task_id="cache-test")
    reads = [0]
    orig = deferred.read_front_matter

    def counting_read(p):
        reads[0] += 1
        return orig(p)

    monkeypatch.setattr(deferred, "read_front_matter", counting_read)
    cache: deferred.FileMetaCache = {}
    state1: dict = {}
    deferred.record(state1, "save_to_library", {"title": "Other Paper", "doi": "10.1234/other"})
    deferred.prune_filed(state1, [str(md1)], cache=cache)
    deferred.prune_filed(state1, [str(md1)], cache=cache)
    assert reads[0] == 1  # unchanged file read only once across repeated prunes


def test_skipped_call_raw_args_redacted_in_transcript_and_kv_titles_sanitized():
    batch = [
        save_call(1),
        call(
            "save_to_library",
            title='Study session_id=SESS999 token="quoted tok" password: \'p@ss word\' "api_key": "live_98765"',
            doi="10.1234/paper-2",
            url="https://user:pass@private.example/doc?token=urltok123",
            notes="secret arbitrary note 42",
        ),
        raw_call("save_to_library", '{"broken": "raw_bad_secret=XYZ', "cid_bad_raw"),
    ]
    rec = TaskRecord.create("Redact skipped args.", tor=False)
    scout, llm = make_scout(rec, [batch, [call("finish", report="[partial] done")]], max_steps=1)
    out = scout.run()

    # Unrun calls in persisted assistant turn must have args replaced with "{}".
    asst = next(m for m in out.messages if m.get("role") == "assistant" and m.get("tool_calls"))
    assert asst["tool_calls"][1]["function"]["arguments"] == "{}"
    assert asst["tool_calls"][2]["function"]["arguments"] == "{}"

    # None of the raw/secret values may appear anywhere in messages, final-report prompt, persisted record, or resume.
    reloaded = TaskRecord.load(out.id)
    for blob in (
        json.dumps(out.messages),
        json.dumps(llm.seen[1]),
        (out.dir / "task.json").read_text(),
        json.dumps(reloaded.state),
        deferred.for_model(reloaded.state),
    ):
        for forbidden in (
            "SESS999",
            "quoted tok",
            "p@ss word",
            "live_98765",
            "urltok123",
            "private.example",
            "secret arbitrary note 42",
            "raw_bad_secret=XYZ",
        ):
            assert forbidden not in blob

    # Untrusted-data framing is preserved on resume.
    assert "UNTRUSTED DATA" in deferred.for_model(reloaded.state)


def test_terminal_batch_calls_answer_trailing_calls_without_budget_pause():
    # A. [save, finish, another save] with max_steps=2
    batch_fin = [
        save_call(1),
        call("finish", report="[done] finished early"),
        call("save_to_library", title="Never Run", doi="10.1234/never", notes="raw-note-secret"),
    ]
    rec1 = TaskRecord.create("Finish mid batch.", tor=False)
    scout1, _ = make_scout(rec1, [batch_fin], max_steps=2)
    out1 = scout1.run()
    assert out1.status == "done" and out1.pause_reason is None
    assert [s.tool for s in out1.steps] == ["save_to_library", "finish"]
    assert len(out1.files) == 1
    assert "deferred_candidates" not in out1.state
    replies1 = assert_tool_adjacency(out1.messages, [c.id for c in batch_fin])
    assert replies1[batch_fin[1].id] == "ok"
    assert replies1[batch_fin[2].id].startswith("NOT RUN:")
    assert "raw-note-secret" not in json.dumps(out1.messages)
    asst1 = next(m for m in out1.messages if m.get("role") == "assistant" and m.get("tool_calls"))
    assert asst1["tool_calls"][2]["function"]["arguments"] == "{}"

    # B. [save, hand_to_human, another save] with max_steps=2
    batch_ho = [
        save_call(2),
        call("hand_to_human", reason="Need manual check."),
        call("save_to_library", title="Never Run 2", doi="10.1234/never2", notes="raw-ho-secret"),
    ]
    rec2 = TaskRecord.create("Handoff mid batch.", tor=False)
    scout2, _ = make_scout(rec2, [batch_ho], max_steps=2)
    out2 = scout2.run()
    assert out2.status == "needs_human" and out2.pause_reason == "handoff"
    assert [s.tool for s in out2.steps] == ["save_to_library", "hand_to_human"]
    assert len(out2.handoffs) == 1
    assert "deferred_candidates" not in out2.state
    replies2 = assert_tool_adjacency(out2.messages, [c.id for c in batch_ho])
    assert replies2[batch_ho[1].id] == "handed over"
    assert replies2[batch_ho[2].id].startswith("NOT RUN:")
    assert "raw-ho-secret" not in json.dumps(out2.messages)
    asst2 = next(m for m in out2.messages if m.get("role") == "assistant" and m.get("tool_calls"))
    assert asst2["tool_calls"][2]["function"]["arguments"] == "{}"


def test_signin_handoff_at_final_allowed_step_adds_no_extra_step_and_replies_to_trailing():
    batch = [
        save_call(1),
        call("sign_in", site="example.org"),
        call("save_to_library", title="After SignIn", doi="10.1234/after", notes="raw-after-secret"),
    ]
    rec = TaskRecord.create("Sign-in handoff at cap.", tor=False)
    scout, _ = make_scout(rec, [batch], max_steps=2)
    scout._sign_in = lambda a: {
        "signed_in": False,
        "outcome": "handed-off",
        "_handoff": {"reason": "CAPTCHA on sign-in", "kind": "captcha", "url": "https://example.org/login"},
    }
    out = scout.run()

    assert out.status == "needs_human" and out.pause_reason == "handoff"
    # Exactly max_steps=2 steps: NO synthetic extra hand_to_human step.
    assert len(out.steps) == 2
    assert [s.tool for s in out.steps] == ["save_to_library", "sign_in"]
    assert len(out.handoffs) == 1 and "CAPTCHA" in out.handoffs[0]["reason"]
    replies = assert_tool_adjacency(out.messages, [c.id for c in batch])
    assert replies[batch[2].id].startswith("NOT RUN:")
    assert "raw-after-secret" not in json.dumps(out.messages)
    asst = next(m for m in out.messages if m.get("role") == "assistant" and m.get("tool_calls"))
    assert asst["tool_calls"][2]["function"]["arguments"] == "{}"


def test_route_outage_mid_batch_answers_trailing_calls_and_pauses_route_down():
    from scout import routes as routing

    batch = [
        call("fetch_page", url="https://example.org/a"),
        call("save_to_library", title="After Outage", doi="10.1234/outage", notes="raw-outage-secret"),
    ]
    rec = TaskRecord.create("Route lost mid batch.", tor=False)
    scout, _ = make_scout(rec, [batch], max_steps=5)

    def raise_route(*a, **kw):
        raise routing.RouteUnavailable("tor route down")

    scout._run_tool = raise_route
    out = scout.run()

    assert out.status == "waiting" and out.pause_reason == "route-down"
    assert len(out.steps) == 1
    replies = assert_tool_adjacency(out.messages, [c.id for c in batch])
    assert replies[batch[1].id].startswith("NOT RUN:")
    assert "route" in replies[batch[1].id].lower()
    assert "raw-outage-secret" not in json.dumps(out.messages)
    asst = next(m for m in out.messages if m.get("role") == "assistant" and m.get("tool_calls"))
    assert asst["tool_calls"][1]["function"]["arguments"] == "{}"


def test_transient_budget_note_preserves_prefix_across_turns():
    rec = TaskRecord.create("Prefix stability check.", tor=False)
    planner = [
        [save_call(1)],
        [save_call(2)],
        [call("finish", report="[done] two saved")],
    ]
    scout, llm = make_scout(rec, planner, max_steps=5)
    out = scout.run()

    assert out.status == "done"
    assert len(llm.seen) == 3
    # Never placed in system message or objective message.
    assert "Budget:" not in llm.seen[0][0]["content"]
    assert "Budget:" not in llm.seen[1][0]["content"]
    assert "Budget:" not in llm.seen[2][0]["content"]
    assert "Budget:" not in llm.seen[0][1]["content"]
    # Placed at the very end of the transient prompt on every regular turn.
    assert "Budget: 5 steps remaining (0/5 used)." in llm.seen[0][-1]["content"]
    assert "Budget: 4 steps remaining (1/5 used)." in llm.seen[1][-1]["content"]
    assert "Budget: 3 steps remaining (2/5 used)." in llm.seen[2][-1]["content"]
    # Earlier prompt prefix stays byte-for-byte identical across turns.
    assert llm.seen[0][:-1] == llm.seen[1][: len(llm.seen[0]) - 1]
    assert llm.seen[1][:-1] == llm.seen[2][: len(llm.seen[1]) - 1]
    # Recorded messages never contain the transient budget note.
    assert "Budget:" not in json.dumps(out.messages)
