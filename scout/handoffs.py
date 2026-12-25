"""S6: the hand-off contract. When Scout hands a task to a person (`hand_to_human`), the hand-off is structured: the
reason, the exact URL, the click path, the price if any, and the file expected. Each hand-off has an id
(`<task id>-h<n>`) and is kept in the record (`TaskRecord.handoffs`) with its status, when it was made and closed,
how it was closed, and what was saved.

A hand-off that expects a file gets a drop folder, `<library inbox>/human-drop/<hand-off id>/`, made at once. A file
placed directly in `human-drop/` whose name begins with the hand-off id counts too. The drop folders are checked by
`scout handoffs` and by `scout resume` before the first turn; never in the background (Scout never schedules
itself), and never while the task runs live elsewhere.

A dropped file passes the same checks as a download (`web.verify_bytes`, with the expected kind and title; the
edition check of Q6 against the file's own text when an edition is named). A file that passes is saved through
`library.save_item` (deduplicated, front matter unchanged) and leaves the drop folder; it joins the task's items and
the hand-off closes as `file`. When no other hand-off of the task is open, a task that waits for a person
(`needs_human`) becomes `paused`, so a resume carries on, and its next run is told once which file arrived. A file
that fails is moved to `human-drop/<hand-off id>/refused/` with a short `.reason.txt` beside it, never deleted; the
hand-off stays open. A hand-off that expects no file (a sign-in, a CAPTCHA) is closed by a person's resume.

V2 F4: Scout has no repair step. A file a person repaired elsewhere (a PDF rebuilt by a tool, a ZIP fixed) goes into
the drop folder's `reconstructed/` subfolder: it passes the same checks, and its front matter says
`integrity: reconstructed, not verified` (`INTEGRITY_RECONSTRUCTED`), since no source vouches for its bytes.

The parts that vary are tables: FIELDS (the structured fields beside the reason) and CLOSINGS (the ways a hand-off
closes). A new field or a new way of closing is one entry.
"""

from __future__ import annotations

import dataclasses
import hashlib
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import filecheck, liveness
from .library import Item, find_existing, library_dir, norm_arxiv, norm_doi, read_front_matter, save_item
from .tools import web

DROP = "human-drop"
REFUSED = "refused"
KEPT = "kept"                          # a passing file whose item the library already held with another file
RECONSTRUCTED = "reconstructed"        # F4: a file the person repaired elsewhere: filed, marked not verified
INTEGRITY_RECONSTRUCTED = "reconstructed, not verified"
SKIP_SUFFIXES = (".crdownload", ".part", ".partial", ".download", ".tmp")   # a download still being written
MAX_STEPS = 20


# -- the fields ---------------------------------------------------------------------------------------------------

def _text(limit: int) -> Callable[[Any], str | None]:
    def clean(v: Any) -> str | None:
        s = re.sub(r"\s+", " ", str(v)).strip() if v is not None else ""
        return s[:limit] or None
    return clean


def _url(v: Any) -> str | None:
    s = str(v or "").strip()
    return s[:2000] if s.startswith(("http://", "https://")) else None


def _steps(v: Any) -> list[str] | None:
    if isinstance(v, str):
        v = [line for line in re.split(r"\n|\s*(?:->|→|>)\s*", v)]
    if not isinstance(v, (list, tuple)):
        return None
    out = [re.sub(r"^\s*(\d+[.)]|[-*•])\s*", "", re.sub(r"\s+", " ", str(s))).strip()[:200] for s in v]
    return [s for s in out if s][:MAX_STEPS] or None


EXPECTED_PARTS = ("kind", "title", "identifier", "edition")


def _expected_file(v: Any) -> dict | None:
    """kind, title, identifier (a DOI, arXiv id or ISBN), edition: each optional. Given at all, a file is expected."""
    if v is None or v is False or v == "":
        return None
    if isinstance(v, str):
        v = {"title": v}
    if not isinstance(v, dict):
        return None                           # malformed (a number, a list): left out, no drop folder
    out = {k: re.sub(r"\s+", " ", str(v[k])).strip()[:300] for k in EXPECTED_PARTS if v.get(k) not in (None, "")}
    if out.get("kind"):
        out["kind"] = out["kind"].lower().lstrip(".")
    return {k: x for k, x in out.items() if x}


