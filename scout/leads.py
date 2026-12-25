"""V2 N4: the lead ledger. A lead is something the task wanted and did not get yet: a paper, a file, a page or a
dataset, why it is blocked, the evidence, when to try again and how often it was tried. Leads are kept in the task
record (`TaskRecord.leads`), so they survive a resume and are carried by `scout complete` (N5); targets (N6) take
their outcome from them.

A lead is written where a tool gives up on a target: `download_file` and `save_to_library` with a URL when no
location gave a verified file (each location's failure read by `BLOCK_RULES`; F2's refusing hosts that were skipped
count as refusals), a hand-off to a person (`hand_to_human`, or the one `sign_in` / `sign_up` make), and a gate that
needs a person (a CAPTCHA or a bot check, a sign-in that failed: `GATE_REASONS`). A lead closes when the thing is
filed (by the task, by `scout retry-leads`, or by a person's drop that closes its hand-off) or when its absence is
proven.

A negative is never confused: `REASONS` says for each reason whether it is a negative and of which kind. An outage
(`outage`, `rate-limit`) is a negative to retry, with a time (`retry_at`): `python -m scout retry-leads <id>
--automatable` replays those through the same tools and gates (the task's own Tor choice and approval mode).
A proven absence (`absent`) is a negative that is never retried: only an authority's answer proves it
(`AUTHORITIES`: the registry of the DOI, arXiv for an arXiv id, the URL's own host for a target that is only a URL),
and only when every identifier the lead has is proven absent. A 404 from any other place is `not-found`: other
copies may exist, and the lead stays open for the model or a person. A CAPTCHA, a sign-in, a paywall or a hand-off is
never automatable: a later time does not fix them, a person does.

Tables, each one entry per case: REASONS (why a lead is blocked; their order is the precedence when several
locations failed differently), BLOCK_RULES (how one failure is read), AUTHORITIES (who can prove an absence),
GATE_REASONS (which gate refusals are leads), HANDOFF_WORDS (what a hand-off's reason says it needs), KINDS.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any, Callable

import httpx

from .library import norm_arxiv, norm_doi, norm_url
from .routes import RouteUnavailable

KINDS = ("paper", "file", "page", "dataset")
NEGATIVES = ("outage", "absent")            # the two kinds of negative; never confused
MAX_EVIDENCE = 6                            # evidence lines kept per lead (the newest)
EVIDENCE_CHARS = 240
RETRY_AFTER_CAP = 7 * 24 * 3600             # a server's Retry-After is honoured up to a week
RETRY_CALLS = 20                            # retry-leads calls a download again this often while it makes progress


@dataclass(frozen=True)
class Reason:
    """Why a lead is blocked. `negative`: "outage" (a later time may fix it), "absent" (proven: never retried) or
    None (a lead: something the model or a person can still try). `automatable`: `retry-leads --automatable`
    replays it (only outages: a later time fixes them, nothing else). `retry_after`: seconds until it is due."""
    name: str
    meaning: str
    negative: str | None = None
    automatable: bool = False
    retry_after: float | None = None
    person: bool = False                    # only a person can unlock it (a CAPTCHA, a sign-in, a paywall, a hand-off)


REASONS: tuple[Reason, ...] = (           # in precedence order: the first that applies to a lead names it
    Reason("absent", "proven absent: an authority (the DOI's registry, arXiv, the URL's own host) says it does not "
                     "exist", negative="absent"),
    Reason("rate-limit", "the host limits requests (HTTP 429): try again after its Retry-After",
           negative="outage", automatable=True, retry_after=15 * 60),
    Reason("outage", "the host did not answer, or answered with a server error (5xx, a timeout, a dropped "
                     "connection): try again later", negative="outage", automatable=True, retry_after=60 * 60),
    Reason("captcha", "a CAPTCHA or a bot check: a person solves it (Scout never does)", person=True),
    Reason("login", "the host asks to sign in (401, 407, a sign-in that failed)", person=True),
    Reason("paywall", "the host asks to pay (402), or serves a landing, login or paywall page instead of the file",
           person=True),
    Reason("refused", "the host refuses it (403, 451), or refused so often in the task that it was not asked "
                      "again", person=True),
    Reason("person", "handed to a person, who has not finished yet", person=True),
    Reason("wrong-file", "what came is not the file asked for (it failed verification)"),
    Reason("truncated", "every copy found was cut off (no end marker), and none had the rest"),
    Reason("not-found", "not found where it was looked for (404, 410), by a source that cannot prove it does not "
                        "exist elsewhere"),
    Reason("error", "the tool failed for a reason Scout could not name"),
    Reason("not-tried", "a target the task never tried (N6)"),
)
BY_NAME = {r.name: r for r in REASONS}
RANK = {r.name: i for i, r in enumerate(REASONS)}


def reason(name: str) -> Reason:
    return BY_NAME[name]


# -- reading one failure ---------------------------------------------------------------------------------------

@dataclass
class Seen:
    """One failed location, as `_fetch_from_locations` met it: the exception or the refused Download, where."""
    x: Any                                   # an exception, or a web.Download that is not verified
    url: str                                 # the location (its final URL when known)
    source: str = ""                         # the location's source in tools/locations.SOURCES
    skipped: str | None = None               # F2: the host was not asked (refused too often): why

    @property
    def status(self) -> int | None:
        if isinstance(self.x, httpx.HTTPStatusError):
            return self.x.response.status_code
        return getattr(self.x, "http_status", None)

    @property
    def retry_after(self) -> float | None:
        if isinstance(self.x, httpx.HTTPStatusError):
            from .resilience import retry_after_seconds
            return retry_after_seconds(self.x.response.headers)
        return None

    @property
    def problems(self) -> list[str]:
        return list(getattr(self.x, "problems", None) or [])


def _status_in(*codes: int) -> Callable[[Seen], str | None]:
    def test(s: Seen) -> str | None:
        return f"HTTP {s.status}" if s.status in codes else None
    return test


def _outage(s: Seen) -> str | None:
    from .resilience import TRANSIENT_STATUS, CircuitOpen, is_transient
    if s.status is not None and (s.status in TRANSIENT_STATUS or s.status >= 500) and s.status != 429:
        return f"HTTP {s.status}"
    if isinstance(s.x, BaseException) and not isinstance(s.x, httpx.HTTPStatusError) and (
            is_transient(s.x) or isinstance(s.x, (CircuitOpen, httpx.TransportError, TimeoutError))):
        return f"{type(s.x).__name__}: {str(s.x)[:120]}"
    if getattr(s.x, "cut_off", False) or getattr(s.x, "kept_partial", False) \
            or any("stopped answering" in p for p in s.problems):
        return "; ".join(s.problems)[:200] or "the transfer stopped"
    return None


def _html_instead(s: Seen) -> str | None:
    return "an HTML page instead of the file" if any(p.startswith("got an HTML page") for p in s.problems) else None


def _skipped(s: Seen) -> str | None:
    return s.skipped


def _truncated(s: Seen) -> str | None:
    return "no end marker, and no more bytes" if getattr(s.x, "truncated", False) else None


def _wrong(s: Seen) -> str | None:
    return "; ".join(s.problems)[:200] if s.problems else None


@dataclass(frozen=True)
class BlockRule:
    """One way to read a failed location: `test` returns the evidence, or None. The first rule that matches names
    the location's reason (BLOCK_RULES is in order)."""
    name: str
    reason: str
    test: Callable[[Seen], str | None]


