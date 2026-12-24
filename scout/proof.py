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
import struct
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
EPUB_DIRECTORY_BYTES = 2 << 20  # nor one whose directory is larger (checked before zipfile builds any entry)
TITLE_CHARS = 200
OPENING_CHARS = 160           # the start of the file's text quoted when the title asked is not in it


# -- reading: what the file says about itself --------------------------------------------------------------------

@dataclass
class Reading:
    """What one file states about itself. `read_from` is how it was read: pdf, epub, text, or none. Every text in it
    was scrubbed of the task's secrets when it was read (`read_file(scrub=)`), before any check quotes it."""
    read_from: str = "none"
    text: str = ""                         # everything read: the metadata lines, then the pages
    body: str = ""                         # the pages alone (a PDF's or EPUB's metadata is not its text)
    pages: list[str] = field(default_factory=list)          # the body, a page (an EPUB: a document) each
    title: str = ""                        # the file's own title as recorded: its metadata, else its first line
    package_title: str = ""                # an EPUB's package title: the publication's own metadata
    title_page: str = ""                   # an EPUB's title page heading, when the first page with text has one
    editions: list[int] = field(default_factory=list)       # the editions the file names as its own
    other_editions: dict[int, str] = field(default_factory=dict)   # named, but not as its own: where
    edition_conflict: bool = False         # it names several as its own and does not say which it is
    isbns: list[str] = field(default_factory=list)          # its own ISBN-13s, checksums checked
    other_isbns: dict[str, str] = field(default_factory=dict)      # given, but for another book or edition: where
    unsure_isbns: dict[str, str] = field(default_factory=dict)     # given beside an edition the file leaves open
    publisher: str = ""
    year: int | None = None
    dois: list[str] = field(default_factory=list)          # its own: the metadata, the title block, page 1's
    arxivs: list[str] = field(default_factory=list)        # header or footer (never a cited one)

    @property
    def readable(self) -> bool:
        """Whether the file's own pages hold any text (a scan without a text layer holds none)."""
        return bool(re.search(r"\w{3}", self.body))


def _directory_ok(path: Path) -> bool:
    """Whether a zip's central directory is small enough to load, read from its end record before anything is built
    (zipfile builds every entry when it opens a file): at most EPUB_ENTRIES entries in at most EPUB_DIRECTORY_BYTES."""
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            n = min(size, 22 + 0xFFFF)
            f.seek(size - n)
            tail = f.read(n)
            i = tail.rfind(b"PK\x05\x06")
            if i < 0 or len(tail) - i < 22:
                return False
            entries, cd_size = struct.unpack("<HI", tail[i + 10:i + 16])
            if entries == 0xFFFF or cd_size == 0xFFFFFFFF:          # ZIP64: its own end record says
                loc = tail[i - 20:i] if i >= 20 else b""
                if not loc.startswith(b"PK\x06\x07"):
                    return False
                f.seek(struct.unpack("<Q", loc[8:16])[0])
                rec = f.read(56)
                if not rec.startswith(b"PK\x06\x06") or len(rec) < 56:
                    return False
                entries, cd_size = struct.unpack("<QQ", rec[32:48])
    except (OSError, struct.error, ValueError):
        return False
    return entries <= EPUB_ENTRIES and cd_size <= EPUB_DIRECTORY_BYTES


def _open_zip(path: Path) -> zipfile.ZipFile:
    """A zip opened only once its directory passed `_directory_ok` (else ValueError); its entries counted again."""
    if not _directory_ok(Path(path)):
        raise ValueError("the archive's directory is too large or unreadable")
    z = zipfile.ZipFile(path)
    if len(z.infolist()) > EPUB_ENTRIES:
        z.close()
        raise ValueError("the archive has too many entries")
    return z


def is_epub(path: Path) -> bool:
    if path.suffix.lower() == ".epub":
        return True
    try:
        with _open_zip(path) as z:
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


HEADING = re.compile(r"(?is)<h([1-2])\b[^>]*>(.*?)</h\1\s*>")


