"""The inventory reads the real filing format offline. Every test owns a temporary inbox."""

from __future__ import annotations

import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
import yaml

from scout import cli, library
from scout.handoffs import INTEGRITY_RECONSTRUCTED
from scout.manifest import library_manifest

SECRET = "private-marker-123"


def _file_item(tmp_path, *, reconstructed=False):
    file = tmp_path / f"{SECRET}.pdf"
    file.write_bytes(b"sample attachment")
    extra = {"integrity": INTEGRITY_RECONSTRUCTED} if reconstructed else {}
    md, _ = library.save_item(library.Item(SECRET, kind="paper", extra=extra),
                              file=file, task_id=SECRET, body=SECRET)
    return md, md.parent / file.name


def _rewrite(md, **fields):
    inbox = md.parent.parent
    entry = json.loads((inbox / library.INDEX).read_text())
    (inbox / library.INDEX).write_text(json.dumps({**entry, **fields}) + "\n")
    md.write_text("---\n" + yaml.safe_dump({**library.read_front_matter(md), **fields}) + "---\n")


def test_metadata_then_attachment_keeps_original_task_and_id(tmp_path):
    item = library.Item(SECRET, authors=[SECRET], source_url=f"https://example.org/?token={SECRET}",
                        doi=f"10.1234/{SECRET}", kind="dataset", extra={"notes": SECRET})
    md, _ = library.save_item(item, task_id=SECRET, body=SECRET)
    first = library_manifest()
    assert first["version"] == 1 and not first["issues"]
    [row] = first["items"]
    assert row["status"] == "metadata_only" and row["attachment"] is None
    assert row["kind"] == "dataset" and row["route"] == "document"
    assert row["id"] == hashlib.sha256(f"{md.parent.name}/{md.name}".encode()).hexdigest()
    file = tmp_path / (SECRET + ".csv")
    file.write_bytes(b"column\nvalue\n")
    assert library.save_item(item, task_id="other", file=file) == (md, False)
    library.save_item(library.Item("second"), task_id="other")
    second = library_manifest(md.parent.parent, task_id=SECRET)
    [updated] = second["items"]
    assert updated["id"] == row["id"] and updated["status"] == "attachment"
    assert updated["attachment"] == {"sha256": library.sha256_file(file), "proof": None, "reconstructed": False}
    assert [r["line"] for r in library_manifest(task_id="other")["items"]] == [2]
    assert SECRET not in json.dumps([first, second])


def test_legacy_pdf_label_does_not_imply_a_paper_or_an_attachment():
    md, _ = library.save_item(library.Item("Legacy reference", kind="pdf"), task_id="previous")
    report = library_manifest()
    assert not report["issues"]
    [item] = report["items"]
    assert item["kind"] == "other" and item["status"] == "metadata_only" and item["attachment"] is None
    assert library.read_front_matter(md)["kind"] == "pdf"


def test_cli_redacts_reconstructed_and_hash_bound_proof_details(tmp_path, capsys):
    md, file = _file_item(tmp_path, reconstructed=True)
    assert library.record_proof(md, {"sha256": library.sha256_file(file), "confidence": "low",
                                     "checks": {"title": "disagrees"}, "flags": [SECRET],
                                     "confidence_why": SECRET, "asked": {"title": SECRET}})
    assert cli.main(["library", "manifest", "--json", "--task", SECRET]) == 0
    captured = capsys.readouterr()
    assert not captured.err and SECRET not in captured.out and str(tmp_path) not in captured.out
    assert "verified" not in captured.out
    result = json.loads(captured.out)
    assert result == library_manifest()
    [row] = result["items"]
    assert row["attachment"]["reconstructed"] is True
    assert row["attachment"]["proof"] == {"confidence": "low", "checks": {"title": "disagrees"}, "flagged": True}