BLOCK_RULES: tuple[BlockRule, ...] = (
    BlockRule("skipped", "refused", _skipped),
    BlockRule("rate-limit", "rate-limit", _status_in(429)),
    BlockRule("outage", "outage", _outage),
    BlockRule("login", "login", _status_in(401, 407)),
    BlockRule("payment", "paywall", _status_in(402)),
    BlockRule("refused", "refused", _status_in(403, 451)),
    BlockRule("missing", "not-found", _status_in(404, 410)),
    BlockRule("html", "paywall", _html_instead),
    BlockRule("truncated", "truncated", _truncated),
    BlockRule("wrong-file", "wrong-file", _wrong),
)


def read_failure(s: Seen) -> tuple[str, str]:
    """(reason, evidence) for one failed location."""
    for rule in BLOCK_RULES:
        why = rule.test(s)
        if why:
            return rule.reason, f"{s.url}: {why}"[:EVIDENCE_CHARS]
    detail = f"{type(s.x).__name__}: {str(s.x)[:120]}" if isinstance(s.x, BaseException) else "failed"
    return "error", f"{s.url}: {detail}"[:EVIDENCE_CHARS]


# -- who can prove an absence -------------------------------------------------------------------------------

@dataclass
class Want:
    """What a lead is about: the identifiers the caller gave (never the ones a lookup found)."""
    url: str | None = None
    doi: str | None = None
    arxiv: str | None = None
    title: str | None = None

    def identifiers(self) -> set[str]:
        ids = {k for k in ("doi", "arxiv") if getattr(self, k)}
        if not ids and not self.title and self.url:
            ids.add("url")                    # only a URL: the target is the file at that URL
        return ids


def _host(url: str | None) -> str:
    from urllib.parse import urlparse
    return (urlparse(url or "").hostname or "").lower().removeprefix("www.")


def _doi_registry(s: Seen, want: Want, answers: dict) -> str | None:
    if want.doi and answers.get(f"https://doi.org/{want.doi}") in (404, 410):
        return "doi"
    return None


ARXIV_HOSTS = ("arxiv.org", "export.arxiv.org")


