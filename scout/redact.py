"""V2 S3: the per-task secret scrubber. The structural backstop behind sign_in's own care.

sign_in (scout/signin.py) fills a vault entry's user name, password and one-time codes into a page. A page can echo
them anywhere: in its text, in a redirect's query string, in a field it renders again. Each place that records text
or shows it to the model is a place a secret could pass, so the outcome must not depend on every one of them being
careful. Instead, the task keeps the secrets it used, in memory only (never written anywhere, never in a `repr`), and
every choke point passes what it records or shows through `scrub`, which puts SCRUBBED in their place:

- the task record (`TaskRecord.save`: every field, in place, so what stays in memory is clean too) and the step log
  of `--log` (scout/steplog.py);
- the trace (`trace.event`) and the evidence files (`evidence.add`);
- the agent: every tool result before it is logged or appended to the messages, the messages before each model turn,
  what the user is told (`notify`) and what the person is asked to approve.

The secrets of a task are found by its folder (`for_task(rec.dir)`); a folder inside a task's folder (evidence,
screenshots) finds its task's secrets. Each secret is kept in the forms a page or a URL can carry it: as typed,
URL-encoded (`%40`, `+`, either case of hex), HTML-escaped and JSON-escaped. A user name is matched in any case; a
password, a seed and a code exactly, anywhere (a code, all digits, only as a whole number); a user name only as a
whole word (not inside a longer word or host name: a user name "john" leaves "johnsbank.example" alone). A user name
shorter than
MIN_USERNAME characters is not kept (it would blot out ordinary words); passwords, seeds and codes always are.
"""

from __future__ import annotations

import html
import json
import re
import threading
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

SCRUBBED = "[secret]"
MIN_USERNAME = 4


def _forms(value: str) -> set[str]:
    """The ways a value can appear in a page, a URL or a JSON text."""
    out = {value}
    for enc in (quote(value, safe=""), quote(value), quote(value, safe="@/"), quote_plus(value),
                quote_plus(value, safe="@"), quote_plus(value, safe="/"), quote_plus(value, safe="@/")):
        out.add(enc)
        out.add(re.sub(r"%[0-9A-F]{2}", lambda m: m.group(0).lower(), enc))
    out.add(html.escape(value, quote=True))
    out.add(html.escape(value, quote=False))
    out.add(json.dumps(value, ensure_ascii=False)[1:-1])
    out.add(json.dumps(value)[1:-1])
    return {f for f in out if f}


class Secrets:
    """The secrets one task used. `repr` never shows them."""

    def __init__(self) -> None:
        self._exact: set[str] = set()
        self._fold: set[str] = set()
        self._digits: set[str] = set()
        self._lock = threading.Lock()
        self._rx: re.Pattern | None = None

    def __repr__(self) -> str:
        return f"Secrets(<{len(self._exact) + len(self._fold) + len(self._digits)} hidden>)"

    __str__ = __repr__

    def __bool__(self) -> bool:
        return bool(self._exact or self._fold or self._digits)

    def add(self, value: Any, kind: str = "password") -> None:
        """kind: password | seed | code | username."""
        if not isinstance(value, str) or not value:
            return
        with self._lock:
            if kind == "username":
                if len(value) < MIN_USERNAME:
                    return
                self._fold |= _forms(value)
            elif kind == "code" and value.isdigit():
                self._digits.add(value)
            elif kind == "seed":
                compact = re.sub(r"[\s=]", "", value)
                for v in {value, compact, compact.upper(), compact.lower()}:
                    if v:
                        self._exact |= _forms(v)
            else:
                self._exact |= _forms(value)
            self._rx = None

    def _pattern(self) -> re.Pattern | None:
        with self._lock:
            if self._rx is None and self:
                alts = [re.escape(s) for s in sorted(self._exact, key=len, reverse=True)]
                alts += [r"(?<![A-Za-z0-9])(?i:" + re.escape(s) + r")(?![A-Za-z0-9])"
                         for s in sorted(self._fold, key=len, reverse=True)]
                alts += [r"(?<!\d)" + re.escape(s) + r"(?!\d)" for s in sorted(self._digits, key=len, reverse=True)]
                self._rx = re.compile("|".join(alts))
            return self._rx

    def scrub(self, text: Any) -> Any:
        """The text with every secret replaced by SCRUBBED (anything but a str is returned as it is)."""
        if not isinstance(text, str) or not text:
            return text
        rx = self._pattern()
        return rx.sub(SCRUBBED, text) if rx is not None else text

    def contains(self, text: Any) -> bool:
        if not isinstance(text, str) or not text:
            return False
        rx = self._pattern()
        return bool(rx is not None and rx.search(text))

    def scrub_obj(self, obj: Any) -> Any:
        """Strings inside dicts, lists and tuples scrubbed, dicts and lists IN PLACE (so whoever holds them sees the
        scrubbed values); returns the object (a new one for a str or a tuple)."""
        if not self:
            return obj
        if isinstance(obj, str):
            return self.scrub(obj)
        if isinstance(obj, dict):
            for k in list(obj):
                v = obj[k]
                nv = self.scrub_obj(v)
                nk = self.scrub(k) if isinstance(k, str) else k
                if nk != k:
                    del obj[k]
                    obj[nk] = nv
                elif nv is not v:
                    obj[k] = nv
            return obj
        if isinstance(obj, list):
            for i, v in enumerate(obj):
                nv = self.scrub_obj(v)
                if nv is not v:
                    obj[i] = nv
            return obj
        if isinstance(obj, tuple):
            return tuple(self.scrub_obj(v) for v in obj)
        if hasattr(obj, "__dataclass_fields__"):
            for name in obj.__dataclass_fields__:
                v = getattr(obj, name, None)
                nv = self.scrub_obj(v)
                if nv is not v:
                    try:
                        setattr(obj, name, nv)
                    except Exception:  # noqa: BLE001 - a frozen dataclass: left as it is
                        pass
            return obj
        return obj


_REGISTRY: dict[str, Secrets] = {}
_REG_LOCK = threading.Lock()


def _key(folder: Path | str) -> str:
    try:
        return str(Path(folder).resolve())
    except OSError:
        return str(Path(folder).absolute())


def for_task(folder: Path | str) -> Secrets:
    """The secrets of the task in `folder` (made empty on first use)."""
    k = _key(folder)
    with _REG_LOCK:
        return _REGISTRY.setdefault(k, Secrets())


def lookup(folder: Path | str | None) -> Secrets | None:
    """The secrets of the task whose folder is `folder` or holds it; None when that task used none."""
    if folder is None or not _REGISTRY:
        return None
    p = Path(_key(folder))
    with _REG_LOCK:
        for q in (p, *p.parents):
            s = _REGISTRY.get(str(q))
            if s:
                return s
    return None


def scrub(folder: Path | str | None, text: Any) -> Any:
    s = lookup(folder)
    return s.scrub(text) if s is not None else text


def scrub_obj(folder: Path | str | None, obj: Any) -> Any:
    s = lookup(folder)
    return s.scrub_obj(obj) if s is not None else obj


def forget(folder: Path | str) -> None:
    """Drop a task's secrets (tests; a process that ends drops them anyway)."""
    with _REG_LOCK:
        _REGISTRY.pop(_key(folder), None)
