"""V2 N12: the no-progress guard. What each step added to the task, and what Scout does when steps add nothing.

Why (the records of 2026-12-23): a model that trusts its memory over its sources keeps searching for a remembered
answer the sources do not give: 25 searches with ever narrower phrases, guessed URLs that answer 404, pages read
again. R4 (a third identical call is refused) does not catch it, since no two calls are identical. This module
catches it in code, whatever the model.

What a step added (`NOVELTY`, one entry per kind of tool): after each tool call, code compares what it brought with
what the task has seen (`Seen`: pages read by normalised final URL and by content, search results by URL, papers by
DOI, arXiv id or normalised title, files by sha256, identical answers; kept as short hashes in `state["progress"]`).
A step is `new` (it added something), `stale` (it added nothing: a page already read, a search whose results were
all seen, a search with no results, a 404, a refused call, an identical answer) or `neutral` (it is not counted:
typing into a field, a step that waits for a person, a sign-in). A download that resumes (F1's partial) is new.
Every URL a successful step showed (a link on a page, a search result, a redirect's final URL) and the URLs of the
objective are "seen" for the guessed-URL rule.

The guard (`GUARD_RULES`, one ordered table, the first match decides in each phase): before a call, a call while
Scout waits for the finish is refused, a host that answered 429 is not called before its Retry-After, a guessed URL
on a host where `GUESS_LIMIT` guessed URLs answered 404 or 410 is refused ("use the site's links or its search"),
and a near-copy of an earlier search that found nothing new counts as stale before it runs (its answer says so);
after a turn, the counts decide: `NUDGE_STREAK` stale steps in a row (or `NUDGE_SHARE` of the last `NUDGE_WINDOW`)
nudge the model once, `FINISH_STREAK` in a row (or `FINISH_SHARE` of the last `FINISH_WINDOW`) tell it to finish now
with what it has, and the next turns offer only finish, save_to_library (to file what was found) and
hand_to_human; at rigor thorough the finish never cuts
RG3's rules short (it says what is missing instead). A campaign session starts its counts afresh (`new_session`)
and keeps the seen sets; a sub-agent counts its own steps in its own record.

Every stale step and every guard action goes into the trace (`progress`, `guard` events) and the step log; `scout
show` counts them (`for_show`). No safety gate reads this module, and nothing here sleeps: a 429 is waited out by
refusing calls to that host until its time, never by waiting in a tool.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlsplit, urlunsplit

# -- thresholds -------------------------------------------------------------------------------------------------------

NUDGE_STREAK = 4            # stale steps in a row before the nudge (said once)
NUDGE_WINDOW = 10           # ... or this share of the last NUDGE_WINDOW counted steps stale
NUDGE_SHARE = 0.8 
FINISH_STREAK = 8           # stale steps in a row before "finish now"
FINISH_WINDOW = 12          # ... or this share of the last FINISH_WINDOW counted steps stale
FINISH_SHARE = 0.75
FINISH_GRACE = 3            # counted steps after the nudge before "finish now" can come (all stale: it comes then)
FINISH_TURNS = 3            # turns without a finish once "finish now" was said: then Scout closes the task itself
GUESS_LIMIT = 2             # guessed URLs on one host that answered 404/410 before further guesses there are refused
PAUSE_DEFAULT_SECONDS = 60  # a 429 without a Retry-After Scout can read: the host is left alone this long
PAUSE_MAX_SECONDS = 3600    # never longer than this (the task goes on with other sources meanwhile)
NEAR_COPY = 0.75            # two searches whose word sets overlap this much (Jaccard) are near copies
MAX_SEEN = 6000             # per kind of seen key (the oldest go first)
MAX_QUERIES = 200
MAX_PAGES_SHOWN = 6         # what the nudge lists of what was found
MAX_ACTIONS = 100

NEW, STALE, NEUTRAL = "new", "stale", "neutral"
DEAD_STATUS = frozenset({404, 410})
URL_TOOLS = ("fetch_page", "browser_open", "download_file", "save_to_library")   # tools that take a URL to open
SEARCH_TOOLS = ("web_search", "search_papers", "search_datasets")
FINISH_TOOLS = ("finish", "hand_to_human", "save_to_library")   # what the turns after "finish now" offer: filing what
                                                                 # was found stays possible
SEEN_KINDS = ("page", "content", "result", "paper", "file", "answer", "link")
STOP_WORDS = frozenset("""a an and are as at be by for from has have in into is it its of on or the this that to was
were what which who with without how why when where not no eu de la le les des du et en der die das und von zu el los
las y""".split())


# -- keys -------------------------------------------------------------------------------------------------------------

def _h(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]


def norm_url(url: Any) -> str:
    """A URL as the guard compares it: scheme and host lower case, no www., no fragment, no trailing slash, `&amp;`
    read as `&`. Not a URL: ""."""
    if not isinstance(url, str) or "://" not in url:
        return ""
    try:
        u = urlsplit(url.strip().replace("&amp;", "&"))
    except ValueError:
        return ""
    if u.scheme.lower() not in ("http", "https") or not u.hostname:
        return ""
    host = u.hostname.lower().rstrip(".").removeprefix("www.")
    port = f":{u.port}" if u.port and u.port not in (80, 443) else ""
    return urlunsplit(("https", host + port, u.path.rstrip("/") or "/", u.query, ""))


def host_of(url: Any) -> str:
    n = norm_url(url)
    return urlsplit(n).hostname or "" if n else ""


def _fold(text: str) -> str:
    """Text for a content fingerprint: lower case, whitespace runs folded. Digits are kept: a page that differs
    only by a number is another page (undercounting progress would nudge a task that moves)."""
    return re.sub(r"\s+", " ", text.lower()).strip()


def query_words(query: Any) -> frozenset[str]:
    """A search's words: lower case, `site:` and other operators, quotes and stop words removed."""
    text = str(query or "").lower()
    text = re.sub(r"-?\b[a-z_]+:\S+", " ", text)          # site:, inurl:, filetype: ... and -site:
    words = re.findall(r"[^\W_]+(?:[.'-][^\W_]+)*", text)
    return frozenset(w for w in words if w not in STOP_WORDS and len(w) > 1 or w.isdigit())