def _arxiv(s: Seen, want: Want, answers: dict) -> str | None:
    """arXiv's own answer for the id's own PDF: the final URL is still on arXiv and names the id (a redirect to a
    CDN or a mirror that answers 404 proves nothing)."""
    if not (want.arxiv and s.source == "arxiv" and s.status in (404, 410)) or _redirected(s):
        return None
    from urllib.parse import urlparse
    path = urlparse(s.url or "").path
    ident = norm_arxiv(want.arxiv) or ""
    if _host(s.url) in ARXIV_HOSTS and ident and norm_arxiv(re.sub(r"^/(pdf|abs)/", "", path)) == ident:
        return "arxiv"
    return None


def _own_host(s: Seen, want: Want, answers: dict) -> str | None:
    """The URL's own answer: the 404 came for the URL asked itself, not for a place it redirected to."""
    if "url" in want.identifiers() and s.source in ("asked", "asked-free", "in progress") \
            and s.status in (404, 410) and not _redirected(s) and norm_url(s.url) == norm_url(want.url):
        return "url"
    return None


def _redirected(s: Seen) -> bool:
    """Whether the failed answer came after a redirect (httpx keeps the chain on the response)."""
    if isinstance(s.x, httpx.HTTPStatusError):
        return bool(s.x.response.history)
    return False


@dataclass(frozen=True)
class Authority:
    """A source whose answer proves that one identifier does not exist. `test` returns the identifier it proves
    absent ("doi", "arxiv", "url"), or None. A lead is absent only when every identifier it has is proven."""
    name: str
    meaning: str
    test: Callable[[Seen, Want, dict], str | None]


AUTHORITIES: tuple[Authority, ...] = (
    Authority("doi-registry", "doi.org answered 404 for the DOI: no such DOI is registered", _doi_registry),
    Authority("arxiv", "arXiv answered 404 for the arXiv id's own PDF: no such paper", _arxiv),
    Authority("own-host", "for a target that is only a URL: its own host answered 404 or 410", _own_host),
)


def proven_absent(seen: list[Seen], want: Want, answers: dict) -> list[str]:
    """The evidence that every identifier of `want` is absent, or [] (not proven)."""
    needed = want.identifiers()
    if not needed:
        return []
    proven: dict[str, str] = {}
    for a in AUTHORITIES:
        for s in seen or [Seen(None, "")]:
            ident = a.test(s, want, answers)
            if ident and ident not in proven:
                proven[ident] = f"{a.name}: {a.meaning}" + (f" ({s.url})" if s.url else "")
    return [proven[i] for i in sorted(needed)] if needed <= set(proven) else []


# -- the ledger --------------------------------------------------------------------------------------------

def route_of(rec: Any) -> str:
    """The routes the task's requests may leave by, in order (N1: `TaskRecord.routes`; each request takes the first
    listed route not known to be bad for its host); an older record without routes: its Tor choice."""
    routes = list(getattr(rec, "routes", None) or ())
    if routes:
        return ",".join(routes)
    return "tor" if getattr(rec, "tor", None) else "direct"


def route_used(rec: Any, urls: list[str | None], *, worked: bool = False) -> str | None:
    """The route the requests to these URLs' hosts last went by (N1's verdicts: every answer records the route it
    came by), the newest; `worked`: the newest that answered (a file that came). A task with one route: that one;
    None when the record does not say."""
    allowed = list(getattr(rec, "routes", None) or ())
    hosts = {(urlparse_host(u)) for u in urls if u} - {""}
    rows = [(r.get("at") or 0, i, r) for i, r in enumerate(getattr(rec, "route_verdicts", None) or [])
            if r.get("host") in hosts and r.get("route") and (r.get("ok") or not worked)]
    if rows:
        return max(rows, key=lambda x: x[:2])[2]["route"]
    if len(allowed) == 1:
        return allowed[0]
    if not allowed and getattr(rec, "tor", None) is not None:
        return "tor" if rec.tor else "direct"
    return None


def urlparse_host(url: str | None) -> str:
    from urllib.parse import urlparse
    try:
        return (urlparse(url or "").hostname or "").lower()
    except ValueError:
        return ""


def item_route(rec: Any, item: str) -> str | None:
    """The route an item of the task was fetched by (kept when it was filed: `state["item_routes"]`)."""
    got = (getattr(rec, "state", None) or {}).get("item_routes", {}).get(item)
    return got or route_used(rec, [])


def targets_of(lead: dict) -> list[str]:
    """The targets a lead is about (N6): several targets may name one thing (other pages of one paper)."""
    out = list(lead.get("targets") or [])
    if lead.get("target") and lead["target"] not in out:
        out.insert(0, lead["target"])
    return out


def disproved(lead: dict) -> dict:
    """The identifiers a lead closed as absent proves absent (`absent_ids`); an older lead: its own identifiers (a
    URL only when it names nothing else)."""
    if lead.get("closed_by") != "absent":
        return {}
    if lead.get("absent_ids"):
        return dict(lead["absent_ids"])
    out = {k: v for k, v in (("doi", norm_doi(lead.get("doi"))), ("arxiv", norm_arxiv(lead.get("arxiv")))) if v}
    if not out and lead.get("url") and not lead.get("title"):
        out["url"] = norm_url(lead["url"])
    return out


