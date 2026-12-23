"""F3: proof from the file. What a library item is, read from the file's own first pages, never from a label.

When a verified file is filed (`save_to_library`, a person's drop in S6), Scout reads what the file says about
itself and compares it with the citation asked for:

- the reading (`read_file`): the text of a PDF's first pages (`web.pdf_text`, the pages Q6 reads), an EPUB's
  metadata (its OPF: title, identifiers, publisher, date) and its first documents in reading order (the title and
  copyright pages), the start of a text file; from that text the title, the editions it names (Q6's one reading:
  `filecheck.editions_in`), the ISBNs (checksums checked, ISBN-10 as ISBN-13), the imprint (publisher, year), the
  DOIs and arXiv ids;
- the comparison (`CHECKS`, one entry per field of the citation: title, edition, ISBN, DOI, arXiv id): each asked
  field is confirmed, disagrees (the file names another edition, another ISBN, not the title), is unstated, or
  cannot be judged (no text). A DOI or arXiv id is only ever confirmed: a paper's first pages cite others;
- the source's label (the page's or the link's text, `source_label`): a hint only. It never confirms anything; a
  label that names another edition or ISBN than the file is flagged as a mislabel;
- the source class (`SOURCE_CLASSES`, one ordered table: a person's drop, publisher, repository, preprint server,
  shadow library, web): by where the file came from. Nothing site-specific for shadow libraries ships here (V2.md
  §3): that class is the person's own list (`SCOUT_SHADOW_LIBRARY_HOSTS`) or the model's declaration, and a
  declaration may only lower trust, never raise it;
- the confidence (`CONFIDENCE_RULES`, one ordered table, the first match decides): high, medium or low, with why.
  A hash the source published (F1) proves the file is the one the source published; the edition is still read.

The result goes into the item's front matter as one field, `proof` (`library.record_proof`), and every flag or low
confidence of the task's items into its report (`report_section`).
"""

from __future__ import annotations

import html
import os
import posixpath
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote

from . import filecheck
from .sitematch import host_matches, host_of, normalize_domain, SiteError

TEXT_CHARS = filecheck.TEXT_CHARS
EPUB_DOCS = 8                 # an EPUB's first documents in reading order (cover, title page, copyright page...)
EPUB_ENTRY_BYTES = 2 << 20    # read at most this much of one entry of the archive
EPUB_ENTRIES = 5000           # an archive with more entries than this is not read (a zip bomb, not a book)
TITLE_CHARS = 200
OPENING_CHARS = 160           # the start of the file's text quoted when the title asked is not in it


# -- reading: what the file says about itself --------------------------------------------------------------------

@dataclass
class Reading:
    """What one file states about itself. `read_from` is how it was read: pdf, epub, text, or none."""
    read_from: str = "none"
    text: str = ""                         # everything read: the metadata lines, then the pages
    body: str = ""                         # the pages alone (a PDF's or EPUB's metadata is not its text)
    title: str = ""                        # the file's own title as recorded: its metadata, else its first line
    editions: list[int] = field(default_factory=list)
    isbns: list[str] = field(default_factory=list)        # ISBN-13, checksums checked
    publisher: str = ""
    year: int | None = None
    dois: list[str] = field(default_factory=list)
    arxivs: list[str] = field(default_factory=list)

    @property
    def readable(self) -> bool:
        """Whether the file's own pages hold any text (a scan without a text layer holds none)."""
        return bool(re.search(r"\w{3}", self.body))


def is_epub(path: Path) -> bool:
    if path.suffix.lower() == ".epub":
        return True
    try:
        with zipfile.ZipFile(path) as z:
            return _entry(z, "mimetype", 100).strip() == b"application/epub+zip"
    except (OSError, zipfile.BadZipFile, KeyError, ValueError):
        return False


def _entry(z: zipfile.ZipFile, name: str, limit: int = EPUB_ENTRY_BYTES) -> bytes:
    with z.open(name) as f:
        return f.read(limit)