def near_copy(a: frozenset[str], b: frozenset[str]) -> bool:
    """A search is a near copy of another when its words are a subset of the other's, or the two overlap NEAR_COPY."""
    if not a or not b:
        return a == b
    return a <= b or len(a & b) / len(a | b) >= NEAR_COPY


URL_RE = re.compile(r"https?://[^\s\"'<>()\[\]{}\\|^`]+", re.I)
STATUS_RE = re.compile(r"(?:HTTP(?:StatusError)?\D{0,40}?|error '|status[\s=:]*)\b([1-5]\d\d)(?![\d.])")
RETRY_RE = re.compile(r"(?:Retry-After[\s:]*|retryAfter\W{0,3}|retry in\s*)(\d+(?:\.\d+)?)\s*s?", re.I)


def status_of(result: Any) -> int | None:
    """The HTTP status a failed step reports: the browser's `http_status`, else the error text's."""
    if not isinstance(result, dict):
        return None
    for k in ("http_status", "status_code"):
        v = result.get(k)
        if isinstance(v, int) and not isinstance(v, bool):
            return v
    m = STATUS_RE.search(str(result.get("error") or ""))
    return int(m.group(1)) if m else None


def urls_in(obj: Any) -> list[str]:
    """Every http(s) URL in a tool's answer (links on a page, search results, final URLs)."""
    text = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, default=str)
    return [m.group(0).rstrip(".,;:") for m in URL_RE.finditer(text.replace("\\/", "/"))]


def _failed(result: Any) -> bool:
    if not isinstance(result, dict):
        return False
    s = status_of(result)
    return bool(result.get("error")) or result.get("verified") is False or (s is not None and s >= 400)


def _partial(result: Any) -> bool:
    """F1: a download that got more bytes in this call (as agent._partial_progress)."""
    return isinstance(result, dict) and bool(result.get("partial")) and (result.get("this_call_bytes") or 0) > 0


# -- what the task has seen -------------------------------------------------------------------------------------------

class Seen:
    """The seen sets of a task, kept as short hashes in `state["progress"]["seen"]` (never page text)."""

    def __init__(self, state: dict):
        self.lists: dict[str, list[str]] = state.setdefault("seen", {})
        self.sets: dict[str, set[str]] = {}
        for kind in SEEN_KINDS:
            self.sets[kind] = set(self.lists.setdefault(kind, []))

    def has(self, kind: str, key: str) -> bool:
        return bool(key) and _h(key) in self.sets[kind]

    def add(self, kind: str, key: str) -> bool:
        """True when the key is new to the task (and adds it)."""
        if not key:
            return False
        k = _h(key)
        if k in self.sets[kind]:
            return False
        self.sets[kind].add(k)
        lst = self.lists[kind]
        lst.append(k)
        if len(lst) > MAX_SEEN:
            for old in lst[:len(lst) - MAX_SEEN]:
                self.sets[kind].discard(old)
            del lst[:len(lst) - MAX_SEEN]
        return True

    def count(self, kind: str) -> int:
        return len(self.lists.get(kind) or [])


