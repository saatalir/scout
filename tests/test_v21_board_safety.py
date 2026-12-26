"""V2.1 board hardening regressions: resolver URL/credential sanitization, parallel=1 wait reacquire
hard-deadline unwinding, durable on_attempt persistence (including retries), malformed persisted row
validation/stale cleanup, and hard 3500-char live view bounds with 32 long claims."""

from __future__ import annotations

import copy
import json
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

import httpx
import pytest

from scout import agent, redact, team
from scout.resilience import Deadline, RetryPolicy
from scout.subtasks import Part, PartStopped
from scout.task import TaskRecord
from test_phase1 import call, handler
from timing import SLOW, TEST_BROWSER_TIMEOUT, wait_for


@contextmanager
def offline_client(_routes=None):
    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as c:
        yield c


def _turn(turn):
    msg = (SimpleNamespace(content="", tool_calls=turn) if isinstance(turn, list)
           else SimpleNamespace(content=turn, tool_calls=None))
    return SimpleNamespace(
        message=msg,
        text=msg.content or "",
        tool_calls=list(msg.tool_calls or []),
        raw=SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop")]),
    )


class ScriptedLLM:
    """Thread-safe fake model tracking peak concurrency, turn counts, and call hooks."""

    def __init__(self, scripts: dict[str, list], *, on_call=None):
        self.scripts = {k: list(v) for k, v in scripts.items()}
        self.on_call = on_call
        self.lock = threading.Lock()
        self.active = 0
        self.peak = 0
        self.turn_counts: dict[str, int] = {}

    def _key(self, messages: list[dict]) -> str:
        objective = messages[1]["content"]
        for k in self.scripts:
            if k.startswith("A first") and k in objective:
                return k
        for k in self.scripts:
            if objective.startswith(k):
                return k
        raise KeyError(f"no script for objective: {objective[:120]!r}")

    def chat(self, role, messages, **kw):
        if role == "extractor":
            return _turn('{"claims": [], "items": []}')
        key = self._key(messages)
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
            idx = self.turn_counts.get(key, 0)
            self.turn_counts[key] = idx + 1
            turn = self.scripts[key].pop(0) if self.scripts[key] else [call("finish", report="done")]
        try:
            if self.on_call is not None:
                self.on_call(key, idx, messages)
            if callable(turn):
                turn = turn(messages, idx)
        finally:
            with self.lock:
                self.active -= 1
        return _turn(turn)


def _team_parent(objective: str = "Survey hydrogen storage.") -> TaskRecord:
    rec = TaskRecord.create(objective, routes=["direct"])
    rec.state["team_mode"] = True
    rec.save()
    return rec


# -- 1. Resolver URL parsing, DOI/arXiv validation & sensitive material stripping --------------------------------

def test_resolver_url_parsing_strips_query_fragments_and_preserves_legitimate_ids():
    # DOI resolver URLs with query strings and fragments strip sensitive parts while preserving the DOI
    for raw in (
        "https://doi.org/10.1234/paper?token=sample-secret",
        "https://dx.doi.org/10.1234/paper#secret-frag",
        "https://doi.org/10.1234/paper?token=sample-secret#secret-frag",
        "HTTPS://DOI.ORG/10.1234/Paper?token=sample-secret",
        "doi:10.1234/paper",
        "10.1234/paper",
    ):
        sid, replaced = team.normalize_source_id(raw)
        ck, ck_rep = team.normalize_claim_key(raw)
        assert sid == "doi:10.1234/paper" and replaced is False
        assert ck == "doi:10.1234/paper" and ck_rep is False

    # Legitimate complex DOIs (encoded slash, parentheses, colons, underscores) are preserved cleanly
    sid_slash, rep_slash = team.normalize_source_id("https://doi.org/10.1234/foo%2Fbar?token=sample-secret")
    assert sid_slash == "doi:10.1234/foo/bar" and rep_slash is False
    sici = "https://doi.org/10.1002/(SICI)1097-0258(19980815)17:15/16?token=sample-secret"
    sid_sici, rep_sici = team.normalize_source_id(sici)
    assert sid_sici == "doi:10.1002/(sici)1097-0258(19980815)17:15/16" and rep_sici is False

    # arXiv resolver URLs with query strings and fragments strip sensitive parts while preserving arXiv id
    for raw, expected in (
        ("https://arxiv.org/abs/2401.12345v2?token=sample-secret#sec2", "arxiv:2401.12345"),
        ("https://arxiv.org/pdf/hep-th/9901001v1.pdf?download=1#page=2", "arxiv:hep-th/9901001"),
        ("https://www.arxiv.org/abs/2401.12345?auth=sample-secret", "arxiv:2401.12345"),
        ("arxiv:2401.12345v3", "arxiv:2401.12345"),
        ("2401.12345", "arxiv:2401.12345"),
    ):
        sid, replaced = team.normalize_source_id(raw)
        ck, ck_rep = team.normalize_claim_key(raw)
        assert sid == expected and replaced is False
        assert ck == expected and ck_rep is False

    # Legitimate opaque/standard references are preserved
    for raw, expected in (
        ("pmid:12345678", "pmid:12345678"),
        ("isbn:978-0-123456-47-2", "isbn:978-0-123456-47-2"),
        ("zenodo:987654", "zenodo:987654"),
        ("ref:item-42", "ref:item-42"),
        ("work:shared-1", "work:shared-1"),
    ):
        sid, replaced = team.normalize_source_id(raw)
        assert sid == expected and replaced is False

    # Prose preserves legitimate identifiers and sentence punctuation while stripping resolver queries/fragments
    prose = team.clean_text(
        "Did you check doi:10.1234/paper? See (https://doi.org/10.1234/paper?token=sample-secret#frag) "
        "and https://arxiv.org/abs/2401.12345v2?auth=sample-secret#sec1 plus pmid:12345678.",
        300,
    )
    assert "sample-secret" not in prose and "token=" not in prose and "#frag" not in prose and "#sec1" not in prose
    assert "doi:10.1234/paper?" in prose
    assert "(doi:10.1234/paper)" in prose
    assert "arxiv:2401.12345" in prose
    assert "pmid:12345678" in prose


