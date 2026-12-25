"""V2 F2: one step from URL to library: atomic filing, free copies before the publisher, refusing hosts skipped;
and F1 through the agent (a partial download is called again, also after the task is resumed)."""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

from file_server import FileServer, Served
from scout import library
from scout.agent import Scout
from scout.library import Item, library_dir, read_front_matter, save_item
from scout.task import TaskRecord
from scout.tools import locations
from test_phase1 import FakeLLM, call, make_pdf

PDF = make_pdf("Hydrogen Blending in Gas Grids")
TITLE = "Hydrogen Blending in Gas Grids"


def mock(handler):
    @contextmanager
    def factory(tor: bool = False):
        with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as c:
            yield c
    return factory


def scout(handler=None, **kw) -> Scout:
    rec = TaskRecord.create("file a paper", tor=False)
    return Scout(rec, llm=FakeLLM([]), client_factory=mock(handler or (lambda r: httpx.Response(404))), **kw)


def library_items() -> list[Path]:
    return [p for p in library_dir().iterdir() if p.is_dir() and not p.name.startswith(".")]


def leftovers(rec: TaskRecord) -> list[Path]:
    """Files of the task outside its scratch partials: downloads/ and scratch/filing/."""
    out = list(rec.downloads.iterdir())
    filing = rec.scratch / "filing"
    return out + (list(filing.iterdir()) if filing.exists() else [])


def publisher_and_free(asked: list[str], *, refuse: int = 403):
    def h(request: httpx.Request) -> httpx.Response:
        u = request.url
        asked.append(f"{u.host}{u.path}")
        if u.host == "www.ebi.ac.uk":
            return httpx.Response(200, json={"resultList": {"result": [{"pmcid": "PMC123", "isOpenAccess": "Y"}]}})
        if u.host == "europepmc.org" and u.path == "/articles/PMC123" and u.params.get("pdf") == "render":
            return httpx.Response(200, content=PDF, headers={"content-type": "application/pdf"})
        if u.host == "pub.example":
            return httpx.Response(refuse, text="<html>no</html>", headers={"content-type": "text/html"})
        return httpx.Response(404)
    return h


# -- atomic filing ---------------------------------------------------------------------------------------------

def test_a_failed_index_write_leaves_no_item_and_no_staging(tmp_path, monkeypatch):
    f = tmp_path / "p.pdf"
    f.write_bytes(PDF)
    index = library_dir() / library.INDEX
    before = index.read_text() if index.exists() else ""

    def broken(lib, entry):
        raise OSError("disk full")
    monkeypatch.setattr(library, "_append_index", broken)
    with pytest.raises(OSError, match="disk full"):
        save_item(Item(title=TITLE, doi="10.1/x"), task_id="t", file=f)
    assert library_items() == [] and not (library_dir() / library.STAGING).exists()
    assert (index.read_text() if index.exists() else "") == before


def test_a_failed_copy_leaves_no_item(tmp_path, monkeypatch):
    f = tmp_path / "p.pdf"
    f.write_bytes(PDF)
    real = library.shutil.copy2

    def half(src, dst, *a, **k):
        Path(dst).write_bytes(PDF[:10])
        raise OSError("copy failed")
    monkeypatch.setattr(library.shutil, "copy2", half)
    with pytest.raises(OSError):
        save_item(Item(title=TITLE), task_id="t", file=f)
    monkeypatch.setattr(library.shutil, "copy2", real)
    assert library_items() == [] and not (library_dir() / library.STAGING).exists()


def test_an_index_line_cut_by_a_failure_is_taken_back(tmp_path, monkeypatch):
    save_item(Item(title="first"), task_id="t")
    index = library_dir() / library.INDEX
    before = index.read_text()

    class Half:
        def __init__(self, f):
            self.f = f

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.f.close()

        def write(self, text):
            self.f.write(text[:5])
            raise OSError("cut")
    real_open = open
    with monkeypatch.context() as m:
        m.setattr("builtins.open", lambda p, mode="r", *a, **k: Half(real_open(p, mode, *a, **k))
                  if str(p).endswith(library.INDEX) and mode == "a" else real_open(p, mode, *a, **k))
        with pytest.raises(OSError):
            save_item(Item(title="second"), task_id="t")
    assert index.read_text() == before and [p.name for p in library_items()][0].endswith("first")
    assert len(library_items()) == 1


def test_a_failed_attach_puts_the_item_back_as_it_was(tmp_path, monkeypatch):
    md, _ = save_item(Item(title=TITLE, doi="10.1/a"), task_id="t")
    text = md.read_text()
    f = tmp_path / "p.pdf"
    f.write_bytes(PDF)
    with monkeypatch.context() as m:
        replace = library.os.replace

        def fail_index(src, dst):
            if dst == library_dir() / library.INDEX:
                assert (md.parent / f.name).read_bytes() == PDF
                raise OSError("no")
            replace(src, dst)
        m.setattr(library.os, "replace", fail_index)
        with pytest.raises(OSError):
            save_item(Item(title=TITLE, doi="10.1/a"), task_id="t", file=f)
    assert not (library_dir() / (library.INDEX + ".tmp")).exists()
    assert md.read_text() == text and [p.name for p in md.parent.iterdir()] == [md.name]


