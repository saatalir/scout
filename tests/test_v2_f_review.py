"""Offline regression cases for the F1, F2 and F4 review."""

from __future__ import annotations

import base64
import hashlib
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

from scout import agent, handoffs, library, redact, resilience, route_notes
from scout.task import TaskRecord
from scout.tools import fetch, locations
from test_phase1 import call
from test_v2_f2 import PDF, scout
from test_v2_stage2b import HANDOFF, TITLE, handed_over, make_pdf

URL = "https://resolver.example/file.csv"
FINAL = "https://publisher.example/sample.csv"
CSV = b"a,b\n" + b"1,2\n" * 5000
BAD = "sha-256=:" + base64.b64encode(hashlib.sha256(b"wrong").digest()).decode() + ":"


def part(data, start=0, total=None, **headers):
    return httpx.Response(206, stream=httpx.ByteStream(data), headers={
        "Content-Range": f"bytes {start}-{start + len(data) - 1}/{total or len(data)}",
        "Content-Type": "text/csv", **headers})


def get(handler, tmp_path):
    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as c:
        return fetch.fetch(c, URL, tmp_path, state_dir=tmp_path / "state")


@pytest.mark.parametrize("attach", [True, False])
def test_the_markdown_name_is_reserved_for_both_saves(tmp_path, attach):
    item = library.Item("Sample", source_url=URL)
    if attach:
        library.save_item(item, task_id="")
    f = tmp_path / (time.strftime("%Y%m%d") + "-sample.md")
    f.write_bytes(CSV)
    md, created = library.save_item(item, task_id="", file=f)
    assert created != attach
    meta = library.read_front_matter(md)
    assert (md.parent / meta["file"]).read_bytes() == CSV
    assert library.find_existing(url=URL)["sha256"] == library.sha256_file(f)


@pytest.mark.parametrize("change", ["no-validator", "same-timestamp", "lost-validator", "redirect"])
def test_equal_overlap_cannot_join_different_versions(tmp_path, monkeypatch, change):
    size = 10000
    monkeypatch.setattr(fetch, "CHUNK_BYTES", size)
    new = b"c,d\n" + CSV[4:-4] + b"5,6\n"
    first = True

    def serve(r):
        nonlocal first
        if r.url.path.endswith(".sha256"):
            return httpx.Response(404)
        if str(r.url) == URL and change == "redirect" and not first:
            return httpx.Response(302, headers={"Location": FINAL})
        if "range" not in r.headers:
            return httpx.Response(200, content=new, headers={"Content-Type": "text/csv"})
        start, end = map(int, r.headers["range"][6:].split("-"))
        body = CSV if first else new
        tag = change == "redirect" or (change == "lost-validator" and first)
        first = False
        headers = {"ETag": '"same"'} if tag else {}
        if change == "same-timestamp":
            headers["Last-Modified"] = "Fri, 25 Dec 2026 10:00:00 GMT"
        return part(body[start:end + 1], start, len(body), **headers)

    with monkeypatch.context() as m:
        m.setattr(fetch, "_part_size", lambda p, *a: None if p.have else size)
        assert get(serve, tmp_path).have == size
    result = get(serve, tmp_path)
    assert result.verified and Path(result.path).read_bytes() == new


@pytest.mark.parametrize("change", ["last-modified", "same-timestamp", "content-digest", "no-validator"])
def test_a_trailer_must_belong_to_the_same_file(tmp_path, change):
    cut = len(PDF) - 320

    def serve(r):
        if r.url.path.endswith(".sha256"):
            return httpx.Response(404)
        start = int(r.headers["range"][6:].split("-")[0])
        headers = {"Content-Type": "application/pdf"}
        if change != "no-validator":
            headers["Last-Modified"] = "new" if start and change == "last-modified" else "old"
        if change == "content-digest":
            headers["ETag"] = '"same"'
            if start:
                headers["Content-Digest"] = BAD
        return part(PDF[cut:] if start else PDF[:cut], start, len(PDF) if start else cut, **headers)

    result = get(serve, tmp_path)
    assert result.truncated and not result.verified


