"""Read-only inventory of Scout's index. Never run writer recovery or export source text."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path

import yaml

from . import library, proof
from .handoffs import INTEGRITY_RECONSTRUCTED

VERSION = 1
MAX_HEADER = 1 << 20
ITEM_PATH = re.compile(r"([0-9]{8}-[a-z0-9-]+)/\1\.md")
HASH = re.compile(r"[0-9a-f]{64}")


class _Invalid(Exception):
    """Only fixed reason codes may leave the reader."""


def _unique(pairs):
    mapping = dict(pairs)
    if len(mapping) != len(pairs):
        raise _Invalid("duplicate_key")
    return mapping


class _HeaderLoader(yaml.SafeLoader):
    # A second integrity or proof field must never hide the first one.
    def construct_mapping(self, node, deep=False):
        return _unique(self.construct_pairs(node, deep=deep))


@contextmanager
def _directory(name: str | Path, parent: int | None = None):
    # Pin each directory while opening its children. No check-then-follow on index paths.
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _file(parent: int, name: str):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise _Invalid("not_regular")
        yield stream


def _exists(root: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=root, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _snapshot(root: int) -> list[bytes]:
    """Copy the index under the writer's lock. Never block a writer while hashing files."""
    with ExitStack() as stack:
        locked = _exists(root, library.LOCK)
        if locked:
            lock = stack.enter_context(_file(root, library.LOCK))
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                raise _Invalid("pending_write") from None
        if _exists(root, library.PENDING):
            raise _Invalid("pending_write")
        with _file(root, library.INDEX) as index:
            rows = index.readlines()
        # A copied or legacy inbox may have no lock. A first writer creates it
        # before touching the index and leaves it in place.
        if not locked and _exists(root, library.LOCK):
            raise _Invalid("pending_write")
        return rows


def _metadata(folder: int, name: str) -> dict:
    with _file(folder, name) as stream:
        header = stream.read(MAX_HEADER).split(b"\n---\n", 1)
    if len(header) != 2 or not header[0].startswith(b"---\n"):
        raise _Invalid("invalid_metadata")
    try:
        meta = yaml.load(header[0][4:], Loader=_HeaderLoader)
    except _Invalid:
        raise
    except Exception:  # malformed explicit YAML tags can also raise KeyError, IndexError or AttributeError
        raise _Invalid("invalid_metadata") from None
    if not isinstance(meta, dict) or not isinstance(meta.get("title"), str) or not meta["title"].strip():
        raise _Invalid("invalid_metadata")
    return meta


def _proof(data, digest: str) -> dict | None:
    if data is None:
        return None
    if not isinstance(data, dict) or data.get("sha256") != digest:
        raise _Invalid("invalid_proof")
    level, checks = data.get("confidence"), data.get("checks", {})
    if level not in ("low", "medium", "high") or not isinstance(checks, dict):
        raise _Invalid("invalid_proof")
    allowed = (proof.CONFIRMED, proof.DISAGREES, proof.UNSTATED, proof.UNREADABLE, proof.UNRESOLVED)
    if any(v not in allowed for v in checks.values()) or set(checks) - {c.name for c in proof.CHECKS}:
        raise _Invalid("invalid_proof")
    flags = data.get("flags", [])
    if not isinstance(flags, list) or not all(isinstance(s, str) and s.strip() for s in flags):
        raise _Invalid("invalid_proof")
    if proof.DISAGREES in checks.values() and level != "low":
        raise _Invalid("invalid_proof")
    if level == "high":
        identified = any(c.identifies and c.name in checks for c in proof.CHECKS)
        trusted = any(c.trusted and c.name == data.get("source_class") for c in proof.SOURCE_CLASSES)
        if (not checks or any(v != proof.CONFIRMED for v in checks.values())
                or not (identified or trusted or data.get("published_hash") is True)):
            raise _Invalid("invalid_proof")
    flagged = level == "low" or bool(flags) or any(v in proof.FLAGGED for v in checks.values())
    return {"confidence": level, "checks": checks, "flagged": flagged}