def _show_expected(e: dict) -> str:
    if not e:
        return "a file"
    parts = [e.get("kind", "file").upper() if e.get("kind") else "file"]
    if e.get("title"):
        parts.append(f'"{e["title"]}"')
    if e.get("edition"):
        parts.append(f"{e['edition']} edition" if "edition" not in e["edition"].lower() else e["edition"])
    if e.get("identifier"):
        parts.append(f"({e['identifier']})")
    return " ".join(parts)


@dataclass(frozen=True)
class Field:
    """One structured field of a hand-off, beside its reason."""
    name: str
    schema: dict                              # its JSON schema in the hand_to_human tool
    clean: Callable[[Any], Any]               # the model's value -> the stored value (None: left out)
    show: Callable[[Any], str]                # one line for the report and `scout handoffs`
    label: str


FIELDS: tuple[Field, ...] = (
    Field("url", {"type": "string", "description": "The exact page where the person must act (filled from the "
                                                   "browser when left out)."},
          _url, str, "URL"),
    Field("steps", {"type": "array", "items": {"type": "string"},
                    "description": "The click path from that page, one short step each."},
          _steps, lambda v: " -> ".join(v), "Steps"),
    Field("price", {"type": "string", "description": "The price, if the person has to pay."},
          _text(100), str, "Price"),
    Field("expected_file", {"type": "object", "description": "The file the person should get, if any: Scout checks "
                                                             "and files it when it is dropped.",
                            "properties": {"kind": {"type": "string", "description": "pdf, epub, zip, csv…"},
                                           "title": {"type": "string"},
                                           "identifier": {"type": "string",
                                                          "description": "A DOI, arXiv id or ISBN."},
                                           "edition": {"type": "string"}}},
          _expected_file, _show_expected, "Expected file"),
)


def tool_properties() -> dict:
    """The hand_to_human tool's parameters: the reason, then FIELDS (all optional)."""
    return {"reason": {"type": "string"}, **{f.name: f.schema for f in FIELDS}}


# -- the ways a hand-off closes -----------------------------------------------------------------------------------

def expects_file(h: dict) -> bool:
    return h.get("expected_file") is not None


@dataclass(frozen=True)
class Closing:
    name: str
    meaning: str
    applies: Callable[[dict], bool]          # which hand-offs it can close


CLOSINGS: dict[str, Closing] = {c.name: c for c in (
    Closing("file", "a file the person dropped passed verification and was filed", expects_file),
    Closing("resume", "a person resumed the task by hand after doing what it asked", lambda h: not expects_file(h)),
)}


def close(h: dict, how: str, **details: Any) -> dict:
    """Close one hand-off in one of the CLOSINGS ways."""
    c = CLOSINGS.get(how)
    if c is None:
        raise ValueError(f"unknown way to close a hand-off {how!r}; add it to scout.handoffs.CLOSINGS")
    if not c.applies(h):
        raise ValueError(f"hand-off {h.get('id')} cannot be closed by {how!r}")
    h.update({"status": "closed", "closed": round(time.time(), 3), "closed_by": how, **details})
    return h


def expected_text(h: dict) -> str:
    return _show_expected(h.get("expected_file") or {})


def open_ones(rec: Any) -> list[dict]:
    return [h for h in getattr(rec, "handoffs", None) or [] if h.get("status") == "open"]


# -- making one ---------------------------------------------------------------------------------------------------

def drop_root() -> Path:
    return library_dir() / DROP


def drop_folder(hid: str) -> Path:
    return drop_root() / hid                  # Scout's own id: never the person's file name


def _drop_dir(h: dict) -> Path:
    """The hand-off's drop folder: the one recorded when it was made, else the one its id names."""
    return Path(h["drop"]) if h.get("drop") else drop_folder(h["id"])