@pytest.mark.parametrize("whole", [False, True])
def test_check_the_digest_of_the_actual_response_or_its_final_sidecar(tmp_path, whole):
    def serve(r):
        if str(r.url) == URL:
            return httpx.Response(302, headers={"Location": FINAL})
        if str(r.url) == FINAL + ".sha256":
            return httpx.Response(200, text="0" * 64)
        if whole:
            headers = {} if "range" in r.headers else {"Content-Digest": BAD}
            return httpx.Response(200, content=CSV, headers={"Content-Type": "text/csv", **headers})
        return part(CSV)

    result = get(serve, tmp_path)
    assert not result.verified and not result.path
    assert ("Content-Digest" if whole else FINAL + ".sha256") in result.problems[0]


def test_partial_metadata_and_legacy_state_are_scrubbed(monkeypatch):
    secret = "secret123"
    url = f"https://{secret}.example/{secret}"
    rec = TaskRecord.create("download", tor=False)
    redact.attach(rec).add(secret)
    rec.state.update(refusing_hosts={secret + ".example": {"count": 2, "why": ["HTTP 403"]}},
                     downloads_in_progress={url: url})
    rec.save()
    assert secret not in (rec.dir / "task.json").read_text()
    assert locations.Refusals(TaskRecord.load(rec.id).state).skip(url)
    monkeypatch.setattr(fetch, "_part_size", lambda p, *a: None if p.have else 10000)
    folder = rec.scratch / fetch.STATE_FOLDER

    def serve(r):
        return part(CSV[:10000], 0, len(CSV), ETag=f'"{secret}"',
                    **{"Content-Disposition": f"attachment; filename={secret}.csv", "Last-Modified": secret})

    with httpx.Client(transport=httpx.MockTransport(serve)) as c:
        assert fetch.fetch(c, url, rec.downloads, state_dir=folder).have == 10000
    assert secret not in next(folder.glob("*.json")).read_text()
    assert fetch.Store(folder).load(url).etag == fetch.key_for(f'"{secret}"')


@pytest.mark.parametrize("status", [206, 403])
def test_the_responding_host_is_skipped_before_following_a_redirect(status):
    asked = []

    def serve(r):
        if str(r.url) == URL:
            return httpx.Response(302, headers={"Location": FINAL})
        if str(r.url) != FINAL:
            return httpx.Response(404)
        asked.append(str(r.url))
        if status == 403:
            return httpx.Response(403)
        return part(b"<!doctype html><html>login" + b"x" * 400, **{"Content-Type": "text/html"})

    s = scout(serve)
    with s.client_factory() as c:
        for _ in range(3):
            result = s.call(c, "download_file", {"url": URL, "expected_kind": "csv"})
    assert asked == [FINAL, FINAL]
    assert result["skipped"][0]["url"] == FINAL
    assert any(n.host == "publisher.example" for n in route_notes.learn(s.rec))


def test_a_slow_404_resumes_at_the_next_location(monkeypatch):
    now = [0]
    monkeypatch.setattr(agent, "Deadline", lambda budget: resilience.Deadline(budget, clock=lambda: now[0]))
    asked = []

    def serve(r):
        asked.append(r.url.host)
        if r.url.host == "arxiv.org":
            now[0] += 100
            return httpx.Response(404)
        return part(PDF, **{"Content-Type": "application/pdf"}) if str(r.url) == URL else httpx.Response(404)

    s = scout(serve, tool_seconds=5)
    args = {"url": URL, "arxiv": "1234.56789", "expected_kind": "pdf"}
    with s.client_factory() as c:
        result = s.call(c, "download_file", args)
        assert agent._partial_progress(result)
        s.rec.save()
        s.rec = TaskRecord.load(s.rec.id)
        assert s.call(c, "download_file", args)["verified"]
    assert asked.count("arxiv.org") == 1 and not s.rec.state["downloads_in_progress"]