@dataclass
class Call:
    """One tool call as the novelty rules see it."""
    tool: str
    args: dict
    result: Any
    ok: bool
    refused: bool = False          # refused before it ran (R4, a guard rule)


# -- what counts as new, per tool -------------------------------------------------------------------------------------

def _page_text(r: dict) -> str:
    text = r.get("markdown") or r.get("text") or ""
    if not str(text).strip() and r.get("elements"):
        text = "\n".join(str(e) for e in r.get("elements") or [])
    return str(text)


def _pages(seen: Seen, c: Call) -> tuple[str, str]:
    r = c.result if isinstance(c.result, dict) else {}
    if _failed(r):
        s = status_of(r)
        return STALE, f"the page did not open (HTTP {s})" if s else "the page did not open"
    text = _page_text(r)
    url = norm_url(r.get("url") or c.args.get("url"))
    if not text.strip() or (r.get("chars") == 0 and not r.get("elements")):
        return STALE, "the page had no text to read (empty, or a file: use download_file)"
    fresh = seen.add("content", _fold(text))
    if c.tool != "browser_read" and url and seen.has("page", url):
        return STALE, "a page already read (the same URL)"     # by another tool too: fetch_page, then browser_open
    if fresh:
        seen.add("page", url)
        return NEW, f"a page read: {url or 'the current page'}"
    return STALE, "a page already read (the same text)"


def _web(seen: Seen, c: Call) -> tuple[str, str]:
    r = c.result if isinstance(c.result, dict) else {}
    if r.get("error") and not r.get("results"):
        return STALE, "the search failed"
    urls = [norm_url(x.get("url")) for x in r.get("results") or [] if isinstance(x, dict)]
    urls = [u for u in urls if u]
    if not urls:
        return STALE, "a search with no results"
    new = sum(seen.add("result", u) for u in urls)
    return (NEW, f"{new} new search result(s)") if new else (STALE, "a search whose results were all seen before")


def paper_keys(p: dict) -> list[str]:
    keys = []
    doi = str(p.get("doi") or "").lower().strip().removeprefix("https://doi.org/")
    if doi:
        keys.append("doi:" + doi)
    ax = str(p.get("arxiv_id") or p.get("arxiv") or "").lower().strip()
    if ax:
        keys.append("arxiv:" + re.sub(r"v\d+$", "", ax))
    title = re.sub(r"[^\w]+", " ", str(p.get("title") or "").lower()).strip()
    if title:
        keys.append("title:" + title)
    return keys


def _papers(seen: Seen, c: Call) -> tuple[str, str]:
    r = c.result if isinstance(c.result, dict) else {}
    found = [x for x in r.get("results") or [] if isinstance(x, dict)]
    if not found:
        return STALE, "a search with no results"
    new = 0
    for p in found:
        keys = paper_keys(p) or [norm_url(p.get("url"))]
        fresh = not any(seen.has("paper", k) for k in keys if k)
        for k in keys:
            seen.add("paper", k)
        new += fresh
    return (NEW, f"{new} new paper(s) or dataset(s)") if new else (STALE, "a search whose results were all seen before")


def _download(seen: Seen, c: Call) -> tuple[str, str]:
    r = c.result if isinstance(c.result, dict) else {}
    if _partial(r):
        return NEW, "more bytes of a download (it resumes)"
    if _failed(r) or not r.get("verified"):
        return STALE, "no verified file"
    key = str(r.get("sha256") or r.get("path") or "")
    return (NEW, "a verified file") if seen.add("file", key) else (STALE, "a file already downloaded")


def _save(seen: Seen, c: Call) -> tuple[str, str]:
    r = c.result if isinstance(c.result, dict) else {}
    if _partial(r):
        return NEW, "more bytes of a download (it resumes)"
    if r.get("saved"):
        return NEW, "a library item"
    return STALE, "already in the library" if r.get("already_in_library") else "nothing saved"


def _browser_act(seen: Seen, c: Call) -> tuple[str, str]:
    r = c.result if isinstance(c.result, dict) else {}
    if _failed(r):
        return STALE, "the action failed"
    text = _page_text(r)
    if text.strip() and seen.add("content", _fold(text)):
        return NEW, "the page changed"
    return STALE, "the page did not change"


