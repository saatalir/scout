"""V2 N12: the no-progress guard (scout/progress.py) and its hooks in the agent.

The replays are shaped like the two records of 2026-12-23 (r04: one paper "remembered" first, the same search
results again and again, hand-built API URLs; r05: the right page read early, then ever narrower searches with no
results, guessed URLs answering 404, a 429), with FakeLLM and local mock transports only.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from types import SimpleNamespace

import httpx
import pytest

from scout import progress as P
from scout.task import TaskRecord

from test_phase1 import OPENALEX, call


# -- fakes ------------------------------------------------------------------------------------------------------------

class FakeLLM:
    """Replays a script of planner turns (a list of tool calls, or text); records the tools each turn offered.
    Other roles (the claim checks) get an empty answer."""

    def __init__(self, script, default="…"):
        self.script = list(script)
        self.default = default
        self.offered: list[list[str]] = []
        self.seen: list[list[dict]] = []

    def chat(self, role, messages, **kw):
        if role != "planner":
            return SimpleNamespace(message=SimpleNamespace(content="[]", tool_calls=None), text="[]", tool_calls=[])
        self.seen.append([dict(m) for m in messages])
        self.offered.append([t["function"]["name"] for t in kw.get("tools") or []])
        turn = self.script.pop(0) if self.script else self.default
        msg = (SimpleNamespace(content="", tool_calls=turn) if isinstance(turn, list)
               else SimpleNamespace(content=turn, tool_calls=None))
        return SimpleNamespace(message=msg, text=msg.content or "", tool_calls=list(msg.tool_calls or []))


HOST = "energy.example.org"
OVERVIEW = f"https://{HOST}/topics/hydrogen_en"
ACTIONS = f"https://{HOST}/topics/hydrogen/key-actions_en"
LINKED = f"https://{HOST}/topics/hydrogen/funding_en"          # a search result: never a guess
BUSY = "https://busy.example.org/report_en"


def article(title: str, body: str) -> str:
    paras = "".join(f"<p>{body} Paragraph {i} explains the strategy's measures and the funding behind them.</p>"
                    for i in range(6))
    return f"<!doctype html><html><head><title>{title}</title></head><body><article><h1>{title}</h1>{paras}" \
           "</article></body></html>"


class Site:
    """The hosts of the replays; counts each request by URL."""

    def __init__(self):
        self.asked: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        u = str(request.url)
        self.asked.append(u)
        if request.url.host == "api.openalex.org":
            if request.url.path == "/works" and "filter=" in u and "search=" in u and "per-page" in u:
                return httpx.Response(200, json=OPENALEX)            # what a hand-built API URL answers
            return httpx.Response(200, json=OPENALEX)
        if u == OVERVIEW:
            return httpx.Response(200, text=article("Hydrogen", "The hydrogen overview page of the energy topic."),
                                  headers={"content-type": "text/html"})
        if u == ACTIONS:
            return httpx.Response(200, text=article("Key actions", "The twenty key actions of the strategy."),
                                  headers={"content-type": "text/html"})
        if u == LINKED:
            return httpx.Response(200, text=article("Funding", "Funding for hydrogen projects and calls."),
                                  headers={"content-type": "text/html"})
        if request.url.host == "busy.example.org":
            return httpx.Response(429, text="slow down", headers={"retry-after": "30"})
        return httpx.Response(404, text="not found")

    @contextmanager
    def client(self, routes=None):
        with httpx.Client(transport=httpx.MockTransport(self.handler), follow_redirects=True) as c:
            yield c


def searcher(results_by_query: dict[str, list[str]] | None = None, default: list[str] | None = None):
    """A fake web_search: the URLs it answers per query (a narrower phrase finds nothing, or the same pages)."""
    async def fake(query, want=None, *, tor=None, **kw):
        from scout.tools.search import SearchOutcome, SearchResult
        urls = (results_by_query or {}).get(query, default if default is not None else [])
        return SearchOutcome(query=query, results=[SearchResult(u.rsplit("/", 1)[-1], u, "snippet", "duckduckgo", i)
                                                    for i, u in enumerate(urls)], attempts=[], tor=bool(tor))
    return fake


def run(script, objective="Read the hydrogen strategy page on energy.example.org and report its targets.",
        site=None, **kw):
    from scout.agent import Scout
    site = site or Site()
    llm = FakeLLM(script, default=kw.pop("default", "…"))
    rec = kw.pop("rec", None) or TaskRecord.create(objective, tor=False)
    rec = Scout(rec, llm=llm, client_factory=site.client, web_search_fn=kw.pop("web_search_fn", searcher()),
                **kw).run()
    return rec, llm, site


def scout_messages(rec, start: str) -> list[str]:
    return [m["content"] for m in rec.messages if m.get("role") == "user" and str(m.get("content")).startswith(start)]


NUDGE = "[Scout] No progress"
FINISH_NOW = "[Scout] Finish now"


# -- r05: the page read early, then narrower searches, guessed URLs, a 429 ------------------------------------------

def r05_script(finish_report):
    seen_results = [OVERVIEW, ACTIONS]
    return [
        [call("web_search", query="hydrogen strategy energy.example.org")],                    # 1 new results
        [call("fetch_page", url=OVERVIEW)],                                                    # 2 new page
        [call("fetch_page", url=ACTIONS)],                                                     # 3 new page
        [call("web_search", query='site:energy.example.org "hydrogen strategy" "40 GW"')],     # 4 no results
        [call("web_search", query='site:energy.example.org "electrolysers" "6 GW" "40 GW"')],  # 5 no results
        [call("fetch_page", url=f"https://{HOST}/topics/hydrogen/strategy_en")],               # 6 guessed: 404
        [call("web_search", query="hydrogen strategy energy example org page")],               # 7 all seen -> nudge
        [call("fetch_page", url=f"https://{HOST}/topics/eu-hydrogen-strategy_en")],            # 8 guessed: 404
        [call("fetch_page", url=f"https://{HOST}/topics/hydrogen-strategy_en")],               # 9 refused: guessed
        [call("fetch_page", url=LINKED)],                                                      # 10 linked: allowed
        [call("web_search", query='site:energy.example.org "40 GW"')],                         # 11 near-duplicate
        [call("fetch_page", url=BUSY)],                                                        # 12 429
        [call("fetch_page", url=BUSY + "?again=1")],                                           # 13 refused: waits
        [call("fetch_page", url=OVERVIEW)],                                                    # 14 read again
        [call("web_search", query="electrolyser targets hydrogen 2030 energy.example.org")],   # 15 no results
        [call("web_search", query="hydrogen strategy energy.example.org")],                    # (finish now before)
        [call("save_to_library", title="Hydrogen", kind="page", source_url=OVERVIEW, source="web",
              notes="The overview page.")],
        [call("finish", report=finish_report)],
    ], seen_results


def r05_search():
    return searcher({"hydrogen strategy energy.example.org": [OVERVIEW, ACTIONS],
                     "hydrogen strategy energy example org page": [OVERVIEW, ACTIONS, LINKED],
                     'site:energy.example.org "40 GW"': []})


def test_r05_replay_nudges_once_refuses_guesses_waits_for_the_429_and_finishes_partial():
    script, _ = r05_script("- [done] Read the hydrogen pages and saved the overview.\n- [partial] The pages state "
                           "no electrolyser targets; I expected 40 GW, the sources do not say it.")
    rec, llm, site = run(script, web_search_fn=r05_search())
    nudges, finishes = scout_messages(rec, NUDGE), scout_messages(rec, FINISH_NOW)
    assert len(nudges) == 1 and len(finishes) == 1                          # each said once
    msgs = [m.get("content") for m in rec.messages]
    assert msgs.index(nudges[0]) < msgs.index(finishes[0])                   # the nudge comes first
    assert "What you have so far: pages read" in nudges[0] and OVERVIEW in nudges[0]
    steps = {s.n: s for s in rec.steps}
    # the guessed URLs: two 404s, then the third guess on that host is refused without a request
    assert f"https://{HOST}/topics/hydrogen-strategy_en" not in site.asked
    assert "guessed URLs on energy.example.org are refused" in steps[9].summary and not steps[9].ok
    assert LINKED in site.asked and steps[10].ok                             # a linked URL on that host still goes
    # the 429: the host is left alone for its time, by refusing (never by sleeping in the tool)
    assert site.asked.count(BUSY) == 1 and BUSY + "?again=1" not in site.asked
    assert "answered 429" in steps[13].summary
    # the near-duplicate search says so in its answer
    tool_answers = [m["content"] for m in rec.messages if m.get("role") == "tool"]
    assert any("nearly the same as an earlier one" in a for a in tool_answers)
    # after "finish now": only finish, save_to_library and hand_to_human are offered
    i = next(k for k, seen in enumerate(llm.seen) if any(str(m.get("content")).startswith(FINISH_NOW) for m in seen))
    assert set(llm.offered[i]) == set(P.FINISH_TOOLS)
    assert all(set(o) <= set(P.FINISH_TOOLS) for o in llm.offered[i:])
    # it ends with what it found, partial where it is short
    assert rec.status == "partial" and rec.pause_reason == "no-progress"
    assert rec.files and "[partial]" in rec.report
    assert len(rec.steps) < 20                                               # r05 took 39


def test_r05_replay_records_dead_paths_and_the_429_spacing_for_route_notes():
    script, _ = r05_script("- [partial] no targets on the pages")
    rec, _, _ = run(script, web_search_fn=r05_search())
    dead = {d["path"] for d in rec.state.get("route_dead_paths") or []}
    assert {"/topics/hydrogen/strategy_en", "/topics/eu-hydrogen-strategy_en"} <= dead
    from scout import route_notes
    notes = route_notes.learn(rec)
    assert any(n.kind == "dead-path" and n.host == HOST for n in notes)
    assert any(n.kind == "spacing" and n.host == "busy.example.org" for n in notes)


def test_every_stale_step_and_guard_action_is_in_the_trace_the_step_log_and_show(tmp_path, capsys):
    from scout import cli, trace
    from scout.steplog import StepLog
    log = StepLog(tmp_path / "steps.log")
    TaskRecord.on_step = log
    try:
        script, _ = r05_script("- [partial] no targets on the pages")
        rec, _, _ = run(script, web_search_fn=r05_search())
    finally:
        TaskRecord.on_step = None
        log.close()
    text = (tmp_path / "steps.log").read_text()
    stale = [s for s in rec.steps if s.tool != "finish"]
    assert "[no progress: a search with no results]" in text
    assert "[no progress: the page did not open (HTTP 404)]" in text
    assert "[guard] no-progress guard: nudge" in text and "[guard] no-progress guard: finish" in text
    assert "[guard] guessed-url: fetch_page refused" in text
    events = trace.read(rec.dir)
    marked = [e for e in events if e["kind"] == "progress"]
    acted = [e for e in events if e["kind"] == "guard"]
    p = rec.state["progress"]
    assert len(marked) == p["stale_steps"] > 0 and len(stale) > p["stale_steps"]
    assert {e["rule"] for e in acted} >= {"nudge", "finish", "guessed-url", "host-waits"}
    cli.main(["show", rec.id])
    out = capsys.readouterr().out
    assert f"No-progress guard (N12): {p['stale_steps']} of {p['counted']} counted steps added nothing new" in out
    assert "nudge: nudge" in out and "finish: finish" in out and "busy.example.org answered 429" in out


def test_no_finish_after_finish_now_closes_the_task_with_what_was_found():
    script, _ = r05_script("unused")
    script = script[:16] + ["I keep looking."] * 2 + [[call("web_search", query="one more")]]
    rec, llm, _ = run(script, web_search_fn=r05_search(), default="- [partial] the pages do not state the targets")
    assert scout_messages(rec, FINISH_NOW)
    assert rec.pause_reason == "no-progress" and rec.status == "partial"        # pages read and reported: partial
    assert scout_messages(rec, "Stopped: the last steps found nothing new")      # the closing report was asked
    assert "[partial]" in rec.report
    refused = [s for s in rec.steps if s.tool == "web_search" and "Scout ended the research" in s.summary]
    assert len(refused) == 1 and len(rec.steps) == 17


def test_open_targets_become_leads_when_the_guard_ends_the_task(tmp_path):
    from scout import targets
    rec = TaskRecord.create("Read the hydrogen strategy page and its electrolyser targets.", tor=False)
    rec.targets = targets.parse([{"id": "strategy", "citation": {"title": "EU hydrogen strategy", "url": OVERVIEW}},
                                 {"id": "targets", "citation": {"title": "Electrolyser targets 2030",
                                                                "kind": "page"}}])
    rec.save()
    script, _ = r05_script("- [done] overview saved\n- [not done] electrolyser targets: the pages do not give "
                           "them")
    rec, _, _ = run(script, web_search_fn=r05_search(), rec=rec)
    assert rec.status == "partial" and rec.pause_reason == "no-progress"
    open_targets = [ld for ld in rec.leads if ld.get("target") == "targets"]
    assert open_targets and open_targets[0]["status"] == "open"
    assert "Targets (2" in rec.report


# -- r04: the same papers again and again, hand-built API URLs ------------------------------------------------------

def test_r04_replay_the_same_results_again_nudge_then_finish_then_done():
    titles = [w["title"] for w in OPENALEX["results"]]
    q = "retrieval-augmented generation"
    script = [
        [call("search_papers", query=q, source="openalex", year_from=2020, sort="cited")],          # 1 new
        [call("search_papers", query="Retrieval-Augmented Generation for Knowledge-Intensive NLP Tasks",
              source="openalex")],                                                                    # 2 seen
        [call("search_papers", query="Lewis retrieval augmented generation knowledge intensive",
              source="openalex", sort="cited")],                                                      # 3 seen
        [call("search_papers", query="2005.11401", source="openalex")],                               # 4 seen
        [call("search_papers", query="retrieval augmented generation knowledge intensive NLP",
              source="openalex", year_from=2020, sort="cited")],                                      # 5 -> nudge
        [call("fetch_page", url="https://api.openalex.org/works?search=rag&sort=cited_by_count:desc&per-page=10")],
        [call("fetch_page", url="https://api.openalex.org/works?search=rag&sort=cited_by_count:desc&per-page=3")],
        [call("fetch_page", url="https://api.openalex.org/works?filter=title.search:rag&per-page=10")],  # -> finish
        [call("search_papers", query="RAG survey", source="openalex")],                              # refused
        [call("save_to_library", title=titles[0], kind="paper", source="openalex", notes="most cited")],
        [call("finish", report="- [done] Saved the most cited work OpenAlex lists, in its order.")],
    ]
    rec, llm, site = run(script, objective="Using OpenAlex, collect the 3 most cited works on RAG since 2020.")
    assert len(scout_messages(rec, NUDGE)) == 1 and len(scout_messages(rec, FINISH_NOW)) == 1
    refused = next(s for s in rec.steps if s.tool == "search_papers" and not s.ok)
    assert "Scout ended the research" in refused.summary
    assert rec.status == "done" and rec.pause_reason is None                    # nothing short: done
    assert rec.files


# -- what is never cut short ------------------------------------------------------------------------------------------

def test_a_resuming_download_is_progress_and_is_never_nudged(monkeypatch):
    from scout.agent import Scout
    got = {"n": 0}

    def partial(self, client, a):
        got["n"] += 1
        return {"partial": True, "this_call_bytes": 1000 * got["n"], "bytes_so_far": 1000 * got["n"],
                "note": "call again with the same arguments"}
    monkeypatch.setattr(Scout, "_download", partial)
    script = [[call("download_file", url="https://files.example.org/big.zip", expected_kind="zip")]] * 10
    rec, _, _ = run(script + [[call("finish", report="- [partial] the file is still downloading")]],
                    objective="Download https://files.example.org/big.zip")
    assert got["n"] == 10
    assert not scout_messages(rec, NUDGE) and rec.state["progress"]["stale_steps"] == 0


def test_a_step_that_waits_for_a_person_is_not_counted_and_hand_off_stays_offered():
    script = ([[call("request_approval", summary="Submit the enquiry form", url=OVERVIEW)]] * 8
              + [[call("web_search", query="x")]] * 3
              + [[call("hand_to_human", reason="a person must confirm the enquiry", url=OVERVIEW)]])
    rec, _, _ = run(script)
    assert not scout_messages(rec, NUDGE)
    assert rec.status == "needs_human"
    p = rec.state["progress"]
    assert p["counted"] == 3 and p["stale_steps"] == 3


def test_hand_to_human_is_still_offered_and_works_after_finish_now():
    script, _ = r05_script("unused")
    script = script[:16] + [[call("hand_to_human", reason="a person must read the strategy PDF", url=OVERVIEW)]]
    rec, llm, _ = run(script, web_search_fn=r05_search())
    assert scout_messages(rec, FINISH_NOW) and rec.status == "needs_human"


def test_thorough_rules_are_not_cut_short_the_guard_says_what_is_missing():
    rec = TaskRecord.create("Is hydrogen storage in salt caverns safe? Survey the evidence.", tor=False)
    rec.state["rigor"] = "thorough"
    rec.save()
    script = [[call("web_search", query="salt cavern hydrogen storage safety")]] + \
             [[call("web_search", query=f"salt cavern hydrogen {w}")] for w in
              ("leak", "risk", "incident", "regulation", "study", "review", "failure", "evidence", "monitoring",
               "pressure", "germany", "texas", "uk", "netherlands", "model")]
    rec, llm, _ = run(script, rec=rec, max_steps=14,
                      web_search_fn=searcher({"salt cavern hydrogen storage safety": [OVERVIEW]}))
    missing = scout_messages(rec, "[Scout] No progress: ")
    assert any("Rigor thorough still needs" in m for m in missing)
    assert not scout_messages(rec, FINISH_NOW)
    assert all(len(o) > len(P.FINISH_TOOLS) for o in llm.offered[:-1])          # the tools stay (the last: the report)
    assert rec.pause_reason == "step-cap"


def test_a_thorough_finish_sent_back_by_a_rule_lifts_the_finish():
    from scout.agent import Scout
    rec = TaskRecord.create("x", tor=False)
    rec.state["rigor"] = "thorough"
    s = Scout(rec, llm=FakeLLM([]), client_factory=Site().client)
    s._noprog.st.update(finishing=True, finish_step=3)
    tools = [{"function": {"name": n}} for n in ("web_search", "finish", "save_to_library")]
    assert [t["function"]["name"] for t in s._guard_offer(tools)] == ["finish", "save_to_library"]
    rec.state["sufficiency_log"] = [{"step": 4, "misses": ["Breadth"]}]
    assert len(s._guard_offer(tools)) == 3 and not s._noprog.finishing
    assert s._noprog.st["actions"][-1]["rule"] == "lifted"


@pytest.mark.parametrize("shape", ["g1", "g2", "steady"])
def test_normal_tasks_with_progress_every_few_steps_are_never_nudged(shape):
    """G1-G3's shapes: a search, saves, a finish; and a longer task that finds something new every third step."""
    if shape == "g1":
        script = [[call("search_papers", query="ammonia hydrogen carrier", source="openalex")],
                  [call("save_to_library", title=w["title"], kind="paper", source="openalex", notes="n")
                   for w in OPENALEX["results"]],
                  [call("finish", report="- [done] saved")]]
        search = searcher()
    elif shape == "g2":
        script = [[call("web_search", query="hydrogen overview")], [call("fetch_page", url=OVERVIEW)],
                  [call("fetch_page", url=ACTIONS)],
                  [call("save_to_library", title="Hydrogen", kind="page", source_url=OVERVIEW, notes="n")],
                  [call("finish", report="- [done] read and saved")]]
        search = searcher({"hydrogen overview": [OVERVIEW, ACTIONS]})
    else:
        new_pages = [f"https://news{i}.example.org/a" for i in range(8)]
        script = []
        for i, u in enumerate(new_pages):
            script += [[call("web_search", query=f"nothing here {i}")], [call("web_search", query=f"again {i} {u}")],
                       [call("web_search", query=f"topic {i}")]]
        script.append([call("finish", report="- [done] done")])
        search = searcher({f"topic {i}": [u] for i, u in enumerate(new_pages)})
    rec, _, _ = run(script, web_search_fn=search, max_steps=40)
    assert not scout_messages(rec, NUDGE) and not scout_messages(rec, FINISH_NOW)
    assert rec.status == "done"


