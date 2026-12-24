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