def _ok_is_new(what: str) -> Callable[[Seen, Call], tuple[str, str]]:
    def judge(seen: Seen, c: Call) -> tuple[str, str]:
        return (STALE, "the call failed") if _failed(c.result) else (NEW, what)
    return judge


def _desktop(seen: Seen, c: Call) -> tuple[str, str]:
    """A changed screen is new; a turn whose line did not run adds nothing; a turn that ran on a screen that did
    not change is not counted (C7's needs_replan judges a desktop that stands still, with the screen in view)."""
    r = c.result if isinstance(c.result, dict) else {}
    if r.get("screen") == "changed":
        return NEW, "the screen changed"
    if r.get("error"):
        return STALE, "a line did not run"
    return NEUTRAL, "the lines ran; the screen did not change"


def _neutral(seen: Seen, c: Call) -> tuple[str, str]:
    return NEUTRAL, "not counted"


@dataclass(frozen=True)
class Novelty:
    name: str
    tools: tuple[str, ...]
    meaning: str
    judge: Callable[[Seen, Call], tuple[str, str]]
    counted: bool = True           # False: never a stale step (a person's step, typing into a field)


NOVELTY: tuple[Novelty, ...] = (
    Novelty("pages", ("fetch_page", "browser_open", "browser_read"),
            "a page read whose text is new to the task (by final URL and content); a 404, an empty page or a page "
            "already read adds nothing", _pages),
    Novelty("search-results", ("web_search",), "search results whose URLs are new; none, or all seen, add nothing",
            _web),
    Novelty("papers", ("search_papers", "search_datasets", "api_query"),
            "papers, datasets or API results (N11) new by DOI, arXiv id, else normalised title (or URL)", _papers),
    Novelty("files", ("download_file", "browser_download"),
            "a verified file new by sha256, or more bytes of a download that resumes (F1)", _download),
    Novelty("library", ("save_to_library",), "a library item saved (or a file attached); already in the library adds "
            "nothing", _save),
    Novelty("page-actions", ("browser_click", "browser_scroll", "browser_back", "click_submit"),
            "the page changed (its text is new to the task)", _browser_act),
    Novelty("sub-agents", ("research_subtasks",), "sub-agents count their own steps; their results are new",
            _ok_is_new("the sub-agents' results")),
    Novelty("playbook", ("run_playbook",), "a playbook that ran", _ok_is_new("a playbook ran")),
    Novelty("desktop", ("computer_act",), "a changed screen on the desktop; a line that did not run adds nothing; "
            "lines that ran on a screen that stood still are not counted (C7 judges those)", _desktop),
    Novelty("person", ("request_approval", "hand_to_human", "sign_in", "sign_up"),
            "a step that waits for a person or signs in: never counted", _neutral, counted=False),
    Novelty("input", ("browser_type", "browser_select", "browser_screenshot", "vision_look", "vision_click",
                      "vision_type", "vision_key", "vision_scroll", "desktop_open", "desktop_close", "vpn_region"),
            "typing, choosing, looking: not counted either way", _neutral, counted=False),
)
_BY_TOOL = {t: n for n in NOVELTY for t in n.tools}


def novelty_for(tool: str) -> Novelty | None:
    return _BY_TOOL.get(tool)


# -- the guard --------------------------------------------------------------------------------------------------------

@dataclass
class Before:
    """What the guard said before a call ran."""
    refusal: dict | None = None    # the call is refused: this is its answer
    rule: str | None = None
    stale: str | None = None       # it counts as stale whatever it brings (near-duplicate search): why
    note: str | None = None        # added to its answer
    unseen_url: str | None = None  # the call's URL, when the task never saw it (a guess)


@dataclass
class Judged:
    verdict: str
    why: str
    novelty: str | None = None


@dataclass
class Action:
    """What the guard does after a turn."""
    rule: str
    effect: str                    # nudge | finish | missing | close | none
    message: str = ""


@dataclass(frozen=True)
class GuardRule:
    name: str
    when: str                      # "before" a call, or "after" a turn
    meaning: str
    check: Callable[..., Any]      # before: (guard, tool, args) -> Before | None; after: (guard, ctx) -> Action | None
    threshold: str = ""            # the named constants it reads
    once: bool = False             # said once (per task, or per campaign session); then it still decides, silently


