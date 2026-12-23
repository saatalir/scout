"""V2 N4: the lead ledger. A download that gives up leaves a lead (why, evidence, when to retry, attempts); an outage
lead is retried by `retry-leads --automatable` and closed; a proven absence is never retried; a CAPTCHA is never
automatable."""

from __future__ import annotations

import json
import time
from contextlib import contextmanager

import httpx
import pytest

import scout.cli
from scout import leads
from scout.agent import Scout
from scout.task import TaskRecord
from test_phase1 import FakeLLM, call, make_pdf

CSV = b"year,value\n" + b"".join(f"{y},{y % 7}\n".encode() for y in range(1900, 2100))
PDF = make_pdf("Hydrogen Blending in Gas Grids")


def mock(handler):
    @contextmanager
    def factory(tor: bool = False):
        with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as c:
            yield c
    return factory


class Host:
    """A file host that is down (503) until `up` is set."""

    def __init__(self, down_status: int = 503):
        self.up, self.down_status, self.asked = False, down_status, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(str(request.url))
        if request.url.host == "files.example" and request.url.path == "/data.csv":
            if not self.up:
                return httpx.Response(self.down_status, text="busy")
            return httpx.Response(200, content=CSV, headers={"content-type": "text/csv"})
        return httpx.Response(404)


def run(script, handler, objective="get the data", **kw):
    rec = TaskRecord.create(objective, tor=False)
    return Scout(rec, llm=FakeLLM(script), client_factory=mock(handler), **kw).run()


DOWNLOAD = call("download_file", url="https://files.example/data.csv", expected_kind="csv")
FINISH = call("finish", report="[not done] the data: the host was down")


# -- the tables ------------------------------------------------------------------------------------------------

def test_the_tables_are_well_formed():
    names = [r.name for r in leads.REASONS]
    assert len(names) == len(set(names))
    for r in leads.REASONS:
        assert r.negative in (None, *leads.NEGATIVES), r.name
        assert not (r.automatable and r.negative != "outage"), f"only an outage is automatable: {r.name}"
        assert not (r.automatable and r.person), r.name
        assert (r.retry_after is not None) == r.automatable, r.name
    assert names.index("absent") < names.index("outage"), "a proven absence wins over an outage"
    assert leads.reason("captcha").person and not leads.reason("captcha").automatable
    for rule in leads.BLOCK_RULES:
        assert rule.reason in leads.BY_NAME, rule.name
    for gate, name in leads.GATE_REASONS.items():
        from scout.hints import GATES
        assert gate in GATES and name in leads.BY_NAME
    for _, name in leads.HANDOFF_WORDS:
        assert name in leads.BY_NAME


def _status(code: int, headers: dict | None = None) -> httpx.HTTPStatusError:
    req = httpx.Request("GET", "https://h.example/f")
    return httpx.HTTPStatusError("x", request=req, response=httpx.Response(code, request=req, headers=headers))


@pytest.mark.parametrize("x, expected", [
    (_status(503), "outage"), (_status(500), "outage"), (httpx.ConnectError("refused"), "outage"),
    (httpx.ReadTimeout("slow"), "outage"), (_status(429), "rate-limit"), (_status(401), "login"),
    (_status(402), "paywall"), (_status(403), "refused"), (_status(451), "refused"), (_status(404), "not-found"),
    (_status(410), "not-found"), (ValueError("odd"), "error"),
])
def test_one_failure_is_read_by_the_block_rules(x, expected):
    assert leads.read_failure(leads.Seen(x, "https://h.example/f"))[0] == expected


def test_downloads_that_were_refused_are_read_too():
    from scout.tools.web import Download
    d = lambda **kw: Download(url="u", path=None, bytes=0, content_type="", kind="binary", verified=False, **kw)  # noqa: E731
    assert leads.read_failure(leads.Seen(d(http_status=503, problems=["HTTP 503"]), "u"))[0] == "outage"
    assert leads.read_failure(leads.Seen(d(problems=["got an HTML page, not a pdf"]), "u"))[0] == "paywall"
    assert leads.read_failure(leads.Seen(d(problems=["no %%EOF"], truncated=True), "u"))[0] == "truncated"
    assert leads.read_failure(leads.Seen(d(problems=["the PDF's title is another one"]), "u"))[0] == "wrong-file"
    assert leads.read_failure(leads.Seen(None, "u", skipped="refused twice"))[0] == "refused"


