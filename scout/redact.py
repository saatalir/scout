r"""V2 S3: the per-task secret scrubber. The structural backstop behind sign_in's own care.

sign_in (scout/signin.py) fills a vault entry's user name, password and one-time codes into a page. A page can echo
them anywhere: in its text, in a redirect's query string, in a field it renders again. The outcome must not depend on
every place that records text being careful. Instead, the task keeps the secrets it used, in memory only (never
written anywhere, never in a `repr`), and two choke points pass everything through them:

- anything written into the task folder or the library: the task record (`TaskRecord.save`, `scrub_record`), the
  trace (`trace.event`), the evidence (`evidence.add`), the step log (`--log`), the playbook trace (`trace.yaml`), a
  campaign's archived transcript and session notes; `write_text` / `scrub` for any other;
- anything sent to the model: the task's LLM is wrapped (`ScrubbingLLM`), so every message of every role (the
  planner, the extractor of the report checks, the vision role, the sub-agents) is scrubbed on its way out.

The scrubber keeps structure, by rules that follow the shape of what it walks (never one flat list of keys): a
TaskRecord's own scalar fields (id, status, pause reason, approval mode, slot, Tor choice, files, times) are never
scrubbed (RECORD_RULE), nor a step's number, tool, call id and timing (STEP_RULE); inside messages only a message's
role, tool_call_id and type, a tool call's id and type and its function's name are kept (MESSAGE_RULE); trace.event
keeps only its explicit structural fields (TRACE_KEYS), at its top level. Everything else is scrubbed, at any depth:
the state (its "approvals" list too), a step's arguments, a tool's result, a library item's extras, whatever their
keys are called ("name" included). A dict key itself is never changed.

What is matched per secret, by construction (`secret_pattern`): one regular expression in which each character may
appear as itself, percent-encoded (each UTF-8 byte as %XX in either case of hex, encoded again any number of times:
%25XX), as + for a space, as an HTML character reference (&#dec;, &#xhex;, a named entity where one exists; the
reference's own &, # and ; may be percent-encoded too) or as a JSON escape (\uXXXX, \" \\ \/). So any mixture
(encodeURIComponent, %7E, &#39;, a double encoding, decimal entities) is caught in one pass; the pattern grows with
the secret's length only (linear). A password and a seed are matched exactly, anywhere; a code (all digits) as a
whole number; a user name in any case and only as a whole word (letters, digits and `_` are word characters), and
only when it is distinctive (`distinctive`: at least MIN_USERNAME characters and a character other than a letter,
such as an e-mail address): a plain word like "john" or "read" is never scrubbed (a user name is far less sensitive
than a password, and ordinary words must not be destroyed). Passwords, codes and the seed are always kept.

Incremental: a Secrets object remembers, in memory, the strings it has already found clean at the current
generation (`_clean`). A save of a long record scans only the strings that are new or changed; a new secret starts a
new generation, and everything is scanned again once. A scan takes the pattern, the clean set and the generation in
one snapshot, and remembers its result only while that generation is still the current one (a secret added during a
scan is never marked clean by it).

The secrets of a task are found by its folder (`for_task(folder)`, captured when the run registers it; a folder
inside a task's folder finds its task's secrets). A TaskRecord whose run registered it carries its Secrets object too
(`attach`), so a later change of SCOUT_TASKS_DIR never loses them.
"""

from __future__ import annotations

import html
import html.entities
import os
import re
import threading
from dataclasses import fields as dc_fields, is_dataclass, replace
from pathlib import Path
from typing import Any

SCRUBBED = "[secret]"
MIN_USERNAME = 6
CLEAN_MAX = 200_000          # strings remembered as clean; past that the memo starts over

# A parameter name can be encoded, empty or unfamiliar. Match the boundary,
# not a list of secret names. Word-based URL removal would leave a quoted tail.
_QUOTED_QUERY = re.compile(
    r"""(?:[?&#;]|%(?:25){0,2}(?:3f|23|26|3b))[^\s?&#;=]*?\s*(?:=|%(?:25){0,2}3d)\s*"""
    r"""(?:\\?["'‘’“”«»\x60]|%(?:25){0,2}(?:22|27|60|e2%80%9[89cd])|&(?:quot|apos|#\w+);)""",
    re.I,
)


def before_quoted_query(text: str) -> str:
    """Keep the useful prefix of a note before removing URLs.

    Quoted values can span words and have mismatched or missing end quotes.
    Discard the ambiguous suffix instead of guessing where a credential ends.
    """
    match = _QUOTED_QUERY.search(text)
    return text[:match.start()] if match else text


class _Keep:
    """A rule: the value is structure, left as it is."""

    def __repr__(self) -> str:
        return "KEEP"