@dataclass
class AfterContext:
    rigor: str = "quick"
    misses: Callable[[], list[str]] = field(default=lambda: [])   # RG3's rules not met (rigor thorough), when asked
    session: bool = False


class Guard:
    """The no-progress guard over one task's `state["progress"]`."""

    def __init__(self, state: dict, verdict_rows: list | None = None, *, objective: str = "",
                 clock: Callable[[], float] = time.time):
        self.st: dict = state.setdefault("progress", {})
        for k, v in (("streak", 0), ("recent", []), ("stale_steps", 0), ("counted", 0), ("guessed", {}),
                     ("paused", {}), ("actions", []), ("said", []), ("queries", []), ("pages", []),
                     ("finishing", False), ("finish_turns", 0)):
            self.st.setdefault(k, v)
        self.state = state
        self.verdict_rows = verdict_rows if verdict_rows is not None else []
        self.clock = clock
        self.seen = Seen(self.st)
        for u in urls_in(objective or ""):                # what the person gave is never a guess
            self.seen.add("link", norm_url(u))

    # -- state ---------------------------------------------------------------------------------------------------
    @property
    def finishing(self) -> bool:
        return bool(self.st.get("finishing"))

    def new_session(self) -> None:
        """A campaign session starts its counts afresh and keeps the seen sets."""
        self.st.update(streak=0, recent=[], said=[], finishing=False, finish_turns=0)

    def lift(self, why: str) -> None:
        """The finish is lifted (rigor thorough: a thoroughness rule sent the finish back)."""
        if self.finishing:
            self.st.update(finishing=False, finish_turns=0, streak=0, recent=[])
            self._act("lifted", why)

    def _act(self, rule: str, effect: str) -> dict:
        row = {"rule": rule, "effect": effect, "step": self.st.get("last", {}).get("n"), "at": round(self.clock(), 3)}
        acts = self.st["actions"]
        acts.append(row)
        del acts[:-MAX_ACTIONS]
        return row

    def said(self, rule: str) -> bool:
        return rule in self.st["said"]

    # -- before a call -------------------------------------------------------------------------------------------
    def before(self, tool: str, args: dict) -> Before:
        out = Before()
        url = norm_url(args.get("url")) if tool in URL_TOOLS else ""
        if url and not self.seen.has("link", url) and not self.seen.has("page", url):
            out.unseen_url = url
        for rule in GUARD_RULES:
            if rule.when != "before":
                continue
            said = rule.check(self, tool, args, out)
            if said is not None:
                said.rule = rule.name
                if said.refusal is not None:
                    self._act(rule.name, "refuse")
                return said
        return out

    # -- after a call --------------------------------------------------------------------------------------------
    def judge(self, call: Call, before: Before | None = None, *, step: int | None = None) -> Judged:
        """What the step added; updates the counts. Never raises for an answer it does not know."""
        before = before or Before()
        nov = novelty_for(call.tool)
        if call.tool in SEARCH_TOOLS:
            self._remember_query(call.tool, call.args.get("query"))
        if nov is None or not nov.counted:
            j = Judged(NEUTRAL, "not counted", nov.name if nov else None)
        elif call.refused:
            j = Judged(STALE, "a refused call", nov.name)
        else:
            try:
                verdict, why = nov.judge(self.seen, call)
            except Exception as e:  # noqa: BLE001 - an answer of an unexpected shape: not counted
                verdict, why = NEUTRAL, f"not judged ({type(e).__name__})"
            if verdict == NEW and not _partial(call.result):
                answer = json.dumps(call.result, sort_keys=True, ensure_ascii=False, default=str)
                if not self.seen.add("answer", _fold(answer)):
                    verdict, why = STALE, "the same answer as before"
            elif verdict != NEUTRAL:
                self.seen.add("answer", _fold(json.dumps(call.result, sort_keys=True, ensure_ascii=False,
                                                         default=str)))
            if before.stale and verdict != NEUTRAL:
                verdict, why = STALE, before.stale
            j = Judged(verdict, why, nov.name)
        if call.tool in SEARCH_TOOLS and self.st["queries"]:
            self.st["queries"][-1]["stale"] = j.verdict == STALE
        if not call.refused and not _failed(call.result):
            for u in urls_in(call.result):                # links, search results, final URLs: no longer guesses
                self.seen.add("link", norm_url(u))
            if call.tool in ("fetch_page", "browser_open", "browser_read") and j.verdict == NEW:
                page = norm_url((call.result or {}).get("url") if isinstance(call.result, dict) else None)
                pages = self.st["pages"]
                if page and page not in pages:
                    pages.append(page)
                    del pages[:-MAX_PAGES_SHOWN]
        self._statuses(call, before)
        if j.verdict != NEUTRAL:
            stale = j.verdict == STALE
            self.st["counted"] += 1
            self.st["stale_steps"] += stale
            self.st["streak"] = self.st["streak"] + 1 if stale else 0
            self.st["peak"] = max(int(self.st.get("peak", 0)), self.st["streak"])   # the most in a row this turn
            self.st["recent"] = (self.st["recent"] + [int(stale)])[-max(FINISH_WINDOW, NUDGE_WINDOW):]
        self.st["last"] = {"n": step, "verdict": j.verdict, "why": j.why[:160]}
        return j

    def _remember_query(self, tool: str, query: Any) -> None:
        qs = self.st["queries"]
        qs.append({"tool": tool, "q": str(query or "")[:200], "words": sorted(query_words(query)), "stale": False})
        del qs[:-MAX_QUERIES]

    def _statuses(self, call: Call, before: Before) -> None:
        """A 404 or 410 on a guessed URL counts for its host (and is a dead path for N3); a 429 pauses the host."""
        url = norm_url(call.args.get("url")) if call.tool in URL_TOOLS else ""
        if not url or call.refused:
            return
        s = status_of(call.result)
        host = host_of(url)
        if s in DEAD_STATUS:
            from .routes import Verdicts
            Verdicts(self.verdict_rows, paths=self.state.setdefault("route_dead_paths", [])).dead_path(
                host, urlsplit(url).path, s)
            if before.unseen_url:
                self.st["guessed"][host] = int(self.st["guessed"].get(host, 0)) + 1
        elif s == 429:
            seconds = self._retry_after(host, call.result)
            now = self.clock()
            self.st["paused"][host] = {"until": round(now + seconds, 3), "seconds": round(seconds, 1),
                                       "at": round(now, 3)}

    def _retry_after(self, host: str, result: Any) -> float:
        """The host's Retry-After: N1's verdict for it (scout/net.py writes it), else the answer's own words, else
        PAUSE_DEFAULT_SECONDS; at most PAUSE_MAX_SECONDS."""
        from .route_notes import RETRY_AFTER, host_key
        want = host_key(host)
        rows = [v for v in self.verdict_rows if isinstance(v, dict) and host_key(str(v.get("host") or "")) == want
                and not v.get("ok")]
        for v in sorted(rows, key=lambda v: v.get("at") or 0, reverse=True):
            m = RETRY_AFTER.search(str(v.get("evidence") or ""))
            if m:
                return min(max(float(m.group(1)), 1.0), PAUSE_MAX_SECONDS)
        m = RETRY_RE.search(json.dumps(result, ensure_ascii=False, default=str) if not isinstance(result, str)
                            else result)
        if m:
            return min(max(float(m.group(1)), 1.0), PAUSE_MAX_SECONDS)
        return float(PAUSE_DEFAULT_SECONDS)

    # -- after a turn --------------------------------------------------------------------------------------------
    def after_turn(self, ctx: AfterContext | None = None) -> Action | None:
        ctx = ctx or AfterContext()
        if self.finishing:
            self.st["finish_turns"] = int(self.st.get("finish_turns", 0)) + 1
        for rule in GUARD_RULES:
            if rule.when != "after":
                continue
            act = rule.check(self, ctx)
            if act is None:
                continue
            self.st["peak"] = 0
            act.rule = rule.name
            if rule.once:
                if self.said(rule.name):
                    return None                       # said already: it still decides, silently
                self.st["said"].append(rule.name)
            if act.effect == "nudge":
                self.st["nudged_at"] = self.st["counted"]
            if act.effect == "finish":
                self.st.update(finishing=True, finish_turns=0)
            self._act(rule.name, act.effect)
            return act
        self.st["peak"] = 0
        return None

    def stale_share(self, window: int) -> float:
        recent = self.st["recent"][-window:]
        return sum(recent) / window if len(recent) >= window else 0.0

    def found(self) -> str:
        """What the task has found so far, for the guard's messages."""
        parts = []
        pages = self.st.get("pages") or []
        if pages:
            parts.append(f"pages read ({self.seen.count('content')}), the latest: " + ", ".join(pages[-MAX_PAGES_SHOWN:]))
        for kind, what in (("result", "search results"), ("paper", "papers or datasets (by key)"),
                           ("file", "verified files")):
            n = self.seen.count(kind)
            if n:
                parts.append(f"{n} {what}")
        return "; ".join(parts) or "nothing yet"