def test_the_prompt_sentence_is_in_the_system_prompt():
    from scout.agent import SYSTEM
    assert ("When a source disagrees with what you expected or remember, report what the source says and name the\n"
            "  difference; do not search for your own answer.") in SYSTEM


# -- the module itself ------------------------------------------------------------------------------------------------

def test_the_novelty_table_covers_every_tool_once():
    from scout.agent import COMPUTER_TOOL, TOOL_NAMES
    names = [t for n in P.NOVELTY for t in n.tools]
    assert len(names) == len(set(names))
    assert set(TOOL_NAMES + [COMPUTER_TOOL["function"]["name"]]) - set(names) == {"finish"}
    assert all(n.meaning and callable(n.judge) for n in P.NOVELTY)


def test_the_guard_rule_table_is_well_formed():
    names = [r.name for r in P.GUARD_RULES]
    assert len(names) == len(set(names))
    assert all(r.when in ("before", "after") and r.meaning and callable(r.check) for r in P.GUARD_RULES)
    befores = [r.when for r in P.GUARD_RULES]
    assert befores == sorted(befores, key=lambda w: w != "before")             # every before rule first
    for r in P.GUARD_RULES:                                                      # thresholds are named constants
        for name in filter(None, (x.strip() for x in r.threshold.split(","))):
            assert isinstance(getattr(P, name), (int, float))


