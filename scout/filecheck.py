"""Q6: the report's claims about what was saved, checked against the record, the library and the files.

The report check once confirmed a wrong edition because it judged claims from text the agent itself had written
(the notes in a library item). Here the model only *lists* what the report says was saved, downloaded or filed
(one short extractor call, reasoning off); code decides whether each claim is true, from:

- the inventory: every item in the task's record (`rec.files`: its front matter, whether its file is on disk,
  whether the file's hash still equals the `sha256` recorded) and the library's index (an item may truthfully be
  "already in the library");
- the file's own text, for an edition: the agent's notes, the catalogue fields and the report are never evidence.

Each kind of claim is checked by its own function, listed in CLAIM_CHECKS: a new kind is one function and one entry.
The part that needs no model always runs: an item of the record whose file is missing or changed is flagged.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import budgets
from .library import find_existing, index_entries, library_dir, norm_arxiv, norm_doi, norm_url, read_front_matter, sha256_file
from .tools.web import pdf_text, title_in_text

EDITION_PAGES = 8              # PDF pages read for an edition: the title page and the copyright page are early
TEXT_CHARS = 40000             # of a plain-text file
MAX_CLAIMS = 30

# When the task saved nothing, a report is still asked about if it has any of these words (accents folded): it may
# claim a save that did not happen. A task that saved anything is always asked about. The record line every report
# ends with (items saved, how many with a file) shows a count of 0 in any case.
SAVE_CLAIM_WORDS = re.compile(
    r"sav(e|ed|ing)\b|download|\bfil(e|ed|es|ing)\b|stor(e|ed|ing)\b|attach|librar|inbox|archiv|obtain|retriev|"
    r"collect|fetch|\bkept\b|\bkeep\b|\bcop(y|ies)\b|\b(pdf|epub|csv|zip|docx?|xlsx?|json|txt)\b|\bedn\b|"
    r"\bed\.|\b\d{1,2}/?e\b|\b\d{1,2}(st|nd|rd|th)\b|"
    r"αποθηκ|κατεβ|βιβλιοθ|εκδοσ|εκδ\.|speicher|herunterge|herunterlad|bibliothek|auflage|abgelegt|"
    r"enregistr|telecharg|bibliotheque|edition|guardad|guardar|descarg|biblioteca|edicion", re.I)


def _fold(text: str) -> str:
    """Lower case without accents ("Κατεβάστηκε" → "κατεβαστηκε", "téléchargé" → "telecharge")."""
    import unicodedata
    folded = "".join(c for c in unicodedata.normalize("NFD", text or "") if not unicodedata.combining(c)).lower()
    return re.sub(r"[^\S\n]+", " ", folded)       # every horizontal space (a no-break space too) is one space


PROMPT = """List what this REPORT says was saved, downloaded, filed or attached (to the library or as files), and
what it says was already in the library. Only list what the report says; do not judge it.
For each item: its title; an identifier if the report gives one (DOI, arXiv id or URL), else ""; "file": true if
the report says a file (a PDF, a dataset, an archive) of it was downloaded, saved or attached, else false;
"edition": the edition words exactly as the report writes them (for example "9th edition"), else "".

Reply with compact JSON only, no other text:
{"items": [{"title": "...", "id": "...", "file": true, "edition": ""}]}
If the report says nothing was saved, reply {"items": []}.