def epub_docs(path: Path) -> tuple[dict, list[str]]:
    """An EPUB's package metadata (title, creators, identifiers, publisher, date; and `headings`: the first heading
    of each document read, for the title page) and the text of its first documents in reading order, one entry each,
    at most TEXT_CHARS in all ({}, [] when it cannot be read). Read with plain patterns, never an XML parser: no
    entity is expanded; the archive's directory is checked before it is loaded, and every entry is read up to a
    cap."""
    meta: dict = {}
    texts: list[str] = []
    try:
        with _open_zip(path) as z:
            container = _entry(z, "META-INF/container.xml").decode("utf-8", "replace")
            m = re.search(r"<(?:\w+:)?rootfile\b[^>]*>", container, re.I)
            opf_name = _attr(m.group(0), "full-path") if m else ""
            if not opf_name:
                return {}, []
            opf = _entry(z, opf_name).decode("utf-8", "replace")
            block = re.search(r"(?is)<(?:\w+:)?metadata\b.*?</(?:\w+:)?metadata\s*>", opf)
            md = block.group(0) if block else opf
            for key in ("title", "creator", "identifier", "publisher", "date"):
                values = [_plain(v) for v in re.findall(
                    r"(?is)<dc:" + key + r"\b[^>]*>(.*?)</dc:" + key + r"\s*>", md)]
                meta[key] = [v for v in values if v]
            meta["headings"] = []
            manifest = {}
            for tag in re.findall(r"(?is)<(?:\w+:)?item\b[^>]*>", opf):
                manifest[_attr(tag, "id")] = (_attr(tag, "href"), _attr(tag, "media-type"))
            base = posixpath.dirname(opf_name)
            names = set(z.namelist())
            left = TEXT_CHARS
            for tag in re.findall(r"(?is)<(?:\w+:)?itemref\b[^>]*>", opf)[:EPUB_DOCS]:
                href, mtype = manifest.get(_attr(tag, "idref"), ("", ""))
                if not href or (mtype and "html" not in mtype and "xml" not in mtype):
                    continue
                name = posixpath.normpath(posixpath.join(base, unquote(href.split("#")[0])))
                if name not in names:
                    continue
                markup = _entry(z, name).decode("utf-8", "replace")
                h = HEADING.search(markup)
                meta["headings"].append(_plain(h.group(2)).replace("\n", " ").strip()[:TITLE_CHARS] if h else "")
                text = _plain(markup)[:left]
                texts.append(text)
                left -= len(text) + 1
                if left <= 0:
                    break
    except (OSError, zipfile.BadZipFile, KeyError, ValueError, RuntimeError, NotImplementedError, EOFError):
        return meta, texts
    return meta, texts


def epub_parts(path: Path) -> tuple[dict, str]:
    """An EPUB's metadata and the text of its first documents as one text (`epub_docs`)."""
    meta, docs = epub_docs(path)
    return meta, "\n".join(docs)[:TEXT_CHARS]


def epub_text(path: Path) -> str:
    """An EPUB as text for the edition reading (Q6 and F3): its metadata lines, then its first documents."""
    return _epub_joined(*epub_parts(path))


def _epub_joined(meta: dict, body: str) -> str:
    lines = [v for key in ("title", "identifier", "publisher", "date") for v in meta.get(key, [])]
    return "\n".join([*lines, body]).strip()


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


# "ISBN 978-0-13-468599-1", "ISBN-10: 0-13-468599-X", "urn:isbn:9780134685991", or a bare 978/979 number. A token
# is read whole: 13 digits or 10, as its label states; one that fails its checksum is no ISBN (never a prefix of it).
_SEP = r"[\s\-‐-–]?"
_D13 = r"\d(?:" + _SEP + r"\d){12}"
_D10 = r"\d(?:" + _SEP + r"\d){8}" + _SEP + r"[\dXx]"
ISBN_LABELLED = re.compile(r"(?i)\bisbn(?:[- ]?(1[03]))?\s*[:#]?\s*(" + _D13 + "|" + _D10 + r")(?!" + _SEP + r"[\dXx])")
ISBN_BARE = re.compile(r"(?<![\d\-])(97[89](?:" + _SEP + r"\d){10})(?![\d\-])")


