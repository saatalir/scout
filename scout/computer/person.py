"""V2 C11 — the person comes first: their own keyboard and mouse pause Scout, Esc twice stops the run.

Platform-neutral (C12 reuses it with its own source). Ported in design from Freefall's input arbiter and kill
switch (`clients/core/src/safety.rs` `InputArbiter`, `src/freefall/safety/killswitch.py`), its user-input monitor
(`src/freefall/act/interrupt.py`) and its Linux monitor (`clients/linux/src/monitor.rs`)
(https://github.com/walidboulanouar/freefall at 67d3757, MIT licence; see LICENSES/freefall-MIT.txt).

- **A source** (`SOURCES`, one table: X11's XInput2 raw events, C12's macOS listen-only tap) listens only: it never
  blocks or changes an event. It reports each key, button, scroll and pointer move as an `InputEvent`, marked `own`
  when the event is Scout's (X11: it came from an XTest device, through which Scout posts; macOS: Scout's tag). A
  source that cannot tell must not be used: the person's input would be lost among Scout's.
- **The monitor** (`PersonMonitor`) decides (`feed`): Scout's own events are ignored; a key, a button, a scroll or
  a pointer move of the person pauses Scout at once (`MOVES_TO_TAKE_OVER` is 1: the person's intent wins over
  Freefall's "one stray move is not", the review of 2026-12-25); key and button releases are ignored. While paused, every acting line is refused with the reason
  (the backend asks `pause_reason`), what Scout holds is let go at once (`on_pause`), and Scout goes on once the
  person has been idle for `IDLE_SECONDS`. Escape pressed twice within `ESC_SECONDS` stops the run (`on_stop`: C10's
  stop, who is the person at the keyboard).
- **A source that dies** (the display connection lost) is a stop too (Freefall's rule): the person would otherwise
  have no way left to stop Scout. Closing the monitor on purpose is not.

A new source is one `Source` in `SOURCES` (AGENTS.md §5, "Add a source of the person's input"): a class with
`start(push, died)` and `stop()`, its events marked `own` structurally (a device, a tag), never by timing.
"""

from __future__ import annotations

import importlib
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

IDLE_SECONDS = 5.0             # the person idle this long after their last input: Scout goes on
ESC_SECONDS = 1.0              # Escape twice within this: the run stops (Freefall's kill switch window)
MOVES_TO_TAKE_OVER = 1         # pointer moves within MOVE_SECONDS that count as the person taking over: the first one
MOVE_SECONDS = 0.25            # (Freefall's arbiter waits for three; on a person's own desktop their intent wins)
WAIT_SECONDS = 60.0            # a computer_act turn waits at most this long for the person to be idle
EXPECT_SECONDS = 0.5           # an event Scout announced (`expect`) counts as its own this long
WAIT_POLL = 0.1

KINDS = ("key_down", "key_up", "button_down", "button_up", "scroll", "move")
IGNORE, PAUSE, STOP = "ignore", "pause", "stop"
WHO = "the person at the keyboard"


@dataclass(frozen=True)
class InputEvent:
    kind: str                    # one of KINDS
    at: float                    # the monitor's clock (time.monotonic) when it was seen
    escape: bool = False         # a key_down of the Escape key
    own: bool = False            # by its source: Scout's (Scout's tag), or maybe Scout's (an XTest device: `expect`)


