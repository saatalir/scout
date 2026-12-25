"""F2: where a file can be fetched from, in order, and which hosts are no longer asked in a task.

For a paper (a DOI or an arXiv id known), the free copies come before the publisher: `SOURCES` is one ordered table
(arXiv, Europe PMC's rendered PDF, the open-access locations OpenAlex lists, then the URL asked when it is a
publisher's, OpenAlex's other locations, and the PDF links the landing page advertises). Each source is asked only
when the ones before it gave nothing that worked (`plan` is lazy: a lookup costs a request). Without an identifier
the URL asked comes first; when it fails, the work is looked up by its title (OpenAlex) and the table follows.

A host that refuses twice in a task (`REFUSAL_RULES`: 401, 402, 403, 407, 451; an HTML page, a login or paywall page,
instead of the file) is not asked again in that task (`Refusals`, kept in the task record's state, so a resumed task
remembers); the tool says so. A missing file (404) is not a refusal.

Every request goes through the client the caller gives (scout.net.http_client(tor), rule 10).
"""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator
from urllib.parse import quote, urlparse

import httpx

from . import web

MAX_LOCATIONS = 6                      # locations tried in one call
REFUSALS_BEFORE_SKIP = 2               # a host that refused this often in a task is not asked again in it
# Hosts whose copies are free by what they are (a preprint server, a public archive): the URL asked counts as free
FREE_HOSTS = ("arxiv.org", "export.arxiv.org", "europepmc.org", "ebi.ac.uk", "ncbi.nlm.nih.gov", "zenodo.org",
              "biorxiv.org", "medrxiv.org", "osf.io", "hal.science", "archives-ouvertes.fr")


@dataclass
class Ids:
    url: str                            # the URL asked
    doi: str | None = None
    arxiv: str | None = None
    title: str | None = None
    looked_up: bool = False
    oa_pdf: str | None = None           # the open-access PDF OpenAlex gave for the title
    memo: dict = field(default_factory=dict)

    @property
    def known(self) -> bool:
        return bool(self.doi or self.arxiv)


@dataclass(frozen=True)
class Location:
    url: str
    source: str
    free: bool


def host_of(url: str) -> str:
    return (urlparse(url).hostname or "").lower().removeprefix("www.")


def is_free_host(url: str) -> bool:
    h = host_of(url)
    return any(h == f or h.endswith("." + f) for f in FREE_HOSTS)


# -- the sources ---------------------------------------------------------------------------------------------------

def _arxiv(client: httpx.Client, ids: Ids) -> list[Location]:
    if not ids.arxiv:
        return []
    a = re.sub(r"v\d+$", "", re.sub(r"^(https?://arxiv\.org/(abs|pdf)/|arxiv:)", "", ids.arxiv.strip(), flags=re.I))
    return [Location(f"https://arxiv.org/pdf/{a}", "arxiv", True)]


def _europepmc(client: httpx.Client, ids: Ids) -> list[Location]:
    if not ids.doi:
        return []
    r = client.get("https://www.ebi.ac.uk/europepmc/webservices/rest/search",
                   params={"query": f'DOI:"{ids.doi}"', "format": "json", "resultType": "lite", "pageSize": 1})
    if r.status_code != 200:
        return []
    out = []
    for w in (r.json().get("resultList") or {}).get("result") or []:
        pmcid = w.get("pmcid")
        if pmcid and (w.get("isOpenAccess") == "Y" or w.get("inEPMC") == "Y" or w.get("inPMC") == "Y"):
            out.append(Location(f"https://europepmc.org/articles/{quote(pmcid)}?pdf=render", "europepmc", True))
    return out[:1]


def _openalex_work(client: httpx.Client, ids: Ids) -> dict:
    if "openalex" not in ids.memo:
        ids.memo["openalex"] = {}
        if ids.doi:
            r = client.get(f"https://api.openalex.org/works/doi:{ids.doi.strip()}")
            if r.status_code == 200 and isinstance(r.json(), dict):
                ids.memo["openalex"] = r.json()
    return ids.memo["openalex"]