def test_sensitive_material_and_invalid_paths_removed_across_board_prose_projections_and_recovery():
    sensitive_inputs = [
        "https://doi.org/10.1234/paper%3Ftoken=sample-secret",
        "https://doi.org/10.1234/paper%253Ftoken%253Dsample-secret",
        "https://doi.org/10.1234/paper%23sample-secret",
        "https://doi.org/10.1234/alice:sample-pass@paper",
        "https://doi.org/10.1234/alice%3Asample-pass%40paper",
        "https://alice:sample-pass@doi.org/10.1234/paper?token=sample-secret",
        "https://alice%3Asample-pass%40doi.org/10.1234/paper",
        "https://doi.org@evil.example/10.1234/paper?token=sample-secret",
        "https://doi.org:8443/10.1234/paper?token=sample-secret",
        "https://doi.org//10.1234/paper",
        "https://doi.org/10.1234/../sample-secret",
        "https://arxiv.org/abs/2401.12345/extra?token=sample-secret",
        "https://arxiv.org/abs/2401.12345%3Ftoken=sample-secret",
        "https://arxiv.org/abs/2401.12345.pdf",
        "https://alice:sample-pass@arxiv.org/abs/2401.12345",
        "doi:10.1234/paper?token=sample-secret#frag",
        "doi:10.1234/paper%3Ftoken=sample-secret",
        "arxiv:2401.12345?token=sample-secret#frag",
        "ref:paper?token=sample-secret",
        "ref:paper%3Ftoken=sample-secret",
        "work:alice:sample-pass@internal.example",
        "work:alice%3Asample-pass%40internal.example",
    ]
    for raw in sensitive_inputs:
        sid, _ = team.normalize_source_id(raw)
        ck, _ = team.normalize_claim_key(raw)
        assert sid.startswith("ref:"), f"{raw!r} must become opaque ref, got {sid!r}"
        assert ck.startswith("ref:"), f"{raw!r} must become opaque claim key, got {ck!r}"
        for leaked in ("sample-secret", "sample-pass", "alice", "token", "evil.example", "internal.example", "%3f", "%40"):
            assert leaked not in sid.lower(), f"leaked {leaked!r} in source_id {sid!r} from {raw!r}"
            assert leaked not in ck.lower(), f"leaked {leaked!r} in claim_key {ck!r} from {raw!r}"

    # Prose sanitization strips raw and escaped credentials, scheme-relative URLs, and attached queries/fragments
    prose_cases = [
        "See https://doi.org/10.1234/paper?token=sample-secret#frag",
        "See https://doi.org/10.1234/paper%3Ftoken=sample-secret",
        "See https://arxiv.org/abs/2401.12345v2?token=sample-secret#frag",
        "See https://alice:sample-pass@doi.org/10.1234/paper",
        "See https://alice%3Asample-pass%40doi.org/10.1234/paper",
        "See alice:sample-pass@internal.example/doc?token=sample-secret",
        "See alice%3Asample-pass%40internal.example/doc",
        "See sample-pass%40doi.org/10.1234/paper",
        "See //alice:sample-pass@evil.example/doc?token=sample-secret",
        "See doi:10.1234/paper?token=sample-secret#frag",
        "See doi:10.1234/paper%3Ftoken=sample-secret",
        "See arxiv:2401.12345?token=sample-secret#frag",
        "See 2401.12345#sample-secret",
        "See report.pdf?token=sample-secret",
        "See report.pdf%3Ftoken%3Dsample-secret",
    ]
    for raw in prose_cases:
        cleaned = team.clean_text(raw, 240)
        for leaked in ("sample-secret", "sample-pass", "alice", "token", "evil.example", "internal.example"):
            assert leaked not in cleaned.lower(), f"leaked {leaked!r} in prose {cleaned!r} from {raw!r}"

    # Verify live TeamSession post/gap/claim/update/recruit + task.json + for_model + prompt_message + recovery
    rec = _team_parent("Check DOI resolver safety.")
    secrets = redact.attach(rec)

    def persist(snap, rev):
        rec.state["team_board"] = snap
        rec.save()

    session = team.TeamSession(rec.state, [Part(1, "salt cavern storage"), Part(2, "LOHC carriers")],
                               parallel=2, secrets=secrets, persist=persist)
    p1 = session.next_to_start()
    h1 = session.worker_handle(p1)

    res_post = h1.call({
        "action": "post",
        "source_id": "https://doi.org/10.1234/paper?token=sample-secret#frag",
        "summary": "Found https://doi.org/10.1234/paper?token=sample-secret and alice%3Asample-pass%40evil.example/p",
    })
    assert res_post["ok"] and res_post["source_id"] == "doi:10.1234/paper"
    res_gap = h1.call({
        "action": "gap",
        "topic": "Check https://arxiv.org/abs/2401.12345v2?token=sample-secret",
        "detail": "Compare https://alice:sample-pass@doi.org/10.1234/paper",
        "source_ids": [
            "https://doi.org/10.1234/paper?token=sample-secret",
            "https://doi.org/10.1234/paper%3Ftoken=sample-secret",
            "https://arxiv.org/abs/2401.12345v2?auth=sample-secret#sec",
        ],
    })
    assert res_gap["ok"]
    assert res_gap["source_ids"][0] == "doi:10.1234/paper"
    assert res_gap["source_ids"][1].startswith("ref:")
    assert res_gap["source_ids"][2] == "arxiv:2401.12345"

    res_claim = h1.call({
        "action": "claim",
        "target": "https://doi.org/10.1234/paper?token=sample-secret",
        "label": "Fetch https://alice:sample-pass@evil.example/doc?token=sample-secret",
    })
    assert res_claim["ok"] and res_claim["key"] == "doi:10.1234/paper"

    session.close()
    disk_text = (rec.dir / "task.json").read_text()
    for leaked in ("sample-secret", "sample-pass", "alice", "token=", "evil.example"):
        assert leaked not in disk_text.lower()

    # Dirty persisted state: both for_model (read-only projection) and release_stale (recovery) strip sensitive data
    now = time.time()
    dirty_state = {
        "team_mode": True,
        "team_board": {
            "version": 1,
            "fanout": 1,
            "next_part": 2,
            "next_finding": 2,
            "next_gap": 2,
            "next_recruit": 2,
            "revision": 3,
            "active_run_id": None,
            "updated_at": now,
            "parts": {
                "p1": {
                    "part_id": "p1", "n": 1, "fanout": 1, "origin": "planned", "parent_part_id": None,
                    "question": "Check https://doi.org/10.1234/paper?token=sample-secret",
                    "handoff": "alice%3Asample-pass%40evil.example/h",
                    "status": "done", "detail": "see https://arxiv.org/abs/2401.12345?token=sample-secret",
                    "waiting_for": None, "task_id": "t1", "saved": 0, "steps": 1, "updated_at": now, "run_id": None,
                },
            },
            "findings": [{
                "id": "f1", "part_id": "p1", "kind": "discovery", "rev": 1, "at": now,
                "source_id": "https://doi.org/10.1234/paper?token=sample-secret",
                "summary": "See https://doi.org/10.1234/paper?token=sample-secret and alice:sample-pass@evil.example/x",
            }],
            "gaps": [{
                "id": "g1", "part_id": "p1", "kind": "gap", "status": "open", "resolved_by": None, "rev": 2, "at": now,
                "topic": "Gap https://arxiv.org/abs/2401.12345?token=sample-secret",
                "detail": "Note doi:10.1234/paper%3Ftoken=sample-secret",
                "source_ids": ["https://doi.org/10.1234/paper?token=sample-secret"],
            }],
            "claims": {
                "raw-secret-key": {
                    "key": "https://doi.org/10.1234/paper?token=sample-secret",
                    "label": "alice:sample-pass@evil.example/c",
                    "kind": "source", "owner": "p1", "run_id": "old", "independent_check": False,
                    "claimed_at": now - 5, "expires_at": now + 600, "rev": 3,
                },
            },
            "recruits": [{
                "id": "r1", "by_part_id": "p1", "status": "refused", "assigned_part_id": None, "rev": 3, "at": now,
                "question": "Follow https://doi.org/10.1234/paper?token=sample-secret",
                "handoff": "alice%3Asample-pass%40evil.example/r",
                "reason": "see https://evil.example/r?token=sample-secret",
            }],
            "revisions": [{
                "rev": 3, "at": now, "part_id": "p1", "op": "finding",
                "target": "https://doi.org/10.1234/paper?token=sample-secret",
                "summary": "posted https://alice:sample-pass@evil.example/p?token=sample-secret",
            }],
            "revisions_dropped": 0, "findings_dropped": 0, "gaps_dropped": 0,
        },
    }
    snap_before = copy.deepcopy(dirty_state)
    view = team.for_model(dirty_state, now=now)
    assert dirty_state == snap_before, "for_model must never mutate state"
    view_text = json.dumps(view, ensure_ascii=False)
    prompt_text = team.prompt_message(dirty_state, now=now)[0]["content"]
    for proj in (view_text, prompt_text):
        for leaked in ("sample-secret", "sample-pass", "alice", "token=", "evil.example"):
            assert leaked not in proj.lower()
    assert view["findings"][0]["source_id"] == "doi:10.1234/paper"
    assert view["claims"][0]["key"] == "doi:10.1234/paper"

    assert team.release_stale(dirty_state, now=now) is True
    recovered_text = json.dumps(dirty_state["team_board"], ensure_ascii=False)
    for leaked in ("sample-secret", "sample-pass", "alice", "token=", "evil.example"):
        assert leaked not in recovered_text.lower()
    assert dirty_state["team_board"]["findings"][0]["source_id"] == "doi:10.1234/paper"
    assert dirty_state["team_board"]["claims"] == {}