def test_a_reconstructed_drop_replaces_old_attachment_provenance():
    rec = handed_over(**HANDOFF)
    h = rec.handoffs[0]
    md, _ = library.save_item(library.Item(TITLE, doi=HANDOFF["expected_file"]["identifier"],
                                           extra={"integrity": "old", "handoff": "previous"}), task_id=rec.id)
    folder = Path(h["drop"]) / handoffs.RECONSTRUCTED
    folder.mkdir()
    (folder / "fixed.pdf").write_bytes(make_pdf(TITLE))
    handoffs.check_task(rec)
    meta = library.read_front_matter(md)
    assert meta["integrity"] == handoffs.INTEGRITY_RECONSTRUCTED and meta["handoff"] == h["id"]


def test_a_crash_during_index_append_is_recovered_before_lookup():
    library.save_item(library.Item("Earlier"), task_id="")
    code = """
import os
from scout import library
def die(lib, entry):
    with open(lib / library.INDEX, "a") as out:
        out.write('{"path":')
    os._exit(17)
library._append_index = die
library.save_item(library.Item("Sample", source_url=%r), task_id="")
""" % URL
    assert subprocess.run([sys.executable, "-c", code]).returncode == 17
    assert library.find_existing(url=URL)["title"] == "Sample"
    assert not library.save_item(library.Item("Sample", source_url=URL), task_id="")[1]
    assert len(library.index_entries()) == 2


def test_a_save_locks_other_processes_and_keeps_unrelated_stages():
    lib = library.library_dir()
    other = lib / library.STAGING / "other"
    other.mkdir(parents=True)
    with library._locked(lib):
        code = """
import fcntl, sys
with open(sys.argv[1], "a") as f:
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit(17)
"""
        assert subprocess.run([sys.executable, "-c", code, lib / ".scout-lock"]).returncode == 17
    library.save_item(library.Item("Sample"), task_id="")
    assert other.is_dir()


def test_a_sidecar_returning_after_timeout_cannot_publish(monkeypatch):
    blocked, release, done = threading.Event(), threading.Event(), threading.Event()

    def serve(r):
        if r.url.path.endswith(".sha256"):
            blocked.set()
            assert release.wait(10)
            return httpx.Response(404)
        return part(CSV)

    s = scout(serve)
    call = s.call

    def watched(*args):
        try:
            return call(*args)
        finally:
            done.set()

    monkeypatch.setattr(s, "call", watched)
    with s.client_factory() as c:
        try:
            with pytest.raises(resilience.DeadlineExceeded):
                s._run_tool(0.5, c, "save_to_library", {"url": URL, "title": "Sample"})
            assert blocked.is_set()
        finally:
            release.set()
        assert done.wait(10)
    assert not library.index_entries() and not s.rec.files


def test_a_committed_save_returns_while_proof_is_still_running(monkeypatch):
    blocked, release, done = threading.Event(), threading.Event(), threading.Event()
    s = scout(lambda r: httpx.Response(404) if r.url.path.endswith(".sha256") else part(CSV))
    call = s.call

    def watched(*args):
        try:
            return call(*args)
        finally:
            done.set()

    def proof(*args):
        blocked.set()
        assert release.wait(10)
        return {}

    monkeypatch.setattr(s, "call", watched)
    monkeypatch.setattr(s, "_proof", proof)
    with s.client_factory() as c:
        try:
            result = s._run_tool(0.5, c, "save_to_library", {"url": URL, "title": "Sample"})
            assert blocked.is_set() and not done.is_set()
            assert result["saved"] and result["verified"] and result["sha256"] == library.find_existing(url=URL)["sha256"]
        finally:
            release.set()
        assert done.wait(10)