def _key(url: str | None, doi: str | None, arxiv: str | None, what: str | None = None) -> tuple:
    return (norm_doi(doi) or "", norm_arxiv(arxiv) or "", "" if (doi or arxiv) else (norm_url(url) or ""),
            "" if (doi or arxiv or url) else (what or ""))


def key_of(lead: dict) -> tuple:
    return _key(lead.get("url"), lead.get("doi"), lead.get("arxiv"), lead.get("what"))


def _kind(kind: str | None, doi: Any, arxiv: Any) -> str:
    if doi or arxiv:
        return "paper"
    return kind if kind in KINDS else "file"


def open_ones(rec: Any) -> list[dict]:
    return [ld for ld in getattr(rec, "leads", None) or [] if ld.get("status") == "open"]


def note(rec: Any, *, reason_name: str, evidence: list[str] | str, url: str | None = None, kind: str | None = None,
         doi: str | None = None, arxiv: str | None = None, title: str | None = None, what: str | None = None,
         tool: str | None = None, replay: dict | None = None, retry_after: float | None = None,
         handoff: str | None = None, target: str | None = None, now: float | None = None,
         absent_ids: dict | None = None, route: str | None = None) -> dict:
    """Open a lead, or update the open lead on the same thing (one attempt more, the newest reason and evidence).
    A hand-off never hides why it was needed: a lead blocked by a CAPTCHA, a sign-in or a paywall keeps that reason.
    A "not tried" (N6's settle) never changes a lead on the same thing: it only names its target on it. A proven
    absence closes the lead at once, naming the identifiers it disproves (`absent_ids`). `route`: the route the
    failing requests went by (`route_used`); `lead["route"]` stays the routes the task allows. The caller saves the
    record."""
    r = reason(reason_name)
    now = time.time() if now is None else now
    evidence = [evidence] if isinstance(evidence, str) else list(evidence)
    evidence = [str(e)[:EVIDENCE_CHARS] for e in evidence if e]
    k = _key(url, doi, arxiv, what)
    lead = next((ld for ld in open_ones(rec) if key_of(ld) == k), None)
    if lead is not None and r.name == "not-tried":
        if target and target not in targets_of(lead):
            lead["targets"] = targets_of(lead) + [target]
            lead["target"] = lead.get("target") or target
        return lead
    if lead is None:
        n = len(rec.leads) + 1
        lead = {"id": f"l{n}", "status": "open", "kind": _kind(kind, doi, arxiv), "url": url, "doi": doi,
                "arxiv": arxiv, "title": title, "what": what, "reason": r.name, "evidence": [], "attempts": 0,
                "retry_at": None, "opened": round(now, 3), "updated": None, "closed": None, "closed_by": None,
                "item": None, "tool": tool, "replay": replay, "handoff": handoff, "target": target,
                "targets": [target] if target else [], "route": route_of(rec), "route_used": None}
        rec.leads.append(lead)
    elif not (r.name == "person" and reason(lead["reason"]).person):
        lead["reason"] = r.name
    for f, v in (("title", title), ("tool", tool), ("replay", replay), ("handoff", handoff), ("target", target)):
        if v and not lead.get(f):
            lead[f] = v
    if target and target not in targets_of(lead):
        lead["targets"] = targets_of(lead) + [target]
    if r.name != "not-tried":
        lead["attempts"] += 1
    lead["updated"] = round(now, 3)
    lead["route"] = route_of(rec)
    if route:
        lead["route_used"] = route
    if absent_ids:
        lead["absent_ids"] = dict(absent_ids)
    lead["evidence"] = (lead["evidence"] + [e for e in evidence if e not in lead["evidence"]])[-MAX_EVIDENCE:]
    lr = reason(lead["reason"])
    if lr.automatable:
        wait = lr.retry_after or 0
        if retry_after is not None:
            wait = max(wait, min(float(retry_after), RETRY_AFTER_CAP))
        lead["retry_at"] = round(now + wait, 3)
    else:
        lead["retry_at"] = None
    if lr.negative == "absent":
        close(lead, "absent", now=now)
    return lead


def close(lead: dict, how: str, *, item: str | None = None, now: float | None = None) -> dict:
    lead.update({"status": "closed", "closed": round(time.time() if now is None else now, 3), "closed_by": how,
                 "retry_at": None})
    if item:
        lead["item"] = item
    return lead