# -- 2. Reacquire loop honors hard deadline at parallel=1 without new model turn or deadlock --------------------

@pytest.mark.parametrize("filed", [False, True])
def test_wait_reacquire_honors_hard_deadline_at_parallel_one_without_new_model_turn_or_deadlock(monkeypatch, filed):
    monkeypatch.setenv("SCOUT_ENGINE_SLOTS", "1")
    monkeypatch.setattr(team, "WAIT_DEADLINE_RESERVE", 0.02)
    monkeypatch.setattr(team, "WAIT_POLL_CAP", 0.02)

    rec = _team_parent("Survey hydrogen storage with strict parallel=1 deadline.")
    p2_started = threading.Event()
    p2_finished_at = [0.0]
    p1_unwound_while_p2_active = [False]
    checkpoints = []
    original_save = TaskRecord.save

    def capture_terminal(record):
        original_save(record)
        if record.state.get("parent") and record.pause_reason == "wall":
            checkpoints.append(TaskRecord.load(record.id))

    monkeypatch.setattr(TaskRecord, "save", capture_terminal)

    def p2_hold_slot(messages, idx):
        p2_started.set()
        # Hold the single slot well past p1's ~0.24s hard deadline
        deadline_end = time.monotonic() + 0.70 * SLOW
        while time.monotonic() < deadline_end:
            time.sleep(0.02)
            board = TaskRecord.load(rec.id).state.get("team_board") or {}
            p1_row = (board.get("parts") or {}).get("p1") or {}
            if p1_row.get("status") in team.TERMINAL_STATUSES:
                p1_unwound_while_p2_active[0] = True
        p2_finished_at[0] = time.monotonic()
        return [call("finish", report="p2 completed safely")]

    llm = ScriptedLLM({
        "Survey hydrogen": [
            [call("research_subtasks", subtasks=["salt cavern storage sites", "LOHC hydrogen carrier options"])],
            [call("finish", report="[partial] p1 hit deadline while reacquiring, p2 finished")],
        ],
        "salt cavern storage sites\n": [
            [
                *([call("save_to_library", title="Salt study", doi="10.1234/first", kind="paper")] if filed else []),
                call("team_work", action="claim", target="doi:10.1/salt", ttl_seconds=300),
                call("team_work", action="wait", wait_for="board", seconds=0.05, detail="waiting for sibling"),
                call("save_to_library", title="Later study", doi="10.1234/later", kind="paper"),
            ],
            # Must NEVER be reached: p1's deadline expires while p2 holds the single slot!
            [call("finish", report="UNEXPECTED NEW MODEL TURN AFTER DEADLINE")],
        ],
        "LOHC hydrogen carrier options\n": [p2_hold_slot],
    })

    # Give p1 (scout-sub-1) a tight ~0.24s hard deadline and parent/p2 plenty of time (5 minutes)
    s = agent.Scout(rec, llm=llm, client_factory=offline_client,
                    model_policy=RetryPolicy(attempts=2, base=0, sleep=lambda _: None))
    monkeypatch.setattr(s, "_parallel", lambda: 1)
    monkeypatch.setattr(
        s, "_sub_minutes",
        lambda: (0.004 * SLOW) if threading.current_thread().name == "scout-sub-1" else 5.0,
    )

    t0 = time.monotonic()
    out = s.run()
    elapsed = time.monotonic() - t0

    assert out.status == "done"
    assert p2_started.is_set()
    assert elapsed < 8 * SLOW, f"wait reacquire deadlocked or hung ({elapsed:.2f}s)"
    assert llm.peak == 1, f"parallel=1 concurrency violated (peak={llm.peak})"
    assert llm.turn_counts["salt cavern storage sites\n"] == 1, (
        f"p1 must unwind terminally without any new model turn (got {llm.turn_counts['salt cavern storage sites\n']})"
    )
    assert p1_unwound_while_p2_active[0], "p1 should unwind at its deadline while p2 still holds the slot"

    tool_res = json.loads(next(m["content"] for m in out.messages if m["role"] == "tool"))
    by_id = {p["part_id"]: p for p in tool_res["parts"]}
    status = "partial" if filed else "failed"
    assert by_id["p1"]["status"] == status
    assert "deadline" in by_id["p1"]["summary"].lower() or "time budget" in by_id["p1"]["summary"].lower()
    assert by_id["p2"]["status"] == "done"
    assert tool_res["team"][status] == 1 and tool_res["team"]["done"] == 1

    # Child record on disk must be terminal (not stuck at running) and claims must be released
    p1_child = TaskRecord.load(by_id["p1"]["task_id"])
    assert p1_child.status == status and p1_child.pause_reason == "wall"
    assert len(out.files) == int(filed) and p1_child.files == out.files
    first = checkpoints[0]
    assert first.steps == p1_child.steps and first.messages == p1_child.messages
    assert first.state["deferred_candidates"] == p1_child.state["deferred_candidates"]
    assert p1_child.steps[-1].tool == "team_work" and not p1_child.steps[-1].ok
    assert [row["doi"] for row in out.state["deferred_candidates"]["items"]] == ["10.1234/later"]
    replies = [m for m in p1_child.messages if m["role"] == "tool"]
    assert len(replies) == len(p1_child.steps) + 1 and replies[-1]["content"].startswith("NOT RUN")
    assert out.state["team_board"]["claims"] == {}
    assert out.state["team_board"]["parts"]["p1"]["status"] == status
    assert out.state["team_board"]["parts"]["p2"]["status"] == "done"