def test_read_only_even_without_an_inbox_or_with_writer_recovery_pending(capsys):
    root = library.library_path()
    assert cli.main(["library", "manifest", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["issues"][0]["line"] is None
    assert not root.exists()
    library.save_item(library.Item("example"), task_id="a")
    (root / ".scout-lock").unlink()
    assert len(library_manifest()["items"]) == 1
    assert not (root / library.LOCK).exists()
    (root / library.PENDING).write_text("interrupted")
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    assert library_manifest()["issues"] == [{"line": None, "reason": "pending_write"}]
    assert before == {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_scan_never_includes_a_rolled_back_append(monkeypatch):
    from scout import manifest
    library.save_item(library.Item("original"), task_id="a")
    start, flushed, release = Event(), Event(), Event()
    original_item, fsync = manifest._item, os.fsync
    index = (library.library_path() / library.INDEX).stat()

    def fail_index(fd):
        if not os.path.samestat(index, os.fstat(fd)):
            return fsync(fd)
        flushed.set()
        assert release.wait(5)
        raise OSError("failed after flush")

    with ThreadPoolExecutor(max_workers=1) as pool:
        def during_scan(root, entry, line):
            if line == 1:
                # The writer must be able to start during attachment inspection.
                start.set()
                assert flushed.wait(5)
            return original_item(root, entry, line)

        def append():
            assert start.wait(5)
            library.save_item(library.Item("uncommitted"), task_id="b")

        monkeypatch.setattr(os, "fsync", fail_index)
        monkeypatch.setattr(manifest, "_item", during_scan)
        writer = pool.submit(append)
        try:
            result = library_manifest()
            assert [r["line"] for r in result["items"]] == [1] and not result["issues"]
            busy = library_manifest()
            assert busy["items"] == [] and busy["issues"] == [{"line": None, "reason": "pending_write"}]
        finally:
            release.set()
        with pytest.raises(OSError, match="failed after flush"):
            writer.result()
    monkeypatch.setattr(manifest, "_item", original_item)
    assert library_manifest() == result


@pytest.mark.parametrize("changes", [
    {"flags": False}, {"flags": [""]}, {"flags": [123]}, {"checks": {}},
    {"checks": {"title": "unstated"}}, {"checks": {"title": "confirmed"}, "source_class": "web"},
    {"confidence": "medium", "checks": {"title": "disagrees"}},
])
def test_inconsistent_proof_is_never_exported_as_reliable(tmp_path, changes):
    md, file = _file_item(tmp_path)
    data = {"sha256": library.sha256_file(file), "confidence": "high", "checks": {"doi": "confirmed"}}
    assert library.record_proof(md, data)
    assert library_manifest()["items"][0]["attachment"]["proof"]["confidence"] == "high"
    assert library.record_proof(md, {**data, **changes})
    result = library_manifest()
    assert result["items"] == [] and result["issues"] == [{"line": 1, "reason": "invalid_proof"}]


@pytest.mark.parametrize("target", ["root", "index", "folder", "markdown", "attachment"])
def test_never_follows_a_symlink_even_to_an_unchanged_file(tmp_path, target):
    md, file = _file_item(tmp_path)
    root = md.parent.parent
    path = {"root": root, "index": root / library.INDEX, "folder": md.parent,
            "markdown": md, "attachment": file}[target]
    moved = path.rename(tmp_path / "moved")
    path.symlink_to(moved)
    result = library_manifest()
    assert not result["items"] and len(result["issues"]) == 1
    assert SECRET not in json.dumps(result)


@pytest.mark.parametrize("problem", ["missing", "corrupt", "mismatch", "bad_hash", "no_hash", "absolute",
                                    "traversal", "fifo", "broken_header", "bad_proof", "stale_proof", "unsafe_kind"])
def test_bad_attachment_or_metadata_never_falls_back_to_metadata_only(tmp_path, problem):
    md, file = _file_item(tmp_path)
    if problem == "missing":
        file.unlink()
    elif problem == "corrupt":
        file.write_bytes(b"changed")
    elif problem == "mismatch":
        md.write_text(md.read_text().replace(library.sha256_file(file), "a" * 64))
    elif problem == "bad_hash":
        _rewrite(md, sha256="x" * 64)
    elif problem == "no_hash":
        _rewrite(md, sha256=None)
    elif problem == "absolute":
        _rewrite(md, file=str(file))
    elif problem == "traversal":
        _rewrite(md, file=f"../{md.parent.name}/{file.name}")
    elif problem == "fifo":
        file.unlink()
        os.mkfifo(file)
    elif problem == "broken_header":
        md.write_text("---\n[\n---\n")
    elif problem == "bad_proof":
        _rewrite(md, proof={"sha256": library.sha256_file(file), "confidence": SECRET})
    elif problem == "stale_proof":
        _rewrite(md, proof={"sha256": "a" * 64, "confidence": "high"})
    elif problem == "unsafe_kind":
        _rewrite(md, kind=SECRET)
    result = library_manifest()
    assert not result["items"] and len(result["issues"]) == 1
    assert result["issues"][0]["line"] == 1 and SECRET not in json.dumps(result)


def test_invalid_index_lines_do_not_hide_good_neighbors(tmp_path, capsys):
    md, _ = _file_item(tmp_path)
    index = md.parent.parent / library.INDEX
    library.save_item(library.Item("neighbor"), task_id="other")
    first, last = index.read_bytes().splitlines(keepends=True)
    row = json.loads(first)
    index.write_bytes(first)
    with index.open("ab") as stream:
        stream.write(b"\xff\n{\n[]\n")
        for path in (str(md), "../" + row["path"], row["path"].replace("/", "\\")):
            stream.write(json.dumps({**row, "path": path}).encode() + b"\n")
        stream.write(json.dumps({**row, "path": "20000101-missing/20000101-missing.md"}).encode() + b"\n")
        stream.write(last)
    assert cli.main(["library", "manifest", "--json"]) == 1
    captured = capsys.readouterr()
    assert not captured.err and SECRET not in captured.out and str(tmp_path) not in captured.out
    result = json.loads(captured.out)
    assert [r["line"] for r in result["items"]] == [1, 9]
    assert [e["line"] for e in result["issues"]] == list(range(2, 9))


@pytest.mark.parametrize("tag", ["!!int ''", "!!timestamp bad", "!!bool maybe"])
def test_corrupt_explicit_yaml_tag_is_an_issue(tmp_path, tag):
    md, _ = _file_item(tmp_path)
    md.write_text(f"---\nfield: {tag}\n---\n")
    assert library_manifest()["issues"] == [{"line": 1, "reason": "invalid_metadata"}]


def test_ambiguous_index_and_metadata_are_reported(tmp_path):
    md, _ = _file_item(tmp_path, reconstructed=True)
    index = md.parent.parent / library.INDEX
    line = index.read_bytes()
    index.write_bytes(line + line + b'{"task_id": "a", "task_id": "b"}\n')
    assert [i["reason"] for i in library_manifest()["issues"]] == ["duplicate_item", "duplicate_key"]
    index.write_bytes(line)
    md.write_text(md.read_text().replace("\n---\n", "\nintegrity: null\n---\n"))
    assert library_manifest()["issues"] == [{"line": 1, "reason": "duplicate_key"}]
