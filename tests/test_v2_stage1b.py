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


# -- Q6: the report check against files ------------------------------------------------------------------------

from scout.agent import Scout                                     # noqa: E402
from scout.library import Item, save_item                         # noqa: E402
from scout.resilience import RetryPolicy                          # noqa: E402
from scout.task import TaskRecord                                 # noqa: E402
from test_phase1 import call, handler                             # noqa: E402
from test_verify import Fake                                      # noqa: E402

from scout import filecheck                                       # noqa: E402


def mock(tor=False):
    return httpx.Client(transport=httpx.MockTransport(handler))


def library_item(tmp_path, title, doi, *, pdf_text=None, notes="", task_id="earlier-task"):
    f = None
    if pdf_text is not None:
        f = tmp_path / f"{doi.replace('/', '_')}.pdf"
        f.write_bytes(make_pdf(pdf_text))
    md, _ = save_item(Item(title=title, doi=doi, kind="paper"), task_id=task_id, body=notes, file=f)
    return md


def run_with(planner, extractor, files=(), **kw):
    llm = Fake(planner, extractor)
    rec = TaskRecord.create("Get the textbook.", tor=False)
    rec.files = [str(f) for f in files]
    rec.save()
    rec = Scout(rec, llm=llm, client_factory=mock, model_policy=RetryPolicy(attempts=2, base=0, sleep=lambda s: None),
                **kw).run()
    return rec, llm


def items(*entries):
    return {"items": [dict(zip(("title", "id", "file", "edition"), e)) for e in entries]}


def sent_back(rec) -> str:
    return "\n".join(m["content"] for m in rec.messages if m["role"] == "tool" and "Verification" in m["content"])


def test_a_report_claiming_a_file_that_is_not_there_fails(tmp_path):
    md = library_item(tmp_path, "Campbell Biology", "10.1/bio", task_id="x")        # saved without a file
    rec, llm = run_with([[call("finish", report="[done] Downloaded the PDF of Campbell Biology (10.1/bio).")],
                         [call("finish", report="[partial] Saved Campbell Biology (10.1/bio), metadata only.")]],
                        [{"claims": []}, items(("Campbell Biology", "10.1/bio", True, ""))], files=[md])
    assert rec.status == "done" and "metadata only" in rec.report
    assert "has no file" in sent_back(rec) and "Do not start new searches" in sent_back(rec)
    saved = rec.state["verification"]["saved_claims"]
    assert saved["checked"] == 1 and "has no file" in saved["failed"][0]
    assert len(llm.extractor_prompts) == 2                    # once per task: the corrected report is not re-checked


def test_a_saved_claim_with_no_item_anywhere_fails(tmp_path):
    rec, _ = run_with([[call("finish", report="[done] Saved Molecular Biology of the Cell (10.1/cell) as a PDF.")],
                       [call("finish", report="[not done] Nothing was saved.")]],
                      [items(("Molecular Biology of the Cell", "10.1/cell", True, ""))])
    assert "no item of this task or of the library matches it" in sent_back(rec)


def test_an_edition_the_files_text_contradicts_fails(tmp_path):
    # the agent's own notes say 9th edition; the file says eighth: only the file counts
    md = library_item(tmp_path, "Campbell Biology", "10.1/bio", pdf_text="Campbell Biology Eighth Edition Pearson",
                      notes="This is the 9th edition.")
    rec, _ = run_with([[call("finish", report="[done] Saved Campbell Biology, 9th edition (10.1/bio), PDF.")],
                       [call("finish", report="[done] Saved Campbell Biology (10.1/bio), PDF; the file is the 8th edition.")]],
                      [{"claims": []}, items(("Campbell Biology", "10.1/bio", True, "9th edition"))], files=[md])
    assert "the file names the 8th edition, not the 9th" in sent_back(rec)
    assert rec.status == "done" and "8th edition" in rec.report


def test_an_edition_the_files_text_confirms_passes(tmp_path):
    md = library_item(tmp_path, "Campbell Biology", "10.1/bio", pdf_text="Campbell Biology Ninth Edition Pearson")
    rec, _ = run_with([[call("finish", report="[done] Saved Campbell Biology 9e (10.1/bio) with its PDF.")]],
                      [{"claims": []}, items(("Campbell Biology", "10.1/bio", True, "9e"))], files=[md])
    assert rec.status == "done" and not sent_back(rec)
    assert rec.state["verification"]["saved_claims"]["failed"] == []


