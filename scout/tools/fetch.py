"""F1: resumable downloads (and F4: a file without its trailer is resumed before it is given up).

A file is fetched in sequential ranged parts of at most CHUNK_BYTES, each answer checked exactly by
`web.fetch_range` (Q5: the status, the Content-Range, the length). What is known of a download in progress is kept
in a folder of the caller's (the task's `scratch/downloads/`, or `.scout-fetch/` beside `scout fetch`'s output): the
bytes so far (`<key>.part`) and a small record (`<key>.json`: hashes of URLs and validators (ETag or Last-Modified), the
length, the bytes so far, the speed last measured). So a download cut by the per-tool time limit ends its call
cleanly before the limit (`Unfinished`: how far it got; call again) and the next call, in the next step or after the
task was resumed, continues from there. When a call resumes kept bytes it asks for OVERLAP_BYTES before them again,
and they must be the same.

- A changed file (another validator, another length, overlapping bytes that differ) starts again from zero.
- A host that ignores ranges (200 to a ranged request) gets one whole-file GET (`web.download_file`), within the
  call's time; a host that serves a wrong range is refused for ranges and falls back the same way. Neither is asked
  for a range again for this download.
- F4: a finished file without its trailer (a PDF's %%EOF, a ZIP's end record) is asked for the bytes after it once;
  when the location has none, the result says `truncated` and the caller tries another location (F2).
- A hash the source published (`HASH_SOURCES`: the one the caller passes, a Digest header, a `.sha256` beside the
  file) must match the finished file (the user's decision, 2026-12-22: a published hash is enough to accept it).
- The finished file goes through `web.verify_bytes`, as every download does.

HTTP goes only through the client the caller gives (scout.net.http_client(tor): the task's Tor choice, the central
retries of RetryTransport). The one retry here is the central RetryPolicy around one part cut short.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import fcntl
import hashlib
import json
import os
import re
import time
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import unquote, urlparse, urlunparse

import httpx

from .. import redact
from ..routes import RouteUnavailable
from ..resilience import Deadline, RetryPolicy
from . import web

CHUNK_BYTES = 8 * 1024 * 1024          # the largest part asked for in one ranged request
FIRST_CHUNK_BYTES = 1024 * 1024        # a call's first part while the host's speed is not known yet
MIN_CHUNK_BYTES = 64 * 1024            # the smallest part worth asking for
OVERLAP_BYTES = 4096                   # asked again when a call resumes kept bytes; they must be the same
CHUNK_TIME_SHARE = 0.5                 # a part is sized to take at most this share of the call's time left
MAX_RESTARTS = 2                       # a file that changes starts again from zero at most this often in a call
LOCK_SECONDS = 10.0                    # how long a call waits for an earlier one still writing the same download
SIDECAR_MAX = 4096                     # a published hash file is small
STATE_FOLDER = "downloads"             # inside the task's scratch/
PART_RETRY = RetryPolicy(attempts=2, base=1.0, max_elapsed=30.0)   # one more try of a part cut short (rule 15)
REFUSING_STATUS = frozenset({401, 402, 403, 404, 407, 410, 451})   # a location that refuses; no more parts asked


# -- the record of a download in progress ---------------------------------------------------------------------

@dataclass
class Partial:
    url: str
    have: int = 0                       # bytes kept so far, from byte 0
    total: int | None = None            # the length the host gave (Content-Range)
    etag: str | None = None
    last_modified: str | None = None
    content_type: str = ""
    name: str | None = None             # the Content-Disposition filename
    final_url: str | None = None       # memory only
    final_key: str | None = None
    ranges: str = "unknown"             # unknown | yes | no (the host ignores them) | refused (it served a wrong one)
    why: str | None = None              # why ranges are no longer asked
    digests: list[dict] = field(default_factory=list)   # hashes the host's headers published (HASH_SOURCES)
    speed: float | None = None          # bytes per second, as last measured
    calls: int = 0                      # how many calls worked on it
    restarts: int = 0                   # how often a changed file started it again
    started: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)

    @classmethod
    def fresh(cls, url: str, old: "Partial | None" = None) -> "Partial":
        p = cls(url=url)
        if old is not None:
            p.speed, p.calls, p.restarts, p.final_url = old.speed, old.calls, old.restarts, old.final_url
        return p


@dataclass
class Unfinished:
    """A call that ran out of its time with the file not complete: the bytes so far are kept; call again."""
    url: str
    have: int
    total: int | None
    this_call: int
    seconds: float
    why: str

    def for_model(self) -> dict:
        pct = f" ({100 * self.have / self.total:.0f} %)" if self.total else ""
        return {"complete": False, "partial": True, "url": self.url, "bytes_so_far": self.have,
                "total_bytes": self.total, "this_call_bytes": self.this_call, "why": self.why,
                "next": (f"The download is kept at {self.have} bytes{pct}. Call the same tool again with the same "
                         "arguments: it continues from there (also after the task is resumed).")}


def key_for(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()[:24]


class Store:
    """The folder that holds downloads in progress: `<key>.part`, `<key>.json`, `<key>.lock` per URL."""

    def __init__(self, folder: Path):
        self.folder = folder

    def paths(self, url: str) -> tuple[Path, Path, Path]:
        k = key_for(url)
        return self.folder / f"{k}.part", self.folder / f"{k}.json", self.folder / f"{k}.lock"

    def load(self, url: str) -> Partial | None:
        part, meta, _ = self.paths(url)
        try:
            raw = json.loads(meta.read_text())
            if raw.pop("url_key", None) != key_for(url):
                return None                     # legacy plaintext metadata cannot prove continuity
            raw["url"] = url
            p = Partial(**{k: v for k, v in raw.items() if k in Partial.__dataclass_fields__})
        except (OSError, ValueError, TypeError):
            return None
        if p.have and p.have == p.total:
            # Interrupted before final verification. A redirected sidecar needs the real final URL.
            # A pre-upgrade download may already have joined different versions
            # on a timestamp alone. Never skip continuity checks on a complete part.
            if p.final_key != key_for(url) or not (p.etag or p.digests):
                return Partial.fresh(url, p)
            p.final_url = url
        size = part.stat().st_size if part.exists() else 0
        if size < p.have:                  # the bytes on disk are fewer than the record says: start again
            return Partial.fresh(url, p)
        return p

    def save(self, p: Partial) -> None:
        _, meta, _ = self.paths(p.url)
        p.updated = time.time()
        tmp = meta.with_name(meta.name + f".{os.getpid()}.tmp")
        raw = asdict(p)
        raw["url_key"] = key_for(raw.pop("url"))
        raw.pop("final_url")
        secrets = redact.lookup(self.folder)
        if secrets:
            for k in ("content_type", "name", "why"):
                if raw[k]:
                    raw[k] = secrets.scrub(raw[k])
        tmp.write_text(json.dumps(raw))
        os.replace(tmp, meta)

    def write(self, p: Partial, data: bytes) -> None:
        """The part's bytes at p.have, flushed to disk before the record says they are there."""
        part, _, _ = self.paths(p.url)
        with open(part, "r+b" if part.exists() else "wb") as f:
            f.seek(p.have)
            f.write(data)
            f.truncate()
            f.flush()
            os.fsync(f.fileno())

    def read(self, p: Partial) -> bytes:
        part, _, _ = self.paths(p.url)
        with open(part, "rb") as f:
            return f.read(p.have)

    def head(self, p: Partial, n: int) -> bytes:
        part, _, _ = self.paths(p.url)
        with open(part, "rb") as f:
            return f.read(min(n, p.have))

    def tail(self, p: Partial, n: int) -> bytes:
        part, _, _ = self.paths(p.url)
        with open(part, "rb") as f:
            f.seek(max(0, p.have - n))
            return f.read(min(n, p.have))

    def drop(self, url: str) -> None:
        part, meta, _ = self.paths(url)
        part.unlink(missing_ok=True)
        meta.unlink(missing_ok=True)

    @contextlib.contextmanager
    def lock(self, url: str, seconds: float | None = None) -> Iterator[bool]:
        """One writer per download: a call cut off by the tool's time limit may still be running in its thread."""
        seconds = LOCK_SECONDS if seconds is None else seconds
        self.folder.mkdir(parents=True, exist_ok=True)
        _, _, lock = self.paths(url)
        with open(lock, "a") as f:
            end = time.monotonic() + seconds
            while True:
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= end:
                        yield False
                        return
                    time.sleep(0.05)
            try:
                yield True
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)