def from_fetch(rec: Any, a: dict, out: dict, *, tool: str, now: float | None = None,
               identity: dict | None = None) -> dict | None:
    """A download (download_file, or save_to_library with a url) that gave up: one lead from what each location
    did (`out["seen"]`, F2's skipped hosts too). The reason is the first in REASONS that any location shows, or a
    proven absence when an authority proves every identifier absent. `identity`: what the lead is about when the
    call is a replay (`replay_for` keeps it apart from the filing name it made up), never the call's own title."""
    seen: list[Seen] = list(out.get("seen") or [])
    read = [read_failure(s) for s in seen]
    who = identity if identity is not None else {"url": a.get("url"), "doi": a.get("doi"), "arxiv": a.get("arxiv"),
                                                 "title": a.get("expected_title") or a.get("title")}
    want = Want(url=who.get("url"), doi=who.get("doi"), arxiv=who.get("arxiv"), title=who.get("title") or None)
    absent = proven_absent(seen, want, out.get("answers") or {})
    absent_ids = None
    if absent:
        absent_ids = {k: (norm_url(want.url) if k == "url" else norm_doi(want.doi) if k == "doi"
                          else norm_arxiv(want.arxiv)) for k in want.identifiers()}
    if absent:
        name, evidence = "absent", absent
    elif read:
        name = min((r for r, _ in read), key=lambda n: RANK[n])
        evidence = [e for r, e in read if r == name] + [e for r, e in read if r != name]
    else:
        name, evidence = "not-found", ["no location to try was found"]
    retry_after = max((s.retry_after for s in seen if s.retry_after is not None), default=None)
    title = (str(who.get("title") or "")).strip() or None
    kind = "dataset" if a.get("kind") == "dataset" else "paper" if a.get("kind") == "paper" else "file"
    used = route_used(rec, [s.url for s in seen if not s.skipped])
    return note(rec, reason_name=name, evidence=evidence, url=a.get("url"), kind=kind, doi=a.get("doi"),
                arxiv=a.get("arxiv"), title=title, tool=tool, replay=replay_for(tool, a, identity=who),
                retry_after=retry_after, now=now, absent_ids=absent_ids, route=used)


REPLAY_FIELDS = ("url", "title", "kind", "doi", "arxiv", "expected_kind", "expected_title", "sha256", "filename",
                 "authors", "year", "source", "source_url", "licence", "edition", "isbn")


def replay_for(tool: str, a: dict, identity: dict | None = None) -> dict:
    """How `retry-leads` replays a lead: always `save_to_library` with the url (F2: download, verify and file in one
    step, through the same gates), so a lead that a later time fixes is filed, not only fetched. A filing needs a
    title: one made up from the URL is filing metadata only, so the replay keeps what the lead is about apart
    (`identity`: the url, DOI, arXiv id and the title the caller gave), and a replay is judged by that."""
    args = {k: a[k] for k in REPLAY_FIELDS if a.get(k) not in (None, "", [])}
    if not args.get("title"):
        name = (a.get("url") or "").rstrip("/").rsplit("/", 1)[-1]
        args["title"] = a.get("expected_title") or name or a.get("url") or "file"
    if not args.get("kind"):
        args["kind"] = "paper" if (a.get("doi") or a.get("arxiv")) else "other"
    who = identity if identity is not None else {"url": a.get("url"), "doi": a.get("doi"), "arxiv": a.get("arxiv"),
                                                 "title": a.get("expected_title") or a.get("title")}
    return {"tool": "save_to_library", "args": args,
            "identity": {k: v for k, v in who.items() if v not in (None, "")}}


GATE_REASONS: dict[str, str] = {           # Q8 gates whose refusal leaves a lead (the gate -> the lead's reason)
    "captcha": "captcha",
    "bot-check": "captcha",
    "sign-in-failed": "login",
    "password": "login",
}


def from_denial(rec: Any, gate: str, refused: str, url: str | None, *, tool: str | None = None) -> dict | None:
    """A gate that needs a person refused (a CAPTCHA, a bot check, a sign-in): the thing behind it is a lead that
    only a person can unlock. Other gates are not leads (the hints say what unlocks them)."""
    name = GATE_REASONS.get(gate)
    if name is None:
        return None
    return note(rec, reason_name=name, evidence=f"gate {gate}: {refused}", url=url, kind="page",
                what=None if url else refused, tool=tool)


HANDOFF_WORDS: tuple[tuple[str, str], ...] = (   # (a pattern in the hand-off's reason, the lead's reason)
    (r"captcha|bot[- ]check|robot|verify (that )?you are human", "captcha"),
    (r"sign[- ]?in|log[- ]?in|two[- ]factor|2fa|password|account", "login"),
    (r"pay|purchase|subscri|paywall|buy\b|price", "paywall"),
)


def from_handoff(rec: Any, h: dict) -> dict:
    """A hand-off to a person: what it was for is a lead until the hand-off closes (refresh)."""
    text = str(h.get("reason") or "").lower()
    name = next((r for p, r in HANDOFF_WORDS if re.search(p, text)), "person")
    e = h.get("expected_file") or {}
    ident = str(e.get("identifier") or "")
    from .library import norm_arxiv as _na
    doi = ident if re.match(r"^(doi:|https?://(dx\.)?doi\.org/)?10\.\d{4,9}/", ident, re.I) else None
    arxiv = ident if not doi and re.fullmatch(r"(arxiv:)?\d{4}\.\d{4,5}(v\d+)?", ident, re.I) else None
    kind = "paper" if (doi or arxiv) else "file" if e else "page"
    lead = note(rec, reason_name=name, evidence=f"hand-off {h.get('id')}: {h.get('reason') or ''}",
                url=h.get("url") if not (doi or arxiv) else None, kind=kind, doi=doi,
                arxiv=_na(arxiv) if arxiv else None, title=e.get("title") or None,
                what=None if h.get("url") or doi or arxiv else f"hand-off {h.get('id')}", tool="hand_to_human",
                handoff=h.get("id"))
    lead["handoff"] = h.get("id")
    return lead