def _attr(tag: str, name: str) -> str:
    m = re.search(r"\b" + name + r"\s*=\s*(\"[^\"]*\"|'[^']*')", tag, re.I)
    return html.unescape(m.group(1)[1:-1]) if m else ""


def _plain(markup: str) -> str:
    """XHTML to text, a line per block: what is on one line matters to the edition reading (Q6)."""
    s = re.sub(r"(?is)<(script|style|head)\b.*?</\1\s*>", " ", markup)
    s = re.sub(r"(?i)<br\b[^>]*>|</(p|div|h[1-6]|li|tr|section|title|dc:\w+|td)\s*>", "\n", s)
    s = html.unescape(re.sub(r"<[^>]+>", " ", s))
    return "\n".join(l for l in (re.sub(r"\s+", " ", line).strip() for line in s.splitlines()) if l)


def epub_parts(path: Path) -> tuple[dict, str]:
    """An EPUB's metadata (title, creators, identifiers, publisher, date) and the text of its first documents in
    reading order ({}, "" when it cannot be read). Read with plain patterns, never an XML parser: no entity is
    expanded, and every entry is read up to a cap."""
    meta: dict = {}
    texts: list[str] = []
    try:
        with zipfile.ZipFile(path) as z:
            if len(z.infolist()) > EPUB_ENTRIES:
                return {}, ""
            container = _entry(z, "META-INF/container.xml").decode("utf-8", "replace")
            m = re.search(r"<(?:\w+:)?rootfile\b[^>]*>", container, re.I)
            opf_name = _attr(m.group(0), "full-path") if m else ""
            if not opf_name:
                return {}, ""
            opf = _entry(z, opf_name).decode("utf-8", "replace")
            block = re.search(r"(?is)<(?:\w+:)?metadata\b.*?</(?:\w+:)?metadata\s*>", opf)
            md = block.group(0) if block else opf
            for key in ("title", "creator", "identifier", "publisher", "date"):
                values = [_plain(v) for v in re.findall(
                    r"(?is)<dc:" + key + r"\b[^>]*>(.*?)</dc:" + key + r"\s*>", md)]
                meta[key] = [v for v in values if v]
            manifest = {}
            for tag in re.findall(r"(?is)<(?:\w+:)?item\b[^>]*>", opf):
                manifest[_attr(tag, "id")] = (_attr(tag, "href"), _attr(tag, "media-type"))
            base = posixpath.dirname(opf_name)
            names = set(z.namelist())
            chars = 0
            for tag in re.findall(r"(?is)<(?:\w+:)?itemref\b[^>]*>", opf)[:EPUB_DOCS]:
                href, mtype = manifest.get(_attr(tag, "idref"), ("", ""))
                if not href or (mtype and "html" not in mtype and "xml" not in mtype):
                    continue
                name = posixpath.normpath(posixpath.join(base, unquote(href.split("#")[0])))
                if name not in names:
                    continue
                text = _plain(_entry(z, name).decode("utf-8", "replace"))
                texts.append(text)
                chars += len(text)
                if chars > TEXT_CHARS:
                    break
    except (OSError, zipfile.BadZipFile, KeyError, ValueError, RuntimeError, NotImplementedError, EOFError):
        return meta, "\n".join(texts)[:TEXT_CHARS]
    return meta, "\n".join(texts)[:TEXT_CHARS]


def epub_text(path: Path) -> str:
    """An EPUB as text for the edition reading (Q6 and F3): its metadata lines, then its first documents."""
    return _epub_joined(*epub_parts(path))


def _epub_joined(meta: dict, body: str) -> str:
    lines = [v for key in ("title", "identifier", "publisher", "date") for v in meta.get(key, [])]
    return "\n".join([*lines, body]).strip()


def _pdf_title(path: Path) -> str:
    try:
        from pypdf import PdfReader
        info = PdfReader(str(path)).metadata
        return str(info.title).strip() if info and info.title else ""
    except Exception:  # noqa: BLE001 - an unreadable PDF has no title
        return ""


