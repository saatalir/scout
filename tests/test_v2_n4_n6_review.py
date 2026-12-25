"""V2 N4-N6, the second-model review (GPT Sol, 2026-12-25): one test (or a few) per finding, each failing before its
fix. The finding's number is in each test's name."""

from __future__ import annotations

import httpx
import pytest

from scout import complete, leads, targets
from scout.agent import Scout
from scout.library import Item, save_item
from scout.task import TaskRecord
from test_phase1 import FakeLLM, call, make_pdf
from test_v2_n4 import mock


def _targets(tmp_path, text: str) -> list[dict]:
    f = tmp_path / "t.yaml"
    f.write_text(text)
    return targets.load(f)


# -- 15: malformed citations are refused when the file is read ------------------------------------------------------

@pytest.mark.parametrize("text, words", [
    ("- {id: a, citation: {doi: '10.nonsense'}}\n", ["entry 1 (id 'a')", "field 'doi' must be a DOI"]),
    ("- {id: a, citation: {doi: '10.12/x'}}\n", ["field 'doi' must be a DOI"]),
    ("- {id: a, citation: {url: 'https://[broken'}}\n", ["entry 1 (id 'a')", "field 'url' must be an http(s) URL"]),
    ("- {id: a, citation: {url: 'https://h.example:99999/x'}}\n", ["field 'url' must be an http(s) URL"]),
    ("- {id: a, citation: {url: 'https:///nohost'}}\n", ["field 'url' must be an http(s) URL"]),
])
def test_15_malformed_citations_are_refused_by_load(tmp_path, text, words):
    with pytest.raises(targets.TargetsError) as e:
        _targets(tmp_path, text)
    msg = str(e.value)
    assert "Fix" in msg and str(tmp_path / "t.yaml") in msg
    for w in words:
        assert w in msg, (w, msg)


def test_15_good_citations_still_load(tmp_path):
    [t] = _targets(tmp_path, "- {id: a, citation: {doi: '10.1234/abc.def', url: 'https://h.example:8443/f?q=1'}}\n")
    rec = TaskRecord.create("x", tor=False)
    rec.targets = [t]
    assert targets.outcomes(rec)[0]["outcome"] == "lead"


# -- 1: a redirected 404 never proves an absence ------------------------------------------------------------------

def _redirecting(request: httpx.Request) -> httpx.Response:
    u = request.url
    if u.host == "www.ebi.ac.uk":
        return httpx.Response(200, json={"resultList": {"result": []}})
    if u.host == "doi.org":                                   # the DOI is registered: doi.org redirects
        return httpx.Response(302, headers={"location": "https://pub.example/landing/gone"})
    if u.host == "arxiv.org":                                 # arXiv's PDF moved to a CDN that has lost it
        return httpx.Response(301, headers={"location": "https://cdn.example/files/x.pdf"})
    return httpx.Response(404, text="not here")


def _run(script, handler):
    rec = TaskRecord.create("get the paper", tor=False)
    return Scout(rec, llm=FakeLLM(script), client_factory=mock(handler)).run()


FINISH = call("finish", report="[not done] the paper")


def test_1_a_doi_redirected_to_a_publisher_404_stays_open():
    rec = _run([[call("download_file", url="https://pub.example/paper.pdf", doi="10.9999/moved",
                      expected_kind="pdf")], [FINISH]], _redirecting)
    [ld] = rec.leads
    assert ld["status"] == "open" and ld["reason"] != "absent", ld


def test_1_an_arxiv_pdf_redirected_to_a_cdn_404_stays_open():
    rec = _run([[call("download_file", url="https://arxiv.org/abs/2401.00001", arxiv="2401.00001",
                      expected_kind="pdf")], [FINISH]], _redirecting)
    [ld] = rec.leads
    assert ld["status"] == "open" and ld["reason"] != "absent", ld


