"""V2 C3 — the driver: the one way a turn of computer-use commands runs (C6 calls it).

For each line, just before it runs: read the element table and the facts (`Situation.read`; the URL, the page facts
and a reported CAPTCHA come from `facts`, which C6 and C8 supply), judge the line on them (`Gate.decide`: denied,
asked through the approval policy, or allowed), and run that one line through C2's executor. Keys and buttons held
by one line stay held for the next lines of the turn; the executor lets go of everything at the turn's end, on any
refusal and on any error, as it always does. A refused line stops the turn there: it and every later line do not
run (a later line may depend on it), and nothing later is asked about.

Nothing is predicted: what a line did to the screen (a scroll, a Tab, an open, a wait, a dialog) is read again
before the next line is judged. Only after a line that cannot change the screen or the focus (`REUSES_TABLE`) is the
last table used again.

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

# Lines that cannot change the screen or the focus: after one of these the last element table is used again. A
# pointer move is one (hover effects are judged at the press that follows: a press reads the table again only
# after a line that is not here). A new command that changes nothing on the screen is one entry.
REUSES_TABLE: tuple[type[c.Command], ...] = (c.Move, c.Inspect, c.PointAt, c.Copy, c.Note, c.Done)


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
    """(the model's frame mapping, the backend capture's mapping) from a C5 `Shot`, or one mapping for both."""
    if frame is None or isinstance(frame, ev.Mapping):
        return frame, frame
    source = getattr(getattr(frame, "source", None), "frame", None)
    return frame.mapping, source.mapping if source is not None else frame.mapping


class Driver:
    """Runs turns on one backend: every line judged on a fresh read of the screen, then run.

    `policy` is the task's approval policy (S4); `facts()` gives what the table does not (C6, C8); `ask_human` asks
    the person; `on_denial(gate, refused, url=)` records a Q8 hint (the gate's and the executor's refusals)."""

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
        """Run a turn's commands (`Turn.runnable`) written for `frame` (a C5 `Shot`, or a `Mapping` when the model's
        frame is the backend's capture)."""
        mapping, source = mappings(frame)
        rulings: list[Ruling] = []
        state: dict[str, Any] = {"situation": None, "previous": None, "held": None}

        def before(cmd: c.Command) -> LineResult | None:
            previous = state["previous"]
            if state["situation"] is None or not isinstance(previous, REUSES_TABLE):
                state["situation"] = self.read(mapping, source)
            held = self.executor.held
            state["held"] = dataclasses.replace(held, keys=list(held.keys), buttons=list(held.buttons))
            state["previous"] = cmd
            ruling = self.gate.decide(cmd, state["situation"], self.policy, held=state["held"],
                                      ask_human=self.ask_human, on_denial=self.on_denial)
            rulings.append(ruling)
            return None if ruling.runs else LineResult(cmd.line, cmd.shown(), "refused", ruling.how)

        def after(cmd: c.Command, result: LineResult) -> None:
            self.gate.ran(cmd, state["situation"], state["held"], ok=result.status in ("done", "no-input"))

        turn = self.executor.run(commands, mapping, before=before, after=after)
        return DriveResult(turn, rulings)