# -- the rules --------------------------------------------------------------------------------------------------------

def _while_finishing(g: Guard, tool: str, args: dict, out: Before) -> Before | None:
    if g.finishing and tool not in FINISH_TOOLS:
        out.refusal = {"error": "Scout ended the research: the last steps found nothing new. Call finish now with "
                                "what you have (mark [partial] or [not done] where the sources fell short); "
                                "save_to_library files what you already found, hand_to_human hands over to a "
                                "person."}
        return out
    return None


def _host_waits(g: Guard, tool: str, args: dict, out: Before) -> Before | None:
    if tool not in URL_TOOLS:
        return None
    host = host_of(args.get("url"))
    p = g.st["paused"].get(host) if host else None
    if not p:
        return None
    left = float(p.get("until") or 0) - g.clock()
    if left <= 0:
        g.st["paused"].pop(host, None)
        return None
    out.refusal = {"error": f"{host} answered 429 (too many requests) and asked Scout to wait {p.get('seconds')} s: "
                            f"no call goes there for another {left:.0f} s. Use another source meanwhile, or come back "
                            "to it later."}
    return out


def _guessed(g: Guard, tool: str, args: dict, out: Before) -> Before | None:
    if not out.unseen_url:
        return None
    host = host_of(out.unseen_url)
    n = int(g.st["guessed"].get(host, 0))
    if n < GUESS_LIMIT:
        return None
    out.refusal = {"error": f"{n} URLs on {host} that no page, search result or redirect of this task showed answered "
                            f"404 or 410: guessed URLs on {host} are refused for this task. Use the site's links "
                            "(open one of its pages and follow a link) or its search, or web_search."}
    return out