REPORT:
<<<
%s
>>>"""


# -- editions: one normaliser ----------------------------------------------------------------------------------

ORDINAL_WORDS = {w: i for i, w in enumerate(
    "first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth thirteenth fourteenth "
    "fifteenth sixteenth seventeenth eighteenth nineteenth twentieth".split(), 1)}
# Matched on the text with accents folded and in lower case (_fold), so "ÉDITION", "edición" and "ΕΚΔΟΣΗ" read alike.
# Whole words only, and never across a line break: a copyright page puts the edition on one line and a printer's
# key ("10 9 8 7 6 5 4 3 2 1") or an ISBN on the next. "Published 9 May" is not "ed 9"; "3 editions" is no edition.
EDITION_WORD = r"\b(?:edition\b|edn\b\.?|ed\.|ed\b|auflage\b|aufl\.|edicion\b|εκδοση\b|εκδ\.)"
# After the word, a bare "ed" is too common ("capitolo 9 ed appendice" is Italian "and"): "edition 9", "ed. 9" only.
EDITION_WORD_FIRST = r"\b(?:edition\b|edn\b\.?|ed\.|auflage\b|aufl\.|edicion\b|εκδοση\b|εκδ\.)"
_ORD = r"(?<![\w.\-/])(\d{1,2})(?:st|nd|rd|th|ieme|eme|ere|re|η|\.?ª|\.?º|a|e|\.)?"
_H = r"[ \t]*"                                                             # horizontal space only
_ORD_SFX = r"(?<![\w.\-/])(\d{1,2})(?:st|nd|rd|th|ieme|eme|ere|re|η|\.?ª|\.?º|e)"
EDITION_PATTERNS = (
    re.compile(_ORD + _H + EDITION_WORD_FIRST),                            # 9th edition, 9th ed., 9. auflage, 9η εκδοση
    re.compile(_ORD_SFX + _H + r"\bed\b"),                                  # 9th ed (a bare "ed" needs the suffix)
    # edition 9, ed. 9; never the start of a printer's key on the same line ("Edition 9 8 7 6 5")
    re.compile(EDITION_WORD_FIRST + _H + r"(?:no\.?" + _H + r")?(\d{1,2})\b(?![-.,\u2013]?\d)"
               r"(?!(?:[ \t]+\d{1,4}\b){2,})"),
    # 9/e and 9e only after a word on the same line (a title: "Campbell Biology 9e", "Biology, 9/e") and at the
    # end of the line or before punctuation: never a list or contents line ("1E. Atomic Structure"), "Table 2e for
    # details", "2e to NAD+", "decays as 1/E with" or "9e tirage" (a printing); "Figure 9E" is ruled out below
    re.compile(r"(?m)(?<=[a-z\u00c0-\u024f\u0370-\u03ff][ \t,])[ \t]*(\d{1,2})/?e(?=[ \t]*(?:$|[,;:.()\[\]]))"),
    re.compile(r"\b(" + "|".join(ORDINAL_WORDS) + r")" + _H + EDITION_WORD),       # ninth edition
)
# Words after which a number is a label, not an edition ("Figures 9E.", "Box 9E", "Suite 4E"); one entry per word.
NOT_EDITION_BEFORE = re.compile(
    r"\b(fig(ure)?s?|tab(le)?s?|chap(ter)?s?|sec(tion)?s?|eq(uation)?s?|p(p|ages?)?|box(es)?|panels?|appendix|"
    r"appendices|parts?|cases?|suite|room|apt|floor|problems?|exercises?|examples?|units?|lessons?|modules?|"
    r"steps?|no|nr|vol(ume)?s?)\.?[ \t]*$")


def editions_in(text: str) -> set[int]:
    """Every edition number a text names, however it is written ("9th", "ninth", "9e", "9/e", "edition 9")."""
    found: set[int] = set()
    text = _fold(text or "")
    for pattern in EDITION_PATTERNS:
        for m in pattern.finditer(text):
            if NOT_EDITION_BEFORE.search(text[max(0, m.start() - 12):m.start()]):
                continue                     # "Figure 9e", "Table 2 edition"
            g = m.group(1).lower()
            n = ORDINAL_WORDS.get(g) or (int(g) if g.isdigit() else 0)
            if 0 < n <= 99:
                found.add(n)
    return found


def edition_number(words: str) -> int | None:
    """The edition a claim names, or None when its words name no number."""
    found = editions_in(words)
    if not found:
        folded = _fold(words or "")                             # "9TH", "9ème" read as the text side reads them
        bare = (re.fullmatch(r"\s*" + _ORD + r"\s*", folded)     # "9th" alone, from an "edition" field
                or re.fullmatch(r"\s*(\d{1,2})/e\s*", folded))        # "9/e"
        word = folded.strip()
        if bare:
            n = int(bare.group(1))
            return n if 0 < n <= 99 else None
        return ORDINAL_WORDS.get(word)
    return min(found) if len(found) == 1 else None


def _ordinal(n: int) -> str:
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


# -- the inventory -------------------------------------------------------------------------------------------

@dataclass
class Holding:
    """One item a claim can be checked against: from the task's record or from the library's index."""
    md: Path
    origin: str                       # "task" | "library"
    title: str = ""
    doi: str | None = None
    arxiv: str | None = None
    url: str | None = None
    file: Path | None = None          # the file the front matter names
    file_exists: bool = False
    sha256: str | None = None         # recorded
    hash_ok: bool | None = None       # None: no file, or no hash recorded
    md_exists: bool = True

    def ref(self) -> str:
        return self.doi or self.arxiv or self.url or self.md.name


def holding(md: Path, origin: str) -> Holding:
    if not md.exists():
        return Holding(md=md, origin=origin, md_exists=False)
    try:
        meta = read_front_matter(md)
    except (OSError, ValueError):
        meta = {}
    h = Holding(md=md, origin=origin, title=str(meta.get("title") or md.stem), doi=norm_doi(meta.get("doi")),
                arxiv=norm_arxiv(meta.get("arxiv")), url=meta.get("source_url"), sha256=meta.get("sha256"))
    if meta.get("file"):
        h.file = md.parent / str(meta["file"])
        h.file_exists = h.file.is_file()
        if h.file_exists and h.sha256:
            try:
                h.hash_ok = sha256_file(h.file) == h.sha256
            except OSError:
                h.hash_ok = False
    return h


def inventory(files: list[str]) -> list[Holding]:
    return [holding(Path(f), "task") for f in files]


def record_flags(items: list[Holding]) -> list[str]:
    """Code only: items of the record whose library entry or file is missing, or whose file changed."""
    out = []
    for h in items:
        if not h.md_exists:
            out.append(f"the library item {h.md.name} that this task saved is missing")
        elif h.file is not None and not h.file_exists:
            out.append(f"{h.title!r}: its file {h.file.name} is missing")
        elif h.hash_ok is False:
            out.append(f"{h.title!r}: its file {h.file.name} differs from the one saved (its hash changed)")
    return out


# -- matching a claim to an item (identifier first, then title) -------------------------------------------------

def _ids(raw: str) -> dict[str, str | None]:
    raw = (raw or "").strip()
    if not raw:
        return {}
    if re.search(r"\b10\.\d{4,9}/\S+", raw):
        return {"doi": norm_doi(re.search(r"10\.\d{4,9}/\S+", raw).group(0).rstrip(".,;)"))}
    m = re.search(r"(?:arxiv[:/ ]|abs/|pdf/)?(\d{4}\.\d{4,5}(?:v\d+)?)", raw, re.I)
    if m:
        return {"arxiv": norm_arxiv(m.group(1))}
    if raw.startswith(("http://", "https://")):
        return {"url": norm_url(raw)}
    return {}


def _same_title(a: str, b: str) -> bool:
    return bool(a and b) and title_in_text(a, b, 0.8) and title_in_text(b, a, 0.8)


def match(claim: dict, items: list[Holding], library: list[dict]) -> Holding | None:
    ids = _ids(str(claim.get("id") or ""))
    if ids:
        for h in items:
            if (ids.get("doi") and h.doi == ids["doi"]) or (ids.get("arxiv") and h.arxiv == ids["arxiv"]) or (
                    ids.get("url") and h.url and norm_url(h.url) == ids["url"]):
                return h
        entry = find_existing(**ids)
        if entry:
            return holding(library_dir() / entry["path"], "library")
    title = str(claim.get("title") or "")
    for h in items:
        if _same_title(title, h.title):
            return h
    for entry in library:
        if _same_title(title, str(entry.get("title") or "")):
            return holding(library_dir() / entry["path"], "library")
    return None


# -- the claim kinds: one function each, listed in CLAIM_CHECKS ---------------------------------------------------

def file_text(path: Path) -> str:
    """The text a file states about itself (first pages of a PDF, an EPUB's metadata and first documents, the start
    of a text file); "" if none."""
    if path.suffix.lower() == ".pdf":
        return pdf_text(path, pages=EDITION_PAGES, keep_lines=True)      # lines matter to the edition check
    if path.suffix.lower() in (".epub", ".zip"):
        from .proof import is_epub, epub_text                          # F3: one EPUB reading for Q6 and the proof
        return epub_text(path) if is_epub(path) else ""
    if path.suffix.lower() in (".txt", ".md", ".html", ".htm", ".xml"):
        try:
            return path.read_text(errors="ignore")[:TEXT_CHARS]
        except OSError:
            return ""
    return ""


def check_saved(claim: dict, h: Holding | None) -> str | None:
    if h is None:
        return "no item of this task or of the library matches it"
    return None


def check_file(claim: dict, h: Holding | None) -> str | None:
    if h is None or not claim.get("file"):
        return None
    if h.file is None:
        return f"the item ({h.ref()}) has no file"
    if not h.file_exists:
        return f"its file {h.file.name} is not on disk"
    if h.hash_ok is False:
        return f"its file {h.file.name} differs from the one saved (its hash changed)"
    return None


def check_edition(claim: dict, h: Holding | None) -> str | None:
    words = str(claim.get("edition") or "").strip()
    if h is None or not words:
        return None
    if h.file is None or not h.file_exists:
        return f"the edition ({words}) is not confirmed by the file: the item has no file"
    text = file_text(h.file)
    if not text.strip():
        return f"the edition ({words}) is not confirmed by the file: no text could be read from it"
    wanted = edition_number(words)
    if wanted is None:                                     # a named edition ("international edition"): its words
        said = re.sub(r"\W+", " ", _fold(words)).strip()
        if said and re.search(r"\b" + re.escape(said) + r"\b", re.sub(r"\W+", " ", _fold(text))):
            return None
        return f"the edition ({words}) is not confirmed by the file: its text does not name it"
    named = editions_in(text)
    if wanted in named:
        return None
    if named:
        return (f"the file names the {', '.join(_ordinal(n) for n in sorted(named))} edition, "
                f"not the {_ordinal(wanted)}")
    return f"the edition ({words}) is not confirmed by the file: its text names no edition"


CLAIM_CHECKS: tuple[tuple[str, Callable[[dict, Holding | None], str | None]], ...] = (
    ("saved", check_saved),
    ("file", check_file),
    ("edition", check_edition),
)


# -- the check ----------------------------------------------------------------------------------------------------

@dataclass
class SavedCheck:
    claims: list[dict] = field(default_factory=list)      # title, id, file, edition, item, problems
    flags: list[str] = field(default_factory=list)        # from the record alone (no model)
    error: str | None = None                              # the claims could not be listed: not checked
    asked: bool = False                                   # whether the extractor was called

    @property
    def failed(self) -> list[str]:
        out = [f"{c['title'] or c['id'] or 'an item'}: {'; '.join(c['problems'])}" for c in self.claims if c["problems"]]
        return out + self.flags

    def for_record(self) -> dict:
        return {"checked": len(self.claims), "failed": [f[:300] for f in self.failed], "flags": self.flags,
                "error": self.error, "asked": self.asked}


def _parse(text: str) -> list[dict]:
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S).strip()
    m = re.search(r"\{.*\}", text, re.S)
    data = json.loads(m.group(0) if m else text)
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ValueError("no items list in the answer")
    return [i for i in items if isinstance(i, dict)][:MAX_CLAIMS]


def list_claims(llm: Any, report: str) -> list[dict]:
    r = llm.chat("extractor", [{"role": "user", "content": PROMPT % report[:6000]}],
                 max_tokens=budgets.tokens("filecheck-claims", llm), temperature=0.0, think=False)
    return _parse(r.text)


def judge(claims: list[dict], items: list[Holding]) -> list[dict]:
    """Code decides each listed claim: matched to an item, then every check in CLAIM_CHECKS."""
    library = index_entries()
    out = []
    for c in claims:
        claim = {"title": str(c.get("title") or "").strip()[:200], "id": str(c.get("id") or "").strip()[:200],
                 "file": bool(c.get("file")) and str(c.get("file")).lower() != "false",
                 "edition": str(c.get("edition") or "").strip()[:60]}
        if not (claim["title"] or claim["id"]):
            continue
        h = match(claim, items, library)
        problems = [p for _, check in CLAIM_CHECKS if (p := check(claim, h))]
        out.append({**claim, "item": str(h.md) if h else None, "problems": problems})
    return out


def check_report_files(llm: Any, report: str, files: list[str], *, ask: bool = True) -> SavedCheck:
    """The whole check. The flags from the record always come back; the claims only when the model listed them
    (ask=False, or a report that mentions nothing saved, skips the model; a failed call is recorded as error)."""
    items = inventory(files)
    out = SavedCheck(flags=record_flags(items))
    if not ask or not report.strip() or (not files and not SAVE_CLAIM_WORDS.search(_fold(report))):
        return out
    out.asked = True
    try:
        claims = list_claims(llm, report)
    except Exception as e:  # noqa: BLE001 - the check never blocks finishing
        out.error = f"{type(e).__name__} (listing what the report says was saved)"
        return out
    out.claims = judge(claims, items)
    return out
