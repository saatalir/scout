"""V2 F4: re-download before repair. A file without its trailer is resumed first (F1), then fetched from another
location (F2); Scout repairs nothing, and a copy a person repaired elsewhere is filed as reconstructed, not verified."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

import scout.cli
from file_server import FileServer, Served
from scout import handoffs
from scout.agent import Scout
from scout.library import read_front_matter
from scout.task import TaskRecord
from scout.tools import fetch, web
from test_phase1 import FakeLLM, make_pdf
from test_v2_stage2b import HANDOFF, TITLE, handed_over

PDF = make_pdf("Hydrogen Blending in Gas Grids")
CUT = len(PDF) - 320                     # make_pdf ends with %%EOF and 300 bytes of padding: cut before %%EOF


@pytest.fixture
def srv():
    s = FileServer()
    yield s
    s.close()


class Router(httpx.BaseTransport):
    """127.0.0.1 to the local file server, every other host to a mock (OpenAlex)."""

    def __init__(self, mock):
        self.real, self.mock = httpx.HTTPTransport(), httpx.MockTransport(mock)

    def handle_request(self, request):
        return (self.real if request.url.host == "127.0.0.1" else self.mock).handle_request(request)


def scout_for(mock) -> Scout:
    @contextmanager
    def factory(tor=False):
        with httpx.Client(transport=Router(mock), follow_redirects=True, timeout=30) as c:
            yield c
    return Scout(TaskRecord.create("get the paper", tor=False), llm=FakeLLM([]), client_factory=factory)


def openalex_points_to(url: str):
    def mock(request):
        if request.url.host == "api.openalex.org":
            return httpx.Response(200, json={"results": [{"title": "Hydrogen Blending in Gas Grids", "doi": None,
                                                          "locations": [], "best_oa_location": {"pdf_url": url}}]})
        return httpx.Response(404)
    return mock


def test_a_file_without_its_trailer_is_resumed_first(srv, tmp_path):
    """The host first gave a short length (the file without %%EOF); asked for the bytes after it, it has them."""
    url = srv.add("/grow.pdf", Served(PDF, content_type="application/pdf", ranges="short-total", total=CUT))
    with httpx.Client(timeout=30) as c:
        d = fetch.fetch(c, url, tmp_path / "out", state_dir=tmp_path / "state")
    assert d.verified and not d.truncated and Path(d.path).read_bytes() == PDF
    assert [r["range"] for r in srv.asked("/grow.pdf")] == [f"bytes=0-{fetch.CHUNK_BYTES - 1}",
                                                             f"bytes={CUT}-{CUT + fetch.CHUNK_BYTES - 1}"]


def test_a_truncated_file_leads_to_a_resume_then_to_a_second_location(srv):
    cut = srv.add("/cut.pdf", Served(PDF[:CUT], content_type="application/pdf"))
    good = srv.add("/good.pdf", Served(PDF, content_type="application/pdf"))
    s = scout_for(openalex_points_to(good))
    with s.client_factory() as c:
        out = s.call(c, "download_file", {"url": cut, "expected_title": "Hydrogen Blending in Gas Grids",
                                          "expected_kind": "pdf"})
    assert out["verified"] and out["url"] == good and Path(out["path"]).read_bytes() == PDF
    first = out["fallback"]["failed_first"][0]
    assert first["url"] == cut and first["truncated"] and "no %%EOF" in first["problem"]
    assert f"asked for the bytes after {CUT}: HTTP 416 (it has no more)" in first["problem"]
    assert [r["range"] for r in srv.asked("/cut.pdf")][-1] == f"bytes={CUT}-{CUT + fetch.CHUNK_BYTES - 1}"   # resume
    assert not list(s.rec.downloads.glob("cut*"))                  # the truncated copy was not kept


def test_cut_off_everywhere_says_scout_repairs_nothing_and_points_to_a_hand_off(srv):
    cut = srv.add("/cut.pdf", Served(PDF[:CUT], content_type="application/pdf"))
    other = srv.add("/also-cut.pdf", Served(PDF[:CUT], content_type="application/pdf"))
    s = scout_for(openalex_points_to(other))
    with s.client_factory() as c:
        out = s.call(c, "download_file", {"url": cut, "expected_title": "Hydrogen Blending in Gas Grids"})
    assert out["verified"] is False and all(t["truncated"] for t in out["tried"]) and len(out["tried"]) == 2
    assert "does not repair files" in out["next"] and "reconstructed, not verified" in out["next"]


def test_a_zip_without_its_end_record_is_truncated(srv, tmp_path):
    body = b"PK\x03\x04" + b"data," * 400
    url = srv.add("/d.zip", Served(body, content_type="application/zip"))
    with httpx.Client(timeout=30) as c:
        d = fetch.fetch(c, url, tmp_path / "out", state_dir=tmp_path / "state")
    assert not d.verified and d.truncated and any("no PK" in p for p in d.problems)
    whole = body + b"PK\x05\x06" + b"\x00" * 18
    url = srv.add("/e.zip", Served(whole, content_type="application/zip"))
    with httpx.Client(timeout=30) as c:
        assert fetch.fetch(c, url, tmp_path / "out", state_dir=tmp_path / "state").verified


def test_a_host_without_ranges_serving_a_cut_file_is_truncated_at_once(srv, tmp_path):
    url = srv.add("/n.pdf", Served(PDF[:CUT], content_type="application/pdf", ranges="ignore"))
    with httpx.Client(timeout=30) as c:
        d = fetch.fetch(c, url, tmp_path / "out", state_dir=tmp_path / "state")
    assert not d.verified and d.truncated        # (written, as download_file's are: the caller deletes it)


# -- a copy repaired elsewhere --------------------------------------------------------------------------------

def test_a_repaired_drop_is_filed_as_reconstructed_not_verified(capsys):
    rec = handed_over(**HANDOFF)
    h = rec.handoffs[0]
    assert any("reconstructed/" in line and "reconstructed, not verified" in line for line in handoffs.describe(h))
    fixed = Path(h["drop"]) / handoffs.RECONSTRUCTED
    fixed.mkdir()
    (fixed / "repaired.pdf").write_bytes(make_pdf(TITLE))
    assert scout.cli.main(["handoffs"]) == 0
    after = TaskRecord.load(rec.id)
    [md] = after.files
    meta = read_front_matter(Path(md))
    assert meta["integrity"] == "reconstructed, not verified" and meta["handoff"] == h["id"]
    assert "reconstructed, not verified against any source" in Path(md).read_text()
    assert after.handoffs[0]["status"] == "closed" and not list(fixed.iterdir())


def test_a_plain_drop_is_not_marked_reconstructed():
    rec = handed_over(**HANDOFF)
    h = rec.handoffs[0]
    (Path(h["drop"]) / "paper.pdf").write_bytes(make_pdf(TITLE))
    assert scout.cli.main(["handoffs"]) == 0
    [md] = TaskRecord.load(rec.id).files
    assert "integrity" not in read_front_matter(Path(md))


def test_a_repaired_drop_still_passes_the_checks():
    rec = handed_over(**HANDOFF)
    h = rec.handoffs[0]
    fixed = Path(h["drop"]) / handoffs.RECONSTRUCTED
    fixed.mkdir()
    (fixed / "repaired.pdf").write_bytes(make_pdf(TITLE)[:CUT])        # still cut: refused, never filed
    assert scout.cli.main(["handoffs"]) == 0
    after = TaskRecord.load(rec.id)
    assert after.files == [] and after.handoffs[0]["status"] == "open"
    assert "no %%EOF" in after.handoffs[0]["refused"][0]["reason"]
