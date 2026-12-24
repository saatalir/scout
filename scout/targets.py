"""V2 N6: targets as a contract. An objective may carry a target list (`python -m scout run --targets file.yaml`): one
entry per thing the task must get, each with an id, a citation, a page reference and notes. The file is checked when
it is read; an error names the file, the entry and the fix, and nothing is made.

The report then gives exactly one outcome per target, computed in code from the task record (never from what the
model wrote): `filed` (the library item; also an item the library already held), `negative` (an outage to retry,
or a proven absence: N4's negatives) or `lead` (N4's open lead and its reason). A target with no outcome is a lead
"not tried", written into the record (`settle`) so `scout complete` (N5) carries it. Each outcome names the route the
task used.

A target file:

    targets:                       # or the list alone
      - id: vaswani2017
        citation: {title: Attention Is All You Need, arxiv: "1706.03762"}
        pages: "pp. 5-6"           # the page reference (optional)
        notes: the figure on page 3 (optional)
      - id: blend-report
        citation: "Hydrogen blending in gas grids, IEA report 2021, doi:10.1787/abcd"   # free text: ids read from it

Tables: FIELDS (an entry's fields: a new one is one entry), CITATION_FIELDS (the fields of a citation mapping),
MATCHES (how a target is recognised in an item or a lead: the shared identifiers decide, then the URL, then the title).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import yaml

from . import leads as ledger
from .library import find_existing, norm_arxiv, norm_doi, norm_url, read_front_matter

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


def _ids(c: dict) -> dict:
    from .proof import isbn13
    return {"doi": norm_doi(c.get("doi")), "arxiv": norm_arxiv(c.get("arxiv")), "isbn": isbn13(c.get("isbn"))}


def matches(c: dict, other: dict) -> bool:
    """Whether `other` (an item's front matter, a lead) is the thing the citation `c` names. A shared identifier
    decides (equal: yes; all shared ones different: no); else the URL; else the title (and the edition when both
    name one)."""
    a, b = _ids(c), _ids(other)
    shared = [k for k in a if a[k] and b[k]]
    if shared:
        return any(a[k] == b[k] for k in shared)
    urls = {norm_url(other.get(k)) for k in ("url", "source_url") if other.get(k)}
    if c.get("url") and norm_url(c["url"]) in urls:
        return True
    title = _title_key(c.get("title"))
    if title and title == _title_key(other.get("title")):
        if c.get("edition") and other.get("edition"):
            from .filecheck import edition_number
            ea, eb = edition_number(str(c["edition"])), edition_number(str(other["edition"]))
            return ea is None or eb is None or ea == eb
        return True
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


def _in_library(c: dict) -> dict | None:
    try:
        return find_existing(doi=c.get("doi"), arxiv=c.get("arxiv"), url=c.get("url"))
    except OSError:
        return None


def outcome(rec: Any, t: dict, items: list[tuple[str, dict]] | None = None) -> dict:
    """The one outcome of target `t`, from the record: filed, else a negative or a lead from its leads, else a
    lead "not tried"."""
    c = t.get("citation") or {}
    route = ledger.route_of(rec)
    for path, meta in (_items(rec) if items is None else items):
        if matches(c, meta):
            return {"target": t["id"], "outcome": "filed", "item": Path(path).name, "route": route,
                    "detail": f"filed: {Path(path).name}"}
    known = _in_library(c)
    if known is not None:
        by = f" (saved by task {known['task_id']})" if known.get("task_id") and known["task_id"] != rec.id else ""
        return {"target": t["id"], "outcome": "filed", "item": Path(str(known.get("path"))).name,
                "route": route if not by else None, "detail": f"filed: already in the library{by}"}
    mine = [ld for ld in getattr(rec, "leads", None) or []
            if ld.get("target") == t["id"] or (not ld.get("target") and matches(c, ld))]
    absent = [ld for ld in mine if ld.get("closed_by") == "absent"]
    open_ = sorted((ld for ld in mine if ld.get("status") == "open"), key=lambda ld: ledger.RANK[ld["reason"]])
    for ld in absent[:1] or open_[:1]:
        neg = ledger.negative(ld)
        r = ledger.reason(ld["reason"])
        when = f"; retry after {ledger._when(ld['retry_at'])}" if ld.get("retry_at") else ""
        ev = f": {ld['evidence'][0]}" if ld.get("evidence") else ""
        return {"target": t["id"], "outcome": "negative" if neg else "lead", "negative": neg,
                "reason": ld["reason"], "lead": ld["id"], "route": ld.get("route") or route,
                "detail": (f"negative ({neg}, {r.name}){ev}{when}" if neg else f"lead ({r.name}){ev}")}
    return {"target": t["id"], "outcome": "lead", "reason": "not-tried", "lead": None, "route": None,
            "detail": "lead (not tried)"}


def outcomes(rec: Any) -> list[dict]:
    ledger.refresh(rec)
    items = _items(rec)
    return [outcome(rec, t, items) for t in getattr(rec, "targets", None) or []]


def settle(rec: Any) -> list[dict]:
    """The outcomes, with a lead "not tried" written into the record for every target that has none (the caller
    saves the record)."""
    out = outcomes(rec)
    by_id = {t["id"]: t for t in rec.targets}
    for o in out:
        if o.get("reason") == "not-tried":
            c = by_id[o["target"]].get("citation") or {}
            ld = ledger.note(rec, reason_name="not-tried", evidence="the task ended without trying it",
                             url=c.get("url"), doi=c.get("doi"), arxiv=c.get("arxiv"),
                             title=c.get("title") or c.get("text"), what=f"target {o['target']}",
                             kind=ledger._kind(c.get("kind"), c.get("doi"), c.get("arxiv")), target=o["target"])
            if ld["reason"] == "not-tried":
                ld["attempts"] = 0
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
    return [f"  {shown(by_id[o['target']])}: {o['outcome']}: {o['detail']}" + (f" [lead {o['lead']}]" if o.get("lead")
                                                                              else "")
            for o in outcomes(rec)]