class PersonMonitor:
    """The decisions on the person's input. `on_pause()` is told at once when the person takes over (the backend lets
    go of what it holds); `on_stop(reason)` once, for Esc twice or a source that died. Thread-safe: the source pushes
    from its own thread."""

    def __init__(self, *, idle_seconds: float = IDLE_SECONDS, esc_seconds: float = ESC_SECONDS,
                 clock: Callable[[], float] = time.monotonic, on_pause: Callable[[], Any] | None = None,
                 on_stop: Callable[[str], Any] | None = None):
        self.idle_seconds, self.esc_seconds = idle_seconds, esc_seconds
        self.clock = clock
        self.on_pause, self.on_stop = on_pause, on_stop
        self.last_input: float | None = None       # the person's last input that paused Scout
        self.events = 0                            # the person's events seen (own ones not counted)
        self.own = 0                               # Scout's own events seen
        self.stopped: str | None = None            # why the run was stopped from here
        self._last_esc: float | None = None
        self._moves: list[float] = []
        self._lock = threading.Lock()
        self._closing = False
        # X11 (C11 #8): an XTest device's events are Scout's only when Scout announced them (`expect`); a person's
        # remote-control client posts through XTest too, and its events are the person's.
        self.match_own = False
        self._expected: list[tuple[str, float]] = []
        self.changed = threading.Event()           # set on every pause or stop (a waiting turn wakes)

    # -- what the backend announces
    def expect(self, kinds: list[str], seconds: float = EXPECT_SECONDS) -> None:
        """Scout is about to post events of these kinds: as many events of each kind from the source's own device
        count as Scout's for `seconds` (more, or later, are the person's)."""
        until = self.clock() + seconds
        with self._lock:
            now = self.clock()
            self._expected = [x for x in self._expected if x[1] >= now] + [(k, until) for k in kinds]

    def _claimed(self, kind: str) -> bool:
        now = self.clock()
        self._expected = [x for x in self._expected if x[1] >= now]
        for i, (k, _) in enumerate(self._expected):
            if k == kind:
                del self._expected[i]
                return True
        return False

    # -- what the source pushes
    def feed(self, e: InputEvent) -> str:
        if e.own:
            if not self.match_own:
                self.own += 1
                return IGNORE
            with self._lock:
                claimed = self._claimed(e.kind) or e.kind in ("key_up", "button_up")
            if claimed:
                self.own += 1
                return IGNORE
            e = InputEvent(e.kind, e.at, escape=e.escape)      # an XTest event Scout did not post: the person's
        if e.kind not in KINDS:
            return IGNORE
        with self._lock:
            if self.stopped:
                return IGNORE
            self.events += 1
            decision = self._decide(e)
            if decision in (PAUSE, STOP):
                self.last_input = e.at
        if decision == STOP:
            self._stop(f"Escape pressed twice within {self.esc_seconds:g} s")
        elif decision == PAUSE:
            self._call(self.on_pause)
            self.changed.set()
        return decision

    def _decide(self, e: InputEvent) -> str:
        if e.kind == "key_down" and e.escape:
            if self._last_esc is not None and 0 <= e.at - self._last_esc <= self.esc_seconds:
                self._last_esc = None
                return STOP
            self._last_esc = e.at
            return PAUSE
        if e.kind in ("key_down", "button_down", "scroll"):
            return PAUSE
        if e.kind == "move":
            self._moves = [t for t in self._moves if e.at - t <= MOVE_SECONDS] + [e.at]
            return PAUSE if len(self._moves) >= MOVES_TO_TAKE_OVER else IGNORE
        return IGNORE                                  # releases

    def died(self, why: str) -> None:
        """The source ended unexpectedly: a stop (closing the monitor on purpose is not one)."""
        if self._closing:
            return
        self._stop(f"the input monitor stopped ({why}): without it the person could not stop Scout")

    def close(self) -> None:
        self._closing = True

    def _stop(self, reason: str) -> None:
        with self._lock:
            if self.stopped:
                return
            self.stopped = reason
        self.changed.set()
        if self.on_stop is not None:
            self._call(lambda: self.on_stop(reason))

    @staticmethod
    def _call(fn: Callable[[], Any] | None) -> None:
        if fn is None:
            return
        try:
            fn()
        except Exception:  # noqa: BLE001 - a callback never keeps a pause or a stop from taking effect
            pass

    # -- what the backend and the loop ask
    def idle_in(self) -> float:
        """Seconds until the person counts as idle (0: idle now)."""
        if self.last_input is None:
            return 0.0
        return max(0.0, self.last_input + self.idle_seconds - self.clock())

    @property
    def paused(self) -> bool:
        return self.idle_in() > 0

    def pause_reason(self) -> str | None:
        """Why Scout may not act now (the person is working, or the run was stopped from the keyboard), or None."""
        if self.stopped:
            return f"the run was stopped from the keyboard ({self.stopped})"
        if self.paused:
            return (f"the person is using the computer (their own keyboard or mouse): Scout paused, and goes on once "
                    f"they have been idle for {self.idle_seconds:g} s; wait, then look again")
        return None

    def wait_idle(self, seconds: float, stop: threading.Event | None = None,
                  sleep: Callable[[float], Any] | None = None) -> bool:
        """Wait until the person is idle, at most `seconds`; True when idle (False: still working, stopped, or
        `stop` set)."""
        end = self.clock() + max(0.0, seconds)
        while True:
            if self.stopped or (stop is not None and stop.is_set()):
                return False
            left = self.idle_in()
            if left <= 0:
                return True
            if self.clock() >= end:
                return False
            step = min(left, WAIT_POLL, max(0.0, end - self.clock()))
            if sleep is not None:
                sleep(step)
            elif stop is not None:
                stop.wait(step)
            else:
                time.sleep(step)


# ------------------------------------------------------------------------------------------------------ sources
@dataclass(frozen=True)
class Source:
    """One way to see the person's input on a platform: `make` is "module:Class" (imported only when used, so its OS
    libraries are needed only there)."""
    name: str
    platform: str
    meaning: str
    make: str

    def load(self) -> type:
        module, _, cls = self.make.partition(":")
        return getattr(importlib.import_module(module), cls)


SOURCES: tuple[Source, ...] = (
    Source("x11-xinput2", "linux", "XInput2 raw key, button and motion events on the root window, listen only; events "
                                   "from an XTest device (through which Scout posts) are Scout's own",
           "scout.computer.local_x11:XInputSource"),
    Source("quartz-tap", "macos", "a listen-only Quartz event tap on the session (kCGEventTapOptionListenOnly); events "
                                  "carrying Scout's tag in kCGEventSourceUserData are Scout's own",
           "scout.computer.local_mac:TapSource"),
)


def source_for(platform: str) -> Source:
    for s in SOURCES:
        if s.platform == platform:
            return s
    raise LookupError(f"no source of the person's input for {platform!r}; known: "
                      f"{', '.join(f'{s.name} ({s.platform})' for s in SOURCES)}")