def test_wait_reacquire_deadline_wakes_other_waiters_and_preserves_normal_bounded_wait(monkeypatch):
    monkeypatch.setattr(team, "WAIT_DEADLINE_RESERVE", 0.0)
    monkeypatch.setattr(team, "WAIT_POLL_CAP", 0.02)

    # Scenario A: At parallel=1, p1 waits past its deadline while p2 holds slot; p1 unwinds cleanly,
    # releases its claim, and leaves scheduler state completely clean with no deadlock.
    clock = [100.0]
    state: dict = {"team_mode": True}
    p1_obj, p2_obj = Part(1, "salt cavern storage"), Part(2, "LOHC carriers")
    session = team.TeamSession(state, [p1_obj, p2_obj], parallel=1,
                               clock=lambda: clock[0], mono=lambda: clock[0])
    p1 = session.next_to_start()
    h1 = session.worker_handle(p1)
    assert h1.call({"action": "claim", "target": "doi:10.1/salt", "ttl_seconds": 120})["ok"]

    p1_dl = Deadline(0.5, clock=lambda: clock[0])
    p1_exc: list[BaseException] = []

    def run_p1_wait():
        try:
            h1.call({"action": "wait", "wait_for": "board", "seconds": 0.1}, deadline=p1_dl)
        except BaseException as exc:  # noqa: BLE001
            p1_exc.append(exc)

    t1 = threading.Thread(target=run_p1_wait, daemon=True)
    t1.start()

    # Wait until p1 releases slot, then p2 acquires the single slot
    wait_for(lambda: session.is_parked(p1), what="p1 parked in wait")
    p2 = session.next_to_start()
    assert p2 is p2_obj
    session.parent_tick()

    # Advance past p1's wait timeout (0.1s) -> p1 moves to reacquire queue, still blocked by p2
    clock[0] += 0.2
    with session._cond:
        session._cond.notify_all()
    wait_for(lambda: "p1" in session._reacquire_queue, what="p1 in reacquire queue")
    assert t1.is_alive()

    # Advance past p1's hard deadline (0.5s) while p2 STILL holds the single slot
    clock[0] += 0.5
    with session._cond:
        session._cond.notify_all()
    t1.join(TEST_BROWSER_TIMEOUT)
    assert not t1.is_alive(), "p1 must unwind immediately on hard deadline even while p2 holds slot"
    assert len(p1_exc) == 1 and isinstance(p1_exc[0], PartStopped)
    assert "p1" not in session._reacquire_queue and "p1" not in session._waiting
    assert session._active_holders == {"p2"}
    assert session._board["claims"] == {}, "p1's claim must be released on deadline unwind"
    assert session._board["parts"]["p1"]["status"] == "failed"

    # p2 can immediately claim doi:10.1/salt and finish normally
    h2 = session.worker_handle(p2)
    assert h2.call({"action": "claim", "target": "doi:10.1/salt"})["ok"]
    session.close()

    # Scenario B: Normal bounded wait where p2 releases slot BEFORE p1's deadline still reacquires cleanly
    clock2 = [200.0]
    state2: dict = {"team_mode": True}
    s2 = team.TeamSession(state2, [Part(1, "salt cavern storage"), Part(2, "LOHC carriers")],
                          parallel=1, clock=lambda: clock2[0], mono=lambda: clock2[0])
    q1 = s2.next_to_start()
    hq1 = s2.worker_handle(q1)
    q1_res: list[dict] = []
    q1_dl = Deadline(10.0, clock=lambda: clock2[0])

    t2 = threading.Thread(
        target=lambda: q1_res.append(hq1.call({"action": "wait", "wait_for": "board", "seconds": 0.1}, deadline=q1_dl)),
        daemon=True,
    )
    t2.start()
    wait_for(lambda: s2.is_parked(q1), what="q1 parked")
    q2 = s2.next_to_start()
    s2.parent_tick()

    # Timeout expires (0.2s < 10s deadline): q1 waits in reacquire queue without violating parallel=1
    clock2[0] += 0.2
    with s2._cond:
        s2._cond.notify_all()
    wait_for(lambda: "p1" in s2._reacquire_queue, what="q1 waiting to reacquire")
    assert t2.is_alive() and s2._active_holders == {"p2"}

    # q2 finishes at 0.3s (< 10s deadline) -> q1 reacquires cleanly!
    clock2[0] += 0.1
    q2.result = {"status": "done"}
    s2.mark_thread_done(q2)
    t2.join(TEST_BROWSER_TIMEOUT)
    assert not t2.is_alive()
    assert q1_res and q1_res[0]["ok"] is True and q1_res[0]["woke"] is True and q1_res[0]["reason"] == "timeout"
    assert s2._active_holders == {"p1"}
    s2.close()


