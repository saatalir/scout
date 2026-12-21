"""Version 2, Stage 1 (docs/V2.md §4), second group: Q5 the download gate, Q6 the report check against files,
Q7 sub-task payloads, Q8 denial hints. Offline: a local HTTP server on 127.0.0.1 and a scripted model."""

from __future__ import annotations

import http.server
import re
import threading
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

from scout.tools import web
from test_phase1 import make_pdf


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("SCOUT_LIBRARY_DIR", str(tmp_path / "library"))
    monkeypatch.setenv("SCOUT_TASKS_DIR", str(tmp_path / "tasks"))


# -- Q5: the download gate -----------------------------------------------------------------------------------

PDF = make_pdf("Seasonal Hydrogen Storage")
CUT_PDF = PDF[:PDF.index(b"trailer")]                        # cut off before its trailer and %%EOF
ERROR_TEXT = b"Error 404: the file you asked for is not here. " * 8
ERROR_HTML = b"<!doctype html><html><head><title>Not found</title></head><body>" + b"x" * 300 + b"</body></html>"
FILE = bytes(range(256)) * 4                                 # 1024 bytes for ranged requests


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):                               # quiet
        pass

    def send(self, status: int, body: bytes, headers: dict | None = None, length: int | None = None) -> None:
        self.send_response(status)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body) if length is None else length))
        if length is not None:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()
        if length is not None:
            self.close_connection = True

    def do_GET(self):  # noqa: N802
        p, rng = self.path, self.headers.get("Range")
        routes = {
            "/html.pdf": (200, ERROR_HTML, {"Content-Type": "text/html"}),
            "/text.pdf": (200, ERROR_TEXT, {"Content-Type": "text/plain"}),
            "/error": (200, ERROR_TEXT, {"Content-Type": "application/pdf"}),
            "/error-disposition": (200, ERROR_TEXT, {"Content-Disposition": 'attachment; filename="paper.pdf"'}),
            "/stub.pdf": (200, b"%PDF-1.4\n%%EOF\n", {"Content-Type": "application/pdf"}),
            "/cut.pdf": (200, CUT_PDF, {"Content-Type": "application/pdf"}),
            "/good.pdf": (200, PDF, {"Content-Type": "application/pdf"}),
            "/octet": (200, ERROR_TEXT, {"Content-Type": "application/octet-stream"}),
            "/zip-as-text.zip": (200, ERROR_TEXT, {"Content-Type": "application/zip"}),
            "/part": (206, FILE[:100], {"Content-Range": "bytes 0-99/1024"}),
        }
        if p in routes:
            status, body, headers = routes[p]
            return self.send(status, body, headers)
        if p == "/short":                                    # announces 2000 bytes, sends 500, closes
            return self.send(200, FILE[:500], {"Content-Type": "application/octet-stream"}, length=2000)
        m = re.fullmatch(r"bytes=(\d+)-(\d+)", rng or "")
        if p == "/file":                                     # a correct ranged server
            if not m:
                return self.send(200, FILE)
            s, e = int(m.group(1)), min(int(m.group(2)), len(FILE) - 1)
            return self.send(206, FILE[s:e + 1], {"Content-Range": f"bytes {s}-{e}/{len(FILE)}"})
        if p == "/ignores-ranges":
            return self.send(200, FILE)
        if p == "/wrong-range":
            return self.send(206, FILE[5:15], {"Content-Range": "bytes 5-14/1024"})
        if p == "/star-total":
            return self.send(206, FILE[:10], {"Content-Range": "bytes 0-9/*"})
        if p == "/other-unit":
            return self.send(206, FILE[:10], {"Content-Range": "items 0-9/1024"})
        if p == "/wrong-length":
            return self.send(206, FILE[:5], {"Content-Range": "bytes 0-9/1024"})
        if p == "/wrong-end":
            return self.send(206, FILE[:20], {"Content-Range": "bytes 0-19/1024"})
        self.send(404, b"not found")


@pytest.fixture(scope="module")
def server():
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


@contextmanager
def local_client(tor: bool = False):
    with httpx.Client(timeout=10) as c:
        yield c


def fetch(server, path, tmp_path, **kw):
    with local_client() as c:
        return web.download_file(c, server + path, tmp_path / "dl", **kw)


@pytest.mark.parametrize("path, claim, body", [
    ("/html.pdf", "the name 'html.pdf' says PDF", "an HTML page"),
    ("/text.pdf", "the name 'text.pdf' says PDF", "plain text"),
    ("/error", "the Content-Type (application/pdf) says PDF", "plain text"),
    ("/error-disposition", "the name 'paper.pdf' says PDF", "plain text"),
    ("/zip-as-text.zip", "the Content-Type (application/zip) says ZIP archive", "plain text"),
])
def test_an_error_body_under_a_file_type_is_refused(server, tmp_path, path, claim, body):
    d = fetch(server, path, tmp_path)
    assert not d.verified
    assert any(claim in p and body in p for p in d.problems), d.problems


def test_the_expected_kind_is_a_claim_too(server, tmp_path):
    d = fetch(server, "/octet", tmp_path, expected_kind="pdf")
    assert not d.verified and any("the expected kind (pdf) says PDF, but the body is plain text" in p
                                  for p in d.problems)


def test_octet_stream_claims_nothing(server, tmp_path):
    d = fetch(server, "/octet", tmp_path)
    assert d.verified and d.kind == "text", d.problems


def test_a_tiny_stub_is_refused(server, tmp_path):
    d = fetch(server, "/stub.pdf", tmp_path)
    assert not d.verified and any("too small" in p for p in d.problems)


