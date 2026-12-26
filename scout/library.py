"""Hand-off to the knowledge library: the output contract.

Scout does not process what it collects; it drops each item into the library's
inbox for the library's own ingestion pipeline (design doc, "Integration with
the knowledge library"). One item = one folder:

    <SCOUT_LIBRARY_DIR>/<item id>/
        <item id>.md          Markdown with YAML front matter (the contract below), then notes/summary/text
        <original file>       the PDF, dataset or page snapshot, when there is one

Front matter fields: title, authors, year, doi, arxiv, source_url, date_retrieved,
task_id, licence, kind (paper | dataset | page | other), route (document |
video | audio), file, sha256, source (arxiv | openalex | crossref | web), plus
optional extra fields such as cited_by, edition and isbn (the citation asked for), and proof (V2 F3: what the
file says about itself against that citation: scout/proof.py, written by record_proof).

Deduplication: <inbox>/.scout-index.jsonl holds one line per item with its DOI,
arXiv id, normalised URL and file hash; Scout checks it before downloading.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

import yaml

from dotenv import load_dotenv

from .config import ROOT
from .resilience import begin_commit

INDEX = ".scout-index.jsonl"
LOCK = ".scout-lock"
_SAVE_LOCK = threading.Lock()         # sub-agents save in parallel: dedup check + write must be one step
VIDEO_HOSTS = ("youtube.com", "youtu.be", "vimeo.com")
AUDIO_EXT = (".mp3", ".m4a", ".wav", ".ogg", ".flac")
VIDEO_EXT = (".mp4", ".mkv", ".webm", ".mov")


def library_path() -> Path:
    """Configured inbox without creating it (also used by the read-only manifest)."""
    if os.environ.get("PYTEST_CURRENT_TEST") and not os.getenv("SCOUT_LIBRARY_DIR"):
        raise RuntimeError("SCOUT_LIBRARY_DIR is not set in a test: tests never write into the checkout's own folder "
                           "(tests/conftest.py sets it to a temporary folder)")
    load_dotenv(ROOT / ".env", override=False)
    return Path(os.getenv("SCOUT_LIBRARY_DIR") or ROOT / "library-inbox").expanduser()


def library_dir() -> Path:
    d = library_path()
    d.mkdir(parents=True, exist_ok=True)
    return d


def norm_doi(doi: str | None) -> str | None:
    if not doi:
        return None
    d = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:)", "", doi.strip(), flags=re.I).lower()
    return d or None


def norm_arxiv(arxiv: str | None) -> str | None:
    if not arxiv:
        return None
    a = re.sub(r"^(https?://arxiv\.org/(abs|pdf)/|arxiv:)", "", arxiv.strip(), flags=re.I)
    a = re.sub(r"(\.pdf)$", "", a)
    return re.sub(r"v\d+$", "", a).lower() or None      # versions count as the same paper


def norm_url(url: str | None) -> str | None:
    if not url:
        return None
    p = urlparse(url.strip())
    return f"{p.netloc.lower().removeprefix('www.')}{p.path.rstrip('/')}" + (f"?{p.query}" if p.query else "")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def route_for(url: str | None, filename: str | None) -> str:
    target = f"{url or ''} {filename or ''}".lower()
    if any(h in target for h in VIDEO_HOSTS) or target.rstrip().endswith(VIDEO_EXT):
        return "video"
    if target.rstrip().endswith(AUDIO_EXT):
        return "audio"
    return "document"


@dataclass
class Item:
    title: str
    source_url: str | None = None
    authors: list[str] = field(default_factory=list)
    year: int | None = None
    doi: str | None = None
    arxiv: str | None = None
    kind: str = "other"
    source: str = "web"
    licence: str | None = None
    extra: dict = field(default_factory=dict)


def _slug(text: str, limit: int = 48) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:limit].strip("-") or "item"


def _read_index(lib: Path) -> list[dict]:
    p = lib / INDEX
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]


def find_existing(*, doi: str | None = None, arxiv: str | None = None, url: str | None = None,
                  sha256: str | None = None) -> dict | None:
    """The index entry of an item already in the library, matched by any identifier."""
    return _match(index_entries(), doi=doi, arxiv=arxiv, url=url, sha256=sha256)


def _match(entries: list[dict], *, doi=None, arxiv=None, url=None, sha256=None) -> dict | None:
    keys = {"doi": norm_doi(doi), "arxiv": norm_arxiv(arxiv), "url": norm_url(url), "sha256": sha256}
    for entry in entries:
        for k, v in keys.items():
            if v and entry.get(k) == v:
                return entry
    return None


# Item fields that are identifiers, never text to scrub (S3)
ID_FIELDS = frozenset({"doi", "arxiv", "year", "kind", "source", "licence"})


def save_item(item: Item, *, task_id: str, body: str = "", file: Path | None = None) -> tuple[Path, bool]:
    """S3: the item's text (title, authors, URL, extra values, body) is scrubbed of the secrets sign_in used in the
    task `task_id` (scout/redact.py) before anything is written. A verified file is stored as it is: its bytes are
    the document the task fetched, checked by hash, never text Scout wrote."""
    from .redact import lookup
    from .task import tasks_dir
    secrets = lookup(tasks_dir() / task_id) if task_id else None
    if secrets is not None:
        item = secrets.scrubbed(item, skip=ID_FIELDS)          # the extras at any depth, whatever their keys
        body = secrets.scrub(body)
    with _locked(library_dir()):
        return _save_item(item, task_id=task_id, body=body, file=file)


# -- F2: filing is atomic ----------------------------------------------------------------------------------------
# A new item is written into a staging folder inside the library first (its file and its .md), then renamed into
# place in one step, then indexed; a failure anywhere removes what was written. A file attached to an item saved
# earlier is copied under a temporary name, then renamed. Readers of the inbox never see an item half written.

STAGING = ".scout-staging"
PENDING = ".scout-pending.json"


LOCK_SECONDS = 2.0


@contextlib.contextmanager
def _exclusive(lib: Path):
    """Bound both waits so a stalled publication cannot also stall the final report."""
    end = time.monotonic() + LOCK_SECONDS
    message = "Library busy. Check pending saves and retry after the current writer finishes."
    if not _SAVE_LOCK.acquire(timeout=LOCK_SECONDS):
        raise TimeoutError(message)
    try:
        with open(lib / LOCK, "a") as lock:
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    left = end - time.monotonic()
                    if left <= 0:
                        raise TimeoutError(message) from None
                    time.sleep(min(left, 0.05))
            yield
    finally:
        _SAVE_LOCK.release()


@contextlib.contextmanager
def _locked(lib: Path):
    """Serialise readers and writers across processes, including recovery before deduplication."""
    with _exclusive(lib):
        pending = lib / PENDING
        if pending.exists():
            transaction = json.loads(pending.read_text())
            entry = transaction["entry"]
            if transaction.get("attachment"):
                _recover_attachment(lib, entry)
            elif (lib / entry["path"]).is_file():
                # The rename committed. Replay even a torn append from its original offset.
                index = lib / INDEX
                if index.exists():
                    os.truncate(index, transaction["offset"])
                _append_index(lib, entry)
            pending.unlink()
        yield


@contextlib.contextmanager
def _stage(lib: Path):
    root = lib / STAGING
    root.mkdir(exist_ok=True)
    try:
        with tempfile.TemporaryDirectory(dir=root) as stage:
            yield Path(stage)
    finally:
        with contextlib.suppress(OSError):     # another transaction's abandoned stage may remain
            root.rmdir()


def _append_index(lib: Path, entry: dict) -> None:
    """One line in the index; on a failure the index is cut back to its length before, so no line is half there."""
    path = lib / INDEX
    size = path.stat().st_size if path.exists() else 0
    try:
        with open(path, "a") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        if path.exists():
            os.truncate(path, size)
        raise


def _commit(lib: Path, stage: Path, folder: Path, entry: dict) -> None:
    """The staged item becomes the item folder in one rename, then it is indexed; a failed index removes it."""
    index = lib / INDEX
    pending = lib / PENDING
    offset = index.stat().st_size if index.exists() else 0
    _write_md(pending, json.dumps({"entry": entry, "offset": offset}))
    try:
        begin_commit()
        os.rename(stage, folder)
        try:
            _append_index(lib, entry)
        except BaseException:
            shutil.rmtree(folder)
            raise
    finally:
        pending.unlink(missing_ok=True)


def _write_md(md: Path, text: str) -> None:
    """Replace an item's Markdown atomically through a temporary file made uniquely in its folder (never a name
    derived from the item's or its file's: a file named like it is never overwritten), removed if the write fails."""
    fd, tmp = tempfile.mkstemp(dir=md.parent, prefix=".scout-md-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, md)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _file_name(name: str, md_name: str) -> str:
    """The name a verified file is stored under beside its item's Markdown: its own, unless that is the Markdown's
    own name (in any case: a case-insensitive file system) or one of Scout's temporary names."""
    if name.lower() != md_name.lower() and not name.startswith(".scout-md-") and not name.endswith(".scout-tmp"):
        return name
    return "file-" + name.lstrip(".")


