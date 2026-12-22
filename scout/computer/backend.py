"""V2 C2 — the backend seam and the executor.

Ported from Freefall's `clients/core/src/backend.rs` and the session's release rules
(https://github.com/walidboulanouar/freefall, MIT licence; see LICENSES/freefall-MIT.txt), redesigned for Scout.

**The seam.** `Backend` is the one interface a desktop implements: the VM container (C4), a local X11 session
(C11), macOS (C12), Wayland (C13) are each one class; the fake (`scout/computer/fake.py`) is one for tests. Its
public methods (capture a frame, list elements, post events, act on an element, open, held keys and buttons, release
all) take a timeout and return a `Result`; they never raise past the seam. A backend implements the `_`-prefixed
methods, and the base class turns anything they raise or return wrongly into a `Result` with the error.

- `Element`: id, role, name, value, enabled, rectangle (screenshot pixels), password flag, focused. A password
  field's value is never read: `Element` drops it, whatever the backend passed.
- `act` re-checks, at the moment of acting, that the element is still the one the table showed (`Element.same`);
  a backend answers code `changed` when it is not.

**The executor** runs a turn's commands against a backend: it plans each command (`scout/computer/events.py`),
posts the events, waits, acts on elements, opens, and tracks what it holds (`Held`). On any error, timeout or stop,
and at the end of every turn, whatever it holds is let go: nothing stays held between turns. Refusals in code, at
the moment of use:

- `type` (or `type #N`) into a field the backend reports as a password field is refused, whatever the line says;
  for a plain `type` the focused element is checked, and when the elements cannot be read the typing is refused
  (fail closed). Only `sign_in` reaches password fields (C3 adds the rule layer).
- Acting on an element that changed since the table was read: "the element changed; read the table again".

**Dry run** (`dry_run`): prints the planned events and posts nothing; it never touches a backend.

Nothing here weakens a gate: the approval gate (C3) decides before a turn reaches the executor.
"""

from __future__ import annotations

import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from . import commands as c
from . import events as ev

OP_TIMEOUT = 10.0             # seconds for one backend call
TURN_TIMEOUT = 60.0           # seconds for a whole turn (the waits included)
RELEASE_TIMEOUT = 5.0         # seconds for letting go; its own budget, never the turn's (which may be spent)

CODES = ("failed", "timeout", "changed", "gone", "unsupported", "refused")
STATUSES = ("done", "no-input", "refused", "failed", "timeout", "stopped", "skipped", "planned")
CHANGED = "the element changed; read the table again"


# ------------------------------------------------------------------------------------------------ plain data
@dataclass(frozen=True)
class Result:
    """What a backend call returns: a value, or an error with its code (one of CODES)."""
    value: Any = None
    error: str | None = None
    code: str = ""

    @property
    def ok(self) -> bool:
        return self.error is None

    @classmethod
    def fail(cls, error: str, code: str = "failed") -> "Result":
        return cls(error=error, code=code if code in CODES else "failed")

    @classmethod
    def timed_out(cls, what: str, timeout: float) -> "Result":
        return cls(error=f"{what} timed out after {timeout:g} s", code="timeout")


@dataclass(frozen=True)
class Frame:
    """A screenshot (PNG bytes, its size in pixels) and how its pixels map to the backend's event coordinates."""
    png: bytes = field(repr=False)
    width: int
    height: int
    region: tuple[float, float, float, float] | None = None     # None: the whole screen at the screenshot's size
    scale: float = 1.0

    @property
    def mapping(self) -> ev.Mapping:
        region = self.region or (0.0, 0.0, float(self.width), float(self.height))
        return ev.Mapping(self.width, self.height, region, self.scale)