def test_a_retry_after_header_sets_the_time():
    rec = TaskRecord.create("x", tor=False)
    out = {"seen": [leads.Seen(_status(429, {"retry-after": "7200"}), "https://h.example/f")]}
    now = time.time()
    ld = leads.from_fetch(rec, {"url": "https://h.example/f"}, out, tool="download_file", now=now)
    assert ld["reason"] == "rate-limit" and ld["retry_at"] >= now + 7199 and leads.automatable(ld)


# -- an outage: retried and closed -------------------------------------------------------------------------------

def test_an_outage_lead_is_written_retried_and_closed(monkeypatch, capsys):
    host = Host()
    rec = run([[DOWNLOAD], [FINISH]], host)
    [ld] = rec.leads
    assert ld["reason"] == "outage" and ld["status"] == "open" and leads.negative(ld) == "outage"
    assert ld["kind"] == "file" and ld["attempts"] == 1 and ld["route"] == "direct"
    assert "HTTP 503" in " ".join(ld["evidence"]) and ld["retry_at"] > time.time() + 3000
    assert leads.automatable(ld) and not leads.due(ld)
    tool_msg = next(m for m in rec.messages if m.get("role") == "tool")
    assert '"lead"' in tool_msg["content"] and "outage" in tool_msg["content"]    # the model is told
    assert TaskRecord.load(rec.id).leads == rec.leads                              # in the record

    # not due yet: the command says so and changes nothing
    monkeypatch.setattr("scout.net.http_client", mock(host))
    assert scout.cli.main(["retry-leads", rec.id, "--automatable"]) == 0
    assert "not due yet" in capsys.readouterr().out and host.asked.count("https://files.example/data.csv") == 1
    with pytest.raises(SystemExit):                     # --automatable is the contract: required
        scout.cli.main(["retry-leads", rec.id])

    # still down: tried again, still open, one attempt more, a later time
    assert scout.cli.main(["retry-leads", rec.id, "--automatable", "--early"]) == 1
    again = TaskRecord.load(rec.id).leads[0]
    assert again["status"] == "open" and again["attempts"] == 2 and again["retry_at"] >= ld["retry_at"]

    # the host is back: filed through save_to_library (verified), the lead closed, a step in the record
    host.up = True
    assert scout.cli.main(["retry-leads", rec.id, "--automatable", "--early"]) == 0
    after = TaskRecord.load(rec.id)
    closed = after.leads[0]
    assert closed["status"] == "closed" and closed["closed_by"] == "filed" and closed["item"]
    assert len(after.files) == 1 and after.steps[-1].tool == "save_to_library" and after.steps[-1].ok
    assert "retry-leads l1" in after.steps[-1].summary
    assert [r["ok"] for r in after.state["lead_retries"]] == [False, True]
    assert after.report.count("_retry-leads ") == 2 and "1 lead(s) retried, 1 closed" in after.report
    assert not (after.dir / "run.json").exists()        # run.json only while it ran
    capsys.readouterr()
    assert scout.cli.main(["leads", rec.id]) == 0
    assert "closed" in capsys.readouterr().out


def test_retry_leads_is_due_by_its_time_and_asks_no_model():
    host = Host()
    rec = run([[DOWNLOAD], [FINISH]], host)
    assert leads.retry(rec, client_factory=mock(host)) == []         # not due: nothing asked
    host.up = True
    out = leads.retry(rec, now=rec.leads[0]["retry_at"] + 1, client_factory=mock(host))
    assert out[0]["ok"] and rec.leads[0]["status"] == "closed"


