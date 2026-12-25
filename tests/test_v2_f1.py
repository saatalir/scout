"""V2 F1: resumable downloads (scout/tools/fetch.py), against a local server on 127.0.0.1 (tests/file_server.py)."""

from __future__ import annotations

import base64
import hashlib
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

from file_server import FileServer, Served
from scout.resilience import RetryPolicy
from scout.tools import fetch, web
from test_phase1 import make_pdf

PDF = make_pdf("Seasonal Hydrogen Storage")


@pytest.fixture
def srv():
    s = FileServer()
    yield s
    s.close()


@pytest.fixture(autouse=True)
def quick_part_retry(monkeypatch):
    monkeypatch.setattr(fetch, "PART_RETRY", RetryPolicy(attempts=2, base=0, max_elapsed=30, sleep=lambda s: None))


def client() -> httpx.Client:
    return httpx.Client(timeout=30)


def big_body(n: int) -> bytes:
    """n bytes that differ from one 4 KiB block to the next, so a misplaced part shows in the hash."""
    block = bytes(range(256)) * 16
    out = bytearray()
    i = 0
    while len(out) < n:
        out += bytes([i & 255]) + block[1:]
        i += 1
    return bytes(out[:n])


def run(c, url, tmp_path, **kw):
    return fetch.fetch(c, url, tmp_path / "out", state_dir=tmp_path / "state", **kw)


def test_a_slow_100_mb_file_arrives_over_several_steps_each_part_checked(srv, tmp_path):
    body = big_body(100 * 1024 * 1024)
    url = srv.add("/big.bin", Served(body, bytes_per_second=60 * 1024 * 1024))
    calls, haves = 0, []
    with client() as c:
        while True:
            calls += 1
            assert calls < 400, "no progress"
            d = run(c, url, tmp_path, seconds=0.6)
            if isinstance(d, fetch.Unfinished):
                assert d.this_call > 0 and d.have > (haves[-1] if haves else 0)
                assert d.total == len(body)
                out = d.for_model()
                assert out["partial"] and "Call the same tool again" in out["next"]
                haves.append(d.have)
                continue
            break
    assert calls >= 3                                         # it took several steps
    assert d.verified and d.bytes == len(body) and d.sha256 == hashlib.sha256(body).hexdigest()
    assert Path(d.path).read_bytes() == body
    assert not list((tmp_path / "state").glob("*.part")) and not list((tmp_path / "state").glob("*.json"))
    ranges = [r["range"] for r in srv.asked("/big.bin")]
    assert all(r and r.startswith("bytes=") for r in ranges)  # only ranged requests: no whole-file GET
    # each call after the first asked for the kept tail again (the overlap check)
    starts = [int(r.split("=")[1].split("-")[0]) for r in ranges]
    for have in haves:
        assert have - fetch.OVERLAP_BYTES in starts


def test_a_kept_partial_survives_a_new_store_object(srv, tmp_path):
    """Across a resume of the task: what is kept is on disk, read by a new call with nothing in memory."""
    body = big_body(3 * 1024 * 1024)
    url = srv.add("/f.bin", Served(body, bytes_per_second=2 * 1024 * 1024))
    with client() as c:
        d = run(c, url, tmp_path, seconds=0.4)
        assert isinstance(d, fetch.Unfinished) and 0 < d.have < len(body)
        kept = fetch.Store(tmp_path / "state").load(url)
        assert kept.have == d.have and kept.etag == fetch.key_for('"v1"') and kept.total == len(body) and kept.ranges == "yes"
        srv.files["/f.bin"].bytes_per_second = None
        d2 = run(c, url, tmp_path)
    assert d2.verified and Path(d2.path).read_bytes() == body


def test_a_host_that_ignores_ranges_gets_one_whole_file_get(srv, tmp_path):
    url = srv.add("/a.pdf", Served(PDF, content_type="application/pdf", ranges="ignore"))
    with client() as c:
        d = run(c, url, tmp_path, expected_title="Seasonal Hydrogen Storage")
    assert d.verified and Path(d.path).read_bytes() == PDF
    asked = srv.asked("/a.pdf")
    assert asked[0]["range"] and [r["range"] for r in asked[1:]] == [None]    # the probe, then one whole GET


def test_a_host_that_ignores_ranges_and_is_too_slow_for_the_step_says_so(srv, tmp_path):
    body = big_body(4 * 1024 * 1024)
    url = srv.add("/slow.bin", Served(body, ranges="ignore", bytes_per_second=1024 * 1024))
    with client() as c:
        d = run(c, url, tmp_path, seconds=0.5)
    assert isinstance(d, web.Download) and not d.verified and d.path is None
    assert "did not arrive within the step's time limit" in d.problems[0] and "allows no resuming" in d.problems[0]


