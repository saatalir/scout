"""V2 S3: the per-task secret scrubber. The structural backstop behind sign_in's own care.

sign_in (scout/signin.py) fills a vault entry's user name, password and one-time codes into a page. A page can echo
them anywhere: in its text, in a redirect's query string, in a field it renders again. The outcome must not depend on
every place that records text being careful. Instead, the task keeps the secrets it used, in memory only (never
written anywhere, never in a `repr`), and two choke points pass everything through them:

- anything written into the task folder or the library: the task record (`TaskRecord.save`, `scrub_record`), the
  trace (`trace.event`), the evidence (`evidence.add`), the step log (`--log`), the playbook trace (`trace.yaml`), a
  campaign's archived transcript and session notes; `write_text` / `scrub` for any other;
- anything sent to the model: the task's LLM is wrapped (`ScrubbingLLM`), so every message of every role (the
  planner, the extractor of the report checks, the vision role, the sub-agents) is scrubbed on its way out.

The scrubber keeps structure. It changes only free-text values: never a dict key, never the record's id, status,
pause reason, approval mode, slot or Tor choice, never a file path, a tool name, a call id, a message's role or a
tool call's function name (STRUCTURAL_KEYS, and `scrub_record` / `scrub_messages` for the record and the messages).

What is kept per secret: the forms a page or a URL can carry it in: as typed, URL-encoded (`%40`, `+`, either case of
hex), HTML-escaped and JSON-escaped. A password and a seed are matched exactly, anywhere; a code (all digits) as a
whole number; a user name in any case and only as a whole word (letters, digits and `_` are word characters), and
only when it is distinctive (`distinctive`: at least MIN_USERNAME characters and a character other than a letter,
such as an e-mail address): a plain word like "john" or "read" is never scrubbed (a user name is far less sensitive
than a password, and ordinary words must not be destroyed). Passwords, codes and the seed are always kept.

Incremental: a Secrets object remembers, in memory, the strings it has already found clean at the current
generation (`_clean`). A save of a long record scans only the strings that are new or changed; a new secret starts a
new generation, and everything is scanned again once.

The secrets of a task are found by its folder (`for_task(folder)`, captured when the run registers it; a folder
inside a task's folder finds its task's secrets). A TaskRecord whose run registered it carries its Secrets object too
(`attach`), so a later change of SCOUT_TASKS_DIR never loses them.
"""

from __future__ import annotations

import html
import json
import os
import re
import threading
from dataclasses import fields as dc_fields, is_dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

SCRUBBED = "[secret]"
MIN_USERNAME = 6
CLEAN_MAX = 200_000          # strings remembered as clean; past that the memo starts over

# Values under these keys (dicts) or fields (dataclasses) are structure, never text to scrub: identifiers, states,
# routes, file paths, tool names, message roles. A dict key itself is never changed.
STRUCTURAL_KEYS = frozenset({
    # the record and its steps
    "id", "status", "pause_reason", "approvals", "slot", "tor", "files", "created", "updated",
    "n", "tool", "call_id", "ok", "seconds", "at", "step",
    # messages and tool calls
    "role", "tool_call_id", "type", "name",
    # state, hints, hand-offs, evidence, traces
    "kind", "gate", "outcome", "class", "site", "profile", "browser_profile", "base", "parent", "rigor", "via",
    "path", "file", "drop", "dir", "saved", "sha256", "closed_by", "closing", "mode", "approved",
})