def test_retry_leads_refuses_a_live_task(monkeypatch, capsys):
    from scout import liveness
    host = Host()
    rec = run([[DOWNLOAD], [FINISH]], host)
    with liveness.running(rec.dir):
        assert scout.cli.main(["retry-leads", rec.id, "--automatable", "--early"]) == 1
    assert "cannot be changed now" in capsys.readouterr().err
    assert TaskRecord.load(rec.id).leads[0]["attempts"] == 1


def test_a_lead_closes_when_the_task_itself_files_it_later():
    host = Host()

    class Up(FakeLLM):
        def chat(self, role, messages, **kw):
            if len(self.seen) == 1:
                host.up = True                         # back before the second try
            return super().chat(role, messages, **kw)
    rec = TaskRecord.create("get the data", tor=False)
    save = call("save_to_library", url="https://files.example/data.csv", title="Data", kind="dataset",
                expected_kind="csv")
    rec = Scout(rec, llm=Up([[DOWNLOAD], [save], [call("finish", report="done")]]), client_factory=mock(host)).run()
    [ld] = rec.leads
    assert ld["status"] == "closed" and ld["closed_by"] == "filed" and rec.files


# -- a proven absence: never retried --------------------------------------------------------------------------

def no_arxiv(request: httpx.Request) -> httpx.Response:
    return httpx.Response(404, text="no such paper")


def test_arxiv_saying_no_such_id_proves_absence_and_is_not_retried(monkeypatch, capsys):
    rec = run([[call("download_file", url="https://arxiv.org/abs/9999.99999", arxiv="9999.99999",
                     expected_kind="pdf")], [FINISH]], no_arxiv)
    [ld] = rec.leads
    assert ld["reason"] == "absent" and ld["status"] == "closed" and ld["closed_by"] == "absent"
    assert leads.negative(ld) == "absent" and not leads.automatable(ld)
    assert any("arxiv" in e for e in ld["evidence"])
    monkeypatch.setattr("scout.net.http_client", mock(no_arxiv))
    assert scout.cli.main(["retry-leads", rec.id, "--automatable", "--early"]) == 0
    assert "no automatable lead" in capsys.readouterr().out
    assert TaskRecord.load(rec.id).leads[0]["attempts"] == 1


def doi_host(registered: bool):
    def h(request: httpx.Request) -> httpx.Response:
        u = request.url
        if u.host == "www.ebi.ac.uk":
            return httpx.Response(200, json={"resultList": {"result": []}})
        if u.host == "doi.org":
            return (httpx.Response(200, text="<html><body>A landing page</body></html>",
                                   headers={"content-type": "text/html"}) if registered
                    else httpx.Response(404, text="DOI Not Found"))
        return httpx.Response(404)
    return h


def test_the_doi_registry_proves_absence_and_a_publisher_404_does_not():
    absent = run([[call("download_file", url="https://pub.example/nope.pdf", doi="10.9999/nope",
                        expected_kind="pdf")], [FINISH]], doi_host(registered=False))
    assert absent.leads[0]["reason"] == "absent" and absent.leads[0]["status"] == "closed"
    assert any("doi-registry" in e for e in absent.leads[0]["evidence"])
    # the DOI exists (doi.org answers): the publisher's 404 proves nothing; the lead stays open, not automatable
    open_ = run([[call("download_file", url="https://pub.example/nope.pdf", doi="10.9999/real",
                       expected_kind="pdf")], [FINISH]], doi_host(registered=True))
    ld = open_.leads[0]
    assert ld["reason"] == "not-found" and ld["status"] == "open" and leads.negative(ld) is None
    assert not leads.automatable(ld)


def test_absence_needs_every_identifier_proven():
    want = leads.Want(url="https://arxiv.org/abs/9999.99999", doi="10.1/x", arxiv="9999.99999")
    seen = [leads.Seen(_status(404), "https://arxiv.org/pdf/9999.99999", "arxiv")]
    assert leads.proven_absent(seen, want, {}) == []                            # the DOI is not proven absent
    assert leads.proven_absent(seen, want, {"https://doi.org/10.1/x": 404})     # both proven
    # a target that is only a URL: its own host's 404 proves it; a title makes it a work (other copies may exist)
    only_url = leads.Want(url="https://h.example/f.csv")
    s = [leads.Seen(_status(404), "https://h.example/f.csv", "asked")]
    assert leads.proven_absent(s, only_url, {})
    assert leads.proven_absent(s, leads.Want(url="https://h.example/f.csv", title="Data"), {}) == []
    assert leads.proven_absent([leads.Seen(_status(404), "https://mirror.example/f.csv", "asked")], only_url, {}) == []