# A metadata title that names no work: the tool or file that made the PDF.
JUNK_TITLES = re.compile(r"(?i)^(untitled|microsoft word\b|document\d*|title|\S+\.(docx?|pdf|tex|indd|rtf))\b")


def _first_line(text: str) -> str:
    for line in text.splitlines():
        line = line.strip()
        if len(re.findall(r"[^\W\d_]{2,}", line)) >= 2 and len(line) <= TITLE_CHARS:
            return line
    return ""


# -- ISBNs --------------------------------------------------------------------------------------------------------

def _isbn10_ok(d: str) -> bool:
    return sum((10 - i) * (10 if c in "Xx" else int(c)) for i, c in enumerate(d)) % 11 == 0


def _isbn13_digit(d12: str) -> str:
    return str((10 - sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(d12)) % 10) % 10)


def isbn13(value: str | None) -> str | None:
    """An ISBN as 13 digits (an ISBN-10 converted), or None when it is not one (a checksum that fails)."""
    d = re.sub(r"[^0-9Xx]", "", str(value or ""))
    if len(d) == 10 and re.fullmatch(r"\d{9}[\dXx]", d) and _isbn10_ok(d):
        core = "978" + d[:9]
        return core + _isbn13_digit(core)
    if len(d) == 13 and d.isdigit() and d.startswith(("978", "979")) and _isbn13_digit(d[:12]) == d[12]:
        return d
    return None


# "ISBN 978-0-13-468599-1", "ISBN-10: 0-13-468599-X", "urn:isbn:9780134685991", or a bare 978/979 number
ISBN_PATTERNS = (
    re.compile(r"(?i)\bisbn(?:[- ]?1[03])?\s*[:#]?\s*((?:\d[\s\-‐-–]?){9}[\dXx](?:[\s\-‐-–]?\d){0,3})"),
    re.compile(r"(?<![\d\-])(97[89](?:[\s\-‐-–]?\d){10})(?![\d\-])"),
)


def isbns_in(text: str) -> list[str]:
    out: list[str] = []
    for pattern in ISBN_PATTERNS:
        for m in pattern.finditer(text or ""):
            raw = re.sub(r"[^0-9Xx]", "", m.group(1))
            for cand in (raw, raw[:10], raw[:13]):         # "ISBN 0134685997 (pbk.)" or a number run on
                n = isbn13(cand) if len(cand) in (10, 13) else None
                if n:
                    if n not in out:
                        out.append(n)
                    break
    return out


# -- the imprint ---------------------------------------------------------------------------------------------------

_YEAR = r"((?:1[5-9]|20)\d{2})"
COPYRIGHT_LINE = re.compile(r"(?im)^.*(?:©|\(c\)|\bcopyright\b).*$")
PUBLISHER_PATTERNS = (
    re.compile(r"(?im)\bpublished\s+by\s+(?:the\s+)?([^\n,;.]{3,80})"),
    re.compile(r"(?im)^\s*publisher\s*[:\-]\s*([^\n,;]{3,80})"),
    # "© 2019 Pearson Education, Inc." / "Copyright © 2011, 2008 by John Wiley & Sons"
    re.compile(r"(?im)(?:©|\(c\)|\bcopyright\b)[\s©]*(?:(?:1[5-9]|20)\d{2}[\s,\-–]*)+(?:by\s+)?([^\n,;.]{3,80})"),
)
NOT_PUBLISHER = re.compile(r"(?i)^(all rights|the author|the authors|the editors?|author|reserved)\b")
PUBLISHED_YEAR = re.compile(r"(?i)\b(?:first\s+)?published\s+(?:in\s+)?(?:[a-z]+\s+)?" + _YEAR + r"\b")


