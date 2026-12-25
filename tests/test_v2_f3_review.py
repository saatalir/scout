"""V2 F3, the second-model review's findings (docs/V2-review-f3.md): each one reproduced with files made here, failing
before its fix."""

from __future__ import annotations

import time
from pathlib import Path

from scout import proof
from scout.library import Item, read_front_matter, record_proof, save_item, sha256_file
from test_v2_f3 import ISBN_9, book_pdf, write


# -- 1: writing the proof never touches the item's own file ---------------------------------------------------------

def test_writing_the_proof_never_deletes_the_verified_file(tmp_path):
    day = time.strftime("%Y%m%d")
    for name in (f"{day}-field-notes.md.tmp", f"{day}-field-notes-2.md", f".{day}-field-notes-3.md.scout-tmp"):
        f = write(tmp_path, name, b"Field Notes\nA season of observations along the estuary: %s.\n" % name.encode())
        md, created = save_item(Item(title="Field Notes"), task_id="", file=f)
        assert created
        p = proof.build(f, proof.Citation(title="Field Notes"))
        assert record_proof(md, p)
        meta = read_front_matter(md)
        stored = md.parent / meta["file"]
        assert stored != md and stored.is_file(), name
        assert sha256_file(stored) == meta["sha256"] == p["sha256"] == meta["proof"]["sha256"]
        assert md.read_text().rstrip().endswith("# Field Notes")
        assert not [x for x in md.parent.iterdir() if x.name.startswith(".scout-md-")]     # no temporary left