def distinctive(username: str) -> bool:
    """A user name worth scrubbing: at least MIN_USERNAME characters with one that is not a letter (an @, a digit, a
    dot, an underscore: an e-mail address, `jdoe_42`). A plain word would blot out ordinary text and structure."""
    return len(username) >= MIN_USERNAME and any(not c.isalpha() for c in username)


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
        self._raw: set[str] = set()          # the values as given (the request guard reads these)
        self._lock = threading.RLock()
        self._rx: re.Pattern | None = None
        self.generation = 0                  # bumped by every new secret
        self._clean: set[str] = set()        # strings found clean at this generation (memory only, never saved)
        self.scans = 0                       # strings scanned (tests: unchanged entries are not scanned again)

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
            before = (len(self._exact), len(self._fold), len(self._digits))
            if kind == "username":
                if not distinctive(value):
                    return
                self._fold |= _forms(value)
            elif kind == "code" and value.isdigit():
                self._digits.add(value)
                self._raw.add(value)
            elif kind == "seed":
                compact = re.sub(r"[\s=]", "", value)
                for v in {value, compact, compact.upper(), compact.lower()}:
                    if v:
                        self._exact |= _forms(v)
                        self._raw.add(v)
            else:
                self._exact |= _forms(value)
                self._raw.add(value)
            if (len(self._exact), len(self._fold), len(self._digits)) != before:
                self.generation += 1
                self._rx = None
                self._clean = set()

    def values(self) -> tuple[str, ...]:
        """The passwords, seeds and codes as given (never the user name): what the request guard looks for."""
        with self._lock:
            return tuple(self._raw)

    def _pattern(self) -> re.Pattern | None:
        with self._lock:
            if self._rx is None and self:
                alts = [re.escape(s) for s in sorted(self._exact, key=len, reverse=True)]
                alts += [r"(?<!\w)(?i:" + re.escape(s) + r")(?!\w)" for s in sorted(self._fold, key=len, reverse=True)]
                alts += [r"(?<!\d)" + re.escape(s) + r"(?!\d)" for s in sorted(self._digits, key=len, reverse=True)]
                self._rx = re.compile("|".join(alts))
            return self._rx

    def scrub(self, text: Any) -> Any:
        """The text with every secret replaced by SCRUBBED (anything but a str is returned as it is). A string
        already found clean at this generation is not scanned again."""
        if not isinstance(text, str) or not text or text in self._clean:
            return text
        rx = self._pattern()
        if rx is None:
            return text
        self.scans += 1
        out = rx.sub(SCRUBBED, text)
        clean = self._clean
        if len(clean) >= CLEAN_MAX:
            clean.clear()
        clean.add(out)
        return out

    def contains(self, text: Any) -> bool:
        if not isinstance(text, str) or not text:
            return False
        rx = self._pattern()
        return bool(rx is not None and rx.search(text))

    # -- structure-aware walks ------------------------------------------------------------------------------------

    def _walk(self, obj: Any, inplace: bool, skip: frozenset) -> Any:
        """Free-text values scrubbed; keys and values under `skip` keys left alone. In place for dicts, lists and
        (mutable) dataclasses when `inplace`; otherwise copy-on-write: the same object when nothing changed."""
        if isinstance(obj, str):
            if obj.startswith("data:image/"):          # an image sent to the vision role: not text
                return obj
            return self.scrub(obj)
        if isinstance(obj, dict):
            out = obj
            for k, v in obj.items():
                if isinstance(k, str) and k in skip:
                    continue
                nv = self._walk(v, inplace, skip)
                if nv is not v:
                    if out is obj and not inplace:
                        out = dict(obj)
                    out[k] = nv
            return out
        if isinstance(obj, list):
            out = obj
            for i, v in enumerate(obj):
                nv = self._walk(v, inplace, skip)
                if nv is not v:
                    if out is obj and not inplace:
                        out = list(obj)
                    out[i] = nv
            return out
        if isinstance(obj, tuple):
            new = tuple(self._walk(v, inplace, skip) for v in obj)
            return obj if all(a is b for a, b in zip(new, obj)) else new
        if is_dataclass(obj) and not isinstance(obj, type):
            changes: dict[str, Any] = {}
            for f in dc_fields(obj):
                if f.name in skip:
                    continue
                v = getattr(obj, f.name, None)
                nv = self._walk(v, inplace, skip)
                if nv is not v:
                    changes[f.name] = nv
            if not changes:
                return obj
            if not inplace:
                return replace(obj, **{k: v for k, v in changes.items()
                                       if next(f for f in dc_fields(obj) if f.name == k).init})
            for k, v in changes.items():
                try:
                    setattr(obj, k, v)
                except Exception:  # noqa: BLE001 - a frozen dataclass: left as it is
                    pass
            return obj
        return obj

    def scrub_obj(self, obj: Any, skip: frozenset = STRUCTURAL_KEYS) -> Any:
        """Free-text values inside dicts, lists, tuples and dataclasses scrubbed IN PLACE (whoever holds them sees the
        scrubbed values); never a key, never a value under a STRUCTURAL_KEYS key. Returns the object (a new one for a
        str or a tuple)."""
        return self._walk(obj, True, skip) if self else obj

    def scrubbed(self, obj: Any, skip: frozenset = STRUCTURAL_KEYS) -> Any:
        """Like scrub_obj, but never changes `obj`: a copy of the parts that changed (the same object when none)."""
        return self._walk(obj, False, skip) if self else obj

    def scrub_messages(self, messages: list, inplace: bool = False) -> list:
        """A model transcript: only the content (text, or the text parts of a list) and the tool calls' arguments;
        never a role, a tool_call_id, a type, a function's name or a call's id."""
        return self._walk(messages, inplace, STRUCTURAL_KEYS) if self else messages

    def scrub_record(self, rec: Any) -> Any:
        """A TaskRecord, in place: free text only (objective, plan, step arguments and summaries, failures, the
        pending approval, the report, hints, hand-offs, messages, state values). Never its id, status, pause reason,
        approval mode, slot, Tor choice or files; never a step's tool or call id; never a key."""
        return self._walk(rec, True, STRUCTURAL_KEYS) if self else rec