def imprint(text: str) -> tuple[str, int | None]:
    """The publisher and the year a copyright page states ("", None when it states none). The year is the latest
    on a copyright line (a new edition keeps the earlier ones: "© 2011, 2008, 2005"), else a "published" year."""
    publisher = ""
    for pattern in PUBLISHER_PATTERNS:
        for m in pattern.finditer(text or ""):
            cand = re.sub(r"\s+", " ", m.group(1)).strip(" .-–:")
            cand = re.split(r"(?i)\s+all rights reserved", cand)[0].strip(" .-–:")
            if cand and not NOT_PUBLISHER.match(cand) and re.search(r"[^\W\d_]{2}", cand):
                publisher = cand
                break
        if publisher:
            break
    years = [int(y) for line in COPYRIGHT_LINE.findall(text or "") for y in re.findall(r"\b" + _YEAR + r"\b", line)]
    if not years:
        years = [int(m.group(1)) for m in PUBLISHED_YEAR.finditer(text or "")][:1]
    return publisher, (max(years) if years else None)


DOI_IN_TEXT = re.compile(r"\b(10\.\d{4,9}/[^\s\"<>]+)")
ARXIV_IN_TEXT = re.compile(r"(?i)\barxiv\s*:\s*(\d{4}\.\d{4,5})(?:v\d+)?")


def read_file(path: Path) -> Reading:
    """Everything the file says about itself, from its own first pages and metadata."""
    from .library import norm_arxiv, norm_doi
    path = Path(path)
    r = Reading()
    meta: dict = {}
    if path.suffix.lower() == ".pdf":
        r.read_from, r.text = "pdf", filecheck.file_text(path)       # pdf_text: the metadata title, then the pages
        r.title = _pdf_title(path)
        lines = r.text.split("\n", 1)
        r.body = lines[1] if r.title and len(lines) > 1 and lines[0] == re.sub(r"\s+", " ", r.title).strip() \
            else ("" if r.title and r.text.strip() == re.sub(r"\s+", " ", r.title).strip() else r.text)
    elif is_epub(path):
        meta, r.body = epub_parts(path)
        r.read_from, r.text = "epub", _epub_joined(meta, r.body)
        r.title = (meta.get("title") or [""])[0]
    else:
        r.text = r.body = filecheck.file_text(path)
        r.read_from = "text"
    if not r.readable and not r.text.strip():
        r.read_from = "none"
    if JUNK_TITLES.match(r.title or ""):
        r.title = ""
    r.title = (r.title or _first_line(r.body))[:TITLE_CHARS]
    # From the pages only: a PDF's metadata title is whatever whoever made the file typed (a label, not proof). An
    # EPUB's package metadata is the publication's own: its identifiers, publisher and date count.
    r.editions = sorted(filecheck.editions_in(r.body))
    isbns = [n for v in meta.get("identifier", []) if (n := isbn13(re.sub(r"(?i)^urn:isbn:", "", v)))]
    r.isbns = list(dict.fromkeys([*isbns, *isbns_in(r.body)]))
    r.publisher, r.year = imprint(r.body)
    if meta.get("publisher"):
        r.publisher = meta["publisher"][0][:80]
    if meta.get("date") and (m := re.search(r"\b" + _YEAR + r"\b", meta["date"][0])):
        r.year = int(m.group(1))
    r.dois = list(dict.fromkeys(norm_doi(m.group(1).rstrip(".,;)]")) for m in DOI_IN_TEXT.finditer(r.body)))
    r.arxivs = list(dict.fromkeys(norm_arxiv(m.group(1)) for m in ARXIV_IN_TEXT.finditer(r.body)))
    return r


# -- the citation asked for, and the checks ---------------------------------------------------------------------

@dataclass
class Citation:
    """What the task asked for (the save_to_library arguments, a hand-off's expected file)."""
    title: str = ""
    edition: str = ""
    isbn: str = ""
    doi: str = ""
    arxiv: str = ""


CONFIRMED, DISAGREES, UNSTATED, UNREADABLE = "confirmed", "disagrees", "unstated", "unreadable"


@dataclass(frozen=True)
class Finding:
    status: str
    note: str = ""


def _ord(n: int) -> str:
    return filecheck._ordinal(n)