def _near_duplicate(g: Guard, tool: str, args: dict, out: Before) -> Before | None:
    if tool not in SEARCH_TOOLS:
        return None
    words = query_words(args.get("query"))
    if not words:
        return None
    family = "web" if tool == "web_search" else "papers"
    for q in reversed(g.st["queries"]):
        if ("web" if q.get("tool") == "web_search" else "papers") != family or not q.get("stale"):
            continue
        if near_copy(words, frozenset(q.get("words") or ())):
            out.stale = f"nearly the same search as an earlier one that found nothing new (\"{q.get('q', '')[:80]}\")"
            out.note = (f"[Scout] This search is nearly the same as an earlier one (\"{q.get('q', '')[:80]}\") that "
                        "found nothing new: it counts as no progress. Report what your sources say, or try a clearly "
                        "different source.")
            return out
    return None


def _close(g: Guard, ctx: AfterContext) -> Action | None:
    if g.finishing and int(g.st.get("finish_turns", 0)) >= FINISH_TURNS:
        return Action("", "close", f"Stopped: the last steps found nothing new, and no finish came in {FINISH_TURNS} "
                                   "turns after Scout asked for it.")
    return None


def _finish_due(g: Guard) -> bool:
    """The nudge came first, FINISH_GRACE counted steps were made since, and still nothing new comes."""
    if not g.said("nudge"):
        return False
    since = int(g.st["counted"]) - int(g.st.get("nudged_at", 0))
    if since < FINISH_GRACE:
        return False
    return (g.st["streak"] >= min(FINISH_STREAK, since) or g.stale_share(FINISH_WINDOW) >= FINISH_SHARE)


def _thorough_short(g: Guard, ctx: AfterContext) -> Action | None:
    if g.finishing or ctx.rigor != "thorough" or not _finish_due(g):
        return None
    misses = ctx.misses()
    if not misses:
        return None
    return Action("", "missing", f"[Scout] No progress: {g.st['streak']} of the last steps found nothing new. Rigor "
                                 "thorough still needs:\n- " + "\n- ".join(misses) + "\nWork on these with clearly "
                                 "different sources (another site, another kind of source), not more of the same "
                                 f"searches. What you have: {g.found()}.")


def _finish(g: Guard, ctx: AfterContext) -> Action | None:
    if g.finishing or not _finish_due(g):
        return None
    n = g.st["streak"] if g.st["streak"] >= FINISH_STREAK else sum(g.st["recent"][-FINISH_WINDOW:])
    if ctx.session:
        return Action("", "finish", f"the last {n} steps found nothing new")
    return Action("", "finish", (
        f"[Scout] Finish now: {n} of the last steps found nothing new. Call finish with what you have: the checklist "
        "of the objective's parts, [done] where the sources gave it, [partial] or [not done] where they did not, and "
        "what the sources say (name where it differs from what you expected or remember). Only finish, "
        "save_to_library (to file what you already found) and hand_to_human are offered now. What you have: "
        f"{g.found()}."))


