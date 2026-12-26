"""V2 C2 — the backend seam and the executor.

Ported from Freefall's `clients/core/src/backend.rs` and the session's release rules
(https://github.com/walidboulanouar/freefall, MIT licence; see LICENSES/freefall-MIT.txt), redesigned for Scout.

**The seam.** `Backend` is the one interface a desktop implements: the VM container (C4), a local X11 session
(C11), macOS (C12), Wayland (C13) are each one class; the fake (`scout/computer/fake.py`) is one for tests. Its
public methods (capture a frame, list elements, post events, act on an element, open, held keys and buttons, release
all) take a timeout and return a `Result`; they never raise past the seam. A backend implements the `_`-prefixed
methods, and the base class turns anything they raise or return wrongly into a `Result` with the error: a timeout must
be finite, an ok `Result`'s value is checked like a plain return, and `post` and `open` check what they are given
(`event_problem`, `open_problem`) before a backend sees it.

- `Element`: id, role, name, value, enabled, rectangle (the backend's own full-resolution capture pixels, always:
  a frame scaled down for the model never changes them), password flag, focused. A password field's value is never
  read: `Element` drops it, whatever the backend passed.
- `disposable`: the desktop is Scout's own and is thrown away when the task ends (the VM container, C4); a person's
  own session (C11, C12) is not. The gate lets an unchecked terminal command run only on a disposable desktop.
- `act` re-checks, at the moment of acting, that the element is still the one the table showed (`Element.same`);
  a backend answers code `changed` when it is not.

**The executor** runs a turn's commands against a backend: it plans each command (`scout/computer/events.py`),
posts the events, waits, acts on elements, opens, and tracks what it holds (`Held`). On any error, timeout, stop or
interrupt, and at the end of every turn, whatever it holds is let go: nothing stays held between turns. A post cut
short by an interrupt counts what it may have pressed as held; `held` is forgotten only once letting go went through
(the backend's release all, or the release events of what the executor holds and the backend reports), so a failure
is reported (`release_error`), tried again at the end of the turn, and before the next turn runs anything. A failed
move back is reported on its own (`back_error`). Refusals in code, at the moment of use:

- `type` (or `type #N`), and every key that enters text (a character, Space, a paste chord: `keys.enters_text`,
  pressed or held), into a field the backend reports as a password field is refused, whatever the line says; for a
  plain `type` or a key the focused element is checked, typing with no focused element while a password field is on
  the screen is refused, and when the elements cannot be read the typing is refused (fail closed). Only `sign_in`
  reaches password fields (C3 is the rule layer before this one).
- Acting on an element that changed since the table was read: "the element changed; read the table again".

**Dry run** (`dry_run`): prints the planned events and posts nothing; it never touches a backend.

Nothing here weakens a gate: the approval gate (C3) decides each line just before the executor runs it (the driver,
`scout/computer/driver.py`, through `run`'s `before` hook).
"""

from __future__ import annotations

import dataclasses