def stale_search(g: P.Guard, n: int = 1, q: str = "x"):
    for i in range(n):
        b = g.before("web_search", {"query": f"{q} {i}"})
        g.judge(P.Call("web_search", {"query": f"{q} {i}"}, {"results": []}, True), b, step=i)


def test_every_guard_rule_is_reachable():
    reached = set()
    # finishing, finish, close
    g = P.Guard({})
    stale_search(g, P.NUDGE_STREAK)
    reached.add(g.after_turn().rule)                                            # nudge
    stale_search(g, P.FINISH_GRACE, q="y")
    reached.add(g.after_turn().rule)                                            # finish
    reached.add(g.before("web_search", {"query": "z"}).rule)                     # finishing
    for _ in range(P.FINISH_TURNS):
        a = g.after_turn()
    reached.add(a.rule)                                                         # close
    # thorough-short
    g = P.Guard({})
    stale_search(g, P.NUDGE_STREAK)
    g.after_turn()
    stale_search(g, P.FINISH_GRACE, q="y")
    reached.add(g.after_turn(P.AfterContext(rigor="thorough", misses=lambda: ["Breadth: read more sites"])).rule)
    # host-waits, guessed-url, near-duplicate
    now = [1000.0]
    g = P.Guard({}, clock=lambda: now[0])
    g.judge(P.Call("fetch_page", {"url": BUSY}, {"error": "HTTPStatusError: Client error '429 Too Many Requests'"},
                   False), g.before("fetch_page", {"url": BUSY}))
    reached.add(g.before("fetch_page", {"url": BUSY + "?x"}).rule)
    for path in ("a", "b"):
        u = f"https://{HOST}/{path}"
        g.judge(P.Call("fetch_page", {"url": u}, {"error": "HTTPStatusError: Client error '404 Not Found'"}, False),
                g.before("fetch_page", {"url": u}))
    reached.add(g.before("fetch_page", {"url": f"https://{HOST}/c"}).rule)
    g.judge(P.Call("web_search", {"query": "hydrogen strategy targets"}, {"results": []}, True))
    reached.add(g.before("web_search", {"query": "hydrogen targets"}).rule)
    assert reached == {r.name for r in P.GUARD_RULES}