@dataclass(frozen=True)
class Element:
    """One entry of the element table. `rect` is (x, y, w, h) in screenshot pixels."""
    id: int
    role: str
    name: str = ""
    value: str | None = field(default=None, repr=False)
    enabled: bool = True
    rect: tuple[float, float, float, float] = (0, 0, 0, 0)
    password: bool = False
    focused: bool = False

    def __post_init__(self) -> None:
        if self.password and self.value is not None:
            object.__setattr__(self, "value", None)              # a password field's value is never kept

    def same(self, other: "Element | None") -> bool:
        """Still the element the table showed: same id, role, name, rectangle, enabled and password flag (its value
        may change: typing changes it)."""
        return other is not None and (self.id, self.role, self.name, tuple(self.rect), self.enabled,
                                      self.password) == (other.id, other.role, other.name, tuple(other.rect),
                                                         other.enabled, other.password)

    def describe(self) -> str:
        return f"#{self.id} {self.role} {c.quote(self.name[:80])}" + (" (password)" if self.password else "")


def table(elements: Iterable[Element]) -> dict[int, Element]:
    """The element table as the parser takes it (id → element)."""
    return {e.id: e for e in elements}


# --------------------------------------------------------------------------------------------------- the seam
class Backend(ABC):
    """One desktop. Implement the `_` methods; callers use the public ones, which never raise."""
    name: str = "backend"
    platform: str = "linux"               # a name in scout.computer.keys.PLATFORMS: how keys are named there

    # -- what a backend implements: each gets the timeout it must honour; each may raise, or return a Result with
    #    the error (its code one of CODES), and the seam turns either into the caller's Result
    @abstractmethod
    def _capture(self, timeout: float) -> Frame: ...

    @abstractmethod
    def _elements(self, timeout: float) -> list[Element]: ...

    @abstractmethod
    def _post(self, events: list[ev.Event], timeout: float) -> None: ...

    @abstractmethod
    def _act(self, element: Element, action: str, text: str | None, timeout: float) -> Result: ...

    @abstractmethod
    def _open(self, target: str, timeout: float) -> None: ...

    @abstractmethod
    def _held(self, timeout: float) -> list[str]: ...

    @abstractmethod
    def _release_all(self, timeout: float) -> list[str]: ...

    # -- the seam
    def _call(self, what: str, timeout: float, fn: Callable[[], Any], check: Callable[[Any], bool]) -> Result:
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not timeout > 0:
            return Result.fail(f"{self.name}: {what} needs a positive timeout, got {timeout!r}")
        try:
            got = fn()
        except TimeoutError as e:
            return Result.fail(f"{self.name}: {what} timed out after {timeout:g} s ({e})", "timeout")
        except Exception as e:          # noqa: BLE001: the seam never lets an error through
            return Result.fail(f"{self.name}: {what} failed: {type(e).__name__}: {e}")
        if isinstance(got, Result):
            return got if got.ok or got.code in CODES else Result.fail(got.error or "failed")
        if not check(got):
            return Result.fail(f"{self.name}: {what} returned {type(got).__name__}, not what the seam expects")
        return Result(got)

    def capture(self, timeout: float = OP_TIMEOUT) -> Result:
        return self._call("capture", timeout, lambda: self._capture(timeout), lambda v: isinstance(v, Frame))

    def elements(self, timeout: float = OP_TIMEOUT) -> Result:
        return self._call("element table", timeout, lambda: self._elements(timeout),
                          lambda v: isinstance(v, list) and all(isinstance(e, Element) for e in v))

    def post(self, events: list[ev.Event], timeout: float = OP_TIMEOUT) -> Result:
        bad = [e for e in events if not isinstance(e, ev.Event) or not e.posts_input]
        if bad:
            return Result.fail(f"{self.name}: post takes input events only, not {bad[0]!r}", "refused")
        return self._call("post", timeout, lambda: self._post(list(events), timeout), lambda v: v is None)

    def act(self, element: Element, action: str, text: str | None = None, timeout: float = OP_TIMEOUT) -> Result:
        if action not in ev.ELEMENT_ACTIONS:
            return Result.fail(f"{self.name}: unknown element action {action!r}", "refused")
        if not isinstance(element, Element):
            return Result.fail(f"{self.name}: act needs an Element", "refused")
        if action == "type" and element.password:
            return Result.fail("typing into a password field is refused", "refused")
        return self._call(f"{action} #{element.id}", timeout, lambda: self._act(element, action, text, timeout),
                          lambda v: False)

    def open(self, target: str, timeout: float = OP_TIMEOUT) -> Result:
        return self._call("open", timeout, lambda: self._open(target, timeout), lambda v: v is None)

    def held(self, timeout: float = OP_TIMEOUT) -> Result:
        return self._call("held", timeout, lambda: self._held(timeout),
                          lambda v: isinstance(v, list) and all(isinstance(k, str) for k in v))

    def release_all(self, timeout: float = RELEASE_TIMEOUT) -> Result:
        return self._call("release all", timeout, lambda: self._release_all(timeout),
                          lambda v: isinstance(v, list) and all(isinstance(k, str) for k in v))