import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from .. import input_guard
from . import commands as c
from . import events as ev
from . import keys as keytable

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
    """One entry of the element table. `rect` is (x, y, w, h) in the backend's own full-resolution capture pixels
    (C5 maps the model's points into them; a scaled frame only changes how the rectangles are listed)."""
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
    disposable: bool = False              # Scout's own desktop, thrown away with the task (the VM container)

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
    def _open(self, target: str, what: str, timeout: float) -> None: ...
    # `what` is one of commands.OPEN_KINDS: "url" (an http(s) link, checked again here), "app" (an app name), or
    # "folder" (a key of commands.FOLDERS, which the backend resolves to that folder on its desktop: never a path)

    @abstractmethod
    def _held(self, timeout: float) -> list[str]: ...
    # what is down, by platform-neutral names: key names (scout/computer/keys.py) and mouse_left, mouse_right …

    @abstractmethod
    def _release_all(self, timeout: float) -> list[str]: ...

    # -- the seam
    def _call(self, what: str, timeout: float, fn: Callable[[], Any], check: Callable[[Any], bool]) -> Result:
        if not ev.finite(timeout) or timeout <= 0:
            return Result.fail(f"{self.name}: {what} needs a finite positive timeout, got {timeout!r}")
        try:
            got = fn()
            if isinstance(got, Result):
                if not got.ok:
                    if got.code in CODES and isinstance(got.error, str) and got.value is None:
                        return got
                    return Result.fail(str(got.error), got.code)
                got = got.value                 # an ok Result's value is checked like a plain return
            if not check(got):
                return Result.fail(f"{self.name}: {what} returned {type(got).__name__}, not what the seam expects")
        except TimeoutError as e:
            return Result.fail(f"{self.name}: {what} timed out after {timeout:g} s ({e})", "timeout")
        except Exception as e:          # noqa: BLE001: the seam never lets an error through
            return Result.fail(f"{self.name}: {what} failed: {type(e).__name__}: {e}")
        return Result(got)

    def capture(self, timeout: float = OP_TIMEOUT) -> Result:
        return self._call("capture", timeout, lambda: self._capture(timeout), lambda v: isinstance(v, Frame))

    def elements(self, timeout: float = OP_TIMEOUT) -> Result:
        return self._call("element table", timeout, lambda: self._elements(timeout),
                          lambda v: isinstance(v, list) and all(isinstance(e, Element) for e in v))

    def post(self, events: list[ev.Event], timeout: float = OP_TIMEOUT) -> Result:
        try:
            batch = list(events) if isinstance(events, (list, tuple)) else None
            problem = "post takes a list of events" if batch is None else next(
                (p for p in map(event_problem, batch) if p), None)
        except Exception as e:          # noqa: BLE001: a malformed event is refused, never raised
            problem = f"the events cannot be read: {type(e).__name__}"
        if problem:
            return Result.fail(f"{self.name}: {problem}", "refused")
        return self._call("post", timeout, lambda: self._post(batch, timeout), lambda v: v is None)

    def act(self, element: Element, action: str, text: str | None = None, timeout: float = OP_TIMEOUT) -> Result:
        if not isinstance(action, str) or action not in ev.ELEMENT_ACTIONS:
            return Result.fail(f"{self.name}: unknown element action {action!r}", "refused")
        if not isinstance(element, Element):
            return Result.fail(f"{self.name}: act needs an Element", "refused")
        if action == "type" and element.password:
            return Result.fail("typing into a password field is refused", "refused")
        if (not isinstance(text, str)) if action == "type" else (text is not None):
            return Result.fail(f"{self.name}: {action} takes {'a text' if action == 'type' else 'no text'}",
                               "refused")
        return self._call(f"{action} #{element.id}", timeout, lambda: self._act(element, action, text, timeout),
                          lambda v: v is None or isinstance(v, str))

    def open(self, target: str, what: str = "app", timeout: float = OP_TIMEOUT) -> Result:
        problem = open_problem(target, what)
        if problem:
            return Result.fail(f"{self.name}: open refused: {problem}", "refused")
        return self._call("open", timeout, lambda: self._open(target, what, timeout), lambda v: v is None)

    def held(self, timeout: float = OP_TIMEOUT) -> Result:
        return self._call("held", timeout, lambda: self._held(timeout),
                          lambda v: isinstance(v, list) and all(isinstance(k, str) for k in v))

    def release_all(self, timeout: float = RELEASE_TIMEOUT) -> Result:
        return self._call("release all", timeout, lambda: self._release_all(timeout),
                          lambda v: isinstance(v, list) and all(isinstance(k, str) for k in v))


INPUT_EVENTS = (ev.MouseMove, ev.MouseDown, ev.MouseUp, ev.KeyDown, ev.KeyUp, ev.Text, ev.Scroll)


def event_problem(e: Any) -> str | None:
    """Why `post` refuses an event, or None: an input event of one of the known classes (`INPUT_EVENTS`, by its
    exact class: a bare `Event` or a subclass is refused) whose fields are what they must be."""
    if type(e) not in INPUT_EVENTS or not e.posts_input:
        return f"post takes input events only ({', '.join(t.__name__ for t in INPUT_EVENTS)}), not {type(e).__name__}"
    if isinstance(e, ev.MouseMove) and not (ev.finite(e.x) and ev.finite(e.y)):
        return "a pointer move takes finite numbers"
    if isinstance(e, (ev.MouseDown, ev.MouseUp)) and e.button not in c.BUTTONS:
        return f"a mouse button is one of {', '.join(c.BUTTONS)}"
    if isinstance(e, (ev.KeyDown, ev.KeyUp)):
        try:
            if not isinstance(e.key, str) or keytable.lookup(e.key).name != e.key:
                return "a key event takes a key's name from the key table"
        except keytable.KeyNameError:
            return "a key event takes a key's name from the key table"
    if isinstance(e, ev.Text) and not isinstance(e.text, str):
        return "a text event takes a string"
    if isinstance(e, ev.Scroll) and not all(isinstance(v, int) and not isinstance(v, bool) for v in (e.dx, e.dy)):
        return "a scroll takes whole wheel lines"
    return None


