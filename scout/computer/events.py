"""V2 C2 — planned events: a command becomes the list of OS events a backend would post, as a pure function of the
command, the screen geometry and the coordinate convention, so a dry run and the tests see exactly what a live run
would post.

Ported from Freefall's `src/freefall/act/events.py`, `act/mapping.py` and `clients/core/src/plan.rs`
(https://github.com/walidboulanouar/freefall, MIT licence; see LICENSES/freefall-MIT.txt), redesigned for Scout.

**Mapping.** The model sees a screenshot of `shot_w` × `shot_h` pixels showing a region of the screen. Positions are
first read in the model's convention and turned into screenshot pixels by `scout/vision_coords.py` (the one place a
convention is converted), then `Mapping` turns screenshot pixels into the backend's event coordinates (`to_screen`:
the centre of the screenshot pixel; X11 pixels, or macOS points) and back (`to_shot`). `scale` is the device pixels
per event unit (2 on a Retina display: events in points, the screen in device pixels; `to_device`, `from_device`).
The mapping round-trips: `to_shot(to_screen(p)) == p` for every screenshot pixel. C5 reuses it.

**Events** (`EVENTS`): pointer move, button down and up, key down and up, text, scroll (wheel lines, positive up and
left, Freefall's sign), wait, an action on an element (press, type, focus), open, and release-all. Keys are the
platform-neutral names of `scout/computer/keys.py`; a backend turns them into its own (`keys.platform_name`). No
event's `describe()` carries typed text: only its length.

**Held state.** `Held` follows what posted events hold down (keys, buttons, where a button went down), as Freefall's
`plan::Held`: `release_events` lets go where the pointer is (`release all`), `let_go_events` first moves a held
button back to where it went down, so a stop does not drop a drag onto a control (C10).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, ClassVar

from .. import vision_coords
from . import commands as c

SCROLL_PX_PER_LINE = 40       # screenshot pixels per wheel line (Freefall's planners)
DRAG_STEPS = 8                # pointer moves between a drag's press and release
DRAG_HOLD_MS = 50             # a pause after the press, so the app sees a drag start


class PlanError(ValueError):
    """A command that cannot be planned on this geometry (a point off the frame, no mapping for a pointer line)."""


def finite(v: Any) -> bool:
    """A real number: an int or a float, finite, never a boolean."""
    return not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v)


def _numbers(what: str, *values: Any) -> None:
    if not all(finite(v) for v in values):
        raise PlanError(f"{what} takes finite numbers, got {values!r}")


# ----------------------------------------------------------------------------------------------------- mapping
@dataclass(frozen=True)
class Mapping:
    """How the pixels of one screenshot map to the backend's event coordinates.

    `region` is the area the screenshot shows, (x, y, w, h) in event units (X11 pixels, macOS points; the origin may
    be negative on a secondary display); `scale` is device pixels per event unit."""
    shot_w: int
    shot_h: int
    region: tuple[float, float, float, float]
    scale: float = 1.0

    def __post_init__(self) -> None:
        for v in (self.shot_w, self.shot_h):
            if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
                raise ValueError(f"a screenshot size is two positive integers, got {self.shot_w}x{self.shot_h}")
        region = self.region
        if (not isinstance(region, (tuple, list)) or len(region) != 4 or not all(finite(v) for v in region)
                or region[2] <= 0 or region[3] <= 0):
            raise ValueError(f"a screen region is (x, y, w, h), finite numbers with a positive size, got {region!r}")
        object.__setattr__(self, "region", tuple(region))
        if not finite(self.scale) or self.scale <= 0:
            raise ValueError(f"a scale factor is a finite positive number, got {self.scale!r}")

    @classmethod
    def identity(cls, w: int, h: int, scale: float = 1.0) -> "Mapping":
        """A screenshot of the whole screen at its own size."""
        return cls(w, h, (0.0, 0.0, float(w), float(h)), scale)

    def to_screen(self, px: float, py: float) -> tuple[float, float]:
        """A screenshot pixel → the event position at its centre. Off the screenshot: PlanError."""
        _numbers("a screenshot pixel", px, py)
        if not (0 <= px < self.shot_w and 0 <= py < self.shot_h):
            raise PlanError(f"({px}, {py}) is off the {self.shot_w}x{self.shot_h} screenshot")
        x, y, w, h = self.region
        return x + (int(px) + 0.5) * w / self.shot_w, y + (int(py) + 0.5) * h / self.shot_h

    def to_shot(self, sx: float, sy: float) -> tuple[int, int] | None:
        """An event position → the screenshot pixel that shows it; None when it is not on the screenshot."""
        _numbers("an event position", sx, sy)
        x, y, w, h = self.region
        lx, ly = sx - x, sy - y
        if not (0 <= lx < w and 0 <= ly < h):
            return None
        return min(self.shot_w - 1, int(lx * self.shot_w / w)), min(self.shot_h - 1, int(ly * self.shot_h / h))

    def to_device(self, sx: float, sy: float) -> tuple[float, float]:
        _numbers("an event position", sx, sy)
        return sx * self.scale, sy * self.scale

    def from_device(self, dx: float, dy: float) -> tuple[float, float]:
        _numbers("a device position", dx, dy)
        return dx / self.scale, dy / self.scale

    def shot_pixels(self, point: c.Point) -> tuple[int, int]:
        """A point in its convention → screenshot pixels (through `scout/vision_coords.py`)."""
        conv = vision_coords.convention(point.coords)
        if not conv.in_range(point.x, point.y, self.shot_w, self.shot_h):
            raise PlanError(f"({point.text()}) is off {conv.range_text(self.shot_w, self.shot_h)}")
        return conv.to_pixels(point.x, point.y, self.shot_w, self.shot_h)

    def point(self, point: c.Point) -> tuple[float, float]:
        """A point in its convention → the event position."""
        return self.to_screen(*self.shot_pixels(point))

    def shot_rect(self, rect: c.Rect) -> tuple[int, int, int, int]:
        """A rectangle in its convention → screenshot pixels (x, y, w, h), clipped to the screenshot (C5).

        The convention's space spans the whole screenshot (its `bounds`, from `scout/vision_coords.py`: 0–1000 on
        the grid, the pixels themselves): the grid's 0 0 1000 1000 is the whole frame. W or H ≤ 0: PlanError."""
        conv = vision_coords.convention(rect.coords)
        _numbers("a rectangle", rect.x, rect.y, rect.w, rect.h)
        if rect.w <= 0 or rect.h <= 0:
            raise PlanError(f"a rectangle's W and H are positive, got {rect.text()}")
        if conv.bounds is None:
            raise PlanError(f"the {conv.name!r} convention has no bounds for a rectangle (scout/vision_coords.py)")
        if not conv.in_range(rect.x, rect.y, self.shot_w, self.shot_h):
            raise PlanError(f"({rect.text()}) starts off {conv.range_text(self.shot_w, self.shot_h)}")
        bw, bh = conv.bounds(self.shot_w, self.shot_h)
        fx, fy = self.shot_w / bw, self.shot_h / bh
        x0 = min(self.shot_w - 1, max(0, math.floor(rect.x * fx + _EPS)))
        y0 = min(self.shot_h - 1, max(0, math.floor(rect.y * fy + _EPS)))
        x1 = min(self.shot_w, math.ceil(min(rect.x + rect.w, bw) * fx - _EPS))
        y1 = min(self.shot_h, math.ceil(min(rect.y + rect.h, bh) * fy - _EPS))
        return x0, y0, max(1, x1 - x0), max(1, y1 - y0)


