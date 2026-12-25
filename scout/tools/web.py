"""Tier 2: fetch a page as Markdown, and download files with verification.

Both take an httpx client from scout.net, so the task's Tor choice applies.
A download only counts as done when verification passes (design doc,
"Verification: after a download"): the bytes are the kind of file claimed,
the size is plausible, and for a PDF with an expected title, the title is in
its first pages.
"""

from __future__ import annotations

import hashlib
import io
import logging
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import httpx

# pypdf logs a warning per unusual font (e.g. LaTeX CFF fonts); text extraction still works.
logging.getLogger("pypdf").setLevel(logging.ERROR)

MAX_BYTES = 200 * 1024 * 1024
MIN_BYTES = 200
PAGE_CHARS = 8000          # Markdown handed to the model per fetch


@dataclass
class Page:
    url: str
    title: str
    markdown: str
    truncated: bool
    content_type: str
    chars: int

    def for_model(self) -> dict:
        return asdict(self)


def fetch_page(client: httpx.Client, url: str, *, max_chars: int = PAGE_CHARS) -> Page:
    import trafilatura

    r = client.get(url)
    r.raise_for_status()
    ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
    if ctype in ("application/pdf",) or r.content[:5] == b"%PDF-":
        return Page(url=str(r.url), title="", markdown="This URL is a PDF file. Use download_file to fetch it.",
                    truncated=False, content_type="application/pdf", chars=0)
    if not ctype.startswith(("text/", "application/xhtml", "application/xml")) and ctype:
        return Page(url=str(r.url), title="", markdown=f"This URL is not a web page ({ctype}). Use download_file.",
                    truncated=False, content_type=ctype, chars=0)
    html = r.text
    md = trafilatura.extract(html, url=str(r.url), output_format="markdown", include_links=True,
                             include_tables=True, favor_recall=True) or ""
    if not md.strip():                                   # fall back to visible text
        md = re.sub(r"\s+", " ", re.sub(r"<(script|style)[^>]*>.*?</\1>|<[^>]+>", " ", html, flags=re.S | re.I)).strip()
    meta = trafilatura.extract_metadata(html, default_url=str(r.url))
    title = (meta.title if meta and meta.title else "") or _html_title(html)
    return Page(url=str(r.url), title=title.strip(), markdown=md[:max_chars], truncated=len(md) > max_chars,
                content_type=ctype or "text/html", chars=len(md))