def isbns_in(text: str) -> list[str]:
    out: list[str] = []
    for m in ISBN_LABELLED.finditer(text or ""):
        digits = re.sub(r"[^0-9Xx]", "", m.group(2))
        if m.group(1) and len(digits) != int(m.group(1)):
            continue                                  # "ISBN-13:" over 10 digits, or "ISBN-10:" over 13
        if (n := isbn13(digits)) and n not in out:
            out.append(n)
    for m in ISBN_BARE.finditer(text or ""):
        if (n := isbn13(m.group(1))) and n not in out:
            out.append(n)
    return out


ISBN_LABEL_ALONE = re.compile(r"(?i)\bisbn(?:[- ]?1[03])?\s*[:#]?\s*$")


def _isbn_lines(text: str) -> list[str]:
    """The text's lines, a line that ends with an ISBN label joined with the next (the number below its label)."""
    out: list[str] = []
    for line in (text or "").splitlines():
        if out and ISBN_LABEL_ALONE.search(out[-1]):
            out[-1] += " " + line
        else:
            out.append(line)
    return out


def _isbns_by_context(text: str, ed: filecheck.Editions) -> tuple[list[str], dict[str, str], dict[str, str]]:
    """The ISBNs a text gives, by their line: its own; another book's or edition's (an advertisement, a line that
    names only an edition the file is not), with where; and those beside an edition the file leaves open."""
    lines = _isbn_lines(text)
    advert = filecheck.advert_lines(lines)
    own: list[str] = []
    other: dict[str, str] = {}
    unsure: dict[str, str] = {}
    for i, line in enumerate(lines):
        for n in isbns_in(line):
            near = filecheck.editions_in(line)
            if i in advert:
                other.setdefault(n, "where it advertises other books")
            elif near and ed.own and not near & set(ed.own):
                other.setdefault(n, f"beside the {_ords(near)} edition, which the file is not "
                                    f"(it names the {_ords(ed.own)} as its own)")
            elif near and ed.conflict:
                unsure.setdefault(n, f"beside the {_ords(near)} edition, and the file names the {_ords(ed.own)} "
                                     "editions without saying which it is")
            elif n not in own:
                own.append(n)
    for n in own:
        other.pop(n, None)
        unsure.pop(n, None)
    return own, other, unsure


def _ords(ns) -> str:
    return ", ".join(filecheck._ordinal(n) for n in sorted(ns))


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
# A document's own identifier: on a line of its own title block (a PDF's first page, an EPUB's or a text file's first
# lines), the identifier last on its line after its label ("doi:", "https://doi.org/") and at most a short header
# before it ("J. Energy 12 (2020) 1-20"), or arXiv's stamp; never a sentence, a reference or a list entry.
OWN_DOI_LINE = re.compile(r"(?i)(?:^|[\s,;|])(?:doi\s*:?\s*|https?://(?:dx\.)?doi\.org/)(10\.\d{4,9}/[^\s\"<>]+?)"
                          r"[.,;]?\s*$")
OWN_ARXIV_LINE = re.compile(r"(?i)^\s*arxiv\s*:\s*(\d{4}\.\d{4,5})(?:v\d+)?(?:\s+\[[^\]]{1,24}\])?"
                            r"(?:\s+\d{1,2}\s+[a-z]{3,9}\.?\s+\d{4})?\s*$")
CITING = re.compile(r"(?i)\bet\s+al\b|\bcf\.|\bsee\b|\bin\s+press\b|^\s*(?:\[\d{1,3}\]|\d{1,3}[.)]\s)|"
                    r"\breferences\b|\bbibliography\b|\bcited\b")