_EPS = 1e-9                   # float slack when a rectangle's edge falls exactly on a pixel boundary


# ------------------------------------------------------------------------------------------------------ events
@dataclass(frozen=True)
class Event:
    kind: ClassVar[str] = ""
    posts_input: ClassVar[bool] = True          # goes to `Backend.post` (else the executor handles it)

    def describe(self) -> str:
        return self.kind


@dataclass(frozen=True)
class MouseMove(Event):
    kind: ClassVar[str] = "mouse_move"
    x: float
    y: float

    def describe(self) -> str:
        return f"mouse_move {self.x:.1f} {self.y:.1f}"


@dataclass(frozen=True)
class MouseDown(Event):
    kind: ClassVar[str] = "mouse_down"
    button: str = "left"

    def describe(self) -> str:
        return f"mouse_down {self.button}"


@dataclass(frozen=True)
class MouseUp(Event):
    kind: ClassVar[str] = "mouse_up"
    button: str = "left"

    def describe(self) -> str:
        return f"mouse_up {self.button}"


@dataclass(frozen=True)
class KeyDown(Event):
    kind: ClassVar[str] = "key_down"
    key: str

    def describe(self) -> str:
        return f"key_down {self.key}"


@dataclass(frozen=True)
class KeyUp(Event):
    kind: ClassVar[str] = "key_up"
    key: str

    def describe(self) -> str:
        return f"key_up {self.key}"


