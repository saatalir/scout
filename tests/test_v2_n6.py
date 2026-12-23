"""V2 N6: targets as a contract. A target file is checked when read (errors name the file, the entry and the fix);
the report gives exactly one outcome per target, computed from the record: filed, lead or negative, with the
route; a target with no outcome is a lead "not tried"."""

from __future__ import annotations

from contextlib import contextmanager

import httpx
import pytest

import scout.agent
import scout.cli
from scout import leads, targets
from scout.agent import Scout
from scout.library import Item, save_item
from scout.task import TaskRecord
from test_phase1 import FakeLLM, call, handler as papers
from test_v2_n4 import CSV

TARGETS_YAML = """targets:
  - id: attention
    citation: {title: Attention Is All You Need, arxiv: "1706.03762"}
    pages: "p. 3"
  - id: data
    citation: {title: Yearly values, url: "https://files.example/data.csv"}
    notes: the CSV
  - id: report
    citation: "Hydrogen blending in gas grids, IEA 2021, doi:10.1787/blend-2021"
"""


class Hosts:
    def __init__(self):
        self.files_up, self.asked = False, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(str(request.url))
        if request.url.host == "files.example":
            if not self.files_up:
                return httpx.Response(503, text="busy")
            return httpx.Response(200, content=CSV, headers={"content-type": "text/csv"})
        return papers(request)


def mock(h):
    @contextmanager
    def factory(tor: bool = False):
        with httpx.Client(transport=httpx.MockTransport(h), follow_redirects=True) as c:
            yield c
    return factory


SAVE_ATTENTION = call("save_to_library", url="https://arxiv.org/pdf/1706.03762", title="Attention Is All You Need",
                      kind="paper", arxiv="1706.03762", expected_kind="pdf")
GET_DATA = call("download_file", url="https://files.example/data.csv", expected_kind="csv",
                expected_title="Yearly values")


def run_with_targets(tmp_path, script, hosts=None, **kw):
    f = tmp_path / "targets.yaml"
    f.write_text(TARGETS_YAML)
    rec = TaskRecord.create("get the three sources", tor=False)
    rec.targets = targets.load(f)
    rec.save()
    llm = FakeLLM(script)
    return Scout(rec, llm=llm, client_factory=mock(hosts or Hosts()), **kw).run(), llm


# -- the file ---------------------------------------------------------------------------------------------------

def test_a_good_file_loads_and_free_text_citations_give_their_identifiers(tmp_path):
    f = tmp_path / "t.yaml"
    f.write_text(TARGETS_YAML)
    ts = targets.load(f)
    assert [t["id"] for t in ts] == ["attention", "data", "report"]
    assert ts[0]["citation"]["arxiv"] == "1706.03762" and ts[0]["pages"] == "p. 3"
    assert ts[2]["citation"]["doi"] == "10.1787/blend-2021" and ts[2]["citation"]["text"].startswith("Hydrogen")
    f.write_text("- id: one\n  citation: Some book ISBN 978-0-306-40615-7\n")       # the list alone works too
    assert targets.load(f)[0]["citation"]["isbn"] == "9780306406157"


@pytest.mark.parametrize("text, words", [
    ("", ["no targets"]),
    ("targets: []\n", ["no targets"]),
    ("other: 1\n", ["top level", "targets"]),
    ("- 3\n", ["entry 1", "not a mapping"]),
    ("- citation: x\n", ["entry 1", "`id` is missing"]),
    ("- id: a\n", ["entry 1 (id 'a')", "`citation` is missing"]),
    ("- {id: a, citation: x}\n- {id: a, citation: y}\n", ["entry 2 (id 'a')", "used twice"]),
    ("- {id: a, citation: x, cite: y}\n", ["unknown field 'cite'", "id, citation, pages, notes"]),
    ("- {id: 'a b', citation: x}\n", ["`id` must be letters"]),
    ("- {id: a, citation: {titel: x}}\n", ["unknown field 'titel'", "title, authors"]),
    ("- {id: a, citation: {doi: 'not a doi'}}\n", ["field 'doi' must be a DOI"]),
    ("- {id: a, citation: {isbn: '978-0-306-40615-8'}}\n", ["check digit"]),
    ("- {id: a, citation: {year: 21}}\n", ["four-digit year"]),
    ("- {id: a, citation: {kind: paper}}\n", ["names nothing to find"]),
    ("- {id: a, citation: x, pages: [1, 2]}\n", ["`pages` must be text"]),
    ("- id: [unclosed\n", ["not valid YAML", "line"]),
])
def test_a_bad_file_is_refused_with_the_file_the_entry_and_the_fix(tmp_path, text, words):
    f = tmp_path / "bad.yaml"
    f.write_text(text)
    with pytest.raises(targets.TargetsError) as e:
        targets.load(f)
    msg = str(e.value)
    assert str(f) in msg and "Fix" in msg, msg
    for w in words:
        assert w in msg, (w, msg)