def test_a_429_waits_for_its_retry_after_then_the_host_is_asked_again():
    now = [1000.0]
    verdicts = [{"host": "busy.example.org", "route": "direct", "ok": False, "evidence": "HTTP 429 (Retry-After 5 s)",
                 "at": 999.0, "until": 2000.0}]
    g = P.Guard({}, verdicts, clock=lambda: now[0])
    g.judge(P.Call("fetch_page", {"url": BUSY}, {"error": "HTTPStatusError: Client error '429 Too Many Requests'"},
                   False), g.before("fetch_page", {"url": BUSY}))
    assert g.paused("busy.example.org")["seconds"] == 5
    assert g.before("browser_open", {"url": BUSY}).refusal is not None
    assert g.before("fetch_page", {"url": "https://other.example.org/"}).refusal is None
    now[0] += 6
    assert g.before("fetch_page", {"url": BUSY}).refusal is None
    # without a verdict, the answer's own words, else the default
    g = P.Guard({}, clock=lambda: now[0])
    g.judge(P.Call("browser_open", {"url": BUSY}, {"url": BUSY, "text": '{"retryAfter":12}', "http_status": 429},
                   True), g.before("browser_open", {"url": BUSY}))
    assert g.paused("busy.example.org")["seconds"] == 12


def test_links_search_results_redirects_and_the_objective_are_never_guesses():
    g = P.Guard({}, objective=f"Read https://{HOST}/given_en please")
    assert g.before("fetch_page", {"url": f"https://{HOST}/given_en"}).unseen_url is None
    g.judge(P.Call("browser_open", {"url": OVERVIEW},
                   {"url": OVERVIEW, "title": "Hydrogen", "text": "Hydrogen page",
                    "elements": [f'e1 a "Funding" -> {LINKED}']}, True))
    assert g.before("fetch_page", {"url": LINKED + "/"}).unseen_url is None    # normalised: trailing slash
    g.judge(P.Call("fetch_page", {"url": "https://old.example.org/x"},
                   {"url": f"https://{HOST}/moved_en", "markdown": "moved here " * 30, "title": "Moved"}, True))
    assert g.before("fetch_page", {"url": f"https://www.{HOST}/moved_en"}).unseen_url is None
    assert g.before("fetch_page", {"url": f"https://{HOST}/guess_en"}).unseen_url == f"https://{HOST}/guess_en"
    # a failed call's own URL does not become seen through its error text
    g.judge(P.Call("fetch_page", {"url": f"https://{HOST}/guess_en"},
                   {"error": f"HTTPStatusError: Client error '404 Not Found' for url 'https://{HOST}/guess_en'"},
                   False), g.before("fetch_page", {"url": f"https://{HOST}/guess_en"}))
    assert g.before("fetch_page", {"url": f"https://{HOST}/guess_en"}).unseen_url is not None
    assert g.guesses(HOST) == 1