def test_a_host_that_serves_the_wrong_range_is_refused_for_ranges_and_fetched_whole(srv, tmp_path):
    url = srv.add("/w.pdf", Served(PDF, content_type="application/pdf", ranges="wrong"))
    with client() as c:
        d = run(c, url, tmp_path)
    assert d.verified and Path(d.path).read_bytes() == PDF
    assert [r["range"] is None for r in srv.asked("/w.pdf")] == [False, True]


def test_a_changed_validator_starts_again_from_zero(srv, tmp_path):
    old, new = big_body(2 * 1024 * 1024), big_body(2 * 1024 * 1024)[::-1]
    state = {"etag": '"v1"', "body": old}
    url = srv.add("/c.bin", Served(lambda: state["body"], etag=lambda: state["etag"], bytes_per_second=2 * 1024 * 1024))
    with client() as c:
        d = run(c, url, tmp_path, seconds=0.4)
        assert isinstance(d, fetch.Unfinished) and d.have > 0
        state.update(etag='"v2"', body=new)                   # the file changes on the host
        srv.files["/c.bin"].bytes_per_second = None
        d2 = run(c, url, tmp_path)
    assert d2.verified and Path(d2.path).read_bytes() == new
    assert srv.asked("/c.bin")[-1]["range"].startswith("bytes=0-")


def test_changed_bytes_under_the_same_validator_are_caught_by_the_overlap(srv, tmp_path):
    old = big_body(2 * 1024 * 1024)
    new = b"\xff" * len(old)
    state = {"body": old}
    url = srv.add("/o.bin", Served(lambda: state["body"], etag=None, bytes_per_second=2 * 1024 * 1024))
    with client() as c:
        d = run(c, url, tmp_path, seconds=0.4)
        assert isinstance(d, fetch.Unfinished)
        state["body"] = new
        srv.files["/o.bin"].bytes_per_second = None
        d2 = run(c, url, tmp_path)
    assert d2.verified and Path(d2.path).read_bytes() == new


def test_a_published_hash_that_does_not_match_refuses_the_file(srv, tmp_path):
    wrong = base64.b64encode(hashlib.sha256(b"something else").digest()).decode()
    url = srv.add("/h.pdf", Served(PDF, content_type="application/pdf", headers={"Repr-Digest": f"sha-256=:{wrong}:"}))
    with client() as c:
        d = run(c, url, tmp_path)
    assert not d.verified and d.path is None and "does not match the sha256 published by the Repr-Digest header" \
        in d.problems[0]
    assert not list((tmp_path / "out").glob("*")) if (tmp_path / "out").exists() else True


def test_a_matching_published_hash_is_recorded(srv, tmp_path):
    good = base64.b64encode(hashlib.sha256(PDF).digest()).decode()
    url = srv.add("/g.pdf", Served(PDF, content_type="application/pdf", headers={"Digest": f"SHA-256={good}"}))
    with client() as c:
        d = run(c, url, tmp_path)
    assert d.verified and d.published_hash == {"algorithm": "sha256", "value": hashlib.sha256(PDF).hexdigest(),
                                               "source": "the Digest header"}
    assert d.for_model()["published_hash"]["source"] == "the Digest header"


def test_a_sha256_file_beside_the_file_is_checked(srv, tmp_path):
    url = srv.add("/s.pdf", Served(PDF, content_type="application/pdf"))
    srv.add("/s.pdf.sha256", Served(f"{'0' * 64}  s.pdf\n".encode(), content_type="text/plain"))
    with client() as c:
        d = run(c, url, tmp_path)
    assert not d.verified and "published by " + srv.url + "/s.pdf.sha256" in d.problems[0]
    srv.add("/s.pdf.sha256", Served(f"{hashlib.sha256(PDF).hexdigest()}  s.pdf\n".encode(), content_type="text/plain"))
    with client() as c:
        d = run(c, url, tmp_path)
    assert d.verified and d.published_hash["source"].endswith("/s.pdf.sha256")


def test_a_given_hash_must_match_and_a_malformed_one_is_refused(srv, tmp_path):
    url = srv.add("/x.pdf", Served(PDF, content_type="application/pdf"))
    with client() as c:
        bad = run(c, url, tmp_path, sha256="ab" * 32)
        good = run(c, url, tmp_path, sha256="SHA256:" + hashlib.sha256(PDF).hexdigest().upper())
        with pytest.raises(ValueError, match="64 hexadecimal"):
            run(c, url, tmp_path, sha256="xyz")
    assert not bad.verified and "the hash given with the link" in bad.problems[0]
    assert good.verified and good.published_hash["source"] == "the hash given with the link"
    assert len(srv.asked("/x.pdf.sha256")) == 0              # a hash was given: the costly source is not asked