def test_an_edition_the_file_does_not_name_is_not_confirmed(tmp_path):
    md = library_item(tmp_path, "Campbell Biology", "10.1/bio", pdf_text="Campbell Biology Pearson")
    rec, _ = run_with([[call("finish", report="[done] Saved the ninth edition of Campbell Biology (10.1/bio).")],
                       [call("finish", report="[done] Saved Campbell Biology (10.1/bio).")]],
                      [{"claims": []}, items(("Campbell Biology", "10.1/bio", True, "ninth edition"))], files=[md])
    assert "not confirmed by the file" in sent_back(rec)


def test_an_item_already_in_the_library_passes(tmp_path):
    library_item(tmp_path, "Campbell Biology", "10.1/bio", pdf_text="Campbell Biology Ninth Edition")
    rec, llm = run_with([[call("finish", report="[done] Campbell Biology (10.1/bio) was already in the library, "
                                                  "with its PDF.")]],
                        [items(("Campbell Biology", "10.1/bio", True, ""))])
    assert rec.status == "done" and not sent_back(rec) and len(llm.extractor_prompts) == 1
    assert rec.state["verification"]["saved_claims"] == {"checked": 1, "failed": [], "flags": [], "error": None,
                                                          "asked": True}


def test_an_extractor_failure_blocks_nothing(tmp_path):
    md = library_item(tmp_path, "Campbell Biology", "10.1/bio", pdf_text="Campbell Biology Ninth Edition")
    rec, _ = run_with([[call("finish", report="[done] Saved Campbell Biology (10.1/bio).")]],
                      [{"claims": []}, RuntimeError("model hiccup")], files=[md])
    assert rec.status == "done" and not sent_back(rec)
    assert "RuntimeError" in rec.state["verification"]["saved_claims"]["error"]


def test_a_missing_or_changed_file_is_flagged_without_the_model(tmp_path):
    gone = library_item(tmp_path, "Campbell Biology", "10.1/bio", pdf_text="Campbell Biology Ninth Edition")
    changed = library_item(tmp_path, "Raven Biology", "10.1/raven", pdf_text="Raven Biology Tenth Edition")
    (gone.parent / filecheck.read_front_matter(gone)["file"]).unlink()
    (changed.parent / filecheck.read_front_matter(changed)["file"]).write_bytes(make_pdf("Something else"))
    rec, _ = run_with([[call("finish", report="[done] Two textbooks.")],
                       [call("finish", report="[partial] Two textbooks; their files are not on disk as saved.")]],
                      [{"claims": []}], files=[gone, changed])     # the report mentions no save: no Q6 model call
    back = sent_back(rec)
    assert "its file" in back and "is missing" in back and "hash changed" in back


def test_a_budget_ended_report_names_the_failures(tmp_path):
    rec, _ = run_with([[call("search_papers", query="biology textbook", source="crossref")],
                       [call("finish", report="[done] Saved Campbell Biology (10.1/bio) as a PDF.")]],
                      [items(("Campbell Biology", "10.1/bio", True, ""))], max_steps=1)
    assert rec.status == "failed" and rec.pause_reason == "step-cap"
    assert "Not matching the task record, the library or the files" in rec.report
    assert "no item of this task or of the library matches it" in rec.report


def test_sub_agents_skip_the_check(tmp_path):
    rec, llm = run_with([[call("finish", report="[done] Saved Campbell Biology (10.1/bio) as a PDF.")]], [],
                        verify=False)
    assert rec.status == "done" and llm.extractor_prompts == []


@pytest.mark.parametrize("words, n", [("9th edition", 9), ("ninth edition", 9), ("9e", 9), ("9/e", 9),
                                      ("edition 9", 9), ("Ninth", 9), ("2nd ed.", 2), ("9. Auflage", 9)])
def test_edition_words_normalise(words, n):
    assert filecheck.edition_number(words) == n