# -- published hashes -------------------------------------------------------------------------------------------

ALGORITHMS = {"sha-256": "sha256", "sha256": "sha256", "sha-512": "sha512", "sha512": "sha512"}
HEX = {"sha256": 64, "sha512": 128}


def _digest_values(header: str) -> list[tuple[str, str]]:
    """(algorithm, hex) from a Digest (RFC 3230: `SHA-256=<base64>`) or Repr-/Content-Digest (RFC 9530:
    `sha-256=:<base64>:`) header; only SHA-256 and SHA-512 count (MD5 and SHA-1 prove nothing)."""
    out = []
    for item in header.split(","):
        name, _, value = item.strip().partition("=")
        algo = ALGORITHMS.get(name.strip().lower())
        value = value.strip().strip(":").strip('"')
        if not algo or not value:
            continue
        try:
            raw = base64.b64decode(value, validate=True)
        except (binascii.Error, ValueError):
            continue
        if len(raw) * 2 == HEX[algo]:
            out.append((algo, raw.hex()))
    return out


def header_digests(headers: dict, *, whole: bool) -> list[dict]:
    """The file's hashes an answer's headers publish. Content-Digest is the digest of that answer's own bytes, so it
    is the file's only on a whole (200) answer; Digest and Repr-Digest are the whole file's on any answer."""
    names = ("digest", "repr-digest") + (("content-digest",) if whole else ())
    found = []
    for n in names:
        for algo, hexv in _digest_values(headers.get(n) or ""):
            found.append({"algorithm": algo, "value": hexv, "source": f"the {n.title()} header"})
    return found