HEADER_WORDS = 6               # letter words a header line may hold before its identifier
TITLE_BLOCK_LINES = 40         # of an EPUB's first documents or a text file: its title block


def _own_identifiers(lines: list[str], meta_values: list[str]) -> tuple[list[str], list[str]]:
    """The DOIs and arXiv ids a document states as its own: in its metadata, or on a line of its title block that
    holds nothing but a short header and the identifier (OWN_DOI_LINE, OWN_ARXIV_LINE)."""
    from .library import norm_arxiv, norm_doi
    dois: list[str] = []
    arxivs: list[str] = []
    for v in meta_values:
        dois += [norm_doi(m.group(1).rstrip(".,;)]")) for m in DOI_IN_TEXT.finditer(v)]
        arxivs += [norm_arxiv(m.group(1)) for m in ARXIV_IN_TEXT.finditer(v)]
    for line in lines:
        if CITING.search(line) or len(DOI_IN_TEXT.findall(line)) + len(ARXIV_IN_TEXT.findall(line)) != 1:
            continue
        if (m := OWN_DOI_LINE.search(line)) and len(re.findall(r"[^\W\d_]{2,}", line[:m.start()])) <= HEADER_WORDS:
            dois.append(norm_doi(m.group(1).rstrip(".,;)]")))
        elif m := OWN_ARXIV_LINE.match(line):
            arxivs.append(norm_arxiv(m.group(1)))
    return list(dict.fromkeys(d for d in dois if d)), list(dict.fromkeys(a for a in arxivs if a))


# Headings that name a part of the book, not its title (an EPUB's title page is the first one that is neither).
NOT_TITLE_HEADINGS = re.compile(r"(?i)^\W*(cover|title\s+page|half\s+title|copyright|contents|table\s+of\s+contents|"
                                r"dedication|preface|foreword|acknowledg|about\s+the\s+authors?|chapter\b|part\b|"
                                r"introduction\b|imprint)")


def _title_page(meta: dict, pages: list[str]) -> str:
    """An EPUB's title page heading: the heading of its first document with text, when it reads as a title."""
    for heading, text in zip(meta.get("headings") or [], pages):
        if not re.search(r"\w{3}", text):
            continue                                   # an image-only cover
        if heading and len(re.findall(r"[^\W\d_]{2,}", heading)) >= 2 and not NOT_TITLE_HEADINGS.match(heading):
            return heading
        return ""
    return ""


def _scrubbed_meta(meta: dict, clean: Callable[[str], str]) -> dict:
    return {k: ([clean(x) for x in v] if isinstance(v, list) else clean(v) if isinstance(v, str) else v)
            for k, v in meta.items()}