def _html_title(html: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
    return re.sub(r"\s+", " ", m.group(1)).strip() if m else ""


# -- downloads -------------------------------------------------------------------

@dataclass
class Download:
    url: str
    path: str | None
    bytes: int
    content_type: str
    kind: str                          # pdf | zip | gzip | csv | json | html | text | binary
    verified: bool
    sha256: str | None = None
    problems: list[str] = field(default_factory=list)
    pdf_pages: int | None = None
    pdf_title: str | None = None
    first_text: str = ""               # opening text of a PDF, to identify it
    cut_off: bool = False              # Q5: the body ended short of its Content-Length (worth one more try)
    http_status: int | None = None     # F2: the status of a refusing answer (403, 401…), when there was one
    published_hash: dict | None = None  # F1: the hash the source published and the file matched (scout/tools/fetch.py)
    truncated: bool = False            # F4: no trailer, and the location had no more bytes when asked
    kept_partial: bool = False         # F1: the bytes so far are kept in the task's scratch/ to resume

    def for_model(self) -> dict:
        d = asdict(self)
        d["first_text"] = d["first_text"][:400]
        for flag in ("cut_off", "truncated", "kept_partial"):
            if not d[flag]:
                del d[flag]
        return {k: v for k, v in d.items() if v not in (None, "", [])}


class CutOff(ConnectionError):
    """Q5: a whole-file download ended short of its Content-Length. Transient (resilience.is_transient), so the
    caller's retry policy may fetch it once more; `download` is the refusal to report if it does not."""

    def __init__(self, download: "Download"):
        super().__init__("; ".join(download.problems))
        self.download = download

# -- Q5: what a body is, and what it claims to be ------------------------------------------------------
# File types Scout recognises from their bytes: one entry per kind. `heads` are the possible first bytes (at
# byte 0); `trailer`, when the format has one, must appear within the last `trailer_window` bytes, or the file
# was cut off. A new file type is one entry in SIGNATURES below, with its Content-Types and name endings.

@dataclass(frozen=True)
class Signature:
    label: str
    heads: tuple[bytes, ...]
    trailer: bytes | None = None
    trailer_window: int = 0
    content_types: tuple[str, ...] = ()     # the Content-Types that claim this kind
    extensions: tuple[str, ...] = ()        # the name endings that claim it; the first is used to name a saved file

    def starts(self, data: bytes) -> bool:
        return data.startswith(self.heads)

    def trailer_problem(self, data: bytes) -> str | None:
        if self.trailer is None or self.trailer in data[-self.trailer_window:]:
            return None
        return (f"cut off or not a {self.label}: no {self.trailer.decode('latin-1')} in its last "
                f"{self.trailer_window} bytes")


# One entry per file type Scout recognises by its first bytes: a new type is one entry here, nothing else.
_OOXML = "application/vnd.openxmlformats-officedocument."
_ODF = "application/vnd.oasis.opendocument."
SIGNATURES: dict[str, Signature] = {
    "pdf": Signature("PDF", (b"%PDF-",), trailer=b"%%EOF", trailer_window=1024,
                     content_types=("application/pdf", "application/x-pdf"), extensions=(".pdf",)),
    # F4: a ZIP ends with its end-of-central-directory record, at most 22 bytes plus a 65,535-byte comment from the end
    "zip": Signature("ZIP archive", (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"),
                     trailer=b"PK\x05\x06", trailer_window=22 + 65535,
                     content_types=("application/zip", "application/x-zip-compressed", "application/epub+zip",
                                    _OOXML + "wordprocessingml.document", _OOXML + "spreadsheetml.sheet",
                                    _OOXML + "presentationml.presentation", _ODF + "text", _ODF + "spreadsheet",
                                    _ODF + "presentation"),
                     extensions=(".zip", ".epub", ".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp")),
    "gzip": Signature("gzip file", (b"\x1f\x8b",), content_types=("application/gzip", "application/x-gzip"),
                      extensions=(".gz", ".tgz")),
}


def content_type_kind(content_type: str) -> str | None:
    """The kind a Content-Type claims (from SIGNATURES); `application/octet-stream` claims nothing."""
    content_type = (content_type or "").split(";")[0].strip().lower()
    return next((k for k, sig in SIGNATURES.items() if content_type in sig.content_types), None)


def extension_kind(ext: str) -> str | None:
    """The kind a name ending claims (from SIGNATURES)."""
    return next((k for k, sig in SIGNATURES.items() if ext.lower() in sig.extensions), None)


@dataclass
class ClaimContext:
    """Everything a body can be claimed by: the caller's expected kind, the Content-Type, and names
    (the final URL, the Content-Disposition filename, the filename asked for)."""
    expected_kind: str | None = None
    content_type: str = ""
    names: tuple[str, ...] = ()
    gzip_encoded: bool = False          # the transport decoded a gzip Content-Encoding: a gzip claim is moot


def signature_kind(kind: str | None) -> str | None:
    """The SIGNATURES kind a named kind stands for: itself, or the kind whose name endings include it (an epub,
    docx, xlsx, odt… is a ZIP archive by its bytes). None when no signature covers it (csv, json, text…)."""
    k = (kind or "").strip().lower().lstrip(".")
    if not k:
        return None
    return k if k in SIGNATURES else extension_kind("." + k)


def _claim_expected(ctx: ClaimContext) -> list[tuple[str, str]]:
    k = (ctx.expected_kind or "").lower()
    sig = signature_kind(k)
    return [(sig, f"the expected kind ({k})")] if sig else []


def _claim_content_type(ctx: ClaimContext) -> list[tuple[str, str]]:
    k = content_type_kind(ctx.content_type)
    return [(k, f"the Content-Type ({ctx.content_type})")] if k else []


def _claim_extension(ctx: ClaimContext) -> list[tuple[str, str]]:
    out = []
    for name in ctx.names:
        path = unquote(urlparse(name).path if "://" in name or name.startswith("desktop:") else name)
        m = re.search(r"(\.[A-Za-z0-9]{1,5})$", path.strip().rstrip("/"))
        k = extension_kind(m.group(1)) if m else None
        if k:
            out.append((k, f"the name {Path(path).name!r}"))
    return out


# The claim sources, in the order their problems are listed. A new source is one function and one entry.
CLAIM_SOURCES = (_claim_expected, _claim_content_type, _claim_extension)


def claimed_kinds(ctx: ClaimContext) -> list[tuple[str, str]]:
    """(kind, where the claim comes from) for every claim of a recognisable file type."""
    out: list[tuple[str, str]] = []
    for source in CLAIM_SOURCES:
        for kind, where in source(ctx):
            if ctx.gzip_encoded and kind == "gzip":
                continue
            if (kind, where) not in out:
                out.append((kind, where))
    return out


def claim_problems(kind: str, ctx: ClaimContext) -> list[str]:
    """Q5: a body that a claim names as a recognisable file type, but that is something else, is refused."""
    return [f"{where} says {SIGNATURES[claim].label}, but the body is {_kind_label(kind)}"
            for claim, where in claimed_kinds(ctx) if claim != kind]


def _kind_label(kind: str) -> str:
    if kind in SIGNATURES:
        return f"a {SIGNATURES[kind].label}"
    return {"html": "an HTML page", "text": "plain text", "json": "JSON", "csv": "CSV text",
            "binary": "an unknown binary"}.get(kind, kind)


def sniff_kind(head: bytes, ctype: str) -> str:
    for kind, sig in SIGNATURES.items():
        if sig.starts(head):
            return kind
    text = head[:2048].decode("utf-8", errors="ignore").lstrip().lower()
    if text.startswith(("<!doctype html", "<html")) or "<head" in text[:500] or ctype == "text/html":
        return "html"
    if text.startswith(("{", "[")):
        return "json"
    lines = [l for l in text.splitlines()[:5] if l.strip()]
    if lines and all("," in l for l in lines):
        return "csv"
    if head and all(32 <= b < 127 or b in (9, 10, 13) for b in head[:512]):
        return "text"
    return "binary"


EXT = {"csv": ".csv", "json": ".json", "html": ".html", "text": ".txt"}     # kinds without a signature


def _ext(kind: str) -> str | None:
    sig = SIGNATURES.get(kind)
    return sig.extensions[0] if sig and sig.extensions else EXT.get(kind)


def _words(s: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", s.lower())


PDF_TEXT_CHARS = 40000        # at most this much text is kept from a PDF's pages (its first pages are enough)
PDF_META_CHARS = 500          # of one document-information value


def _lines(text: str, keep_lines: bool) -> str:
    if keep_lines:
        return "\n".join(l for l in (re.sub(r"\s+", " ", line).strip() for line in text.splitlines()) if l)
    return re.sub(r"\s+", " ", text).strip()


def pdf_parts(path: Path, pages: int = 2, *, keep_lines: bool = False,
              max_chars: int = PDF_TEXT_CHARS) -> tuple[dict[str, str], list[str]]:
    """A PDF's document information (its text values by name without the slash: Title, Subject, Keywords...) and
    the text of its first pages, each page apart, at most `max_chars` in all ({}, [] if unreadable). The metadata is
    whatever whoever made the file typed: never the pages' text (F3, Q6)."""
    meta: dict[str, str] = {}
    out: list[str] = []
    try:
        from pypdf import PdfReader
        reader = PdfReader(str(path))
        for k, v in (reader.metadata or {}).items():
            if isinstance(v, str) and v.strip():
                meta[str(k).lstrip("/")] = re.sub(r"\s+", " ", v).strip()[:PDF_META_CHARS]
        left = max_chars
        for i in range(min(pages, len(reader.pages))):
            if left <= 0:
                break
            text = _lines(reader.pages[i].extract_text() or "", keep_lines)[:left]
            out.append(text)
            left -= len(text) + 1
    except Exception:  # noqa: BLE001 - an unreadable PDF has no text
        pass
    return meta, out


def pdf_text(path: Path, pages: int = 2, *, keep_lines: bool = False) -> str:
    """Title metadata plus the text of the first pages of a PDF file ("" if unreadable), at most PDF_TEXT_CHARS of
    pages. keep_lines keeps the line breaks (spaces within a line are collapsed): what is on one line matters to the
    edition check (Q6). For the pages alone: `pdf_parts`."""
    meta, body = pdf_parts(path, pages, keep_lines=keep_lines)
    return _lines(meta.get("Title", "") + "\n" + "\n".join(body), keep_lines)


def title_in_text(title: str, text: str, threshold: float = 0.8) -> bool:
    want = [w for w in _words(title) if len(w) > 2]
    have = set(_words(text))
    return bool(want) and sum(w in have for w in want) / len(want) >= threshold


def _content_disposition_name(resp: httpx.Response) -> str | None:
    m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', resp.headers.get("content-disposition", ""), re.I)
    return unquote(m.group(1)) if m else None


def _content_length(resp: httpx.Response) -> int | None:
    """The Content-Length the server sent, or None (none, or not a number: then it claims no size)."""
    raw = resp.headers.get("content-length")
    if raw is None:
        return None
    values = {v.strip() for v in raw.split(",")}
    return int(values.pop()) if len(values) == 1 and next(iter(values)).isdigit() else None


def download_file(client: httpx.Client, url: str, dest_dir: Path, *, filename: str | None = None,
                  expected_title: str | None = None, expected_kind: str | None = None,
                  max_bytes: int = MAX_BYTES, deadline: Any = None, response_headers: dict | None = None) -> Download:
    """One whole-file GET, then verify_bytes. Q5: the HTTP answer is checked too: a 206 (a part) to a request for
    the whole file is refused, and the bytes received on the wire must equal the Content-Length when the server
    sends one. A body cut off short comes back as a refusal with cut_off=True; nothing is written for it.
    F1: `deadline` (a resilience.Deadline) ends a body still arriving when its time is up, as a refusal that says so
    (a host that allows no ranges cannot be resumed)."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    with client.stream("GET", url, headers={"Accept-Encoding": "identity"}) as r:
        r.raise_for_status()
        if response_headers is not None:
            response_headers.update(r.headers)
        ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
        final_url = str(r.url)

        def refused(problem: str, *, got: int = 0, cut_off: bool = False) -> Download:
            return Download(url=final_url, path=None, bytes=got, content_type=ctype, kind="binary", verified=False,
                            problems=[problem], cut_off=cut_off)

        if r.status_code == 206:
            return refused(f"the server answered 206 (a part of the file, Content-Range "
                           f"{r.headers.get('content-range')!r}) to a request for the whole file")
        declared = _content_length(r)
        if declared is not None and declared > max_bytes:
            return refused(f"too large: {declared} bytes (limit {max_bytes})", got=declared)
        buf = io.BytesIO()
        try:
            for chunk in r.iter_bytes():
                buf.write(chunk)
                if buf.tell() > max_bytes:
                    return refused(f"too large: over {max_bytes} bytes", got=buf.tell())
                if deadline is not None and deadline.expired:
                    of = f" of {declared}" if declared is not None else ""
                    return refused(f"the whole file did not arrive within the step's time limit ({buf.tell()}{of} "
                                   f"bytes in {deadline.seconds:.0f}s), and this host allows no resuming",
                                   got=buf.tell())
        except httpx.DecodingError as e:
            return refused(f"the body could not be decoded as its Content-Encoding "
                           f"({r.headers.get('content-encoding')!r}): {type(e).__name__}", got=r.num_bytes_downloaded)
        except (httpx.RemoteProtocolError, httpx.ReadError) as e:
            got = r.num_bytes_downloaded
            of = f" of the {declared} its Content-Length announced" if declared is not None else ""
            return refused(f"cut off: the connection ended after {got} bytes{of} ({type(e).__name__})",
                           got=got, cut_off=True)
        # On the wire, before any content decoding. A response held in memory (no transport read) counts no
        # wire bytes at all; its decoded length is then all there is.
        received = r.num_bytes_downloaded or buf.tell()
        if declared is not None and received != declared:
            short = received < declared
            return refused(f"{'cut off' if short else 'longer than announced'}: received {received} bytes, "
                           f"but the Content-Length says {declared}", got=received, cut_off=short)
        data = buf.getvalue()
        kind = sniff_kind(data[:4096], ctype)
        cd_name = _content_disposition_name(r)
        name = safe_name(filename or cd_name or unquote(Path(urlparse(final_url).path).name), kind)
        gzip_encoded = "gzip" in r.headers.get("content-encoding", "").lower()
    return verify_bytes(data, final_url, ctype, name, dest_dir, kind=kind, expected_title=expected_title,
                        expected_kind=expected_kind, names=[n for n in (cd_name, filename) if n],
                        gzip_encoded=gzip_encoded)


# -- Q5: one ranged request, checked (the resumable download of package F1 builds on it) --------------------

CONTENT_RANGE = re.compile(r"bytes ([0-9]+)-([0-9]+)/([0-9]+)")


@dataclass
class RangePart:
    """The answer to one ranged request. outcome: "ok" (exactly the bytes asked), "whole" (the host ignores
    ranges and answered 200: fetch the file whole instead) or "refused" (anything else; `problem` says why)."""
    outcome: str
    start: int
    end: int | None = None
    total: int | None = None
    data: bytes = b""
    status: int | None = None
    content_range: str | None = None
    problem: str | None = None
    headers: dict = field(default_factory=dict)    # F1: the answer's headers (validators, digests), lower-case names
    cut_off: bool = False                          # F1: the connection ended inside the part (worth trying again)
    final_url: str | None = None                   # F2: where the answer came from, after redirects


def content_range_problem(header: str | None, start: int, end: int, total: int | None) -> tuple[str | None, int, int]:
    """Q5: (problem or None, end served, total) for a 206's Content-Range against the range asked. It must be
    exactly `bytes <start>-<end>/<total>` in digits; the end may be total-1 when the range asked reaches past the
    end of the file; the total must equal the one already known."""
    if header is None:
        return "the 206 answer has no Content-Range", -1, -1
    m = CONTENT_RANGE.fullmatch(header.strip())
    if not m:
        return f"Content-Range {header!r} is not 'bytes <start>-<end>/<total>'", -1, -1
    s, e, t = (int(g) for g in m.groups())
    if s != start:
        return f"Content-Range {header!r} starts at {s}, not at the {start} asked", e, t
    if total is not None and t != total:
        return f"Content-Range {header!r} gives the file as {t} bytes, not the {total} already known", e, t
    if e != (end if end < t else t - 1) or e < s:
        return f"Content-Range {header!r} ends at {e}; asked for bytes {start}-{end} of {t}", e, t
    return None, e, t


def fetch_range(client: httpx.Client, url: str, start: int, end: int, total: int | None = None) -> RangePart:
    """Ask for bytes start..end (inclusive) and accept only exactly those bytes (see content_range_problem)."""
    if start < 0 or end < start:
        raise ValueError(f"bad range {start}-{end}")
    with client.stream("GET", url, headers={"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"}) as r:
        cr = r.headers.get("content-range")
        heads = {k.lower(): v for k, v in r.headers.items()}
        final = str(r.url)

        def refused(problem: str, cut_off: bool = False) -> RangePart:
            return RangePart("refused", start, status=r.status_code, content_range=cr, problem=problem,
                             headers=heads, cut_off=cut_off, final_url=final)

        if r.status_code == 200:
            return RangePart("whole", start, status=200, content_range=cr, headers=heads, final_url=final,
                             problem="the host ignores ranges (it answered 200 with the whole file)")
        if r.status_code != 206:
            return refused(f"HTTP {r.status_code} to a request for bytes {start}-{end}"
                           + (f" (Content-Range {cr!r})" if cr else ""))
        problem, got_end, got_total = content_range_problem(cr, start, end, total)
        if problem:
            return refused(problem)
        encoding = r.headers.get("content-encoding", "").strip().lower()
        if encoding not in ("", "identity"):
            return refused(f"the part came with Content-Encoding {encoding!r}; its bytes are not the file's")
        want = got_end - start + 1
        buf = io.BytesIO()
        try:
            for chunk in r.iter_raw():
                buf.write(chunk)
                if buf.tell() > want:
                    break
        except (httpx.RemoteProtocolError, httpx.ReadError) as e:
            return refused(f"cut off after {buf.tell()} of {want} bytes (Content-Range {cr!r}; {type(e).__name__})",
                           cut_off=True)
        if buf.tell() != want:
            return refused(f"the body is {buf.tell()} bytes{' or more' if buf.tell() > want else ''}; "
                           f"Content-Range {cr!r} announces {want}", cut_off=buf.tell() < want)
        return RangePart("ok", start, end=got_end, total=got_total, data=buf.getvalue(), status=206,
                         content_range=cr, headers=heads, final_url=final)


SAFE_NAME_MAX = 120


def safe_name(name: str | None, kind: str) -> str:
    """A file name safe in a path: odd characters as _, the kind's extension added unless the name already ends
    with one of that kind's endings (book.epub stays book.epub for a ZIP body), at most SAFE_NAME_MAX characters
    with the extension kept (the stem is shortened)."""
    name = re.sub(r"[^\w.\-]+", "_", name or "").strip("._") or "download"
    m = re.search(r"\.[A-Za-z0-9]{1,5}$", name)
    has_ext = m is not None
    if kind in ("csv", "text", "json") and has_ext:
        pass                                   # text sniffing is weak: notes.txt stays notes.txt
    elif has_ext and kind in SIGNATURES and extension_kind(m.group(0)) == kind:
        pass                                   # an ending of the same signature (.epub for a ZIP): kept as it is
    elif _ext(kind) and not name.lower().endswith(_ext(kind)):
        name += _ext(kind)
    m = re.search(r"\.[A-Za-z0-9]{1,5}$", name)
    ext = m.group(0) if m else ""
    if len(name) > SAFE_NAME_MAX:
        stem = name[:len(name) - len(ext)] if ext else name
        name = (stem[:SAFE_NAME_MAX - len(ext)].rstrip("._") or "download") + ext
    return name


def verify_bytes(data: bytes, url: str, ctype: str, name: str, dest_dir: Path, *, kind: str | None = None,
                 expected_title: str | None = None, expected_kind: str | None = None,
                 names: list[str] | tuple[str, ...] | None = None, gzip_encoded: bool = False) -> Download:
    """The checks every download passes, whichever way it arrived (HTTP, the real browser, the desktop): size,
    kind from the first bytes, not an HTML page, not other than what it claims (Q5: the expected kind, the
    Content-Type, the extension of the URL and of `names`), a format's trailer (a PDF's %%EOF), PDF opens and
    contains the expected title. Writes the file (the caller deletes it when it is not verified)."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    problems: list[str] = []
    expected_kind = (expected_kind or "").strip().lower() or None
    kind = kind or sniff_kind(data[:4096], ctype)
    final_url = url
    if len(data) > MAX_BYTES:
        return Download(url=url, path=None, bytes=len(data), content_type=ctype, kind="binary", verified=False,
                        problems=[f"too large: over {MAX_BYTES} bytes"])
    if not data or (len(data) < MIN_BYTES and expected_kind != "any"):
        problems.append(f"too small: {len(data)} bytes")      # tiny files are usually error notes, unless any file was asked for
    if kind == "html":
        problems.append("got an HTML page, not a file (a landing, login or paywall page?)")
    ctx = ClaimContext(expected_kind=expected_kind, content_type=(ctype or "").split(";")[0].strip().lower(),
                       names=(url, *(n for n in (names or ()) if n)), gzip_encoded=gzip_encoded)
    problems += claim_problems(kind, ctx)
    if (expected_kind and expected_kind != "any" and signature_kind(expected_kind) is None
            and kind != expected_kind):
        problems.append(f"expected a {expected_kind} file, got {kind}")     # text kinds: today's rule
    structure = SIGNATURES[kind].trailer_problem(data) if kind in SIGNATURES else None
    if structure:
        problems.append(structure)

    pages = pdf_title = None
    first_text = ""
    if kind == "pdf" and not structure:          # a cut-off PDF is refused before pypdf is asked
        try:
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(data))
            pages = len(reader.pages)
            pdf_title = (reader.metadata.title if reader.metadata and reader.metadata.title else None)
            first_text = " ".join((reader.pages[i].extract_text() or "") for i in range(min(2, pages)))
            first_text = re.sub(r"\s+", " ", first_text).strip()
            if pages == 0:
                problems.append("PDF has no pages")
        except Exception as e:  # noqa: BLE001
            problems.append(f"PDF does not open: {type(e).__name__}")
        if expected_title and not title_in_text(expected_title, f"{pdf_title or ''} {first_text}"):
            problems.append(f"expected title not found in the PDF: {expected_title!r}")

    path = dest_dir / name
    n = 2
    while path.exists():
        path = dest_dir / f"{Path(name).stem}-{n}{Path(name).suffix}"
        n += 1
    path.write_bytes(data)
    return Download(url=final_url, path=str(path), bytes=len(data), content_type=ctype, kind=kind,
                    verified=not problems, sha256=hashlib.sha256(data).hexdigest(), problems=problems,
                    pdf_pages=pages, pdf_title=pdf_title, first_text=first_text[:1500])


# -- alternative PDF locations (R2: alternatives before giving up) ---------------------------------

def _landing_pdf_links(html: str, base: str) -> list[str]:
    """PDF links a publisher page advertises: the citation_pdf_url meta tag first, then .pdf / /pdf/ links."""
    from urllib.parse import urljoin
    out = [m.group(1) for m in re.finditer(
        r'<meta[^>]+name=["\']citation_pdf_url["\'][^>]+content=["\']([^"\']+)', html, re.I)]
    out += [m.group(1) for m in re.finditer(
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']citation_pdf_url["\']', html, re.I)]
    for m in re.finditer(r'<a[^>]+href=["\']([^"\']+)["\']', html, re.I):
        href = m.group(1)
        if re.search(r"\.pdf($|[?#])|/pdf(/|$)", href, re.I):
            out.append(href)
    seen, links = set(), []
    for h in out:
        u = urljoin(base, h.replace("&amp;", "&"))
        if u.startswith("http") and u not in seen:
            seen.add(u)
            links.append(u)
    return links[:5]


def _lookup_title(client: httpx.Client, title: str) -> tuple[str | None, str | None, str | None]:
    """(doi, arxiv id, open-access pdf url) of the work with this title, from OpenAlex; best effort."""
    q = re.sub(r"[,:|]", " ", title).strip()
    r = client.get("https://api.openalex.org/works", params={"filter": f"title.search:{q}", "per-page": 5})
    if r.status_code != 200:
        return None, None, None
    for w in r.json().get("results", []):
        if not title_in_text(title, w.get("title") or "", 0.9) or not title_in_text(w.get("title") or "", title, 0.9):
            continue
        doi = (w.get("doi") or "").removeprefix("https://doi.org/") or None
        arxiv = None
        for l in w.get("locations") or []:
            m = re.search(r"arxiv\.org/(?:abs|pdf)/([\w.\-/]+?)(?:v\d+)?(?:\.pdf)?$", l.get("landing_page_url") or "")
            if m:
                arxiv = m.group(1)
                break
        return doi, arxiv, (w.get("best_oa_location") or {}).get("pdf_url")
    return None, None, None


def pdf_candidates(client: httpx.Client, failed_url: str, *, doi: str | None = None, arxiv: str | None = None,
                   landing_url: str | None = None, title: str | None = None) -> list[str]:
    """Other places the same PDF may be, most reliable first. Each lookup is best effort.
    With neither DOI nor arXiv id, the expected title is looked up in OpenAlex to find them."""
    cands: list[str] = []
    if title and not (doi or arxiv):
        try:
            doi, arxiv, oa = _lookup_title(client, title)
            cands += [oa] if oa else []
        except Exception:  # noqa: BLE001
            pass
    if arxiv:
        cands.append(f"https://arxiv.org/pdf/{re.sub(r'v\\d+$', '', arxiv.strip())}")
    if doi:
        try:
            r = client.get(f"https://api.openalex.org/works/doi:{doi.strip()}")
            if r.status_code == 200:
                w = r.json()
                best = (w.get("best_oa_location") or {}).get("pdf_url")
                cands += [best] if best else []
                cands += [l.get("pdf_url") for l in w.get("locations") or [] if l.get("pdf_url")]
        except Exception:  # noqa: BLE001 - one lookup failing must not stop the others
            pass
    for page in [p for p in (landing_url, failed_url, f"https://doi.org/{doi}" if doi else None) if p]:
        try:
            r = client.get(page)
            if r.status_code == 200 and "html" in r.headers.get("content-type", ""):
                cands += _landing_pdf_links(r.text, str(r.url))
                break
        except Exception:  # noqa: BLE001
            continue
    seen, out = {failed_url}, []
    for c in cands:
        if c and c not in seen:
            seen.add(c)
            out.append(c)
    return out[:6]