def _parse_sidecar(text: str, name: str) -> str | None:
    """A sha256 from a `.sha256` file: one hex digest alone, or `<hex>  <name>` lines (the one for this name)."""
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    found = []
    for l in lines:
        m = re.match(r"(?i)^([0-9a-f]{64})(?:\s+\*?(.+))?$", l)
        if m:
            found.append((m.group(1).lower(), (m.group(2) or "").strip()))
    named = [h for h, n in found if n and Path(n).name == name]
    if named:
        return named[0]
    return found[0][0] if len(found) == 1 else None


@dataclass
class HashContext:
    client: httpx.Client
    url: str
    name: str                            # the file's name on the host, for a `.sha256` that lists several
    given: str | None                    # the caller's sha256 (the page the link came from, `--sha256`)
    digests: list[dict]                  # what the answers' headers published


def _given(ctx: HashContext) -> list[dict]:
    return [{"algorithm": "sha256", "value": ctx.given, "source": "the hash given with the link"}] if ctx.given else []


def _headers(ctx: HashContext) -> list[dict]:
    return list(ctx.digests)


def _sidecar(ctx: HashContext) -> list[dict]:
    p = urlparse(ctx.url)
    if not p.path or p.path.endswith("/"):
        return []
    side = urlunparse((p.scheme, p.netloc, p.path + ".sha256", "", "", ""))
    try:
        with ctx.client.stream("GET", side) as r:
            if r.status_code != 200:
                return []
            body = bytearray()
            for chunk in r.iter_bytes():
                if isinstance(ctx.client, Requests):
                    ctx.client.deadline.check("sidecar")
                if len(body) + len(chunk) > SIDECAR_MAX:
                    return []
                body.extend(chunk)
    except RouteUnavailable:
        raise
    except Exception:  # noqa: BLE001 - a hash file is a best effort; its absence proves nothing
        return []
    if b"<" in body[:200]:
        return []
    value = _parse_sidecar(body.decode("utf-8", errors="ignore"), ctx.name)
    return [{"algorithm": "sha256", "value": value, "source": f"{side}"}] if value else []


@dataclass(frozen=True)
class HashSource:
    """One place a source publishes the hash of a file. `costly` ones (a request) are asked only when no hash was
    found before them. A new place is one entry in HASH_SOURCES."""
    name: str
    meaning: str
    find: Callable[[HashContext], list[dict]]
    costly: bool = False


HASH_SOURCES: tuple[HashSource, ...] = (
    HashSource("given", "a sha256 the caller passes: from the page the link came from (download_file's sha256), "
                        "or `scout fetch --sha256`", _given),
    HashSource("header", "a Digest or Repr-Digest header (any answer), or Content-Digest on a whole answer", _headers),
    HashSource("sidecar", "a `<file>.sha256` beside the file on the same host", _sidecar, costly=True),
)


