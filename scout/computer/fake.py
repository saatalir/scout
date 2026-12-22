"""V2 C2 — the fake backend: an in-memory screen, element table and event log, for the tests of C2 to C10. It never
touches a real screen, pointer or keyboard.

Ported from Freefall's `clients/core/src/fakes.rs` (https://github.com/walidboulanouar/freefall, MIT licence; see
LICENSES/freefall-MIT.txt), redesigned for Scout.

It can be scripted to:
- fail (`fail("post")`), time out (`time_out("act")`) or raise (`raise_in("capture")`) on the next calls of one
  operation;
- stop a post part way (`fail_after(n)`): n events go out, then it lets go itself and answers an error, as a real
  backend whose input is cut short must; or be interrupted part way (`raise_after(n, exc)`): n events go out and
  stay down, then `exc` (a KeyboardInterrupt, say) is raised;
- change an element between reading the table and acting (`change(id, when="after-read" | "before-act", …)`);
- report a password field (`Element(…, password=True)` or `change(id, password=True)`);
- change the screen once an operation went through (`then("post", fn)`: a scroll that brings a password field under
  the point, an open that loads a checkout; `fn(fake)` edits `table` with `put`, `drop`, `focus`);
- be a disposable desktop (`disposable=True`, the VM container) or a person's own (the default).

Everything it was asked is in `calls`; everything posted in `posted` (release events included); every element action
in `acted`; every open in `opened` (`(what, target)`: "url", "app" or "folder"); every release-all in `released`.
"""

from __future__ import annotations

import dataclasses
import struct
import zlib
from typing import Any

from . import events as ev
from .backend import Backend, Element, Frame, Result

OPERATIONS = ("capture", "elements", "post", "act", "open", "held", "release_all")