# -- 3. Durable on_attempt persistence on disk (including retries) ----------------------------------------------

def test_on_attempt_persists_task_id_durably_immediately_including_retries():
    rec = _team_parent("Durable attempt persistence test.")
    persist_calls: list[tuple[int, str | None]] = []

    def persist(snap, rev):
        rec.state["team_board"] = snap
        rec.save()
        persist_calls.append((rev, (snap["parts"].get("p1") or {}).get("task_id")))

    session = team.TeamSession(rec.state, [Part(1, "salt cavern storage"), Part(2, "LOHC carriers")],
                               parallel=2, persist=persist)
    p1 = session.next_to_start()
    rev_after_start = TaskRecord.load(rec.id).state["team_board"]["revision"]
    assert TaskRecord.load(rec.id).state["team_board"]["parts"]["p1"]["task_id"] is None

    # Attempt 1: task_id must be durably persisted on disk IMMEDIATELY at on_attempt boundary
    session.on_attempt(p1, "child-attempt-1", 1)
    disk1 = TaskRecord.load(rec.id).state["team_board"]
    assert disk1["revision"] > rev_after_start
    assert disk1["parts"]["p1"]["task_id"] == "child-attempt-1"
    assert any(r["op"] == "attempt" and r["part_id"] == "p1" for r in disk1["revisions"])

    # Attempt 2 (retry): updated task_id and retry detail must ALSO persist durably immediately
    rev_before_retry = disk1["revision"]
    session.on_attempt(p1, "child-attempt-2", 2)
    disk2 = TaskRecord.load(rec.id).state["team_board"]
    assert disk2["revision"] > rev_before_retry
    assert disk2["parts"]["p1"]["task_id"] == "child-attempt-2"
    assert disk2["parts"]["p1"]["detail"] == "attempt 2"
    session.close()