def check_title(asked: Citation, r: Reading) -> Finding | None:
    if not asked.title.strip():
        return None
    if not r.readable:
        return Finding(UNREADABLE)                       # a metadata title alone is not the file's pages
    if filecheck.title_in_text(asked.title, r.body, 0.8):
        return Finding(CONFIRMED)
    opening = _first_line(r.body) or re.sub(r"\s+", " ", r.body)[:OPENING_CHARS]
    return Finding(DISAGREES, f"the file's first pages do not name the title asked ({asked.title!r}); "
                              f"they begin {opening[:OPENING_CHARS]!r}")


def check_edition(asked: Citation, r: Reading) -> Finding | None:
    words = asked.edition.strip()
    if not words:
        return None
    if not r.readable:
        return Finding(UNREADABLE)
    wanted = filecheck.edition_number(words)
    if wanted is None:                                   # a named edition ("international edition"): its words
        said = re.sub(r"\W+", " ", filecheck._fold(words)).strip()
        hit = said and re.search(r"\b" + re.escape(said) + r"\b", re.sub(r"\W+", " ", filecheck._fold(r.body)))
        return Finding(CONFIRMED) if hit else Finding(UNSTATED, f"the file does not name the edition asked ({words})")
    if wanted in r.editions:
        return Finding(CONFIRMED)
    if r.editions:
        return Finding(DISAGREES, f"the file names the {', '.join(_ord(n) for n in r.editions)} edition, "
                                  f"not the {_ord(wanted)} asked")
    return Finding(UNSTATED, f"the file names no edition (the {_ord(wanted)} was asked)")


def check_isbn(asked: Citation, r: Reading) -> Finding | None:
    if not asked.isbn.strip():
        return None
    want = isbn13(asked.isbn)
    if not r.readable and not r.isbns:
        return Finding(UNREADABLE)
    if want and want in r.isbns:
        return Finding(CONFIRMED)
    if r.isbns:
        return Finding(DISAGREES, f"the file names ISBN {', '.join(r.isbns)}, not {asked.isbn.strip()} asked "
                                  "(another edition or another format)")
    return Finding(UNSTATED, f"the file names no ISBN ({asked.isbn.strip()} was asked)")


LABELS = {"doi": "DOI", "arxiv": "arXiv id"}


def _identifier(kind: str, norm: Callable[[str], str | None], found: Callable[[Reading], list[str]]):
    def check(asked: Citation, r: Reading) -> Finding | None:
        value = getattr(asked, kind).strip()
        if not value:
            return None
        if not r.readable:
            return Finding(UNREADABLE)
        if norm(value) in found(r):
            return Finding(CONFIRMED)
        return Finding(UNSTATED, f"the file's first pages do not state the {LABELS[kind]} {value}")
    return check


def _norm_doi(v: str) -> str | None:
    from .library import norm_doi
    return norm_doi(v)


def _norm_arxiv(v: str) -> str | None:
    from .library import norm_arxiv
    return norm_arxiv(v)


@dataclass(frozen=True)
class Check:
    name: str                     # the citation's field
    identifies: bool              # a confirmed value identifies the work (an ISBN, a DOI): enough for "high"
    judge: Callable[[Citation, Reading], Finding | None]     # None: the field was not asked
    meaning: str


# One entry per field of the citation that the file can confirm. A new field: one entry, and the field on Citation.
CHECKS: tuple[Check, ...] = (
    Check("title", False, check_title, "the title asked, in the file's metadata or first pages"),
    Check("edition", False, check_edition, "the edition asked, among the editions the file names (Q6's reading)"),
    Check("isbn", True, check_isbn, "the ISBN asked, among the ISBNs the file names (another one disagrees)"),
    Check("doi", True, _identifier("doi", _norm_doi, lambda r: r.dois),
          "the DOI asked, in the file's first pages (never a disagreement: a paper cites others)"),
    Check("arxiv", True, _identifier("arxiv", _norm_arxiv, lambda r: r.arxivs),
          "the arXiv id asked, in the file's first pages (never a disagreement)"),
)