def test_what_counts_as_new_per_tool():
    g = P.Guard({})

    def j(tool, result, args=None, refused=False):
        return g.judge(P.Call(tool, args or {}, result, True, refused=refused)).verdict
    page = {"url": OVERVIEW, "title": "Hydrogen", "markdown": "The hydrogen page text. " * 20}
    assert j("fetch_page", page, {"url": OVERVIEW}) == P.NEW
    assert j("fetch_page", page, {"url": OVERVIEW}) == P.STALE                    # read again
    assert j("browser_open", {**page, "markdown": "", "text": "other rendering " * 20}, {"url": OVERVIEW}) == P.STALE
    assert j("fetch_page", {"url": "https://x.example.org/f", "markdown": "This URL is a PDF file. Use download_file "
             "to fetch it.", "chars": 0, "title": ""}) == P.STALE
    assert j("browser_open", {"url": "https://x.example.org/n", "text": "nf", "http_status": 404}) == P.STALE
    assert j("web_search", {"results": [{"url": OVERVIEW}]}) == P.NEW
    assert j("web_search", {"results": [{"url": OVERVIEW + "/"}]}) == P.STALE      # all seen
    assert j("web_search", {"results": []}) == P.STALE
    paper = {"title": "Attention Is All You Need", "doi": "10.1/abc", "arxiv_id": "1706.03762v5"}
    assert j("search_papers", {"results": [paper]}) == P.NEW
    assert j("search_papers", {"results": [{"title": "attention is all you need!", "arxiv_id": "1706.03762"}]}) \
        == P.STALE
    assert j("download_file", {"verified": True, "sha256": "aa", "path": "/x"}) == P.NEW
    assert j("download_file", {"verified": True, "sha256": "aa", "path": "/y"}) == P.STALE
    assert j("download_file", {"partial": True, "this_call_bytes": 10}) == P.NEW
    assert j("save_to_library", {"saved": True, "item": "a.md"}) == P.NEW
    assert j("save_to_library", {"saved": False, "already_in_library": True}) == P.STALE
    assert j("computer_act", {"screen": "changed"}) == P.NEW
    assert j("computer_act", {"screen": "unchanged"}) == P.NEUTRAL
    assert j("computer_act", {"screen": "unchanged", "error": "a line did not run"}) == P.STALE
    assert j("browser_type", {"ok": True}) == P.NEUTRAL
    assert j("sign_in", {"signed_in": False}) == P.NEUTRAL
    assert j("web_search", {"results": [{"url": "https://new.example.org/"}]}, refused=True) == P.STALE
    assert j("research_subtasks", {"parts": [{"summary": "s"}]}) == P.NEW
    assert j("not_a_tool", {"x": 1}) == P.NEUTRAL