def make(rec: Any, args: dict, *, browser_url: str | None = None, step: int | None = None) -> dict:
    """A new hand-off from hand_to_human's arguments, kept in the record (the caller saves it). Its drop folder is
    made at once when it expects a file."""
    hid = f"{rec.id}-h{len(rec.handoffs) + 1}"
    h: dict[str, Any] = {"id": hid, "status": "open", "reason": str(args.get("reason") or "").strip()[:1000],
                         "made": round(time.time(), 3), "step": step if step is not None else len(rec.steps) + 1}
    for f in FIELDS:
        try:
            v = f.clean(args.get(f.name))
        except Exception:  # noqa: BLE001 - a malformed field is left out, never fails the hand-off
            v = None
        if v is not None:
            h[f.name] = v
    if not h.get("url") and _url(browser_url):
        h["url"] = browser_url
    if expects_file(h):
        d = drop_folder(hid)
        d.mkdir(parents=True, exist_ok=True)
        h["drop"] = str(d)
    h.update({"closed": None, "closed_by": None, "saved": [], "refused": []})
    rec.handoffs.append(h)
    return h


def describe(h: dict) -> list[str]:
    """The hand-off's lines for the report, `scout show` and `scout handoffs`."""
    lines = [f"Hand-off {h['id']} ({h.get('status')}): {h.get('reason') or '(no reason given)'}"]
    for f in FIELDS:
        if h.get(f.name) is not None:
            lines.append(f"  {f.label}: {f.show(h[f.name])}")
    if h.get("drop"):
        lines.append(f"  Drop the file in: {h['drop']}/ (or in {Path(h['drop']).parent}/ with a name that begins "
                     f"with {h['id']})")
        lines.append(f"  A copy you repaired yourself goes in {h['drop']}/{RECONSTRUCTED}/: it is filed as "
                     f"\"{INTEGRITY_RECONSTRUCTED}\"")
    for r in h.get("refused") or []:
        lines.append(f"  Refused: {r.get('file')}: {r.get('reason')}")
    if h.get("status") == "closed":
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(h.get("closed") or 0))
        lines.append(f"  Closed {when} by {h.get('closed_by')}"
                     + (f"; saved: {', '.join(Path(s).name for s in h['saved'])}" if h.get("saved") else ""))
    return lines


def report_section(rec: Any) -> str:
    """Every hand-off of the task, for its report."""
    hs = getattr(rec, "handoffs", None) or []
    if not hs:
        return ""
    return "\n\n_Hand-offs:_\n" + "\n".join("\n".join(describe(h)) for h in hs)


# -- checking dropped files ---------------------------------------------------------------------------------------

def _belongs(name: str, hid: str) -> bool:
    """A file in human-drop/ itself whose name begins with the hand-off id (…-h1 is not …-h12)."""
    return name.startswith(hid) and not name[len(hid):len(hid) + 1].isdigit()


def candidates(h: dict) -> list[Path]:
    """Files the person dropped for this hand-off, oldest first. Hidden files and downloads still being written
    are left alone."""
    found: list[Path] = []
    d = _drop_dir(h)
    places = [(d, lambda n: True), (d / RECONSTRUCTED, lambda n: True), (d.parent, lambda n: _belongs(n, h["id"]))]
    for folder, wanted in places:
        if not folder.is_dir():
            continue
        for p in folder.iterdir():
            if p.name.startswith(".") or p.name.lower().endswith(SKIP_SUFFIXES) or not wanted(p.name):
                continue
            if p.is_symlink() or p.is_file():
                found.append(p)
    return sorted(found, key=lambda p: (p.lstat().st_mtime, p.name))