def test_one_step_filing_that_fails_leaves_no_orphan_anywhere(monkeypatch):
    asked: list[str] = []
    s = scout(publisher_and_free(asked))
    monkeypatch.setattr(library, "_append_index", lambda lib, entry: (_ for _ in ()).throw(OSError("disk full")))
    with s.client_factory() as c:
        out = s.call(c, "save_to_library", {"title": TITLE, "kind": "paper", "doi": "10.1/h2",
                                            "url": "https://pub.example/a.pdf"})
    assert out["saved"] is False and "filing failed" in out["error"] and "nothing was kept" in out["error"]
    assert library_items() == [] and not (library_dir() / library.STAGING).exists()
    assert leftovers(s.rec) == [] and s.downloads == {}


def test_one_step_filing_files_the_verified_file_and_keeps_nothing_outside(monkeypatch):
    asked: list[str] = []
    s = scout(publisher_and_free(asked))
    with s.client_factory() as c:
        out = s.call(c, "save_to_library", {"title": TITLE, "kind": "paper", "doi": "10.1/h2", "year": 2024,
                                            "url": "https://pub.example/a.pdf"})
    assert out["saved"] and out["verified"] and out["sha256"] == hashlib.sha256(PDF).hexdigest()
    md = Path(s.rec.files[0])
    meta = read_front_matter(md)
    assert meta["doi"] == "10.1/h2" and (md.parent / meta["file"]).read_bytes() == PDF
    assert leftovers(s.rec) == [] and s.downloads == {}
    with s.client_factory() as c:                       # again: it is in the library, nothing fetched
        n = len(asked)
        again = s.call(c, "save_to_library", {"title": TITLE, "kind": "paper", "doi": "10.1/h2",
                                              "url": "https://pub.example/a.pdf"})
    assert again["already_in_library"] and len(asked) == n


def test_an_unverified_file_is_never_filed():
    def h(request):
        return httpx.Response(200, text="<!doctype html><html>sign in" + "x" * 400, headers={"content-type": "text/html"})
    s = scout(h)
    with s.client_factory() as c:
        out = s.call(c, "save_to_library", {"title": "A dataset", "kind": "dataset",
                                            "url": "https://data.example/d.zip", "expected_kind": "zip"})
    assert out["saved"] is False and out["verified"] is False and library_items() == []
    assert leftovers(s.rec) == []


# -- free copies first ----------------------------------------------------------------------------------------

def test_the_free_copy_is_found_before_the_publisher():
    asked: list[str] = []
    s = scout(publisher_and_free(asked))
    with s.client_factory() as c:
        out = s.call(c, "download_file", {"url": "https://pub.example/a.pdf", "doi": "10.1/h2",
                                          "expected_title": TITLE, "expected_kind": "pdf"})
    assert out["verified"] and out["url"].startswith("https://europepmc.org/articles/PMC123")
    assert "pub.example/a.pdf" not in asked                  # the publisher was never asked
    assert asked.index("www.ebi.ac.uk/europepmc/webservices/rest/search") < asked.index("europepmc.org/articles/PMC123")


def test_arxiv_comes_first_and_the_publisher_last():
    seen: list[str] = []

    def h(request):
        u = request.url
        seen.append(f"{u.host}{u.path}")
        if u.host == "pub.example":
            return httpx.Response(200, content=PDF, headers={"content-type": "application/pdf"})
        return httpx.Response(404)
    ids = locations.Ids(url="https://pub.example/a.pdf", doi="10.1/h2", arxiv="2401.00001v2")
    with mock(h)() as c:
        order = [(l.source, l.url) for l in locations.plan(c, ids)]
    assert order[0] == ("arxiv", "https://arxiv.org/pdf/2401.00001")
    assert order.index(("asked", "https://pub.example/a.pdf")) > 0
    assert [l for l in order if l[0] == "asked"] == [("asked", "https://pub.example/a.pdf")]


def test_a_free_archive_asked_is_tried_first():
    with mock(lambda r: httpx.Response(404))() as c:
        order = [l.source for l in locations.plan(c, locations.Ids(url="https://zenodo.org/r/1/f.pdf", doi="10.1/z"))]
    assert order[0] == "asked-free"


def test_the_source_table_is_well_formed():
    names = [s.name for s in locations.SOURCES]
    assert len(set(names)) == len(names) and all(s.meaning and callable(s.find) for s in locations.SOURCES)
    frees = [s.free for s in locations.SOURCES]
    assert frees == sorted(frees, reverse=True)              # every free source before every publisher's
    assert {r.name for r in locations.REFUSAL_RULES} == {"status", "html"}


# -- refusing hosts -------------------------------------------------------------------------------------------

