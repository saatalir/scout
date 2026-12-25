"""V2 F3: proof from the file. Title, edition, ISBN and imprint read from the file's own pages (PDFs and EPUBs made
here, no binary fixture), recorded in the library item with the hash, the source class and a confidence computed
in code; a disagreement with the citation asked for is flagged in the item and in the task's report; a label is a
hint only."""

from __future__ import annotations

import json
import zipfile
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

from scout import filecheck, handoffs, proof
from scout.agent import Scout
from scout.library import Item, read_front_matter, record_proof, save_item
from scout.task import TaskRecord
from scout.tools import web
from test_phase1 import FakeLLM, call

ISBN_9 = "978-0-321-55823-7"          # valid checksums, made up for the tests' books
ISBN_8 = "978-0-8053-6844-4"
ISBN_8_10 = "0-8053-6844-2"           # the same book as an ISBN-10


# -- fixture files, made in the test ---------------------------------------------------------------------------

def _esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def book_pdf(*pages: list[str], title: str | None = None) -> bytes:
    """A valid PDF with one page per list of lines (each line its own line of text; an empty list: a page with no
    text at all, as a scan without a text layer), and an optional metadata title."""
    objs: list[bytes] = [b"<< /Type /Catalog /Pages 2 0 R >>", b""]
    kids = []
    font = 3
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for lines in pages:
        if lines:
            body = " T* ".join(f"({_esc(l)}) Tj" for l in lines)
            stream = f"BT /F1 12 Tf 14 TL 72 720 Td {body} ET".encode("latin-1")
        else:
            stream = b"0.5 g 72 72 468 648 re f"                      # a grey box: an image, no text
        objs.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        content = len(objs)
        objs.append(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents %d 0 R "
                    b"/Resources << /Font << /F1 %d 0 R >> >> >>" % (content, font))
        kids.append(len(objs))
    objs[1] = b"<< /Type /Pages /Kids [%s] /Count %d >>" % (b" ".join(b"%d 0 R" % k for k in kids), len(kids))
    info = None
    if title is not None:
        objs.append(f"<< /Title ({_esc(title)}) >>".encode("latin-1"))
        info = len(objs)
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % off for off in offsets)
    trailer = b"<< /Size %d /Root 1 0 R%s >>" % (len(objs) + 1, b" /Info %d 0 R" % info if info else b"")
    out += b"trailer\n" + trailer + b"\nstartxref\n%d\n%%%%EOF\n" % xref
    return bytes(out)


def ninth() -> bytes:
    return book_pdf(["Campbell Biology", "Ninth Edition", "Jane B. Reece"],
                    ["Copyright (c) 2011, 2008, 2005 Pearson Education, Inc.", "All rights reserved.",
                     f"ISBN-13: {ISBN_9}", "10 9 8 7 6 5 4 3 2 1"])


def eighth_pages() -> list[list[str]]:
    return [["Campbell Biology", "Eighth Edition", "Neil A. Campbell"],
            ["Copyright (c) 2008, 2005 Pearson Education, Inc.", f"ISBN-10: {ISBN_8_10}", "10 9 8 7 6 5 4 3 2 1"]]


def eighth() -> bytes:
    return book_pdf(*eighth_pages())


def write(tmp_path: Path, name: str, data: bytes) -> Path:
    p = tmp_path / name
    p.write_bytes(data)
    return p