def _nudge(g: Guard, ctx: AfterContext) -> Action | None:
    if g.finishing:
        return None
    run = g.st["streak"]
    if run:                                  # several calls in one turn that ended stale: the most in a row
        run = max(run, int(g.st.get("peak", 0)))
    if run < NUDGE_STREAK and g.stale_share(NUDGE_WINDOW) < NUDGE_SHARE:
        return None
    n = run if run >= NUDGE_STREAK else sum(g.st["recent"][-NUDGE_WINDOW:])
    return Action("", "nudge", (
        f"[Scout] No progress: {n} of the last steps found nothing new (no new page, search result, paper or file). "
        f"What you have so far: {g.found()}. Report what your sources say, and name where it differs from what you "
        "expected or remember; or try a clearly different source (another site, another kind of source). Do not "
        "search again for an answer your sources do not give."))


GUARD_RULES: tuple[GuardRule, ...] = (
    GuardRule("finishing", "before", "while Scout waits for the finish, any other tool is refused", _while_finishing),
    GuardRule("host-waits", "before", "a host that answered 429 is not called before its Retry-After (N1's verdict, "
              "else the answer's words, else the default)", _host_waits, "PAUSE_DEFAULT_SECONDS, PAUSE_MAX_SECONDS"),
    GuardRule("guessed-url", "before", "after GUESS_LIMIT guessed URLs on a host answered 404 or 410, further URLs "
              "there that the task never saw are refused", _guessed, "GUESS_LIMIT"),
    GuardRule("near-duplicate", "before", "a search that is a near copy of an earlier one that found nothing new is "
              "stale before it runs; its answer says so", _near_duplicate, "NEAR_COPY"),
    GuardRule("close", "after", "no finish came FINISH_TURNS turns after 'finish now': Scout closes the task",
              _close, "FINISH_TURNS"),
    GuardRule("thorough-short", "after", "rigor thorough: where the finish would come, the thoroughness rules not "
              "met are named instead", _thorough_short, "FINISH_STREAK, FINISH_WINDOW, FINISH_SHARE", once=True),
    GuardRule("finish", "after", "many stale steps: finish now with what was found; only finish, save_to_library and hand_to_human "
              "are offered next", _finish, "FINISH_STREAK, FINISH_WINDOW, FINISH_SHARE", once=True),
    GuardRule("nudge", "after", "a few stale steps: what was found, report what the sources say or try a clearly "
              "different source", _nudge, "NUDGE_STREAK, NUDGE_WINDOW, NUDGE_SHARE", once=True),
)


SHORT = re.compile(r"\[(not done|partial)\]", re.I)      # a report's checklist line that is short (as complete.NOT_DONE)


def reports_short(report: str) -> bool:
    return bool(SHORT.search(report or ""))


# -- the record's views -----------------------------------------------------------------------------------------------

def step_tag(rec: Any, step: Any) -> str:
    """The step log's mark for a stale step (scout/steplog.py)."""
    last = ((getattr(rec, "state", None) or {}).get("progress") or {}).get("last") or {}
    if last.get("n") == getattr(step, "n", None) and last.get("verdict") == STALE:
        return f" [no progress: {last.get('why', '')}]"
    return ""


def for_show(state: dict) -> list[str]:
    """`scout show`'s lines: the stale steps and each guard action."""
    p = (state or {}).get("progress") or {}
    if not p.get("counted") and not p.get("actions"):
        return []
    lines = [f"No-progress guard (N12): {p.get('stale_steps', 0)} of {p.get('counted', 0)} counted steps added "
             "nothing new"]
    for a in p.get("actions") or []:
        lines.append(f"  - {a.get('rule')}: {a.get('effect')}" + (f" after step {a['step']}" if a.get("step") else ""))
    guessed = {h: n for h, n in (p.get("guessed") or {}).items() if n}
    if guessed:
        lines.append("  - guessed URLs that answered 404/410: " + ", ".join(f"{h} {n}" for h, n in guessed.items()))
    for h, w in (p.get("paused") or {}).items():
        lines.append(f"  - {h} answered 429: left alone {w.get('seconds')} s")
    return lines