# ------------------------------------------------------------------------------------------------ the results
@dataclass
class LineResult:
    line: int
    raw: str
    status: str                                 # one of STATUSES
    detail: str = ""
    events: list[str] = field(default_factory=list)      # the planned events, described (no typed text)

    def text(self) -> str:
        return f"line {self.line} {self.status}: {self.raw}" + (f" ({self.detail})" if self.detail else "")


@dataclass
class TurnResult:
    lines: list[LineResult]
    released: list[str] = field(default_factory=list)    # what was let go at the end
    release_error: str | None = None                     # letting go failed: keys or buttons may still be down

    @property
    def ok(self) -> bool:
        return all(r.status in ("done", "no-input", "planned") for r in self.lines) and not self.release_error

    @property
    def stopped(self) -> bool:
        return any(r.status == "stopped" for r in self.lines)


# ------------------------------------------------------------------------------------------------------- dry run
def _shown(cmd: c.Command) -> str:
    """The line for a dry run's output; typed text only by its length."""
    if isinstance(cmd, c.Type):
        return f"type ({len(cmd.typed)} chars)"
    if isinstance(cmd, c.ElementType):
        return f"type #{cmd.element_id} ({len(cmd.typed)} chars)"
    return cmd.text()


def dry_run(commands: Iterable[c.Command], mapping: ev.Mapping | None,
            write: Callable[[str], Any] | None = print) -> TurnResult:
    """The planned events of each command, written out; nothing is posted and no backend is touched."""
    lines: list[LineResult] = []
    for cmd in commands:
        try:
            planned = ev.plan(cmd, mapping)
        except ev.PlanError as e:
            lines.append(LineResult(cmd.line, cmd.raw, "failed", str(e)))
        else:
            lines.append(LineResult(cmd.line, cmd.raw, "planned", "", [e.describe() for e in planned]))
        if write is not None:
            r = lines[-1]
            write(f"line {r.line}: {_shown(cmd)} → " + (r.detail if r.status == "failed" else
                                                       "; ".join(r.events) or "no input"))
    return TurnResult(lines)


