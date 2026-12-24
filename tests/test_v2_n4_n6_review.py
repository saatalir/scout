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