def test_run_refuses_a_bad_target_file_before_anything_is_made(tmp_path, monkeypatch, capsys):
    made = []

    class StubScout:
        def __init__(self, rec, **kw):
            made.append(rec)
            self.rec = rec

        def run(self):
            self.rec.status = "done"
            return self.rec
    monkeypatch.setattr(scout.agent, "Scout", StubScout)
    bad = tmp_path / "bad.yaml"
    bad.write_text("- {id: a}\n")
    assert scout.cli.main(["run", "--no-tor", "--targets", str(bad), "q"]) == 2
    assert "error: --targets" in capsys.readouterr().err and TaskRecord.list_ids() == [] and not made
    assert scout.cli.main(["run", "--no-tor", "--targets", str(tmp_path / "missing.yaml"), "q"]) == 2
    good = tmp_path / "t.yaml"
    good.write_text(TARGETS_YAML)
    assert scout.cli.main(["run", "--no-tor", "--targets", str(good), "q"]) == 0
    [tid] = TaskRecord.list_ids()
    assert [t["id"] for t in TaskRecord.load(tid).targets] == ["attention", "data", "report"]


# -- the outcomes -----------------------------------------------------------------------------------------------

def test_every_target_has_exactly_one_outcome_computed_from_the_record(tmp_path):
    rec, llm = run_with_targets(tmp_path, [[SAVE_ATTENTION], [GET_DATA],
                                           [call("finish", report="All three found and saved.")],
                                           [call("finish", report="All three found and saved.")]])
    assert rec.status == "done"
    assert "[Scout] This task has a target list" in str(llm.seen[0])                 # told once, first turn
    assert sum("This task has a target list" in str(m.get("content")) for m in rec.messages) == 1
    outs = targets.outcomes(rec)
    assert [o["target"] for o in outs] == ["attention", "data", "report"]          # one each, in order
    by = {o["target"]: o for o in outs}
    assert by["attention"]["outcome"] == "filed" and by["attention"]["route"] == "direct"
    assert by["data"]["outcome"] == "negative" and by["data"]["negative"] == "outage"
    assert by["report"]["outcome"] == "lead" and by["report"]["reason"] == "not-tried"
    # the report: the model's claim ("all three") does not decide; one line per target
    section = rec.report.split("_Targets (3;", 1)[1]
    lines = [ln for ln in section.splitlines() if ln.startswith("- ")]
    assert len(lines) == 3 and "1 filed, 1 negative, 1 lead" in section
    assert "attention" in lines[0] and "filed" in lines[0] and "route direct" in lines[0]
    assert "negative (outage" in lines[1] and "retry after" in lines[1]
    assert "lead (not tried)" in lines[2]
    # the target with no outcome is now a lead "not tried" in the record (N5 carries it)
    saved = TaskRecord.load(rec.id)
    nt = [ld for ld in saved.leads if ld["reason"] == "not-tried"]
    assert len(nt) == 1 and nt[0]["target"] == "report" and nt[0]["attempts"] == 0
    assert nt[0]["doi"] == "10.1787/blend-2021"
    again = targets.settle(saved)                    # settling again adds nothing
    assert len(saved.leads) == 2 and [o["outcome"] for o in again] == ["filed", "negative", "lead"]