def test_a_refusing_host_is_skipped_the_third_time_and_the_tool_says_so():
    asked: list[str] = []

    def h(request):
        asked.append(request.url.path)
        return httpx.Response(403, text="forbidden")
    s = scout(h)
    with s.client_factory() as c:
        for n in (1, 2):
            out = s.call(c, "download_file", {"url": f"https://pub.example/{n}.zip", "expected_kind": "zip"})
            assert out["verified"] is False and "skipped" not in out
        out = s.call(c, "download_file", {"url": "https://pub.example/3.zip", "expected_kind": "zip"})
    assert asked == ["/1.zip", "/2.zip"]                      # the third was never asked
    assert out["verified"] is False and out["skipped"][0]["url"] == "https://pub.example/3.zip"
    assert "refused 2 times in this task (HTTP 403)" in out["skipped"][0]["why"]
    # the task remembers it after a resume (the record is saved with each step logged)
    s.rec.save()
    rec = TaskRecord.load(s.rec.id)
    assert rec.state["refusing_hosts"][locations.host_key("pub.example")]["count"] == 2


def test_an_html_page_instead_of_the_file_counts_as_a_refusal_but_a_404_does_not():
    def h(request):
        if request.url.host == "gone.example":
            return httpx.Response(404, text="missing")
        return httpx.Response(200, text="<!doctype html><html>login" + "x" * 400, headers={"content-type": "text/html"})
    s = scout(h)
    with s.client_factory() as c:
        for n in (1, 2, 3):
            s.call(c, "download_file", {"url": f"https://gone.example/{n}.zip", "expected_kind": "zip"})
        for n in (1, 2):
            s.call(c, "download_file", {"url": f"https://wall.example/{n}.zip", "expected_kind": "zip"})
        out = s.call(c, "download_file", {"url": "https://wall.example/3.zip", "expected_kind": "zip"})
    assert locations.host_key("gone.example") not in s.rec.state["refusing_hosts"]
    assert "an HTML page instead of the file" in out["skipped"][0]["why"]


def test_r02_the_free_copies_are_tried_before_the_publisher():
    """The free copies are used before any publisher request. Two papers from the same refusing publisher, each with a free copy elsewhere."""
    asked: list[str] = []

    def h(request):
        u = request.url
        asked.append(f"{u.host}{u.path}")
        if u.host == "api.openalex.org" and u.path.startswith("/works/doi:"):
            n = u.path.rsplit(".", 1)[-1]
            return httpx.Response(200, json={"best_oa_location": None, "locations": [
                {"pdf_url": f"https://pub.example/paper{n}.pdf", "is_oa": False},
                {"pdf_url": f"https://repo.example/paper{n}.pdf", "is_oa": True}]})
        if u.host == "repo.example":
            return httpx.Response(200, content=make_pdf(f"Hydrogen blending study {u.path[-5]}"),
                                  headers={"content-type": "application/pdf"})
        if u.host == "pub.example":
            return httpx.Response(403, text="no")
        return httpx.Response(404)
    s = scout(h)
    with s.client_factory() as c:
        for n in (1, 2):
            out = s.call(c, "save_to_library", {"title": f"Hydrogen blending study {n}", "kind": "paper",
                                                "doi": f"10.1/h2.{n}", "url": f"https://pub.example/paper{n}.pdf"})
            assert out["saved"], out
    assert not any(a.startswith("pub.example") for a in asked)
    assert len(library_items()) == 2


# -- F1 through the agent --------------------------------------------------------------------------------------

@pytest.fixture
def srv():
    s = FileServer()
    yield s
    s.close()


def test_a_partial_download_is_called_again_past_the_repeat_rule_and_resumes_after_a_resume(srv):
    body = bytes(range(256)) * (32 * 4096)                   # 32 MiB at 8 MiB/s: more than three 0.8 s calls
    url = srv.add("/big.bin", Served(body, bytes_per_second=8 * 1024 * 1024))

    @contextmanager
    def local(tor=False):
        with httpx.Client(timeout=30) as c:
            yield c
    args = {"url": url, "expected_kind": "any"}
    rec = TaskRecord.create("get the big file", tor=False)
    script = [[call("download_file", **args)]] * 3 + [[call("finish", report="[partial]")]]
    Scout(rec, llm=FakeLLM(script), client_factory=local, tool_seconds=1.0).run()
    steps = [st for st in rec.steps if st.tool == "download_file"]
    assert len(steps) == 3 and all("already made this exact" not in st.summary for st in steps)
    assert all('"partial": true' in st.summary for st in steps)
    kept = json.loads(next((rec.scratch / "downloads").glob("*.json")).read_text())
    assert 0 < kept["have"] < len(body)
    # the task is resumed: a new process reads the record and continues from the kept bytes
    rec2 = TaskRecord.load(rec.id)
    srv.files["/big.bin"].bytes_per_second = None
    s2 = Scout(rec2, llm=FakeLLM([]), client_factory=local)
    with local() as c:
        out = s2.call(c, "download_file", args)
    assert out["verified"] and Path(out["path"]).read_bytes() == body
    starts = [int(r["range"].split("=")[1].split("-")[0]) for r in srv.asked("/big.bin")]
    assert kept["have"] - 4096 in starts                     # resumed, not from zero