def test_a_refusing_host_is_given_up_with_its_status(srv, tmp_path):
    url = srv.add("/no.pdf", Served(PDF, status=403))
    with client() as c:
        d = run(c, url, tmp_path)
    assert not d.verified and d.http_status == 403 and "HTTP 403" in d.problems[0]


def test_a_part_cut_short_is_tried_once_more_and_the_kept_bytes_stay(srv, tmp_path, monkeypatch):
    body = big_body(3 * 1024 * 1024)
    url = srv.add("/cut.bin", Served(body))
    real = web.fetch_range
    cuts = {"n": 0}

    def flaky(c, u, start, end, total=None):
        if start > 0 and cuts["n"] < 3:
            cuts["n"] += 1
            return web.RangePart("refused", start, status=206, problem="cut off after 10 of 100 bytes", cut_off=True)
        return real(c, u, start, end, total)
    monkeypatch.setattr(web, "fetch_range", flaky)
    monkeypatch.setattr(fetch, "CHUNK_BYTES", 1024 * 1024)
    with client() as c:
        d = run(c, url, tmp_path)               # the second part is cut twice (the retry too): kept, call again
        assert isinstance(d, fetch.Unfinished) and d.have == 1024 * 1024 and "cut off" in d.why
        d2 = run(c, url, tmp_path)              # cut once more, then the retry goes through
    assert d2.verified and Path(d2.path).read_bytes() == body


def test_two_calls_on_one_download_never_write_at_once(srv, tmp_path, monkeypatch):
    url = srv.add("/l.bin", Served(big_body(300_000)))
    monkeypatch.setattr(fetch, "LOCK_SECONDS", 0.2)
    store = fetch.Store(tmp_path / "state")
    with store.lock(url) as held:
        assert held
        with client() as c:
            d = run(c, url, tmp_path)
    assert not d.verified and "still writing" in d.problems[0]


def test_the_hash_source_table_is_well_formed():
    names = [s.name for s in fetch.HASH_SOURCES]
    assert names == ["given", "header", "sidecar"] and len(set(names)) == len(names)
    assert all(s.meaning and callable(s.find) for s in fetch.HASH_SOURCES)
    assert [s.name for s in fetch.HASH_SOURCES if s.costly] == ["sidecar"]


def test_digest_headers_are_read_by_their_rules():
    h = hashlib.sha256(b"x").digest()
    b64 = base64.b64encode(h).decode()
    assert fetch.header_digests({"digest": f"SHA-256={b64}, MD5=abc"}, whole=False)[0]["value"] == h.hex()
    assert fetch.header_digests({"content-digest": f"sha-256=:{b64}:"}, whole=False) == []   # a part's own digest
    assert fetch.header_digests({"content-digest": f"sha-256=:{b64}:"}, whole=True)[0]["value"] == h.hex()
    assert fetch.header_digests({"digest": "md5=" + b64}, whole=True) == []                  # proves nothing


# -- `python -m scout fetch` -----------------------------------------------------------------------------------

def test_scout_fetch_is_the_same_code_and_tor_goes_through_http_client_true(srv, tmp_path, monkeypatch, capsys):
    from scout import cli
    import scout.net
    url = srv.add("/cli.pdf", Served(PDF, content_type="application/pdf"))
    asked = []

    @contextmanager
    def fake_http_client(tor, **kw):
        asked.append(tor)
        with httpx.Client(timeout=30) as c:     # the test's stand-in for the Tor route: still the local server
            yield c
    monkeypatch.setattr(scout.net, "http_client", fake_http_client)
    out = tmp_path / "got"
    code = cli.main(["fetch", url, "--tor", "--out", str(out), "--sha256", hashlib.sha256(PDF).hexdigest()])
    printed = capsys.readouterr().out
    # V2 N1: http_client gets the routes (tor alone; --no-tor: direct alone)
    assert code == 0 and asked == [["tor"]] and printed.startswith("OK ") and "the hash given with the link" in printed
    assert (out / "cli.pdf").read_bytes() == PDF
    code = cli.main(["fetch", url, "--no-tor", "--out", str(out), "--sha256", "00" * 32])
    assert code == 1 and asked == [["tor"], ["direct"]] and capsys.readouterr().out.startswith("FAIL ")