def _openalex_locations(client: httpx.Client, ids: Ids, free: bool) -> list[Location]:
    w = _openalex_work(client, ids)
    locs = []
    best = (w.get("best_oa_location") or {}).get("pdf_url")
    if free and best:
        locs.append(Location(best, "openalex", True))
    for l in w.get("locations") or []:
        if l.get("pdf_url") and bool(l.get("is_oa")) == free:
            locs.append(Location(l["pdf_url"], "openalex", free))
    if free and ids.oa_pdf:
        locs.append(Location(ids.oa_pdf, "openalex", True))
    return locs


def _asked(free: bool) -> Callable[[httpx.Client, Ids], list[Location]]:
    def find(client: httpx.Client, ids: Ids) -> list[Location]:
        return [Location(ids.url, "asked-free" if free else "asked", free)] if is_free_host(ids.url) == free else []
    return find


def own_status(r: httpx.Response, asked: str) -> int | None:
    """N4: the status the asked URL's own host gave, never one a redirect led to: the first answer of the chain when
    its request was the URL asked (doi.org's 302 to a publisher that answers 404 is doi.org's 302), else None."""
    first = r.history[0] if r.history else r
    try:
        same = host_of(str(first.request.url)) == host_of(asked)
    except RuntimeError:                       # a response made without a request: only the status is known
        same = not r.history
    return first.status_code if same else None


def _landing(client: httpx.Client, ids: Ids) -> list[Location]:
    for page in [p for p in (ids.url, f"https://doi.org/{ids.doi}" if ids.doi else None) if p]:
        try:
            r = client.get(page)
        except Exception:  # noqa: BLE001 - one page failing must not stop the next
            continue
        ids.memo.setdefault("answers", {})[page] = own_status(r, page)  # N4: doi.org's own 404 proves no such DOI
        if r.status_code == 200 and "html" in r.headers.get("content-type", ""):
            return [Location(u, "landing", False) for u in web._landing_pdf_links(r.text, str(r.url))]
    return []


@dataclass(frozen=True)
class Source:
    """One place a copy of a paper may be. `free`: a free copy (tried before the publisher's). A new source is one
    entry in SOURCES, in its place in the order."""
    name: str
    free: bool
    meaning: str
    find: Callable[[httpx.Client, Ids], list[Location]]


SOURCES: tuple[Source, ...] = (
    Source("asked-free", True, "the URL asked, when its host is a free archive (FREE_HOSTS)", _asked(True)),
    Source("arxiv", True, "arXiv's PDF of the arXiv id", _arxiv),
    Source("europepmc", True, "Europe PMC's rendered PDF (`?pdf=render`) of the DOI's open-access full text",
           _europepmc),
    Source("openalex-oa", True, "the open-access PDF locations OpenAlex lists for the DOI (its best one first)",
           lambda c, ids: _openalex_locations(c, ids, True)),
    Source("asked", False, "the URL asked, a publisher's", _asked(False)),
    Source("openalex-other", False, "the other PDF locations OpenAlex lists for the DOI",
           lambda c, ids: _openalex_locations(c, ids, False)),
    Source("landing", False, "the PDF links the asked page or the DOI's landing page advertises", _landing),
)


def _look_up(client: httpx.Client, ids: Ids) -> None:
    """No identifier: the work looked up by its title (OpenAlex), once."""
    if ids.looked_up or ids.known or not ids.title:
        return
    ids.looked_up = True
    try:
        ids.doi, ids.arxiv, ids.oa_pdf = web._lookup_title(client, ids.title)
    except Exception:  # noqa: BLE001 - best effort
        pass