def read_file(path: Path, *, scrub: Callable[[str], str] | None = None) -> Reading:
    """Everything the file says about itself, from its own first pages and metadata (`filecheck.read_parts`, the
    reader Q6 shares). `scrub`: the task's scrubber (S3), applied to every text read before anything is checked or
    quoted from it."""
    clean = scrub or (lambda t: t)
    path = Path(path)
    raw = filecheck.read_parts(path)
    parts = filecheck.FileText(raw.kind, _scrubbed_meta(raw.meta, clean), [clean(t) for t in raw.pages])
    meta = parts.meta
    r = Reading(pages=parts.pages, body=parts.body)
    r.text = "\n".join([*parts.meta_lines(), r.body]).strip()
    epub = parts.kind == "epub"
    if parts.kind == "pdf":
        r.read_from, r.title = "pdf", meta.get("Title", "")
        title_block = (parts.pages[0] if parts.pages else "").splitlines()
        meta_values = [v for v in meta.values() if isinstance(v, str)]
    elif epub:
        r.read_from = "epub"
        r.title = r.package_title = (meta.get("title") or [""])[0]
        r.title_page = _title_page(meta, parts.pages)
        title_block = r.body.splitlines()[:TITLE_BLOCK_LINES]
        meta_values = list(meta.get("identifier", []))
    else:
        r.read_from = parts.kind or "none"
        title_block = r.body.splitlines()[:TITLE_BLOCK_LINES]
        meta_values = []
    if not r.readable and not r.text.strip():
        r.read_from = "none"
    if JUNK_TITLES.match(r.title or ""):
        r.title = ""
    r.title = (r.title or _first_line(r.body))[:TITLE_CHARS]
    # From the pages only: a PDF's metadata title is whatever whoever made the file typed (a label, not proof). An
    # EPUB's package metadata is the publication's own: its identifiers, publisher and date count. Each edition and
    # ISBN is read with its line: an advertisement or another edition's line names none of the file's own.
    ed = filecheck.editions_of(r.body)
    r.editions, r.other_editions, r.edition_conflict = ed.own, ed.others, ed.conflict
    isbns = [n for v in meta.get("identifier", []) if epub and (n := isbn13(re.sub(r"(?i)^urn:isbn:", "", v)))]
    own, r.other_isbns, r.unsure_isbns = _isbns_by_context(r.body, ed)
    r.isbns = list(dict.fromkeys([*isbns, *own]))
    for n in isbns:
        r.other_isbns.pop(n, None)
        r.unsure_isbns.pop(n, None)
    r.publisher, r.year = imprint(r.body)
    if epub and meta.get("publisher"):
        r.publisher = meta["publisher"][0][:80]
    if epub and meta.get("date") and (m := re.search(r"\b" + _YEAR + r"\b", meta["date"][0])):
        r.year = int(m.group(1))
    r.dois, r.arxivs = _own_identifiers(title_block, meta_values)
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
UNRESOLVED = "unresolved"     # the file names the value asked and another as its own, and does not say which it is
FLAGGED = (DISAGREES, UNRESOLVED)          # the statuses whose notes are the item's flags


@dataclass(frozen=True)
class Finding:
    status: str
    note: str = ""


def _ord(n: int) -> str:
    return filecheck._ordinal(n)


def _quoted(text: str, limit: int = OPENING_CHARS) -> str:
    """A text quoted in a note: one flat line between plain double quotes, never a Python repr (its escapes would
    hide a secret from the scrubber)."""
    return '"' + re.sub(r"\s+", " ", text or "").strip()[:limit] + '"'


def check_title(asked: Citation, r: Reading) -> Finding | None:
    if not asked.title.strip():
        return None
    if not r.readable:
        return Finding(UNREADABLE)                       # a metadata title alone is not the file's pages
    if filecheck.title_in_text(asked.title, r.body, 0.8):
        return Finding(CONFIRMED)
    if r.package_title and filecheck.title_in_text(asked.title, r.package_title, 0.8):
        if r.title_page:                                 # the package says it; the title page names another
            return Finding(UNRESOLVED, f"the EPUB's package names the title asked ({_quoted(asked.title)}), but "
                                       f"its title page reads {_quoted(r.title_page)}")
        return Finding(CONFIRMED)                        # the publication's own metadata (an image-only cover)
    opening = _first_line(r.body) or r.body
    return Finding(DISAGREES, f"the file's first pages do not name the title asked ({_quoted(asked.title)}); "
                              f"they begin {_quoted(opening)}")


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
    if wanted in r.editions and r.edition_conflict:
        return Finding(UNRESOLVED, f"the file names the {_ords(r.editions)} editions as its own and does not say "
                                   f"which it is (the {_ord(wanted)} was asked)")
    if wanted in r.editions:
        return Finding(CONFIRMED)
    elsewhere = f" (it names the {_ord(wanted)} only {r.other_editions[wanted]})" \
        if wanted in r.other_editions else ""
    if r.editions:
        return Finding(DISAGREES, f"the file names the {_ords(r.editions)} edition, not the {_ord(wanted)} asked"
                                  + elsewhere)
    if elsewhere:
        return Finding(UNSTATED, f"the file names no edition of its own{elsewhere}")
    return Finding(UNSTATED, f"the file names no edition (the {_ord(wanted)} was asked)")


