"""Pressure on the shared board must not evict live workers or release a claim."""

import json

from scout import team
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
        targets = [str(i) + text[:116] for i in range(team.MAX_ACTIVE_CLAIMS)]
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