def open_problem(target: Any, what: Any) -> str | None:
    """The seam checks an open again, whoever calls it: a link by the parser's URL rules, a folder by its FOLDERS
    key, an app by the parser's name rules."""
    if not isinstance(target, str) or not isinstance(what, str) or what not in c.OPEN_KINDS:
        return f"open takes a target and one of {', '.join(c.OPEN_KINDS)}"
    if what == "url":
        return c.url_problem(target)
    if what == "folder":
        return None if target in c.FOLDERS else f"no known folder {target!r}; known: {', '.join(c.FOLDERS)}"
    return c.app_problem(target) or (None if c.folder_for(target) is None else "an app name is not a folder's name")


# ------------------------------------------------------------------------------------------------ the results
@dataclass
class LineResult:
    line: int
    raw: str                                    # the command's `shown()` form: never typed text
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
    back_error: str | None = None                        # moving a held button back failed: it went up elsewhere

    @property
    def ok(self) -> bool:
        return (all(r.status in ("done", "no-input", "planned") for r in self.lines) and not self.release_error
                and not self.back_error)

    def text(self) -> str:
        """Every line's result, and what letting go did; never typed text."""
        out = [r.text() for r in self.lines]
        if self.released:
            out.append(f"let go of {', '.join(self.released)}")
        if self.back_error:
            out.append(f"moving the held button back failed: {self.back_error}")
        if self.release_error:
            out.append(f"letting go failed, keys or buttons may still be down: {self.release_error}")
        return "\n".join(out)

    @property
    def stopped(self) -> bool:
        return any(r.status == "stopped" for r in self.lines)


# ------------------------------------------------------------------------------------------------------- dry run
def _shown(cmd: c.Command) -> str:
    """The line as results and a dry run show it; typed text only by its length."""
    return cmd.shown()


def dry_run(commands: Iterable[c.Command], mapping: ev.Mapping | None,
            write: Callable[[str], Any] | None = print) -> TurnResult:
    """The planned events of each command, written out; nothing is posted and no backend is touched."""
    lines: list[LineResult] = []
    for cmd in commands:
        try:
            planned = ev.plan(cmd, mapping)
        except ev.PlanError as e:
            lines.append(LineResult(cmd.line, _shown(cmd), "failed", str(e)))
        else:
            lines.append(LineResult(cmd.line, _shown(cmd), "planned", "", [e.describe() for e in planned]))
        if write is not None:
            r = lines[-1]
            write(f"line {r.line}: {_shown(cmd)} → " + (r.detail if r.status == "failed" else
                                                       "; ".join(r.events) or "no input"))
    return TurnResult(lines)


# ------------------------------------------------------------------------------------------------- the executor
class _Refused(Exception):
    """`before` refused a line: its result is recorded, the rest of the turn is skipped."""