def check_isbn(asked: Citation, r: Reading) -> Finding | None:
    if not asked.isbn.strip():
        return None
    want = isbn13(asked.isbn)
    if not r.readable and not r.isbns:
        return Finding(UNREADABLE)
    if want and want in r.unsure_isbns:
        return Finding(UNRESOLVED, f"the file gives ISBN {want} {r.unsure_isbns[want]}")
    if want and want in r.isbns:
        return Finding(CONFIRMED)
    elsewhere = f"; it gives {want} only {r.other_isbns[want]}" if want and want in r.other_isbns else ""
    if r.isbns:
        return Finding(DISAGREES, f"the file names ISBN {', '.join(r.isbns)}, not {asked.isbn.strip()} asked "
                                  "(another edition or another format)" + elsewhere)
    if elsewhere:
        return Finding(UNSTATED, f"the file names no ISBN of its own{elsewhere}")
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
        return Finding(UNSTATED, f"the file does not state the {LABELS[kind]} {value} as its own")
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
    Check("title", False, check_title, "the title asked, in the file's first pages (an EPUB: or its package "
          "metadata, unless its title page names another)"),
    Check("edition", False, check_edition, "the edition asked, among the editions the file names (Q6's reading)"),
    Check("isbn", True, check_isbn, "the ISBN asked, among the ISBNs the file names (another one disagrees)"),
    Check("doi", True, _identifier("doi", _norm_doi, lambda r: r.dois),
          "the DOI asked, as the file's own (its metadata, its title block, page 1's header or footer; never a "
          "cited one, and never a disagreement: a paper cites others)"),
    Check("arxiv", True, _identifier("arxiv", _norm_arxiv, lambda r: r.arxivs),
          "the arXiv id asked, as the file's own (its metadata, arXiv's stamp, its title block; never a cited "
          "one, and never a disagreement)"),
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
    patterns: tuple[str, ...] = ()    # host name forms (regular expressions): a hint only, never trusted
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
    """The class of the place a file came from, and how it was decided. Only named domains make a class: the
    person's own lists first, then the built-in hosts. A host no entry names takes the model's declaration of a class
    that is not trusted; a host name that only looks like a class's (`patterns`: "repository.example") is a hint
    that never makes it trusted, and never overrides a declaration."""
    if origin == "person":
        return CLASSES["person"], "a hand-off drop"
    host = host_of(url or "") or ""
    if host:
        for c in SOURCE_CLASSES:
            if c.env and any(host_matches(host, d) for d in _env_domains(c.env)):
                return c, f"{host} is in {c.env}"
        for c in SOURCE_CLASSES:
            if any(host_matches(host, d) for d in c.hosts):
                return c, f"{host} is a known {c.name} host"
    d = CLASSES.get((declared or "").strip().lower())
    if d is not None and d.declarable:
        return d, "declared by the model"
    if host:
        for c in SOURCE_CLASSES:
            if any(re.search(p, host) for p in c.patterns):
                return CLASSES["web"], f"{host} looks like a {c.name} host by its name (a hint only: not trusted)"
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
          declared_class: str = "", label: str = "", published_hash: bool = False,
          scrub: Callable[[str], str] | None = None) -> dict:
    """The proof of one file against the citation asked for: the `proof` field of its library item. `scrub`: the
    task's scrubber (S3), applied to the file's text, the citation and the label before any note quotes them."""
    from dataclasses import replace
    from .library import sha256_file
    clean = scrub or (lambda t: t)
    asked = replace(asked, **{k: clean(v) for k, v in vars(asked).items()})
    label = clean(label or "")
    r = read_file(Path(path), scrub=scrub)
    findings = {c.name: f for c in CHECKS if (f := c.judge(asked, r)) is not None}
    cls, how = source_class(url, origin=origin, declared=declared_class)
    mislabels = label_flags(label, r)
    level, rule, why = confidence(Facts(r, findings, cls, published_hash, mislabels))
    flags = [f.note for f in findings.values() if f.status in FLAGGED] + mislabels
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