def test_a_failed_proof_write_leaves_no_temporary_file(tmp_path, monkeypatch):
    import os
    f = write(tmp_path, "notes.txt", b"Field Notes\nTides.\n")
    md, _ = save_item(Item(title="Field Notes"), task_id="", file=f)
    p = proof.build(f, proof.Citation(title="Field Notes"))

    def broken(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(os, "replace", broken)
    try:
        record_proof(md, p)
    except OSError:
        pass
    monkeypatch.undo()
    assert sorted(x.name for x in md.parent.iterdir()) == sorted([md.name, "notes.txt"])
    assert "proof" not in read_front_matter(md)


# -- 11: attaching a file carries the citation's fields ---------------------------------------------------------------

def test_attaching_a_file_keeps_the_asked_edition_and_isbn_at_the_top_level(tmp_path):
    md, created = save_item(Item(title="Campbell Biology", source_url="https://www.pearson.com/b"), task_id="")
    assert created and "edition" not in read_front_matter(md)
    f = write(tmp_path, "b.pdf", book_pdf(["Campbell Biology", "Ninth Edition"]))
    md2, created = save_item(Item(title="Campbell Biology", source_url="https://www.pearson.com/b",
                                  extra={"edition": "9th", "isbn": ISBN_9, "hash_published_by": "x.sha256"}),
                             task_id="", file=f)
    assert md2 == md and not created
    meta = read_front_matter(md)
    assert meta["edition"] == "9th" and meta["isbn"] == ISBN_9 and meta["hash_published_by"] == "x.sha256"
    assert meta["file"] == "b.pdf" and meta["sha256"] == sha256_file(f)


# -- 2: a proof's flag never carries a secret past the scrubber -------------------------------------------------------

QUOTED_SECRET = "Pw'q\"Z-7731-s3cr3t"           # both kinds of quote: a repr escapes the apostrophe


def test_a_flag_quoting_the_file_never_carries_a_secret(tmp_path):
    from scout import redact
    from scout.task import TaskRecord
    rec = TaskRecord.create("Get the notes.", tor=False)
    secrets = redact.for_task(rec.dir)
    secrets.add(QUOTED_SECRET, "password")
    f = write(tmp_path, "notes.txt", f"{QUOTED_SECRET} is the account's key\nTide tables follow.\n".encode())
    md, _ = save_item(Item(title="Quarterly tide tables"), task_id=rec.id, file=f)
    for scrub in (secrets.scrub, None):              # scrubbed when read, or only when written: never a repr
        p = proof.build(f, proof.Citation(title="Quarterly tide tables"), scrub=scrub)
        assert p["checks"] == {"title": "disagrees"}
        assert record_proof(md, p, task_id=rec.id)
        text = md.read_text()
        assert "s3cr3t" not in text and "7731" not in text, text
        assert "[secret]" in text
    # the scrubber also reads a Python repr's escaped apostrophe (one more mixture)
    assert "s3cr3t" not in secrets.scrub(repr(QUOTED_SECRET)) and "s3cr3t" not in secrets.scrub(repr([QUOTED_SECRET]))


def test_the_agent_scrubs_the_file_s_text_before_its_proof_quotes_it(tmp_path):
    from scout import redact
    from scout.agent import Scout
    from scout.task import TaskRecord
    from scout.tools import web
    from test_phase1 import FakeLLM
    rec = TaskRecord.create("Get the notes.", tor=False)
    redact.for_task(rec.dir).add(QUOTED_SECRET, "password")
    s = Scout(rec, llm=FakeLLM([]), verify=False)
    f = write(rec.downloads, "notes.txt", f"{QUOTED_SECRET} opens it\nTide tables.\n".encode())
    d = web.Download(url="https://files.example.org/notes.txt", path=str(f), bytes=f.stat().st_size,
                     content_type="text/plain", kind="text", verified=True, sha256=sha256_file(f))
    s.downloads[d.path] = d
    out = s._save({"title": "Quarterly tide tables", "kind": "other", "download_path": d.path})
    assert out["saved"] and out["proof"]["checks"] == {"title": "disagrees"}
    assert "s3cr3t" not in str(out) and "[secret]" in str(out["proof"]["flags"])
    assert "s3cr3t" not in Path(rec.files[0]).read_text()


# -- 3: the metadata is never the pages; both edition checks read the pages only -------------------------------------

EIGHTH_PAGES = [["Campbell Biology", "Eighth Edition", "Neil A. Campbell"],
                ["Copyright (c) 2008, 2005 Pearson Education, Inc.", "ISBN-10: 0-8053-6844-2"]]


def test_a_multi_line_metadata_title_never_counts_as_the_pages(tmp_path):
    from scout import filecheck
    meta = f"Campbell Biology\nNinth Edition\nISBN-13: {ISBN_9}"
    ask = proof.Citation(title="Campbell Biology", edition="9th edition", isbn=ISBN_9)
    p = proof.build(write(tmp_path, "e.pdf", book_pdf(*EIGHTH_PAGES, title=meta)), ask,
                    url="https://www.pearson.com/e.pdf")
    assert p["checks"] == {"title": "confirmed", "edition": "disagrees", "isbn": "disagrees"}, p
    assert p["confidence"] == "low" and p["editions"] == [8]
    blank = proof.build(write(tmp_path, "b.pdf", book_pdf([], [], title=meta)), ask,
                        url="https://www.pearson.com/b.pdf")
    assert set(blank["checks"].values()) == {"unreadable"} and blank["confidence"] == "low"
    # Q6 reads the same pages: a single-line metadata title naming the 9th never confirms it either
    one = write(tmp_path, "o.pdf", book_pdf(*EIGHTH_PAGES, title="Campbell Biology, 9th Edition"))
    held = filecheck.Holding(md=one, origin="task", file=one, file_exists=True)
    assert filecheck.check_edition({"edition": "9th"}, held) == "the file names the 8th edition, not the 9th"
    assert proof.build(one, ask)["checks"]["edition"] == "disagrees"
    scan = write(tmp_path, "s.pdf", book_pdf([], title="Campbell Biology, 9th Edition"))
    held = filecheck.Holding(md=scan, origin="task", file=scan, file_exists=True)
    assert "no text could be read" in filecheck.check_edition({"edition": "9th"}, held)


# -- 4: an advertised edition and ISBN are not the file's own --------------------------------------------------------

def test_a_book_never_confirms_another_edition_it_advertises(tmp_path):
    ad = ["Campbell Biology", "Eighth Edition", "Copyright (c) 2008 Pearson Education, Inc.",
          f"ISBN-10: 0-8053-6844-2", "Also available: Campbell Biology, Ninth Edition, ISBN " + ISBN_9]
    ask = proof.Citation(title="Campbell Biology", edition="9th", isbn=ISBN_9)
    p = proof.build(write(tmp_path, "ad.pdf", book_pdf(ad)), ask, url="https://www.pearson.com/ad.pdf")
    assert p["checks"] == {"title": "confirmed", "edition": "disagrees", "isbn": "disagrees"}, p
    assert p["confidence"] == "low" and p["editions"] == [8] and p["isbns"] == ["9780805368444"]
    assert any("only where it advertises other books" in x for x in p["flags"])
    # the 8th asked: confirmed, the advertisement does not get in the way
    assert proof.build(write(tmp_path, "ad2.pdf", book_pdf(ad)),
                       proof.Citation(title="Campbell Biology", edition="8th", isbn="0-8053-6844-2"),
                       url="https://www.pearson.com/ad2.pdf")["confidence"] == "high"


def test_a_line_that_gives_another_edition_s_isbn_is_not_the_file_s_own(tmp_path):
    """No advertising words: "this eighth edition" decides, and the ISBN beside the ninth is that edition's."""
    lines = ["Campbell Biology", "Preface: this eighth edition adds a chapter on genomes.",
             f"ISBN-10: 0-8053-6844-2", f"Campbell Biology, Ninth Edition: ISBN {ISBN_9}"]
    p = proof.build(write(tmp_path, "x.pdf", book_pdf(lines)), proof.Citation(edition="9th", isbn=ISBN_9))
    assert p["checks"] == {"edition": "disagrees", "isbn": "disagrees"}, p


def test_an_unresolved_conflict_is_unconfirmed_and_flagged(tmp_path):
    lines = ["Campbell Biology", "Eighth Edition", "Ninth Edition", f"Ninth Edition ISBN {ISBN_9}"]
    p = proof.build(write(tmp_path, "c.pdf", book_pdf(lines)),
                    proof.Citation(title="Campbell Biology", edition="9th", isbn=ISBN_9),
                    url="https://www.pearson.com/c.pdf")
    assert p["checks"] == {"title": "confirmed", "edition": "unresolved", "isbn": "unresolved"}, p
    assert p["confidence"] != "high"
    assert any("does not say which it is" in x for x in p["flags"])
    assert any(x.startswith(f"the file gives ISBN 9780321558237 beside the 9th edition") for x in p["flags"])


def test_an_edition_history_is_read_as_the_latest_edition(tmp_path):
    from scout import filecheck
    ed = filecheck.editions_of("First edition 1999\nSecond edition 2005\nThird edition 2011")
    assert ed.own == [3] and not ed.conflict and set(ed.others) == {1, 2}
    ed = filecheck.editions_of("Campbell Biology\nNinth Edition\nFirst edition 1987")
    assert ed.own == [9] and not ed.conflict
    ed = filecheck.editions_of("Also by the authors: Biology, 4th edition")
    assert ed.own == [] and 4 in ed.others


# -- 5: an ISBN token is read whole ---------------------------------------------------------------------------------

def test_an_invalid_isbn_13_never_confirms_the_isbn_of_its_prefix():
    assert proof.isbn13("9780000003") == "9789780000004"          # the ISBN-10 its first ten digits would make
    assert proof.isbns_in("ISBN-13: 9780000003000") == []
    assert proof.isbns_in("ISBN 9780000003000") == []
    assert proof.isbns_in("ISBN-13: 0-8053-6844-2") == []         # 10 digits where 13 are stated
    assert proof.isbns_in("ISBN-10: 0-8053-6844-2 (pbk.)") == ["9780805368444"]
    assert proof.isbns_in("ISBN 0805368442 1234") == []            # run on: no prefix is tried


def test_the_proof_never_confirms_an_isbn_from_a_failing_token(tmp_path):
    f = write(tmp_path, "i.pdf", book_pdf(["Tide Tables", "ISBN-13: 9780000003000"]))
    p = proof.build(f, proof.Citation(title="Tide Tables", isbn="9789780000004"))
    assert p["checks"]["isbn"] == "unstated" and "isbns" not in p


# -- 6: a cited identifier never establishes the paper's identity -----------------------------------------------------

def test_cited_identifiers_never_identify_the_paper(tmp_path):
    lines = ["Tidal Energy Systems", "doi:10.1234/tes.2020.5",
             "We compare with 10.5555/cited.7 and with arXiv:2101.00001 throughout."]
    f = write(tmp_path, "p.pdf", book_pdf(lines, ["References", "[1] A. Smith et al. doi:10.7777/ref.1"]))
    r = proof.read_file(f)
    assert r.dois == ["10.1234/tes.2020.5"] and r.arxivs == []
    for ask in (proof.Citation(title="Tidal Energy Systems", doi="10.5555/cited.7"),
                proof.Citation(title="Tidal Energy Systems", arxiv="2101.00001"),
                proof.Citation(title="Tidal Energy Systems", doi="10.7777/ref.1")):
        p = proof.build(f, ask, url="https://example.org/p.pdf")
        assert set(p["checks"].values()) == {"confirmed", "unstated"} and p["confidence"] == "medium", p
    # its own: a header line, arXiv's stamp, the metadata
    own = proof.read_file(write(tmp_path, "o.pdf", book_pdf(
        ["J. Tides 12 (2020) 1-20 https://doi.org/10.1234/own.1", "arXiv:2101.00002v2 [physics.ao-ph] 3 Jan 2021",
         "Tidal Energy Systems"], title="Tidal Energy Systems")))
    assert own.dois == ["10.1234/own.1"] and own.arxivs == ["2101.00002"]


# -- 7: the readers' limits come before the work ----------------------------------------------------------------------

def test_a_pdf_s_text_is_capped(tmp_path):
    from scout.tools import web
    long = [["word " * 1000 + str(i)] * 25 for i in range(6)]
    f = write(tmp_path, "long.pdf", book_pdf(*long))
    meta, pages = web.pdf_parts(f, pages=8)
    assert sum(len(p) for p in pages) <= web.PDF_TEXT_CHARS
    assert len(proof.read_file(f).body) <= web.PDF_TEXT_CHARS + len(pages)


def test_an_epub_s_directory_is_checked_before_its_entries_are_built(tmp_path, monkeypatch):
    import zipfile
    from test_v2_f3 import book_epub
    big = book_epub(tmp_path / "big.epub")
    with zipfile.ZipFile(big, "a") as z:
        for i in range(proof.EPUB_ENTRIES + 1):
            z.writestr(f"x/{i}", b"")
    built = []
    real = zipfile.ZipFile

    class Counting(real):
        def __init__(self, *a, **k):
            built.append(a[0])
            super().__init__(*a, **k)
    monkeypatch.setattr(proof.zipfile, "ZipFile", Counting)
    assert proof.read_file(big).read_from == "none" and not built        # refused from its end record alone
    small = book_epub(tmp_path / "small.epub")
    assert proof.read_file(small).read_from == "epub" and built


def test_a_proof_finished_after_its_tool_timed_out_is_written_whole(tmp_path, monkeypatch):
    """The item is filed before its proof: a proof that finishes late is welcome, and written atomically."""
    import threading
    from scout.agent import Scout
    from scout.resilience import DeadlineExceeded, run_with_time_limit
    from scout.task import TaskRecord
    from scout.tools import web
    from test_phase1 import FakeLLM
    rec = TaskRecord.create("Get the notes.", tor=False)
    s = Scout(rec, llm=FakeLLM([]), verify=False)
    f = write(rec.downloads, "notes.txt", b"Field Notes\nTides.\n")
    d = web.Download(url="https://files.example.org/notes.txt", path=str(f), bytes=f.stat().st_size,
                     content_type="text/plain", kind="text", verified=True, sha256=sha256_file(f))
    s.downloads[d.path] = d
    go, done = threading.Event(), threading.Event()
    real = proof.build

    def slow(*a, **k):
        go.wait(10)
        try:
            return real(*a, **k)
        finally:
            done.set()
    monkeypatch.setattr(proof, "build", slow)
    try:
        run_with_time_limit(s._save, 0.2, {"title": "Field Notes", "kind": "other", "download_path": d.path})
        raise AssertionError("the save should have run out of time")
    except DeadlineExceeded:
        pass
    [md] = [Path(x) for x in rec.files]                     # filed before the time ran out
    assert "proof" not in read_front_matter(md)
    go.set()
    assert done.wait(10)
    from timing import wait_for
    wait_for(lambda: "proof" in read_front_matter(md))
    meta = read_front_matter(md)
    assert meta["proof"]["sha256"] == meta["sha256"] == sha256_file(md.parent / meta["file"])
    assert not [x for x in md.parent.iterdir() if x.name.startswith(".scout-md-")]


# -- 8: a proof that failed once is written by the next save of the same file and citation ----------------------------

def test_a_missing_proof_is_written_when_the_same_save_comes_again(tmp_path, monkeypatch):
    from scout.agent import Scout
    from scout.task import TaskRecord
    from scout.tools import web
    from test_phase1 import FakeLLM
    rec = TaskRecord.create("Get the book.", tor=False)
    s = Scout(rec, llm=FakeLLM([]), verify=False)
    f = write(rec.downloads, "b.pdf", book_pdf(["Campbell Biology", "Ninth Edition"]))
    d = web.Download(url="https://www.pearson.com/b.pdf", path=str(f), bytes=f.stat().st_size,
                     content_type="application/pdf", kind="pdf", verified=True, sha256=sha256_file(f))
    s.downloads[d.path] = d
    a = {"title": "Campbell Biology", "kind": "other", "download_path": d.path, "edition": "9th"}
    real = proof.build
    monkeypatch.setattr(proof, "build", lambda *x, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    first = s._save(dict(a))
    assert first["saved"] and "error" in first["proof"]
    [md] = [Path(x) for x in rec.files]
    assert "proof" not in read_front_matter(md)
    monkeypatch.setattr(proof, "build", real)
    # another citation for the same file: no proof is written for it
    other = s._save({**a, "edition": "8th"})
    assert other["already_in_library"] and "proof" not in other and "proof" not in read_front_matter(md)
    again = s._save(dict(a))
    assert again["already_in_library"] and again["proof"]["confidence"] == "high"
    p = read_front_matter(md)["proof"]
    assert p["checks"] == {"title": "confirmed", "edition": "confirmed"} and p["sha256"] == d.sha256
    # a proof already there is never written over
    assert "proof" not in s._save(dict(a))


# -- 9: an EPUB's package title is title evidence -----------------------------------------------------------------

def _epub(path: Path, *, cover_text: str, heading: str = "") -> Path:
    import zipfile
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml", '<container><rootfiles><rootfile full-path="c.opf"/></rootfiles>'
                                             '</container>')
        z.writestr("c.opf", """<package><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
<dc:title>Campbell Biology</dc:title><dc:publisher>Pearson</dc:publisher></metadata>
<manifest><item id="a" href="cover.xhtml" media-type="application/xhtml+xml"/>
<item id="b" href="copy.xhtml" media-type="application/xhtml+xml"/></manifest>
<spine><itemref idref="a"/><itemref idref="b"/></spine></package>""")
        z.writestr("cover.xhtml", f'<html><body>{f"<h1>{heading}</h1>" if heading else ""}{cover_text}'
                                  '<img src="cover.jpg"/></body></html>')
        z.writestr("copy.xhtml", "<html><body><p>Copyright &#169; 2011 Pearson Education, Inc.</p>"
                                 "<p>All rights reserved.</p></body></html>")
    return path


def test_an_epub_s_package_title_confirms_the_title_unless_its_title_page_names_another(tmp_path):
    ask = proof.Citation(title="Campbell Biology")
    p = proof.build(_epub(tmp_path / "a.epub", cover_text=""), ask, url="https://www.pearson.com/a.epub")
    assert p["title"] == "Campbell Biology" and p["checks"] == {"title": "confirmed"}, p
    assert p["confidence"] == "high" and "flags" not in p
    q = proof.build(_epub(tmp_path / "b.epub", cover_text="<p>by Jane Reece</p>", heading="Raven Biology of Plants"),
                    ask, url="https://www.pearson.com/b.epub")
    assert q["checks"] == {"title": "unresolved"} and q["confidence"] != "high"
    assert any('its title page reads "Raven Biology of Plants"' in x for x in q["flags"])
    other = proof.build(_epub(tmp_path / "c.epub", cover_text=""), proof.Citation(title="Principles of Chemistry"))
    assert other["checks"] == {"title": "disagrees"}


# -- 10: a host name never raises trust ------------------------------------------------------------------------------

def test_a_host_name_prefix_never_raises_the_confidence(tmp_path):
    f = write(tmp_path, "t.pdf", book_pdf(["Campbell Biology"]))
    ask = proof.Citation(title="Campbell Biology")
    levels = {url: proof.build(f, ask, url=url, declared_class="shadow-library")["confidence"]
              for url in ("https://website.example/t.pdf", "https://repository.website.example/t.pdf",
                          "https://eprints.website.example/t.pdf")}
    assert set(levels.values()) == {"medium"}, levels
    cls, how = proof.source_class("https://repository.website.example/t.pdf")
    assert cls.name == "web" and not cls.trusted and "hint" in how
    assert proof.source_class("https://repository.website.example/t.pdf", declared="shadow-library")[0].name \
        == "shadow-library"
    assert proof.source_class("https://zenodo.org/record/1")[0].trusted          # a named domain still is


# -- improvements -------------------------------------------------------------------------------------------------

def test_the_label_never_changes_what_the_file_confirms(tmp_path):
    """The same file and citation under different labels: the same checks and confidence; only a mislabel flag."""
    f = write(tmp_path, "b.pdf", book_pdf(["Campbell Biology", "Ninth Edition", f"ISBN {ISBN_9}"]))
    ask = proof.Citation(title="Campbell Biology", edition="9th", isbn=ISBN_9)
    runs = {label: proof.build(f, ask, url="https://books.example.net/b.pdf", label=label)
            for label in ("", "Campbell Biology 9th edition", "Campbell Biology 8th edition ISBN 978-0-8053-6844-4",
                          "totally unrelated words")}
    assert len({(str(p["checks"]), p["confidence"], p["confidence_rule"]) for p in runs.values()}) == 1
    assert [label for label, p in runs.items() if p.get("flags")] == ["Campbell Biology 8th edition ISBN "
                                                                      "978-0-8053-6844-4"]


def test_no_shadow_library_host_ships_anywhere_in_the_repository():
    """V2.md §3: the shadow-library class is only the person's own list. No tracked file gives that list a value
    (but tests, with the reserved example domains), and no class names a host or a pattern that is not trusted."""
    import re
    import subprocess
    from scout.config import ROOT
    for c in proof.SOURCE_CLASSES:
        if not c.trusted:
            assert c.hosts == () and c.patterns == (), c.name
    tracked = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()
    # an assignment (VAR=..., VAR: ...) or a test's setenv("VAR", "...")
    setting = re.compile(r"SCOUT_SHADOW_LIBRARY_HOSTS(?:[ \t]*=[ \t]*|:[ \t]+|\"[ \t]*,[ \t]*\")([^\s\"'`)]+)")
    seen = 0
    for name in tracked:
        path = ROOT / name
        if path.suffix not in (".py", ".md", ".yaml", ".yml", ".example", ".json", ".txt", ".sh", ".toml") \
                and path.name != ".env.example":
            continue
        try:
            text = path.read_text(errors="ignore")
        except OSError:
            continue
        for m in setting.finditer(text):
            seen += 1
            hosts = [h.strip() for h in m.group(1).split(",") if h.strip()]
            assert all(re.search(r"(^|\.)example\.(net|org|com)$|^example$|^not$|^[A-Z_$<{]", h) for h in hosts), \
                (name, m.group(0))
    assert seen