KEEP = _Keep()
# A rule is KEEP, None (scrub everything beneath), a dict (per key or dataclass field: its rule; a key not named: None)
# or a one-element list (each item of a list or tuple by that rule).
STEP_RULE = {"n": KEEP, "tool": KEEP, "ok": KEEP, "seconds": KEEP, "at": KEEP, "call_id": KEEP}
MESSAGE_RULE = {"role": KEEP, "tool_call_id": KEEP, "type": KEEP,
                "content": [{"type": KEEP}],                        # the parts of a list content: their type
                "tool_calls": [{"id": KEEP, "type": KEEP, "function": {"name": KEEP}}]}
MESSAGES_RULE = [MESSAGE_RULE]
RECORD_RULE = {"id": KEEP, "status": KEEP, "pause_reason": KEEP, "approvals": KEEP, "slot": KEEP, "tor": KEEP,
               "routes": KEEP, "desktop": KEEP,
               "files": KEEP, "created": KEEP, "updated": KEEP,
               "steps": [STEP_RULE], "messages": MESSAGES_RULE}
# trace.event: its explicit structural fields, at its top level only (a nested value is scrubbed)
TRACE_KEYS = frozenset({"name", "n", "ok", "seconds", "status", "pause_reason", "was", "now", "steps", "files",
                        "stalled", "outcome", "max_tokens", "retry_max_tokens"})


def _top(skip: Any) -> Any:
    """A rule that keeps the values of these keys at the top level only."""
    return {k: KEEP for k in skip} if skip else None


def distinctive(username: str) -> bool:
    """A user name worth scrubbing: at least MIN_USERNAME characters with one that is not a letter (an @, a digit, a
    dot, an underscore: an e-mail address, `jdoe_42`). A plain word would blot out ordinary text and structure."""
    return len(username) >= MIN_USERNAME and any(not c.isalpha() for c in username)


def _hex(n: int, width: int = 2) -> str:
    """A hex number as a pattern that takes either case of its letters."""
    return "".join(f"[{c.lower()}{c.upper()}]" if c.isalpha() else c for c in f"{n:0{width}X}")


def _pct(byte: int) -> str:
    """One byte percent-encoded, encoded again any number of times (%XX, %25XX, %2525XX)."""
    return "%(?:25)*" + _hex(byte)


def _lit(c: str) -> str:
    """A structural character of an encoding (&, #, ;, \\) as itself or percent-encoded."""
    return "(?:" + re.escape(c) + "|" + _pct(ord(c)) + ")"


_AMP, _HASH, _SEMI, _BSL = _lit("&"), _lit("#"), _lit(";"), _lit("\\")
_NAMED = {cp: [name] for cp, name in html.entities.codepoint2name.items()}
_NAMED.setdefault(ord("'"), []).append("apos")


def char_pattern(c: str) -> str:
    """Every way one character of a secret can appear: itself, percent-encoded (each UTF-8 byte; any depth), + for a
    space, an HTML character reference (decimal, hex, named), a JSON escape, a Python repr's escaped quote."""
    cp = ord(c)
    # the longest forms first: where two match at one place (an encoded "&" and the start of "&#38;"), the whole
    # form is taken; the regex engine still backtracks to a shorter one when the rest of the secret needs it
    alts = [_AMP + _HASH + "0*" + str(cp) + _SEMI, _AMP + _HASH + "[xX]0*" + _hex(cp, 1) + _SEMI]
    alts += [_AMP + re.escape(name) + _SEMI for name in _NAMED.get(cp, ())]
    if cp < 0x10000:
        alts.append(_BSL + "u" + _hex(cp, 4))
    else:
        hi, lo = 0xD800 + ((cp - 0x10000) >> 10), 0xDC00 + ((cp - 0x10000) & 0x3FF)
        alts.append(_BSL + "u" + _hex(hi, 4) + _BSL + "u" + _hex(lo, 4))
    if c in "\"\\/'":                     # a JSON escape; a Python repr's escaped apostrophe
        alts.append(_BSL + re.escape(c))
    alts.append("".join(_pct(b) for b in c.encode("utf-8")))
    if c == " ":
        alts.append(r"\+")
    alts.append(re.escape(c))
    return "(?:" + "|".join(alts) + ")"


def secret_pattern(value: str) -> str:
    """One secret as a pattern that matches it in any mixture of the encodings of `char_pattern`, character by
    character: linear in the secret's length."""
    return "".join(char_pattern(c) for c in value)