def filed(rec: Any, *, urls: list[str | None], doi: str | None, arxiv: str | None, item: str,
          now: float | None = None) -> list[dict]:
    """Something was filed: every open lead on it closes as filed (by DOI, arXiv id, or one of its URLs)."""
    d, ax = norm_doi(doi), norm_arxiv(arxiv)
    us = {norm_url(u) for u in urls if u}
    done = []
    for ld in open_ones(rec):
        if (d and norm_doi(ld.get("doi")) == d) or (ax and norm_arxiv(ld.get("arxiv")) == ax) \
                or (ld.get("url") and norm_url(ld["url"]) in us):
            done.append(close(ld, "filed", item=item, now=now))
    return done


def merge(source: Any, target: Any) -> list[dict]:
    """A sub-agent's leads into its parent's record, each marked with the task it came from: an open lead on the
    same thing in the parent takes the part's newer reason and evidence; a lead the part closed closes the parent's."""
    added = []
    for ld in getattr(source, "leads", None) or []:
        mine = next((x for x in open_ones(target) if key_of(x) == key_of(ld)), None)
        if mine is not None:
            if ld.get("status") == "closed":
                close(mine, ld.get("closed_by") or "filed", item=ld.get("item"))
            elif (ld.get("updated") or 0) >= (mine.get("updated") or 0):
                mine.update({k: ld[k] for k in ("reason", "retry_at", "route", "route_used") if k in ld})
                for k in ("replay", "tool", "absent_ids"):           # how to retry it goes with the reason
                    if ld.get(k):
                        mine[k] = ld[k]
                for t in targets_of(ld):
                    if t not in targets_of(mine):
                        mine["targets"] = targets_of(mine) + [t]
                mine["evidence"] = (mine["evidence"] + [e for e in ld.get("evidence") or []
                                                        if e not in mine["evidence"]])[-MAX_EVIDENCE:]
            continue
        if any(key_of(x) == key_of(ld) and x.get("from_lead") == ld.get("id") for x in target.leads):
            continue                                  # merged before (a closed copy)
        c = {**ld, "id": f"l{len(target.leads) + 1}", "from_task": ld.get("from_task") or source.id,
             "from_lead": ld.get("id")}
        target.leads.append(c)
        added.append(c)
    return added


def refresh(rec: Any, now: float | None = None) -> list[dict]:
    """Leads whose hand-off a person closed (S6) close too: as filed when the hand-off saved a file."""
    by_id = {h.get("id"): h for h in getattr(rec, "handoffs", None) or []}
    done = []
    for ld in open_ones(rec):
        h = by_id.get(ld.get("handoff"))
        if h is not None and h.get("status") == "closed":
            saved = h.get("saved") or []
            done.append(close(ld, "filed" if saved else "handoff",
                              item=str(saved[0]).rsplit("/", 1)[-1] if saved else None, now=now))
    return done


def automatable(lead: dict) -> bool:
    return lead.get("status") == "open" and reason(lead.get("reason", "error")).automatable \
        and bool((lead.get("replay") or {}).get("args", {}).get("url"))


def due(lead: dict, now: float | None = None) -> bool:
    return automatable(lead) and float(lead.get("retry_at") or 0) <= (time.time() if now is None else now)


def negative(lead: dict) -> str | None:
    return reason(lead.get("reason", "error")).negative


def _when(t: float | None) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) if t else "-"


def describe(lead: dict) -> str:
    """One line for `scout leads`, `scout show` and the model."""
    r = reason(lead.get("reason", "error"))
    what = lead.get("doi") and f"doi:{lead['doi']}" or lead.get("arxiv") and f"arXiv:{lead['arxiv']}" \
        or lead.get("url") or lead.get("what") or "?"
    title = f" \"{lead['title']}\"" if lead.get("title") else ""
    neg = f" negative ({r.negative})" if r.negative else ""
    if lead.get("status") == "open":
        state = "automatable, retry after " + _when(lead.get("retry_at")) if automatable(lead) else \
            "needs a person" if r.person else "open"
    else:
        state = f"closed {_when(lead.get('closed'))} ({lead.get('closed_by')}" + (
            f": {lead['item']}" if lead.get("item") else "") + ")"
    tgts = targets_of(lead)
    tgt = f" target{'s' if len(tgts) > 1 else ''} {', '.join(tgts)}" if tgts else ""
    route = (f"route {lead['route_used']} (allowed {lead.get('route')})" if lead.get("route_used")
             and lead.get("route_used") != lead.get("route") else f"route {lead.get('route')}")
    src = f" [from {lead['from_task']}]" if lead.get("from_task") else ""
    return (f"{lead.get('id')} {lead.get('kind')} {what}{title}: {lead.get('reason')}{neg}; {state}; "
            f"{lead.get('attempts', 0)} attempt(s), {route}{tgt}{src}")