# ------------------------------------------------------------------------------------------------- the executor
class _Abort(Exception):
    def __init__(self, status: str, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


class Executor:
    """Runs commands against a backend; always lets go of what it holds.

    `stop`: an event another thread sets to end the turn (C10); `on_denial(gate, refused)`: told when a refusal in
    code is a safety gate's (Q8 hints; the gate names are `scout.hints.GATES` keys); `sleep` and `clock` are
    replaceable for tests."""

    def __init__(self, backend: Backend, *, op_timeout: float = OP_TIMEOUT, turn_timeout: float = TURN_TIMEOUT,
                 stop: threading.Event | None = None, on_denial: Callable[[str, str], None] | None = None,
                 sleep: Callable[[float], Any] | None = None, clock: Callable[[], float] = time.monotonic):
        self.backend = backend
        self.op_timeout, self.turn_timeout = op_timeout, turn_timeout
        self.stop = stop or threading.Event()
        self.on_denial = on_denial
        self.clock = clock
        self._sleep = sleep
        self.held = ev.Held()

    # -- time
    def _remaining(self) -> float:
        return self._deadline - self.clock()

    def _budget(self, what: str) -> float:
        if self.stop.is_set():
            raise _Abort("stopped", "the run was stopped")
        left = self._remaining()
        if left <= 0:
            raise _Abort("timeout", f"the turn's {self.turn_timeout:g} s ran out before {what}")
        return min(self.op_timeout, left)

    def _wait(self, ms: int) -> None:
        if self.stop.is_set():
            raise _Abort("stopped", "the run was stopped")
        seconds = ms / 1000
        if seconds > self._remaining():
            raise _Abort("timeout", f"a wait of {ms} ms is longer than what is left of the turn's "
                                    f"{self.turn_timeout:g} s")
        if self._sleep is not None:
            self._sleep(seconds)
            if self.stop.is_set():
                raise _Abort("stopped", "the run was stopped")
        elif self.stop.wait(seconds):
            raise _Abort("stopped", "the run was stopped during a wait")

    # -- one backend call
    def _check(self, r: Result) -> Result:
        if not r.ok:
            status = {"timeout": "timeout", "changed": "refused", "gone": "refused", "refused": "refused"}
            raise _Abort(status.get(r.code, "failed"), CHANGED if r.code == "changed" else r.error or "failed")
        return r

    def _post(self, events: list[ev.Event]) -> None:
        if not events:
            return
        r = self.backend.post(events, self._budget("posting input"))
        if not r.ok:
            self.held.assume_down(events)
            self._check(r)
        for e in events:
            self.held.apply(e)

    def _refuse(self, detail: str, gate: str | None = None, refused: str = "") -> None:
        if gate and self.on_denial is not None:
            try:
                self.on_denial(gate, refused)
            except Exception:           # noqa: BLE001: a hint that cannot be recorded never unblocks anything
                pass
        raise _Abort("refused", detail)

    def _current(self) -> list[Element]:
        r = self.backend.elements(self._budget("reading the element table"))
        if not r.ok:
            raise _Abort("timeout" if r.code == "timeout" else "refused",
                         f"the element table could not be read, so the field cannot be checked: {r.error}")
        return r.value

    def _type_check(self, cmd: c.Command) -> None:
        """Before plain typing: the focused field must not be a password field (fail closed)."""
        focused = [e for e in self._current() if e.focused]
        if any(e.password for e in focused):
            self._refuse("typing into a password field is refused (only sign_in fills one, from the vault)",
                         "password", f"{cmd.verb} into the focused password field")

    def _element_act(self, e: ev.ElementAct) -> None:
        shown = e.element
        if not isinstance(shown, Element):
            raise _Abort("refused", f"element #{e.element_id} has no table entry; read the table again")
        now = next((x for x in self._current() if x.id == e.element_id), None)
        if now is None:
            raise _Abort("refused", f"element #{e.element_id} is gone; read the table again")
        if not shown.same(now):
            raise _Abort("refused", CHANGED)
        if e.action == "type" and (shown.password or now.password):
            self._refuse("typing into a password field is refused (only sign_in fills one, from the vault)",
                         "password", f"type #{e.element_id} into a password field")
        if e.action in ("press", "type") and not now.enabled:
            raise _Abort("refused", f"element #{e.element_id} is disabled")
        self._check(self.backend.act(shown, e.action, e.text, self._budget(f"acting on #{e.element_id}")))

    def _run_one(self, cmd: c.Command, events: list[ev.Event]) -> None:
        if isinstance(cmd, c.Type):
            self._type_check(cmd)
        batch: list[ev.Event] = []
        for e in events:
            if e.posts_input:
                batch.append(e)
                continue
            self._post(batch)
            batch = []
            if isinstance(e, ev.Wait):
                self._wait(e.ms)
            elif isinstance(e, ev.ElementAct):
                self._element_act(e)
            elif isinstance(e, ev.Open):
                self._check(self.backend.open(e.target, self._budget("opening")))
            elif isinstance(e, ev.ReleaseAll):
                _, error = self._let_go(back=False)
                if error:
                    raise _Abort("failed", f"release all did not go through: {error}")
        self._post(batch)

    # -- letting go
    def _let_go(self, *, back: bool = True) -> tuple[list[str], str | None]:
        """Let go of everything: a held button first back where it went down (`back`), then the backend's release
        all; if that fails, the release events themselves. Returns (what was let go, an error if any)."""
        names = self.held.names()
        errors: list[str] = []
        if back and self.held.buttons and self.held.pressed_at and self._backend_holds_a_button():
            r = self.backend.post([ev.MouseMove(*self.held.pressed_at)], RELEASE_TIMEOUT)
            if not r.ok:
                errors.append(f"moving back before the release: {r.error}")
        r = self.backend.release_all(RELEASE_TIMEOUT)
        if r.ok:
            names = list(dict.fromkeys(names + list(r.value)))
        else:
            errors.append(f"release all: {r.error}")
            ups = self.held.release_events()
            if ups:
                r2 = self.backend.post(ups, RELEASE_TIMEOUT)
                if not r2.ok:
                    errors.append(f"posting the releases: {r2.error}")
                else:
                    errors = []                                  # the explicit releases went out
            elif not names:
                errors = []                                      # nothing known to be held
        self.held.clear()
        return names, ("; ".join(errors) if errors else None)

    def _backend_holds_a_button(self) -> bool:
        """True unless the backend says no button is down (a backend cut short may have let go already)."""
        r = self.backend.held(RELEASE_TIMEOUT)
        return not r.ok or any(name.startswith("mouse_") for name in r.value)

    def _needs_let_go(self) -> bool:
        if not self.held.empty:
            return True
        r = self.backend.held(RELEASE_TIMEOUT)
        return not r.ok or bool(r.value)

    # -- a turn
    def run(self, commands: Iterable[c.Command], mapping: ev.Mapping | None, *, dry: bool = False,
            write: Callable[[str], Any] | None = None) -> TurnResult:
        """Run commands (a turn's `Turn.runnable`) on the screenshot they were written for (`mapping`)."""
        commands = list(commands)
        if dry:
            return dry_run(commands, mapping, write)
        self._deadline = self.clock() + self.turn_timeout
        results: list[LineResult] = []
        failed = False
        try:
            for i, cmd in enumerate(commands):
                try:
                    if self.stop.is_set():
                        raise _Abort("stopped", "the run was stopped")
                    events = ev.plan(cmd, mapping)
                    self._run_one(cmd, events)
                except ev.PlanError as e:
                    results.append(LineResult(cmd.line, cmd.raw, "failed", str(e)))
                except _Abort as a:
                    results.append(LineResult(cmd.line, cmd.raw, a.status, a.detail))
                except Exception as e:          # noqa: BLE001: an error here still lets go (finally) and reports
                    results.append(LineResult(cmd.line, cmd.raw, "failed", f"{type(e).__name__}: {e}"))
                else:
                    results.append(LineResult(cmd.line, cmd.raw, "done" if events else "no-input", "",
                                              [x.describe() for x in events]))
                    continue
                failed = True
                for rest in commands[i + 1:]:
                    results.append(LineResult(rest.line, rest.raw, "skipped", "an earlier line did not run"))
                break
        finally:
            released, error = ([], None)
            if failed or self._needs_let_go():
                released, error = self._let_go()
        return TurnResult(results, released, error)