def _attachment(folder: int, md: str, entry: dict, meta: dict) -> dict | None:
    name, digest = entry.get("file"), entry.get("sha256")
    if name != meta.get("file") or digest != meta.get("sha256"):
        raise _Invalid("attachment_mismatch")
    if name is None and digest is None:
        if "integrity" in meta or "proof" in meta:
            raise _Invalid("missing_attachment")
        return None
    if (not isinstance(name, str) or name in ("", ".", "..") or name.casefold() == md.casefold()
            or any(c in name for c in ("/", "\\", "\0", ":"))):
        raise _Invalid("invalid_filename")
    if not isinstance(digest, str) or not HASH.fullmatch(digest):
        raise _Invalid("invalid_hash")
    if meta.get("integrity") not in (None, INTEGRITY_RECONSTRUCTED):
        raise _Invalid("unknown_integrity")
    with _file(folder, name) as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise _Invalid("hash_mismatch")
    return {"sha256": digest, "reconstructed": meta.get("integrity") == INTEGRITY_RECONSTRUCTED,
            "proof": _proof(meta.get("proof"), digest)}


def _item(root: int, entry: dict, line: int) -> dict:
    path = entry.get("path")
    if not isinstance(path, str) or not (match := ITEM_PATH.fullmatch(path)):
        raise _Invalid("invalid_path")
    with _directory(match[1], root) as folder:
        md = match[1] + ".md"
        meta = _metadata(folder, md)
        if meta.get("task_id", "") != entry["task_id"] or meta["title"] != entry.get("title"):
            raise _Invalid("index_mismatch")
        kind, route = meta.get("kind"), meta.get("route")
        # Older tasks sometimes supplied a format instead of a content type.
        # This label alone establishes neither a paper nor an attachment.
        if kind == "pdf":
            kind = "other"
        if kind not in ("paper", "dataset", "page", "other") or route not in ("document", "audio", "video"):
            raise _Invalid("invalid_metadata")
        attachment = _attachment(folder, md, entry, meta)
    # Both task IDs and filenames can contain text from the objective or title.
    return {"line": line, "id": hashlib.sha256(path.encode()).hexdigest(),
            "task_key": hashlib.sha256(entry["task_id"].encode()).hexdigest(),
            "kind": kind, "route": route, "status": "attachment" if attachment else "metadata_only",
            "attachment": attachment}


def library_manifest(inbox: Path | None = None, *, task_id: str | None = None) -> dict:
    """Versioned, JSON-ready inventory in index order. A hash match describes bytes only.

    The configured inbox is the default. Do not call library.index_entries() here. Its
    lock and recovery can write to the inbox. Concurrent changes can require a rescan.
    """
    items, issues, seen = [], [], set()
    try:
        with _directory(inbox if inbox is not None else library.library_path()) as root:
            for line, raw in enumerate(_snapshot(root), 1):
                if not raw.strip():
                    continue
                try:
                    entry = json.loads(raw, object_pairs_hook=_unique)
                    if not isinstance(entry, dict) or not isinstance(entry.get("task_id"), str):
                        raise _Invalid("invalid_entry")
                    if task_id is not None and task_id != entry["task_id"]:
                        continue
                    item = _item(root, entry, line)
                    if item["id"] in seen:
                        raise _Invalid("duplicate_item")
                    seen.add(item["id"])
                    items.append(item)
                except _Invalid as exc:
                    issues.append({"line": line, "reason": str(exc)})
                except OSError:
                    issues.append({"line": line, "reason": "missing_or_unsafe_item"})
                except (ValueError, TypeError, RecursionError, OverflowError):
                    issues.append({"line": line, "reason": "invalid_data"})
    except _Invalid as exc:
        issues.append({"line": None, "reason": str(exc)})
    except OSError:
        issues.append({"line": None, "reason": "missing_or_unsafe_index"})
    return {"version": VERSION, "items": items, "issues": issues}