def test_near_duplicate_searches():
    assert P.query_words('site:energy.example.org "EU Hydrogen Strategy" -site:x.org the 40 GW') == \
        frozenset({"hydrogen", "strategy", "40", "gw"})
    assert P.near_copy(frozenset({"hydrogen", "40"}), frozenset({"hydrogen", "strategy", "40"}))
    assert not P.near_copy(frozenset({"hydrogen", "storage", "salt"}), frozenset({"hydrogen", "strategy", "40"}))
    g = P.Guard({})
    g.judge(P.Call("web_search", {"query": "hydrogen strategy 40 GW"}, {"results": [{"url": OVERVIEW}]}, True))
    assert g.before("web_search", {"query": "hydrogen 40 GW"}).stale is None      # the earlier one found something
    g.judge(P.Call("web_search", {"query": "hydrogen strategy electrolysers"}, {"results": []}, True))
    b = g.before("web_search", {"query": '"hydrogen" electrolysers'})
    assert b.stale and "nearly the same" in b.note
    # what it brings decides (review N12 #2): a new result is progress, whatever its words; the note is not given
    j = g.judge(P.Call("web_search", {"query": "x"}, {"results": [{"url": "https://n.example.org/"}]}, True), b)
    assert j.verdict == P.NEW and j.note is None
    # nothing new: stale, and the answer says it was a near copy
    b = g.before("web_search", {"query": "hydrogen electrolysers"})
    j = g.judge(P.Call("web_search", {"query": "hydrogen electrolysers"}, {"results": []}, True), b)
    assert j.verdict == P.STALE and "nearly the same" in j.why and "nearly the same" in j.note
    assert g.before("search_papers", {"query": "hydrogen electrolysers"}).stale is None   # another family


def test_a_campaign_session_starts_its_counts_afresh_and_keeps_the_seen_sets():
    state: dict = {}
    g = P.Guard(state)
    g.judge(P.Call("web_search", {"query": "q"}, {"results": [{"url": OVERVIEW}]}, True))
    stale_search(g, P.NUDGE_STREAK)
    assert g.after_turn().rule == "nudge"
    g2 = P.Guard(json.loads(json.dumps(state)))                                  # the next session's run, from disk
    g2.new_session()
    assert g2.st["streak"] == 0 and not g2.st["said"]
    assert g2.judge(P.Call("web_search", {"query": "q2"}, {"results": [{"url": OVERVIEW}]}, True)).verdict == P.STALE


def test_a_campaign_session_with_no_progress_ends_the_session_not_the_campaign():
    from scout.agent import Scout
    rec = TaskRecord.create("Survey salt cavern storage", tor=False)
    s = Scout(rec, llm=FakeLLM([]), client_factory=Site().client, session_minutes=30)
    ended = {}
    s._end_session = lambda why: ended.setdefault("why", why)
    stale_search(s._noprog, P.NUDGE_STREAK)
    assert s._guard_after_turn() is False and scout_messages(rec, NUDGE)
    stale_search(s._noprog, P.FINISH_GRACE, q="y")
    assert s._guard_after_turn() is True and "found nothing new" in ended["why"]


def test_an_old_record_without_progress_state_loads_and_runs():
    rec = TaskRecord.create("Read the hydrogen page", tor=False)
    rec.state = {"calls": {}, "fail_streak": 0}
    rec.save()
    old = TaskRecord.load(rec.id)
    assert "progress" not in old.state
    out, _, _ = run([[call("fetch_page", url=OVERVIEW)], [call("finish", report="- [done] read")]], rec=old)
    assert out.status == "done" and out.state["progress"]["counted"] == 1
    assert P.for_show({}) == [] and P.step_tag(SimpleNamespace(state={}), SimpleNamespace(n=1)) == ""


def test_status_text_reading():
    assert P.status_of({"error": "HTTPStatusError: Client error '404 Not Found' for url 'https://x/404/y'"}) == 404
    assert P.status_of({"error": "HTTP 429 (Retry-After 3 s)"}) == 429
    assert P.status_of({"http_status": 410}) == 410
    assert P.status_of({"error": "ConnectError: no route"}) is None
    assert P.status_of({"error": "HTTPError: no answer from 127.0.0.1:8080"}) is None
    assert P.norm_url("HTTPS://WWW.Example.org/a/?b=1&amp;c=2#top") == "https://example.org/a?b=1&c=2"


def test_a_share_of_stale_steps_nudges_without_four_in_a_row():
    g = P.Guard({})
    n = 0
    for k, stale in enumerate([1, 1, 1, 0, 1, 1, 1, 0, 1, 1]):
        n += 1
        res = {"results": []} if stale else {"results": [{"url": f"https://n{k}.example.org/"}]}
        g.judge(P.Call("web_search", {"query": f"q{k}"}, res, True), step=n)
        assert g.st["streak"] < P.NUDGE_STREAK
        act = g.after_turn()
    assert act is not None and act.rule == "nudge"                   # 8 of the last 10
    # two of every three stale, for as long as it goes: never nudged (a task that moves)
    g = P.Guard({})
    for k in range(30):
        res = {"results": [{"url": f"https://m{k}.example.org/"}]} if k % 3 == 2 else {"results": []}
        g.judge(P.Call("web_search", {"query": f"z{k}"}, res, True), step=k)
        assert g.after_turn() is None


def test_an_api_query_that_returns_only_seen_results_is_stale():
    # The orchestrator's link between N11 and N12 (2026-12-23): api_query's results count like a paper search's.
    from scout import progress
    assert progress.novelty_for("api_query").name == "papers"
    guard = progress.Guard({})
    for page, site, expected in [(1, "a", P.NEW), (2, "a", P.STALE), (3, "b", P.NEW)]:
        result = {"site": site, "results": [{"id": "42"}], "next_parameters": {"page": page + 1}}
        assert guard.judge(P.Call("api_query", {}, result, True), step=page).verdict == expected


# -- the second-model review of N12 (GPT Sol, 2026-12-25) --------------------------------------------------------------

class Hosts(Site):
    """Site, and more: a host name holding a secret, a redirect to a host that answers 429, a redirect to a 404."""

    def __init__(self, secret_host: str = "", retry: str = "30"):
        super().__init__()
        self.secret_host, self.retry = secret_host, retry

    def handler(self, request: httpx.Request) -> httpx.Response:
        u, host = str(request.url), request.url.host
        if self.secret_host and host == self.secret_host:
            self.asked.append(u)
            return httpx.Response(429 if request.url.path == "/busy" else 404, text="no",
                                  headers={"retry-after": self.retry})
        if host == "entry.example.org":
            self.asked.append(u)
            to = "https://limited.example.org/final" if request.url.path == "/start" else "https://other.example.org/gone"
            return httpx.Response(302, headers={"location": to})
        if host == "limited.example.org":
            self.asked.append(u)
            return httpx.Response(429, text="slow down", headers={"retry-after": self.retry})
        if host == "other.example.org":
            self.asked.append(u)
            return httpx.Response(404, text="gone")
        return super().handler(request)