def _unique(folder: Path, name: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path, n = folder / name, 2
    while (path.exists() or path.is_symlink() or (folder / f"{path.name}.reason.txt").exists()
           or (folder / f"{path.name}.reason.txt").is_symlink()):
        path = folder / f"{Path(name).stem}-{n}{Path(name).suffix}"
        n += 1
    return path


def _set_aside(src: Path, folder: Path, reason: str) -> Path:
    """Move a dropped file into `folder` under a safe name, with `<name>.reason.txt` beside it. Never deletes it."""
    dest = _unique(folder, web.safe_name(src.name, "binary"))     # made safe, its own ending kept
    src.rename(dest)
    (dest.parent / f"{dest.name}.reason.txt").write_text(reason.strip() + "\n")
    return dest


def _ids(identifier: str | None) -> dict:
    """A DOI, arXiv id or ISBN from the expected file's identifier."""
    s = (identifier or "").strip()
    if not s:
        return {}
    m = re.search(r"\b10\.\d{4,9}/\S+", s)
    if m:
        return {"doi": m.group(0).rstrip(".,;")}
    m = re.search(r"(?:arxiv[:\s/]*|abs/)?(\d{4}\.\d{4,5}(?:v\d+)?|[a-z\-]+(?:\.[A-Z]{2})?/\d{7})", s, re.I)
    if m and ("arxiv" in s.lower() or re.fullmatch(r"\d{4}\.\d{4,5}(v\d+)?", s)):
        return {"arxiv": m.group(1)}
    digits = re.sub(r"[^0-9Xx]", "", s)
    if len(digits) in (10, 13) and ("isbn" in s.lower() or re.fullmatch(r"[0-9Xx\- ]+", s)):
        return {"isbn": digits.upper()}
    return {"identifier": s}


def _refuse(h: dict, src: Path, reason: str) -> dict:
    """A dropped file that fails: moved to refused/ with its reason beside it; the reason kept in the hand-off."""
    name = src.name
    dest = _set_aside(src, _drop_dir(h) / REFUSED, f"refused for hand-off {h['id']}: {reason}")
    h["refused"].append({"file": name[:200], "reason": reason[:500], "at": round(time.time(), 3),
                         "moved_to": str(dest)})
    return {"ok": False, "file": name, "reason": reason, "moved_to": str(dest)}


def _same_title(a: str | None, b: str | None) -> bool:
    words = lambda t: re.findall(r"\w+", filecheck._fold(t or ""))   # noqa: E731
    return bool(words(a)) and words(a) == words(b)


def _url_names_another_item(url: str, title: str, ids: dict, edition: str | None = None) -> bool:
    """Whether the library already holds an item with this source URL that is not this one (another title, another
    DOI or arXiv id; with the same title, another ISBN or another edition, read from the item's front matter)."""
    existing = find_existing(url=url)
    if existing is None:
        return False
    if ids.get("doi") and existing.get("doi") == norm_doi(ids["doi"]):
        return False
    if ids.get("arxiv") and existing.get("arxiv") == norm_arxiv(ids["arxiv"]):
        return False
    if (ids.get("doi") or ids.get("arxiv")) and (existing.get("doi") or existing.get("arxiv")):
        return True                                       # both identified, differently
    if not _same_title(existing.get("title"), title):
        return True
    try:                                                  # one title, two books: the ISBN or the edition tells them apart
        meta = read_front_matter(library_dir() / existing["path"]) if existing.get("path") else {}
    except (OSError, ValueError):
        meta = {}
    norm = lambda v: re.sub(r"[^0-9a-z]", "", str(v or "").lower())       # noqa: E731
    if ids.get("isbn") and meta.get("isbn") and norm(ids["isbn"]) != norm(meta["isbn"]):
        return True
    if not (edition and meta.get("edition")):
        return False
    a, b = filecheck.edition_number(str(edition)), filecheck.edition_number(str(meta["edition"]))
    return a != b if a is not None and b is not None else norm(edition) != norm(meta["edition"])


def _record_proof(rec: Any, md: Path, path: Path, digest: str | None, e: dict, ids: dict) -> None:
    """F3: a dropped file's proof from its own pages (source class: a person's drop), into its item. Written only
    when the item holds this very file (`library.record_proof` compares the hash); never blocks the filing."""
    from . import proof
    from .library import record_proof
    try:
        asked = proof.Citation(title=e.get("title") or "", edition=e.get("edition") or "",
                               isbn=ids.get("isbn") or "", doi=ids.get("doi") or "", arxiv=ids.get("arxiv") or "")
        from .redact import lookup
        secrets = lookup(rec.dir)
        record_proof(md, proof.build(path, asked, sha256=digest, origin="person",
                                     scrub=secrets.scrub if secrets is not None else None), task_id=rec.id)
    except Exception:  # noqa: BLE001 - the file is filed; its proof is missing, not wrong
        pass


def is_reconstructed(h: dict, src: Path) -> bool:
    """F4: a file dropped in the hand-off's reconstructed/ subfolder (a copy the person repaired elsewhere)."""
    return src.parent.name == RECONSTRUCTED and src.parent.parent == _drop_dir(h)


def check_file(rec: Any, h: dict, src: Path) -> dict:
    """One dropped file against its hand-off: verified and filed (the hand-off closes), or refused (moved to
    refused/ with its reason). Returns what happened."""
    e = h.get("expected_file") or {}
    if src.is_symlink():
        return _refuse(h, src, "a link, not a file: drop the file itself")
    if src.stat().st_size > web.MAX_BYTES:
        return _refuse(h, src, f"too large: over {web.MAX_BYTES} bytes")
    data = src.read_bytes()
    kind = web.sniff_kind(data[:4096], "")
    work = rec.scratch / "handoffs"
    dl = web.verify_bytes(data, f"{DROP}:{h['id']}/{web.safe_name(src.name, kind)}", "",
                          web.safe_name(src.name, kind), work, kind=kind, expected_kind=e.get("kind") or "any",
                          expected_title=e.get("title"), names=[src.name])
    problems = list(dl.problems)
    if dl.verified and e.get("edition") and dl.path:
        p = Path(dl.path)
        problem = filecheck.check_edition({"edition": e["edition"]},
                                          filecheck.Holding(md=p, origin="task", file=p, file_exists=True))
        if problem:
            problems.append(problem)
    if problems:
        if dl.path:
            Path(dl.path).unlink(missing_ok=True)
        return _refuse(h, src, "; ".join(problems))

    ids = _ids(e.get("identifier"))
    extra = {"handoff": h["id"], **{k: ids[k] for k in ("isbn", "identifier") if k in ids}}
    reconstructed = is_reconstructed(h, src)
    if reconstructed:
        extra["integrity"] = INTEGRITY_RECONSTRUCTED
    if e.get("edition"):
        extra["edition"] = e["edition"]
    title = e.get("title") or dl.pdf_title or Path(src.name).stem
    source_url = h.get("url")
    if source_url and _url_names_another_item(source_url, title, ids, e.get("edition")):
        # The hand-off's page (a shop, a catalogue) is the source of another item already: used as this item's
        # source_url, deduplication by URL would take this file for that item. Kept beside it instead.
        extra["handoff_url"], source_url = source_url, None
    item = Item(title=title, source_url=source_url, doi=ids.get("doi"), arxiv=ids.get("arxiv"),
                kind="paper" if ids.get("doi") or ids.get("arxiv") else "other", source="web", extra=extra)
    path = Path(dl.path)
    was_there = find_existing(sha256=dl.sha256) is not None
    md, created = save_item(item, task_id=rec.id, file=path,
                            body=f"Received from a person for hand-off {h['id']}: {h.get('reason', '')}"
                            + ("\n\nThe person repaired this file elsewhere: reconstructed, not verified against "
                               "any source." if reconstructed else ""))
    if created or not was_there:
        _record_proof(rec, md, path, dl.sha256, e, ids)
    path.unlink(missing_ok=True)
    meta = read_front_matter(md)
    in_library = meta.get("sha256") == dl.sha256 or find_existing(sha256=dl.sha256) is not None
    note = None
    if in_library:
        src.unlink()                                       # it is in the library now: it leaves the drop folder
        if (created or not was_there) and str(md) not in rec.files and meta.get("sha256") == dl.sha256:
            rec.files.append(str(md))
        if was_there:
            note = "the library already held this file"
    else:                                                  # the library holds this item with another file
        dest = _set_aside(src, _drop_dir(h) / KEPT,
                          f"kept for hand-off {h['id']}: it passed verification, but the library already holds "
                          f"this item ({md.name}) with another file")
        note = f"the library already held this item with another file; the dropped file is kept in {dest}"
    close(h, "file", saved=[str(md)], **({"note": note} if note else {}))
    return {"ok": True, "file": src.name, "item": str(md), "note": note}


def _closed_desktop(rec: Any) -> bool:
    owner = (rec.state.get("desktop") or {}).get("kept_for")
    return bool(owner and any(h["id"] == owner and h.get("closed_by") == "file" for h in rec.handoffs))


def desktop_downloads(rec: Any) -> list[web.Download]:
    """Only restore verified copies still in this task's downloads with their original bytes."""
    downloads = []
    for saved in rec.state.get("desktop_downloads", []):
        path = Path(saved["path"])
        if path.parent != rec.downloads or path.is_symlink() or not path.is_file():
            continue
        with path.open("rb") as stream:
            if saved.get("verified") and hashlib.file_digest(stream, "sha256").hexdigest() == saved["sha256"]:
                downloads.append(web.Download(**saved))
    return downloads


MAX_DESKTOP_BYTES = 100_000_000  # scout-browser MAX_FETCH


class OversizedDownload(Exception):
    """The helper cannot transfer these bytes. Keep the container for manual export."""


def _preserve_downloads(rec: Any, desktop: Any) -> None:
    """Save each successful copy before removal. A transport or disk error leaves the desktop for another check."""
    from .desktop import copy_download
    known = {d.sha256 for d in desktop_downloads(rec)}
    files = list(desktop.files())
    oversized = [f["name"] for f in files if f.get("bytes", 0) > MAX_DESKTOP_BYTES]
    failed = False
    for file in files:
        if file.get("bytes", 0) > MAX_DESKTOP_BYTES:
            continue
        try:
            got = copy_download(desktop, file, rec.downloads)
        except Exception:  # noqa: BLE001 - keep the desktop and give export instructions for both cases
            if not oversized:
                raise
            failed = True
            continue
        if not got.verified or got.sha256 in known or find_existing(sha256=got.sha256):
            if got.path:
                Path(got.path).unlink(missing_ok=True)
            continue
        rec.state.setdefault("desktop_downloads", []).append(dataclasses.asdict(got))
        rec.save()
        known.add(got.sha256)
    if oversized:
        note = "Another download could not be copied. Export it too. " if failed else ""
        raise OversizedDownload(f"{note}{len(oversized)} download(s) exceed 100 MB, including {ascii(oversized[0])[:120]}. "
                                f"On the browser VM use podman cp from container {desktop.container} "
                                "(/home/desk/Downloads or /tmp/desk/Downloads).")


def _release_desktop(rec: Any, *, preserve: bool = False) -> str | None:
    """Under the task lock. On failure keep the identity for another check or explicit cleanup."""
    from .desktop import Desktop
    kept = rec.state["desktop"]
    try:
        if preserve:
            Desktop.release_kept(rec.id, kept, before_stop=lambda d: _preserve_downloads(rec, d))
        else:
            Desktop.release_kept(rec.id, kept)
    except OversizedDownload as e:
        why = (f"{e} Verify your copies of all wanted files before removing the container with "
               f"`python -m scout handoffs --release-desktop {kept['kept_for']}`. "
               f"Then run `python -m scout resume {rec.id}`.")
        if kept.get("manual_export") != why:
            kept["manual_export"] = why
            rec.save()
        return why
    except Exception as e:  # noqa: BLE001 - filing succeeded even if the VM is offline
        retry = f"handoffs {rec.id}" if preserve else f"handoffs --release-desktop {kept['kept_for']}"
        return (f"could not release the desktop for {kept['kept_for']} ({str(e)[:200]}). "
                f"Retry with `python -m scout {retry}`.")
    rec.state.pop("desktop")
    if rec.state.get("handed_over"):
        rec.state["handed_over"].pop("live_view", None)
    rec.save()
    return None


def release_desktop(rec: Any, handoff_id: str) -> str | None:
    """Explicit cleanup of a parked desktop. Leave the hand-off and its drop folder alone."""
    from .task import TaskRecord, task_lock
    with task_lock(rec.dir):
        fresh = TaskRecord.load(rec.id)
        kind, detail = liveness.classify(fresh)
        if kind in (liveness.LIVE, liveness.UNKNOWN):
            return f"task {rec.id} is {kind} ({detail})"
        if (fresh.state.get("desktop") or {}).get("kept_for") != handoff_id:
            return f"no desktop kept for {handoff_id}"
        why = _release_desktop(fresh)
        _refresh(rec, fresh)
        return why


def check(rec: Any) -> list[dict]:
    """Check the drop folders of the task's open hand-offs that expect a file. Files that pass are filed and close
    their hand-off; files that fail are refused. When a task that waited for a person has no hand-off left open, it
    becomes `paused` (no pause reason) and its next run is told what arrived. Saves the record only when something
    changed it (a file that could not be read, e.g. one another check has just moved, changes nothing). The caller
    makes sure the task is not running live (check_task holds the task's lock for it)."""
    events: list[dict] = []
    for h in open_ones(rec):
        if not expects_file(h):
            continue
        for src in candidates(h):
            try:
                ev = check_file(rec, h, src)
            except OSError as e:                          # a file that cannot be read now is tried next time
                ev = {"ok": False, "file": src.name, "reason": f"could not read it: {e}"[:300], "unread": True}
            events.append({"handoff": h["id"], **ev})
            if h["status"] == "closed":
                rec.state.setdefault("handoff_news", []).append(
                    {"handoff": h["id"], "reason": h.get("reason"), "file": ev["file"], "item": ev.get("item"),
                     "note": ev.get("note"), "url": h.get("url")})
                break
    if any(not e.get("unread") for e in events):
        if rec.status == "needs_human" and not open_ones(rec) and any(e["ok"] for e in events):
            rec.status, rec.pause_reason = "paused", None
            rec.state.pop("handed_over", None)            # the person's part is done: a resume carries on
        rec.save()
    if _closed_desktop(rec):
        why = _release_desktop(rec, preserve=True)
        if why and events:
            events[-1]["note"] = " ".join(filter(None, (events[-1].get("note"), why)))
    return events


def _refresh(rec: Any, fresh: Any) -> None:
    """The caller's record object takes what is on disk now (another process may have changed it)."""
    for f in dataclasses.fields(fresh):
        setattr(rec, f.name, getattr(fresh, f.name))


def check_task(rec: Any) -> tuple[list[dict], str | None]:
    """`scout handoffs` and `scout resume`: check a task's drop folders unless it runs live (or cannot be checked
    from this host); then its record is left alone and the reason returned. The whole check holds the task's lock
    (task.task_lock), the same lock `scout resume` holds while it makes the task live (cli: the record read again,
    saved and run.json written inside it), so a check never saves over a run that started meanwhile: inside the
    lock liveness is asked again (and sees the run.json written under it) and the record is read again from disk.
    The caller's `rec` is refreshed from disk afterwards."""
    from .task import task_lock
    if not _closed_desktop(rec) and not any(expects_file(h) for h in open_ones(rec)):
        return [], None
    kind, detail = liveness.classify(rec)
    if kind in (liveness.LIVE, liveness.UNKNOWN):
        return [], f"task {rec.id} is {kind} ({detail}): its hand-offs are checked when it is not running"
    with task_lock(rec.dir):
        return check_locked(rec)


def check_locked(rec: Any) -> tuple[list[dict], str | None]:
    """check_task's inner part, for a caller that already holds the task's lock (`scout resume`, which must not take
    it twice): liveness asked again, the record read again from disk, its drop folders checked; `rec` refreshed."""
    from .task import TaskRecord
    kind, detail = liveness.classify(rec)
    if kind in (liveness.LIVE, liveness.UNKNOWN):
        return [], f"task {rec.id} is {kind} ({detail}): its hand-offs are checked when it is not running"
    try:
        fresh = TaskRecord.load(rec.id)
    except (OSError, ValueError):
        return [], f"task {rec.id}: its record could not be read now"
    events = check(fresh)
    _refresh(rec, fresh)
    if _closed_desktop(rec):
        if manual := rec.state["desktop"].get("manual_export"):
            return events, manual
        return events, f"desktop cleanup still pending for {rec.id}. Retry with `python -m scout handoffs {rec.id}`."
    return events, None


def news_for_model(rec: Any) -> str | None:
    """Once, before the next run's first turn: which files arrived (and the state entry is consumed)."""
    news = rec.state.pop("handoff_news", None)
    if not news:
        return None
    lines = ["[Scout] While the task waited, the person dropped the file it handed over, and Scout checked and filed it:"]
    for n in news:
        lines.append(f"- hand-off {n['handoff']} ({n.get('reason')}): {n['file']} passed verification and is in the "
                     f"library as {Path(n['item']).name if n.get('item') else 'an item'}"
                     + (f" ({n['note']})" if n.get("note") else "") + ".")
    lines.append("Do not fetch it again. Continue the task from there.")
    return "\n".join(lines)


def close_on_resume(rec: Any) -> list[dict]:
    """A person's resume closes the open hand-offs that expect no file (a sign-in, a CAPTCHA). Those that expect a
    file stay open until a file passes."""
    closed = [close(h, "resume") for h in open_ones(rec) if CLOSINGS["resume"].applies(h)]
    return closed