def for_show(leads: list[dict]) -> list[str]:
    out = []
    for ld in leads:
        out.append("  " + describe(ld))
        for e in ld.get("evidence") or []:
            out.append(f"      {e}")
    return out


# -- retry-leads -------------------------------------------------------------------------------------------

class NoModel:
    """retry-leads asks no model: a replay is the tool alone. Any model call is a bug."""

    def chat(self, *a: Any, **kw: Any) -> Any:
        raise RuntimeError("retry-leads replays tools only; it never asks the model")


def retry(rec: Any, *, now: float | None = None, early: bool = False, client_factory: Callable[..., Any] | None = None,
          notify: Callable[[str], None] | None = None) -> list[dict]:
    """Replay the record's automatable leads (outages and rate limits) that are due (`early`: also those whose time
    has not come) through the agent's own tool (`save_to_library` with the url: download, verify, file; every gate
    of it), on the task's own Tor choice, with no model. A lead that is filed closes; one that fails again is read
    again (its reason, its evidence, its next time; a proven absence closes it). Every replay is a step in the
    record. Returns what happened, one entry per lead."""
    from .agent import Scout
    from .net import http_client
    now = time.time() if now is None else now
    say = notify or (lambda m: None)
    todo = [ld for ld in open_ones(rec) if automatable(ld) and (early or due(ld, now))]
    if not todo:
        return []
    if early:
        # An explicit early retry can recheck a service outage. A rate limit, challenge
        # or site refusal remains in force, even for an outage lead on that same host.
        outages = {urlparse_host(ld.get("url")) for ld in todo if ld.get("reason") == "outage"}
        for row in rec.route_verdicts:
            if row.get("stop") == 503 and row.get("host") in outages:
                row["until"] = 0
    if early and rec.state.get("retry_leads_pause") and rec.pause_reason == "route-down":
        # Re-open the routes that failed to start, preserving every site-specific refusal.
        from .routes import ANY_HOST
        for row in rec.route_verdicts:
            if row.get("host") == ANY_HOST and not row.get("ok"):
                row["until"] = 0
    scout = Scout(rec, llm=NoModel(), client_factory=client_factory or http_client)
    results: list[dict] = []
    try:
        from . import routes
        # A fresh client opens every usable route. Recheck only those a previous run would skip.
        verdicts = routes.verdicts_of(rec)
        held = [name for name in rec.routes or () if verdicts.unavailable(name)]
        if held and client_factory is None:
            routes.check_routes(held, verdicts, rec)
        _replay(scout, rec, todo, results, say)
    except RouteUnavailable as e:
        route_down(rec, e)
        raise
    previous = rec.state.pop("retry_leads_pause", None)
    if previous and (rec.status, rec.pause_reason) == ("waiting", "route-down"):
        rec.status, rec.pause_reason = previous
    closed = sum(r["status"] == "closed" for r in results)
    rec.report = (rec.report or "") + (f"\n\n_retry-leads {time.strftime('%Y-%m-%d %H:%M')}: {len(results)} lead(s) "
                                       f"retried, {closed} closed; the outcomes now: `python -m scout show {rec.id}`._")
    rec.save()
    return results


def route_down(rec: Any, e: Exception) -> None:
    """N1 for retry-leads: no route the task lists could be opened. The task waits (route-down) with the verdict
    that says so (it is in the record's route_verdicts already); its routes stay as they are; saved."""
    if (rec.status, rec.pause_reason) != ("waiting", "route-down"):
        rec.state["retry_leads_pause"] = [rec.status, rec.pause_reason]
    rec.status, rec.pause_reason = "waiting", "route-down"
    rec.report = (rec.report or "") + (f"\n\n_retry-leads {time.strftime('%Y-%m-%d %H:%M')}: paused, no route of "
                                       f"this task can be used ({str(e)[:300]}). Scout never takes a route the task "
                                       f"does not list: check it (`python -m scout doctor --task {rec.id}`), then "
                                       f"`python -m scout retry-leads {rec.id} --automatable` or resume it._")
    rec.save()