def test_on_attempt_persists_during_live_scout_retry_before_any_tool_call():
    rec = _team_parent("Survey hydrogen storage with child retry.")
    observed_disk_task_ids: list[tuple[int, str | None, str]] = []

    def on_call(key, idx, messages):
        if key == "salt cavern storage sites\n" and idx == 0:
            board = TaskRecord.load(rec.id).state["team_board"]
            row = board["parts"]["p1"]
            observed_disk_task_ids.append((1, row.get("task_id"), row.get("detail", "")))
        elif key.startswith("A first attempt failed") and idx == 0:
            board = TaskRecord.load(rec.id).state["team_board"]
            row = board["parts"]["p1"]
            observed_disk_task_ids.append((2, row.get("task_id"), row.get("detail", "")))

    def fail_attempt_1(messages, idx):
        raise RuntimeError("transient attempt 1 failure")

    llm = ScriptedLLM({
        "Survey hydrogen": [
            [call("research_subtasks", subtasks=["salt cavern storage sites", "LOHC hydrogen carrier options"])],
            [call("finish", report="[done] retry persisted")],
        ],
        "salt cavern storage sites\n": [fail_attempt_1],
        "A first attempt failed": [[call("finish", report="attempt 2 succeeded")]],
        "LOHC hydrogen carrier options\n": [[call("finish", report="p2 done")]],
    }, on_call=on_call)

    out = agent.Scout(
        rec,
        llm=llm,
        client_factory=offline_client,
        model_policy=RetryPolicy(attempts=2, base=0, sleep=lambda _: None),
    ).run()
    assert out.status == "done"
    assert len(observed_disk_task_ids) == 2
    att1, tid1, _ = observed_disk_task_ids[0]
    att2, tid2, detail2 = observed_disk_task_ids[1]
    assert att1 == 1 and isinstance(tid1, str) and tid1
    assert att2 == 2 and isinstance(tid2, str) and tid2 and tid2 != tid1
    assert detail2 == "attempt 2"


# -- 4. Malformed persisted rows/numeric fields & hard 3500-char projection bound -------------------------------

