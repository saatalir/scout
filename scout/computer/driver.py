"""V2 C3 — the driver: the one way a turn of computer-use commands runs (C6 calls it).

For each line, just before it runs: read the element table and the facts (`Situation.read`; the URL, the page facts
and a reported CAPTCHA come from `facts`, which C6 and C8 supply), judge the line on them (`Gate.decide`: denied,
asked through the approval policy, or allowed), and run that one line through C2's executor. Keys and buttons held
by one line stay held for the next lines of the turn; the executor lets go of everything at the turn's end, on any
refusal and on any error, as it always does. A refused line stops the turn there: it and every later line do not
run (a later line may depend on it), and nothing later is asked about.

Nothing is predicted: what a line did to the screen (a scroll, a Tab, an open, a wait, a dialog, a hover) is read
again before the next line is judged. Only after a line that posts no input (`REUSES_TABLE`) is the last table used
again. A table that cannot be read is read a second time before the line is judged on it; then every line that
presses, types or puts a key down is refused ("look again"), in every mode.

Points are the model's, on the frame it saw (`Shot.mapping`); the element table is the backend's own, in its
full-resolution pixels (`Shot.source`): the situation resolves a point through the screen into those pixels, so the
element judged is the element the click lands on.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from .. import input_guard
from ..approvals import ApprovalPolicy
from . import commands as c
from . import events as ev
from .backend import OP_TIMEOUT, Backend, Executor, LineResult, TurnResult
from .gate import UNKNOWN, Facts, Gate, Ruling, Situation, _same_site

# Lines that post no input: after one of these the last element table is used again. A pointer move is not one: a
# hover opens menus and tooltips, so the press after it is judged on the screen the move left. A new command that
# posts nothing is one entry.
REUSES_TABLE: tuple[type[c.Command], ...] = (c.Inspect, c.PointAt, c.Copy, c.Note, c.Done)
# (`point "…"` finds a target and posts nothing; a line whose described target was found is the found line: a click
# posts input, so the next line reads the table again.)

CHANGED_WHILE_WAITING = "the screen changed while waiting for the approval; look again"
RECONNECTED = ("the connection to the desktop was renewed during the turn: everything held was let go, so the rest "
               "of the turn would not do what it says; look again")
NOWHERE_TO_LET_GO = ("there is no spot on the screen where the button could be let go without pressing something, "
                     "so a hold could not be cancelled: use click or drag")


@dataclass
class DriveResult:
    """What a turn did: the executor's result per line (a refused line is `refused`, the lines after it `skipped`)
    and the gate's ruling for every line it judged."""
    turn: TurnResult
    rulings: list[Ruling] = field(default_factory=list)

    @property
    def records(self) -> list[dict]:
        """Every decision as it is kept (never typed text)."""
        return [r.record() for r in self.rulings]

    @property
    def ok(self) -> bool:
        return self.turn.ok

    def text(self) -> str:
        return self.turn.text()


def mappings(frame: Any) -> tuple[ev.Mapping | None, ev.Mapping | None]:
    """(the model's frame mapping, the backend capture's mapping): from a C5 `Shot` or `Crop` (each carries the
    capture's mapping as `capture`: a click found on a crop is judged where it lands), or one `Mapping` for both
    (the model's frame is the backend's capture). Anything else is refused: a wrong mapping would judge one
    element and click another."""
    if frame is None or isinstance(frame, ev.Mapping):
        return frame, frame
    mapping, capture = getattr(frame, "mapping", None), getattr(frame, "capture", None)
    if not isinstance(mapping, ev.Mapping) or not isinstance(capture, ev.Mapping):
        raise TypeError(f"a turn runs on a Mapping, a Shot or a Crop, not {type(frame).__name__}")
    return mapping, capture