def _replay(scout: Any, rec: Any, todo: list[dict], results: list[dict], say: Callable[[str], None]) -> None:
    from .agent import _partial_progress
    with scout.client_factory(scout._task_routes()) as client:     # N1: the task's routes and verdicts
        for ld in todo:
            tool, args = ld["replay"]["tool"], dict(ld["replay"]["args"])
            # Older records kept the original citation on the lead alone. The filing
            # arguments may already contain a title generated from the URL.
            identity = ld["replay"].get("identity")
            if identity is None:
                identity = {k: ld.get(k) or args.get(k) for k in ("url", "doi", "arxiv")}
                title = ld.get("title")
                generated = replay_for(tool, identity)["args"]["title"]
                if title == generated == args.get("title") and ld.get("attempts", 0) > 1:
                    title = None
                identity["title"] = args.get("expected_title") or title
            scout._replay_identity = identity
            t0 = time.perf_counter()
            res: Any = None
            for _ in range(RETRY_CALLS):
                try:
                    res = scout.call(client, tool, args)
                except Exception as e:  # noqa: BLE001 - a replay that fails is recorded, never stops the others
                    if isinstance(e, RouteUnavailable):
                        raise
                    res = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
                if not _partial_progress(res):        # F1: a download that moved on is called again
                    break
            ok = isinstance(res, dict) and bool(res.get("saved") or res.get("already_in_library"))
            if ok and ld.get("status") == "open":     # already in the library: filed all the same
                close(ld, "filed", item=str(res.get("item") or ""), now=time.time())
            rec.log(tool, args, ok, f"retry-leads {ld['id']}: " + str(res)[:400], time.perf_counter() - t0)
            entry = {"lead": ld["id"], "at": round(time.time(), 3), "ok": ok, "status": ld["status"],
                     "reason": ld["reason"], "item": ld.get("item")}
            rec.state.setdefault("lead_retries", []).append(entry)
            rec.save()
            say(describe(ld))
            results.append(entry)


# -- the commands (scout/cli.py hands these over) ------------------------------------------------------------

def cmd_leads(a: Any) -> int:
    """`python -m scout leads [<id>] [--open]`: one line per lead (and its evidence), for one task or every task."""
    import sys
    from .task import TaskRecord
    if a.task_id:
        try:
            ids = [TaskRecord.load(a.task_id).id]
        except FileNotFoundError:
            print(f"error: no task {a.task_id!r}", file=sys.stderr)
            return 2
    else:
        ids = TaskRecord.list_ids()
    shown = 0
    for tid in ids:
        rec = TaskRecord.load(tid)
        refresh(rec)                              # shown as they are: a closed hand-off closes its lead (not saved)
        ls = [ld for ld in rec.leads if ld.get("status") == "open" or not a.open]
        if not ls:
            continue
        shown += len(ls)
        print(f"{tid}  ({sum(ld.get('status') == 'open' for ld in rec.leads)} open of {len(rec.leads)})")
        print("\n".join(for_show(ls)))
    if not shown:
        print("No leads." if not a.task_id else f"Task {ids[0]}: no leads.")
    elif any(automatable(ld) for tid in ids for ld in TaskRecord.load(tid).leads):
        print("\nAutomatable leads (outages, rate limits) are replayed by `python -m scout retry-leads <id> "
              "--automatable`.")
    return 0


def cmd_retry(a: Any) -> int:
    """`python -m scout retry-leads <id> --automatable [--early]`: replay the task's leads a later time can fix
    (outages, rate limits), through the same tool and gates, on the task's Tor choice; never a CAPTCHA, a sign-in, a
    paywall, a hand-off or a proven absence. Held under the task's lock with run.json written, so neither a resume
    nor `scout handoffs` works on the task meanwhile; refused while the task runs."""
    import sys
    from . import liveness
    from .task import TaskRecord, task_lock
    try:
        rec = TaskRecord.load(a.task_id)
    except FileNotFoundError:
        print(f"error: no task {a.task_id!r}", file=sys.stderr)
        return 2
    if rec.tor is None:
        print(f"error: task {rec.id} has no Tor choice in its record; resume it once to set it", file=sys.stderr)
        return 2
    with task_lock(rec.dir):
        rec = TaskRecord.load(rec.id)
        kind, detail = liveness.classify(rec)
        if kind in (liveness.LIVE, liveness.UNKNOWN):
            print(f"error: task {rec.id} cannot be changed now: {detail}", file=sys.stderr)
            return 1
        refresh(rec)
        todo = [ld for ld in open_ones(rec) if automatable(ld)]
        due_now = [ld for ld in todo if a.early or due(ld)]
        for ld in open_ones(rec):
            if not automatable(ld):
                print(f"not retried: {describe(ld)}")
        for ld in todo:
            if ld not in due_now:
                print(f"not due yet (--early to try now): {describe(ld)}")
        if not due_now:
            rec.save()
            print(f"Task {rec.id}: no automatable lead is due.")
            return 0
        from .vms import VmError
        try:
            with liveness.running(rec.dir, steps=len(rec.steps)):
                out = retry(rec, early=a.early, notify=print)
        except VmError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        except RouteUnavailable as e:            # saved as waiting / route-down with its verdict (route_down)
            print(f"error: no route of task {rec.id} can be used ({e}); it waits (route-down), its routes "
                  f"unchanged: `python -m scout doctor --task {rec.id}`", file=sys.stderr)
            return 1
    closed = sum(1 for r in out if r["status"] == "closed")
    print(f"Task {rec.id}: {len(out)} lead(s) retried, {closed} closed.")
    return 0 if closed == len(out) else 1