def published_hashes(ctx: HashContext) -> list[dict]:
    found: list[dict] = []
    for src in HASH_SOURCES:
        if src.costly and found:
            continue
        found += src.find(ctx)
    return found


def check_hashes(data: bytes, published: list[dict]) -> tuple[str | None, dict | None]:
    """(problem, the hash that matched). Every hash published must match: one that does not is a refusal."""
    matched = None
    for h in published:
        have = hashlib.new(h["algorithm"], data).hexdigest()
        if have != h["value"].lower():
            return (f"the file does not match the {h['algorithm']} published by {h['source']} "
                    f"({h['value'][:16]}…; the file is {have[:16]}…)"), None
        matched = matched or h
    return None, matched


def normalise_sha256(value: str | None) -> str | None:
    """A sha256 as given (`sha256:`, upper case, spaces): 64 hex digits, or a ValueError with what is expected."""
    if value is None or not str(value).strip():
        return None
    v = re.sub(r"\s+", "", str(value)).lower().removeprefix("sha256:").removeprefix("sha-256:")
    if not re.fullmatch(r"[0-9a-f]{64}", v):
        raise ValueError(f"sha256 {value!r} is not 64 hexadecimal digits")
    return v


# -- one call --------------------------------------------------------------------------------------------------

class Skipped(Exception):
    def __init__(self, url: str, reason: str):
        super().__init__(reason)
        self.url = url


class Requests:
    """Use the caller's client and HTTPX's redirect requests, checking each hop before sending it."""

    def __init__(self, client: httpx.Client, deadline: Deadline, skip: Callable[[str], str | None] | None = None):
        self.client, self.deadline, self.skip = client, deadline, skip

    @contextlib.contextmanager
    def stream(self, method, url, **kwargs):
        request = self.client.build_request(method, url, **kwargs)
        for _ in range(self.client.max_redirects + 1):
            self.deadline.check("download")
            if self.skip and (reason := self.skip(str(request.url))):
                raise Skipped(str(request.url), reason)
            left = self.deadline.remaining()
            if left != float("inf"):
                request.extensions["scout_deadline"] = self.deadline
                request.extensions["timeout"] = {k: min(v if v is not None else left, left)
                                                  for k, v in request.extensions["timeout"].items()}
            response = self.client.send(request, follow_redirects=False, stream=True)
            try:
                if not self.client.follow_redirects or response.next_request is None:
                    yield response
                    return
                request = response.next_request
            finally:
                response.close()
        raise httpx.TooManyRedirects("too many download redirects", request=request)

    def get(self, url, **kwargs):
        with self.stream("GET", url, **kwargs) as response:
            response.read()
            return response


class _PartCut(ConnectionError):
    """A part cut short: transient (resilience.is_transient), so PART_RETRY tries it once more."""

    def __init__(self, part: web.RangePart):
        super().__init__(part.problem or "cut off")
        self.part = part


def _ask_part(client: httpx.Client, url: str, start: int, end: int) -> web.RangePart:
    def attempt() -> web.RangePart:
        part = web.fetch_range(client, url, start, end)
        if part.outcome == "refused" and part.cut_off:
            raise _PartCut(part)
        return part
    try:
        return replace(PART_RETRY, max_elapsed=min(PART_RETRY.max_elapsed, client.deadline.remaining())).call(attempt)
    except _PartCut as e:
        return e.part


def _validators(headers: dict) -> tuple[str | None, str | None]:
    etag = headers.get("etag", "")
    modified = headers.get("last-modified")
    return (key_for(etag) if etag and not etag.startswith("W/") else None,
            key_for(modified) if modified else None)


def _changed(p: Partial, part: web.RangePart, *, trailer: bool = False) -> str | None:
    if not p.have:
        return None
    if key_for(part.final_url or p.url) != p.final_key:
        return "the final URL changed"
    if _validators(part.headers) != (p.etag, p.last_modified):
        return "its validators changed"
    if not trailer and part.total != p.total:
        return f"its length changed ({p.total} -> {part.total} bytes)"
    return None


def _part_size(p: Partial, deadline: Deadline, first: bool) -> int | None:
    """The size of the next part, or None when the call's time left cannot fit one."""
    left = deadline.remaining()
    if left == float("inf"):
        return CHUNK_BYTES
    if left <= 0:
        return None
    if p.speed is None:
        return FIRST_CHUNK_BYTES if first else MIN_CHUNK_BYTES
    size = int(p.speed * left * CHUNK_TIME_SHARE)
    return None if size < MIN_CHUNK_BYTES else min(CHUNK_BYTES, size)