def test_review_1_a_host_name_holding_a_secret_never_reaches_the_record_as_a_key():
    from scout import redact
    secret = "zq7secretxk9"
    host = f"{secret}.example.org"
    rec = TaskRecord.create("Read the pages of that site.", tor=False)
    redact.attach(rec).add(secret)
    script = [[call("fetch_page", url=f"https://{host}/a")],                # a guess: 404
              [call("fetch_page", url=f"https://{host}/busy")],             # 429: the host is paused
              [call("finish", report="- [not done] the site answered 429 and 404")]]
    rec, _, _ = run(script, rec=rec, site=Hosts(secret_host=host))
    p = rec.state["progress"]
    assert p["paused"] and p["guessed"]
    assert all(secret not in k for k in list(p["paused"]) + list(p["guessed"]))
    assert secret not in (rec.dir / "task.json").read_text()
    reloaded = TaskRecord.load(rec.id)                                     # the guard reads it back by the hash
    g = P.Guard(reloaded.state)
    assert g.guesses(host) == 1 and g.paused(host) is not None


def test_review_1_an_older_record_with_hosts_as_keys_loads():
    state = {"progress": {"guessed": {HOST: 3}, "paused": {"busy.example.org": {"until": 9e9, "seconds": 30,
                                                                                  "at": 1.0}}}}
    g = P.Guard(state)
    assert g.paused("busy.example.org")["seconds"] == 30 and g.guesses(HOST) == 0   # which URLs is unknown: none
    assert all(k.startswith("h:") for k in list(g.st["paused"]) + list(g.st["guessed"]))
    assert g.before("fetch_page", {"url": BUSY}).refusal is not None
    assert any("busy.example.org answered 429" in line for line in P.for_show(state))
    old = {"progress": {"counted": 1, "paused": {"busy.example.org": {"until": 9e9, "seconds": 30, "at": 1.0}}}}
    assert any("busy.example.org answered 429" in line for line in P.for_show(old))


def test_review_2_searches_with_the_same_words_on_other_sites_that_find_new_sources_are_progress():
    sites = [f"s{i}.example.org" for i in range(6)]
    by_query = {f"site:{s} hydrogen storage": [f"https://{s}/report"] for s in sites}
    script = ([[call("web_search", query="site:a.example.org hydrogen storage")]]
              + [[call("web_search", query=f"site:{s} hydrogen storage")] for s in sites]
              + [[call("fetch_page", url=OVERVIEW)], [call("finish", report="- [done] six reports found")]])
    rec, llm, _ = run(script, web_search_fn=searcher(by_query), max_steps=30)
    assert rec.state["progress"]["stale_steps"] == 1                        # only the first found nothing
    assert not scout_messages(rec, NUDGE) and not scout_messages(rec, FINISH_NOW)
    fetch = next(s for s in rec.steps if s.tool == "fetch_page")
    assert fetch.ok and rec.status == "done"


def test_review_3_a_hand_off_during_finish_now_resumes_the_research():
    script, _ = r05_script("unused")
    script = script[:16] + [[call("hand_to_human", reason="a person must open the strategy PDF", url=OVERVIEW)]]
    rec, _, _ = run(script, web_search_fn=r05_search())
    assert scout_messages(rec, FINISH_NOW) and rec.status == "needs_human"
    assert rec.state["progress"]["finishing"]
    again = TaskRecord.load(rec.id)
    out, llm, _ = run([[call("web_search", query="hydrogen strategy pdf annex")],
                       [call("finish", report="- [done] read what the person opened")],
                       [call("finish", report="- [done] read what the person opened")]], rec=again,   # R7 asks once
                      web_search_fn=searcher(default=["https://annex.example.org/strategy.pdf"]))
    assert len(llm.offered[0]) > len(P.FINISH_TOOLS)                        # every tool again
    search = [s for s in out.steps if s.tool == "web_search"][-1]
    assert search.ok and "Scout ended the research" not in search.summary, out.report
    assert out.status == "done" and not out.state["progress"]["finishing"], out.report


def test_review_4_a_report_rg3_sends_back_on_the_last_finish_turn_lifts_the_finish_instead_of_closing(monkeypatch):
    from scout.agent import Scout
    rec = TaskRecord.create("Is hydrogen storage in salt caverns safe? Survey the evidence.", tor=False)
    rec.state["rigor"] = "thorough"
    rec.state["progress"] = {"finishing": True, "finish_turns": P.FINISH_TURNS - 1, "said": ["nudge", "finish"]}
    rec.save()
    misses = iter([["Corroboration: the claim on leaks has one source"], []])
    monkeypatch.setattr(Scout, "_insufficient", lambda self, report: next(misses))
    script = [[call("finish", report="- [done] caverns are safe (one source)")],
              [call("finish", report="- [partial] caverns: one source, not corroborated")]]
    out, llm, _ = run(script, rec=rec, max_steps=30)
    assert out.pause_reason != "no-progress" and not scout_messages(out, "Stopped: the last steps found nothing new")
    assert any(a["rule"] == "lifted" for a in out.state["progress"]["actions"])
    assert len(llm.offered) == 2 and len(llm.offered[1]) > len(P.FINISH_TOOLS)   # the second turn may research again
    assert "not corroborated" in out.report