class Secrets:
    """The secrets one task used. `repr` never shows them."""

    def __init__(self) -> None:
        self._exact: set[str] = set()        # passwords and seeds, as given
        self._fold: set[str] = set()         # distinctive user names (any case)
        self._digits: set[str] = set()       # one-time codes (whole numbers)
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
                self._fold.add(value)
            elif kind == "code" and value.isdigit():
                self._digits.add(value)
            elif kind == "seed":
                compact = re.sub(r"[\s=]", "", value)
                self._exact |= {v for v in {value, compact, compact.upper(), compact.lower()} if v}
            else:
                self._exact.add(value)
            if (len(self._exact), len(self._fold), len(self._digits)) != before:
                self.generation += 1
                self._rx = None
                self._clean = set()

    def values(self) -> tuple[str, ...]:
        """The passwords, seeds and codes as given (never the user name): what the request guard looks for."""
        with self._lock:
            return tuple(self._exact | self._digits)

    def _pattern(self) -> re.Pattern | None:
        with self._lock:
            if self._rx is None and self:
                alts = [secret_pattern(s) for s in sorted(self._exact, key=len, reverse=True)]
                alts += [r"(?<!\w)(?i:" + secret_pattern(s) + r")(?!\w)" for s in sorted(self._fold, key=len, reverse=True)]
                alts += [r"(?<!\d)" + secret_pattern(s) + r"(?!\d)" for s in sorted(self._digits, key=len, reverse=True)]
                self._rx = re.compile("|".join(alts))
            return self._rx

    def _snapshot(self) -> tuple[re.Pattern | None, set[str], int]:
        """The pattern, the clean set and the generation, taken together under the lock."""
        with self._lock:
            return self._pattern(), self._clean, self.generation

    def scrub(self, text: Any) -> Any:
        """The text with every secret replaced by SCRUBBED (anything but a str is returned as it is). A string
        already found clean at this generation is not scanned again. The result is remembered as clean only in the
        clean set of the generation the scan used, and only while it is still the current one."""
        if not isinstance(text, str) or not text:
            return text
        rx, clean, gen = self._snapshot()
        if rx is None or text in clean:
            return text
        self.scans += 1
        out = rx.sub(SCRUBBED, text)
        with self._lock:
            if self.generation == gen and clean is self._clean:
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

    def _walk(self, obj: Any, inplace: bool, rule: Any = None) -> Any:
        """Free-text values scrubbed, by `rule` (KEEP: left alone; None: everything beneath; a dict: per key or
        field; a one-element list: per item). Keys are never changed. In place for dicts, lists and (mutable)
        dataclasses when `inplace`; otherwise copy-on-write: the same object when nothing changed."""
        if rule is KEEP:
            return obj
        if isinstance(obj, str):
            if obj.startswith("data:image/"):          # an image sent to the vision role: not text
                return obj
            return self.scrub(obj)
        sub = rule if isinstance(rule, dict) else {}
        item = rule[0] if isinstance(rule, list) and rule else None
        if isinstance(obj, dict):
            out = obj
            for k, v in obj.items():
                nv = self._walk(v, inplace, sub.get(k) if isinstance(k, str) else None)
                if nv is not v:
                    if out is obj and not inplace:
                        out = dict(obj)
                    out[k] = nv
            return out
        if isinstance(obj, list):
            out = obj
            for i, v in enumerate(obj):
                nv = self._walk(v, inplace, item)
                if nv is not v:
                    if out is obj and not inplace:
                        out = list(obj)
                    out[i] = nv
            return out
        if isinstance(obj, tuple):
            new = tuple(self._walk(v, inplace, item) for v in obj)
            return obj if all(a is b for a, b in zip(new, obj)) else new
        if is_dataclass(obj) and not isinstance(obj, type):
            changes: dict[str, Any] = {}
            for f in dc_fields(obj):
                v = getattr(obj, f.name, None)
                nv = self._walk(v, inplace, sub.get(f.name))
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

    def scrub_obj(self, obj: Any, skip: Any = frozenset()) -> Any:
        """Every free-text value inside dicts, lists, tuples and dataclasses scrubbed IN PLACE (whoever holds them
        sees the scrubbed values), at any depth and under any key; never a key. `skip`: keys whose values are kept,
        at the top level only. Returns the object (a new one for a str or a tuple)."""
        return self._walk(obj, True, _top(skip)) if self else obj

    def scrubbed(self, obj: Any, skip: Any = frozenset()) -> Any:
        """Like scrub_obj, but never changes `obj`: a copy of the parts that changed (the same object when none)."""
        return self._walk(obj, False, _top(skip)) if self else obj

    def scrub_messages(self, messages: list, inplace: bool = False) -> list:
        """A model transcript (MESSAGE_RULE): everything but a message's role, tool_call_id and type, a content
        part's type, and a tool call's id, type and function name."""
        return self._walk(messages, inplace, MESSAGES_RULE) if self else messages

    def scrub_record(self, rec: Any) -> Any:
        """A TaskRecord, in place (RECORD_RULE): everything (objective, plan, step arguments and summaries,
        failures, the pending approval, the report, hints, hand-offs, messages, every state value) but its own
        scalar fields (id, status, pause reason, approval mode, slot, Tor choice, files, times), a step's number,
        tool, call id and timing, and the structure of its messages."""
        return self._walk(rec, True, RECORD_RULE) if self else rec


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