def plan(client: httpx.Client, ids: Ids, *, alternatives: bool = True, first: str | None = None) -> Iterator[Location]:
    """The locations to try, lazily, each URL once. `first`: a location a call before this one was in the middle of
    (its bytes are kept). `alternatives` False: only the URL asked (a dataset's own link)."""
    seen: set[str] = set()

    def new(loc: Location) -> bool:
        if not loc.url or loc.url in seen:
            return False
        seen.add(loc.url)
        return True

    if first and new(Location(first, "in progress", is_free_host(first))):
        yield Location(first, "in progress", is_free_host(first))
    if not alternatives:
        if new(Location(ids.url, "asked", is_free_host(ids.url))):
            yield Location(ids.url, "asked", is_free_host(ids.url))
        return
    if not ids.known:                                     # no identifier: the URL asked first, then look it up
        if new(Location(ids.url, "asked", is_free_host(ids.url))):
            yield Location(ids.url, "asked", is_free_host(ids.url))
        _look_up(client, ids)
    for src in SOURCES:
        try:
            found = src.find(client, ids)
        except Exception:  # noqa: BLE001 - one lookup failing must not stop the others
            found = []
        for loc in found:
            if new(loc):
                yield loc


# -- hosts that refuse ---------------------------------------------------------------------------------------------

REFUSING_STATUS = frozenset({401, 402, 403, 407, 451})


@dataclass(frozen=True)
class RefusalRule:
    """One way a host refuses a file. `test` reads a refused Download, or the exception a fetch raised."""
    name: str
    meaning: str
    test: Callable[[Any], str | None]


def _by_status(x: Any) -> str | None:
    status = getattr(x, "http_status", None)
    if status is None and isinstance(x, httpx.HTTPStatusError):
        status = x.response.status_code
    return f"HTTP {status}" if status in REFUSING_STATUS else None


def _html_instead(x: Any) -> str | None:
    problems = getattr(x, "problems", None) or []
    return "an HTML page instead of the file" if any(p.startswith("got an HTML page") for p in problems) else None


REFUSAL_RULES: tuple[RefusalRule, ...] = (
    RefusalRule("status", "an answer that refuses: 401, 402, 403, 407, 451", _by_status),
    RefusalRule("html", "an HTML page (a landing, login or paywall page) where the file should be", _html_instead),
)


def refusal(x: Any) -> str | None:
    """Why a failed fetch counts as the host refusing, or None (a missing file, a cut, a wrong file)."""
    for rule in REFUSAL_RULES:
        why = rule.test(x)
        if why:
            return why
    return None


def host_key(host: str) -> str:
    return "host:" + hashlib.sha256(host.encode()).hexdigest()[:24]


def migrate_state(state: dict) -> None:
    """Older records keyed these maps by free text, which the secret scrubber never touches."""
    hosts = state.get("refusing_hosts") or {}
    for host in list(hosts):
        if host.startswith("#") and len(host) == 65:
            hosts["host:" + host[1:25]] = hosts.pop(host)
        elif not host.startswith("host:"):
            hosts[host_key(host)] = {**hosts.pop(host), "host": host}
    downloads = state.get("downloads_in_progress") or {}
    for url in list(downloads):
        if isinstance(downloads[url], str):
            from .fetch import key_for
            downloads[key_for(url)] = {"next": downloads.pop(url)}


class Refusals:
    """The hosts that refused in this task, kept in the task record's state (`refusing_hosts`)."""

    def __init__(self, state: dict):
        migrate_state(state)
        self.hosts: dict = state.setdefault("refusing_hosts", {})

    def note(self, url: str, x: Any) -> str | None:
        why = refusal(x)
        host = host_of(url)
        if why and host:
            h = self.hosts.setdefault(host_key(host), {"host": host, "count": 0, "why": []})
            h["at"] = time.time()
            h["count"] += 1
            if why not in h["why"]:
                h["why"].append(why)
        return why

    @staticmethod
    def hidden(host: str) -> str:
        return "#" + hashlib.sha256(host.encode()).hexdigest()

    def skip(self, url: str) -> str | None:
        h = self.hosts.get(host_key(host_of(url)))
        if h and h["count"] >= REFUSALS_BEFORE_SKIP:
            return (f"{host_of(url)} refused {h['count']} times in this task ({', '.join(h['why'])}): not asked "
                    "again in this task")
        return None