def test_review_5_target_urls_and_urls_with_parentheses_are_never_guesses():
    from scout import targets
    from scout.agent import Scout
    rec = TaskRecord.create("Collect the targets.", tor=False)
    rec.targets = targets.parse([{"id": "t", "citation": {"title": "Target", "url": "https://example.org/target"}}])
    s = Scout(rec, llm=FakeLLM([]), client_factory=Site().client)
    g = s._noprog
    for path in ("a", "b"):
        u = f"https://example.org/{path}"
        g.judge(P.Call("fetch_page", {"url": u}, {"error": "HTTPStatusError: 404", "http_status": 404}, False),
                g.before("fetch_page", {"url": u}))
    assert g.guesses("example.org") == 2
    assert g.before("fetch_page", {"url": "https://example.org/target"}).refusal is None
    assert g.before("fetch_page", {"url": "https://example.org/other"}).refusal is not None
    # balanced parentheses are part of a URL; a closing one around it is not
    g = P.Guard({}, objective="Read https://example.org/user(given) and (see https://example.org/aside).")
    assert g.before("fetch_page", {"url": "https://example.org/user(given)"}).unseen_url is None
    assert g.before("fetch_page", {"url": "https://example.org/aside"}).unseen_url is None
    g.judge(P.Call("web_search", {"query": "q"}, {"results": [{"url": "https://example.org/page(reported)"}]}, True))
    assert g.before("fetch_page", {"url": "https://example.org/page(reported)"}).unseen_url is None
    assert P.urls_in("[x](https://example.org/md) https://en.example.org/wiki/Foo_(bar).") == \
        ["https://example.org/md", "https://en.example.org/wiki/Foo_(bar)"]


def test_review_6_the_same_missing_url_twice_is_one_guess():
    g = P.Guard({})
    for _ in range(2):
        u = f"https://{HOST}/missing"
        g.judge(P.Call("fetch_page", {"url": u}, {"error": "HTTPStatusError: 404", "http_status": 404}, False),
                g.before("fetch_page", {"url": u}))
    assert g.guesses(HOST) == 1
    assert g.before("fetch_page", {"url": f"https://{HOST}/new"}).refusal is None
    u = f"https://{HOST}/other"
    g.judge(P.Call("fetch_page", {"url": u}, {"error": "HTTPStatusError: 404", "http_status": 404}, False),
            g.before("fetch_page", {"url": u}))
    assert g.before("fetch_page", {"url": f"https://{HOST}/new"}).refusal is not None


def test_review_7_a_429_or_a_404_after_a_redirect_is_the_answering_host_s():
    site = Hosts()
    script = [[call("fetch_page", url="https://entry.example.org/start")],    # -> limited.example.org: 429
              [call("fetch_page", url="https://limited.example.org/again")],  # refused: it waits
              [call("fetch_page", url="https://entry.example.org/old")],      # -> other.example.org/gone: 404
              [call("finish", report="- [not done] limited asked to wait")]]
    rec, _, _ = run(script, site=site, objective="Read https://entry.example.org/start and "
                    "https://limited.example.org/again and https://entry.example.org/old")
    g = P.Guard(rec.state)
    assert g.paused("limited.example.org") and not g.paused("entry.example.org")
    assert g.paused("limited.example.org")["seconds"] == 30                  # the answer's own Retry-After
    assert "https://limited.example.org/again" not in site.asked
    dead = {(d["host"], d["path"]) for d in rec.state.get("route_dead_paths") or []}
    assert ("other.example.org", "/gone") in dead and ("entry.example.org", "/old") not in dead
    failed = next(s for s in rec.steps if s.tool == "fetch_page")
    assert failed.ok is False


def test_review_8_calls_refused_while_a_host_waits_are_no_repeats_for_r4():
    from scout.agent import Scout
    now = [1000.0]

    class Clocked(FakeLLM):
        def chat(self, role, messages, **kw):
            if role == "planner":
                now[0] += 2                                                   # each planner turn: 2 s later
            return super().chat(role, messages, **kw)
    site = Hosts(retry="5")
    busy = "https://limited.example.org/final"
    llm = Clocked([[call("fetch_page", url=busy)]] * 4 + [[call("finish", report="- [not done] it asked to wait")]])
    rec = TaskRecord.create(f"Read {busy}", tor=False)
    s = Scout(rec, llm=llm, client_factory=site.client, web_search_fn=searcher())
    s._noprog.clock = lambda: now[0]
    rec = s.run()
    fetches = [st for st in rec.steps if st.tool == "fetch_page"]
    assert [("answered 429" in st.summary) for st in fetches] == [False, True, True, False]
    assert site.asked.count(busy) == 2                                        # the retry after its 5 s went out
    assert "You already made this exact" not in fetches[-1].summary


def test_review_9_new_text_at_a_url_read_before_is_new():
    g = P.Guard({})

    def j(tool, text):
        return g.judge(P.Call(tool, {"url": OVERVIEW}, {"url": OVERVIEW, "markdown": text}, True)).verdict
    assert j("fetch_page", "The price is 10 euro. " * 20) == P.NEW
    assert j("fetch_page", "The price is 12 euro. " * 20) == P.NEW            # it changed
    assert j("fetch_page", "The price is 12 euro. " * 20) == P.STALE          # unchanged
    assert j("browser_open", "another rendering of the page " * 20) == P.STALE   # the same URL, another reader
    assert j("browser_open", "the page after a click on 'More' " * 20) == P.NEW   # the browser's own page changed


def test_review_10_records_with_the_same_title_and_other_dois_are_other_works():
    g = P.Guard({})

    def j(*papers):
        return g.judge(P.Call("search_papers", {"query": "q"}, {"results": list(papers)}, True)).verdict
    assert j({"title": "Editorial", "doi": "10.1/a"}) == P.NEW
    assert j({"title": "Editorial", "doi": "10.1/b"}) == P.NEW
    assert j({"title": "Editorial", "doi": "10.1/b"}) == P.STALE
    assert j({"title": "editorial"}) == P.STALE                                 # no identifier: the title decides
    assert j({"title": "Another one"}) == P.NEW


def test_review_11_a_campaign_session_after_an_interrupted_turn_starts_without_the_old_peak():
    state: dict = {}
    g = P.Guard(state)
    stale_search(g, P.NUDGE_STREAK)                       # four stale steps, and the turn never ended
    g2 = P.Guard(json.loads(json.dumps(state)))
    g2.new_session()
    stale_search(g2, 1, q="next")
    assert g2.after_turn() is None


def test_review_12_a_guard_close_with_nothing_new_found_stays_failed():
    script = [[call("web_search", query=f"nothing {i}")] for i in range(P.NUDGE_STREAK + P.FINISH_GRACE)]
    script += ["I keep looking."] * (P.FINISH_TURNS + 1)
    rec, _, _ = run(script, default="- [not done] nothing found")
    assert rec.pause_reason == "no-progress" and rec.status == "failed"