def label_flags(label: str, r: Reading) -> list[str]:
    """A source's label is a hint only: it never confirms anything, and one that names another edition or ISBN
    than the file is flagged as a mislabel."""
    label = (label or "").strip()
    if not label or not r.readable:
        return []
    out = []
    said = sorted(filecheck.editions_in(label))
    if said and r.editions and not set(said) & set(r.editions):
        out.append(f"mislabelled: the source's label says the {', '.join(_ord(n) for n in said)} edition, "
                   f"the file names the {', '.join(_ord(n) for n in r.editions)}")
    isbns = isbns_in(label) or [n for n in [isbn13(label)] if n]
    if isbns and r.isbns and not set(isbns) & set(r.isbns):
        out.append(f"mislabelled: the source's label gives ISBN {', '.join(isbns)}, the file names "
                   f"{', '.join(r.isbns)}")
    return out


# -- the source class -----------------------------------------------------------------------------------------

@dataclass(frozen=True)
class SourceClass:
    name: str
    meaning: str
    trusted: bool                     # a copy from here is the work as published (it may make a confidence high)
    hosts: tuple[str, ...] = ()       # built-in domains (a subdomain matches); never a shadow library's
    patterns: tuple[str, ...] = ()    # host name forms (regular expressions over the host)
    env: str | None = None            # the person's own list of domains for this class (comma-separated)
    declarable: bool = False          # the model may declare it for a host no entry knows (it lowers trust only)


SOURCE_CLASSES: tuple[SourceClass, ...] = (
    SourceClass("person", "a file a person dropped for a hand-off (S6)", False),
    SourceClass("preprint", "a preprint server: the authors' version", True,
                hosts=("arxiv.org", "biorxiv.org", "medrxiv.org", "chemrxiv.org", "ssrn.com", "osf.io",
                       "preprints.org", "researchsquare.com", "eartharxiv.org", "techrxiv.org", "psyarxiv.com"),
                env="SCOUT_PREPRINT_HOSTS"),
    SourceClass("repository", "an open repository or archive (subject, institutional, data)", True,
                hosts=("europepmc.org", "ncbi.nlm.nih.gov", "zenodo.org", "figshare.com", "hal.science",
                       "archives-ouvertes.fr", "core.ac.uk", "datadryad.org", "dataverse.org", "handle.net",
                       "jstor.org", "semanticscholar.org", "doaj.org", "openaire.eu"),
                patterns=(r"^(eprints|repository|repositorio|dspace|scholarworks|digitalcommons|research-repository|"
                          r"opus|edoc|kops|pure|ir)\.",),
                env="SCOUT_REPOSITORY_HOSTS"),
    SourceClass("publisher", "the publisher's own site", True,
                hosts=("springer.com", "nature.com", "sciencedirect.com", "elsevier.com", "wiley.com",
                       "tandfonline.com", "sagepub.com", "oup.com", "cambridge.org", "ieee.org", "acm.org",
                       "mdpi.com", "frontiersin.org", "plos.org", "pnas.org", "science.org", "cell.com",
                       "degruyter.com", "aps.org", "iop.org", "rsc.org", "acs.org", "bmj.com", "thelancet.com",
                       "nejm.org", "jamanetwork.com", "karger.com", "thieme-connect.com", "emerald.com", "brill.com",
                       "routledge.com", "pearson.com", "mheducation.com", "cengage.com", "oreilly.com",
                       "manning.com", "nostarch.com", "mitpress.mit.edu", "press.princeton.edu", "ucpress.edu",
                       "yalebooks.com", "hup.harvard.edu", "apress.com", "aip.org", "ams.org", "siam.org",
                       "annualreviews.org", "biomedcentral.com", "hindawi.com", "peerj.com", "elifesciences.org"),
                env="SCOUT_PUBLISHER_HOSTS"),
    SourceClass("shadow-library", "a shadow library: an unofficial copy (never listed in the repository: the "
                                  "person's own list, or the model's declaration)", False,
                env="SCOUT_SHADOW_LIBRARY_HOSTS", declarable=True),
    SourceClass("web", "any other site: who published the copy is not known", False, declarable=True),
)
CLASSES = {c.name: c for c in SOURCE_CLASSES}