def test_a_budget_ended_report_has_the_outcomes_too(tmp_path):
    rec, _ = run_with_targets(tmp_path, [[SAVE_ATTENTION], [GET_DATA], "report text"], max_steps=2)
    assert rec.status == "partial" and rec.pause_reason == "step-cap"
    assert "_Targets (3;" in rec.report and "1 filed, 1 negative, 1 lead" in rec.report


def test_a_proven_absence_is_a_negative_and_a_captcha_a_lead(tmp_path):
    f = tmp_path / "t.yaml"
    f.write_text("- {id: gone, citation: {arxiv: '9999.99999'}}\n- {id: guarded, citation: {url: "
                 "'https://shop.example/p'}}\n")
    rec = TaskRecord.create("x", tor=True)
    rec.targets = targets.load(f)
    leads.from_fetch(rec, {"url": "https://arxiv.org/abs/9999.99999", "arxiv": "9999.99999"},
                     {"seen": [leads.Seen(httpx.HTTPStatusError(
                         "x", request=httpx.Request("GET", "https://arxiv.org/pdf/9999.99999"),
                         response=httpx.Response(404)), "https://arxiv.org/pdf/9999.99999", "arxiv")]},
                     tool="download_file")
    leads.from_denial(rec, "captcha", "click the grid", "https://shop.example/p")
    by = {o["target"]: o for o in targets.outcomes(rec)}
    assert by["gone"]["outcome"] == "negative" and by["gone"]["negative"] == "absent"
    assert by["guarded"]["outcome"] == "lead" and by["guarded"]["reason"] == "captcha"
    assert by["guarded"]["route"] == "tor"


def test_an_item_the_library_already_held_counts_as_filed(tmp_path):
    save_item(Item(title="Attention Is All You Need", arxiv="1706.03762", kind="paper"), task_id="other-task")
    f = tmp_path / "t.yaml"
    f.write_text("- {id: a, citation: {arxiv: '1706.03762'}}\n")
    rec = TaskRecord.create("x", tor=False)
    rec.targets = targets.load(f)
    [o] = targets.outcomes(rec)
    assert o["outcome"] == "filed" and "other-task" in o["detail"]


@pytest.mark.parametrize("c, other, same", [
    ({"doi": "10.1/a"}, {"doi": "https://doi.org/10.1/A"}, True),
    ({"doi": "10.1/a", "title": "T"}, {"doi": "10.1/b", "title": "T"}, False),       # the identifier decides
    ({"doi": "10.1/a", "arxiv": "1706.03762"}, {"doi": "10.48550/x", "arxiv": "1706.03762v5"}, True),
    ({"title": "Attention Is All You Need!"}, {"title": "attention is all you need"}, True),
    ({"title": "A Book", "edition": "9th"}, {"title": "A book", "edition": "ninth edition"}, True),
    ({"title": "A Book", "edition": "9th"}, {"title": "A book", "edition": "8th"}, False),
    ({"url": "https://www.h.example/f.csv"}, {"source_url": "https://h.example/f.csv/"}, True),
    ({"title": "One"}, {"title": "Two"}, False),
])
def test_matching_a_target(c, other, same):
    assert targets.matches(c, other) is same


def test_the_field_tables_are_well_formed():
    assert [f.name for f in targets.FIELDS][:2] == ["id", "citation"]
    assert all(f.required for f in targets.FIELDS[:2]) and not any(f.required for f in targets.FIELDS[2:])
    assert set(targets.OUTCOMES) == {"filed", "lead", "negative"}


def test_show_prints_targets_and_leads(tmp_path, capsys):
    rec, _ = run_with_targets(tmp_path, [[SAVE_ATTENTION], [GET_DATA], [call("finish", report="r")],
                                           [call("finish", report="r")]])
    capsys.readouterr()
    assert scout.cli.main(["show", rec.id]) == 0
    out = capsys.readouterr().out
    assert "Targets (3), outcomes from the record now:" in out and "Leads (2 open of 2)" in out