class ScrubbingLLM:
    """The model client a Scout run uses: every message it sends, for every role, passes through the task's
    scrubber first (the one choke point for what the model sees). Everything else is the wrapped client's."""

    def __init__(self, inner: Any, secrets: "Secrets") -> None:
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "_secrets", secrets)

    @property
    def inner(self) -> Any:
        return self._inner

    def chat(self, role: str, messages: list, *args: Any, **kw: Any) -> Any:
        return self._inner.chat(role, self._secrets.scrub_messages(messages), *args, **kw)

    def __getattr__(self, name: str) -> Any:
        return getattr(object.__getattribute__(self, "_inner"), name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._inner, name, value)

    def __repr__(self) -> str:
        return f"ScrubbingLLM({self._inner!r})"


def wrap_llm(llm: Any, secrets: "Secrets") -> Any:
    """`llm` wrapped once for `secrets` (a client already wrapped for the same secrets is returned as it is)."""
    if isinstance(llm, ScrubbingLLM) and llm._secrets is secrets:
        return llm
    return ScrubbingLLM(llm, secrets)


_REGISTRY: dict[str, Secrets] = {}
_REG_LOCK = threading.Lock()


def _key(folder: Path | str) -> str:
    try:
        return str(Path(folder).resolve())
    except OSError:
        return str(Path(folder).absolute())


def for_task(folder: Path | str) -> Secrets:
    """The secrets of the task in `folder` (made empty on first use). The key is the folder as it resolves now."""
    k = _key(folder)
    with _REG_LOCK:
        return _REGISTRY.setdefault(k, Secrets())


def attach(rec: Any) -> Secrets:
    """The record's Secrets, registered by its folder now and kept on the record object (never saved: not a field),
    so its saves find them whatever SCOUT_TASKS_DIR says later."""
    s = rec.__dict__.get("_secrets")
    if s is None:
        s = for_task(rec.dir)
        rec.__dict__["_secrets"] = s
    return s


def share(rec: Any, secrets: Secrets) -> Secrets:
    """A sub-agent's record uses its parent's secrets (it browses in the parent's session, signed in): registered by
    its own folder and kept on the record."""
    with _REG_LOCK:
        _REGISTRY[_key(rec.dir)] = secrets
    rec.__dict__["_secrets"] = secrets
    return secrets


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


def of_record(rec: Any) -> Secrets | None:
    s = rec.__dict__.get("_secrets")
    return s if s else lookup(rec.dir)


def scrub(folder: Path | str | None, text: Any) -> Any:
    s = lookup(folder)
    return s.scrub(text) if s is not None else text


def scrub_obj(folder: Path | str | None, obj: Any) -> Any:
    s = lookup(folder)
    return s.scrub_obj(obj) if s is not None else obj


def write_text(path: Path, text: str, *, folder: Path | str | None = None, atomic: bool = True) -> Path:
    """Write `text` to `path` with every secret of its task scrubbed (the task is found by `folder`, else by the
    file's own place). Atomic by default: a temporary file of this writer's own, then a rename."""
    path = Path(path)
    text = scrub(folder if folder is not None else path.parent, text)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not atomic:
        path.write_text(text, encoding="utf-8")
        return path
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return path


def forget(folder: Path | str) -> None:
    """Drop a task's secrets (tests; a process that ends drops them anyway)."""
    with _REG_LOCK:
        _REGISTRY.pop(_key(folder), None)