def test_1_the_authorities_own_404_still_proves_it():
    def own(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.ebi.ac.uk":
            return httpx.Response(200, json={"resultList": {"result": []}})
        return httpx.Response(404, text="no such thing")
    rec = _run([[call("download_file", url="https://arxiv.org/abs/2401.00002", arxiv="2401.00002",
                      expected_kind="pdf")], [FINISH]], own)
    assert rec.leads[0]["closed_by"] == "absent"
    rec = _run([[call("download_file", url="https://pub.example/p.pdf", doi="10.9999/never",
                      expected_kind="pdf")], [FINISH]], own)
    assert rec.leads[0]["closed_by"] == "absent"
    # a URL-only file: a redirect to another path that answers 404 is not the URL's own answer
    seen = [leads.Seen(httpx.HTTPStatusError("x", request=httpx.Request("GET", "https://h.example/new/f.csv"),
                                             response=httpx.Response(404, request=httpx.Request(
                                                 "GET", "https://h.example/new/f.csv"))),
                       "https://h.example/new/f.csv", "asked")]
    assert leads.proven_absent(seen, leads.Want(url="https://h.example/f.csv"), {}) == []


def _status(code: int, url: str = "https://h.example/f") -> httpx.HTTPStatusError:
    req = httpx.Request("GET", url)
    return httpx.HTTPStatusError("x", request=req, response=httpx.Response(code, request=req))


def _rec_with(tmp_path, text: str, **kw) -> TaskRecord:
    rec = TaskRecord.create("x", **({"tor": False} | kw))
    rec.targets = _targets(tmp_path, text)
    rec.save()
    return rec


# -- 2: a DOI-only absence does not close a target that also has an arXiv id --------------------------------------

def test_2_every_identifier_of_the_target_must_be_disproved(tmp_path):
    rec = _rec_with(tmp_path, "- {id: t, citation: {doi: '10.1234/stale', arxiv: '2401.11111'}}\n")
    ld = leads.from_fetch(rec, {"url": "https://pub.example/x.pdf", "doi": "10.1234/stale"},
                          {"seen": [leads.Seen(_status(404), "https://pub.example/x.pdf", "asked")],
                           "answers": {"https://doi.org/10.1234/stale": 404}}, tool="download_file")
    assert ld["closed_by"] == "absent" and ld["absent_ids"] == {"doi": "10.1234/stale"}
    [o] = targets.outcomes(rec)
    assert o["outcome"] == "lead" and o.get("negative") != "absent", o
    assert "arxiv 2401.11111" in o["detail"]
    rec.status, rec.pause_reason = "partial", "step-cap"
    rec.save()
    m = complete.missing(TaskRecord.load(rec.id))
    assert [t["id"] for t in m["targets"]] == ["t"]                    # carried: the arXiv id was never disproved
    # the arXiv id disproved too: now the target is a proven absence
    leads.from_fetch(rec, {"url": "https://arxiv.org/abs/2401.11111", "arxiv": "2401.11111"},
                     {"seen": [leads.Seen(_status(404, "https://arxiv.org/pdf/2401.11111"),
                                          "https://arxiv.org/pdf/2401.11111", "arxiv")]}, tool="download_file")
    [o] = targets.outcomes(rec)
    assert o["outcome"] == "negative" and o["negative"] == "absent"


def test_2_an_isbn_target_is_never_proven_absent(tmp_path):
    rec = _rec_with(tmp_path, "- {id: b, citation: {doi: '10.1234/book', isbn: '978-0-306-40615-7'}}\n")
    leads.from_fetch(rec, {"url": "https://pub.example/b.pdf", "doi": "10.1234/book"},
                     {"seen": [], "answers": {"https://doi.org/10.1234/book": 404}}, tool="download_file")
    assert targets.outcomes(rec)[0]["outcome"] == "lead"


# -- 4: an explicit bibliographic conflict says no ------------------------------------------------------------------

@pytest.mark.parametrize("c, other", [
    ({"title": "Annual Outlook", "authors": ["Smith, Jane"], "year": 2025},
     {"title": "Annual Outlook", "authors": ["Other, A."], "year": 2025}),
    ({"title": "Annual Outlook", "year": 2025}, {"title": "Annual Outlook", "year": 2020}),
    ({"doi": "10.1111/book", "edition": "2nd", "isbn": "9780306406157"},
     {"doi": "10.1111/book", "edition": "1st", "isbn": "9781861972712"}),
    ({"doi": "10.1111/book", "isbn": "9780306406157"}, {"doi": "10.1111/book", "isbn": "9781861972712"}),
    ({"doi": "10.1111/book", "edition": "2nd"}, {"doi": "10.1111/book", "edition": "first edition"}),
])
def test_4_a_conflict_is_no_match(c, other):
    assert not targets.matches(c, other)


@pytest.mark.parametrize("c, other", [
    ({"title": "Annual Outlook", "authors": ["Jane Smith"], "year": 2025},
     {"title": "Annual outlook", "authors": ["Smith, J.", "Doe, A."], "year": 2024}),     # a year apart: a preprint
    ({"doi": "10.1111/book", "edition": "2nd"}, {"doi": "10.1111/book", "edition": "second edition"}),
])
def test_4_what_agrees_still_matches(c, other):
    assert targets.matches(c, other)


def test_4_the_library_is_judged_by_the_same_matcher(tmp_path):
    save_item(Item(title="Annual Outlook", authors=["Other, A."], year=2020, kind="other",
                   source_url="https://reports.example/outlook-2020"), task_id="other-task")
    save_item(Item(title="A Book", doi="10.1111/book", kind="other", extra={"edition": "1st", "isbn": "9781861972712"}),
              task_id="other-task")
    rec = _rec_with(tmp_path, "- {id: o, citation: {title: Annual Outlook, authors: Smith, year: 2025}}\n"
                              "- {id: b, citation: {doi: '10.1111/book', edition: 2nd, isbn: '978-0-306-40615-7'}}\n")
    assert [o["outcome"] for o in targets.outcomes(rec)] == ["lead", "lead"]
    # in the task's own files too
    md, _ = save_item(Item(title="Annual Outlook", authors=["Other, A."], year=2020), task_id=rec.id)
    rec.files.append(str(md))
    assert targets.outcomes(rec)[0]["outcome"] == "lead"


# -- 5: equivalent citations are recognised --------------------------------------------------------------------

def test_5_an_arxiv_link_and_a_title_only_free_text_find_the_item(tmp_path):
    rec = _rec_with(tmp_path, "- {id: ax, citation: {arxiv: '2401.99999'}}\n- {id: tx, citation: 'Yearly values'}\n"
                              "- {id: d, citation: {doi: '10.5555/abc'}}\n")
    for item in (Item(title="Some preprint", source_url="https://arxiv.org/pdf/2401.99999v2"),
                 Item(title="Yearly values", source_url="https://files.example/data.csv", kind="dataset"),
                 Item(title="Via a resolver", source_url="https://doi.org/10.5555/ABC")):
        md, _ = save_item(item, task_id=rec.id)
        rec.files.append(str(md))
    assert [o["outcome"] for o in targets.outcomes(rec)] == ["filed", "filed", "filed"]
    # a free-text citation with an identifier is never matched by its text alone
    assert not targets.matches({"text": "Yearly values doi:10.1/zz", "doi": "10.1/zz"}, {"title": "Yearly values"})


# -- 6: settling never erases a retryable outage -----------------------------------------------------------------

def test_6_two_targets_of_one_doi_keep_the_outage_after_settling(tmp_path):
    rec = _rec_with(tmp_path, "- {id: p1, citation: {doi: '10.9999/x'}, pages: 'p. 1'}\n"
                              "- {id: p2, citation: {doi: '10.9999/x'}, pages: 'p. 9'}\n")
    targets.settle(rec)
    [ld] = rec.leads
    assert ld["reason"] == "not-tried" and leads.targets_of(ld) == ["p1", "p2"] and ld["attempts"] == 0
    leads.from_fetch(rec, {"url": "https://pub.example/x.pdf", "doi": "10.9999/x"},
                     {"seen": [leads.Seen(httpx.ReadTimeout("slow"), "https://pub.example/x.pdf", "asked")]},
                     tool="download_file")
    assert ld["reason"] == "outage" and ld["attempts"] == 1 and leads.automatable(ld)
    retry_at = ld["retry_at"]
    out = targets.settle(rec)
    assert len(rec.leads) == 1 and ld["reason"] == "outage" and ld["attempts"] == 1 and ld["retry_at"] == retry_at
    assert leads.automatable(ld)
    assert [(o["outcome"], o.get("negative")) for o in out] == [("negative", "outage"), ("negative", "outage")]


# -- 12: the route used, not the routes allowed --------------------------------------------------------------------

def test_12_the_outcome_names_the_route_the_file_came_by(tmp_path, capsys):
    from contextlib import contextmanager

    import scout.cli
    from scout import routes
    from scout.net import RouteTransport
    from test_v2_n4 import CSV

    def tor(request):
        return httpx.Response(403, text="no Tor exits")

    def direct(request):
        return httpx.Response(200, content=CSV, headers={"content-type": "text/csv"})

    rec = TaskRecord.create("get the data", routes=["tor", "direct"])
    rec.targets = _targets(tmp_path, "- {id: data, citation: {url: 'https://files.example/data.csv'}}\n")
    rec.save()

    @contextmanager
    def factory(task_routes):
        t = RouteTransport(["tor", "direct"], {"tor": httpx.MockTransport(tor), "direct": httpx.MockTransport(direct)},
                           routes.verdicts_of(rec))
        with httpx.Client(transport=t, follow_redirects=True) as c:
            yield c
    save = call("save_to_library", url="https://files.example/data.csv", title="Data", kind="dataset",
                expected_kind="csv")
    done = Scout(rec, llm=FakeLLM([[save], [call("finish", report="r")], [call("finish", report="r")]]),
                 client_factory=factory).run()
    [o] = targets.outcomes(done)
    assert o["outcome"] == "filed" and o["route"] == "direct", o
    assert "(route direct)" in done.report
    capsys.readouterr()
    assert scout.cli.main(["show", done.id]) == 0
    assert "(route direct)" in capsys.readouterr().out


def test_12_a_lead_names_the_route_its_failure_came_by():
    rec = TaskRecord.create("x", routes=["tor", "direct"])
    rec.route_verdicts = [{"host": "h.example", "route": "tor", "ok": False, "evidence": "HTTP 403", "at": 1.0,
                           "until": 9e12},
                          {"host": "h.example", "route": "direct", "ok": True, "evidence": "HTTP 503", "at": 2.0,
                           "until": 9e12}]
    ld = leads.from_fetch(rec, {"url": "https://h.example/f.csv"},
                          {"seen": [leads.Seen(_status(503, "https://h.example/f.csv"), "https://h.example/f.csv",
                                               "asked")]}, tool="download_file")
    assert ld["route_used"] == "direct" and ld["route"] == "tor,direct"
    assert "route direct (allowed tor,direct)" in leads.describe(ld)


# -- 13: a replay keeps the lead's own identity ---------------------------------------------------------------

@pytest.mark.parametrize("legacy", [False, True, "retried"])
def test_13_a_url_only_retry_can_prove_its_absence(legacy):
    state = {"gone": False}

    def host(request):
        if state["gone"]:
            return httpx.Response(410, text="gone for good")
        raise httpx.ReadTimeout("slow", request=request)
    rec = _run([[call("download_file", url="https://files.example/old.csv", expected_kind="csv")], [FINISH]], host)
    [ld] = rec.leads
    assert ld["reason"] == "outage" and ld["replay"]["args"]["title"] == "old.csv"
    assert ld["replay"]["identity"] == {"url": "https://files.example/old.csv"}
    if legacy:
        del ld["replay"]["identity"]
        if legacy == "retried":
            ld.update(title="old.csv", attempts=2)
    state["gone"] = True
    leads.retry(rec, early=True, client_factory=mock(host))
    assert ld["status"] == "closed" and ld["closed_by"] == "absent", ld


# -- 14: a sub-agent's outage keeps its replay when merged --------------------------------------------------------

def test_14_merging_an_outage_into_a_captcha_lead_brings_its_replay():
    parent, child = TaskRecord.create("p", tor=False), TaskRecord.create("c", tor=False)
    leads.from_denial(parent, "captcha", "click the grid", "https://files.example/data.csv")
    assert not leads.automatable(parent.leads[0])
    import time
    leads.from_fetch(child, {"url": "https://files.example/data.csv"},
                     {"seen": [leads.Seen(httpx.ConnectError("down"), "https://files.example/data.csv", "asked")]},
                     tool="download_file", now=time.time() + 5)
    leads.merge(child, parent)
    [ld] = parent.leads
    assert ld["reason"] == "outage" and ld["replay"]["args"]["url"] == "https://files.example/data.csv"
    assert leads.automatable(ld) and ld["retry_at"]


# -- 3: an interrupted `complete` never publishes a half-made or unlinked task -------------------------------------

def _short(tmp_path, approvals="deny") -> TaskRecord:
    rec = _rec_with(tmp_path, "- {id: d, citation: {url: 'https://files.example/data.csv'}}\n")
    rec.approvals = approvals
    rec.status, rec.pause_reason = "partial", "step-cap"
    rec.save()
    return rec


def test_3_a_failure_before_the_link_leaves_no_task_and_a_retry_makes_one(tmp_path, monkeypatch):
    old = _short(tmp_path)
    real_save = TaskRecord.save
    calls = {"n": 0}

    def failing(self):
        if self.id == old.id:
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("disk full")
        return real_save(self)
    monkeypatch.setattr(TaskRecord, "save", failing)
    with pytest.raises(OSError):
        complete.make(old.id)
    assert TaskRecord.list_ids() == [old.id]                       # nothing runnable was published
    assert not TaskRecord.load(old.id).state.get("completed_by")
    new = complete.make(old.id)                                    # the retry makes exactly one
    assert sorted(TaskRecord.list_ids()) == sorted([old.id, new.id])
    assert new.approvals == "deny" and TaskRecord.load(old.id).state["completed_by"] == [new.id]


def test_3_a_failure_after_the_link_is_finished_by_the_next_complete(tmp_path, monkeypatch):
    old = _short(tmp_path)
    real_replace = complete.os.replace

    def failing(src, dst):
        if str(src).endswith(complete.STAGING + "/" + str(dst).rsplit("/", 1)[-1]):
            raise OSError("interrupted")
        return real_replace(src, dst)
    monkeypatch.setattr(complete.os, "replace", failing)
    with pytest.raises(OSError):
        complete.make(old.id)
    linked = TaskRecord.load(old.id).state
    [nid] = linked["completed_by"]
    assert linked["completing"]["id"] == nid and TaskRecord.list_ids() == [old.id]   # linked, not yet visible
    staged = (old.dir / complete.STAGING / nid / "task.json").read_text()
    assert '"approvals": "deny"' in staged and f'"completes": "{old.id}"' in staged  # whole before it was written
    monkeypatch.setattr(complete.os, "replace", real_replace)
    new = complete.make(old.id)
    assert new.id == nid and new.approvals == "deny" and len(TaskRecord.list_ids()) == 2
    assert "completing" not in TaskRecord.load(old.id).state
    with pytest.raises(complete.CompleteError, match="already completed"):
        complete.make(old.id)


# -- 7: what is missing is computed inside the lock -----------------------------------------------------------------

def test_7_a_filing_just_before_the_lock_is_seen(tmp_path, monkeypatch):
    from contextlib import contextmanager
    old = _short(tmp_path)
    leads.from_fetch(old, {"url": "https://files.example/data.csv"},
                     {"seen": [leads.Seen(httpx.ConnectError("down"), "https://files.example/data.csv", "asked")]},
                     tool="download_file")
    old.save()
    real_lock = complete.task_lock

    @contextmanager
    def late(folder):
        # another holder of the lock filed the data and closed its lead just before `complete` got the lock
        rec = TaskRecord.load(old.id)
        md, _ = save_item(Item(title="Data", source_url="https://files.example/data.csv", kind="dataset"),
                          task_id=rec.id)
        rec.files.append(str(md))
        leads.filed(rec, urls=["https://files.example/data.csv"], doi=None, arxiv=None, item=md.name)
        rec.save()
        with real_lock(folder):
            yield
    monkeypatch.setattr(complete, "task_lock", late)
    with pytest.raises(complete.CompleteError, match="nothing is known to be missing"):
        complete.make(old.id)


# -- 8: what was filed meanwhile is neither carried nor fetched again ----------------------------------------------

def test_8_a_lead_filed_from_a_mirror_is_closed_not_carried(tmp_path):
    rec = _rec_with(tmp_path, "- {id: p, citation: {doi: '10.5555/mirror', title: Mirrored Paper}}\n")
    leads.from_fetch(rec, {"url": "https://pub.example/orig.pdf", "expected_title": "Mirrored Paper"},
                     {"seen": [leads.Seen(httpx.ConnectError("down"), "https://pub.example/orig.pdf", "asked")]},
                     tool="download_file")
    md, _ = save_item(Item(title="Mirrored Paper", doi="10.5555/mirror", source_url="https://mirror.example/p.pdf",
                           kind="paper"), task_id=rec.id)
    rec.files.append(str(md))
    leads.filed(rec, urls=["https://mirror.example/p.pdf"], doi="10.5555/mirror", arxiv=None, item=md.name)
    rec.report = "- [not done] Mirrored Paper: the publisher was down"
    rec.status, rec.pause_reason = "partial", "wall"
    rec.save()
    assert leads.open_ones(rec)                                   # the outage lead on the URL is still open
    with pytest.raises(complete.CompleteError, match="nothing is known to be missing"):
        complete.make(rec.id)                                     # neither the lead nor the report line comes back
    assert TaskRecord.list_ids() == [rec.id]


def test_8_report_lines_only_without_a_structured_outcome():
    rec = TaskRecord.create("Find X", tor=False)
    rec.leads = [{"id": "l1", "status": "closed", "closed_by": "filed", "url": "https://h.example/x", "reason":
                  "outage", "attempts": 1}]
    rec.report = "- [not done] X: the host was down"
    rec.status, rec.pause_reason = "partial", "wall"
    rec.save()
    assert complete.missing(TaskRecord.load(rec.id))["not_done"] == []


def test_8_download_file_with_a_doi_the_library_holds_fetches_nothing(tmp_path):
    f = tmp_path / "p.pdf"
    f.write_bytes(make_pdf("Held Paper"))
    save_item(Item(title="Held Paper", doi="10.5555/held", kind="paper"), task_id="other", file=f)
    asked = []

    def h(request):
        asked.append(str(request.url))
        return httpx.Response(503)
    rec = _run([[call("download_file", url="https://pub.example/held.pdf", doi="10.5555/held", expected_kind="pdf")],
                [call("finish", report="r")]], h)
    assert asked == [] and "already_in_library" in next(m["content"] for m in rec.messages if m["role"] == "tool")


# -- 11: the site profile the browser last moved to is carried ------------------------------------------------------

def test_11_the_saved_site_profile_is_carried_unless_the_task_has_a_slot(tmp_path):
    old = _short(tmp_path, approvals="auto")
    old.state["browser_profile"] = "research-site-x"
    old.save()
    new = complete.make(old.id)
    assert new.state["browser_profile"] == "research-site-x" and new.slot is None
    other = _short(tmp_path, approvals="auto")
    other.slot, other.state["browser_profile"] = "my-slot", "research-site-x"
    other.save()
    assert "browser_profile" not in complete.make(other.id).state


# -- 9: retry-leads on a route that cannot be used ----------------------------------------------------------------

def _outage_task(routes_):
    rec = TaskRecord.create("get the data", routes=routes_)
    leads.from_fetch(rec, {"url": "https://files.example/data.csv"},
                     {"seen": [leads.Seen(httpx.ConnectError("down"), "https://files.example/data.csv", "asked")]},
                     tool="download_file")
    rec.status, rec.pause_reason = "partial", "step-cap"
    rec.save()
    return rec


@pytest.mark.parametrize("route", ["vpn", "tor"])
def test_9_an_unavailable_route_pauses_the_task_route_down_with_its_verdict(route, monkeypatch, capsys):
    from dataclasses import replace

    import scout.cli
    from scout import routes
    from scout.net import TorUnavailable
    if route == "tor":
        def down(stack):
            raise TorUnavailable("the tunnel to tor did not open")
        monkeypatch.setitem(routes.ROUTES, "tor", replace(routes.ROUTES["tor"], open=down))
    rec = _outage_task([route])
    assert scout.cli.main(["retry-leads", rec.id, "--automatable", "--early"]) == 1
    assert "route-down" in capsys.readouterr().err
    after = TaskRecord.load(rec.id)
    assert (after.status, after.pause_reason) == ("waiting", "route-down")
    assert after.routes == [route] and after.leads[0]["status"] == "open" and after.leads[0]["attempts"] == 1
    assert any(v["route"] == route and not v["ok"] for v in after.route_verdicts)
    assert not (after.dir / "run.json").exists()


def test_retry_restores_the_original_pause_after_repeated_outages():
    rec = _outage_task(["direct"])

    def down(routes):
        raise leads.RouteUnavailable("offline")

    for _ in range(2):
        with pytest.raises(leads.RouteUnavailable):
            leads.retry(rec, early=True, client_factory=down)
        rec = TaskRecord.load(rec.id)
        assert (rec.status, rec.pause_reason) == ("waiting", "route-down")
    from scout import routes
    verdicts = routes.verdicts_of(rec)
    verdicts.record(routes.ANY_HOST, "direct", False, "offline")
    verdicts.record("other.example", "direct", False, "403")
    leads.retry(rec, early=True, client_factory=mock(lambda request: httpx.Response(410)))
    assert verdicts.unavailable("direct") is None
    assert verdicts.bad("other.example", "direct")
    after = TaskRecord.load(rec.id)
    assert (after.status, after.pause_reason) == ("partial", "step-cap")
    assert after.leads[0]["closed_by"] == "absent"


def test_file_proof_disagreement_overrides_filing_metadata(tmp_path):
    from scout import proof
    from test_v2_f3 import ASK_9, eighth, write

    evidence = proof.build(write(tmp_path, "wrong.pdf", eighth()), ASK_9)
    assert evidence["checks"]["edition"] == "disagrees"
    md, _ = save_item(Item(title="Campbell Biology", kind="other",
                           extra={"edition": "9th", "proof": evidence}), task_id="other-task")
    rec = _rec_with(tmp_path, "- {id: b, citation: {title: Campbell Biology, edition: 9th}}\n")
    assert targets.outcomes(rec)[0]["outcome"] == "lead"
    rec.files.append(str(md))
    assert targets.outcomes(rec)[0]["outcome"] == "lead"

def test_observed_edition_matters_even_without_an_original_request():
    meta = {"title": "Biology", "proof": {"editions": [8]}}
    assert not targets.matches({"title": "Biology", "edition": "9th"}, meta)
    assert targets.matches({"title": "Biology", "edition": "8th"}, meta)