def test_malformed_persisted_rows_and_numeric_fields_in_stale_cleanup_and_for_model():
    now = time.time()
    corrupted = {
        "team_mode": True,
        "team_board": {
            "version": "bad",
            "fanout": True,
            "next_part": -5,
            "next_finding": "bad",
            "next_gap": None,
            "next_recruit": 0,
            "revision": "not-an-int",
            "active_run_id": "old-run",
            "updated_at": "bad-ts",
            "parts": {
                "p1": {
                    "part_id": "p1", "n": "bad", "fanout": "bad", "question": "salt caverns",
                    "origin": "planned", "status": "running", "detail": "working",
                    "waiting_for": "corrupt", "saved": "bad", "steps": True,
                    "updated_at": float("nan"), "run_id": "old-run",
                },
                "p2": {
                    "part_id": "p2", "n": 2, "fanout": 1, "question": "LOHC carriers",
                    "origin": "planned", "status": 999, "detail": "", "waiting_for": {"kind": "bad", "since": "x"},
                    "saved": -1, "steps": "x", "updated_at": float("inf"), "run_id": "old-run",
                },
                "p3": "not-a-dict",
                "bad-key": {"part_id": "bad-key", "status": "running"},
            },
            "findings": [
                "not-a-dict",
                {"id": "f1", "part_id": "p1", "source_id": "https://doi.org/10.1234/paper?token=sample-secret",
                 "summary": "Valid finding", "kind": "invalid", "rev": "bad", "at": "bad"},
                {"id": "f2", "part_id": "p1", "source_id": "", "summary": ""},
            ],
            "gaps": [
                123,
                {"id": "g1", "part_id": "p1", "kind": "conflict", "topic": "cost", "detail": "differs",
                 "source_ids": "not-a-list", "status": "open", "rev": True, "at": float("nan")},
            ],
            "claims": {
                "c:0000000000000001": {
                    "key": "doi:10.1/bad-exp", "label": "bad string expiry", "kind": "source",
                    "owner": "p1", "run_id": "old-run", "independent_check": False,
                    "claimed_at": "bad", "expires_at": "bad", "rev": "x",
                },
                "c:0000000000000002": {
                    "key": "doi:10.1/nan-exp", "label": "nan expiry", "kind": "source",
                    "owner": "p1", "run_id": "old-run", "independent_check": False,
                    "claimed_at": float("nan"), "expires_at": float("nan"), "rev": 2,
                },
                "c:0000000000000003": {
                    "key": "doi:10.1/inf-exp", "label": "inf expiry", "kind": "source",
                    "owner": "p1", "run_id": "old-run", "independent_check": False,
                    "claimed_at": float("inf"), "expires_at": float("inf"), "rev": 3,
                },
                "c:0000000000000004": {
                    "key": "doi:10.1/bool-exp", "label": "bool expiry", "kind": "source",
                    "owner": "p1", "run_id": "old-run", "independent_check": False,
                    "claimed_at": True, "expires_at": True, "rev": 4,
                },
                "c:0000000000000005": "not-a-dict",
                "raw-unsanitized-key": {
                    "key": "https://doi.org/10.1234/paper?token=sample-secret", "label": "valid future",
                    "kind": "source", "owner": "p1", "run_id": "old-run", "independent_check": False,
                    "claimed_at": "bad-claimed-at", "expires_at": now + 300, "rev": 5,
                },
            },
            "recruits": ["junk", {"id": "r1", "by_part_id": "p1", "question": "ammonia", "status": "queued",
                                  "assigned_part_id": "p1", "rev": "bad", "at": "bad"}],
            "revisions": ["junk", {"rev": "bad", "at": "bad", "part_id": "p1", "op": "status",
                                   "target": "p1", "summary": "ok"}],
            "revisions_dropped": "bad",
            "findings_dropped": -2,
            "gaps_dropped": None,
        },
    }

    # for_model must never crash or mutate corrupted state
    before = copy.deepcopy(corrupted)
    view = team.for_model(corrupted, now=now)
    assert corrupted == before
    assert view["version"] == 1
    assert len(view["claims"]) == 1 and view["claims"][0]["key"] == "doi:10.1234/paper"
    assert "sample-secret" not in json.dumps(view, ensure_ascii=False)
    assert len(json.dumps(view, ensure_ascii=False)) <= team.MAX_MODEL_VIEW_CHARS

    # release_stale must cleanly repair malformed rows & release every corrupt/stale claim without raising
    assert team.release_stale(corrupted, now=now) is True
    board = corrupted["team_board"]
    assert board["claims"] == {}
    assert board["active_run_id"] is None
    assert board["parts"]["p1"]["status"] == "stale"
    assert board["parts"]["p2"]["status"] == "stale"
    assert "p3" not in board["parts"] and "bad-key" not in board["parts"]
    assert board["findings"] == [{
        "id": "f1", "part_id": "p1", "source_id": "doi:10.1234/paper",
        "summary": "Valid finding", "kind": "discovery", "rev": 0, "at": 0.0,
    }]
    assert "sample-secret" not in json.dumps(board, ensure_ascii=False)

    # Idempotent once cleaned: second release_stale is a no-op with no revision bump
    rev_clean = board["revision"]
    assert team.release_stale(corrupted, now=now) is False
    assert corrupted["team_board"]["revision"] == rev_clean

    # TeamSession also handles corrupted in-memory claim rows safely (e.g. sweep_expired / claim)
    session = team.TeamSession(corrupted, [Part(1, "new angle alpha")], parallel=1)
    p1 = session.next_to_start()
    h1 = session.worker_handle(p1)
    session._board["claims"]["c:deadbeefcafebabe"] = {
        "key": "doi:10.1/corrupt", "label": "x", "kind": "source", "owner": "p9",
        "run_id": session._run_id, "independent_check": False,
        "claimed_at": "bad", "expires_at": "bad", "rev": 1,
    }
    assert session.sweep_expired() == 1
    assert h1.call({"action": "claim", "target": "doi:10.1/corrupt"})["ok"] is True
    session.close()