def _env_domains(var: str) -> list[str]:
    out = []
    for raw in (os.getenv(var) or "").split(","):
        if raw.strip():
            try:
                out.append(normalize_domain(raw.strip()))
            except SiteError:
                continue                     # a value that is no domain matches nothing
    return out


def source_class(url: str | None, *, origin: str = "", declared: str = "") -> tuple[SourceClass, str]:
    """The class of the place a file came from, and how it was decided. The person's own lists come first, then
    the built-in hosts; a host no entry knows takes the model's declaration only for a class that is not trusted."""
    if origin == "person":
        return CLASSES["person"], "a hand-off drop"
    host = host_of(url or "") or ""
    if host:
        for c in SOURCE_CLASSES:
            if c.env and any(host_matches(host, d) for d in _env_domains(c.env)):
                return c, f"{host} is in {c.env}"
        for c in SOURCE_CLASSES:
            if any(host_matches(host, d) for d in c.hosts) or any(re.search(p, host) for p in c.patterns):
                return c, f"{host} is a known {c.name} host"
    d = CLASSES.get((declared or "").strip().lower())
    if d is not None and d.declarable:
        return d, "declared by the model"
    return CLASSES["web"], (f"{host} is not a known host" if host else "no source URL")


# -- the confidence -------------------------------------------------------------------------------------------------

@dataclass
class Facts:
    """What the confidence rules read."""
    reading: Reading
    findings: dict[str, Finding]
    source: SourceClass
    published_hash: bool
    mislabels: list[str]

    def any(self, status: str) -> bool:
        return any(f.status == status for f in self.findings.values())

    @property
    def identified(self) -> bool:
        return any(self.findings.get(c.name, Finding(UNSTATED)).status == CONFIRMED for c in CHECKS if c.identifies)


@dataclass(frozen=True)
class ConfidenceRule:
    name: str
    level: str                        # high | medium | low
    applies: Callable[[Facts], bool]
    why: Callable[[Facts], str]


def _unstated(f: Facts) -> str:
    left = [k for k, v in f.findings.items() if v.status != CONFIRMED]
    return ", ".join(left) or "nothing"


CONFIDENCE_RULES: tuple[ConfidenceRule, ...] = (
    ConfidenceRule("disagrees", "low", lambda f: f.any(DISAGREES),
                   lambda f: "the file disagrees with the citation asked for: "
                             + "; ".join(v.note for v in f.findings.values() if v.status == DISAGREES)),
    ConfidenceRule("unreadable-hash", "medium", lambda f: not f.reading.readable and f.published_hash,
                   lambda f: "no text could be read from the file, but it matches the hash its source published"),
    ConfidenceRule("unreadable", "low", lambda f: not f.reading.readable,
                   lambda f: "no text could be read from the file: nothing in it confirms the citation"),
    ConfidenceRule("confirmed", "high",
                   lambda f: bool(f.findings) and not any(v.status != CONFIRMED for v in f.findings.values())
                   and (f.identified or f.published_hash or f.source.trusted),
                   lambda f: "the file's own text confirms " + ", ".join(f.findings)
                             + (" (and the hash its source published)" if f.published_hash else "")),
    ConfidenceRule("confirmed-untrusted", "medium",
                   lambda f: bool(f.findings) and not any(v.status != CONFIRMED for v in f.findings.values()),
                   lambda f: "the file's own text confirms " + ", ".join(f.findings)
                             + f", but it comes from a {f.source.name} source and no identifier (ISBN, DOI) "
                               "confirms it"),
    ConfidenceRule("title-only", "medium",
                   lambda f: f.findings.get("title", Finding(UNSTATED)).status == CONFIRMED or f.identified,
                   lambda f: f"the file confirms part of the citation; not stated in it: {_unstated(f)}"),
    ConfidenceRule("nothing", "low", lambda f: True,
                   lambda f: f"nothing the task asked for is stated in the file ({_unstated(f)})"),
)


def confidence(facts: Facts) -> tuple[str, str, str]:
    for rule in CONFIDENCE_RULES:
        if rule.applies(facts):
            return rule.level, rule.name, rule.why(facts)
    raise AssertionError("the last confidence rule always applies")