@pytest.mark.parametrize("published", [False, True])
def test_interrupted_attachment_recovers_at_the_markdown_replace(tmp_path, published):
    item = library.Item("Sample", source_url=URL)
    md, _ = library.save_item(item, task_id="")
    library.save_item(library.Item("Other"), task_id="")
    f = tmp_path / "sample.csv"
    f.write_bytes(CSV)
    code = """
import os, sys
from pathlib import Path
from scout import library
replace = os.replace
def interrupt(src, dst):
    if dst == Path(sys.argv[1]):
        os._exit(17)
    replace(src, dst)
os.replace = interrupt
library.save_item(library.Item("Sample", source_url=%r), task_id="", file=Path(sys.argv[2]))
""" % URL
    target = library.library_dir() / library.INDEX if published else md
    assert subprocess.run([sys.executable, "-c", code, target, f]).returncode == 17
    digest = library.sha256_file(f)
    found = library.find_existing(sha256=digest)
    if published:
        assert found == library.find_existing(url=URL) and found["file"] == f.name
        assert (md.parent / f.name).read_bytes() == CSV
        assert library.save_item(library.Item("Copy"), task_id="", file=f) == (md, False)
    else:
        assert found is None and not (md.parent / f.name).exists()
        assert not library.read_front_matter(md).get("file")
    assert len(library.index_entries()) == 2 and not (library.library_dir() / library.PENDING).exists()


@pytest.mark.parametrize("stop", [False, True])
def test_stalled_publication_reports_uncertainty_and_can_finish_later(monkeypatch, stop):
    blocked, release, done = threading.Event(), threading.Event(), threading.Event()
    s = scout(tool_seconds=10 if stop else 0.5)
    append, original = library._append_index, s.call

    def stall(*args):
        blocked.set()
        assert release.wait(5)
        append(*args)

    def watched(*args):
        try:
            return original(*args)
        finally:
            done.set()

    monkeypatch.setattr(library, "_append_index", stall)
    monkeypatch.setattr(s, "call", watched)
    monkeypatch.setattr(agent.stopping, "STOP_WAIT_SECONDS", 0.01)
    monkeypatch.setattr(s, "_stop_requested", lambda where: stop and blocked.is_set())
    try:
        s._handle_calls(None, [call("save_to_library", title="Sample", source_url=URL)])
        assert blocked.is_set() and not done.is_set()
        message = s.rec.messages[-1]["content"]
        assert '"publication": "unknown"' in message and '"saved"' not in message
        assert ("Stop requested" if stop else "deadline reached") in message
    finally:
        release.set()
        assert done.wait(10)
    assert library.find_existing(url=URL)["title"] == "Sample"


@pytest.mark.parametrize("local", [True, False])
def test_busy_library_does_not_block_target_settlement(monkeypatch, local):
    import fcntl
    from scout import targets

    monkeypatch.setattr(library, "LOCK_SECONDS", 0.02)
    with library._SAVE_LOCK if local else open(library.library_dir() / ".scout-lock", "a") as lock:
        if not local:
            fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(TimeoutError, match="Library busy"):
            library.index_entries()
        assert targets._library() == []
    assert library.index_entries() == []


def test_complete_timestamp_only_partial_is_restarted(tmp_path):
    store = fetch.Store(tmp_path)
    partial = fetch.Partial(URL, total=len(CSV), last_modified="old", final_key=fetch.key_for(URL), ranges="yes")
    store.write(partial, CSV)
    partial.have = len(CSV)
    store.save(partial)
    assert store.load(URL).have == 0
    partial.etag = fetch.key_for('"stable"')
    store.save(partial)
    assert store.load(URL).have == len(CSV)


def test_tor_loss_during_range_reads_propagates(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from scout.net import TorUnavailable

    def down(*args):
        raise TorUnavailable("tunnel closed")

    monkeypatch.setattr(fetch.web, "fetch_range", down)
    with pytest.raises(TorUnavailable):
        fetch.fetch(None, URL, tmp_path, state_dir=tmp_path / "parts")
    with pytest.raises(TorUnavailable):
        fetch._Call.more_after(SimpleNamespace(client=None, url=URL, p=SimpleNamespace(have=12)), "no trailer")