@dataclass(frozen=True)
class Text(Event):
    """Text typed as Unicode (no clipboard, no keyboard layout)."""
    kind: ClassVar[str] = "text"
    text: str = field(repr=False)

    def describe(self) -> str:
        return f"text {len(self.text)} chars"


@dataclass(frozen=True)
class Scroll(Event):
    """Wheel lines, positive up and left."""
    kind: ClassVar[str] = "scroll"
    dx: int
    dy: int

    def describe(self) -> str:
        return f"scroll {self.dx} {self.dy}"


@dataclass(frozen=True)
class Wait(Event):
    kind: ClassVar[str] = "wait"
    posts_input: ClassVar[bool] = False
    ms: int

    def describe(self) -> str:
        return f"wait {self.ms}"


@dataclass(frozen=True)
class ElementAct(Event):
    """An action on element `element_id` without the pointer; `element` is the table entry the model saw."""
    kind: ClassVar[str] = "element"
    posts_input: ClassVar[bool] = False
    action: str                                 # one of ELEMENT_ACTIONS
    element_id: int
    element: object = field(default=None, compare=False, repr=False)
    text: str | None = field(default=None, repr=False)

    def describe(self) -> str:
        extra = f" ({len(self.text)} chars)" if self.text is not None else ""
        return f"element {self.action} #{self.element_id}{extra}"


@dataclass(frozen=True)
class Open(Event):
    """Open an http(s) link, an app by name, or a known folder by its `commands.FOLDERS` key (the backend resolves
    it; never a path)."""
    kind: ClassVar[str] = "open"
    posts_input: ClassVar[bool] = False
    target: str
    what: str = "app"                           # one of commands.OPEN_KINDS

    def describe(self) -> str:
        return f"open {self.what} {c.quote(self.target)}"


@dataclass(frozen=True)
class ReleaseAll(Event):
    """`release all`: let go of everything held (the executor asks the backend)."""
    kind: ClassVar[str] = "release_all"
    posts_input: ClassVar[bool] = False


ELEMENT_ACTIONS = ("press", "type", "focus")
EVENTS: tuple[type[Event], ...] = (MouseMove, MouseDown, MouseUp, KeyDown, KeyUp, Text, Scroll, Wait, ElementAct,
                                   Open, ReleaseAll)


# ---------------------------------------------------------------------------------------------------- planning
def scroll_lines(pixels: int) -> int:
    """Wheel lines for a scroll of `pixels` screenshot pixels (DY > 0 scrolls down): −round(pixels / 40), half to
    even, and one line the right way for any small non-zero distance. Positive lines move up or left."""
    lines = round(pixels / SCROLL_PX_PER_LINE)
    if lines == 0:
        return 0 if pixels == 0 else (-1 if pixels > 0 else 1)
    return -lines


def _press(keys: tuple[str, ...]) -> list[Event]:
    return [KeyDown(k) for k in keys] + [KeyUp(k) for k in reversed(keys)]


def _need(mapping: Mapping | None, cmd: c.Command) -> Mapping:
    if mapping is None:
        raise PlanError(f"{cmd.shown()}: a pointer line needs the screenshot's mapping")
    if cmd.described is not None:
        raise PlanError(f"{cmd.shown()}: a described target is found just before its line runs (the driver's "
                        "resolve step, C8); it has no position to plan yet")
    return mapping