# -- the proof -----------------------------------------------------------------------------------------------------

# A Download field that holds the hash its source published (F1); the proof only compares it with the file's own.
PUBLISHED_HASH_FIELDS = ("published_sha256", "expected_sha256")


def published_match(download: Any) -> bool:
    """Whether the file matched a hash its source published (F1): the Download's own claim, compared here again.
    F1 keeps the hash that matched as `Download.published_hash` ({algorithm, value, source}); a SHA-256 is compared
    with the file's own again, a SHA-512 was compared by F1 with the bytes themselves."""
    have = getattr(download, "sha256", None)
    ph = getattr(download, "published_hash", None)
    if isinstance(ph, dict) and ph.get("value"):
        if str(ph.get("algorithm") or "").lower() != "sha256":
            return True
        return bool(have) and str(ph["value"]).strip().lower() == str(have).lower()
    for name in PUBLISHED_HASH_FIELDS:
        want = getattr(download, name, None)
        if want and have and str(want).strip().lower() == str(have).lower():
            return True
    return False


def build(path: Path, asked: Citation, *, sha256: str | None = None, url: str | None = None, origin: str = "",
          declared_class: str = "", label: str = "", published_hash: bool = False) -> dict:
    """The proof of one file against the citation asked for: the `proof` field of its library item."""
    from .library import sha256_file
    r = read_file(Path(path))
    findings = {c.name: f for c in CHECKS if (f := c.judge(asked, r)) is not None}
    cls, how = source_class(url, origin=origin, declared=declared_class)
    mislabels = label_flags(label, r)
    level, rule, why = confidence(Facts(r, findings, cls, published_hash, mislabels))
    flags = [f.note for f in findings.values() if f.status == DISAGREES] + mislabels
    if not r.readable:
        flags.append("no text could be read from the file: its title, edition and ISBN are not confirmed")
    out = {
        "read_from": r.read_from,
        "sha256": sha256 or sha256_file(Path(path)),
        "published_hash": published_hash or None,
        "source_class": cls.name,
        "source_class_from": how,
        "title": r.title or None,
        "editions": r.editions or None,
        "isbns": r.isbns or None,
        "publisher": r.publisher or None,
        "year": r.year,
        "asked": {k: v for k, v in vars(asked).items() if v} or None,
        "checks": {k: f.status for k, f in findings.items()} or None,
        "label": label.strip()[:300] or None,
        "confidence": level,
        "confidence_rule": rule,
        "confidence_why": why[:600],
        "flags": flags or None,
    }
    return {k: v for k, v in out.items() if v not in (None, [], "", {})}


def for_model(proof: dict) -> dict:
    """What the model is told when it files the item: the confidence, the checks and the flags."""
    out = {k: proof[k] for k in ("confidence", "confidence_why", "checks", "flags", "editions", "isbns",
                                 "source_class") if proof.get(k)}
    if proof.get("flags"):
        out["next"] = ("The file disagrees with the citation or could not be read: it is flagged in the item and in "
                       "the report. Look for the copy the task asked for (the right edition) if it matters.")
    return out


def report_section(files: list[str]) -> str:
    """Every item of the task whose proof has a flag or a low confidence, for its report (computed, not claimed)."""
    from .library import read_front_matter
    lines = []
    for f in files:
        try:
            meta = read_front_matter(Path(f))
        except (OSError, ValueError):
            continue
        p = meta.get("proof") if isinstance(meta.get("proof"), dict) else None
        if not p or not (p.get("flags") or p.get("confidence") == "low"):
            continue
        why = "; ".join(p.get("flags") or []) or p.get("confidence_why", "")
        lines.append(f"- {meta.get('title') or Path(f).stem} ({Path(f).name}): confidence {p.get('confidence')}: "
                     f"{why}"[:700])
    return ("\n\n_Proof from the files (read from each file's own pages, never from a label):_\n"
            + "\n".join(lines)) if lines else ""