def _content_disposition(headers: dict) -> str | None:
    m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', headers.get("content-disposition", ""), re.I)
    return unquote(m.group(1)) if m else None


def _refused(url: str, problem: str, **kw: Any) -> web.Download:
    return web.Download(url=url, path=None, bytes=kw.pop("got", 0), content_type=kw.pop("ctype", ""), kind="binary",
                        verified=False, problems=[problem], **kw)


def fetch(client: httpx.Client, url: str, dest_dir: Path, *, state_dir: Path, seconds: float | None = None,
          filename: str | None = None, expected_title: str | None = None, expected_kind: str | None = None,
          sha256: str | None = None, max_bytes: int = web.MAX_BYTES) -> web.Download | Unfinished:
    """Fetch `url` into `dest_dir`, resumable: a verified (or refused) `web.Download`, or `Unfinished` when the call's
    `seconds` ran out first (the bytes so far kept in `state_dir`). seconds None: no limit (`scout fetch`)."""
    given = normalise_sha256(sha256)
    store = Store(state_dir)
    deadline = Deadline(seconds)
    if not isinstance(client, Requests):
        client = Requests(client, deadline)
    with store.lock(url, min(LOCK_SECONDS, deadline.remaining())) as got:
        if not got:
            return _refused(url, "an earlier call is still writing this download; call again in a moment",
                            kept_partial=True)
        return _Call(client, url, dest_dir, store, deadline, filename=filename,
                     expected_title=expected_title, expected_kind=expected_kind, given=given,
                     max_bytes=max_bytes).run()