def _tell_after(after: Callable[[c.Command, LineResult], Any] | None, cmd: c.Command, result: LineResult) -> None:
    if after is not None:
        after(cmd, result)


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
        self._release_pending = False           # a let-go failed or was cut short: let go before anything runs
        # Where a held button goes up when letting go (the driver's: off a target whose release was refused, C3);
        # None, or an answer of None: back where it went down.
        self.release_spot: Callable[[], tuple[float, float] | None] | None = None

    # -- time
    def credit(self, seconds: float) -> None:
        """Time spent waiting for the person (an approval) does not count against the turn's limit."""
        if ev.finite(seconds) and seconds > 0 and hasattr(self, "_deadline"):
            self._deadline += seconds

    def _remaining(self) -> float:
        return self._deadline - self.clock()

    def _budget(self, what: str) -> float:
        # Recheck at each backend call, including after a blocking element or
        # focus read. Cleanup uses RELEASE_TIMEOUT independently of this guard.
        if why := input_guard.problem():
            self.stop.set()
            raise _Abort("stopped", why)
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
        if self._remaining() <= 0:
            raise _Abort("timeout", f"the turn's {self.turn_timeout:g} s ran out before a wait")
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
        budget = self._budget("posting input")
        try:
            r = self.backend.post(events, budget)
        except BaseException:
            # the seam turns every Exception into a Result; what reaches here is an interrupt (KeyboardInterrupt,
            # SystemExit) part way through a post: count what it may have pressed as held, so letting go covers it
            self.held.assume_down(events)
            raise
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
        """Before plain typing or a key that enters text: the focused field must not be a password field, and with
        nothing focused no password field may be on the screen (fail closed; the table must be readable)."""
        table = self._current()
        focused = [e for e in table if e.focused]
        if any(e.password for e in focused) or (not focused and any(e.password for e in table)):
            self._refuse("typing into a password field is refused (only sign_in fills one, from the vault)",
                         "password", f"{cmd.verb} into the focused password field" if focused else
                         f"{cmd.verb} with no focused field and a password field on the screen")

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
        keys = [*cmd.keys] if isinstance(cmd, c.Press) else [cmd.key] if isinstance(cmd, c.Hold) else None
        if isinstance(cmd, c.Type) or (keys is not None and keytable.enters_text([*keys, *self.held.keys])):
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
                self._check(self.backend.open(e.target, e.what, self._budget("opening")))
            elif isinstance(e, ev.ReleaseAll):
                done = self._let_go(back=False)
                if done.error:
                    raise _Abort("failed", f"release all did not go through: {done.error}")
        self._post(batch)

    # -- letting go
    def _let_go(self, *, back: bool = True) -> "LetGo":
        """Let go of everything (`_let_go_once`) and remember whether that went through: `_release_pending` is set
        before it starts and cleared only when it returns no error, so a failure or an interrupt part way leaves it
        set, and the next turn lets go again before it runs anything."""
        self._release_pending = True
        done = self._let_go_once(back=back)
        self._release_pending = done.error is not None
        return done

    def _let_go_once(self, *, back: bool = True) -> "LetGo":
        """Let go of everything: a held button first back where it went down (`back`; or where `release_spot` says),
        then the backend's release all; if that fails, the release events of whatever the executor holds and the backend says it holds.

        `held` is cleared only once letting go went through (release all, or the release events posted), or once
        the backend says nothing is held and the executor knows of nothing: when letting go fails, what may be
        down stays in `held`, so the end of the turn (or the next turn) tries again, and the error is reported.
        A failed move back is reported on its own (`back_error`): the button then goes up where the pointer is.
        When release all failed, an answer to what is held that could not be read is always an error (something
        the executor never knew of may still be down); `released` names only what was really let go."""
        names = self.held.names()
        back_error = None
        if back and self.held.buttons and self._backend_holds_a_button():
            spot = self._spot()
            if spot is not None:
                r = self.backend.post([ev.MouseMove(*spot)], RELEASE_TIMEOUT)
                if not r.ok:
                    back_error = r.error or "failed"
                    self.held.pointer = None            # where it went is not known
                else:
                    self.held.pointer = spot            # the move back is where the pointer is now
        r = self.backend.release_all(RELEASE_TIMEOUT)
        if r.ok:
            self.held.clear()
            return LetGo(list(dict.fromkeys(names + list(r.value))), None, back_error)
        errors = [f"release all: {r.error}"]
        reported = self.backend.held(RELEASE_TIMEOUT)
        if not reported.ok:                             # nothing can confirm what else is down: always an error
            errors.append(f"asking the backend what is held: {reported.error}")
        theirs = list(reported.value) if reported.ok else []
        ups, unknown = _release_events(self.held, theirs)
        if unknown:
            errors.append(f"the backend holds {', '.join(unknown)}, which no release event names")
        if ups:
            r2 = self.backend.post(ups, RELEASE_TIMEOUT)
            if r2.ok:
                self.held.clear()                       # what has a release event went up; an unknown name, or a
                released = list(dict.fromkeys(names + [n for n in theirs if n not in unknown]))   # held() that
                return LetGo(released, "; ".join(errors[1:]) or None, back_error)               # failed: an error
            errors.append(f"posting the releases: {r2.error}")
            return LetGo([], "; ".join(errors), back_error)      # nothing is known to have gone up
        if reported.ok and not theirs and not names:
            self.held.clear()                           # the backend says nothing is down, and nothing is known
            return LetGo([], None, back_error)
        return LetGo([], "; ".join(errors), back_error)

    def _spot(self) -> tuple[float, float] | None:
        """Where a held button goes up: `release_spot`'s answer, else where it went down."""
        if self.release_spot is not None:
            try:
                spot = self.release_spot()
            except Exception:  # noqa: BLE001 - letting go must still happen; the driver's answer is a refinement
                spot = None
            if spot is not None and len(spot) == 2 and all(ev.finite(v) for v in spot):
                return (float(spot[0]), float(spot[1]))
        return self.held.pressed_at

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
            write: Callable[[str], Any] | None = None,
            before: Callable[[c.Command], "LineResult | c.Command | None"] | None = None,
            after: Callable[[c.Command, LineResult], Any] | None = None) -> TurnResult:
        """Run commands (a turn's `Turn.runnable`) on the screenshot they were written for (`mapping`).

        `before(cmd)` is asked just before each line runs (the gate, through the driver): a LineResult it returns
        is that line's result and the line does not run, nor any after it; a Command it returns runs in the line's
        place (a described target found, C8: the same line with a point). `after(cmd, result)` is told each
        line's result. Keys and buttons held by one line stay held for the next lines of the turn.

        Something still held from an earlier turn, or a let-go that failed or was cut short then, is let go first;
        if that fails again, nothing in this turn runs. What it let go (and a failed move back) is in the result."""
        commands = list(commands)
        if dry:
            return dry_run(commands, mapping, write)
        self._deadline = self.clock() + self.turn_timeout
        results: list[LineResult] = []
        first = LetGo([], None, None)
        if not self.held.empty or self._release_pending:
            first = self._let_go()
            if first.error:
                results = [LineResult(x.line, _shown(x), "skipped", "keys or buttons from the last turn may still "
                                      f"be down and letting go failed again: {first.error}") for x in commands]
                self.held.pointer = None
                return TurnResult(results, first.released, first.error, first.back_error)
        failed = finished = False
        try:
            for i, cmd in enumerate(commands):
                ran = False                     # it counts as run (`after` hears of it) only once `before` let
                try:                            # it through: an error in `before` fails the line, never reaches it
                    if self.stop.is_set():
                        raise _Abort("stopped", "the run was stopped")
                    refused = before(cmd) if before is not None else None
                    if isinstance(refused, c.Command):
                        cmd, refused = dataclasses.replace(refused, line=cmd.line), None
                    if refused is not None:
                        results.append(refused)
                        raise _Refused()
                    ran = True
                    events = ev.plan(cmd, mapping)
                    self._run_one(cmd, events)
                except _Refused:
                    pass
                except ev.PlanError as e:
                    results.append(LineResult(cmd.line, _shown(cmd), "failed", str(e)))
                except _Abort as a:
                    results.append(LineResult(cmd.line, _shown(cmd), a.status, a.detail))
                except Exception as e:          # noqa: BLE001: an error here still lets go (finally) and reports
                    results.append(LineResult(cmd.line, _shown(cmd), "failed", f"{type(e).__name__}: {e}"))
                else:
                    results.append(LineResult(cmd.line, _shown(cmd), "done" if events else "no-input", "",
                                              [x.describe() for x in events]))
                    _tell_after(after, cmd, results[-1])
                    continue
                if ran:
                    _tell_after(after, cmd, results[-1])
                failed = True
                for rest in commands[i + 1:]:
                    results.append(LineResult(rest.line, _shown(rest), "skipped", "an earlier line did not run"))
                break
            finished = True
        finally:
            done = LetGo([], None, None)
            if failed or not finished or self._needs_let_go():      # not finished: an interrupt is on its way out
                done = self._let_go()
            self.held.pointer = None            # the next turn starts with no known pointer: it moves first
        backs = [b for b in (first.back_error, done.back_error) if b]
        return TurnResult(results, list(dict.fromkeys(first.released + done.released)), done.error,
                          "; ".join(backs) or None)


@dataclass(frozen=True)
class LetGo:
    released: list[str]                         # what was let go
    error: str | None                           # letting go failed: something may still be down (kept in `held`)
    back_error: str | None                      # the move back before the release failed


def _release_events(held: ev.Held, reported: list[str]) -> tuple[list[ev.Event], list[str]]:
    """The release events for what the executor holds and what the backend reports (`mouse_<button>` or a key
    name), buttons first; and the reported names that no release event can name."""
    buttons = list(held.buttons)
    keys = list(reversed(held.keys))
    unknown: list[str] = []
    for name in reported:
        if not isinstance(name, str):
            unknown.append(repr(name))
        elif name.startswith("mouse_") and name[6:] in c.BUTTONS:
            buttons += [name[6:]] if name[6:] not in buttons else []
        else:
            try:
                key = keytable.lookup(name).name
            except keytable.KeyNameError:
                unknown.append(name)
            else:
                keys += [key] if key not in keys else []
    return [ev.MouseUp(b) for b in buttons] + [ev.KeyUp(k) for k in keys], unknown