def test_years_and_numbers_are_not_editions():
    assert filecheck.editions_in("Copyright 2011, 2008. The 2020 edition. 1e-5. Page 9 e.") == set()


def test_a_new_claim_kind_is_one_function_and_one_entry(monkeypatch):
    def check_year(claim, h):
        return "the year is wrong" if h is not None and claim.get("title") == "Campbell Biology" else None
    monkeypatch.setattr(filecheck, "CLAIM_CHECKS", filecheck.CLAIM_CHECKS + (("year", check_year),))
    md = save_item(Item(title="Campbell Biology", doi="10.1/bio"), task_id="t")[0]
    [c] = filecheck.judge([{"title": "Campbell Biology", "id": "10.1/bio"}], filecheck.inventory([str(md)]))
    assert c["problems"] == ["the year is wrong"]


# -- Q7: sub-task payloads and the stall timeout -----------------------------------------------------------------

import json as _json                                              # noqa: E402
import time as _time                                              # noqa: E402
from types import SimpleNamespace                                 # noqa: E402

from scout import liveness, subtasks                              # noqa: E402

Q1, Q2, Q3 = ("How do salt caverns store hydrogen?", "What limits LOHC carriers today?",
              "Is ammonia cracking efficient at scale?")


@pytest.mark.parametrize("payload, note", [
    (_json.dumps([Q1, Q2]), "JSON-encoded string"),
    (f"1. {Q1}\n2) {Q2}\n- {Q3}", "numbered or bulleted lines"),
    ([{"question": Q1}, {"query": Q2}, {"description": Q3}], "took the 'question' field"),
    ([[Q1, Q2], Q3], "nested one level"),
    ({"subtasks": [Q1, Q2]}, "wrapped in an object under 'subtasks'"),
    (_json.dumps({"questions": [{"task": Q1}, {"text": Q2}]}), "JSON-encoded string"),
    ([f"  1.  {Q1}  ", f"• {Q2}"], "removed leading numbering or a bullet"),
])
def test_malformed_payloads_are_repaired(payload, note):
    n = subtasks.normalise(payload)
    assert n.questions[:2] == [Q1, Q2] and not n.refused
    assert any(note in r for r in n.repaired), n.repaired


def test_unrepairable_items_are_refused_with_their_reason():
    n = subtasks.normalise([Q1, 42, {"title": "no text field here"}, "", "LOHC", "word " * 300, Q2,
                            Q1.upper(), f"  {Q2}  "])
    assert n.questions == [Q1, Q2]
    reasons = {r["item"][:20]: r["reason"] for r in n.refused}
    assert reasons["42"] == "not text (int)"
    assert reasons['{"title": "no text f'].startswith("an object without a text field (question, subtask")
    assert reasons[""] == "empty"
    assert reasons["LOHC"] == "too short to be a question (fewer than 3 words)"
    assert reasons["word word word word "].startswith("over 1,000 characters")
    assert sum("exact duplicate" in r for r in n.repaired) == 2      # case and whitespace ignored


def test_over_six_questions_keep_the_first_six():
    qs = [f"What is storage option number {i} worth?" for i in range(1, 9)]
    n = subtasks.normalise(qs)
    assert n.questions == qs[:6]
    assert [r["reason"] for r in n.refused] == ["over the limit of 6"] * 2


def test_fewer_than_two_valid_questions_fan_out_nothing_and_say_why():
    from test_phase1 import FakeLLM
    llm = FakeLLM([[call("research_subtasks", subtasks=[Q1, "LOHC", 7])],
                   [call("finish", report="[not done] could not split")]])
    rec = Scout(TaskRecord.create("Survey hydrogen storage.", tor=False), llm=llm, client_factory=mock).run()
    step = rec.steps[0]
    assert not step.ok and "at least two" in step.summary and "fewer than 3 words" in step.summary
    assert "not text (int)" in step.summary
    assert TaskRecord.list_ids() == [rec.id]                          # no part was started


