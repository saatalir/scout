"""Pressure on the shared board must not evict live workers or release a claim."""

import json

from scout import deferred, team
from scout.subtasks import Part


def test_multibyte_board_stays_bounded_without_releasing_work():
    state = {"team_mode": True}
    sizes = []

    def store(board, revision):
        state["team_board"] = board
        sizes.append(len(json.dumps(board, ensure_ascii=False, separators=(",", ":")).encode()))

    text = "測🧪" * 150
    for _ in range(4):
        parts = [Part(n + 1, str(n) + text) for n in range(team.MAX_PARTS)]
        session = team.TeamSession(state, parts, parallel=4, persist=store)
        workers = [session.worker_handle(session.next_to_start()) for _ in range(4)]
        targets = [str(i) + text[:45] for i in range(team.MAX_ACTIVE_CLAIMS)]
        for i, key in enumerate(targets):
            assert workers[i % 4].call(dict(action="claim", target=key, label=text))["claimed"]
        for i in range(6):
            w = workers[i % 4]
            assert w.call(dict(action="post", summary=text, source_id=f"10.1234/eg{i}"))["ok"]
            assert w.call(dict(action="gap", topic=str(i) + text, detail=text))["ok"]
        assert len(state["team_board"]["claims"]) == team.MAX_ACTIVE_CLAIMS
        for i, key in enumerate(targets):
            assert workers[i % 4].call(dict(action="release", target=key))["released"]
        session.stop_all("test complete")
        session.close()
    assert max(sizes) <= team.MAX_BOARD_BYTES


def test_string_false_does_not_authorize_an_independent_check():
    session = team.TeamSession({}, [Part(1, "First"), Part(2, "Second")], parallel=2)
    a, b = [session.worker_handle(session.next_to_start()) for _ in range(2)]
    claim = {"action": "claim", "target": "doi:10.1234/paper"}
    assert a.call(claim)["claimed"]
    assert b.call(dict(claim, independent_check="false"))["conflict"]
    assert b.call(dict(claim, independent_check=True))["claimed"]


def test_query_values_in_quotes_do_not_outlive_their_resolver_url():
    state = {"team_mode": True}
    session = team.TeamSession(state, [Part(1, "First"), Part(2, "Second")], parallel=1,
                               persist=lambda board, rev: state.update(team_board=board))
    worker = session.worker_handle(session.next_to_start())
    for i, query in enumerate((
        "?token='synthetic-token'", '?token="synthetic-token with spaces"', "?token='synthetic-token",
        "?%74oken='synthetic-token'", "?%74oken=“private synthetic-token”",
        "?page=1&session=‘private synthetic-token’", "%3Ftoken%3D%22private synthetic-token%22",
        "#access_token=«private synthetic-token»", "?token=&quot;private synthetic-token&quot;",
    )):
        doi = f"10.1234/paper{i}"
        summary = f"See https://doi.org/{doi}{query}"
        reply = worker.call(dict(action="post", summary=summary, source_id=doi))
        assert reply["ok"]
        assert state["team_board"]["findings"][-1]["summary"] == "See doi:" + doi
        assert "synthetic-token" not in json.dumps([reply, state, team.for_model(state), team.prompt_message(state)])
        for tool, field in (("save_to_library", "title"), ("download_file", "expected_title")):
            row = deferred.sanitize_candidate(tool, {field: summary})
            assert row["title"] == "See [url omitted]"
    session.close()


def test_malformed_future_fanouts_are_bounded_on_recovery_and_next_split():
    state = {"team_mode": True, "team_board": {
        "fanout": 1,
        "parts": {f"p{i}": {"status": "done", "fanout": 99, "question": "🌐" * team.MAX_QUESTION_CHARS}
                  for i in range(1, 31)},
        "claims": {"x": {"owner": "p1", "key": "x", "expires_at": 10**400}},
    }}
    assert team.for_model(state).get("claims") == []
    assert team.release_stale(state)

    def verify(board, rev=0):
        assert len(board["parts"]) <= team.MAX_BOARD_PARTS
        assert len(json.dumps(board, ensure_ascii=False, separators=(",", ":")).encode()) <= team.MAX_BOARD_BYTES

    verify(state["team_board"])
    session = team.TeamSession(state, [Part(1, "Read again")], parallel=1, persist=verify)
    assert session.next_to_start().question == "Read again"
    session.close()


def test_taking_three_distinct_gaps_is_progress(monkeypatch):
    from scout.agent import Scout
    from scout.task import TaskRecord
    from test_phase1 import call, mock_client
    from test_v21_team_scheduler import SchedulerLLM

    monkeypatch.setenv("SCOUT_ENGINE_SLOTS", "1")
    rec = TaskRecord.create("Compare measurements", tor=False)
    rec.state["team_mode"] = True
    post = [call("team_work", action="gap", topic=f"Study {i}") for i in range(3)]
    take = [c for i in range(1, 4) for c in (
        call("team_work", action="take_gap"), call("team_work", action="gap", resolve_id=f"g{i}"))]
    finish = [call("finish", report="Done.")]
    planner = SchedulerLLM({
        "Compare measurements": [[call("research_subtasks", subtasks=["Catalog sources", "Investigate conflicts"])],
                                 finish],
        "Catalog sources": [post, finish],
        "Investigate conflicts": [take, finish],
    })
    scout = Scout(rec, llm=planner, client_factory=mock_client, verify=False)
    monkeypatch.setattr(scout, "_parallel", lambda: 1)
    result = scout.run()
    worker = TaskRecord.load(result.state["team_board"]["parts"]["p2"]["task_id"])
    successes = [s for s in worker.steps if s.ok and s.args.get("action") == "take_gap"]
    assert len(successes) == 3 and all('"claimed": true' in s.summary for s in successes)
    assert [g["status"] for g in result.state["team_board"]["gaps"]] == ["resolved"] * 3