class Driver:
    """Runs turns on one backend: every line judged on a fresh read of the screen, then run.

    `policy` is the task's approval policy (S4); `facts()` gives what the table does not (C6, C8); `ask_human` asks
    the person; `on_denial(gate, refused, url=)` records a Q8 hint (the gate's and the executor's refusals).

    `resolve(cmd, situation)` (C8) is asked first for a line with a described target (`cmd.described`) and for
    `point "…"`: it returns the line to run instead (the same command with a point), the line itself (point:
    found, nothing to post), or a LineResult that refuses it. A line it replaced is judged on a fresh read, like any
    other, before it runs. `review(line, verdict)` (C7's risk question) may only add a question to the person:
    the gate applies what it returns (`Gate.decide`), never a removal. `check_screen(situation)` supplies the
    visual CAPTCHA verdict and the full capture digest. After a risk question both the situation and that
    digest must still match before input.

    A line the person approved is judged again on a fresh read once they answered: it runs only when the answer
    is the same (the same rule and class, the same action, the same elements under every press site and the same
    focus); otherwise it is refused ("look again") and the person is not asked a second time. The time spent
    waiting for the person does not count against the turn's time limit.

    A line is one unit: a drag (button down, move, button up) and a double click are posted as one line, judged
    on both ends before they start, and are not checked again half way.

    A backend with connections (`generation`, `pin_generation`: the VM's desktop helper) runs a whole turn on one
    connection: a screen read on another connection than the turn's first ends the turn before that line, and each
    line's input is pinned to the connection its screen was read on (a reconnect lets go of everything held, so a
    chord would lose its modifier)."""

    def __init__(self, backend: Backend, policy: ApprovalPolicy, *, gate: Gate | None = None,
                 executor: Executor | None = None, facts: Callable[[], Facts] | None = None,
                 ask_human: Callable[[str], bool] = lambda summary: False,
                 on_denial: Callable[..., Any] | None = None, timeout: float = OP_TIMEOUT,
                 sleep: Callable[[float], Any] | None = None,
                 resolve: Callable[[c.Command, Situation], "c.Command | LineResult"] | None = None,
                 check_screen: Callable[[Situation], tuple[Situation, bytes | None]] | None = None,
                 review: Callable[..., str | None] | None = None):
        self.backend, self.policy = backend, policy
        self.gate = gate or Gate()
        self.on_denial = on_denial
        self.executor = executor or Executor(backend, on_denial=self._executor_denied, sleep=sleep)
        self.facts = facts or Facts
        self.ask_human = ask_human
        self.timeout = timeout
        self.check_screen = check_screen
        self.resolve, self.review = resolve, review

    def _executor_denied(self, gate: str, refused: str) -> None:
        if self.on_denial is not None:
            self.on_denial(gate, refused, url=None)

    def read(self, mapping: ev.Mapping | None, source: ev.Mapping | None) -> Situation:
        return Situation.read(self.backend, mapping, source, self.facts(), self.timeout)

    def run(self, commands: Iterable[c.Command], frame: Any,
            expect: Callable[[c.Command, Situation], "str | None"] | None = None) -> DriveResult:
        """Run a turn's commands (`Turn.runnable`) written for `frame` (a C5 `Shot` or `Crop`, or a `Mapping` when
        the model's frame is the backend's capture). `expect` (C9's replay): asked on a fresh read just before each
        line; a reason refuses the line (the gate still judges every line that passes)."""
        mapping, source = mappings(frame)
        rulings: list[Ruling] = []
        state: dict[str, Any] = {"situation": None, "previous": None, "held": None, "generation": None,
                                 "down": UNKNOWN, "spare": None, "refused_held": False}
        clock = self.executor.clock
        pin = getattr(self.backend, "pin_generation", None)

        def renewed() -> bool:
            """The situation was read on another connection than the turn's first (never for a backend without
            connections)."""
            gen = state["situation"].generation
            if gen is None:
                return False
            if state["generation"] is None:
                state["generation"] = gen
            return gen != state["generation"]

        uncertain_release = False

        def release_spot() -> tuple[float, float] | None:
            """Where a held button goes up when the executor lets go (R1): back where it went down while that spot
            is unchanged and nothing was refused meanwhile, or when nothing can be pressed there now; otherwise off
            it, on a spot where nothing can be pressed. If the screen has lost all blank space, the button
            must still go up. Report that the original fallback is no longer verified."""
            nonlocal uncertain_release
            down = self.executor.held.pressed_at
            try:
                now = self.read(mapping, source)
            except Exception:  # noqa: BLE001 - letting go still happens, on the spot kept from the hold
                uncertain_release = True
                return state["spare"]
            if down is not None and (now.pointer_allowed is None or now.pointer_allowed(*down)):
                site = now.at_screen(down)
                if site == [] or (not state["refused_held"] and _same_site(state["down"], site)):
                    return down
            free = now.free_spot(down)
            uncertain_release = free is None
            return free or state["spare"]

        def before(cmd: c.Command) -> "LineResult | c.Command | None":
            # Replay and target resolution can refuse a line before the gate sees it.
            try:
                input_guard.check()
                result = prepare(cmd)
            except input_guard.Stopped as e:
                self.executor.stop.set()
                result = LineResult(cmd.line, cmd.shown(), "stopped", str(e))
            if isinstance(result, LineResult) and self.executor.held.buttons:
                state["refused_held"] = True
            return result

        def prepare(cmd: c.Command) -> "LineResult | c.Command | None":
            if pin is not None:
                pin(None)
            previous = state["previous"]
            state["previous"] = cmd
            if (state["situation"] is None or not isinstance(previous, REUSES_TABLE)
                    or (self.resolve and isinstance(previous, c.PointAt))):  # a locate can wait on vision
                state["situation"] = self.read(mapping, source)
            if renewed():
                return LineResult(cmd.line, cmd.shown(), "refused", RECONNECTED)
            replaced = None
            if self.resolve is not None and (cmd.described is not None or isinstance(cmd, c.PointAt)):
                found = self.resolve(cmd, state["situation"])
                if isinstance(found, LineResult):
                    return found
                if found is not cmd:
                    if not isinstance(found, c.Command) or found.described is not None:
                        return LineResult(cmd.line, cmd.shown(), "refused", "the described target was not found")
                    replaced = cmd = found
                    state["previous"] = cmd
                    state["situation"] = self.read(mapping, source)      # judged on the screen as it is now
                    if renewed():
                        return LineResult(cmd.line, cmd.shown(), "refused", RECONNECTED)
            elif cmd.described is not None:
                return LineResult(cmd.line, cmd.shown(), "refused", "a described target needs the vision role, "
                                  "which this desktop does not have here; give X Y or an element (#N)")
            if expect is not None:
                if isinstance(previous, REUSES_TABLE) and replaced is None:
                    state["situation"] = self.read(mapping, source)      # the screen as it is now
                    if renewed():
                        return LineResult(cmd.line, cmd.shown(), "refused", RECONNECTED)
                why = expect(cmd, state["situation"])
                if why:
                    return LineResult(cmd.line, cmd.shown(), "refused", why)
            held = self.executor.held
            state["held"] = dataclasses.replace(held, keys=list(held.keys), buttons=list(held.buttons))
            asked: list[bool] = []

            def ask(summary: str) -> bool:
                input_guard.check()
                if self.executor.stop.is_set():
                    return False
                started = clock()
                try:
                    answer = bool(self.ask_human(summary))
                finally:
                    self.executor.credit(clock() - started)
                asked.append(answer)
                return answer

            reviewed = False

            def review(line, verdict):
                nonlocal reviewed
                answer = self.review(line, verdict)
                reviewed = answer is not None   # "none" is an extractor answer, None means no question
                return answer

            pixels = None
            if self.check_screen and self.gate.line(cmd, state["situation"], held).acting:
                state["situation"], pixels = self.check_screen(state["situation"])
                if renewed():
                    return LineResult(cmd.line, cmd.shown(), "refused", RECONNECTED)
            ruling = self.gate.decide(cmd, state["situation"], self.policy, held=state["held"],
                                      ask_human=ask, on_denial=self.on_denial, review=review if self.review else None)
            # Keep the actual decision if the wait or the fresh screen read
            # used up the task. The line result separately reports no input.
            rulings.append(ruling)
            if ruling.runs and (asked or reviewed):
                input_guard.check()
                now = self.read(mapping, source)
                current_pixels = None
                if self.check_screen:
                    now, current_pixels = self.check_screen(now)
                input_guard.check()
                if ((reviewed and (now != state["situation"] or current_pixels != pixels))
                        or not self.gate.unchanged(cmd, state["situation"], now, state["held"])):
                    ruling = Ruling(ruling.verdict, False, f"refused: {CHANGED_WHILE_WAITING}")
                state["situation"] = now
                if ruling.runs and renewed():
                    ruling = Ruling(ruling.verdict, False, f"refused: {RECONNECTED}")
            if ruling.runs and isinstance(cmd, c.HoldMouse):
                spot = state["situation"].free_spot(held.pointer)
                if spot is None:
                    ruling = Ruling(ruling.verdict, False, f"refused: {NOWHERE_TO_LET_GO}")
                elif not held.buttons:
                    state["spare"], state["down"] = spot, state["situation"].at_screen(held.pointer)
            rulings[-1] = ruling
            if not ruling.runs:
                return LineResult(cmd.line, cmd.shown(), "refused", ruling.how)
            if pin is not None:
                pin(state["situation"].generation)     # its input goes only on the connection it was judged on
            return replaced

        def after(cmd: c.Command, result: LineResult) -> None:
            if result.status == "stopped" and self.executor.held.buttons:
                state["refused_held"] = True
            if pin is not None:
                pin(None)
            self.gate.ran(cmd, state["situation"], state["held"], ok=result.status in ("done", "no-input"))

        self.executor.release_spot = release_spot
        try:
            turn = self.executor.run(commands, mapping, before=before, after=after)
        finally:
            self.executor.release_spot = None
            if pin is not None:
                pin(None)
        if uncertain_release or turn.back_error:
            turn.back_error = ((turn.back_error + ". ") if turn.back_error else "") + (
                "no safe release point could be verified. The button may have activated a control. "
                "Check the screen before retrying.")
        return DriveResult(turn, rulings)
