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

from ..approvals import ApprovalPolicy
from . import commands as c
from . import events as ev
from .backend import OP_TIMEOUT, Backend, Executor, LineResult, TurnResult
from .gate import Facts, Gate, Ruling, Situation

# Lines that post no input: after one of these the last element table is used again. A pointer move is not one: a
# hover opens menus and tooltips, so the press after it is judged on the screen the move left. A new command that
# posts nothing is one entry.
REUSES_TABLE: tuple[type[c.Command], ...] = (c.Inspect, c.PointAt, c.Copy, c.Note, c.Done)

CHANGED_WHILE_WAITING = "the screen changed while waiting for the approval; look again"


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

    A line the person approved is judged again on a fresh read once they answered: it runs only when the answer
    is the same (the same rule and class, the same action, the same elements under every press site and the same
    focus); otherwise it is refused ("look again") and the person is not asked a second time. The time spent
    waiting for the person does not count against the turn's time limit.

    A line is one unit: a drag (button down, move, button up) and a double click are posted as one line, judged
    on both ends before they start, and are not checked again half way."""

    def __init__(self, backend: Backend, policy: ApprovalPolicy, *, gate: Gate | None = None,
                 executor: Executor | None = None, facts: Callable[[], Facts] | None = None,
                 ask_human: Callable[[str], bool] = lambda summary: False,
                 on_denial: Callable[..., Any] | None = None, timeout: float = OP_TIMEOUT,
                 sleep: Callable[[float], Any] | None = None):
        self.backend, self.policy = backend, policy
        self.gate = gate or Gate()
        self.on_denial = on_denial
        self.executor = executor or Executor(backend, on_denial=self._executor_denied, sleep=sleep)
        self.facts = facts or Facts
        self.ask_human = ask_human
        self.timeout = timeout

    def _executor_denied(self, gate: str, refused: str) -> None:
        if self.on_denial is not None:
            self.on_denial(gate, refused, url=None)

    def read(self, mapping: ev.Mapping | None, source: ev.Mapping | None) -> Situation:
        return Situation.read(self.backend, mapping, source, self.facts(), self.timeout)

    def run(self, commands: Iterable[c.Command], frame: Any) -> DriveResult:
        """Run a turn's commands (`Turn.runnable`) written for `frame` (a C5 `Shot` or `Crop`, or a `Mapping` when
        the model's frame is the backend's capture)."""
        mapping, source = mappings(frame)
        rulings: list[Ruling] = []
        state: dict[str, Any] = {"situation": None, "previous": None, "held": None}
        clock = self.executor.clock

        def before(cmd: c.Command) -> LineResult | None:
            previous = state["previous"]
            state["previous"] = cmd
            if state["situation"] is None or not isinstance(previous, REUSES_TABLE):
                state["situation"] = self.read(mapping, source)
            held = self.executor.held
            state["held"] = dataclasses.replace(held, keys=list(held.keys), buttons=list(held.buttons))
            asked: list[bool] = []

            def ask(summary: str) -> bool:
                started = clock()
                try:
                    answer = bool(self.ask_human(summary))
                finally:
                    self.executor.credit(clock() - started)
                asked.append(answer)
                return answer

            ruling = self.gate.decide(cmd, state["situation"], self.policy, held=state["held"],
                                      ask_human=ask, on_denial=self.on_denial)
            if ruling.runs and asked:
                now = self.read(mapping, source)
                if not self.gate.unchanged(cmd, state["situation"], now, state["held"]):
                    ruling = Ruling(ruling.verdict, False, f"refused: {CHANGED_WHILE_WAITING}")
                state["situation"] = now
            rulings.append(ruling)
            return None if ruling.runs else LineResult(cmd.line, cmd.shown(), "refused", ruling.how)

        def after(cmd: c.Command, result: LineResult) -> None:
            self.gate.ran(cmd, state["situation"], state["held"], ok=result.status in ("done", "no-input"))

        turn = self.executor.run(commands, mapping, before=before, after=after)
        return DriveResult(turn, rulings)