def plan(cmd: c.Command, mapping: Mapping | None) -> list[Event]:
    """The events for one command. Pure: no backend, no clock. Commands that post nothing (inspect, point, done,
    note; copy, which the loop answers from the frame) plan no events."""
    if isinstance(cmd, c.Move):
        return [MouseMove(*_need(mapping, cmd).point(cmd.at))]
    if isinstance(cmd, (c.Click, c.Double)):
        x, y = _need(mapping, cmd).point(cmd.at)
        button = cmd.button if isinstance(cmd, c.Click) else "left"
        count = cmd.count if isinstance(cmd, c.Click) else 2
        return [MouseMove(x, y)] + [e for _ in range(count) for e in (MouseDown(button), MouseUp(button))]
    if isinstance(cmd, c.Drag):
        m = _need(mapping, cmd)
        (x1, y1), (x2, y2) = m.point(cmd.start), m.point(cmd.end)
        path = [MouseMove(x1 + (x2 - x1) * i / DRAG_STEPS, y1 + (y2 - y1) * i / DRAG_STEPS)
                for i in range(1, DRAG_STEPS + 1)]
        return [MouseMove(x1, y1), MouseDown("left"), Wait(DRAG_HOLD_MS), *path, MouseUp("left")]
    if isinstance(cmd, c.Scroll):
        x, y = _need(mapping, cmd).point(cmd.at)
        return [MouseMove(x, y), Scroll(scroll_lines(cmd.dx), scroll_lines(cmd.dy))]
    if isinstance(cmd, c.Type):
        return [Text(cmd.typed)]
    if isinstance(cmd, c.Press):
        return _press(cmd.keys)
    if isinstance(cmd, c.Hold):
        return [KeyDown(cmd.key)]
    if isinstance(cmd, c.Release):
        return [ReleaseAll()] if cmd.key == "all" else [KeyUp(cmd.key)]
    if isinstance(cmd, c.HoldMouse):
        return [MouseDown(cmd.button)]
    if isinstance(cmd, c.ReleaseMouse):
        return [MouseUp(cmd.button)]
    if isinstance(cmd, c.Wait):
        return [Wait(cmd.ms)]
    if isinstance(cmd, c.Open):
        return [Open(cmd.target, cmd.kind)]
    if isinstance(cmd, c.ElementPress):
        return [ElementAct("press", cmd.element_id, cmd.element)]
    if isinstance(cmd, c.ElementFocus):
        return [ElementAct("focus", cmd.element_id, cmd.element)]
    if isinstance(cmd, c.ElementType):
        return [ElementAct("type", cmd.element_id, cmd.element, cmd.typed)]
    if isinstance(cmd, (c.Inspect, c.Copy, c.PointAt, c.Done, c.Note)):
        return []
    raise PlanError(f"no plan for the command {type(cmd).__name__}: add its branch to scout/computer/events.py")


def describe(events: list[Event]) -> str:
    return "; ".join(e.describe() for e in events) or "no input"


# ------------------------------------------------------------------------------------------------- held state
@dataclass
class Held:
    """What posted events hold down: keys in press order, buttons, where the pointer last went and where the first
    held button went down (event coordinates)."""
    keys: list[str] = field(default_factory=list)
    buttons: list[str] = field(default_factory=list)
    pointer: tuple[float, float] | None = None
    pressed_at: tuple[float, float] | None = None

    def apply(self, e: Event) -> None:
        """One event went out."""
        if isinstance(e, KeyDown) and e.key not in self.keys:
            self.keys.append(e.key)
        elif isinstance(e, KeyUp):
            self.keys = [k for k in self.keys if k != e.key]
        elif isinstance(e, MouseMove):
            self.pointer = (e.x, e.y)
        elif isinstance(e, MouseDown) and e.button not in self.buttons:
            if not self.buttons:
                self.pressed_at = self.pointer
            self.buttons.append(e.button)
        elif isinstance(e, MouseUp):
            self.buttons = [b for b in self.buttons if b != e.button]
            if not self.buttons:
                self.pressed_at = None

    def assume_down(self, events: list[Event]) -> None:
        """A post that failed part way: count every key and button it would have pressed as held (safe side)."""
        for e in events:
            if isinstance(e, (KeyDown, MouseDown, MouseMove)):
                self.apply(e)

    @property
    def empty(self) -> bool:
        return not self.keys and not self.buttons

    def names(self) -> list[str]:
        """Keys, then `mouse_left` and friends."""
        return list(self.keys) + [f"mouse_{b}" for b in self.buttons]

    def release_events(self) -> list[Event]:
        """Buttons up first, then keys up in the reverse order they went down."""
        return [MouseUp(b) for b in self.buttons] + [KeyUp(k) for k in reversed(self.keys)]

    def let_go_events(self) -> list[Event]:
        """What a stop or a failure lets go with: a held button first moves back to where it went down (a button
        fires where it is released), then everything goes up."""
        back = [MouseMove(*self.pressed_at)] if self.buttons and self.pressed_at else []
        return back + self.release_events()

    def clear(self) -> None:
        self.keys.clear()
        self.buttons.clear()
        self.pressed_at = None