def book_epub(path: Path, *, title="Campbell Biology", isbn=ISBN_9, edition="Ninth Edition",
              publisher="Pearson", date="2011-01-15", opf_dir="OEBPS") -> Path:
    opf_name = f"{opf_dir}/content.opf" if opf_dir else "content.opf"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml",
                   '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:'
                   f'container"><rootfiles><rootfile full-path="{opf_name}" media-type="application/oebps-package'
                   '+xml"/></rootfiles></container>')
        z.writestr(opf_name, f"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:title>{title}</dc:title><dc:creator>Jane B. Reece</dc:creator>
    <dc:identifier id="id">urn:isbn:{isbn.replace('-', '')}</dc:identifier>
    <dc:publisher>{publisher}</dc:publisher><dc:date>{date}</dc:date>
  </metadata>
  <manifest>
    <item id="cover" href="text/cover.xhtml" media-type="application/xhtml+xml"/>
    <item href="text/copy%20right.xhtml" id="copy" media-type="application/xhtml+xml"/>
    <item id="css" href="style.css" media-type="text/css"/>
  </manifest>
  <spine><itemref idref="cover"/><itemref idref="css"/><itemref idref="copy"/></spine>
</package>""")
        base = f"{opf_dir}/" if opf_dir else ""
        z.writestr(base + "text/cover.xhtml", f"<html><head><title>x</title></head><body><h1>{title}</h1>"
                                              f"<p>{edition}</p></body></html>")
        z.writestr(base + "text/copy right.xhtml", "<html><body><p>Copyright &#169; 2011 Pearson Education</p>"
                                                   "<p>10 9 8 7 6 5 4 3 2 1</p></body></html>")
        z.writestr(base + "style.css", "p { color: black }")
    return path


ASK_9 = proof.Citation(title="Campbell Biology", edition="9th edition", isbn=ISBN_9)


# -- the reading --------------------------------------------------------------------------------------------------

def test_a_pdf_is_read_from_its_own_pages(tmp_path):
    r = proof.read_file(write(tmp_path, "b.pdf", ninth()))
    assert r.read_from == "pdf" and r.readable
    assert r.title == "Campbell Biology"                          # no metadata title: the first line
    assert r.editions == [9]                                      # Q6's reading: the printer's key is no edition
    assert r.isbns == ["9780321558237"]
    assert (r.publisher, r.year) == ("Pearson Education", 2011)   # the latest year on the copyright line


def test_an_isbn_10_is_read_as_its_isbn_13_and_a_bad_checksum_is_no_isbn():
    assert proof.isbn13(ISBN_8_10) == "9780805368444" == proof.isbn13(ISBN_8)
    assert proof.isbn13("0-8053-6844-3") is None and proof.isbn13("978-0-321-55823-8") is None
    assert proof.isbns_in("ISBN 0-8053-6844-X") == []
    assert proof.isbns_in(f"Print ISBN: {ISBN_9}\nebook 978 0 8053 6844 4") == ["9780321558237", "9780805368444"]


@pytest.mark.parametrize("text, expected", [
    ("Copyright © 2019 by John Wiley & Sons, Inc. All rights reserved.", ("John Wiley & Sons", 2019)),
    ("Published by Oxford University Press, Great Clarendon Street\nFirst published 2015", ("Oxford University Press", 2015)),
    ("Publisher: No Starch Press\n© 2021", ("No Starch Press", 2021)),
    ("© The Author(s) 2020. All rights reserved.", ("", 2020)),
    ("A history of tides", ("", None)),
])
def test_the_imprint(text, expected):
    assert proof.imprint(text) == expected


def test_a_metadata_title_counts_but_is_not_the_pages_text(tmp_path):
    r = proof.read_file(write(tmp_path, "scan.pdf", book_pdf([], [], title="Campbell Biology, 9th edition")))
    assert r.title == "Campbell Biology, 9th edition" and not r.readable and r.read_from == "pdf"
    junk = proof.read_file(write(tmp_path, "j.pdf", book_pdf(["Tidal Energy Systems"], title="Microsoft Word - ch1.docx")))
    assert junk.title == "Tidal Energy Systems"


def test_an_epub_is_read_from_its_metadata_and_first_documents(tmp_path):
    r = proof.read_file(book_epub(tmp_path / "b.epub"))
    assert r.read_from == "epub" and r.readable and r.title == "Campbell Biology"
    assert r.editions == [9] and r.isbns == ["9780321558237"] and (r.publisher, r.year) == ("Pearson", 2011)
    # a zip that says it is an EPUB is read as one whatever its name; Q6's edition check reads it too (one reading)
    z = tmp_path / "b.zip"
    z.write_bytes((tmp_path / "b.epub").read_bytes())
    assert proof.read_file(z).read_from == "epub"
    assert filecheck.editions_in(filecheck.file_text(z)) == {9}
    held = filecheck.Holding(md=z, origin="task", file=z, file_exists=True)
    assert filecheck.check_edition({"edition": "8th"}, held) == "the file names the 9th edition, not the 8th"


def test_a_broken_epub_reads_as_nothing_and_never_raises(tmp_path):
    bad = tmp_path / "bad.epub"
    with zipfile.ZipFile(bad, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", "<container><rootfiles/></container>")
    assert proof.read_file(bad).read_from == "none"
    (tmp_path / "junk.epub").write_bytes(b"PK\x03\x04 not a zip at all" * 20)
    assert proof.read_file(tmp_path / "junk.epub").read_from == "none"
    # an entity is never expanded: the OPF is read with plain patterns
    bomb = book_epub(tmp_path / "e.epub", title="&lol9;")
    assert proof.read_file(bomb).title == "&lol9;"


# -- the brief's three cases ----------------------------------------------------------------------------------

def test_the_right_edition_passes(tmp_path):
    p = proof.build(write(tmp_path, "b.pdf", ninth()), ASK_9, url="https://www.pearson.com/store/b.pdf",
                    label="Campbell Biology 9e (PDF)")
    assert p["checks"] == {"title": "confirmed", "edition": "confirmed", "isbn": "confirmed"}
    assert p["confidence"] == "high" and "flags" not in p
    assert p["editions"] == [9] and p["isbns"] == ["9780321558237"] and p["publisher"] == "Pearson Education"
    assert p["year"] == 2011 and p["source_class"] == "publisher" and p["read_from"] == "pdf"
    assert p["sha256"] == web.hashlib.sha256(ninth()).hexdigest()


def test_a_mislabelled_file_is_flagged(tmp_path):
    """The link says 9th edition; the file is the 8th. Asked for the 9th: it disagrees, low, flagged twice."""
    f = write(tmp_path, "b.pdf", eighth())
    p = proof.build(f, ASK_9, url="https://books.example.net/get/123", label="Campbell Biology 9th Edition PDF")
    assert p["checks"] == {"title": "confirmed", "edition": "disagrees", "isbn": "disagrees"}
    assert p["confidence"] == "low" and p["confidence_rule"] == "disagrees"
    assert "the file names the 8th edition, not the 9th asked" in p["flags"]
    assert any("ISBN 9780805368444, not" in x for x in p["flags"])
    assert any(x.startswith("mislabelled: the source's label says the 9th edition, the file names the 8th")
               for x in p["flags"])
    # no edition asked: the label alone is still flagged, and never confirms anything
    q = proof.build(f, proof.Citation(title="Campbell Biology"), url="https://books.example.net/get/123",
                    label="Campbell Biology 9th Edition, ISBN " + ISBN_9)
    assert q["checks"] == {"title": "confirmed"} and q["confidence"] == "medium"
    assert len(q["flags"]) == 2 and all(x.startswith("mislabelled") for x in q["flags"])


def test_a_pdf_s_metadata_title_is_a_label_not_proof(tmp_path):
    """Whoever made the PDF typed its metadata title: the edition and the title are read from its pages."""
    f = write(tmp_path, "b.pdf", book_pdf(*eighth_pages(), title="Campbell Biology 9th Edition"))
    p = proof.build(f, ASK_9, url="https://www.pearson.com/b.pdf")
    assert p["title"] == "Campbell Biology 9th Edition" and p["editions"] == [8]
    assert p["checks"]["edition"] == "disagrees" and p["confidence"] == "low"
    other = write(tmp_path, "c.pdf", book_pdf(["Principles of Chemistry"], title="Campbell Biology"))
    assert proof.build(other, ASK_9)["checks"]["title"] == "disagrees"


def test_a_file_with_no_readable_text_gets_a_low_confidence_and_says_so(tmp_path):
    p = proof.build(write(tmp_path, "scan.pdf", book_pdf([], [])), ASK_9, url="https://www.pearson.com/x.pdf")
    assert p["read_from"] == "none" and p["confidence"] == "low" and p["confidence_rule"] == "unreadable"
    assert set(p["checks"].values()) == {"unreadable"}
    assert "no text could be read from the file" in p["confidence_why"]
    assert any("no text could be read" in x for x in p["flags"])


def test_a_label_is_a_hint_only(tmp_path):
    """A file that names no edition is never confirmed by its label, whatever it says."""
    f = write(tmp_path, "b.pdf", book_pdf(["Campbell Biology"], ["Pearson Education"]))
    p = proof.build(f, ASK_9, url="https://www.pearson.com/b.pdf", label="Campbell Biology 9th edition ISBN " + ISBN_9)
    assert p["checks"] == {"title": "confirmed", "edition": "unstated", "isbn": "unstated"}
    assert p["confidence"] == "medium" and "flags" not in p and p["label"].startswith("Campbell Biology 9th")


def test_another_title_disagrees(tmp_path):
    p = proof.build(write(tmp_path, "b.pdf", book_pdf(["Principles of Chemistry", "Ninth Edition"])), ASK_9,
                    url="https://www.pearson.com/b.pdf")
    assert p["checks"]["title"] == "disagrees" and p["confidence"] == "low"
    assert any('do not name the title asked ("Campbell Biology")' in x and '"Principles of Chemistry' in x
               for x in p["flags"])


def test_a_published_hash_proves_the_file_but_the_edition_is_still_read(tmp_path):
    scan = write(tmp_path, "scan.pdf", book_pdf([], []))
    p = proof.build(scan, ASK_9, url="https://mirror.example.net/scan.pdf", published_hash=True)
    assert p["confidence"] == "medium" and p["confidence_rule"] == "unreadable-hash" and p["published_hash"] is True
    wrong = proof.build(write(tmp_path, "e.pdf", eighth()), ASK_9, url="https://mirror.example.net/e.pdf",
                        published_hash=True)
    assert wrong["confidence"] == "low" and wrong["checks"]["edition"] == "disagrees"
    # from an unknown site, the text alone confirms title and edition: medium; with the published hash: high
    f = write(tmp_path, "t.pdf", book_pdf(["Campbell Biology", "Ninth Edition"]))
    ask = proof.Citation(title="Campbell Biology", edition="9th")
    assert proof.build(f, ask, url="https://mirror.example.net/t.pdf")["confidence"] == "medium"
    assert proof.build(f, ask, url="https://mirror.example.net/t.pdf", published_hash=True)["confidence"] == "high"


def test_published_match_compares_the_hash_again():
    d = web.Download(url="u", path=None, bytes=1, content_type="", kind="pdf", verified=True, sha256="ab" * 32)
    assert proof.published_match(d) is False
    d.published_sha256 = "AB" * 32
    assert proof.published_match(d) is True
    d.published_sha256 = "cd" * 32
    assert proof.published_match(d) is False


def test_a_paper_is_confirmed_by_its_doi_or_arxiv_id_never_contradicted_by_a_cited_one(tmp_path):
    f = write(tmp_path, "p.pdf", book_pdf(["Tidal Energy Systems", "doi:10.1234/tes.2020.5",
                                           "We build on Smith (doi 10.9999/other.1)."]))
    p = proof.build(f, proof.Citation(title="Tidal Energy Systems", doi="10.1234/TES.2020.5"),
                    url="https://example.org/p.pdf")
    assert p["checks"] == {"title": "confirmed", "doi": "confirmed"} and p["confidence"] == "high"
    q = proof.build(f, proof.Citation(title="Tidal Energy Systems", doi="10.5555/x"), url="https://example.org/p.pdf")
    assert q["checks"]["doi"] == "unstated" and "flags" not in q and q["confidence"] == "medium"
    a = write(tmp_path, "a.pdf", book_pdf(["Attention Is All You Need", "arXiv:1706.03762v7 [cs.CL] 2 Aug 2023"]))
    r = proof.build(a, proof.Citation(title="Attention Is All You Need", arxiv="1706.03762"),
                    url="https://arxiv.org/pdf/1706.03762")
    assert r["checks"]["arxiv"] == "confirmed" and r["source_class"] == "preprint" and r["confidence"] == "high"


def test_an_epub_with_another_isbn_is_flagged(tmp_path):
    p = proof.build(book_epub(tmp_path / "b.epub", isbn=ISBN_8, edition="Eighth Edition"), ASK_9,
                    url="https://www.pearson.com/b.epub")
    assert p["read_from"] == "epub" and p["checks"]["isbn"] == "disagrees" and p["checks"]["edition"] == "disagrees"
    ok = proof.build(book_epub(tmp_path / "c.epub", opf_dir=""), ASK_9, url="https://www.pearson.com/c.epub")
    assert ok["confidence"] == "high"


# -- the source class -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("url, declared, origin, expected", [
    ("https://arxiv.org/pdf/1706.03762", "", "", "preprint"),
    ("https://www.biorxiv.org/content/x.full.pdf", "shadow-library", "", "preprint"),  # a known host wins
    ("https://europepmc.org/articles/PMC1?pdf=render", "", "", "repository"),
    ("https://eprints.uni.example.ac.uk/1/x.pdf", "", "", "web"),         # a host name is a hint, never trusted
    ("https://eprints.uni.example.ac.uk/1/x.pdf", "shadow-library", "", "shadow-library"),
    ("https://link.springer.com/content/pdf/x.pdf", "", "", "publisher"),
    ("https://books.example.net/x.pdf", "", "", "web"),
    ("https://books.example.net/x.pdf", "shadow-library", "", "shadow-library"),
    ("https://books.example.net/x.pdf", "publisher", "", "web"),       # a declaration never raises trust
    ("https://books.example.net/x.pdf", "repository", "", "web"),
    ("human-drop:t-h1/x.pdf", "", "person", "person"),
    (None, "", "", "web"),
])
def test_the_source_class(url, declared, origin, expected):
    assert proof.source_class(url, origin=origin, declared=declared)[0].name == expected


def test_the_person_lists_hosts_for_a_class_and_their_list_comes_first(monkeypatch):
    monkeypatch.setenv("SCOUT_SHADOW_LIBRARY_HOSTS", "books.example.net, not a domain, mirror.example.org")
    assert proof.source_class("https://dl.books.example.net/x.pdf")[0].name == "shadow-library"
    assert proof.source_class("https://mirror.example.org/x")[1] == "mirror.example.org is in SCOUT_SHADOW_LIBRARY_HOSTS"
    monkeypatch.setenv("SCOUT_REPOSITORY_HOSTS", "arxiv.org")
    assert proof.source_class("https://arxiv.org/pdf/1")[0].name == "repository"


def test_nothing_site_specific_for_shadow_libraries_ships():
    shadow = proof.CLASSES["shadow-library"]
    assert shadow.hosts == () and shadow.patterns == () and shadow.env and not shadow.trusted
    assert [c.name for c in proof.SOURCE_CLASSES] == ["person", "preprint", "repository", "publisher",
                                                      "shadow-library", "web"]
    for c in proof.SOURCE_CLASSES:
        assert c.meaning and not (c.declarable and c.trusted)      # a declaration may only lower trust


# -- the tables ---------------------------------------------------------------------------------------------------

def test_the_check_table_names_the_citation_s_fields():
    import dataclasses
    assert [c.name for c in proof.CHECKS] == [f.name for f in dataclasses.fields(proof.Citation)]
    assert all(c.meaning for c in proof.CHECKS)


def test_every_confidence_rule_is_reachable(tmp_path):
    files = {
        "disagrees": (eighth(), ASK_9, "https://www.pearson.com/x", False),
        "unreadable-hash": (book_pdf([]), ASK_9, "https://x.example.net/x", True),
        "unreadable": (book_pdf([]), ASK_9, "https://x.example.net/x", False),
        "confirmed": (ninth(), ASK_9, "https://x.example.net/x", False),
        "confirmed-untrusted": (book_pdf(["Campbell Biology"]), proof.Citation(title="Campbell Biology"),
                                "https://x.example.net/x", False),
        "title-only": (ninth(), proof.Citation(title="Campbell Biology", doi="10.1/zz"), "https://x.example.net/x",
                       False),
        "nothing": (ninth(), proof.Citation(), "https://x.example.net/x", False),
    }
    assert list(files) == [r.name for r in proof.CONFIDENCE_RULES]
    for i, (name, (data, ask, url, hashed)) in enumerate(files.items()):
        p = proof.build(write(tmp_path, f"{i}.pdf", data), ask, url=url, published_hash=hashed)
        assert p["confidence_rule"] == name, (name, p)
        assert p["confidence"] == next(r.level for r in proof.CONFIDENCE_RULES if r.name == name)


# -- the library item and the report -----------------------------------------------------------------------------

def test_the_proof_is_recorded_only_for_the_item_holding_that_file(tmp_path):
    f = write(tmp_path, "b.pdf", ninth())
    md, created = save_item(Item(title="Campbell Biology", kind="other"), task_id="", file=f)
    p = proof.build(f, ASK_9, url="https://www.pearson.com/b.pdf")
    assert record_proof(md, p) is True
    meta = read_front_matter(md)
    assert meta["proof"] == p and meta["title"] == "Campbell Biology"          # every other field kept
    assert md.read_text().rstrip().endswith("# Campbell Biology")              # the body kept
    other = proof.build(write(tmp_path, "e.pdf", eighth()), ASK_9)
    assert record_proof(md, other) is False and read_front_matter(md)["proof"] == p


class Books:
    """A book shop and a mirror (httpx's MockTransport: no network)."""

    def __init__(self):
        self.files = {"/ninth.pdf": ninth(), "/mislabelled.pdf": eighth(), "/scan.pdf": book_pdf([], [])}

    @contextmanager
    def client(self, tor: bool = False):
        def handler(request: httpx.Request) -> httpx.Response:
            data = self.files.get(request.url.path)
            if data is None:
                return httpx.Response(404, text="not found")
            return httpx.Response(200, content=data, headers={"content-type": "application/pdf"})
        with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as c:
            yield c


def run_saving(tmp_path, *saves: dict) -> TaskRecord:
    """A run that downloads and saves each book, then finishes."""
    rec = TaskRecord.create("Get Campbell Biology, 9th edition (ISBN %s)." % ISBN_9, tor=False)
    script = []
    for i, s in enumerate(saves):
        script.append([call("download_file", url=s["url"], filename=f"book{i}.pdf", expected_kind="pdf")])
        script.append([call("save_to_library", title=s.get("title", "Campbell Biology"), kind="other",
                            download_path=str(rec.downloads / f"book{i}.pdf"),
                            **{k: v for k, v in s.items() if k not in ("url", "title")})])
    script.append([call("finish", report="[done] Saved Campbell Biology, 9th edition.")])
    llm = FakeLLM(script)
    return Scout(rec, llm=llm, client_factory=Books().client, verify=False).run(), llm


def save_results(rec: TaskRecord) -> list[dict]:
    """What the model was told by each save_to_library call."""
    ids = {tc["id"] for m in rec.messages if m.get("role") == "assistant" for tc in m.get("tool_calls") or []
           if tc["function"]["name"] == "save_to_library"}
    return [json.loads(m["content"]) for m in rec.messages if m.get("role") == "tool" and m["tool_call_id"] in ids]


def test_a_run_records_the_proof_tells_the_model_and_flags_the_report(tmp_path):
    rec, llm = run_saving(tmp_path,
                          {"url": "https://www.pearson.com/ninth.pdf", "edition": "9th", "isbn": ISBN_9,
                           "source_label": "Campbell Biology 9e"},
                          {"url": "https://books.example.net/mislabelled.pdf", "title": "Campbell Biology (copy)",
                           "edition": "9th", "isbn": ISBN_9, "source_label": "Campbell Biology 9th edition",
                           "source_class": "shadow-library"})
    assert rec.status == "done", rec.report
    good, bad = (read_front_matter(Path(f)) for f in rec.files)
    assert good["edition"] == "9th" and good["isbn"] == ISBN_9
    assert good["proof"]["confidence"] == "high" and good["proof"]["sha256"] == good["sha256"]
    assert good["proof"]["source_class"] == "publisher" and good["proof"]["label"] == "Campbell Biology 9e"
    assert bad["proof"]["confidence"] == "low" and bad["proof"]["source_class"] == "shadow-library"
    assert bad["proof"]["source_class_from"] == "declared by the model"
    # the model was told at once
    results = save_results(rec)
    assert results[0]["proof"]["confidence"] == "high" and "flags" not in results[0]["proof"]
    assert results[1]["proof"]["confidence"] == "low" and "right edition" in results[1]["proof"]["next"]
    # the report says it, computed in code
    assert "Proof from the files" in rec.report
    section = rec.report.split("Proof from the files", 1)[1]
    assert "Campbell Biology (copy)" in section and "the file names the 8th edition, not the 9th asked" in section
    assert "confidence low" in section and Path(rec.files[0]).name not in section


def test_a_run_with_a_scan_says_no_text_could_be_read(tmp_path):
    rec, _ = run_saving(tmp_path, {"url": "https://www.pearson.com/scan.pdf", "edition": "9th"})
    [meta] = [read_front_matter(Path(f)) for f in rec.files]
    assert meta["proof"]["confidence"] == "low" and meta["proof"]["read_from"] == "none"
    assert "no text could be read from the file" in rec.report


def test_a_file_attached_later_gets_its_proof_too(tmp_path):
    rec = TaskRecord.create("Get Campbell Biology.", tor=False)
    s = Scout(rec, llm=FakeLLM([]), client_factory=Books().client, verify=False)
    assert s._save({"title": "Campbell Biology", "kind": "other", "source_url": "https://www.pearson.com/b"})["saved"]
    with Books().client() as c:
        d = web.download_file(c, "https://www.pearson.com/ninth.pdf", rec.downloads)
    s.downloads[d.path] = d
    out = s._save({"title": "Campbell Biology", "kind": "other", "source_url": "https://www.pearson.com/b",
                   "download_path": d.path, "edition": "9th"})
    assert out["file_attached"] and out["proof"]["confidence"] == "high"
    assert read_front_matter(Path(rec.files[0]))["proof"]["checks"] == {"title": "confirmed", "edition": "confirmed"}


def test_a_proof_that_cannot_be_made_never_blocks_the_save(tmp_path, monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("boom")
    monkeypatch.setattr(proof, "build", broken)
    rec, _ = run_saving(tmp_path, {"url": "https://www.pearson.com/ninth.pdf"})
    [md] = rec.files
    assert "proof" not in read_front_matter(Path(md)) and rec.status == "done"
    [res] = save_results(rec)
    assert res["saved"] and "could not be read for proof" in res["proof"]["error"]


def test_a_dropped_file_is_proved_as_a_person_s_drop(tmp_path):
    from test_phase1 import mock_client
    rec = TaskRecord.create("Get the book.", tor=False)
    rec.state["browser_url"] = "https://shop.example.org/book/9"
    rec.save()
    rec = Scout(rec, llm=FakeLLM([[call("hand_to_human", reason="Buy the book and drop it here.",
                                        expected_file={"kind": "pdf", "title": "Campbell Biology",
                                                       "identifier": f"ISBN {ISBN_9}", "edition": "9th"})]]),
                client_factory=mock_client).run()
    [h] = rec.handoffs
    (Path(h["drop"]) / "book.pdf").write_bytes(ninth())
    handoffs.check_task(rec)
    after = TaskRecord.load(rec.id)
    [md] = after.files
    p = read_front_matter(Path(md))["proof"]
    assert p["source_class"] == "person" and p["checks"] == {"title": "confirmed", "edition": "confirmed",
                                                               "isbn": "confirmed"}
    assert p["confidence"] == "high"                                   # the ISBN identifies the book


def test_the_proof_is_scrubbed_of_the_task_s_secrets(tmp_path):
    """A page that echoed a secret into the link's text: the proof keeps none of it (S3), its hash stays."""
    from scout import redact
    rec = TaskRecord.create("Get the book.", tor=False)
    redact.for_task(rec.dir).add("Hunter2-Secret!", "password")
    f = write(tmp_path, "b.pdf", ninth())
    md, _ = save_item(Item(title="Campbell Biology"), task_id=rec.id, file=f)
    p = proof.build(f, ASK_9, url="https://www.pearson.com/b.pdf", label="Campbell Biology Hunter2-Secret! 9e")
    assert record_proof(md, p, task_id=rec.id)
    text = md.read_text()
    assert "Hunter2-Secret!" not in text and read_front_matter(md)["proof"]["sha256"] == p["sha256"]
    assert read_front_matter(md)["proof"]["confidence"] == "high"


def test_f1s_published_hash_counts_as_a_published_match():
    # The orchestrator's link between F1 and F3 (2026-12-23): F1 keeps the hash that matched as
    # Download.published_hash; F3 reads it (a SHA-256 compared with the file's own again).
    from types import SimpleNamespace
    from scout import proof
    good = SimpleNamespace(sha256="ab" * 32, published_hash={"algorithm": "sha256", "value": "AB" * 32, "source": "x"})
    wrong = SimpleNamespace(sha256="ab" * 32, published_hash={"algorithm": "sha256", "value": "cd" * 32, "source": "x"})
    long = SimpleNamespace(sha256="ab" * 32, published_hash={"algorithm": "sha512", "value": "ef" * 64, "source": "x"})
    none = SimpleNamespace(sha256="ab" * 32, published_hash=None)
    assert proof.published_match(good) and proof.published_match(long)
    assert not proof.published_match(wrong) and not proof.published_match(none)
