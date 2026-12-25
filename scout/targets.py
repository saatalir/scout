"""V2 N6: targets as a contract. An objective may carry a target list (`python -m scout run --targets file.yaml`): one
entry per thing the task must get, each with an id, a citation, a page reference and notes. The file is checked when
it is read; an error names the file, the entry and the fix, and nothing is made.

The report then gives exactly one outcome per target, computed in code from the task record (never from what the
model wrote): `filed` (the library item; also an item the library already held), `negative` (an outage to retry,
or a proven absence of every identifier the target has: N4's negatives) or `lead` (N4's open lead and its reason). A
target with no outcome is a lead "not tried", written into the record (`settle`, which never changes a lead that was
tried) so `scout complete` (N5) carries it. Each outcome names the route the file or the failure came by (N1's
verdicts), when the record says.

A target file:

    targets:                       # or the list alone
      - id: vaswani2017
        citation: {title: Attention Is All You Need, arxiv: "1706.03762"}
        pages: "pp. 5-6"           # the page reference (optional)
        notes: the figure on page 3 (optional)
      - id: blend-report
        citation: "Hydrogen blending in gas grids, IEA report 2021, doi:10.1787/abcd"   # free text: ids read from it

Tables: FIELDS (an entry's fields: a new one is one entry), CITATION_FIELDS (the fields of a citation mapping),
`matches` (how a target is recognised in an item, a library entry or a lead: an explicit conflict says no, then the
shared identifiers decide, then the URL, then the title).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import yaml

from . import leads as ledger
from .library import index_entries, library_dir, norm_arxiv, norm_doi, norm_url, read_front_matter

MAX_TARGETS = 200
ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
TEXT_CHARS = 1000
DOI_RE = re.compile(r"10\.\d{4,9}/\S+")
DOI_IN_TEXT = re.compile(r"\b(10\.\d{4,9}/[^\s\"'<>,;]+[^\s\"'<>,;.)\]])", re.I)
ARXIV_IN_TEXT = re.compile(r"\barxiv[:\s/]*(\d{4}\.\d{4,5})(v\d+)?\b", re.I)


class TargetsError(ValueError):
    """A target file that cannot be used: the file, the entry, what is wrong and the fix."""


def _text(limit: int = TEXT_CHARS) -> Callable[[Any], str]:
    def clean(v: Any) -> str:
        if isinstance(v, bool) or not isinstance(v, (str, int, float)):
            raise ValueError("must be text")
        s = " ".join(str(v).split())
        if not s:
            raise ValueError("is empty")
        if len(s) > limit:
            raise ValueError(f"is longer than {limit} characters")
        return s
    return clean


def _id(v: Any) -> str:
    s = _text(64)(v)
    if not ID_RE.fullmatch(s):
        raise ValueError("must be letters, digits, '.', '_' or '-' (at most 64, starting with a letter or digit)")
    return s


def _authors(v: Any) -> list[str]:
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list) or not v:
        raise ValueError("must be a name or a list of names")
    return [_text(200)(a) for a in v][:50]


def _year(v: Any) -> int:
    if isinstance(v, bool) or not re.fullmatch(r"\d{4}", str(v).strip()):
        raise ValueError("must be a four-digit year")
    return int(str(v).strip())


def _doi(v: Any) -> str:
    d = norm_doi(_text(300)(v))
    if not d or not DOI_RE.fullmatch(d):
        raise ValueError("must be a DOI (10.xxxx/...: a registrant code of 4 to 9 digits, a slash, a suffix)")
    return d


def _arxiv(v: Any) -> str:
    a = norm_arxiv(_text(100)(v))
    if not a or not re.fullmatch(r"(\d{4}\.\d{4,5}|[a-z-]+(\.[a-z]{2})?/\d{7})", a):
        raise ValueError("must be an arXiv id (1706.03762)")
    return a


def _isbn(v: Any) -> str:
    from .proof import isbn13
    i = isbn13(str(v))
    if not i:
        raise ValueError("must be an ISBN-10 or ISBN-13 with a correct check digit")
    return i


def _url(v: Any) -> str:
    s = _text(2000)(v)
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(s)
        host, _ = parts.hostname, parts.port         # an unbalanced [ or a bad port raises here, not later
    except ValueError:
        raise ValueError("must be an http(s) URL (its host part cannot be read)") from None
    if parts.scheme not in ("http", "https") or not host or " " in s:
        raise ValueError("must be an http(s) URL with a host")
    return s


CITATION_FIELDS: dict[str, Callable[[Any], Any]] = {
    "title": _text(500), "authors": _authors, "year": _year, "doi": _doi, "arxiv": _arxiv, "isbn": _isbn,
    "edition": _text(100), "url": _url, "kind": _text(40), "text": _text(),
}


def _citation(v: Any) -> dict:
    """A citation: free text (the DOI, arXiv id and ISBN in it are read) or a mapping of CITATION_FIELDS."""
    if isinstance(v, str):
        text = _text()(v)
        out: dict = {"text": text}
        m = DOI_IN_TEXT.search(text)
        if m:
            out["doi"] = norm_doi(m.group(1))
        m = ARXIV_IN_TEXT.search(text)
        if m:
            out["arxiv"] = m.group(1)
        from .proof import isbns_in
        isbns = isbns_in(text)
        if isbns:
            out["isbn"] = isbns[0]
        return out
    if not isinstance(v, dict) or not v:
        raise ValueError("must be text or a mapping (title, doi, arxiv, isbn, url, ...)")
    out = {}
    for k, val in v.items():
        if k not in CITATION_FIELDS:
            raise ValueError(f"has an unknown field {k!r}; a citation's fields are: {', '.join(CITATION_FIELDS)}")
        try:
            out[k] = CITATION_FIELDS[k](val)
        except ValueError as e:
            raise ValueError(f"field {k!r} {e}") from None
    if not any(out.get(k) for k in ("title", "doi", "arxiv", "isbn", "url", "text")):
        raise ValueError("names nothing to find: give a title, doi, arxiv, isbn, url or text")
    return out


@dataclass(frozen=True)
class Field:
    """One field of a target entry: `clean` returns the stored value or raises ValueError with what is wrong."""
    name: str
    required: bool
    clean: Callable[[Any], Any]
    meaning: str


FIELDS: tuple[Field, ...] = (
    Field("id", True, _id, "a short name, unique in the file (letters, digits, '.', '_', '-')"),
    Field("citation", True, _citation, "what to get: free text, or a mapping of " + ", ".join(CITATION_FIELDS)),
    Field("pages", False, _text(200), "the page reference: the pages, figure or section wanted"),
    Field("notes", False, _text(), "anything else the task should know about this target"),
)
FIELD_NAMES = tuple(f.name for f in FIELDS)


def parse(data: Any, source: str = "the target list") -> list[dict]:
    """The target list from parsed YAML: checked entry by entry; the first problem is a TargetsError."""
    fix = (f"Fix: each entry is a mapping with {', '.join(f.name for f in FIELDS if f.required)} (and optionally "
           f"{', '.join(f.name for f in FIELDS if not f.required)}).")
    if isinstance(data, dict):
        if set(data) != {"targets"}:
            raise TargetsError(f"{source}: the top level has {sorted(map(str, data))}; it must be a list of targets "
                               "or a mapping with only `targets`. " + fix)
        data = data["targets"]
    if not isinstance(data, list) or not data:
        raise TargetsError(f"{source}: no targets; it must be a non-empty list of targets. " + fix)
    if len(data) > MAX_TARGETS:
        raise TargetsError(f"{source}: {len(data)} targets; at most {MAX_TARGETS} in one task. Fix: split the "
                           "list over several tasks.")
    out, seen = [], set()
    for n, entry in enumerate(data, 1):
        where = f"{source}: entry {n}"
        if not isinstance(entry, dict):
            raise TargetsError(f"{where}: is {type(entry).__name__}, not a mapping. " + fix)
        if isinstance(entry.get("id"), (str, int)):
            where += f" (id {str(entry['id'])[:64]!r})"
        unknown = [k for k in entry if k not in FIELD_NAMES]
        if unknown:
            raise TargetsError(f"{where}: unknown field {str(unknown[0])!r}; the fields are: "
                               f"{', '.join(FIELD_NAMES)}. " + fix)
        t: dict = {}
        for f in FIELDS:
            if entry.get(f.name) in (None, ""):
                if f.required:
                    raise TargetsError(f"{where}: `{f.name}` is missing ({f.meaning}). " + fix)
                continue
            try:
                t[f.name] = f.clean(entry[f.name])
            except ValueError as e:
                raise TargetsError(f"{where}: `{f.name}` {e}. Fix: {f.name} is {f.meaning}.") from None
        if t["id"] in seen:
            raise TargetsError(f"{where}: the id {t['id']!r} is used twice. Fix: give each target its own id.")
        seen.add(t["id"])
        out.append(t)
    return out


def load(path: str | Path) -> list[dict]:
    """A target file (YAML), checked. TargetsError names the file and the entry."""
    p = Path(path).expanduser()
    try:
        raw = p.read_text()
    except OSError as e:
        raise TargetsError(f"{p}: cannot be read ({e.strerror or e}). Fix: give the path of a YAML target file.") \
            from None
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        at = f" at line {mark.line + 1}" if mark is not None else ""
        raise TargetsError(f"{p}: not valid YAML{at}. Fix: correct the file (a list of mappings).") from None
    return parse(data, str(p))


# -- what the model is told ------------------------------------------------------------------------------------

def shown(t: dict) -> str:
    c = t.get("citation") or {}
    name = c.get("title") or c.get("text") or c.get("doi") or c.get("arxiv") or c.get("isbn") or c.get("url") or ""
    return f"{t['id']} \"{name[:120]}\""


def for_model(targets: list[dict]) -> str:
    lines = ["[Scout] This task has a target list: get each target below. When you download or save one, pass its "
             "identifiers as given (doi, arxiv, isbn, the title as expected_title and title, the url), so Scout "
             "recognises it. Scout computes each target's outcome from the task record itself (filed, lead or "
             "negative): the report gets one per target, whatever the report says."]
    import json
    for t in targets:
        lines.append("- " + json.dumps(t, ensure_ascii=False))
    return "\n".join(lines)


# -- recognising a target ------------------------------------------------------------------------------------

def _title_key(s: Any) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(s or "").lower()))


ARXIV_URL = re.compile(r"^https?://(?:www\.|export\.)?arxiv\.org/(?:abs|pdf)/([^?#]+?)(?:\.pdf)?/?(?:[?#].*)?$", re.I)
DOI_URL = re.compile(r"^https?://(?:dx\.)?doi\.org/(10\.[^?#]+)", re.I)


def _ids(c: dict) -> dict:
    """The identifiers a citation, an item's front matter or a lead names: its own fields, and those its URLs carry
    (an arXiv abs or PDF link, a doi.org link)."""
    from .proof import isbn13
    out = {"doi": norm_doi(c.get("doi")), "arxiv": norm_arxiv(c.get("arxiv")), "isbn": isbn13(c.get("isbn"))}
    for k in ("url", "source_url"):
        u = str(c.get(k) or "").strip()
        m = ARXIV_URL.match(u)
        if m and not out["arxiv"]:
            out["arxiv"] = norm_arxiv(m.group(1))
        m = DOI_URL.match(u)
        if m and not out["doi"]:
            out["doi"] = norm_doi(m.group(1))
    return out


def _surnames(v: Any) -> set[str]:
    import unicodedata
    names = [v] if isinstance(v, str) else list(v or []) if isinstance(v, (list, tuple)) else []
    out = set()
    for n in names:
        n = str(n)
        part = n.split(",", 1)[0] if "," in n else (n.split() or [""])[-1]
        folded = "".join(ch for ch in unicodedata.normalize("NFKD", part.lower()) if ch.isalpha())
        if folded:
            out.add(folded)
    return out


def _year_of(v: Any) -> int | None:
    m = re.search(r"\b(\d{4})\b", str(v or ""))
    return int(m.group(1)) if m else None


def _edition_conflict(c: dict, other: dict) -> bool:
    if not (c.get("edition") and other.get("edition")):
        return False
    from .filecheck import edition_number
    ea, eb = edition_number(str(c["edition"])), edition_number(str(other["edition"]))
    return ea is not None and eb is not None and ea != eb


def conflict(c: dict, other: dict, *, by_title: bool) -> str | None:
    """An explicit bibliographic conflict between a citation and an item or a lead: an ISBN or an edition both name
    and that differ (whatever else matches), and for a match by title alone the year (more than one apart: a
    preprint's year may come before the journal's) and the authors (no surname in common)."""
    a, b = _ids(c), _ids(other)
    if a["isbn"] and b["isbn"] and a["isbn"] != b["isbn"]:
        return "another ISBN"
    if _edition_conflict(c, other):
        return "another edition"
    if by_title:
        ya, yb = _year_of(c.get("year")), _year_of(other.get("year"))
        if ya and yb and abs(ya - yb) > 1:
            return "another year"
        sa, sb = _surnames(c.get("authors")), _surnames(other.get("authors"))
        if sa and sb and not sa & sb:
            return "other authors"
    return None


def matches(c: dict, other: dict) -> bool:
    """Whether `other` (an item's front matter, a library entry, a lead) is the thing the citation `c` names. An
    explicit conflict (`conflict`: an ISBN, an edition; for a title alone the year and the authors) says no. Then a
    shared identifier decides (equal: yes; all shared ones different: no), the identifiers in recognised URLs
    included (an arXiv link, a doi.org link); else the URL; else the title, or for a free-text citation that names
    no identifier, its whole text as the title."""
    # Filing metadata can repeat the requested edition even when the file itself
    # contradicts it. Only require agreement on details the target actually names.
    proof = other.get("proof")
    if isinstance(proof, dict) and proof.get("editions") and c.get("edition"):
        from .filecheck import edition_number
        wanted = edition_number(str(c["edition"]))
        if wanted is not None and wanted not in proof["editions"]:
            return False
    checks = proof.get("checks") if isinstance(proof, dict) else None
    if isinstance(checks, dict) and any(checks.get(k) == "disagrees" and c.get(k)
                                       for k in ("title", "edition", "isbn", "doi", "arxiv")):
        return False
    a, b = _ids(c), _ids(other)
    shared = [k for k in a if a[k] and b[k]]
    if shared:
        return any(a[k] == b[k] for k in shared) and conflict(c, other, by_title=False) is None
    urls = {norm_url(other.get(k)) for k in ("url", "source_url") if other.get(k)}
    if c.get("url") and norm_url(c["url"]) in urls:
        return conflict(c, other, by_title=False) is None
    title = _title_key(c.get("title"))
    if not title and c.get("text") and not any(a.values()) and not c.get("url"):
        title = _title_key(c["text"])                         # a free-text citation that is only the title
    if title and title == _title_key(other.get("title")):
        return conflict(c, other, by_title=True) is None
    return False


# -- the outcomes ----------------------------------------------------------------------------------------------

OUTCOMES = ("filed", "negative", "lead")


def _items(rec: Any) -> list[tuple[str, dict]]:
    out = []
    for f in getattr(rec, "files", None) or []:
        try:
            out.append((f, read_front_matter(Path(f))))
        except OSError:
            continue
    return out


def _library() -> list[dict]:
    """The library's index, read once per pass over the targets."""
    try:
        return index_entries()
    except (OSError, ValueError):
        return []


def _in_library(c: dict, index: list[dict] | None = None) -> dict | None:
    """An item the library already holds that `matches` the citation (the same matcher as the task's own items):
    the candidates by identifier, URL or title from the index, each judged on its own front matter."""
    index = _library() if index is None else index
    a = _ids(c)
    url = norm_url(c.get("url")) if c.get("url") else None
    title = _title_key(c.get("title") or (c.get("text") if not any(a.values()) else None))
    for entry in index:
        e = _ids({"doi": entry.get("doi"), "arxiv": entry.get("arxiv"),
                  "url": "https://" + entry["url"] if entry.get("url") else None})
        if not (any(a[k] and a[k] == e[k] for k in ("doi", "arxiv")) or (url and entry.get("url") == url)
                or (title and _title_key(entry.get("title")) == title)):
            continue
        try:
            meta = read_front_matter(library_dir() / str(entry.get("path")))
        except (OSError, ValueError):
            meta = {k: entry.get(k) for k in ("title", "doi", "arxiv", "year")}
        if matches(c, meta):
            return {**entry, **{"path": str(library_dir() / str(entry.get("path")))}}
    return None


def target_ids(c: dict) -> dict:
    """What must be disproved for a target to be absent (N4's absence for every identifier): its DOI and arXiv id, an
    ISBN (no authority disproves one: such a target is never absent), and its URL only when nothing else names it."""
    a = _ids(c)
    out = {k: v for k, v in a.items() if v}
    if not out and c.get("url") and not (c.get("title") or c.get("text")):
        out["url"] = norm_url(c["url"])
    return out


def _disproved(c: dict, absent: list[dict]) -> tuple[bool, list[str]]:
    """Whether the absent leads disprove every identifier of the target, and the ones still open."""
    need = target_ids(c)
    if not need:
        return False, ["it names no identifier an authority can disprove"]
    got: dict[str, set] = {}
    for ld in absent:
        for k, v in ledger.disproved(ld).items():
            got.setdefault(k, set()).add(v)
    left = [f"{k} {v}" for k, v in need.items() if v not in got.get(k, set())]
    return not left, left


def outcome(rec: Any, t: dict, items: list[tuple[str, dict]] | None = None,
            index: list[dict] | None = None) -> dict:
    """The one outcome of target `t`, from the record: filed, else a negative or a lead from its leads, else a
    lead "not tried"."""
    c = t.get("citation") or {}
    for path, meta in (_items(rec) if items is None else items):
        if matches(c, meta):
            return {"target": t["id"], "outcome": "filed", "item": Path(path).name,
                    "route": ledger.item_route(rec, Path(path).name), "detail": f"filed: {Path(path).name}"}
    known = _in_library(c, index)
    if known is not None:
        by = f" (saved by task {known['task_id']})" if known.get("task_id") and known["task_id"] != rec.id else ""
        name = Path(str(known.get("path"))).name
        return {"target": t["id"], "outcome": "filed", "item": name,
                "route": None if by else ledger.item_route(rec, name), "detail": f"filed: already in the library{by}"}
    mine = [ld for ld in getattr(rec, "leads", None) or []
            if t["id"] in ledger.targets_of(ld) or matches(c, ld)]
    absent = [ld for ld in mine if ld.get("closed_by") == "absent"]
    proven, left = _disproved(c, absent) if absent else (False, [])
    open_ = sorted((ld for ld in mine if ld.get("status") == "open" and ld.get("reason") != "not-tried"),
                   key=lambda ld: ledger.RANK[ld["reason"]])
    for ld in absent[:1] if proven else open_[:1]:
        neg = ledger.negative(ld)
        r = ledger.reason(ld["reason"])
        when = f"; retry after {ledger._when(ld['retry_at'])}" if ld.get("retry_at") else ""
        ev = f": {ld['evidence'][0]}" if ld.get("evidence") else ""
        return {"target": t["id"], "outcome": "negative" if neg else "lead", "negative": neg,
                "reason": ld["reason"], "lead": ld["id"], "route": ld.get("route_used") or ld.get("route"),
                "detail": (f"negative ({neg}, {r.name}){ev}{when}" if neg else f"lead ({r.name}){ev}")}
    tried = next((ld for ld in mine if ld.get("status") == "open" and ld.get("reason") == "not-tried"), None)
    detail = "lead (not tried)" + (f"; proven absent only in part, still open: {', '.join(left)}" if left and absent
                                   else "")
    return {"target": t["id"], "outcome": "lead", "reason": "not-tried", "lead": tried["id"] if tried else None,
            "route": None, "detail": detail}


def outcomes(rec: Any) -> list[dict]:
    ledger.refresh(rec)
    items, index = _items(rec), _library()
    return [outcome(rec, t, items, index) for t in getattr(rec, "targets", None) or []]


def settle(rec: Any) -> list[dict]:
    """The outcomes, with a lead "not tried" written into the record for every target that has none (the caller
    saves the record). A "not tried" never changes a lead that was tried: it only names the target on it."""
    out = outcomes(rec)
    by_id = {t["id"]: t for t in rec.targets}
    for o in out:
        if o.get("reason") == "not-tried":
            c = by_id[o["target"]].get("citation") or {}
            ld = ledger.note(rec, reason_name="not-tried", evidence="the task ended without trying it",
                             url=c.get("url"), doi=c.get("doi"), arxiv=c.get("arxiv"),
                             title=c.get("title") or c.get("text"), what=f"target {o['target']}",
                             kind=ledger._kind(c.get("kind"), c.get("doi"), c.get("arxiv")), target=o["target"])
            o["lead"] = ld["id"]
    return out


def report_section(rec: Any) -> str:
    """The report's targets: one outcome per target, computed here (settle first: a target with none becomes a lead
    "not tried" in the record)."""
    if not getattr(rec, "targets", None):
        return ""
    out = settle(rec)
    by_id = {t["id"]: t for t in rec.targets}
    counts = {k: sum(o["outcome"] == k for o in out) for k in OUTCOMES}
    lines = [f"\n\n_Targets ({len(out)}; outcomes computed by Scout from the task record): "
             + ", ".join(f"{counts[k]} {k}" for k in OUTCOMES) + "._"]
    for o in out:
        route = f" (route {o['route']})" if o.get("route") else ""
        lead = f" [lead {o['lead']}]" if o.get("lead") else ""
        lines.append(f"- {shown(by_id[o['target']])}: {o['detail']}{lead}{route}")
    return "\n".join(lines)


def for_show(rec: Any) -> list[str]:
    by_id = {t["id"]: t for t in rec.targets}
    return [f"  {shown(by_id[o['target']])}: {o['outcome']}: {o['detail']}"
            + (f" [lead {o['lead']}]" if o.get("lead") else "") + (f" (route {o['route']})" if o.get("route") else "")
            for o in outcomes(rec)]