def blank_png(width: int, height: int) -> bytes:
    """A white RGB PNG of this size (stdlib only)."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    row = b"\x00" + b"\xff" * (3 * width)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(row * height, 9)) + chunk(b"IEND", b""))


def _count(n: Any) -> int:
    if isinstance(n, bool) or not isinstance(n, int) or n < 0:
        raise ValueError(f"a count for the fake's script is a whole number ≥ 0, got {n!r}")
    return n


class FakeBackend(Backend):
    name = "fake"

    def __init__(self, width: int = 1280, height: int = 800, *, elements: list[Element] | None = None,
                 region: tuple[float, float, float, float] | None = None, scale: float = 1.0,
                 platform: str = "linux", disposable: bool = False):
        self.platform = platform
        self.disposable = disposable
        self.frame = Frame(blank_png(width, height), width, height, region, scale)
        self.table: dict[int, Element] = {e.id: e for e in elements or []}
        self.calls: list[str] = []
        self.posted: list[ev.Event] = []
        self.acted: list[tuple[str, int, str | None]] = []
        self.opened: list[tuple[str, str]] = []
        self.released: list[list[str]] = []
        self.state = ev.Held()
        self._script: dict[str, list[tuple[str, Any]]] = {op: [] for op in OPERATIONS}
        self._changes: list[tuple[str, int, dict]] = []
        self._shows: list[Frame] = []
        self._then: list[tuple[str, int, Any]] = []

    def show(self, *frames: Frame) -> "FakeBackend":
        """The next captures return these frames in order (C5's tests); the last one then stays on screen."""
        self._shows.extend(frames)
        return self

    # -- the screen changing
    def then(self, op: str, fn: Any, *, after: int = 0) -> "FakeBackend":
        """Once the next call of `op` (after `after` more of them) went through, call `fn(self)`."""
        if op not in OPERATIONS:
            raise ValueError(f"unknown operation {op!r}; the fake scripts {', '.join(OPERATIONS)}")
        self._then.append((op, _count(after), fn))
        return self

    def put(self, *elements: Element) -> "FakeBackend":
        """Elements appear (or replace those with their ids)."""
        self.table.update({e.id: e for e in elements})
        return self

    def drop(self, *ids: int) -> "FakeBackend":
        for i in ids:
            self.table.pop(i, None)
        return self

    def focus(self, element_id: int | None) -> "FakeBackend":
        """Focus moves to `element_id` (None: nothing reports focus)."""
        for i, e in self.table.items():
            self.table[i] = dataclasses.replace(e, focused=(i == element_id))
        return self

    def _after(self, op: str, result: Result) -> Result:
        keep, due = [], []
        for o, n, fn in self._then:
            if o != op:
                keep.append((o, n, fn))
            elif n:
                keep.append((o, n - 1, fn))
            else:
                due.append(fn)
        self._then = keep
        for fn in due:
            fn(self)
        return result

    def capture(self, timeout: float = 10.0) -> Result:
        return self._after("capture", super().capture(timeout))

    def elements(self, timeout: float = 10.0) -> Result:
        return self._after("elements", super().elements(timeout))

    def post(self, events: list[ev.Event], timeout: float = 10.0) -> Result:
        return self._after("post", super().post(events, timeout))

    def act(self, element: Element, action: str, text: str | None = None, timeout: float = 10.0) -> Result:
        return self._after("act", super().act(element, action, text, timeout))

    def open(self, target: str, what: str = "app", timeout: float = 10.0) -> Result:
        return self._after("open", super().open(target, what, timeout))

    # -- scripting
    def _queue(self, op: str, what: str, arg: Any, times: int, after: int) -> "FakeBackend":
        if op not in OPERATIONS:
            raise ValueError(f"unknown operation {op!r}; the fake scripts {', '.join(OPERATIONS)}")
        _count(times), _count(after)
        self._script[op].extend([("pass", None)] * after + [(what, arg)] * times)
        return self

    def fail(self, op: str, error: str = "the fake was told to fail", *, times: int = 1,
             after: int = 0) -> "FakeBackend":
        """The next `times` calls of `op` fail, once `after` calls have gone through."""
        return self._queue(op, "fail", error, times, after)

    def time_out(self, op: str, *, times: int = 1, after: int = 0) -> "FakeBackend":
        return self._queue(op, "timeout", None, times, after)

    def raise_in(self, op: str, exc: BaseException | None = None, *, times: int = 1,
                 after: int = 0) -> "FakeBackend":
        return self._queue(op, "raise", exc or RuntimeError("the fake raised"), times, after)

    def fail_after(self, n: int, *, after: int = 0) -> "FakeBackend":
        """A post (the next one once `after` posts have gone through) sends `n` events, then lets go and fails."""
        return self._queue("post", "cut", _count(n), 1, after)

    def raise_after(self, n: int, exc: BaseException, *, after: int = 0) -> "FakeBackend":
        """A post sends `n` events (they stay down), then raises `exc`: an interrupt part way through a post."""
        return self._queue("post", "interrupt", (_count(n), exc), 1, after)

    def change(self, element_id: int, *, when: str = "after-read", **fields: Any) -> "FakeBackend":
        """Change element `element_id` right after the next table read, or just before the next action on it."""
        if when not in ("after-read", "before-act"):
            raise ValueError("when is 'after-read' or 'before-act'")
        self._changes.append((when, element_id, fields))
        return self

    def _apply_changes(self, when: str, element_id: int | None = None) -> None:
        keep = []
        for w, i, fields in self._changes:
            if w == when and (element_id is None or element_id == i) and i in self.table:
                self.table[i] = dataclasses.replace(self.table[i], **fields)
            else:
                keep.append((w, i, fields))
        self._changes = keep

    def _scripted(self, op: str, timeout: float) -> Result | int | None:
        self.calls.append(op)
        if not self._script[op]:
            return None
        what, arg = self._script[op].pop(0)
        if what == "pass":
            return None
        if what == "raise":
            raise arg
        if what == "timeout":
            return Result.timed_out(f"fake {op}", timeout)
        if what in ("cut", "interrupt"):
            return (what, arg)
        return Result.fail(f"fake {op}: {arg}")

    # -- the backend
    def _capture(self, timeout: float) -> Frame | Result:
        scripted = self._scripted("capture", timeout)
        if scripted is None and self._shows:
            self.frame = self._shows.pop(0)
        return self.frame if scripted is None else scripted

    def _elements(self, timeout: float) -> list[Element] | Result:
        scripted = self._scripted("elements", timeout)
        if scripted is not None:
            return scripted
        now = [dataclasses.replace(e) for e in self.table.values()]
        self._apply_changes("after-read")
        return now

    def _post(self, events: list[ev.Event], timeout: float) -> Result | None:
        scripted = self._scripted("post", timeout)
        if isinstance(scripted, Result):
            return scripted
        how, arg = scripted if isinstance(scripted, tuple) else (None, None)
        cut = arg[0] if how == "interrupt" else arg
        for e in events[:cut] if cut is not None else events:
            self.posted.append(e)
            self.state.apply(e)
        if how == "interrupt":
            raise arg[1]
        if cut is not None and cut < len(events):
            self._let_go_self()
            return Result.fail("fake post: input cut short part way")
        return None

    def _act(self, element: Element, action: str, text: str | None, timeout: float) -> Result:
        scripted = self._scripted("act", timeout)
        if scripted is not None:
            return scripted
        self._apply_changes("before-act", element.id)
        now = self.table.get(element.id)
        if now is None:
            return Result.fail(f"element #{element.id} is gone", "gone")
        if not element.same(now):
            return Result.fail("the element changed", "changed")
        if action == "type" and now.password:
            return Result.fail("the fake refuses typing into a password field", "refused")
        if action in ("press", "type") and not now.enabled:
            return Result.fail(f"element #{element.id} is disabled", "refused")
        self.acted.append((action, element.id, text))
        if action == "focus" or action == "type":
            for i, e in self.table.items():
                self.table[i] = dataclasses.replace(e, focused=(i == element.id))
        if action == "type" and text is not None:
            self.table[element.id] = dataclasses.replace(self.table[element.id],
                                                         value=(self.table[element.id].value or "") + text)
        return Result(f"ax-{action}")

    def _open(self, target: str, what: str, timeout: float) -> Result | None:
        scripted = self._scripted("open", timeout)
        if scripted is not None:
            return scripted
        self.opened.append((what, target))
        return None

    def _held(self, timeout: float) -> list[str] | Result:
        scripted = self._scripted("held", timeout)
        return self.state.names() if scripted is None else scripted

    def _release_all(self, timeout: float) -> list[str] | Result:
        scripted = self._scripted("release_all", timeout)
        return self._let_go_self() if scripted is None else scripted

    def _let_go_self(self) -> list[str]:
        names = self.state.names()
        self.posted.extend(self.state.release_events())
        self.state.clear()
        self.released.append(names)
        return names