def test_a_pdf_cut_off_before_its_trailer_is_refused_before_pypdf(server, tmp_path, monkeypatch):
    import pypdf
    monkeypatch.setattr(pypdf, "PdfReader", lambda *a, **k: pytest.fail("pypdf was asked"))
    d = fetch(server, "/cut.pdf", tmp_path)
    assert not d.verified and any("cut off or not a PDF: no %%EOF in its last 1024 bytes" in p for p in d.problems)


def test_a_good_pdf_passes(server, tmp_path):
    d = fetch(server, "/good.pdf", tmp_path, expected_title="Seasonal Hydrogen Storage")
    assert d.verified and d.kind == "pdf" and d.pdf_pages == 1 and Path(d.path).read_bytes() == PDF


def test_a_body_shorter_than_its_content_length_is_refused_and_not_kept(server, tmp_path):
    d = fetch(server, "/short", tmp_path)
    assert not d.verified and d.cut_off and d.path is None
    assert "cut off" in d.problems[0] and "2000" in d.problems[0]
    assert not list((tmp_path / "dl").iterdir())


def test_a_size_that_differs_from_content_length_is_refused_with_both_numbers(tmp_path):
    def handler(request):
        return httpx.Response(200, content=PDF, headers={"content-type": "application/pdf",
                                                         "content-length": str(len(PDF) + 50)})
    with httpx.Client(transport=httpx.MockTransport(handler)) as c:
        d = web.download_file(c, "https://files.example/a.pdf", tmp_path)
    assert not d.verified and str(len(PDF)) in d.problems[0] and str(len(PDF) + 50) in d.problems[0]


def test_a_206_to_a_whole_file_request_is_refused(server, tmp_path):
    d = fetch(server, "/part", tmp_path)
    assert not d.verified and "206" in d.problems[0] and "bytes 0-99/1024" in d.problems[0] and d.path is None


def test_scout_reports_a_cut_off_download_and_keeps_no_file(server, monkeypatch):
    from scout.agent import Scout
    from scout.resilience import RetryPolicy
    from scout.task import TaskRecord
    from test_phase1 import FakeLLM
    tries = []
    real = web.download_file

    def counting(*a, **k):
        tries.append(1)
        return real(*a, **k)
    monkeypatch.setattr(web, "download_file", counting)
    monkeypatch.setattr("scout.agent.RetryPolicy", lambda **k: RetryPolicy(**{**k, "sleep": lambda s: None}))
    rec = TaskRecord.create("get the file", tor=False)
    s = Scout(rec, llm=FakeLLM([]), client_factory=local_client)
    with local_client() as c:
        out = s._download(c, {"url": server + "/short"})
    assert out["verified"] is False and "cut off" in out["tried"][0]["problem"]
    assert len(tries) == 2                                  # tried once more, through the retry policy
    assert not list(rec.downloads.iterdir())


def test_every_way_a_file_arrives_passes_the_claim_checks(tmp_path):
    # the browser and the desktop call verify_bytes with the file's names: a text body named .pdf is refused
    d = web.verify_bytes(ERROR_TEXT, "blob:https://files.example/123", "", "report.pdf.txt", tmp_path,
                         names=["report.pdf"])
    assert not d.verified and any("the name 'report.pdf' says PDF" in p for p in d.problems)
    ok = web.verify_bytes(PDF, "desktop:scout-1/report.pdf", "", "report.pdf", tmp_path, names=["report.pdf"],
                          expected_kind="any")
    assert ok.verified


def test_a_new_file_type_is_one_entry(monkeypatch, tmp_path):
    monkeypatch.setitem(web.SIGNATURES, "png", web.Signature("PNG image", (b"\x89PNG\r\n\x1a\n",),
                                                             trailer=b"IEND", trailer_window=12))
    monkeypatch.setitem(web.EXTENSION_KINDS, ".png", "png")
    assert not web.verify_bytes(ERROR_TEXT, "https://x.example/a.png", "", "a.png", tmp_path).verified
    cut = web.verify_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 300, "https://x.example/a.png", "", "a.png", tmp_path)
    assert cut.kind == "png" and any("cut off or not a PNG image" in p for p in cut.problems)


# ranged requests: the primitive F1 builds on

def ranged(server, path, start, end, total=None):
    with local_client() as c:
        return web.fetch_range(c, server + path, start, end, total)


def test_a_correct_range_passes(server):
    part = ranged(server, "/file", 100, 199, total=1024)
    assert part.outcome == "ok" and part.data == FILE[100:200] and (part.end, part.total) == (199, 1024)


def test_a_range_past_the_end_ends_at_the_last_byte(server):
    part = ranged(server, "/file", 1000, 2047)
    assert part.outcome == "ok" and part.end == 1023 and part.data == FILE[1000:]


@pytest.mark.parametrize("path, header", [
    ("/wrong-range", "bytes 5-14/1024"),
    ("/star-total", "bytes 0-9/*"),
    ("/other-unit", "items 0-9/1024"),
    ("/wrong-length", "bytes 0-9/1024"),
    ("/wrong-end", "bytes 0-19/1024"),
])
def test_a_wrong_range_answer_is_refused_with_the_header(server, path, header):
    part = ranged(server, path, 0, 9)
    assert part.outcome == "refused" and header in part.problem and not part.data


def test_a_total_that_differs_from_the_known_one_is_refused(server):
    part = ranged(server, "/file", 0, 9, total=2048)
    assert part.outcome == "refused" and "not the 2048 already known" in part.problem


def test_a_host_that_ignores_ranges_is_its_own_outcome(server):
    part = ranged(server, "/ignores-ranges", 0, 9)
    assert part.outcome == "whole" and part.status == 200 and not part.data