def _turn(turn):
    msg = (SimpleNamespace(content="", tool_calls=turn) if isinstance(turn, list)
           else SimpleNamespace(content=turn, tool_calls=None))
    return SimpleNamespace(message=msg, text=msg.content or "", tool_calls=list(msg.tool_calls or []),
                           raw=SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop")]))


class Parts:
    """Parent and parts by how their objective starts. A script entry "HANG" blocks until released."""

    def __init__(self, scripts):
        self.scripts = {k: list(v) for k, v in scripts.items()}
        self.release = threading.Event()
        self.started: list[str] = []

    def chat(self, role, messages, **kw):
        if role == "extractor":
            return _turn('{"claims": [], "items": []}')
        objective = messages[1]["content"]
        key = next(k for k in self.scripts if objective.startswith(k))
        if key not in self.started:
            self.started.append(key)
        turn = self.scripts[key].pop(0) if self.scripts[key] else "…"
        if turn == "HANG":
            self.release.wait(30)
            turn = [call("finish", report="woke up late")]
        return _turn(turn)


def test_a_stalled_part_is_given_up_while_the_others_finish(monkeypatch):
    def save(title, doi):
        return [call("save_to_library", title=title, kind="paper", doi=doi, source="crossref")]
    llm = Parts({
        "Survey": [[call("research_subtasks", subtasks=[Q1, Q2, Q3])],
                   [call("finish", report="[partial] one part stalled")]],
        Q1: [save("Salt cavern storage", "10.1/salt"), "HANG"],
        Q2: [save("LOHC review", "10.1/lohc"), [call("finish", report="saved 10.1/lohc")]],
        Q3: [[call("finish", report="nothing found")]],
    })
    parent = TaskRecord.create("Survey hydrogen storage.", tor=False)
    t0 = _time.monotonic()
    rec = Scout(parent, llm=llm, client_factory=mock, sub_stall_seconds=0.5,
                model_policy=RetryPolicy(attempts=2, base=0, sleep=lambda s: None)).run()
    assert _time.monotonic() - t0 < 10
    assert rec.status == "done" and set(llm.started[1:]) == {Q1, Q2, Q3}   # the third part started too
    result = _json.loads(next(m["content"] for m in rec.messages if m["role"] == "tool"))
    by_q = {p["question"]: p for p in result["parts"]}
    stalled = by_q[Q1]
    assert stalled["status"] == "stalled" and stalled["saved"] == 1 and stalled["steps"] == 1
    assert stalled["last_step"].startswith("save_to_library")
    assert by_q[Q2]["status"] == "done" and by_q[Q3]["status"] == "done"
    assert "stalled" in result["note"] and "stalled" in rec.steps[0].summary
    assert len(rec.files) == 2                                        # the stalled part's item is kept
    child = TaskRecord.load(stalled["task_id"])
    assert child.status == "partial" and child.report.startswith("Stalled") and child.state["stalled"]["steps"] == 1
    assert not (child.dir / liveness.FILE).exists()
    # the abandoned thread wakes up later: it writes nothing, to its record or to the parent's
    before = TaskRecord.load(parent.id)
    llm.release.set()
    for t in threading.enumerate():
        if t.name.startswith("scout-sub-"):
            t.join(5)
    after = TaskRecord.load(stalled["task_id"])
    assert after.status == "partial" and after.report == child.report and len(after.steps) == 1
    assert TaskRecord.load(parent.id).files == before.files and not (child.dir / liveness.FILE).exists()


def test_a_part_that_hangs_on_its_first_turn_fails_as_stalled():
    llm = Parts({"Survey": [[call("research_subtasks", subtasks=[Q1, Q2])], [call("finish", report="[partial]")]],
                 Q1: ["HANG"], Q2: [[call("finish", report="nothing found")]]})
    rec = Scout(TaskRecord.create("Survey hydrogen storage.", tor=False), llm=llm, client_factory=mock,
                sub_stall_seconds=0.3, model_policy=RetryPolicy(attempts=2, base=0, sleep=lambda s: None)).run()
    llm.release.set()
    result = _json.loads(next(m["content"] for m in rec.messages if m["role"] == "tool"))
    stalled = result["parts"][0]
    assert stalled["status"] == "stalled" and stalled["saved"] == 0 and stalled["last_step"] is None
    assert TaskRecord.load(stalled["task_id"]).status == "failed"