# -- a CAPTCHA: never automatable -------------------------------------------------------------------------------

def test_a_captcha_lead_is_never_automatable_even_with_a_replay():
    rec = TaskRecord.create("x", tor=False)
    s = Scout(rec, llm=FakeLLM([]), client_factory=mock(lambda r: httpx.Response(404)))
    s._deny("captcha", "click the image grid", url="https://shop.example/p", tool="vision_click")
    s._deny("bot-check", 'search "x"', tool="web_search")
    s._deny("approval-person", "submit the form", url="https://shop.example/p")       # not a lead
    assert [ld["reason"] for ld in rec.leads] == ["captcha", "captcha"]
    for ld in rec.leads:
        ld["replay"] = {"tool": "save_to_library", "args": {"url": "https://shop.example/p", "title": "p"}}
        ld["retry_at"] = 0
        assert not leads.automatable(ld) and not leads.due(ld)
    assert leads.retry(rec, early=True, client_factory=mock(lambda r: httpx.Response(200))) == []
    assert rec.leads[1]["what"] == 'search "x"' and rec.leads[1]["url"] is None


def test_a_hand_off_is_a_lead_until_the_person_closes_it():
    from scout import handoffs
    rec = TaskRecord.create("x", tor=False)
    s = Scout(rec, llm=FakeLLM([]), client_factory=mock(lambda r: httpx.Response(404)))
    s._hand_over({"reason": "The site shows a CAPTCHA before the PDF", "url": "https://pub.example/paper"})
    [ld] = rec.leads
    assert ld["reason"] == "captcha" and ld["handoff"] == rec.handoffs[0]["id"] and not leads.automatable(ld)
    s._hand_over({"reason": "please sign in", "url": "https://pub.example/paper"})   # same page: one lead
    assert len(rec.leads) == 1 and rec.leads[0]["reason"] == "login" and rec.leads[0]["attempts"] == 2
    handoffs.close(rec.handoffs[0], "resume")
    handoffs.close(rec.handoffs[1], "resume")
    leads.refresh(rec)
    assert rec.leads[0]["status"] == "closed" and rec.leads[0]["closed_by"] == "handoff"


def test_old_records_without_leads_or_targets_load():
    rec = TaskRecord.create("x", tor=False)
    raw = json.loads((rec.dir / "task.json").read_text())
    raw.pop("leads"), raw.pop("targets")
    (rec.dir / "task.json").write_text(json.dumps(raw))
    old = TaskRecord.load(rec.id)
    assert old.leads == [] and old.targets == []


def test_scout_leads_lists_every_task(capsys):
    rec = run([[DOWNLOAD], [FINISH]], Host())
    assert scout.cli.main(["leads"]) == 0
    out = capsys.readouterr().out
    assert rec.id in out and "outage" in out and "retry-leads" in out
    assert scout.cli.main(["leads", "no-such-task"]) == 2


def test_a_part_s_leads_join_its_parent():
    parent = TaskRecord.create("p", tor=False)
    child = TaskRecord.create("c", tor=False)
    out = {"seen": [leads.Seen(httpx.ConnectError("down"), "https://files.example/data.csv", "asked")]}
    leads.from_fetch(child, {"url": "https://files.example/data.csv"}, out, tool="download_file")
    leads.from_denial(child, "captcha", "grid", "https://shop.example/p")
    assert len(leads.merge(child, parent)) == 2 and leads.merge(child, parent) == []
    assert {ld["from_task"] for ld in parent.leads} == {child.id}
    leads.filed(child, urls=["https://files.example/data.csv"], doi=None, arxiv=None, item="x.md")
    leads.merge(child, parent)
    assert parent.leads[0]["status"] == "closed" and len(parent.leads) == 2