def _place_file(file: Path, stored: Path) -> None:
    """Copy a file under a temporary name beside its place, then rename it there: never half a file in the item."""
    tmp = stored.with_name(f".{stored.name}.scout-tmp")
    try:
        shutil.copy2(file, tmp)
        begin_commit()
        os.replace(tmp, stored)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


# Extra fields of the save that attaches a file and describe that file: they replace the item's own. Every other
# extra field (the citation asked for: edition, ISBN) is carried to the item where it has none.
FILE_EXTRA = frozenset({"hash_published_by", "integrity", "handoff", "handoff_url"})


def _index_attachment(lib: Path, entry: dict) -> None:
    entries = _read_index(lib)
    for i, current in enumerate(entries):
        if current["path"] == entry["path"]:
            entries[i] = entry
            break
    else:
        raise ValueError("Missing library item during attachment; check the library index")
    _write_md(lib / INDEX, "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries))


def _recover_attachment(lib: Path, entry: dict) -> None:
    """The atomic Markdown replacement decides whether to finish indexing or discard an unpublished copy."""
    md = lib / entry["path"]
    stored = md.parent / entry["file"]
    meta = read_front_matter(md)
    if meta.get("file") == stored.name and meta.get("sha256") == entry["sha256"]:
        if not stored.is_file() or sha256_file(stored) != entry["sha256"]:
            raise OSError("Interrupted attachment is missing or changed; restore the verified file before indexing")
        _index_attachment(lib, entry)
    else:
        stored.unlink(missing_ok=True)
        stored.with_name(f".{stored.name}.scout-tmp").unlink(missing_ok=True)


def _attach_file(lib: Path, entry: dict, file: Path, digest: str, extra: dict | None = None) -> Path:
    """Give a metadata-only item its verified file (the paper was saved first, its PDF found later). The save's
    citation fields (`extra`: edition, ISBN) reach the item's front matter too."""
    md = lib / entry["path"]
    stored = md.parent / _file_name(file.name, md.name)
    old_md = md.read_text()
    if stored.exists():
        raise FileExistsError(f"{stored.name} already exists beside the item; choose another filename")
    updated = {**entry, "file": stored.name, "sha256": digest}
    pending = lib / PENDING
    _write_md(pending, json.dumps({"attachment": True, "entry": updated}))
    replaced = False
    try:
        _place_file(file, stored)
        meta = read_front_matter(md)
        body = old_md.split("\n---\n", 1)[-1]
        for k, v in (extra or {}).items():
            if v not in (None, [], "") and (k in FILE_EXTRA or meta.get(k) in (None, [], "")):
                meta[k] = v
        meta.update({"file": stored.name, "sha256": digest,
                     "route": meta.get("route") or route_for(meta.get("source_url"), stored.name)})
        _write_md(md, "---\n" + yaml.safe_dump(meta, allow_unicode=True, sort_keys=False) + "---\n" + body)
        replaced = True
        _index_attachment(lib, updated)
    except BaseException:                       # the item as it was: its .md back, the attached file gone
        if replaced:
            _write_md(md, old_md)
        stored.unlink(missing_ok=True)
        pending.unlink(missing_ok=True)
        raise
    pending.unlink(missing_ok=True)
    return md


def _save_item(item: Item, *, task_id: str, body: str = "", file: Path | None = None) -> tuple[Path, bool]:
    """Write one item to the inbox. Returns (path to its .md, created).

    If the library already holds the same DOI, arXiv id, URL or file, nothing new is
    written and the existing item's path is returned with created=False. One
    exception: a file for an item saved earlier without one is attached to it
    (created=False; the item's index entry then has the file).
    """
    lib = library_dir()
    digest = sha256_file(file) if file else None
    entries = _read_index(lib)
    if digest and (same := _match(entries, sha256=digest)):
        return lib / same["path"], False
    existing = _match(entries, doi=item.doi, arxiv=item.arxiv, url=item.source_url)
    if existing:
        if file and digest and not existing.get("file"):
            return _attach_file(lib, existing, file, digest, item.extra), False
        return lib / existing["path"], False

    item_id = f"{time.strftime('%Y%m%d')}-{_slug(item.title)}"
    folder = lib / item_id
    n = 2
    while folder.exists():
        folder = lib / f"{item_id}-{n}"
        n += 1
    with _stage(lib) as stage:
        return _publish(lib, stage, folder, item, task_id, body, file, digest)


def _publish(lib: Path, stage: Path, folder: Path, item: Item, task_id: str, body: str,
             file: Path | None, digest: str | None) -> tuple[Path, bool]:
    md = folder / f"{folder.name}.md"
    stored = None
    if file:
        stored = stage / _file_name(file.name, md.name)    # never under the item's own Markdown name
        shutil.copy2(file, stored)

    meta = {
        "title": item.title,
        "authors": item.authors or None,
        "year": item.year,
        "doi": norm_doi(item.doi),
        "arxiv": norm_arxiv(item.arxiv),
        "source_url": item.source_url,
        "date_retrieved": time.strftime("%Y-%m-%d"),
        "task_id": task_id,
        "licence": item.licence,
        "kind": item.kind,
        "route": route_for(item.source_url, file.name if file else None),
        "source": item.source,
        "file": stored.name if stored else None,
        "sha256": digest,
        **item.extra,
    }
    meta = {k: v for k, v in meta.items() if v not in (None, [], "")}
    (stage / md.name).write_text("---\n" + yaml.safe_dump(meta, allow_unicode=True, sort_keys=False) + "---\n\n"
                  + f"# {item.title}\n\n" + (body.strip() + "\n" if body.strip() else ""))

    entry = {"path": str(md.relative_to(lib)), "doi": meta.get("doi"), "arxiv": meta.get("arxiv"),
             "url": norm_url(item.source_url), "sha256": digest, "task_id": task_id, "title": item.title,
             "year": item.year, "source": item.source, "file": meta.get("file")}
    _commit(lib, stage, folder, entry)
    return md, True


def index_entries() -> list[dict]:
    """Every entry of the library's index (Q6: a report may truthfully say an item was already there)."""
    lib = library_dir()
    with _locked(lib):
        return _read_index(lib)


def items_for_task(task_id: str) -> list[dict]:
    return [e for e in index_entries() if e.get("task_id") == task_id]


def read_front_matter(md: Path) -> dict:
    text = md.read_text()
    if not text.startswith("---\n"):
        return {}
    return yaml.safe_load(text.split("\n---\n", 1)[0][4:]) or {}


# -- F3: the proof from the file (scout/proof.py) --------------------------------------------------------------

def record_proof(md: Path, proof: dict, *, task_id: str = "", only_if_missing: bool = False) -> bool:
    """Write the `proof` field (what the file says about itself, against the citation asked for) into an item's
    front matter. Only when the item's file is the one the proof read (the same sha256); scrubbed like the rest of
    the item (S3); through a temporary file made uniquely in the item's folder, so the item's own file is never
    touched. A proof finished after its tool's time ran out (the item is filed) is written the same way, while the
    item still holds that file. `only_if_missing`: never over a proof already there. Returns whether it was
    written."""
    from .redact import lookup
    from .task import tasks_dir
    secrets = lookup(tasks_dir() / task_id) if task_id else None
    if secrets is not None:
        proof = secrets.scrubbed(proof, skip=frozenset({"sha256", "confidence", "confidence_rule", "checks",
                                                        "editions", "year", "read_from", "source_class"}))
    with _locked(md.parent.parent):
        meta = read_front_matter(md)
        if not meta.get("sha256") or meta.get("sha256") != proof.get("sha256"):
            return False
        if only_if_missing and meta.get("proof"):
            return False
        body = md.read_text().split("\n---\n", 1)[-1]
        meta["proof"] = proof
        _write_md(md, "---\n" + yaml.safe_dump(meta, allow_unicode=True, sort_keys=False) + "---\n" + body)
    return True
