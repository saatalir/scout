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