class _Call:
    def __init__(self, client: httpx.Client, url: str, dest_dir: Path, store: Store, deadline: Deadline, *,
                 filename: str | None, expected_title: str | None, expected_kind: str | None, given: str | None,
                 max_bytes: int):
        self.client, self.url, self.dest_dir, self.store, self.deadline = client, url, dest_dir, store, deadline
        self.filename, self.expected_title, self.expected_kind = filename, expected_title, expected_kind
        self.given, self.max_bytes = given, max_bytes
        self.p = store.load(url) or Partial(url=url)
        self.p.calls += 1
        self.at_start = self.p.have
        self.restarts = 0
        self.notes: list[str] = []

    # -- the outcomes
    def unfinished(self, why: str) -> Unfinished:
        self.store.save(self.p)
        return Unfinished(url=self.url, have=self.p.have, total=self.p.total, this_call=self.p.have - self.at_start,
                          seconds=round(self.deadline.clock() - self.deadline.started, 2), why=why)

    def stopped(self, problem: str, **kw: Any) -> web.Download | Unfinished:
        """A part could not be had now: the bytes so far are kept. With progress in this call, call again."""
        if self.p.have > self.at_start:
            return self.unfinished(problem)
        self.store.save(self.p)
        return _refused(self.url, problem, got=self.p.have, kept_partial=self.p.have > 0, **kw)

    def given_up(self, problem: str, **kw: Any) -> web.Download:
        self.store.drop(self.url)
        return _refused(self.p.final_url or self.url, problem, ctype=self.p.content_type, **kw)

    def restart(self, why: str) -> bool:
        self.restarts += 1
        self.notes.append(f"started again from zero: {why}")
        self.store.drop(self.url)
        old = self.p
        self.p = Partial.fresh(self.url, old)
        self.p.restarts += 1
        return self.restarts <= MAX_RESTARTS

    # -- the call
    def run(self) -> web.Download | Unfinished:
        if self.p.ranges in ("no", "refused"):
            return self.whole()
        first, resuming = True, self.p.have > 0
        asked_more = False
        while True:
            if self.p.total is not None and self.p.total > self.max_bytes:
                return self.given_up(f"too large: {self.p.total} bytes (limit {self.max_bytes})", got=self.p.total)
            if self.p.total is not None and self.p.have >= self.p.total:
                problem = self.trailer_problem()
                if problem is None or asked_more:
                    return self.finish(truncated=problem is not None)
                asked_more = True                 # F4: resumed once before it is called truncated
                more = self.more_after(problem)
                if more is not None:
                    return more
                continue
            size = _part_size(self.p, self.deadline, first)
            if size is None:
                return self.unfinished("the step's time is up")
            start = self.p.have
            ask_from = max(0, start - OVERLAP_BYTES) if resuming else start
            end = ask_from + size - 1 + (start - ask_from)
            if self.p.total is not None:
                end = min(end, self.p.total - 1)
            t0 = time.monotonic()
            try:
                part = _ask_part(self.client, self.url, ask_from, end)
            except (Skipped, RouteUnavailable):
                raise
            except Exception as e:  # noqa: BLE001 - after the central retries: keep what is there
                return self.stopped(f"the host stopped answering at byte {start} ({type(e).__name__}: "
                                    f"{str(e)[:120]})")
            first, resuming = False, False
            self.p.final_url = part.final_url or self.url
            if part.outcome == "whole":
                if self.p.have:
                    self.notes.append(f"the host stopped allowing ranges at byte {self.p.have}; fetched whole")
                self.store.drop(self.url)
                self.p = Partial.fresh(self.url, self.p)
                self.p.ranges, self.p.why = "no", part.problem
                return self.whole()
            if part.outcome == "refused":
                status = part.status or 0
                if status in REFUSING_STATUS or (status >= 400 and status != 416):
                    return self.given_up(f"HTTP {status} to a request for bytes {ask_from}-{end}",
                                         http_status=status)
                if part.cut_off:
                    return self.stopped(part.problem or "cut off", cut_off=True)
                self.notes.append(f"refused for ranges: {part.problem}")
                self.store.drop(self.url)
                self.p = Partial.fresh(self.url, self.p)
                self.p.ranges, self.p.why = "refused", part.problem
                return self.whole()
            data = part.data
            why = _changed(self.p, part)
            if self.p.have and not self.identifiable(part):
                # An overlap alone cannot establish that the earlier bytes still belong to this version.
                self.store.drop(self.url)
                self.p = Partial.fresh(self.url, self.p)
                self.p.ranges = "refused"
                return self.whole()
            if why is None and ask_from < start:
                if data[:start - ask_from] != self.store.tail(self.p, start - ask_from):
                    why = "the bytes before the kept part differ"
                data = data[start - ask_from:]
            if why is None:
                problem = self.part_digest_problem(part)
                if problem:
                    self.notes.append(f"refused for ranges: {problem}")
                    self.store.drop(self.url)
                    self.p = Partial.fresh(self.url, self.p)
                    self.p.ranges, self.p.why = "refused", problem
                    return self.whole()
            if why is not None:
                if not self.restart(why):
                    return self.given_up(f"the file kept changing while it was fetched ({why})")
                first, resuming = True, False
                continue
            self.take(part, data, time.monotonic() - t0)

    def identifiable(self, part: web.RangePart) -> bool:
        # A timestamp can disprove identity, but two versions may share the same second.
        return bool(self.p.etag or self.given or self.p.digests
                    or header_digests(part.headers, whole=False))

    def take(self, part: web.RangePart, data: bytes, seconds: float) -> None:
        p = self.p
        if p.have == 0:
            h = part.headers
            p.etag, p.last_modified = _validators(h)
            p.final_key = key_for(part.final_url or p.url)
            p.content_type = (h.get("content-type") or "").split(";")[0].strip().lower()
            p.name = _content_disposition(h)
            p.ranges = "yes"
        for d in header_digests(part.headers, whole=False):
            if d not in p.digests:
                p.digests.append(d)
        p.total = part.total
        self.store.write(p, data)
        p.have += len(data)
        if seconds > 0 and len(data) >= MIN_CHUNK_BYTES:
            speed = len(data) / seconds
            p.speed = speed if p.speed is None else 0.5 * p.speed + 0.5 * speed
        self.store.save(p)

    def part_digest_problem(self, part: web.RangePart) -> str | None:
        """A 206's Content-Digest is the digest of that part's bytes: when there is one, they must match it."""
        for algo, hexv in _digest_values(part.headers.get("content-digest") or ""):
            if hashlib.new(algo, part.data).hexdigest() != hexv:
                return f"a part does not match its own Content-Digest ({algo})"
        return None

    def trailer_problem(self) -> str | None:
        head = self.store.head(self.p, 4096) if self.p.have else b""
        kind = web.sniff_kind(head, self.p.content_type)
        sig = web.SIGNATURES.get(kind)
        if sig is None or sig.trailer is None:
            return None
        return sig.trailer_problem(self.store.tail(self.p, sig.trailer_window))

    def more_after(self, problem: str) -> web.Download | None:
        """F4: the bytes after the end, asked once. A location with more (a longer file, the same validator) goes on;
        one with none (416), or another answer, is truncated: finished with what it gave, the caller moves on."""
        start = self.p.have
        try:
            part = web.fetch_range(self.client, self.url, start, start + CHUNK_BYTES - 1)
        except (Skipped, RouteUnavailable):
            raise
        except Exception as e:  # noqa: BLE001
            self.notes.append(f"{problem}; asking for the bytes after {start} failed ({type(e).__name__})")
            return None
        if part.outcome != "ok":
            told = f"HTTP {part.status}" if part.status else part.outcome
            self.notes.append(f"{problem}; asked for the bytes after {start}: {told} (it has no more)")
            return None
        if (not self.identifiable(part) or _changed(self.p, part, trailer=True)
                or self.part_digest_problem(part)):
            self.notes.append(f"{problem}; the bytes after {start} come from a changed file")
            return None
        self.notes.append(f"{problem}; resumed: the host had {part.total - start} bytes more")
        self.p.total = None                  # the longer length the host gives now
        self.take(part, part.data, 0.0)
        return None

    def finish(self, *, truncated: bool) -> web.Download | Unfinished:
        data = self.store.read(self.p)
        name_on_host = self.p.name or unquote(Path(urlparse(self.p.final_url or self.url).path).name)
        problem, matched = check_hashes(data, published_hashes(HashContext(
            self.client, self.p.final_url or self.url, name_on_host, self.given, self.p.digests)))
        if problem:
            return self.given_up(problem, got=len(data))
        if self.deadline.expired and not matched:
            return self.unfinished("the step ended before the sidecar check finished")
        kind = web.sniff_kind(data[:4096], self.p.content_type)
        name = web.safe_name(self.filename or self.p.name or name_on_host, kind)
        d = web.verify_bytes(data, self.p.final_url or self.url, self.p.content_type, name, self.dest_dir, kind=kind,
                             expected_title=self.expected_title, expected_kind=self.expected_kind,
                             names=[n for n in (self.p.name, self.filename) if n])
        self.store.drop(self.url)
        d.published_hash, d.truncated = matched, truncated
        d.problems += [n for n in self.notes if truncated and "no more" in n]
        return d

    def whole(self) -> web.Download:
        """One whole-file GET, for a host that allows no ranges, within the call's time. Nothing to resume after it."""
        self.store.save(self.p)
        headers = {}
        d = web.download_file(self.client, self.url, self.dest_dir, filename=self.filename,
                              expected_title=self.expected_title, expected_kind=self.expected_kind,
                              max_bytes=self.max_bytes, deadline=self.deadline, response_headers=headers)
        if d.path is None:
            return d
        self.store.drop(self.url)                # a body arrived: nothing of this download is kept
        sig = web.SIGNATURES.get(d.kind)
        d.truncated = bool(sig and sig.trailer and any(p.startswith("cut off or not a") for p in d.problems))
        data = Path(d.path).read_bytes()
        problem, matched = check_hashes(data, published_hashes(HashContext(
            self.client, d.url, _content_disposition(headers) or unquote(Path(urlparse(d.url).path).name),
            self.given, header_digests(headers, whole=True))))
        if self.deadline.expired and not problem and not matched:
            problem = "the step ended before the sidecar check finished"
        if problem:
            Path(d.path).unlink(missing_ok=True)
            d.path, d.verified = None, False
            d.problems.append(problem)
        d.published_hash = matched
        return d


def summary(d: web.Download | Unfinished) -> str:
    """One line for `scout fetch`."""
    if isinstance(d, Unfinished):
        return f"PARTIAL {d.have} of {d.total or '?'} bytes kept: {d.why}; run the same command again to continue"
    if d.verified:
        h = f", matches the {d.published_hash['algorithm']} published by {d.published_hash['source']}" \
            if d.published_hash else ""
        return f"OK {d.path} ({d.bytes} bytes, {d.kind}, sha256 {d.sha256}{h})"
    return "FAIL " + "; ".join(d.problems)