def test_projection_limit_with_maximum_claims():
    now = 10_000.0
    parts = {}
    for i in range(1, team.MAX_PARTS + 1):
        parts[f"p{i}"] = {
            "part_id": f"p{i}", "n": i, "fanout": 1, "origin": "planned", "parent_part_id": None,
            "question": f"Detailed research question {i}: " + ("q" * 240),
            "handoff": "", "status": "running", "detail": f"Working step {i}: " + ("d" * 200),
            "waiting_for": None, "task_id": f"t{i}", "saved": 2, "steps": 5, "updated_at": now, "run_id": "r1",
        }
    claims = {}
    for i in range(team.MAX_ACTIVE_CLAIMS):
        key = f"work:claim-{i:02d}-" + ("k" * (team.MAX_CLAIM_KEY_CHARS - 14))
        label = f"Long claim label {i:02d} " + ("l" * 80)
        owner = "p1" if i in (0, 1) else f"p{(i % team.MAX_PARTS) + 1}"
        claims[team._claim_storage_key(key)] = {
            "key": key, "label": label, "kind": "source", "owner": owner, "run_id": "r1",
            "independent_check": False, "claimed_at": now - (team.MAX_ACTIVE_CLAIMS - i),
            "expires_at": now + 300.0, "rev": i + 1,
        }
    findings = [{
        "id": f"f{i}", "part_id": "p1", "source_id": f"doi:10.1234/paper-{i}",
        "summary": f"Finding {i}: " + ("f" * 200), "kind": "discovery", "rev": i, "at": now,
    } for i in range(1, team.MODEL_MAX_FINDINGS + 1)]
    gaps = [{
        "id": f"g{i}", "part_id": "p2", "kind": "conflict", "topic": f"Topic {i} " + ("t" * 70),
        "detail": f"Detail {i} " + ("g" * 160), "source_ids": [f"doi:10.1234/g-{i}"],
        "status": "open", "resolved_by": None, "rev": i, "at": now,
    } for i in range(1, team.MODEL_MAX_GAPS + 1)]
    revisions = [{
        "rev": i, "at": now, "part_id": "p1", "op": "claim",
        "target": f"work:rev-{i}-" + ("r" * 60), "summary": "claimed " + ("s" * 100),
    } for i in range(1, team.MODEL_RECENT_REVISIONS + 1)]

    state = {
        "team_mode": True,
        "team_board": {
            "version": 1, "fanout": 1, "next_part": 7, "next_finding": 20, "next_gap": 20, "next_recruit": 1,
            "revision": 50, "active_run_id": "r1", "updated_at": now,
            "parts": parts, "claims": claims, "findings": findings, "gaps": gaps,
            "recruits": [], "revisions": revisions,
            "revisions_dropped": 0, "findings_dropped": 0, "gaps_dropped": 0,
        },
    }

    before = copy.deepcopy(state)
    view = team.for_model(state, part_id="p1", now=now)
    assert state == before, "for_model must never mutate state while trimming"

    serialized_default = json.dumps(view, ensure_ascii=False)
    assert len(serialized_default) <= team.MAX_MODEL_VIEW_CHARS, (
        f"for_model serialized JSON exceeded {team.MAX_MODEL_VIEW_CHARS} chars ({len(serialized_default)})"
    )
    msgs = team.prompt_message(state, part_id="p1", now=now)
    assert len(msgs) == 1
    assert len(msgs[0]["content"]) <= team.MAX_MODEL_VIEW_CHARS, (
        f"prompt_message exceeded {team.MAX_MODEL_VIEW_CHARS} chars ({len(msgs[0]['content'])})"
    )
    assert view.get("claims_omitted", 0) > 0
    # Caller's own claims are retained with intact keys
    retained_keys = {c["key"] for c in view["claims"]}
    assert any(k.startswith("work:claim-00-") and len(k) == team.MAX_CLAIM_KEY_CHARS for k in retained_keys)
    assert any(k.startswith("work:claim-01-") and len(k) == team.MAX_CLAIM_KEY_CHARS for k in retained_keys)
    assert all(len(c["key"]) == team.MAX_CLAIM_KEY_CHARS for c in view["claims"])

    # Also verify _enforce_bounds holds MAX_BOARD_BYTES even with 24 long parts + 32 long claims
    many_parts = {}
    for i in range(1, team.MAX_BOARD_PARTS + 1):
        many_parts[f"p{i}"] = {
            "part_id": f"p{i}", "n": i, "fanout": 1 if i <= 18 else 2, "origin": "planned",
            "parent_part_id": None, "question": "Q " + ("q" * 280), "handoff": "H " + ("h" * 280),
            "status": "done" if i <= 18 else "running", "detail": "D " + ("d" * 220),
            "waiting_for": None, "task_id": f"task-{i}", "saved": 1, "steps": 3, "updated_at": now, "run_id": "r2",
        }
    heavy_board = copy.deepcopy(state["team_board"])
    heavy_board["fanout"] = 2
    heavy_board["parts"] = many_parts
    team._enforce_bounds(heavy_board)
    encoded_bytes = len(json.dumps(heavy_board, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    assert encoded_bytes <= team.MAX_BOARD_BYTES
    heavy_msgs = team.prompt_message({"team_mode": True, "team_board": heavy_board}, now=now)
    assert len(heavy_msgs[0]["content"]) <= team.MAX_MODEL_VIEW_CHARS
